# P5 Research Registry — Design Document

## Overview

Expand Sibyl's research registry from 66 items (P1-P4, all complete) to 129 items by adding 63 new P5 research items across four themes: Deep Learning & Attention, Market Microstructure, LLM-Powered Signals, and Execution & Alpha Capture. Simultaneously refactor the registry from a single JSON file to per-category sub-registries with a manifest index.

## Goals

1. **Define P5 research roadmap**: 63 items, crypto-first, across 4 themes + cross-cutting
2. **Refactor registry architecture**: Single `registry.json` → per-category files under `research/categories/`
3. **Extend CLI**: `--phase` filter, `sibyl research categories` subcommand
4. **Migrate existing items**: Split 66 P1-P4 items into 13 category files

## Architecture

### File Structure

```
research/
├── index.json              # Manifest: category metadata
├── categories/
│   ├── execution.json      # 16 existing + 12 new P5
│   ├── calibration.json    # 8 existing + 1 new P5
│   ├── feature_engineering.json  # 8 existing + 3 new P5
│   ├── sizing.json         # 7 existing
│   ├── risk.json           # 7 existing
│   ├── ensemble.json       # 7 existing + 1 new P5
│   ├── drift.json          # 5 existing
│   ├── backtesting.json    # 2 existing + 1 new P5
│   ├── feature_selection.json  # 2 existing + 1 new P5
│   ├── monitoring.json     # 1 existing + 1 new P5
│   ├── portfolio.json      # 1 existing + 1 new P5
│   ├── regime.json         # 1 existing + 1 new P5
│   ├── strategy.json       # 1 existing
│   ├── deep_learning.json  # 15 new P5
│   ├── microstructure.json # 14 new P5
│   └── llm_signals.json    # 12 new P5
├── README.md
└── papers/
```

### index.json Schema

```json
{
  "categories": {
    "<category_name>": {
      "file": "categories/<category_name>.json",
      "description": "<human-readable description>"
    }
  }
}
```

Each category file keeps the existing flat `{item_id: entry_data}` format. Items retain `priority` (1-5) for phase identification.

### ResearchRegistry Class Changes

- **Constructor**: `__init__(registry_dir="research")` replaces `__init__(path="research/registry.json")`
- **Loading**: Reads `index.json`, loads all category files, merges into unified `_entries` dict
- **Saving**: Dirty-tracking per category — only rewrites files with changed items
- **Backwards compat**: Falls back to single-file `registry.json` if `index.json` absent
- **New methods**: `list_categories()`, `get_category_stats()`
- **Unchanged API**: `register()`, `get()`, `list_items()`, `update_status()`, `add_benchmark()`, `get_roadmap()`, `get_dependencies()`, `get_blocked_by()`

### CLI Changes

- `sibyl research list --phase p5` — filter by priority range (syntactic sugar)
- `sibyl research categories` — table of categories with status counts
- All other subcommands unchanged

## P5 Research Items (63 total)

### Category: `deep_learning` (15 items)

| ID | Title | Effort | EV | Paper |
|----|-------|--------|----|-------|
| patch-tst | PatchTST channel-independent time series | medium | significant | Nie et al. 2023 |
| itransformer | iTransformer: attention over features | medium | significant | Liu et al. 2024 |
| tft-v2 | TFT multi-horizon + variable selection | medium | moderate | Lim et al. 2021 |
| neural-regime-detector | LSTM encoder → soft regime assignment | medium-high | significant | Nystrup et al. 2020 |
| attention-feature-selection | Learned sparse attention for features | medium | moderate | — |
| temporal-contrastive | Contrastive learning (TS2Vec) | high | moderate | Yue et al. 2022 |
| foundation-model-finetune | Fine-tune TimesFM/Chronos | medium | significant | Das et al. 2024 |
| neural-ensemble-weighting | MLP-learned ensemble weights | medium | moderate | — |
| diffusion-forecasting | Denoising diffusion probabilistic (TimeGrad) | high | moderate | Rasul et al. 2021 |
| kan-predictor | Kolmogorov-Arnold Networks for TS | medium | moderate | Liu et al. 2024 |
| mamba-ssm | Mamba selective state space | medium | significant | Gu & Dao 2024 |
| graph-neural-market | GNN cross-asset dependency | high | significant | — |
| neural-calibration | Temperature scaling + focal loss | low | moderate | Guo et al. 2017 |
| self-supervised-pretraining | Masked autoencoder on OHLCV | high | significant | He et al. 2022 |
| wavenet-crypto | Dilated causal convolutions | medium | moderate | Oord et al. 2016 |

### Category: `microstructure` (14 items)

