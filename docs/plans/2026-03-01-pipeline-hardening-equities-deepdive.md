# Pipeline Hardening + Equities Deep-Dive Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Train equities v1 (first model), retrain economics v3 with fixed macro pipeline, deep-dive into results, launch paper trading.

**Architecture:** Parallel background training (equities XGBoost + economics Bayesian R/Stan) while validating the macro pipeline fix in the live prediction path. Post-training: analyze results, register models, launch paper trading.

**Tech Stack:** XGBoost (equities), R/Stan/cmdstanr (economics Bayesian), parquet data store, MacroDataProvider (shared FRED reader), Typer CLI.

---

### Task 1: Commit Macro Pipeline Fix

**Files:**
- All 23 modified files from the macro pipeline work (see `git diff --stat`)

**Step 1: Stage and commit**

```bash
git add src/sibyl/domains/equities/extractor.py \
        src/sibyl/domains/equities/model.py \
        src/sibyl/domains/equities/plugin.py \
        src/sibyl/domains/equities/trainer.py \
        tests/unit/domains/equities/test_extractor.py \
        tests/unit/domains/equities/test_model.py \
        tests/unit/domains/equities/test_plugin.py \
        tests/unit/domains/equities/test_trainer.py
git commit -m "Fix equities macro pipeline: +8 FRED features (123→131), Bayesian 6→12"
```

**Step 2: Stage and commit doc updates separately**

```bash
git add docs/ README.md CLAUDE.md deploy/README.md models/README.md \
        src/sibyl/domains/economics/README.md \
        src/sibyl/domains/shared/README.md \
        tests/README.md .serena/project.yml
git commit -m "Update docs and feature counts for macro pipeline fix"
```

**Step 3: Verify clean working tree**

```bash
git status
```

Expected: Only untracked files (`.venv`, `reports/`, `data/` changes, etc.)

---

### Task 2: Pre-flight Data Audit

**Purpose:** Verify equities data is sufficient for training before kicking off the ~50 min job.

**Step 1: Count tickers with enough price history**

```bash
uv run python -c "
import os
import pyarrow.parquet as pq

prices_dir = 'data/equities/prices'
files = [f for f in os.listdir(prices_dir) if f.endswith('.parquet')]
print(f'Total price files: {len(files)}')

sufficient = 0
insufficient = []
for f in sorted(files):
    df = pq.read_table(os.path.join(prices_dir, f)).to_pandas()
    if len(df) >= 100:
        sufficient += 1
    else:
        insufficient.append((f.replace('.parquet',''), len(df)))

print(f'Tickers with ≥100 rows: {sufficient}/{len(files)}')
if insufficient:
    print(f'Insufficient ({len(insufficient)}):')
    for t, n in insufficient[:10]:
        print(f'  {t}: {n} rows')
"
```

Expected: ~300+ tickers with ≥100 rows. If < 50 tickers, training will fail (min_samples=1000 across all tickers).

**Step 2: Dry-run extractor on one ticker with real FRED data**

```bash
uv run python -c "
from sibyl.domains.equities.extractor import EquitiesFeatureExtractor
from sibyl.domains.equities.data.store import EquityDataStore
from sibyl.domains.shared.macro_provider import MacroDataProvider
from datetime import UTC, datetime
import math

store = EquityDataStore(data_dir='data/equities')
prices = store.load_prices('AAPL')
print(f'AAPL prices: {len(prices)} rows')

provider = MacroDataProvider(data_dir='data/crypto')
fred = provider.load()
print(f'FRED series: {len(fred)}')

ext = EquitiesFeatureExtractor()
features = ext.extract(prices=prices, macro=fred, as_of=datetime.now(UTC))
non_nan = {k: v for k, v in features.items() if not (isinstance(v, float) and math.isnan(v))}
print(f'Non-NaN features: {len(non_nan)}/{len(features)}')

macro_features = {k: round(v, 4) for k, v in non_nan.items() if k.startswith('macro_') or k.startswith('sector_')}
print(f'Macro/sector features with values: {len(macro_features)}')
for k, v in sorted(macro_features.items()):
    print(f'  {k}: {v}')
"
```

Expected: 131 total features, ~14+ non-NaN macro features (matching our earlier verification).

---

### Task 3: Launch Equities Training (Background)

**Files:**
- Output: `models/equities_v1/` (model.json, feature_names.json, feature_importance.json, metadata.json, venn_abers.json, beta_cal.json)

**Step 1: Start equities training in background**

```bash
uv run sibyl train equities --output models/equities_v1 2>&1 | tee /tmp/equities_train.log
```

