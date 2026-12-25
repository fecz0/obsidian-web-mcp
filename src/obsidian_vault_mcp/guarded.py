"""Guarded launcher: the stock server with write-protected vault paths.

The server has no per-directory write permissions. Every mutation it makes goes through
three functions in ``obsidian_vault_mcp.vault``: ``_place_atomic`` (all writes, edits,
appends, frontmatter updates, link rewrites, uploads), ``check_move`` (moves, also their
dry runs) and ``delete_path`` (soft delete). This launcher wraps those three so a protected
path is refused before anything touches the disk, then starts the stock server:

    python -m obsidian_vault_mcp.guarded      (or the vault-mcp-guarded script)

VAULT_PROTECTED_PATHS lists the paths, comma-separated; a trailing "/" means a whole
directory. The default is "_meta/,SCHEMA.md". Reads are unaffected. Moving or deleting a
directory that CONTAINS a protected path is refused too.
"""
from __future__ import annotations

import functools
import os

from . import config, vault
from .tools import manage

DEFAULT_PROTECTED = "_meta/,SCHEMA.md"
PROTECTED = tuple(p.strip() for p in os.environ.get("VAULT_PROTECTED_PATHS", DEFAULT_PROTECTED).split(",")
                  if p.strip())


class ProtectedPathError(ValueError):
    pass


def _relative(path: str) -> str:
    resolved = vault.resolve_vault_path(path)  # keeps the upstream traversal/dotfile checks
    return resolved.relative_to(config.VAULT_PATH).as_posix()


def is_protected(path: str) -> bool:
    rel = _relative(path)
    if rel in ("", "."):
        return True
    for entry in PROTECTED:
        target = entry.rstrip("/")
        if rel == target:
            return True
        if entry.endswith("/") and rel.startswith(target + "/"):
            return True
        if target.startswith(rel + "/"):  # an ancestor of a protected path
            return True
    return False


def deny(path: str) -> None:
    if is_protected(path):
        raise ProtectedPathError(
            f"Write-protected path: {path} -- read-only for agents")


def install_guard() -> None:
    if getattr(vault, "_guard_installed", False):
        return
    orig_place = vault._place_atomic
    orig_check_move = vault.check_move
    orig_delete = vault.delete_path

    @functools.wraps(orig_place)
    def place(relative_path, *args, **kwargs):
        deny(relative_path)
        return orig_place(relative_path, *args, **kwargs)

    @functools.wraps(orig_check_move)
    def check_move(source, destination, *args, **kwargs):
        deny(source)
        deny(destination)
        return orig_check_move(source, destination, *args, **kwargs)

    @functools.wraps(orig_delete)
    def delete_path(relative_path, *args, **kwargs):
        deny(relative_path)
        return orig_delete(relative_path, *args, **kwargs)

    vault._place_atomic = place          # write_* look it up as a module global
    vault.check_move = check_move        # move_path looks it up as a module global
    vault.delete_path = delete_path
    manage.check_move = check_move       # manage imported these by name
    manage.delete_path = delete_path
    vault._guard_installed = True


def main() -> None:
    install_guard()
    from .server import serve
    serve()


if __name__ == "__main__":
    main()
