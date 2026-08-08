"""Tests for PerModelTracker — per-domain performance metrics."""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.learning.model_tracker import PerModelTracker
from sibyl.learning.settlement_bus import SettlementEvent

# Distinct settlements need distinct identities. on_settlement now dedupes on
# (contract_id, settled_at) (HIGH-2), so give each helper-built event a unique
# contract_id; tests asserting accumulation are about *distinct* settlements,
# not replays of one. The explicit dedup test below reuses a fixed identity.
_counter = itertools.count()


def _event(
    domain: str = "nfl",
    predicted_prob: float = 0.65,
    outcome: bool = True,
    pnl: int = 100,
    contract_id: str | None = None,
    settled_at: datetime | None = None,
) -> SettlementEvent:
    return SettlementEvent(
        contract_id=contract_id or f"TEST-{next(_counter)}",
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=pnl,
        side="YES",
        domain=domain,
        settled_at=settled_at or datetime.now(UTC),
    )


class TestInit:
    def test_default_construction(self):
        tracker = PerModelTracker()
        assert tracker.all_metrics() == {}

    def test_custom_thresholds(self):
        tracker = PerModelTracker(
            accuracy_alert_threshold=0.50,
            min_predictions_for_alert=10,
            prior_strength=3.0,
        )
        assert tracker._accuracy_alert_threshold == 0.50
        assert tracker._min_predictions_for_alert == 10
        assert tracker._prior_strength == 3.0


class TestUpdates:
    def test_single_correct_prediction(self):
        tracker = PerModelTracker(prior_strength=5.0)
        tracker.on_settlement(_event(predicted_prob=0.7, outcome=True))
        m = tracker.get_metrics("nfl")
        assert m is not None
        assert m.n_predictions == 1
        assert m.n_correct == 1
        assert m.alpha == 6.0  # prior + 1 win
        assert m.beta == 5.0

    def test_single_incorrect_prediction(self):
        tracker = PerModelTracker(prior_strength=5.0)
        tracker.on_settlement(_event(predicted_prob=0.7, outcome=False))
        m = tracker.get_metrics("nfl")
        assert m is not None
        assert m.n_predictions == 1
        assert m.n_correct == 0
        assert m.alpha == 5.0
        assert m.beta == 6.0

    def test_low_confidence_correct_no(self):
        """Predicted <0.5 and outcome False = correct."""
        tracker = PerModelTracker(prior_strength=5.0)
        tracker.on_settlement(_event(predicted_prob=0.3, outcome=False))
        m = tracker.get_metrics("nfl")
        assert m.n_correct == 1
        assert m.alpha == 6.0

    def test_brier_sum_accumulates(self):
        tracker = PerModelTracker()
        tracker.on_settlement(_event(predicted_prob=0.8, outcome=True))
        m = tracker.get_metrics("nfl")
        expected_brier = (0.8 - 1.0) ** 2
        assert abs(m.brier_sum - expected_brier) < 1e-10

    def test_pnl_accumulates(self):
        tracker = PerModelTracker()
        tracker.on_settlement(_event(pnl=100))
        tracker.on_settlement(_event(pnl=-50))
        m = tracker.get_metrics("nfl")
        assert m.realized_pnl_cents == 50

    def test_empty_domain_becomes_unknown(self):
        tracker = PerModelTracker()
        tracker.on_settlement(_event(domain=""))
        m = tracker.get_metrics("unknown")
        assert m is not None
        assert m.n_predictions == 1


class TestMetrics:
    def test_brier_score_no_data(self):
        tracker = PerModelTracker()
        assert tracker.brier_score("nfl") == 0.0

    def test_brier_score_computation(self):
        tracker = PerModelTracker()
        tracker.on_settlement(_event(predicted_prob=0.8, outcome=True))
        tracker.on_settlement(_event(predicted_prob=0.6, outcome=False))
        expected = ((0.8 - 1.0) ** 2 + (0.6 - 0.0) ** 2) / 2
        assert abs(tracker.brier_score("nfl") - expected) < 1e-10

    def test_accuracy_no_data(self):
        tracker = PerModelTracker()
        assert tracker.accuracy("nfl") == 0.0

    def test_accuracy_computation(self):
        tracker = PerModelTracker()
        tracker.on_settlement(_event(predicted_prob=0.7, outcome=True))
        tracker.on_settlement(_event(predicted_prob=0.7, outcome=True))
        tracker.on_settlement(_event(predicted_prob=0.7, outcome=False))
        assert abs(tracker.accuracy("nfl") - 2 / 3) < 1e-10

    def test_get_metrics_unknown_domain(self):
        tracker = PerModelTracker()
        assert tracker.get_metrics("nonexistent") is None


