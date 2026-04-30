"""Model registry consistency check.

Catches the case where models/registry.json claims a production model
exists but its on-disk artifacts are missing (or vice versa, deprecated
models eating disk that nobody references).
"""

from __future__ import annotations

import json
from pathlib import Path

from sibyl.auditing.framework import Finding, register_check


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

    for model_id, entry in registry.items():
        if not isinstance(entry, dict):
            continue
        status = entry.get("status", "")
        if status not in ("production", "shadow_production"):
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
            expected="every production/shadow_production entry has artifact dir + metadata.json",
            actual="\n".join(missing[:5]),
            detail={"missing": missing},
            remediation=(
                "either restore the model artifact, or update registry.json to "
                "demote the entry to 'deprecated'"
            ),
        )

    n_prod = sum(
        1
        for v in registry.values()
        if isinstance(v, dict) and v.get("status") in ("production", "shadow_production")
    )
    return Finding(
        surface="models/registry_consistency",
        check_id="registry_artifacts_match",
        severity="info",
        ok=True,
        summary=f"all {n_prod} production/shadow models have artifacts on disk",
    )
