"""Search tools for the Obsidian vault MCP server."""

import json
import logging
import re
import shutil
import subprocess
import unicodedata
from collections import defaultdict
from pathlib import Path

import frontmatter

from .. import config
from ..content_extractors import DEFAULT_SEARCH_PATTERN, default_search_patterns
from ..serialization import dumps
from ..vault import resolve_vault_path, resolve_vault_read_path

logger = logging.getLogger(__name__)

_MARKS = "[\u0300-\u036f]"  # combining accents, for text stored decomposed (NFD)
_REGEX_SPECIAL = frozenset("\\.+*?()|[]{}^$")


def _accented_letters() -> dict[str, str]:
    """Each plain Latin letter with every accented form of it, lower and upper case."""
    forms = defaultdict(str)
    for code in (*range(0x00C0, 0x0250), *range(0x1E00, 0x1F00)):
        base = unicodedata.normalize("NFD", chr(code))[0]
        if base.isascii() and base.isalpha():
            forms[base] += chr(code)
    return dict(forms)


_ACCENTED = _accented_letters()


def _query_pattern(query: str) -> str:
    """The regex both backends (and the name match) search with: the query, taken literally.

    A plain letter also matches its accented forms, so "nemesseg" finds "nemesség". An
    accented letter matches itself or the plain letter, but no other accent: "kör" finds
    "kor", not "kór". Case is left to the caller's ignore-case flag. The syntax used here
    means the same in Python's re and in ripgrep's engine.
    """
    parts = []
    for char in unicodedata.normalize("NFC", query):
        decomposed = unicodedata.normalize("NFD", char)
        base, marks = decomposed[0], decomposed[1:]
        if char in _REGEX_SPECIAL:
            parts.append("\\" + char)
        elif char.isascii() and char.isalpha():
            parts.append(f"[{char}{_ACCENTED.get(char, '')}]{_MARKS}*")
        elif marks and base.isascii() and base.isalpha():
            parts.append(f"(?:{char}|{base}(?:{marks})?)")
        else:
            parts.append(char)
    return "".join(parts)


def _share_results(by_file: dict[str, list[dict]], max_results: int) -> list[dict]:
    """Pick max_results matches, the same ones in the same order on every run.

    Files with the most matches come first, then by path. Every file gets one match before
    any gets a second, and so on, so one long note can't take every place. Within a file
    the first lines win, and matches stay in line order.
    """
    ranked = sorted(by_file, key=lambda path: (-len(by_file[path]), path))
    share = dict.fromkeys(ranked, 0)
    left = max_results
    while left > 0:
        open_files = [path for path in ranked if share[path] < len(by_file[path])][:left]
        if not open_files:
            break
        for path in open_files:
            share[path] += 1
        left -= len(open_files)
    return [match for path in ranked for match in by_file[path][: share[path]]]


def _search_ripgrep(
    query: str,
    search_path: Path,
    file_pattern: list[str] | str,
    max_results: int,
    context_lines: int,
) -> list[dict]:
    """Search using ripgrep for performance. file_pattern: one glob or several (any match)."""
    file_patterns = [file_pattern] if isinstance(file_pattern, str) else list(file_pattern)
    cmd = [
        "rg",
        "--json",
        f"--max-count={max_results}",
        *(f"--glob={pattern}" for pattern in file_patterns),
        "-i",
        f"--context={context_lines}",
    ]

    for excluded in config.EXCLUDED_DIRS:
        cmd.append(f"--glob=!{excluded}/")

    # Pass the user-supplied query with `-e` so a value beginning with "-"
    # (e.g. "--pre=/bin/sh", a ripgrep preprocessor flag that executes an
    # arbitrary program per searched file) is parsed as a SEARCH PATTERN, not
    # as a ripgrep option. Appending it bare here was an argv option-injection
    # that allowed remote code execution via the vault_search query argument.
    cmd += ["-e", _query_pattern(query), str(search_path)]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []

    # ripgrep streams one event per line: "begin", then "context" and "match" events,
    # then "end". A match's trailing context arrives after the match event, so the
    # block cannot be assembled while streaming: collect the lines rg emitted per file,
    # then cut each match's window out of them. Before this, every "context" event was
    # dropped and match_context held the bare matching line, while _search_python
    # returned the surrounding lines (#39).
    emitted: dict[str, dict[int, str]] = {}
    hits: dict[str, list[int]] = defaultdict(list)

    for line in result.stdout.splitlines():
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue

        if data.get("type") not in ("match", "context"):
            continue
        event = data["data"]
        line_number = event.get("line_number")
        # A hit in a binary file carries {"bytes": ...} and no usable line: skip it.
        line_text = event.get("lines", {}).get("text")
        if line_number is None or line_text is None:
            continue
        file_path = event["path"]["text"]
        # "\r\n" too: _search_python splits with str.splitlines, which drops both.
        emitted.setdefault(file_path, {})[line_number] = line_text.rstrip("\r\n")
        if data["type"] == "match":
            hits[file_path].append(line_number)

    by_file: dict[str, list[dict]] = {}

    for file_path, line_numbers in hits.items():
        try:
            rel_path = str(Path(file_path).relative_to(config.VAULT_PATH))
            # rg has already read the bytes. A refusal must discard its matches,
            # not fall back to the lines in the JSON events.
            resolve_vault_read_path(rel_path)
        except (ValueError, OSError):
            continue

        # The same window as _search_python's lines[i - n : i + n + 1]. Neighbours that
        # don't exist (start or end of the file) are left out, not padded.
        lines = emitted[file_path]
        by_file[rel_path] = [
            {
                "path": rel_path,
                "line_number": number,
                "match_context": "\n".join(
                    lines[n] for n in range(number - context_lines, number + context_lines + 1) if n in lines
                ),
            }
            for number in line_numbers
        ]

    return _share_results(by_file, max_results)


