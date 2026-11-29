"""RSI S3: the weather book SERVES the registry's paper_active θ.

``domains/weather/theta_serving.py``: the registry read (which θ, or why none), the
per-event snapshot at decision time, what directional prices with, the HOLD paths, and the
S3c capability file. The registry here is the real JSON backend, the θ registered through
the family's one door (``register_weather_challenger``) and the scorer the real one
(``load_weather_fitness_rows`` on its own fake database), so "θ served equals what the
scorer scores" is checked against the code that scores it, not a copy.

The fixture event is one NY daily-high ladder of four legs. Three carry a recordable touch;
the fourth is one-sided (no bid), so it is never priced, and the rest-of-ladder cell holds
it with the mass the incumbent's pass left (1 - 0.70). The θ is the committed one the
single-look canary holds a look-1 PASS for: (a, b) = (0.3125, 0.9375).
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.weather import theta_serving as ts
from sibyl.domains.weather.baseline_observations import ObservedQuote
from sibyl.markets.base import MarketData, OrderBook, OrderBookLevel, Position, Side
from sibyl.models.registry import ModelEntry
from sibyl.research import weather_fitness as wf
from sibyl.trading import directional as directional_mod
from sibyl.trading.directional import CachedPrediction, DirectionalConfig, DirectionalStrategy

from .test_weather_challenger import _register, _setup
from .test_weather_venue_fitness import _FakeDB

pytestmark = pytest.mark.anyio

DAY = "26NOV30"
EVENT = "WX:DAILY_HIGH:2026-11-30:NY"
LEGS = tuple(f"KXHIGHNY-{DAY}-{leg}" for leg in ("T55", "B55.5", "B57.5", "T58"))
A, B, C, D = LEGS
#: The incumbent's P(YES) per leg (placed-cell masses; D's is never read: D is unquoted).
P_INC = {A: 0.10, B: 0.25, C: 0.35, D: 0.20}
#: The book's touch per leg, (bid, ask) cents. D is one-sided: no bid.
BOOK = {A: (8, 10), B: (30, 34), C: (40, 44), D: (0, 30)}
#: 07:00 EST on the target date: before the 10:00 station-local forecast cutoff (15:00Z).
BEFORE = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
#: The cutoff itself: the validated regime ends here.
AT_CUTOFF = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)
THETA = (0.3125, 0.9375)
OTHER_THETA = (0.5, 0.5)
INCUMBENT_ATTESTATION = "weather.partition_cell_mass"


def _parent(status: str = "production", model_id: str = "weather_v2") -> ModelEntry:
    return ModelEntry(
        model_id=model_id,
        domain="weather",
        version=2,
        path=f"models/{model_id}",
        status=status,
        trained_at="2026-09-20T00:00:00+00:00",
        registered_at="2026-09-20T00:00:00+00:00",
        n_features=1,
    )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """θ registered through the family's door, in paper_active; the parent in production."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, *THETA)
    reg.register(_parent())
    reg.promote(spec.name, "paper_active")
    return SimpleNamespace(
        wp=wp,
        tour=t,
        reg=reg,
        name=spec.name,
        predictor=wp.canonical_predictor(*THETA),
        tmp=tmp_path,
    )


def _pred(cid: str, p: float | None = None) -> CachedPrediction:
    prob = P_INC[cid] if p is None else p
    return CachedPrediction(
        cache_key=cid,
        probability=prob,
        confidence=0.8,
        full_output={
            "probability": prob,
            "confidence": 0.8,
            "domain": "weather",
            "yes_prob_attested_by": INCUMBENT_ATTESTATION,
        },
    )


def _quote(cid: str) -> ObservedQuote:
    bid, ask = BOOK[cid]
    return ObservedQuote(
        bid=bid,
        ask=ask,
        observed_at=BEFORE - timedelta(seconds=5),
        age_s=5.0,
        source="kalshi_live",
        fresh=True,
    )


