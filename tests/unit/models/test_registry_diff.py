"""Tests for sibyl.models.registry_diff.

Covers the four shapes ``compare_backends`` produces: full sync, missing
JSON file, status mismatch (live + non-live), and PG-unavailable.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.models.registry_diff import (
    LIVE_STATUSES,
    ModelDrift,
    RegistryDiff,
    compare_backends,
)


class FakeDB:
    """Minimal duck-typed stand-in for ``SibylDatabase``."""

    def __init__(self, rows: list[dict[str, str]]):
        self._rows = rows

    def fetch_all_dicts(self, _sql: str, _params: object = None) -> list[dict[str, str]]:
        return list(self._rows)


class FailingDB:
    def fetch_all_dicts(self, _sql: str, _params: object = None) -> list[dict[str, str]]:
        msg = "simulated pg outage"
        raise RuntimeError(msg)


def _write_registry(path: Path, entries: dict[str, dict[str, str]]) -> None:
    path.write_text(json.dumps(entries))


def test_pg_unavailable_returns_one_sided(tmp_path: Path) -> None:
    """When db= raises (or returns no rows), pg_available=False and json_count holds."""
    reg = tmp_path / "registry.json"
    _write_registry(reg, {"crypto_v1": {"domain": "crypto", "status": "production"}})
    diff = compare_backends(json_path=reg, db=FailingDB())
    assert diff.pg_available is False
    assert diff.json_count == 1
    assert diff.pg_count == 0
    assert "simulated pg outage" in diff.pg_error


def test_full_sync_no_drift(tmp_path: Path) -> None:
    reg = tmp_path / "registry.json"
    _write_registry(
        reg,
        {
            "crypto_v1": {"domain": "crypto", "status": "production"},
            "equities_v7": {"domain": "equities", "status": "production"},
        },
    )
    db = FakeDB(
        [
            {"model_id": "crypto_v1", "domain": "crypto", "status": "production"},
            {"model_id": "equities_v7", "domain": "equities", "status": "production"},
        ]
    )
    diff = compare_backends(json_path=reg, db=db)
    assert diff.pg_available is True
    assert diff.json_count == 2
    assert diff.pg_count == 2
    assert diff.drifts == []
    assert diff.has_any_drift() is False
    assert diff.has_block_deploy() is False


def test_status_mismatch_on_live_status_is_block_deploy(tmp_path: Path) -> None:
    """The audit T1 case: JSON says deprecated, PG says production."""
    reg = tmp_path / "registry.json"
    _write_registry(
        reg,
        {"economics_bayesian_v3": {"domain": "economics", "status": "deprecated"}},
    )
    db = FakeDB(
        [{"model_id": "economics_bayesian_v3", "domain": "economics", "status": "production"}]
    )
    diff = compare_backends(json_path=reg, db=db)
    assert diff.pg_available is True
    assert len(diff.drifts) == 1
    d = diff.drifts[0]
    assert d.model_id == "economics_bayesian_v3"
    assert d.json_status == "deprecated"
    assert d.pg_status == "production"
    assert d.kind == "status_mismatch"
    assert d.involves_live is True
    assert diff.has_block_deploy() is True


def test_status_mismatch_off_live_is_warn_not_block(tmp_path: Path) -> None:
    """experimental ↔ deprecated drift is WARN-level, not BLOCK_DEPLOY."""
    reg = tmp_path / "registry.json"
    _write_registry(
        reg,
        {"crypto_v9": {"domain": "crypto", "status": "experimental"}},
    )
    db = FakeDB([{"model_id": "crypto_v9", "domain": "crypto", "status": "deprecated"}])
    diff = compare_backends(json_path=reg, db=db)
    assert len(diff.drifts) == 1
    assert diff.drifts[0].involves_live is False
    assert diff.has_any_drift() is True
    assert diff.has_block_deploy() is False


def test_only_in_json(tmp_path: Path) -> None:
    reg = tmp_path / "registry.json"
    _write_registry(reg, {"orphan_v1": {"domain": "crypto", "status": "experimental"}})
    db = FakeDB([])
    diff = compare_backends(json_path=reg, db=db)
    assert len(diff.drifts) == 1
    assert diff.drifts[0].kind == "only_in_json"
    assert diff.drifts[0].pg_status is None


def test_only_in_pg(tmp_path: Path) -> None:
    reg = tmp_path / "registry.json"
    _write_registry(reg, {})
    db = FakeDB([{"model_id": "ghost_v1", "domain": "crypto", "status": "production"}])
    diff = compare_backends(json_path=reg, db=db)
    assert len(diff.drifts) == 1
    assert diff.drifts[0].kind == "only_in_pg"
    assert diff.drifts[0].json_status is None
    assert diff.drifts[0].involves_live is True
    assert diff.has_block_deploy() is True


def test_domain_filter(tmp_path: Path) -> None:
    reg = tmp_path / "registry.json"
    _write_registry(
        reg,
        {
            "crypto_v9": {"domain": "crypto", "status": "experimental"},
            "economics_bayesian_v3": {"domain": "economics", "status": "deprecated"},
        },
    )
    db = FakeDB(
        [
            {"model_id": "crypto_v9", "domain": "crypto", "status": "deprecated"},
            {"model_id": "economics_bayesian_v3", "domain": "economics", "status": "production"},
        ]
    )
    diff = compare_backends(json_path=reg, db=db).filter(domain="economics")
    assert len(diff.drifts) == 1
    assert diff.drifts[0].domain == "economics"
    # filter() preserves overall counts; only the drift list narrows
    assert diff.json_count == 2
    assert diff.pg_count == 2


def test_filter_passthrough_when_no_domain(tmp_path: Path) -> None:
    reg = tmp_path / "registry.json"
    _write_registry(reg, {})
    diff = compare_backends(json_path=reg, db=FakeDB([]))
    assert diff.filter(domain=None) is diff


def test_missing_registry_file_raises_nothing_returns_empty_json(tmp_path: Path) -> None:
    diff = compare_backends(json_path=tmp_path / "nope.json", db=FakeDB([]))
    assert diff.json_count == 0
    assert diff.pg_count == 0
    assert diff.drifts == []


def test_malformed_registry_top_level_raises(tmp_path: Path) -> None:
    reg = tmp_path / "registry.json"
    reg.write_text("[]")  # list, not dict
    with pytest.raises(ValueError, match="not a dict"):
        compare_backends(json_path=reg, db=FakeDB([]))


def test_live_statuses_constant() -> None:
    """Documenting the contract: trader-serving = production + shadow_production
    + paper_active (WS1 — a drift on the paper-active tier misroutes the paper
    surface, so it counts as a live/serving drift)."""
    assert LIVE_STATUSES == frozenset({"production", "shadow_production", "paper_active"})


def test_model_drift_is_frozen() -> None:
    d = ModelDrift(model_id="x", domain="crypto", json_status="production", pg_status="deprecated")
    with pytest.raises((AttributeError, Exception)):  # noqa: BLE001
        d.model_id = "y"  # type: ignore[misc]


def test_registry_diff_default_construction() -> None:
    """RegistryDiff() defaults to empty/safe state."""
    d = RegistryDiff(pg_available=False)
    assert d.json_count == 0
    assert d.pg_count == 0
    assert d.drifts == []
    assert d.has_any_drift() is False
