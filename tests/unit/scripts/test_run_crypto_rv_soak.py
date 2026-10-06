"""Tests for scripts/run_crypto_rv_soak.py.

``scripts/`` is deliberately NOT on ``sys.path`` under the full pytest suite,
so the module is loaded by path via importlib. The loader re-exports the
module's public names into this test module's namespace.
"""

# ruff: noqa: F821
from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.domains.crypto.density_v18 import V18Density
from sibyl.trading.crypto_rv_overlay.sampler import SamplerState
from sibyl.trading.crypto_rv_overlay.settlement import OpenLeg


def _load_scripts_module(name: str):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parents[3] / "scripts" / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_soak = _load_scripts_module("run_crypto_rv_soak")
globals().update({k: v for k, v in vars(_soak).items() if not k.startswith("_")})


def _between_market(
    ticker="KXBTC-260722-B64000", floor=63_000.0, cap=65_000.0, bid=40, ask=45, result=None
):
    return {
        "ticker": ticker,
        "event_ticker": "KXBTC-260722EVT",
        "strike_type": "between",
        "floor_strike": floor,
        "cap_strike": cap,
        "yes_bid": bid,
        "yes_ask": ask,
        "quote_age_seconds": 0.5,
        "visible_depth_contracts": 500,
        "result": result,
    }


def _open_leg(
    event_ticker="KXBTC-260722EVT", variant="v18", expiry=None, side="yes", picked_off=False
):
    return OpenLeg(
        contract_id="KXBTC-260722-B64000",
        event_ticker=event_ticker,
        side=side,
        entry_price_cents=45,
        n_contracts=10,
        fee_cents=3,
        density_variant=variant,
        opened_at=datetime(2026, 7, 21, tzinfo=UTC),
        expiry=expiry or datetime(2026, 7, 22, tzinfo=UTC),
        picked_off=picked_off,
    )


class TestSettleExpiredPositions:
    @pytest.mark.asyncio
    async def test_settles_expired_leg_writes_one_row_and_closes(self, tmp_path):
        ledger_path = tmp_path / "events.jsonl"
        state = SamplerState(bankroll_cents=10_000)
        state.mark_open("KXBTC-260722EVT", "v18", _open_leg())

        client = MagicMock()

        async def _get_markets(*, event_ticker):
            return [_between_market(result="yes")]

        client.get_markets = _get_markets

        n_settled = await settle_expired_positions(
            client=client,
            state=state,
            ledger_path=ledger_path,
            now=datetime(2026, 7, 22, 1, tzinfo=UTC),
            now_monotonic=1000.0,
        )
        assert n_settled == 1
        assert state.has_open_position("KXBTC-260722EVT", "v18") is False
        rows = ledger_path.read_text().strip().splitlines()
        assert len(rows) == 1
        import json

        row = json.loads(rows[0])
        assert row["traded"] is True
        assert row["outcome_yes"] is True
        assert row["event_pnl_cents"] is not None

    @pytest.mark.asyncio
    async def test_picked_off_flag_flows_to_the_ledger_row(self, tmp_path):
        # OpenLeg.picked_off must reach the settled SoakEvent row, not the
        # hardcoded picked_off=False the pre-fix code wrote.
        ledger_path = tmp_path / "events.jsonl"
        state = SamplerState(bankroll_cents=10_000)
        state.mark_open("KXBTC-260722EVT", "v18", _open_leg(picked_off=True))

        client = MagicMock()

        async def _get_markets(*, event_ticker):
            return [_between_market(result="yes")]

        client.get_markets = _get_markets

        n_settled = await settle_expired_positions(
            client=client,
            state=state,
            ledger_path=ledger_path,
            now=datetime(2026, 7, 22, 1, tzinfo=UTC),
            now_monotonic=1000.0,
        )
        assert n_settled == 1
        import json

        row = json.loads(ledger_path.read_text().strip())
        assert row["picked_off"] is True

    @pytest.mark.asyncio
    async def test_unresolved_market_is_left_open(self, tmp_path):
        ledger_path = tmp_path / "events.jsonl"
        state = SamplerState(bankroll_cents=10_000)
        state.mark_open("KXBTC-260722EVT", "v18", _open_leg())

        client = MagicMock()

        async def _get_markets(*, event_ticker):
            return [_between_market(result=None)]  # not yet settled on Kalshi's side

        client.get_markets = _get_markets

        n_settled = await settle_expired_positions(
            client=client,
            state=state,
            ledger_path=ledger_path,
            now=datetime(2026, 7, 22, 1, tzinfo=UTC),
            now_monotonic=1000.0,
        )
        assert n_settled == 0
        assert state.has_open_position("KXBTC-260722EVT", "v18") is True

    @pytest.mark.asyncio
    async def test_no_expired_legs_is_a_noop(self, tmp_path):
        ledger_path = tmp_path / "events.jsonl"
        state = SamplerState(bankroll_cents=10_000)
        state.mark_open(
            "KXBTC-260722EVT", "v18", _open_leg(expiry=datetime(2026, 7, 25, tzinfo=UTC))
        )
        client = MagicMock()
        n_settled = await settle_expired_positions(
            client=client,
            state=state,
            ledger_path=ledger_path,
            now=datetime(2026, 7, 22, 1, tzinfo=UTC),
            now_monotonic=1000.0,
        )
        assert n_settled == 0

    @pytest.mark.asyncio
    async def test_cooldown_recorded_in_monotonic_domain_not_wall_clock(self, tmp_path):
        # Regression (Task-9 review, Critical): settle_expired_positions must
        # record the cooldown with the MONOTONIC clock it is later CHECKED in
        # (evaluate_bracket -> CooldownTracker.in_cooldown with loop.time()),
        # NOT wall-clock now.timestamp(). Recording ~1.75e9 epoch seconds while
        # checking against a ~1e3 monotonic clock made in_cooldown read True
        # forever -> the asset froze out of trading for the whole 14-day soak.
        ledger_path = tmp_path / "events.jsonl"
        state = SamplerState(bankroll_cents=10_000)
        # Three BTC yes-legs (distinct events) that all settle NO = adverse,
        # tripping the 3-consecutive-adverse cooldown on the BTC symbol.
        for i in range(3):
            evt = f"KXBTC-260722E{i}"
            state.mark_open(evt, "v18", _open_leg(event_ticker=evt, side="yes"))

        client = MagicMock()

        async def _get_markets(*, event_ticker):
            return [_between_market(result="no")]  # yes-bet settles no -> adverse

        client.get_markets = _get_markets

        mono = 1000.0
        n_settled = await settle_expired_positions(
            client=client,
            state=state,
            ledger_path=ledger_path,
            now=datetime(2026, 7, 22, 1, tzinfo=UTC),
            now_monotonic=mono,
        )
        assert n_settled == 3
        cd = state.cooldown_tracker("BTC")
        # In cooldown just after the 3rd strike, in the SAME monotonic domain...
        assert cd.in_cooldown(mono + 1.0) is True
        # ...but it EXPIRES after cooldown_seconds in that domain -- NOT frozen
        # forever. Under the wall-clock bug _cooldown_until would be ~1.75e9, so
        # this check would still (wrongly) read True.
        assert cd.in_cooldown(mono + 3600.0 + 1.0) is False


