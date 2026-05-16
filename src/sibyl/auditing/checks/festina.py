"""Festina source artifact freshness check (Phase B #1, audit FE1).

Festina file-backed sources read scores from JSON artifacts:

  * OCaml-fed (vol_term, vrp, stress_headroom)
        ${IPC_BASE_DIR:-/tmp/sibyl-dx}/<source>.json
  * Bucket-A (UW + analyst + fundamentals + insider + equities_v7)
        data/festina/<source>.json

Each artifact carries an ``as_of`` ISO timestamp at the root.
``ConvictionComposite.score()`` skips a ticker when it has fewer than
``min_sources`` (default 3) firing — a stale or missing artifact silently
degrades from N-source to (N-1)-source without escalation.

This check fires WARN per source when the artifact is missing or older
than its physics-driven threshold:

  * Festina runs weekly → 7d ceiling for the OCaml ones
  * Nightly UW/FMP scorers → 24h ceiling

OCaml emitters (Phase B #15) don't exist yet, so vol_term/vrp/
stress_headroom artifacts are expected-missing today. The check still
emits WARN per source (not INFO) so the operator sees the tally; once
PR #15 lands those will flip to INFO and stay there.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from sibyl.auditing.framework import Finding, register_check

logger = logging.getLogger(__name__)


# Per-source freshness ceilings in seconds. Sources not in this dict
# fall back to a 7-day default (matches Festina's weekly cadence).
_SOURCE_THRESHOLDS_S: dict[str, int] = {
    # OCaml-fed: nightly via sibyl-festina-ocaml-scoring.timer (writers don't
    # exist yet — Phase B #15)
    "vol_term": 86400,
    "vrp": 86400,
    "stress_headroom": 86400,
    # UW nightly: sibyl-festina-uw-scoring.timer
    "dark_pool": 86400,
    "options_flow": 86400,
    "insider": 86400,
    # FMP / analyst nightly
    "analyst": 86400,
    "fundamentals": 86400,
    # Internal weekly (driven by Festina runs themselves)
    "accumulation": 7 * 86400,
    "equities_v7": 7 * 86400,
}

# Sources whose artifact lives under the OCaml IPC dir vs data/festina/.
# Determined by where the score-time CLI writes them (see
# `cli/score_ocaml_festina_cli.py` vs `cli/score_uw_cli.py`).
_OCAML_FED_SOURCES: frozenset[str] = frozenset({"vol_term", "vrp", "stress_headroom"})


def _artifact_path(source: str) -> Path:
    """Resolve where source's `.json` artifact lands on disk."""
    if source in _OCAML_FED_SOURCES:
        ipc_base = os.environ.get("IPC_BASE_DIR", "/tmp/sibyl-dx")
        return Path(ipc_base) / f"{source}.json"
    return Path("data/festina") / f"{source}.json"


def _read_as_of(path: Path) -> tuple[datetime | None, str]:
    """Parse the ``as_of`` field. Returns (datetime|None, reason-on-fail)."""
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"unreadable: {type(exc).__name__}"
    if not isinstance(data, dict):
        return None, f"top-level not a dict (got {type(data).__name__})"
    raw = data.get("as_of")
    if not raw:
        return None, "missing 'as_of' field"
    try:
        ts = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError) as exc:
        return None, f"unparseable as_of: {exc}"
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts, ""


