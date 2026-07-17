"""Tests for drift policy + DriftEvaluator."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.positions.drift import (
    ABSOLUTE_CENTS_FLOOR,
    DEFAULT_POLICY,
    DriftEvaluator,
    DriftThresholds,
    _cents_exceeds,
    _exceeds,
    _match_policy,
)
from sibyl.positions.ledger import Position


def _pos(
    *,
    account: str = "live:equities-alpaca",
    contract_id: str = "AAPL",
    side: str = "BUY",
    local_qty: int = 10,
    local_basis_cents: int = 18500,
    drift_qty: int = 0,
    drift_cents: int = 0,
) -> Position:
    ts = datetime(2026, 5, 4, tzinfo=UTC)
    return Position(
        id=1,
        domain="equities",
        account=account,
        broker="alpaca",
        contract_id=contract_id,
        side=side,
        local_qty=local_qty,
        local_basis_cents=local_basis_cents,
        local_updated_ts=ts,
        local_source="test",
        broker_qty=local_qty - drift_qty,
        broker_basis_cents=local_basis_cents - drift_cents,
        broker_reconciled_ts=ts,
        drift_qty=drift_qty,
        drift_cents=drift_cents,
        version=0,
        extras={},
        created_at=ts,
    )


# ── _match_policy ─────────────────────────────────────────────────────


class TestMatchPolicy:
    def test_exact_match_wins(self) -> None:
        policy = {
            "paper:*": DriftThresholds(qty_pct=10.0),
            "paper:equities": DriftThresholds(qty_pct=2.0),
        }
        assert _match_policy("paper:equities", policy).qty_pct == 2.0

    def test_longest_wildcard_prefix_wins(self) -> None:
        policy = {
            "live:*": DriftThresholds(qty_pct=10.0),
            "live:equities-*": DriftThresholds(qty_pct=5.0),
        }
        # "live:equities-" is longer than "live:" — should win.
        assert _match_policy("live:equities-alpaca", policy).qty_pct == 5.0

    def test_no_match_falls_back_to_zero_tolerance(self) -> None:
        policy = {"paper:*": DriftThresholds(qty_pct=5.0)}
        assert _match_policy("research:festina", policy) == DriftThresholds()

    def test_broker_paper_alpaca_matches_default_policy(self) -> None:
        # 2026-07-17 RC-1 follow-up: the realness-derived rename must keep
        # Alpaca's rounding slack. An unmatched account falls back to
        # DriftThresholds() zero tolerance — which would turn ANY nonzero
        # drift on the renamed account into a CRITICAL escalation.
        assert _match_policy("broker-paper:equities-alpaca", DEFAULT_POLICY) == DriftThresholds(
            qty_pct=5.0, cents_pct=5.0
        )


# ── _exceeds ──────────────────────────────────────────────────────────


class TestExceeds:
    def test_zero_pct_with_zero_drift_is_ok(self) -> None:
        assert _exceeds(value=0, base=10000, pct=0.0) is False

    def test_within_pct_is_ok(self) -> None:
        assert _exceeds(value=400, base=10000, pct=5.0) is False

    def test_over_pct_exceeds(self) -> None:
        assert _exceeds(value=600, base=10000, pct=5.0) is True

    def test_negative_drift_uses_abs(self) -> None:
        assert _exceeds(value=-600, base=10000, pct=5.0) is True

    def test_no_floor_in_qty_path(self) -> None:
        # 1-share drift on 10 shares = 10% — must trip even though both
        # are tiny in absolute terms.
        assert _exceeds(value=1, base=10, pct=5.0) is True


class TestCentsExceeds:
    def test_floor_suppresses_tiny_drifts(self) -> None:
        assert _cents_exceeds(value=10, base=20, pct=0.0) is False

    def test_above_floor_falls_back_to_pct_check(self) -> None:
        assert _cents_exceeds(value=10, base=200, pct=0.0) is True
        assert _cents_exceeds(value=4, base=200, pct=5.0) is False

    def test_floor_does_not_apply_when_base_above_floor(self) -> None:
        # Even tiny drift trips when the position is large.
        assert _cents_exceeds(value=20, base=10000, pct=0.0) is True


# ── DriftEvaluator ────────────────────────────────────────────────────


@pytest.fixture
def fake_ledger() -> MagicMock:
    led = MagicMock()
    led.drift_rows.return_value = []
    return led


class TestDriftEvaluator:
    def test_clean_ledger_yields_empty_report(self, fake_ledger) -> None:
        ev = DriftEvaluator(ledger=fake_ledger)
        report = ev.evaluate()
        assert report.has_breach is False
        assert report.n_positions_checked == 0

    def test_paper_zero_tolerance_breaches_on_any_drift(self, fake_ledger) -> None:
        # paper:* → 0% qty, 0% cents. Any drift above the floor is a breach.
        fake_ledger.drift_rows.return_value = [
            _pos(
                account="paper:economics", local_qty=100, local_basis_cents=10000, drift_cents=200
            ),
        ]
        ev = DriftEvaluator(ledger=fake_ledger)
        report = ev.evaluate()
        assert len(report.breaches) == 1
        assert report.breaches[0].cents_breach is True

    def test_live_alpaca_5pct_tolerates_small_drift(self, fake_ledger) -> None:
        # 4¢ drift on $185 basis = ~0.02% → well under 5%.
        fake_ledger.drift_rows.return_value = [
            _pos(account="live:equities-alpaca", drift_cents=4),
        ]
        ev = DriftEvaluator(ledger=fake_ledger)
        report = ev.evaluate()
        assert report.has_breach is False

    def test_live_alpaca_5pct_catches_large_drift(self, fake_ledger) -> None:
        # 1500¢ drift on 18500¢ basis = ~8% → above 5% policy.
        fake_ledger.drift_rows.return_value = [
            _pos(account="live:equities-alpaca", drift_cents=1500),
        ]
        ev = DriftEvaluator(ledger=fake_ledger)
        report = ev.evaluate()
        assert len(report.breaches) == 1
        assert report.breaches[0].cents_breach is True
        assert "basis drift 1500" in report.breaches[0].reasons[0]

    def test_qty_and_cents_can_breach_independently(self, fake_ledger) -> None:
        # 1-share drift on 10 shares = 10% → breach. cents drift = 0 → ok.
        fake_ledger.drift_rows.return_value = [
            _pos(
                account="live:equities-alpaca",
                local_qty=10,
                drift_qty=1,
                drift_cents=0,
            ),
        ]
        ev = DriftEvaluator(ledger=fake_ledger)
        report = ev.evaluate()
        assert len(report.breaches) == 1
        assert report.breaches[0].qty_breach is True
        assert report.breaches[0].cents_breach is False

    def test_floor_lets_tiny_position_pass_at_zero_pct(self, fake_ledger) -> None:
        # 30¢ drift, 40¢ base — below floor of 50¢.
        fake_ledger.drift_rows.return_value = [
            _pos(account="paper:vrp", local_qty=1, local_basis_cents=40, drift_cents=30),
        ]
        ev = DriftEvaluator(ledger=fake_ledger)
        report = ev.evaluate()
        assert report.has_breach is False

    def test_unknown_account_defaults_to_zero_tolerance(self, fake_ledger) -> None:
        fake_ledger.drift_rows.return_value = [
            _pos(account="research:festina", local_qty=10, local_basis_cents=1000, drift_cents=100),
        ]
        ev = DriftEvaluator(ledger=fake_ledger)
        report = ev.evaluate()
        # No policy match → default zero tolerance → breach.
        assert report.has_breach is True


# ── DEFAULT_POLICY sanity ─────────────────────────────────────────────


class TestDefaultPolicy:
    def test_paper_is_zero_tolerance(self) -> None:
        assert DEFAULT_POLICY["paper:*"].qty_pct == 0.0
        assert DEFAULT_POLICY["paper:*"].cents_pct == 0.0

    def test_alpaca_has_rounding_slack(self) -> None:
        assert DEFAULT_POLICY["live:equities-alpaca"].qty_pct == 5.0

    def test_broker_paper_alpaca_has_same_slack(self) -> None:
        # Same broker API, same rounding noise — the realness of the money
        # doesn't change the drift tolerance (2026-07-17 RC-1 follow-up).
        assert DEFAULT_POLICY["broker-paper:equities-alpaca"].qty_pct == 5.0
        assert DEFAULT_POLICY["broker-paper:equities-alpaca"].cents_pct == 5.0

    def test_kalshi_is_zero_tolerance(self) -> None:
        # Integer contracts; expect exact match.
        assert DEFAULT_POLICY["live:kalshi"].qty_pct == 0.0

    def test_floor_is_50_cents(self) -> None:
        assert ABSOLUTE_CENTS_FLOOR == 50


# ── DriftReport / Breach serialization ────────────────────────────────


class TestSerialization:
    def test_breach_to_dict_includes_reasons(self, fake_ledger) -> None:
        fake_ledger.drift_rows.return_value = [
            _pos(
                account="paper:economics", local_qty=100, local_basis_cents=10000, drift_cents=200
            ),
        ]
        ev = DriftEvaluator(ledger=fake_ledger)
        report = ev.evaluate()
        d = report.breaches[0].to_dict()
        assert d["account"] == "paper:economics"
        assert d["cents_breach"] is True
        assert d["reasons"]

    def test_report_to_dict(self, fake_ledger) -> None:
        ev = DriftEvaluator(ledger=fake_ledger)
        d = ev.evaluate().to_dict()
        assert d["n_positions_checked"] == 0
        assert d["has_breach"] is False
        assert d["breaches"] == []
