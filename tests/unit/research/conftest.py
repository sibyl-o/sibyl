"""Shared fixtures for research unit tests.

Most tests in this package exercise the **JSON-backed** ``ResearchRegistry``
(and the digest pipeline that builds on it): they hand the constructor an
explicit ``path``/``registry_dir`` under ``tmp_path`` and expect the default
JSON behavior. But ``ResearchRegistry.__init__`` falls back to
``SIBYL_REGISTRY_BACKEND`` when no explicit ``backend=`` is passed, so a
developer (or the gmk-mirroring ``.env``) exporting ``SIBYL_REGISTRY_BACKEND=pg``
silently routes those tests through PostgreSQL — where they read the host's
real registry rows and blow up (e.g. ``_json_or`` choking on a plain-text
``notes`` field).

Mirror ``tests/unit/monitoring/conftest.py``: drop the var at setup so the
JSON default fires. Tests that genuinely want the PG path pass
``backend="pg"`` explicitly (see ``test_registry_pg.py``), which runs in the
test body *after* this fixture and wins.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_registry_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the JSON registry default unless a test opts into PG explicitly."""
    monkeypatch.delenv("SIBYL_REGISTRY_BACKEND", raising=False)