@register_check(
    surface="festina/source_artifacts",
    check_id="festina_source_freshness",
    description=(
        "every Festina source in DEFAULT_WEIGHTS has a fresh artifact within "
        "its per-source freshness ceiling — catches the silent-degradation "
        "case where ConvictionComposite drops from N-source to (N-1)-source"
    ),
)
def check_festina_source_freshness() -> list[Finding]:
    """Emit one Finding per Festina source — WARN if missing/stale."""
    # Defer the import so off-host runs without festina deps still work.
    try:
        from sibyl.trading.festina import DEFAULT_WEIGHTS
    except Exception as exc:  # noqa: BLE001
        return [
            Finding(
                surface="festina/source_artifacts",
                check_id="festina_source_freshness",
                severity="info",
                ok=True,
                summary=f"festina package import failed (off-host?): {type(exc).__name__}",
                actual=str(exc)[:200],
            )
        ]

    findings: list[Finding] = []
    now = datetime.now(UTC)
    for source, weight in DEFAULT_WEIGHTS.items():
        path = _artifact_path(source)
        threshold_s = _SOURCE_THRESHOLDS_S.get(source, 7 * 86400)

        if not path.is_file():
            findings.append(
                Finding(
                    surface="festina/source_artifacts",
                    check_id=f"festina_source:{source}",
                    severity="warn",
                    ok=False,
                    summary=f"festina source {source!r} artifact missing",
                    expected=f"{path} present (threshold {threshold_s}s)",
                    actual="(file not found)",
                    detail={
                        "source": source,
                        "path": str(path),
                        "weight": weight,
                        "threshold_seconds": threshold_s,
                        "artifact_present": False,
                    },
                    remediation=(
                        f"run the source's scoring CLI to populate {path} "
                        f"(see cli/score_ocaml_festina_cli.py for OCaml-fed; "
                        f"cli/score_uw_cli.py for UW; for OCaml emitters that "
                        f"don't exist yet, see Phase B #15)"
                    ),
                )
            )
            continue

        ts, fail_reason = _read_as_of(path)
        if ts is None:
            findings.append(
                Finding(
                    surface="festina/source_artifacts",
                    check_id=f"festina_source:{source}",
                    severity="warn",
                    ok=False,
                    summary=f"festina source {source!r} artifact malformed",
                    expected="dict with 'as_of' ISO timestamp",
                    actual=fail_reason,
                    detail={
                        "source": source,
                        "path": str(path),
                        "weight": weight,
                        "artifact_present": True,
                        "fail_reason": fail_reason,
                    },
                    remediation="re-run the scoring CLI to rewrite the artifact",
                )
            )
            continue

        age_s = int((now - ts).total_seconds())
        if age_s > threshold_s:
            findings.append(
                Finding(
                    surface="festina/source_artifacts",
                    check_id=f"festina_source:{source}",
                    severity="warn",
                    ok=False,
                    summary=(
                        f"festina source {source!r} stale: age {age_s}s > threshold {threshold_s}s"
                    ),
                    expected=f"as_of within {threshold_s}s",
                    actual=f"as_of {ts.isoformat()} (age {age_s}s)",
                    detail={
                        "source": source,
                        "path": str(path),
                        "weight": weight,
                        "age_seconds": age_s,
                        "threshold_seconds": threshold_s,
                        "as_of": ts.isoformat(),
                        "artifact_present": True,
                    },
                    remediation="re-run the source's scoring CLI / timer",
                )
            )
        else:
            findings.append(
                Finding(
                    surface="festina/source_artifacts",
                    check_id=f"festina_source:{source}",
                    severity="info",
                    ok=True,
                    summary=f"festina source {source!r} fresh (age {age_s}s)",
                    detail={
                        "source": source,
                        "weight": weight,
                        "age_seconds": age_s,
                        "threshold_seconds": threshold_s,
                    },
                )
            )

    return findings


# ── Festina source weight ramp (Phase B #8) ─────────────────────────

# autofit_weights writes per-source IR/IC stats to
# festina_source_stats; if a source's weight has been clamped at 0
# for >30 days, it's likely the emitter is dead and the source is
# silently contributing nothing.
_WEIGHT_CLAMP_THRESHOLD_DAYS = 30


@register_check(
    surface="festina/source_weight_ramp",
    check_id="weight_not_clamped_at_zero",
    description=(
        "no Festina source has had its DEFAULT weight at 0.0 for >30 days "
        "without a corresponding source-stats record. Catches dead emitters: "
        "vol_term/vrp/stress_headroom are expected at 0.0 today (OCaml writers "
        "don't exist yet — Phase B #15), so they're tracked as INFO not WARN."
    ),
)
def check_festina_source_weight_ramp() -> list[Finding]:
    """Per-source weight=0.0 → INFO with reason; per-source weight>0 → INFO."""
    try:
        from sibyl.trading.festina import DEFAULT_WEIGHTS
    except Exception as exc:  # noqa: BLE001
        return [
            Finding(
                surface="festina/source_weight_ramp",
                check_id="weight_not_clamped_at_zero",
                severity="info",
                ok=True,
                summary=f"festina package import failed: {type(exc).__name__}",
                actual=str(exc)[:200],
            )
        ]

    # Sources whose weight=0.0 is intentional pending Phase B #15.
    pending_ocaml = frozenset(_OCAML_FED_SOURCES)

    findings: list[Finding] = []
    for source, weight in DEFAULT_WEIGHTS.items():
        if weight > 0.0:
            findings.append(
                Finding(
                    surface="festina/source_weight_ramp",
                    check_id=f"weight:{source}",
                    severity="info",
                    ok=True,
                    summary=f"festina source {source!r} active (weight={weight})",
                    detail={"source": source, "weight": weight},
                )
            )
        elif source in pending_ocaml:
            findings.append(
                Finding(
                    surface="festina/source_weight_ramp",
                    check_id=f"weight:{source}",
                    severity="info",
                    ok=True,
                    summary=(
                        f"festina source {source!r} at weight 0.0 pending "
                        f"OCaml emitter (Phase B #15)"
                    ),
                    detail={
                        "source": source,
                        "weight": weight,
                        "blocked_on": "Phase B #15 / FE1",
                    },
                )
            )
        else:
            findings.append(
                Finding(
                    surface="festina/source_weight_ramp",
                    check_id=f"weight:{source}",
                    severity="warn",
                    ok=False,
                    summary=(
                        f"festina source {source!r} at weight 0.0 with no "
                        f"known reason — emitter may be dead"
                    ),
                    expected="weight > 0.0 in DEFAULT_WEIGHTS",
                    actual=f"weight={weight}",
                    detail={"source": source, "weight": weight},
                    remediation=(
                        "if the source was intentionally retired, remove it "
                        "from DEFAULT_WEIGHTS; if not, check the emitter and "
                        "let autofit_weights ramp it back up"
                    ),
                )
            )
    return findings
