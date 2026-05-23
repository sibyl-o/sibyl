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


# ---------------------------------------------------------------------------
# Three new checks (2026-05-23). The tournament rec publisher was silent for
# 13 days: configs/tournament.toml declared variants, sibyl-tournament@*.service
# stayed Active, the leaderboard `last_updated` was fresh — but no rec ever
# landed in data/recommendations/recommendations.jsonl because LiveTrader had
# no publisher. The three checks below would have tripped on day 1.
# ---------------------------------------------------------------------------


_REC_FRESHNESS_THRESHOLD_S = 48 * 3600  # 48 hours
_OUTCOMES_FRESHNESS_THRESHOLD_S = 30 * 86400  # 30 days


def _parse_iso(s: str) -> datetime | None:
    """Tolerant ISO-8601 parser (accepts rec.updated_at + outcomes settled_at)."""
    if not s:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=UTC)
        except (TypeError, ValueError):
            continue
    try:
        ts = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts


@register_check(
    surface="flywheel/rec_queue_freshness",
    check_id="rec_queue_per_variant_freshness",
    description=(
        "every variant in configs/tournament.toml has at least one rec in "
        "data/recommendations/recommendations.jsonl within the last 48h — "
        "catches the publisher-gap regression class (the rec queue was "
        "structurally empty for 13 days before the 2026-05-23 fix)"
    ),
)
def check_rec_queue_per_variant_freshness() -> list[Finding]:
    """Emit one Finding per declared variant; WARN when no recent rec."""
    try:
        try:
            import tomllib
        except ImportError:  # pragma: no cover — Py<3.11
            import tomli as tomllib  # type: ignore[no-redef]
        from sibyl.monitoring.recommendations import RecommendationQueue
    except Exception as exc:  # noqa: BLE001
        return [
            Finding(
                surface="flywheel/rec_queue_freshness",
                check_id="rec_queue_per_variant_freshness",
                severity="info",
                ok=True,
                summary=f"rec-queue check skipped (off-host?): {type(exc).__name__}",
                actual=str(exc)[:200],
            )
        ]

    cfg_path = Path("configs/tournament.toml")
    if not cfg_path.is_file():
        return [
            Finding(
                surface="flywheel/rec_queue_freshness",
                check_id="rec_queue_per_variant_freshness",
                severity="info",
                ok=True,
                summary="configs/tournament.toml absent — no variants to check",
            )
        ]
    try:
        with cfg_path.open("rb") as fh:
            cfg = tomllib.load(fh)
    except Exception as exc:  # noqa: BLE001
        return [
            Finding(
                surface="flywheel/rec_queue_freshness",
                check_id="rec_queue_per_variant_freshness",
                severity="warn",
                ok=False,
                summary="configs/tournament.toml unparseable",
                actual=f"{type(exc).__name__}: {exc}"[:200],
            )
        ]

    variants: list[tuple[str, str]] = []  # (variant_name, domain)
    for domain, rows in (cfg.get("variants") or {}).items():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict) and row.get("name"):
                variants.append((str(row["name"]), str(domain)))
    if not variants:
        return [
            Finding(
                surface="flywheel/rec_queue_freshness",
                check_id="rec_queue_per_variant_freshness",
                severity="info",
                ok=True,
                summary="no variants declared in configs/tournament.toml",
            )
        ]

    now = datetime.now(UTC)
    queue = RecommendationQueue()
    try:
        snapshot = queue.current_state()
    except Exception as exc:  # noqa: BLE001
        return [
            Finding(
                surface="flywheel/rec_queue_freshness",
                check_id="rec_queue_per_variant_freshness",
                severity="warn",
                ok=False,
                summary="RecommendationQueue.current_state() raised",
                actual=f"{type(exc).__name__}: {exc}"[:200],
            )
        ]

    latest_by_variant: dict[str, datetime] = {}
    for rec in snapshot.values():
        ts = _parse_iso(rec.updated_at)
        if ts is None:
            continue
        prev = latest_by_variant.get(rec.strategy)
        if prev is None or ts > prev:
            latest_by_variant[rec.strategy] = ts

    findings: list[Finding] = []
    for variant_name, domain in variants:
        latest = latest_by_variant.get(variant_name)
        if latest is None:
            findings.append(
                Finding(
                    surface="flywheel/rec_queue_freshness",
                    check_id=f"rec_queue:{variant_name}",
                    severity="warn",
                    ok=False,
                    summary=f"no recs ever published for variant {variant_name!r}",
                    expected="at least one rec.strategy == variant_name in the queue",
                    actual="0 recs",
                    detail={"variant": variant_name, "domain": domain},
                    remediation=(
                        "verify sibyl-tournament@<variant>.service is running and "
                        "LiveTraderConfig.tournament_variant is wired through the "
                        "factory (configs/tournament.toml → tournament_runner.py "
                        "[tournament] block → SibylConfig.tournament.variant_name "
                        "→ LiveTraderConfig.tournament_variant → "
                        "_publish_tournament_rec). 2026-05-23 publisher fix."
                    ),
                )
            )
            continue
        age_s = int((now - latest).total_seconds())
        if age_s > _REC_FRESHNESS_THRESHOLD_S:
            findings.append(
                Finding(
                    surface="flywheel/rec_queue_freshness",
                    check_id=f"rec_queue:{variant_name}",
                    severity="warn",
                    ok=False,
                    summary=(
                        f"latest rec for {variant_name!r} is {age_s}s old "
                        f"(threshold {_REC_FRESHNESS_THRESHOLD_S}s)"
                    ),
                    detail={
                        "variant": variant_name,
                        "domain": domain,
                        "age_seconds": age_s,
                        "latest_at": latest.isoformat(),
                    },
                )
            )
        else:
            findings.append(
                Finding(
                    surface="flywheel/rec_queue_freshness",
                    check_id=f"rec_queue:{variant_name}",
                    severity="info",
                    ok=True,
                    summary=f"variant {variant_name!r} fresh (age {age_s}s)",
                    detail={
                        "variant": variant_name,
                        "domain": domain,
                        "age_seconds": age_s,
                    },
                )
            )
    return findings


