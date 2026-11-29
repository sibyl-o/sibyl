"""RSI S3 review fixes: what a HOLD stops beyond the strategy, and what serving θ must
not change.

- B1: a resting or requoted maker ENTRY is a new order. The executor's sweep consults the
  serving state a new entry does: after a HOLD (or past the forecast cutoff) a θ entry is
  cancelled and never requoted; exits are requoted as before.
- S1: on a registry backend that snapshots at construction (JSON) the sidecar re-reads the
  backend every reload, so another process's demotion is seen; a handle whose reads failed
  is rebuilt.
- S2: on a θ-serving book an exit keeps its position's opening model: neither its decision
  row nor its approval re-points the settlement to the model that priced the exit.
- S3: the θ pass predicts only legs the poll loop feeds, so the weather_baseline cohort
  records exactly what it records with no θ served.
- S5: a failed registry identity lookup is retried next cycle, never cached for the
  process; a θ row's identity comes from its stamp.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.weather import theta_serving as ts
from sibyl.execution import live_trader as lt
from sibyl.execution.trade_executor import ExecutorConfig, TrackedOrder, TradeExecutor
from sibyl.markets.base import MarketData, Order, OrderStatus, Side
from sibyl.models.registry import ModelRegistry
from sibyl.trading.signal import Signal

from ..learning.test_prob_convention import _Db
from ..learning.test_prob_convention import _trader as _ledger_trader
from ..research.test_weather_challenger import _register, _setup
from ..research.test_weather_theta_serving import BEFORE, BOOK, LEGS, P_INC, THETA, _parent
from .test_live_trader import _make_trader
from .test_weather_theta_serving_trader import _Model, _recorder, _threshold

pytestmark = pytest.mark.anyio

A, B, C, D = LEGS
AT_CUTOFF = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)


def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ModelRegistry, str]:
    wp, t, reg = _setup(tmp_path, monkeypatch)
    name = _register(wp, t, reg, tmp_path, *THETA).name
    reg.register(_parent())
    reg.promote(name, "paper_active")
    return reg, name


def _server(reg: Any, clock: dict[str, datetime]) -> ts.ThetaServer:
    server = ts.ThetaServer(
        registry_factory=lambda: reg, capability_path=None, clock=lambda: clock["now"]
    )
    server.maybe_reload()
    return server


# ── B1: the maker sweep consults the serving state ────────────────────────────────────


def _theta_entry(server: ts.ThetaServer, cid: str = B, **meta: Any) -> Signal:
    stamp = {**server.resolution.theta.stamp(), "incumbent_p_yes": P_INC.get(cid, 0.25)}
    return Signal(
        contract_id=cid,
        side=Side.YES,
        quantity=5,
        price_cents=31,
        edge_cents=4,
        model_prob=0.35,
        confidence=0.8,
        strategy="directional",
        domain="weather",
        metadata={ts.THETA_SERVED_KEY: stamp, "execution_style": "maker", **meta},
    )


def _executor(*signals: Signal, stale: bool = True) -> tuple[TradeExecutor, AsyncMock]:
    client = AsyncMock()
    client.cancel_order.side_effect = lambda oid: Order(
        order_id=oid,
        contract_id=B,
        side=Side.YES,
        price_cents=31,
        quantity=5,
        status=OrderStatus.CANCELLED,
    )
    client.place_order.side_effect = lambda *a, **kw: Order(
        order_id=f"re-{client.place_order.call_count}",
        contract_id=B,
        side=Side.YES,
        price_cents=32,
        quantity=5,
        status=OrderStatus.OPEN,
    )
    executor = TradeExecutor(client, config=ExecutorConfig(max_retries=0))
    age = timedelta(seconds=120 if stale else 5)
    for i, sig in enumerate(signals):
        oid = f"ord-{i}"
        executor._tracked[oid] = TrackedOrder(
            signal=sig,
            order=Order(
                order_id=oid,
                contract_id=sig.contract_id,
                side=sig.side,
                price_cents=sig.price_cents,
                quantity=sig.quantity,
                status=OrderStatus.OPEN,
            ),
            max_age_seconds=60,
            max_requotes=3,
            submitted_at=datetime.now(UTC) - age,
        )
    return executor, client


async def test_control_a_served_theta_entry_is_requoted_while_served(tmp_path, monkeypatch) -> None:
    reg, _name = _world(tmp_path, monkeypatch)
    server = _server(reg, {"now": BEFORE})
    executor, client = _executor(_theta_entry(server))
    replacements = await executor.sweep_stale_orders(**server.sweep_gate())
    assert len(replacements) == 1 and client.place_order.call_count == 1


async def test_a_hold_between_placement_and_the_sweep_cancels_and_never_requotes(
    tmp_path, monkeypatch
) -> None:
    reg, name = _world(tmp_path, monkeypatch)
    server = _server(reg, {"now": BEFORE})
    executor, client = _executor(_theta_entry(server))  # placed while θ was served
    reg.transition(name, version=1, expected="paper_active", to="deprecated", by="t")
    server.maybe_reload()
    assert server.mode is ts.Mode.HOLD
    replacements = await executor.sweep_stale_orders(**server.sweep_gate())
    assert replacements == []
    client.cancel_order.assert_awaited_once_with("ord-0")
    client.place_order.assert_not_called()


async def test_a_fresh_resting_entry_is_cancelled_on_a_hold_too(tmp_path, monkeypatch) -> None:
    """Not only a stale order: a resting entry the serving state no longer allows is
    cancelled at the sweep, before it can fill on a HOLD."""
    reg, name = _world(tmp_path, monkeypatch)
    server = _server(reg, {"now": BEFORE})
    executor, client = _executor(_theta_entry(server), stale=False)
    reg.transition(name, version=1, expected="paper_active", to="deprecated", by="t")
    server.maybe_reload()
    assert await executor.sweep_stale_orders(**server.sweep_gate()) == []
    client.cancel_order.assert_awaited_once_with("ord-0")
    client.place_order.assert_not_called()


async def test_past_the_cutoff_a_theta_entry_is_cancelled_and_never_requoted(
    tmp_path, monkeypatch
) -> None:
    reg, _name = _world(tmp_path, monkeypatch)
    clock = {"now": AT_CUTOFF - timedelta(minutes=2)}
    server = _server(reg, clock)
    executor, client = _executor(_theta_entry(server))
    clock["now"] = AT_CUTOFF
    assert await executor.sweep_stale_orders(**server.sweep_gate()) == []
    client.place_order.assert_not_called()
    client.cancel_order.assert_awaited_once_with("ord-0")


async def test_an_exit_is_still_requoted_on_a_hold(tmp_path, monkeypatch) -> None:
    reg, name = _world(tmp_path, monkeypatch)
    server = _server(reg, {"now": BEFORE})
    executor, client = _executor(_theta_entry(server, exit=True))
    reg.transition(name, version=1, expected="paper_active", to="deprecated", by="t")
    server.maybe_reload()
    replacements = await executor.sweep_stale_orders(**server.sweep_gate())
    assert len(replacements) == 1 and client.place_order.call_count == 1


@pytest.mark.parametrize("which", ["unstamped", "other_theta"])
def test_under_theta_only_the_served_thetas_own_entry_stands(
    tmp_path, monkeypatch, which: str
) -> None:
    reg, _name = _world(tmp_path, monkeypatch)
    server = _server(reg, {"now": BEFORE})
    sig = _theta_entry(server)
    if which == "unstamped":
        sig.metadata.pop(ts.THETA_SERVED_KEY)
    else:
        sig.metadata[ts.THETA_SERVED_KEY]["predictor_digest"] = "f" * 64
    assert server.entry_allowed(_theta_entry(server)) is True
    assert server.entry_allowed(sig) is False


def test_with_no_paper_active_row_every_resting_order_stands(tmp_path, monkeypatch) -> None:
    """INCUMBENT mode (a book that never served θ) is the unchanged path: the gate
    stands every order, the incumbent's and any other."""
    reg, name = _world(tmp_path, monkeypatch)
    sig = _theta_entry(_server(reg, {"now": BEFORE}))
    reg.transition(name, version=1, expected="paper_active", to="deprecated", by="t")
    server = _server(reg, {"now": BEFORE})
    assert server.mode is ts.Mode.INCUMBENT
    assert server.entry_allowed(sig) is True
    sig.metadata.pop(ts.THETA_SERVED_KEY)
    assert server.entry_allowed(sig) is True


