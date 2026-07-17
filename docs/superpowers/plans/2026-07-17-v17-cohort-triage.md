# v17 Cohort Model-Viability Triage — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a read-only diagnostic that classifies each of the 5 v17 crypto-cohort DL models as `viable` / `ood_flat` / `structurally_flat` / `dead`, producing the evidence to choose retrain (candidate 1) vs re-architecture (candidate 4) vs shelve.

**Architecture:** One committed script `scripts/triage_v17_cohort.py` decomposed into pure, torch-free units (grid/spread/aggregate/classify/summarize) plus thin I/O adapters that reuse the *identical* serve-time `build_contract_sequence` + `_boundary_metadata` mechanism so a "flat" result cannot be a harness artifact. Two probes per model: (A) an in-distribution-vs-serving-OOD strike-discrimination sweep, (B) a dead-head check. Emits a `data/research/*.json` artifact + a human summary table.

**Tech Stack:** Python 3.13, numpy, pandas, existing `sibyl.domains.crypto` modules (`SingleExpertPredictor`, `build_contract_sequence`, `CryptoFeatureExtractor`, `CryptoPriceService`, `CryptoDataStore`), pytest. No new dependencies.

## Global Constraints

- **Read-only.** The script loads model artifacts and runs forward passes only. It writes exactly ONE file: `data/research/v17_cohort_triage_<ISO8601>.json`. It MUST NOT write any model/calibrator sidecar, `validator_decisions.jsonl`, or any `alpha_event_ledger` row, and MUST NOT import or invoke the serving/recording path (`CohortShadowDaemon.run_forever`, `CohortShadowRunner.record_*`, `LiveTrader`).
- **No shared-module edits.** Do NOT modify `event_ladder.py`, `bracket_scan.py`, `crypto_bracket_fields.py`, `sequence_builder.py`, `single_expert_predictor.py`, or the cohort daemon — they also serve the production P1b stream + the mandatory live-confirmation gate. All new code lives in `scripts/triage_v17_cohort.py` and its test.
- **Torch-free unit tests.** Every unit test injects a fake predictor / fake price frame / fake sequence-builder. No test loads a real model, imports torch, or reaches gmk. The only real-model exercise is the manual live smoke (Task 8), which is NOT a CI test.
- **Reuse, never re-implement, the serve path.** Sequence construction calls the real `build_contract_sequence`; boundary metadata replicates `cohort_shadow_daemon.py::_boundary_metadata` verbatim (strike + `price_above` type). Threshold defaults: `flat_spread=1e-3` (= the daemon's `FLAT_SWEEP_EPS`), `discriminates_spread=0.05`, `dead_var=1e-6`. Raw spreads are ALWAYS reported so verdicts are auditable, not threshold-brittle.
- **Runs where artifacts + price data live** (gmk primary; `models/` + `CryptoPriceService` reachable). Committed so it re-runs anywhere the crypto data store is populated; it is the acceptance test for a later candidate-1 retrain.

## File Structure

- **Create:** `scripts/triage_v17_cohort.py` — the entire diagnostic (units + `main`).
- **Create:** `tests/unit/scripts/test_triage_v17_cohort.py` — pure-unit tests.
- **Emits (runtime, gitignored):** `data/research/v17_cohort_triage_<ts>.json`.
- **Reads (never modifies):** `configs/paper_crypto_v17_cohort.toml`, `models/crypto_*_v17/train_meta.json`, the crypto data store.

Reference files to READ while implementing (do not edit):
- `scripts/run_crypto_v17_cohort_shadow.py:82-96` — the exact store/extractor/price-service construction to mirror.
- `src/sibyl/domains/crypto/cohort_shadow_daemon.py:449-461` (`_sequences_for_market`), `:491-510` (`_boundary_metadata`), `:433-435` (`_load_context`) — the serve-time sequence-build call to mirror.
- `src/sibyl/domains/crypto/sequence_builder.py:47-58` — `build_contract_sequence` signature.
- `src/sibyl/domains/crypto/single_expert_predictor.py:163-199` (ctor + `feature_cols`/`lookback`), `:355` (`predict`).

---

### Task 1: Scaffold + cohort enumeration

**Files:**
- Create: `scripts/triage_v17_cohort.py`
- Test: `tests/unit/scripts/test_triage_v17_cohort.py`

**Interfaces:**
- Produces: `CohortMember(model_id: str, architecture: str)` (frozen dataclass); `enumerate_cohort(config_path: str | Path) -> list[CohortMember]` — parses the `[[member]]` blocks of `configs/paper_crypto_v17_cohort.toml` (each has `model_id` + `architecture`).

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/scripts/test_triage_v17_cohort.py
from __future__ import annotations

from pathlib import Path

from scripts.triage_v17_cohort import CohortMember, enumerate_cohort


def test_enumerate_cohort_parses_members(tmp_path: Path):
    toml = tmp_path / "cohort.toml"
    toml.write_text(
        '[[member]]\nmodel_id = "crypto_tft_v17"\narchitecture = "tft"\n'
        '[[member]]\nmodel_id = "crypto_mamba_v17"\narchitecture = "mamba"\n'
    )
    members = enumerate_cohort(toml)
    assert members == [
        CohortMember("crypto_tft_v17", "tft"),
        CohortMember("crypto_mamba_v17", "mamba"),
    ]
```

- [ ] **Step 2: Run test to verify it fails**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py::test_enumerate_cohort_parses_members -v`
Expected: FAIL with `ModuleNotFoundError` / `ImportError: cannot import name 'CohortMember'`.

- [ ] **Step 3: Write minimal implementation**

```python
# scripts/triage_v17_cohort.py
"""Read-only viability triage for the v17 crypto DL cohort.

Classifies each cohort model by whether it discriminates strike in the
distribution it was TRAINED on (±5% strikes, 1/7/30d) vs the SERVING
distribution (far tails, minutes-hours). Decides retrain (candidate 1) vs
re-architecture (candidate 4). Writes ONE research JSON; never touches a
model, the serving path, or the measurement stream. See
docs/superpowers/specs/2026-07-17-v17-cohort-triage-design.md.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CohortMember:
    model_id: str
    architecture: str


def enumerate_cohort(config_path: str | Path) -> list[CohortMember]:
    """Parse the cohort TOML into its ``[[member]]`` list."""
    data = tomllib.loads(Path(config_path).read_text())
    return [
        CohortMember(m["model_id"], m["architecture"])
        for m in data.get("member", [])
    ]
```

- [ ] **Step 4: Run test to verify it passes**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git -C . add scripts/triage_v17_cohort.py tests/unit/scripts/test_triage_v17_cohort.py
git -C . commit -m "feat(triage): v17 cohort enumeration scaffold"
```

---

### Task 2: Characterize + build the serve-path sequence adapter (`sequence_for`)

This task resolves the ONE externally-uncertain mechanism — how a controlled strike (moneyness) AND a controlled event-TTE flow into a built sequence — by pinning it in an executable characterization test against the real extractor, then wrapping it as `sequence_for`. The strike axis is certain (via `metadata.extra["strike"]`); the TTE axis is confirmed here.

**Files:**
- Modify: `scripts/triage_v17_cohort.py`
- Test: `tests/unit/scripts/test_triage_v17_cohort.py`

**Interfaces:**
- Produces:
  - `ProbePoint(strike: float, tte_days: float, regime: str)` (frozen; `regime ∈ {"in_dist","ood"}`).
  - `boundary_metadata(asset: str, strike: float) -> ContractMetadata` — replicates `cohort_shadow_daemon.py::_boundary_metadata` (domain `"crypto"`, `contract_type="price_above"`, `extra={"asset": asset, "strike": strike, "direction": "above"}`).
  - `sequence_for(point, prices, *, extractor, feature_cols, lookback, as_of) -> np.ndarray | None` — calls the real `build_contract_sequence`, deriving the per-point `as_of`/expiry so the built sequence's `tte_days` equals `point.tte_days` and its moneyness equals `log(spot / point.strike)`.

- [ ] **Step 1: Write the characterization test (uses the REAL extractor, a synthetic price frame — no model, no torch)**

```python
import numpy as np
import pandas as pd
from datetime import UTC, datetime

from scripts.triage_v17_cohort import ProbePoint, boundary_metadata, sequence_for


def _synth_prices(n: int = 400, spot: float = 60_000.0) -> pd.DataFrame:
    # Deterministic gentle random walk so feature extraction has real history.
    rng = np.random.default_rng(0)
    steps = rng.normal(0, spot * 0.001, size=n).cumsum()
    close = spot + steps - steps[-1]  # end exactly at `spot`
    ts = pd.date_range("2026-07-01", periods=n, freq="h", tz="UTC")
    return pd.DataFrame(
        {"timestamp": ts, "open": close, "high": close * 1.001,
         "low": close * 0.999, "close": close, "volume": 1000.0}
    )


def test_boundary_metadata_shape():
    meta = boundary_metadata("BTC", 54_000.0)
    assert meta.contract_type == "price_above"
    assert meta.extra["strike"] == 54_000.0
    assert meta.extra["direction"] == "above"
    assert meta.extra["asset"] == "BTC"


def test_sequence_for_moneyness_tracks_strike():
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

    prices = _synth_prices(spot=60_000.0)
    extractor = CryptoFeatureExtractor(interval="1h")
    feature_cols = list(extractor.feature_names()) if hasattr(extractor, "feature_names") else None
    lookback = 64
    as_of = datetime(2026, 7, 17, tzinfo=UTC)

    near = sequence_for(ProbePoint(57_000.0, 1.0, "in_dist"), prices,
                        extractor=extractor, feature_cols=feature_cols,
                        lookback=lookback, as_of=as_of)
    far = sequence_for(ProbePoint(40_000.0, 1.0, "in_dist"), prices,
                       extractor=extractor, feature_cols=feature_cols,
                       lookback=lookback, as_of=as_of)

    assert near is not None and far is not None
    assert near.ndim == 2 and near.shape[0] == lookback
    # The sequences MUST differ (strike is an input); if identical the harness
    # is broken and no model verdict would be trustworthy.
    assert not np.array_equal(near, far)
```

- [ ] **Step 2: Run to verify it fails**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py::test_sequence_for_moneyness_tracks_strike -v`
Expected: FAIL (`ImportError: cannot import name 'sequence_for'`).

- [ ] **Step 3: Implement, mirroring the daemon's build call**

Read `cohort_shadow_daemon.py:449-461` and `:491-510` first, then:

```python
import numpy as np
import pandas as pd
from datetime import datetime, timedelta
from typing import Any

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.sequence_builder import build_contract_sequence


@dataclass(frozen=True)
class ProbePoint:
    strike: float
    tte_days: float
    regime: str  # "in_dist" | "ood"


def boundary_metadata(asset: str, strike: float) -> ContractMetadata:
    """Threshold metadata at ``strike`` — mirrors CohortShadowDaemon._boundary_metadata."""
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id=f"{asset}-boundary-{strike}",
        extra={"asset": asset, "strike": float(strike), "direction": "above"},
    )


def sequence_for(
    point: ProbePoint,
    prices: pd.DataFrame,
    *,
    extractor: Any,
    feature_cols: list[str] | None,
    lookback: int,
    as_of: datetime,
) -> np.ndarray | None:
    """Build ONE serve-parity sequence at a controlled strike + TTE.

    The event TTE is encoded by stamping the contract expiry on the metadata
    at ``as_of + tte_days`` (the extractor derives days-to-expiry from it).
    Uses the identical build_contract_sequence the daemon serves with.
    """
    meta = boundary_metadata(_asset_of(prices), point.strike)
    expiry = as_of + timedelta(days=point.tte_days)
    meta.extra["expiry_ts"] = expiry.timestamp()  # confirm key in Step 3a
    names = feature_cols if feature_cols is not None else _default_feature_names(extractor)
    return build_contract_sequence(
        extractor=extractor,
        prices=prices,
        metadata=meta,
        as_of=as_of,
        lookback=lookback,
        feature_names=names,
    )
```

- [ ] **Step 3a: Confirm the TTE key + feature-name accessor against the real extractor**

Run a one-off probe to pin the exact expiry key the extractor reads and the feature-name accessor (they are the only guesses above):

```bash
env -u VIRTUAL_ENV uv run --no-sync python - <<'PY'
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
ex = CryptoFeatureExtractor(interval="1h")
print("feature-name accessor:", [a for a in dir(ex) if "feature" in a.lower()])
import inspect, sibyl.domains.crypto.features.extractor as m
src = inspect.getsource(m)
for key in ("expiry_ts", "expiry", "close_time", "tte_days", "days_to"):
    print(key, "->", src.count(key))
PY
```
Adjust `meta.extra["expiry_ts"]` to the real key and `_default_feature_names` to the real accessor (helpers below). If the extractor derives TTE from a Kalshi-event field NOT settable via metadata, fall back: fix TTE at each `point.tte_days` is unreachable → run the strike sweep at the model's native TTE only and set `ProbePoint.tte_days` to a sentinel; the STRIKE-discrimination result is still the decisive candidate-1-vs-4 signal (record this fallback in the artifact's `notes`).