class TestEvaluateAndOpenPositions:
    @pytest.mark.asyncio
    async def test_skip_is_logged_immediately_trade_is_not(self, tmp_path):
        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        # Wide spread -> both density variants skip on rule 2 -> both logged now.
        markets_by_event = {"KXBTC-260722EVT": [_between_market(bid=20, ask=60)]}
        asset_ctx = {"BTC": MagicMock(spot=64_500.0, vol=0.60, log_return=0.001)}

        n_opened, n_logged = await evaluate_and_open_positions(
            markets_by_event=markets_by_event,
            asset_of_event={"KXBTC-260722EVT": "BTC"},
            tte_of_event={"KXBTC-260722EVT": 1.0 / 365},
            asset_contexts=asset_ctx,
            v18_density={"BTC": V18Density(loc=0.0, c=0.9, nu=2.5)},
            state=state,
            ledger_path=ledger_path,
            now=datetime(2026, 7, 22, tzinfo=UTC),
            now_monotonic=0.0,
        )
        assert n_opened == 0
        assert n_logged == 2  # both variants skipped, both are complete rows
        rows = ledger_path.read_text().strip().splitlines()
        assert len(rows) == 2

    @pytest.mark.asyncio
    async def test_already_open_position_is_not_re_evaluated(self, tmp_path):
        state = SamplerState(bankroll_cents=10_000)
        state.mark_open("KXBTC-260722EVT", "v18", _open_leg())
        ledger_path = tmp_path / "events.jsonl"
        markets_by_event = {"KXBTC-260722EVT": [_between_market(bid=20, ask=60)]}
        asset_ctx = {"BTC": MagicMock(spot=64_500.0, vol=0.60, log_return=0.001)}

        n_opened, n_logged = await evaluate_and_open_positions(
            markets_by_event=markets_by_event,
            asset_of_event={"KXBTC-260722EVT": "BTC"},
            tte_of_event={"KXBTC-260722EVT": 1.0 / 365},
            asset_contexts=asset_ctx,
            v18_density={"BTC": V18Density(loc=0.0, c=0.9, nu=2.5)},
            state=state,
            ledger_path=ledger_path,
            now=datetime(2026, 7, 22, tzinfo=UTC),
            now_monotonic=0.0,
        )
        # v18 already open -> only lognormal is evaluated (and it skips, wide spread)
        assert n_logged == 1

    @pytest.mark.asyncio
    async def test_sub_contract_stake_is_skipped_not_forced_to_one_contract(
        self, tmp_path, monkeypatch
    ):
        # panel-review fix #1: a decision whose bounded stake is below one whole
        # contract must SKIP (logged sub_contract_size), NOT get force-rounded up
        # to 1 contract (which overran the 0.25x-depth / Kelly cap). Force a
        # should_trade=True with a tiny size_cents < price via a stubbed
        # evaluate_bracket (the daemon re-imports it from the sampler module at
        # call time, so patching the module attribute takes effect).
        import sibyl.trading.crypto_rv_overlay.sampler as sampler_mod
        from sibyl.trading.crypto_rv_overlay.rules import TakerDecision

        def _fake_eval(market, **kw):
            # size_cents=11 with an ask of 45 -> 11 // 45 == 0 contracts -> sub-contract.
            return TakerDecision(
                should_trade=True,
                side="yes",
                reason="all_rules_passed",
                net_edge_cents=13,
                size_cents=11,
            )

        monkeypatch.setattr(sampler_mod, "evaluate_bracket", _fake_eval)

        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        markets_by_event = {"KXBTC-260722EVT": [_between_market(bid=40, ask=45)]}
        asset_ctx = {"BTC": MagicMock(spot=64_500.0, vol=0.60, log_return=0.001)}

        n_opened, n_logged = await evaluate_and_open_positions(
            markets_by_event=markets_by_event,
            asset_of_event={"KXBTC-260722EVT": "BTC"},
            tte_of_event={"KXBTC-260722EVT": 1.0 / 365},
            asset_contexts=asset_ctx,
            v18_density=None,
            state=state,
            ledger_path=ledger_path,
            now=datetime(2026, 7, 22, tzinfo=UTC),
            now_monotonic=0.0,
        )
        import json

        assert n_opened == 0  # nothing forced open
        assert state.has_open_position("KXBTC-260722EVT", "v18") is False
        assert state.has_open_position("KXBTC-260722EVT", "lognormal") is False
        reasons = {json.loads(r)["skip_reason"] for r in ledger_path.read_text().splitlines()}
        assert reasons == {"sub_contract_size"}


def _always_trade_eval(market, **kw):
    """Stub for sampler_mod.evaluate_bracket: always proposes a 10-contract
    yes trade at whatever ask/bid the caller's market dict carries (bid=40,
    ask=45 by default -> price 45, size 450 -> 450 // 45 == 10 contracts,
    comfortably inside the default 500-contract visible depth)."""
    from sibyl.trading.crypto_rv_overlay.rules import TakerDecision

    return TakerDecision(
        should_trade=True,
        side="yes",
        reason="all_rules_passed",
        net_edge_cents=13,
        size_cents=450,
    )


