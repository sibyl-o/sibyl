"""RETRAIN ticket consumer — closes the drift → retrain loop.

`risk.drift_gate` enqueues a ``RETRAIN`` ticket on the first ADWIN
calibration-drift alert per episode; this consumer claims those tickets and
dispatches ``sibyl autopilot retrain --domain <domain>`` (train + head-to-head
+ shadow promotion). Runs on ``sibyl-retrain-consumer.timer``.

Mirrors ``sibyl.research.explain_consumer``: claim → dispatch → complete /
fail(retry). Best-effort: a ticket that fails the retrain is requeued (until the
queue's retry budget) so it is never lost, and a dispatch error never crashes
the loop. Without this consumer the RETRAIN tickets would pile up unconsumed —
exactly the silent-failure the #1079 fix exists to prevent.
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
from collections.abc import Callable
from typing import Any

from sibyl.autopilot.retrain_freeze import FreezeConfigUnavailable, current_freeze
from sibyl.research.queue import ResearchQueue

logger = logging.getLogger(__name__)

# The seven Sibyl domains the autopilot can retrain (mirrors retrain_loop._VALID_DOMAINS).
_VALID_DOMAINS = frozenset({"crypto", "nfl", "nhl", "mlb", "weather", "equities", "economics"})
_DEFAULT_TIMEOUT_S = 21_600  # mirrors autopilot run_once training timeout


def _dispatch_retrain(
    domain: str, *, timeout_s: int, runner: Callable[..., Any]
) -> tuple[bool, str]:
    """Run ``sibyl autopilot retrain --domain <domain>``. Returns (ok, detail)."""
    cmd = ["uv", "run", "sibyl", "autopilot", "retrain", "--domain", domain]
    try:
        proc = runner(cmd, capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return False, f"retrain timed out after {timeout_s}s"
    except Exception as exc:  # noqa: BLE001 — dispatch error → requeue, never crash the loop
        return False, f"retrain dispatch error: {exc}"
    if getattr(proc, "returncode", 1) == 0:
        return True, "retrain completed"
    rc = getattr(proc, "returncode", "?")
    err = (getattr(proc, "stderr", "") or "")[:500]
    return False, f"retrain exited {rc}: {err}"


def consume_pending_retrains(
    *,
    max_tickets: int = 3,
    dry_run: bool = False,
    queue: ResearchQueue | None = None,
    runner: Callable[..., Any] = subprocess.run,
    timeout_s: int = _DEFAULT_TIMEOUT_S,
) -> list[dict[str, Any]]:
    """Claim and process up to ``max_tickets`` RETRAIN tickets. Best-effort; never raises."""
    queue = queue or ResearchQueue()
    results: list[dict[str, Any]] = []
    # Observe-mode tickets are HELD claimed for the whole drain, then released
    # together (2026-08-05): releasing inside the loop would let oldest-first
    # claim_next hand the same ticket straight back (drain-spin), and the old
    # terminal `complete({'status': 'dry_run'})` DESTROYED the drift backlog —
    # every episode observed was an episode the real consumer could never
    # replay when SIBYL_RETRAIN_CONSUMER finally flips on.
    observed: list[int] = []
    try:
        for _ in range(max(1, int(max_tickets))):
            ticket = queue.claim_next(kinds=["RETRAIN"])
            if ticket is None:
                break
            payload = ticket.payload if isinstance(ticket.payload, dict) else {}
            domain = str(payload.get("domain") or "").strip()

            if domain not in _VALID_DOMAINS:
                queue.fail(ticket.ticket_id, f"unknown/empty domain: {domain!r}", retry=False)
                results.append(
                    {"ticket_id": ticket.ticket_id, "status": "rejected", "domain": domain}
                )
                logger.warning(
                    "RETRAIN ticket %d rejected: bad domain %r", ticket.ticket_id, domain
                )
                continue

            if dry_run:
                # Deliberately NO mark_in_progress here (panel 2026-08-05): an
                # observed ticket must stay plainly `claimed` so release() and
                # the stale reclaimer both see the simplest possible state.
                observed.append(ticket.ticket_id)
                results.append(
                    {"ticket_id": ticket.ticket_id, "status": "observed", "domain": domain}
                )
                continue

            # The retrain freeze (monday audit S5, R1 W6): a frozen domain is not
            # dispatched, and its ticket closes as frozen / freeze_expired, never
            # "retrained". A freeze config that cannot be loaded is no dispatch either:
            # the ticket is requeued so the drift episode is not lost.
            try:
                freeze = current_freeze(domain)
            except FreezeConfigUnavailable as exc:
                queue.fail(ticket.ticket_id, f"not dispatched: {exc}", retry=True)
                results.append(
                    {
                        "ticket_id": ticket.ticket_id,
                        "status": "requeued",
                        "domain": domain,
                        "error": str(exc),
                    }
                )
                logger.error("RETRAIN ticket %d not dispatched: %s", ticket.ticket_id, exc)
                # STOP the drain (R2 pin): the config is unavailable for every ticket, and
                # `claim_next` hands the requeued ticket straight back, so continuing spent
                # its whole retry budget in one run and DEAD-LETTERED it.
                break
            if freeze is not None:
                queue.complete(
                    ticket.ticket_id,
                    {"status": freeze.decision, "domain": domain, "detail": freeze.message},
                )
                results.append(
                    {"ticket_id": ticket.ticket_id, "status": freeze.decision, "domain": domain}
                )
                logger.warning("RETRAIN ticket %d %s: %s", ticket.ticket_id, domain, freeze.message)
                continue

            try:
                queue.mark_in_progress(ticket.ticket_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "mark_in_progress failed for %d (continuing): %s", ticket.ticket_id, exc
                )

            ok, detail = _dispatch_retrain(domain, timeout_s=timeout_s, runner=runner)
            if ok:
                queue.complete(
                    ticket.ticket_id, {"status": "retrained", "domain": domain, "detail": detail}
                )
                results.append(
                    {"ticket_id": ticket.ticket_id, "status": "retrained", "domain": domain}
                )
            else:
                queue.fail(ticket.ticket_id, detail, retry=True)
                results.append(
                    {
                        "ticket_id": ticket.ticket_id,
                        "status": "requeued",
                        "domain": domain,
                        "error": detail,
                    }
                )
            logger.info(
                "RETRAIN ticket %d domain=%s -> %s",
                ticket.ticket_id,
                domain,
                "ok" if ok else "requeued",
            )
    finally:
        # finally (panel 2026-08-05): a mid-drain exception must not strand the
        # held tickets — the stale reclaimer WOULD recover them eventually, but
        # at the cost of retry budget, which observe mode promises never to
        # consume. (A SIGKILL still strands them; the reclaimer is the backstop.)
        released = 0
        for tid in observed:
            try:
                queue.release(tid, note="observe mode — not dispatched (replayable)")
                released += 1
            except Exception as exc:  # noqa: BLE001 — reclaimer is the backstop
                logger.warning("observe release failed for %d: %s", tid, exc)
        if observed:
            logger.info(
                "observe mode: released %d of %d RETRAIN ticket(s) back to the queue",
                released,
                len(observed),
            )
    return results


def main() -> None:
    ap = argparse.ArgumentParser(description="Consume RETRAIN tickets → sibyl autopilot retrain")
    ap.add_argument("--max-tickets", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # Opt-in (default OFF/observe): a stray deploy must NOT auto-trigger heavy
    # retrains during paper soak. Observe mode claims tickets, proves the loop
    # end-to-end, then RELEASES them (2026-08-05 — the old terminal completion
    # destroyed the drift backlog). Set SIBYL_RETRAIN_CONSUMER=1 to dispatch.
    enabled = os.environ.get("SIBYL_RETRAIN_CONSUMER") == "1"
    dry_run = args.dry_run or not enabled
    if not enabled and not args.dry_run:
        logger.info("retrain consumer OBSERVE mode (set SIBYL_RETRAIN_CONSUMER=1 to dispatch)")
    out = consume_pending_retrains(max_tickets=args.max_tickets, dry_run=dry_run)
    logger.info("retrain consumer processed %d ticket(s)", len(out))


if __name__ == "__main__":
    main()