```python
def _asset_of(prices: pd.DataFrame) -> str:
    return str(prices.attrs.get("asset", "BTC"))


def _default_feature_names(extractor: Any) -> list[str] | None:
    for attr in ("feature_names", "feature_cols", "names"):
        val = getattr(extractor, attr, None)
        if callable(val):
            val = val()
        if val:
            return list(val)
    return None
```

- [ ] **Step 4: Run to verify it passes**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py -k "boundary_metadata or moneyness_tracks_strike" -v`
Expected: PASS (both sequences build and differ by strike).

- [ ] **Step 5: Commit**

```bash
git -C . add scripts/triage_v17_cohort.py tests/unit/scripts/test_triage_v17_cohort.py
git -C . commit -m "feat(triage): serve-parity sequence adapter (strike+TTE control, characterized)"
```

---

### Task 3: Probe grid (`build_probe_grid`)

**Files:**
- Modify: `scripts/triage_v17_cohort.py`
- Test: `tests/unit/scripts/test_triage_v17_cohort.py`

**Interfaces:**
- Produces: `GridConfig` (frozen: `in_dist_strike_pcts=(0.95,1.0,1.05)`, `ood_strike_pcts=(0.55,0.70,0.87,1.13,1.30,1.45)`, `in_dist_tte_days=(1.0,7.0,30.0)`, `ood_tte_days=(0.0035,0.042)` [5 min, 1 h]); `build_probe_grid(spot: float, cfg: GridConfig) -> list[ProbePoint]`.

- [ ] **Step 1: Write the failing test**

```python
from scripts.triage_v17_cohort import GridConfig, build_probe_grid


