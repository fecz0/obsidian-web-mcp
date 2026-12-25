"""vault_search with a file as path_prefix: searches that file's contents, on both backends."""

import asyncio
import json
import os
import shutil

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
    folder = vault_dir / "p"
    folder.mkdir()
    (folder / "big.md").write_text("---\ntype: x\n---\na\nMile Ferenc\nb\nMILE Anna\n", encoding="utf-8")
    (folder / "other.md").write_text("Mile elsewhere\n", encoding="utf-8")
    (folder / "board.canvas").write_text('{"nodes": [], "x": "Mile"}\n', encoding="utf-8")
    return folder


def search(**arguments) -> dict:
    result = asyncio.run(server.mcp.call_tool("vault_search", arguments))
    return json.loads("".join(getattr(block, "text", "") for block in result.content))


def test_only_the_named_file_is_searched(notes, backend):
    answer = search(query="mile", path_prefix="p/big.md", context_lines=1)

    assert [(m["path"], m["line_number"]) for m in answer["results"]] == [("p/big.md", 5), ("p/big.md", 7)]
    assert answer["results"][0]["match_context"] == "a\nMile Ferenc\nb"
    assert answer["results"][0]["frontmatter_excerpt"] == {"type": "x"}


def test_a_query_in_the_files_own_name_gives_no_name_hit(notes, backend):
    assert search(query="big", path_prefix="p/big.md")["results"] == []


def test_max_results_applies_within_the_file(notes, backend):
    answer = search(query="mile", path_prefix="p/big.md", max_results=1)

    assert len(answer["results"]) == 1 and answer["truncated"] is True


def test_a_file_outside_the_patterns_is_an_error_until_asked_for(notes, backend):
    refused = search(query="mile", path_prefix="p/board.canvas")
    asked = search(query="mile", path_prefix="p/board.canvas", file_pattern="*.canvas")

    assert "file_pattern" in refused["error"]
    assert [m["path"] for m in asked["results"]] == ["p/board.canvas"]


def test_a_missing_path_says_not_found(notes, backend):
    assert search(query="mile", path_prefix="p/gone.md")["error"] == "Search path not found: p/gone.md"


@pytest.mark.parametrize("path", ["../outside.md", ".obsidian/app.json", ".git/config"])
def test_paths_a_read_refuses_stay_refused(notes, backend, path):
    (notes.parent.parent / "outside.md").write_text("Mile secret\n", encoding="utf-8")
    answer = search(query="mile", path_prefix=path)

    assert "error" in answer and "results" not in answer


@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_links_to_outside_files_stay_refused(notes, backend, link):
    outside = notes.parent.parent / "outside.md"
    outside.write_text("Mile secret\n", encoding="utf-8")
    link(outside, notes / "link.md")
    answer = search(query="mile", path_prefix="p/link.md")

    assert "error" in answer and "secret" not in json.dumps(answer)