class TestCrossCyclePickoffGuard:
    """The bug this task fixes: propose_fill/confirm_fill were called
    back-to-back in ONE cycle against the SAME quote, so confirm_fill's
    'moved against us' check could never fire and picked_off was structurally
    always False. These tests drive TWO cycles of evaluate_and_open_positions
    against the SAME SamplerState, mirroring how the daemon loop calls it."""

    def _common_kwargs(self, state, ledger_path, event_ticker="KXBTC-260722EVT"):
        return dict(
            asset_of_event={event_ticker: "BTC"},
            tte_of_event={event_ticker: 1.0 / 365},
            asset_contexts={"BTC": MagicMock(spot=64_500.0, vol=0.60, log_return=0.001)},
            v18_density=None,
            state=state,
            ledger_path=ledger_path,
        )

    @pytest.mark.asyncio
    async def test_propose_does_not_open_unchanged_quote_confirms_next_cycle(
        self, tmp_path, monkeypatch
    ):
        import sibyl.trading.crypto_rv_overlay.sampler as sampler_mod

        monkeypatch.setattr(sampler_mod, "evaluate_bracket", _always_trade_eval)

        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        market = _between_market(bid=40, ask=45)
        markets_by_event = {"KXBTC-260722EVT": [market]}
        kwargs = self._common_kwargs(state, ledger_path)

        # Cycle N: proposes for both variants, opens nothing.
        n_opened_1, n_logged_1 = await evaluate_and_open_positions(
            markets_by_event=markets_by_event,
            now=datetime(2026, 7, 22, tzinfo=UTC),
            now_monotonic=0.0,
            **kwargs,
        )
        assert n_opened_1 == 0
        assert n_logged_1 == 0  # no skip -- both variants proposed successfully
        assert state.has_pending_fill("KXBTC-260722EVT", "v18") is True
        assert state.has_open_position("KXBTC-260722EVT", "v18") is False

        # Cycle N+1: SAME quote -> confirms -> opens, picked_off=False.
        n_opened_2, n_logged_2 = await evaluate_and_open_positions(
            markets_by_event=markets_by_event,
            now=datetime(2026, 7, 22, 0, 15, tzinfo=UTC),
            now_monotonic=900.0,
            **kwargs,
        )
        assert n_opened_2 == 2  # both v18 and lognormal pending fills confirm
        assert n_logged_2 == 0
        assert state.has_pending_fill("KXBTC-260722EVT", "v18") is False
        leg = state.open_leg("KXBTC-260722EVT", "v18")
        assert leg is not None
        assert leg.picked_off is False
        assert leg.entry_price_cents == 45
        assert leg.n_contracts == 10

    @pytest.mark.asyncio
    async def test_quote_moved_against_opens_picked_off_and_reaches_the_ledger(
        self, tmp_path, monkeypatch
    ):
        import sibyl.trading.crypto_rv_overlay.sampler as sampler_mod

        monkeypatch.setattr(sampler_mod, "evaluate_bracket", _always_trade_eval)

        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        event_ticker = "KXBTC-260722EVT"
        kwargs = self._common_kwargs(state, ledger_path, event_ticker)

        # Cycle N: propose at ask=45.
        markets_n = {event_ticker: [_between_market(bid=40, ask=45)]}
        await evaluate_and_open_positions(
            markets_by_event=markets_n,
            now=datetime(2026, 7, 22, tzinfo=UTC),
            now_monotonic=0.0,
            **kwargs,
        )
        assert state.has_pending_fill(event_ticker, "v18") is True

        # Cycle N+1: ask moved UP by 3c (against a yes-side taker) -> fills at
        # the moved price, picked_off=True (never silently at the stale 45c).
        now_2 = datetime(2026, 7, 22, 0, 15, tzinfo=UTC)
        markets_n1 = {event_ticker: [_between_market(bid=40, ask=48)]}
        n_opened_2, n_logged_2 = await evaluate_and_open_positions(
            markets_by_event=markets_n1,
            now=now_2,
            now_monotonic=900.0,
            **kwargs,
        )
        assert n_opened_2 == 2
        assert n_logged_2 == 0
        leg = state.open_leg(event_ticker, "v18")
        assert leg is not None
        assert leg.picked_off is True
        assert leg.entry_price_cents == 48  # filled at the MOVED price, not the stale 45c
        assert leg.n_contracts == 10  # unchanged -- sized off the propose-time quote

        # The flag survives through to settlement -- not silently dropped.
        client = MagicMock()

        async def _get_markets(*, event_ticker):
            return [_between_market(bid=40, ask=48, result="yes")]

        client.get_markets = _get_markets

        n_settled = await settle_expired_positions(
            client=client,
            state=state,
            ledger_path=ledger_path,
            now=now_2,  # leg.expiry defaults to its opened_at (no "expiry" key on the fixture)
            now_monotonic=901.0,
        )
        assert n_settled == 2  # both v18 and lognormal legs opened + are past expiry
        import json

        rows = [json.loads(line) for line in ledger_path.read_text().strip().splitlines()]
        settled_rows = [r for r in rows if r["traded"] and r["settled_at"] is not None]
        assert len(settled_rows) == 2
        assert all(r["picked_off"] is True for r in settled_rows)

    @pytest.mark.asyncio
    async def test_crossed_requote_logs_skip_and_opens_nothing(self, tmp_path, monkeypatch):
        import sibyl.trading.crypto_rv_overlay.sampler as sampler_mod

        monkeypatch.setattr(sampler_mod, "evaluate_bracket", _always_trade_eval)

        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        event_ticker = "KXBTC-260722EVT"
        kwargs = self._common_kwargs(state, ledger_path, event_ticker)

        # Cycle N: propose at bid=40/ask=45.
        markets_n = {event_ticker: [_between_market(bid=40, ask=45)]}
        await evaluate_and_open_positions(
            markets_by_event=markets_n,
            now=datetime(2026, 7, 22, tzinfo=UTC),
            now_monotonic=0.0,
            **kwargs,
        )
        assert state.has_pending_fill(event_ticker, "v18") is True

        # Cycle N+1: the requote is CROSSED (ask <= bid) -- a stale/bad
        # snapshot. evaluate_bracket stays stubbed to _always_trade_eval
        # (unlike the pre-fix version of this test, no monkeypatch.undo() is
        # needed): the handled_this_cycle guard suppresses Phase B for this
        # (event, variant) once Phase A has logged fill_crossed_requote, so
        # Phase B's evaluate_bracket is never even called for this bracket --
        # it doesn't matter whether it's stubbed or real.
        markets_n1 = {event_ticker: [_between_market(bid=50, ask=48)]}
        n_opened_2, n_logged_2 = await evaluate_and_open_positions(
            markets_by_event=markets_n1,
            now=datetime(2026, 7, 22, 0, 15, tzinfo=UTC),
            now_monotonic=900.0,
            **kwargs,
        )
        assert n_opened_2 == 0
        assert state.has_open_position(event_ticker, "v18") is False
        assert state.has_pending_fill(event_ticker, "v18") is False  # always cleared

        import json

        rows = [json.loads(r) for r in ledger_path.read_text().splitlines()]
        # Cycle N proposed successfully for both variants -> no rows logged
        # yet. Cycle N+1's crossed requote must produce EXACTLY ONE skip row
        # per (event, variant) -- the Phase-A fill_crossed_requote row -- not
        # a second Phase-B row for the same bracket-cycle (the double-log bug
        # this fix closes, which would have broken the soak's paired stats).
        assert len(rows) == 2  # one row per density variant, no double-log
        assert n_logged_2 == 2
        v18_rows = [r for r in rows if r["density_variant"] == "v18"]
        assert len(v18_rows) == 1
        assert v18_rows[0]["skip_reason"] == "fill_crossed_requote"
        lognormal_rows = [r for r in rows if r["density_variant"] == "lognormal"]
        assert len(lognormal_rows) == 1
        assert lognormal_rows[0]["skip_reason"] == "fill_crossed_requote"

    @pytest.mark.asyncio
    async def test_two_brackets_same_event_variant_produce_at_most_one_pending(
        self, tmp_path, monkeypatch
    ):
        import sibyl.trading.crypto_rv_overlay.sampler as sampler_mod

        monkeypatch.setattr(sampler_mod, "evaluate_bracket", _always_trade_eval)

        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        event_ticker = "KXBTC-260722EVT"
        market_1 = _between_market(ticker="KXBTC-260722-B64000", bid=40, ask=45)
        market_2 = _between_market(ticker="KXBTC-260722-B65000", bid=40, ask=45)
        markets_by_event = {event_ticker: [market_1, market_2]}
        kwargs = self._common_kwargs(state, ledger_path, event_ticker)

        n_opened, n_logged = await evaluate_and_open_positions(
            markets_by_event=markets_by_event,
            now=datetime(2026, 7, 22, tzinfo=UTC),
            now_monotonic=0.0,
            **kwargs,
        )
        assert n_opened == 0
        assert n_logged == 0  # the second bracket's skip is silent (mirrors "already_open")

        items = dict(state.pending_items())
        # Exactly one pending fill per density variant -- the second bracket
        # did not get its own proposal once the first claimed the slot.
        assert set(items.keys()) == {(event_ticker, "v18"), (event_ticker, "lognormal")}
        assert items[(event_ticker, "v18")].contract_id == "KXBTC-260722-B64000"
        assert items[(event_ticker, "lognormal")].contract_id == "KXBTC-260722-B64000"


