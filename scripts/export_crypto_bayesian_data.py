#!/usr/bin/env python3
"""Export crypto training data for the Bayesian R/Stan model.

Loads features.json from a trained XGBoost model directory to identify
the Boruta-selected features, then generates the full training DataFrame
using the crypto trainer's sample generation pipeline. Outputs a parquet
file with only the selected features + binary outcome for R/brms.

Usage:
    python scripts/export_crypto_bayesian_data.py --model-dir models/crypto_v11
    python scripts/export_crypto_bayesian_data.py --model-dir models/crypto_v14 \
        --output data/crypto/bayesian_training.parquet
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def export_bayesian_data(
    model_dir: str,
    output_path: str = "data/crypto/bayesian_training.parquet",
    data_dir: str = "data/crypto",
) -> None:
    """Export crypto features + outcome for Bayesian training.

    Uses the CryptoModelTrainer's sample generation pipeline to build
    the full feature DataFrame, then filters to Boruta-selected features.
    """
    model_path = Path(model_dir)
    features_path = model_path / "features.json"

    if not features_path.exists():
        raise FileNotFoundError(
            f"features.json not found at {features_path}. "
            "Train the XGBoost model first to generate the feature list."
        )

    selected_features: list[str] = json.loads(features_path.read_text())
    print(f"Loaded {len(selected_features)} Boruta-selected features from {features_path}")

    # Use the trainer's sample generation pipeline
    from sibyl.domains.crypto.trainer import CryptoModelTrainer

    trainer = CryptoModelTrainer(
        data_dir=data_dir,
        output_dir=str(model_path),
    )

    print("Generating labeled training samples (this may take a few minutes)...")
    samples_df = trainer._generate_labeled_samples(
        assets=["BTC", "ETH"],
        strike_pcts=[1.0],
        expiry_days=[1],
    )

    if samples_df.empty:
        raise RuntimeError(
            "No samples generated. Check that BTC_1d.parquet and ETH_1d.parquet "
            f"exist in {data_dir}/"
        )

    print(f"Generated {len(samples_df)} samples with {len(samples_df.columns)} columns")

    # Filter to selected features that exist in the DataFrame
    available = [f for f in selected_features if f in samples_df.columns]
    missing = set(selected_features) - set(available)

    if missing:
        print(
            f"Warning: {len(missing)} features not in DataFrame (likely supplementary): "
            f"{sorted(missing)[:5]}{'...' if len(missing) > 5 else ''}"
        )

    # Build output DataFrame: selected features + outcome
    if "label" in samples_df.columns:
        output_df = samples_df[available + ["label"]].copy()
        output_df = output_df.rename(columns={"label": "outcome"})
    elif "outcome" in samples_df.columns:
        output_df = samples_df[available + ["outcome"]].copy()
    else:
        raise RuntimeError("Neither 'label' nor 'outcome' column found in samples")

    # Drop rows with all-NaN features (common for early rows without lookback)
    n_before = len(output_df)
    output_df = output_df.dropna(subset=available, how="all")
    n_after = len(output_df)
    if n_before > n_after:
        print(f"Dropped {n_before - n_after} rows with all-NaN features")

    # Save
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    output_df.to_parquet(out, index=False)

    print(f"\nExported to {out}")
    print(f"  Rows: {len(output_df)}")
    print(f"  Features: {len(available)} (of {len(selected_features)} selected)")
    print(f"  Outcome distribution: {output_df['outcome'].value_counts().to_dict()}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Export crypto data for Bayesian training")
    parser.add_argument(
        "--model-dir",
        required=True,
        help="Path to trained XGBoost model directory (must contain features.json)",
    )
    parser.add_argument(
        "--output",
        default="data/crypto/bayesian_training.parquet",
        help="Output parquet path",
    )
    parser.add_argument(
        "--data-dir",
        default="data/crypto",
        help="Crypto data directory with BTC_1d.parquet etc.",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)
    export_bayesian_data(
        model_dir=args.model_dir,
        output_path=args.output,
        data_dir=args.data_dir,
    )


if __name__ == "__main__":
    main()
