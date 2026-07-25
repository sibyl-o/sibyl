from __future__ import annotations

import importlib.util
from pathlib import Path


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
