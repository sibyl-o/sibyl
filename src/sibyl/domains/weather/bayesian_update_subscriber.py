"""Settlement subscriber that feeds realized temperatures to the weather expert.

Bridges SettlementBus → WeatherBayesianExpert.on_observation() so the per-(city,
season) conjugate bias posterior updates online after each weather settlement.

Unlike economics/equities, the weather conjugate update needs the raw TEMPERATURE
RESIDUAL (observed − forecast), not a binary outcome — and a SettlementEvent
carries only the binary outcome + predicted_prob. This subscriber closes that gap
(the "Option A" design):

  - ``predicted`` (the forecast temp) is recovered from the prediction model's
    feature cache, populated at predict time (WeatherPredictionModel.cache_features).
  - ``observed`` (the realized high/low) is fetched at settle time from
    NWSFetcher.fetch_observation — the same ground-truth source the bias and
    XGBoost trainers already use.

Both inputs are best-effort: a cache miss (e.g. process restarted since predict)
or an unavailable observation makes the handler a NO-OP rather than guessing. The
async network fetch is bridged to the synchronous settlement handler and is fully
fail-soft — a fetch error never breaks the settlement path.

Timing: the bias posterior is a *seasonal* per-(city, season) correction meant to
accumulate across the season, so a post-settlement update (helping the next
forecast, not the settled one) is by design. Persistence is throttled so the
accumulated bias survives a restart.
"""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)

# Weather contract types that have a temperature residual the conjugate bias
# update can consume (precip/snow/wind have no temp residual).
_TEMP_CONTRACT_TYPES = {"daily_high", "daily_low"}


class WeatherBayesianUpdateSubscriber:
    """Update the weather expert's (city, season) bias posterior on settlement.

    Parameters
    ----------
    plugin:
        The weather domain plugin (for parser access).
    model:
        The WeatherPredictionModel (for the predict-time forecast-temp cache).
    expert:
        The WeatherBayesianExpert to update.
    fetcher:
        Realized-observation source. Defaults to a lazily-constructed NWSFetcher;
        injectable for tests so they never touch the network.
    save_dir / save_every:
        Throttled persistence target + cadence (mirrors the economics/equities
        subscribers). save_every=0 disables persistence.
    """

    def __init__(
        self,
        plugin: Any,
        model: Any,
        expert: Any,
        *,
        fetcher: Any | None = None,
        save_dir: Any | None = None,
        save_every: int = 10,
    ) -> None:
        self._plugin = plugin
        self._model = model
        self._expert = expert
        self._fetcher = fetcher
        self._save_dir = save_dir
        self._save_every = max(0, int(save_every))
        self._since_save = 0

    def on_settlement(self, event: SettlementEvent) -> None:
        """Handle a weather settlement by updating the (city, season) bias."""
        if event.domain != "weather":
            return
        if self._expert is None or not self._expert.is_fitted:
            return

        meta = self._plugin.get_parser().parse(event.contract_id)
        if meta is None:
            return
        contract_type = getattr(meta, "contract_type", "")
        if contract_type not in _TEMP_CONTRACT_TYPES:
            return  # no temperature residual to learn from
        city = meta.extra.get("city", "")
        target_date = meta.extra.get("target_date", "")
        if not city or not target_date:
            return

        # `predicted` = the forecast temp we used at predict time (from cache).
        cached = self._model.get_cached_features(event.contract_id)
        if not cached:
            logger.debug(
                "weather bias update skipped: no cached forecast for %s", event.contract_id
            )
            return
        forecast_temp = cached.get("forecast_temp")
        season = cached.get("season")
        if forecast_temp is None:
            return

        # `observed` = the realized high/low (network; fail-soft -> no-op).
        obs = self._fetch_observation(city, target_date)
        if obs is None:
            return
        observed = obs.observed_high_f if contract_type == "daily_high" else obs.observed_low_f
        if observed is None:
            logger.debug(
                "weather bias update skipped: no observed temp for %s/%s", city, target_date
            )
            return

        if not season:
            from sibyl.domains.weather.data.bias_correction import _get_season

            season = _get_season(str(target_date))

        self._expert.city = city
        self._expert.season = season
        self._expert.on_observation(observed=float(observed), predicted=float(forecast_temp))
        self._since_save += 1

        logger.info(
            "Weather bias update for %s [%s/%s]: observed=%.1f forecast=%.1f",
            event.contract_id,
            city,
            season,
            float(observed),
            float(forecast_temp),
        )
        self._maybe_persist()

    def _fetch_observation(self, city: str, target_date: str) -> Any | None:
        """Fetch the realized observation, bridging the async fetcher to this
        synchronous handler. Fully fail-soft: any error returns None."""
        try:
            fetcher = self._fetcher
            if fetcher is None:
                from sibyl.domains.weather.data.nws_fetcher import NWSFetcher

                fetcher = NWSFetcher()

            def _call() -> Any:
                return asyncio.run(fetcher.fetch_observation(city, target_date))

            try:
                asyncio.get_running_loop()
            except RuntimeError:
                # No running loop — safe to drive one directly.
                return _call()
            # Already inside an event loop (e.g. LiveTrader): run in a worker
            # thread with its own loop so we don't block / nest.
            with ThreadPoolExecutor(max_workers=1) as ex:
                return ex.submit(_call).result(timeout=30)
        except Exception:  # noqa: BLE001 — network/observation failure must not break settlement
            logger.warning(
                "weather observed-temp fetch failed for %s/%s", city, target_date, exc_info=True
            )
            return None

    def _maybe_persist(self) -> None:
        if self._save_every <= 0 or self._since_save < self._save_every:
            return
        target = self._save_dir or getattr(self._expert, "model_dir", None)
        if target is None:
            return
        try:
            self._expert.save(target)
            self._since_save = 0
            logger.info("Weather Bayesian posterior persisted to %s", target)
        except Exception:  # noqa: BLE001 — persistence must never break settlement
            logger.warning("Weather Bayesian persist failed", exc_info=True)
