"""Tests for the guarded launcher, against the real vault functions."""

import json

import pytest


@pytest.fixture
def env(tmp_path, monkeypatch):
    vault_dir = tmp_path / "vault"
    (vault_dir / "_meta" / "memory").mkdir(parents=True)
    (vault_dir / "_meta" / "templates").mkdir(parents=True)
    (vault_dir / "00-inbox").mkdir()
    for rel in ("_meta/memory/index.md", "_meta/templates/adr.md", "_meta/AGENTS.md",
                "SCHEMA.md", "log.md", "00-inbox/a.md"):
        (vault_dir / rel).write_text("x\n")
    from obsidian_vault_mcp import config
    monkeypatch.setattr(config, "VAULT_PATH", vault_dir.resolve())
    from obsidian_vault_mcp import guarded as gs, vault
    from obsidian_vault_mcp.tools import manage
    # install_guard() patches module globals; restore them so other test files run unguarded.
    saved = [(m, n, getattr(m, n)) for m, n in (
        (vault, "_place_atomic"), (vault, "check_move"), (vault, "delete_path"),
        (manage, "check_move"), (manage, "delete_path"))]
    gs.install_guard()
    yield gs, vault, manage, vault_dir
    for module, name, original in saved:
        setattr(module, name, original)
    del vault._guard_installed


@pytest.mark.parametrize("path", ["_meta/memory/index.md", "_meta/memory/new.md", "_meta/templates/x.md",
                                  "_meta/AGENTS.md", "SCHEMA.md", "_meta/memory", "_meta/MEMORY-PROTOCOL.md", "_meta/new.md"])
def test_protected_writes_refused(env, path):
    gs, vault, _, vault_dir = env
    with pytest.raises(gs.ProtectedPathError):
        vault.write_file_atomic(path, "hacked\n")
    if (vault_dir / path).is_file():
        assert (vault_dir / path).read_text() == "x\n"


@pytest.mark.parametrize("path", ["00-inbox/new.md", "log.md", "index.md", "30-projects/p.md",
                                  "00-inbox/_meta/x.md", "meta/x.md"])
def test_unprotected_writes_allowed(env, path):
    _, vault, _, vault_dir = env
    vault.write_file_atomic(path, "ok\n")
    assert (vault_dir / path).read_text() == "ok\n"


def test_move_into_or_out_of_protected_refused(env):
    gs, vault, manage, vault_dir = env
    with pytest.raises(gs.ProtectedPathError):
        vault.move_path("00-inbox/a.md", "_meta/memory/a.md")
    with pytest.raises(gs.ProtectedPathError):
        vault.move_path("SCHEMA.md", "00-inbox/schema.md")
    with pytest.raises(gs.ProtectedPathError):
        manage.check_move("_meta", "meta2")  # ancestor of protected paths
    assert (vault_dir / "SCHEMA.md").exists()


def test_delete_refused_and_allowed(env):
    gs, vault, manage, vault_dir = env
    with pytest.raises(gs.ProtectedPathError):
        manage.delete_path("_meta/AGENTS.md")
    with pytest.raises(gs.ProtectedPathError):
        vault.delete_path("_meta/memory/index.md")
    manage.delete_path("00-inbox/a.md")
    assert not (vault_dir / "00-inbox" / "a.md").exists()
    assert (vault_dir / ".trash" / "a.md").exists()


def test_traversal_still_refused_upstream(env):
    _, vault, _, _ = env
    with pytest.raises(ValueError):
        vault.write_file_atomic("../escape.md", "x")
    with pytest.raises(ValueError):
        vault.write_file_atomic(".obsidian/app.json", "x")


def test_tool_level_write_returns_error(env):
    """The MCP tool layer turns the refusal into an error result, not a crash."""
    _, _, _, vault_dir = env
    from obsidian_vault_mcp.tools import write as write_tools
    out = write_tools.vault_write("SCHEMA.md", "hacked\n") if hasattr(write_tools, "vault_write") else None
    if out is None:
        pytest.skip("vault_write signature differs; covered by the HTTP smoke test")
    assert "error" in json.loads(out)
    assert (vault_dir / "SCHEMA.md").read_text() == "x\n"
