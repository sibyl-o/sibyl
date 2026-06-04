"""Shared fixtures for scripts unit tests.

Several script drivers in this package (``cleanup_models``,
``train_crypto_v17_cohort``, …) build a ``ModelRegistry`` with an explicit
``path`` under ``tmp_path`` and expect the default JSON behavior — a clean,
per-test registry holding only what the test wrote. But
``ModelRegistry.__init__`` falls back to ``SIBYL_REGISTRY_BACKEND`` when no
explicit ``backend=`` is passed, so a developer (or the gmk-mirroring ``.env``)
exporting ``SIBYL_REGISTRY_BACKEND=pg`` silently routes those tests through
PostgreSQL — where ``registry.get(...)`` reads the host's real production model
rows. The cohort/cleanup tests then see a registry that is never empty (every
arch looks "already-trained", trim counts are off) and fail.

Mirror ``tests/unit/research/conftest.py``: drop the var at setup so the JSON
default fires. Tests that genuinely want the PG path pass ``backend="pg"``
explicitly (see ``tests/unit/models/test_registry_pg.py``), which runs in the
test body *after* this fixture and wins.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_registry_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the JSON registry default unless a test opts into PG explicitly."""
    monkeypatch.delenv("SIBYL_REGISTRY_BACKEND", raising=False)
