"""Cross-domain liveness / dormant-book watchdog — the DETECTION half.

The enforce-gate checklist (docs/runbooks/enforce_gate_checklist.md) is the
*prevention* half of the dormant-book defense; this is the *detection* half the
expert panel flagged as missing: alarm when a domain that was producing activity
goes SILENT. That silent "0 orders / 0 fills / 0 settlements" failure hid for three
weeks on festina (2026-06-09..19). This generalizes ``festina/dormancy.py``
cross-domain, keyed on per-domain settlement-event activity (the flywheel's fuel).

"Unexpected" is the whole point: a legitimately-idle domain (e.g. NFL in the
offseason) had ~0 activity in the PRIOR window too, so it is NOT flagged. Only
"was active in the baseline window, now zero" alarms — the true dormant-book signal.

Pure + dependency-free core (``assess_liveness``) so it is trivially testable; the
``scripts/liveness_check.py`` runner supplies the per-domain counts (from
``sibyl_events`` channel='settlement') and fires the webhook.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DomainActivity:
    """Per-domain settlement-event counts over two windows."""

    domain: str
    recent: int  # events in the recent window (e.g. trailing 3 days)
    prior: int  # events in the prior/baseline window (e.g. the 3 days before that)


@dataclass(frozen=True)
class DomainLiveness:
    domain: str
    recent: int
    prior: int
    dormant: bool


@dataclass(frozen=True)
class LivenessVerdict:
    min_prior: int
    domains: tuple[DomainLiveness, ...]

    @property
    def dormant_domains(self) -> tuple[str, ...]:
        return tuple(d.domain for d in self.domains if d.dormant)

    @property
    def is_dormant(self) -> bool:
        return bool(self.dormant_domains)

    def summary_line(self) -> str:
        """One parseable line for logs + alert bodies."""
        status = "DORMANT" if self.is_dormant else "OK"
        parts = " ".join(
            f"{d.domain}={d.recent}/{d.prior}{'!' if d.dormant else ''}" for d in self.domains
        )
        return f"liveness:{status} dormant={list(self.dormant_domains)} [{parts}]"


def assess_liveness(activity: Sequence[DomainActivity], *, min_prior: int = 5) -> LivenessVerdict:
    """Flag domains that went silent unexpectedly.

    A domain is DORMANT iff it was active in the prior/baseline window
    (``prior >= min_prior``) but produced ZERO activity in the recent window. A
    domain that was already quiet (``prior < min_prior``) is NOT flagged — it is
    legitimately idle (offseason / not-yet-started), not a regression.
    """
    domains = tuple(
        DomainLiveness(
            domain=a.domain,
            recent=a.recent,
            prior=a.prior,
            dormant=(a.prior >= min_prior and a.recent == 0),
        )
        for a in activity
    )
    return LivenessVerdict(min_prior=min_prior, domains=domains)


def gather_activity(
    db: Any, *, recent_hours: float = 72.0, prior_hours: float = 72.0
) -> list[DomainActivity]:
    """Per-domain settlement counts from ``sibyl_events`` over recent vs prior windows.

    ``db`` is any object exposing ``fetch_all_dicts(query, params) -> list[dict]``
    (i.e. ``SibylDatabase``) — kept duck-typed so the module stays dependency-light
    and this is testable with a fake. Recent = last ``recent_hours``; prior =
    the ``prior_hours`` window immediately before that.
    """

    def _counts(hours_from: float, hours_to: float) -> dict[str, int]:
        rows = db.fetch_all_dicts(
            "SELECT domain, COUNT(*) AS n FROM sibyl_events "
            "WHERE channel = 'settlement' AND domain IS NOT NULL AND domain != '' "
            "AND created_at > now() - (%s || ' hours')::interval "
            "AND created_at <= now() - (%s || ' hours')::interval "
            "GROUP BY domain",
            (hours_from, hours_to),
        )
        return {r["domain"]: int(r["n"]) for r in rows}

    recent = _counts(recent_hours, 0.0)
    prior = _counts(recent_hours + prior_hours, recent_hours)
    domains = sorted(set(recent) | set(prior))
    return [DomainActivity(d, recent.get(d, 0), prior.get(d, 0)) for d in domains]
