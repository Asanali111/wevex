"""Antibody tests for iter 36 — Obsidian export sync.

The exporter has one prior failure mode that absolutely must not recur:
the iter-29 AGENTS.md inflation loop, where the daemon's auto-generated
markdown got re-ingested as fragments, which grew the auto-generated
markdown, etc. These tests are structured to fire on that pattern's two
defenses and to verify the Option B structural rendering does what it
claims.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from wevex import obsidian_sync
from wevex.config import WevexConfig
from wevex.models import FragmentCreate, IdentityCreate, ScopeCreate
from wevex.obsidian_sync import (
    SyncResult,
    _decision_slug,
    _promote_sections,
    _scope_slug,
    _strip_xml_noise,
    is_obsidian_sync_output,
    render_aggregate_note,
    render_decision_note,
    render_index_note,
    sync_all_scopes,
)
from wevex.storage import Storage


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A directory that looks like an Obsidian vault (has .obsidian/)."""
    v = tmp_path / "vault"
    v.mkdir()
    (v / ".obsidian").mkdir()
    return v


@pytest.fixture
def cfg(tmp_db: str, vault: Path) -> WevexConfig:
    """A cfg pointing at the temp vault, sync interval irrelevant in tests."""
    return WevexConfig({
        "db_path": tmp_db,
        "bearer_token": "test-token",
        "embedding_provider": "hash",
        "obsidian_vault_path": str(vault),
        "obsidian_sync_folder": "Wevex",
        "obsidian_sync_interval": 60,
        "obsidian_decision_value_floor": 0.55,
    })


@pytest.fixture
def isolate_state(monkeypatch, tmp_path: Path):
    """Redirect the state file out of ~/.config/wevex/ for the test."""
    state_path = tmp_path / "obsidian_sync_state.json"
    monkeypatch.setattr(obsidian_sync, "_state_path", lambda: state_path)
    return state_path


@pytest.fixture
def storage_with_scope(seeded_storage: Storage) -> Storage:
    """Seeded fixture wraps user + scope creation; expose the bits we need."""
    return seeded_storage


def _make_decision(
    storage: Storage,
    *,
    content: str,
    value: float = 0.70,
    tags=None,
    created_by_tool: str = "claude-code",
):
    """Insert a decision fragment and force its value to the requested level.

    create_fragment computes value via the scorer, so we patch it after.
    """
    frag = storage.create_fragment(FragmentCreate(
        type="decision",
        content=content,
        scope_id=storage._test_scope.id,
        owner_id=storage._test_user.id,
        tags=list(tags or []),
        created_by_tool=created_by_tool,
    ))
    storage._conn.execute(
        "UPDATE fragments SET value = ? WHERE id = ?", (value, frag.id),
    )
    frag.value = value
    return frag


# ---------------------------------------------------------------------------
# 1. Disabled when vault_path empty
# ---------------------------------------------------------------------------

def test_disabled_when_vault_path_empty(storage_with_scope, tmp_path, isolate_state):
    empty_cfg = WevexConfig({
        "db_path": "x", "bearer_token": "t", "embedding_provider": "hash",
        "obsidian_vault_path": "",
    })
    result = sync_all_scopes(storage_with_scope, empty_cfg)
    assert isinstance(result, SyncResult)
    assert result.notes_written == 0
    assert result.scopes_processed == 0


# ---------------------------------------------------------------------------
# 2 + 3. Vault sanity checks
# ---------------------------------------------------------------------------

def test_vault_sanity_rejects_missing_dir(storage_with_scope, tmp_path, isolate_state):
    bogus_cfg = WevexConfig({
        "db_path": "x", "bearer_token": "t", "embedding_provider": "hash",
        "obsidian_vault_path": str(tmp_path / "does-not-exist"),
        "obsidian_sync_folder": "Wevex",
    })
    result = sync_all_scopes(storage_with_scope, bogus_cfg)
    assert result.notes_written == 0
    assert not (tmp_path / "does-not-exist").exists()


