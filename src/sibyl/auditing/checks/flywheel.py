"""Per-domain tournament liveness check (Phase B #2, audit W1).

The 2026-05-15 audit's W1 / D3 finding said "Per-domain tournament
runners missing for 6 of 7 domains" — that was outdated by the time it
shipped. ``research/tournament_registry.py:_FACTORIES`` already wires
all 7 domains (equities, crypto, nfl, mlb, nhl, weather, economics) to
per-domain Tournament subclasses via :func:`get_tournament`.

What's still missing is **liveness verification**: just because a
Tournament class exists doesn't mean rounds are being recorded against
it. A domain that registered a baseline challenger but has never
written a leaderboard update is structurally a no-op — the autonomous
loop assumes leaderboards drive auto-promotion, so a stale leaderboard
silently freezes shadow promotion for that domain.

This check fires WARN per domain when any of the following holds:
  - the domain is in ``SUPPORTED_DOMAINS`` but ``get_tournament(domain)``
    raises (factory missing or broken)
  - the leaderboard JSON at ``default_state_path(domain)`` is missing
  - the leaderboard's ``last_updated`` is >14d stale

Threshold rationale: a tournament that hasn't recorded a round in 2
weeks is effectively dormant. Equities runs weekly; the others should
update on every Sunday tournament-rank cron. 14d gives 2 misses of
margin before the operator hears about it.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from sibyl.auditing.framework import Finding, register_check

logger = logging.getLogger(__name__)


_LIVENESS_THRESHOLD_S = 14 * 86400  # 14 days


def _read_last_updated(path: Path) -> tuple[datetime | None, str]:
    """Parse the leaderboard's ``last_updated`` field. Returns (ts|None, reason)."""
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"unreadable: {type(exc).__name__}"
    if not isinstance(data, dict):
        return None, f"top-level not a dict (got {type(data).__name__})"
    raw = data.get("last_updated")
    if not raw:
        return None, "missing 'last_updated' field"
    try:
        ts = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError) as exc:
        return None, f"unparseable last_updated: {exc}"
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts, ""


@register_check(
    surface="flywheel/tournament_liveness",
    check_id="per_domain_tournament_liveness",
    description=(
        "every supported domain has an instantiable Tournament + a leaderboard "
        "updated within 14 days — catches the case where a registered domain "
        "tournament silently stops recording rounds"
    ),
)
def check_per_domain_tournament_liveness() -> list[Finding]:
    """Emit one Finding per domain — WARN if missing/stale tournament state."""
    try:
        from sibyl.research.tournament import default_state_path
        from sibyl.research.tournament_registry import (
            SUPPORTED_DOMAINS,
            get_tournament_or_none,
        )
    except Exception as exc:  # noqa: BLE001
        return [
            Finding(
                surface="flywheel/tournament_liveness",
                check_id="per_domain_tournament_liveness",
                severity="info",
                ok=True,
                summary=f"tournament registry import failed (off-host?): {type(exc).__name__}",
                actual=str(exc)[:200],
            )
        ]

    findings: list[Finding] = []
    now = datetime.now(UTC)

    for domain in sorted(SUPPORTED_DOMAINS):
        # 1. Confirm the factory wires up for this domain.
        try:
            tournament = get_tournament_or_none(domain)
        except Exception as exc:  # noqa: BLE001
            findings.append(
                Finding(
                    surface="flywheel/tournament_liveness",
                    check_id=f"tournament:{domain}",
                    severity="warn",
                    ok=False,
                    summary=f"tournament factory raised for {domain!r}",
                    expected="get_tournament_or_none returns a Tournament",
                    actual=f"{type(exc).__name__}: {exc}"[:200],
                    detail={"domain": domain, "factory_error": str(exc)[:500]},
                    remediation=(
                        "fix the Tournament subclass __init__ for this domain "
                        "(see research/tournament.py)"
                    ),
                )
            )
            continue
        if tournament is None:
            findings.append(
                Finding(
                    surface="flywheel/tournament_liveness",
                    check_id=f"tournament:{domain}",
                    severity="warn",
                    ok=False,
                    summary=f"no Tournament factory registered for {domain!r}",
                    expected="entry in research.tournament_registry._FACTORIES",
                    actual="(missing)",
                    detail={"domain": domain},
                    remediation=(
                        "register a per-domain Tournament subclass in "
                        "research/tournament_registry._FACTORIES"
                    ),
                )
            )
            continue

        # 2. Inspect the leaderboard JSON.
        path = default_state_path(domain)
        if not path.is_file():
            findings.append(
                Finding(
                    surface="flywheel/tournament_liveness",
                    check_id=f"tournament:{domain}",
                    severity="warn",
                    ok=False,
                    summary=f"tournament leaderboard for {domain!r} missing",
                    expected=f"{path} present after first round",
                    actual="(file not found)",
                    detail={"domain": domain, "path": str(path)},
                    remediation=(
                        "seed a baseline challenger via "
                        "scripts/seed_tournament_challengers.py and run the "
                        "sibyl-tournament-rank cron to record an initial round"
                    ),
                )
            )
            continue

        ts, fail_reason = _read_last_updated(path)
        if ts is None:
            findings.append(
                Finding(
                    surface="flywheel/tournament_liveness",
                    check_id=f"tournament:{domain}",
                    severity="warn",
                    ok=False,
                    summary=f"tournament leaderboard for {domain!r} malformed",
                    expected="dict with 'last_updated' ISO timestamp",
                    actual=fail_reason,
                    detail={"domain": domain, "path": str(path), "fail_reason": fail_reason},
                    remediation=(
                        "rebuild the leaderboard from rounds via Tournament.compute_leaderboard()"
                    ),
                )
            )
            continue

        age_s = int((now - ts).total_seconds())
        if age_s > _LIVENESS_THRESHOLD_S:
            findings.append(
                Finding(
                    surface="flywheel/tournament_liveness",
                    check_id=f"tournament:{domain}",
                    severity="warn",
                    ok=False,
                    summary=(
                        f"tournament for {domain!r} stale: "
                        f"age {age_s // 86400}d > threshold "
                        f"{_LIVENESS_THRESHOLD_S // 86400}d"
                    ),
                    expected=f"last_updated within {_LIVENESS_THRESHOLD_S}s",
                    actual=f"last_updated {ts.isoformat()} (age {age_s}s)",
                    detail={
                        "domain": domain,
                        "path": str(path),
                        "age_seconds": age_s,
                        "threshold_seconds": _LIVENESS_THRESHOLD_S,
                        "last_updated": ts.isoformat(),
                    },
                    remediation=(
                        "investigate why sibyl-tournament-rank isn't recording "
                        "rounds for this domain — likely a missing scorer "
                        "adapter or no TOURNAMENT_RUN tickets being enqueued"
                    ),
                )
            )
        else:
            findings.append(
                Finding(
                    surface="flywheel/tournament_liveness",
                    check_id=f"tournament:{domain}",
                    severity="info",
                    ok=True,
                    summary=f"tournament for {domain!r} live (age {age_s}s)",
                    detail={
                        "domain": domain,
                        "age_seconds": age_s,
                        "threshold_seconds": _LIVENESS_THRESHOLD_S,
                    },
                )
            )

    return findings