async def test_the_poll_cycle_hands_the_sweep_the_serving_gate() -> None:
    trader, mocks = _make_trader()
    server = ts.ThetaServer(registry_factory=lambda: None, capability_path=None)
    trader._theta_server = server
    await trader.start()
    try:
        await trader._poll_cycle()
    finally:
        await trader.stop()
    mocks["executor"].sweep_stale_orders.assert_awaited_once_with(
        entry_allowed=server.entry_allowed, must_cancel=server.must_cancel
    )


async def test_control_without_the_sidecar_the_sweep_call_is_unchanged() -> None:
    trader, mocks = _make_trader()
    await trader.start()
    try:
        await trader._poll_cycle()
    finally:
        await trader.stop()
    mocks["executor"].sweep_stale_orders.assert_awaited_once_with()
    mocks["executor"].cancel_refused.assert_not_awaited()  # neither new cancel point runs


# ── S1: the backend is re-read on every reload ────────────────────────────────────────


def test_a_json_registry_is_re_read_so_another_processs_demotion_is_seen(
    tmp_path, monkeypatch
) -> None:
    reg, name = _world(tmp_path, monkeypatch)
    path = reg._path
    server = ts.ThetaServer(
        registry_factory=lambda: ModelRegistry(path=path, backend="json"),
        capability_path=None,
        clock=lambda: BEFORE,
    )
    server.maybe_reload()
    assert server.mode is ts.Mode.THETA
    other = ModelRegistry(path=path, backend="json")  # the canary, another process
    assert other.transition(name, version=1, expected="paper_active", to="deprecated", by="t")
    server.maybe_reload()
    assert (server.mode, server.resolution.code) == (ts.Mode.HOLD, "theta_withdrawn")


