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


def _toml(tmp_path: Path, monitor: dict[str, Any] | None = None, **executor_overrides: Any) -> str:
    """Write a copy-trader TOML and return its path."""
    body = ["[executor]", "dry_run = true"]
    for k, v in executor_overrides.items():
        body.append(f"{k} = {json.dumps(v)}")
    body += ["", "[monitor]", "track_top_n = 5"]
    for k, v in (monitor or {}).items():
        body.append(f"{k} = {json.dumps(v)}")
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
    to an exact literal, and every key must be run by one of
    `paper_killswitch_daily_reset.BOOK_UNITS`). So if someone later deletes `day_basis="VENUE_UTC"`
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

    Layer 1 itself only reads `is_triggered`; the daily-loss and drawdown
    conditions live in `update_equity`, whose only other callers are
    `execution/live_trader.py` and `backtesting/walk_forward_live.py`. Nothing on
    the copy path is either, so without an explicit sync the switch's equity sits
    at its construction value forever and no trip can fire. This drives the real
    `_run()` loop for one cycle and asserts the call happened at all; the two
    tests after it pin the VALUE, which this one cannot (nothing has traded, so
    every addend is zero and the assertion below survives dropping them).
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
    # The position count is a real argument, not a placeholder.
    assert harness.equity_updates[0]["positions_open"] == 0
    # ...and the checkpoint describes the SAME book. This was the CLI argument
    # until round 4: with a `[executor] bankroll_cents` override the kill switch
    # was seated on 50_000 while the file recorded an initial equity of 10_000,
    # so the two disagreed about the book they were both reporting on.
    assert writes[0]["bankroll_cents"] == 50_000, (
        f"the checkpoint records a different bankroll from Layer 1: {writes[0]}"
    )


def test_the_equity_formula_carries_realized_and_a_signed_live_mark() -> None:
    """Pins the COMPOSITION of the equity number, which the loop test cannot.

    `test_the_kill_switch_equity_is_actually_fed` runs with nothing traded, so
    every addend is zero and dropping a term from the expression leaves it green
    — a surviving mutation the panel named. `_copy_equity_cents` is module-level
    precisely so the arithmetic can be driven with all three terms non-zero and
    both legs signed.
    """
    # A closed loser (-700) plus one open BUY: 10 @ 40c marked 55c -> +150c.
    assert (
        copy_cli._copy_equity_cents(
            bankroll_cents=10_000,
            realized_cents=-700,
            positions={"0xopen": 10},
            entries={"0xopen": (40, 0.0, "BUY")},
            marks={"0xopen": (40, 55)},
        )
        == 10_000 - 700 + 150
    )
    # A SELL leg marks the other way: 10 @ 60c marked 45c is also +150c.
    assert (
        copy_cli._copy_equity_cents(
            bankroll_cents=10_000,
            realized_cents=0,
            positions={"0xshort": 10},
            entries={"0xshort": (60, 0.0, "SELL")},
            marks={"0xshort": (60, 45)},
        )
        == 10_000 + 150
    )
    # An unquoted token is marked at its own entry: zero contribution, not a
    # guess in either direction.
    assert (
        copy_cli._copy_equity_cents(
            bankroll_cents=10_000,
            realized_cents=0,
            positions={"0xunquoted": 7},
            entries={"0xunquoted": (33, 0.0, "BUY")},
            marks={},
        )
        == 10_000
    )


def test_an_exit_is_not_counted_twice_in_the_equity_that_feeds_layer_one() -> None:
    """The defect the panel found in the first version of this PR.

    The exit path does `paper_realized_cents[0] += pnl`, pops the token from the
    executor's book, and only then persists. The first version fed the switch a
    `last_unrealized` cell written solely on the 60s heartbeat, so at that moment
    the closed position sat in BOTH the realized total and the stale mark. After
    a winning exit that overstates equity and delays a real daily-loss or
    drawdown trip — the fail-open direction. Reading the live book at call time
    is the fix, and this is the test that notices.
    """
    book = {"0xwinner": 10}
    entries = {"0xwinner": (40, 0.0, "BUY")}
    marks = {"0xwinner": (40, 90)}

    before = copy_cli._copy_equity_cents(
        bankroll_cents=10_000, realized_cents=0, positions=book, entries=entries, marks=marks
    )
    assert before == 10_500  # +500c unrealized on an open winner

    # The exit, exactly as the loop performs it: book the realized, drop the token.
    book.pop("0xwinner")
    entries.pop("0xwinner")
    after = copy_cli._copy_equity_cents(
        bankroll_cents=10_000, realized_cents=500, positions=book, entries=entries, marks=marks
    )
    assert after == 10_500, "the closed position is counted as realized AND as an open mark"
    assert after == before, "an exit at the mark must not move equity at all"


