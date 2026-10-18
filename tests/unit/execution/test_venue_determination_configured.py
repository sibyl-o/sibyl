"""A contract the book MODELS but never trades is still asked about (ADR-031 §1.0).

The capture's candidates used to come from the ledger alone (open rows plus the settled
backfill). A ledger row exists only when a signal is not SKIP, so a configured contract
the trader evaluated and skipped every cycle was never asked about: on gmk,
KXCPI-26SEP-T0.1/0.2/0.3 (configs/paper_economics.toml) had 0 ledger rows and 0
``venue_determination`` rows after 20,661 SKIP evaluations, and the venue's verdict on a
market we model was never recorded.

These tests drive the REAL ``_capture_venue_determinations`` (and, where it matters, the
real sweep); only the venue fetch and the database are stood in for.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

import sibyl.execution.live_trader as lt
import sibyl.reality.determination_store as store_mod
import sibyl.reality.kalshi_determination as fetch_mod
from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.learning.settlement_bus import SettlementBus
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.kill_switch import KillSwitch
from sibyl.risk.risk_manager import RiskManager
from sibyl.trading.strategy import TradingStrategy

SEP = "KXCPI-26SEP-T0.2"  # configured, never traded: the gmk case
SEP3 = "KXCPI-26SEP-T0.3"
OCT = "KXCPI-26OCT-T0.2"  # configured AND in the ledger
FOMC = "KXFEDDECISION-26OCT-H0"
H25 = "KXFEDDECISION-26DEC-H25"
GDP_OLD = "KXGDP-26JUL30-T1.5"  # a settled ledger contract (backfill arm)
WX = "KXHIGHCHI-26OCT20-T71"
NHL = "KXNHLGAME-26OCT20SEADAL-SEA"


class _Clock:
    """``time`` with a settable ``monotonic()`` (everything else is the real one)."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name):
        import time

        return getattr(time, name)


class _Batches(list):
    """The batches (a list), plus the store timing reads the capture made."""


def _row(cid: str) -> dict:
    return {
        "contract_id": cid,
        "prediction_id": f"p_{cid}",
        "model_id": "economics_bayesian_v3",
        "model_version": 1,
        "regime_id": "1",
        "predicted_prob": 0.6,
    }


def _ok(_t: str) -> tuple[str, str, int, None]:
    return ("active", "", 200, None)


def _trader(domain: str, configured: list[str], rows: list[dict], events: list) -> LiveTrader:
    client = type("PaperMarketClient", (), {})()
    config = LiveTraderConfig(
        mode="paper", contract_ids=list(configured), poll_interval_seconds=0.01
    )
    risk_manager = MagicMock(spec=RiskManager)
    risk_manager.kill_switch = MagicMock(spec=KillSwitch)
    trader = LiveTrader(
        config=config,
        client=client,
        strategy=AsyncMock(spec=TradingStrategy),
        risk_manager=risk_manager,
        executor=AsyncMock(spec=TradeExecutor),
        pnl_tracker=MagicMock(spec=PnLTracker),
    )
    trader._settlement_bus = SettlementBus()
    trader._config.tournament_model_id = ""
    trader._config.production_model_id = ""
    trader._process_ledger_domain = lambda: domain  # type: ignore[method-assign]
    trader._forecast_settle_domains = lambda: {domain}  # type: ignore[method-assign]

    class _Ledger:
        def open_forecast_rows_for_domain(self, d):
            return list(rows)

        def mark_settled_forecasts(self, *, contract_id, outcome, **_kw):
            events.append(("settle", contract_id, outcome))
            return 1

    trader._alpha_ledger = _Ledger()
    trader._pnl_tracker.open_position_ids = set()  # type: ignore[misc]  # a MagicMock

    def _settler(cids):
        events.append(("settler", tuple(sorted(cids))))
        return []

    trader._contract_settler = _settler
    return trader