def test_vault_sanity_rejects_dir_without_obsidian_dotdir(
    storage_with_scope, tmp_path, isolate_state,
):
    fake_vault = tmp_path / "not-a-vault"
    fake_vault.mkdir()
    not_a_vault_cfg = WevexConfig({
        "db_path": "x", "bearer_token": "t", "embedding_provider": "hash",
        "obsidian_vault_path": str(fake_vault),
        "obsidian_sync_folder": "Wevex",
    })
    result = sync_all_scopes(storage_with_scope, not_a_vault_cfg)
    assert result.notes_written == 0
    # The sync folder must NOT have been created in a non-vault dir.
    assert not (fake_vault / "Wevex").exists()


# ---------------------------------------------------------------------------
# 4. First sync writes a decision note (happy path)
# ---------------------------------------------------------------------------

def test_first_sync_writes_decision_note(
    storage_with_scope, cfg, vault, isolate_state,
):
    _make_decision(
        storage_with_scope,
        content="Iter 33 SHIPPED — browser extension to chatgpt+gemini",
        value=0.70,
        tags=["iter-33", "shipped"],
    )
    result = sync_all_scopes(storage_with_scope, cfg)
    assert result.notes_written >= 1
    decisions_dir = vault / "Wevex" / _scope_slug("project:test") / "Decisions"
    assert decisions_dir.is_dir()
    notes = list(decisions_dir.glob("*.md"))
    assert len(notes) == 1
    body = notes[0].read_text(encoding="utf-8")
    assert "# Iter 33 SHIPPED" in body
    assert "auto_generated: true" in body
    # Tags landed in native frontmatter, NOT as body wikilinks.
    assert "tags:" in body
    assert "- iter-33" in body
    # No body-callout wikilinks for tags (advisor pass: native UX wins).
    assert "[[iter-33]]" not in body
    assert "[[shipped]]" not in body


# ---------------------------------------------------------------------------
# 5. Hash-skip: second sync writes nothing when content unchanged
# ---------------------------------------------------------------------------

def test_hash_skip_writes_nothing_when_unchanged(
    storage_with_scope, cfg, vault, isolate_state,
):
    _make_decision(storage_with_scope, content="Iter 32 SHIPPED", value=0.70)
    first = sync_all_scopes(storage_with_scope, cfg)
    assert first.notes_written >= 1
    second = sync_all_scopes(storage_with_scope, cfg)
    assert second.notes_written == 0
    assert second.notes_skipped >= 1


# ---------------------------------------------------------------------------
# 6. User-block preservation across re-sync
# ---------------------------------------------------------------------------

def test_user_block_preserved_across_resync(
    storage_with_scope, cfg, vault, isolate_state,
):
    frag = _make_decision(
        storage_with_scope, content="Iter 35 SHIPPED", value=0.70,
    )
    sync_all_scopes(storage_with_scope, cfg)
    decisions_dir = vault / "Wevex" / _scope_slug("project:test") / "Decisions"
    note = next(decisions_dir.glob("*.md"))
    original = note.read_text(encoding="utf-8")
    edited = original.replace(
        "<!-- Your notes below this line are preserved across re-syncs. -->",
        "MY HANDWRITTEN NOTE — should survive",
    )
    note.write_text(edited, encoding="utf-8")
    # Bump value to force a re-render
    storage_with_scope._conn.execute(
        "UPDATE fragments SET value = 0.80 WHERE id = ?", (frag.id,),
    )
    sync_all_scopes(storage_with_scope, cfg)
    new_body = note.read_text(encoding="utf-8")
    assert "MY HANDWRITTEN NOTE — should survive" in new_body
    # And the auto-section reflects the new value:
    assert "0.80" in new_body


# ---------------------------------------------------------------------------
# 7. Low-value decisions roll up to aggregate (no individual note)
# ---------------------------------------------------------------------------

