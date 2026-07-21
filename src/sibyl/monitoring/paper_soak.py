"""Per-domain paper-soak progress report.

ADR-004 promotes each domain from paper to live via a gradient gate; the
operator-visible criteria (per the operating notes the ADR points at) are:

* **4-week clock**     — at least 28 days since the domain's paper soak began.
* **100+ events**      — at least 100 settlement events landed in
  ``sibyl_events`` (``channel='settlement'``) during the soak window.
* **Reconciliation**   — a clean recent reconciliation against exchange truth.
* **Approval**         — an explicit operator ``/promote_from_shadow`` (chat
  action) for the domain.

Operators need a single view that shows each of those four gates per domain.
Without it, ADR-004 §7 progress is invisible — there's no way to know which
domain is approaching readiness without poking at three separate tools.

This module computes the report. The portal endpoint
``/api/portal/paper_soak`` (and per-domain ``/api/portal/paper_soak/{domain}``)
in :mod:`sibyl.monitoring.portal_routes` consumes it.

Design notes
------------
* Soak start = the earliest ``registered_at`` of any model with status
  ``shadow_production``, ``paper_active`` (WS1 confirmed tier — still
  mid-soak), or ``production`` for that domain. If none exists, the domain
  isn't in soak yet (``status='not_in_soak'``).
* Settlement count is pulled from ``sibyl_events`` directly so we don't
  depend on the lessons store.
* Reconciliation status is derived from the newest ``broker_reconciled_ts`` in
  ``positions_ledger`` for the domain: ``reconciled`` within the freshness
  window, ``stale`` beyond it, ``unknown`` when the domain has no reconciled
  rows. (Was a hardcoded ``unknown`` stub through 2026-06-03.)
* Approval status reads ``chat_actions`` for the most recent
  ``kind='PROMOTION_APPROVAL'`` row for the domain — ``approved`` when its
  status is ``confirmed`` (the operator's ``sibyl model promote-from-shadow``
  sign-off, recorded by ``ChatActions.record_promotion_approval``), else
  ``pending``. ``unknown`` if no chat-actions infra is wired.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)


# Same canonical seven from stagnation_scorecard, plus the futures lane that
# ADR-003 / item 3 in the plan will register.
DEFAULT_DOMAINS: tuple[str, ...] = (
    "equities",
    "crypto",
    "nfl",
    "mlb",
    "nhl",
    "weather",
    "economics",
    "futures",
)

# Gate thresholds — change them here if the operating policy shifts. Both
# scalars are referenced by name in the dashboard pane so the front-end can
# display "47 / 100 events" without hardcoding the cap.
SOAK_DAYS_TARGET = 28
SOAK_EVENTS_TARGET = 100


@dataclass(frozen=True)
class PaperSoakReport:
    """Per-domain soak progress rollup. Stable shape across the linter."""

    domain: str
    status: str  # 'not_in_soak' | 'in_progress' | 'ready' | 'live' | 'unknown'

    soak_start: str | None  # ISO 8601 UTC, or None if not in soak yet
    days_elapsed: int | None
    days_target: int

    settlement_events: int
    events_target: int

    reconciliation_status: str  # 'ok' | 'stale' | 'unknown'
    approval_status: str  # 'approved' | 'pending' | 'not_required' | 'unknown'

    gate_verdict: str  # 'READY' | 'READY_FOR_APPROVAL' | 'WAITING' | 'NOT_IN_SOAK' | 'LIVE'
    blockers: list[str]


def _days_between(start: datetime, now: datetime) -> int:
    return max(0, (now - start).days)


def _verdict(
    *,
    in_soak: bool,
    is_live: bool,
    days_elapsed: int | None,
    settlement_events: int,
    reconciliation: str,
    approval: str,
) -> tuple[str, list[str]]:
    """Compute the gate verdict + blockers list."""
    if is_live:
        return "LIVE", []
    if not in_soak:
        return "NOT_IN_SOAK", ["no shadow_production/production model registered"]
    # Split the measurable gates (clock/events/reconciliation) from the
    # operator-approval gate so a domain that has earned promotion but only
    # awaits the human sign-off renders READY_FOR_APPROVAL — distinct from a
    # domain genuinely behind on the soak (WAITING). Without this, crypto sat
    # in WAITING indistinguishable from a domain 20 days short, and the
    # "promotion-ready" header counted it as 0 (dashboard audit F#60).
    measurable_blockers: list[str] = []
    if days_elapsed is None or days_elapsed < SOAK_DAYS_TARGET:
        remaining = SOAK_DAYS_TARGET - (days_elapsed or 0)
        measurable_blockers.append(f"clock: {remaining} day(s) remaining of {SOAK_DAYS_TARGET}")
    if settlement_events < SOAK_EVENTS_TARGET:
        measurable_blockers.append(f"events: {settlement_events} / {SOAK_EVENTS_TARGET}")
    if reconciliation == "stale":
        measurable_blockers.append("reconciliation: stale")

    # A provenance-bound approval reads exactly "approved"; anything else
    # (pending / forced / stale_model / stale_age / unknown — see
    # _approval_status) must NOT admit a live order. Fail-closed: only an exact
    # "approved" clears the operator gate, so a --force'd, stale, or wrong-model
    # sign-off can never reach the LIVE verdict (ADR-020 §7 provenance-binding).
    approval_pending = approval != "approved"
    blockers = list(measurable_blockers)
    if approval_pending:
        detail = "pending operator /promote_from_shadow" if approval == "pending" else approval
        blockers.append(f"approval: {detail}")

    # ADR-020 Phase-1 A: every measurable §7 gate is green, the operator sign-off
    # (a resolved PROMOTION_APPROVAL chat_action) is recorded, AND the broker
    # ledger is freshly reconciled → the domain is genuinely live-eligible. This
    # is the verdict the live-routing interlock (`festina execute --live`) reads.
    # Fail-closed: anything short of all-gates-green + approved + reconciled is
    # NOT LIVE. The reconciliation==`reconciled` requirement is scoped to LIVE only
    # (the READY path keeps treating an 'unknown' v1-schema ledger as non-blocking)
    # so a never-reconciled or stale ledger can never admit a live order — closing
    # the ADR-020 safety-review finding that 'unknown' left one §7 gate decorative.
    if not measurable_blockers and approval == "approved" and reconciliation == "reconciled":
        return "LIVE", []
    if not blockers:
        return "READY", []
    if not measurable_blockers and approval_pending:
        # Every measurable gate passed; the operator sign-off is the only thing left.
        return "READY_FOR_APPROVAL", blockers
    return "WAITING", blockers


def _soak_start_from_registry(
    domain: str, registry: Any
) -> tuple[datetime | None, bool, frozenset[str]]:
    """Pull soak start (earliest registered_at) + ``is_live`` + current model_ids.

    The third element is the set of ``model_id``s currently in
    ``production``/``shadow_production`` for the domain — used to provenance-bind
    the §7 approval (an approval for a model no longer current is stale).
    Returns ``(None, False, frozenset())`` when the registry has no such entry.
    """
    try:
        # ModelRegistry's public API is list_all(); there is no list().
        # The old registry.list(...) raised AttributeError, which the broad
        # except below swallowed → every domain silently degraded to
        # NOT_IN_SOAK on the ADR-004 promotion-gate panel (2026-05-29 audit).
        entries = registry.list_all(domain=domain)
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper_soak: registry list failed for %s: %s", domain, exc)
        return None, False, frozenset()

    soak_entries: list[Any] = []
    # is_live stays False: a registry status of 'production' means the model is
    # the production MODEL (lifecycle), NOT that the DOMAIN is live-routed. Per
    # ADR-004 §7 a domain only goes live on an operator /promote_from_shadow
    # (a resolved PROMOTION_APPROVAL chat_action). Treating status=='production'
    # as live made every in-soak domain render verdict=LIVE at a 25/28 clock —
    # impossible (mid-soak AND live). No live-routing signal is wired yet, so all
    # in-soak domains are correctly gated WAITING until the four gates pass.
    is_live = False
    for entry in entries:
        status = getattr(entry, "status", None)
        # paper_active (WS1) is mid-soak by definition — a shadow that advanced
        # via the confirm edge must not flip its domain to not_in_soak.
        if status in ("production", "shadow_production", "paper_active"):
            soak_entries.append(entry)

    if not soak_entries:
        return None, False, frozenset()

    earliest: datetime | None = None
    for entry in soak_entries:
        raw = getattr(entry, "registered_at", None) or getattr(entry, "trained_at", None)
        if not raw:
            continue
        try:
            ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        if earliest is None or ts < earliest:
            earliest = ts
    model_ids = frozenset(mid for e in soak_entries if (mid := getattr(e, "model_id", None)))
    return earliest, is_live, model_ids


def _settlement_count(domain: str, since: datetime, db: Any) -> int:
    """Count settlement events for ``domain`` since ``since``.

    Returns 0 on any DB error — soak progress is observability, never a
    blocker for the dashboard render.
    """
    if db is None:
        return 0
    try:
        # SibylDatabase exposes fetch_one/fetch_all/transaction — there is no
        # ``.query()`` (the old call AttributeError'd into the except below, so
        # every domain read 0 despite real settlement rows). 2026-06-03 fix.
        row = db.fetch_one(
            "SELECT count(*) FROM sibyl_events "
            "WHERE channel = 'settlement' AND domain = %s AND created_at >= %s",
            (domain, since),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("paper_soak: settlement count failed for %s: %s", domain, exc)
        return 0
    return int(row[0] or 0) if row else 0


# A §7 live-routing sign-off older than this is stale — re-confirm before it can
# admit a real order. A model soaks ~28d; 14d keeps the approval fresh-ish.
_LIVE_APPROVAL_MAX_AGE_DAYS = 14


def _approval_status(
    domain: str,
    db: Any,
    *,
    current_model_ids: frozenset[str] = frozenset(),
    now: datetime | None = None,
) -> str:
    """Provenance-bound PROMOTION_APPROVAL status for the §7 live gate.

    Returns ``"approved"`` ONLY when the most-recent confirmed approval is
    trustworthy enough to admit a real live order:

    * status is ``confirmed``/``consumed`` (an operator sign-off landed), AND
    * it was NOT a ``--force``'d approval (a forced sign-off bypassed the canary
      gates, so it may authorise a *promotion* but never a *live order*), AND
    * its ``model_id`` is still one of the domain's current production/
      shadow_production models (an approval for a since-replaced model is stale),
      AND
    * it is recent (within :data:`_LIVE_APPROVAL_MAX_AGE_DAYS`).

    Otherwise returns the disqualifying reason — ``"forced"`` / ``"stale_model"``
    / ``"stale_age"`` / ``"pending"`` / ``"unknown"`` — which ``_verdict`` treats
    as not-LIVE. The model_id and recency checks fire only when
    ``current_model_ids`` / ``now`` are supplied, so the dashboard's display-only
    calls (which omit them) keep the pre-existing behaviour.
    """
    if db is None:
        return "unknown"
    try:
        # fetch_one, not the non-existent .query(); chat_actions is keyed by
        # requested_at (there is no created_at column). 2026-06-03 fix. Now also
        # selects payload + requested_at for the §7 provenance checks.
        row = db.fetch_one(
            "SELECT status, payload, requested_at FROM chat_actions "
            "WHERE kind = 'PROMOTION_APPROVAL' "
            "AND payload ->> 'domain' = %s "
            "ORDER BY requested_at DESC LIMIT 1",
            (domain,),
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("paper_soak: approval lookup failed for %s: %s", domain, exc)
        return "unknown"
    if not row:
        return "pending"
    # An operator approval (record_promotion_approval) lands as 'confirmed' (the
    # old 'resolved' compare never matched; 2026-06-10 fix). Anything else =
    # denied/expired/pending → not approved.
    if row[0] not in ("confirmed", "consumed"):
        return "pending"
    payload = row[1] if isinstance(row[1], dict) else json.loads(row[1] or "{}")
    # ADR-020 §7 provenance-binding — these gate a REAL live order, so be strict.
    if payload.get("forced"):
        return "forced"
    if current_model_ids and payload.get("model_id") not in current_model_ids:
        return "stale_model"
    requested_at = row[2]
    if now is not None and requested_at is not None:
        ts = requested_at if requested_at.tzinfo else requested_at.replace(tzinfo=UTC)
        if (now - ts).days > _LIVE_APPROVAL_MAX_AGE_DAYS:
            return "stale_age"
    return "approved"


# Reconcile cadence on gmk is every 10 min; 1h gives headroom for a missed tick
# before a domain's ledger is called "stale".
_RECONCILE_FRESH_S = 3600.0


def _reconciliation_status(domain: str, db: Any, now: datetime) -> str:
    """Freshness of the positions-ledger broker reconcile for ``domain``.

    ``reconciled`` when the newest ``broker_reconciled_ts`` in ``positions_ledger``
    for the domain is within :data:`_RECONCILE_FRESH_S`, ``stale`` when older,
    ``unknown`` when the domain has no reconciled rows or the DB is unreachable.
    Replaces the hardcoded ``"unknown"`` that made the ADR-004 gate's
    reconciliation column meaningless. 2026-06-03 fix.
    """
    if db is None:
        return "unknown"
    try:
        row = db.fetch_one(
            "SELECT max(broker_reconciled_ts) FROM positions_ledger WHERE domain = %s",
            (domain,),
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("paper_soak: reconcile lookup failed for %s: %s", domain, exc)
        return "unknown"
    if not row or row[0] is None:
        return "unknown"
    ts = row[0]
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    age_s = (now - ts).total_seconds()
    return "reconciled" if age_s <= _RECONCILE_FRESH_S else "stale"


class PaperSoakProgress:
    """Compute per-domain paper-soak progress reports.

    Args:
        registry: ModelRegistry to read shadow/production registrations from.
            Falls back to lazy ``ModelRegistry()`` construction.
        db: SibylDatabase for sibyl_events + chat_actions reads. Falls back
            to lazy ``SibylDatabase.from_env()`` construction. Pass an
            in-memory stub for tests.
        domains: Domains to report on. Defaults to :data:`DEFAULT_DOMAINS`.
        now: Reference timestamp (injectable for testing).
    """

    def __init__(
        self,
        registry: Any | None = None,
        db: Any | None = None,
        *,
        domains: tuple[str, ...] = DEFAULT_DOMAINS,
        now: datetime | None = None,
    ) -> None:
        if registry is None:
            from sibyl.models.registry import ModelRegistry  # local import

            registry = ModelRegistry()
        if db is None:
            try:
                from sibyl.db import SibylDatabase  # local import

                db = SibylDatabase.from_env()
            except Exception as exc:  # noqa: BLE001
                logger.warning("paper_soak: db unavailable: %s", exc)
                db = None
        self._registry = registry
        self._db = db
        self._domains = domains
        self._now = now or datetime.now(tz=UTC)

    def report_one(self, domain: str) -> PaperSoakReport:
        soak_start, is_live, current_model_ids = _soak_start_from_registry(domain, self._registry)
        in_soak = soak_start is not None

        days_elapsed: int | None = None
        settlement_events = 0
        if in_soak:
            assert soak_start is not None  # for mypy
            days_elapsed = _days_between(soak_start, self._now)
            settlement_events = _settlement_count(domain, soak_start, self._db)

        approval = (
            _approval_status(domain, self._db, current_model_ids=current_model_ids, now=self._now)
            if in_soak
            else "not_required"
        )
        reconciliation = _reconciliation_status(domain, self._db, self._now)

        status: str
        if is_live:
            status = "live"
        elif not in_soak:
            status = "not_in_soak"
        else:
            status = "in_progress"

        verdict, blockers = _verdict(
            in_soak=in_soak,
            is_live=is_live,
            days_elapsed=days_elapsed,
            settlement_events=settlement_events,
            reconciliation=reconciliation,
            approval=approval,
        )
        if verdict in ("READY", "READY_FOR_APPROVAL"):
            # Both count as "promotion-ready" for the dashboard header — the
            # only difference is whether the operator sign-off is still pending.
            status = "ready"
        elif verdict == "LIVE":
            # ADR-020 Phase-1 A: gates green + approval recorded → live-eligible.
            status = "live"

        return PaperSoakReport(
            domain=domain,
            status=status,
            soak_start=soak_start.isoformat() if soak_start else None,
            days_elapsed=days_elapsed,
            days_target=SOAK_DAYS_TARGET,
            settlement_events=settlement_events,
            events_target=SOAK_EVENTS_TARGET,
            reconciliation_status=reconciliation,
            approval_status=approval,
            gate_verdict=verdict,
            blockers=blockers,
        )

    def report_all(self) -> list[PaperSoakReport]:
        return [self.report_one(d) for d in self._domains]

    @staticmethod
    def to_dict(report: PaperSoakReport) -> dict[str, Any]:
        return asdict(report)


__all__ = [
    "DEFAULT_DOMAINS",
    "PaperSoakProgress",
    "PaperSoakReport",
    "SOAK_DAYS_TARGET",
    "SOAK_EVENTS_TARGET",
]