def _world(
    monkeypatch,
    *,
    uncaptured=(),
    reask=(),
    answer=None,
    budget=None,
    timing=None,
):
    """Patch the venue + store. ``batches`` keeps each pass's tickers IN BATCH ORDER (the
    priority under test); ``answer(ticker)`` -> (status, result, http_status, error)."""
    batches: _Batches = _Batches()
    clock = _Clock()
    monkeypatch.setattr(lt, "time", clock)
    wall = datetime(2026, 10, 18, 20, 0, tzinfo=UTC)
    monkeypatch.setattr(lt, "_determination_wall_now", lambda: wall)
    if budget is not None:
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", budget)

    def _default(_t):
        return ("active", "", 200, None)

    ans = answer or _default

    def _fetch(tickers, **_kw):
        batch = tuple(tickers)
        batches.append(batch)
        for t in batch:
            status, result, http, err = ans(t)
            yield fetch_mod.VenueDetermination(
                requested_ticker=t,
                venue_ticker=None if err else t,
                venue_result=result,
                venue_status=status,
                fetched_at=datetime.now(UTC),
                source_url="u",
                http_status=http,
                fetch_error=err,
            )

    class _Store:
        def __init__(self, db=None):
            pass

        def record_many(self, determinations, *, domain):
            summary = store_mod.CaptureSummary(domain=domain)
            for det in determinations:
                summary.n_attempted += 1
                summary.n_recorded += 1
                if det.fetch_error is not None:
                    summary.n_fetch_error += 1
                if det.is_usable:
                    summary.n_usable += 1
                    if (det.venue_status or "").lower() == "finalized":
                        summary.terminal_tickers.add(det.requested_ticker)
            return summary

    monkeypatch.setattr(fetch_mod, "fetch_determinations", _fetch)
    monkeypatch.setattr(store_mod, "DeterminationStore", _Store)
    monkeypatch.setattr(store_mod, "uncaptured_settled_tickers", lambda d, **kw: list(uncaptured))
    monkeypatch.setattr(store_mod, "finalized_due_for_reask", lambda d, **kw: list(reask))
    monkeypatch.setattr(store_mod, "review_due_for_reask", lambda d, **kw: [])
    monkeypatch.setattr(store_mod, "outstanding_review_timing", lambda *a, **kw: {})

    # The durable anchor: a ticker given a stored ``timing`` is anchored on ITS first
    # finalized capture; any other on ``wall``.
    def _anchors(tickers, **_kw):
        known = timing if isinstance(timing, dict) else {}
        return {t: known[t][0] if t in known else wall for t in tickers}

    monkeypatch.setattr(store_mod, "first_finalized_at", _anchors)
    # The store's FINALIZED capture timing per ticker: {ticker: (first finalized, last
    # capture)}; empty = the store holds no finalized capture (a fresh database). A
    # callable stands in for a failing read (it returns None).
    timing_reads: list[tuple[str, ...]] = []

    def _timing(tickers, *, domain, **_kw):
        keys = tuple(sorted(tickers))
        timing_reads.append(keys)
        got = timing(keys) if callable(timing) else dict(timing or {})
        return None if got is None else {k: v for k, v in got.items() if k in keys}

    monkeypatch.setattr(store_mod, "finalized_capture_timing", _timing, raising=False)
    monkeypatch.delenv("SIBYL_VENUE_DETERMINATION_CAPTURE", raising=False)
    batches.timing_reads = timing_reads  # type: ignore[attr-defined]
    return batches, clock


class TestAConfiguredNeverTradedContractIsAsked:
    def test_the_gmk_case_a_skipped_cpi_contract_is_fetched_and_recorded(self, monkeypatch):
        """RED on 554a63ad6: no ledger row, so the venue was never asked."""
        events: list = []
        batches, _ = _world(monkeypatch)
        trader = _trader("economics", [SEP], [], events)
        trader._settle_signal_forecasts()
        assert batches == [(SEP,)]

    def test_alongside_open_rows_every_configured_contract_is_asked_once(self, monkeypatch):
        events: list = []
        batches, _ = _world(monkeypatch)
        trader = _trader("economics", [OCT, SEP, SEP3], [_row(OCT)], events)
        trader._settle_signal_forecasts()
        assert batches == [(OCT, SEP, SEP3)]

    def test_a_configured_contract_dropped_from_the_universe_is_still_asked(self, monkeypatch):
        # The past-date filter removes a contract from `contract_ids` the day after its
        # resolution date: exactly when the venue's verdict exists. Configured once in
        # this process is enough.
        events: list = []
        batches, clock = _world(monkeypatch)
        trader = _trader("economics", [SEP], [], events)
        trader._capture_venue_determinations("economics", set())
        trader._config.contract_ids = []
        clock.now += lt._DETERMINATION_RECAPTURE_S
        trader._capture_venue_determinations("economics", set())
        assert batches == [(SEP,), (SEP,)]


class TestLedgerContractsKeepPriority:
    def test_open_contracts_fill_a_full_budget_first(self, monkeypatch):
        events: list = []
        batches, _ = _world(monkeypatch, budget=2)
        trader = _trader("economics", [SEP, OCT, FOMC], [_row(OCT), _row(FOMC)], events)
        trader._settle_signal_forecasts()
        assert batches == [(OCT, FOMC)]  # the open arm's own (sorted) order

    def test_a_held_contract_keeps_its_slot_under_a_full_budget(self, monkeypatch):
        events: list = []
        batches, _ = _world(monkeypatch, budget=1)
        trader = _trader("economics", [SEP, FOMC], [_row(FOMC)], events)
        trader._pnl_tracker.open_position_ids = {FOMC}
        trader._settle_signal_forecasts()
        assert batches == [(FOMC,)]

    def test_every_backfill_arm_outranks_a_configured_contract(self, monkeypatch):
        events: list = []
        batches, _ = _world(monkeypatch, uncaptured=[GDP_OLD], reask=[FOMC], budget=3)
        trader = _trader("economics", [SEP, SEP3], [_row(OCT)], events)
        trader._settle_signal_forecasts()
        assert batches == [(OCT, GDP_OLD, FOMC)]

    def test_configured_contracts_fill_the_remaining_budget(self, monkeypatch):
        events: list = []
        batches, _ = _world(monkeypatch, uncaptured=[GDP_OLD], budget=3)
        trader = _trader("economics", [SEP, SEP3], [_row(OCT)], events)
        trader._settle_signal_forecasts()
        assert batches == [(OCT, GDP_OLD, SEP)]

    def test_a_configured_contract_in_a_ledger_arm_is_asked_there_once(self, monkeypatch):
        events: list = []
        batches, _ = _world(monkeypatch, uncaptured=[SEP])
        trader = _trader("economics", [SEP, SEP3], [_row(OCT)], events)
        trader._settle_signal_forecasts()
        assert batches == [(OCT, SEP, SEP3)]


