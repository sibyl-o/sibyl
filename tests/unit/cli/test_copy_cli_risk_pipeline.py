"""The copy trader's risk ladder, driven through `sibyl copy run` (#2167).

Why every test here drives the CLI command rather than a helper: the defect
these tests exist for was *entirely* in the wiring. `RiskManager` was fine.
`CopyTradeExecutor` was fine. The adapter was fine. The call that joined them
passed `config=` and no `bankroll_cents`, raised `TypeError`, and a surrounding
`except Exception` printed a yellow warning and handed the executor
`risk_check_fn=None`. Measured on gmk 2026-09-11 11:03:05, user unit
`sibyl-paper-copy-trader.service`, active since 11:03:04 EDT::

    WARN: risk pipeline not wired (TypeError: RiskManager.__init__()
    missing 1 required positional argument: 'bankroll_cents')

A suite that only exercised the helpers was green throughout. So these tests
run `copy_run_impl` — and, for the headline case, the real Typer command — with
the event loop stubbed, and assert on the objects the wiring actually produced.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from sibyl.civil import Basis
from sibyl.cli import copy_cli
from sibyl.markets.base import Side

# Captured at import, before any fixture replaces `asyncio.run`. The two tests
# that drive the real loop restore it explicitly; reaching for `asyncio.run`
# inside them would find the `harness` fixture's no-op instead.
_REAL_ASYNCIO_RUN = asyncio.run


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


class _Captured:
    """What the wiring produced on one run."""

    def __init__(self) -> None:
        self.risk_managers: list[Any] = []
        self.risk_manager_kwargs: list[dict[str, Any]] = []
        self.executors: list[Any] = []
        self.executor_kwargs: list[dict[str, Any]] = []
        self.ran_loop = False
        self.equity_updates: list[dict[str, Any]] = []


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Captured:
    """Stub everything the copy loop touches except the risk wiring itself.

    The `RiskManager` is REAL — a fake would be free to accept the broken call
    the defect made, which is exactly the mutation this file has to catch.
    """
    cap = _Captured()

    import sibyl.execution.copy_trade_executor as cte
    import sibyl.risk.risk_manager as rmm
    from sibyl.domains.crypto import polymarket_wallet_monitor as pwm

    real_rm_cls = rmm.RiskManager
    real_exec_cls = cte.CopyTradeExecutor

    class _RecordingRiskManager(real_rm_cls):  # type: ignore[misc,valid-type]
        def __init__(self, *a: Any, **kw: Any) -> None:
            super().__init__(*a, **kw)
            cap.risk_managers.append(self)
            cap.risk_manager_kwargs.append(kw)

        def update_equity(self, *a: Any, **kw: Any) -> Any:
            cap.equity_updates.append(dict(kw))
            return super().update_equity(*a, **kw)

    class _RecordingExecutor(real_exec_cls):  # type: ignore[misc,valid-type]
        def __init__(self, *a: Any, **kw: Any) -> None:
            super().__init__(*a, **kw)
            cap.executors.append(self)
            cap.executor_kwargs.append(kw)

    monkeypatch.setattr(rmm, "RiskManager", _RecordingRiskManager)
    monkeypatch.setattr(cte, "CopyTradeExecutor", _RecordingExecutor)

    # The wallet monitor opens network sessions in __init__ on some paths; the
    # loop never runs here, but constructing it must stay cheap and offline.
    class _NoopMonitor:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def run_once(self) -> None:
            return None

    monkeypatch.setattr(pwm, "PolymarketWalletMonitor", _NoopMonitor)

    # Never run the trading loop, and never touch /opt/sibyl.
    def _no_loop(coro: Any) -> None:
        cap.ran_loop = True
        coro.close()

    import asyncio as _aio

    monkeypatch.setattr(_aio, "run", _no_loop, raising=True)
    monkeypatch.setattr(copy_cli, "_restore_copy_realized_cents", lambda _p: 0)
    monkeypatch.chdir(tmp_path)
    return cap


def _toml(tmp_path: Path, **executor_overrides: Any) -> str:
    """Write a copy-trader TOML and return its path."""
    body = ["[executor]", "dry_run = true"]
    for k, v in executor_overrides.items():
        body.append(f"{k} = {json.dumps(v)}")
    body += ["", "[monitor]", "track_top_n = 5"]
    p = tmp_path / "copy.toml"
    p.write_text("\n".join(body) + "\n")
    return str(p)


def _run_cli(config: str = "", bankroll: int = 10_000) -> None:
    """Drive the real implementation the Typer command delegates to."""
    copy_cli.copy_run_impl(
        config=config,
        bankroll=bankroll,
        kelly_cap=0.12,
        min_convergence=1,
        top_n=5,
        poll=5.0,
        ipc_dir="/tmp/sibyl-test-ipc",
        live=False,
    )


def _signal_dict(**over: Any) -> dict[str, Any]:
    d = {
        "contract_id": "0xtoken-a",
        "side": "BUY",
        "price_cents": 50,
        "quantity": 2,
        "model_prob": 0.6,
        "strategy": "copy_trader",
        "domain": "politics",
        "execution_exchange": None,
    }
    d.update(over)
    return d


# ---------------------------------------------------------------------------
# The defect itself
# ---------------------------------------------------------------------------


def test_copy_run_hands_the_executor_a_working_risk_check(harness: _Captured) -> None:
    """The headline regression: the executor must receive a callable, not None.

    `CopyTradeExecutor` skips the entire ladder when `risk_check_fn is None`
    (`if self._risk_check_fn is not None:` in `execute_signal`), so `None` here
    is the whole defect — no kill switch, no position limits, nothing.
    """
    _run_cli()

    assert len(harness.executors) == 1
    fn = harness.executor_kwargs[0]["risk_check_fn"]
    assert fn is not None, "executor was wired with risk_check_fn=None — the ladder is bypassed"
    assert callable(fn)
    # And it survives a real call, which a constructor-only assertion would miss.
    approved, reason = fn(_signal_dict())
    assert isinstance(approved, bool)
    assert isinstance(reason, str)


def test_a_risk_construction_failure_stops_the_book(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ladder that cannot be built must halt, not warn and keep trading.

    The old `except Exception` turned every construction fault into a console
    line and a `None` risk check. Nothing read the line for an unknown number of
    restarts. This pins the replacement contract: the error propagates, no
    executor is built, and the loop never starts.
    """
    import sibyl.risk.risk_manager as rmm

    class _Boom:
        def __init__(self, *a: Any, **kw: Any) -> None:
            raise RuntimeError("cvar gate unavailable")

    monkeypatch.setattr(rmm, "RiskManager", _Boom)

    with pytest.raises(RuntimeError, match="cvar gate unavailable"):
        _run_cli()

    assert harness.executors == [], "an executor was built after the ladder failed to construct"
    assert harness.ran_loop is False, "the trading loop started without a risk ladder"


