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

    def test_side_known_false_opts_out_of_explain(self) -> None:
        # MEDIUM-3: a side-less loss is published (counted elsewhere) but must
        # NOT route to EXPLAIN — that was the 22-tickets/hour cascade engine.
        assert (
            route_anomaly(
                "settlement",
                {
                    "contract_id": "X",
                    "realized_pnl_cents": -(SETTLEMENT_LOSS_THRESHOLD_CENTS + 500),
                    "domain": "mlb",
                    "side_known": False,
                },
                now=NOW,
            )
            is None
        )

    def test_side_known_true_still_routes(self) -> None:
        d = route_anomaly(
            "settlement",
            {
                "contract_id": "X",
                "realized_pnl_cents": -(SETTLEMENT_LOSS_THRESHOLD_CENTS + 500),
                "domain": "mlb",
                "side_known": True,
            },
            now=NOW,
        )
        assert isinstance(d, RouteDecision) and d.kind == "EXPLAIN"

    def test_side_known_absent_defaults_to_routing(self) -> None:
        # Legacy events without the field must behave as before (route).
        d = route_anomaly(
            "settlement",
            {
                "contract_id": "X",
                "realized_pnl_cents": -(SETTLEMENT_LOSS_THRESHOLD_CENTS + 500),
                "domain": "mlb",
            },
            now=NOW,
        )
        assert isinstance(d, RouteDecision) and d.kind == "EXPLAIN"


# ── drift ───────────────────────────────────────────────────────────


class TestDrift:
    def test_high_psi_routes_to_hypothesis(self) -> None:
        d = route_anomaly(
            "drift_detected",
            {
                "domain": "equities",
                "feature": "intangibles_to_assets",
                "psi": DRIFT_PSI_THRESHOLD + 0.05,
                "model": "equities_v7",
            },
            now=NOW,
        )
        assert d is not None
        assert d.kind == "HYPOTHESIS"
        assert d.severity == "high"
        assert d.payload["feature"] == "intangibles_to_assets"
        assert d.payload["psi"] > DRIFT_PSI_THRESHOLD
        assert d.dedup_key == f"drift:equities:intangibles_to_assets:{DATE}"

    def test_psi_at_high_threshold_is_low_severity(self) -> None:
        """PSI == 0.3 lands in the low-severity band (W7.2): below ticket gate,
        above noise floor → lessons-only via subscriber."""
        d = route_anomaly(
            "drift_detected",
            {
                "domain": "equities",
                "feature": "x",
                "psi": DRIFT_PSI_THRESHOLD,
            },
            now=NOW,
        )
        assert d is not None
        assert d.severity == "low"
        assert d.payload["severity"] == "low"

    def test_psi_in_low_band_is_low_severity(self) -> None:
        """0.1 < PSI <= 0.3 → severity='low' (W7.2 slight-drift band)."""
        d = route_anomaly(
            "drift_detected",
            {"domain": "equities", "feature": "x", "psi": 0.15},
            now=NOW,
        )
        assert d is not None
        assert d.kind == "HYPOTHESIS"
        assert d.severity == "low"

    def test_psi_below_low_threshold_returns_none(self) -> None:
        """PSI <= 0.1 = noise floor; nothing emitted (W7.2)."""
        assert (
            route_anomaly(
                "drift_detected",
                {"domain": "equities", "feature": "x", "psi": 0.05},
                now=NOW,
            )
            is None
        )

    def test_missing_feature_returns_none(self) -> None:
        assert (
            route_anomaly(
                "drift_detected",
                {"domain": "equities", "psi": 0.5},
                now=NOW,
            )
            is None
        )


class TestDriftConfirmedNoPsi:
    """ADR-021 P0-F: the ADWIN calibration detector and the feature-retirement
    selector hold no value distributions, so they can't compute a PSI. They
    carry the REAL signal — ``drift_confirmed=True`` (a confirmed change) — and
    the router fires a HYPOTHESIS ticket on it, never a fabricated PSI."""

    def test_confirmed_drift_without_psi_routes_to_hypothesis(self) -> None:
        d = route_anomaly(
            "drift_detected",
            {
                "domain": "crypto",
                "feature": "calibration_error",
                "psi": None,  # honest: not measurable at the ADWIN source
                "drift_confirmed": True,
                "adwin_mean_error": 0.22,
                "model": "crypto_v16b",
            },
            now=NOW,
        )
        assert d is not None
        assert d.kind == "HYPOTHESIS"
        assert d.severity == "high"  # routing decision (ticket-worthy)
        assert d.payload["origin"] == "feature_drift"
        assert d.payload["feature"] == "calibration_error"
        # NO fabricated magnitude: psi stays None, the real magnitude is carried.
        assert d.payload["psi"] is None
        assert d.payload["drift_confirmed"] is True
        assert d.payload["adwin_mean_error"] == 0.22
        assert d.dedup_key == f"drift:crypto:calibration_error:{DATE}"

    def test_confirmed_retirement_carries_mean_importance(self) -> None:
        d = route_anomaly(
            "drift_detected",
            {
                "domain": "equities",
                "feature": "intangibles_to_assets",
                "psi": None,
                "drift_confirmed": True,
                "mean_importance": 0.0004,
                "origin": "online_feature_retirement",
            },
            now=NOW,
        )
        assert d is not None
        assert d.kind == "HYPOTHESIS"
        assert d.payload["psi"] is None
        assert d.payload["mean_importance"] == 0.0004

    def test_no_psi_and_no_confirmation_returns_none(self) -> None:
        # A non-drift event: no numeric PSI, drift_confirmed absent → no ticket.
        assert (
            route_anomaly(
                "drift_detected",
                {"domain": "equities", "feature": "x", "psi": None},
                now=NOW,
            )
            is None
        )

    def test_drift_confirmed_false_returns_none(self) -> None:
        assert (
            route_anomaly(
                "drift_detected",
                {
                    "domain": "equities",
                    "feature": "x",
                    "psi": None,
                    "drift_confirmed": False,
                },
                now=NOW,
            )
            is None
        )

    def test_confirmed_drift_missing_domain_returns_none(self) -> None:
        assert (
            route_anomaly(
                "drift_detected",
                {"feature": "calibration_error", "drift_confirmed": True},
                now=NOW,
            )
            is None
        )

    def test_psi_true_is_not_treated_as_numeric(self) -> None:
        # bool is an int subclass; psi=True must NOT pass the numeric gate as 1.0.
        # Without a real confirmation it falls through to None.
        assert (
            route_anomaly(
                "drift_detected",
                {"domain": "equities", "feature": "x", "psi": True},
                now=NOW,
            )
            is None
        )

    def test_numeric_psi_still_wins_over_confirmation_flag(self) -> None:
        # If a genuine PSI IS present, the two-band path takes it (no double-count).
        d = route_anomaly(
            "drift_detected",
            {
                "domain": "equities",
                "feature": "x",
                "psi": DRIFT_PSI_THRESHOLD + 0.05,
                "drift_confirmed": True,
            },
            now=NOW,
        )
        assert d is not None
        assert d.severity == "high"
        assert d.payload["psi"] == DRIFT_PSI_THRESHOLD + 0.05  # real PSI carried, not None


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
                "mtm_drawdown",  # WS-FLY continuous-PnL channel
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
