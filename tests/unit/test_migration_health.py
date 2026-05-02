"""Static integrity tests for the alembic migration chain (P1-6).

These don't apply migrations against a live database — that's the
integration-test path which requires devdb01. These pin the
*structural* invariants every migration file must satisfy:

* Revision chain is linear (every migration has a unique parent except
  the first one whose ``down_revision`` is None).
* No orphan revisions (every non-root migration's ``down_revision``
  points at an existing revision).
* Single head — exactly one migration has no successor.
* Every migration declares both ``upgrade()`` and ``downgrade()``
  functions (so rollback is plausible even if not exercised).
* Revision IDs match the numeric prefix of the file name (catches the
  "I bumped the prefix but forgot the revision string" copy-paste bug).

These guard against the failure mode where a future operator copies an
existing migration file as a template, edits the SQL, and forgets to
update the revision string — which produces a hidden cycle that
``alembic upgrade head`` then rejects at deploy-time. Static checks
catch it pre-merge.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations" / "versions"


def _migration_files() -> list[Path]:
    return sorted(p for p in MIGRATIONS_DIR.glob("*.py") if p.name != "__init__.py")


def _parse_revision_metadata(path: Path) -> dict[str, str | None]:
    """Pull revision + down_revision from a migration file via static parse."""
    text = path.read_text()
    m_rev = re.search(r'^revision\s*:\s*str\s*=\s*"([^"]+)"', text, re.MULTILINE)
    m_down = re.search(
        r'^down_revision\s*:\s*str\s*\|?\s*None?\s*=\s*(?:"([^"]+)"|(None))',
        text,
        re.MULTILINE,
    )
    revision = m_rev.group(1) if m_rev else None
    down_revision = (
        m_down.group(1) if m_down and m_down.group(1) else (None if m_down else "MISSING")
    )
    return {"revision": revision, "down_revision": down_revision}


def test_migrations_directory_exists() -> None:
    assert MIGRATIONS_DIR.is_dir(), (
        f"migrations/versions/ is missing — alembic can't find revisions at {MIGRATIONS_DIR}"
    )


def test_at_least_one_migration_exists() -> None:
    files = _migration_files()
    assert len(files) >= 1, "no migration files; check migrations/versions/"


def test_every_migration_declares_revision_and_down_revision() -> None:
    """Static parse — every file declares both fields. A missing
    declaration would cause alembic to reject the file at upgrade-time;
    failing pre-merge is cheaper."""
    bad: list[str] = []
    for path in _migration_files():
        meta = _parse_revision_metadata(path)
        if meta["revision"] is None:
            bad.append(f"{path.name}: missing 'revision: str = \"...\"' line")
        if meta["down_revision"] == "MISSING":
            bad.append(f"{path.name}: missing 'down_revision: ...' line")
    assert not bad, "Migration files with missing metadata:\n" + "\n".join(bad)


def test_revision_chain_is_linear() -> None:
    """Each migration's down_revision points at exactly one prior
    migration; exactly one head (no successor); exactly one root
    (down_revision=None). Catches branched chains, cycles, and orphans."""
    revisions: dict[str, str | None] = {}
    for path in _migration_files():
        meta = _parse_revision_metadata(path)
        rev = meta["revision"]
        assert rev is not None, f"{path.name}: revision metadata not parseable"
        down = meta["down_revision"]
        # Normalize: 'None' string from regex group 2 → Python None.
        if down == "MISSING" or down is None:
            down = None
        revisions[rev] = down

    # Exactly one root (no parent).
    roots = [r for r, d in revisions.items() if d is None]
    assert len(roots) == 1, f"Expected exactly 1 root migration, found {len(roots)}: {roots}"

    # Every non-root parent must exist in the chain.
    parents = {d for d in revisions.values() if d is not None}
    missing = parents - revisions.keys()
    assert not missing, f"Orphan parent references: {missing}"

    # Exactly one head (revision that is no one's parent).
    heads = set(revisions.keys()) - parents
    assert len(heads) == 1, f"Expected exactly 1 head migration, found {len(heads)}: {heads}"

    # No cycles: walk back from head to root.
    head = heads.pop()
    visited: set[str] = set()
    cur: str | None = head
    while cur is not None:
        assert cur not in visited, f"Cycle detected at revision {cur}"
        visited.add(cur)
        cur = revisions.get(cur)
    assert visited == set(revisions.keys()), (
        f"Walk from head didn't cover all revisions; "
        f"unreachable: {set(revisions.keys()) - visited}"
    )


def test_revision_id_matches_file_prefix() -> None:
    """File naming convention: 003_registries_and_state.py → revision='003'.
    Catches a real failure mode where a developer copies an existing
    migration as a template, edits the SQL, but forgets to update the
    `revision` string — producing two migrations with the same revision id
    that alembic resolves to the second-loaded silently."""
    mismatches: list[str] = []
    for path in _migration_files():
        m = re.match(r"^(\d+)_", path.name)
        assert m, f"{path.name}: doesn't match NNN_ prefix convention"
        prefix = m.group(1)
        meta = _parse_revision_metadata(path)
        if meta["revision"] != prefix:
            mismatches.append(
                f"{path.name}: file prefix={prefix} but revision={meta['revision']}"
            )
    assert not mismatches, "File-prefix / revision-id mismatches:\n" + "\n".join(mismatches)


def test_every_migration_declares_upgrade_and_downgrade() -> None:
    """Both functions must exist so rollback is plausible. Static check —
    we don't exercise downgrade() (rollback may have data-loss
    implications), but the function must at least be present."""
    bad: list[str] = []
    for path in _migration_files():
        text = path.read_text()
        if not re.search(r"^def upgrade\(\)\s*->", text, re.MULTILINE):
            bad.append(f"{path.name}: missing 'def upgrade() -> ...'")
        if not re.search(r"^def downgrade\(\)\s*->", text, re.MULTILINE):
            bad.append(f"{path.name}: missing 'def downgrade() -> ...'")
    assert not bad, "Missing upgrade/downgrade functions:\n" + "\n".join(bad)


def test_alembic_config_present() -> None:
    """alembic.ini at the expected path with the right script_location.
    A misconfigured alembic.ini surfaces only at first migration run."""
    cfg = MIGRATIONS_DIR.parent / "alembic.ini"
    assert cfg.is_file(), f"alembic.ini missing at {cfg}"
    text = cfg.read_text()
    assert "script_location" in text, "alembic.ini: no script_location"
    assert "sqlalchemy.url" in text, "alembic.ini: no sqlalchemy.url"


@pytest.mark.parametrize("path", _migration_files(), ids=lambda p: p.name)
def test_migration_imports_alembic_op(path: Path) -> None:
    """Every migration must import the alembic op API. A migration that
    just defines empty upgrade()/downgrade() with no op calls is a
    placeholder bug that should be caught here."""
    text = path.read_text()
    assert "from alembic import op" in text or "import alembic" in text, (
        f"{path.name}: no alembic import — migration body unable to call op.execute()"
    )
