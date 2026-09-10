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


@pytest.fixture(autouse=True)
def _isolate_hook_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Point the Claude Code hook logs at a tmp dir — never the operator's live ones.

    The hooks resolve ``hook_blocks.log`` / ``citation_lint.log`` under
    ``$CLAUDE_CONFIG_DIR/projects/<main-checkout slug>/`` unless
    ``SIBYL_HOOK_BLOCKS_LOG`` / ``SIBYL_CITATION_LINT_LOG`` override them
    (``_claude_hook_common.state_file``). Two garbage-payload tests set NEITHER,
    so on 2026-09-10 six runs of this suite appended twelve ``hook_error`` rows
    to the operator's REAL ``~/.claude/projects/-Users-dro-rice-sibyl/
    hook_blocks.log`` — where they read as a live harness incompatibility
    (#2169) rather than as their own test output. ``test_action_predicates.py``
    escaped only because its ``_run`` happened to set the var, which is exactly
    why that hook is missing from the live log while the other two are in it.

    A test must not be able to write there AT ALL, so this is autouse rather
    than three more per-test env dicts. Tests that read the log back still pass
    an explicit ``env=`` to the subprocess, which wins.
    """
    d = tmp_path_factory.mktemp("hook_logs")
    monkeypatch.setenv("SIBYL_HOOK_BLOCKS_LOG", str(d / "hook_blocks.log"))
    monkeypatch.setenv("SIBYL_CITATION_LINT_LOG", str(d / "citation_lint.log"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(d / "claude"))
