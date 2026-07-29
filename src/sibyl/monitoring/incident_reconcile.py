"""Runtime executor for the incident system's scheduled closes + PG<->GitHub
reconcile.

P0/P1a built the schema and the ``due_closes``/``incidents_needing_issue``/
``active_with_issue``/``closed_with_issue`` store queries, but nothing ever
walked them — the panel flagged this as a missing runtime executor. The two
functions here close that gap:

* :func:`run_close_sweep` executes ``due_closes`` (hysteresis-scheduled
  auto-resolutions): the GitHub issue is closed BEFORE the PG row, so a gh
  failure leaves the incident active and it retries next sweep instead of
  drifting PG and GitHub apart.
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
from typing import Any, Protocol

from sibyl.monitoring.incident_github import GitHubError
from sibyl.monitoring.incident_projector_github import ensure_issue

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


def run_close_sweep(
    store: _IncidentStoreLike, client: _GitHubClientLike, *, stability_seconds: int
) -> int:
    """Execute scheduled closes: close the GitHub issue BEFORE the PG row, so a
    gh failure leaves the incident active and it retries next sweep (no PG/GH
    drift). Each incident is isolated — one failure logs and moves on."""
    closed = 0
    for inc_id in store.due_closes(stability_seconds):
        try:
            inc = store.get(inc_id)
            if inc and inc.get("gh_issue_number"):
                try:
                    client.close(inc["gh_issue_number"], "Auto-resolved (recovered).")
                except GitHubError:
                    continue  # leave active → retried next sweep
            if store.close(inc_id, close_reason="auto_resolved"):
                closed += 1
        except Exception:  # noqa: BLE001 — one bad incident must not abort the sweep
            logger.warning("close-sweep failed for incident %s", inc_id, exc_info=True)
    return closed


def run_ttl_close_sweep(
    store: _IncidentStoreLike, client: _GitHubClientLike, *, ttl_seconds: int
) -> int:
    """TTL/manual-close fallback (spec §7.6): close active incidents unseen for
    ``ttl_seconds``.

    A one-shot event type (audit findings, sec-scout, any fault with no
    registered recovery event) never gets a paired recovery, so the
    recovery-based ``run_close_sweep`` never retires it and the tracker grows
    unbounded (OPS 2026-07 flood). This backstop closes any active incident that
    hasn't re-fired within the TTL; a still-firing condition keeps bumping
    ``last_seen_at`` and stays open. Same gh-before-pg ordering + per-incident
    isolation as ``run_close_sweep``; the gh comment marks it a stale close so it
    is distinguishable from a recovery-driven close.
    """
    closed = 0
    for inc_id in store.ttl_due_closes(ttl_seconds):
        try:
            inc = store.get(inc_id)
            if inc and inc.get("gh_issue_number"):
                try:
                    client.close(
                        inc["gh_issue_number"],
                        "Auto-closed (stale — no re-fire within the TTL window).",
                    )
                except GitHubError:
                    continue  # leave active → retried next sweep
            if store.close(inc_id, close_reason="auto_resolved"):
                closed += 1
        except Exception:  # noqa: BLE001 — one bad incident must not abort the sweep
            logger.warning("ttl-close-sweep failed for incident %s", inc_id, exc_info=True)
    return closed


def run_reconcile(
    store: _IncidentStoreLike, client: _GitHubClientLike, *, max_creates: int = 5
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
                except GitHubError:
                    pass
        except Exception:  # noqa: BLE001
            logger.warning("reconcile re-close failed for incident %s", inc["id"], exc_info=True)

    return {
        "open_issues": len(open_nums),
        "creates": creates,
        "operator_resolved": operator_resolved,
        "reclosed": reclosed,
    }