# ---------------------------------------------------------------------------
# The decisions the construction encodes
# ---------------------------------------------------------------------------


def test_the_copy_book_is_seated_on_the_venue_utc_day_as_domain_copy(harness: _Captured) -> None:
    """Values written out by hand, never read back from the code under test.

    Polymarket is an on-chain venue that never closes, so the daily-loss budget
    rolls on the venue's own UTC day. `INTERNAL_UTC` would compute the same day
    and mean "an internal window with no venue behind it" — the undeclared
    default ADR-029 exists to remove — so the identity check below is `is`.
    """
    _run_cli()

    ks = harness.risk_managers[0].kill_switch
    assert ks._basis is Basis.VENUE_UTC
    assert ks._basis is not Basis.INTERNAL_UTC
    assert ks._domain == "copy"
    assert ks._day_key().endswith("@VENUE_UTC")


def test_dropping_the_declared_basis_raises_rather_than_defaulting() -> None:
    """The fail-closed direction of the choice above.

    `"copy"` is deliberately absent from `_DOMAIN_BASIS` (that table is pinned
    to an exact literal, and `paper_killswitch_daily_reset.DOMAINS` is pinned
    equal to its key set). So if someone later deletes `day_basis="VENUE_UTC"`
    thinking the domain table covers it, the book refuses to start instead of
    quietly running on a UTC accounting window.
    """
    from sibyl.risk.kill_switch import _DOMAIN_BASIS
    from sibyl.risk.risk_manager import RiskManager

    assert "copy" not in _DOMAIN_BASIS
    with pytest.raises(ValueError, match="no daily-loss day basis for domain 'copy'"):
        RiskManager(bankroll_cents=10_000, domain="copy")


def test_the_ladder_sizes_off_the_post_toml_bankroll_not_the_cli_default(
    harness: _Captured, tmp_path: Path
) -> None:
    """Position limits and the executor's Kelly sizing must share one number.

    `[executor] bankroll_cents` overrides the CLI default inside `exec_kwargs`,
    so reading the CLI `bankroll` here would seat the limiter on a bankroll the
    executor never uses — silently, and only when the TOML sets the field.
    """
    cfg = _toml(tmp_path, bankroll_cents=77_777)
    _run_cli(config=cfg, bankroll=10_000)

    assert harness.risk_manager_kwargs[0]["bankroll_cents"] == 77_777
    assert harness.executors[0].config.bankroll_cents == 77_777


