#!/usr/bin/env python3
"""Per-domain tournament round runner — drains TOURNAMENT_RUN tickets and scores.

Companion to ``scripts/hypothesis_to_tournament.py`` (which CREATES the
tickets) and the existing ``scripts/tournament_rank.py`` (which ranks
the strategy/variant paper traders, a separate system). This script
fills the gap for the *research* tournament: it claims TOURNAMENT_RUN
tickets for a given domain, looks up the right scorer via the
registry, computes a RoundResult, persists it via
``Tournament.record_round``, then runs ``auto_promote_eligible`` to
graduate any challenger that crosses the strict gate.

Stage 3c ships equities + crypto. Stage 3c+ adds NFL/MLB/NHL/Weather/
Economics as their per-domain scorers ship — each one just registers
in ``tournament_registry._SCORERS`` and gets picked up here for free.

Two modes:

* **Ticket mode** (default): drain TOURNAMENT_RUN tickets — the
  hypothesis flow, one challenger per ticket. Idempotent + claim-based
  (atomic queued→claimed via ``ResearchQueue.claim_next``), so two
  concurrent runners never double-process. After scoring, the ticket is
  marked completed with the RoundResult linkage.
* **All-active mode** (``--all-active``): score EVERY active challenger
  directly from its registered spec — the *periodic* "re-score the whole
  roster" round that lets the promotion gates accumulate observations.
  This is what the weekly per-domain timer runs. It then *drains* pending
  TOURNAMENT_RUN tickets for the domain (the materializer enqueues one
  alongside registering each challenger; all-active already scored the
  registered challenger, so the ticket only needs closing — folding that
  close in here is why the old per-domain ticket-mode
  ``sibyl-tournament-<domain>`` drainers were retired, see #46).

Both modes run ``auto_promote_eligible`` afterward (unless
``--skip-promote``). Weather refuses ticket mode: this script runs it only with
``--all-active``, the weekly unit's mode (see ``WEATHER_TICKET_MODE_REFUSAL``).

Designed for **weekly** systemd-timer execution — the tournament's
promotion semantics are "≥4 consecutive *weeks* of sustained lead" (see
``Tournament`` docstring), so the canonical cadence is weekly, not daily.

Until #2006 that sentence was only true because of the timer:
``_consecutive_lead_streak`` counted ROUNDS with no elapsed-time check, so
four runs of this script in one morning satisfied a month-long gate. The
spacing is now enforced in the gate itself
(``Tournament.MIN_ROUND_SPACING_DAYS``), so running this off-schedule can no
longer manufacture streak. Note ADR-005 §1 states the bar as "≥4 consecutive
walk-forward *rounds*"; with the spacing rule those two readings finally
agree.
A templated unit covers every domain::

    sibyl-tournament-round@crypto.timer    →  --domain crypto --all-active
    sibyl-tournament-round@equities.timer  →  --domain equities --all-active

Usage::

    python scripts/tournament_round.py --domain crypto --all-active
    python scripts/tournament_round.py --domain crypto                 # ticket mode
    python scripts/tournament_round.py --domain equities --max-tickets 3
    python scripts/tournament_round.py --domain crypto --all-active --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger("tournament_round")

DEFAULT_MAX_TICKETS = 10  # safety cap per run

#: This script runs weather only as an ``--all-active`` round, the weekly unit's mode. It
#: enforces the mode, not the cadence, and it is not the v3 state's only writer
#: (``seed_tournament_challengers.py`` registers ``weather_v2_baseline``). gmk's legacy
#: daily ticket-mode unit (``sibyl-tournament-weather``, dropped from the repo by #667
#: but still installed there) scored nothing, since weather has never had a
#: TOURNAMENT_RUN ticket, yet recorded the family matrix, pruned, measured R2 and ran the
#: promote step every morning (2026-09-27 01:21 EDT). The operator disabled it that day.
#: The refusal comes before anything is read or written, and fails the unit visibly.
WEATHER_TICKET_MODE_REFUSAL = (
    "weather runs only with --all-active; ticket mode has no weather producer"
)


@dataclass(frozen=True)
class RoundOutcome:
    """Result of one challenger scored — via a TOURNAMENT_RUN ticket
    (``run``) or directly from its registered spec
    (``score_active_challengers``). ``ticket_id`` is None in the
    all-active path because no ticket is involved."""

    ticket_id: int | None
    challenger_name: str | None
    domain: str
    ic: float | None
    n_observations: int
    skipped: bool
    skip_reason: str | None


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def process_ticket(
    ticket: Any,
    *,
    target_domain: str,
    tournament: Any,
    scorer: Any,
    queue: Any,
    as_of: str,
    dry_run: bool,
) -> RoundOutcome:
    """Score one TOURNAMENT_RUN ticket. Never raises — wraps failures
    into ``RoundOutcome.skip_reason``."""
    ticket_id = int(ticket.ticket_id)
    payload = ticket.payload or {}
    domain = str(payload.get("domain") or "")
    challenger_name = str(payload.get("challenger_name") or "")

    if domain != target_domain:
        return RoundOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name or None,
            domain=domain,
            ic=None,
            n_observations=0,
            skipped=True,
            skip_reason=f"domain_mismatch:{domain or 'missing'}!={target_domain}",
        )

    if not challenger_name:
        return RoundOutcome(
            ticket_id=ticket_id,
            challenger_name=None,
            domain=domain,
            ic=None,
            n_observations=0,
            skipped=True,
            skip_reason="missing_challenger_name",
        )

    if challenger_name not in tournament.state.challengers:
        # Challenger was deactivated or never registered — skip + drop.
        return RoundOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            domain=domain,
            ic=None,
            n_observations=0,
            skipped=True,
            skip_reason="unknown_challenger",
        )

    # Plumb the registered ChallengerSpec.model_id_filter into the scorer
    # payload. Without this, a per-model challenger (e.g. the crypto v17 DL
    # cohort: crypto_tft_v17, crypto_mamba_v17, …) is scored with
    # model_id_filter=None, so its round IC is computed over EVERY model's
    # validator outcomes instead of its own — the 5 cohort experts could
    # never accumulate their own walk-forward IC. The TOURNAMENT_RUN ticket
    # payload may set model_id_filter explicitly (wins); otherwise we lift it
    # from the registered spec. challengers[name] is asdict(spec)|{"active":…}.
    spec = tournament.state.challengers[challenger_name]
    if not payload.get("model_id_filter"):
        spec_filter = spec.get("model_id_filter")
        if spec_filter:
            payload = {**payload, "model_id_filter": spec_filter}
    # Same lift for feature_subset (equities ablation, flywheel audit #3): a
    # TOURNAMENT_RUN ticket built before this field existed won't carry it, so
    # pull it from the registered spec when the payload omits it.
    if not payload.get("feature_subset"):
        spec_subset = spec.get("feature_subset")
        if spec_subset:
            payload = {**payload, "feature_subset": spec_subset}
    # Same lift for feature_additions (slice 2/3 train-on-demand): an additions
    # challenger needs its requested features carried to the scorer so it can
    # train + score a variant that actually has them, instead of scoring the
    # byte-identical parent. Empty list (the default) is a no-op.
    if not payload.get("feature_additions"):
        spec_additions = spec.get("feature_additions")
        if spec_additions:
            payload = {**payload, "feature_additions": spec_additions}
    # Same lift for formula_features (approach C-A): a formula challenger needs its
    # {name, formula} pairs carried to the scorer so train-on-demand trains them in
    # and the score path computes the identical column. Empty list is a no-op.
    if not payload.get("formula_features"):
        spec_formulas = spec.get("formula_features")
        if spec_formulas:
            payload = {**payload, "formula_features": spec_formulas}
    # RSI PR-4 (weather): the REGISTERED predictor is the only one a round may score.
    # Unlike the lifts above, the spec wins over the ticket. A ticket's own predictor,
    # digest or registration time would score a θ nobody registered, under a
    # registered challenger's name. Left untouched when neither side has one, so every
    # other domain's payload is exactly what it was.
    for key in ("predictor", "predictor_digest", "registered_at"):
        if spec.get(key) is not None or payload.get(key) is not None:
            payload = {**payload, key: spec.get(key)}

    if dry_run:
        print(
            f"[tour-round] (dry-run) would score domain={domain} "
            f"challenger={challenger_name} as_of={as_of}"
        )
        return RoundOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            domain=domain,
            ic=None,
            n_observations=0,
            skipped=False,
            skip_reason=None,
        )

    try:
        result = scorer(payload, as_of)
    except Exception as exc:  # noqa: BLE001 — surface as skip
        return RoundOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            domain=domain,
            ic=None,
            n_observations=0,
            skipped=True,
            skip_reason=f"scorer_failed:{exc}",
        )

    try:
        tournament.record_round(result)
    except Exception as exc:  # noqa: BLE001
        return RoundOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            domain=domain,
            ic=result.ic,
            n_observations=result.n_observations,
            skipped=True,
            skip_reason=f"record_failed:{exc}",
        )

    # Mark ticket completed with the outcome
    try:
        queue.complete(
            ticket_id,
            outcome={
                "ic": result.ic,
                "n_observations": result.n_observations,
                "n_tickers": result.n_tickers,
                "round_at": result.round_at,
                "notes": result.notes,
            },
        )
    except Exception as exc:  # noqa: BLE001 — soft-fail; round is recorded
        logger.warning("complete() failed for ticket %d: %s", ticket_id, exc)

    return RoundOutcome(
        ticket_id=ticket_id,
        challenger_name=challenger_name,
        domain=domain,
        ic=result.ic,
        n_observations=result.n_observations,
        skipped=False,
        skip_reason=None,
    )


def run(
    *,
    domain: str,
    tournament: Any,
    scorer: Any,
    queue: Any,
    max_tickets: int,
    as_of: str,
    dry_run: bool,
) -> list[RoundOutcome]:
    """Drain TOURNAMENT_RUN tickets for ``domain``. Returns outcomes."""
    outcomes: list[RoundOutcome] = []
    for _ in range(max_tickets):
        ticket = queue.claim_next(
            kinds=["TOURNAMENT_RUN"],
            worker_id=f"auto:tournament_round:{domain}",
            # Scope the claim to this domain so a runner never claims another
            # domain's ticket and burns a retry on it (the wrong_domain_runner
            # leak that dead-lettered equities tickets at the retry cap). Legacy
            # tickets without a domain stay claimable and fall through to the
            # defensive branch below.
            payload_domain=domain,
        )
        if ticket is None:
            break
        # Defensive: with payload_domain scoping this should be unreachable for
        # domained tickets, but a legacy domainless ticket whose payload still
        # names a foreign domain is released so that domain's runner picks it up.
        ticket_domain = str((ticket.payload or {}).get("domain") or "")
        if ticket_domain and ticket_domain != domain:
            try:
                queue.fail(
                    int(ticket.ticket_id),
                    error_message=f"wrong_domain_runner:{domain}",
                    retry=True,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("release on domain mismatch failed: %s", exc)
            outcomes.append(
                RoundOutcome(
                    ticket_id=int(ticket.ticket_id),
                    challenger_name=None,
                    domain=ticket_domain,
                    ic=None,
                    n_observations=0,
                    skipped=True,
                    skip_reason=f"domain_mismatch:{ticket_domain}!={domain}",
                )
            )
            continue

        outcome = process_ticket(
            ticket,
            target_domain=domain,
            tournament=tournament,
            scorer=scorer,
            queue=queue,
            as_of=as_of,
            dry_run=dry_run,
        )
        # If processing skipped (unknown challenger / scorer error / etc),
        # release the ticket so a future run with corrected state can retry.
        if outcome.skipped and not dry_run:
            try:
                queue.fail(
                    outcome.ticket_id,
                    error_message=outcome.skip_reason or "skipped",
                    retry=True,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "release-with-retry failed for ticket %d: %s",
                    outcome.ticket_id,
                    exc,
                )
        outcomes.append(outcome)
    return outcomes


def _utc(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value)
    except ValueError:
        return None
    # An offset is CONVERTED, never relabelled: 01:00+02:00 is 23:00Z the day before.
    # Only a naive value is taken as UTC.
    return ts.astimezone(UTC) if ts.tzinfo else ts.replace(tzinfo=UTC)


def _as_of_utc(value: str) -> str:
    """``--as-of`` as it is STORED: the UTC isoformat of the instant, in the same format as
    a timer run's ``_now_iso()``. Every round_at, and the family-matrix key, is then UTC.
    The paired gate orders rounds by the round_at STRING, and a raw offset broke that:
    ``03:30-04:00`` (07:30Z) sorted older than a ``06:42+00:00`` timer round."""
    ts = _utc(value)
    if ts is None:  # main() rejects this at parse time; never store an unparsed stamp
        raise ValueError(f"--as-of {value!r} is not an ISO-8601 timestamp")
    return ts.isoformat()


def _not_forward_reason(spec: Any, as_of: str) -> str | None:
    """Why a PREDICTOR challenger's round at ``as_of`` must not be scored, or None.

    A challenger registered in THIS run falls after ``as_of``: "not yet forward".
    A predictor entry whose registration time is missing or unparseable cannot show
    that the round falls after it, so it is SKIPPED too (RSI PR-5 r1). Treating it as
    forward would score events predicted before registration. Only a predictor entry
    carries a registration time, so every other entry, in every domain, is None
    exactly as before."""
    if getattr(spec, "predictor", None) is None:
        return None
    registered_at = getattr(spec, "registered_at", None)
    reg = _utc(registered_at)
    if reg is None:
        return f"no parseable registration time ({registered_at!r}): not scored"
    at = _utc(as_of)
    if at is None:
        return f"unparseable as_of {as_of!r}: not scored"
    return "not yet forward" if at <= reg else None


def score_active_challengers(
    *,
    domain: str,
    tournament: Any,
    scorer: Any,
    as_of: str,
    dry_run: bool,
    window_days: int | None = None,
) -> list[RoundOutcome]:
    """Score EVERY active challenger directly from its registered spec.

    This is the *periodic* round — the "re-score the whole roster" pass a
    weekly timer fires so the promotion gates accumulate observations. A
    challenger needs ≥2 valid rounds before ``mean_ic`` is computable and
    ≥4 *consecutive* leading rounds before the streak gate opens, so a
    brand-new challenger is ~4-6 real weeks away from auto-promotion
    eligibility even in the best case.

    It differs from :func:`run`'s ticket-draining path in two ways:

    1. **No queue.** The hypothesis flow enqueues one TOURNAMENT_RUN ticket
       per newly-synthesized challenger; this path instead walks the
       already-registered active roster, so no ResearchQueue round-trip and
       no ticket accumulation if a run is missed (each fire is a fresh,
       independent round).
    2. **Spec-derived payload.** Each scorer adapter (registry) reads its
       parameters from a payload dict via ``.get()`` with defaults. The
       registered :class:`ChallengerSpec` already carries every key an
       adapter needs (``model_id_filter``, ``parent_model_id``, …), so the
       payload is just ``asdict(spec)`` plus the ``challenger_name`` /
       ``domain`` the adapters key on. Extra keys are ignored by ``.get()``.

    ``window_days``: when set, injected into the payload as the binary
    scorer's trailing-window length. The weekly timer passes 7 so
    consecutive rounds cover *adjacent, non-overlapping* windows — i.e.
    statistically independent observations, which is what the DSR and the
    "4 consecutive weeks" streak gate assume. (Left as the scorer's own
    default — 30 — the rounds would share ~23/30 of their data and the
    streak/DSR would over-count one window re-measured.) The equities
    scorer keys on ``horizon_days`` instead and ignores this.

    Per-challenger failures are isolated into ``RoundOutcome.skip_reason``
    so one bad model never sinks the whole roster's round. Returns one
    outcome per active challenger (``ticket_id=None``).
    """
    outcomes: list[RoundOutcome] = []
    active = tournament.list_challengers(active_only=True)
    if not active:
        # Observability: an enabled timer for a domain with no seeded
        # challengers is a harmless no-op, but a SILENT one — surface it so
        # ops can tell "dormant by design" from "roster vanished".
        logger.warning(
            "[tour-round] domain=%s has 0 active challengers — nothing to score "
            "(dormant timer; seed challengers to activate)",
            domain,
        )
        return outcomes
    for spec in active:
        name = spec.name
        # RSI PR-5: a challenger registered in THIS run (after as_of was taken) has no
        # forward events in the round, and record_round would refuse its round. Say so
        # instead of failing a record.
        why_not = _not_forward_reason(spec, as_of)
        if why_not is not None:
            outcomes.append(
                RoundOutcome(
                    ticket_id=None,
                    challenger_name=name,
                    domain=domain,
                    ic=None,
                    n_observations=0,
                    skipped=True,
                    skip_reason=why_not,
                )
            )
            continue
        # Spec → payload. The spec's record carries model_id_filter/parent_model_id/
        # etc (RSI PR-4's fields only when set, so every other domain's payload is
        # what it was); challenger_name + domain are the keys every adapter reads.
        from sibyl.research.tournament import spec_record

        payload: dict[str, Any] = {**spec_record(spec), "challenger_name": name, "domain": domain}
        if window_days is not None:
            payload["window_days"] = window_days

        if dry_run:
            print(
                f"[tour-round] (dry-run) would score domain={domain} "
                f"challenger={name} as_of={as_of}"
            )
            outcomes.append(
                RoundOutcome(
                    ticket_id=None,
                    challenger_name=name,
                    domain=domain,
                    ic=None,
                    n_observations=0,
                    skipped=False,
                    skip_reason=None,
                )
            )
            continue

        try:
            result = scorer(payload, as_of)
        except Exception as exc:  # noqa: BLE001 — isolate per-challenger
            outcomes.append(
                RoundOutcome(
                    ticket_id=None,
                    challenger_name=name,
                    domain=domain,
                    ic=None,
                    n_observations=0,
                    skipped=True,
                    skip_reason=f"scorer_failed:{exc}",
                )
            )
            continue

        try:
            tournament.record_round(result)
        except Exception as exc:  # noqa: BLE001
            outcomes.append(
                RoundOutcome(
                    ticket_id=None,
                    challenger_name=name,
                    domain=domain,
                    ic=result.ic,
                    n_observations=result.n_observations,
                    skipped=True,
                    skip_reason=f"record_failed:{exc}",
                )
            )
            continue

        outcomes.append(
            RoundOutcome(
                ticket_id=None,
                challenger_name=name,
                domain=domain,
                ic=result.ic,
                n_observations=result.n_observations,
                skipped=False,
                skip_reason=None,
            )
        )
    return outcomes


def complete_pending_tickets(
    *,
    domain: str,
    queue: Any,
    scored: set[str],
    as_of: str,
    max_tickets: int,
) -> dict[str, int]:
    """Close out pending TOURNAMENT_RUN tickets for ``domain`` after an
    all-active round.

    Why this exists: the hypothesis→tournament materializer
    (``hypothesis_to_tournament.py``) both *registers* a ChallengerSpec AND
    enqueues a parallel TOURNAMENT_RUN ticket. Because the all-active round
    already scores every *registered* challenger, that ticket's scoring job
    is already done — it only needs closing. Folding the close into the
    all-active runner (rather than keeping the old per-domain ticket-mode
    ``sibyl-tournament-<domain>`` drainers, which would *re-score* the same
    challengers and double-count rounds) is the consolidation: one weekly
    round scores the roster and drains the ticket backlog, no double-scoring.

    Semantics per claimed TOURNAMENT_RUN ticket:
      * wrong domain  → released (retry=True) for that domain's runner;
        buffered + released only at the end so it isn't re-claimed in this
        same drain loop (the #663 spin-the-loop trap).
      * challenger was scored this round → ``complete`` (round already
        recorded under that challenger).
      * challenger absent from the active roster (deactivated / never
        registered) → terminal ``fail`` so the queue advances.

    Best-effort: every queue op is isolated; a failure is logged and the
    already-recorded rounds still stand. Returns a tally for the JSON log.
    """
    tally = {"completed": 0, "failed_inactive": 0, "released_other_domain": 0, "errors": 0}
    deferred: list[int] = []
    for _ in range(max_tickets):
        try:
            ticket = queue.claim_next(
                kinds=["TOURNAMENT_RUN"],
                worker_id=f"auto:all_active_drain:{domain}",
            )
        except Exception as exc:  # noqa: BLE001 — best-effort drain
            logger.warning("[tour-round] ticket drain claim failed: %s", exc)
            tally["errors"] += 1
            break
        if ticket is None:
            break
        tid = int(ticket.ticket_id)
        payload = ticket.payload or {}
        tdomain = str(payload.get("domain") or "")
        cname = str(payload.get("challenger_name") or "")
        if tdomain and tdomain != domain:
            deferred.append(tid)  # release AFTER the loop → no re-claim spin
            continue
        try:
            if cname and cname in scored:
                queue.complete(
                    tid,
                    outcome={
                        "closed_by": "all_active_round",
                        "domain": domain,
                        "challenger_name": cname,
                        "round_at": as_of,
                    },
                )
                tally["completed"] += 1
            else:
                queue.fail(
                    tid,
                    error_message=f"challenger_not_active:{cname or '(missing)'}",
                    retry=False,
                )
                tally["failed_inactive"] += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("[tour-round] ticket %d close failed: %s", tid, exc)
            tally["errors"] += 1
    for tid in deferred:
        try:
            queue.fail(tid, error_message=f"wrong_domain_drain:{domain}", retry=True)
            tally["released_other_domain"] += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("[tour-round] release of ticket %d failed: %s", tid, exc)
            tally["errors"] += 1
    return tally


def _drop_stale_matrix(tournament: Any, as_of: str) -> None:
    """F2: a round whose matrix could not be built must not keep an EARLIER run's matrix
    for the same ``as_of`` (a re-run on other data would be judged on stale rows). With no
    matrix the gate falls back to Bonferroni over K, the fail-closed direction.

    Only weather records matrices, and the walk matches a matrix to its round on the UTC
    INSTANT, so the drop does too: a legacy key stored under another offset (a state
    written before --as-of was normalised) is the same round's matrix and goes with it."""
    target = _utc(as_of)
    matrices = tournament.state.family_matrices
    stale = [k for k in matrices if k == as_of or (target is not None and _utc(k) == target)]
    for k in stale:
        del matrices[k]
    if stale:
        tournament.state.save(tournament.state_path)


def record_family_matrix(
    *, tournament: Any, as_of: str, window_days: int | None, db: Any = None
) -> str:
    """RSI PR-3b (FOLD 6), weather only: ONE family matrix for the round, persisted in the
    state under ``as_of`` (the ``round_at`` of every round just scored), for the paired
    gate's joint bootstrap. Returns a one-line note for the run's output.

    The events are those a challenger registered at the LATEST roster registration is
    scored on, so every event is forward of every roster θ. The θ are every family
    registry row the committed list reproduces, retired ones included. A failure here
    records no matrix: the gate then falls back to Bonferroni over K, the fail-closed
    direction, and the round's scores stand.
    """
    from sibyl.research import weather_fitness as wf
    from sibyl.research import weather_predictor as wp

    stamps = [
        (at, spec.registered_at)
        for spec in tournament.list_challengers(active_only=True)
        if getattr(spec, "predictor", None) is not None
        and (at := _utc(getattr(spec, "registered_at", None))) is not None
    ]
    if not stamps:
        return "no family θ on the roster"
    latest = max(stamps)[1]
    registry = getattr(tournament, "trials_registry", None)
    if registry is None:
        from sibyl.models.registry import ModelRegistry

        registry = ModelRegistry()
    matrix = wf.score_family_round(
        predictors=wp.family_predictors(registry),
        registered_at=latest,
        as_of=as_of,
        window_days=window_days or 30,
        db=db,
    )
    if isinstance(matrix, str):
        _drop_stale_matrix(tournament, as_of)
        return f"no matrix: {matrix}"
    tournament.state.family_matrices[as_of] = matrix
    tournament.state.save(tournament.state_path)
    return f"{len(matrix['b_ch'])} θ x {len(matrix['events'])} events"


#: The script that owns each domain's canonical baseline name (``DOMAIN_PARENT_MODEL``).
#: A refusal reads the name from it, so the name it tells the operator to seed has one
#: source.
SEED_SCRIPT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "seed_tournament_challengers.py"
)