def _server(
    reg: Any, *, now: datetime = BEFORE, path: Path | None = None, calls: list | None = None
) -> ts.ThetaServer:
    server = ts.ThetaServer(registry_factory=lambda: reg, capability_path=path, clock=lambda: now)

    def predict(cid: str) -> CachedPrediction:
        if calls is not None:
            calls.append(cid)
        return _pred(cid)

    server.bind_predictor(predict)
    server.bind_quote(_quote)
    server.maybe_reload()
    server.begin_cycle(LEGS, generation=7, now=now)
    return server


def _serve_all(server: ts.ThetaServer) -> dict[str, ts.Served | None]:
    return {cid: server.serve(cid, _pred(cid)) for cid in LEGS}


# ── which θ: the registry read ────────────────────────────────────────────────────────


def test_a_paper_active_family_theta_is_served_by_its_digest(world) -> None:
    res = ts.resolve_served_theta(world.reg)
    assert (res.mode, res.code) == (ts.Mode.THETA, "served"), res
    row = world.reg.get(world.name)
    assert res.theta.digest == row.metrics["config_hash"]
    assert res.theta.predictor == world.predictor
    assert (res.theta.model_id, res.theta.model_version) == (world.name, int(row.version))


def test_the_theta_comes_from_the_committed_family_never_the_rows_hyperparams(world) -> None:
    """A row whose hyperparams say another θ still serves the θ its DIGEST names."""
    row = world.reg.get(world.name)
    world.reg.register(replace(row, hyperparams=world.wp.canonical_predictor(*OTHER_THETA)))
    res = ts.resolve_served_theta(world.reg)
    assert res.mode is ts.Mode.THETA and res.theta.predictor == world.predictor


def test_no_paper_active_row_serves_the_incumbent(world) -> None:
    world.reg.transition(world.name, version=1, expected="paper_active", to="deprecated", by="t")
    res = ts.resolve_served_theta(world.reg)
    assert (res.mode, res.code, res.theta) == (ts.Mode.INCUMBENT, "no_paper_active", None)


def test_the_live_gate_and_the_book_resolve_one_theta(world) -> None:
    """One function decides what the gate confirms and what the book serves."""
    rows = world.wp._family_rows(world.reg)
    committed = world.wp.family_predictors(world.reg)
    digest, predictor = world.wp.committed_predictor(rows, committed, world.name)
    res = ts.resolve_served_theta(world.reg)
    assert (res.theta.digest, res.theta.predictor) == (digest, predictor)


# ── what is served: one snapshot per event, the scorer's cells ───────────────────────


def test_the_served_theta_is_predict_event_on_the_scorers_cells(world) -> None:
    """The book records this pass in the weather_baseline cohort (the incumbent's cells,
    the same touches); the scorer loads it back with the venue's verdict and builds the
    cells θ is scored on. θ served at decision time is predict_event on those cells, to
    the last bit: the same priced legs, the same mids, the same rest cell."""
    served = _serve_all(_server(world.reg))
    assert {c: s.code for c, s in served.items()} == {
        A: "served",
        B: "served",
        C: "served",
        D: "unquoted_leg",
    }
    db = _FakeDB(
        cohort=[
            {
                "contract_id": cid,
                "event_ticker": EVENT,
                "predicted_at": BEFORE,
                "predicted_prob": P_INC[cid],
                "side": "yes",
                "quote_bid_cents": BOOK[cid][0],
                "quote_ask_cents": BOOK[cid][1],
            }
            for cid in (A, B, C)
        ],
        captures={A: ["no"], B: ["yes"], C: ["no"], D: ["no"]},
    )
    pop = wf.load_weather_fitness_rows(
        db, window_start=BEFORE - timedelta(days=1), window_end=BEFORE + timedelta(days=2)
    )
    events, _pre, _unquoted = wf._challenger_events(pop, BEFORE - timedelta(days=30))
    ((key, rows),) = events
    assert key == EVENT
    _entry, p, cells = wf._paired_entry(world.predictor, key, rows)
    assert [c.is_rest for c in cells] == [False, False, False, True]
    scored = {r.contract_id: q for r, q in zip(rows, p, strict=True) if not r.is_rest}
    assert {c: served[c].prediction.probability for c in (A, B, C)} == scored


