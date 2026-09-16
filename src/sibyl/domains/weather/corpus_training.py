"""Deterministic offline fit and reload verification for the verified bias baseline."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from typing import Any

from sibyl.domains.weather.corpus import PREDICTOR, digest, instant, materialize_corpus
from sibyl.domains.weather.data.bias_correction import BiasCorrector, _get_season
from sibyl.domains.weather.training_contract import fresh_artifact_directory


def fit_corpus(source: dict, holdout_fraction: float) -> tuple[dict, list[dict], dict]:
    if not 0 < holdout_fraction < 1:
        raise ValueError("holdout fraction must be between zero and one")
    rows = materialize_corpus(source)
    dates = sorted({r["target_date"] for r in rows})
    n_train = int(len(dates) * (1 - holdout_fraction))
    if n_train < 5 or len(dates) - n_train < 2:
        raise ValueError("need >=5 fit dates and >=2 held-out dates")
    train_dates = set(dates[:n_train])
    train = [r for r in rows if r["target_date"] in train_dates]
    holdout = [r for r in rows if r["target_date"] not in train_dates]
    first_decision = min(instant(r["day_start_utc"]) for r in holdout) - timedelta(microseconds=1)
    purged = [r for r in train if instant(r["label_available_at"]) >= first_decision]
    train = [r for r in train if instant(r["label_available_at"]) < first_decision]
    if len({r["target_date"] for r in train}) < 5:
        raise ValueError("need >=5 fit dates with labels available before holdout decision")

    groups: dict[tuple, list[dict]] = {}
    for row in train:
        key = (row["city"], _get_season(row["target_date"]))
        groups.setdefault(key, []).append(row)
    bias = BiasCorrector()
    params: dict[str, dict] = {}
    bases = []
    for (city, season), group in groups.items():
        if len(group) < 5:
            raise ValueError("each city/season requires >=5 fit dates")
        # One residual distribution cannot honestly represent multiple run
        # horizons or forecast grid cells. Split corpora before fitting them.
        geometry = {(r["run_lead_hours"], r["grid_latitude"], r["grid_longitude"]) for r in group}
        if len(geometry) != 1:
            raise ValueError("mixed run horizons/grid cells in fit group")
        row = group[0]
        fitted = bias.train(
            city,
            [r["forecast_high_f"] for r in group],
            [r["observed_high_f"] for r in group],
            season,
        )
        if fitted.bias_std <= 0:
            raise ValueError("degenerate fitted spread")
        params.setdefault(city, {})[season] = asdict(fitted)
        keys = (
            "station",
            "product",
            "metric",
            "units",
            "geometry_version",
            "forecast_location_basis",
            "predictor_basis",
            "run_lead_hours",
            "grid_latitude",
            "grid_longitude",
        )
        bases.append({**{k: row[k] for k in keys}, "season": season})
    squared = []
    for row in holdout:
        if not any(
            row["station"] == b["station"]
            and _get_season(row["target_date"]) == b["season"]
            and all(row[k] == b[k] for k in ("run_lead_hours", "grid_latitude", "grid_longitude"))
            for b in bases
        ):
            raise ValueError("held-out group lacks fitted basis")
        corrected, _ = bias.correct(row["city"], row["forecast_high_f"], row["target_date"])
        squared.append((corrected - row["observed_high_f"]) ** 2)
    receipt = {
        "version": "weather_verified_bias_fit_v1",
        "predictor_basis": PREDICTOR,
        "holdout_fraction": holdout_fraction,
        "n_train": len(train),
        "n_holdout": len(holdout),
        "date_partitions": {
            "train": sorted({r["target_date"] for r in train}),
            "holdout": dates[n_train:],
        },
        "purged_label_dates": sorted({r["target_date"] for r in purged}),
        "fit_as_of": first_decision.isoformat(),
        "rows_sha256": digest(rows),
        "metric_role": "untuned_heldout_temperature_rmse",
        "heldout_rmse_f": (sum(squared) / len(squared)) ** 0.5,
        "scope": "offline_review_candidate",
        "empirical_skill_claim": False,
    }
    return params, bases, receipt


def train_corpus(
    corpus_path: Path, output: Path, *, holdout_fraction: float = 0.2
) -> dict[str, Any]:
    raw = Path(corpus_path).read_bytes()
    source = json.loads(raw)
    params, bases, receipt = fit_corpus(source, holdout_fraction)
    with fresh_artifact_directory(Path(output)) as staged:
        (staged / "corpus.json").write_bytes(raw)
        (staged / "bias_corrections.json").write_text(json.dumps(params, indent=2))
        (staged / "training_receipt.json").write_text(json.dumps(receipt, indent=2))
        manifest = {
            "version": "weather_artifact_basis_v2",
            "target_bases": bases,
            "corpus_sha256": hashlib.sha256(raw).hexdigest(),
            "artifact_sha256": {
                "bias_corrections.json": hashlib.sha256(
                    (staged / "bias_corrections.json").read_bytes()
                ).hexdigest()
            },
            "receipt_sha256": hashlib.sha256(
                (staged / "training_receipt.json").read_bytes()
            ).hexdigest(),
        }
        (staged / "weather_target_basis.json").write_text(json.dumps(manifest, indent=2))
    return {**receipt, "output_path": str(output), "compact_target_eligible": True}


def validated_bundle_parameters(root: Path, manifest: dict) -> dict | None:
    """Reparse evidence and reproduce every admitted fitted parameter on reload."""
    try:
        if set(manifest["artifact_sha256"]) != {"bias_corrections.json"}:
            return None
        raw = (root / "corpus.json").read_bytes()
        receipt_raw = (root / "training_receipt.json").read_bytes()
        if (
            hashlib.sha256(raw).hexdigest() != manifest["corpus_sha256"]
            or hashlib.sha256(receipt_raw).hexdigest() != manifest["receipt_sha256"]
        ):
            return None
        receipt = json.loads(receipt_raw)
        params, bases, expected = fit_corpus(json.loads(raw), receipt["holdout_fraction"])
        valid = bool(
            params == json.loads((root / "bias_corrections.json").read_text())
            and bases == manifest["target_bases"]
            and receipt == expected
        )
        return params if valid else None
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return None
