"""Prefect workflow orchestration for Sibyl data and training pipelines.

Three flows:
    crypto_data_flow   — Parallel data fetching with retries
    crypto_train_flow  — fetch → train → evaluate → save
    crypto_daily_flow  — Scheduled: fetch + conditional retrain

Usage:
    # Direct invocation
    from sibyl.integrations.prefect_flows import crypto_data_flow
    crypto_data_flow(assets=["BTC", "ETH"])

    # Via CLI
    sibyl flow crypto-data --assets BTC,ETH
    sibyl flow crypto-train --val-year 2025 --output models/crypto_v17

Requires: uv pip install 'sibyl[prefect]'
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _get_decorators() -> tuple[Any, Any]:
    """Import Prefect task/flow decorators."""
    from prefect import flow, task

    return task, flow


# ── Individual fetch tasks ────────────────────────────────


def _fetch_ohlcv_task(
    assets: list[str],
    data_dir: str,
    start: datetime,
    end: datetime,
) -> dict[str, int]:
    """Fetch OHLCV data for all assets."""
    import asyncio

    from sibyl.domains.crypto.data.fetcher import CryptoDataFetcher
    from sibyl.domains.crypto.data.store import CryptoDataStore

    store = CryptoDataStore(data_dir)
    fetcher = CryptoDataFetcher()
    results: dict[str, int] = {}

    async def _fetch() -> None:
        try:
            for asset in assets:
                bars = await fetcher.fetch_klines(asset, "1d", start, end)
                n = store.save(asset, "1d", bars)
                results[f"{asset}_ohlcv"] = n
                logger.info("Fetched %d OHLCV bars for %s", n, asset)
        finally:
            await fetcher.close()

    asyncio.run(_fetch())
    return results


def _fetch_derivatives_task(
    assets: list[str],
    data_dir: str,
    start: datetime,
    end: datetime,
) -> dict[str, int]:
    """Fetch funding rates and open interest."""
    import asyncio

    from sibyl.domains.crypto.data.derivatives_fetcher import DerivativesFetcher
    from sibyl.domains.crypto.data.store import CryptoDataStore

    store = CryptoDataStore(data_dir)
    fetcher = DerivativesFetcher()
    results: dict[str, int] = {}

    async def _fetch() -> None:
        for asset in assets:
            rates = await fetcher.fetch_funding_rates(asset, start, end)
            results[f"{asset}_funding"] = store.save_funding_rates(asset, rates)
            oi = await fetcher.fetch_open_interest(asset, start, end)
            results[f"{asset}_oi"] = store.save_open_interest(asset, oi)

    asyncio.run(_fetch())
    return results


def _fetch_iv_task(
    assets: list[str],
    data_dir: str,
) -> dict[str, int]:
    """Fetch implied volatility from Deribit."""
    import asyncio

    from sibyl.domains.crypto.data.iv_fetcher import IVFetcher
    from sibyl.domains.crypto.data.store import CryptoDataStore

    store = CryptoDataStore(data_dir)
    fetcher = IVFetcher()
    results: dict[str, int] = {}

    async def _fetch() -> None:
        for asset in assets:
            vols = await fetcher.fetch_historical_vol(asset)
            results[f"{asset}_iv"] = store.save_iv(asset, vols)

    asyncio.run(_fetch())
    return results


def _fetch_macro_task(
    data_dir: str,
    start: datetime,
    end: datetime,
) -> dict[str, int]:
    """Fetch macro indicators from FRED."""
    import asyncio

    from sibyl.domains.crypto.data.macro_fetcher import MacroFetcher
    from sibyl.domains.crypto.data.store import CryptoDataStore

    store = CryptoDataStore(data_dir)
    fetcher = MacroFetcher()
    results: dict[str, int] = {}

    async def _fetch() -> None:
        all_macro = await fetcher.fetch_all(start, end)
        for series_id, points in all_macro.items():
            results[f"macro_{series_id}"] = store.save_macro(series_id, points)

    asyncio.run(_fetch())
    return results


def _fetch_fear_greed_task(data_dir: str) -> dict[str, int]:
    """Fetch Fear & Greed Index."""
    import asyncio

    from sibyl.domains.crypto.data.fear_greed_fetcher import FearGreedFetcher
    from sibyl.domains.crypto.data.store import CryptoDataStore

    store = CryptoDataStore(data_dir)
    fetcher = FearGreedFetcher()

    async def _fetch() -> int:
        try:
            points = await fetcher.fetch()
            return store.save_fear_greed(points)
        finally:
            await fetcher.close()

    n = asyncio.run(_fetch())
    return {"fear_greed": n}


# ── Flows ─────────────────────────────────────────────────


def crypto_data_flow(
    assets: list[str] | None = None,
    data_dir: str = "data/crypto",
    start: str = "2020-01-01",
) -> dict[str, Any]:
    """Parallel data fetch flow: OHLCV, derivatives, IV, macro, F&G.

    Can be called directly or decorated with Prefect when available.
    """
    task, flow = _get_decorators()

    # Wrap tasks with Prefect decorators
    ohlcv_task = task(retries=3, retry_delay_seconds=30, name="fetch-ohlcv")(_fetch_ohlcv_task)
    derivatives_task = task(retries=3, retry_delay_seconds=30, name="fetch-derivatives")(
        _fetch_derivatives_task
    )
    iv_task = task(retries=3, retry_delay_seconds=30, name="fetch-iv")(_fetch_iv_task)
    macro_task = task(retries=3, retry_delay_seconds=30, name="fetch-macro")(_fetch_macro_task)
    fg_task = task(retries=3, retry_delay_seconds=30, name="fetch-fear-greed")(
        _fetch_fear_greed_task
    )

    @flow(name="crypto-data-fetch")
    def _flow() -> dict[str, Any]:
        asset_list = assets or ["BTC", "ETH"]
        start_dt = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=UTC)
        end_dt = datetime.now(UTC)

        # Submit all tasks in parallel
        ohlcv_future = ohlcv_task.submit(asset_list, data_dir, start_dt, end_dt)
        deriv_future = derivatives_task.submit(asset_list, data_dir, start_dt, end_dt)
        iv_future = iv_task.submit(asset_list, data_dir)
        macro_future = macro_task.submit(data_dir, start_dt, end_dt)
        fg_future = fg_task.submit(data_dir)

        # Collect results
        results: dict[str, Any] = {}
        results.update(ohlcv_future.result())
        results.update(deriv_future.result())
        results.update(iv_future.result())
        results.update(macro_future.result())
        results.update(fg_future.result())

        logger.info("Data fetch complete: %s", results)
        return results

    result: dict[str, Any] = _flow()
    return result


def crypto_train_flow(
    val_year: int = 2025,
    output: str | None = None,
    data_dir: str = "data/crypto",
    tune: bool = False,
    mlflow: bool = False,
    experiment: str = "sibyl-training",
) -> dict[str, Any]:
    """Fetch data → train model → evaluate → save.

    Can be called directly or scheduled via Prefect.

    ``output`` is REQUIRED and intentionally has no default. A run writes a
    freshly trained model into this directory, so any static default is a
    write-trap: the former ``models/crypto_v6`` default silently regenerated a
    deprecated dir, and defaulting to the live production dir
    (``models/crypto_v16b``) would let a no-arg run clobber production with an
    ungated, calibration-mismatched retrain. Name the target explicitly
    (e.g. ``models/crypto_v17``).
    """
    if not output:
        raise ValueError(
            "crypto_train_flow requires an explicit `output` directory "
            "(e.g. 'models/crypto_v17'). Refusing to fall back to a default: "
            "it would either regenerate a deprecated dir or overwrite a live "
            "production model."
        )
    task, flow = _get_decorators()

    @task(name="train-model")
    def _train(
        data_dir: str,
        output: str,
        val_year: int,
        tune: bool,
        mlflow_enabled: bool,
        experiment_name: str,
    ) -> dict[str, Any]:
        from sibyl.domains.crypto.trainer import CryptoModelTrainer

        tracker = None
        if mlflow_enabled:
            from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

            tracker = SibylMLflowTracker(
                experiment_name=experiment_name,
                run_name=Path(output).name,
                tags={"domain": "crypto", "val_year": str(val_year)},
            )

        trainer = CryptoModelTrainer(data_dir=data_dir, output_dir=output)
        if tracker:
            with tracker:
                return trainer.train(
                    val_year=val_year,
                    tune=tune,
                    tracker=tracker,
                )
        return trainer.train(val_year=val_year, tune=tune)

    @flow(name="crypto-train")
    def _flow() -> dict[str, Any]:
        # Step 1: Fetch latest data
        crypto_data_flow(data_dir=data_dir)

        # Step 2: Train
        metrics = _train(
            data_dir,
            output,
            val_year,
            tune,
            mlflow,
            experiment,
        )

        logger.info("Training flow complete: %s", metrics)
        result: dict[str, Any] = metrics
        return result

    result: dict[str, Any] = _flow()
    return result


def crypto_daily_flow(
    data_dir: str = "data/crypto",
    model_dir: str = "models/crypto_latest",
    staleness_days: int = 7,
) -> dict[str, Any]:
    """Daily flow: fetch data, check model staleness, retrain if needed."""
    task, flow = _get_decorators()

    @task(name="check-staleness")
    def _check_staleness(model_dir: str, max_days: int) -> bool:
        """Check if model is older than max_days."""
        model_path = Path(model_dir) / "model.json"
        if not model_path.exists():
            logger.info("No model found at %s, training needed", model_dir)
            return True

        import json

        metrics_path = Path(model_dir) / "metrics.json"
        if metrics_path.exists():
            try:
                metrics = json.loads(metrics_path.read_text())
                # Check if model has a recent val_year
                val_year = metrics.get("val_year", 2020)
                current_year = datetime.now().year
                if current_year - val_year > 1:
                    logger.info("Model val_year=%d is stale", val_year)
                    return True
            except Exception:
                pass

        import os

        mtime = os.path.getmtime(str(model_path))
        age_days = (datetime.now().timestamp() - mtime) / 86400
        stale = age_days > max_days
        if stale:
            logger.info("Model is %.1f days old (max=%d), retraining", age_days, max_days)
        return stale

    @flow(name="crypto-daily")
    def _flow() -> dict[str, Any]:
        # Always fetch latest data
        fetch_results = crypto_data_flow(data_dir=data_dir)

        # Conditionally retrain
        is_stale = _check_staleness(model_dir, staleness_days)
        if is_stale:
            from sibyl.domains.crypto.trainer import CryptoModelTrainer

            trainer = CryptoModelTrainer(data_dir=data_dir, output_dir=model_dir)
            metrics = trainer.train()
            return {"fetched": fetch_results, "retrained": True, "metrics": metrics}

        return {"fetched": fetch_results, "retrained": False}

    result: dict[str, Any] = _flow()
    return result
