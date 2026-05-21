"""Tests for the pure anomaly → ticket router.

No I/O — every test passes a fixed UTC datetime so dedup keys are
deterministic.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sibyl.learning.anomaly_router import (
    ALPHA_DECAY_IC_DELTA_THRESHOLD,
    DRIFT_PSI_THRESHOLD,
    REGIME_CHANGE_CONFIDENCE_THRESHOLD,
    SETTLEMENT_LOSS_THRESHOLD_CENTS,
    SUPPORTED_EVENT_TYPES,
    RouteDecision,
    route_anomaly,
)

NOW = datetime(2026, 4, 26, 12, 0, 0, tzinfo=UTC)
DATE = "2026-04-26"


# ── settlement ──────────────────────────────────────────────────────


class TestSettlement:
    def test_loss_above_threshold_routes_to_explain(self) -> None:
        d = route_anomaly(
            "settlement",
            {
                "contract_id": "BTC-100K-DEC",
                "realized_pnl_cents": -(SETTLEMENT_LOSS_THRESHOLD_CENTS + 500),
                "predicted_prob": 0.7,
                "outcome": False,
                "side": "YES",
                "domain": "crypto",
            },
            now=NOW,
        )
        assert isinstance(d, RouteDecision)
        assert d.kind == "EXPLAIN"
        assert d.payload["origin"] == "settlement_loss"
        assert d.payload["contract_id"] == "BTC-100K-DEC"
        assert d.payload["loss_cents"] == SETTLEMENT_LOSS_THRESHOLD_CENTS + 500
        assert d.dedup_key == f"settlement_loss:BTC-100K-DEC:{DATE}"

    def test_loss_at_threshold_does_not_fire(self) -> None:
        # Strictly less than -threshold. -1000 should NOT enqueue when threshold=1000.
        assert (
            route_anomaly(
                "settlement",
                {
                    "contract_id": "X",
                    "realized_pnl_cents": -SETTLEMENT_LOSS_THRESHOLD_CENTS,
                    "domain": "crypto",
                },
                now=NOW,
            )
            is None
        )

    def test_profit_does_not_fire(self) -> None:
        assert (
            route_anomaly(
                "settlement",
                {
                    "contract_id": "X",
                    "realized_pnl_cents": 5000,
                    "domain": "crypto",
                },
                now=NOW,
            )
            is None
        )

    def test_missing_contract_id_returns_none(self) -> None:
        assert (
            route_anomaly(
                "settlement",
                {"realized_pnl_cents": -99999, "domain": "crypto"},
                now=NOW,
            )
            is None
        )

    def test_non_numeric_pnl_returns_none(self) -> None:
        assert (
            route_anomaly(
                "settlement",
                {"contract_id": "X", "realized_pnl_cents": "abc"},
                now=NOW,
            )
            is None
        )


# ── drift ───────────────────────────────────────────────────────────


class TestDrift:
    def test_high_psi_routes_to_hypothesis(self) -> None:
        d = route_anomaly(
            "drift_detected",
            {
                "domain": "equities",
                "feature": "intangibles_to_assets",
                "psi": 0.35,
                "model": "equities_v7",
            },
            now=NOW,
        )
        assert d is not None
        assert d.kind == "HYPOTHESIS"
        assert d.payload["feature"] == "intangibles_to_assets"
        assert d.payload["psi"] == 0.35
        assert d.payload["severity"] == "high"
        assert d.payload["priority"] == 7  # DRIFT_PRIORITY_HIGH
        assert d.dedup_key == f"drift:equities:intangibles_to_assets:{DATE}"

    def test_psi_below_threshold_does_not_fire(self) -> None:
        """PSI < 0.10 is no-drift territory; no ticket."""
        assert (
            route_anomaly(
                "drift_detected",
                {
                    "domain": "equities",
                    "feature": "x",
                    "psi": 0.05,
                },
                now=NOW,
            )
            is None
        )

    def test_low_band_routes_with_low_priority(self) -> None:
        """W7.2: PSI in [0.10, 0.20) → LOW severity, priority=2.

        Pre-W7.2 this was dropped silently; now it produces a ticket
        that queues behind HIGH-severity ones via priority order.
        """
        d = route_anomaly(
            "drift_detected",
            {
                "domain": "equities",
                "feature": "intangibles_to_assets",
                "psi": 0.15,
                "model": "equities_v7",
            },
            now=NOW,
        )
        assert d is not None
        assert d.kind == "HYPOTHESIS"
        assert d.payload["severity"] == "low"
        assert d.payload["priority"] == 2  # DRIFT_PRIORITY_LOW

    def test_medium_band_routes_with_medium_priority(self) -> None:
        """W7.2: PSI in [0.20, 0.30) → MEDIUM severity, priority=4."""
        d = route_anomaly(
            "drift_detected",
            {
                "domain": "equities",
                "feature": "intangibles_to_assets",
                "psi": 0.25,
                "model": "equities_v7",
            },
            now=NOW,
        )
        assert d is not None
        assert d.payload["severity"] == "medium"
        assert d.payload["priority"] == 4  # DRIFT_PRIORITY_MEDIUM

    def test_band_boundaries(self) -> None:
        """Exact-boundary semantics (inclusive lower, exclusive upper)."""
        # 0.10 — bottom of LOW band, fires
        d = route_anomaly(
            "drift_detected",
            {"domain": "equities", "feature": "x", "psi": 0.10},
            now=NOW,
        )
        assert d is not None
        assert d.payload["severity"] == "low"

        # 0.20 — bottom of MEDIUM band
        d = route_anomaly(
            "drift_detected",
            {"domain": "equities", "feature": "x", "psi": 0.20},
            now=NOW,
        )
        assert d is not None
        assert d.payload["severity"] == "medium"

        # 0.30 — bottom of HIGH band
        d = route_anomaly(
            "drift_detected",
            {"domain": "equities", "feature": "x", "psi": 0.30},
            now=NOW,
        )
        assert d is not None
        assert d.payload["severity"] == "high"

    def test_missing_feature_returns_none(self) -> None:
        assert (
            route_anomaly(
                "drift_detected",
                {"domain": "equities", "psi": 0.5},
                now=NOW,
            )
            is None
        )


# ── flash crash ─────────────────────────────────────────────────────


class TestFlashCrash:
    def test_flash_crash_routes_to_audit(self) -> None:
        d = route_anomaly(
            "flash_crash",
            {
                "domain": "crypto",
                "tripped_at": "2026-04-26T12:34:56Z",
                "layer_scores": {"cusum": 4.2, "vpin": 0.71, "spread_bps": 380},
            },
            now=NOW,
        )
        assert d is not None
        assert d.kind == "AUDIT"
        assert d.payload["layer_scores"]["cusum"] == 4.2
        assert d.dedup_key == f"flash_crash:crypto:{DATE}"

    def test_flash_crash_no_domain_uses_global(self) -> None:
        d = route_anomaly(
            "flash_crash",
            {"tripped_at": "...", "layer_scores": {}},
            now=NOW,
        )
        assert d is not None
        assert d.dedup_key == f"flash_crash:global:{DATE}"


# ── alpha decay ─────────────────────────────────────────────────────


class TestAlphaDecay:
    def test_decay_below_threshold_routes_to_hypothesis(self) -> None:
        d = route_anomaly(
            "alpha_decay",
            {
                "domain": "equities",
                "model": "equities_v7",
                "ic_delta": -(ALPHA_DECAY_IC_DELTA_THRESHOLD + 0.01),
                "current_ic": 0.08,
                "baseline_ic": 0.139,
            },
            now=NOW,
        )
        assert d is not None
        assert d.kind == "HYPOTHESIS"
        assert d.payload["model"] == "equities_v7"
        assert d.dedup_key == f"alpha_decay:equities:equities_v7:{DATE}"

    def test_decay_at_threshold_does_not_fire(self) -> None:
        assert (
            route_anomaly(
                "alpha_decay",
                {
                    "domain": "equities",
                    "model": "equities_v7",
                    "ic_delta": -ALPHA_DECAY_IC_DELTA_THRESHOLD,
                },
                now=NOW,
            )
            is None
        )

    def test_positive_ic_delta_does_not_fire(self) -> None:
        # IC went UP — that's good news, no ticket needed.
        assert (
            route_anomaly(
                "alpha_decay",
                {
                    "domain": "equities",
                    "model": "equities_v7",
                    "ic_delta": 0.02,
                },
                now=NOW,
            )
            is None
        )


# ── regime change ───────────────────────────────────────────────────


class TestRegimeChange:
    def test_high_confidence_routes_to_explain(self) -> None:
        d = route_anomaly(
            "regime_change",
            {
                "domain": "crypto",
                "from_state": "low_vol",
                "to_state": "high_vol",
                "confidence": REGIME_CHANGE_CONFIDENCE_THRESHOLD + 0.1,
            },
            now=NOW,
        )
        assert d is not None
        assert d.kind == "EXPLAIN"
        assert d.payload["from_state"] == "low_vol"
        assert d.payload["to_state"] == "high_vol"
        assert "low_vol->high_vol" in d.dedup_key

    def test_low_confidence_does_not_fire(self) -> None:
        assert (
            route_anomaly(
                "regime_change",
                {
                    "domain": "crypto",
                    "from_state": "low_vol",
                    "to_state": "high_vol",
                    "confidence": REGIME_CHANGE_CONFIDENCE_THRESHOLD - 0.1,
                },
                now=NOW,
            )
            is None
        )

    def test_self_transition_does_not_fire(self) -> None:
        # HMM emits noise transitions where state didn't change; skip those.
        assert (
            route_anomaly(
                "regime_change",
                {
                    "domain": "crypto",
                    "from_state": "low_vol",
                    "to_state": "low_vol",
                    "confidence": 0.99,
                },
                now=NOW,
            )
            is None
        )


# ── dispatcher ──────────────────────────────────────────────────────


class TestDispatcher:
    def test_unknown_event_type_returns_none(self) -> None:
        assert route_anomaly("not_a_real_event", {}, now=NOW) is None

    def test_supported_set_matches_handler_table(self) -> None:
        assert SUPPORTED_EVENT_TYPES == frozenset(
            {
                "settlement",
                "drift_detected",
                "flash_crash",
                "alpha_decay",
                "regime_change",
            }
        )

    def test_dedup_key_changes_across_utc_dates(self) -> None:
        payload = {
            "contract_id": "X",
            "realized_pnl_cents": -10000,
            "domain": "crypto",
        }
        d1 = route_anomaly("settlement", payload, now=datetime(2026, 4, 26, 23, tzinfo=UTC))
        d2 = route_anomaly("settlement", payload, now=datetime(2026, 4, 27, 1, tzinfo=UTC))
        assert d1 is not None and d2 is not None
        assert d1.dedup_key != d2.dedup_key
