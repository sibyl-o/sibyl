# v17 Cohort Model-Viability Triage — Implementation Plan (rev 3: panel-hardened + live-run findings)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a two-phase decision instrument that (Phase 1, read-only) classifies each v17 crypto DL model via a dual clean-vs-interleaved strike-discrimination probe, and (Phase 2, throwaway causal retrain of TFT) proves whether serve-parity retraining restores strike discrimination — choosing candidate 1 (retrain) vs candidate 4 (rearchitect) vs shelve.

**Architecture:** Two scripts sharing Phase-1 pure units. `scripts/triage_v17_cohort.py` = Phase 1 (pure units + read-only CLI). `scripts/triage_v17_retrain_probe.py` = Phase 2 (imports Phase-1 units; adds serve-parity data slice + throwaway TFT training loop + re-probe). Both reuse the identical serve-time `build_contract_sequence` so a "flat" result cannot be a harness artifact.

**Tech Stack:** Python 3.13, numpy, pandas, torch (Phase 2 only), existing `sibyl.domains.crypto` modules, pytest.

## Status (2026-07-17)

- **Phase 1 (Tasks 1–9): COMPLETE, reviewed, green, and run live on gmk** against all 5 real models (BTC+ETH, read-only). Live verdict: `mixed` — kan=construction_flat (the one salvageable model); the other 4 (tft/mamba/itransformer/wavenet) are `probe_degenerate` because the dead-head probe can't verify input distinctness on the NaN-heavy crypto features (honest "unmeasurable until the data is clean" — see the data-quality finding). Full result + interpretation in the spec's "Live Phase-1 result" section.
- **Phase 2 (Tasks 10–12): DEFERRED — do NOT build now** (decision 2026-07-17, backed by a 6-model expert panel). Two reasons: (1) with only 1 retrain-viable and 2 structurally-flat models, no causal result can move the `mixed` headline (candidate_1 needs ≥3 retrain-viable, candidate_4 needs ≥3 structurally-flat); (2) the dead-head probe returned `input_feature_spread = NaN` for all 5 models — the crypto feature set carries a large NaN family (CEX order-book block, NaN until the capture daemon's first enable), so the models are served heavily-NaN sequences. That NaN contamination does not merely cap Phase 2's upside, it **confounds** the causal interpretation (kan's construction_flat signature can't be cleanly attributed to construction-vs-NaN-frame artifacts). **Forward plan:** fix the CEX NaN feature pipeline → re-run this Phase-1 triage on clean data → only if kan still shows construction_flat, pursue a targeted kan serve-parity retrain (candidate_1), reusing `build_serveparity_slice` built at that point. The Phase-2 task specs below (with the corrected `build_training_sequences` API, NOT the non-existent `build_bracket_training_set`) are retained as the future blueprint.
- Also note: Task 10's original `build_bracket_training_set` **does not exist**; the real API is `build_training_sequences` / `generate_sample_points` / `label_horizon_bars` (characterized 2026-07-17). Task 11's `TFTTrainer` exposes only `train()` (wrong interleaved construction), so a bespoke loop is required. These are documented inline for whoever resumes Phase 2.

## Global Constraints

- **Phase 1 read-only.** Forward passes only; writes ONE file `data/research/v17_cohort_triage_<ISO8601>.json`. MUST NOT write any model/calibrator sidecar, `validator_decisions.jsonl`, or `alpha_event_ledger` row; MUST NOT import/invoke `CohortShadowDaemon.run_forever`/`LiveTrader`; MUST NOT edit shared modules (`event_ladder.py`, `bracket_scan.py`, `crypto_bracket_fields.py`, `sequence_builder.py`, `single_expert_predictor.py`, the daemon).
- **Phase 2 trains a THROWAWAY model.** Writes only to a scratch dir (`data/research/triage_probe/`); NEVER to `models/crypto_*_v17/`, NEVER a `model_registry` row, NEVER deployed. Reuses `build_bracket_training_set`; instantiates a TFT module directly; does NOT implement the production `train_on_sequences` seam.
- **Torch-free Phase-1 tests.** Every Phase-1 unit test injects a fake predictor / fake prices / fake sequence-builder. Only Phase-2's `train_probe_model` smoke test touches torch (marked, skip if torch absent).
- **Test module import (repo convention — supersedes the `from scripts.X import ...` lines in the task snippets below).** `scripts/` is deliberately NOT on `sys.path` under the full suite (see `tests/unit/scripts/test_seed_equities_challenger.py`). Do NOT add `scripts/__init__.py` and do NOT modify the shared `tests/conftest.py`. Each triage test file begins with this loader (established in Task 1 — copy it verbatim into `test_triage_v17_retrain_probe.py` too, with `name="triage_v17_retrain_probe"`), which re-exports the module's public names so the test bodies below reference `CohortMember`, `enumerate_cohort`, `ProbePoint`, etc. directly:
  ```python
  import importlib.util, sys
  from pathlib import Path
  def _load_scripts_module(name: str):
      spec = importlib.util.spec_from_file_location(
          name, Path(__file__).resolve().parents[3] / "scripts" / f"{name}.py")
      assert spec is not None and spec.loader is not None
      mod = importlib.util.module_from_spec(spec)
      sys.modules[name] = mod          # required so @dataclass resolves its module
      spec.loader.exec_module(mod)
      return mod
  _triage = _load_scripts_module("triage_v17_cohort")
  globals().update({k: v for k, v in vars(_triage).items() if not k.startswith("_")})
  ```
  Where a task snippet writes `from scripts.triage_v17_cohort import A, B`, the names A, B are already exposed by this header — omit that import line. Add `# noqa: F821` on lines referencing the auto-exposed names if ruff flags them.
- **Reuse the serve path.** Both constructions build via the real `build_contract_sequence`; boundary metadata replicates `cohort_shadow_daemon.py::_boundary_metadata` (`extra={"asset","strike","direction":"above"}`, `contract_type="price_above"`).
- **Thresholds (defaults, `--config`-tunable, raw values always reported):** `rel_threshold=0.30`, `spearman_max=-0.7`, `weak_rel_band=[0.05,0.30)`, `reference_floor=0.10` (bucket informative iff reference spread > this), `input_feature_floor=1e-4`, `dead_var=1e-6`.
- **Recommendation rule (panel-converged, precedence order):** (1) `n_retrain_viable==0`→shelve; (2) `n_retrain_viable≥3 and n_dead≤1 and (causal==TRUE or TFT∉retrain_viable)`→candidate_1; (3) `n_retrain_viable≥3 and n_dead≤1 and causal==FALSE and TFT∈retrain_viable`→mixed; (4) `n_structurally_flat≥3 and causal!=TRUE`→candidate_4; (5) `n_structurally_flat≥3 and causal==TRUE`→mixed; (6) else mixed. `n_retrain_viable = viable+ood_flat+construction_flat`. Every headline carries the "single-arch (TFT) causal; others observational" scope tag.

Reference files to READ (never edit): `scripts/run_crypto_v17_cohort_shadow.py:82-96` (store/extractor/price setup); `cohort_shadow_daemon.py:449-461,491-510` (serve build + `_boundary_metadata`); `sequence_builder.py:47-58` (`build_contract_sequence`); `single_expert_predictor.py:163-199,355` (ctor/`feature_cols`/`lookback`/`predict`); `training/bracket_sequences.py:40-181` (`build_bracket_training_set` → `(X,y,meta)`, `_threshold_metadata`); `tft_trainer.py:61,81,316` (TFTTrainer / its torch module).

---

# PHASE 1 — enhanced observational diagnostic (`scripts/triage_v17_cohort.py`)

### Task 1: Scaffold + cohort enumeration

**Files:** Create `scripts/triage_v17_cohort.py`; Test `tests/unit/scripts/test_triage_v17_cohort.py`.

**Interfaces — Produces:** `CohortMember(model_id: str, architecture: str)`; `enumerate_cohort(config_path) -> list[CohortMember]` (parses `[[member]]` blocks of `configs/paper_crypto_v17_cohort.toml`).

- [ ] **Step 1: Failing test**
```python
from pathlib import Path
from scripts.triage_v17_cohort import CohortMember, enumerate_cohort

def test_enumerate_cohort(tmp_path: Path):
    t = tmp_path / "c.toml"
    t.write_text('[[member]]\nmodel_id="crypto_tft_v17"\narchitecture="tft"\n'
                 '[[member]]\nmodel_id="crypto_mamba_v17"\narchitecture="mamba"\n')
    assert enumerate_cohort(t) == [
        CohortMember("crypto_tft_v17", "tft"), CohortMember("crypto_mamba_v17", "mamba")]
```
- [ ] **Step 2: Verify fail** — `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py -v` → FAIL (ImportError).
- [ ] **Step 3: Implement**
```python
"""Read-only Phase-1 viability triage for the v17 crypto DL cohort.
See docs/superpowers/specs/2026-07-17-v17-cohort-triage-design.md. Classifies each
model by whether it discriminates strike (clean vs interleaved construction, in-dist
vs serving-OOD). Writes ONE research JSON; never touches a model or the serving path."""
from __future__ import annotations
import tomllib
from dataclasses import dataclass
from pathlib import Path

@dataclass(frozen=True)
class CohortMember:
    model_id: str
    architecture: str

def enumerate_cohort(config_path: str | Path) -> list[CohortMember]:
    data = tomllib.loads(Path(config_path).read_text())
    return [CohortMember(m["model_id"], m["architecture"]) for m in data.get("member", [])]
```
- [ ] **Step 4: Verify pass** — same pytest → PASS.
- [ ] **Step 5: Commit** — `git -C . add scripts/triage_v17_cohort.py tests/unit/scripts/test_triage_v17_cohort.py && git -C . commit -m "feat(triage): cohort enumeration scaffold"`

---

### Task 2: Serve-path sequence adapter — clean AND interleaved constructions (characterized)

Resolves the two externally-uncertain mechanisms: (a) the exact extractor key for event-TTE, (b) how to build an *interleaved* sequence. Both pinned by characterization tests against the real extractor.

**Files:** Modify `scripts/triage_v17_cohort.py`; Test same.

**Interfaces — Produces:** `ProbePoint(strike, tte_days, regime: str, construction: str)` (`regime∈{"in_dist","ood_strike","ood_tte"}`, `construction∈{"clean","interleaved"}`); `boundary_metadata(asset, strike) -> ContractMetadata`; `sequence_for(point, prices, *, extractor, feature_cols, lookback, as_of) -> np.ndarray | None` — **clean** = constant strike across the sequence; **interleaved** = the evaluated strike at the final timestep, other timesteps carry rotated synthetic strikes (mimicking the training frame).

- [ ] **Step 1: Failing characterization test (real extractor, synthetic prices — no torch)**
```python
import numpy as np, pandas as pd
from datetime import UTC, datetime
from scripts.triage_v17_cohort import ProbePoint, boundary_metadata, sequence_for

def _synth_prices(n=400, spot=60_000.0):
    rng = np.random.default_rng(0)
    steps = rng.normal(0, spot*0.001, n).cumsum()
    close = spot + steps - steps[-1]
    df = pd.DataFrame({"timestamp": pd.date_range("2026-07-01", periods=n, freq="h", tz="UTC"),
                       "open": close, "high": close*1.001, "low": close*0.999,
                       "close": close, "volume": 1000.0})
    df.attrs["asset"] = "BTC"
    return df

def test_boundary_metadata_shape():
    m = boundary_metadata("BTC", 54_000.0)
    assert m.contract_type == "price_above"
    assert m.extra["strike"] == 54_000.0 and m.extra["direction"] == "above"

def test_sequence_for_clean_tracks_strike():
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
    prices, ex, as_of = _synth_prices(), CryptoFeatureExtractor(interval="1h"), datetime(2026,7,17,tzinfo=UTC)
    near = sequence_for(ProbePoint(57_000.0,1.0,"in_dist","clean"), prices,
                        extractor=ex, feature_cols=None, lookback=64, as_of=as_of)
    far = sequence_for(ProbePoint(40_000.0,1.0,"in_dist","clean"), prices,
                       extractor=ex, feature_cols=None, lookback=64, as_of=as_of)
    assert near is not None and near.ndim == 2 and near.shape[0] == 64
    assert not np.array_equal(near, far)  # strike is a real input

def test_sequence_for_interleaved_differs_from_clean():
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
    prices, ex, as_of = _synth_prices(), CryptoFeatureExtractor(interval="1h"), datetime(2026,7,17,tzinfo=UTC)
    clean = sequence_for(ProbePoint(57_000.0,1.0,"in_dist","clean"), prices,
                         extractor=ex, feature_cols=None, lookback=64, as_of=as_of)
    inter = sequence_for(ProbePoint(57_000.0,1.0,"in_dist","interleaved"), prices,
                         extractor=ex, feature_cols=None, lookback=64, as_of=as_of)
    assert clean is not None and inter is not None
    assert not np.array_equal(clean, inter)  # interleaved varies strike across timesteps
    assert np.array_equal(clean[-1], inter[-1])  # same final-timestep strike
```
- [ ] **Step 2: Verify fail** — pytest `-k "sequence_for or boundary_metadata"` → FAIL.
- [ ] **Step 3a: Pin the TTE key + feature-name accessor against the real extractor**
```bash
env -u VIRTUAL_ENV uv run --no-sync python - <<'PY'
import inspect, sibyl.domains.crypto.features.extractor as m
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
ex = CryptoFeatureExtractor(interval="1h")
print("feature accessors:", [a for a in dir(ex) if "feature" in a.lower() or "name" in a.lower()])
src = inspect.getsource(m)
for k in ("expiry_ts","expiry","close_time","tte_days","days_to","strike"):
    print(k, src.count(k))
PY
```
Use the printed key for the expiry field and the printed accessor in `_default_feature_names`. If the extractor derives event-TTE from a field NOT settable via `ContractMetadata.extra`, set the fallback documented in the spec (fix TTE at native value; record `notes: tte_uncontrolled` in the artifact) — the STRIKE axis is the decisive signal.
- [ ] **Step 3: Implement**
```python
import numpy as np, pandas as pd
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.sequence_builder import build_contract_sequence

@dataclass(frozen=True)
class ProbePoint:
    strike: float
    tte_days: float
    regime: str        # in_dist | ood_strike | ood_tte
    construction: str  # clean | interleaved

def boundary_metadata(asset: str, strike: float) -> ContractMetadata:
    return ContractMetadata(domain="crypto", contract_type="price_above",
                            raw_id=f"{asset}-boundary-{strike}",
                            extra={"asset": asset, "strike": float(strike), "direction": "above"})

def _asset_of(prices: pd.DataFrame) -> str:
    return str(prices.attrs.get("asset", "BTC"))

def _default_feature_names(extractor: Any) -> list[str] | None:
    for a in ("feature_names", "feature_cols", "names"):
        v = getattr(extractor, a, None)
        v = v() if callable(v) else v
        if v:
            return list(v)
    return None

def _with_expiry(meta: ContractMetadata, as_of: datetime, tte_days: float) -> ContractMetadata:
    meta.extra["expiry_ts"] = (as_of + timedelta(days=tte_days)).timestamp()  # key confirmed in 3a
    return meta

def sequence_for(point: ProbePoint, prices: pd.DataFrame, *, extractor: Any,
                 feature_cols: list[str] | None, lookback: int, as_of: datetime) -> np.ndarray | None:
    asset = _asset_of(prices)
    names = feature_cols if feature_cols is not None else _default_feature_names(extractor)
    if point.construction == "clean":
        meta = _with_expiry(boundary_metadata(asset, point.strike), as_of, point.tte_days)
        return build_contract_sequence(extractor=extractor, prices=prices, metadata=meta,
                                       as_of=as_of, lookback=lookback, feature_names=names)
    # interleaved: build the clean sequence, then overwrite each earlier timestep's
    # strike-derived features with those from a rotated synthetic strike, leaving the
    # FINAL timestep at point.strike (mimics the training frame's per-timestep grid cells).
    base = build_contract_sequence(extractor=extractor, prices=prices,
                                   metadata=_with_expiry(boundary_metadata(asset, point.strike), as_of, point.tte_days),
                                   as_of=as_of, lookback=lookback, feature_names=names)
    if base is None:
        return None
    spot = float(prices["close"].iloc[-1])
    rotated = [spot * f for f in (0.9, 0.95, 1.0, 1.05, 1.1)]
    out = base.copy()
    for i in range(out.shape[0] - 1):  # all but the final timestep
        k = rotated[i % len(rotated)]
        alt = build_contract_sequence(extractor=extractor, prices=prices,
                                      metadata=_with_expiry(boundary_metadata(asset, k), as_of, point.tte_days),
                                      as_of=as_of, lookback=lookback, feature_names=names)
        if alt is not None:
            out[i] = alt[i]
    return out
```
- [ ] **Step 4: Verify pass** — pytest `-k "sequence_for or boundary_metadata"` → PASS.
- [ ] **Step 5: Commit** — `git -C . commit -am "feat(triage): serve-parity sequence adapter (clean + interleaved, characterized)"`

---

### Task 3: Probe grid (dense, dual construction, separated OOD axes)

**Interfaces — Produces:** `GridConfig` (frozen: `in_dist_strike_pcts` = 7 points in [0.90,1.10]; `ood_strike_pcts` = [0.55,0.70,0.87,1.13,1.30,1.45]; `in_dist_tte_days=(1.0,7.0,30.0)`; `ood_tte_days=(5/1440,1/24)`; `near_spot_pct=1.0`); `build_probe_grid(spot, cfg) -> list[ProbePoint]` — emits, for BOTH constructions: in_dist (dense strikes × in-dist TTEs), ood_strike (OOD strikes × ONE in-dist TTE), ood_tte (near-spot strike × OOD TTEs).

- [ ] **Step 1: Failing test**
```python
from scripts.triage_v17_cohort import GridConfig, build_probe_grid

def test_grid_has_both_constructions_and_separated_ood():
    g = build_probe_grid(60_000.0, GridConfig())
    cons = {p.construction for p in g}
    regs = {p.regime for p in g}
    assert cons == {"clean", "interleaved"}
    assert regs == {"in_dist", "ood_strike", "ood_tte"}
    clean_in = [p for p in g if p.construction=="clean" and p.regime=="in_dist"]
    assert len({round(p.strike) for p in clean_in}) >= 7  # dense strike grid
    # ood_strike holds TTE at an in-dist value; ood_tte holds strike near spot
    assert all(p.tte_days in GridConfig().in_dist_tte_days for p in g if p.regime=="ood_strike")
    assert all(abs(p.strike-60_000.0) < 1.0 for p in g if p.regime=="ood_tte")
```
- [ ] **Step 2: Verify fail.**
- [ ] **Step 3: Implement**
```python
@dataclass(frozen=True)
class GridConfig:
    in_dist_strike_pcts: tuple[float, ...] = (0.90, 0.95, 0.98, 1.00, 1.02, 1.05, 1.10)
    ood_strike_pcts: tuple[float, ...] = (0.55, 0.70, 0.87, 1.13, 1.30, 1.45)
    in_dist_tte_days: tuple[float, ...] = (1.0, 7.0, 30.0)
    ood_tte_days: tuple[float, ...] = (5/1440, 1/24)
    near_spot_pct: float = 1.0
    ood_strike_tte: float = 1.0  # in-dist TTE used for the strike-only OOD sweep

def build_probe_grid(spot: float, cfg: GridConfig) -> list[ProbePoint]:
    pts: list[ProbePoint] = []
    for c in ("clean", "interleaved"):
        for pct in cfg.in_dist_strike_pcts:
            for tte in cfg.in_dist_tte_days:
                pts.append(ProbePoint(spot*pct, tte, "in_dist", c))
        for pct in cfg.ood_strike_pcts:
            pts.append(ProbePoint(spot*pct, cfg.ood_strike_tte, "ood_strike", c))
        # ood_tte isolates TEMPORAL extrapolation: sweep the in-dist near-money
        # strike SET at the OOD short TTEs, so each bucket is MULTI-strike and has
        # a non-zero reference spread (a single near-spot strike → reference
        # spread 0 → excluded → the axis could never contribute; 2026-07-17 fix).
        for tte in cfg.ood_tte_days:
            for pct in cfg.in_dist_strike_pcts:
                pts.append(ProbePoint(spot*pct, tte, "ood_tte", c))
    return pts
```
(GridConfig drops the unused `near_spot_pct`. The Task-3 test asserts ood_tte is multi-strike (≥7 distinct) rather than near-spot; the Task-4 test asserts an ood_tte bucket now has reference spread > the floor — the committed tests are the source of truth.)
- [ ] **Step 4: Verify pass. Step 5: Commit** — `"feat(triage): dense dual-construction probe grid with separated OOD axes"`

---

### Task 4: Reference spread (Black-Scholes digital baseline)

**Interfaces — Produces:** `bucket_key(point) -> str` (`f"{construction}|{regime}|{point.tte_days}d"`); `reference_spread(grid, spot, *, ann_vol) -> dict[str, float]` — for each bucket, the max−min of the BS digital-call `P(S>K)` over that bucket's strikes (the spread a strike-aware model *should* show). Uses `math.erfc` (no scipy, per repo rule).

- [ ] **Step 1: Failing test**
```python
import math
from scripts.triage_v17_cohort import GridConfig, build_probe_grid, reference_spread, bucket_key, ProbePoint

def test_reference_large_near_money_small_deep_tail():
    spot = 60_000.0
    ref = reference_spread(build_probe_grid(spot, GridConfig()), spot, ann_vol=0.6)
    near = ref[bucket_key(ProbePoint(spot,1.0,"in_dist","clean"))]
    tail = ref[bucket_key(ProbePoint(spot*0.55,1.0,"ood_strike","clean"))]
    assert near > 0.3           # a correct model must move a lot near the money
    assert tail < near          # deep-tail strikes are near-saturated → smaller reference spread
```
- [ ] **Step 2: Verify fail.**
- [ ] **Step 3: Implement**
```python
import math

def bucket_key(p: ProbePoint) -> str:
    return f"{p.construction}|{p.regime}|{p.tte_days}d"

def _digital_p_above(spot: float, strike: float, tte_days: float, ann_vol: float) -> float:
    # Lognormal P(S_T > K) with zero drift: N(d2), d2 = -ln(K/S)/(vol*sqrt(T)) - 0.5*vol*sqrt(T)
    t = max(tte_days / 365.0, 1e-9)
    v = max(ann_vol * math.sqrt(t), 1e-9)
    d2 = (-math.log(strike / spot) / v) - 0.5 * v
    return 0.5 * math.erfc(-d2 / math.sqrt(2))

def reference_spread(grid: list[ProbePoint], spot: float, *, ann_vol: float) -> dict[str, float]:
    by_bucket: dict[str, list[float]] = {}
    for p in grid:
        by_bucket.setdefault(bucket_key(p), []).append(
            _digital_p_above(spot, p.strike, p.tte_days, ann_vol))
    return {k: (max(v) - min(v) if v else 0.0) for k, v in by_bucket.items()}
```
- [ ] **Step 4: Verify pass. Step 5: Commit** — `"feat(triage): BS-digital reference spread per bucket"`

---

### Task 5: Strike statistics (spread + monotonicity)

**Interfaces — Produces:** `BucketStat(spread: float, spearman: float, mono_violation: float, n: int)`; `strike_stats(probs, grid) -> dict[str, BucketStat]` — per bucket over its strikes (sorted by strike): spread=max−min; spearman=rank-corr(strike, P) (a digital call → ≈−1); mono_violation=fraction of adjacent-by-strike pairs where P increases.

- [ ] **Step 1: Failing test**
```python
from scripts.triage_v17_cohort import ProbePoint, strike_stats, bucket_key

def _clean_in(strike, tte=1.0): return ProbePoint(strike,tte,"in_dist","clean")

def test_monotone_decreasing_is_discriminating_shape():
    grid = [_clean_in(57_000), _clean_in(60_000), _clean_in(63_000)]
    st = strike_stats([0.9, 0.5, 0.1], grid)[bucket_key(grid[0])]
    assert round(st.spread,3) == 0.8 and st.spearman <= -0.99 and st.mono_violation == 0.0

def test_nonmonotone_spike_flagged():
    grid = [_clean_in(57_000), _clean_in(60_000), _clean_in(63_000)]
    st = strike_stats([0.0, 1.0, 0.0], grid)[bucket_key(grid[0])]
    assert st.spread == 1.0 and st.spearman > -0.7 and st.mono_violation > 0.0  # NOT clean discrimination
```
- [ ] **Step 2: Verify fail.**
- [ ] **Step 3: Implement**
```python
@dataclass(frozen=True)
class BucketStat:
    spread: float
    spearman: float
    mono_violation: float
    n: int

def _spearman(x: list[float], y: list[float]) -> float:
    n = len(x)
    if n < 2:
        return 0.0
    def rank(v):
        order = sorted(range(n), key=lambda i: v[i])
        r = [0.0]*n
        for pos, i in enumerate(order):
            r[i] = float(pos)
        return r
    rx, ry = rank(x), rank(y)
    mx, my = sum(rx)/n, sum(ry)/n
    num = sum((a-mx)*(b-my) for a, b in zip(rx, ry))
    den = (sum((a-mx)**2 for a in rx) * sum((b-my)**2 for b in ry)) ** 0.5
    return num/den if den else 0.0

def strike_stats(probs: list[float | None], grid: list[ProbePoint]) -> dict[str, BucketStat]:
    by: dict[str, list[tuple[float, float]]] = {}
    for p, pt in zip(probs, grid, strict=True):
        if p is None:
            continue
        by.setdefault(bucket_key(pt), []).append((pt.strike, float(p)))
    out: dict[str, BucketStat] = {}
    for k, pairs in by.items():
        pairs.sort(key=lambda t: t[0])
        ks = [s for s, _ in pairs]; ps = [q for _, q in pairs]
        spread = (max(ps) - min(ps)) if ps else 0.0
        viol = (sum(1 for i in range(len(ps)-1) if ps[i+1] > ps[i]) / max(len(ps)-1, 1)) if len(ps) > 1 else 0.0
        out[k] = BucketStat(spread, _spearman(ks, ps), viol, len(ps))
    return out
```
- [ ] **Step 4: Verify pass. Step 5: Commit** — `"feat(triage): strike stats (spread + spearman + monotonicity)"`

---

### Task 6: Robust aggregation (majority of informative buckets)

**Interfaces — Produces:** `DiscResult(discriminates: bool, best_rel: float, n_informative: int, n_pass: int)`; `aggregate(stats, reference, *, thr) -> dict[tuple[str,str], DiscResult]` keyed by (construction, regime). A bucket is *informative* iff `reference[bucket] > reference_floor`; it *passes* iff `stats.spread/reference ≥ rel_threshold AND stats.spearman ≤ spearman_max`. `discriminates = n_pass ≥ max(2, ceil(n_informative/2))`.

- [ ] **Step 1: Failing test**
```python
import math
from scripts.triage_v17_cohort import BucketStat, DiscResult, Thresholds, aggregate

THR = Thresholds()

def test_majority_rule_one_lucky_bucket_does_not_pass():
    # 4 informative in-dist/clean buckets; only 1 passes → not discriminating
    stats = {f"clean|in_dist|{i}d": BucketStat(0.5 if i==0 else 0.0, -1.0, 0.0, 5) for i in range(4)}
    ref = {f"clean|in_dist|{i}d": 0.6 for i in range(4)}
    out = aggregate(stats, ref, thr=THR)
    assert out[("clean","in_dist")].discriminates is False and out[("clean","in_dist")].n_pass == 1

def test_majority_pass_discriminates():
    stats = {f"clean|in_dist|{i}d": BucketStat(0.4, -1.0, 0.0, 5) for i in range(4)}
    ref = {f"clean|in_dist|{i}d": 0.6 for i in range(4)}
    out = aggregate(stats, ref, thr=THR)
    assert out[("clean","in_dist")].discriminates is True

def test_uninformative_buckets_excluded():
    stats = {"clean|ood_strike|1.0d": BucketStat(0.02, -1.0, 0.0, 5)}
    ref = {"clean|ood_strike|1.0d": 0.05}  # below reference_floor 0.10 → excluded
    out = aggregate(stats, ref, thr=THR)
    assert out[("clean","ood_strike")].n_informative == 0 and out[("clean","ood_strike")].discriminates is False
```
- [ ] **Step 2: Verify fail** (needs `Thresholds` — define here or defer to Task 8; define a minimal `Thresholds` now).
- [ ] **Step 3: Implement**
```python
import math

@dataclass(frozen=True)
class Thresholds:
    rel_threshold: float = 0.30
    spearman_max: float = -0.7
    weak_rel_lo: float = 0.05
    reference_floor: float = 0.10
    input_feature_floor: float = 1e-4
    dead_var: float = 1e-6

@dataclass(frozen=True)
class DiscResult:
    discriminates: bool
    best_rel: float
    n_informative: int
    n_pass: int

def _split_key(k: str) -> tuple[str, str]:
    c, r, _ = k.split("|")
    return c, r

def aggregate(stats: dict[str, "BucketStat"], reference: dict[str, float], *, thr: Thresholds
              ) -> dict[tuple[str, str], DiscResult]:
    groups: dict[tuple[str, str], list[tuple[BucketStat, float]]] = {}
    for k, st in stats.items():
        ref = reference.get(k, 0.0)
        groups.setdefault(_split_key(k), []).append((st, ref))
    out: dict[tuple[str, str], DiscResult] = {}
    for cr, items in groups.items():
        informative = [(st, ref) for st, ref in items if ref > thr.reference_floor]
        rels = [st.spread / ref for st, ref in informative]
        n_pass = sum(1 for (st, ref), rel in zip(informative, rels)
                     if rel >= thr.rel_threshold and st.spearman <= thr.spearman_max)
        n_inf = len(informative)
        disc = n_inf > 0 and n_pass >= max(2, math.ceil(n_inf / 2))
        out[cr] = DiscResult(disc, max(rels) if rels else 0.0, n_inf, n_pass)
    return out
```
- [ ] **Step 4: Verify pass. Step 5: Commit** — `"feat(triage): majority-of-informative aggregation"`

---

### Task 7: Dead-head probe (input-guarded)

**Interfaces — Produces:** `DeadHeadStats(output_variance, input_feature_spread, final_layer_l2, dead, probe_degenerate)`; `deadhead_probe(predict_fn, sequences, *, expert=None, thr) -> DeadHeadStats` — `input_feature_spread` = mean pairwise L2 of the input sequences; if `< input_feature_floor` → `probe_degenerate=True, dead=False` (harness broken, not the model); else `dead = output_variance < dead_var`.

- [ ] **Step 1: Failing test**
```python
import numpy as np
from scripts.triage_v17_cohort import Thresholds, deadhead_probe
THR = Thresholds()

def test_identical_inputs_are_probe_degenerate_not_dead():
    seqs = [np.zeros((8,4)) for _ in range(4)]  # identical → probe broken
    s = deadhead_probe(lambda x: 0.5, seqs, thr=THR)
    assert s.probe_degenerate is True and s.dead is False

def test_distinct_inputs_constant_output_is_dead():
    seqs = [np.full((8,4), i, float) for i in range(4)]
    s = deadhead_probe(lambda x: 0.42, seqs, thr=THR)
    assert s.probe_degenerate is False and s.dead is True

def test_distinct_inputs_varying_output_alive():
    seqs = [np.full((8,4), i, float) for i in range(4)]
    s = deadhead_probe(lambda x: float(x.mean()), seqs, thr=THR)
    assert s.dead is False
```
- [ ] **Step 2: Verify fail.**
- [ ] **Step 3: Implement**
```python
from collections.abc import Callable

@dataclass(frozen=True)
class DeadHeadStats:
    output_variance: float
    input_feature_spread: float
    final_layer_l2: float | None
    dead: bool
    probe_degenerate: bool

def _mean_pairwise_l2(seqs: list[np.ndarray]) -> float:
    if len(seqs) < 2:
        return 0.0
    ds = [float(np.linalg.norm(seqs[i] - seqs[j]))
          for i in range(len(seqs)) for j in range(i+1, len(seqs))]
    return sum(ds) / len(ds)

def _final_layer_l2(expert: Any) -> float | None:
    if expert is None:
        return None
    try:
        module = getattr(expert, "model", expert)
        params = [p for _, p in module.named_parameters() if p.ndim >= 1]
        return float(params[-1].detach().float().norm().item()) if params else None
    except Exception:  # noqa: BLE001 — best-effort diagnostic
        return None

def deadhead_probe(predict_fn: Callable[[Any], float], sequences: list[np.ndarray], *,
                   expert: Any = None, thr: Thresholds) -> DeadHeadStats:
    in_spread = _mean_pairwise_l2(sequences)
    if in_spread < thr.input_feature_floor:
        return DeadHeadStats(0.0, in_spread, _final_layer_l2(expert), dead=False, probe_degenerate=True)
    outs = np.array([float(predict_fn(s)) for s in sequences], dtype=float)
    var = float(outs.var())
    return DeadHeadStats(var, in_spread, _final_layer_l2(expert),
                         dead=var < thr.dead_var, probe_degenerate=False)
```
- [ ] **Step 4: Verify pass. Step 5: Commit** — `"feat(triage): input-guarded dead-head probe"`

---

### Task 8: Classification + cohort recommendation

**Interfaces — Produces:** `Verdict(label, weak)` (label∈{viable,ood_flat,construction_flat,structurally_flat,weak,dead,probe_degenerate}); `classify(disc, deadhead, weak_flag, thr) -> Verdict` (dual-construction table); `summarize(verdicts, *, tft_model_id, causal=None) -> dict` (panel rule).

- [ ] **Step 1: Failing tests (dual-construction table + rec rule)**
```python
from scripts.triage_v17_cohort import (DiscResult, DeadHeadStats, Verdict, classify, summarize)

def _disc(clean_in, inter_in, ood_strike):
    return {("clean","in_dist"): DiscResult(clean_in,1,4,4 if clean_in else 0),
            ("interleaved","in_dist"): DiscResult(inter_in,1,4,4 if inter_in else 0),
            ("clean","ood_strike"): DiscResult(ood_strike,1,4,4 if ood_strike else 0)}

def test_construction_flat_is_retrain_viable():
    v = classify(_disc(False, True, False), None, weak_flag=False, thr=None)
    assert v == Verdict("construction_flat", False)

def test_ood_flat():
    assert classify(_disc(True, True, False), None, False, None) == Verdict("ood_flat", False)

def test_structurally_flat_needs_both_flat():
    v = classify(_disc(False, False, False), DeadHeadStats(0.02,1.0,None,False,False), False, None)
    assert v == Verdict("structurally_flat", False)

def test_dead():
    v = classify(_disc(False, False, False), DeadHeadStats(0.0,1.0,None,True,False), False, None)
    assert v == Verdict("dead", False)

def test_viable():
    assert classify(_disc(True, True, True), None, False, None) == Verdict("viable", False)

def test_summarize_candidate1_requires_causal_true_when_tft_viable():
    vs = {"crypto_tft_v17": Verdict("ood_flat",False),
          "b": Verdict("ood_flat",False), "c": Verdict("construction_flat",False),
          "d": Verdict("dead",False), "e": Verdict("structurally_flat",False)}
    assert summarize(vs, tft_model_id="crypto_tft_v17", causal=True)["recommendation"] == "candidate_1"
    # causal FALSE with TFT viable → mixed (not candidate_4)
    assert summarize(vs, tft_model_id="crypto_tft_v17", causal=False)["recommendation"] == "mixed"

def test_summarize_candidate4_needs_structural_and_not_causal_true():
    vs = {k: Verdict("structurally_flat",False) for k in ("a","b","c")}
    vs["crypto_tft_v17"] = Verdict("dead",False); vs["e"] = Verdict("dead",False)
    assert summarize(vs, tft_model_id="crypto_tft_v17", causal=None)["recommendation"] == "candidate_4"
```
- [ ] **Step 2: Verify fail.**
- [ ] **Step 3: Implement**
```python
from typing import Any

@dataclass(frozen=True)
class Verdict:
    label: str
    weak: bool

def classify(disc: dict[tuple[str, str], DiscResult], deadhead: DeadHeadStats | None,
             weak_flag: bool, thr: Any) -> Verdict:
    if deadhead is not None and deadhead.probe_degenerate:
        return Verdict("probe_degenerate", weak_flag)
    clean_in = disc[("clean", "in_dist")].discriminates
    inter_in = disc[("interleaved", "in_dist")].discriminates
    ood = disc[("clean", "ood_strike")].discriminates
    if clean_in and ood:
        return Verdict("viable", False)
    if clean_in and not ood:
        return Verdict("ood_flat", False)
    if not clean_in and inter_in:
        return Verdict("construction_flat", False)  # retrain-viable: clean-construction switch
    if deadhead is not None and deadhead.dead:
        return Verdict("dead", weak_flag)
    if weak_flag:
        return Verdict("weak", True)
    return Verdict("structurally_flat", False)

_SCOPE_TAG = ("single-architecture (TFT) causal; the other four are observationally scored — "
              "the causal result validates the data-fix mechanism, not per-architecture success")

def summarize(verdicts: dict[str, Verdict], *, tft_model_id: str, causal: bool | None) -> dict[str, Any]:
    lbls = ("viable", "ood_flat", "construction_flat", "structurally_flat", "weak", "dead", "probe_degenerate")
    by = {l: [m for m, v in verdicts.items() if v.label == l] for l in lbls}
    n_retrain_viable = len(by["viable"]) + len(by["ood_flat"]) + len(by["construction_flat"])
    n_dead = len(by["dead"]); n_struct = len(by["structurally_flat"])
    tft_v = verdicts.get(tft_model_id)
    tft_viable = tft_v is not None and tft_v.label in ("viable", "ood_flat", "construction_flat")
    if n_retrain_viable == 0:
        rec = "shelve"
    elif n_retrain_viable >= 3 and n_dead <= 1 and (causal is True or not tft_viable):
        rec = "candidate_1"
    elif n_retrain_viable >= 3 and n_dead <= 1 and causal is False and tft_viable:
        rec = "mixed"
    elif n_struct >= 3 and causal is not True:
        rec = "candidate_4"
    elif n_struct >= 3 and causal is True:
        rec = "mixed"
    else:
        rec = "mixed"
    return {**by, "n_retrain_viable": n_retrain_viable, "recommendation": rec,
            "causal": causal, "scope": _SCOPE_TAG,
            "rationale": f"{n_retrain_viable} retrain-viable, {n_struct} structural, {n_dead} dead; causal={causal}"}
```
- [ ] **Step 4: Verify pass. Step 5: Commit** — `"feat(triage): dual-construction classify + panel recommendation rule"`

---

### Task 9: `run_triage` orchestrator + CLI + JSON + end-to-end fixture test

**Interfaces — Produces:** `run_triage(*, members, assets, windows, load_prices, make_predictor, cfg, thr, ann_vol, as_of, tft_model_id) -> dict` (injectable, torch-free); `main(argv=None) -> int` (wires real predictor/prices, writes JSON). `make_predictor(member) -> object` with `.predict_prob(point, prices) -> float`, `.expert`, and an OPTIONAL `.deadhead(grid, prices, *, thr) -> DeadHeadStats | None` hook (called only when a model is both-construction flat; absent hook → dead-head skipped). The hook exists because the dead-head check needs the REAL model on REAL distinct-strike sequences — keeping torch behind the injection boundary, like `make_predictor`/`load_prices`.

- [ ] **Step 1: Failing end-to-end test (fake predictor: discriminates clean in-dist, flat OOD → ood_flat)**
```python
import numpy as np, pandas as pd
from datetime import UTC, datetime
from scripts.triage_v17_cohort import CohortMember, GridConfig, Thresholds, run_triage

def _fake_prices(asset):
    df = pd.DataFrame({"timestamp": pd.date_range("2026-07-01", periods=120, freq="h", tz="UTC"),
                       "close": np.linspace(59_000, 60_000, 120)})
    df.attrs["asset"] = asset
    return df

class _Fake:
    expert = None
    def __init__(self, mid): self.model_id = mid
    def predict_prob(self, pt, prices):
        spot = float(prices["close"].iloc[-1]); m = pt.strike/spot
        if pt.regime == "in_dist":              # STEEP monotone decrease: spans ~[0,1]
            return max(0.0, min(1.0, 0.5 + 8.0*(1.0 - m)))  # clears rel_threshold in a
        return 0.5                              # majority of in_dist tte buckets; flat OOD

def test_run_triage_ood_flat_end_to_end():
    members = [CohortMember(f"crypto_m{i}_v17","tft") for i in range(3)]
    rep = run_triage(members=members, assets=("BTC","ETH"), windows=1,
                     load_prices=_fake_prices, make_predictor=lambda m: _Fake(m.model_id),
                     cfg=GridConfig(), thr=Thresholds(), ann_vol=0.6,
                     as_of=datetime(2026,7,17,tzinfo=UTC), tft_model_id="crypto_m0_v17")
    for mid in rep["models"]:
        assert rep["models"][mid]["verdict"] == "ood_flat"
    assert rep["summary"]["recommendation"] in ("candidate_1", "mixed")  # causal not yet run → None
    assert "generated_at" in rep

class _FlatFake:                                # flat everywhere → clean+inter both flat
    def __init__(self, mid, dh): self.model_id = mid; self._dh = dh
    def predict_prob(self, pt, prices): return 0.5
    def deadhead(self, grid, prices, *, thr): return self._dh   # inject a real DeadHeadStats

def test_run_triage_deadhead_routes_real_stats():
    # Proves run_triage runs the predictor's .deadhead hook (a stub predict_fn
    # would mislabel every both-flat model `dead`). Alive head → structurally_flat;
    # dead head → dead. The ood_flat fixture above never enters this branch.
    from scripts.triage_v17_cohort import DeadHeadStats
    members = [CohortMember("crypto_m0_v17", "tft")]
    def _run(dh):
        return run_triage(members=members, assets=("BTC",), windows=1,
                          load_prices=_fake_prices, make_predictor=lambda m: _FlatFake(m.model_id, dh),
                          cfg=GridConfig(), thr=Thresholds(), ann_vol=0.6,
                          as_of=datetime(2026,7,17,tzinfo=UTC), tft_model_id="crypto_m0_v17")
    alive = _run(DeadHeadStats(0.02, 1.0, None, False, False))["models"]["crypto_m0_v17"]
    assert alive["verdict"] == "structurally_flat" and alive["deadhead"]["dead"] is False
    dead = _run(DeadHeadStats(0.0, 1.0, None, True, False))["models"]["crypto_m0_v17"]
    assert dead["verdict"] == "dead"

class _AssetFake:                               # discriminates in_dist for BTC only; flat ETH
    expert = None
    def __init__(self, mid): self.model_id = mid
    def predict_prob(self, pt, prices):
        if prices.attrs.get("asset") == "BTC" and pt.regime == "in_dist":
            m = pt.strike / float(prices["close"].iloc[-1])
            return max(0.0, min(1.0, 0.5 + 8.0*(1.0 - m)))
        return 0.5

def test_run_triage_multi_asset_does_not_drop_btc():
    # Regression: the old shared-key merge let ETH (inserted last) overwrite BTC.
    # BTC discriminates strike, ETH is flat; if BTC were dropped the verdict would be
    # structurally_flat. Per-asset aggregate + majority-combine (>=half of 2 = 1) keeps
    # BTC's signal -> ood_flat, and BOTH assets' evidence is recorded under per_asset.
    rep = run_triage(members=[CohortMember("crypto_m0_v17","tft")], assets=("BTC","ETH"), windows=1,
                     load_prices=_fake_prices, make_predictor=lambda m: _AssetFake(m.model_id),
                     cfg=GridConfig(), thr=Thresholds(), ann_vol=0.6,
                     as_of=datetime(2026,7,17,tzinfo=UTC), tft_model_id="crypto_m0_v17")
    model = rep["models"]["crypto_m0_v17"]
    assert model["verdict"] == "ood_flat"
    assert model["per_asset"]["BTC"]["clean|in_dist"]["discriminates"] is True
    assert model["per_asset"]["ETH"]["clean|in_dist"]["discriminates"] is False
```
- [ ] **Step 2: Verify fail.**
- [ ] **Step 3: Implement `run_triage` + `main`** (full code)
```python
import argparse, json, sys
from datetime import UTC, datetime

def run_triage(*, members, assets, windows, load_prices, make_predictor,
               cfg, thr, ann_vol, as_of, tft_model_id) -> dict:
    prices = {a: load_prices(a) for a in assets}
    spot = {a: float(prices[a]["close"].iloc[-1]) for a in assets}
    grids = {a: build_probe_grid(spot[a], cfg) for a in assets}
    refs = {a: reference_spread(grids[a], spot[a], ann_vol=ann_vol) for a in assets}

    verdicts: dict[str, Verdict] = {}
    models_out: dict[str, Any] = {}
    for member in members:
        pred = make_predictor(member)
        # Aggregate each asset SEPARATELY on its own strike ladder, then combine at the
        # verdict level. Mixing BTC's ~60k and ETH's ~3k strikes into one spearman is
        # meaningless (absolute strike is not comparable across coins — only moneyness),
        # and a naive shared-key merge silently dropped all but the last asset.
        per_asset: dict[str, dict[tuple[str, str], DiscResult]] = {}
        for a in assets:
            probs = [pred.predict_prob(pt, prices[a]) for pt in grids[a]]
            per_asset[a] = aggregate(strike_stats(probs, grids[a]), refs[a], thr=thr)
        disc = _combine_assets(per_asset)
        clean_flat = not disc[("clean", "in_dist")].discriminates
        inter_flat = not disc[("interleaved", "in_dist")].discriminates
        dh = None
        if clean_flat and inter_flat:
            # A both-flat model MIGHT be a dead/saturated head OR a live head that
            # can't rank strike. Only the predictor can tell them apart, because the
            # check needs the REAL model run on REAL distinct-strike sequences — a
            # stub predict_fn would force output_variance=0 and mislabel every
            # structurally-flat model as `dead`. So run_triage stays torch-free and
            # delegates to an optional `.deadhead(grid, prices, *, thr)` hook on the
            # predictor (mirrors the existing getattr(pred, "expert") seam). A fake
            # predictor without the hook → dh stays None → classify falls through to
            # weak/structurally_flat.
            hook = getattr(pred, "deadhead", None)
            if hook is not None:
                dh = hook(grids[assets[0]], prices[assets[0]], thr=thr)
        weak = _weak_flag(disc, thr)
        v = classify(disc, dh, weak, thr)
        verdicts[member.model_id] = v
        models_out[member.model_id] = {"disc": {f"{c}|{r}": vars(d) for (c, r), d in disc.items()},
                                       "per_asset": {a: {f"{c}|{r}": vars(d) for (c, r), d in ad.items()}
                                                     for a, ad in per_asset.items()},
                                       "deadhead": None if dh is None else vars(dh),
                                       "verdict": v.label, "weak": v.weak}
    return {"generated_at": as_of.isoformat(), "spot": spot,
            "thresholds": vars(thr), "models": models_out,
            "summary": summarize(verdicts, tft_model_id=tft_model_id, causal=None)}

def _combine_assets(per_asset: dict[str, dict[tuple[str, str], DiscResult]],
                    ) -> dict[tuple[str, str], DiscResult]:
    # A (construction, regime) cell discriminates iff a MAJORITY (>= half) of the
    # assets with informative data there discriminate — ranking strike on a majority
    # of coins shows the model is not architecturally strike-blind. Assets with no
    # informative data in a cell are skipped (one coin's missing history can't fail an
    # otherwise-fine model). Full per-asset evidence is kept in the JSON.
    keys = {cr for ad in per_asset.values() for cr in ad}
    out: dict[tuple[str, str], DiscResult] = {}
    for cr in keys:
        cells = [ad[cr] for ad in per_asset.values() if cr in ad]
        informative = [c for c in cells if c.n_informative > 0]
        n_disc = sum(1 for c in informative if c.discriminates)
        need = max(1, math.ceil(len(informative) / 2)) if informative else 1
        out[cr] = DiscResult(bool(informative) and n_disc >= need,
                             max((c.best_rel for c in cells), default=0.0),
                             sum(c.n_informative for c in cells), sum(c.n_pass for c in cells))
    return out

def _weak_flag(disc, thr) -> bool:
    r = disc.get(("clean", "in_dist"))
    return r is not None and thr.weak_rel_lo <= r.best_rel < thr.rel_threshold

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="v17 cohort viability triage — Phase 1 (read-only)")
    ap.add_argument("--config", default="configs/paper_crypto_v17_cohort.toml")
    ap.add_argument("--models-root", default="models")
    ap.add_argument("--data-dir", default="data/crypto")
    ap.add_argument("--assets", default="BTC,ETH")
    ap.add_argument("--interval", default="1h")
    ap.add_argument("--ann-vol", type=float, default=0.6)
    ap.add_argument("--tft-model-id", default="crypto_tft_v17")
    ap.add_argument("--out-dir", default="data/research")
    args = ap.parse_args(argv)
    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.crypto.data.store import CryptoDataStore
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
    from sibyl.domains.crypto.single_expert_predictor import SingleExpertPredictor
    store = CryptoDataStore(args.data_dir)
    extractor = CryptoFeatureExtractor(interval=args.interval)
    price_service = CryptoPriceService(store, interval=args.interval)
    as_of = datetime.now(UTC)

    def load_prices(asset):
        df = price_service.get_prices(asset, lookback_bars=400); df.attrs["asset"] = asset; return df

    def make_predictor(member: CohortMember):
        p = SingleExpertPredictor(model_id=member.model_id, models_root=args.models_root,
                                  architecture=member.architecture)
        def predict_prob(point, prices):
            seq = sequence_for(point, prices, extractor=extractor,
                               feature_cols=p.feature_cols, lookback=p.lookback, as_of=as_of)
            return float("nan") if seq is None else float(p.predict(seq).probability)
        def deadhead(grid, prices, *, thr):
            # REAL dead-head probe: build a sequence per distinct-strike clean/in_dist
            # point and check whether the model's output actually varies. Distinct
            # strikes give distinct inputs only if strike is encoded — input_feature_floor
            # (Task 7) catches the degenerate case where it is not.
            pts = [pt for pt in grid if pt.construction == "clean" and pt.regime == "in_dist"]
            seqs = [sequence_for(pt, prices, extractor=extractor, feature_cols=p.feature_cols,
                                 lookback=p.lookback, as_of=as_of) for pt in pts]
            seqs = [s for s in seqs if s is not None]
            if len(seqs) < 2:
                return None
            return deadhead_probe(lambda s: float(p.predict(s).probability), seqs,
                                  expert=getattr(p, "_expert", None), thr=thr)
        p.predict_prob = predict_prob  # type: ignore[attr-defined]
        p.deadhead = deadhead  # type: ignore[attr-defined]
        p.expert = getattr(p, "_expert", None)  # type: ignore[attr-defined]
        return p

    rep = run_triage(members=enumerate_cohort(args.config), assets=tuple(args.assets.split(",")),
                     windows=1, load_prices=load_prices, make_predictor=make_predictor,
                     cfg=GridConfig(), thr=Thresholds(), ann_vol=args.ann_vol, as_of=as_of,
                     tft_model_id=args.tft_model_id)
    out = Path(args.out_dir) / f"v17_cohort_triage_{as_of.strftime('%Y%m%dT%H%M%SZ')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rep, indent=1, default=str) + "\n")
    print(f"\nv17 triage → {out}")
    for mid, m in rep["models"].items():
        print(f"  {mid:28s} {m['verdict']}{' (weak)' if m['weak'] else ''}")
    print(f"  recommendation: {rep['summary']['recommendation']} — {rep['summary']['rationale']}\n")
    return 0

if __name__ == "__main__":
    sys.exit(main())
```
Note: the dead-head probe runs the real model on real distinct-strike sequences via the predictor's `.deadhead` hook (NOT a stub). `deadhead_probe`'s `predict_fn` is already typed `Callable[[Any], float]`, so `lambda s: float(p.predict(s).probability)` type-checks. `run_triage` itself imports no torch; the model calls live in the injected `make_predictor` closure.
- [ ] **Step 4: Full test file + mypy + ruff**
`env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py -v` → PASS.
`env -u VIRTUAL_ENV uv run --no-sync mypy scripts/triage_v17_cohort.py --ignore-missing-imports` → Success.
`env -u VIRTUAL_ENV uv run --no-sync ruff check scripts/triage_v17_cohort.py tests/unit/scripts/test_triage_v17_cohort.py && ruff format <both>` → clean.
- [ ] **Step 5: Commit** — `"feat(triage): Phase-1 orchestrator + CLI + JSON artifact"`

---

# PHASE 2 — causal mini-retrain (`scripts/triage_v17_retrain_probe.py`)

### Task 10: Serve-parity data slice (`build_serveparity_slice`, characterized)

**Files:** Create `scripts/triage_v17_retrain_probe.py`; Test `tests/unit/scripts/test_triage_v17_retrain_probe.py`.

**Interfaces — Produces:** `build_serveparity_slice(*, store, extractor, asset, feature_cols, lookback, n, strike_pcts, tte_days) -> tuple[np.ndarray, np.ndarray]` — reuses `build_bracket_training_set` (`training/bracket_sequences.py`) to produce `(X, y)` at SERVING-distribution strikes (far tails) + hourly TTE, the same clean `build_contract_sequence` construction.

- [ ] **Step 1: Characterize `build_bracket_training_set` signature**
```bash
env -u VIRTUAL_ENV uv run --no-sync python - <<'PY'
import inspect
from sibyl.domains.crypto.training import bracket_sequences as m
print(inspect.signature(m.build_bracket_training_set))
print([n for n in dir(m) if not n.startswith("__")])
PY
```
Map its parameters (strike sampling, expiry/horizon, price source) to the wrapper. If it does not expose serving-range strikes / hourly horizons, extend the wrapper to pass them (it accepts a strike list per its `_threshold_metadata`).
- [ ] **Step 2: Failing test (fake store/extractor via a monkeypatched build_bracket_training_set — torch-free)**
```python
import numpy as np
from scripts.triage_v17_retrain_probe import build_serveparity_slice

def test_slice_shape(monkeypatch):
    import scripts.triage_v17_retrain_probe as mod
    def fake_bbts(**kw):
        n = kw.get("n_samples", kw.get("n", 8))
        return np.zeros((n, 6, 4), np.float32), np.zeros((n,), np.float32), [{} for _ in range(n)]
    monkeypatch.setattr(mod, "build_bracket_training_set", fake_bbts)
    X, y = build_serveparity_slice(store=None, extractor=None, asset="BTC",
                                   feature_cols=None, lookback=6, n=8,
                                   strike_pcts=(0.6, 1.4), tte_days=(1/24,))
    assert X.shape[0] == 8 and y.shape[0] == 8 and X.ndim == 3
```
- [ ] **Step 3: Implement** (wire the real `build_bracket_training_set`; the wrapper adapts kwargs to the signature confirmed in Step 1)
```python
from __future__ import annotations
import numpy as np
from typing import Any
from sibyl.domains.crypto.training.bracket_sequences import build_bracket_training_set

def build_serveparity_slice(*, store: Any, extractor: Any, asset: str,
                            feature_cols: list[str] | None, lookback: int, n: int,
                            strike_pcts: tuple[float, ...], tte_days: tuple[float, ...]
                            ) -> tuple[np.ndarray, np.ndarray]:
    X, y, _meta = build_bracket_training_set(
        store=store, extractor=extractor, asset=asset, feature_cols=feature_cols,
        lookback=lookback, n_samples=n, strike_pcts=strike_pcts, tte_days=tte_days)
    return np.asarray(X, np.float32), np.asarray(y, np.float32)
```
- [ ] **Step 4: Verify pass. Step 5: Commit** — `"feat(triage): serve-parity training slice (serving-dist strikes + hourly TTE)"`

---

### Task 11: Throwaway TFT training loop (`train_probe_model`) + smoke test

**Interfaces — Produces:** `train_probe_model(X, y, *, architecture, feature_cols, out_dir, epochs=5, lr=1e-3) -> Path` — instantiates the architecture's torch module (via TFTTrainer's model builder), a few epochs BCE, saves a scratch checkpoint + minimal `train_meta.json` (`feature_cols`, `architecture`, `lookback`) so `SingleExpertPredictor` can load it. Writes ONLY under `out_dir` (scratch).

