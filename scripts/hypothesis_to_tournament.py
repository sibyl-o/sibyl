#!/usr/bin/env python3
"""HYPOTHESIS → TOURNAMENT_RUN materializer.

Closes the synth→tournament feedback bridge: drains queued HYPOTHESIS
tickets (produced by ``weekly_lessons_synthesis.py``), turns each one
into an ``EquityTournament.ChallengerSpec`` + a parallel
``TOURNAMENT_RUN`` ticket, and marks the HYPOTHESIS completed with
the materialization linkage.

Stage 3a is **equities-only**. Per ADR-002 equities is the production
thrust and the only domain with a Tournament class. Tickets for other
domains stay queued (skip-and-log) until Stage 3b lands per-domain
Tournament classes (CryptoTournament/NFLTournament/...).

Origin filter: only ``weekly_synthesis`` HYPOTHESIS tickets carry the
structured ``{title, rationale, feature_additions, feature_subset}``
payload that ChallengerSpec needs. Other origins (``feature_drift``,
``alpha_decay``) emit thinner payloads and are skipped here — turning
those into challengers is a Stage 3b concern (drop-feature challenger,
retrain-on-recent-data challenger).

Idempotency: HYPOTHESIS tickets are claim-based. We use ``claim_next``
to atomically transition queued→claimed, and only call ``complete`` on
the same ticket_id we claimed. Concurrent runs never double-process.

Designed for daily systemd-timer execution (see
``deploy/systemd/sibyl-hypothesis-to-tournament.{service,timer}``).

Usage::

    python scripts/hypothesis_to_tournament.py
    python scripts/hypothesis_to_tournament.py --max-spawn 3
    python scripts/hypothesis_to_tournament.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("hypothesis_to_tournament")

DEFAULT_MAX_SPAWN = 5
DEFAULT_TOURNAMENT_ROUNDS = 8


# Origins that produce a TOURNAMENT_RUN-compatible payload.
SUPPORTED_ORIGINS = frozenset({"weekly_synthesis"})

# Domains with a registered Tournament class. Stage 3a = equities only;
# Stage 3b will populate this with the other 6 domains.
SUPPORTED_DOMAINS = frozenset({"equities"})


@dataclass(frozen=True)
class MaterializeOutcome:
    """Outcome of one HYPOTHESIS→TOURNAMENT_RUN attempt."""

    ticket_id: int
    challenger_name: str | None
    tournament_run_ticket_id: int | None
    skipped: bool
    skip_reason: str | None


# ── Helpers ──────────────────────────────────────────────────────────


_SLUG_INVALID = re.compile(r"[^a-z0-9-]+")
_SLUG_DASHES = re.compile(r"-+")


def slugify_challenger_name(title: str, *, ticket_id: int) -> str:
    """Convert a free-form title into a ChallengerSpec.name-safe slug.

    ChallengerSpec validates that every character is alphanumeric, '-',
    or '_'. Empty title falls back to ``f"hyp-{ticket_id}"`` so a
    HYPOTHESIS with a missing title still produces a unique challenger.
    The ``hyp-{ticket_id}`` prefix on every slug guarantees uniqueness
    even if two synthesis passes propose the same title.
    """
    s = (title or "").strip().lower()
    s = _SLUG_INVALID.sub("-", s)
    s = _SLUG_DASHES.sub("-", s).strip("-")
    if not s:
        return f"hyp-{ticket_id}"
    # Truncate to 50 chars — long enough for descriptive titles, short
    # enough to keep registry / log lines readable.
    s = s[:50].rstrip("-")
    return f"hyp-{ticket_id}-{s}" if s else f"hyp-{ticket_id}"


def _spec_kwargs_from_payload(
    payload: dict[str, Any],
    *,
    challenger_name: str,
    source_ticket_id: int,
) -> dict[str, Any]:
    """Build kwargs for :class:`ChallengerSpec` from a HYPOTHESIS payload."""
    feature_additions = payload.get("feature_additions") or []
    if not isinstance(feature_additions, list):
        feature_additions = []
    feature_subset = payload.get("feature_subset")
    if feature_subset is not None and not isinstance(feature_subset, list):
        feature_subset = None
    rationale = (payload.get("rationale") or "").strip()
    return {
        "name": challenger_name,
        # ChallengerSpec defaults parent_model_id to "equities_v7" — that
        # matches the equities production thrust per ADR-002. Stage 3b
        # will switch this to a per-domain default.
        "feature_additions": list(feature_additions),
        "feature_subset": feature_subset,
        "source_ticket_id": source_ticket_id,
        "notes": rationale,
    }


# ── Core materialization ──────────────────────────────────────────────


def materialize_one(
    ticket: Any,
    *,
    tournament: Any,
    queue: Any,
    rounds: int,
    dry_run: bool,
) -> MaterializeOutcome:
    """Process a single claimed HYPOTHESIS ticket. Never raises — surfaces
    skip reasons via :class:`MaterializeOutcome`."""
    ticket_id = int(ticket.ticket_id)
    payload = ticket.payload or {}
    origin = str(payload.get("origin") or "")
    domain = str(payload.get("domain") or "")

    if origin not in SUPPORTED_ORIGINS:
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=None,
            tournament_run_ticket_id=None,
            skipped=True,
            skip_reason=f"unsupported_origin:{origin or 'missing'}",
        )

    if domain not in SUPPORTED_DOMAINS:
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=None,
            tournament_run_ticket_id=None,
            skipped=True,
            skip_reason=f"unsupported_domain:{domain or 'missing'}",
        )

    challenger_name = slugify_challenger_name(str(payload.get("title") or ""), ticket_id=ticket_id)

    spec_kwargs = _spec_kwargs_from_payload(
        payload, challenger_name=challenger_name, source_ticket_id=ticket_id
    )

    if dry_run:
        print(
            f"[hyp→tour] (dry-run) would register challenger={challenger_name!r} "
            f"feature_additions={spec_kwargs['feature_additions']} "
            f"+ TOURNAMENT_RUN ticket"
        )
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            tournament_run_ticket_id=None,
            skipped=False,
            skip_reason=None,
        )

    # Build + register the spec. ChallengerSpec's __post_init__ validates
    # the name. EquityTournament.register_challenger raises on duplicate
    # name OR exceeded capacity (max_active=10). Treat both as skip.
    from sibyl.research.tournament import ChallengerSpec

    try:
        spec = ChallengerSpec(**spec_kwargs)
    except Exception as exc:  # noqa: BLE001 — surface as skip
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            tournament_run_ticket_id=None,
            skipped=True,
            skip_reason=f"invalid_spec:{exc}",
        )

    try:
        tournament.register_challenger(spec)
    except ValueError as exc:
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            tournament_run_ticket_id=None,
            skipped=True,
            skip_reason=f"register_failed:{exc}",
        )

    # Enqueue the TOURNAMENT_RUN ticket. The tournament round runner
    # (Stage 3b's tournament_round.py, or today the existing
    # tournament_rank cron) will claim and score it.
    try:
        run_ticket_id = int(
            queue.enqueue(
                "TOURNAMENT_RUN",
                {
                    "challenger_name": challenger_name,
                    "domain": domain,
                    "rounds": rounds,
                    "source_hypothesis_ticket_id": ticket_id,
                },
            )
        )
    except Exception as exc:  # noqa: BLE001
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            tournament_run_ticket_id=None,
            skipped=True,
            skip_reason=f"enqueue_failed:{exc}",
        )

    # Mark the HYPOTHESIS completed with linkage. Do this last so a
    # mid-pipeline failure leaves the HYPOTHESIS claimed-not-completed
    # and a follow-up run can retry (the queue's claim_next won't pick
    # it up again, but operators can manually requeue).
    try:
        queue.complete(
            ticket_id,
            outcome={
                "materialized_as_challenger": challenger_name,
                "tournament_run_ticket_id": run_ticket_id,
            },
        )
    except Exception as exc:  # noqa: BLE001
        # Soft-fail: the challenger + TOURNAMENT_RUN are already created;
        # the HYPOTHESIS just stays claimed. Operator can mark complete
        # manually. Don't unwind the registration — that would risk
        # double-registering on retry.
        logger.warning("complete() failed for HYPOTHESIS ticket %d: %s", ticket_id, exc)
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            tournament_run_ticket_id=run_ticket_id,
            skipped=True,
            skip_reason=f"complete_failed:{exc}",
        )

    return MaterializeOutcome(
        ticket_id=ticket_id,
        challenger_name=challenger_name,
        tournament_run_ticket_id=run_ticket_id,
        skipped=False,
        skip_reason=None,
    )


def run(
    *,
    tournament: Any,
    queue: Any,
    max_spawn: int,
    rounds: int,
    dry_run: bool,
) -> list[MaterializeOutcome]:
    """Drain up to ``max_spawn`` HYPOTHESIS tickets. Returns the outcomes."""
    outcomes: list[MaterializeOutcome] = []
    for _ in range(max_spawn):
        ticket = queue.claim_next(
            kinds=["HYPOTHESIS"],
            worker_id="auto:hypothesis_to_tournament",
        )
        if ticket is None:
            break
        outcome = materialize_one(
            ticket,
            tournament=tournament,
            queue=queue,
            rounds=rounds,
            dry_run=dry_run,
        )
        # If we skipped (unsupported origin/domain), release the claim
        # so a future worker (or a Stage 3b run with broader support)
        # can pick it up again.
        if outcome.skipped and not dry_run:
            try:
                queue.fail(
                    outcome.ticket_id,
                    error_message=outcome.skip_reason or "skipped",
                    retry=True,
                )
            except Exception as exc:  # noqa: BLE001 — best-effort release
                logger.debug(
                    "fail-with-retry release failed for ticket %d: %s",
                    outcome.ticket_id,
                    exc,
                )
        outcomes.append(outcome)
    return outcomes


# ── CLI ───────────────────────────────────────────────────────────────


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--max-spawn",
        type=int,
        default=DEFAULT_MAX_SPAWN,
        help=f"Cap challengers spawned per run (default: {DEFAULT_MAX_SPAWN}).",
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=DEFAULT_TOURNAMENT_ROUNDS,
        help=f"Tournament rounds per challenger (default: {DEFAULT_TOURNAMENT_ROUNDS}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print plan without claiming, registering, or enqueuing.",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    if args.dry_run:
        # Dry-run uses peek (list_tickets) instead of claim_next so we
        # don't lock tickets while operators are auditing the plan.
        from sibyl.research.queue import ResearchQueue

        queue = ResearchQueue()
        from sibyl.research.tournament import EquityTournament

        tournament = EquityTournament()
        peek = queue.list_tickets(status="queued", kind="HYPOTHESIS", limit=args.max_spawn)
        outcomes: list[MaterializeOutcome] = []
        for ticket in peek:
            outcome = materialize_one(
                ticket,
                tournament=tournament,
                queue=queue,
                rounds=args.rounds,
                dry_run=True,
            )
            outcomes.append(outcome)
    else:
        from sibyl.research.queue import ResearchQueue
        from sibyl.research.tournament import EquityTournament

        queue = ResearchQueue()
        tournament = EquityTournament()
        outcomes = run(
            tournament=tournament,
            queue=queue,
            max_spawn=args.max_spawn,
            rounds=args.rounds,
            dry_run=False,
        )

    n_materialized = sum(1 for o in outcomes if not o.skipped and o.tournament_run_ticket_id)
    n_skipped = sum(1 for o in outcomes if o.skipped)
    skip_reasons: dict[str, int] = {}
    for o in outcomes:
        if o.skipped and o.skip_reason:
            key = o.skip_reason.split(":", 1)[0]
            skip_reasons[key] = skip_reasons.get(key, 0) + 1

    for o in outcomes:
        if o.skipped:
            print(f"[hyp→tour] SKIP ticket={o.ticket_id} reason={o.skip_reason}")
        else:
            print(
                f"[hyp→tour] OK ticket={o.ticket_id} challenger={o.challenger_name!r} "
                f"tournament_run={o.tournament_run_ticket_id}"
            )

    # Final JSON summary line for cron / log aggregation
    print(
        json.dumps(
            {
                "n_processed": len(outcomes),
                "n_materialized": n_materialized,
                "n_skipped": n_skipped,
                "skip_reasons": skip_reasons,
                "dry_run": args.dry_run,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
