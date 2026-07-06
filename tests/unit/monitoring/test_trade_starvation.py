"""Tests for the observe-only trade-starvation tripwire."""

from __future__ import annotations

from sibyl.monitoring.trade_starvation import StarvationVerdict, check_trade_starvation


def _healthy_cycle(orders: int = 1) -> dict:
    return {"orders_placed": orders, "signals_generated": 3, "errors": []}


def _dead_cycle() -> dict:
    return {"orders_placed": 0, "signals_generated": 0, "errors": []}


def _funds_error_cycle() -> dict:
    return {
        "orders_placed": 0,
        "signals_generated": 1,
        "errors": ["403 insufficient buying power"],
    }


# The verbatim dx-paper error line from the 2026-07-06 gmk incident this
# tripwire exists to catch — locks the marker heuristic against real evidence.
_REAL_INCIDENT_ERR = (
    'KILLED: [AUTH_FAILED] Alpaca 403 Forbidden: {"code":40310000,'
    '"message":"insufficient options buying power for cash-secured put '
    '(required: 28490.01, available: 0)","options_buying_power":"0"}'
)


def test_marker_matches_real_gmk_incident_string() -> None:
    from sibyl.monitoring.trade_starvation import _is_hard_stop_error

    assert _is_hard_stop_error(_REAL_INCIDENT_ERR) is True


def test_real_incident_shape_starves_on_no_orders() -> None:
    # The actual incident: 30 cycles, 0 orders, 0 signals, each carrying the
    # KILLED/403 line. The hard-stop check runs FIRST (FIX 4), so this is
    # caught as "insufficient_funds_loop" rather than falling through to a
    # signals-based no-orders/quiet-market branch — the naive "0 signals ⇒
    # quiet" reading would otherwise have MISSED the very incident this
    # tripwire exists to catch.
    cycles = [
        {"orders_placed": 0, "signals_generated": 0, "errors": [_REAL_INCIDENT_ERR]}
        for _ in range(30)
    ]
    v = check_trade_starvation(cycles, min_cycles=30)
    assert v.starved is True
    assert v.reason == "insufficient_funds_loop"


def test_real_incident_string_trips_funds_loop_branch() -> None:
    # Half the cycles carry the real incident line but the loop still places a
    # few orders → exercises the insufficient_funds_loop branch (not no-orders).
    cycles = [
        {"orders_placed": 0, "signals_generated": 0, "errors": [_REAL_INCIDENT_ERR]}
        if i % 2 == 0
        else {"orders_placed": 1, "signals_generated": 1, "errors": []}
        for i in range(30)
    ]
    v = check_trade_starvation(cycles, min_cycles=30, insufficient_funds_frac=0.5)
    assert v.starved is True
    assert v.reason == "insufficient_funds_loop"


def _killed_cycle() -> dict:
    return {"orders_placed": 0, "signals_generated": 0, "errors": ["KillSwitch tripped: KILLED"]}


# --- starved: zero orders ----------------------------------------------------


def test_quiet_market_no_orders_no_signals_not_starved() -> None:
    """Zero orders AND zero signals across the window -> legitimately quiet
    market (nothing to trade), NOT starved."""
    cycles = [_dead_cycle() for _ in range(30)]
    v = check_trade_starvation(cycles, min_cycles=30)
    assert isinstance(v, StarvationVerdict)
    assert v.starved is False
    assert v.reason == "quiet_market"
    assert v.n_cycles == 30
    assert v.orders_in_window == 0
    assert v.last_order_cycle is None


def test_starved_no_orders_even_with_signals_generated() -> None:
    """Signals were generated but nothing was placed — still starved (this is
    exactly the incident shape: the loop is alive, scoring, just never fills)."""
    cycles = [{"orders_placed": 0, "signals_generated": 5, "errors": []} for _ in range(35)]
    v = check_trade_starvation(cycles, min_cycles=30)
    assert v.starved is True
    assert v.reason == "no_orders_despite_signals"


def test_no_orders_despite_signals_starves() -> None:
    """30 cycles, 0 orders, nonzero signals, no errors -> starved,
    "no_orders_despite_signals" (real starvation, distinct from a quiet
    market where signals are also 0)."""
    cycles = [{"orders_placed": 0, "signals_generated": 3, "errors": []} for _ in range(30)]
    v = check_trade_starvation(cycles, min_cycles=30)
    assert v.starved is True
    assert v.reason == "no_orders_despite_signals"


# --- starved: insufficient buying-power / 403 / AUTH_FAILED loop -------------


def test_starved_insufficient_funds_403_loop() -> None:
    # A trickle of orders keeps orders_in_window > 0, but the bulk of cycles
    # are 403-looping on insufficient buying power.
    cycles = [_funds_error_cycle() for _ in range(28)] + [_healthy_cycle(), _healthy_cycle()]
    v = check_trade_starvation(cycles, min_cycles=30)
    assert v.starved is True
    assert v.reason == "insufficient_funds_loop"
    assert v.orders_in_window == 2
    assert v.last_order_cycle == 29  # last cycle in the list placed an order


def test_bare_killed_marker_alone_does_not_trip_funds_loop() -> None:
    """FIX 3 (panel review) dropped bare "killed" as a hard-stop marker: a
    KillSwitch can trip for reasons that have nothing to do with a
    recoverable buying-power condition (daily loss, drawdown, IPC halt, ...),
    so a loose "killed" substring over-matched. Without a more specific
    marker (buying power / buying_power / auth_failed / bare 403) and with
    no signals generated either, this now correctly degrades to
    "quiet_market" rather than a false "insufficient_funds_loop" alarm."""
    cycles = [_killed_cycle() for _ in range(30)]
    v = check_trade_starvation(cycles, min_cycles=30)
    assert v.starved is False
    assert v.reason == "quiet_market"