def test_the_priced_legs_share_the_mass_the_incumbent_left_off_the_rest_cell(world) -> None:
    served = _serve_all(_server(world.reg))
    total = sum(served[c].prediction.probability for c in (A, B, C))
    assert total == pytest.approx(1.0 - (1.0 - 0.70))


def test_an_unquoted_leg_gets_no_entry_and_never_the_incumbents_price(world) -> None:
    """D has no recordable touch: no θ cell, so no NEW entry. The incumbent's prediction
    is returned for EXITS only; serving it as an entry price would put one leg of the
    ladder at the incumbent and its siblings at θ, which is not a distribution."""
    d = _serve_all(_server(world.reg))[D]
    assert (d.entries_allowed, d.code) == (False, "unquoted_leg")
    assert d.prediction.probability == P_INC[D]
    assert ts.THETA_SERVED_KEY not in d.prediction.full_output


def test_a_served_leg_carries_the_attestation_and_the_incumbents_p_yes(world) -> None:
    b = _serve_all(_server(world.reg))[B]
    out = b.prediction.full_output
    assert out["yes_prob_attested_by"] == ts.SERVING_ATTESTATION
    row = world.reg.get(world.name)
    assert out[ts.THETA_SERVED_KEY] == {
        "model_id": world.name,
        "model_version": int(row.version),
        "predictor_digest": row.metrics["config_hash"],
        "model_dir": row.path,
        "incumbent_p_yes": P_INC[B],
    }
    assert out["probability"] == b.prediction.probability != P_INC[B]


def test_the_incumbents_prediction_object_is_never_written(world) -> None:
    server = _server(world.reg)
    incumbent = _pred(B)
    before = dict(incumbent.full_output)
    served = server.serve(B, incumbent)
    assert served is not None and served.prediction is not incumbent
    assert incumbent.full_output == before and incumbent.probability == P_INC[B]


def test_each_event_is_computed_once_per_cycle(world) -> None:
    calls: list[str] = []
    server = _server(world.reg, calls=calls)
    _serve_all(server)
    _serve_all(server)
    # The first leg served brings its own prediction; its quoted siblings are read once.
    assert sorted(calls) == sorted([B, C])
    server.begin_cycle(LEGS, generation=8, now=BEFORE)
    server.serve(A, _pred(A))
    assert sorted(calls) == sorted([B, C, B, C])


# ── HOLD: no new weather entries, and why ────────────────────────────────────────────


def _hold_code(server: ts.ThetaServer) -> tuple[ts.Mode, str, bool]:
    served = server.serve(B, _pred(B))
    assert served is not None
    return server.mode, served.code, served.entries_allowed


def test_before_the_first_registry_read_the_book_holds() -> None:
    server = ts.ThetaServer(registry_factory=lambda: None, capability_path=None)
    assert _hold_code(server) == (ts.Mode.HOLD, "not_resolved", False)


def test_a_theta_configured_but_unresolvable_at_startup_holds_and_never_raises() -> None:
    def down() -> Any:
        raise OSError("registry backend unavailable")

    server = ts.ThetaServer(registry_factory=down, capability_path=None)
    server.maybe_reload()
    server.begin_cycle(LEGS, now=BEFORE)
    assert _hold_code(server) == (ts.Mode.HOLD, "registry_unreadable", False)
    assert "OSError" in server.resolution.reason


def test_a_registry_whose_reads_fail_holds(world) -> None:
    broken = MagicMock(wraps=world.reg)
    broken.get_paper_active.side_effect = RuntimeError("connection reset")
    server = _server(broken)
    assert _hold_code(server) == (ts.Mode.HOLD, "registry_unreadable", False)


def test_a_digest_the_running_code_does_not_reproduce_holds(world) -> None:
    row = world.reg.get(world.name)
    world.reg.register(replace(row, metrics={**row.metrics, "config_hash": "0" * 64}))
    assert _hold_code(_server(world.reg)) == (ts.Mode.HOLD, "digest_mismatch", False)


def test_a_parent_rollover_holds(world) -> None:
    world.reg.register(_parent(status="deprecated"))
    world.reg.register(_parent(model_id="weather_v3"))
    server = _server(world.reg)
    assert _hold_code(server) == (ts.Mode.HOLD, "parent_rollover", False)
    assert "weather_v3" in server.resolution.reason


