"""Model registry consistency checks.

Two surfaces:

* ``models/registry_consistency`` — every production/shadow_production
  entry in ``models/registry.json`` has its artifact dir + metadata.json
  on disk (catches deleted models that still claim production).

* ``models/registry_json_pg_consistency`` — when the PG backend is
  available, JSON and PG registries agree on every model's status
  (catches the 2026-05-15 audit's T1 case: ``economics_bayesian_v3``
  deprecated in JSON while paper-economics is running, signalling PG
  likely has it as production and JSON is stale).
"""

from __future__ import annotations

import json
from pathlib import Path

from sibyl.auditing.framework import Finding, Severity, register_check
from sibyl.models.registry_diff import compare_backends


@register_check(
    surface="models/registry_consistency",
    check_id="registry_artifacts_match",
    description=(
        "every entry in models/registry.json with status='production' has "
        "an existing artifact directory + metadata.json on disk"
    ),
)
def check_registry_consistency() -> Finding:
    registry_path = Path("models/registry.json")
    if not registry_path.is_file():
        return Finding(
            surface="models/registry_consistency",
            check_id="registry_artifacts_match",
            severity="info",
            ok=True,
            summary="models/registry.json absent (probably off-host)",
        )

    try:
        registry = json.loads(registry_path.read_text())
    except Exception as exc:
        return Finding(
            surface="models/registry_consistency",
            check_id="registry_artifacts_match",
            severity="warn",
            ok=False,
            summary=f"registry.json unreadable: {type(exc).__name__}",
            actual=str(exc)[:200],
        )

    if not isinstance(registry, dict):
        return Finding(
            surface="models/registry_consistency",
            check_id="registry_artifacts_match",
            severity="warn",
            ok=False,
            summary="registry.json is not a dict (unexpected shape)",
            actual=f"type={type(registry).__name__}",
        )

    missing: list[str] = []
    # Accept any of these as proof the artifact exists. Different
    # trainers across the 7 domains use different conventions:
    #   - LightGBM/XGBoost (NFL, equities, MLB, NHL, weather): metadata.json
    #   - Older crypto trainers (v16b): metrics.json + model.json
    #   - Bayesian (Stan): posterior_summary.json
    artifact_signals = ("metadata.json", "metrics.json", "posterior_summary.json")
    # Serving tiers whose entries must have on-disk artifacts (incl. paper_active, WS1).
    serving_statuses = ("production", "shadow_production", "paper_active")

    for model_id, entry in registry.items():
        if not isinstance(entry, dict):
            continue
        status = entry.get("status", "")
        if status not in serving_statuses:
            continue
        path_str = entry.get("path") or f"models/{model_id}"
        path = Path(path_str)
        if not path.is_dir():
            missing.append(f"{model_id} (path={path_str} missing)")
            continue
        if not any((path / s).is_file() for s in artifact_signals):
            missing.append(f"{model_id} (no {' / '.join(artifact_signals)} in {path_str})")

    if missing:
        return Finding(
            surface="models/registry_consistency",
            check_id="registry_artifacts_match",
            severity="warn",
            ok=False,
            summary=f"{len(missing)} production model(s) missing on-disk artifacts",
            expected="every serving-tier entry has its artifact dir + metadata.json",
            actual="\n".join(missing[:5]),
            detail={"missing": missing},
            remediation=(
                "either restore the model artifact, or update registry.json to "
                "demote the entry to 'deprecated'"
            ),
        )

    n_prod = sum(
        1 for v in registry.values() if isinstance(v, dict) and v.get("status") in serving_statuses
    )
    return Finding(
        surface="models/registry_consistency",
        check_id="registry_artifacts_match",
        severity="info",
        ok=True,
        summary=f"all {n_prod} production/shadow models have artifacts on disk",
    )


@register_check(
    surface="models/registry_json_pg_consistency",
    check_id="json_pg_status_match",
    description=(
        "JSON registry and PG model_registry agree on per-model status — "
        "catches stale JSON after operator PG-side promote/demote/deprecate"
    ),
)
def check_registry_json_pg_consistency() -> Finding:
    diff = compare_backends()

    if not diff.pg_available:
        return Finding(
            surface="models/registry_json_pg_consistency",
            check_id="json_pg_status_match",
            severity="info",
            ok=True,
            summary=(f"PG backend unavailable; JSON has {diff.json_count} models (skipping diff)"),
            actual=diff.pg_error,
        )

    if not diff.drifts:
        return Finding(
            surface="models/registry_json_pg_consistency",
            check_id="json_pg_status_match",
            severity="info",
            ok=True,
            summary=(
                f"JSON ({diff.json_count}) and PG ({diff.pg_count}) registries "
                "in sync on per-model status"
            ),
        )

    live_drifts = diff.live_drifts()
    severity: Severity = "block_deploy" if live_drifts else "warn"
    headline = live_drifts or diff.drifts
    actual_lines = [
        f"{d.model_id} [{d.domain}]: json={d.json_status!r} pg={d.pg_status!r}"
        for d in headline[:5]
    ]
    remediation = (
        "decide which backend is authoritative (typically PG on gmk), then "
        "run `scripts/migrate_json_to_pg.py --reverse` to refresh JSON from "
        "PG, or correct the divergent row with `sibyl model promote/deprecate`."
    )
    return Finding(
        surface="models/registry_json_pg_consistency",
        check_id="json_pg_status_match",
        severity=severity,
        ok=False,
        summary=(
            f"{len(diff.drifts)} model(s) disagree across JSON/PG"
            + (f" — {len(live_drifts)} touch production/shadow" if live_drifts else "")
        ),
        expected="every model_id has the same status in JSON and PG",
        actual="\n".join(actual_lines),
        detail={
            "drift_count": len(diff.drifts),
            "live_drift_count": len(live_drifts),
            "drifts": [
                {
                    "model_id": d.model_id,
                    "domain": d.domain,
                    "json_status": d.json_status,
                    "pg_status": d.pg_status,
                    "kind": d.kind,
                }
                for d in diff.drifts
            ],
        },
        remediation=remediation,
    )
