"""What vault_search matches and in which order, on both backends, and vault_batch_search."""

import asyncio
import json
import shutil
import unicodedata

import pytest

from obsidian_vault_mcp import server
from obsidian_vault_mcp.tools import search as search_mod


@pytest.fixture(params=["ripgrep", "python"])
def backend(request, monkeypatch):
    if request.param == "ripgrep":
        if not shutil.which("rg"):
            pytest.skip("ripgrep not installed; the python backend covers this run")
    else:
        monkeypatch.setattr(search_mod.shutil, "which", lambda name: None)


@pytest.fixture
def notes(vault_dir):
    folder = vault_dir / "s"
    folder.mkdir()
    return folder


def call(tool, **arguments) -> dict:
    result = asyncio.run(server.mcp.call_tool(tool, arguments))
    return json.loads("".join(getattr(block, "text", "") for block in result.content))


def lines(query, **arguments) -> list:
    answer = call("vault_search", query=query, path_prefix="s", context_lines=0, **arguments)
    return [m["match_context"] for m in answer["results"] if m["match_type"] == "content"]


@pytest.mark.parametrize("query,expected", [
    ("nemesseg", ["nemesség", "NEMESSÉG", "nemesseg"]),
    ("nemesség", ["nemesség", "NEMESSÉG", "nemesseg"]),
    ("NEMESSÉG", ["nemesség", "NEMESSÉG", "nemesseg"]),
    ("kor", ["kor", "kór", "kör", "kőr"]),
    ("kör", ["kor", "kör"]),
    ("arvizturo", ["árvíztűrő"]),
])
def test_accents(notes, backend, query, expected):
    (notes / "n.md").write_text("nemesség\nNEMESSÉG\nnemesseg\nkor\nkór\nkör\nkőr\nárvíztűrő\n", encoding="utf-8")

    assert lines(query) == expected


@pytest.mark.parametrize("query", ["nemesseg", "nemesség", unicodedata.normalize("NFD", "nemesség")])
def test_decomposed_text_and_queries_match_too(notes, backend, query):
    text = unicodedata.normalize("NFD", "a nemesség itt")
    (notes / "n.md").write_text(text + "\n", encoding="utf-8")

    assert lines(query) == [text]


def test_accents_in_file_names(notes, backend):
    (notes / "Családfa.md").write_text("x\n", encoding="utf-8")

    assert [m["match_type"] for m in call("vault_search", query="csaladfa")["results"]] == ["filename"]


@pytest.mark.parametrize("query", ["**67.", "kör (2026-12-20", "a|b", "[[link]]", "x{2}", r"c:\new", "^q$", "a.c", "# 1-2 & ~"])
def test_the_query_is_literal(notes, backend, query):
    (notes / "n.md").write_text(f"see {query} here\nab abc xx q link 67\n", encoding="utf-8")

    assert lines(query) == [f"see {query} here"]


def test_the_longest_query_allowed_works(notes, backend):
    query = "aeiouszy" * 25
    (notes / "n.md").write_text(query + "\n", encoding="utf-8")

    assert lines(query) == [query]


def test_same_matches_in_the_same_order_every_time(notes, backend):
    for n in range(60):
        (notes / f"{n:02}.md").write_text("word\n" * (n % 4 + 1), encoding="utf-8")
    runs = [call("vault_search", query="word", path_prefix="s", max_results=50, context_lines=0) for _ in range(8)]

    assert all(run == runs[0] for run in runs)
    assert len(runs[0]["results"]) == 50


def test_a_long_note_cannot_take_every_place(notes, backend):
    (notes / "long.md").write_text("word\n" * 500, encoding="utf-8")
    (notes / "a.md").write_text("word\n", encoding="utf-8")
    (notes / "z.md").write_text("word\nword\n", encoding="utf-8")
    found = call("vault_search", query="word", path_prefix="s", max_results=10)["results"]

    assert [(m["path"], m["line_number"]) for m in found] == [
        *(("s/long.md", n) for n in range(1, 8)), ("s/z.md", 1), ("s/z.md", 2), ("s/a.md", 1)]


def test_both_backends_agree(notes, monkeypatch):
    if not shutil.which("rg"):
        pytest.skip("ripgrep not installed")
    for n in range(20):
        (notes / f"{n}.md").write_text("Szöveg\nszoveg\nmás\n" * (n % 5 + 1), encoding="utf-8")
    arguments = {"query": "szoveg", "max_results": 30}
    with_rg = call("vault_search", **arguments)
    monkeypatch.setattr(search_mod.shutil, "which", lambda name: None)

    assert call("vault_search", **arguments) == with_rg


def test_batch_runs_each_query_and_sends_a_repeat_without_context(notes, backend):
    (notes / "n.md").write_text("Mile Ferenc\nnemesség\n", encoding="utf-8")
    answer = call("vault_batch_search", queries=["mile", "ferenc", "nincs", "mile"], path_prefix="s")
    first, second, third = answer["searches"]

    assert first["query"] == "mile" and first["results"][0]["match_context"] == "Mile Ferenc\nnemesség"
    assert second["results"] == [{"path": "s/n.md", "line_number": 1, "match_type": "content", "seen_in": "mile"}]
    assert third["results"] == [] and third["total_matches"] == 0


def test_batch_limits_results_per_query(notes, backend):
    (notes / "n.md").write_text("aa\nbb\n" * 20, encoding="utf-8")
    answer = call("vault_batch_search", queries=["aa", "bb"], path_prefix="s", max_results_per_query=3)

    assert [len(s["results"]) for s in answer["searches"]] == [3, 3]


@pytest.mark.parametrize("path", ["../x", "s/gone.md"])
def test_batch_reports_a_bad_path_once(notes, backend, path):
    answer = call("vault_batch_search", queries=["a", "b"], path_prefix=path)

    assert list(answer) == ["error"]


@pytest.mark.parametrize("queries", [[], ["x"] * 11, [""], ["x" * 201]])
def test_batch_refuses_bad_input(queries):
    with pytest.raises(Exception, match="validation error"):
        call("vault_batch_search", queries=queries)