class TestScope:
    def test_the_kill_switch_still_disables_everything(self, monkeypatch):
        events: list = []
        batches, _ = _world(monkeypatch, uncaptured=[GDP_OLD])
        monkeypatch.setenv("SIBYL_VENUE_DETERMINATION_CAPTURE", "0")
        trader = _trader("economics", [SEP, OCT], [_row(OCT)], events)
        trader._settle_signal_forecasts()
        assert batches == []

    def test_a_non_capture_domain_gets_nothing(self, monkeypatch):
        events: list = []
        batches, _ = _world(monkeypatch)
        trader = _trader("nhl", [NHL], [], events)
        trader._capture_venue_determinations("nhl", set())
        assert batches == []

    def test_weather_configured_contracts_are_not_added(self, monkeypatch):
        # Scoped to economics: weather's universe is auto-generated (60 contracts on gmk,
        # 2026-10-18) and its ledger arms already spend the 25-per-sweep budget.
        events: list = []
        batches, _ = _world(monkeypatch)
        trader = _trader("weather", [WX], [], events)
        trader._capture_venue_determinations("weather", set())
        assert batches == []

    def test_a_configured_contract_of_another_domain_is_not_asked(self, monkeypatch):
        # A multi-domain book: the economics sweep asks only economics contracts.
        events: list = []
        batches, _ = _world(monkeypatch)
        trader = _trader("economics", [WX, NHL, SEP], [], events)
        trader._capture_venue_determinations("economics", set())
        assert batches == [(SEP,)]

    def test_an_unattributable_configured_id_is_not_asked(self, monkeypatch):
        events: list = []
        batches, _ = _world(monkeypatch)
        trader = _trader("economics", ["TEST"], [], events)
        trader._capture_venue_determinations("economics", set())
        assert batches == []


class TestTerminalAndDeadLetter:
    def test_a_finalized_configured_contract_is_terminal(self, monkeypatch):
        events: list = []
        batches, clock = _world(monkeypatch, answer=lambda t: ("finalized", "yes", 200, None))
        trader = _trader("economics", [SEP], [], events)
        trader._capture_venue_determinations("economics", set())
        clock.now += lt._DETERMINATION_RECAPTURE_S
        trader._capture_venue_determinations("economics", set())
        assert batches == [(SEP,)]
        # ... and it IS asked again on the #2396 weekly cadence.
        clock.now += lt._FINALIZED_REASK_S
        trader._capture_venue_determinations("economics", set())
        assert batches == [(SEP,), (SEP,)]

    def test_an_active_configured_contract_is_asked_hourly_not_every_sweep(self, monkeypatch):
        events: list = []
        batches, clock = _world(monkeypatch)
        trader = _trader("economics", [SEP], [], events)
        trader._capture_venue_determinations("economics", set())
        clock.now += lt._DETERMINATION_RECAPTURE_S - 1
        trader._capture_venue_determinations("economics", set())
        assert batches == [(SEP,)]
        clock.now += 1
        trader._capture_venue_determinations("economics", set())
        assert batches == [(SEP,), (SEP,)]

    @staticmethod
    def _404(t):
        return ("", "", 404, "HTTP 404")

    def _sweeps(self, trader, clock, n):
        for _ in range(n):
            trader._capture_venue_determinations("economics", set())
            clock.now += lt._DETERMINATION_RECAPTURE_S

    def test_a_configured_ticker_the_venue_404s_is_dead_lettered(self, monkeypatch):
        events: list = []
        batches, clock = _world(monkeypatch, answer=self._404)
        trader = _trader("economics", [SEP], [], events)
        self._sweeps(trader, clock, lt._FORECAST_DEAD_LETTER_MISSES + 3)
        assert batches == [(SEP,)] * lt._FORECAST_DEAD_LETTER_MISSES

    def test_one_404_short_of_the_threshold_is_still_asked(self, monkeypatch):
        events: list = []
        seq = iter([self._404(SEP)] * (lt._FORECAST_DEAD_LETTER_MISSES - 1))
        batches, clock = _world(monkeypatch, answer=lambda t: next(seq, ("active", "", 200, None)))
        trader = _trader("economics", [SEP], [], events)
        self._sweeps(trader, clock, lt._FORECAST_DEAD_LETTER_MISSES + 2)
        assert len(batches) == lt._FORECAST_DEAD_LETTER_MISSES + 2

    def test_a_clean_answer_resets_the_404_count(self, monkeypatch):
        events: list = []
        n = lt._FORECAST_DEAD_LETTER_MISSES
        script = (
            [self._404(SEP)] * (n - 1) + [("active", "", 200, None)] + [self._404(SEP)] * (n - 1)
        )
        seq = iter(script)
        batches, clock = _world(monkeypatch, answer=lambda t: next(seq, ("active", "", 200, None)))
        trader = _trader("economics", [SEP], [], events)
        self._sweeps(trader, clock, len(script) + 1)
        assert len(batches) == len(script) + 1

    def test_a_transient_error_neither_counts_nor_resets(self, monkeypatch):
        events: list = []
        n = lt._FORECAST_DEAD_LETTER_MISSES
        script = [self._404(SEP)] * (n - 1) + [("", "", 429, "HTTP 429")] + [self._404(SEP)]
        seq = iter(script)
        batches, clock = _world(monkeypatch, answer=lambda t: next(seq, ("active", "", 200, None)))
        trader = _trader("economics", [SEP], [], events)
        self._sweeps(trader, clock, len(script) + 2)
        assert len(batches) == len(script)

    def test_a_ledger_held_404_is_not_dead_lettered(self, monkeypatch):
        # Unchanged: an OPEN ledger contract keeps its hourly ask whatever it answers.
        events: list = []
        batches, clock = _world(monkeypatch, answer=self._404)
        trader = _trader("economics", [OCT], [_row(OCT)], events)
        for _ in range(lt._FORECAST_DEAD_LETTER_MISSES + 2):
            trader._capture_venue_determinations("economics", {OCT})
            clock.now += lt._DETERMINATION_RECAPTURE_S
        assert batches == [(OCT,)] * (lt._FORECAST_DEAD_LETTER_MISSES + 2)

    def test_404s_answered_while_ledger_held_do_not_count_toward_the_configured_arm(
        self, monkeypatch
    ):
        # OCT 404s N times while its ledger row is open (alongside a configured-only SEP,
        # so the counter is wired). Its row then leaves the open set: the configured arm
        # still owes it a full N of its OWN 404s.
        events: list = []
        n = lt._FORECAST_DEAD_LETTER_MISSES
        batches, clock = _world(monkeypatch, answer=self._404)
        trader = _trader("economics", [OCT, SEP], [_row(OCT)], events)
        for _ in range(n):
            trader._capture_venue_determinations("economics", {OCT})
            clock.now += lt._DETERMINATION_RECAPTURE_S
        trader._capture_venue_determinations("economics", set())
        # SEP's own N 404s dead-lettered it; OCT's, answered on the open arm, did not.
        assert len(batches) == n + 1
        assert batches[-1] == (OCT,)

    def test_a_dead_lettered_configured_ticker_is_asked_once_it_has_a_ledger_row(self, monkeypatch):
        events: list = []
        batches, clock = _world(monkeypatch, answer=self._404)
        trader = _trader("economics", [SEP], [], events)
        self._sweeps(trader, clock, lt._FORECAST_DEAD_LETTER_MISSES + 1)
        trader._capture_venue_determinations("economics", {SEP})
        assert batches[-1] == (SEP,)
        assert len(batches) == lt._FORECAST_DEAD_LETTER_MISSES + 1


