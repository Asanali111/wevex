"""Client config sync — orchestrator over ``wevex.clients``.

``wevex sync`` writes per-client MCP configs and, optionally, the universal
AGENTS.md / CLAUDE.md fallback. The actual per-client logic lives in
``wevex.clients`` so the connect/disconnect surfaces stay symmetric.

By default, ``sync_all`` writes only for clients that the user has marked
connected (via ``wevex connect`` → ``connections.json``). Pass
``client_ids=[...]`` to override (used internally by ``wevex connect``
itself, before the registry is updated).
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from . import clients as clients_mod
from . import connections as conns

logger = logging.getLogger("wevex.sync")


class SyncResult:
    """Tracks what was written and what was skipped."""

    def __init__(self) -> None:
        self.written: list[str] = []
        self.skipped: list[str] = []
        self.errors: list[str] = []

    def ok(self, label: str, path: str) -> None:
        self.written.append(f"{label}: {path}")

    def skip(self, label: str, reason: str) -> None:
        self.skipped.append(f"{label}: {reason}")

    def err(self, label: str, msg: str) -> None:
        self.errors.append(f"{label}: {msg}")


def sync_all(
    daemon_url: str,
    bearer_token: str,
    scope_handle: str,
    repo_path: Optional[Path] = None,
    agents_md_content: Optional[str] = None,
    client_ids: Optional[list[str]] = None,
) -> SyncResult:
    """Write MCP configs for the requested clients and the universal fallback.

    Parameters
    ----------
    daemon_url:
        Base URL of the Wevex daemon, e.g. "http://127.0.0.1:8765".
    bearer_token:
        Token for the daemon's Authorization: Bearer header.
    scope_handle:
        The project scope handle (written into AGENTS.md and some configs).
    repo_path:
        If provided, write AGENTS.md / CLAUDE.md / .cursor/mcp.json etc.
        relative to this directory.  Defaults to cwd.
    agents_md_content:
        Pre-rendered AGENTS.md content. If None, AGENTS.md is not written.
    client_ids:
        Explicit list of client IDs to sync. If None, syncs every client the
        user has previously connected via ``wevex connect``.
    """
    mcp_url = f"{daemon_url}/mcp"
    repo = repo_path or Path.cwd()
    result = SyncResult()

    if client_ids is None:
        client_ids = conns.get_connected_ids()

    # Project-scoped configs embed the bearer token in plaintext and live
    # INSIDE the repo, so we must keep them out of git. Collect their repo-
    # relative paths as we write them, then add them to .git/info/exclude.
    secrets_in_repo: list[str] = []

    for cid in client_ids:
        client = clients_mod.get_client(cid)
        if client is None:
            result.skip(cid, "unknown client id")
            continue
        try:
            paths = client.connect(mcp_url, bearer_token, scope_handle, repo)
            for p in paths:
                result.ok(client.display_name, p)
            conns.mark_connected(cid, paths)
            if client.config_scope == "project":
                for p in paths:
                    try:
                        rel = Path(p).relative_to(repo)
                    except ValueError:
                        continue  # path outside the repo — not a commit risk
                    secrets_in_repo.append(str(rel))
        except Exception as e:
            result.err(client.display_name, str(e))

    # ---- protect token-bearing configs from `git commit` ----
    if secrets_in_repo:
        _exclude_from_git(repo, secrets_in_repo, result)

    # ---- AGENTS.md (universal) ----
    # AGENTS.md / CLAUDE.md carry NO secret (endpoint URL + instructions only),
    # so they are intentionally committable and NOT excluded.
    if agents_md_content:
        _write_agents_md(repo, agents_md_content, result)

    # ---- CLAUDE.md shim (universal) ----
    _write_claude_md(repo, result)

    return result


# Marker for the Wevex-managed block in .git/info/exclude. Stable string so the
# block is found + extended in place rather than re-appended on every sync.
_GIT_EXCLUDE_MARKER = (
    "# --- Wevex (auto) --- client MCP configs embed a bearer token; never commit"
)


def _exclude_from_git(repo: Path, rel_paths: list[str], result: SyncResult) -> None:
    """Add ``rel_paths`` to ``.git/info/exclude`` so token-bearing client
    configs can't be accidentally committed.

    Uses ``.git/info/exclude`` (local + untracked) rather than ``.gitignore``
    on purpose: it protects the user without modifying a tracked file they may
    share with their team. Idempotent — paths already present are not
    duplicated.

    Only handles a regular repo where ``.git`` is a directory. For worktrees /
    submodules (``.git`` is a gitfile pointing elsewhere) we skip rather than
    risk writing to the wrong location; the token is still on disk locally,
    just not auto-excluded. Surfaced as a skip so it's visible, not silent.
    """
    git_dir = repo / ".git"
    if not git_dir.is_dir():
        result.skip(
            "git-exclude",
            "worktree/submodule .git is not a directory — add these to "
            f".gitignore manually: {', '.join(sorted(set(rel_paths)))}",
        )
        return

    exclude_file = git_dir / "info" / "exclude"
    existing = exclude_file.read_text() if exclude_file.exists() else ""
    present = set(existing.splitlines())

    to_add = [p for p in dict.fromkeys(rel_paths) if p not in present]
    if not to_add:
        return  # everything already excluded — idempotent no-op

    block: list[str] = []
    if _GIT_EXCLUDE_MARKER not in present:
        block.append(_GIT_EXCLUDE_MARKER)
    block.extend(to_add)

    new_content = existing
    if new_content and not new_content.endswith("\n"):
        new_content += "\n"
    new_content += "\n".join(block) + "\n"

    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    exclude_file.write_text(new_content)
    result.ok("git-exclude", str(exclude_file))


def disconnect_client(client_id: str) -> list[str]:
    """Remove ``client_id`` from the registry and clean its config files.

    Returns the list of paths that were modified or removed.
    """
    client = clients_mod.get_client(client_id)
    if client is None:
        raise ValueError(f"Unknown client: {client_id}")

    recorded = conns.get_paths(client_id)
    modified = client.disconnect(recorded_paths=recorded)
    conns.mark_disconnected(client_id)
    return modified


# ---------------------------------------------------------------------------
# Universal fallback files (not tied to any single client)
# ---------------------------------------------------------------------------

def _write_agents_md(repo: Path, content: str, result: SyncResult) -> None:
    path = repo / "AGENTS.md"
    try:
        with open(path, "w") as f:
            f.write(content)
        result.ok("AGENTS.md", str(path))
    except Exception as e:
        result.err("AGENTS.md", str(e))


def _write_claude_md(repo: Path, result: SyncResult) -> None:
    path = repo / "CLAUDE.md"
    try:
        if path.exists():
            existing = path.read_text().strip()
            if existing not in ("@AGENTS.md", "@AGENTS.md\n"):
                result.skip("CLAUDE.md", "exists with non-shim content — not overwriting")
                return
        with open(path, "w") as f:
            f.write("@AGENTS.md\n")
        result.ok("CLAUDE.md", str(path))
    except Exception as e:
        result.err("CLAUDE.md", str(e))