def _expected_baseline_name(domain: str) -> str | None:
    """The baseline challenger the seed script registers for ``domain``, or None.

    Best-effort (tau, 2026-09-29): the name only decorates a refusal already decided, so
    a seed script that cannot be loaded or read omits the name and never turns the
    refusal into a crash or a pass.
    """
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location("_tour_round_seed_names", SEED_SCRIPT)
        if spec is None or spec.loader is None:
            return None
        seed = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(seed)
        parent = seed.DOMAIN_PARENT_MODEL.get(domain)
        return None if parent is None else str(seed._baseline_name(parent))
    except Exception as exc:  # noqa: BLE001 — a name we cannot read is left out
        logger.warning("[tour-round] could not read the expected baseline name: %s", exc)
        return None


def baseline_refusal(tournament: Any, domain: str) -> dict[str, Any] | None:
    """Why this round must not run for want of a baseline challenger, or None.

    Two conditions, stated apart (tau, round 2):

    (a) Any domain whose bar is not EXTERNAL refuses when there is no bar now
        (``baseline_reference_ic()`` is None) and this run cannot make one. A run makes
        the bar only by scoring the roster's ONE baseline entry, and only an active entry
        is scored. So: no baseline; one inactive baseline that never scored; or two or
        more, whose bar is ambiguous and refused. A static bar is a bar, so crypto, NFL,
        MLB, NHL and economics never refuse here; weather has none.
    (b) A tournament that REQUIRES_ACTIVE_BASELINE (weather) also refuses an INACTIVE
        baseline whose past rounds still set a bar: this run would score no baseline
        round, so its weekly record could not count it.

    An EXTERNAL bar (equities' metadata) never refuses and is never told to seed: it
    scores, prune and promotion stay off while the metadata is unreadable (its
    constructor's ERROR names the file), and a seeded baseline would replace the gate bar.
    """
    if tournament.BAR_IS_EXTERNAL:
        return None
    names = tournament.baseline_names()
    active = tournament.active_baseline_names()
    inactive = [n for n in names if n not in active]
    where = str(tournament.state_path)
    challenger: str | None = None
    if tournament.baseline_reference_ic() is None and not (len(names) == 1 and active):
        refused = "no_baseline_challenger"
        if len(names) > 1:
            detail = (
                f"{len(names)} baseline challengers in {where} ({', '.join(names)}), so the "
                "bar is ambiguous and none is used: no bar exists; keep exactly one"
            )
        elif names:
            challenger = names[0]
            detail = (
                f"the baseline challenger {challenger} in {where} is INACTIVE and has no "
                "scored round, so no bar exists; reactivate it (the seed script reports it "
                "as already seeded and adds nothing)"
            )
        else:
            challenger = _expected_baseline_name(domain)
            named = f" (expected {challenger})" if challenger else ""
            detail = (
                f"no baseline challenger in {where}{named}, so no bar exists; run "
                f"scripts/seed_tournament_challengers.py --domain {domain}"
            )
    elif tournament.REQUIRES_ACTIVE_BASELINE and not active:
        refused = "inactive_baseline_challenger"
        challenger = ", ".join(inactive)
        detail = (
            f"the baseline challenger {challenger} in {where} is INACTIVE: its past rounds "
            "still set a bar, but this run scores no baseline round, so the weekly record "
            "could not count it; reactivate it"
        )
    else:
        return None
    return {
        "refused": refused,
        "detail": detail,
        "challenger": challenger,
        "inactive": inactive,
        "state_path": where,
    }