WALL = datetime(2026, 10, 18, 20, 0, tzinfo=UTC)  # ``_world``'s wall clock


class TestARestartKeepsTheDurableClock:
    """verify_semantics F2: "finalized" was known only from the in-memory terminal set,
    which a restart empties, so a fresh process re-asked every finalized configured
    ticker at once (gmk restarted the economics unit ~10 times in 4 days), and each
    re-ask wrote a fresh usable row that R1's domain-wide freshness counts. The store's
    timing is the clock, as ``_FINALIZED_DUE_FOR_REASK`` is for the ledger arms."""

    def test_a_restart_does_not_re_ask_a_ticker_the_store_holds_finalized(self, monkeypatch):
        """RED before the fold: batches == [(SEP,)]."""
        events: list = []
        timing = {SEP: (WALL - timedelta(days=2), WALL - timedelta(hours=1))}
        batches, _ = _world(monkeypatch, timing=timing)
        trader = _trader("economics", [SEP], [], events)  # a fresh process
        trader._capture_venue_determinations("economics", set())
        assert batches == []

    def test_it_is_re_asked_once_its_last_capture_is_a_week_old(self, monkeypatch):
        events: list = []
        last = WALL - timedelta(days=6)
        batches, clock = _world(monkeypatch, timing={SEP: (WALL - timedelta(days=9), last)})
        trader = _trader("economics", [SEP], [], events)
        trader._capture_venue_determinations("economics", set())
        assert batches == []
        clock.now += timedelta(days=1).total_seconds() - 1
        trader._capture_venue_determinations("economics", set())
        assert batches == []
        clock.now += 1  # exactly _FINALIZED_REASK_S after the stored last capture
        trader._capture_venue_determinations("economics", set())
        assert batches == [(SEP,)]

    def test_a_stored_last_capture_over_a_week_old_is_asked_at_once(self, monkeypatch):
        events: list = []
        timing = {SEP: (WALL - timedelta(days=9), WALL - timedelta(days=8))}
        batches, _ = _world(monkeypatch, timing=timing)
        trader = _trader("economics", [SEP], [], events)
        trader._capture_venue_determinations("economics", set())
        assert batches == [(SEP,)]

    def test_past_its_45_day_window_it_is_never_re_asked(self, monkeypatch):
        events: list = []
        first = WALL - timedelta(days=lt._DETERMINATION_BACKFILL_DAYS, seconds=1)
        batches, _ = _world(monkeypatch, timing={SEP: (first, WALL - timedelta(days=30))})
        trader = _trader("economics", [SEP], [], events)
        trader._capture_venue_determinations("economics", set())
        assert batches == []

    def test_a_ticker_the_store_holds_no_finalized_capture_for_is_asked(self, monkeypatch):
        events: list = []
        batches, _ = _world(monkeypatch, timing={SEP: (WALL, WALL)})
        trader = _trader("economics", [SEP, SEP3], [], events)
        trader._capture_venue_determinations("economics", set())
        assert batches == [(SEP3,)]

    def test_an_unreadable_timing_holds_the_unseen_tickers_out_this_pass(self, monkeypatch):
        """Fail closed: unknown is never "not finalized". The read is retried next pass."""
        events: list = []
        state = {"ok": False}
        batches, clock = _world(monkeypatch, timing=lambda keys: {} if state["ok"] else None)
        trader = _trader("economics", [OCT, SEP], [_row(OCT)], events)
        trader._settle_signal_forecasts()
        assert batches == [(OCT,)]  # the ledger arm is untouched
        state["ok"] = True
        clock.now += 1
        trader._capture_venue_determinations("economics", {OCT})
        assert batches == [(OCT,), (SEP,)]

    def test_the_timing_is_read_once_per_ticker_per_process(self, monkeypatch):
        events: list = []
        batches, clock = _world(monkeypatch, timing={})
        trader = _trader("economics", [SEP, SEP3], [], events)
        for _ in range(3):
            trader._capture_venue_determinations("economics", set())
            clock.now += lt._DETERMINATION_RECAPTURE_S
        assert batches.timing_reads == [(SEP, SEP3)]
        assert len(batches) == 3

    def test_a_stored_last_capture_never_replaces_this_process_own_attempt(self, monkeypatch):
        # OCT is asked on the OPEN arm (stamped now), then leaves the open set. When the
        # configured arm first sees it, the store says finalized with an OLDER last
        # capture: OCT joins the terminal set, but keeps this process's own stamp, so it
        # is not re-asked at once.
        events: list = []
        timing = {OCT: (WALL - timedelta(days=9), WALL - timedelta(days=8))}
        batches, clock = _world(monkeypatch, timing=timing)
        trader = _trader("economics", [OCT], [_row(OCT)], events)
        trader._capture_venue_determinations("economics", {OCT})
        clock.now += lt._DETERMINATION_RECAPTURE_S
        trader._capture_venue_determinations("economics", set())
        assert batches == [(OCT,)]

    def test_an_in_process_attempt_is_never_moved_by_the_stored_one(self, monkeypatch):
        # A configured ticker this process already asked keeps ITS stamp: the seed only
        # fills a ticker the process has no attempt for.
        events: list = []
        batches, clock = _world(monkeypatch, timing={})
        trader = _trader("economics", [SEP], [], events)
        trader._capture_venue_determinations("economics", set())
        clock.now += lt._DETERMINATION_RECAPTURE_S
        trader._capture_venue_determinations("economics", set())
        assert batches == [(SEP,), (SEP,)]


