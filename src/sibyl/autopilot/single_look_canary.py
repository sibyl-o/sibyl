"""The single-look canary: weather's shadow → paper_active actuator (RSI S3a-2a).

S3 design v3.2.1 §3. Weather's live gate decides ONCE, at look-1
(``research.weather_live_gate``). ``retrain_loop.canary_check`` dispatches a
single-look domain here, which REPLACES every generic canary branch for it: the
recompute demotion, the one-source-per-run ``elif``, S2''s look-1 block, the empty-
production fill, the metricless hold, and the production promote.

Two lanes run on EVERY run, Lane P then Lane S, each inside its own error boundary (F6):
a lane that raises is ``lane_error`` (logged at ERROR) and the other still runs.

- **Lane P** (source: the paper_active θ) acts on ``F`` only. FAIL demotes; a FINAL
  INSUFFICIENT retires after :data:`INSUFFICIENT_RETIRE_AFTER`; PASS HOLDS
  ``graduation_operator_only`` with a daily WARNING and a READ-ONLY readiness report.
  There is no automatic production write for a single-look θ, ever (Q1): graduation is
  the operator's runbook (§8.1).
- **Lane S** (source: the shadow θ) recomputes look-1 (``R``), records it the first time
  (:func:`~sibyl.autopilot.look1_decisions.record_first`, outcome ignored), then acts on
  ``F`` only. FAIL revokes; INSUFFICIENT retires after one canary period; no look-1 after
  :data:`LOOK1_MAX_WAIT` retires as ``look1_never_arrived``; PASS climbs the Edge A
  ladder, and the first failing step is named.

``F = look1_decisions.read_first(key)`` is the FIRST DURABLE decision, re-read on every
run. A write's status never gates anything (N13). A recompute that differs from ``F`` is
DRIFT: reported (``look1_drift``, WARNING), never acted on.

Every tier move is a CONDITIONAL :meth:`ModelRegistry.transition` (never ``promote``),
at most one per lane (F20): so up to two per run, e.g. a Lane P demote that vacates
paper_active, then Lane S's Edge A into it. Every automatic serving-tier write requires
``F == PASS``, whatever ``live_gate_mode`` says: this module never reads it.

A READ FAULT IS NEVER A VERDICT (ruling (b), 2026-09-30). Lane S escapes to
``look1_never_arrived`` only on a CLEAN "not reached yet": no daily look can exist yet
(``now < flip + LOOK_STEP``, measured here from the pre-registration), or ``R`` carries a
comparison with ``look1_reached`` False. Anything else with no look-1 (``R`` None, an
INSUFFICIENT with no comparison, look-1 reached but undecided) HOLDS ``look1_unreadable``
at ERROR, and is never retired: the operator retires by hand. Each STUCK hold (Lane S's
:data:`STUCK_CODES`, Lane P's :data:`PAPER_STUCK_CODES`: a first record that cannot be read
or reads no known outcome, too) would otherwise hold silently forever, so each PAGES on
entry and on new evidence, under its LANE's own event (:data:`EVENT_STUCK` for the shadow
θ, :data:`EVENT_PAPER_STUCK` for the paper_active θ; critical; one incident per θ, the
cause in its details), and a clear sends the lane's recovery until the incident's close is
scheduled. The incident store is the truth of both (:func:`_page`); a lane reads and
recovers only its own event, so neither touches the other's incident.

Every automatic move needs ``F.outcome`` to be exactly FAIL, INSUFFICIENT or PASS: any
other value holds ``look1_outcome_unknown`` (``Look1Record`` refuses one today; the guard
is explicit so no future outcome is read as a PASS).

A DRY RUN recomputes, reads and reports, but writes nothing: no look-1 record, no
transition, no page. A would-be move is reported as
``dry_run_<decision>``, so no reader of the decision (the CLI table, the audit feed) can
take it for a real one; a would-be page as ``page: would_page``. Each lane's audit event
is still appended.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sibyl.autopilot import look1_decisions
from sibyl.models.registry import ModelEntry, ModelRegistry
from sibyl.monitoring.incident_delivery import Delivery

logger = logging.getLogger(__name__)

#: F1's escape: a shadow θ whose look-1 has not arrived this long after its flip (the
#: pre-registration, i.e. the look grid's anchor) is retired. 2× the expected ~14 d.
LOOK1_MAX_WAIT = timedelta(days=28)
#: A FINAL INSUFFICIENT look-1 is retired one canary period after it was first recorded
#: (ruling 3; §8 Q2: the canary runs daily).
INSUFFICIENT_RETIRE_AFTER = timedelta(hours=24)
#: Who the canary's transitions and records name.
WRITTEN_BY = "auto:canary"
#: Lane P's daily WARNING on a PASS (§3.1, exact text).
GRADUATION_WARNING = (
    "{model_id} v{version} passed look-1 and is served in paper_active; graduation is "
    "operator-only (parent dependency), see the S3 graduation runbook"
)
#: The runbook's dwell: a counted round at or after entry + this (ruling Q4).
GRADUATION_DWELL = timedelta(days=7)

LANE_P, LANE_S = "paper_active", "shadow"

#: Lane S's holds that no later run clears by itself: each pages (ruling (b)).
STUCK_CODES = frozenset(
    {
        "look1_unreadable",
        "preregistration_unreadable",
        "look1_record_absent",
        "look1_record_unreadable",
        "look1_outcome_unknown",
    }
)
#: Lane P's: the paper_active θ's first record cannot be read, or reads no known outcome.
PAPER_STUCK_CODES = frozenset({"look1_record_unreadable", "look1_outcome_unknown"})
#: Each lane's page (critical) and recovery (info); registered in ``monitoring.webhooks``
#: and paired in ``monitoring.incident_policy``. One pair PER LANE: the truth is read per
#: (event, domain), and a recovery schedules the close of every active incident of its
#: fault in the domain, so a shared pair would let one lane page over, or close, the other.
EVENT_STUCK = "single_look_stuck"
EVENT_UNSTUCK = "single_look_unstuck"
EVENT_PAPER_STUCK = "single_look_paper_stuck"
EVENT_PAPER_UNSTUCK = "single_look_paper_unstuck"
#: The FIRST record's outcomes a lane acts on; anything else holds look1_outcome_unknown.
_KNOWN_OUTCOMES = frozenset({"PASS", "FAIL", "INSUFFICIENT"})


def single_look_canary(
    domain: str,
    config: Any,
    registry: ModelRegistry,
    *,
    now: datetime,
    audit_path: Any,
    db: Any = None,
    live_confirmation_fn: Any | None = None,
) -> dict[str, Any]:
    """Run Lane P then Lane S for ``domain`` and return both.

    The result keeps ``canary_check``'s top-level keys for its one consumer, the CLI
    table (one summary row until S3a-2b prints one row per lane), and carries each lane's
    result under its own key: ``{"paper_active": {...}, "shadow": {...}}``.
    """
    from sibyl.autopilot import retrain_loop as rl

    domain_cfg = config.for_domain(domain)
    dry_run = bool(config.dry_run)
    store = rl._resolve_registry_db(registry, db)
    lanes: dict[str, dict[str, Any]] = {}
    for lane, run in ((LANE_P, _lane_p), (LANE_S, _lane_s)):
        try:
            result = run(
                domain,
                registry,
                store=store,
                domain_cfg=domain_cfg,
                now=now,
                dry_run=dry_run,
                db=db,
                live_confirmation_fn=live_confirmation_fn,
            )
        except Exception as exc:  # noqa: BLE001 — F6: one lane's fault never stops the other
            logger.error(
                "single-look canary: %s lane %s raised %s: %s; the other lane still runs",
                domain,
                lane,
                type(exc).__name__,
                exc,
                exc_info=True,
            )
            result = {
                "decision": "lane_error",
                "code": "lane_error",
                "error": f"{type(exc).__name__}: {exc}",
                "reason": f"the {lane} lane raised {type(exc).__name__}: {exc}",
            }
        result = {"lane": lane, "domain": domain, **result}
        if dry_run and result["decision"] in _MOVES:
            result["decision"] = f"dry_run_{result['decision']}"
        _page(domain, result, tier=lane, now=now, dry_run=dry_run)
        lanes[lane] = result
        try:
            rl._append_audit(
                audit_path, {"event": "autopilot_canary", "ts": now.isoformat(), **result}
            )
        except Exception:  # noqa: BLE001 — the decision stands; its audit line is what is lost
            logger.error(
                "single-look canary: the %s lane's audit event could not be appended",
                lane,
                exc_info=True,
            )
    p, s = lanes[LANE_P], lanes[LANE_S]
    lead = s if s.get("model_id") else p
    return {
        "decision": "single_look",
        "domain": domain,
        "shadow_id": lead.get("model_id"),
        "source_tier": lead.get("source_tier"),
        "shadow_age_weeks": float(lead.get("age_weeks") or 0.0),
        "reason": f"paper_active: {_summary(p)}; shadow: {_summary(s)}",
        "live_gate_mode": domain_cfg.live_gate_mode,
        LANE_P: p,
        LANE_S: s,
    }


#: The lane decisions that MOVE a tier (a dry run reports them as ``dry_run_<decision>``).
_MOVES = frozenset({"revoked", "retired", "demoted", "advanced"})


def _summary(lane: dict[str, Any]) -> str:
    code = lane.get("code")
    return lane["decision"] if code in (None, lane["decision"]) else f"{lane['decision']} ({code})"


# ── Paging: Lane S's stuck holds (ruling (b)) ─────────────────────────────────


def _notify(event_type: str, message: str, details: dict[str, Any], severity: str) -> Any:
    """Slack and the incident ingress, both (``monitoring.incident_delivery``)."""
    from sibyl.monitoring.incident_delivery import deliver

    return deliver(event_type, message, details, severity)


def _truth(domain: str, event: str) -> dict[str, Any] | None:
    """The domain's latest ``event`` incident, in any state (the TRUTH), or None. Raises
    when the store cannot be read."""
    from sibyl.monitoring.incident_delivery import latest_incident

    return latest_incident(event, domain)


#: Per lane: what counts as stuck, the tier's name in a message, the page and recovery.
_PAGING: dict[str, tuple[frozenset[str], str, str]] = {
    LANE_S: (STUCK_CODES, EVENT_STUCK, EVENT_UNSTUCK),
    LANE_P: (PAPER_STUCK_CODES, EVENT_PAPER_STUCK, EVENT_PAPER_UNSTUCK),
}


def _send(event_type: str, message: str, details: dict[str, Any], severity: str) -> Delivery:
    """What the send reached. Never raises: a dead pager must not stop the canary."""
    try:
        result = _notify(event_type, message, details, severity)
    except Exception:  # noqa: BLE001 — paging is best-effort; the hold stands regardless
        logger.warning("single-look canary: %s dispatch failed", event_type, exc_info=True)
        return Delivery(slack=False, incident=False)
    if isinstance(result, Delivery):
        return result
    return Delivery(slack=bool(result), incident=bool(result))


#: The truth read's three outcomes: read; incidents disabled (a known state: no incident
#: exists, and pages go to Slack only); unreadable (enabled, but the store could not be
#: read, so it may hold one).
TRUTH_OK, TRUTH_DISABLED, TRUTH_UNREADABLE = "ok", "disabled", "unreadable"


def _read_truth(domain: str, event: str) -> tuple[str, dict[str, Any] | None]:
    """``(truth, latest)``: an unreadable store is never "no incident"."""
    from sibyl.monitoring.incident_delivery import IncidentsDisabled

    try:
        return TRUTH_OK, _truth(domain, event)
    except IncidentsDisabled:
        return TRUTH_DISABLED, None
    except Exception:  # noqa: BLE001 — the caller decides what an unknown truth allows
        logger.warning("single-look canary: the incident store could not be read", exc_info=True)
        return TRUTH_UNREADABLE, None


def _details_of(incident: dict[str, Any] | None) -> Any:
    return ((incident or {}).get("payload") or {}).get("details")


#: What a stuck page is FOR: ``(model, model_version, cause)``.
Evidence = tuple[str, int | None, str]


def _version(value: Any) -> int | None:
    return None if isinstance(value, bool) or not isinstance(value, int) else value


def _evidence(details: Any) -> Evidence | None:
    """The evidence a stuck incident was last paged for, or None when unreadable."""
    if not isinstance(details, dict):
        return None
    model, cause = details.get("model"), details.get("cause")
    if not isinstance(model, str) or not isinstance(cause, str):
        return None
    return model, _version(details.get("model_version")), cause


def _page_reason(evidence: Evidence, truth: str, latest: dict[str, Any] | None) -> str | None:
    """Why this stuck run pages, or None when it does not. PURE.

    - ``incidents_disabled``: no store to remember a page; Slack only. FAIL-OPEN: page.
    - ``truth_unreadable``: the store cannot be read. FAIL-OPEN: page.
    - ``entry``: the domain has no stuck incident at all.
    - ``watermark_unreadable``: the latest incident's details name no evidence (fail-open).
    - ``new_evidence``: it was paged for another θ, version or cause.
    - ``returned``: the same evidence after a recovery (its close scheduled, or closed by
      anything but the operator, e.g. the sweep's ``auto_resolved``): the hold came back.
      The re-fire cancels a scheduled close.
    - None: the same evidence, still open (``standing``), or closed by the OPERATOR
      (``operator_resolved``), whose close stands until the evidence changes.
    """
    if truth == TRUTH_DISABLED:
        return "incidents_disabled"
    if truth != TRUTH_OK:
        return "truth_unreadable"
    if latest is None:
        return "entry"
    recorded = _evidence(_details_of(latest))
    if recorded is None:
        return "watermark_unreadable"
    if recorded != evidence:
        return "new_evidence"
    if latest.get("active"):
        return "returned" if latest.get("closing") else None
    return None if latest.get("close_reason") == "operator_resolved" else "returned"


def _page(domain: str, lane: dict[str, Any], *, tier: str, now: datetime, dry_run: bool) -> None:
    """Page a stuck hold of the ``tier`` lane on ENTRY and on NEW EVIDENCE; recover on a
    clear. Each lane has its own event pair (:data:`_PAGING`) and reads only its own truth.

    #2427's lessons, round 3's above all: THE INCIDENT STORE IS THE TRUTH. Every run reads
    the domain's latest incident of the lane's event in any state
    (``monitoring.incident_delivery.latest_incident``); nothing local is remembered.

    - PAGE (critical) when the hold is stuck and :func:`_page_reason` says why. A day that
      repeats the same stuck state (same θ, version and cause) sends nothing: a critical
      page reaches the operator directly, and a daily re-send would re-open their close.
      A page that did not land in the store is re-sent by the next run, which still sees
      the old evidence there.
    - ONE INCIDENT PER θ. The message names only the θ; the cause and its text travel in
      the details, so the signature does not fork as the cause changes.
    - RECOVER (info) on a run whose lane result is none of its stuck codes (the read
      succeeded, or the θ left the tier; one shadow θ and one paper_active θ per domain,
      so that is the lane's clear) while the latest incident is ACTIVE with its close not
      yet scheduled. The ingress schedules the close of every active incident of the
      lane's event in the domain. It is re-sent every run until the store shows the close
      scheduled. An unreadable store REFUSES the recovery (a WARNING): a recovery never goes
      out on an unknown truth. With incidents disabled there is nothing to recover (and a
      stuck hold pages Slack on every run: nothing remembers the page).

    A ``lane_error`` tells nothing: no page, no recovery. A dry run reads nothing and sends
    nothing.
    """
    if lane.get("decision") == "lane_error":
        return
    codes, event, _recovery = _PAGING[tier]
    stuck = lane.get("code") in codes
    if dry_run:
        if stuck:
            lane["page"] = "would_page"
        return
    truth, latest = _read_truth(domain, event)
    if stuck:
        _page_stuck(domain, lane, tier=tier, now=now, truth=truth, latest=latest)
    else:
        _recover(domain, lane, tier=tier, truth=truth, latest=latest)


def _page_stuck(
    domain: str,
    lane: dict[str, Any],
    *,
    tier: str,
    now: datetime,
    truth: str,
    latest: dict[str, Any] | None,
) -> None:
    _codes, event, _recovery = _PAGING[tier]
    model_id, cause, version = lane.get("model_id"), lane.get("code"), lane.get("model_version")
    evidence: Evidence = (str(model_id), _version(version), str(cause))
    why = _page_reason(evidence, truth, latest)
    if why is None:
        lane["page"] = "standing" if (latest or {}).get("active") else "operator_closed"
        return
    then = _details_of(latest) if (latest or {}).get("active") else None
    since = then.get("since") if isinstance(then, dict) and then.get("model") == model_id else None
    delivery = _send(
        event,
        f"{domain} {tier} {model_id}: the single-look canary is stuck and holds it on every "
        "run (it is never retired automatically); see details.cause and the S3 runbook",
        {
            "domain": domain,
            "model": model_id,
            "model_version": version,
            "cause": cause,
            "reason": lane.get("reason"),
            "since": since or now.isoformat(),
        },
        "critical",
    )
    lane["page"] = "sent" if (delivery.slack or delivery.incident) else "send_failed"
    lane["page_why"] = why
    after_truth, after = _read_truth(domain, event)
    if after_truth == TRUTH_DISABLED:
        if not delivery.slack:
            logger.warning(
                "single-look canary: %s's stuck page reached nothing: Slack did not take it "
                "and incidents are disabled; the next run pages again",
                domain,
            )
        return
    landed = (
        after_truth == TRUTH_OK
        and after is not None
        and bool(after.get("active"))
        and _evidence(_details_of(after)) == evidence
    )
    if not landed:
        logger.warning(
            "single-look canary: %s's stuck page is not in the incident store (%s); the "
            "next run pages again",
            domain,
            delivery,
        )
    elif not delivery.slack:
        logger.warning(
            "single-look canary: %s's stuck page is in the incident store, but Slack did "
            "not take it",
            domain,
        )


def _recover(
    domain: str, lane: dict[str, Any], *, tier: str, truth: str, latest: dict[str, Any] | None
) -> None:
    _codes, event, recovery = _PAGING[tier]
    if truth == TRUTH_DISABLED:
        return  # no incident exists to recover
    if truth != TRUTH_OK:
        logger.warning(
            "single-look canary: %s's recovery is REFUSED: the incident store could not be "
            "read, and a recovery never goes out on an unknown truth; retried next run",
            domain,
        )
        lane["recovery"] = "truth_unreadable"
        return
    if latest is None or not latest.get("active") or latest.get("closing"):
        return  # nothing open, or its close is already scheduled
    was = _evidence(_details_of(latest))
    _send(
        recovery,
        f"{domain} {tier}: the single-look canary is no longer stuck",
        {
            "domain": domain,
            "model": was[0] if was else None,
            "was": was[2] if was else None,
            "now": lane.get("code") or lane.get("decision"),
        },
        "info",
    )
    after_truth, after = _read_truth(domain, event)
    scheduled = after_truth == TRUTH_OK and (
        after is None or not after.get("active") or bool(after.get("closing"))
    )
    lane["recovery"] = "scheduled" if scheduled else "pending"
    if not scheduled:
        logger.warning(
            "single-look canary: %s's recovery has not scheduled the incident's close yet "
            "(store: %s); retried next run",
            domain,
            after_truth,
        )


# ── Shared ──────────────────────────────────────────────────────────────────────


def _key(domain: str, entry: ModelEntry) -> str:
    from sibyl.autopilot.live_confirmation import metric_kind_for_domain

    return look1_decisions.decision_key(
        metric_kind_for_domain(domain), entry.model_id, int(entry.version)
    )


def _instant(value: Any) -> datetime | None:
    """An aware instant from a datetime or an ISO-8601 string; None if neither."""
    if value is None:
        return None
    try:
        instant = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return instant if instant.tzinfo is not None else None


def _source(entry: ModelEntry, tier: str, now: datetime) -> dict[str, Any]:

    return {
        "model_id": entry.model_id,
        "model_version": int(entry.version),
        "source_tier": tier,
        "age_weeks": round(family_age_weeks(entry, now) or 0.0, 3),
    }


def _first(record: Any) -> dict[str, Any] | None:
    if not isinstance(record, look1_decisions.Look1Record):
        return None
    return {
        "outcome": record.outcome,
        "reason_code": record.reason_code,
        "event_set_sha256": record.event_set_sha256,
        "decided_at": str(record.decided_at),
        "written_by": record.written_by,
    }


def _move(
    registry: ModelRegistry,
    entry: ModelEntry,
    *,
    expected: str,
    to: str,
    code: str,
    dry_run: bool,
    require_tier_empty: bool = False,
    lock_keys: tuple[str, ...] = (),
) -> bool:
    """The lane's one conditional transition. A dry run moves nothing and says it would."""
    if dry_run:
        return True
    return bool(
        registry.transition(
            entry.model_id,
            version=int(entry.version),
            expected=expected,
            to=to,
            require_tier_empty=require_tier_empty,
            by=WRITTEN_BY,
            reason=code,
            lock_keys=lock_keys,
        )
    )


def _moved(
    decision: str,
    code: str,
    reason: str,
    registry: ModelRegistry,
    entry: ModelEntry,
    *,
    expected: str,
    to: str,
    dry_run: bool,
    require_tier_empty: bool = False,
    lock_keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    """``decision`` when the transition wrote (or a dry run would try it), else the
    named HOLD ``transition_refused``: the source moved or the tier is taken."""
    if _move(
        registry,
        entry,
        expected=expected,
        to=to,
        code=code,
        dry_run=dry_run,
        require_tier_empty=require_tier_empty,
        lock_keys=lock_keys,
    ):
        return {"decision": decision, "code": code, "moved_to": to, "reason": reason}
    logger.warning(
        "single-look canary: %s %s → %s was refused (%s): the source moved or the tier is "
        "taken; nothing was written",
        entry.model_id,
        expected,
        to,
        code,
    )
    return {
        "decision": "hold",
        "code": "transition_refused",
        "refused": code,
        "reason": f"{reason}; the transition {expected} → {to} was refused (the source "
        "moved or the tier is taken)",
    }


def _insufficient(
    f: Any,
    registry: ModelRegistry,
    entry: ModelEntry,
    *,
    tier: str,
    now: datetime,
    dry_run: bool,
) -> dict[str, Any]:
    """A FINAL INSUFFICIENT: HOLD (WARNING) until one canary period after it was first
    recorded, then retire to deprecated (ruling 3)."""
    decided = _instant(f.decided_at)
    if decided is None:
        logger.error(
            "single-look canary: %s's INSUFFICIENT record has no readable decided_at (%r); held",
            entry.model_id,
            f.decided_at,
        )
        return {
            "decision": "hold",
            "code": "look1_final_insufficient",
            "reason": f"{entry.model_id}: look-1 was a final INSUFFICIENT, recorded at an "
            "unreadable time; held",
        }
    if now - decided >= INSUFFICIENT_RETIRE_AFTER:
        return _moved(
            "retired",
            "look1_insufficient_retired",
            f"{entry.model_id}: look-1 was a final INSUFFICIENT ({f.reason_code}) at "
            f"{decided.isoformat()}; retired after {INSUFFICIENT_RETIRE_AFTER}",
            registry,
            entry,
            expected=tier,
            to="deprecated",
            dry_run=dry_run,
        )
    logger.warning(
        "single-look canary: %s %s look1_final_insufficient (%s, recorded %s): retired once "
        "%s have passed",
        tier,
        entry.model_id,
        f.reason_code,
        decided.isoformat(),
        INSUFFICIENT_RETIRE_AFTER,
    )
    return {
        "decision": "hold",
        "code": "look1_final_insufficient",
        "reason": f"{entry.model_id}: look-1 was a final INSUFFICIENT ({f.reason_code}); "
        f"retired {INSUFFICIENT_RETIRE_AFTER} after {decided.isoformat()}",
    }


# ── Lane P: source = the paper_active θ (§3.1) ─────────────────────────────────


def _lane_p(
    domain: str,
    registry: ModelRegistry,
    *,
    store: Any,
    domain_cfg: Any,
    now: datetime,
    dry_run: bool,
    **_: Any,
) -> dict[str, Any]:
    theta = registry.get_paper_active(domain)
    if theta is None:
        return {"decision": "no_paper_active", "code": "no_paper_active", "reason": "none"}
    out = _source(theta, LANE_P, now)
    f = look1_decisions.read_first(store, _key(domain, theta))
    out["first"] = _first(f)
    if f is look1_decisions.UNREADABLE:
        return {
            **out,
            "decision": "hold",
            "code": "look1_record_unreadable",
            "reason": f"{theta.model_id}: its look-1 record could not be read; held",
        }
    if f is look1_decisions.ABSENT:
        logger.warning(
            "single-look canary: paper_active %s v%s has no_look1_record: an operator-placed "
            "θ is never demoted on a recompute, and it holds the slot (Edge A holds "
            "paper_active_occupied) until the operator acts",
            theta.model_id,
            theta.version,
        )
        return {
            **out,
            "decision": "hold",
            "code": "no_look1_record",
            "reason": f"paper_active {theta.model_id} has no recorded look-1 decision",
        }
    if f.outcome == "FAIL":
        return {
            **out,
            **_moved(
                "demoted",
                "look1_fail",
                f"paper_active {theta.model_id}: its look-1 is a FAIL ({f.reason_code})",
                registry,
                theta,
                expected=LANE_P,
                to="deprecated",
                dry_run=dry_run,
            ),
        }
    if f.outcome == "INSUFFICIENT":
        return {
            **out,
            **_insufficient(f, registry, theta, tier=LANE_P, now=now, dry_run=dry_run),
        }
    if f.outcome not in _KNOWN_OUTCOMES:
        return {**out, **_outcome_unknown(theta, f)}
    # PASS: graduation is operator-only (Q1). Nothing is written, in any mode.
    logger.warning(GRADUATION_WARNING.format(model_id=theta.model_id, version=theta.version))
    return {
        **out,
        "decision": "hold",
        "code": "graduation_operator_only",
        "reason": GRADUATION_WARNING.format(model_id=theta.model_id, version=theta.version),
        "readiness": _readiness(domain, registry, theta, now=now),
    }


def _readiness(
    domain: str, registry: ModelRegistry, theta: ModelEntry, *, now: datetime
) -> dict[str, Any]:
    """The §8.1 runbook's checks, READ-ONLY: it informs the operator and never acts."""
    from sibyl.autopilot.weather_layer0 import Layer0Snapshot, weather_layer0_snapshot
    from sibyl.research.weather_predictor import PARENT_MODEL_ID

    report: dict[str, Any] = {}
    entries = [
        t for t in registry.transitions(theta.model_id, int(theta.version)) if t.to_status == LANE_P
    ]
    entry_at = _instant(entries[-1].at) if entries else None
    report["entry_at"] = entry_at.isoformat() if entry_at else None
    if entry_at is None:
        report["round"] = None
        report["layer0"] = {
            "code": "no_entry_record",
            "reason": f"{theta.model_id} has no recorded transition into paper_active",
        }
    else:
        snap = weather_layer0_snapshot(theta, not_before=entry_at + GRADUATION_DWELL, now=now)
        report["round"] = snap.to_dict() if isinstance(snap, Layer0Snapshot) else None
        report["layer0"] = snap.to_dict()
    production = registry.get_production(domain)
    report["production_is_parent"] = (
        production is not None and production.model_id == PARENT_MODEL_ID
    )
    # served == θ: the weather book's S3c capability file (RSI S3), read-only. True only
    # when a fresh file names exactly this θ; None when there is no file to read.
    report["served"], report["served_note"] = _served(theta, now=now)
    report["ready"] = bool(
        report["round"]
        and report["round"]["beats_parent"]
        and report["production_is_parent"]
        and report["served"] is True
    )
    return report


#: The weather book's S3c capability file the readiness report reads; None is
#: ``theta_serving.DEFAULT_CAPABILITY_PATH`` (both units run from the repo root).
SERVING_CAPABILITY_PATH: Any = None


def _served(theta: ModelEntry, *, now: datetime) -> tuple[bool | None, str]:
    """Whether the weather book serves ``theta`` now, from its capability file, and why.
    A fault reading it is "not served", never an exception: the report informs only."""
    try:
        from sibyl.domains.weather import theta_serving

        capability = theta_serving.read_capability(SERVING_CAPABILITY_PATH)
        return theta_serving.served_matches(capability, theta, now=now)
    except Exception as exc:  # noqa: BLE001 — a read-only report never raises
        return False, f"serving capability unreadable: {type(exc).__name__}: {exc}"


# ── Lane S: source = the shadow θ (§3.2) ───────────────────────────────────────


def _lane_s(
    domain: str,
    registry: ModelRegistry,
    *,
    store: Any,
    domain_cfg: Any,
    now: datetime,
    dry_run: bool,
    db: Any,
    live_confirmation_fn: Any | None,
) -> dict[str, Any]:
    from sibyl.autopilot import retrain_loop as rl

    theta = registry.get_shadow_production(domain)
    if theta is None:
        return {"decision": "no_shadow", "code": "no_shadow", "reason": "none"}
    out = _source(theta, LANE_S, now)

    # 1. R, the recompute; its look-1 decision is recorded the FIRST time (outcome ignored).
    recompute = rl._compute_live_confirmation(
        registry, db, domain, theta, domain_cfg, live_confirmation_fn, now=now
    )
    look1 = rl._look1_outcome(recompute) if recompute is not None else None
    if recompute is not None:
        out["live_confirmation"] = recompute.to_dict()
    if look1 is not None and not dry_run:
        _record(store, domain, theta, recompute, look1)

    # 2. F, the first durable decision: the only thing acted on.
    f = look1_decisions.read_first(store, _key(domain, theta))
    out["first"] = _first(f)
    if isinstance(f, look1_decisions.Look1Record) and look1 is not None:
        _report_drift(out, theta, f, recompute, look1)

    if f is look1_decisions.UNREADABLE:
        return {
            **out,
            "decision": "hold",
            "code": "look1_record_unreadable",
            "reason": f"{theta.model_id}: its look-1 record could not be read; held",
        }
    if f is look1_decisions.ABSENT:
        if look1 is not None:
            return {
                **out,
                "decision": "hold",
                "code": "look1_record_absent",
                "reason": f"{theta.model_id}: look-1 was reached ({look1}) but no record "
                "stands yet; not acted on until one does (retried next run)",
            }
        return {
            **out,
            **_pre_look1(domain, registry, theta, store, recompute, now=now, dry_run=dry_run),
        }
    if f.outcome == "FAIL":
        return {
            **out,
            **_moved(
                "revoked",
                "look1_fail",
                f"shadow {theta.model_id}: its look-1 is a FAIL ({f.reason_code}); revoked",
                registry,
                theta,
                expected="shadow_production",
                to="deprecated",
                dry_run=dry_run,
            ),
        }
    if f.outcome == "INSUFFICIENT":
        return {
            **out,
            **_insufficient(f, registry, theta, tier="shadow_production", now=now, dry_run=dry_run),
        }
    if f.outcome not in _KNOWN_OUTCOMES:
        return {**out, **_outcome_unknown(theta, f)}
    return {**out, **_edge_a(domain, registry, theta, domain_cfg, now=now, dry_run=dry_run)}


def _outcome_unknown(theta: ModelEntry, f: Any) -> dict[str, Any]:
    """A first record whose outcome is none of FAIL / INSUFFICIENT / PASS: never read as a
    PASS. Held, and paged (a stuck code for both lanes)."""
    logger.error(
        "single-look canary: %s v%s's first look-1 record reads outcome %r, none of %s; held",
        theta.model_id,
        theta.version,
        f.outcome,
        sorted(_KNOWN_OUTCOMES),
    )
    return {
        "decision": "hold",
        "code": "look1_outcome_unknown",
        "reason": f"{theta.model_id}: its first look-1 record reads {f.outcome!r}, none of "
        f"{sorted(_KNOWN_OUTCOMES)}; held",
    }


def _look1_record(domain: str, theta: Any, lc: Any, look1: str) -> look1_decisions.Look1Record:
    """The canary's look-1 record for this recompute (M4's contract: the S3a-1 panel, round
    1): ``written_by='auto:canary'``, ``reason_code=str(lc.verdict)`` (a halt: its own
    code), the event set and window in the DEDICATED fields, and S2''s archived
    reason_detail key for key plus the columns the archive copy fills from it. Raises
    (``Look1Record`` refuses) when the recompute is malformed."""
    from sibyl.autopilot import retrain_loop as rl
    from sibyl.autopilot.live_confirmation import INSUFFICIENT_DATA_QUALITY_HALT

    inputs = (getattr(lc, "paired", None) or {}).get("verdict_inputs") or {}
    window = inputs.get("window") or [None, None]
    halted = lc.verdict == INSUFFICIENT_DATA_QUALITY_HALT
    return look1_decisions.Look1Record(
        domain=domain,
        model_id=theta.model_id,
        model_version=int(theta.version),
        metric_kind=lc.metric_kind,
        outcome=look1,
        reason_code=rl.LOOK1_HALT_REASON_CODE if halted else str(lc.verdict),
        event_set_sha256=inputs.get("event_set_sha256"),
        window_start=window[0],
        window_end=window[1],
        detail={
            "reason": lc.reason,
            "event_set_sha256": inputs.get("event_set_sha256"),
            "window": list(window),
            "n_dates": inputs.get("n_dates"),
            "mean_delta": lc.mean_delta,
            "delta_ci_low": lc.delta_ci_low,
            "seed": inputs.get("seed"),
            "predictor_digest": inputs.get("predictor_digest"),
            "spec": inputs.get("spec"),
            "spec_digest": inputs.get("spec_digest"),
            "incumbent": [lc.incumbent_id, lc.incumbent_version],
            "bar": {"min_n": lc.min_n, "superiority_n": lc.superiority_n},
            "n_observations": lc.n_matched,
        },
        written_by=WRITTEN_BY,
    )


def _record(store: Any, domain: str, theta: ModelEntry, lc: Any, look1: str) -> None:
    """``record_first`` for this recompute (:func:`_look1_record`). Its outcome is ignored:
    the lane acts on ``read_first`` alone. Building the record is inside the guard too,
    so a malformed recompute never stops the lane."""
    try:
        record = _look1_record(domain, theta, lc, look1)
    except Exception:  # noqa: BLE001 — not recorded; F (ABSENT) holds, and the next run retries
        logger.error(
            "single-look canary: the look-1 decision for %s could not be built into a record",
            theta.model_id,
            exc_info=True,
        )
        return
    look1_decisions.record_first(store, record)


def _window(start: Any, end: Any) -> list[str | None]:
    """A look window normalized to UTC instants (ISO), so the same instant in another
    offset compares equal; an unreadable bound is None."""
    return [
        (i.astimezone(UTC).isoformat() if i else None) for i in (_instant(start), _instant(end))
    ]


def _report_drift(out: dict[str, Any], theta: ModelEntry, f: Any, lc: Any, look1: str) -> None:
    """A recompute that differs from the first record (outcome, event set, or look window)
    is REPORTED, never acted on: the first durable decision stands (§3.2 step 3)."""
    inputs = (getattr(lc, "paired", None) or {}).get("verdict_inputs") or {}
    sha = inputs.get("event_set_sha256")
    window = inputs.get("window") or [None, None]
    first_w, redo_w = _window(f.window_start, f.window_end), _window(window[0], window[1])
    if look1 == f.outcome and sha == f.event_set_sha256 and first_w == redo_w:
        return
    out["look1_drift"] = {
        "first": {"outcome": f.outcome, "event_set_sha256": f.event_set_sha256, "window": first_w},
        "recompute": {"outcome": look1, "event_set_sha256": sha, "window": redo_w},
    }
    logger.warning(
        "single-look canary: look1_drift for %s: the first record is %s (event set %s, window "
        "%s), this recompute is %s (event set %s, window %s); the first record stands, nothing "
        "is acted on",
        theta.model_id,
        f.outcome,
        f.event_set_sha256,
        first_w,
        look1,
        sha,
        redo_w,
    )


def _pre_look1(
    domain: str,
    registry: ModelRegistry,
    theta: ModelEntry,
    store: Any,
    recompute: Any,
    *,
    now: datetime,
    dry_run: bool,
) -> dict[str, Any]:
    """F ABSENT and look-1 not reached: HOLD ``pre_look1`` until F1's ESCAPE. The flip is
    the pre-registration's ``registered_at``, the look grid's anchor. Only a CLEAN "not
    reached yet" waits for the escape; anything else is ``look1_unreadable`` (ruling
    (b)): held, paged, never retired."""
    from sibyl.autopilot.live_confirmation import read_pre_registration

    try:
        prereg = read_pre_registration(
            store, domain=domain, model_id=theta.model_id, model_version=int(theta.version)
        )
    except Exception as exc:  # noqa: BLE001 — a read fault never deprecates a θ
        logger.error(
            "single-look canary: the pre-registration of %s v%s could not be read; held",
            theta.model_id,
            theta.version,
            exc_info=True,
        )
        return {
            "decision": "hold",
            "code": "preregistration_unreadable",
            "reason": f"{theta.model_id}: its pre-registration could not be read "
            f"({type(exc).__name__}); held, retried next run",
        }
    if prereg is None:
        # A CONFIRMED absence (the read succeeded): the θ can never reach look-1. A
        # pipeline defect (S3a-1 makes the flip and its pre-registration one transaction).
        logger.error(
            "single-look canary: shadow %s v%s has no pre-registration (look1_never_arrived, "
            "why=no_pre_registration): it can never reach look-1; retiring it",
            theta.model_id,
            theta.version,
        )
        return {
            **_moved(
                "retired",
                "look1_never_arrived",
                f"shadow {theta.model_id}: no pre-registration exists, so look-1 can never arrive",
                registry,
                theta,
                expected="shadow_production",
                to="deprecated",
                dry_run=dry_run,
            ),
            "why": "no_pre_registration",
        }
    flip = _instant(prereg.registered_at)
    if flip is None:
        logger.error(
            "single-look canary: the pre-registration of %s has no readable registered_at "
            "(%r); held",
            theta.model_id,
            prereg.registered_at,
        )
        return {
            "decision": "hold",
            "code": "preregistration_unreadable",
            "reason": f"{theta.model_id}: its pre-registration's registered_at "
            f"{prereg.registered_at!r} is unreadable; held",
        }
    unreadable = _not_clean(recompute, flip=flip, now=now)
    if unreadable is not None:
        logger.error(
            "single-look canary: shadow %s v%s look1_unreadable (%s): held, never retired "
            "automatically (retire by hand if it is permanent); paged",
            theta.model_id,
            theta.version,
            unreadable,
        )
        return {
            "decision": "hold",
            "code": "look1_unreadable",
            "flip_at": flip.isoformat(),
            "reason": f"shadow {theta.model_id}: look-1 cannot be read ({unreadable}); held, "
            "never retired on a read fault",
        }
    waited = now - flip
    if waited >= LOOK1_MAX_WAIT:
        logger.warning(
            "single-look canary: shadow %s v%s look1_never_arrived: %s since its flip at %s "
            "(the escape is %s); retiring it",
            theta.model_id,
            theta.version,
            waited,
            flip.isoformat(),
            LOOK1_MAX_WAIT,
        )
        return {
            **_moved(
                "retired",
                "look1_never_arrived",
                f"shadow {theta.model_id}: no look-1 decision {waited} after its flip "
                f"({flip.isoformat()})",
                registry,
                theta,
                expected="shadow_production",
                to="deprecated",
                dry_run=dry_run,
            ),
            "why": "look1_max_wait",
        }
    return {
        "decision": "hold",
        "code": "pre_look1",
        "flip_at": flip.isoformat(),
        "reason": f"shadow {theta.model_id}: look-1 not reached ({waited} since the flip; "
        f"retired as look1_never_arrived at {LOOK1_MAX_WAIT})",
    }


def _not_clean(lc: Any, *, flip: datetime, now: datetime) -> str | None:
    """None when ``lc`` is a CLEAN "look-1 not reached yet", else why it is not.

    Clean: no daily look can exist yet (``now < flip + LOOK_STEP``: the gate then answers
    with no comparison, by design), or the recompute carries a comparison whose look-1 is
    not reached. Not clean: no recompute (the gate raised), a recompute with no comparison
    (a read fault, a frozen-metric mismatch, superiority_n != min_n), or look-1 reached
    with no decision.
    """
    from sibyl.research.weather_live_gate import LOOK_STEP

    if now < flip + LOOK_STEP:
        return None
    if lc is None:
        return "the live gate raised or returned no verdict"
    inputs = (getattr(lc, "paired", None) or {}).get("verdict_inputs")
    if not isinstance(inputs, dict):
        return f"no comparison: {getattr(lc, 'reason', None)}"
    if inputs.get("look1_reached") is False:
        return None
    return f"look-1 reached but undecided ({getattr(lc, 'verdict', None)})"


def family_age_weeks(theta: ModelEntry, now: datetime) -> float | None:
    """The soak Edge A's floor reads: weeks since the θ's FAMILY REGISTRATION, or None when
    neither ``registered_at`` nor ``trained_at`` is readable (Edge A then HOLDS).

    This is S3 design v3.2.1 §3.3's DELIBERATE choice, not an accident (tau, 2026-09-30,
    after the round rehearsal flagged it): a family θ's recorded cells run from its
    registration (the family transforms the parent's recorded cells), and under the
    single-look design look-1 IS the evidence. So the floor is met at the flip and adds
    no dwell. A dwell counted from the flip would add calendar time and no evidence. Do
    not "fix" it into one without amending §3.3. A registry timestamp with no zone is
    read as UTC (the registry's own convention; ``retrain_loop._shadow_age_weeks``).
    """
    for raw in (theta.registered_at, theta.trained_at):
        if not raw:
            continue
        try:
            at = datetime.fromisoformat(str(raw))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        return max(0.0, (now - at).total_seconds() / _WEEK_SECONDS)
    return None


_WEEK_SECONDS = 7 * 86_400


def _edge_a(
    domain: str,
    registry: ModelRegistry,
    theta: ModelEntry,
    domain_cfg: Any,
    *,
    now: datetime,
    dry_run: bool,
) -> dict[str, Any]:
    """F == PASS: the Edge A ladder. The FIRST failing step is named; the last step is the
    conditional ``shadow_production → paper_active`` with ``require_tier_empty``, under the
    family's registration lock (``lock_keys``)."""
    from sibyl.autopilot import retrain_loop as rl
    from sibyl.autopilot.weather_layer0 import Layer0Hold, weather_layer0_snapshot
    from sibyl.research.weather_predictor import FAMILY_TAG, PARENT_MODEL_ID

    def hold(code: str, reason: str, **extra: Any) -> dict[str, Any]:
        return {"decision": "hold", "code": code, "reason": f"{theta.model_id}: {reason}", **extra}

    production = registry.get_production(domain)
    if production is None:
        return hold("no_production", "look-1 PASS, but the domain has no production row")
    if production.model_id != PARENT_MODEL_ID:
        return hold(
            "parent_rollover",
            f"look-1 PASS against {PARENT_MODEL_ID}, but production is now "
            f"{production.model_id}: v3 automates exactly one generation",
        )
    age_weeks = family_age_weeks(theta, now)
    if age_weeks is None:
        return hold(
            "soak_floor",
            "look-1 PASS, but the θ's registration time is unreadable (neither "
            "registered_at nor trained_at parses): the soak cannot be measured",
        )
    if age_weeks < domain_cfg.min_shadow_weeks:
        return hold(
            "soak_floor",
            f"look-1 PASS, soak {age_weeks:.2f} of {domain_cfg.min_shadow_weeks} weeks "
            "(counted from the family registration, §3.3)",
        )
    snap = weather_layer0_snapshot(theta, not_before=None, now=now)
    if isinstance(snap, Layer0Hold):
        return hold(snap.code, f"look-1 PASS, but no Layer-0 snapshot: {snap.reason}")
    layer0 = snap.to_dict()
    holder = registry.get_paper_active(domain)
    if holder is not None:
        return hold(
            "paper_active_occupied",
            f"look-1 PASS, but paper_active is held by {holder.model_id} (graduation is "
            "operator-only)",
            layer0=layer0,
        )
    refusal = rl._weather_serving_interlock(domain, LANE_P)
    if refusal is not None:
        return hold("serving_interlock", f"look-1 PASS; {refusal}", layer0=layer0)
    return {
        **_moved(
            "advanced",
            "edge_a",
            f"{theta.model_id}: look-1 PASS; Edge A shadow_production → paper_active",
            registry,
            theta,
            expected="shadow_production",
            to=LANE_P,
            dry_run=dry_run,
            require_tier_empty=True,
            # The family's registration lock, taken before the row locks (RSI S3): the
            # move into the served tier and a registration of the family serialise.
            lock_keys=(FAMILY_TAG,),
        ),
        "layer0": layer0,
    }


__all__ = [
    "GRADUATION_WARNING",
    "INSUFFICIENT_RETIRE_AFTER",
    "LOOK1_MAX_WAIT",
    "single_look_canary",
]