def test_low_value_decision_skipped(
    storage_with_scope, cfg, vault, isolate_state,
):
    """Decisions with value < floor get no individual note AND aren't
    routed to the State/Facts/Requirements aggregates either — they're
    silently skipped. This is intentional: transcript-extracted "decision"
    noise (value 0.30–0.40) shouldn't pollute the vault. If you want this
    fragment surfaced, raise its value via remember() or lower the floor.
    """
    _make_decision(
        storage_with_scope,
        content="Decided to use foo bar baz",
        value=0.40,
    )
    sync_all_scopes(storage_with_scope, cfg)
    scope_dir = vault / "Wevex" / _scope_slug("project:test")
    decisions_dir = scope_dir / "Decisions"
    if decisions_dir.exists():
        assert list(decisions_dir.glob("*.md")) == []
    # Confirm the State aggregate also doesn't contain it (the bucket is
    # decision-type-aware; low-value decisions don't fall through to State).
    state_md = scope_dir / "State.md"
    if state_md.exists():
        assert "foo bar baz" not in state_md.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 8. Stale fragment moved to Archive/ with banner
# ---------------------------------------------------------------------------

def test_stale_fragment_moved_to_archive(
    storage_with_scope, cfg, vault, isolate_state,
):
    frag = _make_decision(
        storage_with_scope, content="Iter 19 shipped", value=0.70,
    )
    sync_all_scopes(storage_with_scope, cfg)
    decisions_dir = vault / "Wevex" / _scope_slug("project:test") / "Decisions"
    archive_dir = vault / "Wevex" / _scope_slug("project:test") / "Archive"
    assert any(decisions_dir.glob("*.md"))

    storage_with_scope._conn.execute(
        "UPDATE fragments SET is_stale = 1, stale_reason = 'superseded' "
        "WHERE id = ?", (frag.id,),
    )
    sync_all_scopes(storage_with_scope, cfg)
    # Old Decisions/ note is gone, Archive/ has the note.
    assert not any(decisions_dir.glob("*.md"))
    archived = list(archive_dir.glob("*.md"))
    assert len(archived) == 1
    body = archived[0].read_text(encoding="utf-8")
    assert "[!warning] Stale fragment" in body


# ---------------------------------------------------------------------------
# 9. Superseded note gets banner and wikilink
# ---------------------------------------------------------------------------

def test_superseded_note_gets_banner_and_wikilink(
    storage_with_scope, cfg, vault, isolate_state,
):
    old = _make_decision(storage_with_scope, content="Old decision", value=0.70)
    new = _make_decision(storage_with_scope, content="New decision", value=0.70)
    storage_with_scope._conn.execute(
        "UPDATE fragments SET supersedes_fragment_id = ? WHERE id = ?",
        (old.id, new.id),
    )
    storage_with_scope._conn.execute(
        "UPDATE fragments SET superseded_by_fragment_id = ? WHERE id = ?",
        (new.id, old.id),
    )
    sync_all_scopes(storage_with_scope, cfg)
    archive_dir = vault / "Wevex" / _scope_slug("project:test") / "Archive"
    archived = list(archive_dir.glob("*.md"))
    assert len(archived) == 1
    body = archived[0].read_text(encoding="utf-8")
    assert "[!warning] Superseded" in body
    assert "[[" in body  # has at least one wikilink to the newer note


# ---------------------------------------------------------------------------
# 10. Slug collision resolved by id suffix
# ---------------------------------------------------------------------------

def test_slug_collision_resolved_by_id_suffix(
    storage_with_scope, cfg, vault, isolate_state,
):
    # Same first line (slug source) but different full content so the
    # storage layer's explicit-write dedupe shortcut doesn't merge them.
    f1 = _make_decision(
        storage_with_scope,
        content="Same headline\nbody A",
        value=0.70,
    )
    f2 = _make_decision(
        storage_with_scope,
        content="Same headline\nbody B",
        value=0.70,
    )
    assert f1.id != f2.id  # sanity — dedupe shouldn't have merged them
    sync_all_scopes(storage_with_scope, cfg)
    decisions_dir = vault / "Wevex" / _scope_slug("project:test") / "Decisions"
    notes = list(decisions_dir.glob("*.md"))
    assert len(notes) == 2  # different filenames because ID suffix differs
    names = {n.name for n in notes}
    assert f1.id[:6] in "\n".join(names)
    assert f2.id[:6] in "\n".join(names)


