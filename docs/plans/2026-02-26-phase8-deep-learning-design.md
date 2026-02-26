# Phase 8: Deep Learning — Design Document

**Date**: 2026-02-26
**Decision Gate**: v10 AUC +0.0045 < 0.01 threshold → additional features have diminishing returns, architecture changes should unlock more.

## Context

Crypto v10 trained with 118 features (Phase 1-6), 32 survived Boruta, AUC 0.883 (+0.0045 vs v9). The marginal feature ROI is exhausted — the same core ~30 features dominate regardless of how many we add. Phase 8 shifts from feature engineering to architectural diversity.

## Deliverables

### 1. ChronosLiteModel — Foundation Model Expert

**What**: A small tokenized-OHLCV Transformer trained from scratch on crypto price data, registered as the 6th DirichletStacker expert.

**Why not full Chronos/TimesFM?**: CPU-only training (Framework 13 AMD), no HuggingFace dependency bloat, Chronos is a forecasting model not a classifier, and existing DL models (TFT 500K, Mamba 400K, PatchTST 300K) prove small self-contained models work.

**Architecture**:
```
Input: (batch, 64, 5) — 64 timesteps × 5 OHLCV return channels
Tokenizer: Linear(5, 64) → sinusoidal positional encoding
Encoder: TransformerEncoder(2 layers, d_model=64, nhead=4, dim_ff=128)
Head: mean-pool → Linear(64, 1) → sigmoid
Output: P(contract settles YES) ∈ [0, 1]
Params: ~100K
```

**Design choices**:
- **Tokenized returns** (not raw prices): stationarity, no look-ahead bias
- **5 channels** (open/high/low/close/volume returns): richer than TFT's single-feature input
- **64-step window**: ~2.5 days at 1h bars, captures intraday structure
- **Small d_model=64**: CPU-friendly, matches PatchTST/Mamba scale

**Integration**:
- DirichletStacker expert key: `"chronos_lite"`
- Trainer: `--chronos` CLI flag, `use_chronos=True` in CryptoModelTrainer
- Sliding window data: reuse CryptoDataStore.load_ohlcv() with windowing
- Save/load: `chronos_lite.pt` in model directory

### 2. NeuralRegimeDetector — LSTM Soft Assignment

**What**: A 2-layer LSTM that outputs soft regime probabilities (bull/neutral/bear), trained via knowledge distillation from existing HMM labels.

**Why replace HMM?**: HMM assumes Markov property (regime depends only on current state), missing temporal dependencies. LSTM can learn multi-step patterns like "volatility clustering precedes regime shift" that HMM structurally cannot capture.

**Architecture**:
```
Input: (batch, seq_len, 3) — [log_returns, rolling_7d_vol, log_volume]
Encoder: LSTM(input_size=3, hidden_size=32, num_layers=2, dropout=0.1)
Head: Linear(32, 3) → softmax
Output: {regime: int, bull_prob: float, neutral_prob: float, bear_prob: float}
Params: ~15K
```

**Training strategy**: Knowledge distillation
1. Run HMM on full training set → generate (returns, vol, volume, hmm_label) pairs
2. Train LSTM with cross-entropy loss against HMM labels
3. Advantage: LSTM learns to approximate HMM but with richer temporal context
4. Soft probabilities enable smoother regime transitions than HMM's Viterbi decoding

**Integration**:
- Config flag: `use_neural_regime=True` in CryptoFeatureExtractor
- **Does NOT replace HMM** — runs alongside, exposed as config choice
- Same output interface: `detect_regime(returns, vol, volume) → RegimeResult`
- Trainer: `--neural-regime` CLI flag
- Save/load: `neural_regime.pt` in model directory

## Files

| File | Purpose | LOC |
|------|---------|-----|
| `src/sibyl/domains/crypto/chronos_lite.py` | ChronosLiteModel + ChronosLiteTrainer | ~250 |
| `src/sibyl/learning/neural_regime.py` | NeuralRegimeDetector + NeuralRegimeTrainer | ~200 |
| `tests/unit/domains/crypto/test_chronos_lite.py` | ChronosLite tests | ~300 |
| `tests/unit/learning/test_neural_regime.py` | NeuralRegime tests | ~250 |

## What We're NOT Building

- No HuggingFace model downloads or LoRA finetuning
- No GPU-specific code paths (CPU-only, matches existing DL models)
- No HMM removal (keep both, config flag selects)
- No attention-feature-selection, iTransformer, or self-supervised pretraining (separate registry items)
- No regime-specific DL model variants (TFT_bull, etc.)

## Success Criteria

1. Both models train in <10min on CPU
2. ChronosLite produces calibrated probabilities (Brier < 0.20)
3. NeuralRegime achieves >80% agreement with HMM labels
4. Ensemble AUC with ChronosLite as 6th expert ≥ v10 baseline (0.883)
5. ~60-80 new tests, all passing
6. Registry items updated: foundation-model-finetune → implemented, neural-regime-detector → implemented
