"""Weather-specific backtesting — simulate historical contract trading.

Generates synthetic contracts from historical observations, runs them
through the prediction model, and evaluates accuracy + PnL.

Usage:
    backtester = WeatherBacktester(model=model)
    results = backtester.run(observations, threshold_step=5)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from sibyl.domains.base import ContractMetadata
from sibyl.domains.weather.model import is_tradeable

logger = logging.getLogger(__name__)


@dataclass
class BacktestResult:
    """Results from a weather backtest run."""

    n_contracts: int = 0
    n_correct: int = 0
    #: Predictions the model DECLINED, excluded from every figure below.
    #:
    #: They were previously scored as real forecasts: `_no_prediction` returns a dict, the
    #: guard was `if prediction is None`, and `prediction.get("probability", 0.5)` then
    #: read the 0.5 placeholder as an opinion — a refusal became a coin flip with a Brier
    #: contribution of 0.25 and a place in the accuracy denominator.
    #:
    #: A non-zero count here means the run is NOT evaluating the model; see the warning
    #: `run()` emits. It is surfaced rather than silently dropped because "0 contracts" is
    #: a result you act on and a quietly-shrinking denominator is not.
    n_refused: int = 0
    accuracy: float = 0.0
    brier_score: float = 0.0
    calibration_error: float = 0.0  # Average |predicted - actual_freq| per bin
    pnl_cents: int = 0
    trades: list[dict] = field(default_factory=list)
    by_type: dict[str, dict] = field(default_factory=dict)


class WeatherBacktester:
    """Backtest weather predictions against historical observations.

    For each historical observation, creates synthetic contracts at
    various thresholds, runs them through the model, and scores.
    """

    # Default thresholds for each contract type
    _HIGH_THRESHOLDS_F = list(range(0, 120, 5))  # 0, 5, 10, ..., 115
    _LOW_THRESHOLDS_F = list(range(-10, 80, 5))
    _PRECIP_THRESHOLDS_IN = [0.0, 0.1, 0.25, 0.5, 1.0, 2.0]
    _SNOW_THRESHOLDS_IN = [0.0, 0.5, 1.0, 2.0, 4.0, 6.0]

    def __init__(
        self,
        model: Any,
        *,
        min_edge_cents: int = 3,
        contract_types: list[str] | None = None,
    ) -> None:
        """Args:
        model: WeatherPredictionModel instance.
        min_edge_cents: Minimum edge to simulate a trade.
        contract_types: Which types to backtest. Default: all 4.
        """
        self._model = model
        self._min_edge = min_edge_cents
        self._contract_types = contract_types or [
            "daily_high",
            "daily_low",
            "precipitation",
            "snowfall",
        ]

    def run(
        self,
        observations: list[dict],
        *,
        market_prob: float = 0.5,
    ) -> BacktestResult:
        """Run backtest over historical observations.

        Args:
            observations: List of dicts with forecast and observed values.
                Required keys: city, target_date, forecast_high_f,
                forecast_low_f, observed_high_f, observed_low_f.
            market_prob: Assumed market probability (default 50c).
                Using a uniform 50c assumption overestimates edge — real
                market prices would vary by contract and time.  For
                realistic PnL estimation, pass actual historical market
                prices per observation.

        Returns:
            BacktestResult with accuracy, Brier score, and PnL.
        """
        result = BacktestResult()
        type_stats: dict[str, dict] = {}

        for obs in observations:
            city = obs.get("city", "")
            target_date = obs.get("target_date", "")
            if not city or not target_date:
                continue

            contracts = self._generate_contracts(obs)

            for contract in contracts:
                ctype = contract["contract_type"]
                threshold = contract["threshold"]
                actual_outcome = contract["actual_outcome"]

                prediction = self._predict(
                    city,
                    target_date,
                    ctype,
                    threshold,
                    obs,
                )
                if not is_tradeable(prediction):
                    # A refusal is not a 0.5 forecast. Counted, never scored.
                    result.n_refused += 1
                    continue

                prob = prediction["probability"]
                result.n_contracts += 1

                # Score: correct if prediction > 0.5 and outcome=1, or < 0.5 and outcome=0
                predicted_yes = prob > 0.5
                if predicted_yes == bool(actual_outcome):
                    result.n_correct += 1

                # Brier score contribution
                result.brier_score += (prob - actual_outcome) ** 2

                # PnL simulation (assume market at market_prob)
                edge = abs(prob - market_prob)
                if edge * 100 >= self._min_edge:
                    # Buy YES if model_prob > market, NO if model_prob < market
                    if prob > market_prob:
                        pnl = actual_outcome * 100 - int(market_prob * 100)
                    else:
                        pnl = (1 - actual_outcome) * 100 - int((1 - market_prob) * 100)
                    result.pnl_cents += int(pnl)
                    result.trades.append(
                        {
                            "city": city,
                            "date": target_date,
                            "type": ctype,
                            "threshold": threshold,
                            "prob": round(prob, 4),
                            "outcome": actual_outcome,
                            "pnl_cents": int(pnl),
                        }
                    )

                # Per-type accumulation
                if ctype not in type_stats:
                    type_stats[ctype] = {"n": 0, "correct": 0, "brier": 0.0}
                type_stats[ctype]["n"] += 1
                if predicted_yes == bool(actual_outcome):
                    type_stats[ctype]["correct"] += 1
                type_stats[ctype]["brier"] += (prob - actual_outcome) ** 2

        # Finalize
        if result.n_refused:
            logger.warning(
                "weather backtest: %d of %d predictions were REFUSED by the model and are "
                "excluded (%d scored). The model prices a contract's CELL in the venue's "
                "partition and this harness generates a synthetic %d-degree exceedance "
                "ladder (`_HIGH_THRESHOLDS_F`), which is not a shape the venue lists — and "
                "it registers no event ladder, so nothing can be placed. Treat these "
                "figures as evaluating a contract that does not exist.",
                result.n_refused,
                result.n_refused + result.n_contracts,
                result.n_contracts,
                5,
            )

        if result.n_contracts > 0:
            result.accuracy = result.n_correct / result.n_contracts
            result.brier_score /= result.n_contracts

        for ctype, stats in type_stats.items():
            n = stats["n"]
            result.by_type[ctype] = {
                "n": n,
                "accuracy": stats["correct"] / n if n > 0 else 0.0,
                "brier_score": stats["brier"] / n if n > 0 else 0.0,
            }

        logger.info(
            "Backtest: %d contracts, %.1f%% accuracy, Brier=%.4f, PnL=%dc (%d trades)",
            result.n_contracts,
            result.accuracy * 100,
            result.brier_score,
            result.pnl_cents,
            len(result.trades),
        )
        return result

    def _generate_contracts(self, obs: dict) -> list[dict]:
        """Generate synthetic contracts from an observation."""
        contracts: list[dict] = []
        observed_high = obs.get("observed_high_f")
        observed_low = obs.get("observed_low_f")
        observed_precip = obs.get("observed_precip_in")
        observed_snow = obs.get("observed_snowfall_in")
        forecast_high = obs.get("forecast_high_f")

        if "daily_high" in self._contract_types and observed_high is not None:
            # Only test thresholds near the forecast
            if forecast_high is not None:
                thresholds = [t for t in self._HIGH_THRESHOLDS_F if abs(t - forecast_high) <= 15]
            else:
                thresholds = self._HIGH_THRESHOLDS_F
            for t in thresholds:
                contracts.append(
                    {
                        "contract_type": "daily_high",
                        "threshold": t,
                        "actual_outcome": 1 if observed_high > t else 0,
                    }
                )

        if "daily_low" in self._contract_types and observed_low is not None:
            forecast_low = obs.get("forecast_low_f")
            if forecast_low is not None:
                thresholds = [t for t in self._LOW_THRESHOLDS_F if abs(t - forecast_low) <= 15]
            else:
                thresholds = self._LOW_THRESHOLDS_F
            for t in thresholds:
                contracts.append(
                    {
                        "contract_type": "daily_low",
                        "threshold": t,
                        "actual_outcome": 1 if observed_low < t else 0,
                    }
                )

        if "precipitation" in self._contract_types and observed_precip is not None:
            for pt in self._PRECIP_THRESHOLDS_IN:
                contracts.append(
                    {
                        "contract_type": "precipitation",
                        "threshold": pt,
                        "actual_outcome": 1 if observed_precip > pt else 0,
                    }
                )

        if "snowfall" in self._contract_types and observed_snow is not None:
            for st in self._SNOW_THRESHOLDS_IN:
                contracts.append(
                    {
                        "contract_type": "snowfall",
                        "threshold": st,
                        "actual_outcome": 1 if observed_snow > st else 0,
                    }
                )

        return contracts

    def _predict(
        self,
        city: str,
        target_date: str,
        contract_type: str,
        threshold: float,
        obs: dict,
    ) -> dict | None:
        """Run model prediction for a synthetic contract."""
        raw_id = f"BT-{contract_type}-{city}-{target_date}-{threshold}"
        meta = ContractMetadata(
            domain="weather",
            contract_type=contract_type,
            raw_id=raw_id,
            extra={
                "city": city,
                "target_date": target_date,
                "threshold": threshold,
                "year": int(target_date[:4]) if len(target_date) >= 4 else 2026,
                "game_key": f"{target_date}-{city}-{contract_type}-{threshold}",
            },
        )

        context_keys = [
            "forecast_high_f",
            "forecast_low_f",
            "forecast_date",
            "wind_speed_max_mph",
            "wind_gusts_max_mph",
            "wind_direction_dominant_deg",
            "precip_probability_max",
            "precip_probability_mean",
            "precip_sum_in",
            "snowfall_sum_in",
            "precip_hours",
            "apparent_temp_max_f",
            "apparent_temp_min_f",
        ]
        context = {k: obs.get(k) for k in context_keys if obs.get(k) is not None}

        try:
            result: dict | None = self._model.predict_full(raw_id, meta, **context)
            return result
        except Exception as exc:
            logger.debug("Backtest prediction failed: %s", exc)
            return None