This runs the 8-step pipeline:
1. Load data from parquet store (318 tickers)
2. Build feature matrix (131 features × ~160K samples)
3. Temporal train/val/test split
4. Exponential sample weights (180-day halflife)
5. Feature selection (Boruta disabled by default — use `--boruta` if wanted)
6. XGBoost training (500 estimators, early stopping)
7. VennAbers + beta calibration
8. Evaluation + save artifacts

Runtime: ~30-50 minutes depending on sample count.

**Step 2: Monitor progress**

```bash
tail -f /tmp/equities_train.log
```

---

### Task 4: Launch Economics v3 Retraining (Background, Parallel)

**Files:**
- Script: `src/sibyl/domains/economics/bayesian/train_economics_v3.R`
- Output: `models/economics_bayesian_v3/bayesian/` (posterior.json, metadata.json)

**Step 1: Start economics Bayesian v3 training in background**

```bash
cd /home/dro/rice/sibyl && Rscript src/sibyl/domains/economics/bayesian/train_economics_v3.R \
    --output models/economics_bayesian_v3/bayesian 2>&1 | tee /tmp/econ_v3_train.log
```

This runs:
1. Load FRED parquet data (17 series)
2. Weekly downsample (2159→~310 rows)
3. Standardize features
4. MCMC sampling (4 chains, 1500 warmup + 1500 sampling, treedepth=14, adapt_delta=0.97)
5. Export posterior (un-standardized coefficients, transition matrix, sigma)

Runtime: ~30-45 minutes.

**Step 2: Monitor progress**

```bash
tail -f /tmp/econ_v3_train.log
```

---

### Task 5: Validate Paper Configs (While Training Runs)

**Files:**
- Read: `configs/paper_equities.toml`, `configs/paper_economics.toml`, `configs/paper_crypto.toml`

**Step 1: Validate all three configs parse correctly**

```bash
uv run python -c "
from sibyl.config.schema import SibylConfig

for name in ['paper_equities', 'paper_economics', 'paper_crypto']:
    path = f'configs/{name}.toml'
    try:
        cfg = SibylConfig.from_toml(path)
        print(f'✓ {name}: parsed OK (bankroll={cfg.risk.bankroll_cents}c, mode={cfg.trader.mode})')
    except Exception as e:
        print(f'✗ {name}: FAILED — {e}')
"
```

Expected: All 3 parse without error.

**Step 2: Verify equities plugin prediction context with dual macro keys**

```bash
uv run python -c "
from sibyl.domains.equities.plugin import EquitiesDomainPlugin
from sibyl.domains.base import ContractMetadata
import pandas as pd

plugin = EquitiesDomainPlugin(config={'data_dir': 'data/equities'})
meta = ContractMetadata(
    domain='equities', contract_type='outperformance',
    raw_id='AAPL', extra={'ticker': 'AAPL'},
)
ctx = plugin.get_prediction_context(meta)

print(f'Context keys: {sorted(ctx.keys())}')
print()

# Verify macro is DataFrames (for XGBoost)
if 'macro' in ctx:
    sample_key = list(ctx['macro'].keys())[0]
    print(f'✓ macro: dict of {len(ctx[\"macro\"])} DataFrames (sample: {sample_key} → {type(ctx[\"macro\"][sample_key]).__name__})')
else:
    print('✗ macro: MISSING')

# Verify macro_bayesian is flat dict (for Bayesian expert)
if 'macro_bayesian' in ctx:
    print(f'✓ macro_bayesian: {len(ctx[\"macro_bayesian\"])} features')
    for k, v in sorted(ctx['macro_bayesian'].items()):
        print(f'    {k}: {round(v, 4)}')
else:
    print('✗ macro_bayesian: MISSING')

# Verify as_of is present
if 'as_of' in ctx:
    print(f'✓ as_of: {ctx[\"as_of\"]}')
else:
    print('✗ as_of: MISSING')
"
```

Expected: `macro` contains DataFrames, `macro_bayesian` contains ~11 float features, `as_of` is present.

**Step 3: Verify economics extractor sees the 8 new FRED features**

```bash
uv run python -c "
from sibyl.domains.economics.extractor import EconomicsFeatureExtractor
e = EconomicsFeatureExtractor()
names = e.feature_names()
print(f'Economics features: {len(names)}')
# Check if any of the new FRED series are used
new_fred = ['T10YIE', 'DFF', 'ICSA']
for series in new_fred:
    matching = [n for n in names if series.lower() in n.lower()]
    if matching:
        print(f'  {series}: {matching}')
    else:
        print(f'  {series}: not directly used (OK — economics uses its own FRED subset)')
"
```