def test_build_probe_grid_regimes_and_strikes():
    cfg = GridConfig()
    grid = build_probe_grid(60_000.0, cfg)
    in_dist = [p for p in grid if p.regime == "in_dist"]
    ood = [p for p in grid if p.regime == "ood"]
    # in-dist strikes are the ±5% band times the in-dist TTEs
    assert {round(p.strike) for p in in_dist} == {57_000, 60_000, 63_000}
    assert len(in_dist) == 3 * 3  # 3 strikes × 3 TTEs
    assert len(ood) == 6 * 2      # 6 strikes × 2 TTEs
    # OOD spans far tails
    assert min(p.strike for p in ood) < 40_000 < 90_000 < max(p.strike for p in ood) or \
           min(p.strike for p in ood) < 40_000  # at least the deep low tail present
```

- [ ] **Step 2: Run to verify it fails**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py::test_build_probe_grid_regimes_and_strikes -v`
Expected: FAIL (`cannot import name 'GridConfig'`).

- [ ] **Step 3: Implement**

```python
@dataclass(frozen=True)
class GridConfig:
    in_dist_strike_pcts: tuple[float, ...] = (0.95, 1.00, 1.05)
    ood_strike_pcts: tuple[float, ...] = (0.55, 0.70, 0.87, 1.13, 1.30, 1.45)
    in_dist_tte_days: tuple[float, ...] = (1.0, 7.0, 30.0)
    ood_tte_days: tuple[float, ...] = (5 / (60 * 24), 1 / 24)  # 5 min, 1 h


def build_probe_grid(spot: float, cfg: GridConfig) -> list[ProbePoint]:
    pts: list[ProbePoint] = []
    for pct in cfg.in_dist_strike_pcts:
        for tte in cfg.in_dist_tte_days:
            pts.append(ProbePoint(spot * pct, tte, "in_dist"))
    for pct in cfg.ood_strike_pcts:
        for tte in cfg.ood_tte_days:
            pts.append(ProbePoint(spot * pct, tte, "ood"))
    return pts
```

