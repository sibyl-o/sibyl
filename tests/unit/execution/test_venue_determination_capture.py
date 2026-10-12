"""The settle sweep captures the venue's determination — ADR-031 §1.0 wiring.

The property that matters is ORDERING plus INDEPENDENCE: the capture runs before
our settler and is not conditioned on what it returns. A capture placed after the
settler and gated on its output would record the venue's verdict only where our
parser already produced one, so the two records could never disagree about a
contract our parser got wrong — which is the only disagreement worth having.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.learning.settlement_bus import SettlementBus
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.kill_switch import KillSwitch
from sibyl.risk.risk_manager import RiskManager
from sibyl.trading.strategy import TradingStrategy

WX1 = "KXHIGHCHI-26SEP16-T71"
WX2 = "KXHIGHCHI-26SEP16-B75.5"


def _bare_trader() -> LiveTrader:
    client = type("PaperMarketClient", (), {})()
    config = LiveTraderConfig(mode="paper", contract_ids=["TEST"], poll_interval_seconds=0.01)
    risk_manager = MagicMock(spec=RiskManager)
    risk_manager.kill_switch = MagicMock(spec=KillSwitch)
    return LiveTrader(
        config=config,
        client=client,
        strategy=AsyncMock(spec=TradingStrategy),
        risk_manager=risk_manager,
        executor=AsyncMock(spec=TradeExecutor),
        pnl_tracker=MagicMock(spec=PnLTracker),
    )


def _row(cid: str) -> dict:
    return {
        "contract_id": cid,
        "prediction_id": f"p_{cid}",
        "model_id": "weather_v1",
        "model_version": 1,
        "regime_id": "1",
        "predicted_prob": 0.6,
    }


def _weather_trader(rows, events, *, settler=None):
    """A bare trader whose weather sweep records every step into ``events``."""
    trader = _bare_trader()
    trader._settlement_bus = SettlementBus()
    trader._config.tournament_model_id = ""
    trader._config.production_model_id = ""
    trader._process_ledger_domain = lambda: "weather"  # type: ignore[method-assign]
    trader._forecast_settle_domains = lambda: {"weather"}  # type: ignore[method-assign]

    class _Ledger:
        def open_forecast_rows_for_domain(self, domain):
            return list(rows)

        def mark_settled_forecasts(self, *, contract_id, outcome, **_kw):
            events.append(("settle", contract_id, outcome))
            return 1

    trader._alpha_ledger = _Ledger()
    trader._pnl_tracker.open_position_ids = set()

    def _default_settler(cids):
        events.append(("settler", tuple(sorted(cids))))
        return [(c, True, 75.5) for c in sorted(cids)]

    trader._contract_settler = settler or _default_settler
    return trader


def _patch_capture(monkeypatch, events, *, captured_batches):
    """Replace the venue fetch + store with recorders. The SELECTION logic under
    test (domain gate, kill switch, terminality, cooldown, budget) is the real
    code; only the network and the database are stood in for."""
    import sibyl.reality.determination_store as store_mod
    import sibyl.reality.kalshi_determination as fetch_mod

    def _fetch(tickers, **_kw):
        batch = tuple(sorted(tickers))
        captured_batches.append(batch)
        events.append(("capture", batch))
        for ticker in batch:
            yield fetch_mod.VenueDetermination(
                requested_ticker=ticker,
                venue_ticker=ticker,
                venue_result="no",
                venue_status="finalized",
                fetched_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
                source_url="u",
            )

    class _Store:
        def __init__(self, db=None):
            pass

        def record_many(self, determinations, *, domain):
            summary = store_mod.CaptureSummary(domain=domain)
            for det in determinations:
                summary.n_attempted += 1
                summary.n_recorded += 1
                summary.n_usable += 1
                summary.terminal_tickers.add(det.requested_ticker)
            return summary

    monkeypatch.setattr(fetch_mod, "fetch_determinations", _fetch)
    monkeypatch.setattr(store_mod, "DeterminationStore", _Store)


class TestOrderingAndIndependence:
    def test_capture_runs_before_the_settler(self, monkeypatch):
        events: list = []
        _patch_capture(monkeypatch, events, captured_batches=[])
        trader = _weather_trader([_row(WX1)], events)
        trader._settle_signal_forecasts()
        kinds = [e[0] for e in events]
        assert kinds.index("capture") < kinds.index("settler")

    def test_capture_happens_even_when_the_settler_resolves_nothing(self, monkeypatch):
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        trader = _weather_trader([_row(WX1)], events, settler=lambda cids: [])
        trader._settle_signal_forecasts()
        assert batches == [(WX1,)]
        assert not any(e[0] == "settle" for e in events)

    def test_capture_happens_even_when_the_settler_raises(self, monkeypatch):
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)

        def _boom(_cids):
            raise RuntimeError("settler down")

        trader = _weather_trader([_row(WX1)], events, settler=_boom)
        trader._settle_signal_forecasts()
        assert batches == [(WX1,)]


class TestSelection:
    def test_only_the_capture_domains_capture(self, monkeypatch):
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        trader = _weather_trader([_row("KXNHLGAME-26JUN30SEADAL-SEA")], events)
        trader._process_ledger_domain = lambda: "nhl"  # type: ignore[method-assign]
        trader._forecast_settle_domains = lambda: {"nhl"}  # type: ignore[method-assign]
        trader._settle_signal_forecasts()
        assert batches == []

    def test_economics_captures(self, monkeypatch):
        # Economics settled on FRED, and KXGDP-26JUL30-T1.5 went YES here where the venue
        # finalized NO (#2533): its sweep now asks the venue too, before its settler.
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        econ = "KXCPI-26SEP-T0.2"
        trader = _weather_trader([_row(econ)], events)
        trader._process_ledger_domain = lambda: "economics"  # type: ignore[method-assign]
        trader._forecast_settle_domains = lambda: {"economics"}  # type: ignore[method-assign]
        trader._settle_signal_forecasts()
        assert batches == [(econ,)]
        kinds = [e[0] for e in events]
        assert kinds.index("capture") < kinds.index("settler")

    def test_the_kill_switch_stops_the_capture(self, monkeypatch):
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        monkeypatch.setenv("SIBYL_VENUE_DETERMINATION_CAPTURE", "0")
        trader = _weather_trader([_row(WX1)], events)
        trader._settle_signal_forecasts()
        assert batches == []
        # ... and the settlement itself is untouched.
        assert any(e[0] == "settle" for e in events)

    def test_capture_is_on_by_default(self, monkeypatch):
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        monkeypatch.delenv("SIBYL_VENUE_DETERMINATION_CAPTURE", raising=False)
        trader = _weather_trader([_row(WX1)], events)
        trader._settle_signal_forecasts()
        assert batches == [(WX1,)]

    def test_a_terminal_ticker_is_not_re_fetched(self, monkeypatch):
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        trader = _weather_trader([_row(WX1)], events)
        trader._settle_signal_forecasts()
        trader._settle_signal_forecasts()
        assert batches == [(WX1,)]
        assert WX1 in trader._determination_terminal

    def test_a_non_terminal_ticker_is_re_fetched_after_the_cooldown(self, monkeypatch):
        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod

        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)

        class _NeverTerminal:
            def __init__(self, db=None):
                pass

            def record_many(self, determinations, *, domain):
                # The venue has not settled it yet: recorded, never terminal.
                summary = store_mod.CaptureSummary(domain=domain)
                for _ in determinations:
                    summary.n_attempted += 1
                    summary.n_recorded += 1
                return summary

        monkeypatch.setattr(store_mod, "DeterminationStore", _NeverTerminal)
        monkeypatch.setattr(lt, "_DETERMINATION_RECAPTURE_S", 0.0)
        trader = _weather_trader([_row(WX1)], events)
        trader._settle_signal_forecasts()
        trader._settle_signal_forecasts()
        assert batches == [(WX1,), (WX1,)]
        assert trader._determination_terminal == set()

    def test_a_determined_answer_is_re_asked_until_the_venue_finalizes(self, monkeypatch):
        """#2326 round 2. The REAL store decides terminality here — every other test in
        this class stands a recorder in for it, which is how `is_usable` alone retiring
        a `determined` answer went unseen: the backfill asked "until finalized", this
        process had already stopped asking, and the 24h fallback then settled on the one
        answer nobody re-read. Only the network and the database are stood in for."""
        import datetime as _dt

        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod
        import sibyl.reality.kalshi_determination as fetch_mod

        statuses = iter(["determined", "determined", "finalized"])
        batches: list = []

        def _fetch(tickers, **_kw):
            batches.append(tuple(sorted(tickers)))
            status = next(statuses)
            for t in tickers:
                yield fetch_mod.VenueDetermination(
                    requested_ticker=t,
                    venue_ticker=t,
                    venue_result="no",
                    venue_status=status,
                    fetched_at=_dt.datetime.now(_dt.UTC),
                    source_url="u",
                )

        class _Db:
            def execute(self, query, params=None):
                return None

        class _RealStoreFakeDb(store_mod.DeterminationStore):
            def __init__(self, db=None):
                super().__init__(_Db())

        monkeypatch.setattr(fetch_mod, "fetch_determinations", _fetch)
        monkeypatch.setattr(store_mod, "DeterminationStore", _RealStoreFakeDb)
        monkeypatch.setattr(lt, "_DETERMINATION_RECAPTURE_S", 0.0)
        trader = _weather_trader([_row(WX1)], [])
        for _ in range(4):
            trader._settle_signal_forecasts()
        assert batches == [(WX1,)] * 3, "re-asked while determined, retired once finalized"
        assert trader._determination_terminal == {WX1}

    def test_the_cooldown_suppresses_an_immediate_refetch(self, monkeypatch):
        import sibyl.reality.determination_store as store_mod

        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)

        class _NeverTerminal:
            def __init__(self, db=None):
                pass

            def record_many(self, determinations, *, domain):
                summary = store_mod.CaptureSummary(domain=domain)
                for _ in determinations:
                    summary.n_attempted += 1
                return summary

        monkeypatch.setattr(store_mod, "DeterminationStore", _NeverTerminal)
        trader = _weather_trader([_row(WX1)], events)
        trader._settle_signal_forecasts()
        trader._settle_signal_forecasts()
        assert batches == [(WX1,)]  # second sweep inside the 1h cooldown

    def test_the_per_sweep_budget_is_respected_and_the_backlog_drains(self, monkeypatch):
        import sibyl.execution.live_trader as lt

        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 2)
        rows = [_row(f"KXHIGHCHI-26SEP16-T{n}") for n in (70, 71, 72, 73, 74)]
        trader = _weather_trader(rows, events)
        trader._settle_signal_forecasts()
        assert len(batches[0]) == 2
        trader._settle_signal_forecasts()
        assert len(batches[1]) == 2
        trader._settle_signal_forecasts()
        assert len(batches[2]) == 1
        assert len({t for batch in batches for t in batch}) == 5


class TestFailSoft:
    def test_a_raising_store_never_breaks_the_settlement(self, monkeypatch):
        import sibyl.reality.determination_store as store_mod

        events: list = []

        class _Boom:
            def __init__(self, db=None):
                raise RuntimeError("no db")

        monkeypatch.setattr(store_mod, "DeterminationStore", _Boom)
        trader = _weather_trader([_row(WX1)], events)
        trader._settle_signal_forecasts()
        assert any(e[0] == "settle" for e in events)

    def test_a_raising_fetcher_never_breaks_the_settlement(self, monkeypatch):
        import sibyl.reality.kalshi_determination as fetch_mod

        events: list = []

        def _boom(_tickers, **_kw):
            raise RuntimeError("network gone")

        monkeypatch.setattr(fetch_mod, "fetch_determinations", _boom)
        trader = _weather_trader([_row(WX1)], events)
        trader._settle_signal_forecasts()
        assert any(e[0] == "settle" for e in events)

    def test_capture_failure_does_not_mark_anything_terminal(self, monkeypatch):
        import sibyl.reality.kalshi_determination as fetch_mod

        events: list = []

        def _boom(_tickers, **_kw):
            raise RuntimeError("network gone")

        monkeypatch.setattr(fetch_mod, "fetch_determinations", _boom)
        trader = _weather_trader([_row(WX1), _row(WX2)], events)
        trader._settle_signal_forecasts()
        assert trader._determination_terminal == set()


# ---------------------------------------------------------------------------
# Added after a panel round: capture driven from OPEN rows alone leaks three
# populations, and a synchronous fetch on the settle path is only "non-blocking"
# for exceptions.
# ---------------------------------------------------------------------------


class TestBackfill:
    """Open rows are not the population; settled-without-a-verdict is."""

    @staticmethod
    def _patch_backfill(monkeypatch, tickers, *, calls=None):
        import sibyl.reality.determination_store as store_mod

        def _uncaptured(domain, *, since, limit, db=None):
            if calls is not None:
                calls.append((domain, since, limit))
            return list(tickers)

        monkeypatch.setattr(store_mod, "uncaptured_settled_tickers", _uncaptured)
        # The re-ask arm (#2396) answers nothing unless a test says otherwise.
        monkeypatch.setattr(store_mod, "finalized_due_for_reask", lambda *a, **kw: [])
        monkeypatch.setattr(store_mod, "review_due_for_reask", lambda *a, **kw: [])
        # No outstanding review unless a test says otherwise (round 2 H3's timing read).
        monkeypatch.setattr(store_mod, "outstanding_review_timing", lambda *a, **kw: {})

    def test_a_domain_with_nothing_open_still_backfills(self, monkeypatch):
        # Every economics forecast settled (a curated list that rotted, #2533): the sweep
        # has no open rows, but settled contracts still lack the venue's verdict. The
        # backfill must still run, or the instrument stops (#2538 panel).
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        self._patch_backfill(monkeypatch, ["KXGDP-26OCT30-T1.5"])
        trader = _weather_trader([], events)
        trader._process_ledger_domain = lambda: "economics"  # type: ignore[method-assign]
        trader._forecast_settle_domains = lambda: {"economics"}  # type: ignore[method-assign]
        trader._settle_signal_forecasts()
        assert batches == [("KXGDP-26OCT30-T1.5",)]
        assert "settler" not in [e[0] for e in events]

    def test_a_settled_contract_with_no_verdict_is_re_asked(self, monkeypatch):
        # The permanent hole: a row that settles BEFORE the venue finalises (before
        # #2313 on an NWS observation, carrying only a `result=""` capture; since #2326
        # on a `determined` verdict past the 24h cap) leaves the open set forever.
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        self._patch_backfill(monkeypatch, ["KXHIGHCHI-26SEP10-T80"])
        trader = _weather_trader([_row(WX1)], events)
        trader._settle_signal_forecasts()
        assert batches == [tuple(sorted(("KXHIGHCHI-26SEP10-T80", WX1)))]

    def test_the_backfill_window_and_limit_are_passed_through(self, monkeypatch):
        import sibyl.execution.live_trader as lt

        events: list = []
        calls: list = []
        _patch_capture(monkeypatch, events, captured_batches=[])
        self._patch_backfill(monkeypatch, [], calls=calls)
        trader = _weather_trader([_row(WX1)], events)
        trader._settle_signal_forecasts()
        domain, since, limit = calls[0]
        assert domain == "weather"
        assert limit == lt._DETERMINATION_BACKFILL_LIMIT
        age_days = (__import__("datetime").datetime.now(__import__("datetime").UTC) - since).days
        assert age_days == lt._DETERMINATION_BACKFILL_DAYS

    def test_a_raising_backfill_lookup_never_breaks_the_sweep(self, monkeypatch):
        import sibyl.reality.determination_store as store_mod

        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)

        def _boom(domain, *, since, limit, db=None):
            raise RuntimeError("table missing")

        monkeypatch.setattr(store_mod, "uncaptured_settled_tickers", _boom)
        trader = _weather_trader([_row(WX1)], events)
        trader._settle_signal_forecasts()
        assert batches == [(WX1,)]  # open rows still captured
        assert any(e[0] == "settle" for e in events)

    def test_a_terminal_backfill_ticker_waits_the_re_ask_interval(self, monkeypatch):
        """The B8 rule (#2396): a finalized ticker is not re-asked on the next sweep; it
        is, once ``_FINALIZED_REASK_S`` has passed inside its durable window."""
        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod

        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        self._patch_backfill(monkeypatch, ["OLD-1"])
        clock = TestAFinalizedMarketIsAskedAgain._Clock()
        monkeypatch.setattr(lt, "time", clock)
        wall = TestAFinalizedMarketIsAskedAgain.WALL
        monkeypatch.setattr(lt, "_determination_wall_now", lambda: wall)
        monkeypatch.setattr(
            store_mod, "first_finalized_at", lambda tickers, **kw: dict.fromkeys(tickers, wall)
        )
        trader = _weather_trader([_row(WX1)], events)
        trader._settle_signal_forecasts()
        trader._settle_signal_forecasts()
        assert batches == [tuple(sorted(("OLD-1", WX1)))]
        clock.now += lt._FINALIZED_REASK_S
        trader._settle_signal_forecasts()
        assert batches[-1] == tuple(sorted(("OLD-1", WX1)))


class TestWallClockBudget:
    """A synchronous fetch on the settle path must be bounded in TIME, not only
    in exceptions: 25 tickers x 4 attempts x a 10s venue timeout is ~16 minutes
    of stalled weather settlement."""

    def test_the_pass_stops_consuming_once_the_budget_is_spent(self, monkeypatch):
        import sibyl.execution.live_trader as lt

        monkeypatch.setattr(lt, "_DETERMINATION_MAX_SECONDS_PER_SWEEP", 0.0)
        consumed: list = []

        def _gen():
            for i in range(10):
                consumed.append(i)
                yield i

        out = list(lt.LiveTrader._budgeted(_gen()))
        # Budget 0 → stops after the first item; the rest is deferred, not lost.
        assert out == [0]
        assert consumed == [0]

    def test_a_generous_budget_consumes_everything(self, monkeypatch):
        import sibyl.execution.live_trader as lt

        monkeypatch.setattr(lt, "_DETERMINATION_MAX_SECONDS_PER_SWEEP", 3600.0)
        assert list(lt.LiveTrader._budgeted(iter(range(5)))) == [0, 1, 2, 3, 4]

    def test_the_budget_is_applied_to_the_real_capture_pass(self, monkeypatch):
        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod
        import sibyl.reality.kalshi_determination as fetch_mod

        monkeypatch.setattr(lt, "_DETERMINATION_MAX_SECONDS_PER_SWEEP", 0.0)
        pulled: list = []

        def _fetch(tickers, **_kw):
            for ticker in sorted(tickers):
                pulled.append(ticker)
                yield fetch_mod.VenueDetermination(
                    requested_ticker=ticker,
                    venue_ticker=ticker,
                    venue_result="no",
                    venue_status="finalized",
                    fetched_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
                    source_url="u",
                )

        class _Store:
            def __init__(self, db=None):
                pass

            def record_many(self, determinations, *, domain):
                s = store_mod.CaptureSummary(domain=domain)
                for det in determinations:
                    s.n_attempted += 1
                    s.n_recorded += 1
                    s.terminal_tickers.add(det.requested_ticker)
                return s

        monkeypatch.setattr(fetch_mod, "fetch_determinations", _fetch)
        monkeypatch.setattr(store_mod, "DeterminationStore", _Store)
        rows = [_row(f"KXHIGHCHI-26SEP16-T{n}") for n in (70, 71, 72, 73)]
        trader = _weather_trader(rows, [])
        trader._settle_signal_forecasts()
        assert len(pulled) == 1, "the budget did not stop the pass"


class TestTheKillSwitchIsNotSilent:
    def test_disabling_the_capture_logs_once(self, monkeypatch, caplog):
        import logging

        events: list = []
        _patch_capture(monkeypatch, events, captured_batches=[])
        monkeypatch.setenv("SIBYL_VENUE_DETERMINATION_CAPTURE", "0")
        trader = _weather_trader([_row(WX1)], events)
        with caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"):
            trader._settle_signal_forecasts()
            trader._settle_signal_forecasts()
        disabled = [r for r in caplog.records if "capture DISABLED" in r.getMessage()]
        assert len(disabled) == 1, "a silent producer is indistinguishable from a working one"


class TestOpenContractsOutrankTheBackfill:
    """The healer does not get to starve what it heals.

    Dated weather tickers sort older-first, so a single merged candidate pool
    hands every one of the 25 slots to the backfill — and a deep backlog of
    contracts the venue can no longer answer would then starve the live markets
    this instrument is actually watching.
    """

    def test_open_contracts_take_the_budget_first(self, monkeypatch):
        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod

        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 2)
        # Backfill ids sort BEFORE the open ones on every key that matters:
        # alphabetically and by embedded date.
        monkeypatch.setattr(
            store_mod,
            "uncaptured_settled_tickers",
            lambda domain, *, since, limit, db=None: [
                "KXHIGHCHI-26AUG01-T60",
                "KXHIGHCHI-26AUG02-T61",
                "KXHIGHCHI-26AUG03-T62",
            ],
        )
        rows = [_row("KXHIGHCHI-26SEP20-T80"), _row("KXHIGHCHI-26SEP21-T81")]
        trader = _weather_trader(rows, events)
        trader._settle_signal_forecasts()
        assert batches == [("KXHIGHCHI-26SEP20-T80", "KXHIGHCHI-26SEP21-T81")], (
            "the backfill took the budget from the live markets"
        )

    def test_the_backfill_still_drains_once_open_contracts_are_terminal(self, monkeypatch):
        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod

        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 2)
        monkeypatch.setattr(
            store_mod,
            "uncaptured_settled_tickers",
            lambda domain, *, since, limit, db=None: ["KXHIGHCHI-26AUG01-T60"],
        )
        rows = [_row("KXHIGHCHI-26SEP20-T80"), _row("KXHIGHCHI-26SEP21-T81")]
        trader = _weather_trader(rows, events)
        trader._settle_signal_forecasts()  # open contracts, now terminal
        trader._settle_signal_forecasts()  # backfill gets its turn
        assert batches[1] == ("KXHIGHCHI-26AUG01-T60",)


# ---------------------------------------------------------------------------
# #2345: a HELD position is asked about too.
#
# Since #2313 a weather position settles only on a captured venue verdict, and the
# sweep dropped held contracts (`if cid in held: continue`) BEFORE the capture ran.
# Nobody asked for the verdict a held position waits on, so it waited PENDING
# forever. On gmk (2026-09-25) that was 28 contracts, every one of them held at its
# close by the one weather book whose sweep runs.
# ---------------------------------------------------------------------------

# A real stranded contract (gmk, 2026-09-25): held when its market closed, never asked.
HELD = "KXHIGHDEN-26SEP23-B80.5"
# Its neighbouring bracket in the same event, not held: the control.
UNHELD = "KXHIGHDEN-26SEP23-B78.5"


class TestHeldPositionsAreAsked:
    """The capture asks ``attempted ∪ (held ∩ this domain's open contracts)``. The
    SETTLE path is unchanged: a held contract never reaches the forecast settler."""

    def test_a_held_contract_is_asked_about(self, monkeypatch):
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        trader = _weather_trader([_row(HELD), _row(UNHELD)], events)
        trader._pnl_tracker.open_position_ids = {HELD}
        trader._settle_signal_forecasts()
        assert batches == [tuple(sorted((HELD, UNHELD)))]

    def test_a_domain_whose_every_open_contract_is_held_is_still_asked(self, monkeypatch):
        # The early return: with no unheld contract left, the sweep used to return
        # before the capture ran.
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        trader = _weather_trader([_row(HELD)], events)
        trader._pnl_tracker.open_position_ids = {HELD}
        trader._settle_signal_forecasts()
        assert batches == [(HELD,)]
        assert not any(e[0] == "settler" for e in events), "nothing to forecast-settle"

    def test_held_contracts_are_asked_when_every_unheld_one_is_dead_lettered(self, monkeypatch):
        # The second early return. The dead-lettered contract stays excluded, as before.
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        trader = _weather_trader([_row(HELD), _row(UNHELD)], events)
        trader._pnl_tracker.open_position_ids = {HELD}
        trader._forecast_dead_letter["weather"] = {UNHELD}
        trader._settle_signal_forecasts()
        assert batches == [(HELD,)]
        assert not any(e[0] == "settler" for e in events)

    def test_with_nothing_held_and_every_contract_dead_lettered_nothing_is_asked(self, monkeypatch):
        # CONTROL: that sweep returned before the capture, so the backfill did not run
        # either. It still does not.
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        TestBackfill._patch_backfill(monkeypatch, ["KXHIGHCHI-26SEP10-T80"])
        trader = _weather_trader([_row(UNHELD)], events)
        trader._forecast_dead_letter["weather"] = {UNHELD}
        trader._settle_signal_forecasts()
        assert batches == []

    def test_a_held_contract_is_asked_even_when_it_is_dead_lettered(self, monkeypatch):
        # A contract dead-lettered while unheld and bought later is BOTH held and in the
        # dead-letter set. The dead-letter excludes it from the forecast settler only; its
        # position still waits on a verdict, so it is still asked. Filtering held ids by
        # the dead-letter would strand it exactly as #2345 did (r1, M3).
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        trader = _weather_trader([_row(HELD)], events)
        trader._pnl_tracker.open_position_ids = {HELD}
        trader._forecast_dead_letter["weather"] = {HELD}
        trader._settle_signal_forecasts()
        assert batches == [(HELD,)]

    def test_a_held_dead_lettered_contract_and_an_unheld_one_are_both_asked(self, monkeypatch):
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        trader = _weather_trader([_row(HELD), _row(UNHELD)], events)
        trader._pnl_tracker.open_position_ids = {HELD}
        trader._forecast_dead_letter["weather"] = {HELD}
        trader._settle_signal_forecasts()
        assert batches == [tuple(sorted((HELD, UNHELD)))]
        assert [e for e in events if e[0] == "settler"] == [("settler", (UNHELD,))]

    def test_a_contract_both_held_open_and_backfill_eligible_is_asked_once(self, monkeypatch):
        # Reachable: a held contract whose position row settled while its other rows are
        # still open is in the OPEN tier and in the settled-rows backfill. One fetch slot
        # and one stored row, never two (r1, M4).
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        TestBackfill._patch_backfill(monkeypatch, [HELD])
        trader = _weather_trader([_row(HELD)], events)
        trader._pnl_tracker.open_position_ids = {HELD}
        trader._settle_signal_forecasts()
        assert batches == [(HELD,)]

    def test_a_held_contract_is_never_handed_to_the_forecast_settler(self, monkeypatch):
        # A held position settles through `_settle_expired`, with its real P&L.
        events: list = []
        _patch_capture(monkeypatch, events, captured_batches=[])
        trader = _weather_trader([_row(HELD), _row(UNHELD)], events)
        trader._pnl_tracker.open_position_ids = {HELD}
        trader._settle_signal_forecasts()
        assert [e for e in events if e[0] == "settler"] == [("settler", (UNHELD,))]
        assert [e for e in events if e[0] == "settle"] == [("settle", UNHELD, True)]

    def test_an_unheld_contract_is_handled_exactly_as_before(self, monkeypatch):
        """CONTROL: holding one contract changes nothing for the others. Apart from the
        capture, the sweep makes the same settler call and the same ledger writes as a
        sweep in which the held contract does not appear at all."""

        def _run(rows, held):
            events: list = []
            _patch_capture(monkeypatch, events, captured_batches=[])
            trader = _weather_trader(rows, events)
            trader._pnl_tracker.open_position_ids = held
            trader._settle_signal_forecasts()
            return [e for e in events if e[0] != "capture"]

        with_held = _run([_row(HELD), _row(UNHELD)], {HELD})
        assert with_held == _run([_row(UNHELD)], set())
        assert with_held  # the comparison is not between two empty sweeps

    def test_a_held_contract_with_no_open_row_in_this_domain_is_not_asked(self, monkeypatch):
        # `held ∩ this domain's open contracts`, not every held id: a book can hold a
        # position whose rows are not in this domain's open set.
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        trader = _weather_trader([_row(UNHELD)], events)
        trader._pnl_tracker.open_position_ids = {HELD, "KXNHLGAME-26JUN30SEADAL-SEA"}
        trader._settle_signal_forecasts()
        assert batches == [(UNHELD,)]

    def test_a_held_contract_in_a_non_capture_domain_is_not_asked(self, monkeypatch):
        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        held_nhl = "KXNHLGAME-26JUN30SEADAL-SEA"
        trader = _weather_trader([_row(held_nhl), _row("KXNHLGAME-26JUN30BOSNYR-BOS")], events)
        trader._process_ledger_domain = lambda: "nhl"  # type: ignore[method-assign]
        trader._forecast_settle_domains = lambda: {"nhl"}  # type: ignore[method-assign]
        trader._pnl_tracker.open_position_ids = {held_nhl}
        trader._settle_signal_forecasts()
        assert batches == []

    def test_a_full_window_of_held_contracts_is_not_a_stuck_backlog(self, monkeypatch):
        # "FULL window fetched but 0 settled" means unresolvable rows pin the backlog.
        # A window of held contracts had nothing to settle here and was not counted
        # before; it still is not (that half is a control, and holds on main too). The
        # window IS now asked about, which main never did.
        import sibyl.execution.live_trader as lt

        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        monkeypatch.setattr(lt, "_OPEN_FORECAST_DEFAULT_LIMIT", 2)
        trader = _weather_trader([_row(HELD), _row(UNHELD)], events)
        trader._pnl_tracker.open_position_ids = {HELD, UNHELD}
        trader._settle_signal_forecasts()
        assert batches == [tuple(sorted((HELD, UNHELD)))]
        assert trader._forecast_full_window_zero.get("weather") is None

    def test_a_full_window_pinned_by_dead_letters_is_still_counted(self, monkeypatch):
        # CONTROL, the other direction: when every unheld row is dead-lettered, the
        # counter fires, as before, whether or not a held contract is asked about.
        import sibyl.execution.live_trader as lt

        events: list = []
        _patch_capture(monkeypatch, events, captured_batches=[])
        monkeypatch.setattr(lt, "_OPEN_FORECAST_DEFAULT_LIMIT", 2)
        trader = _weather_trader([_row(HELD), _row(UNHELD)], events)
        trader._pnl_tracker.open_position_ids = {HELD}
        trader._forecast_dead_letter["weather"] = {UNHELD}
        trader._settle_signal_forecasts()
        assert trader._forecast_full_window_zero.get("weather") == 1

    def test_the_per_sweep_cap_delays_a_held_contract_but_cannot_starve_it(self, monkeypatch):
        """The cap and the least-recently-asked order still bound the fetches, and a
        held contract queues like any other. Worst case here: the cap at 2, re-asking
        allowed every sweep, nothing ever terminal, and the held id sorting LAST. It is
        asked on sweep ceil(6/2) = 3, then every third sweep: a queue, not a wall."""
        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod

        class _NeverTerminal:
            def __init__(self, db=None):
                pass

            def record_many(self, determinations, *, domain):
                summary = store_mod.CaptureSummary(domain=domain)
                for _ in determinations:
                    summary.n_attempted += 1
                    summary.n_recorded += 1
                return summary

        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        monkeypatch.setattr(store_mod, "DeterminationStore", _NeverTerminal)
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 2)
        monkeypatch.setattr(lt, "_DETERMINATION_RECAPTURE_S", 0.0)
        held_last = "KXHIGHNY-26SEP24-T66"  # sorts after every KXHIGHDEN id below
        rows = [_row(f"KXHIGHDEN-26SEP24-B{n}.5") for n in (70, 72, 74, 76, 78)]
        trader = _weather_trader([*rows, _row(held_last)], events)
        trader._pnl_tracker.open_position_ids = {held_last}
        for _ in range(6):
            trader._settle_signal_forecasts()
        assert [i for i, batch in enumerate(batches) if held_last in batch] == [2, 5]


class _VenueDeterminationTable:
    """The one table both halves share, in memory.

    The capture's REAL ``DeterminationStore`` inserts into it, and the REAL weather
    settler reads it through the REAL ``venue_verdicts``. Only the SQL engine is stood
    in for. Each statement is matched by IDENTITY to the constant it must be, so a new
    query reaching this fake fails loudly instead of reading as "the venue has not
    ruled". The verdict read mirrors ``_VERDICTS_FOR_TICKERS`` over ``_USABLE_SQL``:
    usable means no fetch error, a confirmed attachment and a non-empty result, split
    by FINALIZED / DETERMINED status.
    """

    def __init__(self) -> None:
        self.rows: list[dict] = []

    def execute(self, query, params=None):
        import sibyl.reality.determination_store as store_mod

        assert query is store_mod._INSERT, query
        (_id, venue_ticker, result, status, _scalar, fetched_at, _http, fetch_error) = params[:8]
        requested, domain, attachment = params[10:13]
        self.rows.append(
            {
                "requested_ticker": requested,
                "venue_ticker": venue_ticker,
                "venue_result": result,
                "venue_status": status,
                "fetched_at": fetched_at,
                "fetch_error": fetch_error,
                "domain": domain,
                "attachment": attachment,
            }
        )

    def fetch_all_dicts(self, query, params=None):
        import sibyl.reality.determination_store as store_mod

        if query is store_mod._UNCAPTURED_SETTLED:
            return []  # no SETTLED ledger row exists here: the held position's case
        assert query is store_mod._VERDICTS_FOR_TICKERS, query
        domain, tickers = params
        out = []
        for ticker in sorted(set(tickers)):
            usable = [
                r
                for r in self.rows
                if r["requested_ticker"] == ticker
                and r["domain"] == domain
                and r["fetch_error"] is None
                and r["attachment"] == "confirmed"
                and r["venue_result"]
            ]
            if not usable:
                continue

            def _at(status, rows=usable):
                return [r for r in rows if (r["venue_status"] or "").lower() == status]

            final = sorted({r["venue_result"].lower() for r in _at("finalized")})
            determined = _at("determined")
            out.append(
                {
                    "ticker": ticker,
                    "final_verdicts": final or None,
                    "determined_verdicts": sorted({r["venue_result"].lower() for r in determined})
                    or None,
                    "first_unfinalized_at": min(
                        (r["fetched_at"] for r in determined), default=None
                    ),
                }
            )
        return out


def _patch_venue(monkeypatch, venue, table):
    """The venue answers from ``venue`` (ticker -> (status, result)), which the test
    moves; the REAL ``DeterminationStore`` writes every answer into ``table``."""
    import datetime as _dt

    import sibyl.reality.determination_store as store_mod
    import sibyl.reality.kalshi_determination as fetch_mod

    real_store = store_mod.DeterminationStore

    def _fetch(tickers, **_kw):
        for ticker in sorted(tickers):
            status, result = venue[ticker]
            yield fetch_mod.VenueDetermination(
                requested_ticker=ticker,
                venue_ticker=ticker,
                venue_result=result,
                venue_status=status,
                fetched_at=_dt.datetime.now(_dt.UTC),
                source_url="u",
            )

    class _StoreOnTable(real_store):  # type: ignore[misc, valid-type]
        def __init__(self, db=None):
            super().__init__(table)

    monkeypatch.setattr(fetch_mod, "fetch_determinations", _fetch)
    monkeypatch.setattr(store_mod, "DeterminationStore", _StoreOnTable)


class TestAHeldPositionSettlesOnceTheVenueFinalizes:
    """#2345 end to end: the REAL sweep asks, the REAL store writes the shared table,
    the REAL weather settler reads it for ``_settle_expired``, and a REAL PnLTracker
    closes the position. Only the network (the venue, NWS) and the SQL engine are
    stood in for."""

    @pytest.mark.parametrize(
        "hour",
        [
            # 14:00Z on 09-24: past Denver's local close of 09-23 (06:00Z), inside the
            # settler's 24h wait for a verdict.
            (9, 24, 14, 0),
            # 13:46Z on 09-26, 61h46m after the day: past the 24h wait, inside
            # VENUE_SETTLEMENT_BOUND. The held path is the same on both sides of 24h (#2395).
            (9, 26, 13, 46),
        ],
        ids=["inside-24h", "past-24h"],
    )
    def test_the_position_settles_after_the_venue_finalizes(self, monkeypatch, tmp_path, hour):
        import datetime as _dt

        import sibyl.cli.factory as factory_mod
        import sibyl.execution.live_trader as lt
        from sibyl.domains.weather.data.nws_fetcher import NWSFetcher, ObservationData
        from sibyl.markets.base import Side

        monkeypatch.chdir(tmp_path)  # `_settle_expired` appends to relative log paths
        table = _VenueDeterminationTable()
        # DEN's 09-23 market has closed and the venue has not ruled on HELD yet; its
        # neighbour is already finalized.
        venue = {HELD: ("closed", ""), UNHELD: ("finalized", "no")}
        _patch_venue(monkeypatch, venue, table)
        monkeypatch.setattr(lt, "_DETERMINATION_RECAPTURE_S", 0.0)

        async def _observation(self, city, target_date):  # noqa: ARG001
            return ObservationData(
                city=city,
                target_date=target_date,
                observed_high_f=79.0,
                observed_low_f=55.0,
                precipitation_in=None,
                snowfall_in=None,
            )

        async def _close(self):  # noqa: ARG001
            return None

        monkeypatch.setattr(NWSFetcher, "fetch_observation", _observation, raising=True)
        monkeypatch.setattr(NWSFetcher, "close", _close, raising=True)

        events: list = []
        month, day, hh, mm = hour
        settler = factory_mod._make_weather_settler(
            table, now_fn=lambda: _dt.datetime(2026, month, day, hh, mm, tzinfo=_dt.UTC)
        )
        trader = _weather_trader([_row(HELD), _row(UNHELD)], events, settler=settler)
        tracker = PnLTracker(initial_equity_cents=100_000_000)
        tracker.record_fill(HELD, Side.YES, 9, 36)  # gmk's position: BUY YES 36 @9c
        trader._pnl_tracker = tracker

        trader._settle_signal_forecasts()
        trader._settle_expired()
        assert tracker.open_position_ids == {HELD}
        assert trader._position_settle_pending == {HELD}
        # The unheld neighbour settled on the forecast path, exactly as before.
        assert ("settle", UNHELD, False) in events

        venue[HELD] = ("finalized", "no")
        trader._settle_signal_forecasts()
        trader._settle_expired()

        assert tracker.open_position_ids == set(), "the held position never settled"
        assert HELD in trader._settled_contract_ids
        assert tracker.realized_pnl_cents == -9 * 36
        # Its money moved on the position path; it was never forecast-settled.
        assert not any(e[0] == "settle" and e[1] == HELD for e in events)


class TestARecordOnlyRowIsAskedUpToTheBound:
    """#2395 on the LIVE sweep: the REAL `_sweep_forecast_domain`, capture, store and
    weather settler over the shared table; only the venue, NWS and the SQL engine are
    stood in for. `UNHELD` is a record-only row (no position); its day, 2026-09-23, ends
    at 2026-09-24T00:00Z."""

    DAY_END = __import__("datetime").datetime(2026, 9, 24, tzinfo=__import__("datetime").UTC)

    @staticmethod
    def _sweeper(monkeypatch, tmp_path, clock):
        import sibyl.cli.factory as factory_mod
        import sibyl.execution.live_trader as lt
        from sibyl.domains.weather.data.nws_fetcher import NWSFetcher

        monkeypatch.chdir(tmp_path)
        table = _VenueDeterminationTable()
        venue = {UNHELD: ("closed", "")}  # the venue has not ruled
        _patch_venue(monkeypatch, venue, table)
        monkeypatch.setattr(lt, "_DETERMINATION_RECAPTURE_S", 0.0)  # ask on every sweep

        async def _no_observation(self, city, target_date):  # noqa: ARG001
            return None

        async def _close(self):  # noqa: ARG001
            return None

        monkeypatch.setattr(NWSFetcher, "fetch_observation", _no_observation, raising=True)
        monkeypatch.setattr(NWSFetcher, "close", _close, raising=True)
        events: list = []
        settler = factory_mod._make_weather_settler(table, now_fn=lambda: clock[0])
        trader = _weather_trader([_row(UNHELD)], events, settler=settler)
        return trader, venue, table, events

    @staticmethod
    def _asks(table) -> int:
        return sum(1 for r in table.rows if r["requested_ticker"] == UNHELD)

    def test_a_loop_failure_does_not_dead_letter_a_row_inside_the_bound(
        self, monkeypatch, tmp_path
    ):
        """Round 1, F1: the settler's `asyncio.run` failing three sweeps running used to
        return its contracts unresolved, so they dead-lettered inside the bound and left
        the capture. Now they are held PENDING (nothing was learned), asked again on the
        next sweep, and settle on the venue's late verdict."""
        import asyncio
        from datetime import timedelta

        clock = [self.DAY_END + timedelta(hours=30)]
        trader, venue, table, events = self._sweeper(monkeypatch, tmp_path, clock)
        real_run = asyncio.run
        failures = [3]

        def _run(coro, *args, **kwargs):
            if failures[0] and getattr(coro, "__qualname__", "").endswith("._fetch_all"):
                failures[0] -= 1
                coro.close()
                raise RuntimeError("asyncio.run() cannot be called from a running event loop")
            return real_run(coro, *args, **kwargs)

        monkeypatch.setattr(asyncio, "run", _run)
        for _ in range(3):
            trader._settle_signal_forecasts()
            clock[0] += timedelta(minutes=5)
        assert failures == [0], "the loop never failed: the path was not exercised"
        assert UNHELD not in trader._forecast_dead_letter.get("weather", set())

        before = self._asks(table)
        trader._settle_signal_forecasts()  # the loop works again; still no verdict
        assert self._asks(table) == before + 1, "not offered to the capture after the failures"

        venue[UNHELD] = ("finalized", "no")
        clock[0] += timedelta(hours=40)  # ~70h past the day: a late verdict
        trader._settle_signal_forecasts()
        assert ("settle", UNHELD, False) in events

    @pytest.mark.parametrize(
        ("past_by_us", "dead"), [(0, False), (1, True)], ids=["at-the-bound", "1us-past"]
    )
    def test_past_the_bound_the_row_dead_letters_and_leaves_the_capture(
        self, monkeypatch, tmp_path, past_by_us, dead
    ):
        """Round 1, F6: past VENUE_SETTLEMENT_BOUND the existing dead-letter applies (three
        unresolved sweeps) and the row is no longer offered to the capture. AT the bound
        it is still pending and still asked."""
        from datetime import timedelta

        from sibyl.reality.determination_store import VENUE_SETTLEMENT_BOUND

        clock = [self.DAY_END + VENUE_SETTLEMENT_BOUND + timedelta(microseconds=past_by_us)]
        trader, _venue, table, _events = self._sweeper(monkeypatch, tmp_path, clock)
        for _ in range(3):
            trader._settle_signal_forecasts()
        assert (UNHELD in trader._forecast_dead_letter.get("weather", set())) is dead
        before = self._asks(table)
        trader._settle_signal_forecasts()
        assert self._asks(table) == before + (0 if dead else 1)


class TestAFinalizedMarketIsAskedAgain:
    """#2396 (R4 B8): the venue's Rule 5.17(g)(3) provides for a post-settlement
    "expiration value adjustment" with no time limit. A FINALIZED ticker leaves the hourly
    cadence but is asked again once per ``_FINALIZED_REASK_S``, while within
    ``_DETERMINATION_BACKFILL_DAYS`` of its FIRST usable finalized capture IN THE STORE
    (one durable anchor, read through ``first_finalized_at``; a restart never resets it)."""

    WALL = __import__("datetime").datetime(2026, 10, 1, 12, tzinfo=__import__("datetime").UTC)

    class _Clock:
        """``time`` with a settable ``monotonic()`` (everything else is the real one)."""

        def __init__(self) -> None:
            self.now = 1_000_000.0

        def monotonic(self) -> float:
            return self.now

        def __getattr__(self, name):
            import time

            return getattr(time, name)

    def _world(self, monkeypatch, *, anchor_age=None, anchors=None):
        """A trader whose store says ``WX1`` was first finalized ``anchor_age`` before the
        wall clock (``anchors`` overrides the whole answer; None: the read fails)."""
        from datetime import timedelta

        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod

        events: list = []
        batches: list = []
        _patch_capture(monkeypatch, events, captured_batches=batches)
        TestBackfill._patch_backfill(monkeypatch, [])
        clock = self._Clock()
        monkeypatch.setattr(lt, "time", clock)
        monkeypatch.setattr(lt, "_determination_wall_now", lambda: self.WALL)
        if anchors is None and anchor_age is not None:
            anchors = {WX1: self.WALL - anchor_age}
        if anchor_age is None and anchors is None:
            anchors = {WX1: self.WALL - timedelta(days=1)}
        reads: list = []

        def _first(tickers, *, db=None):
            reads.append(sorted(tickers))
            return None if anchors == "fail" else dict(anchors)

        monkeypatch.setattr(store_mod, "first_finalized_at", _first)
        trader = _weather_trader([_row(WX1)], events)
        return trader, batches, clock, reads

    def _finalized(self, monkeypatch, **kw):
        trader, batches, clock, reads = self._world(monkeypatch, **kw)
        trader._capture_venue_determinations("weather", {WX1})
        assert batches == [(WX1,)] and WX1 in trader._determination_terminal
        return trader, batches, clock, reads

    @pytest.mark.parametrize(("elapsed", "asked"), [(7 * 86400.0 - 0.001, False),
                                                   (7 * 86400.0, True)],
                             ids=["a-millisecond-early", "on-the-interval"])  # fmt: skip
    def test_the_re_ask_interval_from_both_sides(self, monkeypatch, elapsed, asked):
        trader, batches, clock, _ = self._finalized(monkeypatch)
        clock.now += elapsed
        trader._capture_venue_determinations("weather", {WX1})
        assert (len(batches) == 2) is asked

    @pytest.mark.parametrize(("age", "asked"), [(0.0, True), (0.001, False)],
                             ids=["on-the-window", "a-millisecond-past"])  # fmt: skip
    def test_the_window_from_both_sides_on_the_store_s_anchor(self, monkeypatch, age, asked):
        from datetime import timedelta

        trader, batches, clock, reads = self._finalized(
            monkeypatch, anchor_age=timedelta(days=45, seconds=age)
        )
        clock.now += 8 * 86400.0
        trader._capture_venue_determinations("weather", {WX1})
        assert (len(batches) == 2) is asked
        assert reads[-1] == [WX1]  # the anchor is READ from the store, not remembered

    def test_the_durable_anchor_survives_a_restart(self, monkeypatch):
        """A fresh process re-asks once (nothing in memory), then measures the window from
        the STORE's first finalized capture, never from its own first sight."""
        from datetime import timedelta

        trader, batches, clock, _ = self._world(monkeypatch, anchor_age=timedelta(days=46))
        trader._capture_venue_determinations("weather", {WX1})  # the restart's first pass
        clock.now += 8 * 86400.0
        trader._capture_venue_determinations("weather", {WX1})
        assert batches == [(WX1,)]  # 46 days past the store's anchor: out of the window

    def test_an_unreadable_anchor_is_not_due(self, monkeypatch):
        trader, batches, clock, _ = self._finalized(monkeypatch, anchors="fail")
        clock.now += 8 * 86400.0
        trader._capture_venue_determinations("weather", {WX1})
        assert batches == [(WX1,)]

    def test_an_uncaptured_contract_outranks_an_older_re_ask_under_a_tight_budget(
        self, monkeypatch
    ):
        """Panel round 1 (OpenAI repro): the arms are never merged into one sort. U (no
        verdict, attempted 2 h ago) beats R (a re-ask, attempted 8 days ago) for one slot."""
        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod

        trader, batches, clock, _ = self._world(monkeypatch)
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 1)
        monkeypatch.setattr(store_mod, "uncaptured_settled_tickers", lambda d, **kw: ["Z-U"])
        monkeypatch.setattr(store_mod, "finalized_due_for_reask", lambda d, **kw: ["A-R"])
        trader._determination_last_attempt.update(
            {"Z-U": clock.now - 2 * 3600.0, "A-R": clock.now - 8 * 86400.0}
        )
        trader._capture_venue_determinations("weather", set())
        assert batches == [("Z-U",)]

    def test_within_an_arm_the_persisted_order_breaks_ties_never_the_ticker(self, monkeypatch):
        """Two never-attempted re-asks: the SQL arm's least-recently-asked order decides,
        not the ticker's spelling (an id order starves the same prefix after every restart)."""
        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod

        trader, batches, _, _ = self._world(monkeypatch)
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 1)
        monkeypatch.setattr(
            store_mod, "finalized_due_for_reask", lambda d, **kw: ["Z-ASKED-LONGEST-AGO", "A-R"]
        )
        trader._capture_venue_determinations("weather", set())
        assert batches == [("Z-ASKED-LONGEST-AGO",)]

    def test_what_the_budget_cut_off_is_still_eligible_next_sweep(self, monkeypatch):
        """#2447: the attempt is stamped as each fetch is consumed. Once the wall-clock
        budget stops the pass after the first ticker, the second was never asked, so it is
        never stamped and goes first next sweep (stamped up front, a finalized one would
        wait 7 days and could age out of its window)."""
        import sibyl.execution.live_trader as lt

        trader, batches, _, _ = self._world(monkeypatch)
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_SECONDS_PER_SWEEP", 0.0)
        trader._capture_venue_determinations("weather", {"KX-A", "KX-B"})
        assert batches == [("KX-A", "KX-B")]
        assert "KX-A" in trader._determination_last_attempt
        assert "KX-B" not in trader._determination_last_attempt
        trader._capture_venue_determinations("weather", {"KX-A", "KX-B"})
        assert batches[-1] == ("KX-B",)

    def test_the_backfill_keeps_its_arms_apart_and_the_re_ask_takes_only_the_room_left(
        self, monkeypatch
    ):
        """Round 2 H2 (and tau, for #2396): the REVIEW and RE-ASK arms are each fetched
        with their own full limit, never sized from the raw uncaptured count."""
        from datetime import timedelta

        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod

        calls: list = []
        monkeypatch.setattr(lt, "_determination_wall_now", lambda: self.WALL)
        monkeypatch.setattr(
            store_mod, "uncaptured_settled_tickers", lambda domain, **kw: ["A", "B"]
        )

        def _reask(domain, *, finalized_since, review_since, asked_before, limit, db=None):
            calls.append(("reask", domain, finalized_since, review_since, asked_before, limit))
            return ["B", "C", "R"]

        def _review(domain, *, review_since, asked_before, limit, db=None):
            calls.append(("review", domain, review_since, asked_before, limit))
            return ["A", "R"]

        monkeypatch.setattr(store_mod, "finalized_due_for_reask", _reask)
        monkeypatch.setattr(store_mod, "review_due_for_reask", _review)
        trader = _weather_trader([], [])
        assert trader._determination_backfill_candidates("weather") == (
            ["A", "B"],
            ["R"],
            ["C"],
        )
        (review, reask) = calls
        # the review arm: VENUE_SETTLEMENT_BOUND back, 24 h cadence, its OWN full limit
        assert review == ("review", "weather", self.WALL - store_mod.VENUE_SETTLEMENT_BOUND,
                          self.WALL - timedelta(hours=24), 200)  # fmt: skip
        # the finalized re-ask: 45 days, the review arm's bound (a review inside it is the
        # review arm's, the ownership rule), 7-day cadence, its OWN full limit
        assert reask == ("reask", "weather", self.WALL - timedelta(days=45),
                         self.WALL - store_mod.VENUE_SETTLEMENT_BOUND,
                         self.WALL - timedelta(days=7), 200)  # fmt: skip

    def test_an_outstanding_review_is_asked_past_its_finalized_re_ask_window(self, monkeypatch):
        """#2394 panel G4: a review captured late in a finalized market's 45-day re-ask
        window still gets its follow-up. The review arm's SQL decided it is due, so the
        in-process finalized rule (window, 7-day cadence) never holds it back: here the
        ticker is TERMINAL in this process and its store anchor is 50 days old."""
        from datetime import timedelta

        import sibyl.reality.determination_store as store_mod

        trader, batches, clock, _ = self._world(monkeypatch, anchor_age=timedelta(days=50))
        trader._determination_terminal.add("KX-REVIEWED")
        trader._determination_last_attempt["KX-REVIEWED"] = clock.now - 2 * 86400.0
        monkeypatch.setattr(store_mod, "review_due_for_reask", lambda d, **kw: ["KX-REVIEWED"])
        trader._capture_venue_determinations("weather", set())
        assert batches == [("KX-REVIEWED",)]

    def test_a_fresh_process_takes_the_review_arm_after_the_uncaptured_and_before_re_asks(
        self, monkeypatch
    ):
        """A restart remembers nothing: the review arm is durable (SQL), and it takes the
        budget after the uncaptured contracts and before the finalized re-asks."""
        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod

        trader, batches, _, _ = self._world(monkeypatch)
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", 2)
        monkeypatch.setattr(store_mod, "uncaptured_settled_tickers", lambda d, **kw: ["Z-U"])
        monkeypatch.setattr(store_mod, "review_due_for_reask", lambda d, **kw: ["Y-REVIEW"])
        monkeypatch.setattr(store_mod, "finalized_due_for_reask", lambda d, **kw: ["A-R"])
        trader._capture_venue_determinations("weather", set())
        assert batches == [("Y-REVIEW", "Z-U")]  # the fake sorts the batch it is handed
        assert set(trader._determination_last_attempt) == {"Y-REVIEW", "Z-U"}