@register_check(
    surface="flywheel/binary_tournament_outcomes",
    check_id="binary_tournament_outcomes_freshness",
    description=(
        "every binary domain (NFL, MLB, NHL, weather, economics, crypto) has "
        ">0 rows in data/validator_outcomes.jsonl within the last 30 days — "
        "catches the bridge-gap regression class (score_round_for_binary_"
        "challenger returned ic=None for years because nothing in the trader "
        "path wrote validator_outcomes.jsonl)"
    ),
)
def check_binary_tournament_outcomes_freshness() -> list[Finding]:
    """One Finding per binary domain. WARN when no outcomes in 30d."""
    try:
        from sibyl.research.tournament_registry import SUPPORTED_DOMAINS
    except Exception as exc:  # noqa: BLE001
        return [
            Finding(
                surface="flywheel/binary_tournament_outcomes",
                check_id="binary_tournament_outcomes_freshness",
                severity="info",
                ok=True,
                summary=f"check skipped (off-host?): {type(exc).__name__}",
                actual=str(exc)[:200],
            )
        ]

    binary_domains = sorted(SUPPORTED_DOMAINS - {"equities"})
    outcomes_path = Path("data/validator_outcomes.jsonl")
    counts: dict[str, int] = {d: 0 for d in binary_domains}
    cutoff = datetime.now(UTC).timestamp() - _OUTCOMES_FRESHNESS_THRESHOLD_S

    if outcomes_path.is_file():
        with outcomes_path.open() as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                d = str(row.get("domain") or "")
                if d not in counts:
                    continue
                ts = _parse_iso(str(row.get("settled_at") or ""))
                if ts is None or ts.timestamp() < cutoff:
                    continue
                counts[d] += 1

    findings: list[Finding] = []
    for d in binary_domains:
        n = counts[d]
        if n == 0:
            findings.append(
                Finding(
                    surface="flywheel/binary_tournament_outcomes",
                    check_id=f"binary_outcomes:{d}",
                    severity="warn",
                    ok=False,
                    summary=(
                        f"no validator-outcome rows for {d!r} in the last 30 days"
                    ),
                    expected=">0 rows with matching domain",
                    actual="0 rows",
                    detail={"domain": d, "path": str(outcomes_path)},
                    remediation=(
                        "verify the LiveTrader settlement bridge "
                        "(_write_validator_outcome_row) is firing for this "
                        "domain and that tournament_model_id is set in the "
                        "variant TOML so the bridge can attribute model_id. "
                        "2026-05-23 §2 bridge fix."
                    ),
                )
            )
        else:
            findings.append(
                Finding(
                    surface="flywheel/binary_tournament_outcomes",
                    check_id=f"binary_outcomes:{d}",
                    severity="info",
                    ok=True,
                    summary=f"{d!r} outcomes fresh: {n} rows in 30d",
                    detail={"domain": d, "rows_30d": n},
                )
            )
    return findings


