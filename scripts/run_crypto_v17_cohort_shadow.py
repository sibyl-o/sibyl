"""CLI entrypoint for the v17 cohort shadow daemon.

Phase 3b of the v17 cohort training plan
(``.serena/memories/plans/2026-05-17_v17-cohort-training.md``).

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
    from sibyl.domains.crypto.cohort_shadow_daemon import (
        CohortShadowConfig,
        CohortShadowDaemon,
    )
    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.crypto.data.store import CryptoDataStore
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

    # Eager-load all five predictors at startup. Any failure here
    # crashes the daemon immediately rather than mid-cycle — matches
    # how the production CryptoPredictionModel loads its experts.
    predictors = [
        SingleExpertPredictor(
            model_id=entry["model_id"],
            models_root=config.models_root,
            architecture=entry["architecture"],
        )
        for entry in config.predictors
    ]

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
