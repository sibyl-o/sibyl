"""Real Kalshi quotes for the crypto paper book (quote-fix).

Root cause: the crypto paper book NEVER traded against real Kalshi quotes —
``bracket_scan`` fetched full market dicts (carrying real yes_bid/yes_ask)
hourly but only their GEOMETRY was consumed; paper quotes were seeded from
``model_init_price`` (edge ≡ 0 → 15h signal droughts) or a 50¢ default
(fantasy 35-45¢ edges → 1300 signals/hr).

Covered here:

1. PaperMarketClient quote provenance: update_quote installs a real two-sided
   quote (source/timestamp), rejects one-sided/crossed/degenerate updates,
   and set_price can never displace a kalshi_live quote.
2. Quote harvest: the paper client's quotes equal the SCANNED dict's
   yes_bid/yes_ask (the panel's explicit plumbing assertion), at factory
   bootstrap (_seed_paper_quotes) and after contract refresh
   (_register_refreshed_contracts, which also stops the 50¢ re-seed clobber).
3. KalshiQuoteFeed sweep: >=120s throttle, sequential backoff on failures,
   circuit-breaker cooldown, never-overwrite-live-with-None.
4. LiveTrader [trader.quote_quality] gate: skip-not-trade for non-live/stale/
   wide quotes, pre-gate ledger record still fires (ADR-021
   measure-everything), exits exempt, counters mirror the band filter.
5. Touchable-price edge math (YES: model − ask; NO: bid − model) + entries
   priced to cross the spread; default-off byte-identical legacy path.
6. Config plumb-through (the dead-knob regression pattern from #1191).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.crypto.bracket_scan import (
    clear_scanned_markets,
    register_scanned_markets,
)
from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.quote_feed import (
    KalshiQuoteFeed,
    QuoteFetchRateLimited,
    apply_scanned_quotes,
)
from sibyl.markets.base import MarketData, OrderBook, OrderBookLevel, Position, Side
from sibyl.markets.paper_client import PaperMarketClient, two_sided_quote_ok
from sibyl.trading.signal import Signal

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def _clean_scanned_markets():
    clear_scanned_markets()
    yield
    clear_scanned_markets()


def _sig(
    cid: str = "KXBTC-26JUL0317-B108000",
    *,
    domain: str = "crypto",
    price_cents: int = 30,
    side: Side = Side.YES,
) -> Signal:
    return Signal(
        contract_id=cid,
        side=side,
        quantity=1,
        price_cents=price_cents,
        edge_cents=10,
        model_prob=0.5,
        confidence=0.5,
        strategy="directional",
        domain=domain,
        metadata={},
        created_at=datetime.now(UTC),
    )


# ============================================================
# 1. PaperMarketClient quote provenance
# ============================================================


class TestPaperClientQuotes:
    def test_two_sided_quote_ok(self):
        assert two_sided_quote_ok(38, 45) is True
        assert two_sided_quote_ok(1, 99) is True
        assert two_sided_quote_ok(None, 45) is False  # one-sided
        assert two_sided_quote_ok(38, None) is False
        assert two_sided_quote_ok(0, 45) is False  # Kalshi "no bid" sentinel
        assert two_sided_quote_ok(38, 0) is False
        assert two_sided_quote_ok(50, 45) is False  # crossed
        assert two_sided_quote_ok(38, 100) is False  # out of binary range
        assert two_sided_quote_ok(-1, 45) is False
        assert two_sided_quote_ok(True, 45) is False  # bool is not a price
        assert two_sided_quote_ok(38.0, 45) is False  # money stays integral

    def test_update_quote_installs_real_book(self):
        client = PaperMarketClient()
        client.register_contract("C1", mid_price_cents=15, quote_source="model_seed")
        before = client.quote_quality("C1")
        assert before["source"] == "model_seed"
        assert before["age_s"] is None  # never had a real quote

        client.update_quote("C1", 38, 45)
        qq = client.quote_quality("C1")
        assert qq["source"] == "kalshi_live"
        assert (qq["bid_cents"], qq["ask_cents"]) == (38, 45)
        assert qq["spread_cents"] == 7
        assert qq["age_s"] is not None and qq["age_s"] < 5.0

    async def test_market_data_and_orderbook_reflect_real_quote(self):
        client = PaperMarketClient()
        client.register_contract("C1", mid_price_cents=50)
        client.update_quote("C1", 38, 45)
        md = await client.get_market_data("C1")
        assert (md.yes_bid_cents, md.yes_ask_cents) == (38, 45)
        ob = await client.get_orderbook("C1")
        assert ob.yes_bids[0].price_cents == 38
        assert ob.yes_asks[0].price_cents == 45

    @pytest.mark.parametrize(
        ("bid", "ask"),
        [(None, 45), (38, None), (0, 45), (50, 45), (38, 100), (None, None)],
    )
    def test_degenerate_update_rejected_and_prior_quote_retained(self, bid, ask):
        client = PaperMarketClient()
        client.register_contract("C1", mid_price_cents=50)
        client.update_quote("C1", 38, 45)
        stamped = client.quote_quality("C1")["updated_at"]

        client.update_quote("C1", bid, ask)
        qq = client.quote_quality("C1")
        # NEVER overwritten: quote, source AND timestamp intact — age (not
        # garbage) degrades a kalshi_live quote.
        assert (qq["bid_cents"], qq["ask_cents"]) == (38, 45)
        assert qq["source"] == "kalshi_live"
        assert qq["updated_at"] == stamped

    def test_set_price_cannot_displace_kalshi_live(self):
        client = PaperMarketClient()
        client.register_contract("C1", mid_price_cents=50)
        client.update_quote("C1", 38, 45)
        client.set_price("C1", 50)  # BS feed / refresh seed
        qq = client.quote_quality("C1")
        assert (qq["bid_cents"], qq["ask_cents"]) == (38, 45)
        assert qq["source"] == "kalshi_live"
        assert client.current_mark_cents("C1") == 42  # quote mid, not 50

    def test_set_price_still_works_for_seeded_contracts(self):
        client = PaperMarketClient()
        client.register_contract("C1", mid_price_cents=50, quote_source="model_seed")
        client.set_price("C1", 61)
        assert client.current_mark_cents("C1") == 61

    async def test_yes_fill_crosses_the_real_spread(self):
        """A YES order fills at the REAL ask (not mid), only when it crosses."""
        from sibyl.markets.base import Order, OrderStatus

        client = PaperMarketClient(initial_balance_cents=100_000)
        client.register_contract("C1", mid_price_cents=50)
        client.update_quote("C1", 38, 45)

        below = Order(order_id="o1", contract_id="C1", side=Side.YES, price_cents=42, quantity=1)
        result = await client.place_order(below)
        assert result.status == OrderStatus.CANCELLED  # IOC: mid-priced order can't fill

        crossing = Order(order_id="o2", contract_id="C1", side=Side.YES, price_cents=45, quantity=1)
        result = await client.place_order(crossing)
        assert result.status == OrderStatus.FILLED
        assert result.avg_fill_price_cents == 45  # paid the ask

    async def test_no_fill_prices_off_real_bid(self):
        from sibyl.markets.base import Order, OrderStatus

        client = PaperMarketClient(initial_balance_cents=100_000)
        client.register_contract("C1", mid_price_cents=50)
        client.update_quote("C1", 38, 45)

        no_order = Order(order_id="o1", contract_id="C1", side=Side.NO, price_cents=62, quantity=1)
        result = await client.place_order(no_order)
        assert result.status == OrderStatus.FILLED
        assert result.avg_fill_price_cents == 100 - 38  # 100 − real bid


# ============================================================
# 2. Quote harvest from the scan (bootstrap + refresh)
# ============================================================

_SCANNED = [
    {
        "ticker": "KXBTC-26JUL0317-B108000",
        "event_ticker": "KXBTC-26JUL0317",
        "strike_type": "between",
        "floor_strike": 107750,
        "cap_strike": 108250,
        "yes_bid": 22,
        "yes_ask": 27,
    },
    {
        "ticker": "KXBTC-26JUL0317-T110000",
        "event_ticker": "KXBTC-26JUL0317",
        "strike_type": "greater",
        "floor_strike": 110000,
        "yes_bid": 0,  # one-sided on Kalshi — must NOT become a quote
        "yes_ask": 4,
    },
]


class TestScannedQuoteHarvest:
    def test_apply_scanned_quotes_installs_the_real_bid_ask(self):
        register_scanned_markets(_SCANNED)
        client = PaperMarketClient()
        client.register_contract(_SCANNED[0]["ticker"], mid_price_cents=50)
        client.register_contract(_SCANNED[1]["ticker"], mid_price_cents=50)

        applied = apply_scanned_quotes(client, [m["ticker"] for m in _SCANNED])

        assert applied == 1
        qq = client.quote_quality(_SCANNED[0]["ticker"])
        # The panel's explicit plumbing assertion: paper quote == SCANNED dict
        # values (the real Kalshi book), not a model/default price.
        assert (qq["bid_cents"], qq["ask_cents"]) == (22, 27)
        assert qq["source"] == "kalshi_live"
        # One-sided scan row did not install a quote.
        assert client.quote_quality(_SCANNED[1]["ticker"])["source"] == "default"

    def test_factory_bootstrap_seeds_real_quotes_not_model_price(self):
        from sibyl.cli.factory import _seed_paper_quotes

        register_scanned_markets(_SCANNED)
        client = PaperMarketClient()
        registry = MagicMock()  # model path must NOT be consulted for scanned contracts

        real = _seed_paper_quotes(
            client,
            [_SCANNED[0]["ticker"], "KXOTHER-UNSCANNED"],
            registry,
            trader_domain="crypto",
        )

        assert real == 1
        qq = client.quote_quality(_SCANNED[0]["ticker"])
        assert (qq["bid_cents"], qq["ask_cents"]) == (22, 27)
        assert qq["source"] == "kalshi_live"
        # Unscanned contract falls back to the legacy seed, provenance-stamped.
        assert client.quote_quality("KXOTHER-UNSCANNED")["source"] == "model_seed"

    def test_refresh_no_longer_clobbers_registered_contracts_at_50(self):
        register_scanned_markets(_SCANNED)
        client = PaperMarketClient()
        client.register_contract(_SCANNED[0]["ticker"], mid_price_cents=50)
        client.update_quote(_SCANNED[0]["ticker"], 22, 27)

        lt = LiveTrader.__new__(LiveTrader)
        lt._client = client
        lt._register_refreshed_contracts([_SCANNED[0]["ticker"], "KXBTC-26JUL0317-T99000"])

        # Already-registered contract kept its real quote (pre-fix: re-registered
        # at a 50¢ mid every refresh → fantasy edges).
        qq = client.quote_quality(_SCANNED[0]["ticker"])
        assert (qq["bid_cents"], qq["ask_cents"]) == (22, 27)
        # Genuinely new contract got registered (50¢ placeholder, no scan entry).
        assert client.current_mark_cents("KXBTC-26JUL0317-T99000") == 50

    def test_refresh_applies_scanned_quotes_to_new_contracts(self):
        register_scanned_markets(_SCANNED)
        client = PaperMarketClient()

        lt = LiveTrader.__new__(LiveTrader)
        lt._client = client
        lt._register_refreshed_contracts([_SCANNED[0]["ticker"]])

        qq = client.quote_quality(_SCANNED[0]["ticker"])
        assert (qq["bid_cents"], qq["ask_cents"]) == (22, 27)
        assert qq["source"] == "kalshi_live"


# ============================================================
# 3. KalshiQuoteFeed sweep — throttle / backoff / circuit breaker
# ============================================================


class _FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _feed(client, fetcher, clock, **kw):
    sleeps: list[float] = []

    async def _sleep(s: float) -> None:
        sleeps.append(s)

    feed = KalshiQuoteFeed(
        client,
        fetcher=fetcher,
        clock=clock,
        sleep=_sleep,
        **kw,
    )
    return feed, sleeps


class TestKalshiQuoteFeed:
    async def test_sweep_applies_quotes_and_throttles(self):
        client = PaperMarketClient()
        client.register_contract("KXBTC-A", mid_price_cents=50)
        calls: list[str] = []

        async def fetch(cid: str):
            calls.append(cid)
            return (30, 35)

        clock = _FakeClock()
        feed, _ = _feed(client, fetch, clock, sweep_interval_s=120.0)

        await feed.update(["KXBTC-A"])
        assert calls == ["KXBTC-A"]
        assert client.quote_quality("KXBTC-A")["bid_cents"] == 30

        # Within the interval: throttled, NO fetch.
        clock.t += 60.0
        await feed.update(["KXBTC-A"])
        assert calls == ["KXBTC-A"]

        # Past the interval: sweeps again.
        clock.t += 61.0
        await feed.update(["KXBTC-A"])
        assert calls == ["KXBTC-A", "KXBTC-A"]

    async def test_non_crypto_contracts_are_not_swept(self):
        client = PaperMarketClient()
        calls: list[str] = []

        async def fetch(cid: str):
            calls.append(cid)
            return None

        feed, _ = _feed(client, fetch, _FakeClock())
        await feed.update(["KXNFLGAME-26SEP07-KC", "NGN26", "MESM26"])
        assert calls == []
        assert feed.sweeps == 0  # empty target set doesn't even consume the interval

    async def test_none_result_never_overwrites_live_quote(self):
        client = PaperMarketClient()
        client.register_contract("KXBTC-A", mid_price_cents=50)
        client.update_quote("KXBTC-A", 30, 35)
        stamped = client.quote_quality("KXBTC-A")["updated_at"]

        async def fetch(cid: str):
            return None  # market missing / one-sided / finalized

        feed, _ = _feed(client, fetch, _FakeClock())
        await feed.update(["KXBTC-A"])
        qq = client.quote_quality("KXBTC-A")
        assert (qq["bid_cents"], qq["ask_cents"]) == (30, 35)
        assert qq["updated_at"] == stamped  # retained; age degrades it, not None

    async def test_exponential_backoff_on_429(self):
        client = PaperMarketClient()

        async def fetch(cid: str):
            raise QuoteFetchRateLimited(cid)

        feed, sleeps = _feed(
            client, fetch, _FakeClock(), max_consecutive_failures=4, cooldown_s=900.0
        )
        await feed.update(["KXBTC-A", "KXBTC-B", "KXBTC-C", "KXBTC-D"])
        # 3 backoff sleeps (1, 2, 4) then the 4th failure opens the circuit.
        assert sleeps == [1.0, 2.0, 4.0]
        assert feed.fetch_failures == 4

    async def test_circuit_breaker_cooldown_blocks_then_recovers(self):
        client = PaperMarketClient()
        client.register_contract("KXBTC-A", mid_price_cents=50)
        calls: list[str] = []
        fail = True

        async def fetch(cid: str):
            calls.append(cid)
            if fail:
                raise RuntimeError("boom")
            return (40, 44)

        clock = _FakeClock()
        feed, _ = _feed(
            client,
            fetch,
            clock,
            sweep_interval_s=120.0,
            max_consecutive_failures=2,
            cooldown_s=900.0,
        )

        await feed.update(["KXBTC-A", "KXBTC-A"])  # 2 failures → circuit OPEN
        n_calls = len(calls)

        clock.t += 200.0  # past the sweep interval but inside the cooldown
        await feed.update(["KXBTC-A"])
        assert len(calls) == n_calls  # circuit open: zero requests

        fail = False
        clock.t += 800.0  # past the cooldown
        await feed.update(["KXBTC-A"])
        assert len(calls) == n_calls + 1
        assert client.quote_quality("KXBTC-A")["bid_cents"] == 40

    async def test_success_resets_failure_streak(self):
        client = PaperMarketClient()
        client.register_contract("KXBTC-B", mid_price_cents=50)
        seq = iter([RuntimeError("x"), (40, 44), RuntimeError("x")])

        async def fetch(cid: str):
            item = next(seq)
            if isinstance(item, Exception):
                raise item
            return item

        feed, _ = _feed(client, fetch, _FakeClock(), max_consecutive_failures=2)
        await feed.update(["KXBTC-A", "KXBTC-B", "KXBTC-C"])
        # fail, success, fail → streak never reaches 2 → circuit still closed.
        assert feed._cooldown_until is None
        assert client.quote_quality("KXBTC-B")["bid_cents"] == 40


# ============================================================
# 4. LiveTrader quote-quality gate
# ============================================================


def _gate_trader(
    client,
    *,
    require: bool = True,
    max_age_s: float = 240.0,
    max_spread: int = 20,
    domains: list[str] | None = None,
) -> LiveTrader:
    lt = LiveTrader.__new__(LiveTrader)
    lt._client = client
    lt._config = LiveTraderConfig(
        quote_quality_require_real=require,
        quote_quality_domains=domains if domains is not None else ["crypto"],
        quote_quality_max_age_s=max_age_s,
        quote_quality_max_spread_cents=max_spread,
    )
    return lt


def _live_client(cid: str, *, bid: int = 28, ask: int = 33, age_s: float = 10.0):
    client = PaperMarketClient()
    client.register_contract(cid, mid_price_cents=50)
    client.update_quote(cid, bid, ask)
    market = client._markets[cid]
    market.quote_updated_at = datetime.now(UTC) - timedelta(seconds=age_s)
    return client


class TestQuoteQualityGate:
    def test_fresh_tight_live_quote_passes(self):
        sig = _sig()
        lt = _gate_trader(_live_client(sig.contract_id))
        assert lt._quote_quality_rejects(sig) is None

    def test_model_seed_and_default_sources_blocked(self):
        sig = _sig()
        for source in ("model_seed", "default"):
            client = PaperMarketClient()
            client.register_contract(sig.contract_id, mid_price_cents=15, quote_source=source)
            lt = _gate_trader(client)
            assert lt._quote_quality_rejects(sig) is not None

    def test_stale_live_quote_blocked_by_age(self):
        sig = _sig()
        lt = _gate_trader(_live_client(sig.contract_id, age_s=300.0), max_age_s=240.0)
        reason = lt._quote_quality_rejects(sig)
        assert reason is not None and "stale" in reason

    def test_wide_spread_blocked(self):
        sig = _sig()
        lt = _gate_trader(_live_client(sig.contract_id, bid=20, ask=45), max_spread=20)
        reason = lt._quote_quality_rejects(sig)
        assert reason is not None and "spread" in reason

    def test_unregistered_contract_blocked(self):
        sig = _sig()
        lt = _gate_trader(PaperMarketClient())
        assert lt._quote_quality_rejects(sig) == "no_quote_info"

    def test_disabled_by_default_and_never_rejects(self):
        assert LiveTraderConfig().quote_quality_require_real is False
        sig = _sig()
        client = PaperMarketClient()
        client.register_contract(sig.contract_id, mid_price_cents=50)  # 50¢ default
        lt = _gate_trader(client, require=False)
        assert lt._quote_quality_rejects(sig) is None

    def test_non_crypto_domain_untouched(self):
        sig = _sig(cid="KXNFLGAME-26SEP07-KC", domain="nfl", price_cents=50)
        lt = _gate_trader(PaperMarketClient())
        assert lt._quote_quality_rejects(sig) is None

    def test_real_exchange_client_passes_trivially(self):
        sig = _sig()
        client = SimpleNamespace()  # no quote_quality surface — a real exchange
        lt = _gate_trader(client)
        assert lt._quote_quality_rejects(sig) is None

    def test_exit_signal_exempt(self):
        sig = _sig(side=Side.NO, price_cents=70)  # closing a held YES
        held = Position(
            contract_id=sig.contract_id,
            side=Side.YES,
            quantity=5,
            avg_entry_cents=30,
        )
        lt = _gate_trader(PaperMarketClient())  # no quote info at all
        assert lt._quote_quality_rejects(sig, positions=[held]) is None
        # Same signal as a fresh ENTRY is blocked.
        assert lt._quote_quality_rejects(sig, positions=[]) is not None

    def test_defaults_match_spec(self):
        cfg = LiveTraderConfig()
        assert cfg.quote_quality_max_age_s == 240.0
        assert cfg.quote_quality_max_spread_cents == 20
        assert cfg.quote_quality_domains == ["crypto"]


# ── Pipeline: skipped signals still hit the pre-gate ledger record ───────────


def _pipeline_trader(client, *, require: bool = True):
    strategy = AsyncMock()
    risk = MagicMock()
    risk.kill_switch = MagicMock()
    risk.kill_switch.is_triggered = False
    executor = AsyncMock()
    pnl = MagicMock()

    config = LiveTraderConfig(
        quote_quality_require_real=require,
        quote_quality_domains=["crypto"],
    )
    trader = LiveTrader(
        config=config,
        client=client,
        strategy=strategy,
        risk_manager=risk,
        executor=executor,
        pnl_tracker=pnl,
    )
    trader._cycle_signals = []  # normally initialized by start()

    calls: list[str] = []
    trader._record_alpha_prediction = lambda s: calls.append(f"record:{s.contract_id}")  # type: ignore[method-assign]
    risk.check_signal.return_value = SimpleNamespace(
        approved=True, reason="", layer="", signal=None, reduced=False
    )
    trader._trade_approval_check = lambda s: True  # type: ignore[method-assign]
    trader._foreign_contract_blocked = lambda c: False  # type: ignore[method-assign]
    trader._publish_tournament_rec = lambda s: None  # type: ignore[method-assign]
    return trader, risk, executor, calls


class TestQuoteGatePipeline:
    async def test_skipped_crypto_not_recorded_mid_loop_quote_gate_still_blocks(self):
        # P1b (ADR-023): crypto records its FULL ladder via the end-of-cycle
        # single-writer pass (_record_crypto_full_ladders), NOT mid-loop — so a
        # quote-skipped crypto signal is NOT recorded here (the measure-everything
        # guarantee is relocated to the end-of-cycle pass, covered in
        # test_live_trader_crypto_full_ladder). The quote gate itself is unchanged.
        sig = _sig(price_cents=30)
        client = PaperMarketClient()
        client.register_contract(sig.contract_id, mid_price_cents=30, quote_source="model_seed")
        trader, risk, executor, calls = _pipeline_trader(client)

        await trader._process_cycle_signals([sig], positions=[])

        # Single-writer: crypto is NOT recorded mid-loop.
        assert f"record:{sig.contract_id}" not in calls
        # …and the trade path was still never reached: no risk check, no order.
        risk.check_signal.assert_not_called()
        executor.submit_signal.assert_not_awaited()
        assert trader._signals_blocked_quote == 1
        assert trader._signals_blocked == 1
        assert trader._cycle_signals[-1]["approved"] is False
        assert trader._cycle_signals[-1]["reason"] == "quote_quality"

    async def test_live_quoted_contract_trades_and_carries_provenance(self):
        sig = _sig(price_cents=30)
        client = _live_client(sig.contract_id, bid=28, ask=33, age_s=10.0)
        trader, risk, executor, calls = _pipeline_trader(client)

        def _check(signal, positions=None, orderbook=None, features=None):
            return SimpleNamespace(approved=True, reason="", layer="", signal=signal, reduced=False)

        risk.check_signal.side_effect = _check
        executor.submit_signal.return_value = SimpleNamespace(
            order_id="o1", contract_id=sig.contract_id, side=Side.YES, price_cents=33, quantity=1
        )

        await trader._process_cycle_signals([sig], positions=[])

        executor.submit_signal.assert_awaited_once()
        assert trader._signals_blocked_quote == 0
        # Provenance stamped onto the signal metadata (→ registry/ledger).
        assert sig.metadata["quote_source"] == "kalshi_live"
        assert sig.metadata["quote_age_s"] == pytest.approx(10.0, abs=2.0)
        assert sig.metadata["spread_cents"] == 5
        # Cycle max-age counter fed for cycle_summary.
        assert trader._cycle_max_quote_age_s == pytest.approx(10.0, abs=2.0)

    async def test_gate_off_behavior_unchanged(self):
        sig = _sig(price_cents=30)
        client = PaperMarketClient()
        client.register_contract(sig.contract_id, mid_price_cents=30, quote_source="model_seed")
        trader, risk, executor, _calls = _pipeline_trader(client, require=False)

        def _check(signal, positions=None, orderbook=None, features=None):
            return SimpleNamespace(approved=True, reason="", layer="", signal=signal, reduced=False)

        risk.check_signal.side_effect = _check
        executor.submit_signal.return_value = SimpleNamespace(
            order_id="o1", contract_id=sig.contract_id, side=Side.YES, price_cents=30, quantity=1
        )

        await trader._process_cycle_signals([sig], positions=[])
        risk.check_signal.assert_called_once()
        executor.submit_signal.assert_awaited_once()
        assert trader._signals_blocked_quote == 0


# ============================================================
# 5. Touchable-price edge
# ============================================================


class TestTouchableEdge:
    def test_yes_side_edge_is_model_minus_ask(self):
        from sibyl.trading.directional import compute_touchable_edge

        assert compute_touchable_edge(60, 40, 44) == 16  # 60 − 44
        assert compute_touchable_edge(45, 40, 44) == 1

    def test_no_side_edge_is_bid_minus_model(self):
        from sibyl.trading.directional import compute_touchable_edge

        assert compute_touchable_edge(30, 40, 44) == -10  # −(40 − 30)
        assert compute_touchable_edge(39, 40, 44) == -1

    def test_model_inside_spread_has_no_touchable_edge(self):
        from sibyl.trading.directional import compute_touchable_edge

        for model in (40, 41, 42, 43, 44):
            assert compute_touchable_edge(model, 40, 44) == 0

    def test_default_off_in_config(self):
        from sibyl.trading.directional import DirectionalConfig

        assert DirectionalConfig().use_touchable_edge is False


def _registry_strategy(*, use_touchable_edge: bool, probability: float):
    """Registry-routed strategy with an exact model probability (same fixture
    pattern as test_directional's TestDirectionalWithRegistry)."""
    from sibyl.domains.base import ContractMetadata
    from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

    registry = MagicMock()
    registry.parse_contract.return_value = ContractMetadata(
        domain="nfl",
        contract_type="super_bowl",
        raw_id="KXSB-26-KC",
        extra={"team": "KC", "season": 2026},
    )
    model = MagicMock()
    model.predict_full.return_value = {"probability": probability, "confidence": 0.7}
    registry.get_model_for_contract.return_value = model

    config = DirectionalConfig(
        min_edge_cents=5,
        bankroll_cents=100_000,
        use_meta_labeling=False,
        kelly_fraction_cap=0.25,
        use_touchable_edge=use_touchable_edge,
        maker_enabled=False,  # deterministic taker pricing for the assertions
    )
    return DirectionalStrategy(config=config, registry=registry)


def _book(cid: str, bid: int, ask: int) -> tuple[MarketData, OrderBook]:
    md = MarketData(
        contract_id=cid,
        last_price_cents=(bid + ask) // 2,
        yes_bid_cents=bid,
        yes_ask_cents=ask,
        volume_24h=100,
        open_interest=0,
    )
    ob = OrderBook(
        contract_id=cid,
        yes_bids=[OrderBookLevel(price_cents=bid, quantity=50)],
        yes_asks=[OrderBookLevel(price_cents=ask, quantity=50)],
    )
    return md, ob


class TestTouchableEdgePipeline:
    CID = "KXSB-26-KC"

    async def test_yes_entry_prices_the_ask_and_uses_touchable_edge(self):
        strat = _registry_strategy(use_touchable_edge=True, probability=0.70)
        md, ob = _book(self.CID, bid=54, ask=60)
        signals = await strat.on_market_data(self.CID, md, ob)
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.YES
        assert sig.price_cents == 60  # crosses the spread: pays the ask
        assert sig.metadata["gross_edge_cents"] == 10  # 70 − 60, not 70 − mid(57)
        assert sig.metadata["touchable_edge"] is True
        assert sig.metadata["spread_cents"] == 6
        assert sig.metadata["quote_bid_cents"] == 54
        assert sig.metadata["quote_ask_cents"] == 60

    async def test_no_entry_prices_100_minus_bid(self):
        strat = _registry_strategy(use_touchable_edge=True, probability=0.30)
        md, ob = _book(self.CID, bid=54, ask=60)
        signals = await strat.on_market_data(self.CID, md, ob)
        assert len(signals) == 1
        sig = signals[0]
        assert sig.side == Side.NO
        assert sig.price_cents == 100 - 54  # crosses the spread: 100 − bid
        assert sig.metadata["gross_edge_cents"] == 24  # 54 − 30

    async def test_model_inside_spread_emits_nothing(self):
        strat = _registry_strategy(use_touchable_edge=True, probability=0.57)
        md, ob = _book(self.CID, bid=54, ask=60)  # model 57¢ sits inside [54, 60]
        signals = await strat.on_market_data(self.CID, md, ob)
        assert signals == []

    async def test_disabled_default_is_byte_identical_legacy(self):
        strat_off = _registry_strategy(use_touchable_edge=False, probability=0.70)
        md, ob = _book(self.CID, bid=54, ask=60)
        signals = await strat_off.on_market_data(self.CID, md, ob)
        assert len(signals) == 1
        sig = signals[0]
        # Legacy math: microprice/mid (57), NOT ask-priced.
        assert sig.price_cents == 57
        assert sig.metadata["gross_edge_cents"] == 13  # 70 − 57
        assert "touchable_edge" not in sig.metadata


# ============================================================
# 6. Config plumb-through (the dead-knob regression pattern)
# ============================================================


class TestConfigPlumbThrough:
    def test_quote_quality_reaches_live_trader_config(self):
        """[trader.quote_quality] must reach the running trader — a TOML knob
        with no LiveTraderConfig twin is silently dead config."""
        from sibyl.cli.factory import create_live_trader
        from sibyl.config.schema import (
            DomainConfig,
            QuoteQualityConfig,
            RiskConfig,
            SibylConfig,
            TraderConfig,
        )

        cfg = SibylConfig(
            risk=RiskConfig(bankroll_cents=50_000),
            domains={"nfl": DomainConfig(enabled=True, model_dir="/tmp/test_models")},
            trader=TraderConfig(
                mode="paper",
                contract_ids=["KXNFL-26-WIN-KC"],
                quote_quality=QuoteQualityConfig(
                    require_real_quotes=True,
                    domains=["crypto", "nfl"],
                    max_quote_age_s=99.0,
                    max_spread_cents=7,
                    use_touchable_edge=True,
                ),
            ),
        )
        trader = create_live_trader(cfg, paper=True)
        assert trader._config.quote_quality_require_real is True
        assert trader._config.quote_quality_domains == ["crypto", "nfl"]
        assert trader._config.quote_quality_max_age_s == 99.0
        assert trader._config.quote_quality_max_spread_cents == 7
        # use_touchable_edge reaches the STRATEGY config.
        assert trader._strategy._config.use_touchable_edge is True

    def test_quote_quality_toml_loads_under_strict(self, tmp_path):
        from sibyl.config.loader import load_config
        from sibyl.config.schema import QuoteQualityConfig

        toml = tmp_path / "qq.toml"
        toml.write_text(
            """
[trader]
mode = "paper"

[trader.quote_quality]
require_real_quotes = true
domains = ["crypto"]
max_quote_age_s = 240.0
max_spread_cents = 20
use_touchable_edge = true
sweep_interval_s = 120.0
"""
        )
        cfg = load_config(toml, strict=True)
        qq = cfg.trader.quote_quality
        assert isinstance(qq, QuoteQualityConfig)
        assert qq.require_real_quotes is True
        assert qq.use_touchable_edge is True
        assert qq.max_quote_age_s == 240.0
        assert qq.max_spread_cents == 20

    def test_quote_quality_defaults_off_when_absent(self, tmp_path):
        from sibyl.config.loader import load_config

        toml = tmp_path / "noqq.toml"
        toml.write_text('[trader]\nmode = "paper"\n')
        cfg = load_config(toml, strict=True)
        assert cfg.trader.quote_quality.require_real_quotes is False
        assert cfg.trader.quote_quality.use_touchable_edge is False
        assert cfg.trader.quote_quality.domains == ["crypto"]

    def test_repo_crypto_config_enables_the_gate(self):
        from pathlib import Path

        from sibyl.config.loader import load_config

        cfg = load_config(
            Path(__file__).resolve().parents[3] / "configs" / "paper_crypto.toml",
            strict=True,
        )
        assert cfg.trader.quote_quality.require_real_quotes is True
        assert cfg.trader.quote_quality.use_touchable_edge is True