- [ ] **Step 4: Run to verify it passes**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py::test_build_probe_grid_regimes_and_strikes -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git -C . add scripts/triage_v17_cohort.py tests/unit/scripts/test_triage_v17_cohort.py
git -C . commit -m "feat(triage): probe grid (in-dist + serving-OOD strikes × TTEs)"
```

---

### Task 4: Spread metric + cross-asset aggregation (`strike_spread`, `aggregate_spreads`)

**Files:**
- Modify: `scripts/triage_v17_cohort.py`
- Test: `tests/unit/scripts/test_triage_v17_cohort.py`

**Interfaces:**
- Produces:
  - `strike_spread(probs: list[float | None], grid: list[ProbePoint]) -> dict[str, dict[str, float]]` — returns `{regime: {tte_label: max_minus_min}}` over the strike axis (probs aligned to grid order; `None` probs excluded per bucket). `tte_label` = `f"{tte}d"`.
  - `AggSpread(in_dist: float, ood: float, flat_everywhere: bool)` (frozen).
  - `aggregate_spreads(by_asset: dict[str, dict[str, dict[str, float]]], *, flat_spread: float) -> AggSpread` — `in_dist = max` over {assets × in-dist tte buckets}, `ood = max` over {assets × ood buckets}, `flat_everywhere = in_dist < flat_spread and ood < flat_spread`.

- [ ] **Step 1: Write the failing tests**

```python
from scripts.triage_v17_cohort import (
    AggSpread, ProbePoint, aggregate_spreads, strike_spread,
)


def test_strike_spread_buckets_by_regime_and_tte():
    grid = [
        ProbePoint(57_000, 1.0, "in_dist"),
        ProbePoint(60_000, 1.0, "in_dist"),
        ProbePoint(63_000, 1.0, "in_dist"),
        ProbePoint(40_000, 1 / 24, "ood"),
        ProbePoint(90_000, 1 / 24, "ood"),
    ]
    probs = [0.9, 0.5, 0.1, 0.0, 0.0]  # discriminates in-dist, flat OOD
    out = strike_spread(probs, grid)
    assert round(out["in_dist"]["1.0d"], 6) == 0.8
    assert round(out["ood"][f"{1/24}d"], 6) == 0.0


def test_aggregate_spreads_takes_max_and_flags_flat():
    by_asset = {
        "BTC": {"in_dist": {"1.0d": 0.8}, "ood": {"1h": 0.0}},
        "ETH": {"in_dist": {"1.0d": 0.2}, "ood": {"1h": 0.0}},
    }
    agg = aggregate_spreads(by_asset, flat_spread=1e-3)
    assert agg.in_dist == 0.8 and agg.ood == 0.0
    assert agg.flat_everywhere is False

    flat = aggregate_spreads(
        {"BTC": {"in_dist": {"1.0d": 0.0}, "ood": {"1h": 0.0}}}, flat_spread=1e-3
    )
    assert flat.flat_everywhere is True
```

- [ ] **Step 2: Run to verify they fail**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py -k "strike_spread or aggregate_spreads" -v`
Expected: FAIL (`cannot import name 'strike_spread'`).

- [ ] **Step 3: Implement**

```python
def strike_spread(
    probs: list[float | None], grid: list[ProbePoint]
) -> dict[str, dict[str, float]]:
    buckets: dict[str, dict[str, list[float]]] = {}
    for p, pt in zip(probs, grid, strict=True):
        if p is None:
            continue
        label = f"{pt.tte_days}d"
        buckets.setdefault(pt.regime, {}).setdefault(label, []).append(float(p))
    return {
        regime: {lbl: (max(vs) - min(vs) if vs else 0.0) for lbl, vs in by_tte.items()}
        for regime, by_tte in buckets.items()
    }


@dataclass(frozen=True)
class AggSpread:
    in_dist: float
    ood: float
    flat_everywhere: bool


def aggregate_spreads(
    by_asset: dict[str, dict[str, dict[str, float]]], *, flat_spread: float
) -> AggSpread:
    def _max(regime: str) -> float:
        vals = [
            v
            for asset in by_asset.values()
            for v in asset.get(regime, {}).values()
        ]
        return max(vals) if vals else 0.0

    in_dist, ood = _max("in_dist"), _max("ood")
    return AggSpread(in_dist, ood, in_dist < flat_spread and ood < flat_spread)
```

