"""Tests for sibyl.auditing.checks.domains (Phase B #3)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from sibyl.auditing.checks.domains import (
    _DOMAINS,
    _LIVE_STATUSES,
    _TRAIN_STALENESS_DAYS,
    check_per_domain_live_model_recent,
)

_NOW = datetime.now(UTC)
_FRESH = (_NOW - timedelta(days=5)).isoformat()
_STALE = (_NOW - timedelta(days=_TRAIN_STALENESS_DAYS + 5)).isoformat()


def _registry(*entries: dict) -> dict:
    """Build a registry dict from a list of partial-entry dicts."""
    out: dict = {}
    for i, e in enumerate(entries):
        mid = e.pop("model_id", f"m_{i}")
        out[mid] = e
    return out


def test_emits_one_finding_per_domain(tmp_path: Path) -> None:
    p = tmp_path / "registry.json"
    p.write_text("{}")
    with patch("sibyl.auditing.checks.domains._REGISTRY_PATH", p):
        findings = check_per_domain_live_model_recent()
    assert len(findings) == len(_DOMAINS)


def test_missing_registry_returns_single_info(tmp_path: Path) -> None:
    with patch("sibyl.auditing.checks.domains._REGISTRY_PATH", tmp_path / "nope.json"):
        findings = check_per_domain_live_model_recent()
    assert len(findings) == 1
    assert findings[0].ok is True
    assert "off-host" in findings[0].summary


def test_domain_with_no_live_model_warns(tmp_path: Path) -> None:
    """Crypto has no production/shadow/candidate model — flag WARN."""
    reg = _registry(
        {"model_id": "crypto_v1", "domain": "crypto", "status": "deprecated"},
        {
            "model_id": "equities_v7",
            "domain": "equities",
            "status": "production",
            "trained_at": _FRESH,
        },
    )
    p = tmp_path / "registry.json"
    p.write_text(json.dumps(reg))
    with patch("sibyl.auditing.checks.domains._REGISTRY_PATH", p):
        findings = check_per_domain_live_model_recent()
    crypto = next(f for f in findings if f.detail.get("domain") == "crypto")
    assert crypto.ok is False
    assert "no live model" in crypto.summary


def test_domain_with_stale_live_model_warns(tmp_path: Path) -> None:
    reg = _registry(
        {
            "model_id": "nfl_v3",
            "domain": "nfl",
            "status": "production",
            "trained_at": _STALE,
        },
    )
    p = tmp_path / "registry.json"
    p.write_text(json.dumps(reg))
    with patch("sibyl.auditing.checks.domains._REGISTRY_PATH", p):
        findings = check_per_domain_live_model_recent()
    nfl = next(f for f in findings if f.detail.get("domain") == "nfl")
    assert nfl.ok is False
    assert "stale" in nfl.summary
    assert nfl.detail["age_days"] > _TRAIN_STALENESS_DAYS


def test_domain_with_fresh_live_model_is_info(tmp_path: Path) -> None:
    reg = _registry(
        {
            "model_id": "weather_v2",
            "domain": "weather",
            "status": "production",
            "trained_at": _FRESH,
        },
    )
    p = tmp_path / "registry.json"
    p.write_text(json.dumps(reg))
    with patch("sibyl.auditing.checks.domains._REGISTRY_PATH", p):
        findings = check_per_domain_live_model_recent()
    weather = next(f for f in findings if f.detail.get("domain") == "weather")
    assert weather.ok is True
    assert weather.detail["age_days"] <= _TRAIN_STALENESS_DAYS


def test_picks_most_recent_when_multiple_live_entries(tmp_path: Path) -> None:
    """If a domain has both a fresh production and an older shadow, picks fresh."""
    reg = _registry(
        {
            "model_id": "mlb_old",
            "domain": "mlb",
            "status": "production",
            "trained_at": _STALE,
        },
        {
            "model_id": "mlb_new",
            "domain": "mlb",
            "status": "shadow_production",
            "trained_at": _FRESH,
        },
    )
    p = tmp_path / "registry.json"
    p.write_text(json.dumps(reg))
    with patch("sibyl.auditing.checks.domains._REGISTRY_PATH", p):
        findings = check_per_domain_live_model_recent()
    mlb = next(f for f in findings if f.detail.get("domain") == "mlb")
    assert mlb.ok is True
    assert mlb.detail["model_id"] == "mlb_new"


def test_unparseable_trained_at_warns(tmp_path: Path) -> None:
    reg = _registry(
        {
            "model_id": "nhl_v1",
            "domain": "nhl",
            "status": "production",
            "trained_at": "not-a-date",
        },
    )
    p = tmp_path / "registry.json"
    p.write_text(json.dumps(reg))
    with patch("sibyl.auditing.checks.domains._REGISTRY_PATH", p):
        findings = check_per_domain_live_model_recent()
    nhl = next(f for f in findings if f.detail.get("domain") == "nhl")
    assert nhl.ok is False
    assert "unparseable" in nhl.summary


def test_live_statuses_constant() -> None:
    """Documents the contract: production + shadow_production + paper_active
    (WS1) + candidate — the statuses that count as a domain having a live/active
    model for wiring-coverage purposes."""
    assert _LIVE_STATUSES == frozenset(
        {"production", "shadow_production", "paper_active", "candidate"}
    )
