"""Refit a domain's Beta calibrator on the most recent N completed games,
gated by an out-of-sample (OOS) Brier check before any artifact is written.

Lessons from the NHL refit attempt earlier this session: in-sample Brier
improvement does NOT imply real generalization. A 200-game refit looked
better in-sample (0.2226 vs 0.2264) but worse on a held-out 50-game tail
(0.2745 vs 0.2591). The aggressive S-curve at extremes was small-sample
noise, not signal. This script bakes the OOS check into the workflow:
artifact is written only if the refit beats the current artifact on a
held-out tail with the latest games.

Usage::

    cd /home/sibyl/sibyl
    set -a && . .env && set +a

    # Dry run (default) — replays + reports OOS Brier, never writes
    uv run python scripts/refit_beta_cal.py --domain nhl --n-games 250

    # Apply (writes only if OOS gate passes)
    uv run python scripts/refit_beta_cal.py --domain nhl --apply

Domains supported:
    nhl  — uses nhl_games + nhl_goalie/skater/rosters/standings, models/nhl_v2
    mlb  — uses mlb_games + mlb supporting tables, models/mlb_v2

Adding a new domain: implement _DomainReplay subclass at the bottom of
this file and register it in _DOMAIN_REPLAYS.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Calibration metric helpers (domain-agnostic)
# ---------------------------------------------------------------------------


def brier_score(probs: np.ndarray, y: np.ndarray) -> float:
    return float(np.mean((probs - y) ** 2))


def fit_calibrator(probs: np.ndarray, outcomes: np.ndarray) -> Any:
    from sibyl.learning.beta_calibration import BetaCalibrator

    cal = BetaCalibrator()
    cal.fit(probs.tolist(), [int(v) for v in outcomes.tolist()])
    return cal


# ---------------------------------------------------------------------------
# Domain replay protocol
# ---------------------------------------------------------------------------


@dataclass
class ReplayResult:
    raw_probs: np.ndarray  # shape (n,) — XGBoost output BEFORE any calibration
    outcomes: np.ndarray  # shape (n,) — int 0/1
    sort_index: np.ndarray  # shape (n,) — chronological order (oldest -> newest)


class _DomainReplay(ABC):
    """Pulls recent completed games, runs them through the raw XGBoost
    win-probability model, and returns (probs, outcomes) sorted by date.

    Each domain implements its own replay because schemas differ — NHL/MLB
    share a similar pattern but use different table names / outcome columns.
    """

    default_model_dir: Path

    @abstractmethod
    def replay(
        self,
        *,
        model_dir: Path,
        n_games: int,
        seasons: list[int],
    ) -> ReplayResult: ...


class _NHLReplay(_DomainReplay):
    default_model_dir = Path("models/nhl_v2")

    def replay(
        self,
        *,
        model_dir: Path,
        n_games: int,
        seasons: list[int],
    ) -> ReplayResult:
        import xgboost as xgb

        from sibyl.domains.nhl.db import NHLDatabase
        from sibyl.domains.nhl.features.extractor import NHLFeatureExtractor

        db = NHLDatabase()

        win_model = xgb.XGBClassifier()
        win_model.load_model(str(model_dir / "win_prob_model.json"))
        feature_names: list[str] = json.loads((model_dir / "feature_names.json").read_text())

        games_sql = """
            SELECT game_id, season, game_date, home_team, away_team,
                   home_score, away_score, home_starter_id, away_starter_id,
                   game_type, game_state, venue
            FROM nhl_games
            WHERE season = ANY(%s)
              AND game_state IN ('FINAL', 'OFF')
              AND home_score IS NOT NULL AND away_score IS NOT NULL
            ORDER BY game_date DESC, game_id
            LIMIT %s
        """
        games_df = db.fetch_dataframe(games_sql, (seasons, n_games))
        if games_df is None or games_df.empty:
            raise RuntimeError(f"No NHL games found for seasons={seasons}")
        games_df = games_df.sort_values("game_date").reset_index(drop=True)
        games_df["game_date"] = pd.to_datetime(games_df["game_date"]).dt.date

        history_min = min(seasons) - 1
        history_df = db.fetch_dataframe(
            "SELECT * FROM nhl_games WHERE season >= %s AND game_state IN ('FINAL','OFF')",
            (history_min,),
        )
        if history_df is not None and not history_df.empty:
            history_df["game_date"] = pd.to_datetime(history_df["game_date"]).dt.date

        supporting = _load_supporting(
            db,
            seasons,
            (
                ("goalie_df", "nhl_goalie_stats"),
                ("skater_df", "nhl_skater_stats"),
                ("rosters_df", "nhl_rosters"),
                ("standings_df", "nhl_standings"),
            ),
        )

        thread_local = threading.local()

        def _extract(row: pd.Series) -> dict | None:
            if not hasattr(thread_local, "extractor"):
                thread_local.extractor = NHLFeatureExtractor()
            game = row.to_dict()
            game_date = game.get("game_date")
            if history_df is not None and game_date is not None:
                sliced = history_df[history_df["game_date"] < game_date]
            else:
                sliced = games_df[games_df["game_date"] < game_date]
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
                    "outcome": 1 if row["home_score"] > row["away_score"] else 0,
                    "features": f,
                }
            except Exception:  # noqa: BLE001
                logger.warning("extract failed for %s", row["game_id"], exc_info=True)
                return None

        rows = _parallel_extract(games_df, _extract)
        return _build_replay_result(rows, win_model, feature_names)


class _MLBReplay(_DomainReplay):
    default_model_dir = Path("models/mlb_v2")

    def replay(
        self,
        *,
        model_dir: Path,
        n_games: int,
        seasons: list[int],
    ) -> ReplayResult:
        import xgboost as xgb

        from sibyl.domains.mlb.db import MLBDatabase
        from sibyl.domains.mlb.features.extractor import MLBFeatureExtractor

        db = MLBDatabase()

        win_model = xgb.XGBClassifier()
        win_model.load_model(str(model_dir / "win_prob_model.json"))
        feature_names: list[str] = json.loads((model_dir / "feature_names.json").read_text())

        games_sql = """
            SELECT *
            FROM mlb_games
            WHERE season = ANY(%s)
              AND home_score IS NOT NULL AND away_score IS NOT NULL
            ORDER BY game_date DESC, game_id
            LIMIT %s
        """
        games_df = db.fetch_dataframe(games_sql, (seasons, n_games))
        if games_df is None or games_df.empty:
            raise RuntimeError(f"No MLB games found for seasons={seasons}")
        games_df = games_df.sort_values("game_date").reset_index(drop=True)
        games_df["game_date"] = pd.to_datetime(games_df["game_date"]).dt.date

        history_min = min(seasons) - 1
        history_df = db.fetch_dataframe(
            "SELECT * FROM mlb_games WHERE season >= %s",
            (history_min,),
        )
        if history_df is not None and not history_df.empty:
            history_df["game_date"] = pd.to_datetime(history_df["game_date"]).dt.date

        supporting = _load_supporting(
            db,
            seasons,
            (
                ("pitching_df", "mlb_pitching_stats"),
                ("batting_df", "mlb_batting_stats"),
                ("standings_df", "mlb_standings"),
            ),
        )

        thread_local = threading.local()

        def _extract(row: pd.Series) -> dict | None:
            if not hasattr(thread_local, "extractor"):
                thread_local.extractor = MLBFeatureExtractor()
            game = row.to_dict()
            game_date = game.get("game_date")
            sliced = (
                history_df[history_df["game_date"] < game_date]
                if history_df is not None and game_date is not None
                else games_df[games_df["game_date"] < game_date]
            )
            try:
                f = thread_local.extractor.extract(
                    game,
                    games_df=sliced,
                    pitching_df=supporting.get("pitching_df"),
                    batting_df=supporting.get("batting_df"),
                    standings_df=supporting.get("standings_df"),
                )
                return {
                    "outcome": 1 if row["home_score"] > row["away_score"] else 0,
                    "features": f,
                }
            except Exception:  # noqa: BLE001
                logger.warning("extract failed for %s", row.get("game_id"), exc_info=True)
                return None

        rows = _parallel_extract(games_df, _extract)
        return _build_replay_result(rows, win_model, feature_names)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _load_supporting(
    db: Any,
    seasons: list[int],
    queries: tuple[tuple[str, str], ...],
) -> dict[str, pd.DataFrame]:
    """Pull supporting season-level tables; missing tables come back empty."""
    out: dict[str, pd.DataFrame] = {}
    for key, table in queries:
        try:
            df = db.fetch_dataframe(f"SELECT * FROM {table} WHERE season = ANY(%s)", (seasons,))
            out[key] = df if df is not None else pd.DataFrame()
        except Exception:  # noqa: BLE001 — script tolerates table absences
            logger.warning("supporting query %s failed; using empty frame", table)
            out[key] = pd.DataFrame()
    return out


def _parallel_extract(games_df: pd.DataFrame, fn: Any) -> list[dict]:
    """Run feature extraction in parallel, drop failures."""
    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {ex.submit(fn, r): i for i, (_, r) in enumerate(games_df.iterrows())}
        for fut in as_completed(futures):
            rec = fut.result()
            if rec is not None:
                rec["_input_idx"] = futures[fut]
                rows.append(rec)
    if not rows:
        raise RuntimeError("Feature extraction yielded zero rows")
    rows.sort(key=lambda r: r["_input_idx"])
    return rows


def _build_replay_result(
    rows: list[dict],
    win_model: Any,
    feature_names: list[str],
) -> ReplayResult:
    X = np.array(
        [[r["features"].get(n, np.nan) for n in feature_names] for r in rows],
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
    return ReplayResult(
        raw_probs=raw_probs,
        outcomes=y,
        sort_index=np.array([r["_input_idx"] for r in rows], dtype=np.int32),
    )


class _NFLReplay(_DomainReplay):
    """NFL-specific replay.

    NFL's extractor is self-contained: NFLFeatureExtractor takes a DB
    handle and queries supporting tables internally — unlike NHL/MLB
    which take supporting DataFrames as kwargs. The extract() signature
    is also positional: (home_team, away_team, season, week) rather than
    a game-row dict. The replay just iterates recent games and calls it.

    NFL games table is named ``games`` (not ``nfl_games``) and uses
    ``game_date`` + ``week`` instead of NHL's ``game_state``.
    """

    default_model_dir = Path("models/nfl_v4")

    def replay(
        self,
        *,
        model_dir: Path,
        n_games: int,
        seasons: list[int],
    ) -> ReplayResult:
        import xgboost as xgb

        from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
        from sibyl.domains.nfl.features.extractor import NFLFeatureExtractor

        # NFLDatabase defaults to port 5432; Sibyl PG runs on the env-configured
        # port (5433 in this deploy). from_env() picks up DB_HOST/DB_PORT/etc.
        db = NFLDatabase(config=NFLDatabaseConfig.from_env())

        win_model = xgb.XGBClassifier()
        win_model.load_model(str(model_dir / "win_prob_model.json"))
        feature_names: list[str] = json.loads((model_dir / "feature_names.json").read_text())

        # NFL `games` table uses kickoff (timestamptz) — not game_date — for
        # the date column.
        games_sql = """
            SELECT game_id, season, week, kickoff, home_team, away_team,
                   home_score, away_score
            FROM games
            WHERE season = ANY(%s)
              AND home_score IS NOT NULL AND away_score IS NOT NULL
            ORDER BY season DESC, week DESC, game_id
            LIMIT %s
        """
        games_df = db.fetch_dataframe(games_sql, (seasons, n_games))
        if games_df is None or games_df.empty:
            raise RuntimeError(f"No NFL games found for seasons={seasons}")
        # Replay chronologically (oldest -> newest)
        games_df = games_df.sort_values(["season", "week", "game_id"]).reset_index(drop=True)

        thread_local = threading.local()

        def _extract(row: pd.Series) -> dict | None:
            if not hasattr(thread_local, "extractor"):
                # Each thread needs its own extractor (caches feature lookups)
                thread_local.extractor = NFLFeatureExtractor(db)
            try:
                f = thread_local.extractor.extract(
                    home_team=row["home_team"],
                    away_team=row["away_team"],
                    season=int(row["season"]),
                    week=int(row["week"]),
                )
                return {
                    "outcome": 1 if row["home_score"] > row["away_score"] else 0,
                    "features": f,
                }
            except Exception:  # noqa: BLE001
                logger.warning(
                    "extract failed for %s",
                    row.get("game_id"),
                    exc_info=True,
                )
                return None

        rows = _parallel_extract(games_df, _extract)
        return _build_replay_result(rows, win_model, feature_names)


_DOMAIN_REPLAYS: dict[str, type[_DomainReplay]] = {
    "nhl": _NHLReplay,
    "mlb": _MLBReplay,
    "nfl": _NFLReplay,
}


# Domains intentionally NOT supported here:
#   equities — uses LightGBM LambdaRank for cross-sectional ranking, not a
#              binary win-prob classifier. There's no analogous outcome to
#              calibrate. Equities calibration goes through a different
#              path (rank-IC walk-forward) — see scripts/equities_*.py.
#   weather  — multi-class temperature/precip + per-city bias correction.
#              Beta calibration on a binary outcome doesn't apply; the
#              weather model uses GFS bias correction instead. Different
#              calibration regime entirely.
#   crypto   — already has its own training pipeline; the existing crypto
#              trainer fits Beta + Venn-Abers in-loop. Refit-from-script
#              would duplicate work. If needed: re-run trainer.


# ---------------------------------------------------------------------------
# Main: refit + OOS gate
# ---------------------------------------------------------------------------


def _evaluate(
    raw_probs: np.ndarray,
    outcomes: np.ndarray,
    n_holdout: int,
    *,
    current_artifact: Path | None,
) -> dict[str, float]:
    """Fit refit on training tail, evaluate refit + current cal on held-out tail."""
    from sibyl.learning.beta_calibration import BetaCalibrator

    n_train = len(raw_probs) - n_holdout
    train_raw = raw_probs[:n_train]
    train_y = outcomes[:n_train]
    test_raw = raw_probs[n_train:]
    test_y = outcomes[n_train:]

    refit = fit_calibrator(train_raw, train_y)
    refit_test = np.array([refit.transform(p) for p in test_raw])

    out = {
        "n_train": float(n_train),
        "n_test": float(n_holdout),
        "test_base_rate": float(np.mean(test_y)),
        "test_mean_raw_prob": float(np.mean(test_raw)),
        "raw_test_brier": brier_score(test_raw, test_y),
        "refit_test_brier": brier_score(refit_test, test_y),
    }

    if current_artifact is not None and current_artifact.exists():
        old = BetaCalibrator.load(current_artifact)
        old_test = np.array([old.transform(p) for p in test_raw])
        out["current_test_brier"] = brier_score(old_test, test_y)

    out["_refit_calibrator_full_fit"] = fit_calibrator(raw_probs, outcomes)  # for save
    return out


def _verdict(metrics: dict[str, float]) -> tuple[str, bool]:
    """Return (human_message, passes_gate)."""
    refit = metrics["refit_test_brier"]
    current = metrics.get("current_test_brier")
    if current is None:
        # No current artifact — accept refit unconditionally if it beats raw.
        if refit < metrics["raw_test_brier"]:
            return ("No current artifact. Refit beats raw.", True)
        return ("No current artifact. Refit does NOT beat raw — rejecting.", False)
    delta = refit - current
    if delta < -0.001:
        return (f"Refit beats current OOS by {-delta:.4f} Brier — apply.", True)
    if delta > 0.001:
        return (f"Refit WORSE than current OOS by {delta:.4f} Brier — reject.", False)
    return ("Refit ties current OOS — neutral, no apply.", False)


def main() -> int:
    p = argparse.ArgumentParser(
        description="Refit a domain's Beta calibrator with built-in OOS gate."
    )
    p.add_argument("--domain", required=True, choices=sorted(_DOMAIN_REPLAYS))
    p.add_argument("--model-dir", type=Path, default=None)
    p.add_argument("--n-games", type=int, default=250)
    p.add_argument("--seasons", type=int, nargs="+", default=[2026])
    p.add_argument(
        "--n-holdout",
        type=int,
        default=50,
        help="Most-recent N games held out for OOS evaluation.",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="Write artifact if OOS gate passes. Default is dry-run.",
    )
    p.add_argument("--output", type=Path, default=None)
    args = p.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    replay_cls = _DOMAIN_REPLAYS[args.domain]
    replay = replay_cls()
    model_dir = args.model_dir or replay.default_model_dir
    if not model_dir.exists():
        logger.error("model_dir %s does not exist", model_dir)
        return 2

    result = replay.replay(model_dir=model_dir, n_games=args.n_games, seasons=args.seasons)
    if len(result.raw_probs) <= args.n_holdout:
        logger.error(
            "Need >n_holdout (=%d) games to validate; replay only produced %d",
            args.n_holdout,
            len(result.raw_probs),
        )
        return 2

    current_path = model_dir / "beta_cal.json"
    metrics = _evaluate(
        result.raw_probs,
        result.outcomes,
        n_holdout=args.n_holdout,
        current_artifact=current_path,
    )

    verdict_msg, passes = _verdict(metrics)

    print()
    print("=" * 64)
    print(f"BETA CAL REFIT — domain={args.domain}, model_dir={model_dir}")
    print("=" * 64)
    print(f"  Train games:           {int(metrics['n_train'])}")
    print(f"  Held-out test games:   {int(metrics['n_test'])}")
    print(f"  Test base rate:        {metrics['test_base_rate']:.3f}")
    print(f"  Test mean raw prob:    {metrics['test_mean_raw_prob']:.3f}")
    print()
    print("  OOS Brier (lower = better):")
    print(f"    Raw (no calibration):  {metrics['raw_test_brier']:.4f}")
    if "current_test_brier" in metrics:
        print(f"    Current artifact:      {metrics['current_test_brier']:.4f}")
    print(f"    Refit (held-out OOS):  {metrics['refit_test_brier']:.4f}")
    print()
    print(f"  Verdict: {verdict_msg}")
    print(f"  Mode:    {'APPLY' if args.apply else 'DRY-RUN'}")

    if not passes:
        print()
        print("  OOS gate failed — artifact NOT written.")
        return 0

    if not args.apply:
        print()
        print("  Gate passed but --apply was not set; artifact NOT written.")
        return 0

    target = args.output or current_path
    cal = metrics["_refit_calibrator_full_fit"]
    cal.save(target)
    print()
    print(f"  Wrote refit calibrator to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
