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


def _open_leg(event_ticker="KXBTC-260722EVT", variant="v18", expiry=None, side="yes"):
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


class TestScoreMode:
    def test_print_verdict_reports_continue_on_empty_ledger(self, tmp_path, capsys):
        path = tmp_path / "empty.jsonl"
        print_verdict(path)
        out = capsys.readouterr().out
        assert "CONTINUE" in out or "n=0" in out
