"""CLI entrypoint for the v17 cohort shadow daemon.

Phase 3b of the v17 cohort training plan
(``.serena/memories/_archive/plans/2026-05-17_v17-cohort-training.md``).

Constructs the production data + extractor stack against a TOML config
(``configs/paper_crypto_v17_cohort.toml`` by default), loads the 5
trained cohort models, and runs the cohort shadow loop. Logs one line
per cycle with contracts seen / rows recorded / buffer size.

Usage
-----

.. code-block:: bash

    # Run forever against the default config
    uv run python scripts/run_crypto_v17_cohort_shadow.py

    # Smoke a few cycles then exit (CI / one-shot validation)
    uv run python scripts/run_crypto_v17_cohort_shadow.py --max-cycles 3

    # Use an alternate config (e.g. v18 cohort)
    uv run python scripts/run_crypto_v17_cohort_shadow.py \\
        --config configs/paper_crypto_v18_cohort.toml

The systemd user unit
``deploy/systemd-user/sibyl-paper-crypto-v17-cohort.service`` invokes
this script under ``sibyl@gmk`` so the cohort runs alongside (not
inside) the production crypto paper trader.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--config",
        default="configs/paper_crypto_v17_cohort.toml",
        help="Path to the cohort TOML config (default: configs/paper_crypto_v17_cohort.toml).",
    )
    p.add_argument(
        "--data-dir",
        default="data/crypto",
        help="Crypto parquet data root (default: data/crypto).",
    )
    p.add_argument(
        "--max-cycles",
        type=int,
        default=None,
        help="Stop after N cycles instead of running forever (smoke/CI).",
    )
    p.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Log level (default: INFO).",
    )
    return p


def _build_daemon(config_path: Path, data_dir: Path):
    """Wire up the production dependency stack against the config.

    Kept in a helper so tests can intercept the construction order
    without re-implementing main(). Returns a (daemon, config) tuple.
    """
    from sibyl.atomic_io import CheckpointIntegrityError
    from sibyl.domains.crypto.cohort_shadow_daemon import (
        CohortShadowConfig,
        CohortShadowDaemon,
    )
    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.crypto.data.store import CryptoDataStore
    from sibyl.domains.crypto.dist_model import DIST_ARCHITECTURE
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
    from sibyl.domains.crypto.parser import CryptoContractParser
    from sibyl.domains.crypto.single_expert_predictor import SingleExpertPredictor

    config = CohortShadowConfig.from_toml(config_path)
    store = CryptoDataStore(str(data_dir))
    # CryptoFeatureExtractor takes `interval`, not the store. The store
    # parameter was a copy-paste artifact from the predict-time pattern;
    # PR #181 fixed the same TypeError in the cohort *trainer* but the
    # launcher escaped that sweep.
    extractor = CryptoFeatureExtractor(interval=config.interval)
    price_service = CryptoPriceService(store, interval=config.interval)
    parser = CryptoContractParser()

    # Live Kalshi scan client for bracket-aware contract discovery (the cohort
    # must see real scalar-bracket markets, not synthetic single-threshold
    # tickers). When use_live_scan is off, or the client can't be created
    # (missing creds offline), the daemon falls back to the synthetic path.
    client_factory = None
    if config.use_live_scan:
        try:
            from sibyl.exchanges.kalshi.auth import KalshiAuth
            from sibyl.exchanges.kalshi.client import KalshiClient

            # Validate creds at startup (raises if missing), but hand the daemon a
            # FACTORY: it builds a FRESH client per cycle and the scan wrapper
            # closes it in-loop. A single persistent client would leak its httpx
            # HTTP/2 pool across asyncio.run loops → "Event loop is closed".
            KalshiAuth.from_env()

            def _make_scan_client() -> KalshiClient:
                return KalshiClient(auth=KalshiAuth.from_env(), demo=False)

            client_factory = _make_scan_client
            logger.info(
                "v17 cohort: live Kalshi bracket scan ENABLED (cap_between=%d)",
                config.cap_between,
            )
        except Exception:  # noqa: BLE001
            client_factory = None
            logger.warning(
                "v17 cohort: could not create Kalshi scan client; "
                "falling back to synthetic contract generation",
                exc_info=True,
            )

    # Eager-load all configured predictors at startup. Skip any whose
    # artifacts are missing or unloadable (logged with the model_id +
    # exception class) instead of crashing the whole daemon — the v17
    # cohort training pipeline doesn't ship config.json alongside the
    # .pt weights yet, and the 3 architectures (mamba, itransformer,
    # wavenet) have no weights at all. Production-style "load all or
    # die" gives a hot Restart=always crash loop where it should give
    # a partial cohort that scores whatever IS loadable.
    #
    # If 0 predictors load, _build_daemon still returns successfully —
    # the daemon's per-cycle loop is a no-op rather than a crash, which
    # keeps the systemd unit "active (running)" and lets ops watch the
    # next training pass fill in the gaps.
    predictors: list[SingleExpertPredictor] = []
    for entry in config.predictors:
        model_id = entry["model_id"]
        architecture = entry["architecture"]
        try:
            if architecture == DIST_ARCHITECTURE:
                # S4 distributional challenger (crypto_dist_v1): LightGBM
                # quantile-CDF adapter satisfying the same duck-type as
                # SingleExpertPredictor (model_id/architecture/lookback/
                # predict→.probability/rolling_tracker). Validated against
                # the LIVE extractor's feature order at load — a drifted
                # order must be a startup skip, never a silent 0.5 row.
                from sibyl.domains.crypto.dist_model import DistCohortPredictor

                dist_pred = DistCohortPredictor(
                    model_id=model_id,
                    models_root=config.models_root,
                )
                dist_pred.validate_against_extractor(extractor)
                predictors.append(dist_pred)
                continue
            predictors.append(
                SingleExpertPredictor(
                    model_id=model_id,
                    models_root=config.models_root,
                    architecture=architecture,
                )
            )
        except CheckpointIntegrityError as exc:
            # A TORN checkpoint (weights/config from different save() calls —
            # the #2101 mixed-write window, now loud). One torn arch must not
            # take the other four down: skip it and keep serving. ERROR (not
            # warning) with a stable signature so log review pages it — the
            # artifact stays broken until the next weekly retrain re-saves it
            # (or an operator runs train_crypto_v17_cohort.py --arch now).
            logger.error(
                "v17 cohort: TORN CHECKPOINT — skipping %s/%s until re-saved: %s",
                model_id,
                architecture,
                exc,
            )
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            logger.warning(
                "v17 cohort: SKIPPING %s/%s — %s: %s",
                model_id,
                architecture,
                type(exc).__name__,
                exc,
            )
    if not predictors:
        logger.warning(
            "v17 cohort: 0/%d predictors loaded — daemon will run "
            "no-op cycles until training fills in the artifacts.",
            len(config.predictors),
        )
    else:
        logger.info(
            "v17 cohort: %d/%d predictors loaded — %s",
            len(predictors),
            len(config.predictors),
            ", ".join(p.model_id for p in predictors),
        )

    daemon = CohortShadowDaemon(
        config=config,
        price_service=price_service,
        extractor=extractor,
        parser=parser,
        predictors=predictors,
        # E10 (PR #223): pass the data_store so the daemon's
        # `_extract_features` calls `_load_context(asset, as_of)` and
        # threads funding_rates/open_interest/macro/fear_greed/
        # coinmetrics/exchange_flow/onchain/options_chain into
        # `extractor.extract(...)`. Without this the cohort's feature
        # dict has the same NaN holes as the substrate-only Phase 3b
        # daemon.
        data_store=store,
        client_factory=client_factory,
    )
    return daemon, config


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    config_path = Path(args.config)
    if not config_path.is_file():
        logger.error("config not found: %s", config_path)
        return 2

    try:
        daemon, config = _build_daemon(config_path, Path(args.data_dir))
    except Exception:  # noqa: BLE001
        logger.exception("cohort daemon failed to start")
        return 1

    logger.info(
        "cohort daemon started: version=%s cycle=%ds predictors=%d decisions=%s",
        config.cohort_version,
        config.cycle_seconds,
        len(config.predictors),
        config.decisions_path,
    )
    n_cycles = daemon.run_forever(max_cycles=args.max_cycles)
    logger.info("cohort daemon stopped after %d cycle(s)", n_cycles)
    return 0


if __name__ == "__main__":
    sys.exit(main())