# ---------------------------------------------------------------------------
# 11. Orphan fragment archived with tombstone callout
# ---------------------------------------------------------------------------

def test_orphan_fragment_archived_with_tombstone(
    storage_with_scope, cfg, vault, isolate_state,
):
    frag = _make_decision(storage_with_scope, content="Soon to be deleted", value=0.70)
    sync_all_scopes(storage_with_scope, cfg)
    decisions_dir = vault / "Wevex" / _scope_slug("project:test") / "Decisions"
    archive_dir = vault / "Wevex" / _scope_slug("project:test") / "Archive"
    assert any(decisions_dir.glob("*.md"))

    # Hard-delete from storage to simulate manual cleanup
    storage_with_scope._conn.execute(
        "DELETE FROM fragments WHERE id = ?", (frag.id,),
    )
    result = sync_all_scopes(storage_with_scope, cfg)
    assert result.notes_orphaned >= 1
    assert not any(decisions_dir.glob("*.md"))
    archived = list(archive_dir.glob("*.md"))
    assert len(archived) == 1
    body = archived[0].read_text(encoding="utf-8")
    assert "[!warning] Source deleted" in body


# ---------------------------------------------------------------------------
# 12 + 13 + 14. Section promotion + XML noise (Option B transforms)
# ---------------------------------------------------------------------------

def test_section_promotion_inline_label():
    body = (
        "Six commits across two branches.\n\n"
        "Alternatives considered: (a) Ship only the extension — rejected.\n\n"
        "Rationale: User asked for both threads in one iter."
    )
    out = _promote_sections(body)
    assert "## Alternatives considered" in out
    assert "## Rationale" in out
    # Idempotent — second pass changes nothing.
    assert _promote_sections(out) == out


def test_section_promotion_fires_on_single_newline():
    """Real fragments (iter-33) put inline section labels at line-start with
    only a single ``\\n`` separator from the previous paragraph. The regex
    must match ``\\n`` not just ``\\n\\n``, otherwise the iter-33 case
    silently doesn't promote.
    """
    body = (
        "Some body paragraph that ends with no double-newline.\n"
        "Alternatives considered: (a) ship one — rejected; (b) ship two — adopted.\n"
        "Rationale: because user said so."
    )
    out = _promote_sections(body)
    assert "## Alternatives considered" in out
    assert "## Rationale" in out
    # Mid-paragraph lowercase-led colon-line must NOT promote.
    mixed = (
        "Some prose here.\n"
        "experiment/browser-extension (4 commits, d2d945f..8b4cf62):\n"
        "- foo\n"
        "Rationale: this should still promote."
    )
    out2 = _promote_sections(mixed)
    assert "## experiment" not in out2  # discrimination
    assert "## Rationale" in out2


def test_section_promotion_with_inline_content_after_colon():
    """Inline label + content on same line should split label to heading,
    content to next paragraph (advisor pass observed this shape in iter-33).
    """
    body = "Headline body.\nAlternatives considered: (a) thing — rejected; (b) other thing."
    out = _promote_sections(body)
    assert "## Alternatives considered" in out
    assert "(a) thing — rejected" in out
    # The "##" line and the content must be separated (so Obsidian renders
    # the heading as its own block).
    lines = out.split("\n")
    heading_idx = next(i for i, l in enumerate(lines) if l.startswith("## "))
    # Next non-empty line is the content paragraph, not still on the heading.
    next_nonblank = next(l for l in lines[heading_idx + 1:] if l.strip())
    assert "(a) thing" in next_nonblank