def test_a_paper_active_row_outside_the_family_holds(world) -> None:
    world.reg.transition(world.name, version=1, expected="paper_active", to="deprecated", by="t")
    world.reg.register(_parent(status="paper_active", model_id="weather_v9"))
    assert _hold_code(_server(world.reg)) == (ts.Mode.HOLD, "not_a_family_theta", False)


def test_at_the_forecast_cutoff_the_event_takes_no_new_entry(world) -> None:
    served = _serve_all(_server(world.reg, now=AT_CUTOFF))
    assert {s.code for s in served.values()} == {"after_forecast_cutoff"}
    assert not any(s.entries_allowed for s in served.values())
    assert all(s.prediction.probability == P_INC[c] for c, s in served.items())


def test_a_leg_decided_after_the_cutoff_takes_no_entry_even_in_a_pre_cutoff_cycle(
    world,
) -> None:
    """The cycle began before the cutoff, but the leg is evaluated after it (a long cycle,
    a streamed update): the decision time decides, so no new entry."""
    clock = {"now": AT_CUTOFF - timedelta(minutes=1)}
    server = ts.ThetaServer(
        registry_factory=lambda: world.reg, capability_path=None, clock=lambda: clock["now"]
    )
    server.bind_predictor(_pred)
    server.bind_quote(_quote)
    server.maybe_reload()
    server.begin_cycle(LEGS, now=clock["now"])
    assert server.serve(A, _pred(A)).code == "served"
    clock["now"] = AT_CUTOFF
    served = server.serve(B, _pred(B))
    assert (served.entries_allowed, served.code) == (False, "after_forecast_cutoff")


def test_a_demotion_mid_run_is_picked_up_next_cycle(world) -> None:
    """Served, then Lane P demotes θ (paper_active → deprecated). The next cycle's
    reload holds: the book never drifts back to the parent on its own."""
    server = _server(world.reg)
    assert server.serve(B, _pred(B)).code == "served"
    world.reg.transition(world.name, version=1, expected="paper_active", to="deprecated", by="t")
    server.maybe_reload()
    server.begin_cycle(LEGS, now=BEFORE)
    assert _hold_code(server) == (ts.Mode.HOLD, "theta_withdrawn", False)
    assert "now deprecated" in server.resolution.reason


def test_a_new_theta_in_paper_active_after_a_withdrawal_is_served(world) -> None:
    server = _server(world.reg)
    world.reg.transition(world.name, version=1, expected="paper_active", to="deprecated", by="t")
    server.maybe_reload()
    spec = _register(world.wp, world.tour, world.reg, world.tmp, *OTHER_THETA)
    world.reg.promote(spec.name, "paper_active")
    server.maybe_reload()
    server.begin_cycle(LEGS, now=BEFORE)
    assert server.mode is ts.Mode.THETA and server.resolution.theta.model_id == spec.name
    assert server.serve(B, _pred(B)).code == "served"


def test_every_fault_inside_serve_holds_that_leg(world) -> None:
    server = _server(world.reg)
    server.bind_quote(lambda cid: (_ for _ in ()).throw(RuntimeError("quote read")))
    served = server.serve(B, _pred(B))
    assert (served.entries_allowed, served.code) == (False, "serve_failed")


# ── the incumbent, unchanged, when no θ is in paper_active ───────────────────────────


def test_with_no_paper_active_row_nothing_is_predicted_and_nothing_is_served(world) -> None:
    world.reg.transition(world.name, version=1, expected="paper_active", to="deprecated", by="t")
    calls: list[str] = []
    server = _server(world.reg, calls=calls)
    assert server.mode is ts.Mode.INCUMBENT
    assert all(v is None for v in _serve_all(server).values())
    assert calls == []


def test_another_domains_contract_is_never_served_or_held(world) -> None:
    server = ts.ThetaServer(registry_factory=lambda: None, capability_path=None)
    assert server.serve("KXBTC-26NOV3017-B95000", _pred(B)) is None


# ── directional: what the strategy prices with ───────────────────────────────────────