def maybe_auto_promote(tournament: Any, *, dry_run: bool) -> dict[str, Any]:
    """Compute the leaderboard and run auto_promote_eligible. Returns a summary."""
    # RSI PR-5, weather only: the leaderboard's DSR reads the family's durable trial
    # count from the registry, so attach one BEFORE the leaderboard is computed. If
    # none can be built, the weather deflation fails closed (never promotable). Every
    # other domain is exactly as before.
    if (
        getattr(tournament, "domain", "") == "weather"
        and getattr(tournament, "trials_registry", 0) is None
    ):
        try:
            from sibyl.models.registry import ModelRegistry

            tournament.trials_registry = ModelRegistry()
        except Exception as exc:  # noqa: BLE001 — the deflation fails closed without it
            logger.warning("weather: no registry for the family trial count: %s", exc)
    leaderboard = tournament.compute_leaderboard()
    if not leaderboard:
        return {"n_entries": 0, "n_promoted": 0}
    if dry_run:
        return {
            "n_entries": len(leaderboard),
            "n_promoted": 0,
            "dry_run": True,
            "top_entry": leaderboard[0].challenger_name if leaderboard else None,
        }
    try:
        from sibyl.models.registry import ModelRegistry

        registry = ModelRegistry()
    except Exception as exc:  # noqa: BLE001 — best-effort
        logger.warning("ModelRegistry unavailable, skipping auto_promote: %s", exc)
        return {"n_entries": len(leaderboard), "n_promoted": 0, "registry_error": str(exc)}

    # ADR-021 two-stage entry gate: a challenger must clear the fold Δ-vs-incumbent
    # confirmation before auto-promotion — not merely the cheap point metric that the
    # pre-E0 leak let every equities challenger clear "by construction". Per-ontology:
    # equities = fold-embargoed Δ-IC (gate_eval, + T3 full-data registration); crypto =
    # pre-logged validator_outcomes Δ-Brier-skill (binary_gate; the challenger is already
    # registered, so no retrain). Fail-open for domains without a gate. Kill-switch:
    # SIBYL_TOURNAMENT_BACKTEST_GATE=0.
    backtest_gate = getattr(tournament, "domain", "") in ("equities", "crypto") and (
        os.environ.get("SIBYL_TOURNAMENT_BACKTEST_GATE", "1") != "0"
    )
    decisions = tournament.auto_promote_eligible(leaderboard, registry, backtest_gate=backtest_gate)
    n_promoted = sum(1 for d in decisions if d.promoted)
    return {
        "n_entries": len(leaderboard),
        "n_promoted": n_promoted,
        "backtest_gate": backtest_gate,
        "promoted": [d.challenger_name for d in decisions if d.promoted],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--domain",
        required=True,
        help="Domain to drain TOURNAMENT_RUN tickets for (e.g. crypto, equities).",
    )
    parser.add_argument(
        "--max-tickets",
        type=int,
        default=DEFAULT_MAX_TICKETS,
        help=f"Cap tickets processed per run (default: {DEFAULT_MAX_TICKETS}).",
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help="ISO-8601 UTC timestamp for the round (default: now).",
    )
    parser.add_argument(
        "--window-days",
        type=int,
        default=None,
        help=(
            "All-active mode only: trailing-window length (days) for the binary "
            "Brier scorer. Set to the timer cadence (e.g. 7 for weekly) so "
            "consecutive rounds are NON-overlapping → independent observations "
            "for the DSR + streak gates. Default: the scorer's own 30."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print plan without claiming tickets, scoring, or promoting.",
    )
    parser.add_argument(
        "--skip-promote",
        action="store_true",
        help=(
            "Score rounds but do not run auto_promote_eligible afterward. It still "
            "drains the research queue, prunes, and archives a refused run."
        ),
    )
    parser.add_argument(
        "--scores-only",
        action="store_true",
        help=(
            "All-active only: score the roster and record the round's family matrix, "
            "and nothing else: no family registration, no research-queue drain, no "
            "prune, no R2 measurement, no promotion, and a baseline refusal exits 1 "
            "without archiving a run. For re-scoring a recorded round at its own "
            "--as-of (scripts/weather_rescore_round.py; ADR-026 amendment 2026-10-07)."
        ),
    )
    parser.add_argument(
        "--all-active",
        action="store_true",
        help=(
            "Periodic-round mode: score EVERY active challenger directly from "
            "its registered spec, then drain pending TOURNAMENT_RUN tickets for "
            "the domain. This is what the weekly sibyl-tournament-round@<domain>"
            ".timer runs so the promotion gates accumulate observations."
        ),
    )
    parser.add_argument(
        "--register-weather-family",
        action="store_true",
        help=(
            "Weather only (RSI PR-5): before scoring, register the committed "
            "challenger family (weather_predictor.FAMILY_THETAS_V1). Idempotent; "
            "registers nothing if the committed list no longer matches its sha."
        ),
    )
    parser.add_argument(
        "--models-root",
        default=None,
        help=(
            "With --register-weather-family: the ABSOLUTE directory under which each "
            "challenger's params.json is written. No default, because a relative one "
            "writes into whatever checkout runs this (#2328)."
        ),
    )
    args = parser.parse_args()
    if args.as_of is not None and _utc(args.as_of) is None:
        parser.error(f"--as-of {args.as_of!r} is not an ISO-8601 timestamp")
    if args.register_weather_family:
        if args.domain != "weather":
            parser.error("--register-weather-family is only for --domain weather")
        if not args.models_root:
            parser.error("--register-weather-family requires --models-root")
        if not os.path.isabs(args.models_root):
            parser.error("--models-root must be an absolute path")
    elif args.models_root:
        parser.error("--models-root is only used with --register-weather-family")
    if args.domain == "weather" and not args.all_active:
        parser.error(WEATHER_TICKET_MODE_REFUSAL)
    if args.scores_only:
        if not args.all_active:
            parser.error("--scores-only requires --all-active")
        if args.register_weather_family:
            parser.error("--scores-only never registers: drop --register-weather-family")
        args.skip_promote = True

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    from sibyl.research.queue import ResearchQueue
    from sibyl.research.tournament_registry import (
        get_scorer_or_none,
        get_tournament_or_none,
        is_supported,
    )

    if not is_supported(args.domain):
        print(
            f"[tour-round] domain {args.domain!r} not supported "
            f"(no Tournament + scorer registered)",
            file=sys.stderr,
        )
        return 1

    tournament = get_tournament_or_none(args.domain)
    scorer = get_scorer_or_none(args.domain)
    if tournament is None or scorer is None:
        print(
            f"[tour-round] registry lookup failed for {args.domain!r}",
            file=sys.stderr,
        )
        return 1

    # Weather stores round_at as UTC (its paired gate orders rounds by the string). Every
    # other domain's --as-of is stored exactly as typed, as before: normalising it moved
    # an equities re-run of a date-only round onto a second key (round 3, [CODE] 1).
    if args.as_of and args.domain == "weather":
        as_of = _as_of_utc(args.as_of)
    else:
        as_of = args.as_of or _now_iso()

    # A state with no bar that this run cannot make, or (weather) no active baseline,
    # refuses before anything is registered, scored or written (baseline_refusal). Weather's
    # first v3 round (2026-09-28) instead exited 0 with every decision NO_BASELINE_BAR.
    # The weekly run records the refusal
    # through the family_run writer, so the v1.1.1 probe FAILs on THIS run instead of
    # reading last week's record as current. The refusal never depends on that write.
    refusal = baseline_refusal(tournament, args.domain)
    if refusal is not None:
        print(f"[tour-round] REFUSED domain={args.domain}: {refusal['detail']}", file=sys.stderr)
        recorded = False
        if (
            args.all_active
            and not args.dry_run
            and not args.scores_only
            and hasattr(tournament, "record_refused_run")
        ):
            try:
                from sibyl.models.registry import ModelRegistry

                registry = ModelRegistry()
            except Exception as exc:  # noqa: BLE001 — the refusal stands without its record
                logger.error("[tour-round] refusal NOT recorded: no registry: %s", exc)
            else:
                recorded = tournament.record_refused_run(as_of=as_of, registry=registry, **refusal)
        print(
            json.dumps(
                {
                    "domain": args.domain,
                    "mode": "all-active" if args.all_active else "tickets",
                    "as_of": as_of,
                    "refused": refusal["refused"],
                    "challenger": refusal["challenger"],
                    "recorded": recorded,
                    "dry_run": args.dry_run,
                }
            )
        )
        return 1

    # RSI PR-5: register the committed weather family BEFORE scoring. A θ registered
    # now falls after as_of, so this round skips it as not yet forward. The same
    # registry instance then feeds the weather deflation its durable trial count.
    family: dict[str, Any] = {}
    if args.register_weather_family and args.dry_run:
        print("[tour-round] weather family: registration SKIPPED (--dry-run writes nothing)")
    if args.register_weather_family and not args.dry_run:
        from pathlib import Path

        # The WHOLE step is inside the try: the import, the registry's construction
        # and its attachment too (RSI PR-5 r2: a registry that failed to build escaped
        # above it and skipped the baseline). The deflation's registry is attached
        # before registering, so the round's gates read the same one.
        try:
            from sibyl.models.registry import ModelRegistry
            from sibyl.research import weather_predictor as wp

            family_registry = ModelRegistry()
            tournament.trials_registry = family_registry
            added = wp.register_family(
                tournament, family_registry, models_root=Path(args.models_root)
            )
            family = {"added": len(added), "trials": wp.family_trial_count(family_registry)}
            print(f"[tour-round] weather family: registered {len(added)} ({family['trials']} ever)")
        except Exception as exc:  # noqa: BLE001 — the baseline's week must still be scored
            # Every refusal (a broken commitment, an off-book roster entry, a stray
            # family row, a spent budget, a retired θ) AND every failure (a registry
            # that cannot be built or read, an OSError on params.json) fails the run
            # visibly with rc 1, and the week's scoring of the existing roster still
            # happens.
            family = {"error": f"{type(exc).__name__}: {exc}"}
            print(f"[tour-round] weather family REFUSED: {exc}", file=sys.stderr)

    ticket_drain: dict[str, int] = {}
    if args.all_active:
        # Periodic-round mode: score the whole active roster (no queue needed
        # for scoring — the spec carries everything the scorer reads).
        outcomes = score_active_challengers(
            domain=args.domain,
            tournament=tournament,
            scorer=scorer,
            as_of=as_of,
            dry_run=args.dry_run,
            window_days=args.window_days,
        )
        # Then drain any pending TOURNAMENT_RUN tickets for this domain: the
        # materializer enqueues them alongside registering the challenger, and
        # this all-active round already scored every registered challenger, so
        # the tickets only need closing — NOT re-scoring by a separate
        # ticket-mode runner (which would double-count rounds). Best-effort:
        # queue unavailable → log + skip, scoring still stands. Skipped in
        # --dry-run and --scores-only; --skip-promote alone STILL drains.
        if not args.dry_run and not args.scores_only:
            scored = {o.challenger_name for o in outcomes if o.challenger_name and not o.skipped}
            try:
                ticket_drain = complete_pending_tickets(
                    domain=args.domain,
                    queue=ResearchQueue(),
                    scored=scored,
                    as_of=as_of,
                    max_tickets=max(args.max_tickets, len(scored) + 10),
                )
            except Exception as exc:  # noqa: BLE001 — never let drain sink the round
                logger.warning("[tour-round] ticket drain unavailable: %s", exc)
                ticket_drain = {"errors": 1}
    else:
        queue = ResearchQueue()
        outcomes = run(
            domain=args.domain,
            tournament=tournament,
            scorer=scorer,
            queue=queue,
            max_tickets=args.max_tickets,
            as_of=as_of,
            dry_run=args.dry_run,
        )

    # RSI PR-3b: the round's family matrix, before the prune and the promote step read
    # the state. Its own try: a failure costs the matrix (the gate then falls back to
    # Bonferroni over K), never the round.
    if args.domain == "weather" and not args.dry_run:
        try:
            note = record_family_matrix(
                tournament=tournament, as_of=as_of, window_days=args.window_days
            )
        except Exception as exc:  # noqa: BLE001 — no matrix is the fail-closed direction
            note = f"FAILED {type(exc).__name__}: {exc}"
            logger.warning("weather family matrix failed: %s", exc)
            try:
                _drop_stale_matrix(tournament, as_of)
            except Exception:  # noqa: BLE001 — the round's scores stand
                logger.exception("weather family matrix: the stale one could not be dropped")
        print(f"[tour-round] weather family matrix: {note}")

    n_scored = sum(1 for o in outcomes if not o.skipped and o.ic is not None)
    n_skipped = sum(1 for o in outcomes if o.skipped)
    skip_reasons: dict[str, int] = {}
    for o in outcomes:
        if o.skipped and o.skip_reason:
            key = o.skip_reason.split(":", 1)[0]
            skip_reasons[key] = skip_reasons.get(key, 0) + 1

    for o in outcomes:
        # Always label by challenger; prefix the ticket id only in ticket mode
        # (all-active rounds carry none). Avoids the "challenger=X challenger=X"
        # duplication when the locator and the suffix would both be the name.
        loc = f"challenger={o.challenger_name}"
        if o.ticket_id is not None:
            loc = f"ticket={o.ticket_id} {loc}"
        if o.skipped:
            print(f"[tour-round] SKIP {loc} reason={o.skip_reason}")
        elif o.ic is None:
            print(
                f"[tour-round] (dry-run) {loc}"
                if args.dry_run
                else f"[tour-round] DEGEN {loc} (no IC)"
            )
        else:
            print(f"[tour-round] OK {loc} ic={o.ic:+.4f} n={o.n_observations}")

    # Free max_active slots: deactivate challengers that have had a fair shot
    # (>=4 rounds) and are still losing to baseline, so the HYPOTHESIS backlog
    # can register fresh challengers next converter run (audit 2026-06-09 #2).
    # Not under --scores-only: a re-score must not change the roster.
    if not args.dry_run and not args.scores_only:
        try:
            # The registry is how the deactivation archive reaches a database:
            # the archive refuses the ambient pool, so WITHOUT one every prune
            # would be recorded nowhere and the producer would be dead on
            # arrival. Resolved best-effort — a registry failure must still
            # leave pruning itself working.
            prune_registry = None
            try:
                from sibyl.models.registry import ModelRegistry

                prune_registry = ModelRegistry()
            except Exception:  # noqa: BLE001 — archive-only; pruning proceeds
                logger.debug("prune: no registry for the verdict archive", exc_info=True)
            pruned = tournament.prune_underperformers(registry=prune_registry)
            for name in pruned:
                print(f"[tour-round] PRUNED underperformer challenger={name}")
        except Exception as exc:  # noqa: BLE001 — pruning must never break scoring
            logger.warning("prune_underperformers failed: %s", exc)

    # RSI PR-3b (G6): the scorecard's R2/weather, measured once per round at promotion
    # time, through the scorecard's own SQL and command. Unmeasured (None) refuses.
    if args.domain == "weather" and not args.dry_run and not args.skip_promote:
        from pathlib import Path  # main binds Path locally (the family step imports it)

        from sibyl.research.weather_r2 import measure_r2

        try:
            r2 = measure_r2(Path(__file__).resolve().parents[1])
            tournament.r2_verdict, tournament.r2_meta = r2.status, r2.meta()
            print(f"[tour-round] weather R2: {r2.status or 'UNMEASURED'} ({r2.detail[:160]})")
        except Exception as exc:  # noqa: BLE001 — unmeasured is the fail-closed direction
            tournament.r2_verdict = None
            tournament.r2_meta = {"status": None, "detail": f"{type(exc).__name__}: {exc}"}
            print(f"[tour-round] weather R2: UNMEASURED ({type(exc).__name__}: {exc})")

    promote_summary: dict[str, Any] = {"n_entries": 0, "n_promoted": 0}
    if not args.skip_promote:
        # ADR-026 M1: the weekly run's identity, for the family-run record the weather
        # tournament archives after its decisions. Only a tournament that declares the
        # attribute receives it, and only in the all-active (weekly) run: gmk's daily
        # ticket-mode unit also reaches this promote step, scores no round, and must
        # not append a record every day.
        if args.all_active and hasattr(tournament, "run_as_of"):
            tournament.run_as_of = as_of
        promote_summary = maybe_auto_promote(tournament, dry_run=args.dry_run)
        if promote_summary["n_promoted"]:
            for name in promote_summary.get("promoted", []):
                print(f"[tour-round] PROMOTED challenger={name}")

    # Final JSON line for cron / log aggregation
    print(
        json.dumps(
            {
                "domain": args.domain,
                "mode": "all-active" if args.all_active else "tickets",
                "as_of": as_of,
                "n_processed": len(outcomes),
                "n_scored": n_scored,
                "n_skipped": n_skipped,
                "skip_reasons": skip_reasons,
                "promote": promote_summary,
                "ticket_drain": ticket_drain,
                "dry_run": args.dry_run,
                # Only when set: the weekly unit's summary line stays byte-identical.
                **({"scores_only": True} if args.scores_only else {}),
                **({"weather_family": family} if family else {}),
            }
        )
    )
    # A refused family registration fails the run visibly (the unit goes red), after
    # the rest of the round has done its work.
    return 1 if "error" in family else 0


if __name__ == "__main__":
    sys.exit(main())