def test_section_promotion_allcaps_block_label():
    body = (
        "Some preamble paragraph.\n\n"
        "CHANGES:\n- foo\n- bar\n\n"
        "ARCHITECTURE (milestone 1+2 shipped):\n- a\n- b"
    )
    out = _promote_sections(body)
    assert "## CHANGES" in out
    assert "## ARCHITECTURE (milestone 1+2 shipped)" in out
    # The lowercase-leading line with a colon must NOT be promoted —
    # this is the discrimination test.
    assert "## experiment/browser" not in _promote_sections(
        body + "\n\nexperiment/browser-extension (4 commits):"
    )


def test_xml_noise_stripped():
    body = (
        'Real content here.\n\n'
        '<parameter name="rationale">because reasons</parameter>\n'
        '<parameter name="tags">["foo"]</parameter>\n'
        '</invoke>\n'
        '<parameter name="alternatives">(a) thing — rejected</parameter>'
    )
    out = _strip_xml_noise(body)
    assert "<parameter" not in out
    assert "</parameter>" not in out
    assert "</invoke>" not in out
    # rationale promoted to H2; tags dropped (not useful in body)
    assert "## Rationale" in out
    assert "because reasons" in out
    assert "## Alternatives considered" in out
    assert '["foo"]' not in out  # tags dropped
    # Idempotent
    assert _strip_xml_noise(out) == out


# ---------------------------------------------------------------------------
# 15. Inflation guard — is_obsidian_sync_output identifies our own files
# ---------------------------------------------------------------------------

def test_is_obsidian_sync_output_identifies_sync_files(vault, cfg, tmp_path):
    inside_path = vault / "Wevex" / "project-test" / "Decisions" / "foo.md"
    inside_path.parent.mkdir(parents=True)
    inside_path.write_text("dummy")
    outside_path = tmp_path / "elsewhere" / "bar.md"
    outside_path.parent.mkdir(parents=True)
    outside_path.write_text("dummy")
    assert is_obsidian_sync_output(inside_path, cfg) is True
    assert is_obsidian_sync_output(outside_path, cfg) is False


# ---------------------------------------------------------------------------
# 16. Inflation guard at the DANGEROUS BOUNDARY — vault descendant of project
# ---------------------------------------------------------------------------

def test_inflation_guard_excludes_vault_inside_project_root(
    tmp_path, storage_with_scope, cfg,
):
    """Advisor pass: the scariest case. User's project root is ~/Documents/
    and their vault is ~/Documents/obsidian/. Without the path-based exclusion
    in docs_watcher, our own synced notes would be ingested as project docs.
    """
    from wevex.docs_watcher import _discover_doc_paths

    # Simulate: registered project root contains the vault
    project_root = tmp_path / "outer-project"
    project_root.mkdir()
    inner_vault = project_root / "obsidian-vault"
    inner_vault.mkdir()
    (inner_vault / ".obsidian").mkdir()

    # An auto-generated note in the sync folder (note: header sentinel
    # at position 0 covers layer 1 too).
    sync_root = inner_vault / "Wevex"
    sync_root.mkdir()
    (sync_root / "fake-decision.md").write_text(
        "<!-- Generated by Wevex obsidian-sync -->\n"
        "# A synthetic decision\n\nbody\n"
    )
    # Also a legit README to confirm the walker isn't broken entirely.
    (project_root / "README.md").write_text("# Real readme\n\nReal content.")

    nested_cfg = WevexConfig({
        "db_path": "x", "bearer_token": "t", "embedding_provider": "hash",
        "obsidian_vault_path": str(inner_vault),
        "obsidian_sync_folder": "Wevex",
    })
    paths = _discover_doc_paths(project_root, set(), cfg=nested_cfg)
    rels = [str(p.relative_to(project_root)) for p in paths]
    assert "README.md" in rels
    assert not any("obsidian-vault/Wevex" in r for r in rels)