- [ ] **Step 4: Run to verify they pass**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py -k "strike_spread or aggregate_spreads" -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git -C . add scripts/triage_v17_cohort.py tests/unit/scripts/test_triage_v17_cohort.py
git -C . commit -m "feat(triage): strike-spread metric + cross-asset aggregation"
```

---

### Task 5: Dead-head probe (`deadhead_probe`)

**Files:**
- Modify: `scripts/triage_v17_cohort.py`
- Test: `tests/unit/scripts/test_triage_v17_cohort.py`

**Interfaces:**
- Produces:
  - `DeadHeadStats(output_variance: float, final_layer_l2: float | None, saturated: bool | None, dead: bool)` (frozen).
  - `deadhead_probe(predict_fn: Callable[[np.ndarray], float], sequences: list[np.ndarray], *, expert: Any = None, dead_var: float = 1e-6) -> DeadHeadStats` — `output_variance` = variance of `predict_fn` over distinct-moneyness `sequences`; `dead = output_variance < dead_var`. `final_layer_l2`/`saturated` are best-effort from `expert` (`.named_parameters()` via `expert` or `expert.model`); `None` when unreachable. The output-invariance test is the decisive, architecture-agnostic signal.

- [ ] **Step 1: Write the failing tests (fake predict_fn — no torch)**

```python
import numpy as np
from scripts.triage_v17_cohort import deadhead_probe


def test_deadhead_constant_output_is_dead():
    seqs = [np.full((8, 4), i, dtype=float) for i in range(5)]
    stats = deadhead_probe(lambda s: 0.42, seqs, dead_var=1e-6)
    assert stats.dead is True
    assert stats.output_variance == 0.0
    assert stats.final_layer_l2 is None  # no expert supplied


def test_deadhead_varying_output_is_alive():
    seqs = [np.full((8, 4), i, dtype=float) for i in range(5)]
    stats = deadhead_probe(lambda s: float(s.mean()), seqs, dead_var=1e-6)
    assert stats.dead is False
    assert stats.output_variance > 0.0
```

- [ ] **Step 2: Run to verify they fail**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py -k deadhead -v`
Expected: FAIL (`cannot import name 'deadhead_probe'`).

- [ ] **Step 3: Implement**

```python
from collections.abc import Callable


@dataclass(frozen=True)
class DeadHeadStats:
    output_variance: float
    final_layer_l2: float | None
    saturated: bool | None
    dead: bool


def deadhead_probe(
    predict_fn: Callable[[np.ndarray], float],
    sequences: list[np.ndarray],
    *,
    expert: Any = None,
    dead_var: float = 1e-6,
) -> DeadHeadStats:
    outs = np.array([float(predict_fn(s)) for s in sequences], dtype=float)
    var = float(outs.var())
    l2, saturated = _final_layer_stats(expert)  # best-effort, None on failure
    return DeadHeadStats(var, l2, saturated, dead=var < dead_var)


def _final_layer_stats(expert: Any) -> tuple[float | None, bool | None]:
    if expert is None:
        return None, None
    try:
        module = getattr(expert, "model", expert)
        params = list(module.named_parameters())
        if not params:
            return None, None
        last_w = [p for n, p in params if p.ndim >= 1][-1]
        return float(last_w.detach().float().norm().item()), None
    except Exception:  # noqa: BLE001 — diagnostic best-effort, never fatal
        return None, None
```

- [ ] **Step 4: Run to verify they pass**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py -k deadhead -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git -C . add scripts/triage_v17_cohort.py tests/unit/scripts/test_triage_v17_cohort.py
git -C . commit -m "feat(triage): dead-head probe (output-invariance + best-effort weight L2)"
```

---

### Task 6: Classification + cohort recommendation (`classify`, `summarize`)

**Files:**
- Modify: `scripts/triage_v17_cohort.py`
- Test: `tests/unit/scripts/test_triage_v17_cohort.py`

**Interfaces:**
- Produces:
  - `Thresholds(flat_spread=1e-3, discriminates_spread=0.05, dead_var=1e-6)` (frozen).
  - `Verdict(label: str, weak: bool)` — `label ∈ {"viable","ood_flat","structurally_flat","dead"}`.
  - `classify(agg: AggSpread, deadhead: DeadHeadStats | None, thr: Thresholds) -> Verdict` (pure, the spec truth table).
  - `summarize(verdicts: dict[str, Verdict]) -> dict[str, Any]` — `{viable, ood_flat, structurally_flat, dead, n_retrain_viable, recommendation, rationale}` per the spec rule.

- [ ] **Step 1: Write the failing tests (the full truth table)**

```python
from scripts.triage_v17_cohort import (
    AggSpread, DeadHeadStats, Thresholds, Verdict, classify, summarize,
)

THR = Thresholds()


def test_classify_ood_flat():
    v = classify(AggSpread(0.8, 0.0, False), None, THR)
    assert v == Verdict("ood_flat", weak=False)


def test_classify_structurally_flat_weak():
    v = classify(AggSpread(0.01, 0.0, False), None, THR)  # weak band, not flat_everywhere
    assert v == Verdict("structurally_flat", weak=True)


