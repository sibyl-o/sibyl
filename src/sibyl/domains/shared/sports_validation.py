"""Held-out, static serving-score evidence for sports artifact comparisons."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.shared.sports_artifacts import load_sports_artifact, mean_win_score
from sibyl.domains.shared.sports_native_provenance import NativeProfile, load_native_profile

VALIDATION_FILE = "sports_validation.json"
PREDICTION_CONTRACT = "home_moneyline_yes:raw_mean_then_beta_then_clip_0.01_0.99:v1"


def validation_partitions(
    games: pd.DataFrame, game_ids: pd.Index, *, domain: str
) -> dict[str, pd.Index]:
    """Keep whole provider date/week groups in chronological partitions.

    NFL's query provides season/week, so an entire week is indivisible.
    MLB/NHL game_date is a provider civil-date label, not a kickoff instant:
    accept date labels/naive midnight representations and refuse timestamps
    requiring a calendar conversion. Approximate row fractions never split a
    group. Calibration always precedes final evaluation.
    """
    indexed = games.set_index("game_id", verify_integrity=True).loc[game_ids]
    if not game_ids.is_unique:
        raise ValueError("validation game IDs must be unique")
    groups: dict[Any, list[Any]] = {}
    if domain == "nfl":
        for game_id, row in indexed.iterrows():
            season, week = row["season"], row["week"]
            if (
                pd.isna(season)
                or pd.isna(week)
                or int(season) != season
                or int(week) != week
                or season <= 0
                or week <= 0
            ):
                raise ValueError("NFL validation requires valid season/week groups")
            groups.setdefault((int(season), int(week)), []).append(game_id)
        names, targets = ["calibration", "evaluation"], [0.4]
    elif domain in {"mlb", "nhl"}:
        for game_id, value in indexed["game_date"].items():
            if pd.isna(value) or not isinstance(value, (str, date, np.datetime64)):
                raise ValueError("sports validation requires provider game-date labels")
            stamp = pd.Timestamp(value)
            if pd.isna(stamp) or stamp.tzinfo is not None or stamp != stamp.normalize():
                raise ValueError("game_date requires a date-only provider calendar label")
            groups.setdefault(stamp, []).append(game_id)
        names, targets = ["early_stopping", "calibration", "evaluation"], [0.6, 0.8]
    else:
        raise ValueError(f"unsupported sports validation domain: {domain}")
    ordered = [groups[key] for key in sorted(groups)]
    if len(ordered) < len(names):
        raise ValueError("sports validation needs distinct date/week groups for each partition")
    ends = [0, *np.cumsum([len(group) for group in ordered]).tolist()]
    cuts = [0]
    for offset, target in enumerate(targets):
        # Leave at least one complete group for every remaining partition.
        last = len(ordered) - (len(targets) - offset)
        cuts.append(
            min(
                range(cuts[-1] + 1, last + 1),
                key=lambda boundary: abs(ends[boundary] - len(game_ids) * target),
            )
        )
    cuts.append(len(ordered))
    flat = [game_id for group in ordered for game_id in group]
    return {
        name: pd.Index(flat[ends[start] : ends[end]], name=game_ids.name)
        for name, start, end in zip(names, cuts, cuts[1:])
    }


def validation_evidence(
    *,
    domain: str,
    features: pd.DataFrame,
    labels: pd.Series,
    models: list[Any],
    beta_cal: Any,
    excluded_ids: Any,
    native_profile: NativeProfile | None = None,
) -> dict[str, Any]:
    """Score rows unused by fitting, early stopping or calibration."""
    if native_profile is not None:
        native_profile.assert_current()
        if native_profile.domain != domain:
            raise ValueError("native validation domain mismatch")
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
    if native_profile is not None:
        native_profile.assert_current()
        evidence["native_profile_sha256"] = native_profile.contract["sha256"]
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


def read_validation(entry: Any, *, require_native: bool = False) -> dict[str, Any]:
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
    if artifact["version"] == 2:
        if evidence.get("native_profile_sha256") != artifact["native_profile_sha256"]:
            raise ValueError("native validation/artifact profile mismatch")
    elif require_native:
        raise ValueError("candidate requires verified native extraction evidence")
    if require_native:
        load_native_profile(
            directory, domain=entry.domain, expected_sha256=artifact["native_profile_sha256"]
        )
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
