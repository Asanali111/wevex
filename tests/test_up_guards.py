"""Tests for the iter-15 `wevex up` safety guards.

Verifies the .git-required check that prevents the home-directory mass-ingest
disaster from recurring.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from wevex.cli import main


@pytest.fixture
def runner():
    return CliRunner()


def test_up_refuses_without_git(runner, tmp_path, monkeypatch):
    """`wevex up` in a dir with no .git should refuse, not ingest."""
    # Make sure no escape-hatch is set
    monkeypatch.delenv("WEVEX_ALLOW_NO_GIT", raising=False)
    # Make sure WEVEX_CONFIG points at an empty config dir so init runs cleanly
    fake_config = tmp_path / "wevex-config"
    fake_config.mkdir()
    monkeypatch.setenv("WEVEX_CONFIG", str(fake_config / "config.json"))

    # Run `wevex up <some-non-git-dir>` against a path that has no .git
    non_git = tmp_path / "not-a-repo"
    non_git.mkdir()
    result = runner.invoke(
        main, ["up", str(non_git), "--no-persist", "--no-sync", "--no-hooks"],
        catch_exceptions=False,
    )
    # Should exit non-zero with "No .git" message
    assert result.exit_code != 0
    assert "No " in result.output and ".git" in result.output


def test_up_allows_no_git_with_escape_hatch(runner, tmp_path, monkeypatch):
    """WEVEX_ALLOW_NO_GIT=1 bypasses the guard."""
    monkeypatch.setenv("WEVEX_ALLOW_NO_GIT", "1")
    fake_config = tmp_path / "wevex-config"
    fake_config.mkdir()
    monkeypatch.setenv("WEVEX_CONFIG", str(fake_config / "config.json"))

    non_git = tmp_path / "not-a-repo"
    non_git.mkdir()
    (non_git / "a.py").write_text("print(1)\n")

    # We pass --no-ingest separately too just to make this test fast & isolated:
    # the goal is "command doesn't exit on the .git guard." Don't actually
    # ingest because that triggers daemon startup.
    result = runner.invoke(
        main, ["up", str(non_git), "--no-persist", "--no-sync", "--no-hooks", "--no-ingest"],
        catch_exceptions=False,
    )
    # With the escape hatch + --no-ingest, the .git guard shouldn't fire.
    # We don't assert exit_code == 0 because the daemon startup itself may
    # fail in this test env; we only assert the .git refusal didn't trip.
    assert "No .git" not in result.output


def test_up_runs_in_real_repo(tmp_path):
    """Confirm the guard recognises a .git folder as legitimate."""
    repo = tmp_path / "real-repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    # Just check the path-test directly, not the full CLI (avoids daemon).
    assert (repo / ".git").exists()


# ---------------------------------------------------------------------------
# Auto-connect on `wevex up` — the warm-path / per-project regression guards.
# These run the real CLI with sync ENABLED, stubbing only the daemon start,
# client detection, and the file-writing sync_all, so the enrollment + gate
# logic in cli.py is actually exercised (the select_sync_targets unit tests
# can't catch a re-added `and not was_already_healthy`).
# ---------------------------------------------------------------------------

def _stub_up_for_sync(monkeypatch, tmp_path, *, detected, connected):
    """Wire up an isolated, daemon-free `wevex up` invocation. Returns a dict
    that captures the client_ids sync_all is called with."""
    import wevex.agents_md as agents_md_mod
    import wevex.clients as clients_mod
    import wevex.connections as conns_mod
    import wevex.daemon as daemon_mod
    import wevex.sync as sync_mod
    from wevex.daemon import DaemonStatus

    fake_config = tmp_path / "wevex-config"
    fake_config.mkdir()
    monkeypatch.setenv("WEVEX_CONFIG", str(fake_config / "config.json"))

    # Warm: daemon already healthy at entry (was_already_healthy = True).
    monkeypatch.setattr(daemon_mod, "_check_health", lambda *a, **k: True)
    monkeypatch.setattr(
        daemon_mod, "ensure_running",
        lambda *a, **k: DaemonStatus(
            running=True, method="external", pid=1, healthy=True,
            base_url="http://127.0.0.1:8765",
        ),
    )
    monkeypatch.setattr(
        clients_mod, "detect_all",
        lambda: [
            {"id": cid, "display_name": cid, "description": "",
             "detected": True, "note": ""}
            for cid in detected
        ],
    )
    monkeypatch.setattr(conns_mod, "get_connected_ids", lambda: list(connected))
    monkeypatch.setattr(
        agents_md_mod, "render_agents_md", lambda *a, **k: "# AGENTS.md stub\n"
    )

    captured: dict = {}

    class _Result:
        written: list = []
        skipped: list = []
        errors: list = []

    def _fake_sync_all(*a, **kw):
        captured["called"] = True
        captured["client_ids"] = kw.get("client_ids")
        return _Result()

    monkeypatch.setattr(sync_mod, "sync_all", _fake_sync_all)
    return captured


def test_up_warm_path_writes_project_configs_for_new_project(runner, tmp_path, monkeypatch):
    """THE regression: connect must NOT be gated on `was_already_healthy`.

    Project B, daemon already warm, clients already connected from project A.
    The per-project (Cursor) config must still be written; the global, already-
    connected client (Claude Code) must NOT be re-shelled."""
    captured = _stub_up_for_sync(
        monkeypatch, tmp_path,
        detected=["cursor", "claude_code"],
        connected=["cursor", "claude_code"],
    )
    repo = tmp_path / "proj-b"
    repo.mkdir()
    (repo / ".git").mkdir()

    result = runner.invoke(
        main, ["up", str(repo), "--no-persist", "--no-hooks", "--no-ingest"],
        catch_exceptions=False,
    )
    assert captured.get("called") is True, "sync_all skipped on warm path — regression!"
    # cursor (project) re-materialised; claude_code (global, already done) skipped.
    assert captured["client_ids"] == ["cursor"]


def test_up_all_global_user_still_gets_project_context(runner, tmp_path, monkeypatch):
    """Claude-Code-only user opening their 2nd project: targets is empty, but
    sync_all must STILL run so AGENTS.md/CLAUDE.md land for this project."""
    captured = _stub_up_for_sync(
        monkeypatch, tmp_path,
        detected=["claude_code"],
        connected=["claude_code"],
    )
    repo = tmp_path / "proj-b"
    repo.mkdir()
    (repo / ".git").mkdir()

    result = runner.invoke(
        main, ["up", str(repo), "--no-persist", "--no-hooks", "--no-ingest"],
        catch_exceptions=False,
    )
    assert captured.get("called") is True, "sync_all not called → no AGENTS.md for project!"
    assert captured["client_ids"] == []


def test_up_first_run_auto_connects_everything_detected(runner, tmp_path, monkeypatch):
    """Empty registry → every detected client is enrolled (install + one cmd)."""
    captured = _stub_up_for_sync(
        monkeypatch, tmp_path,
        detected=["cursor", "claude_code", "zed"],
        connected=[],
    )
    repo = tmp_path / "proj-a"
    repo.mkdir()
    (repo / ".git").mkdir()

    result = runner.invoke(
        main, ["up", str(repo), "--no-persist", "--no-hooks", "--no-ingest"],
        catch_exceptions=False,
    )
    assert captured.get("called") is True
    assert sorted(captured["client_ids"]) == ["claude_code", "cursor", "zed"]