- [ ] **Step 1: Confirm the TFT module handle**
```bash
env -u VIRTUAL_ENV uv run --no-sync python - <<'PY'
import inspect
from sibyl.domains.crypto.tft_trainer import TFTTrainer
print([m for m in dir(TFTTrainer) if not m.startswith("__")])
print(inspect.getsource(TFTTrainer.train)[:1200])
PY
```
Identify how TFTTrainer builds its `nn.Module` and its expected checkpoint format (so the scratch checkpoint loads via `SingleExpertPredictor(architecture="tft")`). Reuse the trainer's module constructor; write a minimal loop rather than calling `train()` (which builds interleaved sequences).
- [ ] **Step 2: Smoke test (2 samples, 1 epoch, CPU — the ONLY torch test; skip if torch missing)**
```python
import numpy as np, pytest
torch = pytest.importorskip("torch")
from pathlib import Path
from scripts.triage_v17_retrain_probe import train_probe_model
from sibyl.domains.crypto.single_expert_predictor import SingleExpertPredictor

def test_train_probe_model_produces_loadable_checkpoint(tmp_path: Path):
    X = np.random.default_rng(0).normal(size=(4, 6, 8)).astype(np.float32)
    y = np.array([0, 1, 0, 1], np.float32)
    out = train_probe_model(X, y, architecture="tft",
                            feature_cols=[f"f{i}" for i in range(8)],
                            out_dir=tmp_path / "probe", epochs=1)
    assert (out / "train_meta.json").exists()
    pred = SingleExpertPredictor(model_id=out.name, models_root=str(out.parent), architecture="tft")
    p = pred.predict(X[0])
    assert 0.0 <= p.probability <= 1.0
```
- [ ] **Step 3: Implement** the minimal loop (exact module construction filled in from Step 1's output — instantiate TFTTrainer's module for `(lookback, n_features)`, `BCEWithLogitsLoss`, Adam, `epochs` passes over `(X, y)`, save `state_dict` + `train_meta.json`). Keep it CPU-safe and tiny; no tuning.
- [ ] **Step 4: Verify pass** (`pytest tests/unit/scripts/test_triage_v17_retrain_probe.py -v` — the smoke test runs if torch present).
- [ ] **Step 5: Commit** — `"feat(triage): throwaway TFT training loop → scratch checkpoint"`