class TestAlerts:
    def test_alert_fires_on_low_accuracy(self):
        alert_mgr = MagicMock()
        tracker = PerModelTracker(
            alert_manager=alert_mgr,
            accuracy_alert_threshold=0.40,
            min_predictions_for_alert=5,
        )
        # All wrong: predicted YES (>0.5) but outcome False
        for _ in range(5):
            tracker.on_settlement(_event(predicted_prob=0.7, outcome=False))
        alert_mgr.send_alert.assert_called()
        call_args = alert_mgr.send_alert.call_args
        assert "Low accuracy" in call_args[0][0]

    def test_no_alert_below_min_predictions(self):
        alert_mgr = MagicMock()
        tracker = PerModelTracker(
            alert_manager=alert_mgr,
            accuracy_alert_threshold=0.40,
            min_predictions_for_alert=20,
        )
        for _ in range(5):
            tracker.on_settlement(_event(predicted_prob=0.7, outcome=False))
        alert_mgr.send_alert.assert_not_called()

    def test_no_alert_when_accuracy_is_good(self):
        alert_mgr = MagicMock()
        tracker = PerModelTracker(
            alert_manager=alert_mgr,
            accuracy_alert_threshold=0.40,
            min_predictions_for_alert=5,
        )
        for _ in range(5):
            tracker.on_settlement(_event(predicted_prob=0.7, outcome=True))
        alert_mgr.send_alert.assert_not_called()

    def test_no_alert_without_manager(self):
        tracker = PerModelTracker(
            alert_manager=None,
            min_predictions_for_alert=1,
        )
        # Should not raise even with 0% accuracy
        tracker.on_settlement(_event(predicted_prob=0.7, outcome=False))

    def test_alert_exception_is_swallowed(self):
        alert_mgr = MagicMock()
        alert_mgr.send_alert.side_effect = RuntimeError("boom")
        tracker = PerModelTracker(
            alert_manager=alert_mgr,
            accuracy_alert_threshold=0.40,
            min_predictions_for_alert=1,
        )
        # Should not raise
        tracker.on_settlement(_event(predicted_prob=0.7, outcome=False))


class TestPersistence:
    def test_save_and_load_roundtrip(self, tmp_path: Path):
        tracker = PerModelTracker(
            accuracy_alert_threshold=0.45,
            min_predictions_for_alert=15,
            prior_strength=3.0,
        )
        for _ in range(10):
            tracker.on_settlement(_event(predicted_prob=0.7, outcome=True))
        for _ in range(5):
            tracker.on_settlement(_event(predicted_prob=0.6, outcome=False, pnl=-50))

        save_path = tmp_path / "tracker.json"
        tracker.save(save_path)
        loaded = PerModelTracker.load(save_path)

        orig = tracker.get_metrics("nfl")
        loaded_m = loaded.get_metrics("nfl")
        assert loaded_m.n_predictions == orig.n_predictions
        assert loaded_m.n_correct == orig.n_correct
        assert abs(loaded_m.brier_sum - orig.brier_sum) < 1e-10
        assert loaded_m.realized_pnl_cents == orig.realized_pnl_cents
        assert loaded_m.alpha == orig.alpha
        assert loaded_m.beta == orig.beta

    def test_save_produces_valid_json(self, tmp_path: Path):
        tracker = PerModelTracker()
        tracker.on_settlement(_event())
        save_path = tmp_path / "tracker.json"
        tracker.save(save_path)
        data = json.loads(save_path.read_text())
        assert "domains" in data
        assert "nfl" in data["domains"]

    def test_load_preserves_thresholds(self, tmp_path: Path):
        tracker = PerModelTracker(
            accuracy_alert_threshold=0.55,
            min_predictions_for_alert=30,
            prior_strength=7.0,
        )
        save_path = tmp_path / "tracker.json"
        tracker.save(save_path)
        loaded = PerModelTracker.load(save_path)
        assert loaded._accuracy_alert_threshold == 0.55
        assert loaded._min_predictions_for_alert == 30
        assert loaded._prior_strength == 7.0


class TestSettlementDedup:
    """HIGH-2: on_settlement must be idempotent per (contract_id, settled_at).

    PgEventBus replays the last 24h on start(); without dedup every restart
    re-folds the replayed window, inflating realized_pnl / accuracy / Brier.
    """

    def test_duplicate_settlement_ignored(self):
        tracker = PerModelTracker()
        ts = datetime(2026, 5, 30, 12, 0, 0, tzinfo=UTC)
        ev = _event(contract_id="DUP-1", settled_at=ts, pnl=100, outcome=True)
        tracker.on_settlement(ev)
        # Replay the SAME settlement identity twice more.
        tracker.on_settlement(_event(contract_id="DUP-1", settled_at=ts, pnl=100, outcome=True))
        tracker.on_settlement(_event(contract_id="DUP-1", settled_at=ts, pnl=100, outcome=True))
        m = tracker.get_metrics("nfl")
        assert m.n_predictions == 1
        assert m.realized_pnl_cents == 100  # counted once, not 300

    def test_same_contract_different_settle_time_counts(self):
        tracker = PerModelTracker()
        c = "MULTI-1"
        tracker.on_settlement(
            _event(contract_id=c, settled_at=datetime(2026, 5, 1, tzinfo=UTC), pnl=100)
        )
        tracker.on_settlement(
            _event(contract_id=c, settled_at=datetime(2026, 5, 2, tzinfo=UTC), pnl=100)
        )
        m = tracker.get_metrics("nfl")
        assert m.n_predictions == 2
        assert m.realized_pnl_cents == 200

    def test_dedup_survives_restart_via_persistence(self, tmp_path: Path):
        """Persist the seen-set so the first post-restart replay is a no-op."""
        ts = datetime(2026, 5, 30, 12, 0, 0, tzinfo=UTC)
        path = tmp_path / "tracker.json"
        t1 = PerModelTracker(persist_path=path)
        t1.on_settlement(_event(contract_id="R-1", settled_at=ts, pnl=500, outcome=True))
        assert t1.get_metrics("nfl").realized_pnl_cents == 500

        # Simulate restart + PgEventBus 24h replay of the same settlement.
        t2 = PerModelTracker(persist_path=path)
        assert t2.get_metrics("nfl").realized_pnl_cents == 500  # hydrated
        t2.on_settlement(_event(contract_id="R-1", settled_at=ts, pnl=500, outcome=True))
        assert t2.get_metrics("nfl").realized_pnl_cents == 500  # NOT 1000

    def test_seen_set_roundtrips_through_save_load(self, tmp_path: Path):
        ts = datetime(2026, 5, 30, tzinfo=UTC)
        tracker = PerModelTracker()
        tracker.on_settlement(_event(contract_id="S-1", settled_at=ts))
        path = tmp_path / "t.json"
        tracker.save(path)
        loaded = PerModelTracker.load(path)
        assert "S-1|" + ts.isoformat() in loaded._seen