def _registry(p_inc: dict[str, float]) -> Any:
    reg = MagicMock()
    reg.parse_contract.side_effect = lambda cid: ContractMetadata(
        domain="weather", contract_type="daily_high", raw_id=cid, extra={}
    )
    model = MagicMock()
    model.predict_full.side_effect = lambda cid, meta, **kw: {
        "probability": p_inc[cid],
        "confidence": 0.8,
        "yes_prob_attested_by": INCUMBENT_ATTESTATION,
    }
    reg.get_model_for_contract.return_value = model
    reg.get_plugin.return_value = MagicMock(get_prediction_context=MagicMock(return_value={}))
    return reg


def _strategy(server: ts.ThetaServer | None, p_inc: dict[str, float] = P_INC) -> Any:
    strategy = DirectionalStrategy(
        config=DirectionalConfig(
            min_edge_cents=1,
            bankroll_cents=100_000,
            use_meta_labeling=False,
            enable_exits=True,
            exit_edge_cents=0,
        ),
        registry=_registry(p_inc),
    )
    if server is not None:
        assert strategy.set_theta_server(server) is True
    return strategy


def _book(cid: str, mid: int) -> tuple[MarketData, OrderBook]:
    md = MarketData(
        contract_id=cid,
        last_price_cents=mid,
        yes_bid_cents=mid - 1,
        yes_ask_cents=mid + 1,
        volume_24h=100,
        open_interest=0,
    )
    ob = OrderBook(
        contract_id=cid,
        yes_bids=[OrderBookLevel(price_cents=mid - 1, quantity=50)],
        yes_asks=[OrderBookLevel(price_cents=mid + 1, quantity=50)],
    )
    return md, ob


def _bound(reg: Any, strategy: Any, *, now: datetime = BEFORE) -> ts.ThetaServer:
    server = ts.ThetaServer(registry_factory=lambda: reg, capability_path=None, clock=lambda: now)
    assert strategy.set_theta_server(server) is True
    server.bind_quote(_quote)
    server.maybe_reload()
    server.begin_cycle(LEGS, now=now)
    return server


def test_the_key_directional_stamps_is_theta_servings() -> None:
    assert directional_mod.THETA_SERVED_KEY == ts.THETA_SERVED_KEY


async def test_a_served_entry_prices_with_theta_and_declares_its_attestation(world) -> None:
    strategy = _strategy(None)
    _bound(world.reg, strategy)
    md, ob = _book(B, 5)
    (sig,) = await strategy.on_market_data(B, md, ob)
    row = world.reg.get(world.name)
    theta_b = _serve_all(_server(world.reg))[B].prediction.probability
    assert sig.side == Side.YES
    assert sig.metadata["forecast_prob"] == pytest.approx(min(0.99, max(0.01, theta_b)))
    assert sig.metadata["prob_convention"] == "p_yes"
    assert sig.metadata["prob_convention_basis"] == f"writer:directional/{ts.SERVING_ATTESTATION}"
    assert sig.metadata[ts.THETA_SERVED_KEY] == {
        "model_id": world.name,
        "model_version": int(row.version),
        "predictor_digest": row.metrics["config_hash"],
        "model_dir": row.path,
        "incumbent_p_yes": P_INC[B],
    }


async def test_an_unquoted_leg_takes_no_entry_whatever_its_edge(world) -> None:
    strategy = _strategy(None)
    _bound(world.reg, strategy)
    md, ob = _book(D, 2)  # the incumbent's 0.20 against a 2c market: an 18c "edge"
    assert await strategy.on_market_data(D, md, ob) == []