class TestAnOutstandingReviewKeepsItsOwnTiming:
    """#2394 round 2 H2/H3. A review's rule (Rule 7.1(b): once per 24 h after the last
    capture, for VENUE_SETTLEMENT_BOUND from the episode's first review) holds whichever
    arm holds the ticker, and the budget is cut after eligibility."""

    from datetime import timedelta as _td

    # The finalized-market world, borrowed (not inherited: its tests are not re-run).
    WALL = TestAFinalizedMarketIsAskedAgain.WALL
    _Clock = TestAFinalizedMarketIsAskedAgain._Clock
    _world = TestAFinalizedMarketIsAskedAgain._world

    def _timing(self, monkeypatch, timing):
        import sibyl.reality.determination_store as store_mod

        reads: list = []

        def _read(tickers, *, domain, db=None):
            # HONEST (round 3 H3-r3-2): like ``_OUTSTANDING_REVIEW_TIMING``'s
            # ``requested_ticker = ANY(%s)``, it answers only for the tickers it is asked
            # about, so a ticker an arm leaves out of the read set has no review timing.
            asked = set(tickers)
            reads.append((sorted(asked), domain))
            return {k: v for k, v in timing.items() if k in asked}

        monkeypatch.setattr(store_mod, "outstanding_review_timing", _read)
        return reads

    def test_a_full_cooling_down_uncaptured_pool_never_starves_a_due_review(self, monkeypatch):
        """H2 (OpenAI-2): 200 uncaptured tickers, every one asked a minute ago, used to
        size the review query to limit=0 on every sweep."""
        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod

        trader, batches, clock, _ = self._world(monkeypatch)
        pool = [f"KX-U{i:03d}" for i in range(lt._DETERMINATION_BACKFILL_LIMIT)]
        monkeypatch.setattr(store_mod, "uncaptured_settled_tickers", lambda d, **kw: pool)
        monkeypatch.setattr(
            store_mod,
            "review_due_for_reask",
            lambda d, *, limit, **kw: ["KX-REVIEW"] if limit > 0 else [],
        )
        trader._determination_last_attempt.update({c: clock.now - 60.0 for c in pool})
        trader._capture_venue_determinations("weather", set())
        assert batches == [("KX-REVIEW",)]

    def test_a_full_cooling_down_uncaptured_pool_never_starves_a_due_re_ask(self, monkeypatch):
        """The same starvation in #2396's re-ask arm (tau, round 2): it is fetched with its
        own full limit too, and the budget is cut after eligibility."""
        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod

        trader, batches, clock, _ = self._world(monkeypatch)
        pool = [f"KX-U{i:03d}" for i in range(lt._DETERMINATION_BACKFILL_LIMIT)]
        monkeypatch.setattr(store_mod, "uncaptured_settled_tickers", lambda d, **kw: pool)
        monkeypatch.setattr(
            store_mod,
            "finalized_due_for_reask",
            lambda d, *, limit, **kw: ["KX-REASK"] if limit > 0 else [],
        )
        trader._determination_last_attempt.update({c: clock.now - 60.0 for c in pool})
        trader._capture_venue_determinations("weather", set())
        assert batches == [("KX-REASK",)]

    @pytest.mark.parametrize(
        ("budget", "expected"),
        [(1, {"Z-U1"}), (3, {"Z-U1", "Z-U2", "A-REV1"})],
        ids=["budget-1", "budget-2+1"],
    )
    def test_the_uncaptured_arm_still_goes_first_under_the_budget(
        self, monkeypatch, budget, expected
    ):
        """P1(c): fetching the review arm independently keeps the ARM ORDER after
        eligibility: uncaptured before review, whatever the budget."""
        import sibyl.execution.live_trader as lt
        import sibyl.reality.determination_store as store_mod

        trader, batches, _, _ = self._world(monkeypatch)
        monkeypatch.setattr(lt, "_DETERMINATION_MAX_PER_SWEEP", budget)
        monkeypatch.setattr(
            store_mod, "uncaptured_settled_tickers", lambda d, **kw: ["Z-U1", "Z-U2"]
        )
        monkeypatch.setattr(store_mod, "review_due_for_reask", lambda d, **kw: ["A-REV1", "A-REV2"])
        trader._capture_venue_determinations("weather", set())
        assert set(batches[0]) == expected

    @pytest.mark.parametrize("anchor_days", [10, 50], ids=["inside-the-window", "past-the-window"])
    @pytest.mark.parametrize(
        ("first_review", "last_capture", "asked"),
        [
            (_td(days=2), _td(hours=24), True),
            (_td(days=2), _td(hours=24) - _td(seconds=1), False),
            (_td(days=10), _td(hours=25), True),
            (_td(days=10, seconds=1), _td(hours=25), False),
        ],
        ids=["24h-after-its-last-capture", "a-second-early", "on-the-bound", "past-the-bound"],
    )
    def test_an_open_contract_under_review_keeps_the_review_timing(
        self, monkeypatch, anchor_days, first_review, last_capture, asked
    ):
        """H3: an OPEN, terminal ticker under review used to fall back to the finalized
        7-day cadence and 45-day window. Here it was attempted 2 days ago in-process (the
        7-day rule says no), and its store anchor is 10 or 50 days old."""
        from datetime import timedelta

        trader, batches, clock, _ = self._world(monkeypatch, anchor_age=timedelta(days=anchor_days))
        trader._determination_terminal.add(WX1)
        trader._determination_last_attempt[WX1] = clock.now - 2 * 86400.0
        reads = self._timing(
            monkeypatch, {WX1: (self.WALL - first_review, self.WALL - last_capture)}
        )
        trader._capture_venue_determinations("weather", {WX1})
        assert (batches == [(WX1,)]) is asked
        assert reads and WX1 in reads[0][0] and reads[0][1] == "weather"

    @pytest.mark.parametrize(
        ("timing", "asked"),
        [
            (None, True),
            ((_td(days=2), _td(hours=23)), False),
            ((_td(days=2), _td(hours=25)), True),
            ((_td(days=11), _td(hours=25)), False),
        ],
        ids=["CONTROL-no-review-hourly", "before-24h", "after-24h", "past-the-bound"],
    )
    def test_an_uncaptured_contract_under_review_keeps_the_review_timing(
        self, monkeypatch, timing, asked
    ):
        """H3: determined -> disputed stays in the UNCAPTURED arm (no usable finalized
        capture), which asked it hourly with no episode bound. Attempted 2 h ago."""
        import sibyl.reality.determination_store as store_mod

        trader, batches, clock, _ = self._world(monkeypatch)
        monkeypatch.setattr(store_mod, "uncaptured_settled_tickers", lambda d, **kw: ["KX-DET"])
        trader._determination_last_attempt["KX-DET"] = clock.now - 2 * 3600.0
        if timing is not None:
            self._timing(monkeypatch, {"KX-DET": (self.WALL - timing[0], self.WALL - timing[1])})
        trader._capture_venue_determinations("weather", set())
        assert (batches == [("KX-DET",)]) is asked

    @pytest.mark.parametrize(
        ("attempted_ago_s", "asked"),
        [(3600.0 - 1.0, False), (3600.0, True)],
        ids=["a-second-inside-the-hour", "on-the-hour"],
    )
    def test_a_due_review_is_still_throttled_hourly_in_process(
        self, monkeypatch, attempted_ago_s, asked
    ):
        """Round 2 sweep survivor: the store's timing says due (first review 2 days ago,
        last stored capture 25 h ago), but this process asked it less than an hour ago (a
        fetch whose row never landed): the hourly throttle holds it, from both sides."""
        trader, batches, clock, _ = self._world(monkeypatch)
        trader._determination_last_attempt[WX1] = clock.now - attempted_ago_s
        self._timing(
            monkeypatch,
            {WX1: (self.WALL - self._td(days=2), self.WALL - self._td(hours=25))},
        )
        trader._capture_venue_determinations("weather", {WX1})
        assert (batches == [(WX1,)]) is asked

    # ── round 3: every arm's half of the read set (H3-r3-2) ─────────────────────────────

    @pytest.mark.parametrize(
        ("arm", "timing", "asked"),
        [
            ("uncaptured", None, True),
            ("uncaptured", (_td(days=2), _td(hours=23)), False),
            ("uncaptured", (_td(days=11), _td(hours=25)), False),
            ("review", None, True),
            ("review", (_td(days=2), _td(hours=23)), False),
            ("review", (_td(days=11), _td(hours=25)), False),
            ("reask", None, True),
            ("reask", (_td(days=2), _td(hours=23)), False),
            # past the bound the re-ask arm owns it (R3-REG-2): its own rule, hourly here
            # (not terminal in this process)
            ("reask", (_td(days=11), _td(hours=25)), True),
        ],
        ids=[
            "uncaptured-CONTROL-no-review", "uncaptured-before-24h", "uncaptured-past-the-bound",
            "review-CONTROL-timing-absent", "review-before-24h", "review-past-the-bound",
            "reask-CONTROL-no-review", "reask-before-24h", "reask-past-the-bound-is-its-own",
        ],
    )  # fmt: skip
    def test_each_arm_reads_its_tickers_review_timing(self, monkeypatch, arm, timing, asked):
        """An honest timing read answers only for the tickers it is asked about, so each
        arm's half of the read set is pinned: drop an arm from it and that arm's
        before-24h case is asked. Attempted 2 h ago in this process."""
        import sibyl.reality.determination_store as store_mod

        reader = {
            "uncaptured": "uncaptured_settled_tickers",
            "review": "review_due_for_reask",
            "reask": "finalized_due_for_reask",
        }[arm]
        trader, batches, clock, _ = self._world(monkeypatch)
        monkeypatch.setattr(store_mod, reader, lambda d, **kw: ["KX-ARM"])
        trader._determination_last_attempt["KX-ARM"] = clock.now - 2 * 3600.0
        self._timing(
            monkeypatch,
            {} if timing is None else {"KX-ARM": (self.WALL - timing[0], self.WALL - timing[1])},
        )
        trader._capture_venue_determinations("weather", set())
        assert (batches == [("KX-ARM",)]) is asked

    # ── round 3 R3-REG-2: past the bound, the re-ask arm owns an outstanding review ──────

    @pytest.mark.parametrize(
        ("first_fin_d", "first_review_d", "last_capture_d", "in_process_ago_d"),
        [(20, 19, 8, 8), (13, 12, 12, None), (13, 12, 8, None)],
        ids=["venue-slow", "capture-outage", "after-restart"],
    )
    @pytest.mark.parametrize("reviewed", [False, True], ids=["CONTROL-no-review", "outstanding"])
    def test_the_re_ask_arm_still_reaches_a_finalized_ticker_past_the_review_bound(
        self, monkeypatch, first_fin_d, first_review_d, last_capture_d, in_process_ago_d, reviewed
    ):
        """The reviewer's demo, ported. A settled, FINALIZED ticker whose review the store
        still reads as outstanding, past VENUE_SETTLEMENT_BOUND from its first review: the
        review arm's SQL no longer offers it, so the #2396 re-ask arm is the only one that
        does, and the sweep asks it on that arm's terminal rule. Without the review (the
        CONTROL) it is asked the same way."""
        import sibyl.reality.determination_store as store_mod

        trader, batches, clock, _ = self._world(
            monkeypatch, anchors={"KX-REV": self.WALL - self._td(days=first_fin_d)}
        )
        monkeypatch.setattr(store_mod, "finalized_due_for_reask", lambda d, **kw: ["KX-REV"])
        self._timing(
            monkeypatch,
            {"KX-REV": (self.WALL - self._td(days=first_review_d),
                        self.WALL - self._td(days=last_capture_d))} if reviewed else {},
        )  # fmt: skip
        trader._determination_terminal.add("KX-REV")
        if in_process_ago_d is not None:
            trader._determination_last_attempt["KX-REV"] = clock.now - in_process_ago_d * 86400.0
        trader._capture_venue_determinations("weather", set())
        assert batches == [("KX-REV",)]

    @pytest.mark.parametrize(
        ("anchor_days", "in_process_ago_d", "asked"),
        [(44, 7, True), (46, 7, False), (44, 6, False)],
        ids=["CONTROL-inside-window-on-cadence", "past-its-45-day-window", "inside-7-days"],
    )
    def test_past_the_bound_a_review_takes_the_terminal_rule_not_a_free_pass(
        self, monkeypatch, anchor_days, in_process_ago_d, asked
    ):
        """Past the bound the re-ask arm's ticker is held by the TERMINAL rule (45 days
        from the first finalized capture, once per 7 days), the same as any finalized
        ticker: never asked just because it is under review."""
        import sibyl.reality.determination_store as store_mod

        trader, batches, clock, _ = self._world(
            monkeypatch, anchors={"KX-REV": self.WALL - self._td(days=anchor_days)}
        )
        monkeypatch.setattr(store_mod, "finalized_due_for_reask", lambda d, **kw: ["KX-REV"])
        self._timing(
            monkeypatch,
            {"KX-REV": (self.WALL - self._td(days=12), self.WALL - self._td(days=8))},
        )
        trader._determination_terminal.add("KX-REV")
        trader._determination_last_attempt["KX-REV"] = clock.now - in_process_ago_d * 86400.0
        trader._capture_venue_determinations("weather", set())
        assert (batches == [("KX-REV",)]) is asked

    # ── round 3 H2-r3-2: the review arm's fallback when the timing read FAILS ────────────

    def _unread(self, monkeypatch):
        import sibyl.reality.determination_store as store_mod

        trader, batches, clock, _ = self._world(monkeypatch)
        monkeypatch.setattr(store_mod, "review_due_for_reask", lambda d, **kw: ["KX-REV"])
        monkeypatch.setattr(store_mod, "outstanding_review_timing", lambda *a, **kw: None)
        return trader, batches, clock

    @pytest.mark.parametrize(
        ("ago", "asked"), [(3599.0, False), (3600.0, True)], ids=["3599s", "3600s"]
    )
    def test_an_unread_timing_leaves_the_review_arm_its_hourly_throttle(
        self, monkeypatch, ago, asked
    ):
        """The review arm's SQL keeps offering a ticker whose captured row never lands, and
        the timing read failed: the in-process hourly throttle alone holds it, from both
        sides."""
        trader, batches, clock = self._unread(monkeypatch)
        trader._determination_last_attempt["KX-REV"] = clock.now - ago
        trader._capture_venue_determinations("weather", set())
        assert (batches == [("KX-REV",)]) is asked

    def test_a_review_whose_row_never_lands_is_asked_once_in_twelve_sweeps(self, monkeypatch):
        """12 sweeps, 5 minutes apart (55 minutes): one ask, not twelve."""
        trader, batches, clock = self._unread(monkeypatch)
        for _ in range(12):
            trader._capture_venue_determinations("weather", set())
            clock.now += 300.0
        assert batches == [("KX-REV",)]
