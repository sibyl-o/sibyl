#!/usr/bin/env python3
"""Score LLM-candidate features and promote the top-K.

Companion to ``sibyl.autopilot.feature_autopilot``. For each registered
feature tagged ``["candidate", "llm", <domain>]`` we:

1. Load the candidate's time series from the FeatureStore.
2. Train a small XGBoost model on the domain's base feature set WITH
   and WITHOUT the candidate, using the latest walk-forward split.
3. Compute the delta in mean CV log-loss AND the mean absolute SHAP
   contribution of the candidate column.
4. Append a leaderboard row to ``data/feature_autopilot/leaderboard.jsonl``.
5. Promote the top-K by tagging the FeatureStore entry as ``accepted``,
   and demote the rest with an ``rejected`` tag so the next retrain
   knows what to drop.

This script is intentionally defensive: any candidate that fails to
score (missing base data, shape mismatch, XGBoost error, etc.) is
logged and skipped, not crashed — keeping the CLI safe to wire into
cron.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import typer

from sibyl.learning.feature_store import FeatureMetadata, FeatureStore

logger = logging.getLogger(__name__)

app = typer.Typer(add_completion=False, no_args_is_help=False)


@dataclass
class ScoreResult:
    name: str
    domain: str
    version: int
    logloss_delta: float  # baseline - with_candidate (positive = candidate helped).
    shap_abs_mean: float
    n_rows: int
    accepted: bool
    error: str | None = None


# ---------------------------------------------------------------------------
# Core scoring
# ---------------------------------------------------------------------------


def _list_candidates(store: FeatureStore, domain: str | None) -> list[FeatureMetadata]:
    """Pull candidate features from the store, optionally filtered by domain."""
    results = store.list_features(tags=["candidate", "llm"])
    if domain:
        results = [r for r in results if r.domain == domain]
    # Skip already-judged entries.
    results = [
        r
        for r in results
        if "accepted" not in (r.tags or []) and "rejected" not in (r.tags or [])
    ]
    return results


def _load_candidate_series(store: FeatureStore, meta: FeatureMetadata) -> pd.Series | None:
    """Load the single-column candidate DataFrame and return the Series."""
    try:
        df = store.get(meta.name, version=meta.version)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not load candidate %s v%d: %s", meta.name, meta.version, exc)
        return None
    if meta.name not in df.columns:
        # Fallback: grab the first numeric column.
        numeric_cols = [c for c in df.columns if pd.api.types.is_numeric_dtype(df[c])]
        if not numeric_cols:
            return None
        return df[numeric_cols[0]]
    return df[meta.name]


def _load_base_matrix(domain: str) -> tuple[pd.DataFrame, pd.Series] | None:
    """Load the canonical base feature matrix + target for *domain*.

    Best effort — we look for a ``data/<domain>/base_features.parquet``
    plus a ``target`` column. Callers should skip when this returns
    None rather than crash.
    """
    path = Path("data") / domain / "base_features.parquet"
    if not path.is_file():
        return None
    try:
        df = pd.read_parquet(path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read %s: %s", path, exc)
        return None
    if "target" not in df.columns:
        return None
    y = df["target"].astype(float)
    x = df.drop(columns=["target"])
    return x, y


def _score_candidate(
    meta: FeatureMetadata,
    candidate: pd.Series,
    x: pd.DataFrame,
    y: pd.Series,
) -> ScoreResult:
    """Train XGBoost with/without candidate and diff log-loss + SHAP."""
    import xgboost as xgb
    from sklearn.metrics import log_loss
    from sklearn.model_selection import TimeSeriesSplit

    # Align candidate to base index.
    series = pd.to_numeric(candidate, errors="coerce").reindex(x.index).astype(float)
    # Bail if the candidate ends up all-NaN after alignment.
    if series.isna().all():
        return ScoreResult(
            name=meta.name,
            domain=meta.domain,
            version=meta.version,
            logloss_delta=float("nan"),
            shap_abs_mean=float("nan"),
            n_rows=0,
            accepted=False,
            error="candidate has no valid rows after alignment",
        )

    x_base = x.copy()
    x_with = x.copy()
    x_with[meta.name] = series.fillna(0.0)

    splitter = TimeSeriesSplit(n_splits=3)
    params = {
        "max_depth": 3,
        "eta": 0.1,
        "objective": "binary:logistic",
        "verbosity": 0,
    }

    baseline_losses: list[float] = []
    with_losses: list[float] = []
    shap_abs: list[float] = []

    for train_idx, test_idx in splitter.split(x_base):
        y_tr, y_te = y.iloc[train_idx], y.iloc[test_idx]
        # Baseline model.
        d_tr_b = xgb.DMatrix(x_base.iloc[train_idx], label=y_tr)
        d_te_b = xgb.DMatrix(x_base.iloc[test_idx], label=y_te)
        booster_b = xgb.train(params, d_tr_b, num_boost_round=30)
        pred_b = booster_b.predict(d_te_b)
        baseline_losses.append(log_loss(y_te, pred_b, labels=[0, 1]))

        # With-candidate model.
        d_tr_w = xgb.DMatrix(x_with.iloc[train_idx], label=y_tr)
        d_te_w = xgb.DMatrix(x_with.iloc[test_idx], label=y_te)
        booster_w = xgb.train(params, d_tr_w, num_boost_round=30)
        pred_w = booster_w.predict(d_te_w)
        with_losses.append(log_loss(y_te, pred_w, labels=[0, 1]))

        # SHAP via booster.predict(..., pred_contribs=True). The last
        # column is the bias, so drop it before picking the candidate.
        contribs = booster_w.predict(d_te_w, pred_contribs=True)
        if contribs.ndim == 2 and contribs.shape[1] >= len(x_with.columns):
            col_idx = list(x_with.columns).index(meta.name)
            shap_abs.append(float(np.abs(contribs[:, col_idx]).mean()))

    delta = float(np.mean(baseline_losses) - np.mean(with_losses))
    shap_val = float(np.mean(shap_abs)) if shap_abs else 0.0
    return ScoreResult(
        name=meta.name,
        domain=meta.domain,
        version=meta.version,
        logloss_delta=delta,
        shap_abs_mean=shap_val,
        n_rows=len(series.dropna()),
        accepted=False,
    )


def _append_leaderboard(path: Path, results: list[ScoreResult]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        ts = datetime.now(UTC).isoformat()
        for r in results:
            row = {**asdict(r), "ts": ts}
            fh.write(json.dumps(row, default=str) + "\n")


def _retag(store: FeatureStore, meta: FeatureMetadata, new_tag: str) -> None:
    """Rewrite the catalog entry's tags to include ``new_tag``."""
    # The FeatureStore surface doesn't expose a mutate-in-place method,
    # so we edit its underlying dict directly. This is the same pattern
    # as register() — read-modify-write under the file lock would be
    # ideal but overkill for an offline scoring job.
    tags = list(meta.tags or [])
    if new_tag not in tags:
        tags.append(new_tag)
    for entry in store._catalog:  # noqa: SLF001 — intentional peek.
        if entry["name"] == meta.name and entry["version"] == meta.version:
            entry["tags"] = tags
            break
    # Persist via the store's own helper.
    store._save_json(store._catalog_path, store._catalog)  # noqa: SLF001


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@app.command()
def score(
    domain: str | None = typer.Option(None, help="Limit to a single domain."),
    top_k: int = typer.Option(5, help="Number of top candidates to promote."),
    dry_run: bool = typer.Option(False, help="Score but do not re-tag FeatureStore entries."),
    leaderboard_path: str = typer.Option(
        "data/feature_autopilot/leaderboard.jsonl",
        help="Where to append per-run leaderboard rows.",
    ),
) -> None:
    """Score recent candidates and promote the top-K."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    store = FeatureStore()
    metas = _list_candidates(store, domain)
    if not metas:
        typer.echo("No un-judged candidates found.")
        return

    # Group candidates by domain so we can share a single base matrix load.
    by_domain: dict[str, list[FeatureMetadata]] = {}
    for m in metas:
        by_domain.setdefault(m.domain, []).append(m)

    all_results: list[ScoreResult] = []
    for dom, cands in by_domain.items():
        base = _load_base_matrix(dom)
        if base is None:
            typer.echo(f"[skip] no base matrix for domain {dom!r}")
            for m in cands:
                all_results.append(
                    ScoreResult(
                        name=m.name,
                        domain=m.domain,
                        version=m.version,
                        logloss_delta=float("nan"),
                        shap_abs_mean=float("nan"),
                        n_rows=0,
                        accepted=False,
                        error="no base matrix",
                    ),
                )
            continue
        x, y = base
        for m in cands:
            cand_series = _load_candidate_series(store, m)
            if cand_series is None:
                all_results.append(
                    ScoreResult(
                        name=m.name,
                        domain=m.domain,
                        version=m.version,
                        logloss_delta=float("nan"),
                        shap_abs_mean=float("nan"),
                        n_rows=0,
                        accepted=False,
                        error="could not load candidate series",
                    ),
                )
                continue
            try:
                result = _score_candidate(m, cand_series, x, y)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Scoring failed for %s: %s", m.name, exc)
                result = ScoreResult(
                    name=m.name,
                    domain=m.domain,
                    version=m.version,
                    logloss_delta=float("nan"),
                    shap_abs_mean=float("nan"),
                    n_rows=0,
                    accepted=False,
                    error=str(exc),
                )
            all_results.append(result)

    # Rank & promote.
    scored = [r for r in all_results if r.error is None and np.isfinite(r.logloss_delta)]
    scored.sort(key=lambda r: r.logloss_delta, reverse=True)
    for r in scored[:top_k]:
        r.accepted = True

    if not dry_run:
        name_to_meta = {(m.name, m.version): m for m in metas}
        for r in all_results:
            meta = name_to_meta.get((r.name, r.version))
            if meta is None:
                continue
            _retag(store, meta, "accepted" if r.accepted else "rejected")

    _append_leaderboard(Path(leaderboard_path), all_results)
    typer.echo(
        f"Scored {len(all_results)} candidates; promoted "
        f"{sum(1 for r in all_results if r.accepted)}.",
    )


def main() -> None:  # pragma: no cover — thin entrypoint.
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