Expected: Economics extractor has 57 features. The 8 new FRED features are equities-specific; economics may not use them directly (that's fine — they share the MacroDataProvider but extract different features).

---

### Task 6: Equities Results Deep-Dive (After Training Completes)

**Step 1: Check training output**

```bash
cat /tmp/equities_train.log | tail -30
ls -la models/equities_v1/
```

Expected: 6 artifact files (model.json, feature_names.json, feature_importance.json, metadata.json, venn_abers.json, beta_cal.json).

**Step 2: Analyze metrics**

```bash
uv run python -c "
import json
from pathlib import Path

meta = json.loads(Path('models/equities_v1/metadata.json').read_text())
print('=== Equities v1 Training Results ===')
for k, v in meta.items():
    if isinstance(v, float):
        print(f'  {k}: {v:.4f}')
    elif isinstance(v, int):
        print(f'  {k}: {v}')
    elif isinstance(v, str):
        print(f'  {k}: {v}')
"
```

Key thresholds:
- AUC > 0.55 = baseline acceptable for v1
- AUC > 0.60 = good
- AUC > 0.65 = strong (comparable to NHL v1)
- Brier < 0.25 = well-calibrated

**Step 3: Feature importance analysis**

```bash
uv run python -c "
import json
from pathlib import Path

importance = json.loads(Path('models/equities_v1/feature_importance.json').read_text())
features = json.loads(Path('models/equities_v1/feature_names.json').read_text())

print(f'Total features in model: {len(features)}')
print()

# Sort by importance
ranked = sorted(importance.items(), key=lambda x: x[1], reverse=True)
print('=== Top 20 Features ===')
for name, imp in ranked[:20]:
    bar = '█' * int(imp * 200)
    print(f'  {name:40s} {imp:.4f} {bar}')

print()
# Macro feature analysis
macro_features = [(n, i) for n, i in ranked if n.startswith('macro_') or n.startswith('sector_')]
print(f'=== Macro/Sector Features ({len(macro_features)} survived) ===')
for name, imp in macro_features:
    bar = '█' * int(imp * 200)
    print(f'  {name:40s} {imp:.4f} {bar}')

# New FRED features specifically
new_fred = ['macro_real_rate', 'macro_breakeven_10y', 'macro_breakeven_change',
            'macro_fed_funds', 'macro_rate_momentum', 'macro_hy_spread',
            'macro_icsa_4wk_avg', 'macro_icsa_change']
print()
print('=== New FRED Features (from this fix) ===')
for name in new_fred:
    imp = importance.get(name, 0.0)
    status = '✓ in model' if name in features else '✗ pruned'
    print(f'  {name:40s} {imp:.4f} {status}')

# Feature group breakdown
groups = {
    'technical': [n for n in features if any(n.startswith(p) for p in ['sma_','rsi_','macd_','bb_','ret_','vol_'])],
    'fundamental': [n for n in features if any(n.startswith(p) for p in ['pe_','pb_','ps_','ev_','roe','roa','margin','revenue_','earnings_','debt_','fcf_'])],
    'macro_sector': [n for n in features if n.startswith('macro_') or n.startswith('sector_')],
    'llm': [n for n in features if n.startswith('llm_')],
    'insider': [n for n in features if n.startswith('insider_')],
    'alternative': [n for n in features if any(n.startswith(p) for p in ['news_','institutional_','short_','options_','congress_'])],
    'cross_domain': [n for n in features if n.startswith('xd_') or n.startswith('cross_')],
}
print()
print('=== Feature Group Breakdown ===')
for group, feats in groups.items():
    total_imp = sum(importance.get(f, 0) for f in feats)
    print(f'  {group:20s}: {len(feats):3d} features, total importance {total_imp:.4f}')
"
```

**Step 4: If AUC < 0.55 — investigate**

If AUC is poor, check:
1. Were macro features all NaN? (Check feature_importance — if all macro features have 0 importance, they were NaN during training)
2. How many samples were used? (Check metadata.json for n_train, n_test)
3. Was there enough temporal variation? (30-day horizon needs at least 6 months of data per ticker)

---

### Task 7: Economics v3 Results Analysis (After Training Completes)

**Step 1: Check training output**

```bash
cat /tmp/econ_v3_train.log | tail -30
ls -la models/economics_bayesian_v3/bayesian/
```

Expected: posterior.json, metadata.json.

**Step 2: Analyze convergence**

```bash
uv run python -c "
import json
from pathlib import Path

meta = json.loads(Path('models/economics_bayesian_v3/bayesian/metadata.json').read_text())
print('=== Economics Bayesian v3 Results ===')
print(f'  Rhat max:      {meta.get(\"rhat_max\", \"?\"):.4f}')
print(f'  ESS min:       {meta.get(\"ess_min\", \"?\")}')
print(f'  Divergences:   {meta.get(\"divergences\", \"?\")}')
print(f'  Treedepth max: {meta.get(\"treedepth_max_pct\", \"?\")}')
"
```

Thresholds:
- Rhat < 1.01 = converged
- ESS > 400 = adequate (>1000 = good)
- Divergences = 0 = no pathologies
- Treedepth hits < 10% = not hitting NUTS ceiling

**Step 3: Compare v3 vs v2**

```bash
uv run python -c "
import json
from pathlib import Path

for version in ['v2', 'v3']:
    path = Path(f'models/economics_bayesian_{version}/bayesian/metadata.json')
    if path.exists():
        meta = json.loads(path.read_text())
        print(f'=== Economics Bayesian {version} ===')
        print(f'  Rhat:  {meta.get(\"rhat_max\", \"?\"):.4f}')
        print(f'  ESS:   {meta.get(\"ess_min\", \"?\")}')
        print(f'  Div:   {meta.get(\"divergences\", 0)}')
    else:
        print(f'=== Economics Bayesian {version}: not found ===')
"
```

---

### Task 8: Register Models & Launch Paper Trading

**Step 1: Verify models are auto-registered**

The CLI's `_auto_register_model()` runs after training. Verify:

```bash
uv run python -c "
from sibyl.models.registry import ModelRegistry
r = ModelRegistry.from_json('models/registry.json')
for entry in r.list_all():
    if 'equities' in entry.model_id or 'economics' in entry.model_id:
        print(f'{entry.model_id}: {entry.status} (domain={entry.domain})')
"
```

If equities_v1 is not registered (e.g., trained via Python directly instead of CLI), register manually:

```bash
uv run sibyl model scan
```

**Step 2: Smoke test equities prediction**

```bash
uv run python -c "
from sibyl.domains.equities.model import EquitiesPredictionModel
from sibyl.domains.base import ContractMetadata

model = EquitiesPredictionModel(model_dir='models/equities_v1')
model.load()
print(f'Loaded: {model.is_loaded}')
print(f'Features: {len(model._feature_names)}')

meta = ContractMetadata(
    domain='equities', contract_type='outperformance',
    raw_id='AAPL', extra={'ticker': 'AAPL'},
)
# Predict without context — should return 0.5 (no features available)
prob = model.predict('AAPL', meta)
print(f'Predict (no context): {prob}')

# Predict with minimal context
result = model.predict_full('AAPL', meta)
print(f'Predict full (no context): prob={result[\"probability\"]}, conf={result[\"confidence\"]}')
"
```

**Step 3: Update economics paper config to use v3 (if improved)**

If v3 convergence is better than v2, update `configs/paper_economics.toml`:

```bash
# Check current model_dir setting
grep bayesian configs/paper_economics.toml
```

If it points to v2, update to v3. If it already points to v3 (or a generic path), no change needed.

**Step 4: Commit training results and any config changes**

```bash
git add models/equities_v1/ docs/plans/
git commit -m "Train equities v1, update plans"
```

Note: Large model artifacts may be in .gitignore. Check before committing.

---

### Task 9: Update Memory & Docs

**Files:**
- Modify: `~/.claude/projects/-home-dro-rice-sibyl/memory/MEMORY.md`
- Modify: `CLAUDE.md` (stats section — equities features 123→131, test counts)

**Step 1: Update MEMORY.md Active Context**

Update the "Active Context" section with:
- Session: Pipeline Hardening + Equities v1 Training
- What was done: Macro pipeline fix committed, equities v1 trained (metrics), economics v3 retrained
- Next up: Analyze equities paper trading results, iterate on model if needed

**Step 2: Update CLAUDE.md stats**

- Equities features: 123→131
- Add equities v1 model to trained models list
- Update test count if changed

---

## Verification Checklist

```bash
# 1. All equities tests pass
uv run pytest tests/unit/domains/equities/ -q -o "addopts="

# 2. Feature count = 131
uv run python -c "from sibyl.domains.equities.extractor import EquitiesFeatureExtractor; print(len(EquitiesFeatureExtractor().feature_names()))"

# 3. Equities model exists and loads
uv run python -c "
from sibyl.domains.equities.model import EquitiesPredictionModel
m = EquitiesPredictionModel(model_dir='models/equities_v1')
m.load()
print(f'Loaded: {m.is_loaded}, features: {len(m._feature_names)}')"

# 4. Economics v3 posterior exists
ls models/economics_bayesian_v3/bayesian/posterior.json

# 5. Paper configs parse
uv run python -c "
from sibyl.config.schema import SibylConfig
for c in ['paper_equities','paper_economics','paper_crypto']:
    SibylConfig.from_toml(f'configs/{c}.toml')
    print(f'✓ {c}')
"
```
