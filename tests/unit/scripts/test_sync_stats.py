"""Tests for scripts/sync_stats.py (Phase B #12 / audit T2).

Covers the compute-stats helpers (via direct calls against a fixture
repo layout) and the rewrite_claude_md surgery (string-level).

The compute_* helpers walk the real ``REPO_ROOT``, so we test those
against the live repo (asserting structural properties, not exact
counts that change every PR). The rewrite logic is exercised with
controlled string fixtures.
"""

from __future__ import annotations

# Import as a module so we exercise compute_stats / rewrite_claude_md
# directly. The script is intentionally side-effect-free at import time.
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "sync_stats.py"

spec = importlib.util.spec_from_file_location("sync_stats", _SCRIPT)
assert spec and spec.loader
sync_stats = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync_stats)


# ── compute_stats against live repo ─────────────────────────────────


class TestComputeAgainstLiveRepo:
    """Sanity checks against the real repo. Asserts shape, not exact counts."""

    def test_python_files_at_least_500(self) -> None:
        n = sync_stats.count_python_files()
        assert n >= 500, f"expected ≥500 Python files under src/, got {n}"

    def test_ocaml_files_at_least_100(self) -> None:
        assert sync_stats.count_ocaml_files() >= 100

    def test_systemd_units_at_least_50(self) -> None:
        assert sync_stats.count_systemd_units("system") >= 50

    def test_alembic_migrations_at_least_10(self) -> None:
        assert sync_stats.count_alembic_migrations() >= 10

    def test_model_registry_has_expected_keys(self) -> None:
        shape = sync_stats.model_registry_shape()
        assert "total" in shape
        # ADR-011 Phase 1: models/registry.json is gitignored + PostgreSQL-backed,
        # so a fresh checkout (e.g. CI) has no file → {"total": 0}. The status
        # keys are populated only when the file is present (on gmk, or after a
        # `sibyl model export-json`).
        if shape["total"] > 0:
            for status in (
                "production",
                "shadow_production",
                "candidate",
                "experimental",
                "deprecated",
            ):
                assert status in shape, f"missing status key {status}"
            assert shape["total"] >= sum(shape[k] for k in ("production", "deprecated"))

    def test_research_items_at_least_100(self) -> None:
        assert sync_stats.research_registry_count() >= 100


# ── rewrite_claude_md string surgery ────────────────────────────────


def _stats(**overrides) -> dict:
    """Build a stats dict with sensible defaults; overrides win."""
    base = {
        "python_src_files": 941,
        "ocaml_files": 199,
        "systemd_system_units": 215,
        "systemd_user_units": 77,
        "alembic_migrations": 18,
        "model_registry": {
            "total": 99,
            "production": 6,
            "shadow_production": 1,
            "candidate": 4,
            "experimental": 38,
            "deprecated": 50,
        },
        "research_items": 408,
    }
    base.update(overrides)
    return base


def test_rewrite_updates_python_file_count() -> None:
    md = "...navigating the 934-file codebase instead of grepping..."
    out = sync_stats.rewrite_claude_md(md, _stats())
    assert "941-file codebase" in out
    assert "934-file" not in out


def test_rewrite_updates_main_stats_line() -> None:
    md = (
        "- 934 Python source files + 39 R + 7 SQL + 6 Stan + 199 OCaml "
        "(lib+test) + 292 deploy units (215 in `deploy/systemd/` + "
        "77 in `deploy/systemd-user/`), ..., 19 alembic migrations"
    )
    out = sync_stats.rewrite_claude_md(md, _stats())
    assert "- 941 Python source files" in out
    assert "+ 199 OCaml" in out
    assert "292 deploy units" in out
    assert "18 alembic migrations" in out


def test_rewrite_updates_registry_breakdown() -> None:
    md = "98 total registry: 6 prod / 1 shadow / 4 candidate / 37 experimental / 50 deprecated."
    out = sync_stats.rewrite_claude_md(md, _stats())
    assert "99 total registry" in out
    assert "38 experimental" in out


def test_rewrite_updates_research_count() -> None:
    md = "Research registry: 407 items across 22 categories"
    out = sync_stats.rewrite_claude_md(md, _stats())
    assert "Research registry: 408 items" in out


def test_rewrite_updates_deploy_repo_breakdown() -> None:
    md = "(gmk): 290 deploy units in repo (215 system-scope + 75 user-scope)."
    out = sync_stats.rewrite_claude_md(md, _stats())
    assert "292 deploy units in repo" in out
    assert "77 user-scope" in out


def test_rewrite_is_idempotent() -> None:
    """Applying twice produces the same output as applying once."""
    md = (
        "navigating the 100-file codebase ...\n"
        "- 100 Python source files + 50 OCaml (lib+test) + 10 deploy units "
        "(5 in `deploy/systemd/` + 5 in `deploy/systemd-user/`), 2 alembic migrations\n"
        "Research registry: 50 items"
    )
    once = sync_stats.rewrite_claude_md(md, _stats())
    twice = sync_stats.rewrite_claude_md(once, _stats())
    assert once == twice


def test_rewrite_noop_when_already_synced() -> None:
    """No drift → identical text out."""
    md = (
        "navigating the 941-file codebase ...\n"
        "- 941 Python source files + 39 R + 7 SQL + 6 Stan + 199 OCaml "
        "(lib+test) + 292 deploy units (215 in `deploy/systemd/` + "
        "77 in `deploy/systemd-user/`), 18 alembic migrations\n"
    )
    out = sync_stats.rewrite_claude_md(md, _stats())
    assert out == md


def test_rewrite_leaves_unrelated_text_alone() -> None:
    """Lines that don't match a pattern are preserved exactly."""
    md = (
        "Some unrelated paragraph mentioning 999 things and 42 other stuff.\n"
        "Another line that says the cargo cult of 100 monkeys.\n"
    )
    out = sync_stats.rewrite_claude_md(md, _stats())
    assert out == md


# ── CLI subprocess tests ────────────────────────────────────────────


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_json_mode_emits_parseable_dict() -> None:
    proc = _run("--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert "python_src_files" in payload
    assert "model_registry" in payload
    # ADR-011 Phase 1: registry.json is gitignored + PG-backed, so total is 0 in
    # a fresh checkout (CI) and >0 only where the file is present (gmk / export).
    assert payload["model_registry"]["total"] >= 0


def test_help_works() -> None:
    proc = _run("--help")
    assert proc.returncode == 0
    assert "Stats" in proc.stdout


def test_mutually_exclusive_modes() -> None:
    """--check + --apply must error (argparse will catch)."""
    proc = _run("--check", "--apply")
    assert proc.returncode == 2  # argparse usage error
    assert "not allowed" in proc.stderr or "mutually exclusive" in proc.stderr