# ---------------------------------------------------------------------------
# 17. Inflation guard — header sentinel appears in first 200 chars
# ---------------------------------------------------------------------------

def test_generated_sentinel_in_first_200_chars(
    storage_with_scope, cfg, vault, isolate_state,
):
    _make_decision(storage_with_scope, content="Trigger sentinel test", value=0.70)
    sync_all_scopes(storage_with_scope, cfg)
    decisions_dir = vault / "Wevex" / _scope_slug("project:test") / "Decisions"
    note = next(decisions_dir.glob("*.md"))
    head = note.read_text(encoding="utf-8")[:200]
    # docs_watcher._process_file checks for the literal "Generated by Wevex"
    # in the first 200 chars — that's the iter-29 inflation guard. Our
    # rendered output MUST land it there.
    assert "Generated by Wevex" in head


# ---------------------------------------------------------------------------
# 18. Pure-function render tests (no Storage required)
# ---------------------------------------------------------------------------

def test_render_decision_note_includes_headline_and_metadata():
    from wevex.models import Fragment
    frag = Fragment(
        id="abc123def456",
        type="decision",
        content="Iter 33 SHIPPED — browser extension\n\nbody paragraph",
        scope_id="s1",
        owner_id="u1",
        tags=["iter-33", "shipped"],
        value=0.83,
        created_at="2026-05-22T10:00:00+00:00",
    )
    out = render_decision_note(frag, "project:test")
    assert "# Iter 33 SHIPPED — browser extension" in out
    assert "0.83" in out
    assert "high" in out  # value label
    assert "body paragraph" in out


def test_scope_slug_normalizes_colons():
    assert _scope_slug("project:ameliomar") == "project-ameliomar"
    assert _scope_slug("team:Foo/Bar") == "team-foo-bar"
    # Empty / weird input falls back to "scope"
    assert _scope_slug("") == "scope"


def test_index_render_is_idempotent_across_wallclock(
    storage_with_scope, cfg, vault, isolate_state, monkeypatch,
):
    """The 00_Index.md must NOT include the wall-clock time — or every
    minute the daemon will rewrite it for no semantic change.

    Regression: pre-fix, ``render_index_note`` baked
    ``datetime.now().strftime("%Y-%m-%d %H:%M UTC")`` into the body. Two
    syncs straddling a minute boundary would diverge in hash and force a
    second write. The fix derives the timestamp from ``max(updated_at)``
    over the scope's fragments, so when nothing changed, nothing renders.
    """
    _make_decision(storage_with_scope, content="A decision for the index", value=0.70)
    sync_all_scopes(storage_with_scope, cfg)

    index_path = vault / "Wevex" / _scope_slug("project:test") / "00_Index.md"
    assert index_path.exists()
    first = index_path.read_text(encoding="utf-8")

    # Simulate a wall-clock advance by patching datetime in the module —
    # if the renderer still leaks wall-time anywhere, the second render
    # will differ from the first.
    import datetime as _dt

    class _FrozenLater(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return _dt.datetime(2099, 1, 1, 12, 34, 0, tzinfo=tz or _dt.timezone.utc)

    monkeypatch.setattr(obsidian_sync, "datetime", _FrozenLater)
    result = sync_all_scopes(storage_with_scope, cfg)
    # The result must report zero writes for the unchanged scope.
    assert result.notes_written == 0
    second = index_path.read_text(encoding="utf-8")
    assert first == second


def test_decision_slug_uses_date_and_id_prefix():
    from wevex.models import Fragment
    frag = Fragment(
        id="abc123def456",
        type="decision",
        content="My decision headline",
        scope_id="s1",
        owner_id="u1",
        value=0.70,
        created_at="2026-05-22T10:00:00+00:00",
    )
    slug = _decision_slug(frag)
    assert slug.startswith("2026-05-22-")
    assert slug.endswith(frag.id[:6])
    assert "my-decision-headline" in slug
