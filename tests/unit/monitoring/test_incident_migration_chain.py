"""The 056 migration must chain cleanly off the current head (055)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

# Loading a migration module directly runs its `from alembic import op` import.
# alembic lives behind the optional `db` extra (pyproject.toml), which the
# CI `test` job's matrix does not install — skip cleanly there rather than
# fail, matching the repo's existing importorskip("torch")-style convention
# for optional-extra-gated tests.
pytest.importorskip("alembic")


def _load(mod_path: Path):
    spec = importlib.util.spec_from_file_location(mod_path.stem, mod_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_056_chains_off_055():
    base = Path("migrations/versions")
    m = _load(base / "056_incidents.py")
    assert m.revision == "056"
    assert m.down_revision == "055"


def test_056_upgrade_downgrade_defined():
    m = _load(Path("migrations/versions/056_incidents.py"))
    assert callable(m.upgrade)
    assert callable(m.downgrade)
