"""GitHub projection for the incident system.

``ensure_issue`` is the single chokepoint the whole system routes through to
create a GitHub issue for an incident — no other code calls
``GitHubClient.create_issue``. It makes issue creation idempotent across
crashes (a create-then-store-write-crash must not create a duplicate on the
next call) via adopt-by-marker, and routes D4 reopen semantics: a recurrence
of a signature whose prior incident was auto-resolved reopens that same
issue; a recurrence of a signature the operator deliberately closed gets a
NEW issue that links back (never overriding the operator's close).
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from sibyl.monitoring.incident_github import GitHubError
from sibyl.monitoring.incident_redact import redact

logger = logging.getLogger(__name__)


class _GitHubClientLike(Protocol):
    def list_open_incident_issues(self) -> list[dict[str, Any]]: ...
    def create_issue(self, title: str, body: str, labels: list[str]) -> int: ...
    def reopen(self, number: int, comment: str) -> None: ...
    def comment(self, number: int, body: str) -> None: ...
    def close(self, number: int, comment: str) -> None: ...


class _IncidentStoreLike(Protocol):
    def get(self, incident_id: int) -> dict[str, Any] | None: ...
    def set_gh_issue_number(self, incident_id: int, number: int) -> None: ...
    def most_recent_closed(self, signature_hash: str) -> dict[str, Any] | None: ...
    def increment_reopen_count(self, incident_id: int) -> None: ...


def _observed_values(inc: dict[str, Any]) -> str:
    """The RAW alert message, or "" when unavailable.

    `signature_debug` is engineered for HASHING: `incident_signature.py`
    collapses every number to `<n>` so that `r=0.005` and `r=0.033` dedup onto
    one row. Rendering it as the operator payload therefore strips exactly the
    part that carries the information — a `model_degradation` issue read
    "pearson r=<n> (threshold=<n>), brier=<n>, n=<n>", which says only that a
    threshold exists (#1721). The raw message was already persisted in
    `payload`; it was simply never read back.

    Fail-soft by construction: a malformed or legacy payload yields "" and the
    body renders exactly as before rather than breaking the projection.
    """
    payload = inc.get("payload")
    if not isinstance(payload, dict):
        return ""
    message = payload.get("message")
    if not isinstance(message, str) or not message.strip():
        return ""
    return message.strip()


# Generous vs observed reality (122 live incidents: max 929 chars, mean 152) but
# far under GitHub's 65536-char issue-body limit, leaving room for the rest of
# the body. #1722 made unit-liveness alerts enumerate the COMPLETE failed-unit
# set, so these messages grow with the fleet — a bound belongs here now.
_OBSERVED_CAP = 8000


def _fenced(text: str) -> str:
    """Render `text` in a code fence that the text itself cannot break.

    A message containing ``` would close a 3-backtick fence early and spill the
    remainder as markdown. Pick a fence longer than the longest backtick run.
    No live message contains a backtick today, but AlertManager uses free-text
    alert TITLES as its message, so this is externally-sourced text.

    Truncation here is SAFE, unlike in the unit-liveness sweeper (#1722): the
    dedup signature is computed at INGRESS from the raw message, so this body is
    a pure projection. Shortening it loses display detail and cannot fork a
    signature. Do not reason from #1722's "never truncate" rule to here — it is
    the opposite case.
    """
    if len(text) > _OBSERVED_CAP:
        omitted = len(text) - _OBSERVED_CAP
        text = text[:_OBSERVED_CAP] + f"\n… [{omitted} more chars omitted]"
    longest = 0
    run = 0
    for ch in text:
        run = run + 1 if ch == "`" else 0
        longest = max(longest, run)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


def _issue_body_context(inc: dict[str, Any]) -> str:
    parts = [
        f"Severity: {inc['severity']}",
        f"Domain: {inc['domain']}",
        f"State: {inc['state']}",
        f"Signature: {inc['signature_debug']}",
    ]
    observed = _observed_values(inc)
    if observed:
        # Secret redaction still applies (the caller wraps this in `redactor`);
        # what does NOT apply is the signature canonicalizer, which is the whole
        # point — this section exists to carry the values it erases.
        parts.append("\n### Observed values\n\n" + _fenced(observed))
    return "\n".join(parts)


def ensure_issue(
    client: _GitHubClientLike,
    store: _IncidentStoreLike,
    incident_id: int,
    *,
    open_issues: list[dict[str, Any]] | None = None,
    redactor: Any = redact,
    allow_create: bool = False,
) -> int | None:
    """Idempotently ensure a GitHub issue exists for ``incident_id``.

    Order: return-existing -> adopt-by-marker -> D4 (reopen-first on
    auto_resolved / relates-to on operator_resolved) -> create. Best-effort:
    failures during reopen/create are caught and result in ``None`` (leaving
    ``gh_issue_number`` NULL so the next call retries — dedup-safe via the
    adopt-by-marker step).

    ``allow_create`` defaults to ``False`` (fail-closed): unless the caller
    explicitly opts in, this function never reaches the create block, no
    matter how many times it's called. The sweep's ``run_reconcile`` is the
    only caller that passes ``allow_create=True`` — it is single-flighted
    by a flock, making it the sole place in the system that can ever
    create a new GitHub issue. Every branch above the create block (return-
    existing, adopt, D4) must remain pure or idempotent-only so repeated
    gated calls are always safe to retry.
    """
    inc = store.get(incident_id)
    if inc is None:
        return None
    if inc["gh_issue_number"] is not None:
        return int(inc["gh_issue_number"])

    signature_hash = inc["signature_hash"]
    marker = f"<!-- sig:{signature_hash} -->"

    # ── ADOPT: heal a create-succeeded-but-store-failed orphan ──────────
    issues = open_issues if open_issues is not None else client.list_open_incident_issues()
    for issue in issues:
        if marker in (issue.get("body") or ""):
            number = int(issue["number"])
            store.set_gh_issue_number(incident_id, number)
            return number

    # ── D4: route recurrence of a previously-closed signature ───────────
    relates: int | None = None
    prior = store.most_recent_closed(signature_hash)
    if prior is not None and prior["gh_issue_number"] is not None:
        prior_number = int(prior["gh_issue_number"])
        if prior["close_reason"] == "auto_resolved":
            try:
                client.reopen(prior_number, "Recurred after auto-resolve.")
            except GitHubError:
                logger.warning(
                    "ensure_issue: reopen of #%s failed, falling through to create",
                    prior_number,
                    exc_info=True,
                )
            else:
                store.set_gh_issue_number(incident_id, prior_number)
                store.increment_reopen_count(incident_id)
                return prior_number
        elif prior["close_reason"] == "operator_resolved":
            relates = prior_number

    if not allow_create:
        return None

    # ── CREATE ────────────────────────────────────────────────────────
    sev = inc["severity"]
    domain = inc["domain"]
    title = redactor(f"[{sev}] {inc['signature_debug']}")[:200]
    body = redactor(_issue_body_context(inc)) + "\n\n" + marker
    if relates is not None:
        body = f"Relates to #{relates}\n\n" + body
    labels = ["incident", f"sev/{sev}"] + ([f"domain/{domain}"] if domain else [])

    try:
        number = client.create_issue(title, body, labels)
    except GitHubError:
        logger.warning(
            "ensure_issue: create_issue failed for incident %s", incident_id, exc_info=True
        )
        return None
    store.set_gh_issue_number(incident_id, number)
    return number


class GitHubProjector:
    """Live drop-in replacement for ``DryRunProjector`` behind ``.project()``.

    Routes incident actions to the ``ensure_issue`` chokepoint plus comment.
    Closes are NOT routed here — ``run_close_sweep`` (``incident_reconcile.py``)
    calls ``client.close`` directly so a close failure is observable (leaves
    the PG row active) instead of swallowed by this projector.
    """

    def __init__(
        self,
        client: _GitHubClientLike,
        store: _IncidentStoreLike,
        *,
        redactor: Any = redact,
    ) -> None:
        self._client = client
        self._store = store
        self._redactor = redactor

    def project(self, action: dict[str, Any]) -> None:
        """Raises on delivery failure BY DESIGN (P1c.1 panel): the
        composite/ingress layer catches, logs, and keeps the
        pending_escalation marker; an internal catch here would silently
        report success."""
        kind = action.get("action")
        if kind == "open":
            ensure_issue(self._client, self._store, action["incident_id"])
        elif kind == "recurrence":
            number = ensure_issue(self._client, self._store, action["incident_id"])
            if number is not None:
                if action.get("transition") == "severity_escalated":
                    body = self._redactor(
                        f"Escalated to {action.get('severity', 'critical')} "
                        f"(occurrence #{action.get('occurrence_count')})."
                    )
                else:
                    body = self._redactor(
                        f"Recurred (occurrence #{action.get('occurrence_count')})."
                    )
                # Carry the CURRENT raw values (#1721). The issue body is written
                # once at creation, so without this the only numbers on the issue
                # are whatever was true when it opened — actively misleading for a
                # measurement alert whose reading has since moved. `payload` is
                # refreshed on every re-fire by the store's upsert.
                # Defensive by necessity, NOT by habit. `project()` raises on
                # delivery failure by design so the ingress retries — but this
                # read feeds an OPTIONAL context section, and a transient DB
                # error here would suppress the whole comment. Worse, the
                # projection slot is already claimed (`claim_projection_slot`,
                # 3600s window), so the hour's ONE recurrence notice would be
                # lost rather than retried. Fail-loud belongs on `comment()`,
                # which is the actual delivery.
                try:
                    inc = self._store.get(action["incident_id"])
                except Exception:  # noqa: BLE001 — enrichment must never block delivery
                    logger.warning(
                        "observed-values lookup failed for incident %s; "
                        "posting recurrence comment without it",
                        action.get("incident_id"),
                        exc_info=True,
                    )
                    inc = None
                observed = _observed_values(inc) if inc else ""
                if observed:
                    body += self._redactor(
                        "\n\n### Observed values (current)\n\n" + _fenced(observed)
                    )
                self._client.comment(number, body)
        else:
            logger.debug("GitHubProjector.project: no-op for action %r", kind)