async def test_a_hold_takes_no_entry_but_exits_on_the_incumbent(world) -> None:
    strategy = _strategy(None)
    server = _bound(world.reg, strategy)
    world.reg.transition(world.name, version=1, expected="paper_active", to="deprecated", by="t")
    server.maybe_reload()  # served before: a withdrawal holds
    server.begin_cycle(LEGS, now=BEFORE)
    assert server.mode is ts.Mode.HOLD
    md, ob = _book(B, 5)
    assert await strategy.on_market_data(B, md, ob) == []
    held = Position(contract_id=B, side=Side.YES, quantity=10, avg_entry_cents=50)
    md, ob = _book(B, 60)  # the incumbent's 0.25 against 60c: the YES edge is gone
    (exit_sig,) = await strategy.on_market_data(B, md, ob, positions=[held])
    assert exit_sig.metadata.get("exit") is True
    assert exit_sig.metadata["forecast_prob"] == pytest.approx(P_INC[B])
    assert ts.THETA_SERVED_KEY not in exit_sig.metadata
    assert exit_sig.metadata["prob_convention_basis"] == (
        f"writer:directional/{INCUMBENT_ATTESTATION}"
    )


async def test_with_no_paper_active_row_the_strategy_is_byte_identical(world) -> None:
    """Decision 5: an opted-in book with an empty paper_active tier trades exactly as a
    book without the sidecar."""
    world.reg.transition(world.name, version=1, expected="paper_active", to="deprecated", by="t")
    plain = _strategy(None)
    sidecar = _strategy(None)
    server = _bound(world.reg, sidecar)
    assert server.mode is ts.Mode.INCUMBENT
    held = Position(contract_id=C, side=Side.YES, quantity=4, avg_entry_cents=40)
    for cid, mid, positions in ((B, 5, None), (C, 80, [held]), (A, 50, None), (D, 2, None)):
        md, ob = _book(cid, mid)
        kw = {"positions": positions} if positions else {}
        got = await sidecar.on_market_data(cid, md, ob, **kw)
        want = await plain.on_market_data(cid, md, ob, **kw)
        assert [_comparable(s) for s in got] == [_comparable(s) for s in want], cid


def _comparable(sig: Any) -> dict[str, Any]:
    from dataclasses import asdict

    out = asdict(sig)
    out.pop("created_at")
    return out


# ── the S3c capability file ──────────────────────────────────────────────────────────


def test_the_capability_file_names_the_served_theta_and_round_trips(world) -> None:
    path = world.tmp / "serving" / "paper_weather.json"
    _server(world.reg, path=path)
    cap = ts.read_capability(path)
    assert isinstance(cap, dict) and cap["mode"] == "theta" and cap["tier"] == "paper_active"
    served, note = ts.served_matches(cap, world.reg.get(world.name), now=BEFORE)
    assert served is True, note
    assert json.loads(path.read_text())["served"]["model_id"] == world.name


def test_a_held_book_writes_why_and_is_not_served(world) -> None:
    path = world.tmp / "cap.json"
    world.reg.register(_parent(status="deprecated"))
    world.reg.register(_parent(model_id="weather_v3"))
    _server(world.reg, path=path)
    cap = ts.read_capability(path)
    assert (cap["mode"], cap["code"]) == ("hold", "parent_rollover")
    served, note = ts.served_matches(cap, world.reg.get(world.name), now=BEFORE)
    assert served is False and "parent_rollover" in note


def test_a_capability_stamped_in_the_future_is_not_fresh(world) -> None:
    path = world.tmp / "cap.json"
    _server(world.reg, path=path, now=BEFORE + timedelta(hours=1))
    served, note = ts.served_matches(
        ts.read_capability(path), world.reg.get(world.name), now=BEFORE
    )
    assert served is False and "in the future" in note


def test_a_stale_or_mismatched_or_absent_capability_is_not_served(world) -> None:
    path = world.tmp / "cap.json"
    _server(world.reg, path=path)
    theta = world.reg.get(world.name)
    stale, note = ts.served_matches(
        ts.read_capability(path), theta, now=BEFORE + ts.CAPABILITY_MAX_AGE + timedelta(1)
    )
    assert stale is False and "stale" in note
    other = replace(theta, metrics={**theta.metrics, "config_hash": "f" * 64})
    assert ts.served_matches(ts.read_capability(path), other, now=BEFORE)[0] is False
    assert (
        ts.served_matches(ts.read_capability(world.tmp / "absent.json"), theta, now=BEFORE)[0]
        is None
    )
    (world.tmp / "junk.json").write_text("{")
    assert (
        ts.served_matches(ts.read_capability(world.tmp / "junk.json"), theta, now=BEFORE)[0]
        is False
    )
