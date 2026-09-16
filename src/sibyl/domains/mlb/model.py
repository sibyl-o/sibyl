"""MLB prediction model — XGBoost inference with context-driven features.

Loads 3 XGBoost model artifacts (win probability, spread, total runs) and
dispatches predictions by contract type.  When the caller provides seasonal
DataFrames (games_df, pitching_df, batting_df, etc.) via the ``**context``
dict, the model extracts ~151 features via ``MLBFeatureExtractor`` (12
sub-extractors including rolling, Glicko-2, weather, platoon) and runs
full XGBoost inference.  Without DataFrames it falls back to 0.5 / 0.0
(no-edge) — this is backward-compatible with paper trading where no DB
is configured.

v3: Adds game_pitching_df/game_batting_df/weather_df passthrough for
rolling features, configurable Bayesian blend ratio.

Uses math.erfc for normal CDF (no scipy dependency).

Futures contracts (world_series, pennant, division) return 0.5 / 0.0
until a dedicated futures model is trained.

Usage:
    from sibyl.domains.mlb.model import MLBPredictionModel

    model = MLBPredictionModel(model_dir="path/to/mlb_v3")
    model.load()
    prob = model.predict("KXMLB-26-WIN-NYY", metadata,
                         home_team="NYY", away_team="BOS",
                         games_df=games_df, pitching_df=pitching_df,
                         game_pitching_df=gp_df, game_batting_df=gb_df)
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.domains.mlb.features.extractor import MLBFeatureExtractor

import numpy as np
import pandas as pd

from sibyl.domains.base import ContractMetadata, PredictionModel, _validate_feature_schema
from sibyl.domains.shared.starvation_guard import STARVED_NAN_RATIO as _STARVED_NAN_RATIO
from sibyl.domains.shared.starvation_guard import is_starved as _feat_is_starved
from sibyl.learning.calibration import BayesianCalibrationTracker

logger = logging.getLogger(__name__)

# Contract types that are long-horizon futures with no trained model yet.
_FUTURES_CONTRACT_TYPES = frozenset({"world_series", "pennant", "division"})

# Default standard deviations for run-line and total models.
# Run line in MLB is narrower than NFL spread (~2 runs typical margin).
_DEFAULT_SPREAD_STD = 3.8
_DEFAULT_TOTAL_STD = 3.2


def _normal_cdf(x: float, loc: float = 0.0, scale: float = 1.0) -> float:
    """Standard normal CDF without scipy.

    Uses math.erfc: Phi(z) = 0.5 * erfc(-z / sqrt(2))
    """
    z = (x - loc) / scale
    return 0.5 * math.erfc(-z / math.sqrt(2))


class MLBPredictionModel(PredictionModel):
    """Self-contained XGBoost model skeleton for MLB game outcome predictions.

    Loads model artifacts from JSON files (no pickle) when model_dir is
    provided and the directory exists. Falls back to 0.5 / 0.0 (no-edge)
    when not loaded.

    Probability conversion:
        win    — directly from XGBClassifier output
        spread — normal CDF: P(home covers line)
        total  — normal CDF: P(total runs > line) or < line for under
        futures — 0.5 (uniform prior, no trained model)
    """

    def __init__(
        self,
        model_dir: str = "",
        db: Any = None,
        bayesian_blend: float = 0.0,
    ) -> None:
        self._model_dir = model_dir
        self._db = db
        # 0.0 = XGBoost only, 1.0 = Bayes only. DEFAULTS TO 0.0 (defensive):
        # the shipped MLB posterior was trained on SYNTHETIC pitcher ids
        # (500001-500060) that never match real MLBAM ids at inference, so the
        # starter random effect — the LARGEST variance component in the
        # hierarchical model (sigma_starter ~ 0.70 vs team ~ 0.16) — silently
        # contributes a zero offset. Blending that degraded posterior in (the
        # old 0.4 default) can only hurt. Re-enable by passing a positive blend
        # once a posterior trained on real pitcher ids ships.
        self._bayesian_blend = bayesian_blend
        # Set True by the load-time guard when the loaded posterior has synthetic
        # pitcher ids (test-mode artifact) and the blend was force-disabled.
        self._bayesian_blend_synthetic_disabled = False
        self._win_prob_model: Any = None
        self._spread_model: Any = None
        self._total_model: Any = None
        self._feature_names: list[str] | None = None
        self._sports_artifact: dict[str, Any] | None = None
        self._spread_std: float = _DEFAULT_SPREAD_STD
        self._total_std: float = _DEFAULT_TOTAL_STD
        self._loaded: bool = False
        self._beta_cal: Any = None
        self._venn_abers: Any = None
        # Conformal prediction interval (May 2 audit P2F): activates when
        # models/<dir>/{regime_,adaptive_,}conformal.json appears.
        self._conformal: Any = None
        self._feature_extractor: MLBFeatureExtractor | None = None
        # roadmap B2: feature-drift monitor (PSI). None until load() finds a
        # psi_reference.npz from the trainer; fail-soft (drift_scale → 1.0).
        self._psi_monitor: Any = None
        self._bayesian_expert: Any = None
        self.calibration_tracker: BayesianCalibrationTracker | None = None
        # Phase B #22 / audit F3: predict-time drift guard.
        self._feature_schema: Any | None = None
        self._schema_warn_seen: set[str] = set()
        # Warn-once-then-debug throttle for the feature-starvation guard so a
        # persistently-starved feed surfaces once (WARNING) without flooding.
        self._starvation_warned_count: int = 0
        self._serve_warn_seen: set[str] = set()

    def load(self) -> None:
        """Load XGBoost model artifacts from model_dir.

        Loads 3 JSON models (win_prob, spread, total), feature names,
        and optional metadata with uncertainty estimates.

        No-op if model_dir is missing or does not exist.
        """
        if self._loaded:
            return

        if not self._model_dir:
            logger.debug("No model_dir configured for MLB model — not loaded")
            return

        model_path = Path(self._model_dir)
        if not model_path.exists():
            logger.info("MLB model directory %s not found, model not loaded", model_path)
            return

        try:
            import xgboost as xgb
        except ImportError:
            logger.warning("xgboost not installed. Install with: pip install 'sibyl[mlb]'")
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
                model_path, domain="mlb", feature_names=self._feature_names
            )

            meta_path = model_path / "metadata.json"
            if meta_path.exists():
                with open(meta_path) as f:
                    metadata = json.load(f)
                self._spread_std = float(metadata.get("spread_uncertainty", _DEFAULT_SPREAD_STD))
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
            # split — picks the most-specific present).
            from sibyl.learning.conformal_prediction import (
                load_conformal_for_model_dir,
            )

            self._conformal = load_conformal_for_model_dir(model_path)
            if self._conformal is not None:
                logger.info(
                    "Conformal predictor loaded for MLB: %s",
                    type(self._conformal).__name__,
                )

            # Load Bayesian expert if available. find_bayesian_artifact
            # checks both <model_dir>/bayesian/ and the sibling-dir layout
            # used by the current production setup (separate train cycle
            # from XGBoost). The artifact's feature schema is bridged at
            # predict time via mlb.bayesian_expert.adapt_extractor_features.
            from sibyl.learning.bayesian_expert import find_bayesian_artifact

            bayesian_dir = find_bayesian_artifact(model_path, sibling_dirs=("mlb_bayesian_v1",))
            if bayesian_dir is not None:
                try:
                    from sibyl.domains.mlb.bayesian_expert import (
                        MLBBayesianExpert,
                        has_synthetic_pitcher_re,
                    )

                    self._bayesian_expert = MLBBayesianExpert.load(bayesian_dir)
                    logger.info("MLB Bayesian expert loaded from %s", bayesian_dir)
                    # Guard: a posterior trained in train_mlb.R --test mode carries
                    # synthetic pitcher ids (500001..500060) that never match real
                    # MLBAM ids, so its starter RE — the largest variance component
                    # — is dead at inference. Force the blend OFF (overriding any
                    # operator setting) so the degraded artifact cannot silently
                    # corrupt predictions; a real-data retrain auto-re-enables it.
                    if has_synthetic_pitcher_re(self._bayesian_expert):
                        self._bayesian_blend_synthetic_disabled = True
                        if self._bayesian_blend > 0.0:
                            logger.warning(
                                "MLB Bayesian posterior at %s has SYNTHETIC pitcher ids "
                                "(test-mode artifact) — forcing bayesian_blend %.2f -> 0.0. "
                                "Retrain with `Rscript src/sibyl/domains/mlb/bayesian/train_mlb.R "
                                "--output %s` (omit --test; needs boxscore tables) to re-enable.",
                                bayesian_dir,
                                self._bayesian_blend,
                                bayesian_dir,
                            )
                        self._bayesian_blend = 0.0
                except Exception:
                    logger.warning(
                        "Failed to load MLB Bayesian expert from %s",
                        bayesian_dir,
                        exc_info=True,
                    )

            # Validate feature schema against loaded model
            if self._feature_names:
                _validate_feature_schema(self._win_prob_model, self._feature_names, "MLB win_prob")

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
                "Loaded MLB models from %s (%d features, spread_std=%.1f, total_std=%.1f)",
                model_path,
                len(self._feature_names or []),
                self._spread_std,
                self._total_std,
            )

        except Exception:
            logger.exception("Failed to load MLB models from %s", model_path)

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

    # Fields predict-time games_df lookup may fill when the caller didn't.
    # Per-field "caller didn't supply this" sentinels — they mirror the game
    # dict's construction defaults in predict_full EXACTLY, so a deliberate
    # caller value (e.g. day_night="N", game_number=2) is never overwritten.
    _GAME_ROW_SENTINELS: dict[str, tuple[Any, ...]] = {
        "home_starter_id": (None,),
        "away_starter_id": (None,),
        "day_night": (None,),
        "doubleheader": (None, "N"),
        "game_number": (None, 1),
        "series_game_number": (None,),
        "series_length": (None,),
    }

    @staticmethod
    def _is_unset(value: Any, sentinels: tuple[Any, ...]) -> bool:
        if value in sentinels:
            return True
        try:
            return bool(pd.isna(value))
        except (TypeError, ValueError):
            return False

    def _augment_game_from_games_df(self, game: dict[str, Any], games_df: Any) -> None:
        """Fill missing game fields from the game's own mlb_games row.

        Matches on (game_date, home_team, away_team). Doubleheaders yield two
        rows — prefer the unplayed one, then the lower game_number (game 2 of
        a twin bill may resolve to game 1's row; logged at debug). Fail-soft:
        on any error the game dict is left as built.
        """
        if games_df is None or len(games_df) == 0 or not game.get("game_date"):
            return
        try:
            game_date = pd.to_datetime(game["game_date"]).date()
            rows = games_df[
                (pd.to_datetime(games_df["game_date"]).dt.date == game_date)
                & (games_df["home_team"] == game["home_team"])
                & (games_df["away_team"] == game["away_team"])
            ]
            if rows.empty:
                self._warn_once(
                    "no_game_row",
                    "MLB serve: no mlb_games row for %s@%s %s — starter features will be NaN",
                    game["away_team"],
                    game["home_team"],
                    game_date,
                )
                return
            if len(rows) > 1:
                # Doubleheader. A deliberate caller game_number wins; else
                # prefer the unplayed row (the upcoming game), then the
                # earliest. Selecting BY home_score leaks nothing INTO the
                # features — only pre-game fields are copied.
                caller_gn = game.get("game_number")
                if not self._is_unset(caller_gn, self._GAME_ROW_SENTINELS["game_number"]):
                    exact = rows[rows["game_number"] == caller_gn]
                    if not exact.empty:
                        rows = exact
                if len(rows) > 1:
                    unplayed = rows[rows["home_score"].isna()]
                    pool = unplayed if not unplayed.empty else rows
                    rows = pool.sort_values("game_number")
                logger.debug(
                    "MLB serve: doubleheader %s@%s %s — using game_number=%s",
                    game["away_team"],
                    game["home_team"],
                    game_date,
                    rows.iloc[0].get("game_number"),
                )
            row = rows.iloc[0]
            for field, sentinels in self._GAME_ROW_SENTINELS.items():
                if self._is_unset(game.get(field), sentinels) and field in row.index:
                    value = row[field]
                    try:
                        missing = bool(pd.isna(value))
                    except (TypeError, ValueError):
                        missing = value is None
                    if not missing:
                        # Kept in the frame's dtype (starter ids = float64):
                        # the trainer featurized from the same representation.
                        game[field] = value
            if game.get("home_starter_id") is None or game.get("away_starter_id") is None:
                self._warn_once(
                    "no_starters",
                    "MLB serve: mlb_games row for %s@%s %s carries no starter "
                    "ids — 16 starter features NaN for this game",
                    game["away_team"],
                    game["home_team"],
                    game_date,
                )
        except Exception:
            # Fail-soft but never fully silent — a schema/dtype drift here
            # would recreate the exact starvation this fix exists to end.
            self._warn_once(
                "augment_failed",
                "MLB serve: game-row augmentation failed for %s@%s %s — starter features NaN",
                game.get("away_team"),
                game.get("home_team"),
                game.get("game_date"),
            )
            logger.debug("MLB serve: augmentation traceback", exc_info=True)

    def _warn_once(self, key: str, msg: str, *args: Any) -> None:
        """WARN the first occurrence per key per process, DEBUG thereafter."""
        if key not in self._serve_warn_seen:
            self._serve_warn_seen.add(key)
            logger.warning(msg, *args)
        else:
            logger.debug(msg, *args)

    def predict_full(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> dict[str, Any]:
        """Produce full prediction including probability and confidence.

        Returns:
            dict with at minimum:
                probability: float (0.0-1.0)
                confidence:  float (0.0-1.0)
        """
        # Futures — no trained model, return uniform prior.
        if metadata.contract_type in _FUTURES_CONTRACT_TYPES:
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
            "day_night": context.get("day_night"),
            "doubleheader": context.get("doubleheader", "N"),
            "game_number": context.get("game_number", 1),
            "series_game_number": context.get("series_game_number"),
            "series_length": context.get("series_length"),
        }

        # Serve-starvation fix (MLB campaign P0): the trainer featurizes each
        # game from its mlb_games row (real starter ids, day_night, series
        # state), but the serve context never supplied them — 16 of the
        # model's features incl. #1 starter_era_diff were structurally NaN at
        # every live predict. games_df is ALREADY in the serve context and
        # today's unplayed rows carry announced probable starters, so fill
        # the gaps from the game's own row (caller-supplied context wins).
        self._augment_game_from_games_df(game, context.get("games_df"))

        # Feature extraction: requires a NON-EMPTY games_df + team identifiers.
        # `is not None` alone is not enough — pd.DataFrame() is not None, so an
        # empty frame (current season not yet ingested, or off-season) would slip
        # through and run XGBoost on an all-NaN vector. That yields a
        # fake-confident neutral (prob ~0.51 / conf ~0.55) that (a) masquerades as
        # a real ~50/50 call and (b) evades the feature-starvation tripwire, which
        # keys on conf ~= 0. Falling through to the no-edge stub here is exactly
        # the documented contract ("Off-season the query returns an empty frame,
        # so the model falls back to its no-edge stub — no garbage trade").
        games_df = context.get("games_df")
        # `len() > 0` (not `.empty`) also guards a non-DataFrame games_df and
        # matches the NHL gate (#1101) — one idiom across the sports domains.
        has_games = games_df is not None and len(games_df) > 0
        extracted = bool(has_games and game["home_team"] and game["away_team"])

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
                                "feature_schema drift in MLB model %s: %s",
                                self._model_dir,
                                exc,
                            )

                feature_cols = self._feature_names or []
                X = np.array(
                    [[features.get(col, float("nan")) for col in feature_cols]],
                    dtype=np.float32,
                )
                # Starvation guard (2026-07-13): a mostly-NaN vector makes
                # XGBoost emit a ~0.5 prob while confidence (below) stays a
                # static ~0.55 — a fake-confident neutral that trades real
                # capital. Collapse to the honest conf=0 stub so the conf<=0
                # guard + starvation tripwire fire. See starvation_guard.py.
                _starved, _nan_ratio = _feat_is_starved(X)
                if _starved:
                    if self._starvation_warned_count == 0:
                        logger.warning(
                            "MLB model %s: feature vector %.0f%% NaN (> %.0f%% "
                            "starvation floor) — honest conf=0 stub, no trade. "
                            "Feed the model real features to re-enable.",
                            self._model_dir,
                            _nan_ratio * 100,
                            _STARVED_NAN_RATIO * 100,
                        )
                    else:
                        logger.debug(
                            "MLB model starved: %.0f%% NaN (>%.0f%%)",
                            _nan_ratio * 100,
                            _STARVED_NAN_RATIO * 100,
                        )
                    self._starvation_warned_count += 1
                    extracted = False
                else:
                    raw_home_win_prob = float(self._win_prob_model.predict_proba(X)[0, 1])
                    home_win_prob = raw_home_win_prob
                    home_spread = float(self._spread_model.predict(X)[0])
                    total_runs = float(self._total_model.predict(X)[0])
            except Exception:
                logger.warning(
                    "MLB feature extraction failed, falling back to stub",
                    exc_info=True,
                )
                extracted = False

        if not extracted:
            home_win_prob = 0.5
            home_spread = 0.0
            total_runs = (self._total_std * 2) + 7.0

        # Apply beta calibration if available
        if self._beta_cal is not None:
            home_win_prob = self._beta_cal.transform(home_win_prob)

        # Blend with Bayesian expert if available (configurable ratio).
        # The artifact's feature schema differs from the current extractor —
        # adapt_extractor_features handles renames + diff derivations so the
        # linear combination sees real values instead of zeros.
        bayesian_prob = None
        if self._bayesian_expert is not None and self._bayesian_expert.is_fitted:
            try:
                from sibyl.domains.mlb.bayesian_expert import adapt_extractor_features

                base_features = dict(features) if extracted else {}
                base_features["_home_team"] = game["home_team"]
                base_features["_away_team"] = game["away_team"]
                base_features["_starter_home"] = game.get("home_starter_id", "")
                base_features["_starter_away"] = game.get("away_starter_id", "")
                bay_features = adapt_extractor_features(base_features)
                bayesian_prob = self._bayesian_expert.predict_single(
                    bay_features,
                    self._bayesian_expert.feature_names,
                )
                # Skip the blend if the Bayesian expert returned NaN (e.g.
                # adapter couldn't supply a needed feature). Without this
                # guard, NaN propagates through the linear combination and
                # the safe_clamp pins the result to its bounds midpoint —
                # masquerades as an "uninformative 50%" prediction across
                # the entire scan. Same fix as NHL model.py.
                if bayesian_prob is None or math.isnan(bayesian_prob):
                    # P0 blend visibility: this skip used to be fully silent —
                    # the 0.4-weight Bayesian leg could no-op across an entire
                    # scan with nothing in the logs.
                    self._warn_once(
                        "bayesian_nan_skip",
                        "MLB Bayesian blend skipped (NaN prediction) for %s — "
                        "adapter could not supply required features",
                        contract_id,
                    )
                    bayesian_prob = None
                else:
                    w = self._bayesian_blend
                    home_win_prob = (1.0 - w) * home_win_prob + w * bayesian_prob
            except Exception:
                logger.warning("MLB Bayesian prediction failed", exc_info=True)

        prob = self._contract_probability(
            metadata.contract_type,
            home_win_prob,
            home_spread,
            total_runs,
            metadata.extra,
        )

        if self.calibration_tracker is not None:
            prob = self.calibration_tracker.adjusted_prob(prob)

        # VA was fitted on raw home-win classifier scores, independently of
        # beta calibration. Only win contracts share that target; an away
        # contract needs the complemented interval with swapped endpoints.
        prob_lower = None
        prob_upper = None
        if extracted and self._venn_abers is not None and metadata.contract_type == "win":
            try:
                prob_lower, prob_upper = self._venn_abers.predict_interval(raw_home_win_prob)
                if metadata.extra.get("is_home") is False:
                    prob_lower, prob_upper = 1.0 - prob_upper, 1.0 - prob_lower
            except Exception:
                logger.debug("Venn-ABERS interval failed", exc_info=True)

        confidence = max(0.1, 1.0 - (self._spread_std / 10.0)) if extracted else 0.0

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

    def _extract_features(
        self, game: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, float | None]:
        """Extract features using the MLB feature extractor.

        Creates the extractor lazily on first call.  DataFrames are pulled
        from the caller's *context* dict — the model never queries the DB
        directly.
        """
        if self._feature_extractor is None:
            from sibyl.domains.mlb.features.extractor import MLBFeatureExtractor

            self._feature_extractor = MLBFeatureExtractor(self._db)

        result = self._feature_extractor.extract(
            game,
            games_df=context.get("games_df"),
            pitching_df=context.get("pitching_df"),
            batting_df=context.get("batting_df"),
            statcast_df=context.get("statcast_df"),
            rosters_df=context.get("rosters_df"),
            standings_df=context.get("standings_df"),
            odds_df=context.get("odds_df"),
            game_pitching_df=context.get("game_pitching_df"),
            game_batting_df=context.get("game_batting_df"),
            weather_df=context.get("weather_df"),
        )
        from sibyl.domains.shared.sports_artifacts import materialize_features

        return materialize_features(dict(result), self._feature_names or [], self._sports_artifact)

    def _contract_probability(
        self,
        contract_type: str,
        home_win_prob: float,
        home_spread: float,
        total_runs: float,
        extra: dict[str, Any],
    ) -> float:
        """Convert model outputs to a contract probability.

        Args:
            contract_type: "win", "spread", "total", or futures type.
            home_win_prob: P(home team wins) from XGBClassifier.
            home_spread:   Predicted run differential (home - away).
            total_runs:    Predicted total runs in the game.
            extra:         Contract metadata extras (line, direction, etc.).

        Returns:
            Probability (0.01-0.99) clamped to avoid extremes.
        """
        if contract_type == "win":
            # KXMLBGAME lists a contract for each team. Legacy/backtest win
            # metadata omits is_home and denotes the home-team target.
            raw = 1.0 - home_win_prob if extra.get("is_home") is False else home_win_prob

        elif contract_type == "spread":
            # P(home covers line): home_spread > line
            line = float(extra.get("line", 0.0))
            raw = _normal_cdf(home_spread, loc=line, scale=self._spread_std)

        elif contract_type == "total":
            line = float(extra.get("line", 8.5))
            direction = str(extra.get("direction", "over"))
            # P(total > line) for over; complement for under
            p_over = _normal_cdf(total_runs, loc=line, scale=self._total_std)
            raw = p_over if direction == "over" else 1.0 - p_over

        else:
            raw = 0.5

        # Defensive NaN guard. max(0.01, min(0.99, NaN)) returns 0.99 in
        # CPython (NaN comparisons fall through both bounds), which
        # masquerades as a high-confidence prediction.
        if math.isnan(raw):
            raw = 0.5
        return max(0.01, min(0.99, raw))