def test_starved_auth_failed_loop() -> None:
    cycles = [
        {
            "orders_placed": 0,
            "signals_generated": 0,
            "errors": ["broker AUTH_FAILED: token expired"],
        }
        for _ in range(30)
    ]
    v = check_trade_starvation(cycles, min_cycles=30)
    assert v.starved is True
    # FIX 4 reorders the checks: the hard-stop/marker branch runs FIRST now,
    # so an AUTH_FAILED-tagged loop is caught as insufficient_funds_loop
    # (previously the zero-orders check ran first and both were true).
    assert v.reason == "insufficient_funds_loop"


def test_not_starved_below_insufficient_funds_frac_threshold() -> None:
    """Fewer than half the cycles carry the hard-stop marker -> not flagged as
    an insufficient-funds loop (orders exist, so the zero-orders path doesn't fire)."""
    cycles = [_funds_error_cycle() for _ in range(10)] + [_healthy_cycle() for _ in range(20)]
    v = check_trade_starvation(cycles, min_cycles=30, insufficient_funds_frac=0.5)
    assert v.starved is False
    assert v.reason == "healthy"


# --- healthy ------------------------------------------------------------------


def test_healthy_recent_nonzero_orders() -> None:
    cycles = [_healthy_cycle() for _ in range(30)]
    v = check_trade_starvation(cycles, min_cycles=30)
    assert v.starved is False
    assert v.reason == "healthy"
    assert v.orders_in_window == 30
    assert v.last_order_cycle == 29


def test_healthy_mixed_quiet_and_active_cycles() -> None:
    # Some quiet cycles (no signals, no errors) interleaved with active ones —
    # not a starvation signature, just a normal quiet market.
    cycles = [_dead_cycle() if i % 3 else _healthy_cycle() for i in range(30)]
    v = check_trade_starvation(cycles, min_cycles=30)
    assert v.starved is False
    assert v.reason == "healthy"
    assert v.orders_in_window > 0


# --- insufficient history -----------------------------------------------------


def test_insufficient_history_below_min_cycles() -> None:
    cycles = [_dead_cycle() for _ in range(10)]
    v = check_trade_starvation(cycles, min_cycles=30)
    assert v.starved is False
    assert v.reason == "insufficient_history"
    assert v.n_cycles == 10
    assert v.last_order_cycle is None


def test_insufficient_history_empty_list() -> None:
    v = check_trade_starvation([], min_cycles=30)
    assert v.starved is False
    assert v.reason == "insufficient_history"
    assert v.n_cycles == 0
    assert v.orders_in_window == 0
    assert v.last_order_cycle is None


def test_insufficient_history_tracks_last_order_even_though_short() -> None:
    cycles = [_healthy_cycle(), _dead_cycle(), _dead_cycle()]
    v = check_trade_starvation(cycles, min_cycles=30)
    assert v.reason == "insufficient_history"
    assert v.last_order_cycle == 0
    assert v.orders_in_window == 1


# --- indeterminate (fail-soft, malformed input) --------------------------------


def test_indeterminate_on_none_input() -> None:
    v = check_trade_starvation(None, min_cycles=30)  # type: ignore[arg-type]
    assert v == StarvationVerdict(False, "indeterminate", 0, None, 0)


def test_indeterminate_on_non_list_input() -> None:
    v = check_trade_starvation("not a list", min_cycles=30)  # type: ignore[arg-type]
    assert v == StarvationVerdict(False, "indeterminate", 0, None, 0)


def test_never_raises_on_malformed_cycle_entries() -> None:
    """Individual malformed cycle records (non-dict, missing keys, wrong
    types) degrade gracefully field-by-field rather than raising."""
    cycles: list[dict] = [
        {},  # missing everything
        {"orders_placed": None, "errors": None},
        {"orders_placed": "not-an-int", "errors": "not-a-list"},
        {"orders_placed": 2, "errors": [None, 123, "insufficient funds"]},
    ] * 8  # 32 cycles, >= min_cycles
    v = check_trade_starvation(cycles, min_cycles=30)
    assert isinstance(v, StarvationVerdict)
    assert v.starved in (True, False)  # must not raise; some verdict is produced


def test_never_raises_on_non_dict_elements_in_list() -> None:
    cycles = [None, 1, "x", [], {"orders_placed": 1, "errors": []}] * 10
    v = check_trade_starvation(cycles, min_cycles=30)  # type: ignore[arg-type]
    assert isinstance(v, StarvationVerdict)


# --- min_cycles / insufficient_funds_frac knobs --------------------------------


def test_custom_min_cycles_window() -> None:
    cycles = [_healthy_cycle() for _ in range(10)]
    v = check_trade_starvation(cycles, min_cycles=5)
    assert v.starved is False
    assert v.reason == "healthy"
    assert v.n_cycles == 5


def test_custom_insufficient_funds_frac_threshold() -> None:
    # 40% hard-stop cycles: not starved at the default 0.5 threshold, but
    # starved once the caller lowers the threshold to 0.3.
    cycles = [_funds_error_cycle() for _ in range(12)] + [_healthy_cycle() for _ in range(18)]
    healthy = check_trade_starvation(cycles, min_cycles=30, insufficient_funds_frac=0.5)
    assert healthy.starved is False

    strict = check_trade_starvation(cycles, min_cycles=30, insufficient_funds_frac=0.3)
    assert strict.starved is True
    assert strict.reason == "insufficient_funds_loop"