def test_a_pg_handle_is_kept_but_rebuilt_after_a_failed_read() -> None:
    built: list[Any] = []

    def factory() -> Any:
        handle = MagicMock(_backend="pg")
        handle.get_paper_active.side_effect = (
            RuntimeError("connection reset") if not built else (lambda d: None)
        )
        built.append(handle)
        return handle

    server = ts.ThetaServer(registry_factory=factory, capability_path=None)
    server.maybe_reload()
    assert server.resolution.code == "registry_unreadable"
    server.maybe_reload()
    assert len(built) == 2 and server.mode is ts.Mode.INCUMBENT
    server.maybe_reload()
    assert len(built) == 2, "a healthy PG handle is reused"


# ── S2: an exit keeps its position's opening model ────────────────────────────────────

THETA_ID = "weather_blend_459dd56fdedc"


def _signal(*, theta: bool, exit: bool = False) -> Signal:
    meta: dict[str, Any] = {
        "forecast_prob": 0.26 if theta else 0.25,
        "prob_convention": "p_yes",
        "prob_convention_basis": "writer:directional/"
        + (ts.SERVING_ATTESTATION if theta else "weather.partition_cell_mass"),
    }
    if theta:
        meta[ts.THETA_SERVED_KEY] = {
            "model_id": THETA_ID,
            "model_version": 1,
            "predictor_digest": "459dd56fdedc" + "0" * 52,
            "model_dir": f"models/{THETA_ID}",
            "incumbent_p_yes": 0.25,
        }
    if exit:
        meta["exit"] = True
    sig = Signal(
        contract_id=B,
        side=Side.NO if exit else Side.YES,
        quantity=3,
        price_cents=34,
        edge_cents=4,
        model_prob=0.26,
        confidence=0.8,
        strategy="directional",
        domain="weather",
        metadata=meta,
    )
    sig.created_at = BEFORE
    return sig


def _book(db: _Db, *, sidecar: bool = True) -> Any:
    trader = _ledger_trader(db, model_id="weather_v2")
    if sidecar:
        trader._theta_server = MagicMock()
    return trader


def _enter(trader: Any, sig: Signal) -> None:
    """The entry's pre-gate row, then its approval's registry entry (as the tick path)."""
    assert trader._record_alpha_prediction(sig) is not None
    trader._signal_registry[sig.contract_id] = {
        "side": sig.side.value,
        "metadata": sig.metadata,
        "model_id": lt._served_model_id(sig) or "weather_v2",
    }


def _approve_exit(trader: Any, sig: Signal) -> None:
    """An approved exit's registry write, exactly as both write sites now do it."""
    entry = trader._entry_attribution(sig)
    trader._signal_registry[sig.contract_id] = {"side": sig.side.value, "metadata": sig.metadata}
    trader._signal_registry[sig.contract_id]["model_id"] = lt._served_model_id(sig) or "weather_v2"
    trader._keep_entry_attribution(sig.contract_id, entry)