@register_check(
    surface="flywheel/autopilot_canary",
    check_id="autopilot_canary_lookup_resolves",
    description=(
        "for every domain with a shadow_production model, the autopilot "
        "canary metric lookup resolves to a non-None value — catches the "
        "case where shadow models exist but no per-model rolling metric "
        "is reachable, freezing canary promotion silently"
    ),
)
def check_autopilot_canary_lookup_resolves() -> list[Finding]:
    """One Finding per shadow_production model. WARN when sharpe is None."""
    try:
        from sibyl.autopilot.retrain_loop import _attribution_proxy_metric
        from sibyl.models.registry import ModelRegistry
    except Exception as exc:  # noqa: BLE001
        return [
            Finding(
                surface="flywheel/autopilot_canary",
                check_id="autopilot_canary_lookup_resolves",
                severity="info",
                ok=True,
                summary=f"check skipped (off-host?): {type(exc).__name__}",
                actual=str(exc)[:200],
            )
        ]

    try:
        registry = ModelRegistry()
        shadows = [e for e in registry.list_all() if e.status == "shadow_production"]
    except Exception as exc:  # noqa: BLE001
        return [
            Finding(
                surface="flywheel/autopilot_canary",
                check_id="autopilot_canary_lookup_resolves",
                severity="warn",
                ok=False,
                summary="ModelRegistry read failed",
                actual=f"{type(exc).__name__}: {exc}"[:200],
            )
        ]

    if not shadows:
        return [
            Finding(
                surface="flywheel/autopilot_canary",
                check_id="autopilot_canary_lookup_resolves",
                severity="info",
                ok=True,
                summary="no shadow_production models — nothing to check",
            )
        ]

    findings: list[Finding] = []
    for entry in shadows:
        try:
            sharpe = _attribution_proxy_metric(entry.domain, entry.model_id, "sharpe")
        except Exception as exc:  # noqa: BLE001
            findings.append(
                Finding(
                    surface="flywheel/autopilot_canary",
                    check_id=f"canary_lookup:{entry.model_id}",
                    severity="warn",
                    ok=False,
                    summary=f"_attribution_proxy_metric raised for {entry.model_id!r}",
                    actual=f"{type(exc).__name__}: {exc}"[:200],
                )
            )
            continue
        if sharpe is None:
            findings.append(
                Finding(
                    surface="flywheel/autopilot_canary",
                    check_id=f"canary_lookup:{entry.model_id}",
                    severity="warn",
                    ok=False,
                    summary=(
                        f"no canary sharpe resolvable for {entry.model_id!r} "
                        f"(domain={entry.domain})"
                    ),
                    expected="non-None float via leaderboard / attribution / metrics.json",
                    actual="None",
                    detail={"domain": entry.domain, "model_id": entry.model_id},
                    remediation=(
                        "make sure the model has either a tournament leaderboard row "
                        "(needs tournament_runner.materialize + a variant pointing at "
                        "this model) or a populated models/<id>/metrics.json. "
                        "2026-05-23 §3 leaderboard fallback fix."
                    ),
                )
            )
        else:
            findings.append(
                Finding(
                    surface="flywheel/autopilot_canary",
                    check_id=f"canary_lookup:{entry.model_id}",
                    severity="info",
                    ok=True,
                    summary=(
                        f"canary sharpe resolved for {entry.model_id!r}: {sharpe:.4f}"
                    ),
                    detail={
                        "domain": entry.domain,
                        "model_id": entry.model_id,
                        "sharpe_30d": sharpe,
                    },
                )
            )
    return findings