class TestMultipleDomains:
    def test_tracks_domains_independently(self):
        tracker = PerModelTracker()
        tracker.on_settlement(_event(domain="nfl", predicted_prob=0.7, outcome=True))
        tracker.on_settlement(_event(domain="crypto", predicted_prob=0.8, outcome=False))
        tracker.on_settlement(_event(domain="nfl", predicted_prob=0.6, outcome=True))

        assert tracker.get_metrics("nfl").n_predictions == 2
        assert tracker.get_metrics("crypto").n_predictions == 1
        assert len(tracker.all_metrics()) == 2

    def test_brier_scores_independent(self):
        tracker = PerModelTracker()
        tracker.on_settlement(_event(domain="nfl", predicted_prob=0.9, outcome=True))
        tracker.on_settlement(_event(domain="crypto", predicted_prob=0.1, outcome=True))

        nfl_brier = tracker.brier_score("nfl")
        crypto_brier = tracker.brier_score("crypto")
        assert nfl_brier < crypto_brier  # 0.9 predicting True is better

    def test_accuracy_independent(self):
        tracker = PerModelTracker()
        for _ in range(10):
            tracker.on_settlement(_event(domain="nfl", predicted_prob=0.7, outcome=True))
        for _ in range(10):
            tracker.on_settlement(_event(domain="crypto", predicted_prob=0.7, outcome=False))
        assert tracker.accuracy("nfl") == 1.0
        assert tracker.accuracy("crypto") == 0.0


class TestYesSpacePairing:
    """#1682 — Brier/accuracy must be computed in YES-space."""

    def _no_event(self, prob_no: float, outcome_yes: bool, side_known: bool = True, pnl: int = 100):
        return SettlementEvent(
            contract_id=f"TEST-{next(_counter)}",
            predicted_prob=prob_no,
            outcome=outcome_yes,
            realized_pnl_cents=pnl,
            side="no",
            domain="nfl",
            settled_at=datetime.now(UTC),
            side_known=side_known,
        )

    def test_winning_no_trade_scores_as_correct(self) -> None:
        """P(NO)=0.8, NO settles: the model was RIGHT. Raw pairing scored it
        wrong (0.8 vs outcome 0 -> predicted_yes True != False) and booked
        Brier 0.64 for a good call."""
        tracker = PerModelTracker()
        tracker.on_settlement(self._no_event(0.8, outcome_yes=False))
        m = tracker._domains["nfl"]
        assert m.n_correct == 1
        assert m.brier_sum == pytest.approx(0.04)  # (0.2 - 0)^2

    def test_side_unknown_still_counts_money_but_not_stats(self) -> None:
        """The MEDIUM-3 guard: side_known=False events exist precisely so
        counting subscribers still fold realized P&L. The YES-space skip must
        not reintroduce that undercount."""
        tracker = PerModelTracker()
        tracker.on_settlement(self._no_event(0.8, outcome_yes=False, side_known=False, pnl=777))
        m = tracker._domains["nfl"]
        assert m.realized_pnl_cents == 777
        assert m.brier_sum == 0.0
        assert m.n_correct == 0

    def test_side_unknown_does_not_inflate_the_accuracy_denominator(self) -> None:
        """n_predictions is the accuracy denominator (n_correct/n_predictions
        in the alert path). A side-unknown row can never score n_correct, so
        counting it would bias measured accuracy DOWN and could false-fire the
        accuracy alert."""
        tracker = PerModelTracker()
        tracker.on_settlement(self._no_event(0.8, outcome_yes=False, side_known=False))
        tracker.on_settlement(self._no_event(0.8, outcome_yes=False))  # scored, correct
        m = tracker._domains["nfl"]
        assert m.n_predictions == 1
        assert tracker.accuracy("nfl") == 1.0