def test_a_re_entered_token_is_not_marked_against_its_previous_life() -> None:
    """Round-2 panel finding: marks are sticky and keyed by token id alone.

    Exit a token and re-enter the same `token_id` at a different price and the
    mark table still holds the previous position's quote. Until the next 60s
    refresh the new position would be marked against a basis it never had —
    wrong input to a latching kill switch. Storing each mark as
    `(entry_cents_when_marked, mark_cents)` catches every such mark: the basis
    it was taken on no longer matches, so it falls back to the entry price and
    contributes nothing.

    This pins the basis check as an EQUALITY, in both directions. A re-entry
    above the old basis and a re-entry below it are both wrong, and an ordering
    comparison only rejects one of them — `>=` here left the whole suite green
    until the below-basis case below was added, while applying a stale high mark
    to a cheap re-entry, which overstates equity and delays a Layer 1 trip.

    It does NOT cover a re-entry at the same integer cent; nothing in this pure
    function can, because the recorded basis genuinely matches. That case is
    closed one level up, by the loop popping the mark on the exit path —
    `test_an_exit_pops_the_marks_of_that_token_only`.
    """
    marks = {"0xtok": (40, 90)}  # marked 90c while the entry was 40c

    # Re-entered ABOVE the old basis, at 70c. The 90c quote belongs to the old
    # basis. (This case alone is satisfied by `<=` as well as by `==`.)
    assert (
        copy_cli._copy_equity_cents(
            bankroll_cents=10_000,
            realized_cents=0,
            positions={"0xtok": 10},
            entries={"0xtok": (70, 0.0, "BUY")},
            marks=marks,
        )
        == 10_000
    ), "the new position was marked against the previous life's quote"

    # Re-entered BELOW the old basis: 90c marked while the entry was 90c, now
    # re-entered at 40c. An ordering comparison accepts this one and books
    # (95-40)*10 = +550c of unrealized that no open position ever had.
    assert (
        copy_cli._copy_equity_cents(
            bankroll_cents=10_000,
            realized_cents=0,
            positions={"0xtok": 10},
            entries={"0xtok": (40, 0.0, "BUY")},
            marks={"0xtok": (90, 95)},
        )
        == 10_000
    ), "a stale HIGH mark was applied to a cheaper re-entry — equity overstated"

    # The same on the SELL leg, where the sign flips: a superseded basis must
    # fall back flat rather than book (60-20)*10 the wrong way round.
    assert (
        copy_cli._copy_equity_cents(
            bankroll_cents=10_000,
            realized_cents=0,
            positions={"0xshort": 10},
            entries={"0xshort": (60, 0.0, "SELL")},
            marks={"0xshort": (20, 25)},
        )
        == 10_000
    ), "a SELL leg was marked against a superseded basis"

    # Re-entered at the same 40c basis: the mark is genuinely about this
    # position, so it still applies. Sticky marks must survive a quiet cycle.
    assert (
        copy_cli._copy_equity_cents(
            bankroll_cents=10_000,
            realized_cents=0,
            positions={"0xtok": 10},
            entries={"0xtok": (40, 0.0, "BUY")},
            marks=marks,
        )
        == 10_500
    ), "a mark on the still-current basis must keep applying between refreshes"


