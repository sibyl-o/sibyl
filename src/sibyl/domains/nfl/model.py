"""NFL prediction model — self-contained XGBoost inference.

Loads 3 XGBoost model artifacts (spread, total, win probability) and runs
inference using the NFLFeatureExtractor orchestrator. Replaces the nfl-analytics
GameOutcomeModel dependency with a standalone implementation.

Produces:
- Win probability: Direct from XGBClassifier
- Spread probability: P(home covers line) via normal CDF (math.erfc)
- Total probability: P(total > line) via normal CDF (math.erfc)

Usage:
    from sibyl.domains.nfl.model import NFLPredictionModel

    model = NFLPredictionModel(model_dir="path/to/game_outcome_v2")
    model.load()
    prob = model.predict("KXNFL-26-WIN-KC", metadata, week=5)
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any

from sibyl.domains.base import ContractMetadata, PredictionModel, _validate_feature_schema
from sibyl.domains.nfl.season_week import (
    Unresolved,
    nfl_season_for,
    resolve_season_week,
)
from sibyl.domains.nfl.teams import team_for_db
from sibyl.domains.shared.sports_native_provenance import (
    NativeProfile,
    load_native_profile,
    native_prediction_metadata,
)
from sibyl.domains.shared.starvation_guard import STARVED_NAN_RATIO as _STARVED_NAN_RATIO
from sibyl.domains.shared.starvation_guard import is_starved as _feat_is_starved
from sibyl.learning.calibration import BayesianCalibrationTracker

logger = logging.getLogger(__name__)

# Season-long futures. There is NO trained model for these: the classifier
# estimates P(home team wins THIS GAME), which is not P(team lifts the Lombardi
# / wins its division / clears its win total). Scoring them with the game model
# fabricates a number, so they short-circuit to an honest zero-confidence stub
# (the same stance `domains/mlb/model.py::_FUTURES_CONTRACT_TYPES` takes).
#
# NOTE the shape this set CANNOT cover: the legacy `KXNFL-{YY}-WIN-{TEAM}`
# ticker parses to contract_type "win" whether its EVENT is a dated matchup
# (`KXNFL-26WK10KCBAL`) or the SEASON series (`KXNFL-26-WIN`) — the contract id
# alone is ambiguous, so only the event ticker can tell them apart (see
# `contract_generator.py`). No away team ⇒ no matchup ⇒ refuse, which on the live
# path is the resolver's `NO_MATCHUP` and on a week-supplying caller is the bare
# opponent guard further down `predict_full`.
_FUTURES_CONTRACT_TYPES = frozenset(
    {
        "super_bowl",
        "afc_championship",
        "nfc_championship",
        "division",
        "mvp",
        "win_total",
    }
)


class NFLModelLoadError(RuntimeError):
    """An EXPLICITLY configured ``model_dir`` could not be loaded.

    Raised only when the caller pinned a directory (a config ``model_dir``, or a
    registry sentinel like ``@production`` resolved by ``cli/factory.py``) — the
    bundled-default path stays fail-soft for dev/test.

    Why this is loud rather than a silent stub: ``configs/paper_nfl.toml`` sets
    ``model_dir = "@production"``, so the artifact path is registry-controlled
    and changes the instant a promotion lands. ``load()`` used to log one INFO
    line and return, leaving ``_loaded`` False, after which ``predict_full``
    returned ``{"probability": 0.5, "confidence": 0.0}`` for every contract
    forever — the whole domain became a no-op with no error anywhere and the
    alpha-event ledger simply stopped receiving rows. ``factory._resolve_model_dir``
    already documents the same principle for the OTHER half of this contract
    ("a loud misconfiguration beats silently loading nothing"); this closes it.

    Safe to raise: ``DomainRegistry.get_model`` wraps ``load()`` in try/except,
    logs ``exception``, and caches ``None`` — so the failure is a loud log plus a
    disabled domain, never a crash on the trade path.
    """


def _normal_cdf(x: float, loc: float = 0.0, scale: float = 1.0) -> float:
    """Standard normal CDF without scipy.

    Uses math.erfc: Phi(z) = 0.5 * erfc(-z / sqrt(2))
    """
    z = (x - loc) / scale
    return 0.5 * math.erfc(-z / math.sqrt(2))


def _default_model_dir() -> Path:
    """Resolve the bundled model artifacts directory."""
    return Path(__file__).parent / "models" / "game_outcome_v2"


class NFLPredictionModel(PredictionModel):
    """Self-contained XGBoost model for NFL game outcome predictions.

    Loads model artifacts from JSON files (no pickle). Uses NFLFeatureExtractor
    for feature generation and math.erfc for probability conversion (no scipy).
    """

    def __init__(self, model_dir: str = "", db: Any = None) -> None:
        self._model_dir = model_dir
        self._db = db
        self._spread_model: Any = None
        self._total_model: Any = None
        self._win_prob_model: Any = None
        self._feature_names: list[str] | None = None
        self._sports_artifact: dict[str, Any] | None = None
        self._feature_extractor: Any = None
        self._native_profile: NativeProfile | None = None
        self._spread_std: float = 13.5  # From metadata
        self._total_std: float = 13.1
        self._loaded: bool = False
        self._current_season: int | None = None
        self._current_week: int | None = None
        self._beta_cal: Any = None
        self._venn_abers: Any = None
        self._ensemble_win_prob: list[Any] = []
        self.calibration_tracker: BayesianCalibrationTracker | None = None
        # Phase B #22 / audit F3: predict-time drift guard. Populated by load().
        self._feature_schema: Any | None = None
        self._schema_warn_seen: set[str] = set()
        self._starvation_warned_count: int = 0
        # roadmap B2: feature-drift monitor (PSI). None until load() finds a
        # psi_reference.npz from the trainer; fail-soft (drift_scale → 1.0).
        self._psi_monitor: Any = None

    def set_week(self, season: int, week: int) -> None:
        """Set the current season/week for feature extraction."""
        self._current_season = season
        self._current_week = week

    def set_model(self, model: Any) -> None:
        """Inject a single model instance for all three targets (testing)."""
        self._spread_model = model
        self._total_model = model
        self._win_prob_model = model
        self._feature_names = []
        self._loaded = True

    def load(self) -> None:
        """Load XGBoost model artifacts from model_dir.

        Loads 3 JSON models (spread, total, win_prob), feature names,
        and metadata with uncertainty estimates.
        """
        if self._loaded:
            return

        explicit = bool(self._model_dir)
        model_path = Path(self._model_dir) if explicit else _default_model_dir()

        if not model_path.exists():
            if explicit:
                raise NFLModelLoadError(
                    f"configured NFL model_dir {model_path} does not exist — refusing to "
                    "serve an unloaded model as a 0.5/confidence-0 stub"
                )
            logger.info("Model directory %s not found, model not loaded", model_path)
            return

        try:
            import xgboost as xgb
        except ImportError:
            logger.warning("xgboost not installed. Install with: pip install 'sibyl[nfl]'")
            return

        try:
            # Load 3 models
            self._spread_model = xgb.XGBRegressor()
            self._spread_model.load_model(str(model_path / "spread_model.json"))

            self._total_model = xgb.XGBRegressor()
            self._total_model.load_model(str(model_path / "total_model.json"))

            self._win_prob_model = xgb.XGBClassifier()
            self._win_prob_model.load_model(str(model_path / "win_prob_model.json"))

            # Load feature names (defines feature vector order)
            with open(model_path / "feature_names.json") as f:
                self._feature_names = json.load(f)

            from sibyl.domains.shared.sports_artifacts import load_sports_artifact

            self._sports_artifact = load_sports_artifact(
                model_path, domain="nfl", feature_names=self._feature_names
            )

            # Load metadata for uncertainty estimates
            meta_path = model_path / "metadata.json"
            if meta_path.exists():
                with open(meta_path) as f:
                    metadata = json.load(f)
                self._spread_std = metadata.get("spread_uncertainty", 13.5)
                self._total_std = metadata.get("total_uncertainty", 13.1)

            # Load Venn-ABERS calibrator if available
            venn_path = model_path / "venn_abers.json"
            if venn_path.exists():
                from sibyl.learning.venn_abers import VennAbersCalibrator

                self._venn_abers = VennAbersCalibrator.load(venn_path)
                logger.info("Venn-ABERS calibrator loaded")

            # Load beta calibrator if available
            beta_path = model_path / "beta_cal.json"
            if beta_path.exists():
                from sibyl.learning.beta_calibration import BetaCalibrator

                self._beta_cal = BetaCalibrator.load(beta_path)
                logger.info("Beta calibrator loaded")

            # New artifacts pin membership. Legacy uncalibrated bundles retain
            # their old score; ambiguous calibrated ensembles are refused above.
            self._ensemble_win_prob = []
            members = (
                self._sports_artifact["win_score"]["members"]
                if self._sports_artifact is not None
                else [f"win_prob_seed_{seed}.json" for seed in [42, 43, 44, 45, 46]]
            )
            for filename in members:
                ens_path = model_path / filename
                if ens_path.exists():
                    ens = xgb.XGBClassifier()
                    ens.load_model(str(ens_path))
                    self._ensemble_win_prob.append(ens)
            if len(self._ensemble_win_prob) >= 2:
                logger.info("Ensemble loaded: %d win_prob models", len(self._ensemble_win_prob))

            # NFL v5 (panel-ruled): the 60/40 Bayesian blend is REMOVED from
            # the inference path — the 3-feature overlay was blended AFTER
            # beta calibration, destroying the calibration guarantee, and
            # never actually loaded in production (v4 ships no bayesian/
            # artifact, so this is a live no-op). The rebuilt 15-20-feature
            # partial-pooling overlay (v6) must re-enter via post-blend
            # calibration, not this path. NFLBayesianExpert remains available
            # for offline validation tooling.

            # Validate feature schema against loaded model
            _validate_feature_schema(self._win_prob_model, self._feature_names, "NFL win_prob")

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

            self._native_profile = None
            self._feature_extractor = None
            if self._sports_artifact is not None and self._sports_artifact["version"] == 2:
                self._native_profile = load_native_profile(
                    model_path,
                    domain="nfl",
                    expected_sha256=self._sports_artifact["native_profile_sha256"],
                )
                self._feature_extractor = self._native_profile.new_extractor(self._db)
            self._loaded = True
            logger.info(
                "Loaded NFL models from %s (%d features, spread_std=%.1f, total_std=%.1f)",
                model_path,
                len(self._feature_names),
                self._spread_std,
                self._total_std,
            )

        except Exception as exc:
            self.unload()
            logger.exception("Failed to load NFL models from %s", model_path)
            if explicit:
                # Covers the promotion-shaped failures too: a feature-count
                # mismatch between the promoted artifact and the served schema
                # raises out of _validate_feature_schema right here.
                raise NFLModelLoadError(
                    f"configured NFL model_dir {model_path} failed to load: {exc}"
                ) from exc

    def unload(self) -> None:
        """Release model resources."""
        self._spread_model = None
        self._total_model = None
        self._win_prob_model = None
        self._feature_names = None
        self._feature_extractor = None
        self._native_profile = None
        self._sports_artifact = None
        self._beta_cal = None
        self._venn_abers = None
        self._ensemble_win_prob = []
        self._loaded = False

    def predict_full(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> dict[str, Any]:
        """Produce full prediction including spread, total, win_prob, and uncertainty."""
        # Season futures first: no trained model exists for them, so refuse
        # before spending a feature extraction (mirrors mlb/model.py).
        if metadata.contract_type in _FUTURES_CONTRACT_TYPES:
            return {"probability": 0.5, "confidence": 0.0}

        if not self._loaded:
            return {"probability": 0.5, "confidence": 0.0}

        # ``context`` may supply the matchup out-of-band — the legacy
        # ``KXNFL-{YY}-WIN-{TEAM}`` per-game shape carries its opponent in the
        # EVENT ticker, which the contract-id parser never sees. Same seam
        # ``domains/mlb/model.py`` offers.
        home_team = context.get("home_team") or metadata.extra.get("home_team", "")
        away_team = context.get("away_team") or metadata.extra.get("away_team", "")
        season = metadata.extra.get("season", self._current_season or 2026)
        week = context.get("week", self._current_week)

        # The trainer extracted on `games.home_team`/`away_team` — the DB
        # spellings LA, JAX, WAS — while the ticker carries LAR, JAC, WSH, and
        # nothing else in the feature path normalizes. `team_for_db` is the
        # identity on a spelling that is already the DB's, so this is a no-op for
        # the backtester (which reads the names out of `games` itself) and the
        # correction for anything ticker-derived. Applied BEFORE the week branch
        # so that supplying a week no longer routes around the vocabulary fix.
        home_team = team_for_db(home_team) if home_team else home_team
        away_team = team_for_db(away_team) if away_team else away_team

        # `parser.py` stores the CALENDAR year, and its month map includes JAN/FEB,
        # so a January playoff game claims a season one greater than the one
        # `games` keys it under. Correct it from the date whether or not a week was
        # supplied: the correction is a no-op without a `game_date`, so it changes
        # nothing for `backtest.py` (whose metadata carries none and whose season
        # comes from `games`, not from a ticker) and everything for any caller that
        # supplies BOTH parser-derived extras and an explicit week.
        season = nfl_season_for(metadata.extra.get("game_date"), default=season)

        # A Kalshi game contract is addressed by a CIVIL DATE; every feature here
        # is addressed by (season, week) AND by the team vocabulary the trainer
        # used. When no caller supplied a week — which is every live prediction,
        # since nothing calls set_week outside the backtester — take all of it from
        # the schedule rather than defaulting. The old `week or 1` made the Elo cut
        # `week < 1`, selecting zero current-season games.
        if week is None:
            resolved = resolve_season_week(
                self._db,
                home_team=home_team,
                away_team=away_team,
                game_date=metadata.extra.get("game_date"),
            )
            if isinstance(resolved, Unresolved):
                # Refuse rather than answer — an unscoreable contract answered
                # confidently is what minted 6,265 phantom season-futures rows.
                # The reason rides along: a schedule miss and a starved feature
                # vector share this numeric shape but have opposite runbooks, and
                # a DB_ERROR is an outage rather than a verdict about the contract.
                return {
                    "probability": 0.5,
                    "confidence": 0.0,
                    "refusal_reason": resolved.value,
                }
            season, week = resolved.season, resolved.week
            # `team_for_db` above already put these in the trained vocabulary, and
            # the statement matched on `home_team = %s` against exactly that, so
            # the row's spelling EQUALS it by the predicate. Adopting the row is
            # therefore symmetry with season/week rather than an extra safeguard —
            # it is not a second chance at a franchise the map does not know, since
            # an unmapped divergence binds the ticker spelling, matches no row, and
            # refuses `NOT_ON_SCHEDULE` before reaching this line. The map has to
            # be complete. `is_home` still comes from the ticker, and an
            # orientation disagreement is refused above rather than inverted here.
            home_team, away_team = resolved.home_team, resolved.away_team

        # EVERY scoreable NFL contract type is a MATCHUP quantity — the model
        # predicts home-vs-away spread / total / win. Without an opponent there
        # is no matchup and the feature vector is one-sided, so refuse.
        #
        # "win" used to be exempted here, on the reasoning that "WIN contracts
        # (e.g. season win totals) may legitimately lack an away_team; XGBoost
        # handles NaN features gracefully". That was wrong twice over: season win
        # TOTALS are contract_type "win_total" (short-circuited above, and they
        # never had a `_contract_probability` branch anyway), and "gracefully"
        # meant the classifier returned a real-looking P(home wins) off a
        # mostly-NaN vector at confidence 0.325. That exemption is how 6,265
        # opponent-less `KXNFL-26-WIN-{TEAM}` season-futures predictions were
        # minted into the alpha_event_ledger under the nfl_v4 GAME model on
        # 2026-07-07/08 — rows that cannot settle until ~Jan 2027 and that the
        # NFL settler (`cli/factory.py::_make_nfl_settler`, moneyline-only)
        # could not resolve even then.
        if not away_team:
            return {"probability": 0.5, "confidence": 0.0}

        # Kalshi lists BOTH teams of a game as separate YES contracts, so the
        # side is load-bearing: P(YES) is P(home wins) for the home ticker and
        # its complement for the away one. An unknown side is unscoreable —
        # defaulting to "home" would silently invert half the book.
        if metadata.contract_type == "moneyline" and metadata.extra.get("is_home") is None:
            return {"probability": 0.5, "confidence": 0.0}

        try:
            import numpy as np

            # Extract features via orchestrator
            if self._native_profile is not None:
                self._native_profile.check_model(self)
            features = self._get_features(home_team, away_team, season, week)

            # Phase B #22 / audit F3: predict-time feature_schema drift guard.
            # Soft-fail (warn, continue) — schema validation is observability.
            if self._feature_schema is not None and features:
                from sibyl.models.feature_schema import FeatureSchemaError

                try:
                    self._feature_schema.validate(features, allow_unknown=True)
                except FeatureSchemaError as exc:
                    fingerprint = str(exc)
                    if fingerprint not in self._schema_warn_seen:
                        self._schema_warn_seen.add(fingerprint)
                        logger.warning(
                            "feature_schema drift in NFL model %s: %s",
                            self._model_dir or "<default>",
                            exc,
                        )

            # Build feature vector in training order
            feature_cols = self._feature_names or []
            X = np.array(
                [[features.get(col, float("nan")) for col in feature_cols]],
                dtype=np.float32,
            )

            # Starvation guard (2026-07-13): a mostly-NaN vector makes XGBoost
            # emit a ~0.5 prob while confidence (below) is a static ~0.55 —
            # a fake-confident neutral that trades real capital and evades the
            # conf~0 tripwire (the MLB $75-bleed class). Return the honest
            # conf=0 stub so the conf<=0 guard fires. See starvation_guard.py.
            _starved, _nan_ratio = _feat_is_starved(X)
            if _starved:
                if self._starvation_warned_count == 0:
                    logger.warning(
                        "NFL model %s: feature vector %.0f%% NaN (> %.0f%% "
                        "starvation floor) — honest conf=0 stub, no trade.",
                        self._model_dir,
                        _nan_ratio * 100,
                        _STARVED_NAN_RATIO * 100,
                    )
                else:
                    logger.debug(
                        "NFL model starved: %.0f%% NaN (>%.0f%%)",
                        _nan_ratio * 100,
                        _STARVED_NAN_RATIO * 100,
                    )
                self._starvation_warned_count += 1
                return {"probability": 0.5, "confidence": 0.0}

            # Run inference
            home_spread = float(self._spread_model.predict(X)[0])
            total_points = float(self._total_model.predict(X)[0])

            # Ensemble win_prob prediction
            ensemble_std = None
            if len(self._ensemble_win_prob) >= 2:
                ens_probs = [float(m.predict_proba(X)[0, 1]) for m in self._ensemble_win_prob]
                from sibyl.domains.shared.sports_artifacts import mean_win_score

                raw_win_prob = float(mean_win_score(self._ensemble_win_prob, X)[0])
                ensemble_std = float(np.std(ens_probs))
            else:
                raw_win_prob = float(self._win_prob_model.predict_proba(X)[0, 1])
            home_win_prob = raw_win_prob

            # Beta calibration is the final STATIC transform on the win
            # probability (v5, panel-ruled): with the 60/40 Bayesian blend
            # removed, nothing uncalibrated mixes in behind the calibrator.
            # Domain-global adaptive calibration collects observations only;
            # applying it would replace this independently validated static score.
            if self._beta_cal is not None:
                home_win_prob = self._beta_cal.transform(home_win_prob)

            # Convert to contract probability
            prob = self._contract_probability(
                metadata.contract_type,
                metadata,
                home_win_prob,
                home_spread,
                total_points,
            )

            # Conformal interval from Venn-ABERS — WIN contracts only, and
            # from the RAW pre-calibration score (v5, panel-ruled): VA is
            # fit on raw val-split ensemble scores, so (a) feeding it the
            # beta-calibrated (or tracker-adjusted) prob is a domain shift,
            # and (b) spread/total contract probs are CDF-transformed
            # quantities VA never saw — those honestly get NO interval until
            # per-market calibrators ship (v6).
            prob_lower = None
            prob_upper = None
            if self._venn_abers is not None and metadata.contract_type in ("win", "moneyline"):
                try:
                    prob_lower, prob_upper = self._venn_abers.predict_interval(raw_win_prob)
                    # The interval must bracket the probability we REPORT. For an
                    # away-side moneyline that is 1 - P(home wins), so the
                    # interval reflects (and its endpoints swap).
                    if metadata.contract_type == "moneyline" and not metadata.extra.get("is_home"):
                        prob_lower, prob_upper = 1.0 - prob_upper, 1.0 - prob_lower
                except Exception:
                    logger.debug("Venn-ABERS interval failed", exc_info=True)

            confidence = max(0.1, 1.0 - (self._spread_std / 20.0))

            # roadmap B2: drift_scale (>= 1.0) de-levers Kelly under feature
            # drift via directional.py; 1.0 (no monitor / no drift) = exact no-op.
            from sibyl.monitoring.drift_scale import drift_scale_for

            result = {
                "probability": prob,
                "confidence": confidence,
                "prob_lower": prob_lower,
                "prob_upper": prob_upper,
                "drift_scale": drift_scale_for(self._psi_monitor, features),
                "features": dict(features),
                "home_spread": round(home_spread, 1),
                "total_points": round(total_points, 1),
                "home_win_probability": round(home_win_prob, 3),
                "spread_std": round(self._spread_std, 2),
                "total_std": round(self._total_std, 2),
            }
            from sibyl.domains.shared.sports_artifacts import static_prediction_metadata

            result.update(static_prediction_metadata(calibration_tracker=self.calibration_tracker))
            if ensemble_std is not None:
                result["ensemble_std"] = round(ensemble_std, 6)
                result["ensemble_uncertainty"] = round(ensemble_std, 6)
            result.update(native_prediction_metadata(self._native_profile))
            return result

        except Exception:
            logger.exception("predict_full failed for %s", contract_id)
            return {"probability": 0.5, "confidence": 0.0}

    def _get_features(
        self, home_team: str, away_team: str, season: int, week: int
    ) -> dict[str, float]:
        """Get features from the orchestrator, creating it lazily."""
        if self._feature_extractor is None:
            from sibyl.domains.nfl.features.extractor import NFLFeatureExtractor

            self._feature_extractor = NFLFeatureExtractor(self._db)
        # No `or 1` here. A missing week is refused upstream; a default at this
        # depth is invisible to the caller and was the whole defect.
        if self._native_profile is not None:
            self._native_profile.check_extractor(self._feature_extractor)
        result = self._feature_extractor.extract(home_team, away_team, season, week)
        if self._native_profile is not None:
            self._native_profile.check_extractor(self._feature_extractor)
        from sibyl.domains.shared.sports_artifacts import materialize_features

        return materialize_features(dict(result), self._feature_names or [], self._sports_artifact)

    def _contract_probability(
        self,
        contract_type: str,
        metadata: ContractMetadata,
        home_win_prob: float,
        home_spread: float,
        total_points: float,
    ) -> float:
        """Convert model outputs to probability for a specific contract type."""
        if contract_type == "win":
            return home_win_prob

        # Defensive NaN guard. max(0.01, min(0.99, NaN)) returns 0.99 in
        # CPython, which masquerades as a high-confidence prediction.
        def _clamp(p: float) -> float:
            if math.isnan(p):
                p = 0.5
            return max(0.01, min(0.99, p))

        if contract_type == "moneyline":
            # The CURRENT Kalshi NFL game ticker
            # (``KXNFLGAME-{YY}{MON}{DD}{AWAY}{HOME}-{TEAM}``). This branch did
            # not exist: every real game contract fell through to the terminal
            # ``return 0.5`` below while ``confidence`` stayed 0.325, so the
            # trained classifier's output was discarded and the book would have
            # traded a fake-confident coin flip on every game of the season.
            # ``domains/nhl/model.py`` has wired exactly this since v1, and the
            # NFL parser has always emitted the ``is_home`` flag nothing read.
            is_home = metadata.extra.get("is_home")
            if is_home is None:
                return 0.5  # unreachable via predict_full (guarded); defensive
            return _clamp(home_win_prob if is_home else 1.0 - home_win_prob)

        if contract_type == "spread":
            line = metadata.extra.get("line")
            if line is None:
                return 0.5
            # P(home_spread + line > 0) — positive line means home is underdog
            prob = _normal_cdf(home_spread + line, loc=0, scale=self._spread_std)
            return _clamp(prob)

        if contract_type == "total":
            line = metadata.extra.get("line")
            if line is None:
                return 0.5
            # P(total > line) = 1 - Phi((line - total_points) / std)
            prob = 1.0 - _normal_cdf(line, loc=total_points, scale=self._total_std)
            return _clamp(prob)

        return 0.5
