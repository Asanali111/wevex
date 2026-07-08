"""LLM client adapters — detect, connect, disconnect.

Each supported coding LLM has a ``BaseClient`` subclass that knows three
things:

  detect()      — is this client installed on this machine?
  connect()     — write the config files needed to point the client at Wevex
  disconnect()  — surgically remove Wevex's blocks from those config files

``ALL_CLIENTS`` is the registry — extending it by appending a new subclass is
the only step needed to support a new tool.

Why a separate module from ``sync.py``?
  ``sync.py`` was the original "blast everything to disk" routine. ``clients``
  splits the concerns: detection (so we can show the user what's installed),
  surgical disconnect (so we can cleanly remove individual clients), and per-
  client config logic (so adding the next tool is one class, not a sed pass).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

import yaml

from . import paths as _paths

logger = logging.getLogger("wevex.clients")


def _is_windows() -> bool:
    return sys.platform.startswith("win") or os.name == "nt"


def _is_macos() -> bool:
    return sys.platform == "darwin"


def _appdata_dir(name: str) -> Optional[Path]:
    """Return ``%APPDATA%\\name`` on Windows, else None.

    Used by clients (opencode, …) that follow XDG on POSIX but live under
    Roaming AppData on Windows.
    """
    if not _is_windows():
        return None
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    return base / name


def _localappdata_dir(name: str) -> Optional[Path]:
    """Return ``%LOCALAPPDATA%\\name`` on Windows, else None.

    Most Windows GUI apps install themselves under LocalAppData (Cursor,
    VS Code's user install). Detection-only — not used as a config target.
    """
    if not _is_windows():
        return None
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / name
    return Path.home() / "AppData" / "Local" / name


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _write_json(path: Path, data: dict) -> None:
    # These client configs embed the daemon bearer token (Authorization
    # header). Write owner-only + atomically so the credential is never
    # world-readable on a shared host and a crash can't truncate the user's
    # settings file.
    _paths.atomic_write_text(
        path, json.dumps(data, indent=2) + "\n", secret=True, restrict_parent=False,
    )


def _read_json_or_raise(path: Path, label: str) -> dict:
    """Like ``_read_json`` but RAISES on a present-but-unparseable file instead
    of silently returning ``{}``.

    ``_read_json`` swallows ``JSONDecodeError`` and returns ``{}``; a caller
    that then writes would *overwrite* the user's existing config. That is
    catastrophic for shared/global files we don't own outright — Cline's
    ``cline_mcp_settings.json`` (which holds every project's MCP servers; cf.
    cline/cline#9663 where an installer deleted it) and Zed's ``settings.json``
    (JSONC — comments make strict parsing fail on a perfectly valid file).
    For those, refusing to write is the safe failure."""
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"{label} config at {path} is not valid JSON ({e}); refusing to "
            f"overwrite it. Fix or remove the file, then reconnect."
        ) from e
    return data if isinstance(data, dict) else {}


def _delete_if_empty_or_orphan(path: Path, key_chain: list[str]) -> bool:
    """If a JSON file's mcpServers (or other root) is empty after removing wevex,
    leave the file but with empty containers — never delete user files."""
    return False  # placeholder; we never auto-delete


def _detect_path(*candidates: Path) -> tuple[bool, str]:
    """True if any candidate path exists."""
    for p in candidates:
        if p.exists():
            return True, f"found {p}"
    return False, "no install paths present"


def _detect_binary(*names: str) -> tuple[bool, str]:
    for n in names:
        if shutil.which(n):
            return True, f"binary {n!r} on PATH"
    return False, "no matching binary on PATH"


def _detect_any(*results: tuple[bool, str]) -> tuple[bool, str]:
    """OR-combine detect results."""
    found = [r for r in results if r[0]]
    if found:
        return True, found[0][1]
    return False, "; ".join(r[1] for r in results)


def _write_hermes_env_key(env_path: Path, key: str, value: str) -> None:
    """Write or update KEY=VALUE in a ~/.hermes/.env file."""
    lines = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines(keepends=True)
    found = False
    for i, line in enumerate(lines):
        if line.strip().startswith(f"{key}="):
            lines[i] = f"{key}={value}\n"
            found = True
            break
    if not found:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(f"{key}={value}\n")
    # Holds MCP_WEVEX_API_KEY (the bearer token) — owner-only + atomic.
    _paths.atomic_write_text(env_path, "".join(lines), secret=True, restrict_parent=False)


# ---------------------------------------------------------------------------
# BaseClient
# ---------------------------------------------------------------------------

class BaseClient:
    id: str = ""
    display_name: str = ""
    description: str = ""
    # Where this client's MCP config lives:
    #   "project" — written into the repo (.cursor/mcp.json, .zed/settings.json,
    #               …). Must be re-materialised in every project. Cheap write.
    #   "global"  — written once per machine (~/.gemini/…, `claude mcp add`,
    #               Cline's globalStorage, …). Re-running connect re-shells the
    #               same global config, so `wevex up` only syncs these when
    #               newly enrolled (preserves the iter-28 warm-path optimisation).
    config_scope: str = "project"

    # Subclasses override
    def detect(self) -> tuple[bool, str]:
        raise NotImplementedError

    def connect(
        self,
        mcp_url: str,
        bearer_token: str,
        scope_handle: str,
        repo: Path,
    ) -> list[str]:
        """Write config(s); return list of paths written."""
        raise NotImplementedError

    def disconnect(self, recorded_paths: Optional[list[str]] = None) -> list[str]:
        """Remove wevex from this client's config; return list of paths
        modified or cleaned. ``recorded_paths`` is the list captured at
        connect-time (from the connections registry); subclasses use it as
        a hint but should also defensively check default locations."""
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------

class ClaudeCodeClient(BaseClient):
    id = "claude_code"
    display_name = "Claude Code"
    description = "Anthropic's official CLI"
    config_scope = "global"  # `claude mcp add` registers machine-wide

    def detect(self) -> tuple[bool, str]:
        return _detect_any(
            _detect_binary("claude"),
            _detect_path(Path.home() / ".claude"),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        if not shutil.which("claude"):
            raise RuntimeError("claude binary not found in PATH")
        env = os.environ.copy()
        # If an old (header-less) entry exists, remove it first so the add
        # below doesn't no-op into the broken state. Idempotent.
        subprocess.run(
            ["claude", "mcp", "remove", "wevex"],
            capture_output=True, text=True, timeout=15, env=env,
        )
        # Iter 16 fix: pass the bearer token via --header so Claude Code's
        # MCP client can authenticate against /mcp. Without this the entry
        # registers but every initialize returns 401 — exactly the "Failed
        # to connect" the user was seeing in `claude mcp list`.
        out = subprocess.run(
            [
                "claude", "mcp", "add", "wevex", mcp_url,
                "--transport", "http",
                "--header", f"Authorization: Bearer {bearer_token}",
            ],
            capture_output=True, text=True, timeout=15, env=env,
        )
        if out.returncode != 0:
            txt = (out.stdout + out.stderr).lower()
            if "already" not in txt:
                raise RuntimeError(out.stderr.strip() or out.stdout.strip())
        # Claude stores MCPs in its own settings; we record a logical marker
        return [f"claude:mcp:wevex@{mcp_url}"]

    def disconnect(self, recorded_paths=None) -> list[str]:
        if not shutil.which("claude"):
            return []
        try:
            subprocess.run(
                ["claude", "mcp", "remove", "wevex"],
                capture_output=True, text=True, timeout=15,
            )
        except Exception:
            pass
        return ["claude:mcp:wevex"]


# ---------------------------------------------------------------------------
# Cursor
# ---------------------------------------------------------------------------

class CursorClient(BaseClient):
    id = "cursor"
    display_name = "Cursor"
    description = "AI-first IDE (Cursor.app)"

    def detect(self) -> tuple[bool, str]:
        candidates = [Path.home() / ".cursor"]
        # macOS — Cursor.app bundle in /Applications. Always-present
        # on POSIX, must not be probed on Windows where Path("/Applications/…")
        # resolves to "C:\Applications\…" and silently always-misses.
        if _is_macos():
            candidates.append(Path("/Applications/Cursor.app"))
        # Windows — Cursor's user install lands in %LOCALAPPDATA%\Programs\cursor.
        win_install = _localappdata_dir("Programs") and _localappdata_dir("Programs") / "cursor"
        if win_install is not None:
            candidates.append(win_install)
        return _detect_any(
            _detect_binary("cursor"),
            _detect_path(*candidates),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        path = repo / ".cursor" / "mcp.json"
        data = _read_json(path)
        data.setdefault("mcpServers", {})
        data["mcpServers"]["wevex"] = {
            "url": mcp_url,
            "type": "http",
            "headers": {"Authorization": f"Bearer {bearer_token}"},
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["mcpServers"],
            default_paths=[Path.cwd() / ".cursor" / "mcp.json"],
        )


# ---------------------------------------------------------------------------
# VS Code / GitHub Copilot
# ---------------------------------------------------------------------------

class VsCodeClient(BaseClient):
    id = "vscode"
    display_name = "VS Code / Copilot"
    description = "Visual Studio Code with GitHub Copilot Chat"

    def detect(self) -> tuple[bool, str]:
        candidates = [Path.home() / ".vscode"]
        if _is_macos():
            candidates.append(Path("/Applications/Visual Studio Code.app"))
        # Windows — system install at %ProgramFiles%\Microsoft VS Code,
        # user install at %LOCALAPPDATA%\Programs\Microsoft VS Code.
        if _is_windows():
            for base_env in ("ProgramFiles", "ProgramFiles(x86)"):
                base = os.environ.get(base_env)
                if base:
                    candidates.append(Path(base) / "Microsoft VS Code")
            user_install = _localappdata_dir("Programs")
            if user_install is not None:
                candidates.append(user_install / "Microsoft VS Code")
        return _detect_any(
            _detect_binary("code"),
            _detect_path(*candidates),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        path = repo / ".vscode" / "mcp.json"
        data = _read_json(path)
        data.setdefault("mcpServers", {})
        data["mcpServers"]["wevex"] = {
            "url": mcp_url,
            "type": "http",
            "headers": {"Authorization": f"Bearer {bearer_token}"},
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["mcpServers"],
            default_paths=[Path.cwd() / ".vscode" / "mcp.json"],
        )


# ---------------------------------------------------------------------------
# Gemini CLI
# ---------------------------------------------------------------------------

class GeminiCLIClient(BaseClient):
    id = "gemini_cli"
    display_name = "Gemini CLI"
    description = "Google's command-line Gemini agent"
    config_scope = "global"  # ~/.gemini/settings.json

    def detect(self) -> tuple[bool, str]:
        # Do not match Antigravity's nested ~/.gemini/antigravity dir alone.
        gemini_settings = Path.home() / ".gemini" / "settings.json"
        return _detect_any(
            _detect_binary("gemini"),
            _detect_path(gemini_settings),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        path = Path.home() / ".gemini" / "settings.json"
        data = _read_json(path)
        data.setdefault("mcpServers", {})
        # Gemini CLI's schema (settings.json) does NOT accept a "transport"
        # key under mcpServers — it infers HTTP vs stdio from the presence
        # of "url"/"httpUrl" vs "command". Including "transport" makes
        # Gemini CLI print a red "Unrecognized key(s)" warning at startup
        # even though the connection still works. Keep this object to the
        # documented keys only: url + headers.
        # See: https://geminicli.com/docs/reference/configuration/
        data["mcpServers"]["wevex"] = {
            "url": mcp_url,
            "headers": {"Authorization": f"Bearer {bearer_token}"},
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["mcpServers"],
            default_paths=[Path.home() / ".gemini" / "settings.json"],
        )


# ---------------------------------------------------------------------------
# Antigravity
# ---------------------------------------------------------------------------

class AntigravityClient(BaseClient):
    id = "antigravity"
    display_name = "Antigravity"
    description = "Google's Antigravity (Electron-based agent IDE)"
    config_scope = "global"  # ~/.gemini/antigravity/mcp_config.json

    def detect(self) -> tuple[bool, str]:
        # Only the per-user config dir is a reliable signal — having
        # /Applications/Antigravity.app present without ever launching the
        # app would be a false positive.
        ag_dir = Path.home() / ".gemini" / "antigravity"
        return _detect_path(ag_dir)

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        ag_dir = Path.home() / ".gemini" / "antigravity"
        ag_dir.mkdir(parents=True, exist_ok=True)
        path = ag_dir / "mcp_config.json"
        # Defensive: if existing file is corrupt JSON, back it up before
        # overwriting so the user's prior content isn't silently lost.
        if path.exists():
            try:
                with open(path) as f:
                    json.load(f)
            except (json.JSONDecodeError, OSError):
                backup = path.with_suffix(".json.bak")
                path.rename(backup)
        data = _read_json(path)

        servers = data.setdefault("mcpServers", {})
        # Drop legacy company-brain entry from before the pivot
        servers.pop("company-brain", None)

        servers["wevex"] = {
            "serverUrl": mcp_url,
            "headers": {"Authorization": f"Bearer {bearer_token}"},
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["mcpServers"],
            default_paths=[
                Path.home() / ".gemini" / "antigravity" / "mcp_config.json",
            ],
        )


# ---------------------------------------------------------------------------
# opencode
# ---------------------------------------------------------------------------

def _opencode_config_dir() -> Path:
    """opencode's config dir is XDG on POSIX, %APPDATA%\\opencode on Windows.

    Mirrors the upstream opencode behaviour — writing to ``~/.config/opencode``
    on Windows would land in a folder opencode doesn't read, so the daemon
    would still work but Wevex wouldn't actually be wired up.
    """
    win = _appdata_dir("opencode")
    if win is not None:
        return win
    return Path.home() / ".config" / "opencode"


class OpenCodeClient(BaseClient):
    id = "opencode"
    display_name = "opencode"
    description = "Open-source TUI for AI coding agents"
    config_scope = "global"  # ~/.config/opencode/config.json

    def detect(self) -> tuple[bool, str]:
        return _detect_any(
            _detect_binary("opencode"),
            _detect_path(_opencode_config_dir()),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        oc_dir = _opencode_config_dir()
        oc_dir.mkdir(parents=True, exist_ok=True)
        path = oc_dir / "config.json"
        data = _read_json(path)
        data.setdefault("mcp", {}).setdefault("servers", {})
        # opencode's MCP schema infers transport from the presence of `url` vs
        # `command` keys (same shape as the Gemini CLI fix in iter 18.1) — don't
        # write a separate `transport` field.
        data["mcp"]["servers"]["wevex"] = {
            "url": mcp_url,
            "headers": {"Authorization": f"Bearer {bearer_token}"},
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["mcp", "servers"],
            default_paths=[_opencode_config_dir() / "config.json"],
        )


# ---------------------------------------------------------------------------
# Codex CLI
# ---------------------------------------------------------------------------

class CodexClient(BaseClient):
    id = "codex"
    display_name = "Codex CLI"
    description = "OpenAI Codex CLI / ChatGPT Desktop config"

    def detect(self) -> tuple[bool, str]:
        return _detect_any(
            _detect_binary("codex"),
            _detect_path(Path.home() / ".codex"),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        codex_dir = repo / ".codex"
        codex_dir.mkdir(parents=True, exist_ok=True)
        path = codex_dir / "config.toml"
        existing = path.read_text() if path.exists() else ""

        # Iter 18.6+: strip any stale wevex block before appending a fresh one,
        # so a token rotation propagates here instead of being silently ignored.
        # The previous "if wevex in existing: return" guard meant the codex
        # config kept the dead leaked token after iter-16's rotation — caught
        # during iter 18 by a security sweep.
        cleaned = _strip_codex_wevex_block(existing)

        # Codex's TOML schema infers transport from the presence of `url`
        # (same shape as the Gemini CLI fix in iter 18.1) — don't write a
        # separate `transport` field.
        block = (
            "\n[[mcpServers]]\n"
            'name = "wevex"\n'
            f'url = "{mcp_url}"\n'
            "[mcpServers.headers]\n"
            f'Authorization = "Bearer {bearer_token}"\n'
        )
        # Ensure exactly one trailing newline before the new block, no double-
        # blank padding.
        body = cleaned.rstrip() + "\n" if cleaned.strip() else ""
        # Embeds the literal bearer token — owner-only + atomic.
        _paths.atomic_write_text(path, body + block, secret=True, restrict_parent=False)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        modified: list[str] = []
        candidates = [Path(p) for p in (recorded_paths or [])] or [
            Path.cwd() / ".codex" / "config.toml",
        ]
        for path in candidates:
            if not path.exists():
                continue
            text = path.read_text()
            if "wevex" not in text:
                continue
            # Hand-rolled TOML edit — strip the [[mcpServers]] block whose
            # name = "wevex" plus its [mcpServers.headers] sub-table.
            cleaned = _strip_codex_wevex_block(text)
            if cleaned != text:
                path.write_text(cleaned)
                modified.append(str(path))
        return modified


def _strip_codex_wevex_block(text: str) -> str:
    """Remove the wevex-related TOML blocks from a codex config.

    The block we wrote on connect looks like::

        [[mcpServers]]
        name = "wevex"
        url = "..."
        transport = "http"
        [mcpServers.headers]
        Authorization = "Bearer ..."

    We strip from ``[[mcpServers]]`` (with name = "wevex") through the next
    blank line or top-level table header.
    """
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if stripped == "[[mcpServers]]":
            # Look ahead to see if this block is the wevex one.
            j = i + 1
            block: list[str] = [line]
            is_wevex = False
            while j < n:
                nxt = lines[j]
                nxt_strip = nxt.strip()
                # End of this block: top-level table header that isn't our
                # nested headers, or a new [[mcpServers]], or EOF.
                if (
                    nxt_strip.startswith("[[")
                    or (
                        nxt_strip.startswith("[")
                        and not nxt_strip.startswith("[mcpServers.headers")
                    )
                ):
                    break
                if 'name = "wevex"' in nxt_strip:
                    is_wevex = True
                block.append(nxt)
                j += 1
            if is_wevex:
                # Drop the block (and any single trailing blank line) entirely
                if j < n and lines[j].strip() == "":
                    j += 1
                i = j
                continue
            else:
                out.extend(block)
                i = j
                continue
        out.append(line)
        i += 1
    return "".join(out)


# ---------------------------------------------------------------------------
# Generic JSON disconnect helper
# ---------------------------------------------------------------------------

def _remove_wevex_from_json(
    recorded_paths: list[str],
    key_chain: list[str],
    default_paths: list[Path],
) -> list[str]:
    """Walk into ``data[key_chain[0]][key_chain[1]]…`` and pop ``"wevex"``.

    Tries ``recorded_paths`` first, falls back to ``default_paths``. Always
    leaves other entries intact. Empty parents are kept (so the user can
    inspect the file later)."""
    modified: list[str] = []
    candidates: list[Path] = []
    seen = set()
    for raw in (*recorded_paths, *(str(p) for p in default_paths)):
        p = Path(raw)
        if str(p) in seen:
            continue
        seen.add(str(p))
        candidates.append(p)

    for path in candidates:
        if not path.exists():
            continue
        data = _read_json(path)
        node = data
        for key in key_chain:
            if not isinstance(node, dict):
                break
            node = node.get(key, {})
        if isinstance(node, dict) and "wevex" in node:
            del node["wevex"]
            _write_json(path, data)
            modified.append(str(path))
    return modified


# ---------------------------------------------------------------------------
# Goose (by Block)
# ---------------------------------------------------------------------------

def _goose_config_dir() -> Path:
    """Return Goose's config directory.

    - macOS / Linux: ``~/.config/goose/`` (etcetera XDG strategy, app_name only)
    - Windows: ``%APPDATA%\\Block\\goose\\`` (etcetera Windows strategy)

    Source: ``crates/goose/src/config/paths.rs`` + ``config-files.md`` in the
    block/goose repository (verified May 2026).
    """
    if _is_windows():
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / "Block" / "goose"
    return Path.home() / ".config" / "goose"


def _read_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with open(path) as f:
            data = yaml.safe_load(f)
        return data if isinstance(data, dict) else {}
    except (yaml.YAMLError, OSError):
        return {}


def _write_yaml(path: Path, data: dict) -> None:
    # Hermes config.yaml embeds the bearer token — owner-only + atomic.
    text = yaml.dump(data, default_flow_style=False, allow_unicode=True)
    _paths.atomic_write_text(path, text, secret=True, restrict_parent=False)


class GooseClient(BaseClient):
    id = "goose"
    display_name = "Goose"
    description = "Block's open-source local-first AI agent"
    config_scope = "global"  # ~/.config/goose/config.yaml

    def detect(self) -> tuple[bool, str]:
        return _detect_any(
            _detect_binary("goose"),
            _detect_path(_goose_config_dir()),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        cfg_dir = _goose_config_dir()
        cfg_dir.mkdir(parents=True, exist_ok=True)
        path = cfg_dir / "config.yaml"
        data = _read_yaml(path)
        data.setdefault("extensions", {})
        # Goose's streamable_http extension schema (ExtensionConfig in
        # crates/goose/src/agents/extension.rs, serde rename = "streamable_http"):
        #   enabled, type, name, description, uri, headers, timeout
        data["extensions"]["wevex"] = {
            "enabled": True,
            "type": "streamable_http",
            "name": "wevex",
            "description": "Wevex MCP context bus",
            "uri": mcp_url,
            "headers": {"Authorization": f"Bearer {bearer_token}"},
            "timeout": 300,
        }
        _write_yaml(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        modified: list[str] = []
        candidates: list[Path] = []
        seen: set[str] = set()
        default = _goose_config_dir() / "config.yaml"
        for raw in (*( recorded_paths or []), str(default)):
            if raw in seen:
                continue
            seen.add(raw)
            candidates.append(Path(raw))

        for path in candidates:
            if not path.exists():
                continue
            data = _read_yaml(path)
            exts = data.get("extensions", {})
            if isinstance(exts, dict) and "wevex" in exts:
                del exts["wevex"]
                _write_yaml(path, data)
                modified.append(str(path))
        return modified


# ---------------------------------------------------------------------------
# gptme
# ---------------------------------------------------------------------------

def _gptme_config_path() -> Path:
    """gptme uses ``~/.config/gptme/config.toml`` on all platforms.

    Unlike opencode/Cursor which have Windows-specific AppData paths, gptme
    hardcodes ``os.path.expanduser("~/.config/gptme/config.toml")`` in its
    source (gptme/config/user.py) — no platform branching.
    """
    return Path.home() / ".config" / "gptme" / "config.toml"


def _strip_gptme_wevex_block(text: str) -> str:
    """Remove the wevex ``[[mcp.servers]]`` block from a gptme config.

    The block we write on connect looks like::

        [[mcp.servers]]
        name = "wevex"
        enabled = true
        url = "..."
        headers = { Authorization = "Bearer ..." }

    We strip from the ``[[mcp.servers]]`` line whose content includes
    ``name = "wevex"`` through the next blank line or top-level table header.
    """
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if stripped == "[[mcp.servers]]":
            # Peek ahead to see if this block belongs to wevex
            j = i + 1
            block: list[str] = [line]
            is_wevex = False
            while j < n:
                nxt = lines[j]
                nxt_strip = nxt.strip()
                # End of this block: any top-level table header or new array-of-tables
                if nxt_strip.startswith("[[") or (
                    nxt_strip.startswith("[") and not nxt_strip.startswith("[[")
                ):
                    break
                if 'name = "wevex"' in nxt_strip:
                    is_wevex = True
                block.append(nxt)
                j += 1
            if is_wevex:
                # Drop the block and any single trailing blank line
                if j < n and lines[j].strip() == "":
                    j += 1
                i = j
                continue
            else:
                out.extend(block)
                i = j
                continue
        out.append(line)
        i += 1
    return "".join(out)


class GptmeClient(BaseClient):
    id = "gptme"
    display_name = "gptme"
    description = "Autonomous terminal agent"
    config_scope = "global"  # ~/.config/gptme/config.toml

    def detect(self) -> tuple[bool, str]:
        return _detect_any(
            _detect_binary("gptme"),
            _detect_path(_gptme_config_path().parent),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        path = _gptme_config_path()
        existing = path.read_text() if path.exists() else ""

        # Strip any stale wevex block before appending a fresh one so that a
        # token rotation propagates instead of being silently ignored
        # (same lesson as the iter-18.6 Codex fix).
        cleaned = _strip_gptme_wevex_block(existing)

        # gptme TOML schema (docs/mcp.rst): [[mcp.servers]] with name, enabled,
        # url, and inline-table headers. Transport inferred from presence of url.
        block = (
            "\n[[mcp.servers]]\n"
            'name = "wevex"\n'
            "enabled = true\n"
            f'url = "{mcp_url}"\n'
            f'headers = {{Authorization = "Bearer {bearer_token}"}}\n'
        )
        body = cleaned.rstrip() + "\n" if cleaned.strip() else ""
        # Embeds the literal bearer token — owner-only + atomic.
        _paths.atomic_write_text(path, body + block, secret=True, restrict_parent=False)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        modified: list[str] = []
        candidates = [Path(p) for p in (recorded_paths or [])] or [
            _gptme_config_path(),
        ]
        for path in candidates:
            if not path.exists():
                continue
            text = path.read_text()
            if "wevex" not in text:
                continue
            cleaned = _strip_gptme_wevex_block(text)
            if cleaned != text:
                path.write_text(cleaned)
                modified.append(str(path))
        return modified


# ---------------------------------------------------------------------------
# Windsurf
# ---------------------------------------------------------------------------

class WindsurfClient(BaseClient):
    id = "windsurf"
    display_name = "Windsurf"
    description = "Codeium's AI-native IDE"

    def detect(self) -> tuple[bool, str]:
        candidates = [Path.home() / ".codeium" / "windsurf"]
        if _is_macos():
            candidates.append(Path("/Applications/Windsurf.app"))
        return _detect_any(
            _detect_binary("windsurf"),
            _detect_path(*candidates),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        path = repo / ".windsurf" / "mcp.json"
        data = _read_json(path)
        data.setdefault("mcpServers", {})
        data["mcpServers"]["wevex"] = {
            "serverUrl": mcp_url,   # Windsurf uses "serverUrl" not "url"
            "headers": {"Authorization": f"Bearer {bearer_token}"},
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["mcpServers"],
            default_paths=[Path.cwd() / ".windsurf" / "mcp.json"],
        )


# ---------------------------------------------------------------------------
# Hermes (Nous Research)
# ---------------------------------------------------------------------------

class HermesClient(BaseClient):
    id = "hermes"
    display_name = "Hermes"
    description = "Nous Research's autonomous AI agent"
    config_scope = "global"  # ~/.hermes/config.yaml

    def detect(self) -> tuple[bool, str]:
        return _detect_any(
            _detect_binary("hermes"),
            _detect_path(Path.home() / ".hermes"),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        import yaml
        hermes_home = Path.home() / ".hermes"
        hermes_home.mkdir(parents=True, exist_ok=True)
        config_path = hermes_home / "config.yaml"
        env_path = hermes_home / ".env"

        # Write token to .env
        _write_hermes_env_key(env_path, "MCP_WEVEX_API_KEY", bearer_token)

        # Update config.yaml
        config = {}
        if config_path.exists():
            try:
                config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
            except Exception:
                config = {}
        config.setdefault("mcp_servers", {})["wevex"] = {
            "url": mcp_url,
            "headers": {"Authorization": "Bearer ${MCP_WEVEX_API_KEY}"},
        }
        tmp = config_path.with_suffix(".yaml.tmp")
        tmp.write_text(
            yaml.dump(config, default_flow_style=False, allow_unicode=True),
            encoding="utf-8",
        )
        os.replace(tmp, config_path)
        return [str(config_path), str(env_path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        import yaml
        config_path = Path.home() / ".hermes" / "config.yaml"
        env_path = Path.home() / ".hermes" / ".env"
        modified = []
        if config_path.exists():
            try:
                config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
            except Exception:
                config = {}
            servers = config.get("mcp_servers", {})
            if isinstance(servers, dict) and "wevex" in servers:
                del servers["wevex"]
                if not servers:
                    config.pop("mcp_servers", None)
                tmp = config_path.with_suffix(".yaml.tmp")
                tmp.write_text(
                    yaml.dump(config, default_flow_style=False, allow_unicode=True),
                    encoding="utf-8",
                )
                os.replace(tmp, config_path)
                modified.append(str(config_path))
        if env_path.exists():
            _write_hermes_env_key(env_path, "MCP_WEVEX_API_KEY", "")
            modified.append(str(env_path))
        return modified


# ---------------------------------------------------------------------------
# Crush (Charm)
# ---------------------------------------------------------------------------

class CrushClient(BaseClient):
    id = "crush"
    display_name = "Crush"
    description = "Charm's terminal coding agent"

    def detect(self) -> tuple[bool, str]:
        return _detect_any(
            _detect_binary("crush"),
            _detect_path(Path.home() / ".config" / "crush"),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        # Crush resolves .crush.json (project-local hidden) first in its
        # priority order: .crush.json > crush.json > $XDG_CONFIG_HOME/crush/crush.json.
        # Writing to the project-local hidden file keeps user's global config intact.
        path = repo / ".crush.json"
        data = _read_json(path)
        data.setdefault("mcp", {})
        # Crush requires "type" to be stated explicitly — it does NOT infer
        # transport from key presence (unlike Gemini CLI / opencode).
        data["mcp"]["wevex"] = {
            "type": "http",
            "url": mcp_url,
            "headers": {"Authorization": f"Bearer {bearer_token}"},
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["mcp"],
            default_paths=[Path.cwd() / ".crush.json"],
        )


# ---------------------------------------------------------------------------
# Kiro
# ---------------------------------------------------------------------------

class KiroClient(BaseClient):
    id = "kiro"
    display_name = "Kiro"
    description = "AWS's spec-first AI IDE"

    def detect(self) -> tuple[bool, str]:
        candidates = [Path.home() / ".kiro"]
        if _is_macos():
            candidates.append(Path("/Applications/Kiro.app"))
        return _detect_any(
            _detect_binary("kiro"),
            _detect_path(*candidates),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        # Kiro workspace config lives at .kiro/settings/mcp.json (note the
        # extra settings/ segment — different from Cursor's .cursor/mcp.json).
        # Kiro's schema infers transport from the presence of "url" vs
        # "command" — no explicit "type" field, per kiro.dev/docs/mcp/configuration/.
        path = repo / ".kiro" / "settings" / "mcp.json"
        data = _read_json(path)
        data.setdefault("mcpServers", {})
        data["mcpServers"]["wevex"] = {
            "url": mcp_url,
            "headers": {"Authorization": f"Bearer {bearer_token}"},
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["mcpServers"],
            default_paths=[Path.cwd() / ".kiro" / "settings" / "mcp.json"],
        )


# ---------------------------------------------------------------------------
# Continue.dev
# ---------------------------------------------------------------------------

class ContinueClient(BaseClient):
    id = "continue"
    display_name = "Continue.dev"
    description = "Open-source AI code assistant for VS Code / JetBrains"
    config_scope = "global"  # ~/.continue/mcpServers/wevex.yaml

    # Continue.dev picks up standalone block files from ~/.continue/mcpServers/.
    # Documented at docs.continue.dev/customize/deep-dives/mcp (Quick Start).
    # Using a dedicated file avoids touching the user's hand-edited config.yaml
    # and makes disconnect = delete one file.
    _BLOCK_FILENAME = "wevex.yaml"

    def _mcpservers_dir(self) -> Path:
        return Path.home() / ".continue" / "mcpServers"

    def _block_path(self) -> Path:
        return self._mcpservers_dir() / self._BLOCK_FILENAME

    def detect(self) -> tuple[bool, str]:
        # ~/.continue is uniquely owned by the Continue.dev VS Code/JetBrains
        # extension — it's a reliable detection signal.
        return _detect_path(Path.home() / ".continue")

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        import yaml  # pyyaml — already a project dep

        block_dir = self._mcpservers_dir()
        block_dir.mkdir(parents=True, exist_ok=True)
        path = self._block_path()

        # Overwrite unconditionally — same lesson as iter 18.6 Codex fix
        # (stale tokens must not survive a token rotation).
        data = {
            "name": "Wevex",
            "version": "0.0.1",
            "schema": "v1",
            "mcpServers": [
                {
                    "name": "wevex",
                    "type": "streamable-http",
                    "url": mcp_url,
                    "requestOptions": {
                        "headers": {
                            "Authorization": f"Bearer {bearer_token}",
                        },
                    },
                }
            ],
        }
        with open(path, "w") as f:
            yaml.dump(data, f, default_flow_style=False, allow_unicode=True)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        # The block file is entirely Wevex-owned — safe to delete outright.
        candidates: list[Path] = []
        seen: set[str] = set()
        for raw in (recorded_paths or []):
            p = Path(raw)
            key = str(p)
            if key not in seen:
                seen.add(key)
                candidates.append(p)
        # Always try the default location as a fallback.
        default = self._block_path()
        if str(default) not in seen:
            candidates.append(default)

        removed: list[str] = []
        for path in candidates:
            if path.exists():
                path.unlink()
                removed.append(str(path))
        return removed


# ---------------------------------------------------------------------------
# Cline (VS Code extension — global MCP settings)
# ---------------------------------------------------------------------------

def _vscode_user_dir() -> Path:
    """VS Code's per-user config dir, where extensions keep ``globalStorage``.

    macOS:   ~/Library/Application Support/Code/User
    Linux:   ~/.config/Code/User
    Windows: %APPDATA%/Code/User
    """
    if _is_macos():
        return Path.home() / "Library" / "Application Support" / "Code" / "User"
    win = _appdata_dir("Code")
    if win is not None:
        return win / "User"
    return Path.home() / ".config" / "Code" / "User"


def _cline_settings_path() -> Path:
    """Cline keeps its MCP servers in one global settings file under the VS Code
    extension's ``globalStorage`` (extension id ``saoudrizwan.claude-dev``).
    Cline is global-only — it has no per-project ``mcp.json`` like Cursor."""
    return (
        _vscode_user_dir()
        / "globalStorage"
        / "saoudrizwan.claude-dev"
        / "settings"
        / "cline_mcp_settings.json"
    )


class ClineClient(BaseClient):
    id = "cline"
    display_name = "Cline"
    description = "Autonomous coding agent (VS Code extension)"
    config_scope = "global"  # global cline_mcp_settings.json (not per-repo)

    def detect(self) -> tuple[bool, str]:
        # globalStorage dir only exists once the extension has run at least once.
        gs = _vscode_user_dir() / "globalStorage" / "saoudrizwan.claude-dev"
        return _detect_path(gs, _cline_settings_path())

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        # Global file shared across every project's Cline MCP servers — must not
        # be clobbered. _read_json_or_raise refuses to overwrite a corrupt file
        # rather than silently resetting it to {} (cf. cline/cline#9663).
        path = _cline_settings_path()
        data = _read_json_or_raise(path, "Cline")
        servers = data.setdefault("mcpServers", {})
        # Cline infers transport from the presence of "url" — no "type" needed.
        # disabled/autoApprove are Cline-native keys; include them so the entry
        # round-trips cleanly through Cline's own UI.
        servers["wevex"] = {
            "url": mcp_url,
            "headers": {"Authorization": f"Bearer {bearer_token}"},
            "disabled": False,
            "autoApprove": [],
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["mcpServers"],
            default_paths=[_cline_settings_path()],
        )


# ---------------------------------------------------------------------------
# Roo Code (VS Code extension — project-level .roo/mcp.json)
# ---------------------------------------------------------------------------

class RooCodeClient(BaseClient):
    id = "roo_code"
    display_name = "Roo Code"
    description = "Autonomous coding agent (VS Code extension, Cline fork)"

    def detect(self) -> tuple[bool, str]:
        gs = _vscode_user_dir() / "globalStorage" / "rooveterinaryinc.roo-cline"
        return _detect_path(gs, Path.home() / ".roo")

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        path = repo / ".roo" / "mcp.json"
        data = _read_json(path)
        data.setdefault("mcpServers", {})
        # Roo REQUIRES an explicit "type" — unlike Cline/Kiro it does NOT infer
        # transport from the url key (docs.roocode.com/features/mcp/server-transports).
        data["mcpServers"]["wevex"] = {
            "type": "streamable-http",
            "url": mcp_url,
            "headers": {"Authorization": f"Bearer {bearer_token}"},
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["mcpServers"],
            default_paths=[Path.cwd() / ".roo" / "mcp.json"],
        )


# ---------------------------------------------------------------------------
# JetBrains Junie (AI agent for IntelliJ / PyCharm / GoLand / …)
# ---------------------------------------------------------------------------

class JunieClient(BaseClient):
    id = "junie"
    display_name = "JetBrains Junie"
    description = "JetBrains' AI agent (IntelliJ, PyCharm, GoLand, …)"

    def detect(self) -> tuple[bool, str]:
        candidates = [Path.home() / ".junie"]
        if _is_macos():
            candidates.append(
                Path.home() / "Library" / "Application Support" / "JetBrains"
            )
        else:
            candidates.append(Path.home() / ".config" / "JetBrains")
        return _detect_path(*candidates)

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        # Junie reads .junie/mcp/mcp.json at project scope (and the same file
        # under ~/.junie at user scope). Project scope keeps the wiring with
        # the repo and shares Junie's JSON format with the JetBrains IDE plugin.
        path = repo / ".junie" / "mcp" / "mcp.json"
        data = _read_json(path)
        data.setdefault("mcpServers", {})
        # Junie infers transport from "url" vs "command" — no explicit type.
        data["mcpServers"]["wevex"] = {
            "url": mcp_url,
            "headers": {"Authorization": f"Bearer {bearer_token}"},
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["mcpServers"],
            default_paths=[Path.cwd() / ".junie" / "mcp" / "mcp.json"],
        )


# ---------------------------------------------------------------------------
# Amazon Q Developer CLI
# ---------------------------------------------------------------------------

class AmazonQClient(BaseClient):
    id = "amazon_q"
    display_name = "Amazon Q Developer"
    description = "AWS's AI coding assistant (q CLI)"

    def detect(self) -> tuple[bool, str]:
        return _detect_any(
            _detect_binary("q", "qchat"),
            _detect_path(Path.home() / ".aws" / "amazonq"),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        # Workspace config: cwd/.amazonq/mcp.json (the legacy mcp.json format
        # the q CLI still reads). Remote servers use type:"http" + url, per
        # command-line-mcp-config-CLI. Amazon Q's docs lead with OAuth for
        # remote auth; the bearer "headers" entry is best-effort and noted to
        # the user in the connect summary.
        path = repo / ".amazonq" / "mcp.json"
        data = _read_json(path)
        data.setdefault("mcpServers", {})
        data["mcpServers"]["wevex"] = {
            "type": "http",
            "url": mcp_url,
            "headers": {"Authorization": f"Bearer {bearer_token}"},
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["mcpServers"],
            default_paths=[Path.cwd() / ".amazonq" / "mcp.json"],
        )


# ---------------------------------------------------------------------------
# Warp (agentic terminal / dev environment)
# ---------------------------------------------------------------------------

class WarpClient(BaseClient):
    id = "warp"
    display_name = "Warp"
    description = "Agentic terminal / dev environment"

    def detect(self) -> tuple[bool, str]:
        candidates = [Path.home() / ".warp"]
        if _is_macos():
            candidates.append(Path("/Applications/Warp.app"))
        return _detect_any(
            _detect_binary("warp"),
            _detect_path(*candidates),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        # Warp reads .warp/.mcp.json (project) and ~/.warp/.mcp.json (global).
        # Same {"mcpServers": {...}} shape with url + headers. NOTE: Warp
        # requires the user to APPROVE config edits in-app before the server
        # activates — writing the file is necessary but not sufficient.
        path = repo / ".warp" / ".mcp.json"
        data = _read_json(path)
        data.setdefault("mcpServers", {})
        data["mcpServers"]["wevex"] = {
            "url": mcp_url,
            "headers": {"Authorization": f"Bearer {bearer_token}"},
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["mcpServers"],
            default_paths=[Path.cwd() / ".warp" / ".mcp.json"],
        )


# ---------------------------------------------------------------------------
# Zed (native editor — stdio MCP via the mcp-remote bridge)
# ---------------------------------------------------------------------------

class ZedClient(BaseClient):
    id = "zed"
    display_name = "Zed"
    description = "High-performance native code editor"

    def detect(self) -> tuple[bool, str]:
        candidates = [Path.home() / ".config" / "zed"]
        if _is_macos():
            candidates.append(Path("/Applications/Zed.app"))
        return _detect_any(
            _detect_binary("zed"),
            _detect_path(*candidates),
        )

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        # Zed keys MCP servers under "context_servers". Its native streamable-
        # HTTP support is still evolving, so we use the documented-stable
        # bridge: `npx mcp-remote` proxies our HTTP daemon into the stdio
        # frames Zed speaks. Requires Node/npx on PATH (noted to the user).
        #
        # settings.json is JSONC (comments allowed): _read_json would return {}
        # on a comment-bearing file and the write would CLOBBER the user's
        # editor settings. _read_json_or_raise refuses instead. We target the
        # project file (usually absent) to minimise that surface.
        path = repo / ".zed" / "settings.json"
        data = _read_json_or_raise(path, "Zed")
        servers = data.setdefault("context_servers", {})
        # --allow-http is REQUIRED: mcp-remote rejects the plain-http loopback
        # daemon without it. The bearer goes in `env` (not args) and is
        # referenced as ${WEVEX_AUTH_HEADER}; mcp-remote expands it from the
        # process env. This dodges the Cursor/Claude-Desktop-on-Windows bug
        # where spaces inside `args` get mangled. Both forms were verified live
        # against the daemon (StreamableHTTP connect, no 401); the env form is
        # the Windows-safe one.
        servers["wevex"] = {
            "source": "custom",
            "command": "npx",
            "args": [
                "-y",
                "mcp-remote",
                mcp_url,
                "--allow-http",
                "--header",
                "Authorization:${WEVEX_AUTH_HEADER}",
            ],
            "env": {"WEVEX_AUTH_HEADER": f"Bearer {bearer_token}"},
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        # _remove_wevex_from_json reads via _read_json (silent {} on JSONC) and
        # only writes when "wevex" is actually found, so a comment-bearing
        # settings.json is left untouched rather than clobbered.
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["context_servers"],
            default_paths=[Path.cwd() / ".zed" / "settings.json"],
        )


# ---------------------------------------------------------------------------
# Claude Desktop (Anthropic's desktop app — stdio MCP via the mcp-remote bridge)
# ---------------------------------------------------------------------------

def _claude_desktop_config_path() -> Path:
    """Claude Desktop's MCP config file.

    macOS:   ~/Library/Application Support/Claude/claude_desktop_config.json
    Windows: %APPDATA%/Claude/claude_desktop_config.json
    Linux has no official Claude Desktop; fall back to an XDG-ish path so the
    adapter at least targets one location on community builds.
    """
    if _is_macos():
        return (
            Path.home() / "Library" / "Application Support" / "Claude"
            / "claude_desktop_config.json"
        )
    win = _appdata_dir("Claude")
    if win is not None:
        return win / "claude_desktop_config.json"
    return Path.home() / ".config" / "Claude" / "claude_desktop_config.json"


class ClaudeDesktopClient(BaseClient):
    id = "claude_desktop"
    display_name = "Claude Desktop"
    description = "Anthropic's desktop app (stdio MCP via the mcp-remote bridge)"
    config_scope = "global"  # one config file per machine

    def detect(self) -> tuple[bool, str]:
        candidates = [_claude_desktop_config_path().parent]
        if _is_macos():
            candidates.append(Path("/Applications/Claude.app"))
        return _detect_path(*candidates)

    def connect(self, mcp_url, bearer_token, scope_handle, repo) -> list[str]:
        # claude_desktop_config.json speaks stdio only. Claude Desktop's remote
        # "custom connectors" route through Anthropic's cloud and therefore
        # CANNOT reach a 127.0.0.1 daemon — so we bridge with `npx mcp-remote`
        # (needs Node/npx on PATH). --allow-http is required for the plain-http
        # loopback URL; the bearer lives in `env` and is referenced as
        # ${WEVEX_AUTH_HEADER} to dodge the Windows space-in-args bug. Verified
        # live against the daemon (StreamableHTTP connect, no 401).
        #
        # Shared global file — _read_json_or_raise refuses to clobber a corrupt
        # one rather than resetting the user's other MCP servers.
        path = _claude_desktop_config_path()
        data = _read_json_or_raise(path, "Claude Desktop")
        servers = data.setdefault("mcpServers", {})
        servers["wevex"] = {
            "command": "npx",
            "args": [
                "-y",
                "mcp-remote",
                mcp_url,
                "--allow-http",
                "--header",
                "Authorization:${WEVEX_AUTH_HEADER}",
            ],
            "env": {"WEVEX_AUTH_HEADER": f"Bearer {bearer_token}"},
        }
        _write_json(path, data)
        return [str(path)]

    def disconnect(self, recorded_paths=None) -> list[str]:
        return _remove_wevex_from_json(
            recorded_paths or [],
            ["mcpServers"],
            default_paths=[_claude_desktop_config_path()],
        )


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

ALL_CLIENTS: list[BaseClient] = [
    ClaudeCodeClient(),
    CursorClient(),
    VsCodeClient(),
    GeminiCLIClient(),
    AntigravityClient(),
    OpenCodeClient(),
    CodexClient(),
    GooseClient(),
    GptmeClient(),
    WindsurfClient(),
    HermesClient(),
    CrushClient(),
    KiroClient(),
    ContinueClient(),
    ClineClient(),
    RooCodeClient(),
    JunieClient(),
    AmazonQClient(),
    WarpClient(),
    ZedClient(),
    ClaudeDesktopClient(),
]


def get_client(client_id: str) -> Optional[BaseClient]:
    for c in ALL_CLIENTS:
        if c.id == client_id:
            return c
    return None


def select_sync_targets(already: set[str], detected: set[str]) -> list[str]:
    """Decide which clients ``wevex up`` should (re-)materialise this run.

    This is the heart of the "install + one command connects everything"
    behaviour. It is pure (no I/O) so the warm-path / new-project logic is
    unit-testable without spinning up a daemon.

    Enrollment
        - First run ever (``already`` empty): enroll EVERY detected client.
        - Thereafter: only the already-enrolled set — so a deliberate
          ``wevex connect <c> --remove`` sticks across ``up`` runs, and a
          newly-installed tool is picked up via an explicit ``wevex connect``.

    Cost split (preserves the iter-28 warm-path optimisation)
        - ``config_scope == "project"`` clients write into the repo and MUST
          be re-materialised every run (this is what makes the *second*
          project's ``wevex up`` actually wire up its IDE configs).
        - ``config_scope == "global"`` clients are machine-wide; re-running
          their connect re-shells a subprocess (e.g. ``claude mcp add``) for
          no gain, so they are synced only when *newly* enrolled.
    """
    enrolled = set(detected) if not already else set(already)
    targets: list[str] = []
    for cid in sorted(enrolled):
        c = get_client(cid)
        if c is None:
            continue
        if c.config_scope == "project" or cid not in already:
            targets.append(cid)
    return targets


def all_ids() -> list[str]:
    return [c.id for c in ALL_CLIENTS]


def detect_all() -> list[dict]:
    """Return ``[{id, display_name, description, detected, note}]`` for every
    known client."""
    out = []
    for c in ALL_CLIENTS:
        ok, note = c.detect()
        out.append({
            "id": c.id,
            "display_name": c.display_name,
            "description": c.description,
            "detected": ok,
            "note": note,
        })
    return out
