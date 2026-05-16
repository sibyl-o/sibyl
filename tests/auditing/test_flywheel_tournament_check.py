"""Tests for sibyl.auditing.checks.flywheel (Phase B #2, audit W1)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.auditing.checks.flywheel import (
    _LIVENESS_THRESHOLD_S,
    check_per_domain_tournament_liveness,
)

_FRESH = (datetime.now(UTC) - timedelta(days=1)).isoformat()
_STALE = (datetime.now(UTC) - timedelta(days=20)).isoformat()


def _write_leaderboard(path: Path, *, last_updated: str | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict = {"rounds": [], "leaderboard": []}
    if last_updated is not None:
        payload["last_updated"] = last_updated
    path.write_text(json.dumps(payload))


def test_emits_one_finding_per_supported_domain(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    # Reset registry singleton cache so chdir takes effect on default_state_path
    from sibyl.research import tournament_registry as treg

    monkeypatch.setattr(treg, "_INSTANCES", {})

    findings = check_per_domain_tournament_liveness()

    from sibyl.research.tournament_registry import SUPPORTED_DOMAINS

    assert len(findings) == len(SUPPORTED_DOMAINS), (
        f"expected one finding per domain, got {len(findings)} for {len(SUPPORTED_DOMAINS)} domains"
    )


def test_missing_leaderboard_is_warn(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    from sibyl.research import tournament_registry as treg

    monkeypatch.setattr(treg, "_INSTANCES", {})

    findings = check_per_domain_tournament_liveness()
    crypto = next(f for f in findings if f.detail.get("domain") == "crypto")
    assert crypto.severity == "warn"
    assert crypto.ok is False
    assert "missing" in crypto.summary
    assert "tournament_state_crypto.json" in crypto.detail["path"]


def test_fresh_leaderboard_is_info_for_non_equities(tmp_path: Path, monkeypatch) -> None:
    """Non-equities domains use the suffix path. Verify with crypto."""
    monkeypatch.chdir(tmp_path)
    from sibyl.research import tournament_registry as treg

    monkeypatch.setattr(treg, "_INSTANCES", {})
    _write_leaderboard(
        tmp_path / "data" / "research" / "tournament_state_crypto.json",
        last_updated=_FRESH,
    )

    findings = check_per_domain_tournament_liveness()
    cr = next(f for f in findings if f.detail.get("domain") == "crypto")
    assert cr.severity == "info"
    assert cr.ok is True
    assert cr.detail["age_seconds"] < _LIVENESS_THRESHOLD_S


def test_fresh_leaderboard_is_info_for_equities_legacy_path(tmp_path: Path, monkeypatch) -> None:
    """Equities uses the legacy `tournament_state.json` (no suffix)."""
    monkeypatch.chdir(tmp_path)
    from sibyl.research import tournament_registry as treg

    monkeypatch.setattr(treg, "_INSTANCES", {})
    _write_leaderboard(
        tmp_path / "data" / "research" / "tournament_state.json",
        last_updated=_FRESH,
    )

    findings = check_per_domain_tournament_liveness()
    eq = next(f for f in findings if f.detail.get("domain") == "equities")
    assert eq.severity == "info"
    assert eq.ok is True


def test_stale_leaderboard_is_warn(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    from sibyl.research import tournament_registry as treg

    monkeypatch.setattr(treg, "_INSTANCES", {})
    _write_leaderboard(
        tmp_path / "data" / "research" / "tournament_state_nfl.json",
        last_updated=_STALE,
    )

    findings = check_per_domain_tournament_liveness()
    nfl = next(f for f in findings if f.detail.get("domain") == "nfl")
    assert nfl.severity == "warn"
    assert nfl.ok is False
    assert "stale" in nfl.summary
    assert nfl.detail["age_seconds"] > _LIVENESS_THRESHOLD_S


def test_malformed_leaderboard_is_warn(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    from sibyl.research import tournament_registry as treg

    monkeypatch.setattr(treg, "_INSTANCES", {})
    p = tmp_path / "data" / "research" / "tournament_state_mlb.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"rounds": [], "leaderboard": []}))  # no last_updated

    findings = check_per_domain_tournament_liveness()
    mlb = next(f for f in findings if f.detail.get("domain") == "mlb")
    assert mlb.severity == "warn"
    assert "malformed" in mlb.summary


def test_corrupt_leaderboard_surfaces_as_factory_error(tmp_path: Path, monkeypatch) -> None:
    """A corrupt leaderboard JSON makes Tournament.__init__ raise during
    state load, so the user-facing finding is "factory raised" rather
    than "malformed". Either way the check fires WARN with the
    JSONDecodeError captured in detail.factory_error — operator can act.
    """
    monkeypatch.chdir(tmp_path)
    from sibyl.research import tournament_registry as treg

    monkeypatch.setattr(treg, "_INSTANCES", {})
    p = tmp_path / "data" / "research" / "tournament_state_nhl.json"
    p.parent.mkdir(parents=True)
    p.write_text("{not json")

    findings = check_per_domain_tournament_liveness()
    nhl = next(f for f in findings if f.detail.get("domain") == "nhl")
    assert nhl.severity == "warn"
    assert "factory raised" in nhl.summary
    # The JSONDecodeError message contains 'Expecting' or 'double quotes' —
    # exact wording varies by Python version, so just assert the field is
    # populated with a JSON-parser-shaped error.
    assert nhl.detail["factory_error"]
    assert any(
        token in nhl.detail["factory_error"].lower() for token in ("json", "expecting", "quote")
    )


def test_factory_raise_is_warn(monkeypatch) -> None:
    """If get_tournament_or_none raises for a domain, that's WARN."""
    from sibyl.auditing.checks import flywheel
    from sibyl.research import tournament_registry as treg

    def boom(domain):
        raise RuntimeError(f"factory broken for {domain}")

    monkeypatch.setattr(treg, "get_tournament_or_none", boom)
    # Patch the local re-import path inside check_per_domain_tournament_liveness
    import sibyl.research.tournament_registry as treg_mod

    monkeypatch.setattr(treg_mod, "get_tournament_or_none", boom)

    findings = flywheel.check_per_domain_tournament_liveness()
    # Each domain should emit a warn finding due to the factory raising
    assert all(f.severity == "warn" for f in findings)
    assert all("factory raised" in f.summary for f in findings)


def test_registry_import_failure_is_info_not_warn(monkeypatch) -> None:
    """If the tournament_registry module fails to import, return INFO-OK."""
    import sys

    # Pre-emptively poison sys.modules so the lazy import inside the
    # check raises ImportError. We need to stash and restore the
    # original to avoid breaking other tests via session-scoped state.
    sentinel_already_imported = "sibyl.research.tournament_registry" in sys.modules

    monkeypatch.setitem(sys.modules, "sibyl.research.tournament_registry", None)

    from sibyl.auditing.checks import flywheel

    findings = flywheel.check_per_domain_tournament_liveness()
    assert len(findings) == 1
    assert findings[0].severity == "info"
    assert findings[0].ok is True
    assert "import failed" in findings[0].summary
    # Cleanup is automatic via monkeypatch — sentinel just documents intent
    _ = sentinel_already_imported
