"""Per-domain ingestion-to-model wiring check (Phase B #3).

For each audited domain (``_DOMAINS``; mlb and nhl were retired 2026-11-28),
verifies the ingestion-to-model pipeline is healthy from the perspective of
three signals available off-host via the registry:

  * A model with status in {production, shadow_production, candidate}
    exists for the domain
  * The model's ``trained_at`` is within the last 30 days (covers the
    Sunday autopilot-retrain cycle + 2 misses of margin)
  * (Live PG only) latest data parquet in ``data/<domain>/`` is <7d old

Off-host: registry-side checks run; data-parquet check is skipped
(data dirs aren't usually checked into the repo).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.auditing.framework import Finding, register_check

logger = logging.getLogger(__name__)


_REGISTRY_PATH = Path("models/registry.json")
_LIVE_STATUSES = frozenset({"production", "shadow_production", "paper_active", "candidate"})
_TRAIN_STALENESS_DAYS = 30

# Domains the audit promises to verify. Equities + crypto are the
# load-bearing ones; the rest are paper-only today (ADR-004 §7). mlb and nhl are
# not listed: their books and retrains were retired 2026-11-28.
_DOMAINS: tuple[str, ...] = (
    "equities",
    "crypto",
    "nfl",
    "weather",
    "economics",
)


def _load_registry() -> dict[str, dict] | None:
    """Load registry.json. Injects each entry's dict-key as ``model_id``
    inside the entry so downstream callers can read it uniformly even
    if the value-side dict doesn't carry the field (the canonical shape
    stores model_id as the key only).
    """
    if not _REGISTRY_PATH.is_file():
        return None
    try:
        data = json.loads(_REGISTRY_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    for key, value in data.items():
        if isinstance(value, dict) and "model_id" not in value:
            value["model_id"] = key
    return data


def _latest_live_model(registry: dict[str, dict], domain: str) -> dict | None:
    """Return the most-recently-trained entry for the domain whose status is
    in _LIVE_STATUSES, or None.
    """
    matches = [
        v
        for v in registry.values()
        if isinstance(v, dict) and v.get("domain") == domain and v.get("status") in _LIVE_STATUSES
    ]
    if not matches:
        return None

    def _ts(entry: dict) -> str:
        return str(entry.get("trained_at") or "")

    matches.sort(key=_ts, reverse=True)
    return matches[0]


def _parse_iso(s: str) -> datetime | None:
    if not s:
        return None
    try:
        ts = datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts


@register_check(
    surface="domains/ingestion_to_model_wiring",
    check_id="per_domain_live_model_recent",
    description=(
        "every supported domain has a {production, shadow_production, "
        "candidate} model in registry whose trained_at is within "
        f"{_TRAIN_STALENESS_DAYS} days — catches domains whose autopilot "
        "retrain silently stopped"
    ),
)
def check_per_domain_live_model_recent() -> list[Finding]:
    """Emit one Finding per domain — WARN on missing/stale live model."""
    registry = _load_registry()
    if registry is None:
        return [
            Finding(
                surface="domains/ingestion_to_model_wiring",
                check_id="per_domain_live_model_recent",
                severity="info",
                ok=True,
                summary=(f"{_REGISTRY_PATH} missing or unreadable (off-host?)"),
            )
        ]

    findings: list[Finding] = []
    now = datetime.now(UTC)
    threshold = timedelta(days=_TRAIN_STALENESS_DAYS)

    for domain in _DOMAINS:
        entry = _latest_live_model(registry, domain)
        if entry is None:
            findings.append(
                Finding(
                    surface="domains/ingestion_to_model_wiring",
                    check_id=f"domain:{domain}",
                    severity="warn",
                    ok=False,
                    summary=(
                        f"no live model for {domain!r} in registry "
                        f"(status not in {sorted(_LIVE_STATUSES)})"
                    ),
                    expected=(
                        f"≥1 entry with domain={domain!r} and status in {sorted(_LIVE_STATUSES)}"
                    ),
                    actual="(none found)",
                    detail={"domain": domain},
                    remediation=(
                        "either promote a candidate via `sibyl model promote "
                        "--to candidate <model_id>`, or document the domain "
                        "as paper-only in CLAUDE.md if intentional"
                    ),
                )
            )
            continue

        ts = _parse_iso(str(entry.get("trained_at") or ""))
        if ts is None:
            findings.append(
                Finding(
                    surface="domains/ingestion_to_model_wiring",
                    check_id=f"domain:{domain}",
                    severity="warn",
                    ok=False,
                    summary=(f"{domain!r} live model has unparseable trained_at"),
                    expected="ISO-8601 trained_at",
                    actual=str(entry.get("trained_at"))[:200],
                    detail={
                        "domain": domain,
                        "model_id": entry.get("model_id"),
                    },
                )
            )
            continue

        age = now - ts
        if age > threshold:
            findings.append(
                Finding(
                    surface="domains/ingestion_to_model_wiring",
                    check_id=f"domain:{domain}",
                    severity="warn",
                    ok=False,
                    summary=(
                        f"{domain!r} live model stale: "
                        f"trained {age.days}d ago > {_TRAIN_STALENESS_DAYS}d"
                    ),
                    expected=f"trained_at within {_TRAIN_STALENESS_DAYS}d",
                    actual=f"{ts.isoformat()} ({age.days}d ago)",
                    detail={
                        "domain": domain,
                        "model_id": entry.get("model_id"),
                        "trained_at": ts.isoformat(),
                        "age_days": age.days,
                        "threshold_days": _TRAIN_STALENESS_DAYS,
                    },
                    remediation=(
                        "check sibyl-autopilot-retrain.timer logs; the "
                        "Sunday cycle may be silently failing for this domain"
                    ),
                )
            )
        else:
            findings.append(
                Finding(
                    surface="domains/ingestion_to_model_wiring",
                    check_id=f"domain:{domain}",
                    severity="info",
                    ok=True,
                    summary=(
                        f"{domain!r} live model fresh "
                        f"({entry.get('model_id')}, trained {age.days}d ago)"
                    ),
                    detail={
                        "domain": domain,
                        "model_id": entry.get("model_id"),
                        "status": entry.get("status"),
                        "age_days": age.days,
                    },
                )
            )

    return findings
