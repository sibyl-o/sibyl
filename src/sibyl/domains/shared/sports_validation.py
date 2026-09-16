"""Held-out, static serving-score evidence for sports artifact comparisons."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.shared.sports_artifacts import load_sports_artifact, mean_win_score

VALIDATION_FILE = "sports_validation.json"
PREDICTION_CONTRACT = "home_moneyline_yes:raw_mean_then_beta_then_clip_0.01_0.99:v1"


def validation_evidence(
    *,
    domain: str,
    features: pd.DataFrame,
    labels: pd.Series,
    models: list[Any],
    beta_cal: Any,
    excluded_ids: Any,
) -> dict[str, Any]:
    """Score rows unused by fitting, early stopping or calibration."""
    raw = mean_win_score(models, features)
    probabilities = [
        beta_cal.transform(float(p)) if beta_cal is not None else float(p) for p in raw
    ]
    evidence = {
        "version": 1,
        "domain": domain,
        "prediction_contract": PREDICTION_CONTRACT,
        "game_ids": [str(value) for value in features.index],
        "labels": [int(value) for value in labels.loc[features.index]],
        "probabilities": np.clip(probabilities, 0.01, 0.99).tolist(),
        "excluded_game_ids": sorted({str(value) for value in excluded_ids}),
    }
    _validate(evidence, domain=domain)
    return evidence


def _validate(evidence: dict[str, Any], *, domain: str) -> None:
    if (
        evidence.get("version") != 1
        or evidence.get("domain") != domain
        or evidence.get("prediction_contract") != PREDICTION_CONTRACT
    ):
        raise ValueError("unsupported sports validation score contract")
    ids = evidence["game_ids"]
    labels = evidence["labels"]
    probabilities = evidence["probabilities"]
    excluded = evidence["excluded_game_ids"]
    if (
        not ids
        or len(ids) != len(set(ids))
        or not all(isinstance(value, str) and value for value in ids)
        or len(labels) != len(ids)
        or len(probabilities) != len(ids)
        or not set(labels).issubset({0, 1})
        or not all(np.isfinite(p) and 0.01 <= p <= 0.99 for p in probabilities)
        or not excluded
        or not set(ids).isdisjoint(excluded)
    ):
        raise ValueError("invalid sports validation rows or fit/calibration overlap")


def validation_metrics(evidence: dict[str, Any]) -> dict[str, float]:
    """Recompute gated metrics from the saved static serving probabilities."""
    from sklearn.metrics import accuracy_score, brier_score_loss, roc_auc_score

    labels = evidence["labels"]
    probabilities = np.asarray(evidence["probabilities"])
    return {
        "win_accuracy": float(accuracy_score(labels, probabilities >= 0.5)),
        "win_auc": float(roc_auc_score(labels, probabilities))
        if len(set(labels)) == 2
        else float("nan"),
        "win_brier": float(brier_score_loss(labels, probabilities)),
    }


def read_validation(entry: Any) -> dict[str, Any]:
    """Only hash-bound evidence from a supported model bundle can gate promotion."""
    directory = Path(entry.path)
    names = json.loads((directory / "feature_names.json").read_text())
    artifact = load_sports_artifact(directory, domain=entry.domain, feature_names=names)
    if artifact is None or VALIDATION_FILE not in artifact["files"]:
        raise ValueError(
            f"{entry.model_id} has no verified held-out serving evidence; "
            "offline evaluation required"
        )
    evidence: dict[str, Any] = json.loads((directory / VALIDATION_FILE).read_text())
    _validate(evidence, domain=entry.domain)
    if len(set(evidence["labels"])) < 2:
        raise ValueError(f"{entry.model_id} validation lacks both outcomes")
    return evidence


def require_common_games(candidate: dict[str, Any], incumbent: dict[str, Any]) -> None:
    """Never turn differing samples, changed labels or score profiles into gains."""
    cand_rows = dict(zip(candidate["game_ids"], candidate["labels"]))
    prod_rows = dict(zip(incumbent["game_ids"], incumbent["labels"]))
    if (
        candidate["domain"] != incumbent["domain"]
        or candidate["prediction_contract"] != incumbent["prediction_contract"]
        or cand_rows != prod_rows
    ):
        raise ValueError(
            "sports comparison requires identical held-out games, labels and serving score contract"
        )
