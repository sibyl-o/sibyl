"""Runtime executor for the incident system's scheduled closes + PG<->GitHub
reconcile.

P0/P1a built the schema and the ``due_closes``/``incidents_needing_issue``/
``active_with_issue``/``closed_with_issue`` store queries, but nothing ever
walked them — the panel flagged this as a missing runtime executor. The two
functions here close that gap:

* :func:`run_close_sweep` executes ``due_closes`` (hysteresis-scheduled
  auto-resolutions). PG is closed FIRST and the GitHub issue after it: PG is
  the system of record and GitHub a projection, so a GitHub outage must never
  hold a close hostage. A failed projection close is logged and counted, and
  :func:`run_reconcile`'s re-close pass (c) closes the issue on a later sweep.
  (The old order, GitHub first, held every incident that has an issue open
  for as long as GitHub rejected ``SIBYL_INCIDENTS_GH_TOKEN``: no TTL,
  recovery or supersede close could land.) :func:`run_ttl_close_sweep` and
  :func:`run_supersede_sweep` follow the same order.
* :func:`run_reconcile` heals PG<->GitHub drift in both directions — gmk has
  no inbound webhook, so this periodic sweep is the only mechanism that ever
  sees an operator's manual GitHub close, or a create that succeeded on
  GitHub but crashed before the PG stamp. It is phase-ordered (create/adopt,
  then operator-close, then re-close) and every per-incident step is
  isolated so one bad row can't abort the rest of the pass.

Both functions are driven by ``scripts/incident_sweep.py`` on a systemd
oneshot timer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol

from sibyl.monitoring.incident_github import GitHubError
from sibyl.monitoring.incident_projector_github import ensure_issue
from sibyl.monitoring.incident_signature import parse_liveness_signature

logger = logging.getLogger(__name__)

# Stop the reconcile create-pass after this many consecutive ensure_issue
# failures (a None return) — a systemic GitHub outage/rate-limit should back
# off, not re-hit the throttled endpoint once per needing-issue incident.
_MAX_CONSECUTIVE_CREATE_FAILURES = 3


class _GitHubClientLike(Protocol):
    def list_open_incident_issues(self) -> list[dict[str, Any]]: ...
    def create_issue(self, title: str, body: str, labels: list[str]) -> int: ...
    def reopen(self, number: int, comment: str) -> None: ...
    def comment(self, number: int, body: str) -> None: ...
    def close(self, number: int, comment: str) -> None: ...
    def issue_state(self, number: int) -> str | None: ...


class _IncidentStoreLike(Protocol):
    def due_closes(self, stability_seconds: int) -> list[int]: ...
    def ttl_due_closes(self, ttl_seconds: int) -> list[int]: ...
    def get(self, incident_id: int) -> dict[str, Any] | None: ...
    def close(self, incident_id: int, *, close_reason: str) -> bool: ...
    def set_gh_issue_number(self, incident_id: int, number: int) -> None: ...
    def most_recent_closed(self, signature_hash: str) -> dict[str, Any] | None: ...
    def increment_reopen_count(self, incident_id: int) -> None: ...
    def incidents_needing_issue(self) -> list[dict[str, Any]]: ...
    def active_with_issue(self) -> list[dict[str, Any]]: ...
    def closed_with_issue(self) -> list[dict[str, Any]]: ...
    def mark_operator_resolved(self, incident_id: int) -> bool: ...
    def active_liveness_incidents(self) -> list[dict[str, Any]]: ...


@dataclass
class ProjectionTally:
    """GitHub issue closes attempted in one sweep, across every closer and the
    reconcile re-close. ``scripts/incident_sweep.py`` turns it into an incident:
    PG-first closes keep working when GitHub does not, so without it a broken
    projection (a rejected token) would show up only as a journal line."""

    ok: int = 0
    failed: int = 0


def _close_projection(
    client: _GitHubClientLike,
    inc: dict[str, Any] | None,
    comment: str,
    *,
    sweep: str,
    tally: ProjectionTally | None = None,
) -> bool:
    """Close the GitHub issue of an incident ALREADY closed in PG.

    Returns False only when a close was attempted and failed. Every exception is
    caught: PG has committed, so a projection failure must not read as a failed
    close, and it must not abort the sweep. The issue stays open on GitHub and
    ``run_reconcile`` phase (c) (closed in PG, open on GitHub) re-closes it on a
    later sweep.
    """
    number = inc.get("gh_issue_number") if inc else None
    if not number:
        return True
    try:
        client.close(number, comment)
    except Exception as exc:  # noqa: BLE001 — a projection failure never undoes the PG close
        logger.warning(
            "%s: incident %s closed in PG; GitHub close of #%s failed (%s: %s); "
            "reconcile re-closes it",
            sweep,
            inc.get("id") if inc else "?",
            number,
            type(exc).__name__,
            exc,
        )
        if tally is not None:
            tally.failed += 1
        return False
    if tally is not None:
        tally.ok += 1
    return True


def _log_projection_failures(sweep: str, failed: int, closed: int) -> None:
    if failed:
        logger.warning(
            "%s: GitHub close failed for %d of %d incident(s) closed in PG this sweep",
            sweep,
            failed,
            closed,
        )


def run_close_sweep(
    store: _IncidentStoreLike,
    client: _GitHubClientLike,
    *,
    stability_seconds: int,
    tally: ProjectionTally | None = None,
) -> int:
    """Execute scheduled closes: close the PG row FIRST, then the GitHub issue.

    PG is the system of record. A GitHub failure after the PG close is logged
    and counted, and reconcile's re-close pass closes the issue later. The issue
    is closed only when the PG close took effect: a row the store refused (no
    longer active) keeps its issue, where the old GitHub-first order closed the
    issue and left an active row that reconcile phase (b) then marked
    operator_resolved. Each incident is isolated — one failure logs and moves
    on. Returns the number closed in PG."""
    closed = 0
    projection_failed = 0
    for inc_id in store.due_closes(stability_seconds):
        try:
            inc = store.get(inc_id)
            if not store.close(inc_id, close_reason="auto_resolved"):
                continue
            closed += 1
            if not _close_projection(
                client, inc, "Auto-resolved (recovered).", sweep="close-sweep", tally=tally
            ):
                projection_failed += 1
        except Exception:  # noqa: BLE001 — one bad incident must not abort the sweep
            logger.warning("close-sweep failed for incident %s", inc_id, exc_info=True)
    _log_projection_failures("close-sweep", projection_failed, closed)
    return closed


def run_ttl_close_sweep(
    store: _IncidentStoreLike,
    client: _GitHubClientLike,
    *,
    ttl_seconds: int,
    tally: ProjectionTally | None = None,
) -> int:
    """TTL/manual-close fallback (spec §7.6): close active incidents unseen for
    ``ttl_seconds``.

    A one-shot event type (audit findings, sec-scout, any fault with no
    registered recovery event) never gets a paired recovery, so the
    recovery-based ``run_close_sweep`` never retires it and the tracker grows
    unbounded (OPS 2026-07 flood). This backstop closes any active incident that
    hasn't re-fired within the TTL; a still-firing condition keeps bumping
    ``last_seen_at`` and stays open. Same PG-first ordering + per-incident
    isolation as ``run_close_sweep``; the gh comment marks it a stale close so it
    is distinguishable from a recovery-driven close.
    """
    closed = 0
    projection_failed = 0
    for inc_id in store.ttl_due_closes(ttl_seconds):
        try:
            inc = store.get(inc_id)
            # `ttl_expired`, NOT `auto_resolved` (migration 059): giving up waiting
            # is not an observed recovery, and conflating them masks the very blind
            # spot this sweep bounds — a still-broken thing whose alert went quiet.
            if not store.close(inc_id, close_reason="ttl_expired"):
                continue
            closed += 1
            if not _close_projection(
                client,
                inc,
                "Auto-closed (stale — no re-fire within the TTL window).",
                sweep="ttl-close-sweep",
                tally=tally,
            ):
                projection_failed += 1
        except Exception:  # noqa: BLE001 — one bad incident must not abort the sweep
            logger.warning("ttl-close-sweep failed for incident %s", inc_id, exc_info=True)
    _log_projection_failures("ttl-close-sweep", projection_failed, closed)
    return closed


def run_supersede_sweep(
    store: _IncidentStoreLike,
    client: _GitHubClientLike,
    *,
    tally: ProjectionTally | None = None,
) -> int:
    """Retire unit-liveness incidents whose failed-unit set is a STRICT SUBSET of
    another active one, keeping the maximal set as the live tracker.

    #1544 made the liveness signature the sorted failed-unit SET, which collapses
    re-fires of a STABLE set. A set that GROWS (`a` -> `a,b` -> `a,b,c`) is still
    a genuinely different key each time, so the narrower incidents accumulate
    open while all describing one evolving condition. Superset containment is the
    honest relation here: if every unit in A is also failing in B, A carries no
    information B does not, so A is `superseded` (a close_reason the schema
    already allows — no migration).

    Deliberately conservative on four axes (each one a panel-review finding): the
    superseder must be in the SAME signature family, a STRICT superset, and
    strictly NEWER; and an unparseable signature is skipped rather than treated as
    the empty set (a subset of everything, which would close the whole family).
    Equal and incomparable sets are therefore left alone. Same PG-first
    ordering and per-incident isolation as the sweeps above — a GitHub failure
    after the PG close is logged and counted, and reconcile re-closes the issue.

    Out of scope: a set that SHIFTS rather than grows or shrinks
    (``{a,b} -> {b,c} -> {c,d}``) is incomparable at every step, so nothing is
    superseded and those rows rely on the TTL sweep.
    """
    # Group by signature FAMILY (event_type|domain|entity). Unit sets are only
    # comparable within one family — across families, an unrelated incident
    # elsewhere listing a superset would close a live one here. Unparseable rows
    # are dropped (never treated as the empty set, a subset of everything).
    families: dict[str, list[tuple[dict[str, Any], frozenset[str]]]] = {}
    for row in store.active_liveness_incidents():
        parsed = parse_liveness_signature(row.get("signature_debug") or "")
        if parsed is None:
            continue
        family, units = parsed
        families.setdefault(family, []).append((row, units))

    superseded = 0
    projection_failed = 0
    for group in families.values():
        for row, units in group:
            # Retire this row only if another incident in the SAME family is both
            # a STRICT superset AND strictly NEWER.
            #
            # STRICT (`>`, never `>=`): with `>=` two identical sets each see the
            # other as a "superset" and BOTH close — mutual annihilation of a live
            # condition (breakage-verified against
            # test_supersede_leaves_an_identical_set_alone).
            #
            # NEWER (`id >`): pure containment also killed the ACCURATE incident
            # during recovery — fix `a` of {a,b,c} and the next audit fires {b,c},
            # a subset, so the fresh correct row died while the stale {a,b,c}
            # survived lying about scope, churning a create+close every 10-minute
            # sweep. A GROWING set always yields a NEWER superset, so the target
            # noise still collapses; a SHRINKING one leaves the stale superset to
            # the TTL sweep (breakage-verified against
            # test_supersede_requires_the_superseder_to_be_NEWER).
            survivor = next(
                (
                    other_row
                    for other_row, other_units in group
                    if other_row["id"] != row["id"]
                    and other_units > units
                    and other_row["id"] > row["id"]
                ),
                None,
            )
            if survivor is None:
                continue
            inc_id = row["id"]
            try:
                if not store.close(inc_id, close_reason="superseded"):
                    continue
                superseded += 1
                gh_ref = (
                    f" (GitHub #{survivor['gh_issue_number']})"
                    if survivor.get("gh_issue_number")
                    else ""
                )
                if not _close_projection(
                    client,
                    row,
                    "Superseded — every unit in this incident is also failing in the "
                    f"broader, newer incident #{survivor['id']}{gh_ref}, which is now "
                    "the tracker for this condition.",
                    sweep="supersede-sweep",
                    tally=tally,
                ):
                    projection_failed += 1
            except Exception:  # noqa: BLE001 — one bad incident must not abort the sweep
                logger.warning("supersede-sweep failed for incident %s", inc_id, exc_info=True)
    _log_projection_failures("supersede-sweep", projection_failed, superseded)
    return superseded


def run_reconcile(
    store: _IncidentStoreLike,
    client: _GitHubClientLike,
    *,
    max_creates: int = 5,
    tally: ProjectionTally | None = None,
) -> dict[str, int]:
    """Heal PG<->GitHub both directions. Phase-ordered; per-incident isolated; capped."""
    open_issues = client.list_open_incident_issues()
    open_nums = {i["number"] for i in open_issues}
    creates = 0
    operator_resolved = 0
    reclosed = 0

    # (a) create/adopt/heal active incidents with no (live) issue — capped;
    # ensure_issue dedups by marker. A run of consecutive failures (None
    # returns or unexpected raises) trips a circuit breaker so a systemic
    # GitHub outage/rate-limit doesn't get re-hit once per needing-issue row.
    consecutive_failures = 0
    for inc in store.incidents_needing_issue():
        if creates >= max_creates:
            break
        if consecutive_failures >= _MAX_CONSECUTIVE_CREATE_FAILURES:
            logger.warning(
                "reconcile: %d consecutive create failures; stopping create pass "
                "(likely GitHub outage/rate-limit)",
                consecutive_failures,
            )
            break
        try:
            n = ensure_issue(client, store, inc["id"], open_issues=open_issues, allow_create=True)
            if n is None:
                consecutive_failures += 1
            else:
                consecutive_failures = 0
                if n not in open_nums:
                    creates += 1
        except Exception:  # noqa: BLE001
            consecutive_failures += 1
            logger.warning("reconcile create failed for incident %s", inc["id"], exc_info=True)

    # Issue numbers currently owned by an ACTIVE incident — computed ONCE and
    # reused by both (b) and (c). After a D4 reopen, the PRIOR closed row and
    # the NEW active row can both hold the same gh_issue_number (the reopened
    # issue); (c) must not re-close an issue a live incident owns.
    active = store.active_with_issue()
    active_nums = {i["gh_issue_number"] for i in active}

    # (b) operator-close reconcile: active incident whose issue is NOT in the
    # open set AND gh view confirms CLOSED (missing-from-list alone is not
    # sufficient — the list can lag or labels can be stripped).
    for inc in active:
        try:
            if (
                inc["gh_issue_number"] not in open_nums
                and client.issue_state(inc["gh_issue_number"]) == "CLOSED"
            ):
                if store.mark_operator_resolved(inc["id"]):
                    operator_resolved += 1
        except Exception:  # noqa: BLE001
            logger.warning(
                "reconcile operator-close failed for incident %s", inc["id"], exc_info=True
            )

    # (c) closed-in-PG but still-open-in-GH orphans → re-close. Skip issue
    # numbers a LIVE incident currently owns (post-reopen) — re-closing here
    # would clobber the live issue, and then (b) would falsely mark the
    # active row operator_resolved next pass.
    for inc in store.closed_with_issue():
        try:
            n = inc["gh_issue_number"]
            if n in open_nums and n not in active_nums:
                try:
                    client.close(n, "Closing (PG resolved).")
                    reclosed += 1
                    if tally is not None:
                        tally.ok += 1
                except GitHubError:
                    if tally is not None:
                        tally.failed += 1
        except Exception:  # noqa: BLE001
            logger.warning("reconcile re-close failed for incident %s", inc["id"], exc_info=True)

    return {
        "open_issues": len(open_nums),
        "creates": creates,
        "operator_resolved": operator_resolved,
        "reclosed": reclosed,
    }
