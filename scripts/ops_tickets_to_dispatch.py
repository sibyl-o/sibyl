#!/usr/bin/env python3
"""Route queued OPS_TICKETs into the autonomous-dev dispatch queue.

The flywheel audit (2026-06-09 #7c) found OPS_TICKET is a write-only sink:
105 queued, 0 ever consumed. The kill-switch investigator's no-playbook/no-fix
escalations (origin=kill_switch_no_playbook) and other operational findings
land there and go nowhere — while the dispatch queue is the ONLY meta-loop
segment with a proven ship rate (it turns a brief into a PR).

This converter drains queued OPS_TICKETs into ``dispatch_tasks`` so the autodev
worker investigates each and opens a fix (or a ``[needs-human]`` draft when it
can't make a green change). It is:

* **capped** — at most ``--max-convert`` per run (default 3) AND never exceeds
  ``--max-active`` outstanding ops-sourced dispatch tasks, so a backlog can't
  flood the worker;
* **deduped** — each OPS_TICKET is completed (outcome.routed_to_dispatch) so a
  later run never re-routes it; and an OPS_TICKET whose signature already has a
  live ops-sourced dispatch task is skipped (the same gap fired twice → one
  task);
* **fail-soft** — a PG hiccup on one ticket never aborts the drain.

Run as a low-frequency timer (e.g. hourly). CLI::

    ops-tickets-to-dispatch                  # convert up to 3
    ops-tickets-to-dispatch --max-convert 1
    ops-tickets-to-dispatch --dry-run        # show plan, mutate nothing
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("ops_tickets_to_dispatch")

DEFAULT_MAX_CONVERT = 3
# Ceiling on outstanding ops-sourced dispatch tasks (queued/claimed/in_progress)
# so converting can't outrun the single autodev worker.
DEFAULT_MAX_ACTIVE = 5
_PARENT_SESSION = "auto:ops-tickets-to-dispatch"
# payload.class stamped on every routed row. NOT one of the seedable pilot
# classes (docs/tests/lint/code) on purpose: an ops ticket is auto-filed
# work, and the pilot's claim filter (SIBYL_AUTODEV_PILOT_CLASSES) excludes it
# by name rather than by the accident of an absent key.
OPS_TASK_CLASS = "ops"

# Kill-switch reasons that are *known, well-characterized, operator-gated benign
# false-positives*: a ``kill_switch_no_playbook`` gap ticket for one of these is
# pure noise — the no-fix investigation outcome is the EXPECTED terminal state
# (suppressing the trip at source is a risk-layer change that needs operator
# sign-off, not an auto-drafted PR), so routing it into the autodev queue just
# burns a whole dispatch session on a guaranteed no-op + ``[needs-human]``.
#
# ``reconciliation_escalation`` is the canonical case: in paper mode the trip
# fires at the ``value == threshold == consecutive_recon_critical`` first-crossing
# identity and has triaged DISMISS/WATCH continuously since 2026-05-14 (20+ trips;
# see the ``project_reconciliation_escalation_noise`` memory). The source-layer
# fix lives in the investigator itself (``BENIGN_NO_FIX_REASONS`` —
# kill_switch_investigator.py) so new tickets stop being *created*; this set is
# the complementary consumer-side guard that drains the *already-queued* backlog
# those tickets left behind. Keep the two lists in sync.
_BENIGN_KILLSWITCH_REASONS = frozenset({"reconciliation_escalation"})


def _is_benign_no_route(payload: dict[str, Any]) -> bool:
    """True for a ``kill_switch_no_playbook`` ticket whose reason is a known
    operator-gated benign false-positive — these must be drained, not routed.

    Gated on origin AND reason (not reason alone): the converter sees every
    OPS_TICKET origin, so a ``reconciliation_escalation`` carried by some other
    origin is left to route normally — only the kill-switch no-playbook gap
    ticket is the known no-op.
    """
    return (
        str(payload.get("origin") or "") == "kill_switch_no_playbook"
        and str(payload.get("reason") or "") in _BENIGN_KILLSWITCH_REASONS
    )


@dataclass(frozen=True)
class ConvertOutcome:
    ticket_id: int
    dispatch_id: int | None
    skipped: bool
    skip_reason: str | None


def _signature(payload: dict[str, Any]) -> str:
    """Stable dedup signature for an OPS_TICKET.

    Keyed on ``domain:origin:reason``. The domain is part of the key because the
    same operational gap on two different domains is two distinct issues — e.g. a
    ``cvar_breach`` kill-switch trip on equities vs crypto carry the same
    origin+reason but must NOT collapse into one dispatch task (re-audit
    2026-06-10). Prefers the explicit reason (kill-switch gaps carry it); falls
    back to unit/note so two firings of the SAME gap on the SAME domain still
    collapse to one task.
    """
    domain = str(payload.get("domain") or "")
    origin = str(payload.get("origin") or "ops")
    reason = str(payload.get("reason") or payload.get("unit") or payload.get("note") or "")
    return f"{domain}:{origin}:{reason}"[:200]


def _brief(ticket_id: int, payload: dict[str, Any]) -> str:
    """Turn an OPS_TICKET payload into a self-contained autodev brief."""
    origin = payload.get("origin") or "ops"
    reason = payload.get("reason") or payload.get("unit") or "(unspecified)"
    note = payload.get("note") or ""
    domain = payload.get("domain")
    extra = {
        k: v for k, v in payload.items() if k not in {"origin", "reason", "unit", "note", "domain"}
    }
    lines = [
        f"Operational ticket (OPS_TICKET #{ticket_id}, origin={origin}) needs "
        "investigation and a fix.",
        "",
        f"Issue: {reason}",
    ]
    if note:
        lines.append(f"Context: {note}")
    if domain:
        lines.append(f"Domain: {domain}")
    if extra:
        lines.append(f"Payload: {json.dumps(extra, default=str)[:500]}")
    lines += [
        "",
        "Investigate the root cause and implement a minimal, well-tested fix in a "
        "fresh worktree. If the issue is purely operational (no code change is the "
        "right fix), make the smallest durable code/doc/config change that prevents "
        "recurrence or surfaces it better, and explain. If you cannot produce a "
        "green change, hand off a [needs-human] draft with your findings. Run "
        "`just pre-push` before opening the PR.",
    ]
    return "\n".join(lines)


_LIVE_STATUSES = frozenset({"queued", "claimed", "in_progress"})


def _live_ops_tasks(dq: Any) -> list[Any]:
    """Outstanding ops-sourced dispatch tasks (queued/claimed/in_progress)."""
    try:
        tasks = dq.list_tasks(parent_session=_PARENT_SESSION, limit=200)
    except Exception:  # noqa: BLE001 — if we can't read, assume headroom + no dupes
        logger.debug("list_tasks failed; assuming capacity", exc_info=True)
        return []
    return [t for t in tasks if getattr(t, "status", "") in _LIVE_STATUSES]


def _live_signatures(live_tasks: list[Any]) -> set[str]:
    """Signatures of OPS_TICKETs already routed to a still-live dispatch task."""
    sigs: set[str] = set()
    for t in live_tasks:
        payload = getattr(t, "payload", None) or {}
        sig = payload.get("ops_signature") if isinstance(payload, dict) else None
        if sig:
            sigs.add(str(sig))
    return sigs


def convert_one(
    ticket: Any,
    *,
    queue: Any,
    dispatch: Any,
    live_sigs: set[str],
    dry_run: bool,
) -> ConvertOutcome:
    """Route one OPS_TICKET into a dispatch task. Never raises."""
    ticket_id = int(ticket.ticket_id)
    payload = ticket.payload if isinstance(ticket.payload, dict) else {}
    sig = _signature(payload)

    if _is_benign_no_route(payload):
        # Known operator-gated benign false-positive (e.g. reconciliation_
        # escalation): never route — it would burn a dispatch session on a
        # guaranteed no-op. Drain it with an explicit, greppable outcome so the
        # disposition is auditable, not a silent drop.
        reason = str(payload.get("reason") or "")
        if not dry_run:
            try:
                queue.complete(
                    ticket_id,
                    {
                        "routed_to_dispatch": None,
                        "benign_skip": reason,
                        "note": (
                            "known operator-gated benign kill-switch false-positive; "
                            "no code fix expected — source suppression needs operator "
                            "sign-off (see kill_switch_investigator.BENIGN_NO_FIX_REASONS)"
                        ),
                    },
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("benign complete failed for OPS_TICKET %d: %s", ticket_id, exc)
        return ConvertOutcome(
            ticket_id, None, skipped=True, skip_reason=f"benign_no_route:{reason}"
        )

    if sig in live_sigs:
        # The same operational gap already has a live dispatch task — complete
        # this duplicate so it leaves the queue, don't spawn a second task.
        if not dry_run:
            try:
                queue.complete(ticket_id, {"routed_to_dispatch": None, "deduped_signature": sig})
            except Exception as exc:  # noqa: BLE001
                logger.warning("dedup complete failed for OPS_TICKET %d: %s", ticket_id, exc)
        return ConvertOutcome(ticket_id, None, skipped=True, skip_reason=f"deduped:{sig}")

    if dry_run:
        return ConvertOutcome(ticket_id, None, skipped=False, skip_reason=None)

    try:
        dispatch_id = int(
            dispatch.enqueue(
                parent_session=_PARENT_SESSION,
                subtask_brief=_brief(ticket_id, payload),
                # ``class`` is the pilot claim-filter key (dispatch/queue.py):
                # ops rows are EXPLICITLY classified "ops" so their exclusion
                # from a pilot set like ``docs,tests,lint`` is a decision the
                # journal can show, not an accident of a missing key.
                payload={
                    "ops_ticket_id": ticket_id,
                    "ops_signature": sig,
                    "origin": "ops_ticket",
                    "class": OPS_TASK_CLASS,
                },
                priority=4,
            )
        )
    except Exception as exc:  # noqa: BLE001
        return ConvertOutcome(ticket_id, None, skipped=True, skip_reason=f"enqueue_failed:{exc}")

    try:
        queue.complete(ticket_id, {"routed_to_dispatch": dispatch_id, "signature": sig})
    except Exception as exc:  # noqa: BLE001
        # The dispatch task exists; the OPS_TICKET just stays queued. A later
        # run would re-route it, but the live-signature dedup prevents a second
        # task — so it self-heals to a no-op next pass.
        logger.warning("OPS_TICKET %d complete() failed post-enqueue: %s", ticket_id, exc)
    live_sigs.add(sig)
    return ConvertOutcome(ticket_id, dispatch_id, skipped=False, skip_reason=None)


def run(
    *,
    queue: Any,
    dispatch: Any,
    max_convert: int,
    max_active: int,
    dry_run: bool,
) -> list[ConvertOutcome]:
    """Drain up to ``max_convert`` queued OPS_TICKETs, honoring ``max_active``."""
    tickets = queue.list_tickets(status="queued", kind="OPS_TICKET", limit=max(max_convert * 4, 20))
    # Oldest-first so the backlog drains FIFO (list_tickets is created_at DESC).
    tickets = list(reversed(tickets))
    live_tasks = _live_ops_tasks(dispatch)
    live_sigs = _live_signatures(live_tasks)
    active = len(live_tasks)
    outcomes: list[ConvertOutcome] = []
    converted = 0
    for ticket in tickets:
        if converted >= max_convert:
            break
        if active >= max_active:
            logger.info("ops→dispatch at capacity (%d active >= %d); stopping", active, max_active)
            break
        out = convert_one(
            ticket, queue=queue, dispatch=dispatch, live_sigs=live_sigs, dry_run=dry_run
        )
        outcomes.append(out)
        if out.dispatch_id is not None:
            converted += 1
            active += 1
    return outcomes


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--max-convert", type=int, default=DEFAULT_MAX_CONVERT)
    p.add_argument("--max-active", type=int, default=DEFAULT_MAX_ACTIVE)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    from sibyl.dispatch.queue import DispatchQueue
    from sibyl.research.queue import ResearchQueue

    outcomes = run(
        queue=ResearchQueue(),
        dispatch=DispatchQueue(),
        max_convert=args.max_convert,
        max_active=args.max_active,
        dry_run=args.dry_run,
    )
    n_converted = sum(1 for o in outcomes if o.dispatch_id is not None)
    n_deduped = sum(1 for o in outcomes if (o.skip_reason or "").startswith("deduped"))
    n_benign = sum(1 for o in outcomes if (o.skip_reason or "").startswith("benign_no_route"))
    n_skipped = sum(
        1
        for o in outcomes
        if o.skipped and not (o.skip_reason or "").startswith(("dedup", "benign_no_route"))
    )
    for o in outcomes:
        if o.dispatch_id is not None:
            print(f"[ops→dispatch] OK ops_ticket={o.ticket_id} → dispatch={o.dispatch_id}")
        elif (o.skip_reason or "").startswith("deduped"):
            print(f"[ops→dispatch] DEDUP ops_ticket={o.ticket_id} ({o.skip_reason})")
        elif (o.skip_reason or "").startswith("benign_no_route"):
            print(f"[ops→dispatch] BENIGN-SKIP ops_ticket={o.ticket_id} ({o.skip_reason})")
        elif o.skipped:
            print(f"[ops→dispatch] SKIP ops_ticket={o.ticket_id} ({o.skip_reason})")
    print(
        json.dumps(
            {
                "n_processed": len(outcomes),
                "n_converted": n_converted,
                "n_deduped": n_deduped,
                "n_benign": n_benign,
                "n_skipped": n_skipped,
                "dry_run": args.dry_run,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