def test_classify_dead():
    agg = AggSpread(0.0, 0.0, True)
    v = classify(agg, DeadHeadStats(0.0, None, None, dead=True), THR)
    assert v == Verdict("dead", weak=False)


def test_classify_structurally_flat_not_dead():
    agg = AggSpread(0.0, 0.0, True)
    v = classify(agg, DeadHeadStats(0.02, None, None, dead=False), THR)
    assert v == Verdict("structurally_flat", weak=False)


def test_classify_viable():
    v = classify(AggSpread(0.6, 0.4, False), None, THR)
    assert v == Verdict("viable", weak=False)


def test_summarize_recommends_candidate_1():
    verdicts = {
        "a": Verdict("ood_flat", False), "b": Verdict("ood_flat", False),
        "c": Verdict("ood_flat", False), "d": Verdict("dead", False),
        "e": Verdict("structurally_flat", False),
    }
    s = summarize(verdicts)
    assert s["n_retrain_viable"] == 3
    assert s["recommendation"] == "candidate_1"


def test_summarize_recommends_candidate_4():
    verdicts = {k: Verdict("structurally_flat", False) for k in "abc"}
    verdicts["d"] = Verdict("dead", False)
    verdicts["e"] = Verdict("dead", False)
    s = summarize(verdicts)
    assert s["recommendation"] == "candidate_4"
```

- [ ] **Step 2: Run to verify they fail**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py -k "classify or summarize" -v`
Expected: FAIL (`cannot import name 'Thresholds'`).

- [ ] **Step 3: Implement**

```python
@dataclass(frozen=True)
class Thresholds:
    flat_spread: float = 1e-3
    discriminates_spread: float = 0.05
    dead_var: float = 1e-6


@dataclass(frozen=True)
class Verdict:
    label: str
    weak: bool


def classify(agg: AggSpread, deadhead: DeadHeadStats | None, thr: Thresholds) -> Verdict:
    discriminates_in = agg.in_dist >= thr.discriminates_spread
    discriminates_ood = agg.ood >= thr.discriminates_spread
    weak = thr.flat_spread <= agg.in_dist < thr.discriminates_spread
    if discriminates_in and discriminates_ood:
        return Verdict("viable", weak=False)
    if discriminates_in and not discriminates_ood:
        return Verdict("ood_flat", weak=False)
    # not discriminating in-distribution → flat or weak
    if agg.flat_everywhere and deadhead is not None and deadhead.dead:
        return Verdict("dead", weak=weak)
    return Verdict("structurally_flat", weak=weak)


def summarize(verdicts: dict[str, Verdict]) -> dict[str, Any]:
    by = {lbl: [m for m, v in verdicts.items() if v.label == lbl]
          for lbl in ("viable", "ood_flat", "structurally_flat", "dead")}
    n_retrain_viable = len(by["ood_flat"]) + len(by["viable"])
    n_dead = len(by["dead"])
    n_struct = len(by["structurally_flat"])
    if n_retrain_viable >= 3 and n_dead <= 1:
        rec = "candidate_1"
    elif n_struct >= 3:
        rec = "candidate_4"
    elif n_retrain_viable == 0:
        rec = "shelve"
    else:
        rec = "mixed"
    return {
        **by,
        "n_retrain_viable": n_retrain_viable,
        "recommendation": rec,
        "rationale": (
            f"{n_retrain_viable} retrain-viable (discriminate in-dist), "
            f"{n_struct} structurally flat, {n_dead} dead"
        ),
    }
```

- [ ] **Step 4: Run to verify they pass**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py -k "classify or summarize" -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git -C . add scripts/triage_v17_cohort.py tests/unit/scripts/test_triage_v17_cohort.py
git -C . commit -m "feat(triage): model classification + cohort recommendation rule"
```

---

### Task 7: `main` wiring + JSON artifact + end-to-end fixture test

**Files:**
- Modify: `scripts/triage_v17_cohort.py`
- Test: `tests/unit/scripts/test_triage_v17_cohort.py`

**Interfaces:**
- Produces: `run_triage(*, members, assets, load_prices, make_predictor, cfg, thr, as_of) -> dict` — the injectable orchestrator (all I/O injected so it is torch-free-testable); `main(argv=None) -> int` — the CLI that wires real `SingleExpertPredictor` / `CryptoPriceService` and writes the JSON.

- [ ] **Step 1: Write the end-to-end fixture test (fake predictor + fake prices — torch-free)**

```python
import numpy as np
import pandas as pd
from datetime import UTC, datetime

from scripts.triage_v17_cohort import CohortMember, GridConfig, Thresholds, run_triage


def _fake_prices(asset: str) -> pd.DataFrame:
    df = pd.DataFrame({"timestamp": pd.date_range("2026-07-01", periods=200, freq="h", tz="UTC"),
                       "close": np.linspace(59_000, 60_000, 200)})
    df.attrs["asset"] = asset
    return df


class _FakePredictor:
    """Discriminates strike in-dist (tte<=30d), flat OOD (tte<1d)."""
    lookback = 8
    feature_cols = None

    def __init__(self, model_id: str):
        self.model_id = model_id
        self._expert = None

    def predict_prob(self, point, prices) -> float:
        spot = float(prices["close"].iloc[-1])
        m = point.strike / spot
        if point.tte_days >= 1.0:      # in-distribution regime → responds to strike
            return max(0.0, min(1.0, 1.5 - m))
        return 0.5                     # OOD regime → flat