---

### Task 12: Causal verdict + Phase-2 CLI

**Interfaces — Produces:** `causal_verdict(pre_discriminates: bool, post_discriminates: bool) -> dict` (`retrain_restores_discrimination = post and not pre`); `main(argv=None) -> int` — build slice → train scratch TFT → re-probe (Phase-1 `run_triage` on the scratch model over the OOD-strike regime) → write `..._causal.json`.

- [ ] **Step 1: Failing test (pure causal_verdict truth table)**
```python
from scripts.triage_v17_retrain_probe import causal_verdict

def test_causal_true_only_when_pre_flat_post_discriminates():
    assert causal_verdict(pre_discriminates=False, post_discriminates=True)["retrain_restores_discrimination"] is True
    assert causal_verdict(pre_discriminates=True, post_discriminates=True)["retrain_restores_discrimination"] is False
    assert causal_verdict(pre_discriminates=False, post_discriminates=False)["retrain_restores_discrimination"] is False
```
- [ ] **Step 2: Verify fail. Step 3: Implement `causal_verdict` + `main`** (main reuses Phase-1 `run_triage`/`sequence_for` by importing them from `scripts.triage_v17_cohort`; loads the pre-retrain TFT verdict from the latest Phase-1 JSON or re-probes it, trains the scratch model, re-probes it, writes the causal JSON with `pre_spread`/`post_spread` and the scope tag).
```python
def causal_verdict(*, pre_discriminates: bool, post_discriminates: bool) -> dict:
    return {"pre_discriminates": pre_discriminates, "post_discriminates": post_discriminates,
            "retrain_restores_discrimination": bool(post_discriminates and not pre_discriminates)}
```
- [ ] **Step 4: mypy + ruff + full Phase-2 test file** → clean/PASS.
- [ ] **Step 5: Commit** — `"feat(triage): Phase-2 causal verdict + CLI"`