| ID | Title | Effort | EV | Paper |
|----|-------|--------|----|-------|
| lob-shape-features | L2 order book shape features | medium | significant | Cont et al. 2014 |
| kyle-lambda | Price impact regression | low | moderate | Kyle 1985 |
| pin-model | Probability of Informed Trading | medium | significant | Easley et al. 1996 |
| hawkes-arrival | Hawkes process order clustering | medium-high | moderate | Bacry et al. 2015 |
| trade-informativeness | Informed vs noise classification | medium | moderate | Lee & Ready 1991 |
| queue-position-model | Queue position for maker orders | medium | significant | Cont & De Larrard 2013 |
| spread-decomposition | Huang-Stoll spread components | low | moderate | Huang & Stoll 1997 |
| price-discovery-share | Hasbrouck information share | medium | significant | Hasbrouck 1995 |
| tick-imbalance-bars | Tick imbalance bars (AFML Ch.2) | low | moderate | De Prado 2018 |
| amihud-illiquidity | Amihud illiquidity ratio | low | moderate | Amihud 2002 |
| roll-spread | Roll's implied bid-ask spread | low | moderate | Roll 1984 |
| vpin-v2 | Enhanced VPIN + Bulk Volume Classification | medium | moderate | Abad & Yague 2012 |
| realized-measures | Realized kernels, bipower, jumps | medium-high | significant | Barndorff-Nielsen 2008 |
| flash-crash-detector | Extreme event microstructure detection | medium | significant | Easley et al. 2011 |

### Category: `llm_signals` (12 items)

| ID | Title | Effort | EV | Paper |
|----|-------|--------|----|-------|
| news-sentiment-llm | Fine-tuned FinBERT/FinGPT for crypto | medium | significant | Yang et al. 2023 |
| event-extraction | Structured event extraction from news | medium | significant | — |
| contract-understanding | LLM contract description parsing | medium | moderate | — |
| social-sentiment-llm | Reddit/Twitter crypto sentiment | medium | significant | — |
| fomc-minutes-analysis | FOMC transcript hawkish-dovish scoring | medium | significant | Hansen & McMahon 2016 |
| narrative-regime | LLM-detected narrative regimes | medium-high | significant | — |
| anomaly-explanation | LLM anomaly explanations | low | moderate | — |
| rag-research-assistant | RAG over crypto whitepapers | medium-high | moderate | — |
| claude-signal-v2 | Enhanced Claude-as-analyst + tools | medium | significant | — |
| embedding-similarity | Sentence embeddings for contract clustering | low | moderate | — |
| multimodal-chart | Vision model chart pattern recognition | high | moderate | — |
| onchain-llm-analysis | LLM on-chain transaction interpretation | medium-high | significant | — |

### Extended `execution` category (12 new items)

| ID | Title | Effort | EV | Paper |
|----|-------|--------|----|-------|
| almgren-chriss | Optimal execution scheduling | medium | significant | Almgren & Chriss 2001 |
| smart-order-routing | Multi-exchange venue selection | medium | significant | — |
| fill-probability | Fill probability from book state | medium | moderate | — |
| latency-aware-execution | Latency measurement + compensation | low | moderate | — |
| twap-vwap | TWAP/VWAP execution algorithms | medium | moderate | Berkowitz et al. 1988 |
| adaptive-aggression | Dynamic aggression based on edge | medium | significant | — |
| execution-ml | ML-based execution strategy selection | medium-high | significant | — |
| slippage-prediction | Pre-trade slippage prediction | medium | moderate | — |
| market-making-v2 | Avellaneda-Stoikov optimal quoting | medium-high | significant | Avellaneda & Stoikov 2008 |
| cross-exchange-latency-arb | Sub-second divergence detection | medium | significant | — |
| post-trade-tca | Automated TCA with attribution | medium | moderate | Perold 1988 |
| adverse-selection-aware-mm | Adverse selection detection in MM | medium | significant | Glosten & Milgrom 1985 |

### Cross-cutting items in existing categories (10 items)

| ID | Category | Title | Effort | EV |
|----|----------|-------|--------|----|
| multi-domain-backtest | backtesting | Portfolio-level backtest across domains | medium-high | significant |
| synthetic-data-augmentation | feature_engineering | GANs/VAEs beyond TailGAN | medium | moderate |
| online-feature-selection | feature_selection | Streaming selection with drift | medium | significant |
| causal-inference | feature_engineering | Causal discovery (PC/FCI) | high | moderate |
| model-distillation | ensemble | Distill ensemble into single model | medium | moderate |
| uncertainty-decomposition | calibration | Epistemic vs aleatoric separation | medium | significant |
| data-quality-monitoring | monitoring | Automated quality checks | low | significant |
| cross-asset-correlation-regime | regime | Dynamic correlation regimes | medium | significant |
| feature-store | feature_engineering | Centralized feature store + versioning | medium-high | moderate |
| portfolio-rebalancing | portfolio | Dynamic cross-domain rebalancing | medium | significant |

## Migration Plan

1. Create `research/categories/` directory
2. Programmatically split `registry.json` into 13 category files
3. Create `research/index.json` manifest
4. Add 3 new category files (deep_learning, microstructure, llm_signals)
5. Populate P5 items into appropriate category files
6. Update `ResearchRegistry` class for multi-file loading
7. Update CLI for `--phase` filter and `categories` subcommand
8. Update `research/README.md` for new structure
9. Remove old `registry.json` (or keep as symlink for one release)

## Decisions

- **Crypto-first**: All P5 items target crypto domain initially, generalize later
- **Per-category files**: Each category is its own JSON file (vs per-phase or per-item)
- **Backwards compat**: Registry falls back to `registry.json` if `index.json` absent
- **Priority = phase**: P5 items use `priority: 5`; no separate phase tracking field
