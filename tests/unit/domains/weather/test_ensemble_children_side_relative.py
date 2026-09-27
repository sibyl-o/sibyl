"""#2165: every weather-ensemble child emits a SIDE-RELATIVE model_prob.

The bus contract (SettlementEvent.prob_yes) and SignalEnsembleStrategy both read a Signal's
model_prob as the probability of the side it trades, flipping a side="no" value back to
P(YES). cycle_sniper, hrrr_override, pair_trader and precip_timing emitted P(YES) with side
NO, so prob_yes flipped it the wrong way: every NO bet they won scored as a confident miss.
gmk (2026-09-27): 1,521 of the ensemble book's 1,537 NO buys since 09-20 printed P(YES) below
50%, and its signal-correlation monitor paged r=-0.397 (n=20, 09-26 09:46 EDT).

Each child is driven through its real on_market_data, twice over through
SignalEnsembleStrategy (a strict majority of two), and the settlement live_trader would
publish is built from the combined signal. Its prob_yes must be the P(YES) the child traded
on: the model_prob it handed to touchable_entry, recorded there.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import re
from datetime import UTC, datetime
from typing import Any

import pytest

from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.markets.base import Side
from sibyl.trading.signal_ensemble import SignalEnsembleStrategy

from . import test_cycle_sniper as tcs
from . import test_hrrr_override as tho
from . import test_pair_trader as tpt
from . import test_precip_timing as tpp


def _cycle_sniper(p: float, sell: bool) -> tuple[Any, str, Any]:  # noqa: ARG001
    from sibyl.domains.weather.cycle_sniper import CycleSniperConfig, CycleSniperStrategy

    s = CycleSniperStrategy(
        config=CycleSniperConfig(bankroll_cents=100_000), registry=tcs._make_registry(prob=p)
    )
    s._last_refresh = datetime.now(UTC)
    return s, "KXHIGH-26JAN15-CHI-T035", tcs._make_market_data(50, 54)


def _hrrr(p: float, sell: bool) -> tuple[Any, str, Any]:
    from sibyl.domains.weather.hrrr_override import HRRROverrideConfig, HRRROverrideStrategy

    hrrr_high = 28.0 if sell else 42.0
    registry = tho._make_registry(prob=p, lead_days=1, hrrr_high=hrrr_high, gfs_high=35.0)
    s = HRRROverrideStrategy(config=HRRROverrideConfig(bankroll_cents=100_000), registry=registry)
    return s, "KXHIGH-26JAN15-CHI-T035", tho._make_market_data(50, 54)


def _pair(p: float, sell: bool) -> tuple[Any, str, Any]:
    from sibyl.domains.weather.pair_trader import CrossCityPairConfig, CrossCityPairTrader

    s = CrossCityPairTrader(
        config=CrossCityPairConfig(bankroll_cents=100_000), registry=tpt._make_registry(prob=p)
    )
    s.update_shifts({"CHI": -7.0 if sell else 7.0, "DTW": 0.0}, target_date="2026-01-15")
    return s, "KXHIGH-26JAN15-DTW-T030", tpt._make_market_data(50, 54)


def _precip(p: float, sell: bool) -> tuple[Any, str, Any]:
    from sibyl.domains.weather.precip_timing import PrecipTimingConfig, PrecipTimingScanner

    s = PrecipTimingScanner(
        config=PrecipTimingConfig(bankroll_cents=100_000), registry=tpp._make_registry(prob=p)
    )
    if sell:  # a thunderstorm day, an expensive contract: the fade (NO) branch
        s.set_hourly_precip("CHI", "2026-01-15", [0.0] * 20 + [0.5, 0.5, 0.5, 0.0])
        return s, "KXPRECIP-26JAN15-CHI-P050", tpp._make_market_data(60, 64)
    s.set_hourly_precip("CHI", "2026-01-15", [0.05] * 24)  # steady rain: the buy (YES) branch
    return s, "KXPRECIP-26JAN15-CHI-P050", tpp._make_market_data(20, 24)


#: (name, factory, its module, P(YES) for its SELL branch, P(YES) for its BUY branch).
#: precip_timing's branch is chosen by the weather, not the probability: its fade scales
#: 0.40 to 0.28 against a 62c mid, its buy 0.60 to 0.78 against a 22c one.
CHILDREN = [
    ("cycle_sniper", _cycle_sniper, "sibyl.domains.weather.cycle_sniper", 0.20, 0.80),
    ("hrrr_override", _hrrr, "sibyl.domains.weather.hrrr_override", 0.30, 0.70),
    ("pair_trader", _pair, "sibyl.domains.weather.pair_trader", 0.20, 0.80),
    ("precip_timing", _precip, "sibyl.domains.weather.precip_timing", 0.40, 0.60),
]


def _traded_beliefs(monkeypatch: pytest.MonkeyPatch, module_name: str) -> list[float]:
    """Record the P(YES) each child hands touchable_entry: the belief it traded on."""
    seen: list[float] = []
    module = importlib.import_module(module_name)
    real = module.touchable_entry

    def recording(*, model_prob: float, **kw: Any) -> Any:
        seen.append(float(model_prob))
        return real(model_prob=model_prob, **kw)

    monkeypatch.setattr(module, "touchable_entry", recording)
    return seen


async def _settled_through_the_ensemble(
    factory: Any, p: float, *, sell: bool
) -> tuple[Any, SettlementEvent]:
    a, contract, md = factory(p, sell)
    b, _contract, _md = factory(p, sell)
    (combined,) = await SignalEnsembleStrategy([a, b]).on_market_data(contract, md)
    # What live_trader's position settle publishes: predicted_prob is the Signal's
    # model_prob, side is the Signal's side.
    event = SettlementEvent(
        contract_id=contract,
        predicted_prob=combined.model_prob,
        outcome=False,
        realized_pnl_cents=0,
        side=combined.side.value,
        domain="weather",
        settled_at=datetime.now(UTC),
        side_known=True,
    )
    return combined, event


def _the_belief(beliefs: list[float]) -> float:
    # Both children saw the same inputs, so they traded on one belief, and it must be
    # far enough from 0.5 that a flip of it is visible.
    assert len(beliefs) == 2 and beliefs[0] == pytest.approx(beliefs[1]), beliefs
    assert abs(beliefs[0] - 0.5) > 0.05, beliefs
    return beliefs[0]


_IDS = [c[0] for c in CHILDREN]


# ── RED on 6976c10ce ─────────────────────────────────────────────────────────────────


@pytest.mark.anyio
@pytest.mark.parametrize(("name", "factory", "module", "p_sell", "_p_buy"), CHILDREN, ids=_IDS)
async def test_a_no_bet_settles_with_the_p_yes_it_traded_on(
    name, factory, module, p_sell, _p_buy, monkeypatch
):
    beliefs = _traded_beliefs(monkeypatch, module)
    combined, event = await _settled_through_the_ensemble(factory, p_sell, sell=True)
    assert combined.side == Side.NO, f"{name}: precondition, the NO branch"
    p_yes = _the_belief(beliefs)
    assert event.prob_yes == pytest.approx(p_yes), (name, event.prob_yes, p_yes)
    assert combined.metadata["forecast_prob"] == pytest.approx(p_yes), name


class _InsertOnlyDb:
    """The one statement ``record_prediction`` issues: the INSERT, kept as a dict."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        m = re.search(r"alpha_event_ledger\s*\((.*?)\)\s*VALUES", query, re.DOTALL)
        assert m, query
        cols = [c.strip() for c in m.group(1).split(",")]
        self.rows.append(dict(zip(cols, params or (), strict=True)))