class TestOpenLegFeeAccrual:
    """The fee booked onto an OpenLeg at fill time. ADR-027: Kalshi's taker fee
    is ``ceil(0.07·C·P·(1−P))`` on the ORDER aggregate. ``round()`` per contract
    booked EXACTLY 0c across the cheap-tail band, so a soak leg opened at 5c
    settled as if the venue had charged nothing.
    """

    _common_kwargs = TestCrossCyclePickoffGuard._common_kwargs

    @pytest.mark.asyncio
    async def test_cheap_tail_leg_is_charged_a_real_fee(self, tmp_path, monkeypatch):
        import sibyl.trading.crypto_rv_overlay.sampler as sampler_mod

        monkeypatch.setattr(sampler_mod, "evaluate_bracket", _always_trade_eval)

        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        # 5c ask -> 450c stake // 5 = 90 contracts (inside the 500 depth).
        markets = {"KXBTC-260722EVT": [_between_market(bid=3, ask=5)]}
        kwargs = self._common_kwargs(state, ledger_path)

        await evaluate_and_open_positions(
            markets_by_event=markets,
            now=datetime(2026, 7, 22, tzinfo=UTC),
            now_monotonic=0.0,
            **kwargs,
        )
        n_opened, _ = await evaluate_and_open_positions(
            markets_by_event=markets,
            now=datetime(2026, 7, 22, 0, 15, tzinfo=UTC),
            now_monotonic=900.0,
            **kwargs,
        )
        assert n_opened == 2
        leg = state.open_leg("KXBTC-260722EVT", "v18")
        assert leg is not None
        assert leg.entry_price_cents == 5
        assert leg.n_contracts == 90
        # ceil(7 * 90 * 5 * 95 / 10_000) = ceil(29.925) = 30c.
        # round(0.3325) * 90 booked 0c — a 90-contract order for free.
        assert leg.fee_cents == 30

    @pytest.mark.asyncio
    async def test_fee_uses_the_canonical_aggregate_ceiling(self, tmp_path, monkeypatch):
        """Not a per-contract ceiling either: 45c × 10 is 22c, not 10c × 10."""
        import sibyl.trading.crypto_rv_overlay.sampler as sampler_mod
        from sibyl.learning.alpha_event_ledger import kalshi_fee_cents

        monkeypatch.setattr(sampler_mod, "evaluate_bracket", _always_trade_eval)

        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        markets = {"KXBTC-260722EVT": [_between_market(bid=40, ask=45)]}
        kwargs = self._common_kwargs(state, ledger_path)

        await evaluate_and_open_positions(
            markets_by_event=markets,
            now=datetime(2026, 7, 22, tzinfo=UTC),
            now_monotonic=0.0,
            **kwargs,
        )
        await evaluate_and_open_positions(
            markets_by_event=markets,
            now=datetime(2026, 7, 22, 0, 15, tzinfo=UTC),
            now_monotonic=900.0,
            **kwargs,
        )
        leg = state.open_leg("KXBTC-260722EVT", "v18")
        assert leg is not None
        assert leg.fee_cents == kalshi_fee_cents(leg.entry_price_cents, leg.n_contracts) == 18


class TestScoreMode:
    def test_print_verdict_reports_continue_on_empty_ledger(self, tmp_path, capsys):
        path = tmp_path / "empty.jsonl"
        print_verdict(path)
        out = capsys.readouterr().out
        assert "CONTINUE" in out or "n=0" in out


# ── Spot wiring: the frozen-spot defect ───────────────────────


def _hourly_frame(n=60, *, end=None):
    """Hourly OHLCV frame whose LAST bar timestamp is ``end`` (default now)."""
    import pandas as pd

    end = end or datetime.now(UTC)
    dates = pd.date_range(end=pd.Timestamp(end), periods=n, freq="h", tz=UTC)
    return pd.DataFrame(
        {
            "timestamp": dates,
            "open": [60000.0 + i for i in range(n)],
            "high": [60100.0 + i for i in range(n)],
            "low": [59900.0 + i for i in range(n)],
            "close": [60050.0 + i * 3 for i in range(n)],
            "volume": [10.0] * n,
        }
    )


def _price_service_with(frame):
    """A REAL CryptoPriceService over a mock store, so the staleness assertion
    exercised here is the production one, not a stub."""
    from sibyl.domains.crypto.data.price_service import CryptoPriceService

    store = MagicMock()
    store.load.return_value = frame
    return CryptoPriceService(store, interval="1h")


def _empty_client():
    """Kalshi client double with no live events — isolates the spot half of
    ``_discover_and_snapshot``."""
    client = MagicMock()

    async def _events(**_kw):
        return []

    async def _markets(**_kw):
        return []

    client.get_events = _events
    client.get_markets = _markets
    return client


