"""Saved score definitions and frozen per-game formulas for sports models.

FeatureStore is a training input, never an inference dependency. A manifest
binds model/calibrator bytes to the score and formulas they were trained on.
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.atomic_io import atomic_write_text
from sibyl.autopilot.formula_parser import FormulaError, parse_and_evaluate
from sibyl.domains.shared.sports_native_provenance import (
    PARK_FILE,
    PROFILE_FILE,
    NativeProfile,
    read_native_contract,
)

logger = logging.getLogger(__name__)
MANIFEST = "sports_artifact.json"
_ROW_FUNCTIONS = {"ratio", "sign", "log", "abs", "clip"}
_HEADS = {"win_prob_model.json", "spread_model.json", "total_model.json"}


def require_new_artifact_directory(directory: Path) -> None:
    """Never relabel old calibrators or overwrite registered model evidence."""
    existing = [
        name
        for name in (
            *_HEADS,
            MANIFEST,
            "metadata.json",
            "feature_names.json",
            "multi_target_model.json",
            "beta_cal.json",
            "venn_abers.json",
        )
        if (directory / name).exists()
    ]
    if existing:
        raise FileExistsError(
            f"sports training requires a new artifact directory; existing files: {sorted(existing)}"
        )


def _dependencies(formula: str) -> set[str]:
    """Require a pointwise DSL expression; clip bounds must be literals."""
    tree = ast.parse(formula, mode="eval")
    functions: set[ast.Name] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Name) or node.func.id not in _ROW_FUNCTIONS:
            raise FormulaError("formula has no supported single-game evaluation contract")
        functions.add(node.func)
        if node.func.id == "clip":
            for bound in node.args[1:]:
                if any(isinstance(part, ast.Name) for part in ast.walk(bound)):
                    raise FormulaError("clip bounds must be numeric literals")
    return {
        node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and node not in functions
    }


def _evaluate(formula: str, frame: pd.DataFrame) -> pd.Series:
    # A one-row RangeIndex also avoids scalar/Series alignment differences in
    # the existing DSL functions. Training and serving execute the same unit.
    _dependencies(formula)
    values = [
        parse_and_evaluate(formula, pd.DataFrame([row.to_dict()])).iloc[0]
        for _, row in frame.iterrows()
    ]
    return pd.Series(values, index=frame.index, dtype=float)


def inject_sports_features(
    frame: pd.DataFrame, *, domain: str, store: Any = None
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """Snapshot latest adopted pointwise formulas and return their definitions."""
    out = frame.copy()
    recipes: list[dict[str, Any]] = []
    try:
        if store is None:
            from sibyl.learning.feature_store import FeatureStore

            store = FeatureStore()
        latest: dict[str, Any] = {}
        for meta in store.list_features(domain=domain):
            if meta.name not in latest or meta.version > latest[meta.name].version:
                latest[meta.name] = meta
    except Exception:
        logger.warning("sports feature catalog unavailable; no adopted features", exc_info=True)
        return out, recipes
    pending = {
        name: meta
        for name, meta in sorted(latest.items())
        if "adopted" in (meta.tags or [])
        and "deprecated" not in (meta.tags or [])
        and name not in out
    }
    while pending:
        progress = False
        for name, meta in list(pending.items()):
            try:
                if not meta.formula:
                    raise FormulaError("no saved formula")
                required = _dependencies(meta.formula)
                if not required.issubset(out.columns):
                    continue
                out[name] = _evaluate(meta.formula, out)
                recipes.append({"name": name, "version": meta.version, "formula": meta.formula})
            except (FormulaError, SyntaxError, TypeError, ValueError) as exc:
                logger.warning("sports adopted feature %s skipped: %s", name, exc)
            del pending[name]
            progress = True
        if not progress:
            logger.warning(
                "sports adopted features have missing/cyclic inputs: %s", sorted(pending)
            )
            break
    return out, recipes


def _needed_recipes(names: list[str], recipes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    needed = set(names)
    selected = []
    for recipe in reversed(recipes):
        if recipe["name"] in needed:
            selected.append(recipe)
            needed.update(_dependencies(recipe["formula"]))
    return list(reversed(selected))


def materialize_features(
    features: dict[str, Any], names: list[str], artifact: dict[str, Any] | None
) -> dict[str, Any]:
    """Rebuild frozen features, refusing structurally missing trained inputs."""
    result = dict(features)
    for recipe in (artifact or {}).get("adopted_features", []):
        required = _dependencies(recipe["formula"])
        missing = required - result.keys()
        if missing:
            raise ValueError(f"sports artifact missing formula inputs: {sorted(missing)}")
        result[recipe["name"]] = float(_evaluate(recipe["formula"], pd.DataFrame([result])).iloc[0])
    missing = set(names) - result.keys()
    if missing:
        raise ValueError(f"sports artifact missing trained features: {sorted(missing)}")
    return result


def mean_win_score(models: list[Any], features: Any) -> np.ndarray:
    """The same arithmetic-mean raw home-win score for calibration and serve."""
    if not models:
        raise ValueError("sports score has no members")
    return np.asarray(
        np.mean([model.predict_proba(features)[:, 1].astype(float) for model in models], axis=0),
        dtype=float,
    )


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_sports_artifact(
    directory: Path,
    *,
    domain: str,
    feature_names: list[str],
    adopted_features: list[dict[str, Any]],
    win_members: list[str],
    native_profile: NativeProfile | None = None,
) -> dict[str, Any]:
    """Write last, after every consumed artifact is present and immutable."""
    if native_profile is not None:
        native_profile.assert_current()
        if native_profile.domain != domain:
            raise ValueError("native profile domain mismatch")
        evidence = json.loads((directory / "sports_validation.json").read_bytes())
        if evidence.get("native_profile_sha256") != native_profile.contract["sha256"]:
            raise ValueError("native training/evaluation profile mismatch")
        native_profile.save(directory)
    files = _HEADS | set(win_members) | {"feature_names.json"}
    files.update(
        name for name in ("metadata.json", "sports_validation.json") if (directory / name).is_file()
    )
    calibrators = [
        name for name in ("beta_cal.json", "venn_abers.json") if (directory / name).is_file()
    ]
    files.update(calibrators)
    if native_profile is not None:
        files.update({PROFILE_FILE, *native_profile.resources})
    recipes = _needed_recipes(feature_names, adopted_features)
    recipe_names = {recipe["name"] for recipe in recipes}
    required_features = set(feature_names)
    for recipe in recipes:
        required_features.update(_dependencies(recipe["formula"]))
    manifest = {
        "version": 2 if native_profile is not None else 1,
        "domain": domain,
        "feature_names": feature_names,
        "adopted_features": recipes,
        "base_features": sorted(required_features - recipe_names),
        "win_score": {
            "target": "home_win",
            "aggregation": "arithmetic_mean",
            "members": win_members,
        },
        "calibration_input": "raw_win_score",
        "calibrators": calibrators,
        "files": {name: _digest(directory / name) for name in sorted(files)},
    }
    if native_profile is not None:
        manifest["native_profile_sha256"] = native_profile.contract["sha256"]
    atomic_write_text(directory / MANIFEST, json.dumps(manifest, indent=2, allow_nan=False))
    return manifest


def load_sports_artifact(
    directory: Path, *, domain: str, feature_names: list[str]
) -> dict[str, Any] | None:
    """Validate new bundles; never reinterpret ambiguous calibrated legacy NFL."""
    path = directory / MANIFEST
    if not path.exists():
        if (
            domain == "nfl"
            and len(list(directory.glob("win_prob_seed_*.json"))) >= 2
            and any((directory / name).exists() for name in ("beta_cal.json", "venn_abers.json"))
        ):
            raise ValueError(
                "legacy NFL calibrated ensemble has no score contract; offline refit required"
            )
        return None
    data: dict[str, Any] = json.loads(path.read_text())
    if data.get("version") not in (1, 2) or data.get("domain") != domain:
        raise ValueError("unsupported sports artifact contract version/domain")
    if data.get("feature_names") != feature_names or len(set(feature_names)) != len(feature_names):
        raise ValueError("sports artifact feature order mismatch")
    score = data.get("win_score", {})
    members = score.get("members", [])
    supported_members = [["win_prob_model.json"]]
    if domain == "nfl":
        supported_members.append(
            ["win_prob_model.json", *[f"win_prob_seed_{seed}.json" for seed in range(43, 47)]]
        )
    if (
        score.get("target") != "home_win"
        or score.get("aggregation") != "arithmetic_mean"
        or not isinstance(members, list)
        or not members
        or len(set(members)) != len(members)
        or members not in supported_members
        or data.get("calibration_input") != "raw_win_score"
    ):
        raise ValueError("unsupported sports artifact score contract")
    calibrators = data.get("calibrators", [])
    actual = [name for name in ("beta_cal.json", "venn_abers.json") if (directory / name).is_file()]
    if calibrators != actual:
        raise ValueError("sports artifact calibrator membership mismatch")
    required = _HEADS | set(members) | set(calibrators) | {"feature_names.json"}
    required.update(
        name for name in ("metadata.json", "sports_validation.json") if (directory / name).is_file()
    )
    if data["version"] == 2:
        required.update({PROFILE_FILE, "sports_validation.json"})
        if domain == "mlb":
            required.add(PARK_FILE)
        contract = read_native_contract(directory, domain=domain)
        if data.get("native_profile_sha256") != contract["sha256"]:
            raise ValueError("sports artifact native profile mismatch")
    if set(data.get("files", {})) != required:
        raise ValueError("sports artifact file membership mismatch")
    for name, digest in data["files"].items():
        content = (directory / name).read_bytes()
        if hashlib.sha256(content).hexdigest() != digest:
            raise ValueError(f"sports artifact digest mismatch: {name}")
        if data["version"] == 2 and name == "sports_validation.json":
            # Check lineage in the same bytes whose manifest hash was verified.
            # A byte hash alone does not establish evaluation/profile agreement.
            evidence = json.loads(content)
            if (
                not isinstance(evidence, dict)
                or not isinstance(evidence.get("native_profile_sha256"), str)
                or evidence["native_profile_sha256"] != data["native_profile_sha256"]
            ):
                raise ValueError("native validation/artifact profile mismatch")
    import xgboost as xgb

    for name in _HEADS | set(members):
        booster = xgb.Booster()
        booster.load_model(directory / name)
        if booster.num_features() != len(feature_names) or (
            booster.feature_names is not None and booster.feature_names != feature_names
        ):
            raise ValueError(f"sports artifact feature order/schema mismatch: {name}")
    known = set(data["base_features"])
    for recipe in data.get("adopted_features", []):
        if recipe["name"] in known or not isinstance(recipe["version"], int):
            raise ValueError("invalid sports adopted feature definition")
        if not _dependencies(recipe["formula"]).issubset(known):
            raise ValueError("sports adopted feature has missing/cyclic inputs")
        _evaluate(recipe["formula"], pd.DataFrame([{name: 1.0 for name in known}]))
        known.add(recipe["name"])
    if not set(feature_names).issubset(known):
        raise ValueError("sports artifact is missing trained feature definitions")
    return data


def static_prediction_metadata(
    *, calibration_tracker: Any = None, bayesian_blend: float = 0.0
) -> dict[str, Any]:
    """Describe the admitted runtime composition, including refused overlays.

    Sports validation scores the static heads and their saved calibrators. Neither
    a separately trained sibling posterior nor domain-global mutable calibration
    state has evidence for that composition. Trackers may collect observations,
    but may not change these serving classes' probabilities or intervals.
    """
    refused = []
    if bayesian_blend != 0.0:
        refused.append("bayesian_blend_unadmitted")
    if calibration_tracker is not None:
        refused.append("adaptive_calibration_unadmitted")
    return {
        "prediction_contract": "sports_xgboost_static:v1",
        "postprocessing_policy": "static_only",
        "refused_overlays": refused,
    }