class TestAHungVenueDoesNotMultiplyTheStall:
    """verify_budget S7: with the venue hanging, every pass was cut by the 60 s budget
    after ~2 configured tickers and the uncut rest started another blocking pass a
    minute later (24 blocking passes in 3 h against 3). After a pass the wall-clock
    budget cut, the configured arm sits out until a pass completes uncut."""

    @staticmethod
    def _slow(monkeypatch, clock, cost_s):
        inner = fetch_mod.fetch_determinations

        def _fetch(tickers, **kw):
            for det in inner(tickers, **kw):
                clock.now += cost_s
                yield det

        monkeypatch.setattr(fetch_mod, "fetch_determinations", _fetch)

    def test_a_cut_pass_keeps_the_configured_arm_out_of_the_next(self, monkeypatch):
        """RED before the fold: the second sweep fetched configured tickers."""
        events: list = []
        batches, clock = _world(monkeypatch, answer=lambda t: ("", "", None, "timeout"))
        self._slow(monkeypatch, clock, 40.0)
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        trader._capture_venue_determinations("economics", {FOMC})
        assert batches == [(FOMC, SEP, SEP3)]  # cut after FOMC + SEP (80 s >= 60 s)
        clock.now += 60
        trader._capture_venue_determinations("economics", {FOMC})
        assert batches == [(FOMC, SEP, SEP3)]  # SEP3 still due, but the arm sits out

    def test_an_uncut_pass_lets_the_configured_arm_back_in(self, monkeypatch):
        events: list = []
        state = {"cost": 40.0}
        batches, clock = _world(monkeypatch)
        inner = fetch_mod.fetch_determinations

        def _fetch(tickers, **kw):
            for det in inner(tickers, **kw):
                clock.now += state["cost"]
                yield det

        monkeypatch.setattr(fetch_mod, "fetch_determinations", _fetch)
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        trader._capture_venue_determinations("economics", {FOMC})  # cut
        state["cost"] = 0.1  # the venue recovers, well inside the hour
        clock.now += 60
        trader._capture_venue_determinations("economics", {FOMC, H25})  # H25 only, uncut
        trader._capture_venue_determinations("economics", {FOMC, H25})  # the arm is back
        assert batches == [(FOMC, SEP, SEP3), (H25,), (SEP3,)]

    def test_a_cut_pass_never_holds_a_ledger_ticker_back(self, monkeypatch):
        events: list = []
        batches, clock = _world(monkeypatch, answer=lambda t: ("", "", None, "timeout"))
        self._slow(monkeypatch, clock, 40.0)
        trader = _trader("economics", [FOMC, OCT, SEP], [_row(FOMC), _row(OCT)], events)
        trader._capture_venue_determinations("economics", {FOMC, OCT})
        assert batches == [(OCT, FOMC, SEP)]  # cut after OCT + FOMC
        clock.now += 60  # inside the hold: a NEW open contract is still asked
        trader._capture_venue_determinations("economics", {FOMC, OCT, H25})
        assert batches[-1] == (H25,)  # the ledger ticker is asked; SEP sits out

    def test_a_venue_that_stays_slow_never_starves_the_arm(self, monkeypatch):
        """Every pass cut (a slow venue, not a dead one): the arm is offered again one
        recapture interval after the last cut pass it was in, so it still gets a pass an
        hour instead of none (the harness's S2 under an uncut-pass-only release)."""
        events: list = []
        batches, clock = _world(monkeypatch, answer=lambda t: ("", "", None, "timeout"))
        self._slow(monkeypatch, clock, 40.0)
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        start = clock.now
        trader._capture_venue_determinations("economics", {FOMC})  # cut
        for _ in range(55):  # the pass itself took 80 s of the hour
            clock.now += 60
            trader._capture_venue_determinations("economics", {FOMC})
        assert len(batches) == 1  # held out for the hour
        clock.now = start + lt._DETERMINATION_RECAPTURE_S
        trader._capture_venue_determinations("economics", {FOMC})
        assert batches[-1] == (FOMC, SEP3, SEP)

    def test_the_hold_is_per_domain(self, monkeypatch):
        events: list = []
        batches, clock = _world(monkeypatch, answer=lambda t: ("", "", None, "timeout"))
        self._slow(monkeypatch, clock, 40.0)
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        trader._determination_configured_troubled.add("weather")
        trader._determination_configured_in_at["weather"] = clock.now
        trader._capture_venue_determinations("economics", {FOMC})
        assert batches == [(FOMC, SEP, SEP3)]

    def test_ledger_only_passes_never_move_the_release_clock(self, monkeypatch):
        """A venue that errors on EVERY fetch while the ledger keeps offering new tickers
        (every pass troubled, none with the configured arm in it): the arm is still let
        back in one recapture interval after it last ran. If a ledger-only pass moved
        the clock, the arm would starve for as long as the venue stays bad."""
        events: list = []
        batches, clock = _world(monkeypatch, answer=lambda t: ("", "", None, "timeout"))
        trader = _trader("economics", [SEP], [], events)
        start = clock.now
        trader._capture_venue_determinations("economics", set())  # the arm runs: SEP
        opened: set[str] = set()
        for i in range(61):
            clock.now += 60
            opened.add(f"KXCPI-26OCT-T9.{i:02d}")
            trader._capture_venue_determinations("economics", set(opened))
            if clock.now - start < lt._DETERMINATION_RECAPTURE_S:
                assert SEP not in batches[-1]
        assert clock.now - start >= lt._DETERMINATION_RECAPTURE_S
        assert [b for b in batches if SEP in b] == [(SEP,), ("KXCPI-26OCT-T9.59", SEP)]

    def test_a_fetch_error_pass_keeps_the_configured_arm_out_of_the_next(self, monkeypatch):
        """RED on the cut-only hold: a pass the budget did NOT cut, but whose fetches
        errored (a 429 storm, a dropped connection), let the arm straight back in."""
        events: list = []
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 2)
        batches, clock = _world(
            monkeypatch, answer=lambda t: ("", "", 429, "HTTP 429") if t == FOMC else _ok(t)
        )
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        trader._capture_venue_determinations("economics", {FOMC})
        assert batches == [(FOMC, SEP)]  # count-capped, consumed in full: not cut
        clock.now += 60
        trader._capture_venue_determinations("economics", {FOMC, H25})
        assert batches[-1] == (H25,)  # SEP3 is due, but the arm sits out

    def test_a_clean_uncut_pass_does_not_hold_the_arm(self, monkeypatch):
        """Must-survive control for the fetch-error clause: the same shape, no error."""
        events: list = []
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 2)
        batches, clock = _world(monkeypatch)
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        trader._capture_venue_determinations("economics", {FOMC})
        clock.now += 60
        trader._capture_venue_determinations("economics", {FOMC, H25})
        assert batches == [(FOMC, SEP), (H25, SEP3)]

    def test_a_cut_ledger_only_pass_holds_an_arm_that_was_in_a_recent_pass(self, monkeypatch):
        """RED on the cut-only hold: the hold fired only if the configured arm was IN the
        cut pass. Here the arm ran clean, then a ledger-only pass hung on the venue; the
        next sweep must not stack a configured stall on top."""
        events: list = []
        n1, n2, n3 = "KXCPI-26OCT-T0.3", "KXCPI-26OCT-T0.4", "KXCPI-26OCT-T0.5"
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 2)
        state = {"cost": 0.0}
        batches, clock = _world(monkeypatch)
        inner = fetch_mod.fetch_determinations

        def _fetch(tickers, **kw):
            for det in inner(tickers, **kw):
                clock.now += state["cost"]
                yield det

        monkeypatch.setattr(fetch_mod, "fetch_determinations", _fetch)
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        trader._capture_venue_determinations("economics", {FOMC})  # clean: FOMC, SEP
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 3)
        state["cost"] = 40.0
        clock.now += 60
        trader._capture_venue_determinations("economics", {FOMC, n1, n2, n3})
        assert batches[-1] == (n1, n2, n3)  # ledger-only, cut after n1 + n2
        state["cost"] = 0.0
        clock.now += 60
        trader._capture_venue_determinations("economics", {FOMC, n1, n2, n3})
        assert batches[-1] == (n3,)  # the ledger remainder; SEP3 sits out

    def test_a_pass_that_raises_holds_the_arm(self, monkeypatch):
        events: list = []
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 2)
        batches, clock = _world(monkeypatch)
        inner = fetch_mod.fetch_determinations
        state = {"boom": True}

        def _fetch(tickers, **kw):
            for det in inner(tickers, **kw):
                yield det
                if state["boom"]:
                    raise ConnectionError("reset by peer")

        monkeypatch.setattr(fetch_mod, "fetch_determinations", _fetch)
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        trader._capture_venue_determinations("economics", {FOMC})
        state["boom"] = False
        clock.now += 60
        trader._capture_venue_determinations("economics", {FOMC, H25})
        assert batches[-1] == (H25,)

    def test_the_hold_releases_one_recapture_interval_after_the_arm_last_ran(self, monkeypatch):
        """The release is pinned at the exact instant (both sides of the bound)."""
        events: list = []
        batches, clock = _world(monkeypatch, answer=lambda t: ("", "", None, "timeout"))
        self._slow(monkeypatch, clock, 40.0)
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        start = clock.now
        trader._capture_venue_determinations("economics", {FOMC})  # cut, arm in it
        clock.now = start + lt._DETERMINATION_RECAPTURE_S - 1
        trader._capture_venue_determinations("economics", {FOMC})
        assert len(batches) == 1
        clock.now = start + lt._DETERMINATION_RECAPTURE_S
        trader._capture_venue_determinations("economics", {FOMC})
        assert len(batches) == 2 and SEP3 in batches[-1]