@pytest.mark.anyio
@pytest.mark.parametrize(("name", "factory", "module", "p_sell", "_p_buy"), CHILDREN, ids=_IDS)
async def test_a_standalone_child_records_its_p_yes_on_a_no_bet(
    name, factory, module, p_sell, _p_buy, monkeypatch
):
    """Every child is also a strategy of its own (``--strategy cycle_sniper``), with no
    ensemble to convert its model_prob. Its NO signal must be side-relative for the bus
    AND carry the P(YES) the ledger records, never the ledger's side-relative fallback."""
    import sibyl.learning.alpha_event_ledger as ael

    monkeypatch.setattr(ael, "SIDE_RELATIVE_NO_FALLBACKS", 0)
    monkeypatch.setattr(ael, "_side_relative_warned_models", set())
    beliefs = _traded_beliefs(monkeypatch, module)
    strategy, contract, md = factory(p_sell, True)
    (sig,) = await strategy.on_market_data(contract, md)
    assert sig.side == Side.NO, f"{name}: precondition, the NO branch"
    (p_yes,) = beliefs
    assert abs(p_yes - 0.5) > 0.05, beliefs
    assert sig.model_prob == pytest.approx(1.0 - p_yes), (name, sig.model_prob, p_yes)

    ael.mint_signal_provenance(
        sig, model_id="weather_test", model_version=1, model_dir=None, regime_id="1"
    )
    db = _InsertOnlyDb()
    assert ael.AlphaEventLedger(db=db).record_prediction(sig) is not None
    (row,) = db.rows
    assert row["predicted_prob"] == pytest.approx(p_yes), (name, row["predicted_prob"], p_yes)
    assert ael.SIDE_RELATIVE_NO_FALLBACKS == 0, name


# ── CONTROLS (pass on 6976c10ce too) ─────────────────────────────────────────────────


@pytest.mark.anyio
@pytest.mark.parametrize(("name", "factory", "module", "_p_sell", "p_buy"), CHILDREN, ids=_IDS)
async def test_control_a_yes_bet_settles_with_its_p_yes(
    name, factory, module, _p_sell, p_buy, monkeypatch
):
    beliefs = _traded_beliefs(monkeypatch, module)
    combined, event = await _settled_through_the_ensemble(factory, p_buy, sell=False)
    assert combined.side == Side.YES, f"{name}: precondition, the YES branch"
    p_yes = _the_belief(beliefs)
    assert event.prob_yes == pytest.approx(p_yes), (name, event.prob_yes, p_yes)
    assert combined.metadata["forecast_prob"] == pytest.approx(p_yes), name


def _signal_sides(module: Any) -> list[str]:
    """The ``side=`` argument of every ``Signal(...)`` the module builds, as source."""
    sides = []
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Signal":
            (side,) = [kw.value for kw in node.keywords if kw.arg == "side"]
            sides.append(ast.unparse(side))
    return sides


def test_control_the_yes_only_children_stay_yes_space():
    """tail_harvester and baseline_observations build every Signal with a literal
    ``side=Side.YES``, so their P(YES) model_prob is already side-relative. The day
    either computes a side, it can trade NO and joins CHILDREN."""
    from sibyl.domains.weather import baseline_observations, tail_harvester

    for module in (tail_harvester, baseline_observations):
        sides = _signal_sides(module)
        assert sides and set(sides) == {"Side.YES"}, (module.__name__, sides)