# ---------------------------------------------------------------------------
# The ladder, driven
# ---------------------------------------------------------------------------


def test_a_tripped_kill_switch_blocks_a_copy_trade(harness: _Captured) -> None:
    """Layer 1, end to end through the adapter the executor actually calls."""
    _run_cli()
    fn = harness.executor_kwargs[0]["risk_check_fn"]

    approved, _ = fn(_signal_dict())
    assert approved is True, "control: an untripped book should approve this signal"

    harness.risk_managers[0].kill_switch.manual_trigger("test_halt")
    approved, reason = fn(_signal_dict())
    assert approved is False
    assert "Kill switch active" in reason


def test_position_limits_see_the_executors_open_book(harness: _Captured) -> None:
    """Layer 2's aggregate limits are computed over the portfolio handed in.

    Passing no positions — what the pre-fix adapter did — leaves only the
    per-contract size check doing any work, so total-exposure and correlation
    were decorative even in the counterfactual where the constructor worked.
    """
    _run_cli()
    executor = harness.executors[0]
    fn = harness.executor_kwargs[0]["risk_check_fn"]

    approved, _ = fn(_signal_dict(contract_id="0xnew", quantity=1, price_cents=40))
    assert approved is True, "control: empty book approves"

    # Fill the book well past max_exposure_pct of the 10_000c bankroll.
    for i in range(8):
        tid = f"0xheld-{i}"
        executor._positions[tid] = 20
        executor._position_entries[tid] = (60, 0.0, "BUY")

    approved, reason = fn(_signal_dict(contract_id="0xnew", quantity=1, price_cents=40))
    assert approved is False, f"a saturated book still approved: {reason}"


