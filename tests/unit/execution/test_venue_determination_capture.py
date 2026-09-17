"""The settle sweep captures the venue's determination — ADR-031 §1.0 wiring.

The property that matters is ORDERING plus INDEPENDENCE: the capture runs before
our settler and is not conditioned on what it returns. A capture placed after the
settler and gated on its output would record the venue's verdict only where our
parser already produced one, so the two records could never disagree about a
contract our parser got wrong — which is the only disagreement worth having.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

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
