"""E1-OP-4 golden baseline: snapshot _build_feature_matrix output for a small
ticker set. Re-run after the refactor and assert_frame_equal — proves the
extraction is byte-identical (no v7 training drift).

Pure feature assembly; no model/lightgbm needed. Only requires IDENTICAL data
between baseline and post-refactor runs, so partial local data is fine.

Usage: _e4_golden_baseline.py <out.parquet> <n_tickers> <data_dir>
"""

import sys
import pandas as pd

from sibyl.domains.equities.trainer import EquitiesModelTrainer, EquitiesTrainerConfig
from sibyl.domains.equities.data.store import EquityDataStore
from sibyl.domains.equities.data.universe import EquityUniverse

OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/e4_golden.parquet"
N = int(sys.argv[2]) if len(sys.argv) > 2 else 8
DATA = sys.argv[3] if len(sys.argv) > 3 else "data/equities"

store = EquityDataStore(DATA)
universe = EquityUniverse()
all_tickers = universe.get_tickers()

chosen = []
for t in all_tickers:
    if len(store.load_prices(t)) > 300:
        chosen.append(t)
    if len(chosen) >= N:
        break
print(f"GOLDEN data_dir={DATA} tickers={chosen}")
if not chosen:
    print("GOLDEN ABORT: no tickers with local price data")
    sys.exit(2)

cfg = EquitiesTrainerConfig.value_preset()
trainer = EquitiesModelTrainer(cfg)
feat_df, target = trainer._build_feature_matrix(store, universe, tickers=chosen)
print(f"GOLDEN matrix shape={feat_df.shape} target_len={len(target)}")
feat_df = feat_df.sort_index(axis=1)
if not isinstance(feat_df.index, pd.MultiIndex):
    feat_df = feat_df.reset_index(drop=True)
feat_df.to_parquet(OUT)
target.reset_index(drop=True).to_frame("target").to_parquet(
    OUT.replace(".parquet", "_target.parquet")
)
print(f"GOLDEN wrote {OUT} rows={feat_df.shape[0]} cols={feat_df.shape[1]}")