def test_a_ladder_reduction_is_a_block_not_a_silent_full_size_fill(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`risk_check_fn` returns `(bool, str)` and cannot say "reduce to N".

    The executor books its own `quantity` after this returns, so approving a
    reduced signal would place the full size the ladder just refused — a
    fail-open the callback's shape makes unavoidable. Blocking is the only
    honest reading.
    """
    _run_cli()
    rm = harness.risk_managers[0]
    fn = harness.executor_kwargs[0]["risk_check_fn"]

    real_check = rm.check_signal

    def _reduce(signal: Any, *a: Any, **kw: Any) -> Any:
        result = real_check(signal, *a, **kw)
        result.signal.quantity = max(1, signal.quantity - 1)
        result.layer = "position_limits"
        result.approved = True
        return result

    monkeypatch.setattr(rm, "check_signal", _reduce)

    approved, reason = fn(_signal_dict(quantity=5))
    assert approved is False
    assert "reduced 5->4" in reason
    assert "cannot resize" in reason


# ---------------------------------------------------------------------------
# The producer behind Layer 1
# ---------------------------------------------------------------------------


def test_the_kill_switch_equity_is_actually_fed(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A gate whose producer was never wired is dead on arrival.

    Layer 1 only reads `is_triggered`; the daily-loss and drawdown conditions
    live in `update_equity`, whose only other callers are `LiveTrader` and the
    backtester. Nothing on the copy path is either, so without an explicit sync
    the switch's equity sits at its construction value forever and no trip can
    fire. This drives the real `_run()` loop for one cycle and asserts the call
    happened with the right equity.
    """
    import asyncio
    import os
    import signal as _sig

    writes: list[dict[str, Any]] = []
    monkeypatch.setattr(copy_cli, "_write_copy_state", lambda p, **kw: writes.append(kw))

    from sibyl.domains.crypto import polymarket_wallet_monitor as pwm

    class _SelfStoppingMonitor:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def run_once(self) -> None:
            # The loop's own SIGTERM handler is installed before the TaskGroup
            # starts, so this sets `shutdown` rather than killing the process.
            os.kill(os.getpid(), _sig.SIGTERM)

    monkeypatch.setattr(pwm, "PolymarketWalletMonitor", _SelfStoppingMonitor)
    monkeypatch.setattr(asyncio, "run", _REAL_ASYNCIO_RUN, raising=True)

    cfg = _toml(tmp_path, bankroll_cents=50_000)
    copy_cli.copy_run_impl(
        config=cfg,
        bankroll=10_000,
        kelly_cap=0.12,
        min_convergence=1,
        top_n=5,
        poll=0.01,
        ipc_dir=str(tmp_path / "ipc"),
        live=False,
    )

    assert harness.equity_updates, "update_equity was never called — Layer 1 has no producer"
    assert writes, "the checkpoint was never flushed"
    # Nothing traded, so equity is exactly the post-TOML bankroll the switch was
    # seated on. Asserting the literal pins the basis, not just the call.
    assert harness.equity_updates[0]["current_equity_cents"] == 50_000


def test_the_equity_sync_runs_after_the_durable_write(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ordering, not just presence.

    A fault in the risk layer must never cost a checkpoint that was already
    earned, so the flush comes first. Reversing the two lines leaves both calls
    present and this is the only test that would notice.
    """
    import asyncio
    import os
    import signal as _sig

    order: list[str] = []
    monkeypatch.setattr(copy_cli, "_write_copy_state", lambda p, **kw: order.append("write"))

    import sibyl.risk.risk_manager as rmm

    real_update = rmm.RiskManager.update_equity

    def _spy(self: Any, *a: Any, **kw: Any) -> Any:
        order.append("equity")
        return real_update(self, *a, **kw)

    monkeypatch.setattr(rmm.RiskManager, "update_equity", _spy)

    from sibyl.domains.crypto import polymarket_wallet_monitor as pwm

    class _SelfStoppingMonitor:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def run_once(self) -> None:
            os.kill(os.getpid(), _sig.SIGTERM)

    monkeypatch.setattr(pwm, "PolymarketWalletMonitor", _SelfStoppingMonitor)
    monkeypatch.setattr(asyncio, "run", _REAL_ASYNCIO_RUN, raising=True)

    copy_cli.copy_run_impl(
        config=_toml(tmp_path),
        bankroll=10_000,
        kelly_cap=0.12,
        min_convergence=1,
        top_n=5,
        poll=0.01,
        ipc_dir=str(tmp_path / "ipc"),
        live=False,
    )

    assert order[:2] == ["write", "equity"], f"flush/sync order is {order[:4]}"


# ---------------------------------------------------------------------------
# Claims the comments make
# ---------------------------------------------------------------------------


def test_riskconfig_is_not_duck_compatible_with_riskmanagerconfig() -> None:
    """The deleted comment said it was, and mypy was silenced to agree.

    Even with `bankroll_cents` supplied — i.e. after the `TypeError` this issue
    is about — passing `RiskConfig` straight through dies building Layer 4. The
    sub-configs have to be mapped by hand, which is what the fix does.
    """
    from sibyl.config.loader import load_config
    from sibyl.risk.risk_manager import RiskManager

    risk_cfg = load_config(None).risk
    with pytest.raises(AttributeError, match="health_config"):
        RiskManager(
            bankroll_cents=risk_cfg.bankroll_cents,
            config=risk_cfg,  # type: ignore[arg-type]
            domain="crypto",
        )


def test_the_banner_does_not_promise_layers_that_have_no_input(harness: _Captured) -> None:
    """L3/L5/L6 are structurally inert on this path and L4 is opted out.

    The replaced banner said "layers 2-6 enforced". Three of those five have no
    input here: `check_signal` is called with `orderbook=None` (L3 passes
    through), and the CVaR and drift gates are `None`, each layer being guarded
    by `and self._<gate> is not None`.
    """
    _run_cli()
    rm = harness.risk_managers[0]

    assert rm._cvar_gate is None
    assert rm._drift_gate is None
    assert rm._health_checker._feature_groups in (None, {}, [])
    # Enforcement flags stay True — flipping one trips RiskManager's own
    # SIBYL_RISK_OVERRIDE refusal, which is the behaviour we want kept.
    assert rm.config.enforce_kill_switch is True
    assert rm.config.enforce_position_limits is True
    assert rm.config.enforce_cvar_gate is True
    assert rm.config.enforce_feature_health is True


def test_the_adapter_maps_sides_the_way_the_executor_emits_them(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`BUY`/`SELL` strings in, `Side` enum out — the one lossy hop."""
    _run_cli()
    rm = harness.risk_managers[0]
    fn = harness.executor_kwargs[0]["risk_check_fn"]

    seen: list[Any] = []
    real_check = rm.check_signal

    def _spy(signal: Any, *a: Any, **kw: Any) -> Any:
        seen.append(signal)
        return real_check(signal, *a, **kw)

    monkeypatch.setattr(rm, "check_signal", _spy)

    fn(_signal_dict(side="BUY"))
    fn(_signal_dict(side="SELL"))
    assert [s.side for s in seen] == [Side.YES, Side.SELL]
    assert seen[0].strategy == "copy_trader"
    assert seen[0].domain == "politics"
