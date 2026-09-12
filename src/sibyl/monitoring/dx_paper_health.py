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
    # The engine restarted between checks, so the two counter deltas above span
    # two lifetimes and measure nothing. A third state: neither healthy nor
    # degenerate — UNMEASURABLE (#1864).
    restarted: bool = False
    # The engine is kill-latched: it cycles, but CANNOT place an order whatever
    # the counters say. This is a STATE read straight off the checkpoint, not a
    # delta, so unlike every other field here it is knowable on a bootstrap
    # check and across a restart — the two intervals where the delta-based
    # verdict has nothing to say (#1848).
    latched: bool = False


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


def _with_latch(reason: str, current: DxPaperSnapshot) -> str:
    """Lead ``reason`` with the kill-latch fact when the engine is latched.

    The latch is prepended rather than substituted because the two facts answer
    different questions: the latch says the engine *cannot* trade and why, the
    delta narrative says whether it is otherwise alive and cycling. An operator
    reading one line needs both, in that order.
    """
    if not current.killed:
        return reason
    cause = current.kill_reason or "cause not recorded in the checkpoint"
    return (
        f"LATCHED ({cause}): dx-paper CANNOT place orders until the latch clears "
        f"— this is not a strategy decision. | {reason}"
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
    ``restarted`` is the third state: the counters went backwards, so this interval
    is unmeasurable and no health claim is made either way.

    ``latched`` is orthogonal to all of that. A kill-latched engine cannot place an
    order at all, so "cycles but no orders" is not a diagnosis of it — it is the
    latch's definition. The delta verdict is still computed and still reported (the
    latch does not tell you whether the engine is otherwise alive), but the reason
    LEADS with the latch and its recorded cause, because that is the fact an
    operator has to act on. Measured on gmk 2026-09-12: 587 consecutive checks
    printed "DEGENERATE: +61 cycles but 0 new orders ... dx-paper is selling
    nothing" about a book whose checkpoint had said ``killed: true, reason:
    pre-flight: 2 unaccounted startup positions`` since 2026-08-01. The webhook
    alert did name the latch (``_post_dx_paper_alert`` branches on ``snap.killed``);
    the console/journal line — the one an operator reads when they go looking,
    and the only one a muted channel leaves — called it degenerate output, which
    is a different and wrong diagnosis (#1848).
    """
    latched = current.killed
    if prior_cycle is None or prior_orders is None:
        # "no alert" is true only of the DELTA verdict. A latched bootstrap now
        # does alert (the latch is a disjunct of `unhealthy` in the CLI), so
        # saying "no alert" there would be a line that contradicts the page it
        # arrives with.
        delta = (
            "bootstrap (baseline written; no delta claim)"
            if latched
            else "bootstrap (baseline written, no alert)"
        )
        return DxPaperHealth(0, 0, 0, True, False, _with_latch(delta, current), latched=latched)

    cyc_adv = current.cycle_count - prior_cycle
    ord_adv = current.total_orders - prior_orders
    if cyc_adv < 0 or ord_adv < 0:
        # Both counters are monotone within one engine lifetime, so a backwards
        # step proves a restart (a deploy's stale-daemon sweep) — the delta spans
        # two lifetimes and measures nothing, which is UNMEASURABLE, not healthy.
        # Measured on gmk 2026-08-16: cycles 242 -> 29 reported "ok: +-213 cycles,
        # +0 orders" against a checkpoint holding 0 orders and 0 positions (#1864).
        # Only a BACKWARDS counter is detectable evidence: a restart whose new
        # cycle_count overshoots the prior one is indistinguishable from continuity
        # here, and the caller's checkpoint-freshness check is the other net.
        #
        # The idle streak is HELD, not scored. Zeroing it (the old `else 0`) let
        # every deploy erase progress toward the alarm, so on a multi-deploy day a
        # degenerate engine could never accumulate ``window`` checks — a bounce is
        # not evidence the engine started producing. Incrementing would be the
        # mirror-image error: manufacturing a fault from an interval we just
        # declared unmeasurable. An engine degenerate before AND after a bounce
        # therefore alarms on the first measurable idle check after it.
        reason = (
            f"UNMEASURABLE: engine restarted (cycles {prior_cycle}->{current.cycle_count}, "
            f"orders {prior_orders}->{current.total_orders}) — counters reset, no health "
            f"claim; idle streak held at {prior_idle}"
        )
        return DxPaperHealth(
            cyc_adv,
            ord_adv,
            prior_idle,
            False,
            False,
            _with_latch(reason, current),
            restarted=True,
            latched=latched,
        )

    # "idle" = the engine progressed (ran cycles) but submitted no new orders. If
    # cycles did NOT advance either, the engine is stuck/dead — the CLI's checkpoint
    # freshness check owns that case; here we focus on alive-but-no-output.
    idle_now = cyc_adv > 0 and ord_adv <= 0
    consecutive = (prior_idle + 1) if idle_now else 0
    degenerate = consecutive >= window

    if not idle_now:
        # Signed formatting is DEFENCE-IN-DEPTH, not the #1864 fix. The restart
        # branch above returns first, so both deltas are >= 0 here and `:+d` is
        # byte-identical to a hardcoded "+" today — no test can distinguish
        # them. It earns its place only if a future edit lets a negative delta
        # reach this line, which is exactly how "+-213 cycles" was rendered
        # before the restart branch existed.
        reason = f"ok: {cyc_adv:+d} cycles, {ord_adv:+d} orders since last check"
    elif degenerate:
        reason = (
            f"DEGENERATE: {cyc_adv:+d} cycles but 0 new orders for {consecutive} "
            f"consecutive checks — dx-paper is selling nothing"
        )
    else:
        reason = f"idle ({cyc_adv} cycles, 0 orders) — {consecutive}/{window} before alarm"
    return DxPaperHealth(
        cyc_adv,
        ord_adv,
        consecutive,
        False,
        degenerate,
        _with_latch(reason, current),
        latched=latched,
    )
