"""WS-FLY FLY-1b: end-to-end continuous-PnL flywheel consumer loop.

MarkToMarketEvent → MtmAnomalySubscriber (separate channel / threshold / budget)
→ HYPOTHESIS ticket → StrategyTournament (PSR) leaderboard. The headline
assertion: the binary-domain settlement anomaly gate does NOT fire on MTM
jitter (the channels are hermetic), and the MTM subscriber carries its OWN
ticket budget.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime

from sibyl.learning.anomaly_router import MTM_DRAWDOWN_THRESHOLD_CENTS
from sibyl.learning.anomaly_to_ticket import AnomalyToTicketSubscriber, MtmAnomalySubscriber
from sibyl.learning.settlement_bus import MarkToMarketEvent, SettlementBus, SettlementEvent
from sibyl.research.strategy_tournament import FuturesTournament, score_round_for_strategy_pnl


class _FakeQueue:
    def __init__(self) -> None:
        self.tickets: list[tuple[str, dict]] = []

    def enqueue(self, kind, payload, *, caused_by_lesson_id=None):  # noqa: ANN001
        self.tickets.append((kind, payload))
        return len(self.tickets)


class _FakeDedup:
    """No PG — returns None so the subscriber falls back to deterministic
    in-memory dedup / rate-limit (the unit-test path)."""

    def is_recently_seen(self, key, window_s):  # noqa: ANN001
        return None

    def count_in_window(self, window_s):  # noqa: ANN001
        return None

    def record(self, **kw):  # noqa: ANN003
        return None


def _mtm(daily_pnl_cents: int, instrument_id: str = "future:cme:ESM26") -> MarkToMarketEvent:
    return MarkToMarketEvent(
        instrument_id=instrument_id,
        contract_id="ESM26",
        settlement_date=date(2026, 6, 5),
        settlement_price_cents=500_000,
        prior_settlement_cents=500_000 - daily_pnl_cents,
        quantity=1,
        daily_pnl_cents=daily_pnl_cents,
        cumulative_pnl_cents=daily_pnl_cents,
        margin_change_cents=0,
        venue="ibkr",
        settled_at=datetime(2026, 6, 5, 21, 0, tzinfo=UTC),
    )


def _mtm_sub(tmp_path, queue=None) -> MtmAnomalySubscriber:
    return MtmAnomalySubscriber(
        queue=queue or _FakeQueue(),
        dedup_store=_FakeDedup(),
        state_path=str(tmp_path / "mtm_state.json"),
        daily_cap=50,
    )


_BIG_LOSS = -(MTM_DRAWDOWN_THRESHOLD_CENTS + 5_000)


class TestMtmAnomalyRouting:
    def test_big_daily_loss_enqueues_hypothesis(self, tmp_path) -> None:
        sub = _mtm_sub(tmp_path)
        sub.on_mark_to_market(_mtm(_BIG_LOSS))
        assert len(sub._queue.tickets) == 1
        kind, payload = sub._queue.tickets[0]
        assert kind == "HYPOTHESIS"
        assert payload["origin"] == "mtm_drawdown"
        assert payload["instrument_id"] == "future:cme:ESM26"
        assert payload["daily_loss_cents"] == -_BIG_LOSS

    def test_small_loss_below_threshold_no_ticket(self, tmp_path) -> None:
        sub = _mtm_sub(tmp_path)
        sub.on_mark_to_market(_mtm(-(MTM_DRAWDOWN_THRESHOLD_CENTS - 1)))
        assert sub._queue.tickets == []

    def test_daily_gain_never_anomalous(self, tmp_path) -> None:
        sub = _mtm_sub(tmp_path)
        sub.on_mark_to_market(_mtm(50_000))
        assert sub._queue.tickets == []

    def test_dedup_same_instrument_same_day(self, tmp_path) -> None:
        sub = _mtm_sub(tmp_path)
        sub.on_mark_to_market(_mtm(_BIG_LOSS))
        sub.on_mark_to_market(_mtm(_BIG_LOSS))  # same instrument, same UTC day
        assert len(sub._queue.tickets) == 1
        assert sub.deduped_count == 1

    def test_distinct_instruments_each_ticket(self, tmp_path) -> None:
        sub = _mtm_sub(tmp_path)
        sub.on_mark_to_market(_mtm(_BIG_LOSS, instrument_id="future:cme:ESM26"))
        sub.on_mark_to_market(_mtm(_BIG_LOSS, instrument_id="future:nymex:CLN26"))
        assert len(sub._queue.tickets) == 2


class TestChannelIsolation:
    def test_mtm_event_does_not_trip_settlement_gate(self, tmp_path) -> None:
        """The headline WS-FLY safety property: a futures MTM loss must never
        spawn a binary-domain settlement ticket (separate channels)."""
        bus = SettlementBus()
        q_settle, q_mtm = _FakeQueue(), _FakeQueue()
        settlement_sub = AnomalyToTicketSubscriber(
            queue=q_settle, dedup_store=_FakeDedup(), state_path=str(tmp_path / "s.json")
        )
        mtm_sub = MtmAnomalySubscriber(
            queue=q_mtm, dedup_store=_FakeDedup(), state_path=str(tmp_path / "m.json")
        )
        bus.subscribe(settlement_sub)
        bus.subscribe_mtm(mtm_sub)

        bus.publish_mtm(_mtm(_BIG_LOSS))

        assert len(q_mtm.tickets) == 1  # MTM channel fired
        assert q_settle.tickets == []  # settlement channel untouched

    def test_settlement_event_does_not_reach_mtm_subscriber(self, tmp_path) -> None:
        bus = SettlementBus()
        q_settle, q_mtm = _FakeQueue(), _FakeQueue()
        bus.subscribe(
            AnomalyToTicketSubscriber(
                queue=q_settle, dedup_store=_FakeDedup(), state_path=str(tmp_path / "s.json")
            )
        )
        bus.subscribe_mtm(
            MtmAnomalySubscriber(
                queue=q_mtm, dedup_store=_FakeDedup(), state_path=str(tmp_path / "m.json")
            )
        )
        bus.publish(
            SettlementEvent(
                contract_id="KXNFLGAME-26-BUF",
                predicted_prob=0.6,
                outcome=False,
                realized_pnl_cents=-5_000,
                side="yes",
                domain="nfl",
                settled_at=datetime(2026, 6, 5, 21, 0, tzinfo=UTC),
            )
        )
        assert len(q_settle.tickets) == 1  # settlement fired
        assert q_mtm.tickets == []  # MTM channel untouched

    def test_mtm_subscriber_has_separate_budget_path(self) -> None:
        # Distinct default state file ⇒ its own dedup window + rate-limit cap,
        # so high-frequency daily marks can't starve the settlement budget.
        assert (
            MtmAnomalySubscriber._DEFAULT_STATE_PATH
            != AnomalyToTicketSubscriber._DEFAULT_STATE_PATH
        )


class TestTournamentLeg:
    def test_continuous_strategy_scores_shadow_eligible_round(self, tmp_path) -> None:
        """The tournament leg of the loop: a profitable continuous strategy's
        daily PnL scores a high PSR round, feeding a real FuturesTournament.
        The record_round → leaderboard → auto-promote machinery is inherited
        from Tournament (covered by the binary-domain tests); here we verify the
        continuous PSR scorer clears the 0.5 + delta shadow-eligibility bar."""
        returns = [0.004 + 0.004 * math.sin(i * 1.3) for i in range(60)]
        r = score_round_for_strategy_pnl(
            challenger_name="tsmom_v2",
            as_of="2026-06-05",
            domain="futures",
            returns=returns,
            n_trials=3,
        )
        tour = FuturesTournament(state_path=str(tmp_path / "t.json"))
        # PSR (n_trials=3 selection penalty applied) clears the shadow bar
        # (baseline 0.5 + delta 0.05) by a wide margin for a real-edge strategy.
        assert r.ic is not None and r.ic > tour.baseline_ic + 0.05
        assert r.ic > 0.8
        assert tour.domain == "futures" and tour.baseline_ic == 0.5