def _iter_vault_files(search_path: Path, file_pattern: list[str] | str):
    """Yield files under search_path, honoring EXCLUDED_DIRS and the glob pattern(s).

    search_path is a folder, or one file, which is yielded when it matches a pattern.

    file_pattern is one glob or several; a file matching any of them is yielded.

    Excluded and dot-prefixed directories are pruned without descending into
    them (a vault's .git can dwarf the vault itself), and symlinks are never
    followed -- the same rule resolve_vault_path enforces on reads, applied
    here so the walk cannot surface a name it would refuse to open.
    """
    import fnmatch
    import os

    file_patterns = [file_pattern] if isinstance(file_pattern, str) else list(file_pattern)

    def walk(directory):
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith(".") or entry.name in config.EXCLUDED_DIRS:
                continue
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                yield from walk(entry.path)
            elif entry.is_file(follow_symlinks=False) and any(
                fnmatch.fnmatch(entry.name, pattern) for pattern in file_patterns
            ):
                yield Path(entry.path)

    if search_path.is_file():
        if any(fnmatch.fnmatch(search_path.name, pattern) for pattern in file_patterns):
            yield search_path
        return

    yield from walk(search_path)


def _search_python(
    query: str,
    search_path: Path,
    file_pattern: list[str] | str,
    max_results: int,
    context_lines: int,
) -> list[dict]:
    """Fallback Python-based search. file_pattern: one glob or several (any match)."""
    pattern = re.compile(_query_pattern(query), re.IGNORECASE)
    by_file: dict[str, list[dict]] = {}

    for file_path in _iter_vault_files(search_path, file_pattern):
        try:
            rel_path = str(file_path.relative_to(config.VAULT_PATH))
            safe_path = resolve_vault_read_path(rel_path)
            content = safe_path.read_text(encoding="utf-8")
        except (ValueError, OSError):
            continue

        lines = content.splitlines()
        matches = []
        for i, line in enumerate(lines):
            if pattern.search(line):
                start = max(0, i - context_lines)
                end = min(len(lines), i + context_lines + 1)
                matches.append({
                    "path": rel_path,
                    "line_number": i + 1,
                    "match_context": "\n".join(lines[start:end]),
                })
                if len(matches) >= max_results:  # as ripgrep's --max-count, per file
                    break
        if matches:
            by_file[rel_path] = matches

    return _share_results(by_file, max_results)


def _search_filenames(
    query: str,
    search_path: Path,
    file_pattern: str,
    max_results: int,
) -> list[dict]:
    """Match the query against vault-relative file paths (case- and accent-insensitive)."""
    pattern = re.compile(_query_pattern(query), re.IGNORECASE)
    matches = []

    for file_path in _iter_vault_files(search_path, file_pattern):
        try:
            rel_path = str(file_path.relative_to(config.VAULT_PATH))
        except ValueError:
            continue

        if pattern.search(rel_path):
            matches.append({
                "path": rel_path,
                "line_number": None,
                "match_context": rel_path,
                "match_type": "filename",
            })

            if len(matches) >= max_results:
                break

    return matches


def _get_frontmatter_excerpt(file_path: Path, max_keys: int = 3) -> dict | None:
    """Read frontmatter from a file, returning first N key-value pairs."""
    try:
        rel_path = str(file_path.relative_to(config.VAULT_PATH))
        safe_path = resolve_vault_read_path(rel_path)
        content = safe_path.read_text(encoding="utf-8")
        post = frontmatter.loads(content)
        if not post.metadata:
            return None
        keys = list(post.metadata.keys())[:max_keys]
        return {k: post.metadata[k] for k in keys}
    except Exception:
        return None