---

### Task 13: Live runs on gmk + record findings (manual, not CI)

- [ ] **Step 1: Push + run Phase 1 against the 5 real models** (from a fresh gmk worktree, not the primary checkout)
```bash
git -C . push -u origin claude/v17-cohort-triage-2026-07-17
ssh gmk 'cd ~/sibyl && git fetch origin -q && git worktree add /tmp/v17-triage origin/claude/v17-cohort-triage-2026-07-17 2>/dev/null; \
  cd /tmp/v17-triage && export PATH=$HOME/.local/bin:$PATH; \
  uv run python scripts/triage_v17_cohort.py --data-dir ~/sibyl/data/crypto --models-root ~/sibyl/models'
```
Confirm: mamba reads `dead` or `probe_degenerate`; verdicts + spreads populated; only the one research JSON written.
- [ ] **Step 2: Run Phase 2 for TFT**
```bash
ssh gmk 'cd /tmp/v17-triage && export PATH=$HOME/.local/bin:$PATH; \
  uv run python scripts/triage_v17_retrain_probe.py --architecture tft --data-dir ~/sibyl/data/crypto'
```
Confirm: the scratch model trains, the causal verdict renders, NOTHING written under `~/sibyl/models` or the registry (`git -C ~/sibyl status` clean; scratch only under `data/research/triage_probe/`). Remove the gmk worktree when done (`git worktree remove /tmp/v17-triage`).
- [ ] **Step 3: Record the go/no-go** — write the per-model verdicts + the causal result + the headline recommendation into the session summary and a memory entry, so the retrain-vs-rearchitect decision is captured with its evidence. This closes triage; the retrain-or-rearchitect build is the NEXT, separately-planned deliverable.

