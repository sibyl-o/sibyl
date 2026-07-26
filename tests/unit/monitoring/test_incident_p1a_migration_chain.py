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


def _load(p: Path):
    spec = importlib.util.spec_from_file_location(p.stem, p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_057_chains_off_056():
    m = _load(Path("migrations/versions/057_incidents_last_projected.py"))
    assert m.revision == "057"
    assert m.down_revision == "056"
    assert callable(m.upgrade) and callable(m.downgrade)
