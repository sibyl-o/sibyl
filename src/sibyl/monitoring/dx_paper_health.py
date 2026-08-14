"""Degenerate-output detector for the OCaml dx-paper CSP options engine.

dx-paper (sibyl-dx-paper.service) runs the CSP (cash-secured put) "wheel" strategy
— NOT a delta hedger, despite the legacy config filename. It writes a fresh
heartbeat.json every cycle, so the 60s dashboard heartbeat check sees it as healthy
— even while it runs cycle after cycle placing ZERO orders (the audit found it
crash-looping on failed Alpaca quotes, heartbeat-fresh-before-crash,
signals_generated:0; the 2026-06-29 review found 74 cycles / 0 orders because the
feed universe and the Festina conviction gate were disjoint sets). process-watchdog
only counts restarts (>3/1h) and has no concept of zero output, so a ~30-50min slow
flap or a quietly-producing-nothing engine is invisible.

The checkpoint (data/dx_paper_alpaca_checkpoint.json) persists ``cycle_count`` and
``total_orders``. A healthy CSP engine advances both; the degenerate signature is
``cycle_count`` advancing while ``total_orders`` stays flat — the engine is alive but
selling nothing. This is the pure activity core; the CLI owns the sidecar + freshness.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class DxPaperSnapshot:
    cycle_count: int
    total_orders: int
    equity_cents: int | None
    # Administrative kill-latch (checkpoint kill_switch_state): a latched engine
    # still cycles but CANNOT place orders, so cycles-without-orders is the
    # operator's chosen posture there, not degenerate output (#1724).
    killed: bool = False
    kill_reason: str | None = None


@dataclass(frozen=True)
class DxPaperHealth:
    cycles_advanced: int
    orders_advanced: int
    consecutive_idle: int
    bootstrap: bool
    degenerate: bool
    reason: str


def snapshot_from_checkpoint(checkpoint: Mapping[str, object]) -> DxPaperSnapshot:
    """Pull the activity counters from a dx-paper checkpoint dict."""

    def _int(key: str, default: int = 0) -> int:
        val = checkpoint.get(key, default)
        if isinstance(val, bool) or not isinstance(val, (int, float, str)):
            return default
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    eq = checkpoint.get("total_equity_cents")
    equity = None
    if isinstance(eq, (int, float)):
        equity = int(eq)
    ks = checkpoint.get("kill_switch_state")
    killed = False
    kill_reason: str | None = None
    if isinstance(ks, Mapping):
        killed = ks.get("killed") is True
        reason = ks.get("reason")
        if isinstance(reason, str) and reason:
            kill_reason = reason
    return DxPaperSnapshot(
        cycle_count=_int("cycle_count"),
        total_orders=_int("total_orders"),
        equity_cents=equity,
        killed=killed,
        kill_reason=kill_reason,
    )


def assess_dx_paper(
    current: DxPaperSnapshot,
    *,
    prior_cycle: int | None,
    prior_orders: int | None,
    prior_idle: int,
    window: int = 2,
) -> DxPaperHealth:
    """Flag the engine running cycles while placing no orders.

    ``degenerate`` is True when ``cycle_count`` advanced but ``total_orders`` did not,
    for ``window`` consecutive checks (a single quiet check is not yet a fault — a
    CSP seller can legitimately have nothing to do for one interval). Bootstrap (no
    prior baseline) never alarms; the caller writes the baseline and moves on.
    """
    if prior_cycle is None or prior_orders is None:
        return DxPaperHealth(0, 0, 0, True, False, "bootstrap (baseline written, no alert)")

    cyc_adv = current.cycle_count - prior_cycle
    ord_adv = current.total_orders - prior_orders
    # "idle" = the engine progressed (ran cycles) but submitted no new orders. If
    # cycles did NOT advance either, the engine is stuck/dead — the CLI's checkpoint
    # freshness check owns that case; here we focus on alive-but-no-output.
    idle_now = cyc_adv > 0 and ord_adv <= 0
    consecutive = (prior_idle + 1) if idle_now else 0
    degenerate = consecutive >= window

    if not idle_now:
        reason = f"ok: +{cyc_adv} cycles, +{ord_adv} orders since last check"
    elif degenerate:
        reason = (
            f"DEGENERATE: +{cyc_adv} cycles but 0 new orders for {consecutive} "
            f"consecutive checks — dx-paper is selling nothing"
        )
    else:
        reason = f"idle ({cyc_adv} cycles, 0 orders) — {consecutive}/{window} before alarm"
    return DxPaperHealth(cyc_adv, ord_adv, consecutive, False, degenerate, reason)