---

## Self-Review

**Spec coverage (rev 3):**
- Dual clean/interleaved probe → Tasks 2 (`sequence_for`), 3 (grid), 8 (classify `construction_flat`). ✓
- Reference-normalized dense grid → Tasks 3 + 4 (`reference_spread`) + 6 (`aggregate` informative-only). ✓
- Shape/monotonicity → Task 5 (`strike_stats` spearman/mono) + 6 (pass gate). ✓
- Robust majority aggregation (not MAX) → Task 6. ✓
- Separated OOD axes → Task 3 (`ood_strike`/`ood_tte`). ✓
- Input-guarded dead-head → Task 7. ✓
- Weak as own class → Task 8 `classify`. ✓
- Panel recommendation rule (asymmetry fix + scope tag) → Task 8 `summarize` + its tests. ✓
- Phase 2 causal mini-retrain (TFT, throwaway, scratch-only) → Tasks 10–12. ✓
- Read-only Phase 1 / throwaway Phase 2 constraints → Global Constraints + Task 13 verification. ✓

**Placeholder scan:** The two external unknowns (extractor TTE key; `build_bracket_training_set` + TFT-module signatures) are each resolved by an explicit characterization step (2 Step 3a, 10 Step 1, 11 Step 1) that prints the real signature before the code depends on it — not left as TBD. Task 11/12 implementation bodies are described where a signature must be confirmed live first; every pure unit has full test+code.

**Type consistency:** `ProbePoint`(strike,tte_days,regime,construction), `BucketStat`, `DiscResult`, `Verdict`, `Thresholds`, `GridConfig`, `DeadHeadStats`, `CohortMember` names/fields are identical across tasks. `aggregate` keys on (construction,regime); `run_triage` strips the asset prefix via `_aggregate_multi_asset` before calling it (Task 9) — consistent with Task 6's key format. `classify` consumes the `(construction,regime)→DiscResult` map + `DeadHeadStats|None` + `weak_flag`. `summarize(verdicts, tft_model_id, causal)` matches its Task-8 tests and the Phase-2 caller. `deadhead_probe`'s `predict_fn: Callable[[Any], float]` covers both the sequence-based (Task 7) and stand-in (Task 9) callers.
