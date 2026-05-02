"""Refit NHL Beta calibrator on the most recent N games.

Walk-forward replay:
    1. Pull last N completed NHL games with outcomes from nhl_games.
    2. Pull supporting tables (goalies, skaters, rosters, standings).
    3. For each target game:
         a. Slice games_df to games strictly before its date (point-in-time).
         b. Run NHLFeatureExtractor.
         c. Build X matching the loaded model's feature_names.
         d. Call XGBoost predict_proba — raw (pre-calibration) probability.
    4. Fit BetaCalibrator on (raw_probs, outcomes).
    5. Print Brier-score before/after and save new artifact.

Why refit:
    The shipped beta_cal.json was fit on the v2 training validation split.
    Distribution drift (esp. into the playoffs) erodes calibration. A
    fresh fit on recent games keeps probabilities tight where Kelly
    sizing is most sensitive.

Usage (on NucBox where PG lives):
    cd /home/sibyl/sibyl
    set -a && . .env && set +a
    uv run python scripts/refit_nhl_beta_cal.py \\
        --model-dir models/nhl_v2 \\
        --n-games 200 \\
        --output models/nhl_v2/beta_cal.json
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


def brier_score(probs: np.ndarray, y: np.ndarray) -> float:
    return float(np.mean((probs - y) ** 2))


def fit_calibrator(probs: np.ndarray, outcomes: np.ndarray) -> object:
    from sibyl.learning.beta_calibration import BetaCalibrator

    cal = BetaCalibrator()
    cal.fit(probs.tolist(), [int(v) for v in outcomes.tolist()])
    return cal


def replay_games(
    *,
    model_dir: Path,
    n_games: int,
    seasons: list[int],
) -> tuple[np.ndarray, np.ndarray]:
    """Walk-forward replay; return (raw_probs, outcomes)."""
    import xgboost as xgb

    from sibyl.domains.nhl.db import NHLDatabase
    from sibyl.domains.nhl.features.extractor import NHLFeatureExtractor

    db = NHLDatabase()

    # Load model and feature names
    win_model = xgb.XGBClassifier()
    win_model.load_model(str(model_dir / "win_prob_model.json"))
    feature_names: list[str] = json.loads((model_dir / "feature_names.json").read_text())

    # Pull last N completed games (most recent first), then sort asc for replay.
    games_sql = """
        SELECT game_id, season, game_date, home_team, away_team,
               home_score, away_score, home_starter_id, away_starter_id,
               game_type, game_state, venue
        FROM nhl_games
        WHERE season = ANY(%s)
          AND game_state IN ('FINAL', 'OFF')
          AND home_score IS NOT NULL
          AND away_score IS NOT NULL
        ORDER BY game_date DESC, game_id
        LIMIT %s
    """
    games_df = db.fetch_dataframe(games_sql, (seasons, n_games))
    if games_df is None or games_df.empty:
        logger.error("No games found for seasons=%s", seasons)
        sys.exit(1)
    games_df = games_df.sort_values("game_date").reset_index(drop=True)
    games_df["game_date"] = pd.to_datetime(games_df["game_date"]).dt.date

    # Also pull a wider history (3 seasons back from min target season) so
    # point-in-time slicing has enough prior games to compute features.
    full_sql = """
        SELECT game_id, season, game_date, home_team, away_team,
               home_score, away_score, home_starter_id, away_starter_id,
               game_type, game_state, venue
        FROM nhl_games
        WHERE season >= %s
          AND game_state IN ('FINAL', 'OFF')
    """
    history_seasons_min = min(seasons) - 1
    history_df = db.fetch_dataframe(full_sql, (history_seasons_min,))
    if history_df is not None and not history_df.empty:
        history_df["game_date"] = pd.to_datetime(history_df["game_date"]).dt.date

    # Supporting tables
    supporting: dict[str, pd.DataFrame] = {}
    for key, sql in (
        ("goalie_df", "SELECT * FROM nhl_goalie_stats WHERE season = ANY(%s)"),
        ("skater_df", "SELECT * FROM nhl_skater_stats WHERE season = ANY(%s)"),
        ("rosters_df", "SELECT * FROM nhl_rosters WHERE season = ANY(%s)"),
        ("standings_df", "SELECT * FROM nhl_standings WHERE season = ANY(%s)"),
    ):
        try:
            df = db.fetch_dataframe(sql, (seasons,))
            supporting[key] = df if df is not None else pd.DataFrame()
        except Exception:  # noqa: BLE001 — script needs to survive any DB error
            logger.warning("Failed to query %s; using empty frame", key)
            supporting[key] = pd.DataFrame()

    # Threaded feature extraction
    import threading

    thread_local = threading.local()

    def _extract_one(row: pd.Series) -> dict | None:
        if not hasattr(thread_local, "extractor"):
            thread_local.extractor = NHLFeatureExtractor()
        game = row.to_dict()
        game_date = game.get("game_date")
        if history_df is not None and game_date is not None:
            sliced = history_df[history_df["game_date"] < game_date]
        else:
            sliced = games_df[games_df["game_date"] < game_date]  # fallback
        try:
            f = thread_local.extractor.extract(
                game,
                games_df=sliced,
                goalie_df=supporting.get("goalie_df"),
                skater_df=supporting.get("skater_df"),
                rosters_df=supporting.get("rosters_df"),
                standings_df=supporting.get("standings_df"),
            )
            return {
                "game_id": row["game_id"],
                "outcome": 1 if row["home_score"] > row["away_score"] else 0,
                "features": f,
            }
        except Exception:  # noqa: BLE001 — single-game failure must not abort the replay
            logger.warning("extract failed for %s", row["game_id"], exc_info=True)
            return None

    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {ex.submit(_extract_one, r): r["game_id"] for _, r in games_df.iterrows()}
        for fut in as_completed(futures):
            rec = fut.result()
            if rec is not None:
                rows.append(rec)
    if not rows:
        logger.error("Feature extraction yielded zero rows")
        sys.exit(1)

    # Build X aligned with model feature_names; predict raw probs
    X = np.array(
        [[r["features"].get(name, np.nan) for name in feature_names] for r in rows],
        dtype=np.float32,
    )
    y = np.array([r["outcome"] for r in rows], dtype=np.int32)
    raw_probs = win_model.predict_proba(X)[:, 1]
    logger.info(
        "Replayed %d games. Mean raw_prob=%.3f, base_rate=%.3f",
        len(rows),
        float(np.mean(raw_probs)),
        float(np.mean(y)),
    )
    return raw_probs, y


def main() -> int:
    p = argparse.ArgumentParser(description="Refit NHL Beta calibrator on recent games.")
    p.add_argument("--model-dir", type=Path, default=Path("models/nhl_v2"))
    p.add_argument("--n-games", type=int, default=200)
    p.add_argument("--seasons", type=int, nargs="+", default=[2026])
    p.add_argument("--output", type=Path, default=None)
    p.add_argument("--dry-run", action="store_true", help="Compute & report; don't write artifact.")
    args = p.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    if not args.model_dir.exists():
        logger.error("Model dir %s does not exist", args.model_dir)
        return 2

    raw_probs, y = replay_games(
        model_dir=args.model_dir,
        n_games=args.n_games,
        seasons=args.seasons,
    )

    # Brier score with current calibrator (if any)
    current_path = args.model_dir / "beta_cal.json"
    brier_raw = brier_score(raw_probs, y)
    brier_old = None
    if current_path.exists():
        from sibyl.learning.beta_calibration import BetaCalibrator

        old = BetaCalibrator.load(current_path)
        old_probs = np.array([old.transform(p) for p in raw_probs])
        brier_old = brier_score(old_probs, y)

    # Fit fresh
    new_cal = fit_calibrator(raw_probs, y)
    new_probs = np.array([new_cal.transform(p) for p in raw_probs])
    brier_new = brier_score(new_probs, y)

    print()
    print("=" * 60)
    print("BRIER SCORE COMPARISON (lower = better)")
    print("=" * 60)
    print(f"  Raw (no calibration):   {brier_raw:.4f}")
    if brier_old is not None:
        print(f"  Current beta_cal.json:  {brier_old:.4f}")
    print(f"  Refit beta_cal:         {brier_new:.4f}")
    print()
    print(f"Calibration set: n={len(y)}, base_rate={float(np.mean(y)):.3f}")
    print()

    out_path = args.output or current_path
    if args.dry_run:
        print(f"DRY RUN — would have written to {out_path}")
        return 0

    new_cal.save(out_path)
    print(f"Saved refit calibrator to {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
