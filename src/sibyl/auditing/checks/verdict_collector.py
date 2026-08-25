"""Liveness for the B-7 verdict collector — a checker that does not share its fate.

The collector is the only channel a research verdict can travel on. A blessed
exit code is PRESERVED in ``ExecMainStatus`` (not collapsed to 0 — that earlier
claim was a ``Type=simple`` polling artifact), but nothing reads it: every
consumer is failure-triggered and ``list-units --failed`` never lists a unit
whose ``Result`` is ``success``.
That makes its silent death the worst end-state in the system: every verdict
reverts to being dropped, and "no new rows" is indistinguishable from "nothing
happened" — which is the original incident wearing a different hat.

Two signals, because either alone can read healthy while the channel is dead:

* **Heartbeat freshness.** Stamped per COMPLETED tick, so it measures work rather
  than existence — a collector that runs but has stopped scanning looks alive to
  a PID check. A *missing* heartbeat is not-ok, never "fresh": never-started is
  the failure mode, not a clean slate.
* **Oldest undelivered verdict.** A collector can tick happily while every send
  fails, which is the outbox retrying into a void. Without this the retries are
  faithful and completely silent.

Registered in the audit framework rather than as a new systemd unit: the
framework already has a periodic runner, and ``warn_delta`` alerts on NEW
``surface::check_id`` signatures without re-announcing standing ones.
"""

from __future__ import annotations

import time
from pathlib import Path

from sibyl.auditing.framework import Finding, register_check

#: Heartbeat older than this means the collector is not ticking. The timer fires
#: every 5 minutes, so an hour is ~12 missed ticks — comfortably past a slow run
#: or a transient blip, well short of a verdict going stale.
STALE_HEARTBEAT_S = 3600.0

#: A verdict undelivered this long means the transport is down, not busy.
STALE_PENDING_S = 21600.0


#: Where the collector keeps its ledger, derived from this file rather than
#: hardcoded. A machine-specific absolute path makes a module unreproducible
#: anywhere else — the same defect that made the A7 freeze-record generator
#: unrunnable on the box that actually runs the experiment.
def _default_store_dir() -> Path:
    """``src/sibyl/auditing/checks/`` is four levels below the repo root."""
    return Path(__file__).resolve().parents[4] / "data" / "verdict_ledger"


def check_collector_liveness(store_dir: Path | None = None) -> Finding:
    """Assert the verdict collector is ticking and actually delivering."""
    root = _default_store_dir() if store_dir is None else Path(store_dir)
    hb = root / ".heartbeat"
    now = time.time()

    problems: list[str] = []
    detail: dict[str, object] = {"store_dir": str(root)}

    if not hb.exists():
        problems.append("no heartbeat — the collector has never completed a tick")
        detail["heartbeat_age_s"] = None
    else:
        age = now - hb.stat().st_mtime
        detail["heartbeat_age_s"] = round(age, 1)
        if age > STALE_HEARTBEAT_S:
            problems.append(f"heartbeat stale ({age / 60:.0f} min old)")

    oldest: float | None = None
    try:
        from sibyl.monitoring.verdict_store import VerdictStore

        store = VerdictStore(root / "verdicts.log", root / "acks.log")
        oldest = store.oldest_pending_age(now=now)
    except Exception as exc:  # noqa: BLE001
        # An unreadable ledger is itself a finding — never a quiet pass.
        problems.append(f"ledger unreadable: {exc}")
    detail["oldest_pending_s"] = None if oldest is None else round(oldest, 1)
    if oldest is not None and oldest > STALE_PENDING_S:
        problems.append(f"undelivered verdict pending {oldest / 3600:.1f}h")

    ok = not problems
    return Finding(
        surface="monitoring/verdict-collector",
        check_id="verdict_collector_liveness",
        severity="warn",
        ok=ok,
        summary=(
            "verdict collector ticking and delivering"
            if ok
            else "verdict collector: " + "; ".join(problems)
        ),
        expected=(
            f"heartbeat < {STALE_HEARTBEAT_S / 60:.0f} min old, "
            f"no verdict pending > {STALE_PENDING_S / 3600:.0f}h"
        ),
        actual="; ".join(problems) if problems else "healthy",
        detail=detail,
        remediation=(
            "Check `systemctl --user status sibyl-verdict-collect.timer` and the "
            "journal for sibyl-verdict-collect. A dead collector means research "
            "verdicts are being written and never read — the exit status cannot "
            "carry them, so nothing else will surface them."
        ),
    )


register_check(
    "monitoring/verdict-collector",
    "verdict_collector_liveness",
    description="the B-7 verdict collector is ticking and its outbox is draining",
)(check_collector_liveness)
