# Crypto v18 density + retire v17 — Implementation Plan (Phase B)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Ship the vol-scaled Student-t as the crypto scalar-bracket density ("v18") — a fail-safe, flag-gated swap of the production `lognormal_p_above` — and retire the strike-blind v17 shadow cohort.

**Architecture:** A thin `studentt_p_above` adapter (reusing the on-main `studentt.p_above`) + a per-asset `{loc,c,nu}` artifact fit offline + a density-source selector wired into `CryptoPredictionModel` at its two `lognormal_p_above` call sites, **default OFF** (lognormal unchanged) until Phase C shadow-proves it. Plus the registry/ops steps to retire v17.

**Tech Stack:** Python 3.13, numpy, `scipy.stats.t`, the existing `sibyl.domains.crypto.models.distributional.studentt`/`returns_target`, `event_ladder.band_probabilities`, `ModelRegistry`.

## Global Constraints

- **Fail-safe, default OFF.** The v18 density is enabled only when a config flag is set AND a params artifact loads. With the flag off or params missing, `CryptoPredictionModel` behaves **byte-identically to today** (lognormal). The production serve path must not change unless explicitly enabled.
- **v18 is a CALIBRATED DENSITY, not an edge** (Phase-A + panel). No trading/edge logic in this plan — only the density + its wiring + retiring v17. The RV overlay hardening + shadow-proof are Phase C.
- **Density math:** `r = log(S_T/spot) ~ loc + c·σ_h·T(ν)`, `σ_h = vol·√tte` (the model's existing `vol`+`tte`). `p_above(K) = P(S_T>K) = T_ν.sf((log(K/spot) − loc)/(c·σ_h))`. Fitted globals per asset (Phase-A confirmed stable): ν≈2.7–3.4, c≈0.68–0.81, loc≈0. Reuse `studentt.p_above(loc,c,nu,sigma_hat,log_moneyness)` with `sigma_hat = vol·√tte`.
- **Retiring v17** (per exploration 2026-07-21): nothing on the order path consumes it; `count_dl_experts` (adr005_gate.py:75) is TAG-keyed so the 5 registry entries must be UNTAGGED/removed, not just deprecated; disable the user daemon `sibyl-paper-crypto-v17-cohort.service` on gmk (operator ops — documented, not run by an implementer); leave `sibyl-crypto-settlement-poller` (shared with the v16b baseline).
- **Files:** density under `src/sibyl/domains/crypto/density_v18.py`; fit script `scripts/fit_crypto_v18_density.py`; tests mirror. Registry helpers in `scripts/`. Prices are cents on the order path but densities/probs are 0–1 floats (model space) — do NOT convert to cents here.

---

## File Structure

| File | Responsibility |
|---|---|
| `src/sibyl/domains/crypto/density_v18.py` | `studentt_p_above(spot, vol, tte_years, *, c, nu, loc, rate) -> Callable[[float],float]` (mirrors `lognormal_p_above`, reuses `studentt.p_above`); `V18Density` params dataclass + `load_v18_density(model_dir) -> dict[asset,V18Density] | None`; `density_source_for(asset, *, spot, vol, tte, v18, rate) -> Callable` selector (returns studentt when v18 present for the asset, else lognormal). |
| `scripts/fit_crypto_v18_density.py` | Fit per-asset `{loc,c,nu}` on historical forward log-returns (reuse `extract_return_targets` + `fit_vol_scaled_t`); write `models/crypto_v18/params.json` + `metadata.json`. Impure I/O wrapper. |
| `src/sibyl/domains/crypto/model.py` (modify) | At `_coherent_partition_for_event` (:1080) and `_predict_between` (:1929), route the density through `density_source_for` behind `self._v18_density` (loaded from config flag). |
| `scripts/retire_crypto_v17_cohort.py` | Deactivate the 5 tournament challengers + strip their `dl_expert` registry tags (idempotent, dry-run default); print the gmk unit-disable commands for the operator. |
| `scripts/register_crypto_v18.py` | Register `crypto_v18` in the model registry (status `shadow_production`, so `ShadowForecaster` scores it) pointing at `models/crypto_v18`. |

---

### Task 1: `studentt_p_above` adapter + density selector (`density_v18.py`)

**Files:** Create `src/sibyl/domains/crypto/density_v18.py`; Test `tests/unit/domains/crypto/test_density_v18.py`.

**Interfaces — Produces:**
- `studentt_p_above(spot: float, vol: float, tte_years: float, *, c: float, nu: float, loc: float = 0.0, rate: float = 0.0) -> Callable[[float], float]`
- `@dataclass V18Density: loc: float; c: float; nu: float`
- `load_v18_density(model_dir: str | Path) -> dict[str, V18Density] | None` (reads `<model_dir>/params.json`; None if absent)
- `density_source_for(asset: str, *, spot: float, vol: float, tte: float, v18: dict[str, V18Density] | None, rate: float = 0.0) -> Callable[[float], float]` — returns `studentt_p_above(...)` bound to the asset's params if `v18` has the asset, else `lognormal_p_above(spot, vol, tte, rate)`.

- [ ] **Step 1: Failing test — studentt_p_above is a monotone survival, heavier-tailed than lognormal**
```python
import math
import numpy as np
from sibyl.domains.crypto.density_v18 import studentt_p_above, density_source_for, V18Density
from sibyl.domains.crypto.event_ladder import lognormal_p_above

def test_studentt_p_above_monotone_and_heavier_tailed():
    spot, vol, tte = 60_000.0, 0.6, 1.0 / 365  # daily
    st = studentt_p_above(spot, vol, tte, c=0.7, nu=3.0)
    ln = lognormal_p_above(spot, vol, tte)
    # survival: ~1 far below spot, ~0 far above, 0.5 at spot, strictly decreasing
    assert st(spot * 0.5) > 0.99 and st(spot * 2.0) < 0.01
    assert abs(st(spot) - 0.5) < 0.02
    ks = [spot * m for m in (0.9, 0.95, 1.0, 1.05, 1.1)]
    ps = [st(k) for k in ks]
    assert all(ps[i] > ps[i + 1] for i in range(len(ps) - 1))
    # heavier tail: far OTM strike gets MORE mass than the thin-tailed lognormal
    far = spot * 1.20
    assert st(far) > ln(far)

def test_density_source_selects_studentt_when_present_else_lognormal():
    v18 = {"BTC": V18Density(loc=0.0, c=0.7, nu=3.0)}
    src_btc = density_source_for("BTC", spot=60_000.0, vol=0.6, tte=1/365, v18=v18)
    src_eth = density_source_for("ETH", spot=3_000.0, vol=0.8, tte=1/365, v18=v18)  # not in v18
    ln_eth = lognormal_p_above(3_000.0, 0.8, 1/365)
    # ETH falls back to lognormal (identical), BTC uses studentt (differs at the tail)
    assert abs(src_eth(3_300.0) - ln_eth(3_300.0)) < 1e-12
    assert src_btc(72_000.0) != lognormal_p_above(60_000.0, 0.6, 1/365)(72_000.0)
```
- [ ] **Step 2: Verify fail** — `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/domains/crypto/test_density_v18.py -v` → FAIL (ImportError).
- [ ] **Step 3: Implement**
```python
"""v18 crypto density: vol-scaled Student-t survival, a fail-safe swap for the
production lognormal_p_above. Heavy (nu~3) tails better-calibrate the near-money
KXBTCD ladder (Phase-A: -35%/-50% calibration error vs lognormal). Reuses the
validated studentt.p_above; feeds band_probabilities exactly like lognormal_p_above."""
from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sibyl.domains.crypto.event_ladder import lognormal_p_above
from sibyl.domains.crypto.models.distributional.studentt import p_above as _studentt_p_above


def studentt_p_above(
    spot: float, vol: float, tte_years: float, *, c: float, nu: float, loc: float = 0.0, rate: float = 0.0
) -> Callable[[float], float]:
    # r = log(S_T/spot) ~ loc + c*sigma_h*T(nu), sigma_h = vol*sqrt(tte). p_above(K) =
    # P(r > log(K/spot)) = studentt.p_above(loc, c, nu, sigma_hat=sigma_h, log_moneyness).
    sigma_h = vol * math.sqrt(tte_years) if (vol > 0 and tte_years > 0) else 0.0

    def _p(strike: float) -> float:
        if strike <= 0 or spot <= 0 or sigma_h <= 0:
            return 0.5
        return _studentt_p_above(loc, c, nu, sigma_h, math.log(strike / spot))

    return _p


@dataclass(frozen=True)
class V18Density:
    loc: float
    c: float
    nu: float


def load_v18_density(model_dir: str | Path) -> dict[str, V18Density] | None:
    p = Path(model_dir) / "params.json"
    if not p.exists():
        return None
    raw = json.loads(p.read_text(encoding="utf-8"))
    return {a: V18Density(**d) for a, d in raw.get("assets", {}).items()}


def density_source_for(
    asset: str, *, spot: float, vol: float, tte: float, v18: dict[str, V18Density] | None, rate: float = 0.0
) -> Callable[[float], float]:
    d = v18.get(asset) if v18 else None
    if d is None:
        return lognormal_p_above(spot, vol, tte, rate)
    return studentt_p_above(spot, vol, tte, c=d.c, nu=d.nu, loc=d.loc, rate=rate)
```
- [ ] **Step 4: Verify pass** — same pytest → PASS.
- [ ] **Step 5: Commit** — `git -C . add src/sibyl/domains/crypto/density_v18.py tests/unit/domains/crypto/test_density_v18.py && git -C . commit -m "feat(crypto-v18): studentt_p_above density adapter + selector"`

---

### Task 2: v18 fit script (`scripts/fit_crypto_v18_density.py`)

**Files:** Create `scripts/fit_crypto_v18_density.py`; Test `tests/unit/scripts/test_fit_crypto_v18_density.py`.

**Interfaces:**
- Consumes `extract_return_targets` + `fit_vol_scaled_t` (on main).
- Produces `fit_params(prices: pd.DataFrame, *, lookback: int, horizon_bars: int) -> dict` returning `{"loc","c","nu","n"}` for one asset; `main(argv=None) -> int` (fits BTC+ETH from `CryptoPriceService`, writes `models/crypto_v18/params.json` + `metadata.json`).

- [ ] **Step 1: Failing test — fit_params returns valid vol-scaled-t params on synthetic heavy-tailed data**
```python
# importlib-by-path loader (copy the header from tests/unit/scripts/test_triage_v17_cohort.py)
def test_fit_params_recovers_heavy_tail():
    import numpy as np, pandas as pd
    from scipy.stats import t as st
    rng = np.random.default_rng(0)
    n = 6000
    close = 100.0 * np.exp(np.cumsum(0.7 * 0.02 * st.rvs(4.0, size=n, random_state=rng)))
    df = pd.DataFrame({"timestamp": pd.date_range("2026-01-01", periods=n, freq="h", tz="UTC"),
                       "close": close})
    p = fit_params(df, lookback=30, horizon_bars=24)
    assert 2.05 < p["nu"] < 20 and 0.2 < p["c"] < 3.0 and p["n"] > 100
```
- [ ] **Step 2: Verify fail.**
- [ ] **Step 3: Implement** `fit_params` = `s = extract_return_targets(prices, lookback, horizon_bars); loc,c,nu = fit_vol_scaled_t(s.y, s.sigma_hat); return {"loc","c","nu","n":len(s.y)}`. `main` fits BTC+ETH at `--horizon-bars 24` (KXBTCD daily reference; the sqrt-time scaling generalizes to other TTE at serve), writes `models/crypto_v18/params.json` = `{"assets": {"BTC": {...}, "ETH": {...}}, "reference_horizon_bars": 24, "interval": "1h"}` + a `metadata.json` (fit date, n, source). Read-only except the two artifact files.
- [ ] **Step 4: Verify pass** + `ruff`/`mypy`.
- [ ] **Step 5: Commit** — `"feat(crypto-v18): per-asset density fit script"`

---

### Task 3: Wire v18 into CryptoPredictionModel (flag-gated, fail-safe)

**Files:** Modify `src/sibyl/domains/crypto/model.py`; Test `tests/unit/domains/crypto/test_model_v18_density.py`.

**Interfaces — Consumes:** `load_v18_density`, `density_source_for` (Task 1).

- [ ] **Step 1: Failing test — flag OFF ⇒ identical to lognormal; flag ON + params ⇒ studentt**
```python
# Construct a CryptoPredictionModel with spot set, run predict_full on a price_between
# contract twice: (a) v18 disabled -> band_prob equals the lognormal path; (b) v18 enabled
# with a loaded {BTC: c=0.7, nu=3} -> band_prob differs (heavier tail). Assert (a) byte-equal
# to the current lognormal output and (b) != (a). Full test transcribed at implement time from
# the model's _predict_between signature; use a monkeypatched load_v18_density to inject params.
```
- [ ] **Step 2: Verify fail.**
- [ ] **Step 3: Implement.** In `CryptoPredictionModel.__init__`, add `self._v18_density = load_v18_density(model_dir) if <config flag> else None` where the flag is `self._use_v18_density` set from `configure`/env `SIBYL_CRYPTO_V18_DENSITY=1` (default False → `None`). At `model.py:1080` replace `p_above = lognormal_p_above(spot, vol, tte)` with `p_above = density_source_for(asset, spot=spot, vol=vol, tte=tte, v18=self._v18_density)` (asset from `base_metadata.extra["asset"]`). Same at `model.py:1929` (pass `rate=self._r`). When `self._v18_density is None`, `density_source_for` returns exactly `lognormal_p_above(...)` — byte-identical. Record `band_prob_method="studentt_ladder"` vs the existing `"lognormal_ladder"` for provenance.
- [ ] **Step 4: Verify pass** (both branches) + the FULL crypto model test module still green (`pytest tests/unit/domains/crypto/ -q`) + `ruff`/`mypy`.
- [ ] **Step 5: Commit** — `"feat(crypto-v18): flag-gated v18 density in CryptoPredictionModel (default off, fail-safe)"`

---

### Task 4: Register v18 + retire v17 (registry + ops-doc)

**Files:** Create `scripts/register_crypto_v18.py`, `scripts/retire_crypto_v17_cohort.py`; Test `tests/unit/scripts/test_retire_crypto_v17_cohort.py`.

**Interfaces:**
- `register_crypto_v18(*, registry, model_dir="models/crypto_v18", status="shadow_production") -> None`
- `retire_v17(*, registry, tournament, dry_run=True) -> dict` — deactivate the 5 `crypto_{tft,mamba,itransformer,kan,wavenet}_v17` challengers + strip their `dl_expert` tags; returns a report of what changed (or would). Prints the operator gmk commands (`systemctl --user disable --now sibyl-paper-crypto-v17-cohort.service`, `sibyl-v17-signal-watch.timer`, `sudo systemctl disable --now sibyl-retrain-dl-experts.timer`).

- [ ] **Step 1: Failing test — retire_v17 untags the 5 (count_dl_experts drops to 0) and deactivates challengers; dry_run makes no change**
```python
# Build an in-memory registry with 5 dl_expert-tagged crypto_*_v17 entries + a fake tournament
# with 5 active challengers. retire_v17(dry_run=True) -> report lists 5, registry unchanged
# (count_dl_experts still 5). retire_v17(dry_run=False) -> tags stripped (count_dl_experts==0),
# all 5 challengers active=False. Transcribe against the real ModelRegistry/tournament APIs
# (registry.list_all/deprecate, tournament.deactivate_challenger) at implement time.
```
- [ ] **Step 2: Verify fail.**
- [ ] **Step 3: Implement** using `ModelRegistry` (strip `dl_expert` from each entry's tags, persist) + `tournament.deactivate_challenger(name)`. `register_crypto_v18` uses `registry.register(ModelEntry(model_id="crypto_v18", domain="crypto", version=..., path="models/crypto_v18", status="shadow_production", tags=[]))` (NOT dl_expert — v18 is analytic, not a DL expert). Idempotent; `dry_run` default True.
- [ ] **Step 4: Verify pass** + `ruff`/`mypy`.
- [ ] **Step 5: Commit** — `"feat(crypto-v18): register v18 + retire-v17 registry/tournament script"`

---

## GATE — before running any of this live/on gmk (controller, not implementer)
1. Run `scripts/fit_crypto_v18_density.py` on gmk to produce `models/crypto_v18/params.json` from real history. (The model loads v18 params from `SIBYL_CRYPTO_V18_PARAMS_DIR`, default `models/crypto_v18` — decoupled from the serving `model_dir=crypto_v16b`, per the final-review fix. `params.json` must live there, not in the serving model dir.)
2. Register v18 (`shadow_production`) + run `retire_crypto_v17_cohort.py --apply`; operator disables the gmk units.
3. Leave `SIBYL_CRYPTO_V18_DENSITY` OFF in production until **Phase C** shadow-proves v18's live-settled calibration + the RV overlay's P&L (per the panel guardrail: gate on the strategy, not the forecaster).

## Self-Review
- **Spec coverage:** Phase B of the design = build v18 (Tasks 1–3) + retire v17 (Task 4). Phase C (overlay hardening + shadow-proof + adverse-selection panel consult) is intentionally deferred. Covered.
- **Fail-safe:** Task 3's default-off + `density_source_for` returning the exact lognormal callable when `v18 is None` guarantees no production change until enabled. The Task-1 test asserts the ETH-fallback is byte-identical (`< 1e-12`).
- **Type consistency:** `V18Density(loc,c,nu)`, `studentt_p_above(spot,vol,tte,*,c,nu,loc,rate)`, `density_source_for(asset,*,spot,vol,tte,v18,rate)`, `load_v18_density(model_dir)->dict[str,V18Density]|None` consistent across density_v18/model/fit/register. `sigma_hat = vol*sqrt(tte)` reused into `studentt.p_above(loc,c,nu,sigma_hat,log_moneyness)` (its real signature, on main).
