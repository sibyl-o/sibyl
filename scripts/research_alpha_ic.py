"""Research script: Calculate Information Coefficient (IC) for v6 features.

Analyzes the correlation between extracted features and forward returns
to identify high-alpha structural signals.
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
from sibyl.domains.equities.trainer import EquitiesModelTrainer, EquitiesTrainerConfig
from sibyl.domains.equities.data.store import EquityDataStore
from sibyl.domains.equities.data.universe import EquityUniverse

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("research")

def run_alpha_audit():
    store = EquityDataStore()
    universe = EquityUniverse()
    
    # We only need a few tickers with data to check correlations
    tickers = ["AAPL", "MSFT", "NVDA", "AMD", "META", "GOOGL", "AMZN", "TSLA"]
    valid_tickers = [t for t in tickers if store.has_data(t, "prices")]
    
    if not valid_tickers:
        print("No data found for alpha audit. Run ingestion first.")
        return

    cfg = EquitiesTrainerConfig(
        sample_frequency_days=5,
        target_horizon_days=21,
    )
    trainer = EquitiesModelTrainer(cfg)
    
    print(f"Building research matrix for {len(valid_tickers)} tickers...")
    # Use the trainer's logic to build PIT features
    df, targets = trainer._build_feature_matrix(store, universe, tickers=valid_tickers)
    
    # Combine for correlation analysis
    df["target"] = targets
    
    # Calculate Rank IC for each feature
    ic_results = []
    features = [c for c in df.columns if not c.startswith("_") and c != "target"]
    
    for feat in features:
        # Spearman correlation (Rank IC)
        corr = df[feat].corr(df["target"], method="spearman")
        if not np.isnan(corr):
            ic_results.append({"feature": feat, "rank_ic": corr})
            
    ic_df = pd.DataFrame(ic_results).sort_values("rank_ic", ascending=False)
    
    print("\n=== Top Alpha Features (Rank IC) ===")
    print(ic_df.head(20).to_string(index=False))
    
    print("\n=== Bottom Alpha Features (Rank IC) ===")
    print(ic_df.tail(10).to_string(index=False))

if __name__ == "__main__":
    run_alpha_audit()
