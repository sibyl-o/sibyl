# L3: Model Architecture Upgrades — Design Document

## Goal

Add 2 new DirichletStacker DL experts (PatchTST, Mamba) and 1 calibration module (Uncertainty Decomposition) to diversify the crypto ensemble and enable smarter Kelly sizing.

## Scope

3 registry items from the L3 roadmap:
- `patch-tst` (deep_learning) — PatchTST channel-independent time series transformer
- `mamba-ssm` (deep_learning) — Mamba selective state-space model
- `uncertainty-decomposition` (calibration) — Epistemic vs aleatoric uncertainty separation

**Dropped**: `tft-v2` — modifying working code for marginal gain; existing TFT already serves as expert #5.

## Architecture

### Expert Integration Surface

All DL experts follow the established TFT pattern:

```
Input:  (batch, lookback=30, features=97) np.ndarray
Output: (batch,) np.ndarray or scalar float

Required methods:
  predict_proba(X_seq: np.ndarray) → np.ndarray | float
  predict_single(feature_sequence: np.ndarray) → float
  save(path: str) → None
  load(path: str) → cls  (classmethod)

Torch pattern:
  try: import torch, torch.nn
  except: torch = None
  _check_torch() guard on __init__, predict_proba, save, load
```

### Task 1: PatchTST Expert

**Paper**: Nie et al. (2023) "A Time Series is Worth 64 Words"

**Core idea**: Divide each feature channel into patches (subsequences), embed patches as tokens, run through standard transformer encoder. Channel-independent: each feature dimension gets its own transformer path, then outputs are concatenated.

**Architecture**:
```
Input (B, L=30, F=97)
  → Patch: reshape to (B*F, L/P, P) where P=patch_size
  → Linear embed: (B*F, N_patches, d_model)
  → Positional encoding (learnable)
  → TransformerEncoder (n_layers, n_heads, d_model, feedforward_dim)
  → Mean pool over patches: (B*F, d_model)
  → Reshape to (B, F*d_model)
  → Output head: Linear(F*d_model, 1) → Sigmoid
```

**Key design decisions**:
- `patch_size=6` (30/6=5 patches per channel, captures ~6h patterns at 1h interval)
- `d_model=32` (small — we have 97 channels × 5 patches = 485 tokens total)
- `n_layers=3`, `n_heads=4`, `feedforward_dim=64`
- Channel-independent: each feature dim processed independently (parameter sharing)
- ~200K parameters (smaller than TFT's 500K)
- Padding: if `lookback % patch_size != 0`, zero-pad to next multiple

**File**: `src/sibyl/domains/crypto/patch_tst_model.py`
**Test**: `tests/unit/domains/crypto/test_patch_tst_model.py`

### Task 2: Mamba Expert

**Paper**: Gu & Dao (2024) "Mamba: Linear-Time Sequence Modeling with Selective State Spaces"

**Core idea**: Selective state-space model — like an RNN but with input-dependent state transitions. Linear time complexity O(n) vs transformer's O(n²). The selectivity mechanism lets the model decide what to remember/forget from the input sequence.

**Architecture** (simplified, CPU-friendly):
```
Input (B, L=30, F=97)
  → Linear project: (B, L, d_model)
  → N × MambaBlock:
      Conv1d(d_model, d_inner, kernel=4)  — local context
      → SiLU activation
      → SSM scan (Δ, A, B, C matrices — input-dependent)
      → Output gate: elementwise multiply
      → Linear project back to d_model
  → Mean pool over sequence: (B, d_model)
  → Output head: Linear → Sigmoid
```

**Key design decisions**:
- `d_model=64`, `d_inner=128` (2× expansion), `d_state=16` (SSM hidden state)
- `n_layers=4`, `conv_kernel=4`
- **Simplified SSM scan**: Pure PyTorch sequential scan (not the hardware-aware CUDA kernel from the paper). This is ~10× slower than the CUDA version but works on CPU and is much simpler to implement. For our lookback=30, the O(n) vs O(n²) difference is negligible.
- `dt_rank=ceil(d_model/16)` — rank of Δ projection
- ~300K parameters
- No `mamba-ssm` pip package dependency (pure PyTorch reimplementation)

**File**: `src/sibyl/domains/crypto/mamba_model.py`
**Test**: `tests/unit/domains/crypto/test_mamba_model.py`

### Task 3: Uncertainty Decomposition

**Approach**: Ensemble disagreement method (no new training, uses existing DirichletStacker experts).

```
Given K expert predictions p₁, ..., pₖ for a contract:

Aleatoric uncertainty (irreducible noise):
  û_a = mean(pₖ × (1 - pₖ))    # average predictive variance

Epistemic uncertainty (model disagreement):
  p̄ = mean(pₖ)                 # ensemble mean
  û_e = mean((pₖ - p̄)²)        # inter-expert variance

Total uncertainty:
  û_t = û_a + û_e               # law of total variance

Sizing adjustment:
  If û_e is high → model doesn't know → reduce Kelly fraction
  If û_a is high but û_e is low → hard problem but models agree → maintain sizing
  kelly_scale = max(min_scale, 1.0 - epistemic_weight × û_e / û_t)
```

**Key design decisions**:
- Works with any number of experts (≥2 for meaningful epistemic)
- No torch dependency — pure numpy
- Integrates into DirectionalStrategy as an optional sizing modifier
- `epistemic_weight=2.0` default (epistemic uncertainty penalized 2× vs aleatoric)
- `min_scale=0.3` (never reduce Kelly by more than 70%)
- Returns `UncertaintyEstimate` frozen dataclass

**File**: `src/sibyl/learning/uncertainty_decomposition.py`
**Test**: `tests/unit/learning/test_uncertainty_decomposition.py`

### Task 4: Registry Updates

Update `research/categories/deep_learning.json` and `research/categories/calibration.json`:
- `patch-tst`: proposed → implemented (L3)
- `mamba-ssm`: proposed → implemented (L3)
- `uncertainty-decomposition`: proposed → implemented (L3)

## Patterns to Follow

| Pattern | Reference File |
|---------|---------------|
| DL expert (torch guard, predict_proba, save/load) | `src/sibyl/domains/crypto/tft_model.py` |
| Torch import guard | `src/sibyl/domains/shared/tail_gan.py` |
| Trainer sequence construction | `src/sibyl/domains/crypto/tft_trainer.py` |
| Pure-numpy learning module | `src/sibyl/learning/beta_calibration.py` |

## Testing Strategy

- PatchTST: ~25 tests (forward pass shapes, predict_proba batch/single, save/load, NaN handling, patch padding, channel independence)
- Mamba: ~25 tests (forward pass shapes, SSM scan, predict_proba, save/load, NaN handling, conv padding)
- Uncertainty: ~20 tests (decomposition math, edge cases, kelly_scale, single expert, all agree, all disagree, save/load)

All DL tests use `pytest.importorskip("torch")` and small random tensors (no real training).

## What This Does NOT Do

- No wiring into CryptoPredictionModel (future session — needs training data first)
- No wiring into trainer (future session — train after paper trading validates)
- No modification of existing code (all 3 modules are standalone)
- No new pip dependencies (`torch>=2.0` already optional via `sibyl[deep]`)