class TestSkipInstrumentationWiring:
    """Panel of #1791: the decision→ledger pass-through is the part a dropped
    kwarg silently breaks — pin it end-to-end through the REAL cycle."""

    @pytest.mark.asyncio
    async def test_spread_skip_row_carries_the_spread(self, tmp_path):
        import json

        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        market = _between_market(bid=20, ask=60)  # spread 40, outside [2,8]

        await evaluate_and_open_positions(
            markets_by_event={"KXBTC-260722EVT": [market]},
            asset_of_event={"KXBTC-260722EVT": "BTC"},
            tte_of_event={"KXBTC-260722EVT": 1.0 / 365},
            asset_contexts={"BTC": MagicMock(spot=64_500.0, vol=0.30, log_return=0.001)},
            v18_density=None,
            state=state,
            ledger_path=ledger_path,
            now=datetime(2026, 7, 22, tzinfo=UTC),
            now_monotonic=0.0,
        )
        rows = [json.loads(x) for x in ledger_path.read_text().strip().splitlines()]
        assert rows, "expected skip rows"
        for r in rows:
            assert r["skip_reason"] == "spread_out_of_band"
            assert r["spread_cents"] == 40
            # 2026-08-14: spread skips now ALSO carry the would-be fee-netted
            # edge (computed by the same helper as the live path) — the band
            # decision needs the divergence distribution of the books the
            # spread band excludes. A would-be side exists for this market, so
            # the edge must be recorded, not None.
            assert isinstance(r["net_edge_cents"], int)


class TestSoakSpotWiring:
    """``CryptoPriceService(CryptoDataStore())`` — no fetcher, no interval —
    loaded ONE daily bar at startup and replayed it for the daemon's whole
    lifetime, so ``log_return`` (the JumpZTracker/AsStateTracker input) was a
    constant and hourly brackets were priced off a mid-day partial daily bar."""

    def test_price_service_is_built_with_a_fetcher_and_the_hourly_interval(self):
        svc = _soak._build_price_service()

        assert svc._fetcher is not None, "no fetcher ⇒ refresh() can never ingest a new bar"
        assert svc._interval == "1h", "hourly Kalshi brackets must not be priced off 1d bars"

    @pytest.mark.asyncio
    async def test_fresh_spot_produces_an_asset_context(self):
        svc = _price_service_with(_hourly_frame())

        _, _, _, contexts = await _soak._discover_and_snapshot(_empty_client(), svc)

        assert "BTC" in contexts
        assert contexts["BTC"].spot > 0

    @pytest.mark.asyncio
    async def test_stale_spot_abstains_instead_of_pricing_brackets(self):
        from datetime import timedelta

        svc = _price_service_with(_hourly_frame(end=datetime.now(UTC) - timedelta(hours=20)))

        _, _, _, contexts = await _soak._discover_and_snapshot(_empty_client(), svc)

        assert contexts == {}, "a 20h-old bar must abstain, not serve a stale spot"

    @pytest.mark.asyncio
    async def test_frozen_store_goes_stale_across_cycles(self):
        """The defect's signature: a store that never gains a bar serves the
        SAME spot every cycle. Once it ages past the tolerance the soak must
        stop trading on it rather than replay a constant forever."""
        from datetime import timedelta

        svc = _price_service_with(_hourly_frame(end=datetime.now(UTC) - timedelta(minutes=30)))

        _, _, _, first = await _soak._discover_and_snapshot(_empty_client(), svc)
        assert "BTC" in first

        # Cycle N+1, hours later: store still frozen on the same trailing bar.
        svc._store.load.return_value = _hourly_frame(end=datetime.now(UTC) - timedelta(hours=10))
        svc._cache.clear()

        _, _, _, later = await _soak._discover_and_snapshot(_empty_client(), svc)
        assert later == {}


def _rows(ledger_path):
    import json

    if not ledger_path.exists():
        return []
    return [json.loads(x) for x in ledger_path.read_text().strip().splitlines() if x]


