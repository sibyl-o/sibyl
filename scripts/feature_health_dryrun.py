#!/usr/bin/env python3
"""C2 dry-run: would the equities FeatureHealth gate BLOCK live signals?

Read-only. Loads the latest equities feature cross-section from the training
panel parquet (the actual feature matrix at current data) and runs each
ticker's newest row through a FeatureHealthChecker built with the equities
feature groups. Reports per-ticker block/pass + reasons, so we know whether
flipping enforce_feature_health=true is safe BEFORE doing it.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

from sibyl.domains.equities.plugin import EquitiesDomainPlugin
from sibyl.risk.feature_health import FeatureHealthChecker

PANEL = Path("data/equities/training_panel.parquet")


def main() -> int:
    if not PANEL.exists():
        print(f"no panel at {PANEL}")
        return 2
    df = pd.read_parquet(PANEL)
    # newest row per ticker
    tcol = "ticker" if "ticker" in df.columns else df.columns[0]
    dcol = next((c for c in ("date", "as_of", "asof_date") if c in df.columns), None)
    if dcol:
        df = df.sort_values(dcol).groupby(tcol, as_index=False).tail(1)
    feature_cols = [c for c in df.columns if c not in (tcol, dcol, "target", "y", "label")]

    checker = FeatureHealthChecker(feature_groups=EquitiesDomainPlugin().get_feature_groups())
    cfg = checker.config
    crit = [g for g, d in checker._feature_groups.items() if d.get("critical")]
    print(
        f"gate: min_total={cfg.min_total_features} "
        f"max_zero_ratio={cfg.max_zero_ratio} critical={crit}"
    )
    print(f"panel: {len(df)} tickers x {len(feature_cols)} features")

    blocked = 0
    reasons: list[str] = []
    for _, row in df.iterrows():
        feats = {c: (float(row[c]) if pd.notna(row[c]) else 0.0) for c in feature_cols}
        res = checker.check_features(feats)
        if not res.healthy:
            blocked += 1
            if len(reasons) < 6:
                reasons.append(f"{row[tcol]}: {res.issues[:2]}")

    print(f"\nRESULT: blocked {blocked}/{len(df)}")
    for r in reasons:
        print(f"  - {r}")
    return 1 if blocked else 0


if __name__ == "__main__":
    sys.exit(main())