@pytest.mark.parametrize(("entered_by_theta", "exit_by_theta"), [(True, False), (False, True)])
def test_an_exit_priced_by_the_other_model_keeps_the_positions_attribution(
    entered_by_theta: bool, exit_by_theta: bool
) -> None:
    """θ opened it and the incumbent prices the exit (every leg past the cutoff), or the
    reverse (a position opened before θ was served). The exit's own forecast row lands
    under the model that priced it; the position's settlement stays with its opener."""
    db = _Db()
    trader = _book(db)
    entry = _signal(theta=entered_by_theta)
    _enter(trader, entry)
    opened = dict(trader._signal_registry[B]["metadata"])
    exit_sig = _signal(theta=exit_by_theta, exit=True)
    assert trader._record_alpha_prediction(exit_sig) is not None  # a row of its own model
    assert trader._signal_registry[B]["metadata"]["prediction_id"] == opened["prediction_id"]
    _approve_exit(trader, exit_sig)
    reg = trader._signal_registry[B]
    want = THETA_ID if entered_by_theta else "weather_v2"
    assert (reg["model_id"], reg["metadata"]["model_id"]) == (want, want)
    assert reg["metadata"]["prediction_id"] == opened["prediction_id"]
    assert (ts.THETA_SERVED_KEY in reg["metadata"]) is entered_by_theta
    assert [r["model_id"] for r in db.rows] == [want, THETA_ID if exit_by_theta else "weather_v2"]


def test_control_without_the_sidecar_an_exit_writes_the_registry_as_before() -> None:
    db = _Db()
    trader = _book(db, sidecar=False)
    _enter(trader, _signal(theta=False))
    exit_sig = _signal(theta=False, exit=True)
    assert trader._entry_attribution(exit_sig) is None


# ── S3: the cohort is identical with θ served and not ────────────────────────────────


def _cycle(monkeypatch: pytest.MonkeyPatch, reg: Any, *, serve: bool, fed: set[str]) -> dict:
    """One poll cycle as the loop runs it: every FED leg reaches the strategy (it predicts,
    and with θ served, serves); then the baseline recorder records."""
    model = _Model()
    t = _recorder(monkeypatch, model)
    server = None
    if serve:
        server = ts.ThetaServer(
            registry_factory=lambda: reg, capability_path=None, clock=lambda: BEFORE
        )
        server.bind_predictor(model.predict)
        server.bind_quote(t._weather_observed_quote)
        server.maybe_reload()
        assert server.mode is ts.Mode.THETA
        server.begin_cycle(LEGS, generation=7, now=BEFORE, fed=fed)
    for cid in LEGS:
        if cid not in fed:
            continue
        prediction = model.predict(cid)
        if server is not None:
            server.serve(cid, prediction)
    t._record_weather_baseline_observations()
    return {s.contract_id: s.model_prob for s in t.recorded}


def test_the_incumbents_cohort_is_identical_with_theta_served_and_not(
    tmp_path, monkeypatch
) -> None:
    """C has a fresh touch but the loop skips it (its last price is invalid, H13), so the
    loop never predicts it. Before the fix the θ pass predicted it anyway, and the cohort
    gained a row it records with no θ served."""
    reg, _name = _world(tmp_path, monkeypatch)
    fed = {A, B, D}
    off = _cycle(monkeypatch, reg, serve=False, fed=fed)
    on = _cycle(monkeypatch, reg, serve=True, fed=fed)
    assert on == off == {A: P_INC[A], B: P_INC[B]}


def test_an_unfed_sibling_is_in_the_rest_cell_never_predicted(tmp_path, monkeypatch) -> None:
    reg, _name = _world(tmp_path, monkeypatch)
    model = _Model()
    t = _recorder(monkeypatch, model)
    server = ts.ThetaServer(
        registry_factory=lambda: reg, capability_path=None, clock=lambda: BEFORE
    )
    server.bind_predictor(model.predict)
    server.bind_quote(t._weather_observed_quote)
    server.maybe_reload()
    server.begin_cycle(LEGS, now=BEFORE, fed={A, B, D})
    a = server.serve(A, model.predict(A))
    assert a.code == "served"
    assert _threshold(C) not in model._cell_memo[_Model.KEY]
    assert server.serve(C, model.predict(C)).code == "unquoted_leg"  # not priced in the ladder


async def test_the_fed_set_follows_the_loops_own_rule() -> None:
    from sibyl.markets.base import MarketError

    trader, mocks = _make_trader(contract_ids=list(LEGS))

    def md(cid: str) -> MarketData:
        if cid == D:
            raise MarketError("not registered")
        return MarketData(
            contract_id=cid,
            last_price_cents=0 if cid == C else 30,
            yes_bid_cents=BOOK[cid][0],
            yes_ask_cents=BOOK[cid][1],
            volume_24h=10,
            open_interest=0,
        )

    mocks["client"].get_market_data.side_effect = md
    assert await trader._theta_fed(list(LEGS)) == {A, B}


# ── S5: a failed identity lookup is retried, and θ's identity is its stamp ───────────