def test_run_triage_end_to_end_classifies_ood_flat():
    members = [CohortMember(f"crypto_m{i}_v17", "tft") for i in range(3)]
    report = run_triage(
        members=members,
        assets=("BTC", "ETH"),
        load_prices=_fake_prices,
        make_predictor=lambda m: _FakePredictor(m.model_id),
        cfg=GridConfig(),
        thr=Thresholds(),
        as_of=datetime(2026, 7, 17, tzinfo=UTC),
    )
    assert set(report["models"]) == {m.model_id for m in members}
    for mid in report["models"]:
        assert report["models"][mid]["verdict"] == "ood_flat"
    assert report["summary"]["recommendation"] == "candidate_1"
    assert "generated_at" in report
```

Note: `run_triage` calls `make_predictor(member)` and expects the returned object to expose `.predict_prob(point, prices) -> float` (the CLI adapter wraps the real `SingleExpertPredictor` so `.predict_prob` builds the sequence via `sequence_for` and calls `.predict(seq).probability`). This keeps `run_triage` free of `build_contract_sequence`/torch.

- [ ] **Step 2: Run to verify it fails**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py::test_run_triage_end_to_end_classifies_ood_flat -v`
Expected: FAIL (`cannot import name 'run_triage'`).

- [ ] **Step 3: Implement `run_triage` + `main`**

```python
import argparse
import json
import sys
from datetime import UTC, datetime


def run_triage(*, members, assets, load_prices, make_predictor, cfg, thr, as_of) -> dict:
    prices_by_asset = {a: load_prices(a) for a in assets}
    spot = {a: float(prices_by_asset[a]["close"].iloc[-1]) for a in assets}
    grids = {a: build_probe_grid(spot[a], cfg) for a in assets}

    verdicts: dict[str, Verdict] = {}
    models_out: dict[str, Any] = {}
    for member in members:
        pred = make_predictor(member)
        by_asset_spread: dict[str, dict[str, dict[str, float]]] = {}
        last_seqs: list[np.ndarray] = []
        for a in assets:
            grid = grids[a]
            probs = [pred.predict_prob(pt, prices_by_asset[a]) for pt in grid]
            by_asset_spread[a] = strike_spread(probs, grid)
        agg = aggregate_spreads(by_asset_spread, flat_spread=thr.flat_spread)
        dh = None
        if agg.flat_everywhere:
            a0 = assets[0]
            seqs = [pt for pt in grids[a0]]  # distinct-moneyness points
            dh = deadhead_probe(
                lambda pt, p=prices_by_asset[a0], m=pred: m.predict_prob(pt, p),
                seqs, expert=getattr(pred, "_expert", None), dead_var=thr.dead_var,
            )
        v = classify(agg, dh, thr)
        verdicts[member.model_id] = v
        models_out[member.model_id] = {
            "per_asset": by_asset_spread,
            "agg": {"in_dist": agg.in_dist, "ood": agg.ood},
            "deadhead": None if dh is None else {
                "output_variance": dh.output_variance,
                "final_layer_l2": dh.final_layer_l2, "dead": dh.dead,
            },
            "verdict": v.label, "weak": v.weak,
        }
    return {
        "generated_at": as_of.isoformat(),
        "spot": spot,
        "thresholds": {"flat_spread": thr.flat_spread,
                       "discriminates_spread": thr.discriminates_spread,
                       "dead_var": thr.dead_var},
        "models": models_out,
        "summary": summarize(verdicts),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="v17 cohort viability triage (read-only)")
    ap.add_argument("--config", default="configs/paper_crypto_v17_cohort.toml")
    ap.add_argument("--models-root", default="models")
    ap.add_argument("--data-dir", default="data/crypto")
    ap.add_argument("--assets", default="BTC,ETH")
    ap.add_argument("--interval", default="1h")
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

    def load_prices(asset: str):
        df = price_service.get_prices(asset, lookback_bars=400)
        df.attrs["asset"] = asset
        return df

    def make_predictor(member: CohortMember):
        p = SingleExpertPredictor(
            model_id=member.model_id, models_root=args.models_root,
            architecture=member.architecture,
        )

        def predict_prob(point: ProbePoint, prices) -> float:
            seq = sequence_for(point, prices, extractor=extractor,
                               feature_cols=p.feature_cols, lookback=p.lookback, as_of=as_of)
            if seq is None:
                return float("nan")
            return float(p.predict(seq).probability)

        p.predict_prob = predict_prob  # type: ignore[attr-defined]
        return p

    report = run_triage(
        members=enumerate_cohort(args.config),
        assets=tuple(args.assets.split(",")),
        load_prices=load_prices, make_predictor=make_predictor,
        cfg=GridConfig(), thr=Thresholds(), as_of=as_of,
    )
    out = Path(args.out_dir) / f"v17_cohort_triage_{as_of.strftime('%Y%m%dT%H%M%SZ')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1) + "\n")
    _print_summary(report, out)
    return 0


def _print_summary(report: dict, out_path: Path) -> None:
    s = report["summary"]
    print(f"\nv17 cohort triage → {out_path}")
    for mid, m in report["models"].items():
        flag = " (weak)" if m.get("weak") else ""
        print(f"  {mid:28s} {m['verdict']}{flag}  "
              f"in_dist={m['agg']['in_dist']:.4f} ood={m['agg']['ood']:.4f}")
    print(f"\n  recommendation: {s['recommendation']} — {s['rationale']}\n")


if __name__ == "__main__":
    sys.exit(main())
```