def test_the_mark_table_is_pruned_to_the_open_book(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The table is keyed by token and refreshed forever, so it must be bounded.

    Drives two heartbeats: the first marks a held token, the second runs after it
    has left the book. Nothing outside the open book may survive the refresh.
    """
    import asyncio
    import os
    import signal as _sig

    seen_tables: list[dict[str, Any]] = []

    real_equity = copy_cli._copy_equity_cents

    def _spy(**kw: Any) -> int:
        seen_tables.append(dict(kw["marks"]))
        return real_equity(**kw)

    monkeypatch.setattr(copy_cli, "_copy_equity_cents", _spy)
    monkeypatch.setattr(copy_cli, "_write_copy_state", lambda p, **kw: None)
    # Pruning happens at the top of the heartbeat, so it takes two of them: one
    # to record the mark while the token is held, one after it has left.
    monkeypatch.setattr(copy_cli, "_STATS_INTERVAL_S", 0.0)

    ipc = tmp_path / "ipc"
    ipc.mkdir()
    signals = ipc / "leader_signals.json"
    signals.write_text(
        json.dumps(
            {
                "signals": [
                    {"token_id": "0xgone", "current_yes_bid": 58, "current_yes_ask": 62},
                    {"token_id": "0xkept", "current_yes_bid": 88, "current_yes_ask": 92},
                ]
            }
        )
    )

    ticks: list[int] = []

    from sibyl.domains.crypto import polymarket_wallet_monitor as pwm

    class _Monitor:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def run_once(self) -> None:
            executor = harness.executors[0]
            ticks.append(1)
            if len(ticks) == 1:
                executor._positions["0xgone"] = 5
                executor._position_entries["0xgone"] = (50, 0.0, "BUY")
                executor._positions["0xkept"] = 2
                executor._position_entries["0xkept"] = (80, 0.0, "BUY")
            elif all(t in (seen_tables[-1] if seen_tables else {}) for t in ("0xgone", "0xkept")):
                # Both are marked. Now let one leave the book the way an exit
                # leaves it, and take every quote away, so the next heartbeat
                # exercises pruning and stickiness at once.
                executor._positions.pop("0xgone", None)
                executor._position_entries.pop("0xgone", None)
                signals.write_text(json.dumps({"signals": []}))
            elif seen_tables and "0xgone" not in seen_tables[-1] and "0xkept" in seen_tables[-1]:
                os.kill(os.getpid(), _sig.SIGTERM)

    monkeypatch.setattr(pwm, "PolymarketWalletMonitor", _Monitor)
    monkeypatch.setattr(asyncio, "run", _REAL_ASYNCIO_RUN, raising=True)

    copy_cli.copy_run_impl(
        config=_toml(tmp_path, monitor={"priority_poll_interval_s": 0.01}),
        bankroll=10_000,
        kelly_cap=0.12,
        min_convergence=1,
        top_n=5,
        poll=0.01,
        ipc_dir=str(ipc),
        live=False,
    )

    assert any("0xgone" in t for t in seen_tables), (
        "the held token was never marked, so this test proves nothing about pruning"
    )
    assert "0xgone" not in seen_tables[-1], (
        f"a mark outlived the position it belongs to: {seen_tables[-1]}"
    )
    # The other half of the same refresh: a token that is STILL held keeps its
    # last quote even though this cycle has none. Sticky marks are the
    # deliberate difference from the per-pass loop this replaced; clearing the
    # table each refresh would silently mark every quiet position flat.
    assert seen_tables[-1].get("0xkept") == (80, 90), (
        f"a held token lost its mark when the quote went away: {seen_tables[-1]}"
    )


def test_the_loop_hands_the_switch_the_live_book_not_a_snapshot(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The wiring half: the formula above must be fed the CURRENT dicts.

    Seeds restored realized P&L and an open position from inside the running
    loop, then lets the shutdown sync fire, so the assertion covers both terms
    arriving from live state rather than from constants.
    """
    import asyncio
    import os
    import signal as _sig

    monkeypatch.setattr(copy_cli, "_write_copy_state", lambda p, **kw: None)
    monkeypatch.setattr(copy_cli, "_restore_copy_realized_cents", lambda _p: -700)

    from sibyl.domains.crypto import polymarket_wallet_monitor as pwm

    class _SeedingMonitor:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def run_once(self) -> None:
            executor = harness.executors[0]
            executor._positions["0xheld"] = 4
            executor._position_entries["0xheld"] = (25, 0.0, "BUY")
            os.kill(os.getpid(), _sig.SIGTERM)

    monkeypatch.setattr(pwm, "PolymarketWalletMonitor", _SeedingMonitor)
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

    last = harness.equity_updates[-1]
    # 10_000 bankroll - 700 restored realized + 0 (held token has no quote yet).
    assert last["current_equity_cents"] == 9_300
    assert last["positions_open"] == 1, "positions_open is a live count, not a constant"


def test_a_real_exit_through_the_loop_does_not_double_count_into_layer_one(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The regression test for the folded defect, driven end to end.

    The unit test above pins the arithmetic; this one pins that the loop cannot
    reintroduce the stale cell. It runs two real executor cycles:

      cycle 1 — position open and marked at 90c. The heartbeat fires (last_stats
                starts at 0.0), so any cached-unrealized implementation records
                +500c here.
      cycle 2 — the position exits at the mark. Realized becomes +500c and the
                token is popped, so the book is empty and equity must be 10_500.
                An implementation that added a cached unrealized would report
                11_000 — the same +500c counted as realized and as an open mark.

    That divergence is the whole defect, and it only appears at a per-exit sync
    that follows a heartbeat, which is why neither the pure-function test nor the
    shutdown-only tests can see it.
    """
    import asyncio
    import os
    import signal as _sig

    checkpoints: list[dict[str, Any]] = []
    monkeypatch.setattr(copy_cli, "_write_copy_state", lambda p, **kw: checkpoints.append(kw))
    monkeypatch.setattr(copy_cli, "_shadow_ledger_copy_realized", lambda *a, **k: None)

    ipc = tmp_path / "ipc"
    ipc.mkdir()
    # A quote for the held token. It is deliberately NOT a well-formed
    # LeaderSignal, so `LeaderSignal(**...)` raises and the loop skips execution
    # — but the raw dict still feeds the mark table, which is what we want.
    (ipc / "leader_signals.json").write_text(
        json.dumps(
            {"signals": [{"token_id": "0xheld", "current_yes_bid": 88, "current_yes_ask": 92}]}
        )
    )

    calls: list[int] = []

    def _exit_on_the_second_cycle(token_id: str, price: int, ttr: float) -> dict | None:
        calls.append(1)
        if len(calls) == 1:
            return None  # cycle 1: hold, let the heartbeat mark the book
        return {"quantity": 10, "exit_price_cents": 90, "reason": "test_exit"}

    from sibyl.domains.crypto import polymarket_wallet_monitor as pwm

    class _SeedingMonitor:
        """Seeds the book on its first tick, then ends the run once the exit fired.

        Shutdown has to come from here, not from the exit stub: after the exit
        the token is popped, so the exit-management loop has nothing to iterate
        and `should_exit_position` is never called again.
        """

        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def run_once(self) -> None:
            executor = harness.executors[0]
            if not calls and "0xheld" not in executor._positions:
                executor._positions["0xheld"] = 10
                executor._position_entries["0xheld"] = (40, 0.0, "BUY")
                monkeypatch.setattr(executor, "should_exit_position", _exit_on_the_second_cycle)
            elif len(calls) >= 2 and not executor._positions:
                os.kill(os.getpid(), _sig.SIGTERM)

    monkeypatch.setattr(pwm, "PolymarketWalletMonitor", _SeedingMonitor)
    monkeypatch.setattr(asyncio, "run", _REAL_ASYNCIO_RUN, raising=True)

    copy_cli.copy_run_impl(
        config=_toml(
            tmp_path, monitor={"priority_poll_interval_s": 0.01}, enable_exit_management=True
        ),
        bankroll=10_000,
        kelly_cap=0.12,
        min_convergence=1,
        top_n=5,
        poll=0.01,
        ipc_dir=str(ipc),
        live=False,
    )

    fed = [u["current_equity_cents"] for u in harness.equity_updates]
    assert len(fed) >= 2, f"expected a heartbeat sync and a per-exit sync, got {fed}"
    assert fed[0] == 10_500, f"cycle-1 heartbeat should mark the open winner: {fed}"
    assert fed[1] == 10_500, (
        f"cycle-2 per-exit sync double-counted the closed position: {fed} "
        "(11_000 means realized and a stale mark are both being added)"
    )
    assert all(v == 10_500 for v in fed), f"equity drifted across syncs: {fed}"

    # The checkpoint is marked by the same function at the same instant. Reading
    # the 60s cell here would write 500c of unrealized for a book that holds
    # nothing, so the file and the kill switch would describe different books.
    assert checkpoints[1]["realized_cents"] == 500
    assert checkpoints[1]["unrealized_cents"] == 0, (
        f"the checkpoint still carries the closed position: {checkpoints[1]}"
    )


def test_an_exit_pops_the_marks_of_that_token_only(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Round-3/4 panel findings, both on the exit-path pop, in one sequence.

    (a) The basis pairing cannot cover a same-cent re-entry. Marks are keyed by
        token id and are sticky. Exit a token and re-enter it at the SAME
        integer cent and the recorded basis matches again, so the DEAD
        position's quote is applied to the live one. Nothing inside
        `_copy_equity_cents` can see this — the basis it recorded is genuinely
        the basis now in force — and the heartbeat prune cannot rescue it
        either, because a re-entry puts the token back in the open book.

    (b) The pop must take THAT TOKEN'S mark and no other. Round 4 measured
        `last_marks.pop(token_id, None)` -> `last_marks.clear()` surviving the
        whole suite: one token exiting would erase every other open position's
        mark, and each of those would then read as flat. On an under-water book
        that overstates equity and delays a Layer 1 trip — the same fail-open
        this PR exists to close, reintroduced by the fix for it.

    Two tokens, and every state below is a DIFFERENT number, so no assertion is
    satisfied by the wrong one:

      cycle 1  A = 10 @ 40c quoted 88/92 -> mark 90c -> +500c
               B = 10 @ 50c quoted 58/62 -> mark 60c -> +100c
               heartbeat marks both. Equity 10_000 + 0 + 500 + 100 = 10_600.
      cycle 2  A exits at 70c. Realized +300c; A and A's mark are popped, and
               B keeps its mark. Equity 10_000 + 300 + 100 = 10_400.
               `clear()` instead of `pop` drops B too and reports 10_300.
      cycle 3  A is re-entered at the SAME 40c. The heartbeat cannot fire again
               (`_STATS_INTERVAL_S` is 60s and `last_stats` latched in cycle 1),
               so A is unquoted and must contribute NOTHING.
               Equity 10_000 + 300 + 0 + 100 = 10_400.
               Without the pop, A's dead (40, 90) mark matches the new basis and
               books +500c a second time: 10_900.
    """
    import asyncio
    import os
    import signal as _sig

    checkpoints: list[dict[str, Any]] = []
    monkeypatch.setattr(copy_cli, "_write_copy_state", lambda p, **kw: checkpoints.append(kw))
    monkeypatch.setattr(copy_cli, "_shadow_ledger_copy_realized", lambda *a, **k: None)

    ipc = tmp_path / "ipc"
    ipc.mkdir()
    (ipc / "leader_signals.json").write_text(
        json.dumps(
            {
                "signals": [
                    {"token_id": "0xheld", "current_yes_bid": 88, "current_yes_ask": 92},
                    {"token_id": "0xother", "current_yes_bid": 58, "current_yes_ask": 62},
                ]
            }
        )
    )

    calls: list[int] = []
    reentered: list[int] = []

    def _exit_a_once_the_book_is_marked(token_id: str, price: int, ttr: float) -> dict | None:
        """Exit A, but not before the heartbeat has actually marked both legs.

        Gating on the observed equity rather than on a cycle count is what makes
        the sequence independent of how the monitor and executor tasks interleave:
        until 10_600 has been fed to Layer 1, the marks this test is about do not
        exist yet, and exiting early would prove nothing.
        """
        calls.append(1)
        if token_id != "0xheld" or reentered:
            return None
        if not any(u["current_equity_cents"] == 10_600 for u in harness.equity_updates):
            return None
        return {"quantity": 10, "exit_price_cents": 70, "reason": "test_exit"}

    from sibyl.domains.crypto import polymarket_wallet_monitor as pwm

    class _SeedingMonitor:
        """Opens both legs, re-opens A after its exit, then ends the run."""

        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def run_once(self) -> None:
            executor = harness.executors[0]
            if not calls and not executor._positions:
                executor._positions["0xheld"] = 10
                executor._position_entries["0xheld"] = (40, 0.0, "BUY")
                executor._positions["0xother"] = 10
                executor._position_entries["0xother"] = (50, 0.0, "BUY")
                monkeypatch.setattr(
                    executor, "should_exit_position", _exit_a_once_the_book_is_marked
                )
            elif "0xheld" not in executor._positions and not reentered:
                reentered.append(1)
                # Same token, same integer cent — the basis check matches again.
                executor._positions["0xheld"] = 10
                executor._position_entries["0xheld"] = (40, 0.0, "BUY")
            elif reentered:
                os.kill(os.getpid(), _sig.SIGTERM)

    monkeypatch.setattr(pwm, "PolymarketWalletMonitor", _SeedingMonitor)
    monkeypatch.setattr(asyncio, "run", _REAL_ASYNCIO_RUN, raising=True)

    copy_cli.copy_run_impl(
        config=_toml(
            tmp_path, monitor={"priority_poll_interval_s": 0.01}, enable_exit_management=True
        ),
        bankroll=10_000,
        kelly_cap=0.12,
        min_convergence=1,
        top_n=5,
        poll=0.01,
        ipc_dir=str(ipc),
        live=False,
    )

    assert reentered, "A was never re-entered — the test never reached its own case"
    fed = [u["current_equity_cents"] for u in harness.equity_updates]
    assert fed[0] == 10_600, f"cycle-1 heartbeat should mark BOTH open legs (+500 and +100): {fed}"
    assert 10_400 in fed, (
        f"after A's exit the book is 10_000 + 300 realized + B's 100 mark: {fed} "
        "(10_300 means the exit cleared B's mark as well as A's)"
    )
    assert fed[-1] == 10_400, (
        f"the re-entered A inherited its dead mark: {fed} "
        "(10_900 means the exited mark was never popped)"
    )
    assert 10_300 not in fed, f"B's mark was dropped by A's exit: {fed}"
    assert 10_900 not in fed, f"a dead mark was applied to the re-entered A: {fed}"

    # The checkpoint is marked by the same function at the same instant, so a
    # stale or over-cleared mark shows up there too, not only in the risk layer.
    assert checkpoints[-1]["realized_cents"] == 300
    assert checkpoints[-1]["unrealized_cents"] == 100, (
        f"the final open book is B's +100c alone: {checkpoints[-1]}"
    )


def test_exiting_a_never_quoted_token_still_flushes_the_checkpoint(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The `None` default on the exit-path `last_marks.pop` is load-bearing.

    A held token that never appears in `raw_signals` is never marked, so at its
    exit there is no entry in `last_marks` to remove. `pop(token_id)` without a
    default would raise `KeyError` there — after `paper_realized_cents` has been
    incremented and the executor's dicts popped, but BEFORE the durable
    `_persist_copy_state()` two lines below. The executor cycle's
    `except Exception` would swallow it, so the visible symptom is not a crash:
    it is a realized P&L that stayed in memory and never reached the checkpoint,
    which is exactly the ledger-above-checkpoint drift the ADR-013 soak flags.

    Round 4 measured `pop(token_id, None)` -> `pop(token_id)` surviving the
    whole suite, because every other test marks a token before exiting it.

    Three flushes are expected: the cycle-1 heartbeat, the per-exit flush, and
    the shutdown flush. Dropping the default costs the middle one.
    """
    import asyncio
    import os
    import signal as _sig

    checkpoints: list[dict[str, Any]] = []
    monkeypatch.setattr(copy_cli, "_write_copy_state", lambda p, **kw: checkpoints.append(kw))
    monkeypatch.setattr(copy_cli, "_shadow_ledger_copy_realized", lambda *a, **k: None)

    ipc = tmp_path / "ipc"
    ipc.mkdir()
    # The feed carries a DIFFERENT token, so the held one is never quoted and
    # never marked — `ipc_path.exists()` is still true, so the refresh does run.
    (ipc / "leader_signals.json").write_text(
        json.dumps(
            {
                "signals": [
                    {"token_id": "0xsomeoneelse", "current_yes_bid": 10, "current_yes_ask": 12}
                ]
            }
        )
    )

    calls: list[int] = []

    def _exit_on_the_second_check(token_id: str, price: int, ttr: float) -> dict | None:
        calls.append(1)
        if len(calls) == 2:
            return {"quantity": 10, "exit_price_cents": 55, "reason": "test_exit"}
        return None

    from sibyl.domains.crypto import polymarket_wallet_monitor as pwm

    class _SeedingMonitor:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def run_once(self) -> None:
            executor = harness.executors[0]
            if not calls and not executor._positions:
                executor._positions["0xunquoted"] = 10
                executor._position_entries["0xunquoted"] = (40, 0.0, "BUY")
                monkeypatch.setattr(executor, "should_exit_position", _exit_on_the_second_check)
            elif len(calls) >= 2 and not executor._positions:
                os.kill(os.getpid(), _sig.SIGTERM)

    monkeypatch.setattr(pwm, "PolymarketWalletMonitor", _SeedingMonitor)
    monkeypatch.setattr(asyncio, "run", _REAL_ASYNCIO_RUN, raising=True)

    copy_cli.copy_run_impl(
        config=_toml(
            tmp_path, monitor={"priority_poll_interval_s": 0.01}, enable_exit_management=True
        ),
        bankroll=10_000,
        kelly_cap=0.12,
        min_convergence=1,
        top_n=5,
        poll=0.01,
        ipc_dir=str(ipc),
        live=False,
    )

    assert len(calls) >= 2, "the exit never fired"
    realized = [c["realized_cents"] for c in checkpoints]
    assert realized.count(150) >= 2, (
        f"the exit's own durable flush is missing — only the shutdown flush "
        f"carries the +150c: {realized}. `pop(token_id)` without a default "
        "raises on a token that was never marked."
    )
    # The unquoted token contributed nothing while it was open, so the
    # heartbeat's flush is flat rather than marked.
    assert realized[0] == 0 and checkpoints[0]["unrealized_cents"] == 0


def test_a_resting_order_is_not_marked_before_its_position_exists(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Round-4 panel finding: the refresh must mark off the OPEN BOOK, not off entries.

    `CopyTradeExecutor` writes the entry unconditionally on the live path but
    the position only when the venue says "filled" — `_positions[...]` sits
    inside `if getattr(result, "status", "filled") == "filled":` while
    `_position_entries[...]` is set after it, outside the guard. A resting order
    therefore leaves an entry behind with no position.

    If the heartbeat marked off `_position_entries`, it would take a quote for a
    position that does not exist yet. When the order later fills at that same
    entry price the recorded basis matches, so the basis pairing waves it
    through and a mark taken before the position existed is applied to it.
    Gating both the prune and the refresh on `_positions` with a positive
    quantity makes that unrepresentable.

      cycle 1  entry for 0xresting at 40c, NO position. The feed quotes it
               88/92. The heartbeat must NOT mark it. Equity 10_000.
      cycle 2  the order fills: 10 @ the same 40c. Nothing has re-quoted it —
               the heartbeat is 60s and already latched — so it must contribute
               NOTHING. Equity 10_000.

    Marking off entries books (90-40)*10 and reports 10_500.
    """
    import asyncio
    import os
    import signal as _sig

    monkeypatch.setattr(copy_cli, "_write_copy_state", lambda p, **kw: None)
    monkeypatch.setattr(copy_cli, "_shadow_ledger_copy_realized", lambda *a, **k: None)

    ipc = tmp_path / "ipc"
    ipc.mkdir()
    (ipc / "leader_signals.json").write_text(
        json.dumps(
            {"signals": [{"token_id": "0xresting", "current_yes_bid": 88, "current_yes_ask": 92}]}
        )
    )

    filled: list[int] = []

    from sibyl.domains.crypto import polymarket_wallet_monitor as pwm

    class _RestingThenFillingMonitor:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def run_once(self) -> None:
            executor = harness.executors[0]
            if "0xresting" not in executor._position_entries:
                # The resting order: an entry with no position behind it.
                executor._position_entries["0xresting"] = (40, 0.0, "BUY")
                # Never exit: this test is about marks, and a real profit-take
                # would move equity through REALIZED and mask the mark.
                monkeypatch.setattr(executor, "should_exit_position", lambda *a, **k: None)
            elif not filled and harness.equity_updates:
                # The heartbeat has run. Now the order fills, at the same basis.
                filled.append(1)
                executor._positions["0xresting"] = 10
            elif filled:
                os.kill(os.getpid(), _sig.SIGTERM)

    monkeypatch.setattr(pwm, "PolymarketWalletMonitor", _RestingThenFillingMonitor)
    monkeypatch.setattr(asyncio, "run", _REAL_ASYNCIO_RUN, raising=True)

    copy_cli.copy_run_impl(
        config=_toml(
            tmp_path, monitor={"priority_poll_interval_s": 0.01}, enable_exit_management=True
        ),
        bankroll=10_000,
        kelly_cap=0.12,
        min_convergence=1,
        top_n=5,
        poll=0.01,
        ipc_dir=str(ipc),
        live=False,
    )

    assert filled, "the resting order never filled — the test never reached its own case"
    fed = [u["current_equity_cents"] for u in harness.equity_updates]
    assert fed, "no equity was ever fed to Layer 1"
    assert all(v == 10_000 for v in fed), (
        f"a mark was taken for a position that did not exist yet: {fed} "
        "(10_500 means the refresh marked off _position_entries, not the open book)"
    )


def test_a_one_sided_book_marks_at_the_side_the_leg_would_close_against(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Round-4/5 panel findings on the same line, pulling in opposite directions.

    The refresh originally read
    `(s.get("current_yes_bid", ep) + s.get("current_yes_ask", ep)) // 2`. With
    both sides absent that returns the entry — a flat leg, harmless. With
    exactly ONE absent it blends a published quote with our own basis and
    produces a price nobody quoted (round 4, Kimi).

    Round 4 fixed that by SKIPPING a one-sided snapshot. Round 5 showed that is
    worse in the case that matters (Gemini, Grok, DeepSeek, GLM, independently):
    a book goes one-sided precisely when the market falls through it, and
    skipping leaves the previous, higher mark standing — or leaves the leg flat
    — exactly when Layer 1 needs to see the loss.

    So: mark at the side the leg would CLOSE against. A long sells into the bid.
    That is a real published price AND the one it could realise.

    The declining case below separates all three implementations:

        BUY 10 @ 40c, the feed carries a bid of 12c and no ask.
          close-at-bid (this code) -> (12-40)*10  ->  9_720   the loss is seen
          the old blend            -> ((12+40)//2 - 40)*10    ->  9_860
          skip the snapshot        -> unquoted, flat          -> 10_000
    """
    import asyncio
    import os
    import signal as _sig

    monkeypatch.setattr(copy_cli, "_write_copy_state", lambda p, **kw: None)
    monkeypatch.setattr(copy_cli, "_shadow_ledger_copy_realized", lambda *a, **k: None)

    ipc = tmp_path / "ipc"
    ipc.mkdir()
    # A bid well below the entry, and no ask at all — the market fell through
    # the book and only the bid side is left.
    (ipc / "leader_signals.json").write_text(
        json.dumps({"signals": [{"token_id": "0xonesided", "current_yes_bid": 12}]})
    )

    from sibyl.domains.crypto import polymarket_wallet_monitor as pwm

    class _SeedingMonitor:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def run_once(self) -> None:
            executor = harness.executors[0]
            if not executor._positions:
                executor._positions["0xonesided"] = 10
                executor._position_entries["0xonesided"] = (40, 0.0, "BUY")
                monkeypatch.setattr(executor, "should_exit_position", lambda *a, **k: None)
            elif harness.equity_updates:
                os.kill(os.getpid(), _sig.SIGTERM)

    monkeypatch.setattr(pwm, "PolymarketWalletMonitor", _SeedingMonitor)
    monkeypatch.setattr(asyncio, "run", _REAL_ASYNCIO_RUN, raising=True)

    copy_cli.copy_run_impl(
        config=_toml(
            tmp_path, monitor={"priority_poll_interval_s": 0.01}, enable_exit_management=True
        ),
        bankroll=10_000,
        kelly_cap=0.12,
        min_convergence=1,
        top_n=5,
        poll=0.01,
        ipc_dir=str(ipc),
        live=False,
    )

    fed = [u["current_equity_cents"] for u in harness.equity_updates]
    assert fed, "no equity was ever fed to Layer 1"
    assert all(v == 9_720 for v in fed), (
        f"a one-sided book was not marked at the closable side: {fed} "
        "(9_860 is the old (12+40)//2 blend; 10_000 means the snapshot was skipped "
        "and the loss is invisible to Layer 1)"
    )


def test_a_one_sided_book_with_no_closable_side_does_not_mark(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The other half: a long with only an ASK has nothing it could sell into.

    There is no published price for closing this leg, so it keeps whatever mark
    it had — here, none — rather than taking the ask, which is what someone else
    would charge us to BUY more. Taking it would book unrealized on a price this
    position cannot realise.
    """
    import asyncio
    import os
    import signal as _sig

    monkeypatch.setattr(copy_cli, "_write_copy_state", lambda p, **kw: None)
    monkeypatch.setattr(copy_cli, "_shadow_ledger_copy_realized", lambda *a, **k: None)

    ipc = tmp_path / "ipc"
    ipc.mkdir()
    (ipc / "leader_signals.json").write_text(
        json.dumps({"signals": [{"token_id": "0xaskonly", "current_yes_ask": 92}]})
    )

    from sibyl.domains.crypto import polymarket_wallet_monitor as pwm

    class _SeedingMonitor:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def run_once(self) -> None:
            executor = harness.executors[0]
            if not executor._positions:
                executor._positions["0xaskonly"] = 10
                executor._position_entries["0xaskonly"] = (40, 0.0, "BUY")
                monkeypatch.setattr(executor, "should_exit_position", lambda *a, **k: None)
            elif harness.equity_updates:
                os.kill(os.getpid(), _sig.SIGTERM)

    monkeypatch.setattr(pwm, "PolymarketWalletMonitor", _SeedingMonitor)
    monkeypatch.setattr(asyncio, "run", _REAL_ASYNCIO_RUN, raising=True)

    copy_cli.copy_run_impl(
        config=_toml(
            tmp_path, monitor={"priority_poll_interval_s": 0.01}, enable_exit_management=True
        ),
        bankroll=10_000,
        kelly_cap=0.12,
        min_convergence=1,
        top_n=5,
        poll=0.01,
        ipc_dir=str(ipc),
        live=False,
    )

    fed = [u["current_equity_cents"] for u in harness.equity_updates]
    assert fed, "no equity was ever fed to Layer 1"
    assert all(v == 10_000 for v in fed), (
        f"a long leg was marked at the ask, a price it cannot close against: {fed} "
        "(10_520 is (92-40)*10)"
    )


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


def test_the_printed_banner_says_which_layers_are_inert(
    harness: _Captured, capsys: pytest.CaptureFixture[str]
) -> None:
    """The banner string itself, not just the state behind it.

    The test above asserts RiskManager internals and never reads stdout, so
    restoring the old "layers 2-6 enforced" line stayed green — a surviving
    mutation the panel named. The operator reads the line, not the internals.
    """
    _run_cli()
    printed = capsys.readouterr().out

    assert "L1 kill switch" in printed
    assert "L2 position limits" in printed
    assert "inert" in printed
    # The specific false promise this PR deleted must not come back.
    assert "layers 2-6 enforced" not in printed


def test_open_positions_carries_each_leg_to_the_side_the_ladder_reads(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`"BUY"`/`"SELL"` in the executor's tuple -> `Side` on the `Position`.

    `test_position_limits_see_the_executors_open_book` only saturates the book
    and checks the refusal, so mapping every leg to `Side.YES` survived it. A
    short leg booked as long is a sign error in whatever the ladder nets.
    """
    _run_cli()
    executor = harness.executors[0]
    rm = harness.risk_managers[0]

    executor._positions["0xlong"] = 3
    executor._position_entries["0xlong"] = (30, 0.0, "BUY")
    executor._positions["0xshort"] = 4
    executor._position_entries["0xshort"] = (70, 0.0, "SELL")
    # A zero-quantity token and one with no entry row are both dropped.
    executor._positions["0xclosed"] = 0
    executor._position_entries["0xclosed"] = (50, 0.0, "BUY")
    executor._positions["0xorphan"] = 5

    seen: list[Any] = []
    real_check = rm.check_signal

    def _spy(signal: Any, *a: Any, **kw: Any) -> Any:
        seen.append(kw.get("positions"))
        return real_check(signal, *a, **kw)

    monkeypatch.setattr(rm, "check_signal", _spy)
    harness.executor_kwargs[0]["risk_check_fn"](_signal_dict())

    passed = {p.contract_id: p for p in seen[0]}
    assert set(passed) == {"0xlong", "0xshort"}
    assert passed["0xlong"].side is Side.YES
    assert passed["0xshort"].side is Side.SELL
    assert passed["0xshort"].quantity == 4
    assert passed["0xshort"].avg_entry_cents == 70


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


# ---------------------------------------------------------------------------
# The entrypoint production actually runs
# ---------------------------------------------------------------------------


def test_the_real_cli_command_builds_the_ladder_and_places_every_argument(
    harness: _Captured, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`sibyl copy run` — the command gmk starts — driven through Typer.

    Every other test in this file calls `copy_run_impl` with keywords. The thing
    that runs in production is one layer above, and it hands those eight values
    over POSITIONALLY::

        copy_run_impl(config, bankroll, kelly_cap, min_convergence, top_n, poll,
                      ipc_dir, live)

    Probed 2026-09-11, user unit `sibyl-paper-copy-trader.service` on gmk,
    `ActiveState=active`, `SubState=running`, started Fri 2026-09-11 11:03:04 EDT::

        ExecStart=... argv[]=/home/sibyl/sibyl/.venv/bin/sibyl copy run
                            --config /etc/sibyl/paper_copy_trader.toml

    So that untested hop is the whole live path. Three of the eight are `int`
    and two are `float`; transposing any pair type-checks, passes mypy, and
    every keyword-calling test in this file stays green. The values below are
    therefore deliberately distinct — no two are equal, and none equals a
    default — so a swap lands on an assertion instead of on the book. `live` is
    pinned in both directions because that is the one whose transposition spends
    real money.

    One of the eight, `poll`, has no destination this harness can read: it is
    only ever the `wait_for` timeout inside the loop coroutine, and the harness
    closes that coroutine instead of running it. A transposition involving
    `poll` is still caught, because the other member of any such pair moves onto
    an asserted destination and every value here is distinct and off-default —
    but the pin is indirect, and the name's "every argument" means every
    argument reaches its destination, not that every one has its own assert.
    """
    from typer.testing import CliRunner

    from sibyl.cli import app
    from sibyl.domains.crypto import polymarket_wallet_monitor as pwm

    seen_monitor_cfg: list[Any] = []
    real_mon_cfg = pwm.WalletMonitorConfig

    def _record_mon_cfg(**kw: Any) -> Any:
        cfg = real_mon_cfg(**kw)
        seen_monitor_cfg.append(cfg)
        return cfg

    monkeypatch.setattr(pwm, "WalletMonitorConfig", _record_mon_cfg)

    # No `--config`: a TOML's `[executor]`/`[monitor]` tables override the CLI
    # (that precedence is pinned separately, on the bankroll), and here the
    # point is the CLI values themselves reaching their destinations.
    ipc = str(tmp_path / "ipc-from-the-cli")
    result = CliRunner().invoke(
        app,
        [
            "copy",
            "run",
            "--bankroll",
            "54321",
            "--kelly-cap",
            "0.07",
            "--min-convergence",
            "3",
            "--top-n",
            "11",
            "--poll",
            "0.5",
            "--ipc-dir",
            ipc,
        ],
    )

    assert result.exit_code == 0, f"`sibyl copy run` failed: {result.output}\n{result.exception}"

    # The defect this file exists for, reached through the real entrypoint.
    assert len(harness.executors) == 1
    assert harness.executor_kwargs[0]["risk_check_fn"] is not None, (
        "the production command wired the executor with risk_check_fn=None"
    )
    assert harness.risk_manager_kwargs[0]["bankroll_cents"] == 54_321

    # Each argument at its own destination.
    cfg = harness.executors[0].config
    assert cfg.bankroll_cents == 54_321
    assert cfg.kelly_fraction_cap == 0.07
    assert cfg.min_convergence == 3
    assert cfg.ipc_dir == ipc
    assert seen_monitor_cfg[0].track_top_n == 11
    assert seen_monitor_cfg[0].ipc_dir == ipc

    # `live` defaults to dry run, and `--live` is the only thing that clears it.
    assert cfg.dry_run is True, "`sibyl copy run` without --live built a LIVE book"

    # `--ipc-dir` is passed here too, and not for symmetry: without it the
    # executor falls back to `IPC_BASE_DIR` ("/tmp/sibyl-dx"), and
    # `CopyTradeExecutor.__init__` calls `_load_pnl_state()`, which reads
    # `copy_pnl_state.json` from that directory when one is present. That path
    # is live on a developer box, so the assertion below would depend on host
    # state this test never wrote.
    live_result = CliRunner().invoke(
        app,
        [
            "copy",
            "run",
            "--bankroll",
            "54321",
            "--ipc-dir",
            str(tmp_path / "ipc-live"),
            "--live",
        ],
    )
    assert live_result.exit_code == 0, live_result.output
    assert harness.executors[1].config.dry_run is False, "--live did not reach the executor"