def test_a_failed_identity_lookup_is_retried_next_cycle_not_cached(monkeypatch) -> None:
    calls: list[str] = []
    entry = SimpleNamespace(version=1, path=f"models/{THETA_ID}")

    class _Reg:
        def get(self, model_id: str) -> Any:
            calls.append(model_id)
            if len(calls) == 1:
                raise RuntimeError("registry blip")
            return entry

    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", _Reg)
    trader = lt.LiveTrader.__new__(lt.LiveTrader)
    trader._alpha_model_cache = {}
    trader._cycles = 1
    assert trader._resolve_alpha_model_identity(THETA_ID) == (None, None)
    assert trader._resolve_alpha_model_identity(THETA_ID) == (None, None)
    assert len(calls) == 1, "one lookup per model per cycle"
    trader._cycles = 2
    assert trader._resolve_alpha_model_identity(THETA_ID) == (1, f"models/{THETA_ID}")
    trader._cycles = 3
    assert trader._resolve_alpha_model_identity(THETA_ID) == (1, f"models/{THETA_ID}")
    assert len(calls) == 2, "a success is cached"


def test_a_theta_row_lands_with_its_stamps_identity_when_the_registry_is_down(
    monkeypatch,
) -> None:
    def down(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("registry down")

    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", down)
    db = _Db()
    trader = _ledger_trader(db, model_id="weather_v2")
    trader._alpha_model_cache = {}
    assert trader._record_alpha_prediction(_signal(theta=True)) is not None
    (row,) = db.rows
    assert (row["model_id"], row["model_version"], row["model_dir"]) == (
        THETA_ID,
        1,
        f"models/{THETA_ID}",
    )


# ── review round 2 ────────────────────────────────────────────────────────────────────
#
# S-A: a HOLD or the cutoff cancels a resting θ entry BEFORE this cycle's fill paths (the
# quote feed, each leg's price sync), not at the end-of-cycle sweep.
# S-B: the S2 carry and the S3 feed set, driven through the REAL poll cycle.

#: A weather leg dated ahead of the wall clock, so the poll loop's expiry filter keeps it.
LIVE_LEG = f"KXHIGHNY-{(datetime.now(UTC) + timedelta(days=3)).strftime('%y%b%d').upper()}-B55.5"


def _two_sided_book(cid: str) -> Any:
    from sibyl.markets.base import OrderBook, OrderBookLevel

    return OrderBook(
        contract_id=cid,
        yes_bids=[OrderBookLevel(price_cents=59, quantity=10)],
        yes_asks=[OrderBookLevel(price_cents=61, quantity=10)],
    )


def _resting_theta_entry(executor: TradeExecutor, server: ts.ThetaServer) -> None:
    sig = _theta_entry(server, cid=LIVE_LEG)
    executor._tracked["ord-0"] = TrackedOrder(
        signal=sig,
        order=Order(
            order_id="ord-0",
            contract_id=LIVE_LEG,
            side=Side.YES,
            price_cents=31,
            quantity=5,
            status=OrderStatus.OPEN,
        ),
        max_age_seconds=60,
        max_requotes=3,
        submitted_at=datetime.now(UTC),  # fresh: the end-of-cycle sweep alone is too late
    )


async def test_a_hold_mid_run_cancels_the_resting_entry_before_any_fill_path(
    tmp_path, monkeypatch
) -> None:
    """θ served, an entry rests; the canary demotes θ. In the very next cycle the entry is
    CANCELLED before the quote feed updates and before the leg's price sync (either could
    fill it), and nothing is resubmitted."""
    reg, name = _world(tmp_path, monkeypatch)
    server = _server(reg, {"now": datetime.now(UTC)})
    assert server.mode is ts.Mode.THETA
    trader, mocks = _make_trader(contract_ids=[LIVE_LEG])
    client = mocks["client"]
    executor = TradeExecutor(client, config=ExecutorConfig(max_retries=0))
    _resting_theta_entry(executor, server)
    seen: list[tuple[str, OrderStatus]] = []

    def status() -> OrderStatus:
        return executor._tracked["ord-0"].order.status

    client.cancel_order.side_effect = lambda oid: Order(
        order_id=oid,
        contract_id=LIVE_LEG,
        side=Side.YES,
        price_cents=31,
        quantity=5,
        status=OrderStatus.CANCELLED,
    )
    client.get_orderbook.side_effect = _two_sided_book
    client.set_price = MagicMock(side_effect=lambda cid, mid: seen.append(("set_price", status())))
    await trader.start()
    trader._executor = executor
    trader._theta_server = server
    feed = MagicMock()
    feed.update = AsyncMock(side_effect=lambda cids: seen.append(("price_feed", status())))
    trader._price_feed = feed
    reg.transition(name, version=1, expected="paper_active", to="deprecated", by="t")
    try:
        await trader._poll_cycle()
    finally:
        await trader.stop()
    assert server.mode is ts.Mode.HOLD
    assert seen == [("price_feed", OrderStatus.CANCELLED), ("set_price", OrderStatus.CANCELLED)]
    client.cancel_order.assert_awaited_once_with("ord-0")
    client.place_order.assert_not_called()


async def test_a_cutoff_passing_mid_cycle_cancels_before_that_legs_price_sync() -> None:
    """The cutoff can pass after the top-of-cycle check: the leg's own check, right before
    its price sync, judges its resting entries again."""
    trader, mocks = _make_trader(contract_ids=[LIVE_LEG])
    order: list[str] = []
    gate = MagicMock()
    gate.serving = False
    trader._theta_server = gate
    mocks["executor"].cancel_refused = AsyncMock(
        side_effect=lambda allowed, contract_id=None: order.append(f"cancel:{contract_id}") or []
    )
    mocks["client"].get_orderbook.side_effect = _two_sided_book
    mocks["client"].set_price = MagicMock(side_effect=lambda cid, mid: order.append(f"set:{cid}"))
    await trader.start()
    try:
        await trader._poll_cycle()
    finally:
        await trader.stop()
    assert order == ["cancel:None", f"cancel:{LIVE_LEG}", f"set:{LIVE_LEG}"]
    for call in mocks["executor"].cancel_refused.await_args_list:
        assert call.args[0] == gate.must_cancel


async def test_cancel_refused_cancels_only_refused_orders_and_never_requotes(
    tmp_path, monkeypatch
) -> None:
    reg, name = _world(tmp_path, monkeypatch)
    server = _server(reg, {"now": BEFORE})
    executor, client = _executor(_theta_entry(server), _theta_entry(server, exit=True))
    assert await executor.cancel_refused(server.must_cancel) == []
    reg.transition(name, version=1, expected="paper_active", to="deprecated", by="t")
    server.maybe_reload()
    assert await executor.cancel_refused(server.must_cancel, contract_id="other") == []
    assert await executor.cancel_refused(server.must_cancel) == ["ord-0"]  # the exit stands
    client.cancel_order.assert_awaited_once_with("ord-0")
    client.place_order.assert_not_called()


def test_an_exit_stands_even_when_the_gate_cannot_read_the_rest_of_the_signal() -> None:
    server = ts.ThetaServer(registry_factory=lambda: None, capability_path=None)
    server.maybe_reload()  # HOLD
    broken = SimpleNamespace(metadata={"exit": True})  # no contract_id at all
    assert server.entry_allowed(broken) is True
    assert server.must_cancel(broken) is False


def _exit_on_kc() -> Signal:
    return Signal(
        contract_id="KXNFL-KC",
        side=Side.NO,
        quantity=3,
        price_cents=40,
        edge_cents=0,
        model_prob=0.75,
        confidence=0.8,
        strategy="directional",
        metadata={"exit": True, "forecast_prob": 0.25},
    )


async def test_an_approved_exit_keeps_the_entrys_attribution_through_the_poll_cycle() -> None:
    """S-B / S2 through the REAL tick path: an exit priced by the other model is approved
    on a θ-serving book; the registry keeps the θ entry's prediction_id and model_id."""
    trader, _mocks = _make_trader(signals=[_exit_on_kc()], risk_approved=True)
    trader._theta_server = MagicMock()
    await trader.start()
    trader._signal_registry["KXNFL-KC"] = {
        "side": "yes",
        "metadata": {
            "prediction_id": "pid-entry",
            "model_id": THETA_ID,
            "model_version": 1,
            ts.THETA_SERVED_KEY: {"model_id": THETA_ID, "model_version": 1},
        },
        "model_id": THETA_ID,
    }
    try:
        await trader._poll_cycle()
    finally:
        await trader.stop()
    reg = trader._signal_registry["KXNFL-KC"]
    assert reg["side"] == "no", "the exit was approved and registered"
    assert reg["model_id"] == THETA_ID
    assert reg["metadata"]["prediction_id"] == "pid-entry"
    assert reg["metadata"]["model_id"] == THETA_ID
    assert reg["metadata"][ts.THETA_SERVED_KEY]["model_id"] == THETA_ID
    assert reg["metadata"]["exit"] is True  # the exit's own fields stay


async def test_control_without_the_sidecar_an_approved_exit_overwrites_as_before() -> None:
    trader, _mocks = _make_trader(signals=[_exit_on_kc()], risk_approved=True)
    await trader.start()
    trader._signal_registry["KXNFL-KC"] = {
        "side": "yes",
        "metadata": {"prediction_id": "pid-entry", "model_id": THETA_ID},
        "model_id": THETA_ID,
    }
    try:
        await trader._poll_cycle()
    finally:
        await trader.stop()
    assert trader._signal_registry["KXNFL-KC"]["side"] == "no"
    assert "prediction_id" not in trader._signal_registry["KXNFL-KC"]["metadata"]


async def test_the_poll_cycle_hands_the_theta_pass_the_loops_feed_set() -> None:
    """S-B / S3 through the REAL poll cycle: while θ is served, begin_cycle gets exactly the
    legs the loop feeds (H13: a zero last price, or a failed read, is not fed)."""
    from sibyl.markets.base import MarketError

    legs = ["KXNFL-A", "KXNFL-B", "KXNFL-C"]
    trader, mocks = _make_trader(contract_ids=legs)

    def md(cid: str) -> MarketData:
        if cid == "KXNFL-C":
            raise MarketError("not registered")
        return MarketData(
            contract_id=cid,
            last_price_cents=0 if cid == "KXNFL-B" else 60,
            yes_bid_cents=59,
            yes_ask_cents=61,
            volume_24h=10,
            open_interest=0,
        )

    mocks["client"].get_market_data.side_effect = md
    server = MagicMock()
    server.serving = True
    trader._theta_server = server
    await trader.start()
    try:
        await trader._poll_cycle()
    finally:
        await trader.stop()
    assert server.begin_cycle.call_args.kwargs["fed"] == {"KXNFL-A"}
    # The strategy itself was fed exactly that leg: the two agree.
    fed = [c.args[0] for c in mocks["strategy"].on_market_data.await_args_list]
    assert fed == ["KXNFL-A"]


async def test_while_not_serving_the_poll_cycle_reads_no_feed_set() -> None:
    trader, mocks = _make_trader()
    server = MagicMock()
    server.serving = False
    trader._theta_server = server
    await trader.start()
    try:
        await trader._poll_cycle()
    finally:
        await trader.stop()
    assert server.begin_cycle.call_args.kwargs["fed"] is None
    assert mocks["client"].get_market_data.await_count == 1  # the loop's own read only


# ── review round 3 ────────────────────────────────────────────────────────────────────
#
# Item 1: the three guards whose mutants survived. Item 2: an order of UNKNOWN nature (no
# exit tag and no θ stamp, e.g. restored from a checkpoint) is never cancelled.


async def test_a_cancel_fault_never_aborts_the_cycle_nor_reaches_the_kill_switch() -> None:
    """The swallow in ``_cancel_held_entries`` is load-bearing: the per-leg call sits inside
    the leg's ``except MarketError`` (which records an API error), and anything else would
    escape the cycle into the run loop's handler (which does too)."""
    trader, mocks = _make_trader(contract_ids=[LIVE_LEG])
    gate = MagicMock()
    gate.serving = False
    trader._theta_server = gate
    mocks["executor"].cancel_refused = AsyncMock(side_effect=RuntimeError("venue fault"))
    mocks["client"].get_orderbook.side_effect = _two_sided_book
    mocks["client"].set_price = MagicMock()
    await trader.start()
    try:
        await trader._poll_cycle()
    finally:
        await trader.stop()
    assert mocks["executor"].cancel_refused.await_count == 2  # top of cycle, then the leg
    mocks["client"].set_price.assert_called_once()  # the leg went on to its price sync
    mocks["strategy"].on_market_data.assert_awaited_once()
    mocks["executor"].sweep_stale_orders.assert_awaited_once()  # the cycle completed
    mocks["risk_manager"].record_api_error.assert_not_called()


async def test_a_refused_entry_whose_cancel_failed_is_left_out_of_the_stale_pass(
    tmp_path, monkeypatch
) -> None:
    """The sweep's exclusion of the orders it just refused: the refusal's cancel FAILS (a
    venue error), so the order stays active and stale. Without the exclusion the stale pass
    would cancel it again on its own and requote a held θ entry."""
    from sibyl.markets.base import MarketError

    reg, name = _world(tmp_path, monkeypatch)
    server = _server(reg, {"now": BEFORE})
    executor, client = _executor(_theta_entry(server))
    attempts: list[str] = []

    def cancel(oid: str) -> Order:
        attempts.append(oid)
        if len(attempts) == 1:
            raise MarketError("venue timeout")
        return Order(
            order_id=oid,
            contract_id=B,
            side=Side.YES,
            price_cents=31,
            quantity=5,
            status=OrderStatus.CANCELLED,
        )

    client.cancel_order.side_effect = cancel
    reg.transition(name, version=1, expected="paper_active", to="deprecated", by="t")
    server.maybe_reload()
    for gate in (server.sweep_gate(), {"must_cancel": server.must_cancel}):
        attempts.clear()
        executor._tracked["ord-0"].order.status = OrderStatus.OPEN
        assert await executor.sweep_stale_orders(**gate) == []
        assert attempts == ["ord-0"], "one attempt, the refusal's; the stale pass never ran"
        assert executor._tracked["ord-0"].order.is_active  # the failed cancel left it
        client.place_order.assert_not_called()


def _restored(executor: TradeExecutor, cid: str = LIVE_LEG) -> None:
    """A tracked order rebuilt from a checkpoint: no metadata, so no exit tag, no stamp."""
    assert (
        executor.restore_tracked_orders(
            [
                {
                    "order_id": "restored-0",
                    "contract_id": cid,
                    "side": "no",
                    "price_cents": 40,
                    "quantity": 3,
                    "status": "open",
                    "submitted_at": datetime.now(UTC).isoformat(),
                }
            ]
        )
        == 1
    )


@pytest.mark.parametrize("mode", ["theta", "hold"])
async def test_an_order_of_unknown_nature_is_never_cancelled(
    tmp_path, monkeypatch, mode: str
) -> None:
    """Item 2: a restored order carries no tags, so it may be an EXIT. Under θ or a HOLD
    neither the cancel points nor the sweep cancel it; only a positively identified θ
    entry is cancelled (here: the stamped one beside it, on a HOLD)."""
    reg, name = _world(tmp_path, monkeypatch)
    server = _server(reg, {"now": datetime.now(UTC)})
    executor, client = _executor(_theta_entry(server, cid=LIVE_LEG), stale=False)
    _restored(executor)
    if mode == "hold":
        reg.transition(name, version=1, expected="paper_active", to="deprecated", by="t")
        server.maybe_reload()
    restored = executor._tracked["restored-0"].signal
    assert server.must_cancel(restored) is False
    named = await executor.cancel_refused(server.must_cancel)
    named += await executor.cancel_refused(server.must_cancel, contract_id=LIVE_LEG)
    await executor.sweep_stale_orders(**server.sweep_gate())
    assert "restored-0" not in named
    assert executor._tracked["restored-0"].order.is_active
    cancelled = [c.args[0] for c in client.cancel_order.await_args_list]
    assert "restored-0" not in cancelled
    assert cancelled == (["ord-0"] if mode == "hold" else [])
    client.place_order.assert_not_called()


def test_only_a_stamped_non_exit_weather_order_is_ever_named_for_cancel(
    tmp_path, monkeypatch
) -> None:
    reg, name = _world(tmp_path, monkeypatch)
    server = _server(reg, {"now": BEFORE})
    stamped = _theta_entry(server)
    unstamped = _theta_entry(server)
    unstamped.metadata.pop(ts.THETA_SERVED_KEY)
    other_theta = _theta_entry(server)
    other_theta.metadata[ts.THETA_SERVED_KEY]["predictor_digest"] = "f" * 64
    tagged_exit = _theta_entry(server, stop_loss=True)
    assert [server.must_cancel(x) for x in (stamped, unstamped, other_theta, tagged_exit)] == [
        False,
        False,
        True,  # positively a θ entry, of a θ no longer served
        False,
    ]
    # The requote gate is the stricter one: an unstamped order is never placed again.
    assert server.entry_allowed(unstamped) is False
    reg.transition(name, version=1, expected="paper_active", to="deprecated", by="t")
    server.maybe_reload()
    assert [server.must_cancel(x) for x in (stamped, unstamped, tagged_exit)] == [
        True,
        False,
        False,
    ]


async def test_a_cancel_predicate_that_raises_names_nothing(tmp_path, monkeypatch) -> None:
    """``cancel_refused`` cancels only what it is TOLD to: a predicate fault keeps the order
    (it may be an exit). The requote gate is the fail-closed one (no new order)."""
    reg, _name = _world(tmp_path, monkeypatch)
    server = _server(reg, {"now": BEFORE})
    executor, client = _executor(_theta_entry(server))

    def broken(_signal: Signal) -> bool:
        raise RuntimeError("gate fault")

    assert await executor.cancel_refused(broken) == []
    client.cancel_order.assert_not_awaited()
    assert await executor.sweep_stale_orders(entry_allowed=broken) == []
    client.place_order.assert_not_called()  # stale, cancelled by its age, never requoted