Note: `run_triage`'s dead-head lambda takes a `ProbePoint` (not a raw sequence) because the fake predictor is point-based; `deadhead_probe`'s `predict_fn` signature is `Callable[[Any], float]` — update its annotation to `Callable[[Any], float]` so both the sequence-based (Task 5 tests) and point-based (here) callers typecheck.

- [ ] **Step 4: Run the full test file + mypy**

Run: `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/scripts/test_triage_v17_cohort.py -v`
Expected: PASS (all tasks' tests).
Run: `env -u VIRTUAL_ENV uv run --no-sync mypy scripts/triage_v17_cohort.py --ignore-missing-imports`
Expected: `Success: no issues found`. (If `predict_fn` annotation causes an error, widen to `Callable[[Any], float]`.)
Run: `env -u VIRTUAL_ENV uv run --no-sync ruff check scripts/triage_v17_cohort.py tests/unit/scripts/test_triage_v17_cohort.py && ruff format scripts/triage_v17_cohort.py tests/unit/scripts/test_triage_v17_cohort.py`
Expected: clean.

- [ ] **Step 5: Commit**

```bash
git -C . add scripts/triage_v17_cohort.py tests/unit/scripts/test_triage_v17_cohort.py
git -C . commit -m "feat(triage): run_triage orchestrator + CLI + JSON artifact"
```

---

### Task 8: Live smoke on gmk + record findings (manual, not CI)

**Files:**
- Modify: none (runtime only). Optionally append findings to the spec's sibling or a memory entry.

- [ ] **Step 1: Push the branch and run against the 5 real models on gmk**

```bash
git -C . push -u origin claude/v17-cohort-triage-2026-07-17
ssh gmk 'cd ~/sibyl && git fetch origin -q && git checkout origin/claude/v17-cohort-triage-2026-07-17 -- scripts/triage_v17_cohort.py 2>/dev/null; \
  export PATH=$HOME/.local/bin:$PATH; \
  uv run python scripts/triage_v17_cohort.py --data-dir data/crypto'
```
(If a clean checkout of just the script is awkward on the shared checkout, run from a fresh `git worktree` on gmk instead — do not mutate the primary checkout's branch.)

- [ ] **Step 2: Eyeball the artifact + verify the two expected signals**

Confirm from the printed summary + the JSON:
- `crypto_mamba_v17` verdict is `dead` (output_variance ≈ 0) — matches the live flat-sweep evidence.
- The recommendation (`candidate_1` vs `candidate_4`) and `n_retrain_viable` are populated with real spreads.
- No file other than `data/research/v17_cohort_triage_*.json` was written (`git -C ~/sibyl status --porcelain` shows only that untracked artifact).

- [ ] **Step 3: Record the go/no-go finding**

Write the per-model verdicts + the recommendation into the session summary (and a memory entry) so the retrain-vs-architecture decision is captured with its evidence. This closes the triage deliverable; the retrain-or-rearchitect build is the NEXT, separately-planned deliverable chosen by this output.

---

## Self-Review

**Spec coverage:**
- Probe A (in-dist vs OOD strike sweep) → Tasks 2 (sequence adapter), 3 (grid), 4 (spread/aggregate), 6 (classify). ✓
- Probe B (dead-head) → Task 5. ✓
- Reuse serve-time `build_contract_sequence` + `_boundary_metadata` → Task 2 (verbatim replication + characterization test). ✓
- Per-model classification aggregating across assets + weak-band rule → Tasks 4 (`aggregate_spreads`) + 6 (`classify`). ✓
- Output JSON schema + advisory recommendation → Tasks 6 (`summarize`) + 7 (`run_triage`/`main`). ✓
- Read-only / no-shared-edits / torch-free tests → Global Constraints + injectable `run_triage` (Task 7) + all tests fake I/O. ✓
- Thresholds (`1e-3`/`0.05`/`1e-6`) → Task 6 `Thresholds`. ✓
- Live smoke on gmk → Task 8. ✓

**Placeholder scan:** The one external unknown (the exact TTE/expiry key the extractor reads) is resolved by an executable characterization step (Task 2, Step 3a) with a concrete fallback, not left as "TBD". No "add error handling"/"similar to Task N"/bare-TODO steps. Every code step shows the code.

**Type consistency:** `ProbePoint`, `AggSpread`, `DeadHeadStats`, `Verdict`, `Thresholds`, `GridConfig`, `CohortMember` names are used identically across tasks. `deadhead_probe`'s `predict_fn` is widened to `Callable[[Any], float]` (Task 7 note) so both the sequence-based tests (Task 5) and the point-based orchestrator call (Task 7) share one signature. `run_triage` consumes `make_predictor(member) -> object with .predict_prob(point, prices)`, matched by both the fake (Task 7 test) and the real CLI adapter (Task 7 `main`).