class TestDepthProducer:
    """WS-1d pre-step (2026-08-06): ``visible_depth_contracts`` had NO producer —
    Kalshi's get_markets never returns it, so the sizing rule's default-0 zeroed
    the depth cap and every gate-clearing event died at zero_size_after_bounds
    (12,017 of 2,575,692 ledger rows; traded=0 for the soak's whole life). These
    tests drive the REAL 8-rule chain on a production-shaped market dict (no
    depth key) and prove the lazy, memoized, price-coherent, per-side orderbook
    producer closes the round trip without biasing the paired comparison."""

    def _production_market(self):
        # Tuned so the real chain reaches Rule 7: spread 5 ∈ [2,8], lognormal
        # (vol=0.30, tte=1d) band prob ≈ 62¢ vs mid 42.5 → side YES @45, net
        # edge ≈ 15¢ ≥ max(6, 1.5×5). NO visible_depth_contracts key — the
        # production shape straight off client.get_markets.
        m = _between_market(bid=40, ask=45)
        del m["visible_depth_contracts"]
        return m

    def _kwargs(self, state, ledger_path, event_ticker="KXBTC-260722EVT"):
        return dict(
            asset_of_event={event_ticker: "BTC"},
            tte_of_event={event_ticker: 1.0 / 365},
            asset_contexts={"BTC": MagicMock(spot=64_500.0, vol=0.30, log_return=0.001)},
            v18_density=None,
            state=state,
            ledger_path=ledger_path,
            now=datetime(2026, 7, 22, tzinfo=UTC),
            now_monotonic=0.0,
        )

    def _client_with_book(self, *, bid=(40, 300), ask=(45, 500), calls=None):
        from sibyl.markets.base import OrderBook, OrderBookLevel

        client = MagicMock()

        async def _get_orderbook(ticker):
            if calls is not None:
                calls.append(ticker)
            return OrderBook(
                contract_id=ticker,
                yes_bids=[OrderBookLevel(price_cents=bid[0], quantity=bid[1])],
                yes_asks=[OrderBookLevel(price_cents=ask[0], quantity=ask[1])],
            )

        client.get_orderbook = _get_orderbook
        return client

    @pytest.mark.asyncio
    async def test_missing_depth_producer_fetches_orderbook_and_trades(self, tmp_path):
        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        market = self._production_market()
        calls: list[str] = []
        client = self._client_with_book(calls=calls)

        n_opened, n_logged = await evaluate_and_open_positions(
            markets_by_event={"KXBTC-260722EVT": [market]},
            client=client,
            **self._kwargs(state, ledger_path),
        )

        # The round trip: zero_size → snapshot fetch → re-evaluate → propose.
        assert state.has_pending_fill("KXBTC-260722EVT", "v18") is True
        assert state.has_pending_fill("KXBTC-260722EVT", "lognormal") is True
        assert n_logged == 0  # no skip rows — both variants proposed
        # One fetch total: the per-cycle memo serves both variants.
        assert calls == [market["ticker"]]
        # The SHARED dict is never mutated — per-side depth rides a copy, so a
        # variant choosing the other side can never inherit this side's depth.
        assert "visible_depth_contracts" not in market

    @pytest.mark.asyncio
    async def test_opposite_side_variants_get_their_own_sides_depth(self, tmp_path, monkeypatch):
        """Panel (gemini CRITICAL / openai MAJOR): when the two densities pick
        OPPOSITE sides, each must size against ITS side's touch — ask depth for
        the YES taker, bid depth for the NO taker — never a side-blind cache."""
        import sibyl.trading.crypto_rv_overlay.sampler as sampler_mod

        seen_depths: dict[str, int] = {}

        def _side_split_eval(market, *, density_variant, **kw):
            depth = market.get("visible_depth_contracts")
            side = "yes" if density_variant == "v18" else "no"
            if depth is None:
                return sampler_mod.TakerDecision(
                    should_trade=False, side=side, reason="zero_size_after_bounds"
                )
            seen_depths[density_variant] = depth
            # Stop here — the depth routing is the unit under test.
            return sampler_mod.TakerDecision(
                should_trade=False, side=side, reason="edge_below_threshold"
            )

        monkeypatch.setattr(sampler_mod, "evaluate_bracket", _side_split_eval)

        state = SamplerState(bankroll_cents=10_000)
        market = self._production_market()
        calls: list[str] = []
        client = self._client_with_book(bid=(40, 2), ask=(45, 500), calls=calls)

        await evaluate_and_open_positions(
            markets_by_event={"KXBTC-260722EVT": [market]},
            client=client,
            **self._kwargs(state, tmp_path / "events.jsonl"),
        )

        assert seen_depths == {"v18": 500, "lognormal": 2}
        assert calls == [market["ticker"]]  # one snapshot serves both sides

    @pytest.mark.asyncio
    async def test_orderbook_failure_is_memoized_and_durably_distinct(self, tmp_path):
        """Panel: a transient outage must hit BOTH variants identically (the
        memo caches the failure — no second-variant retry), and the ledger row
        must say orderbook_unavailable, not masquerade as zero liquidity."""
        import json

        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        market = self._production_market()
        client = MagicMock()
        boom_calls: list[str] = []

        async def _boom(ticker):
            boom_calls.append(ticker)
            raise RuntimeError("kalshi down")

        client.get_orderbook = _boom

        n_opened, n_logged = await evaluate_and_open_positions(
            markets_by_event={"KXBTC-260722EVT": [market]},
            client=client,
            **self._kwargs(state, ledger_path),
        )

        assert n_opened == 0
        assert n_logged == 2
        rows = [json.loads(x) for x in ledger_path.read_text().strip().splitlines()]
        assert {r["skip_reason"] for r in rows} == {"orderbook_unavailable"}
        assert boom_calls == [market["ticker"]]  # failure memoized — ONE attempt
        assert "visible_depth_contracts" not in market

    @pytest.mark.asyncio
    async def test_moved_touch_price_refuses_the_depth(self, tmp_path):
        """Panel (openai MAJOR): depth at a price the book has moved away from
        does not exist at the price we size at — refuse, distinctly."""
        import json

        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        market = self._production_market()
        # Book's best ask moved to 55; the evaluated quote says 45.
        client = self._client_with_book(bid=(40, 300), ask=(55, 500))

        n_opened, n_logged = await evaluate_and_open_positions(
            markets_by_event={"KXBTC-260722EVT": [market]},
            client=client,
            **self._kwargs(state, ledger_path),
        )

        assert n_opened == 0
        rows = [json.loads(x) for x in ledger_path.read_text().strip().splitlines()]
        # #2473 PR-1 P2: no listing compare; the decision is re-made at the book's 55c
        # touch, and refused there.
        reasons = {r["skip_reason"] for r in rows}
        assert reasons and "touch_price_moved" not in reasons
        assert state.has_pending_fill("KXBTC-260722EVT", "lognormal") is False

    async def _two_cycles(self, tmp_path, *, market, book_n, book_n1, market_n1=None, fetches=None):
        """Cycle N proposes and cycle N+1 confirms, on ONE state, each against its book
        (REAL parser, orderbook_fp); `book_n1=None` makes the cycle-N+1 fetch fail, and
        `book_n1="unreadable"` returns a book whose levels cannot be read. `fetches`, if
        given, collects (cycle, ticker) for every book fetch."""
        from types import SimpleNamespace

        from sibyl.exchanges.kalshi.schemas import parse_orderbook

        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        current: dict = {"body": book_n, "cycle": "N"}
        client = MagicMock()

        async def _get_orderbook(ticker):
            if fetches is not None:
                fetches.append((current["cycle"], ticker))
            if current["body"] is None:
                raise RuntimeError("venue unavailable")
            if current["body"] == "unreadable":
                return SimpleNamespace(yes_bids=[object()], yes_asks=[object()])
            return parse_orderbook(current["body"], ticker)

        client.get_orderbook = _get_orderbook
        kwargs = self._kwargs(state, ledger_path)
        kwargs.pop("now"), kwargs.pop("now_monotonic")
        await evaluate_and_open_positions(
            markets_by_event={"KXBTC-260722EVT": [dict(market)]},
            client=client,
            now=datetime(2026, 7, 22, tzinfo=UTC),
            now_monotonic=0.0,
            **kwargs,
        )
        pending = state.pending_fill("KXBTC-260722EVT", "lognormal")
        current["body"], current["cycle"] = book_n1, "N+1"
        await evaluate_and_open_positions(
            markets_by_event={"KXBTC-260722EVT": [dict(market_n1 or market)]},
            client=client,
            now=datetime(2026, 7, 22, 0, 15, tzinfo=UTC),
            now_monotonic=900.0,
            **kwargs,
        )
        return state, pending, _rows(ledger_path)

    @staticmethod
    def _book(yes_bid: str, no_bid: str) -> dict:
        return {
            "orderbook_fp": {
                "yes_dollars": [[yes_bid, "300.00"]],
                "no_dollars": [[no_bid, "500.00"]],
            }
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("listing_ask", "no_bid", "entry"),
        [(56, "0.4300", 57), (57, "0.4200", 58), (57, "0.4250", 58)],  # 57, 58, sub-cent 57.5
    )
    async def test_a_yes_fill_proposed_and_confirmed_on_the_book_records_the_books_price(
        self, tmp_path, listing_ask, no_bid, entry
    ):
        """#2473 F1: the listing reads 57/58 one cent low; Phase B proposes at the book and
        Phase A confirms at the SAME book, so an unchanged touch fills at the book's price
        with no invented pickoff."""
        market = self._band_market(
            bid=listing_ask - 5, ask=listing_ask, floor=58_000.0, cap=71_000.0
        )
        book = self._book(f"{(listing_ask - 5) / 100:.4f}", no_bid)
        state, pending, _ = await self._two_cycles(
            tmp_path, market=market, book_n=book, book_n1=book
        )
        assert pending is not None and pending.quote_price_cents == entry
        leg = state.open_leg("KXBTC-260722EVT", "lognormal")
        assert leg is not None and (leg.entry_price_cents, leg.picked_off) == (entry, False)

    @pytest.mark.asyncio
    async def test_a_cycle_fetches_each_book_once_phase_a_included(self, tmp_path):
        """Phase A's requote goes into the cycle's memo, so every read of a ticker in one
        cycle (each variant's confirmation, any Phase B re-read) prices from ONE snapshot."""
        market = self._band_market(bid=51, ask=56, floor=58_000.0, cap=71_000.0)
        book = self._book("0.5100", "0.4400")
        fetches: list = []
        _, pending, _ = await self._two_cycles(
            tmp_path, market=market, book_n=book, book_n1=book, fetches=fetches
        )
        assert pending is not None
        n1 = [t for cycle, t in fetches if cycle == "N+1"]
        assert n1 == [pending.contract_id]

    @pytest.mark.asyncio
    async def test_a_listing_that_moved_while_the_book_did_not_is_no_pickoff(self, tmp_path):
        """The false pickoff: the listing's next-cycle quote moved 3c against us while the
        book's touch stayed put. Confirming on the listing would book a pickoff at 60."""
        market = self._band_market(bid=52, ask=56, floor=58_000.0, cap=71_000.0)
        moved_listing = self._band_market(bid=52, ask=60, floor=58_000.0, cap=71_000.0)
        book = self._book("0.5200", "0.4300")  # ask 57 both cycles
        state, _, _ = await self._two_cycles(
            tmp_path, market=market, book_n=book, book_n1=book, market_n1=moved_listing
        )
        leg = state.open_leg("KXBTC-260722EVT", "lognormal")
        assert leg is not None and (leg.entry_price_cents, leg.picked_off) == (57, False)

    @pytest.mark.asyncio
    async def test_a_yes_touch_that_moves_against_us_is_a_pickoff_at_the_books_price(
        self, tmp_path
    ):
        market = self._band_market(bid=52, ask=56, floor=58_000.0, cap=71_000.0)
        state, _, _ = await self._two_cycles(
            tmp_path,
            market=market,
            book_n=self._book("0.5200", "0.4300"),  # ask 57
            book_n1=self._book("0.5200", "0.4100"),  # ask 59
        )
        leg = state.open_leg("KXBTC-260722EVT", "lognormal")
        assert leg is not None and (leg.entry_price_cents, leg.picked_off) == (59, True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("yes_bid_n1", "entry", "picked"), [("0.5700", 43, False), ("0.5500", 45, True)]
    )
    async def test_a_no_fill_confirms_on_the_books_bid(self, tmp_path, yes_bid_n1, entry, picked):
        # NO pays 100 - yes_bid. Listing bid 56 (the legacy read of 0.5700); the book's is 57.
        market = self._band_market(bid=56, ask=61, floor=70_000.0, cap=72_000.0)
        state, pending, _ = await self._two_cycles(
            tmp_path,
            market=market,
            book_n=self._book("0.5700", "0.3900"),
            book_n1=self._book(yes_bid_n1, "0.3900"),
        )
        assert pending is not None and pending.quote_price_cents == 43
        leg = state.open_leg("KXBTC-260722EVT", "lognormal")
        assert leg is not None and (leg.entry_price_cents, leg.picked_off) == (entry, picked)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("book_n1", "reason"),
        [
            (None, "pending_touch_unavailable"),
            ("unreadable", "pending_touch_schema_invalid"),
            (
                {"orderbook_fp": {"yes_dollars": [], "no_dollars": [["0.4300", "500.00"]]}},
                "pending_one_sided_touch",
            ),
        ],
    )
    async def test_phase_a_never_confirms_without_a_two_sided_book(self, tmp_path, book_n1, reason):
        market = self._band_market(bid=52, ask=56, floor=58_000.0, cap=71_000.0)
        state, pending, rows = await self._two_cycles(
            tmp_path, market=market, book_n=self._book("0.5200", "0.4300"), book_n1=book_n1
        )
        assert pending is not None
        assert state.open_leg("KXBTC-260722EVT", "lognormal") is None
        assert reason in {r["skip_reason"] for r in rows}
        # The skip row is the bracket-cycle's record and the proposal is DROPPED (Phase A
        # clears it whatever the outcome): never carried into a later cycle, where it would
        # be confirmed against a book from another time.
        assert state.pending_fill("KXBTC-260722EVT", "lognormal") is None

    async def _run_with_venue_book(self, tmp_path, *, market, yes_dollars, no_dollars):
        """One cycle where the book comes from the REAL parser (orderbook_fp)."""
        from sibyl.exchanges.kalshi.schemas import parse_orderbook

        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        body = {"orderbook_fp": {"yes_dollars": yes_dollars, "no_dollars": no_dollars}}
        client = MagicMock()

        async def _get_orderbook(ticker):
            return parse_orderbook(body, ticker)

        client.get_orderbook = _get_orderbook
        await evaluate_and_open_positions(
            markets_by_event={"KXBTC-260722EVT": [market]},
            client=client,
            **self._kwargs(state, ledger_path),
        )
        rows = _rows(ledger_path)
        return state, rows

    def _band_market(self, *, bid, ask, half_width=None, floor=None, cap=None):
        m = self._production_market()
        m["yes_bid"], m["yes_ask"] = bid, ask
        if half_width is not None:
            m["floor_strike"], m["cap_strike"] = 64_500.0 - half_width, 64_500.0 + half_width
        else:
            m["floor_strike"], m["cap_strike"] = floor, cap
        return m

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("listing", "book"), [(28, 29), (56, 57)])
    async def test_a_near_miss_is_priced_at_the_books_touch_not_the_listings(
        self, tmp_path, listing, book
    ):
        """#2473 PR-1 P2: the listing keeps a legacy conversion (it reads 29/57 as 28/56),
        so the decision is re-made at the BOOK's touch, and the fill is priced there."""
        market = self._band_market(bid=listing - 5, ask=listing, floor=58_000.0, cap=71_000.0)
        state, rows = await self._run_with_venue_book(
            tmp_path,
            market=market,
            yes_dollars=[[f"{(listing - 5) / 100:.4f}", "300.00"]],
            no_dollars=[[f"{(100 - book) / 100:.4f}", "500.00"]],
        )
        pending = state.pending_fill("KXBTC-260722EVT", "lognormal")
        assert pending is not None and pending.quote_price_cents == book
        assert "touch_price_moved" not in {r["skip_reason"] for r in rows}

    @pytest.mark.asyncio
    async def test_a_no_taker_is_priced_at_the_books_bid(self, tmp_path):
        # NO pays 100 - yes_bid: listing bid 72 (NO 28), book bid 71 (NO 29).
        market = self._band_market(bid=72, ask=77, half_width=100.0)
        state, _ = await self._run_with_venue_book(
            tmp_path,
            market=market,
            yes_dollars=[["0.7100", "300.00"]],
            no_dollars=[["0.2300", "500.00"]],
        )
        pending = state.pending_fill("KXBTC-260722EVT", "lognormal")
        assert pending is not None and str(getattr(pending.side, "value", pending.side)) == "no"
        assert pending.quote_price_cents == 29

    @pytest.mark.asyncio
    async def test_a_one_cent_adverse_touch_is_refused_when_the_edge_no_longer_clears(
        self, tmp_path
    ):
        """At this band the edge clears at the listing's 56 and not at the book's 57: the
        re-made decision refuses. (At 28/29 no band straddles the threshold: below about 30c
        the rule chain's edge is large or not more confident than the market.)"""
        market = self._band_market(bid=51, ask=56, half_width=975.0)
        state, rows = await self._run_with_venue_book(
            tmp_path,
            market=market,
            yes_dollars=[["0.5100", "300.00"]],
            no_dollars=[["0.4300", "500.00"]],
        )
        assert state.pending_fill("KXBTC-260722EVT", "lognormal") is None
        assert "edge_below_threshold" in {r["skip_reason"] for r in rows}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("no_bid", "proposed"), [("0.4400", 56), ("0.4390", None)])
    async def test_a_sub_cent_touch_is_refused_at_the_cent_it_rounds_up_to(
        self, tmp_path, no_bid, proposed
    ):
        """Same band: the edge clears at 56 and not at 57. NO 0.4390 is a YES ask of 0.5610,
        which the book prices at 57 (half up would say 56 and trade): refused."""
        market = self._band_market(bid=51, ask=56, half_width=975.0)
        state, rows = await self._run_with_venue_book(
            tmp_path,
            market=market,
            yes_dollars=[["0.5100", "300.00"]],
            no_dollars=[[no_bid, "500.00"]],
        )
        pending = state.pending_fill("KXBTC-260722EVT", "lognormal")
        assert (pending and pending.quote_price_cents) == proposed
        if proposed is None:
            assert "edge_below_threshold" in {r["skip_reason"] for r in rows}

    @pytest.mark.asyncio
    async def test_a_sub_cent_touch_is_priced_by_the_books_conservative_rounding(self, tmp_path):
        # NO 0.7150 is YES ask 0.2850, which the book rounds UP to 29 (never better than the venue).
        market = self._band_market(bid=23, ask=28, floor=58_000.0, cap=71_000.0)
        state, _ = await self._run_with_venue_book(
            tmp_path,
            market=market,
            yes_dollars=[["0.2350", "300.00"]],
            no_dollars=[["0.7150", "500.00"]],
        )
        pending = state.pending_fill("KXBTC-260722EVT", "lognormal")
        assert pending is not None
        assert (pending.quote_bid_cents, pending.quote_price_cents) == (23, 29)

    @pytest.mark.asyncio
    async def test_a_one_sided_touch_is_skipped_with_its_own_reason(self, tmp_path):
        market = self._band_market(bid=23, ask=28, floor=58_000.0, cap=71_000.0)
        state, rows = await self._run_with_venue_book(
            tmp_path, market=market, yes_dollars=[], no_dollars=[["0.7100", "500.00"]]
        )
        assert state.pending_fill("KXBTC-260722EVT", "lognormal") is None
        assert "one_sided_touch" in {r["skip_reason"] for r in rows}

    @pytest.mark.asyncio
    async def test_empty_touch_is_durably_distinct(self, tmp_path):
        import json

        from sibyl.markets.base import OrderBook

        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        market = self._production_market()
        client = MagicMock()

        async def _empty(ticker):
            return OrderBook(contract_id=ticker)

        client.get_orderbook = _empty

        await evaluate_and_open_positions(
            markets_by_event={"KXBTC-260722EVT": [market]},
            client=client,
            **self._kwargs(state, ledger_path),
        )
        rows = [json.loads(x) for x in ledger_path.read_text().strip().splitlines()]
        assert {r["skip_reason"] for r in rows} == {"empty_touch_depth"}

    @pytest.mark.asyncio
    async def test_no_client_keeps_prior_behavior(self, tmp_path):
        import json

        state = SamplerState(bankroll_cents=10_000)
        ledger_path = tmp_path / "events.jsonl"
        market = self._production_market()

        n_opened, n_logged = await evaluate_and_open_positions(
            markets_by_event={"KXBTC-260722EVT": [market]},
            **self._kwargs(state, ledger_path),
        )

        assert n_opened == 0 and n_logged == 2
        rows = [json.loads(x) for x in ledger_path.read_text().strip().splitlines()]
        assert {r["skip_reason"] for r in rows} == {"zero_size_after_bounds"}

    @pytest.mark.asyncio
    async def test_touch_snapshot_shape(self):
        # Both levels from one fetch; empty book → (None, None); error → None.
        from sibyl.markets.base import OrderBook

        client = self._client_with_book(bid=(40, 222), ask=(45, 111))
        assert await _soak._touch_snapshot(client, "T") == ((40, 222), (45, 111))

        empty = MagicMock()

        async def _empty_book(ticker):
            return OrderBook(contract_id=ticker)

        empty.get_orderbook = _empty_book
        assert await _soak._touch_snapshot(empty, "T") == (None, None)

        boom = MagicMock()

        async def _boom(ticker):
            raise RuntimeError("down")

        boom.get_orderbook = _boom
        # Transport failure and schema breakage are DISTINCT durable outcomes
        # (panel backfill): an API regression must not read as a transient outage.
        assert await _soak._touch_snapshot(boom, "T") == _soak._SNAP_UNAVAILABLE

        schema = MagicMock()

        class _BadLevel:
            price_cents = None  # int(None) → parse failure, fetch succeeded
            quantity = 5

        class _BadBook:
            yes_bids = [_BadLevel()]
            yes_asks = [_BadLevel()]

        async def _bad_book(ticker):
            return _BadBook()

        schema.get_orderbook = _bad_book
        assert await _soak._touch_snapshot(schema, "T") == _soak._SNAP_SCHEMA_INVALID
