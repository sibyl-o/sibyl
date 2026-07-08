# Phase 2 — Standing Offline Fail-Fast Gate (crypto directional forecast skill) Implementation Plan

> **Status: HISTORICAL — shipped as PR #1207.** This is the SDD plan that built the Phase-2 gate; the merged code is the source of truth. Rescued from an untracked session worktree 2026-07-08.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Reject a distributionally-broken crypto challenger in seconds — before it burns weeks of live shadow soak — by scoring its own leakage-safe out-of-sample directional Brier skill against a climatological baseline, as a fail-closed pre-check on the live shadow-promotion path.

**Architecture:** The crypto trainer already computes genuine out-of-sample directional predictions (`y_pred_proba_cal` on the held-out validation tail; the booster is fit only on `train_df = as_of < val_start`) and discards them after computing `metrics.json`. We (1) **persist** those OOS predictions as a per-model artifact (`<model_dir>/walkforward/directional_oos.parquet`), reusing the dist-model's existing precedent; (2) add a **pure parquet scorer** `evaluate_crypto_offline_gate(model_dir)` that partitions the tail into chronological folds, computes per-fold challenger-Brier vs a leakage-safe climatological naive-base-rate Brier, and renders a verdict via `evaluate_delta_brier` (a clone of the metric-agnostic `evaluate_delta_ic`); (3) **wire** it fail-closed into `retrain_loop.run_once` between `decide()` and the `registry.promote(...)` call (flipping the mutable `decision.promote`), plus a loud break-glass on the two manual-promote CLIs. Instant at promote time (the OOS predictions are computed during training, which already runs).

