#!/usr/bin/env python3
"""Phase B — bracket-aware crypto cohort retrain orchestration.

Two subcommands:

  prep      Build SERVE-PARITY training sequences (the same per-contract
            sequences the event-ladder serves, via build_contract_sequence) +
            P(S>K) labels, and persist them as .npz per asset. Runs on gmk where
            the OHLCV parquet lives. These feed each architecture's
            train_on_sequences step (the torch training run; see the runbook
            docs/runbooks/crypto_bracket_retrain.md).

  validate  Score the live cohort's band predictions from the flywheel's settled
            outcomes (validator_outcomes.jsonl) and print the paper→shadow
            auto-promote decision per challenger. Runs anywhere with the
            outcomes file. This is the gate that decides whether a retrain is
            even warranted, and whether a retrained candidate may promote.

Why no fused train step here: the per-architecture torch loops live in the 5
trainers; wiring them to consume pre-built sequences (train_on_sequences) is the
gmk step, and a retrain is premature until `validate` shows the current cohort
under-performs. This script delivers the novel, testable halves (parity data +
the gate); the runbook covers the torch run.
"""

from __future__ import annotations

import argparse
import logging
import sys

logger = logging.getLogger("crypto_bracket_retrain")

DEFAULT_ASSETS = ("BTC", "ETH")
DEFAULT_LOOKBACK = 60
DEFAULT_MODEL_IDS = (
    "crypto_tft_v17",
    "crypto_mamba_v17",
    "crypto_itransformer_v17",
    "crypto_kan_v17",
    "crypto_wavenet_v17",
)


def _cmd_prep(args: argparse.Namespace) -> int:
    import numpy as np

    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.crypto.data.store import CryptoDataStore
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
    from sibyl.domains.crypto.training.bracket_sequences import (
        build_training_sequences,
        label_horizon_bars,
    )

    store = CryptoDataStore(args.data_dir)
    price_service = CryptoPriceService(store, interval=args.interval)
    extractor = CryptoFeatureExtractor(interval=args.interval)
    feature_names = list(extractor.feature_names())
    horizon = label_horizon_bars(args.interval, days=args.horizon_days)

    from pathlib import Path

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    total = 0
    for asset in args.assets:
        prices = price_service.get_prices(asset, lookback_bars=args.max_bars)
        if prices is None or prices.empty:
            logger.warning("no prices for %s; skipping", asset)
            continue
        X, y, meta = build_training_sequences(
            prices=prices,
            extractor=extractor,
            feature_names=feature_names,
            asset=asset,
            lookback=args.lookback,
            horizon_bars=horizon,
            stride=args.stride,
        )
        if len(X) == 0:
            logger.warning("no sequences built for %s", asset)
            continue
        out = out_dir / f"crypto_bracket_{asset}.npz"
        np.savez_compressed(out, X=X, y=y, feature_names=np.array(feature_names, dtype=object))
        pos_rate = float(y.mean()) if len(y) else 0.0
        logger.info(
            "%s: %d sequences (%d,%d,%d), P(S>K) base rate=%.3f → %s",
            asset,
            len(X),
            X.shape[0],
            X.shape[1],
            X.shape[2],
            pos_rate,
            out,
        )
        total += len(X)
    logger.info(
        "prep complete: %d total parity sequences across %d assets", total, len(args.assets)
    )
    return 0 if total else 1


def _cmd_validate(args: argparse.Namespace) -> int:
    from sibyl.domains.crypto.training.bracket_validation import (
        decide_promotion,
        score_cohort,
    )

    # The incumbent MUST be scored too, or decide_promotion falls through to the
    # no-incumbent branch and auto-promotes every candidate — bypassing the
    # comparative gate that is the whole point.
    score_ids = list(args.model_ids)
    if args.incumbent and args.incumbent not in score_ids:
        score_ids.append(args.incumbent)
    scores = score_cohort(
        model_ids=score_ids,
        as_of=args.as_of,
        outcomes_path=args.outcomes,
        window_days=args.window_days,
    )
    incumbent = scores.get(args.incumbent) if args.incumbent else None
    logger.info("cohort scores (as_of=%s, window=%dd):", args.as_of, args.window_days)
    any_promote = False
    for model_id, sc in scores.items():
        logger.info("  %s: ic=%s n_obs=%d (%s)", model_id, sc.ic, sc.n_observations, sc.notes)
        if model_id == args.incumbent:
            continue
        decision = decide_promotion(
            sc,
            incumbent,
            min_observations=args.min_observations,
            min_ic_improvement=args.min_ic_improvement,
        )
        flag = "PROMOTE" if decision.promote else "hold"
        logger.info("    → %s: %s", flag, decision.reason)
        any_promote = any_promote or decision.promote
    logger.info("validate complete: %s", "promotions available" if any_promote else "no promotions")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prep", help="build + persist serve-parity training sequences")
    p_prep.add_argument("--data-dir", default="data/crypto")
    p_prep.add_argument("--out-dir", default="data/training")
    p_prep.add_argument("--interval", default="1h")
    p_prep.add_argument("--assets", nargs="+", default=list(DEFAULT_ASSETS))
    p_prep.add_argument("--lookback", type=int, default=DEFAULT_LOOKBACK)
    p_prep.add_argument("--horizon-days", type=float, default=1.0)
    p_prep.add_argument("--max-bars", type=int, default=5000)
    p_prep.add_argument("--stride", type=int, default=1)
    p_prep.set_defaults(func=_cmd_prep)

    p_val = sub.add_parser("validate", help="score cohort from flywheel outcomes + promote gate")
    p_val.add_argument("--outcomes", default="data/validator_outcomes.jsonl")
    p_val.add_argument(
        "--as-of", required=True, help="ISO timestamp, e.g. 2026-06-30T00:00:00+00:00"
    )
    p_val.add_argument("--model-ids", nargs="+", default=list(DEFAULT_MODEL_IDS))
    p_val.add_argument("--incumbent", default="crypto_v16b_baseline")
    p_val.add_argument("--window-days", type=int, default=30)
    p_val.add_argument("--min-observations", type=int, default=100)
    p_val.add_argument("--min-ic-improvement", type=float, default=0.005)
    p_val.set_defaults(func=_cmd_validate)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
