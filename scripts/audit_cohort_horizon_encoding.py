"""Audit whether the cohort's training features encode the label horizon.

If the 1d/7d/30d label horizons are mixed into one BCE target and NO
feature tells the model which horizon a row belongs to, the loss-optimal
output is the pooled base rate (~0.5) — the panel's leading root-cause
hypothesis for the collapse. This script decides it empirically.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass

import pandas as pd

TENOR_CANDIDATES = ("tte_days", "days_to_deribit_expiry", "days_to_btc_futures_expiry")


@dataclass(frozen=True)
class HorizonEncodingReport:
    has_tenor_feature: bool
    tenor_feature_names: list[str]
    tenor_varies_with_label_horizon: bool | None
    note: str


def horizon_encoded(sample_df: pd.DataFrame, feature_cols: list[str]) -> HorizonEncodingReport:
    present = [c for c in TENOR_CANDIDATES if c in feature_cols and c in sample_df.columns]
    if "expiry_days" not in sample_df.columns:
        return HorizonEncodingReport(
            bool(present),
            present,
            None,
            "sample_df has no 'expiry_days' column to group on; cannot decide.",
        )
    if not present:
        return HorizonEncodingReport(
            False,
            [],
            False,
            "NO tenor feature in feature_cols — model cannot distinguish horizons; "
            "mixed-horizon label collapses to the pooled base rate.",
        )
    varies = False
    for c in present:
        means = sample_df.groupby("expiry_days")[c].mean()
        if means.nunique() > 1 and float(means.std()) > 1e-6:
            varies = True
            break
    return HorizonEncodingReport(
        True,
        present,
        varies,
        "tenor feature tracks label horizon"
        if varies
        else "tenor feature present but does NOT vary with label horizon — effectively hidden",
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--samples-cache",
        required=True,
        help="parquet produced by scripts/train_crypto_v17_cohort.py --samples-cache",
    )
    args = ap.parse_args()
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

    df = pd.read_parquet(args.samples_cache)
    feature_cols = [c for c in CryptoFeatureExtractor().feature_names() if c in df.columns]
    rep = horizon_encoded(df, feature_cols)
    print(rep)


if __name__ == "__main__":
    main()