**Tech Stack:** Python 3.12, pandas/pyarrow (parquet), numpy, scipy-free closed-form normal CI (reuse `evaluate_delta_ic`'s machinery), pytest. No new dependencies.

## Why this metric (locked by grounding, do not second-guess)

- The crypto **paper** book trades directional `price_above`/`price_below` (`T`/`B`) contracts (`contract_generator.py:40-48`) → the **XGBoost `_predict_ml` path** → **version-dependent**. The pure-BS `_predict_between` band path (`model.py:1586`, version-**blind**) only fires for real scalar-bracket markets in live mode (not running). Therefore the gate must score **directional** skill, not bracket-RPS.
- The gate scores the candidate's **own** temporal-holdout OOS predictions (booster never saw them). This is a legitimate generalization estimate to the most-recent period — the same period the live trial runs in.
- `decide()` (`promotion_gate.py`) checks only Sharpe/hit-rate/DSR — never directional calibration. This gate is **complementary**.

## Global Constraints

- **Fail-closed everywhere.** Missing artifact, `< min_folds` usable folds, unreadable parquet, degenerate fold, or any exception → **NOT-ADMITTED** (block promotion) + a loud structured `logger.error`/`logger.warning` naming the candidate + reason. Never silently pass.
- **Leakage-safe is non-negotiable.** OOS predictions come only from `val_es` ∪ `val_cal_prune` (out of BOTH booster-fit and calibrator-fit). NEVER include `train_df` rows. The naive baseline uses only trailing realized returns strictly **before** each event's `as_of`.
- **Forward-only.** Candidates trained before this ships have no artifact → fail-closed block until a fresh (~6-hourly) retrain produces one. This is intended; log it clearly, do not add a legacy fallback that admits un-scored models.
- **Scope: crypto only.** The `retrain_loop` and manual-promote hooks apply the gate only when `domain == "crypto"` / the model_id is crypto. Other domains are untouched (documented follow-ups).
- **Sign convention:** `delta = naive_brier − challenger_brier` (positive ⇒ challenger better, since Brier is lower-is-better). PASS iff `ci_low > margin`.
- **Verdict params:** `min_folds=4`, `confidence=0.95`, `margin=DEFAULT_BRIER_DELTA_MARGIN=0.01`. Named tunable constant with a comment: this is a fail-fast FLOOR (beat climatology), not the final arbiter — the live stage-2 RPS gate is.
- **Never mutate the ledger / trading state.** Reads-only over model artifacts.

## File Structure

- **Modify** `src/sibyl/research/backtest_gate.py` — add `DEFAULT_BRIER_DELTA_MARGIN` + `evaluate_delta_brier(...)` (delegates to the existing metric-agnostic core used by `evaluate_delta_ic`). Task 1.
- **Create** `src/sibyl/domains/crypto/offline_gate.py` — `OfflineGateVerdict` dataclass, `naive_base_rate_prob(...)`, `_partition_chronological_folds(...)`, `score_directional_oos(...)`, `evaluate_crypto_offline_gate(model_dir) -> OfflineGateVerdict`. Task 3.
- **Modify** `src/sibyl/domains/crypto/trainer.py` — in `_save_model` (or right after `y_pred_proba_cal` is computed), persist `<model_dir>/walkforward/directional_oos.parquet`. Task 2.
- **Modify** `src/sibyl/autopilot/retrain_loop.py` — fail-closed offline-gate pre-check between `decide()` (L1275) and `if decision.promote:` (L1277). Task 4.
- **Modify** `src/sibyl/cli/models_cli.py` (`model_promote_impl`, ~L229) and `src/sibyl/cli/research_cli.py` (`queue_promote_impl`, ~L519) — break-glass `--bypass-offline-gate` (default False) + loud audit for crypto model_ids. Task 5.
- **Create** `src/sibyl/cli/` command surface for manual inspection: `sibyl research offline-gate <model_dir>` (Task 6, optional but recommended for operator visibility).
- **Tests** mirror each: `tests/unit/research/test_backtest_gate.py` (extend), `tests/unit/domains/crypto/test_offline_gate.py` (new), `tests/unit/domains/crypto/test_trainer_oos_artifact.py` (new), `tests/unit/autopilot/test_retrain_loop_offline_gate.py` (new), `tests/unit/cli/test_manual_promote_offline_gate.py` (new).

---

### Task 1: `evaluate_delta_brier` verdict function

**Files:**
- Modify: `src/sibyl/research/backtest_gate.py`
- Test: `tests/unit/research/test_backtest_gate.py`

**Interfaces:**
- Consumes: the existing `evaluate_delta_ic(delta_ics, *, step_days, horizon_days, margin, min_folds, confidence) -> DeltaICVerdict` (backtest_gate.py:124) and `DeltaICVerdict` (backtest_gate.py:107, fields: `n_folds, n_effective_folds, mean_delta_ic, ci_low, ci_high, margin, p_value, point_pass, reason`). The core is metric-agnostic (already reused by `binary_gate` for Brier-skill deltas).
- Produces: `DEFAULT_BRIER_DELTA_MARGIN: float = 0.01` and `evaluate_delta_brier(delta_briers: list[float | None], *, min_folds: int = DEFAULT_MIN_FOLDS, margin: float = DEFAULT_BRIER_DELTA_MARGIN, confidence: float = DEFAULT_CONFIDENCE) -> DeltaICVerdict`. Non-overlapping chronological folds ⇒ pass `step_days=1, horizon_days=1` so `n_effective_folds == n_folds` (no autocorrelation deflation).

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/research/test_backtest_gate.py  (add)
from sibyl.research.backtest_gate import evaluate_delta_brier, DEFAULT_BRIER_DELTA_MARGIN

def test_delta_brier_passes_when_challenger_beats_naive_by_margin():
    # delta = naive_brier - challenger_brier; positive => challenger better.
    # A clear, consistent 0.03 improvement across 5 folds must PASS.
    deltas = [0.03, 0.028, 0.031, 0.029, 0.032]
    v = evaluate_delta_brier(deltas, min_folds=4)
    assert v.point_pass is True
    assert v.ci_low > DEFAULT_BRIER_DELTA_MARGIN

def test_delta_brier_blocks_when_challenger_loses_to_naive():
    # Challenger worse than climatology (negative deltas) => BLOCK (dist_v1 replay).
    deltas = [-0.02, -0.015, -0.03, -0.01, -0.025]
    v = evaluate_delta_brier(deltas, min_folds=4)
    assert v.point_pass is False

def test_delta_brier_blocks_below_min_folds():
    v = evaluate_delta_brier([0.05, 0.05, 0.05], min_folds=4)
    assert v.point_pass is False
    assert "fold" in v.reason.lower()
```

- [ ] **Step 2: Run to verify it fails**

Run: `uv run pytest tests/unit/research/test_backtest_gate.py -k delta_brier -q`
Expected: FAIL (`ImportError: cannot import name 'evaluate_delta_brier'`).

- [ ] **Step 3: Implement**

```python
# src/sibyl/research/backtest_gate.py  (add near DEFAULT_IC_DELTA_MARGIN, ~line 52-58)
#: Fail-fast FLOOR margin for the crypto offline directional-Brier gate.
#: This gate proves "beats climatology by a real amount" cheaply; it is NOT the
#: final arbiter (the live stage-2 RPS paired gate is). 0.01 Brier is a small but
#: meaningful edge on ~0.15-0.25-scale directional Brier — rejects "same as
#: climatology" while not starving a thin-but-real challenger. Tunable.
DEFAULT_BRIER_DELTA_MARGIN: float = 0.01


def evaluate_delta_brier(
    delta_briers: list[float | None],
    *,
    min_folds: int = DEFAULT_MIN_FOLDS,
    margin: float = DEFAULT_BRIER_DELTA_MARGIN,
    confidence: float = DEFAULT_CONFIDENCE,
) -> DeltaICVerdict:
    """Per-fold directional-Brier-skill verdict (delta = naive - challenger).

    Thin semantic wrapper over ``evaluate_delta_ic`` (the delta machinery is
    metric-agnostic: it consumes a bare list of per-fold scalar deltas). Folds
    here are NON-OVERLAPPING chronological chunks, so we pass step==horizon to
    disable the overlap/autocorrelation deflation of ``n_effective_folds``.
    Positive delta ⇒ challenger better (Brier lower-is-better); PASS iff
    ``ci_low > margin``.
    """
    return evaluate_delta_ic(
        delta_briers,
        step_days=1,
        horizon_days=1,
        margin=margin,
        min_folds=min_folds,
        confidence=confidence,
    )
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/unit/research/test_backtest_gate.py -k delta_brier -q`
Expected: PASS (3 tests).

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal add src/sibyl/research/backtest_gate.py tests/unit/research/test_backtest_gate.py
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal commit -F- <<'EOF'
feat(gate): evaluate_delta_brier verdict for the crypto offline directional-skill gate
EOF
```

---

### Task 2: Persist leakage-safe OOS directional predictions from the crypto trainer

**Files:**
- Modify: `src/sibyl/domains/crypto/trainer.py` (the OOS predictions are computed around `trainer.py:1117-1140` as `y_pred_proba_cal` on the held-out val tail; `_save_model` is at `trainer.py:1924`)
- Test: `tests/unit/domains/crypto/test_trainer_oos_artifact.py`

**Context for the implementer:** the trainer does a temporal split (`trainer.py:256-258`): `train_df = samples[samples["as_of"] < val_start]`, `val_df = samples[samples["as_of"] >= val_start]`. The booster is fit ONLY on `train_df` (`trainer.py:749-756`, pruned refit `826-833`). `val_df` is sub-split into `val_es` (60%, early-stopping), `val_cal_prune` (28%), `val_cal_calibrate` (12%, calibrator fit). The **pristine** OOS rows (out of booster AND calibrator fit) are `val_es` ∪ `val_cal_prune`. Each sample row carries columns: `label` (realized binary = realized_up), `bs_prob`, `as_of`, `asset`, `strike`, `spot`, `expiry_days` (`sample_generation.py:370-378`). The CALIBRATED prediction (what `predict_full` returns live) is produced by applying the fitted calibrator to the booster output — reuse the exact code path already used for `y_pred_proba_cal` at `trainer.py:1117-1140`, applied to the pristine rows.

**Interfaces:**
- Produces: file `<model_dir>/walkforward/directional_oos.parquet` with columns `["as_of", "asset", "strike", "expiry_days", "spot", "p_above", "label"]` (one row per pristine held-out directional sample). `p_above` = calibrated P(S>strike). `label` ∈ {0,1}. Written unconditionally at the end of a successful crypto train. Precedent: `models/crypto_dist_v1/walkforward/predictions.parquet`.

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/domains/crypto/test_trainer_oos_artifact.py
import pandas as pd
from pathlib import Path
from sibyl.domains.crypto.trainer import _write_directional_oos_artifact  # new helper

def test_writes_pristine_oos_artifact(tmp_path: Path):
    # val_es + val_cal_prune rows only — NO train_df rows.
    oos = pd.DataFrame({
        "as_of": pd.to_datetime(["2026-06-01", "2026-06-02", "2026-06-03"], utc=True),
        "asset": ["BTC", "BTC", "ETH"],
        "strike": [70000.0, 71000.0, 3800.0],
        "expiry_days": [3, 7, 3],
        "spot": [69000.0, 69500.0, 3750.0],
        "label": [1, 0, 1],
    })
    p_above = [0.61, 0.42, 0.55]
    out = tmp_path / "model"
    out.mkdir()
    _write_directional_oos_artifact(str(out), oos, p_above)
    art = out / "walkforward" / "directional_oos.parquet"
    assert art.exists()
    df = pd.read_parquet(art)
    assert list(df.columns) == ["as_of", "asset", "strike", "expiry_days", "spot", "p_above", "label"]
    assert len(df) == 3
    assert df["p_above"].tolist() == p_above
    assert df["label"].tolist() == [1, 0, 1]

def test_artifact_helper_noop_on_empty(tmp_path: Path):
    out = tmp_path / "model"; out.mkdir()
    _write_directional_oos_artifact(str(out), pd.DataFrame(), [])
    assert not (out / "walkforward" / "directional_oos.parquet").exists()
```

- [ ] **Step 2: Run to verify it fails**

Run: `uv run pytest tests/unit/domains/crypto/test_trainer_oos_artifact.py -q`
Expected: FAIL (`ImportError`).

- [ ] **Step 3: Implement the helper + call it**

```python
# src/sibyl/domains/crypto/trainer.py  (module-level helper)
def _write_directional_oos_artifact(
    model_dir: str,
    pristine_rows: "pd.DataFrame",
    p_above: "list[float] | np.ndarray",
) -> None:
    """Persist leakage-safe OOS directional predictions for the Phase-2 offline gate.

    ``pristine_rows`` MUST be val_es ∪ val_cal_prune only (out of booster AND
    calibrator fit) — never train_df. ``p_above`` are the CALIBRATED P(S>strike)
    aligned row-for-row. Written to ``<model_dir>/walkforward/directional_oos.parquet``.
    No-op on empty input (a train with no pristine tail leaves no artifact ⇒ the
    gate fail-closes, which is correct).
    """
    import numpy as _np
    import pandas as _pd

    if pristine_rows is None or len(pristine_rows) == 0:
        return
    cols = ["as_of", "asset", "strike", "expiry_days", "spot", "label"]
    out = pristine_rows.loc[:, cols].reset_index(drop=True).copy()
    out["p_above"] = _np.asarray(p_above, dtype=float)
    out = out[["as_of", "asset", "strike", "expiry_days", "spot", "p_above", "label"]]
    wf = Path(model_dir) / "walkforward"
    wf.mkdir(parents=True, exist_ok=True)
    out.to_parquet(wf / "directional_oos.parquet", index=False)
    logger.info(
        "Wrote %d OOS directional predictions to %s (offline-gate artifact)",
        len(out), wf / "directional_oos.parquet",
    )
```

Then, inside `train(...)` where the pristine holdout predictions are available (adjacent to the `y_pred_proba_cal` computation, ~`trainer.py:1117-1140`), assemble the pristine frame and its calibrated predictions and call the helper before `_save_model` returns. Reuse the SAME booster+calibrator inference used for `y_pred_proba_cal`, applied to `pd.concat([val_es_df, val_cal_prune_df])`:

```python
        # --- Phase-2 offline-gate artifact: pristine OOS directional predictions ---
        # val_es + val_cal_prune are out of BOTH booster-fit (train_df) and
        # calibrator-fit (val_cal_calibrate). Score them with the same calibrated
        # path as y_pred_proba_cal so the artifact matches live predict_full.
        try:
            pristine = pd.concat([val_es_df, val_cal_prune_df], ignore_index=True)
            pristine_X = pristine[feature_cols]
            pristine_p = _calibrated_predict(pristine_X)  # same fn used for y_pred_proba_cal
            _write_directional_oos_artifact(self.output_dir, pristine, pristine_p)
        except Exception:  # never fail a train because the artifact write hiccuped
            logger.exception("OOS directional artifact write failed (non-fatal)")
```

> Implementer note: the exact variable names for the val sub-splits and the calibrated-predict callable must be read from `trainer.py` around lines 307-321 (the sub-split) and 1117-1140 (the calibrated prediction). Bind to the real names; the block above is the shape. If early-stopping consumed `val_es` such that its labels are unavailable, fall back to `val_cal_prune` alone (still pristine).

- [ ] **Step 4: Run to verify the helper tests pass**

Run: `uv run pytest tests/unit/domains/crypto/test_trainer_oos_artifact.py -q`
Expected: PASS (2 tests).

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal add src/sibyl/domains/crypto/trainer.py tests/unit/domains/crypto/test_trainer_oos_artifact.py
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal commit -F- <<'EOF'
feat(crypto): persist leakage-safe OOS directional predictions as offline-gate artifact
EOF
```

---

### Task 3: The crypto offline-gate scorer

**Files:**
- Create: `src/sibyl/domains/crypto/offline_gate.py`
- Test: `tests/unit/domains/crypto/test_offline_gate.py`

**Interfaces:**
- Consumes: `evaluate_delta_brier` (Task 1); the artifact schema from Task 2.
- Produces:
  - `@dataclass(frozen=True) class OfflineGateVerdict: admitted: bool; reason: str; n_folds: int; mean_delta_brier: float | None; ci_low: float | None`
  - `naive_base_rate_prob(trailing_log_returns: np.ndarray, log_moneyness: float) -> float` — climatological P(S_T > K) = fraction of trailing h-horizon log-returns exceeding `log(K/spot)`, clipped to [0.01, 0.99].
  - `evaluate_crypto_offline_gate(model_dir: str, *, min_folds: int = 4, trailing_days: int = 30) -> OfflineGateVerdict`

**Design of the scorer:**
1. Read `<model_dir>/walkforward/directional_oos.parquet`. Missing/empty/unreadable → `OfflineGateVerdict(admitted=False, reason="offline_gate:no_artifact", ...)` (fail-closed).
2. Partition rows into `min_folds` (or more) NON-OVERLAPPING chronological folds by `as_of` (sorted, split into contiguous equal-count chunks). `< min_folds` non-empty folds after partition → fail-closed.
3. Per fold: `challenger_brier = mean((p_above - label)**2)`. For the naive baseline, per row compute `naive_p = naive_base_rate_prob(trailing_returns, log(strike/spot))` where `trailing_returns` are that asset's realized `expiry_days`-horizon log-returns strictly before the row's `as_of` over `trailing_days` (leakage-safe). `naive_brier = mean((naive_p - label)**2)`. Per-fold `delta = naive_brier - challenger_brier`.
   - Trailing returns need a price history. The artifact does not carry full history; load it from `CryptoDataStore(interval=...).load(asset)` filtered to `< as_of`. If price history unavailable for an asset → that row's naive falls back to the fold's realized base rate `mean(label)` computed from **prior** folds only (never the current/future fold). If no prior data → fail-closed for that fold.
4. `verdict = evaluate_delta_brier(per_fold_deltas, min_folds=min_folds)`. `admitted = verdict.point_pass`. Compose `reason` from `verdict.reason` + fold count.

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/domains/crypto/test_offline_gate.py
import numpy as np, pandas as pd
from pathlib import Path
from sibyl.domains.crypto.offline_gate import (
    OfflineGateVerdict, naive_base_rate_prob, evaluate_crypto_offline_gate,
)

def test_naive_base_rate_is_trailing_exceedance():
    r = np.array([-0.02, 0.01, 0.03, -0.01, 0.05])  # trailing log-returns
    # log_moneyness=0 (K==spot): fraction with r>0 = 3/5
    assert abs(naive_base_rate_prob(r, 0.0) - 0.6) < 1e-9
    # far OTM K (log_moneyness huge): ~0.01 floor
    assert naive_base_rate_prob(r, 5.0) <= 0.011

def test_missing_artifact_fail_closed(tmp_path: Path):
    v = evaluate_crypto_offline_gate(str(tmp_path))
    assert v.admitted is False
    assert "no_artifact" in v.reason

def _write_artifact(model_dir: Path, rows: pd.DataFrame):
    wf = model_dir / "walkforward"; wf.mkdir(parents=True, exist_ok=True)
    rows.to_parquet(wf / "directional_oos.parquet", index=False)

def test_thin_artifact_below_min_folds_fail_closed(tmp_path: Path):
    rows = pd.DataFrame({
        "as_of": pd.to_datetime(["2026-06-01", "2026-06-02"], utc=True),
        "asset": ["BTC", "BTC"], "strike": [70000.0, 70000.0],
        "expiry_days": [3, 3], "spot": [69000.0, 69000.0],
        "p_above": [0.6, 0.4], "label": [1, 0],
    })
    _write_artifact(tmp_path, rows)
    v = evaluate_crypto_offline_gate(str(tmp_path), min_folds=4)
    assert v.admitted is False

def test_skilled_challenger_admitted(tmp_path: Path, monkeypatch):
    # 40 events over 8 chronological days; challenger p_above near-perfect,
    # naive base rate ~0.5 => challenger clearly beats climatology.
    n = 40
    days = pd.date_range("2026-06-01", periods=n, freq="6h", tz="UTC")
    rng = np.random.default_rng(0)
    label = rng.integers(0, 2, size=n)
    p_above = np.where(label == 1, 0.85, 0.15)  # confident & correct
    rows = pd.DataFrame({
        "as_of": days, "asset": "BTC", "strike": 70000.0, "expiry_days": 3,
        "spot": 69000.0, "p_above": p_above, "label": label,
    })
    _write_artifact(tmp_path, rows)
    # Force the naive fallback (no price store) to prior-fold base rate ~0.5.
    monkeypatch.setattr(
        "sibyl.domains.crypto.offline_gate._trailing_returns_for_row",
        lambda *a, **k: np.array([]),  # empty => base-rate fallback
    )
    v = evaluate_crypto_offline_gate(str(tmp_path), min_folds=4)
    assert v.admitted is True
    assert v.ci_low is not None and v.ci_low > 0.01

def test_broken_challenger_blocked(tmp_path: Path, monkeypatch):
    # Inverted: p_above anti-correlated with label => worse than climatology.
    n = 40
    days = pd.date_range("2026-06-01", periods=n, freq="6h", tz="UTC")
    rng = np.random.default_rng(1)
    label = rng.integers(0, 2, size=n)
    p_above = np.where(label == 1, 0.15, 0.85)  # confidently WRONG
    rows = pd.DataFrame({
        "as_of": days, "asset": "BTC", "strike": 70000.0, "expiry_days": 3,
        "spot": 69000.0, "p_above": p_above, "label": label,
    })
    _write_artifact(tmp_path, rows)
    monkeypatch.setattr(
        "sibyl.domains.crypto.offline_gate._trailing_returns_for_row",
        lambda *a, **k: np.array([]),
    )
    v = evaluate_crypto_offline_gate(str(tmp_path), min_folds=4)
    assert v.admitted is False
```

- [ ] **Step 2: Run to verify it fails**

Run: `uv run pytest tests/unit/domains/crypto/test_offline_gate.py -q`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement**

```python
# src/sibyl/domains/crypto/offline_gate.py
"""Phase-2 standing offline fail-fast gate for crypto directional forecast skill.

Pure scorer over the trainer's persisted leakage-safe OOS directional predictions
(<model_dir>/walkforward/directional_oos.parquet). Renders a fail-closed verdict:
does the candidate beat a climatological naive baseline on held-out directional
Brier by a margin, at min_folds, with a one-sided CI? Instant (no model inference).
The live stage-2 RPS paired gate remains the final arbiter; this is the FLOOR.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.log_config import get_logger
from sibyl.research.backtest_gate import evaluate_delta_brier

logger = get_logger(__name__)

_ARTIFACT_REL = "walkforward/directional_oos.parquet"


@dataclass(frozen=True)
class OfflineGateVerdict:
    admitted: bool
    reason: str
    n_folds: int
    mean_delta_brier: float | None
    ci_low: float | None


def naive_base_rate_prob(trailing_log_returns: np.ndarray, log_moneyness: float) -> float:
    """Climatological P(S_T > K) = trailing fraction of h-horizon log-returns
    exceeding log(K/spot). Clipped to [0.01, 0.99]. Empty input ⇒ NaN sentinel
    (caller applies a base-rate fallback)."""
    r = np.asarray(trailing_log_returns, dtype=float)
    r = r[np.isfinite(r)]
    if r.size == 0:
        return float("nan")
    frac = float(np.mean(r > log_moneyness))
    return min(0.99, max(0.01, frac))


def _trailing_returns_for_row(
    asset: str, as_of: pd.Timestamp, horizon_days: int, trailing_days: int, interval: str
) -> np.ndarray:
    """Leakage-safe trailing realized ``horizon_days`` log-returns strictly before
    ``as_of`` over ``trailing_days``. Returns empty array if no price store/history."""
    try:
        from sibyl.domains.crypto.backtest import CryptoDataStore
    except Exception:
        return np.array([])
    try:
        prices = CryptoDataStore(interval=interval).load(asset)
    except Exception:
        return np.array([])
    if prices is None or "timestamp" not in prices or "close" not in prices:
        return np.array([])
    ts = pd.to_datetime(prices["timestamp"], utc=True)
    window = prices[(ts < as_of) & (ts >= as_of - pd.Timedelta(days=trailing_days))]
    close = window["close"].to_numpy(dtype=float)
    step = max(1, int(horizon_days))
    if close.size <= step:
        return np.array([])
    r = np.log(close[step:] / close[:-step])
    return r[np.isfinite(r)]


def _partition_chronological_folds(df: pd.DataFrame, n_folds: int) -> list[pd.DataFrame]:
    df = df.sort_values("as_of").reset_index(drop=True)
    if len(df) < n_folds:
        return []
    return [f for f in np.array_split(df, n_folds) if len(f) > 0]


def evaluate_crypto_offline_gate(
    model_dir: str, *, min_folds: int = 4, trailing_days: int = 30, interval: str = "1d"
) -> OfflineGateVerdict:
    art = Path(model_dir) / _ARTIFACT_REL
    if not art.exists():
        logger.warning("offline_gate: no artifact at %s — fail-closed BLOCK", art)
        return OfflineGateVerdict(False, "offline_gate:no_artifact", 0, None, None)
    try:
        df = pd.read_parquet(art)
    except Exception as exc:
        logger.warning("offline_gate: unreadable artifact %s: %r — BLOCK", art, exc)
        return OfflineGateVerdict(False, f"offline_gate:unreadable:{exc}", 0, None, None)
    required = {"as_of", "asset", "strike", "expiry_days", "spot", "p_above", "label"}
    if df.empty or not required.issubset(df.columns):
        return OfflineGateVerdict(False, "offline_gate:bad_schema", 0, None, None)
    df = df.copy()
    df["as_of"] = pd.to_datetime(df["as_of"], utc=True)

    folds = _partition_chronological_folds(df, min_folds)
    if len(folds) < min_folds:
        return OfflineGateVerdict(
            False, f"offline_gate:insufficient_folds:{len(folds)}<{min_folds}", len(folds), None, None
        )

    prior_base_rate = 0.5  # first fold has no prior; neutral base rate
    deltas: list[float | None] = []
    for fold in folds:
        p = fold["p_above"].to_numpy(dtype=float)
        y = fold["label"].to_numpy(dtype=float)
        chal = float(np.mean((p - y) ** 2))
        naive_ps: list[float] = []
        for _, row in fold.iterrows():
            spot = float(row["spot"]); strike = float(row["strike"])
            lm = math.log(strike / spot) if spot > 0 and strike > 0 else 0.0
            tr = _trailing_returns_for_row(
                str(row["asset"]), row["as_of"], int(row["expiry_days"]), trailing_days, interval
            )
            nb = naive_base_rate_prob(tr, lm)
            naive_ps.append(prior_base_rate if math.isnan(nb) else nb)
        naive = float(np.mean((np.asarray(naive_ps) - y) ** 2))
        deltas.append(naive - chal)  # positive ⇒ challenger better (Brier lower-is-better)
        prior_base_rate = float(np.mean(y))  # leakage-safe: only past folds inform the next

    verdict = evaluate_delta_brier(deltas, min_folds=min_folds)
    reason = f"offline_gate:{'PASS' if verdict.point_pass else 'BLOCK'}:{verdict.reason}"
    if not verdict.point_pass:
        logger.warning(
            "offline_gate BLOCK model_dir=%s folds=%d mean_delta=%.5f ci_low=%s",
            model_dir, verdict.n_folds, verdict.mean_delta_ic or float("nan"), verdict.ci_low,
        )
    return OfflineGateVerdict(
        verdict.point_pass, reason, verdict.n_folds, verdict.mean_delta_ic, verdict.ci_low
    )
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/unit/domains/crypto/test_offline_gate.py -q`
Expected: PASS (all tests). If `get_logger` import path differs, bind to the real `log_config` accessor.

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal add src/sibyl/domains/crypto/offline_gate.py tests/unit/domains/crypto/test_offline_gate.py
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal commit -F- <<'EOF'
feat(crypto): offline directional-skill gate scorer (fail-closed, leakage-safe)
EOF
```

---

### Task 4: Wire the gate fail-closed into `retrain_loop.run_once`

**Files:**
- Modify: `src/sibyl/autopilot/retrain_loop.py` (insert between `decide()` at ~L1275 and `if decision.promote:` at ~L1277)
- Test: `tests/unit/autopilot/test_retrain_loop_offline_gate.py`

**Context:** at the insertion point these are in scope: `domain` (str), `cand_id` (str), `cand_entry` (registry entry; `cand_entry.path` = candidate model_dir), `decision` (mutable `PromotionDecision`, `decision.promote: bool`, `decision.reason: str`), `config` (has `.dry_run`), `outcome`. `PromotionDecision` is a plain (mutable) dataclass — `decide()` itself already flips `promote True→False` post-hoc (promotion_gate.py:251-252), so flipping it here is the established pattern.

**Interfaces:**
- Consumes: `evaluate_crypto_offline_gate` (Task 3).
- Produces: a private helper `_apply_offline_gate(domain: str, cand_entry: Any, decision: PromotionDecision) -> None` that, for crypto only, blocks promotion in place when the gate does not admit. Fail-closed on any exception.

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/autopilot/test_retrain_loop_offline_gate.py
from dataclasses import dataclass
from sibyl.autopilot.retrain_loop import _apply_offline_gate
from sibyl.autopilot.promotion_gate import PromotionDecision

@dataclass
class _Entry:
    path: str

def _decision(promote=True):
    return PromotionDecision(promote=promote, reason="canary_ok")

def test_non_crypto_domain_untouched(monkeypatch):
    d = _decision(promote=True)
    _apply_offline_gate("equities", _Entry("/x"), d)
    assert d.promote is True  # gate only applies to crypto

def test_crypto_block_flips_promote(monkeypatch):
    from sibyl.domains.crypto import offline_gate as og
    monkeypatch.setattr(
        "sibyl.autopilot.retrain_loop.evaluate_crypto_offline_gate",
        lambda md: og.OfflineGateVerdict(False, "offline_gate:BLOCK:x", 4, -0.02, -0.05),
    )
    d = _decision(promote=True)
    _apply_offline_gate("crypto", _Entry("/x"), d)
    assert d.promote is False
    assert "offline_gate" in d.reason

def test_crypto_pass_keeps_promote(monkeypatch):
    from sibyl.domains.crypto import offline_gate as og
    monkeypatch.setattr(
        "sibyl.autopilot.retrain_loop.evaluate_crypto_offline_gate",
        lambda md: og.OfflineGateVerdict(True, "offline_gate:PASS:ok", 5, 0.03, 0.02),
    )
    d = _decision(promote=True)
    _apply_offline_gate("crypto", _Entry("/x"), d)
    assert d.promote is True

def test_crypto_gate_exception_fail_closed(monkeypatch):
    def _boom(md):
        raise RuntimeError("kaboom")
    monkeypatch.setattr("sibyl.autopilot.retrain_loop.evaluate_crypto_offline_gate", _boom)
    d = _decision(promote=True)
    _apply_offline_gate("crypto", _Entry("/x"), d)
    assert d.promote is False  # fail-closed

def test_already_rejected_stays_rejected(monkeypatch):
    # If decide() already rejected, the gate must not resurrect it.
    d = _decision(promote=False)
    _apply_offline_gate("crypto", _Entry("/x"), d)
    assert d.promote is False
```

- [ ] **Step 2: Run to verify it fails**

Run: `uv run pytest tests/unit/autopilot/test_retrain_loop_offline_gate.py -q`
Expected: FAIL (`ImportError: _apply_offline_gate`).

- [ ] **Step 3: Implement**

```python
# src/sibyl/autopilot/retrain_loop.py  (module import near the other imports)
from sibyl.domains.crypto.offline_gate import evaluate_crypto_offline_gate

_OFFLINE_GATED_DOMAINS = frozenset({"crypto"})


def _apply_offline_gate(domain: str, cand_entry: Any, decision: "PromotionDecision") -> None:
    """Fail-closed Phase-2 offline directional-skill pre-check.

    Only for crypto. If ``decide()`` already rejected, do nothing. Otherwise run
    the leakage-safe OOS directional-Brier gate on the candidate's own artifact;
    a non-admit (or ANY exception) flips ``decision.promote`` to False in place
    and appends the reason. The stage-2 live RPS gate remains downstream.
    """
    if domain not in _OFFLINE_GATED_DOMAINS or not decision.promote:
        return
    try:
        verdict = evaluate_crypto_offline_gate(cand_entry.path)
    except Exception as exc:  # noqa: BLE001 — fail-closed
        logger.warning("offline_gate errored for %s — BLOCK: %r", cand_entry.path, exc)
        decision.promote = False
        decision.reason = f"{decision.reason} | offline_gate_error:{exc}"
        return
    if not verdict.admitted:
        logger.warning(
            "offline_gate BLOCK candidate=%s: %s (mean_delta=%s ci_low=%s)",
            getattr(cand_entry, "path", "?"), verdict.reason,
            verdict.mean_delta_brier, verdict.ci_low,
        )
        decision.promote = False
        decision.reason = f"{decision.reason} | {verdict.reason}"
```

Then insert the call in `run_once`, immediately AFTER `decide(...)` returns (~L1275) and BEFORE `if decision.promote:` (~L1277):

```python
    decision = decide(...)  # existing, L1270-1275
    _apply_offline_gate(domain, cand_entry, decision)  # NEW — fail-closed pre-check
    outcome.reason = decision.reason  # existing L1276 (now reflects any gate block)
    if decision.promote:  # existing L1277
        ...
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/unit/autopilot/test_retrain_loop_offline_gate.py -q`
Expected: PASS (5 tests).

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal add src/sibyl/autopilot/retrain_loop.py tests/unit/autopilot/test_retrain_loop_offline_gate.py
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal commit -F- <<'EOF'
feat(autopilot): fail-closed offline directional-skill pre-check before crypto shadow promotion
EOF
```

---

### Task 5: Break-glass on the manual-promote CLIs

**Files:**
- Modify: `src/sibyl/cli/models_cli.py` (`model_promote_impl`, ~L229) and `src/sibyl/cli/research_cli.py` (`queue_promote_impl`, ~L519)
- Test: `tests/unit/cli/test_manual_promote_offline_gate.py`

**Context:** both manual paths currently call `registry.promote(...)` directly, bypassing every walk-forward gate. For a crypto model_id + target status `shadow_production` (or live), force the offline gate unless an explicit `--bypass-offline-gate` flag is passed. Bypass emits a loud ERROR audit log. Non-crypto model_ids are unaffected.

**Interfaces:**
- Produces: a shared helper `enforce_offline_gate_or_bypass(model_id: str, model_dir: str, *, bypass: bool, actor: str) -> tuple[bool, str]` in `src/sibyl/domains/crypto/offline_gate.py` returning `(allowed, reason)`; `bypass=True` ⇒ `(True, "SKIPPED_MANUAL")` + ERROR audit log. Both CLIs gain a `--bypass-offline-gate/--no-bypass-offline-gate` option (default False) and call the helper for crypto model_ids before promoting.

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/cli/test_manual_promote_offline_gate.py
from sibyl.domains.crypto.offline_gate import enforce_offline_gate_or_bypass, OfflineGateVerdict

def test_non_crypto_model_allowed(monkeypatch):
    ok, reason = enforce_offline_gate_or_bypass("equities_v7", "/x", bypass=False, actor="op")
    assert ok is True and "not_crypto" in reason

def test_crypto_block_denies(monkeypatch):
    monkeypatch.setattr(
        "sibyl.domains.crypto.offline_gate.evaluate_crypto_offline_gate",
        lambda md: OfflineGateVerdict(False, "offline_gate:BLOCK", 4, -0.01, -0.03),
    )
    ok, reason = enforce_offline_gate_or_bypass("crypto_20260705_0100", "/x", bypass=False, actor="op")
    assert ok is False and "BLOCK" in reason

def test_crypto_bypass_allows_with_audit(monkeypatch, caplog):
    ok, reason = enforce_offline_gate_or_bypass("crypto_20260705_0100", "/x", bypass=True, actor="op")
    assert ok is True and reason == "SKIPPED_MANUAL"
    assert any("SKIPPED_MANUAL" in r.message or "bypass" in r.message.lower() for r in caplog.records)
```

- [ ] **Step 2: Run to verify it fails**

Run: `uv run pytest tests/unit/cli/test_manual_promote_offline_gate.py -q`
Expected: FAIL (`ImportError`).

- [ ] **Step 3: Implement the helper + wire both CLIs**

```python
# src/sibyl/domains/crypto/offline_gate.py  (add)
def _is_crypto_model_id(model_id: str) -> bool:
    return model_id.startswith("crypto")


def enforce_offline_gate_or_bypass(
    model_id: str, model_dir: str, *, bypass: bool, actor: str
) -> tuple[bool, str]:
    """Gate a MANUAL promote. Non-crypto ⇒ allow (out of scope). Crypto: run the
    offline gate unless ``bypass`` (then allow with a loud ERROR audit). Returns
    ``(allowed, reason)``."""
    if not _is_crypto_model_id(model_id):
        return True, "offline_gate:not_crypto"
    if bypass:
        logger.error(
            "OFFLINE_GATE SKIPPED_MANUAL model_id=%s actor=%s — challenger admitted "
            "WITHOUT offline directional-skill verification (break-glass).",
            model_id, actor,
        )
        return True, "SKIPPED_MANUAL"
    verdict = evaluate_crypto_offline_gate(model_dir)
    return verdict.admitted, verdict.reason
```

In `model_promote_impl` (models_cli.py, before `registry.promote(...)` at ~L239) and `queue_promote_impl` (research_cli.py, before `registry.promote(...)` at ~L559), add the Typer option and the enforcement:

```python
    # new Typer option on both commands:
    #   bypass_offline_gate: bool = typer.Option(False, "--bypass-offline-gate",
    #       help="Break-glass: skip the crypto offline directional-skill gate (audited).")
    entry = registry.get(model_id)
    allowed, reason = enforce_offline_gate_or_bypass(
        model_id, getattr(entry, "path", ""), bypass=bypass_offline_gate, actor="cli",
    )
    if not allowed:
        typer.echo(f"REFUSED: offline gate blocked {model_id}: {reason}")
        raise typer.Exit(1)
    registry.promote(model_id, to_status=...)  # existing
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/unit/cli/test_manual_promote_offline_gate.py -q`
Expected: PASS (3 tests).

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal add src/sibyl/domains/crypto/offline_gate.py src/sibyl/cli/models_cli.py src/sibyl/cli/research_cli.py tests/unit/cli/test_manual_promote_offline_gate.py
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal commit -F- <<'EOF'
feat(cli): break-glass offline-gate enforcement on manual crypto promotes
EOF
```

---

### Task 6: Operator inspection command + documented follow-ups

**Files:**
- Modify: `src/sibyl/cli/research_cli.py` (add `offline-gate` subcommand) — or the crypto CLI group if more natural.
- Create: `docs/adr/` note is Task #9 (separate); here just a short `docs/runbooks/crypto_offline_gate.md`.
- Test: `tests/unit/cli/test_offline_gate_cli.py`

**Interfaces:**
- Produces: `sibyl research offline-gate <model_dir> [--min-folds 4]` → prints the `OfflineGateVerdict` (admitted, reason, n_folds, mean_delta_brier, ci_low) and exits 0 if admitted, 1 otherwise. Read-only.

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/cli/test_offline_gate_cli.py
from typer.testing import CliRunner
from sibyl.cli.research_cli import app  # or the group that hosts it

def test_offline_gate_cli_reports_block_on_missing(tmp_path):
    r = CliRunner().invoke(app, ["offline-gate", str(tmp_path)])
    assert r.exit_code == 1
    assert "no_artifact" in r.stdout
```

- [ ] **Step 2: Run to verify it fails**

Run: `uv run pytest tests/unit/cli/test_offline_gate_cli.py -q`
Expected: FAIL.

- [ ] **Step 3: Implement the subcommand** (thin wrapper over `evaluate_crypto_offline_gate`, echo fields, `raise typer.Exit(0 if admitted else 1)`).

- [ ] **Step 4: Run to verify pass** — `uv run pytest tests/unit/cli/test_offline_gate_cli.py -q` → PASS.

- [ ] **Step 5: Write `docs/runbooks/crypto_offline_gate.md`** documenting: what it gates, the artifact, the fail-closed/forward-only behavior, break-glass, and the **documented follow-ups** (out of v1 scope):
  - CryptoDistModel challengers already emit `walkforward/predictions.parquet` (RPS-native) — a sibling scorer could gate them via `event_rps`/`evaluate_delta_rps`.
  - Weekly-tournament path (`_backtest_gate_confirms` → `binary_gate`) could call the same gate for defense-in-depth.
  - Richer directional-RPS-ladder metric (isotonic-projected P(S>Ki) → PMF) for stage-2 metric-family consistency.
  - Full-coverage OOF (extend `CPCVSplitter.evaluate` to retain per-sample predictions) instead of a single temporal tail.
  - `val_cal_calibrate` rows are excluded (in-calibrator-fit); revisit if fold counts are ever starved.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal add src/sibyl/cli/research_cli.py docs/runbooks/crypto_offline_gate.md tests/unit/cli/test_offline_gate_cli.py
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal commit -F- <<'EOF'
feat(cli): sibyl research offline-gate inspection command + runbook
EOF
```

---

## Self-Review (author checklist — completed)

- **Spec coverage:** metric (directional Brier, Task 1/3), leakage-safe OOS source (Task 2), fail-closed verdict (Task 3), primary-path wiring (Task 4), break-glass (Task 5), operator visibility + follow-ups (Task 6). ✅
- **Placeholder scan:** every code step carries real code or an explicit "bind to the real variable name at file:line" instruction where the trainer's local names must be read live. No TBD/TODO. ✅
- **Type consistency:** `OfflineGateVerdict` fields used identically across Tasks 3/4/5; artifact columns identical across Tasks 2/3; `evaluate_delta_brier` signature stable across Tasks 1/3. ✅
- **Leakage:** naive baseline trailing-only + prior-fold base-rate fallback (never current/future fold); OOS rows pristine (val_es ∪ val_cal_prune). ✅
- **Fail-closed:** missing artifact / thin folds / exception → BLOCK, in Tasks 3 and 4. ✅

## Execution Handoff

Two options: **(1) Subagent-Driven (recommended)** — fresh subagent per task, task-review between, panel review before merge (standing rule). **(2) Inline.** Recommend (1).