def _search(
    query: str,
    path_prefix: str | None = None,
    file_pattern: str | None = None,
    max_results: int = 20,
    context_lines: int = 2,
) -> dict:
    """Search for text across vault file names and contents.

    file_pattern=None means the default. Contents: notes plus the patterns extensions
    registered (content_extractors.register_search_pattern). Names: notes only, because a
    registered pattern usually names a derivative of a vault file (an OCR sidecar,
    "scan.pdf.ocr.txt"), and matching those names would return a note and its sidecar
    for every name query. An explicit file_pattern is used as given for both.

    path_prefix is a folder or one file. In one file only the contents are searched: the
    caller already named it, so a name hit would say nothing.
    """
    if file_pattern is not None:
        content_patterns, name_pattern = [file_pattern], file_pattern
    else:
        content_patterns, name_pattern = default_search_patterns(), DEFAULT_SEARCH_PATTERN
    try:
        if path_prefix:
            search_path = resolve_vault_path(path_prefix)
        else:
            search_path = config.VAULT_PATH

        if search_path.is_file():
            resolve_vault_read_path(path_prefix)  # refuses what a read would refuse
            # Checked here, not left to the backends: ripgrep ignores --glob for a file
            # named on its command line. An error, since "no results" would read as
            # "searched, not found".
            if not any(_iter_vault_files(search_path, content_patterns)):
                return {"error": (
                    f"Not searched: {path_prefix} does not match {', '.join(content_patterns)}; "
                    "pass a file_pattern that matches it"
                )}
            name_candidates = []
        elif search_path.is_dir():
            name_candidates = _search_filenames(query, search_path, name_pattern, max_results)
        else:
            return {"error": f"Search path not found: {path_prefix}"}

        # Content matches keep a guaranteed share of the budget: a query that
        # is also a folder or date token can match many names, and those must
        # not starve the body hits clients relied on before name matching.
        content_budget = max_results - min(len(name_candidates), max_results // 2)
        if shutil.which("rg"):
            content_matches = _search_ripgrep(query, search_path, content_patterns, content_budget, context_lines)
        else:
            content_matches = _search_python(query, search_path, content_patterns, content_budget, context_lines)

        # Only content hits get the frontmatter excerpt. Name-only hits are
        # never read at all: the path locates the note, and reading it would
        # be both an unbounded cost and a disclosure the walk already refuses.
        excerpts = {
            path: _get_frontmatter_excerpt(config.VAULT_PATH / path)
            for path in {match["path"] for match in content_matches}
        }
        for match in content_matches:
            match["match_type"] = "content"
            match["frontmatter_excerpt"] = excerpts[match["path"]]

        # A file that also matched on content appears once, as the content
        # match (it carries the line and context). Budget content did not use
        # is backfilled with further name hits.
        content_paths = {match["path"] for match in content_matches}
        name_matches = [m for m in name_candidates if m["path"] not in content_paths]
        name_matches = name_matches[: max_results - len(content_matches)]

        matches = name_matches + content_matches

        truncated = len(matches) >= max_results

        return {
            "results": matches,
            "total_matches": len(matches),
            "truncated": truncated,
        }
    except ValueError as e:
        return {"error": str(e)}
    except Exception as e:
        logger.error(f"vault_search error: {e}")
        return {"error": str(e)}


def vault_search(
    query: str,
    path_prefix: str | None = None,
    file_pattern: str | None = None,
    max_results: int = 20,
    context_lines: int = 2,
) -> str:
    """Search for text across vault file names and contents (see _search)."""
    return dumps(_search(query, path_prefix, file_pattern, max_results, context_lines))


def vault_batch_search(
    queries: list[str],
    path_prefix: str | None = None,
    file_pattern: str | None = None,
    max_results_per_query: int = 5,
    context_lines: int = 2,
) -> str:
    """Run several searches in one call, each as vault_search would.

    A match an earlier query already returned is listed again by path and line only, with
    that query in "seen_in", so no context is sent twice.
    """
    first_seen: dict[tuple[str, int | None], str] = {}
    searches = []
    for query in dict.fromkeys(queries):
        answer = _search(query, path_prefix, file_pattern, max_results_per_query, context_lines)
        if "error" in answer:
            return dumps(answer)  # the path or the pattern, which every query shares
        for index, match in enumerate(answer["results"]):
            key = (match["path"], match["line_number"])
            if key in first_seen:
                answer["results"][index] = {
                    "path": match["path"],
                    "line_number": match["line_number"],
                    "match_type": match["match_type"],
                    "seen_in": first_seen[key],
                }
            else:
                first_seen[key] = query
        searches.append({"query": query, **answer})
    return dumps({"searches": searches})


def vault_search_frontmatter(
    field: str,
    value: str = "",
    match_type: str = "exact",
    path_prefix: str | None = None,
    max_results: int = 20,
) -> str:
    """Search vault files by frontmatter field values using the in-memory index."""
    from ..server import frontmatter_index

    try:
        results = frontmatter_index.search_by_field(
            field=field,
            value=value,
            match_type=match_type,
            path_prefix=path_prefix,
        )

        formatted = []
        for item in results[:max_results]:
            path = item["path"]
            fm = item["frontmatter"]
            title = fm.get("title", Path(path).stem)
            formatted.append({
                "path": path,
                "frontmatter": fm,
                "title": title,
            })

        truncated = len(results) > max_results

        return dumps({
            "results": formatted,
            "total": len(formatted),
            "truncated": truncated,
        })
    except Exception as e:
        logger.error(f"vault_search_frontmatter error: {e}")
        return dumps({"error": str(e)})
