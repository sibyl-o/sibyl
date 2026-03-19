"""Tests for LeaderSettlementTracker — SettlementBus subscriber, Bayesian updating."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.execution.leader_scorer import LeaderScorer, LeaderTradeRecord
from sibyl.execution.leader_settlement_tracker import (
    BayesianLeaderBelief,
    CopyTradeRecord,
    LeaderSettlementTracker,
)
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent


@pytest.fixture
def scorer(tmp_path: Path) -> LeaderScorer:
    return LeaderScorer(data_path=tmp_path / "trades.parquet")


@pytest.fixture
def tracker(scorer: LeaderScorer, tmp_path: Path) -> LeaderSettlementTracker:
    return LeaderSettlementTracker(
        scorer=scorer,
        persistence_path=tmp_path / "copy_trades.jsonl",
    )


def _make_copy_record(
    token_id: str = "tok1",
    wallet: str = "0xabc",
    domain: str = "crypto",
    side: str = "BUY",
    price: int = 50,
) -> CopyTradeRecord:
    return CopyTradeRecord(
        token_id=token_id,
        leader_wallet=wallet,
        leader_name="test_leader",
        domain=domain,
        side=side,
        entry_price_cents=price,
        quantity=10,
        executed_at=datetime.now(UTC),
    )


def _make_settlement(
    contract_id: str = "tok1",
    outcome: bool = True,
    domain: str = "crypto",
) -> SettlementEvent:
    return SettlementEvent(
        contract_id=contract_id,
        predicted_prob=0.7,
        outcome=outcome,
        realized_pnl_cents=50,
        side="BUY",
        domain=domain,
        settled_at=datetime.now(UTC),
    )


# ── Bayesian belief ───────────────────────────────────────────────


class TestBayesianBelief:
    def test_prior(self) -> None:
        belief = BayesianLeaderBelief()
        assert belief.mean == 0.5
        assert belief.n_updates == 0

    def test_win_update(self) -> None:
        belief = BayesianLeaderBelief()
        belief.update(win=True)
        assert belief.alpha == 3.0
        assert belief.mean > 0.5

    def test_loss_update(self) -> None:
        belief = BayesianLeaderBelief()
        belief.update(win=False)
        assert belief.beta == 3.0
        assert belief.mean < 0.5

    def test_multiple_updates(self) -> None:
        belief = BayesianLeaderBelief()
        for _ in range(10):
            belief.update(win=True)
        assert belief.n_updates == 10
        assert belief.mean > 0.7

    def test_balanced_updates(self) -> None:
        belief = BayesianLeaderBelief()
        belief.update(win=True)
        belief.update(win=False)
        assert belief.mean == 0.5  # balanced returns to prior


# ── Track and settle ──────────────────────────────────────────────


class TestTrackAndSettle:
    def test_track_copy_trade(
        self, tracker: LeaderSettlementTracker, scorer: LeaderScorer
    ) -> None:
        record = _make_copy_record()
        tracker.track_copy_trade(record)
        assert tracker.pending_count == 1
        assert scorer.total_records == 1

    def test_settlement_updates_scorer(
        self, tracker: LeaderSettlementTracker, scorer: LeaderScorer
    ) -> None:
        record = _make_copy_record()
        tracker.track_copy_trade(record)

        event = _make_settlement(outcome=True)
        tracker.on_settlement(event)

        # Scorer should have updated the record
        assert scorer._records[0].outcome is True
        assert scorer._records[0].pnl_cents is not None

    def test_settlement_updates_belief(
        self, tracker: LeaderSettlementTracker
    ) -> None:
        record = _make_copy_record(side="BUY")
        tracker.track_copy_trade(record)

        event = _make_settlement(outcome=True)
        tracker.on_settlement(event)

        belief = tracker.get_belief("0xabc")
        assert belief.mean > 0.5  # win -> higher belief
        assert belief.n_updates == 1

    def test_sell_side_loss(self, tracker: LeaderSettlementTracker) -> None:
        record = _make_copy_record(side="SELL")
        tracker.track_copy_trade(record)

        event = _make_settlement(outcome=True)  # outcome=True is bad for SELL
        tracker.on_settlement(event)

        belief = tracker.get_belief("0xabc")
        assert belief.mean < 0.5  # loss

    def test_pending_cleared_after_settlement(
        self, tracker: LeaderSettlementTracker
    ) -> None:
        record = _make_copy_record()
        tracker.track_copy_trade(record)
        assert tracker.pending_count == 1

        event = _make_settlement()
        tracker.on_settlement(event)
        assert tracker.pending_count == 0

    def test_unrelated_settlement(
        self, tracker: LeaderSettlementTracker
    ) -> None:
        record = _make_copy_record(token_id="tok1")
        tracker.track_copy_trade(record)

        event = _make_settlement(contract_id="tok_other")
        tracker.on_settlement(event)

        # Pending should still be there
        assert tracker.pending_count == 1
        assert tracker.settlement_count == 0


# ── SettlementBus integration ─────────────────────────────────────


class TestSettlementBusIntegration:
    def test_bus_subscribe_and_publish(
        self, tracker: LeaderSettlementTracker
    ) -> None:
        bus = SettlementBus()
        bus.subscribe(tracker)
        assert bus.subscriber_count == 1

        record = _make_copy_record()
        tracker.track_copy_trade(record)

        event = _make_settlement()
        bus.publish(event)

        assert tracker.settlement_count == 1
        assert tracker.pending_count == 0


# ── Persistence ───────────────────────────────────────────────────


class TestPersistence:
    def test_jsonl_append(
        self, tracker: LeaderSettlementTracker, tmp_path: Path
    ) -> None:
        record = _make_copy_record()
        tracker.track_copy_trade(record)

        jsonl_path = tmp_path / "copy_trades.jsonl"
        assert jsonl_path.exists()
        lines = jsonl_path.read_text().strip().split("\n")
        assert len(lines) == 1
        data = json.loads(lines[0])
        assert data["token_id"] == "tok1"
        assert data["domain"] == "crypto"

    def test_jsonl_multiple_appends(
        self, tracker: LeaderSettlementTracker, tmp_path: Path
    ) -> None:
        tracker.track_copy_trade(_make_copy_record(token_id="tok1"))
        tracker.track_copy_trade(_make_copy_record(token_id="tok2"))

        jsonl_path = tmp_path / "copy_trades.jsonl"
        lines = jsonl_path.read_text().strip().split("\n")
        assert len(lines) == 2

    def test_reload_pending(self, scorer: LeaderScorer, tmp_path: Path) -> None:
        jsonl_path = tmp_path / "copy_trades.jsonl"
        # Write a record manually
        data = {
            "token_id": "tok_saved",
            "leader_wallet": "0xsaved",
            "leader_name": "saved_leader",
            "domain": "politics",
            "side": "BUY",
            "entry_price_cents": 45,
            "quantity": 5,
            "executed_at": datetime.now(UTC).isoformat(),
        }
        jsonl_path.write_text(json.dumps(data) + "\n")

        tracker2 = LeaderSettlementTracker(scorer=scorer, persistence_path=jsonl_path)
        assert tracker2.pending_count == 1


# ── Stats ─────────────────────────────────────────────────────────


class TestTrackerStats:
    def test_initial_stats(self, tracker: LeaderSettlementTracker) -> None:
        assert tracker.pending_count == 0
        assert tracker.settlement_count == 0
        assert tracker.tracked_leaders == 0

    def test_tracked_leaders_count(
        self, tracker: LeaderSettlementTracker
    ) -> None:
        tracker.track_copy_trade(_make_copy_record(wallet="0x1"))
        tracker.track_copy_trade(_make_copy_record(wallet="0x2"))

        # Settle one to create beliefs
        event = _make_settlement()
        tracker.on_settlement(event)

        # Both wallets tracked via pending, but beliefs only for settled
        assert tracker.tracked_leaders >= 1