class TestOnlyASickVenueHoldsTheArm:
    """cap2 verify, finding 1: a 404 (or any other definitive refusal) is the venue
    ANSWERING, not a hung venue. On gmk every economics pass carried 404s (25 of 25
    capture lines in 24 h), so counting them as trouble engaged the hold permanently and
    asked configured tickers past the count cap every 2 h instead of hourly. Only what
    the fetcher itself treats as transient (no HTTP status: a timeout or a network error;
    a 429; a 5xx) marks a pass troubled.

    Finding 2: a pass the wall-clock budget cut while every consumed fetch answered
    cleanly is a slow venue, not a sick one. Its hold yields only to ledger work: with no
    ledger ticker due, the configured remainder runs next sweep instead of waiting out
    the hour (no pass can come out clean while the hold keeps every pass from running)."""

    @pytest.mark.parametrize(
        ("http", "err", "held"),
        [
            (404, "HTTP 404", False),
            (400, "HTTP 400", False),
            (428, "HTTP 428", False),
            (430, "HTTP 430", False),
            (499, "HTTP 499", False),
            (200, "undecodable body: JSONDecodeError", False),
            (429, "HTTP 429", True),
            (500, "HTTP 500", True),
            (503, "HTTP 503", True),
            (None, "timeout", True),
        ],
    )
    def test_only_a_transient_fetch_error_holds_the_arm(self, monkeypatch, http, err, held):
        events: list = []
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 2)
        batches, clock = _world(
            monkeypatch, answer=lambda t: ("", "", http, err) if t == FOMC else _ok(t)
        )
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        trader._capture_venue_determinations("economics", {FOMC})
        assert batches == [(FOMC, SEP)]  # count-capped, consumed in full: not cut
        clock.now += 60
        trader._capture_venue_determinations("economics", {FOMC, H25})
        assert batches[-1] == ((H25,) if held else (H25, SEP3))

    def test_a_ledger_ticker_that_always_404s_never_slows_the_arm(self, monkeypatch):
        """The gmk shape over two hours: one open ledger ticker answers 404 on every
        pass, and the configured arm overflows the count cap. The overflow is asked the
        next sweep, every hour, never once per two hours."""
        events: list = []
        c3 = "KXCPI-26SEP-T0.4"
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 3)
        batches, clock = _world(
            monkeypatch, answer=lambda t: ("", "", 404, "HTTP 404") if t == FOMC else _ok(t)
        )
        trader = _trader("economics", [FOMC, SEP, SEP3, c3], [_row(FOMC)], events)
        asked_at: dict[str, list[int]] = {}
        for k in range(120):
            n_before = len(batches)
            trader._capture_venue_determinations("economics", {FOMC})
            for b in batches[n_before:]:
                for t in b:
                    asked_at.setdefault(t, []).append(k)
            clock.now += 60
        assert asked_at[c3] == [1, 61]
        assert asked_at[SEP] == [0, 60] and asked_at[SEP3] == [0, 60]

    def test_a_cut_pass_on_an_answering_venue_releases_when_no_ledger_work_is_due(
        self, monkeypatch
    ):
        """RED on f4b994bf5: the arm sat out the full hour after a clean cut pass,
        because no ledger ticker was due, so no pass ran and none could come out clean."""
        events: list = []
        batches, clock = _world(monkeypatch)
        TestAHungVenueDoesNotMultiplyTheStall._slow(monkeypatch, clock, 40.0)
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        trader._capture_venue_determinations("economics", {FOMC})
        assert batches == [(FOMC, SEP, SEP3)]  # cut after FOMC + SEP (80 s >= 60 s)
        clock.now += 60
        trader._capture_venue_determinations("economics", {FOMC})
        assert batches[-1] == (SEP3,)

    def test_a_clean_cut_pass_after_a_sick_one_lowers_the_hold_to_the_cut_rule(self, monkeypatch):
        """A sick pass holds the arm for the hour; a later pass that answered every fetch
        but was cut, then the ledger remainder, and the arm runs once no ledger work is
        due. (Whether the cut pass itself lowers the sick hold is not observable: inside
        the hold every pass is ledger-only, and a cut leaves a ledger remainder whose
        clean pass clears both holds; fold mutant C4 is a must-survive control.)"""
        events: list = []
        n1, n2, n3 = "KXCPI-26OCT-T0.3", "KXCPI-26OCT-T0.4", "KXCPI-26OCT-T0.5"
        state = {"err": True, "cost": 0.0}
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 2)
        batches, clock = _world(
            monkeypatch,
            answer=lambda t: ("", "", None, "timeout") if state["err"] else _ok(t),
        )
        inner = fetch_mod.fetch_determinations

        def _fetch(tickers, **kw):
            for det in inner(tickers, **kw):
                clock.now += state["cost"]
                yield det

        monkeypatch.setattr(fetch_mod, "fetch_determinations", _fetch)
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        trader._capture_venue_determinations("economics", {FOMC})  # sick: FOMC, SEP
        state.update(err=False, cost=40.0)
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 3)
        clock.now += 60
        trader._capture_venue_determinations("economics", {FOMC, n1, n2, n3})
        assert batches[-1] == (n1, n2, n3)  # ledger-only, cut after n1 + n2, clean
        state["cost"] = 0.0
        clock.now += 60
        trader._capture_venue_determinations("economics", {FOMC, n1, n2, n3})
        assert batches[-1] == (n3,)  # ledger work due: the arm still yields
        trader._capture_venue_determinations("economics", {FOMC, n1, n2, n3})
        assert batches[-1] == (SEP3,)  # none due: the arm runs

    def test_a_cut_hold_still_releases_one_recapture_interval_after_the_arm_ran(self, monkeypatch):
        """An answering venue so slow that EVERY pass is cut while the ledger keeps
        offering new tickers: the cut hold never sees an idle sweep, so the hour is what
        lets the arm back in (both sides of the bound)."""
        events: list = []
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 1000)
        batches, clock = _world(monkeypatch)
        TestAHungVenueDoesNotMultiplyTheStall._slow(monkeypatch, clock, 40.0)
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        start = clock.now
        trader._capture_venue_determinations("economics", {FOMC})  # cut, arm in it
        assert batches == [(FOMC, SEP, SEP3)]
        opened: set[str] = {FOMC}
        i = 0
        while True:
            clock.now += 60
            for _ in range(3):  # 3 new each sweep, 2 consumed: every pass is cut
                opened.add(f"KXCPI-26OCT-T9.{i:03d}")
                i += 1
            at = clock.now
            trader._capture_venue_determinations("economics", set(opened))
            if at - start < lt._DETERMINATION_RECAPTURE_S:
                assert SEP3 not in batches[-1]
            else:
                assert SEP3 in batches[-1]
                break

    def test_a_clean_pass_clears_the_cut_hold(self, monkeypatch):
        """After a cut pass and then a clean, uncut one, the arm rides along with ledger
        work again inside the same hour (the cut hold is cleared, not left to the hour)."""
        events: list = []
        n = "KXCPI-26OCT-T0.3"
        state = {"cost": 40.0}
        batches, clock = _world(monkeypatch)
        inner = fetch_mod.fetch_determinations

        def _fetch(tickers, **kw):
            for det in inner(tickers, **kw):
                clock.now += state["cost"]
                yield det

        monkeypatch.setattr(fetch_mod, "fetch_determinations", _fetch)
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        trader._capture_venue_determinations("economics", {FOMC})  # cut
        state["cost"] = 0.1
        clock.now += 60
        trader._capture_venue_determinations("economics", {FOMC, H25})  # clean, uncut
        assert batches[-1] == (H25,)
        clock.now += 60
        trader._capture_venue_determinations("economics", {FOMC, H25, n})
        assert batches[-1] == (n, SEP3)

    def test_a_determination_with_no_fetch_error_is_never_a_transient_failure(self):
        def det(http, err):
            return fetch_mod.VenueDetermination(
                requested_ticker=SEP,
                venue_ticker=SEP,
                venue_result="",
                venue_status="active",
                fetched_at=datetime.now(UTC),
                source_url="u",
                http_status=http,
                fetch_error=err,
            )

        assert not lt._is_transient_fetch_failure(det(None, None))
        assert not lt._is_transient_fetch_failure(det(503, None))
        assert lt._is_transient_fetch_failure(det(None, "network error: ConnectError"))

    def test_a_sick_pass_holds_even_with_no_ledger_work_due(self, monkeypatch):
        """Must-survive control for the release: the same idle sweep after a pass whose
        fetches TIMED OUT stays held (the hung-venue floor, verify budget S7)."""
        events: list = []
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 2)
        batches, clock = _world(monkeypatch, answer=lambda t: ("", "", None, "timeout"))
        trader = _trader("economics", [FOMC, SEP, SEP3], [_row(FOMC)], events)
        trader._capture_venue_determinations("economics", {FOMC})
        clock.now += 60
        trader._capture_venue_determinations("economics", {FOMC})
        assert batches == [(FOMC, SEP)]


class TestADiagnosticRecordOnly:
    def test_a_configured_only_capture_settles_and_writes_nothing(self, monkeypatch):
        events: list = []
        _world(monkeypatch, answer=lambda t: ("finalized", "yes", 200, None))
        trader = _trader("economics", [OCT, SEP], [_row(OCT)], events)
        trader._settle_signal_forecasts()
        settler_calls = [e for e in events if e[0] == "settler"]
        assert settler_calls == [("settler", (OCT,))]
        assert not [e for e in events if e[0] == "settle"]


def test_the_configured_scope_is_economics_inside_the_capture_domains():
    assert lt._CONFIGURED_CAPTURE_DOMAINS <= lt._DETERMINATION_CAPTURE_DOMAINS
    assert ("economics" in lt._CONFIGURED_CAPTURE_DOMAINS) and (
        "weather" not in lt._CONFIGURED_CAPTURE_DOMAINS
    )
