"""NHL prediction model — XGBoost inference with context-driven features.

Loads 3 XGBoost model artifacts (win probability, puck line, total goals)
and dispatches predictions by contract type.  When the caller provides
seasonal DataFrames (games_df, goalie_df, skater_df, etc.) via the
``**context`` dict, the model extracts ~80+ features via
``NHLFeatureExtractor`` and runs full XGBoost inference.  Without
DataFrames it falls back to 0.5 / 0.0 (no-edge) — this is backward-
compatible with paper trading where no DB is configured.

Uses math.erfc for normal CDF (no scipy dependency).

Futures contracts (stanley_cup, conference, division) return 0.5 / 0.0
until a dedicated futures model is trained.

Usage:
    from sibyl.domains.nhl.model import NHLPredictionModel

    model = NHLPredictionModel(model_dir="path/to/nhl_v1")
    model.load()
    prob = model.predict("KXNHLGAME-26JAN15BOSTOR-BOS", metadata,
                         games_df=games_df, goalie_df=goalie_df)
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.domains.nhl.features.extractor import NHLFeatureExtractor

import numpy as np

from sibyl.domains.base import ContractMetadata, PredictionModel, _validate_feature_schema
from sibyl.domains.shared.starvation_guard import STARVED_NAN_RATIO as _STARVED_NAN_RATIO
from sibyl.domains.shared.starvation_guard import is_starved as _feat_is_starved
from sibyl.learning.calibration import BayesianCalibrationTracker

logger = logging.getLogger(__name__)

# Contract types that are long-horizon futures with no trained model yet.
_FUTURES_CONTRACT_TYPES = frozenset({"stanley_cup", "conference", "division"})

# Default standard deviations for puck line and total models.
# NHL puck lines are tighter than MLB (~1.5 is standard, margin is low-scoring).
_DEFAULT_PUCK_STD = 2.1
_DEFAULT_TOTAL_STD = 1.4


def _normal_cdf(x: float, loc: float = 0.0, scale: float = 1.0) -> float:
    """Standard normal CDF without scipy.

    Uses math.erfc: Phi(z) = 0.5 * erfc(-z / sqrt(2))
    """
    z = (x - loc) / scale
    return 0.5 * math.erfc(-z / math.sqrt(2))


class NHLPredictionModel(PredictionModel):
    """Self-contained XGBoost model skeleton for NHL game outcome predictions.

    Loads model artifacts from JSON files (no pickle) when model_dir is
    provided and the directory exists. Falls back to 0.5 / 0.0 (no-edge)
    when not loaded.

    Probability conversion:
        moneyline — directly from XGBClassifier output (flip for away)
        puck_line — normal CDF: P(team covers line)
        total     — normal CDF: P(total goals > line) or < line for under
        futures   — 0.5 (uniform prior, no trained model)
    """

    # ADR-025: blend default 0.4 → 0.0 — the NHL Bayesian posterior was
    # trained in the leaky-feature era (season-cumulative skater/goalie
    # families, now removed) and its goalie random intercepts are starter-id
    # starved at serve anyway. 0.0 also makes the #1049 gate's evaluated
    # object (XGB+beta-cal) exactly the deployed object. Re-enable only via
    # an honest posterior re-fit as a gated iteration candidate.
    def __init__(self, model_dir: str = "", db: Any = None, bayesian_blend: float = 0.0) -> None:
        self._model_dir = model_dir
        self._db = db
        # 0.0 = XGBoost only, 1.0 = Bayes only. Default 0.4 preserves the
        # historical hardcoded blend; now configurable for parity with MLB so
        # the blend can be dialed down without a code change. NHL goalie ids
        # appear to be real player ids (unlike MLB's synthetic pitcher ids), so
        # 0.4 is kept as the default.
        self._bayesian_blend = bayesian_blend
        self._win_prob_model: Any = None
        self._spread_model: Any = None
        self._total_model: Any = None
        self._feature_names: list[str] | None = None
        self._sports_artifact: dict[str, Any] | None = None
        self._puck_std: float = _DEFAULT_PUCK_STD
        self._total_std: float = _DEFAULT_TOTAL_STD
        self._loaded: bool = False
        self._beta_cal: Any = None
        self._venn_abers: Any = None
        # Conformal prediction interval (May 2 audit P2F): activates when
        # models/<dir>/{regime_,adaptive_,}conformal.json appears.
        # Provides probability lower/upper bound feeding CVaRGate's
        # uncertainty-aware Kelly sizing.
        self._conformal: Any = None
        # roadmap B2: feature-drift monitor (PSI). None until load() finds a
        # psi_reference.npz from the trainer; fail-soft (drift_scale → 1.0).
        self._psi_monitor: Any = None
        self._feature_extractor: NHLFeatureExtractor | None = None
        self._bayesian_expert: Any = None
        self.calibration_tracker: BayesianCalibrationTracker | None = None
        # Futures model — lazy-loaded on first KXNHL-* contract. Built from
        # Elo ratings sourced from the nhl_games table + 2026 playoff bracket.
        # Pre-2026-04-19 futures returned a 0.5 uniform fallback.
        self._futures_model: Any = None
        self._futures_load_failed: bool = False
        # Season that the futures bracket was actually seeded from (MAX(season)
        # in nhl_standings at build time).  None until _build_2026_playoff_bracket
        # has run successfully.  Exposed so the scanner can detect contracts
        # for a season ahead of the available standings and suppress them.
        self._futures_standings_season: int | None = None
        # Age of the standings snapshot used to seed the bracket (days from
        # as_of_date to today).  -1 = unknown.  Exposed for the dashboard.
        self._futures_standings_age_days: int = -1
        # Phase B #22 / audit F3: predict-time drift guard.
        self._feature_schema: Any | None = None
        self._schema_warn_seen: set[str] = set()
        self._starvation_warned_count: int = 0

    def load(self) -> None:
        """Load XGBoost model artifacts from model_dir.

        Loads 3 JSON models (win_prob, spread, total), feature names,
        and optional metadata with uncertainty estimates.

        No-op if model_dir is missing or does not exist.
        """
        if self._loaded:
            return

        if not self._model_dir:
            logger.debug("No model_dir configured for NHL model — not loaded")
            return

        model_path = Path(self._model_dir)
        if not model_path.exists():
            logger.info("NHL model directory %s not found, model not loaded", model_path)
            return

        try:
            import xgboost as xgb
        except ImportError:
            logger.warning("xgboost not installed. Install with: pip install xgboost")
            return

        try:
            self._win_prob_model = xgb.XGBClassifier()
            self._win_prob_model.load_model(str(model_path / "win_prob_model.json"))

            self._spread_model = xgb.XGBRegressor()
            self._spread_model.load_model(str(model_path / "spread_model.json"))

            self._total_model = xgb.XGBRegressor()
            self._total_model.load_model(str(model_path / "total_model.json"))

            with open(model_path / "feature_names.json") as f:
                self._feature_names = json.load(f)

            from sibyl.domains.shared.sports_artifacts import load_sports_artifact

            self._sports_artifact = load_sports_artifact(
                model_path, domain="nhl", feature_names=self._feature_names
            )

            meta_path = model_path / "metadata.json"
            if meta_path.exists():
                with open(meta_path) as f:
                    metadata = json.load(f)
                self._puck_std = float(metadata.get("puck_uncertainty", _DEFAULT_PUCK_STD))
                self._total_std = float(metadata.get("total_uncertainty", _DEFAULT_TOTAL_STD))

            # Load Venn-ABERS calibrator if available
            venn_path = model_path / "venn_abers.json"
            if venn_path.exists():
                from sibyl.learning.venn_abers import VennAbersCalibrator

                self._venn_abers = VennAbersCalibrator.load(venn_path)
                logger.info("Venn-ABERS calibrator loaded from %s", venn_path)
            else:
                self._venn_abers = None

            # Load beta calibrator if available
            beta_path = model_path / "beta_cal.json"
            if beta_path.exists():
                from sibyl.learning.beta_calibration import BetaCalibrator

                self._beta_cal = BetaCalibrator.load(beta_path)
                logger.info("Beta calibrator loaded from %s", beta_path)

            # Load conformal predictor if available (any of regime/adaptive/
            # split — picks the most-specific present). Activates when the
            # next NHL retrain emits one of those artifacts.
            from sibyl.learning.conformal_prediction import (
                load_conformal_for_model_dir,
            )

            self._conformal = load_conformal_for_model_dir(model_path)
            if self._conformal is not None:
                logger.info(
                    "Conformal predictor loaded for NHL: %s",
                    type(self._conformal).__name__,
                )

            # Load Bayesian expert if available. The artifact may live
            # alongside the XGBoost model (<model_dir>/bayesian/) or in a
            # sibling models/nhl_bayesian_v* directory — find_bayesian_artifact
            # checks both. Names exposed by the Bayesian artifact use a
            # different convention than the current extractor; the
            # adapt_extractor_features helper bridges the two at predict time.
            from sibyl.learning.bayesian_expert import find_bayesian_artifact

            bayesian_dir = find_bayesian_artifact(model_path, sibling_dirs=("nhl_bayesian_v1",))
            if bayesian_dir is not None:
                try:
                    from sibyl.domains.nhl.bayesian_expert import NHLBayesianExpert

                    self._bayesian_expert = NHLBayesianExpert.load(bayesian_dir)
                    logger.info("NHL Bayesian expert loaded from %s", bayesian_dir)
                except Exception:
                    logger.warning(
                        "Failed to load NHL Bayesian expert from %s",
                        bayesian_dir,
                        exc_info=True,
                    )

            # Validate feature schema against loaded model
            if self._feature_names:
                _validate_feature_schema(self._win_prob_model, self._feature_names, "NHL win_prob")

            # Load per-model feature_schema.json (predict-time drift guard).
            try:
                from sibyl.models.feature_schema import read_feature_schema

                self._feature_schema = read_feature_schema(model_path)
            except Exception:  # noqa: BLE001
                logger.debug("read_feature_schema failed for %s", model_path, exc_info=True)
                self._feature_schema = None

            # roadmap B2: load the drift reference if the trainer wrote one.
            from sibyl.monitoring.psi_monitor import load_psi_monitor

            self._psi_monitor = load_psi_monitor(model_path)

            self._loaded = True
            logger.info(
                "Loaded NHL models from %s (%d features, puck_std=%.1f, total_std=%.1f)",
                model_path,
                len(self._feature_names or []),
                self._puck_std,
                self._total_std,
            )

        except Exception:
            logger.exception("Failed to load NHL models from %s", model_path)

    def unload(self) -> None:
        """Release model resources."""
        self._win_prob_model = None
        self._spread_model = None
        self._total_model = None
        self._feature_names = None
        self._beta_cal = None
        self._venn_abers = None
        self._feature_extractor = None
        self._bayesian_expert = None
        self._loaded = False

    def predict_full(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> dict[str, Any]:
        """Produce full prediction including probability and confidence."""
        # Futures — Elo + bracket Monte Carlo via NHLFuturesModel.
        # Pre-2026-04-19 returned uniform 0.5 fallback.
        if metadata.contract_type in _FUTURES_CONTRACT_TYPES:
            futures = self._get_futures_model()
            if futures is None:
                return {"probability": 0.5, "confidence": 0.0}
            # The factory's trading universe includes futures directly; the
            # opportunity dashboard's season guard is not on this path. Check
            # after lazy initialization, which records the bracket's season.
            if (
                self._futures_standings_season is not None
                and metadata.extra.get("season") != self._futures_standings_season
            ):
                return {
                    "probability": 0.5,
                    "confidence": 0.0,
                    "refusal_reason": "futures_season_mismatch",
                }
            try:
                pred: dict[str, Any] = futures.predict_full(contract_id, metadata, **context)
                return pred
            except Exception as exc:
                logger.warning("NHL futures prediction failed: %s", exc)
                return {"probability": 0.5, "confidence": 0.0}

        if not self._loaded:
            return {"probability": 0.5, "confidence": 0.0}

        # Build game dict from contract metadata + caller context.
        game = {
            "home_team": context.get("home_team", metadata.extra.get("home_team", "")),
            "away_team": context.get("away_team", metadata.extra.get("away_team", "")),
            "season": metadata.extra.get("season", 2026),
            "game_date": context.get("game_date", metadata.extra.get("game_date")),
            "home_starter_id": context.get("home_starter_id"),
            "away_starter_id": context.get("away_starter_id"),
            "game_type": context.get("game_type", "R"),
            "venue": context.get("venue"),
        }

        # Feature extraction: requires a NON-EMPTY games_df + team identifiers.
        # An empty DataFrame is not None, so guarding only on `is not None` ran
        # the models on an all-NaN row and emitted a fake-confident neutral
        # instead of the honest no-edge stub below. Mirror of the MLB fix (#1095).
        games_df = context.get("games_df")
        extracted = bool(
            games_df is not None and len(games_df) > 0 and game["home_team"] and game["away_team"]
        )

        features: dict[str, Any] = {}  # always bound (drift_scale_for reads it below)
        if extracted:
            try:
                features = self._extract_features(game, context)

                # Phase B #22 / audit F3: predict-time feature_schema drift guard.
                if self._feature_schema is not None and features:
                    from sibyl.models.feature_schema import FeatureSchemaError

                    try:
                        self._feature_schema.validate(features, allow_unknown=True)
                    except FeatureSchemaError as exc:
                        fingerprint = str(exc)
                        if fingerprint not in self._schema_warn_seen:
                            self._schema_warn_seen.add(fingerprint)
                            logger.warning(
                                "feature_schema drift in NHL model %s: %s",
                                self._model_dir,
                                exc,
                            )

                feature_cols = self._feature_names or []
                X = np.array(
                    [[features.get(col, float("nan")) for col in feature_cols]],
                    dtype=np.float32,
                )
                # Starvation guard (2026-07-13): honest conf=0 on a mostly-NaN
                # vector so the fake-confident-neutral bleed can't recur (same
                # class as the MLB $75 loss). See starvation_guard.py.
                _starved, _nan_ratio = _feat_is_starved(X)
                if _starved:
                    if self._starvation_warned_count == 0:
                        logger.warning(
                            "NHL model %s: feature vector %.0f%% NaN (> %.0f%% "
                            "starvation floor) — honest conf=0 stub, no trade.",
                            self._model_dir,
                            _nan_ratio * 100,
                            _STARVED_NAN_RATIO * 100,
                        )
                    else:
                        logger.debug(
                            "NHL model starved: %.0f%% NaN (>%.0f%%)",
                            _nan_ratio * 100,
                            _STARVED_NAN_RATIO * 100,
                        )
                    self._starvation_warned_count += 1
                    extracted = False
                else:
                    raw_home_win_prob = float(self._win_prob_model.predict_proba(X)[0, 1])
                    home_win_prob = raw_home_win_prob
                    home_spread = float(self._spread_model.predict(X)[0])
                    total_goals = float(self._total_model.predict(X)[0])
            except Exception:
                logger.warning(
                    "NHL feature extraction failed, falling back to stub",
                    exc_info=True,
                )
                extracted = False

        if not extracted:
            home_win_prob = 0.5
            home_spread = 0.0
            total_goals = 6.0

        # Apply beta calibration if available
        if self._beta_cal is not None:
            home_win_prob = self._beta_cal.transform(home_win_prob)

        # Blend with Bayesian expert if available (60/40 XGBoost/Bayesian).
        # The artifact's feature schema differs from the current extractor —
        # adapt_extractor_features handles renames and derived features so
        # the linear combination sees real values instead of zeros.
        bayesian_prob = None
        if self._bayesian_expert is not None and self._bayesian_expert.is_fitted:
            try:
                from sibyl.domains.nhl.bayesian_expert import adapt_extractor_features

                base_features = dict(features) if extracted else {}
                base_features["_home_team"] = game["home_team"]
                base_features["_away_team"] = game["away_team"]
                base_features["_goalie_home"] = game.get("home_starter_id", "")
                base_features["_goalie_away"] = game.get("away_starter_id", "")
                bay_features = adapt_extractor_features(base_features)
                bayesian_prob = self._bayesian_expert.predict_single(
                    bay_features,
                    self._bayesian_expert.feature_names,
                )
                # Skip the blend if the Bayesian expert returned NaN (e.g.
                # adapter couldn't supply a needed feature for this game).
                # Without this guard, NaN propagated through the 60/40
                # combination and the downstream clamp at line 616 silently
                # pinned the result to 0.99 — a "looks like a confident
                # prediction" failure mode that's worse than no signal.
                if bayesian_prob is None or math.isnan(bayesian_prob):
                    bayesian_prob = None
                else:
                    w = self._bayesian_blend
                    home_win_prob = (1.0 - w) * home_win_prob + w * bayesian_prob
            except Exception:
                logger.warning("NHL Bayesian prediction failed", exc_info=True)

        prob = self._contract_probability(
            metadata.contract_type,
            home_win_prob,
            home_spread,
            total_goals,
            metadata.extra,
        )

        if self.calibration_tracker is not None:
            prob = self.calibration_tracker.adjusted_prob(prob)

        # VA was fitted on raw home-win classifier scores, independently of
        # beta calibration. Only moneylines share that target; an away
        # contract needs the complemented interval with swapped endpoints.
        prob_lower = None
        prob_upper = None
        if extracted and self._venn_abers is not None and metadata.contract_type == "moneyline":
            try:
                prob_lower, prob_upper = self._venn_abers.predict_interval(raw_home_win_prob)
                if metadata.extra.get("is_home") is False:
                    prob_lower, prob_upper = 1.0 - prob_upper, 1.0 - prob_lower
            except Exception:
                logger.debug("Venn-ABERS interval failed", exc_info=True)

        confidence = max(0.1, 1.0 - (self._puck_std / 8.0)) if extracted else 0.0

        # roadmap B2: drift_scale (>= 1.0) de-levers Kelly under feature drift
        # via directional.py; 1.0 (no monitor / no drift) = exact no-op.
        from sibyl.monitoring.drift_scale import drift_scale_for

        result: dict[str, Any] = {
            "probability": prob,
            "confidence": confidence,
            "prob_lower": prob_lower,
            "prob_upper": prob_upper,
            "drift_scale": drift_scale_for(self._psi_monitor, features),
        }
        if bayesian_prob is not None:
            result["bayesian_prob"] = round(bayesian_prob, 6)
        return result

    def _get_futures_model(self) -> Any:
        """Lazy-load the futures Monte Carlo model.

        Returns None if Elo can't be sourced (DB missing or empty), in
        which case the caller falls back to uniform 0.5. After one
        failure we cache the negative result to avoid retrying every
        prediction.
        """
        if self._futures_model is not None:
            return self._futures_model
        if self._futures_load_failed:
            return None
        try:
            ratings = self._load_elo_from_db()
            if ratings is None or len(ratings.ratings) < 16:
                logger.info(
                    "NHL futures: not enough rated teams (%d) — using uniform fallback",
                    len(ratings.ratings) if ratings else 0,
                )
                self._futures_load_failed = True
                return None
            from sibyl.domains.nhl.futures import NHLFuturesModel, PlayoffSimulator

            bracket = self._build_2026_playoff_bracket(ratings)
            sim = PlayoffSimulator(ratings, bracket, n_sims=10_000, seed=42)
            self._futures_model = NHLFuturesModel(simulator=sim)
            self._futures_model.load()
            return self._futures_model
        except Exception as exc:
            logger.warning("NHL futures model failed to initialize: %s", exc)
            self._futures_load_failed = True
            return None

    def _load_elo_from_db(self) -> Any:
        """Build NHLEloRatings by replaying historical games from the DB.

        Returns the populated NHLEloRatings, or None if DB is unavailable.
        """
        if self._db is None:
            return None
        from sibyl.domains.nhl.ratings import NHLEloRatings, NHLGameResult

        ratings = NHLEloRatings()
        try:
            # nhl_games schema: game_id, season, game_date, home_team, away_team,
            # home_score, away_score, venue, game_type, game_state, period,
            # home_starter_id, away_starter_id, home_shots, away_shots.
            # No 'overtime' column — derive from period > 3 (OT/SO finishes
            # span periods 4+; regulation ends at 3).
            df = self._db.fetch_dataframe(
                "SELECT season, game_date, home_team, away_team, home_score, "
                "away_score, COALESCE(game_type, 'REG') AS game_type, "
                "(COALESCE(period, 3) > 3) AS overtime "
                "FROM nhl_games "
                "WHERE home_score IS NOT NULL AND away_score IS NOT NULL "
                "ORDER BY game_date ASC",
                (),
            )
        except Exception as exc:
            logger.warning("NHL Elo DB query failed: %s", exc)
            return None

        if df is None or df.empty:
            return None

        # NHLGameResult dataclass fields: home_team, away_team, home_score,
        # away_score, game_type='REG', overtime=False. season/game_date are
        # not part of the rating signal — order is implicit (df is ORDER BY
        # game_date ASC so .update() rolls Elo forward chronologically).
        # Team codes normalized to Kalshi format here so all downstream
        # lookups (simulator, bracket) use a single naming convention.
        for row in df.itertuples(index=False):
            try:
                game = NHLGameResult(
                    home_team=self._to_kalshi_code(str(row.home_team)),
                    away_team=self._to_kalshi_code(str(row.away_team)),
                    home_score=int(row.home_score),
                    away_score=int(row.away_score),
                    game_type=str(row.game_type) if row.game_type else "REG",
                    overtime=bool(row.overtime),
                )
                ratings.update(game)
            except Exception:
                continue  # skip malformed rows; logged via DataQualityMonitor elsewhere

        logger.info("NHL Elo loaded from DB: %d teams rated", len(ratings.ratings))
        return ratings

    # NHL team-code normalizer: DB tables use 3-letter NHL Stats API codes
    # (TBL, LAK, NJD, SJS) but Kalshi contracts use 2-letter operator codes
    # (TB, LA, NJ, SJ). Without normalization the futures model stores
    # probabilities under "LAK" but the parser asks for "LA" → looks up
    # missing key → returns 0%. Map to Kalshi codes everywhere downstream.
    _DB_TO_KALSHI_CODE = {
        "TBL": "TB",
        "LAK": "LA",
        "NJD": "NJ",
        "SJS": "SJ",
    }

    @classmethod
    def _to_kalshi_code(cls, db_code: str) -> str:
        return cls._DB_TO_KALSHI_CODE.get(db_code, db_code)

    def _build_2026_playoff_bracket(self, ratings: Any) -> Any:
        """Construct the 2026 NHL playoff bracket.

        Preferred: top-4 per division by points from `nhl_standings` (matches
        actual NHL playoff seeding rules including tiebreakers via points).
        Fallback: top-4-by-Elo per canonical division membership when the
        standings table is unavailable or empty.

        All team codes are normalized to Kalshi format (TB not TBL, LA
        not LAK, NJ not NJD, SJ not SJS) so that contract IDs from the
        parser line up with simulation output keys.
        """
        from sibyl.domains.nhl.futures import PlayoffBracket

        # NHL division membership (canonical 2025-26) — used as a fallback
        # AND to map the standings 'division' single-letter codes back into
        # the full names PlayoffBracket expects.
        DIVISIONS = {
            "ATL": ["TB", "TOR", "FLA", "BOS", "BUF", "OTT", "DET", "MTL"],
            "MET": ["CAR", "NJ", "NYR", "WSH", "PIT", "PHI", "NYI", "CBJ"],
            "CEN": ["COL", "DAL", "WPG", "MIN", "STL", "NSH", "UTA", "CHI"],
            "PAC": ["EDM", "VGK", "LA", "VAN", "CGY", "SEA", "ANA", "SJ"],
        }
        # Standings encodes divisions as single letters; map to our keys.
        DIV_CODE_TO_KEY = {"A": "ATL", "M": "MET", "C": "CEN", "P": "PAC"}

        # Try standings-based seeding first.
        seeds_by_div: dict[str, list[str]] = {}
        if self._db is not None:
            try:
                df = self._db.fetch_dataframe(
                    "SELECT team, division, points, regulation_wins, as_of_date, season "
                    "FROM nhl_standings "
                    "WHERE (season, as_of_date) IN ("
                    "  SELECT season, MAX(as_of_date) FROM nhl_standings "
                    "  WHERE season = (SELECT MAX(season) FROM nhl_standings) "
                    "  GROUP BY season"
                    ") "
                    "ORDER BY points DESC, regulation_wins DESC",
                    (),
                )
                if df is not None and not df.empty:
                    # Capture the season these standings cover so callers can
                    # detect next-season futures contracts (contract_season >
                    # standings_season) and suppress them.
                    if "season" in df.columns:
                        try:
                            self._futures_standings_season = int(df["season"].iloc[0])
                        except (ValueError, TypeError):
                            pass

                    # Staleness check: warn if standings are >7 days old.
                    # Playoff seeding is set at end of regular season so
                    # late-season standings (e.g. last 2 weeks of season)
                    # are the right snapshot. Older than that means
                    # ingestion is broken and seeds may not reflect the
                    # actual bracket.
                    from datetime import date as _date

                    latest_as_of = df["as_of_date"].max()
                    if latest_as_of is not None:
                        try:
                            age_days = (_date.today() - latest_as_of).days
                        except TypeError:
                            age_days = -1
                        self._futures_standings_age_days = age_days
                        if age_days > 7:
                            logger.warning(
                                "NHL standings are %d days stale (latest %s) — "
                                "playoff bracket may not reflect actual seeding. "
                                "Run `sibyl ingest nhl current_season` to refresh.",
                                age_days,
                                latest_as_of,
                            )
                    for div_code, key in DIV_CODE_TO_KEY.items():
                        div_teams = [
                            self._to_kalshi_code(t)
                            for t in df[df["division"] == div_code]["team"].tolist()
                        ]
                        if len(div_teams) >= 4:
                            seeds_by_div[key] = div_teams[:4]
                    if len(seeds_by_div) == 4:
                        logger.info(
                            "NHL bracket seeded from standings (as_of_date=%s)",
                            latest_as_of,
                        )
            except Exception as exc:
                logger.debug("standings-based seeding failed: %s", exc)

        def top4(div_key: str) -> tuple[str, str, str, str]:
            if div_key in seeds_by_div:
                seeds = seeds_by_div[div_key]
            else:
                # Elo fallback over the canonical division membership.
                members = DIVISIONS[div_key]
                seeds = sorted(members, key=lambda t: -ratings.get_rating(t))[:4]
            if len(seeds) < 4:
                seeds = (seeds + DIVISIONS[div_key])[:4]
            return tuple(seeds)  # type: ignore[return-value]

        return PlayoffBracket(
            east_atlantic=top4("ATL"),
            east_metropolitan=top4("MET"),
            west_central=top4("CEN"),
            west_pacific=top4("PAC"),
        )

    def _extract_features(
        self, game: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, float | None]:
        """Extract features using the NHL feature extractor.

        Creates the extractor lazily on first call.  DataFrames are pulled
        from the caller's *context* dict — the model never queries the DB
        directly.
        """
        if self._feature_extractor is None:
            from sibyl.domains.nhl.features.extractor import NHLFeatureExtractor

            self._feature_extractor = NHLFeatureExtractor(self._db)

        result = self._feature_extractor.extract(
            game,
            games_df=context.get("games_df"),
            goalie_df=context.get("goalie_df"),
            skater_df=context.get("skater_df"),
            rosters_df=context.get("rosters_df"),
            standings_df=context.get("standings_df"),
            odds_df=context.get("odds_df"),
        )
        from sibyl.domains.shared.sports_artifacts import materialize_features

        return materialize_features(dict(result), self._feature_names or [], self._sports_artifact)

    def _contract_probability(
        self,
        contract_type: str,
        home_win_prob: float,
        home_spread: float,
        total_goals: float,
        extra: dict[str, Any],
    ) -> float:
        """Convert model outputs to a contract probability.

        Args:
            contract_type: "moneyline", "puck_line", "total", or futures.
            home_win_prob: P(home team wins) from XGBClassifier.
            home_spread: Predicted goal differential (home - away).
            total_goals: Predicted total goals in the game.
            extra: Contract metadata extras (line, direction, is_home, etc.).

        Returns:
            Probability (0.01-0.99) clamped to avoid extremes.
        """
        if contract_type == "moneyline":
            is_home = bool(extra.get("is_home", True))
            raw = home_win_prob if is_home else 1.0 - home_win_prob

        elif contract_type == "puck_line":
            line = float(extra.get("line", 1.5))
            is_home = bool(extra.get("is_home", True))
            # P(cover) = P(actual_spread > line) = Φ((expected_spread - line)/σ)
            # _normal_cdf(expected, loc=line, scale=σ) = Φ((expected-line)/σ) ✓
            if is_home:
                raw = _normal_cdf(home_spread, loc=line, scale=self._puck_std)
            else:
                raw = _normal_cdf(-home_spread, loc=line, scale=self._puck_std)

        elif contract_type == "total":
            line = float(extra.get("line", 6.0))
            direction = str(extra.get("direction", "over"))
            # P(over) = P(actual_total > line) = Φ((expected_total - line)/σ)
            p_over = _normal_cdf(total_goals, loc=line, scale=self._total_std)
            raw = p_over if direction == "over" else 1.0 - p_over

        else:
            raw = 0.5

        # Defensive NaN guard. Without this, max(0.01, min(0.99, NaN))
        # returns 0.99 in CPython (NaN comparisons fall through), which
        # masquerades as a high-confidence prediction.
        if math.isnan(raw):
            raw = 0.5
        return max(0.01, min(0.99, raw))
