# Crypto Distributional Forecaster — Phase 0 (de-risk gate) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the Phase-0 de-risk gate for the candidate_4 distributional forecaster — an unconditional vol-scaled Student-t baseline + a tail-stratified calibration harness + a minimal conditional-headroom check — that answers, before any neural build, whether conditional tail signal exists at the traded 13–45% strikes. If a minimal conditional model can't beat the unconditional baseline in the tails, STOP (the problem is information-theoretic, not architectural).

**Architecture:** A new `src/sibyl/domains/crypto/models/distributional/` subpackage holds pure/torch-free units: the vol-scaled Student-t math (`studentt.py`), the event-level return-target extractor (`returns_target.py`), the tail-stratified calibration harness (`calibration.py`), and the Phase-0 baseline + headroom check (`baseline.py`). A `scripts/crypto_distributional_phase0.py` runner ties them together and emits a go/no-go JSON. The Student-t math and the target extractor are also the foundation Phase 1 reuses.

**Tech Stack:** Python 3.13, numpy, pandas, `scipy.stats.t` + `scipy.optimize.minimize` (scipy ≥1.17.1 is a declared dep), pytest. No torch in Phase 0.

## Global Constraints

- **Read-only / research substrate (ADR-021, $0-by-construction).** Phase 0 reads OHLCV, writes ONE go/no-go JSON under `data/research/`. It MUST NOT write a model/registry/ledger row or touch the serve path.
- **No look-ahead.** The vol estimate `σ̂_t` and any feature at an anchor `t` must be computable from data at or before `t` only. The target `y_t = log(close[t+h]/close[t])` is the only forward-looking quantity and is the label.
- **Distribution over forward LOG-RETURN** `r = log(price_{t+h}/price_t)`. `p_above(K) = P(price_{t+h} > K) = P(r > log(K/spot)) = StudentT_sf((log(K/spot) − loc)/(c·σ̂), ν)`. The vol-scaled scale is `σ = c·σ̂` (c>0), `ν > 2` (finite variance).
- **Tail focus is the whole point.** Every calibration/CRPS metric must be reported **tail-stratified** at the traded far-tail moneyness levels (0.55–0.87 and 1.13–1.45), not only aggregate. Aggregate metrics are dominated by the body and are misleading here.
- **Purged validation.** Overlapping horizons leak; train/holdout splits are contiguous time blocks with an embargo of `horizon_bars`, never random shuffles.
- **Test convention:** `src` may use scipy; unit tests avoid heavy fixtures — test math against precomputed constants and synthetic data with known parameters. Prices/returns are floats here (NOT integer cents — this is model-probability/return space, intended).
- **File home:** `src/sibyl/domains/crypto/models/distributional/`; tests mirror at `tests/unit/domains/crypto/models/distributional/`; the runner + its test at `scripts/` + `tests/unit/scripts/`.

---

## File Structure

| File | Responsibility |
|---|---|
| `src/sibyl/domains/crypto/models/distributional/__init__.py` | New subpackage marker. |
| `.../distributional/studentt.py` | Vol-scaled Student-t math: `p_above`, `nll`, `fit_vol_scaled_t` (MLE). Pure (numpy + scipy). Reused by Phase 1. |
| `.../distributional/returns_target.py` | Event-level target extraction: `ewma_sigma`, `extract_return_targets` → `(anchors, y=fwd log-return, sigma_hat, spot)`. Pure. Reused by Phase 1. |
| `.../distributional/calibration.py` | Tail-stratified calibration harness: `TailReport`, `tail_calibration`, `tail_weighted_crps`. Pure. Reused by Phase-1 validation. |
| `.../distributional/baseline.py` | `UnconditionalBaseline` (fit + p_above) + `conditional_headroom` (minimal feature model vs baseline, tail-CRPS). Pure. |
| `scripts/crypto_distributional_phase0.py` | Runner: load prices, fit baseline, run calibration + headroom, emit go/no-go JSON. Impure I/O wrapper. |

---

### Task 1: Vol-scaled Student-t math (`studentt.py`)

**Files:**
- Create: `src/sibyl/domains/crypto/models/distributional/__init__.py` (empty)
- Create: `src/sibyl/domains/crypto/models/distributional/studentt.py`
- Test: `tests/unit/domains/crypto/models/distributional/test_studentt.py`

**Interfaces — Produces:**
- `p_above(loc: float, c: float, nu: float, sigma_hat: float, log_moneyness: float) -> float` — survival `P(r > log_moneyness)` under `r ~ loc + c·σ̂·T(ν)`.
- `nll(returns: np.ndarray, sigma_hat: np.ndarray, loc: float, c: float, nu: float) -> float` — mean negative log-likelihood.
- `fit_vol_scaled_t(returns: np.ndarray, sigma_hat: np.ndarray) -> tuple[float, float, float]` — MLE `(loc, c, nu)`.

- [ ] **Step 1: Failing test — p_above is a monotone survival in [0,1]**
```python
import math
import numpy as np
from sibyl.domains.crypto.models.distributional.studentt import p_above, nll, fit_vol_scaled_t

def test_p_above_is_monotone_survival():
    loc, c, nu, s = 0.0, 1.0, 5.0, 0.02
    # far ITM strike (deep negative log-moneyness) → ~1; far OTM (deep positive) → ~0
    assert p_above(loc, c, nu, s, -0.20) > 0.99
    assert p_above(loc, c, nu, s, 0.20) < 0.01
    # strictly decreasing in strike
    xs = [-0.1, -0.05, 0.0, 0.05, 0.1]
    ps = [p_above(loc, c, nu, s, x) for x in xs]
    assert all(ps[i] > ps[i + 1] for i in range(len(ps) - 1))
    assert all(0.0 <= p <= 1.0 for p in ps)
    # at loc, log-moneyness=0 → survival 0.5
    assert abs(p_above(0.0, 1.0, 5.0, 0.02, 0.0) - 0.5) < 1e-9
```
- [ ] **Step 2: Verify fail** — `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/domains/crypto/models/distributional/test_studentt.py -v` → FAIL (ImportError).
- [ ] **Step 3: Implement**
```python
"""Vol-scaled Student-t forward-return model math (candidate_4).

r ~ loc + c*sigma_hat*T(nu): a Student-t over the forward log-return whose scale is
the (per-sample) volatility estimate sigma_hat times a fitted coefficient c. Heavy
(algebraic) tails via nu handle the 13-45% far-tail brackets that a Gaussian cannot.
p_above(K) = P(price_{t+h} > K) = survival at log(K/spot). Reused by Phase 1's head.
"""
from __future__ import annotations

import numpy as np
from scipy import optimize
from scipy.stats import t as _student_t

_NU_MIN = 2.05  # finite variance; keeps tails heavy but the mean/var defined


def p_above(loc: float, c: float, nu: float, sigma_hat: float, log_moneyness: float) -> float:
    scale = c * sigma_hat
    if scale <= 0.0:
        return float("nan")
    z = (log_moneyness - loc) / scale
    return float(_student_t.sf(z, nu))


def nll(returns: np.ndarray, sigma_hat: np.ndarray, loc: float, c: float, nu: float) -> float:
    scale = c * sigma_hat
    if c <= 0.0 or nu <= 2.0 or np.any(scale <= 0.0):
        return float("inf")
    z = (returns - loc) / scale
    logpdf = _student_t.logpdf(z, nu) - np.log(scale)
    return float(-np.mean(logpdf))


def fit_vol_scaled_t(returns: np.ndarray, sigma_hat: np.ndarray) -> tuple[float, float, float]:
    returns = np.asarray(returns, float)
    sigma_hat = np.asarray(sigma_hat, float)
    finite = np.isfinite(returns) & np.isfinite(sigma_hat) & (sigma_hat > 0)
    returns, sigma_hat = returns[finite], sigma_hat[finite]
    if returns.size < 10:
        raise ValueError("fit_vol_scaled_t needs >=10 finite samples")
    # Parameterize c=exp(logc) (>0), nu=_NU_MIN+softplus(raw) (>2) for unconstrained opt.
    def _unpack(theta):
        loc, logc, raw_nu = theta
        c = float(np.exp(logc))
        nu = _NU_MIN + float(np.log1p(np.exp(-abs(raw_nu))) + max(raw_nu, 0.0))  # softplus
        return loc, c, nu

    def _obj(theta):
        loc, c, nu = _unpack(theta)
        return nll(returns, sigma_hat, loc, c, nu)

    # init: loc=median return, c=1 (scale≈sigma_hat), nu≈6
    theta0 = np.array([float(np.median(returns)), 0.0, 6.0])
    res = optimize.minimize(_obj, theta0, method="Nelder-Mead",
                            options={"xatol": 1e-6, "fatol": 1e-8, "maxiter": 2000})
    return _unpack(res.x)
```
- [ ] **Step 4: Verify pass** — same pytest → PASS.
- [ ] **Step 5: Failing test — fit recovers known params on synthetic data**
```python
def test_fit_recovers_known_params():
    rng = np.random.default_rng(0)
    n = 20_000
    sigma_hat = rng.uniform(0.01, 0.04, n)          # varying vol
    true_loc, true_c, true_nu = 0.001, 1.3, 6.0
    r = true_loc + true_c * sigma_hat * _student_t_rvs(true_nu, n, rng)
    loc, c, nu = fit_vol_scaled_t(r, sigma_hat)
    assert abs(loc - true_loc) < 0.002
    assert abs(c - true_c) < 0.15
    assert abs(nu - true_nu) < 2.0

def _student_t_rvs(nu, n, rng):
    from scipy.stats import t as st
    return st.rvs(nu, size=n, random_state=rng)
```
- [ ] **Step 6: Verify pass** — pytest → PASS (fit is correct).
- [ ] **Step 7: Commit** — `git -C . add src/sibyl/domains/crypto/models/distributional/__init__.py src/sibyl/domains/crypto/models/distributional/studentt.py tests/unit/domains/crypto/models/distributional/test_studentt.py && git -C . commit -m "feat(crypto-dist): vol-scaled Student-t math (p_above/nll/fit)"`

---

### Task 2: Event-level return-target extractor (`returns_target.py`)

**Files:**
- Create: `src/sibyl/domains/crypto/models/distributional/returns_target.py`
- Test: `tests/unit/domains/crypto/models/distributional/test_returns_target.py`

**Interfaces:**
- Consumes: `generate_sample_points(n_bars, *, lookback, horizon_bars, strike_pcts=(1.0,), stride) -> list[(anchor_idx, pct)]` from `sibyl.domains.crypto.training.bracket_sequences`.
- Produces: `ewma_sigma(log_returns: np.ndarray, lam: float = 0.94) -> np.ndarray` (per-bar vol, causal); `ReturnSamples` dataclass with `anchors: np.ndarray`, `y: np.ndarray` (fwd log-return), `sigma_hat: np.ndarray` (vol AT anchor), `spot: np.ndarray` (close at anchor); `extract_return_targets(prices: pd.DataFrame, *, lookback: int, horizon_bars: int, lam: float = 0.94, close_col: str = "close") -> ReturnSamples`.

- [ ] **Step 1: Failing test — EWMA vol is causal + increases with recent variance**
```python
import numpy as np, pandas as pd
from sibyl.domains.crypto.models.distributional.returns_target import ewma_sigma, extract_return_targets

def test_ewma_sigma_causal_and_positive():
    lr = np.array([0.0, 0.01, -0.01, 0.05, -0.05], float)  # a vol spike at the end
    s = ewma_sigma(lr, lam=0.94)
    assert s.shape == lr.shape
    assert np.all(s[1:] > 0)                 # defined after the first bar
    assert s[-1] > s[1]                       # spike raised the vol estimate
    # causal: sigma[k] must not depend on returns after k
    s_trunc = ewma_sigma(lr[:4], lam=0.94)
    assert np.allclose(s_trunc, s[:4], equal_nan=True)
```
- [ ] **Step 2: Verify fail.**
- [ ] **Step 3: Implement**
```python
"""Event-level target extraction for the distributional forecaster.

ONE sample per anchor (not per-strike — per-strike sampling is what taught v17
strike-blindness). Target y = realized forward log-return log(close[a+h]/close[a]);
sigma_hat = causal EWMA volatility AT the anchor (no look-ahead)."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from sibyl.domains.crypto.training.bracket_sequences import generate_sample_points


def ewma_sigma(log_returns: np.ndarray, lam: float = 0.94) -> np.ndarray:
    # RiskMetrics EWMA variance, causal: var[k] uses returns[:k+1] only.
    r = np.asarray(log_returns, float)
    var = np.empty_like(r)
    prev = 0.0  # causal seed — a data-dependent seed (e.g. nanvar of the first N bars)
    # would peek at future bars relative to early k, violating the no-look-ahead constraint
    for k in range(len(r)):
        rk = r[k] if np.isfinite(r[k]) else 0.0
        prev = lam * prev + (1.0 - lam) * rk * rk
        var[k] = prev
    return np.sqrt(var)


@dataclass(frozen=True)
class ReturnSamples:
    anchors: np.ndarray
    y: np.ndarray
    sigma_hat: np.ndarray
    spot: np.ndarray


def extract_return_targets(
    prices: pd.DataFrame, *, lookback: int, horizon_bars: int, lam: float = 0.94, close_col: str = "close"
) -> ReturnSamples:
    closes = prices[close_col].to_numpy(float)
    n = len(closes)
    log_returns = np.concatenate([[0.0], np.diff(np.log(closes))])
    sigma = ewma_sigma(log_returns, lam=lam)
    # one anchor per valid bar (strike_pcts=(1.0,) → a single point per anchor)
    pts = generate_sample_points(n, lookback=lookback, horizon_bars=horizon_bars, strike_pcts=(1.0,))
    anchors = np.array(sorted({a for a, _ in pts}), int)
    y = np.log(closes[anchors + horizon_bars] / closes[anchors])
    # sigma_hat must match the TARGET horizon: an h-bar forward return has natural scale
    # sqrt(h)*sigma_1bar (RiskMetrics/random-walk). Using the 1-bar vol collapses the
    # Student-t nu to the floor at h>1 (spurious heavy tails → unstable tail-CRPS → an
    # unreliable gate). Scale the causal 1-bar EWMA vol by sqrt(h).
    sigma_h = np.sqrt(float(horizon_bars)) * sigma[anchors]
    return ReturnSamples(anchors=anchors, y=y, sigma_hat=sigma_h, spot=closes[anchors])
```
- [ ] **Step 4: Verify pass.**
- [ ] **Step 5: Failing test — targets are the realized forward log-return, one per anchor**
```python
def test_extract_targets_forward_log_return():
    close = np.exp(np.cumsum(np.concatenate([[np.log(100.0)], np.full(199, 0.001)])))  # +0.1%/bar
    df = pd.DataFrame({"timestamp": pd.date_range("2026-01-01", periods=200, freq="h", tz="UTC"),
                       "close": close})
    s = extract_return_targets(df, lookback=30, horizon_bars=10)
    assert s.y.shape == s.anchors.shape == s.sigma_hat.shape == s.spot.shape
    # constant +0.1%/bar → 10-bar forward log-return ≈ 0.01 everywhere
    assert np.allclose(s.y, 0.01, atol=1e-6)
    # anchors leave room for lookback behind and horizon ahead
    assert s.anchors.min() >= 30 - 1 and s.anchors.max() + 10 < 200
```
- [ ] **Step 6: Verify pass.**
- [ ] **Step 7: Commit** — `git -C . add <returns_target.py + its test> && git -C . commit -m "feat(crypto-dist): event-level forward-return target + causal EWMA vol"`

---

### Task 3: Tail-stratified calibration harness (`calibration.py`)

**Files:**
- Create: `src/sibyl/domains/crypto/models/distributional/calibration.py`
- Test: `tests/unit/domains/crypto/models/distributional/test_calibration.py`

**Interfaces:**
- Consumes: `p_above` from Task 1 (via a caller-supplied `params_fn`).
- Produces: `TailReport` dataclass (`bins: list[dict]`, `pit_tail_ks: float`, `tail_crps: float`, `n_tail: int`); `tail_weighted_crps(y: np.ndarray, params: list[tuple], tail_moneyness: tuple[float, ...]) -> float`; `tail_calibration(spot, sigma_hat, y, params, tail_moneyness, *, spot_ref) -> TailReport`. `params` is a list of `(loc, c, nu)` per sample. `tail_moneyness` are far-tail multiples of spot (e.g. `(0.55, 0.70, 0.87, 1.13, 1.30, 1.45)`).

- [ ] **Step 1: Failing test — a well-specified model is well-calibrated in the tails; a mis-scaled one is flagged**
```python
import numpy as np
from scipy.stats import t as st
from sibyl.domains.crypto.models.distributional.calibration import tail_calibration

def _draw(n, loc, c, nu, sig, rng):
    return loc + c * sig * st.rvs(nu, size=n, random_state=rng)

def test_tail_calibration_flags_miscalibration():
    rng = np.random.default_rng(0)
    n = 40_000
    sig = np.full(n, 0.03)
    loc, c, nu = 0.0, 1.0, 5.0
    y = _draw(n, loc, c, nu, sig[0], rng)                   # data drawn from the model
    tm = (0.87, 0.90, 0.95, 1.05, 1.10, 1.13)
    good = tail_calibration(spot=np.ones(n), sigma_hat=sig, y=y,
                            params=[(loc, c, nu)] * n, tail_moneyness=tm)
    # predicted p_above ≈ realized exceedance in every tail bin
    assert max(abs(b["pred"] - b["emp"]) for b in good.bins) < 0.02
    # a model that HALVES the scale badly underprices the tails
    bad = tail_calibration(spot=np.ones(n), sigma_hat=sig, y=y,
                           params=[(loc, c * 0.5, nu)] * n, tail_moneyness=tm)
    assert max(abs(b["pred"] - b["emp"]) for b in bad.bins) > 0.05
    assert bad.tail_crps > good.tail_crps
```
- [ ] **Step 2: Verify fail.**
- [ ] **Step 3: Implement**
```python
"""Tail-stratified calibration harness. Aggregate calibration is dominated by the
body; the traded brackets are 13-45% out, so every metric is computed AT the far-tail
moneyness levels: predicted p_above(K) vs realized exceedance, PIT restricted to tail
events, and a tail-weighted CRPS. Reused by Phase-1 validation."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from sibyl.domains.crypto.models.distributional.studentt import p_above


@dataclass(frozen=True)
class TailReport:
    bins: list[dict]
    pit_tail_ks: float
    tail_crps: float
    n_tail: int


def tail_weighted_crps(y, params, sigma_hat, tail_moneyness):
    # CRPS approximated over the tail grid: mean over strikes K of the Brier score of
    # the exceedance forecast p_above(logK) vs the realized indicator 1[y>logK].
    y = np.asarray(y, float)
    total, cnt = 0.0, 0
    for (loc, c, nu), yi, s in zip(params, y, sigma_hat, strict=True):
        for m in tail_moneyness:
            lm = np.log(m)
            p = p_above(loc, c, nu, s, lm)
            if not np.isfinite(p):
                continue
            total += (p - (1.0 if yi > lm else 0.0)) ** 2
            cnt += 1
    return total / cnt if cnt else float("nan")


def tail_calibration(*, spot, sigma_hat, y, params, tail_moneyness) -> TailReport:
    y = np.asarray(y, float)
    bins: list[dict] = []
    n_tail = 0
    for m in tail_moneyness:
        lm = np.log(m)
        preds, emps = [], []
        for (loc, c, nu), yi, s in zip(params, y, sigma_hat, strict=True):
            p = p_above(loc, c, nu, s, lm)
            if not np.isfinite(p):
                continue
            preds.append(p)
            emps.append(1.0 if yi > lm else 0.0)
        if preds:
            bins.append({"moneyness": float(m), "pred": float(np.mean(preds)),
                         "emp": float(np.mean(emps)), "n": len(preds)})
            n_tail += len(preds)
    # PIT restricted to realized tail moves (|y| beyond the nearest tail level)
    thr = np.log(min(tail_moneyness, key=lambda x: abs(np.log(x))))
    tail_mask = np.abs(y) >= abs(thr)
    pit = []
    for (loc, c, nu), yi, s, keep in zip(params, y, sigma_hat, tail_mask, strict=True):
        if keep and c * s > 0:
            from scipy.stats import t as st
            pit.append(float(st.cdf((yi - loc) / (c * s), nu)))
    pit_ks = _ks_uniform(np.array(pit)) if pit else float("nan")
    return TailReport(bins=bins, pit_tail_ks=pit_ks,
                      tail_crps=tail_weighted_crps(y, params, sigma_hat, tail_moneyness),
                      n_tail=n_tail)


def _ks_uniform(u: np.ndarray) -> float:
    u = np.sort(u)
    n = len(u)
    cdf = np.arange(1, n + 1) / n
    return float(np.max(np.abs(cdf - u)))
```
- [ ] **Step 4: Verify pass.**
- [ ] **Step 5: Commit** — `git -C . add <calibration.py + test> && git -C . commit -m "feat(crypto-dist): tail-stratified calibration harness"`

---

### Task 4: Unconditional baseline + conditional-headroom check (`baseline.py`)

**Files:**
- Create: `src/sibyl/domains/crypto/models/distributional/baseline.py`
- Test: `tests/unit/domains/crypto/models/distributional/test_baseline.py`

**Interfaces:**
- Consumes: `fit_vol_scaled_t` (Task 1), `ReturnSamples` (Task 2), `tail_weighted_crps` (Task 3).
- Produces: `UnconditionalBaseline` (`.fit(samples) -> self`, `.params_for(sigma_hat) -> (loc, c, nu)` — same params every sample, scale rides sigma_hat); `purged_split(n, *, embargo) -> (train_idx, holdout_idx)`; `conditional_headroom(samples, features, *, embargo, tail_moneyness) -> HeadroomResult` (`beats_baseline: bool`, `baseline_tail_crps: float`, `conditional_tail_crps: float`, `delta: float`). The minimal conditional model regresses `loc` and `log(c)` on `features` (a per-sample `(n, k)` array of causal vol/momentum features) by OLS, holding `nu` at the baseline value.

- [ ] **Step 1: Failing test — purged split embargoes the horizon; baseline fits**
```python
import numpy as np
from sibyl.domains.crypto.models.distributional.returns_target import ReturnSamples
from sibyl.domains.crypto.models.distributional.baseline import (
    UnconditionalBaseline, purged_split, conditional_headroom)

def test_purged_split_embargo():
    tr, ho = purged_split(1000, embargo=10)
    assert len(tr) and len(ho)
    assert min(ho) - max(tr) >= 10          # embargo gap between train and holdout
    assert set(tr).isdisjoint(ho)

def _synth_samples(n, rng, loc=0.0, c=1.0, nu=6.0):
    from scipy.stats import t as st
    sig = rng.uniform(0.01, 0.04, n)
    y = loc + c * sig * st.rvs(nu, size=n, random_state=rng)
    return ReturnSamples(anchors=np.arange(n), y=y, sigma_hat=sig, spot=np.full(n, 60000.0))

def test_baseline_fits_and_prices_tails():
    rng = np.random.default_rng(1)
    s = _synth_samples(30_000, rng)
    b = UnconditionalBaseline().fit(s)
    loc, c, nu = b.params_for(0.03)
    assert 0.5 < c < 2.0 and nu > 2.0
```
- [ ] **Step 2: Verify fail.**
- [ ] **Step 3: Implement**
```python
"""Phase-0 baseline + conditional-headroom gate.

UnconditionalBaseline: the no-conditional-skill reference — one (loc, c, nu) fit to
all training returns, the scale riding each sample's sigma_hat. conditional_headroom:
a MINIMAL conditional model (OLS of loc and log(c) on a few causal features) — if it
cannot beat the unconditional baseline's TAIL-weighted CRPS on a purged holdout, the
signal is information-theoretic-absent → Phase 1 (a neural head) will not help."""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from sibyl.domains.crypto.models.distributional.calibration import tail_weighted_crps
from sibyl.domains.crypto.models.distributional.returns_target import ReturnSamples
from sibyl.domains.crypto.models.distributional.studentt import _NU_MIN, fit_vol_scaled_t


def purged_split(n: int, *, embargo: int, holdout_frac: float = 0.3) -> tuple[np.ndarray, np.ndarray]:
    cut = int(n * (1.0 - holdout_frac))
    train = np.arange(0, cut - embargo)           # drop `embargo` bars before the holdout
    holdout = np.arange(cut, n)
    return train, holdout


class UnconditionalBaseline:
    def __init__(self) -> None:
        self.loc = 0.0
        self.c = 1.0
        self.nu = 6.0

    def fit(self, s: ReturnSamples) -> "UnconditionalBaseline":
        self.loc, self.c, self.nu = fit_vol_scaled_t(s.y, s.sigma_hat)
        return self

    def params_for(self, sigma_hat: float) -> tuple[float, float, float]:
        return self.loc, self.c, self.nu


@dataclass(frozen=True)
class HeadroomResult:
    beats_baseline: bool
    baseline_tail_crps: float
    conditional_tail_crps: float
    delta: float


def _ols(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    xd = np.column_stack([np.ones(len(x)), x])
    beta, *_ = np.linalg.lstsq(xd, y, rcond=None)
    return beta


def conditional_headroom(
    s: ReturnSamples, features: np.ndarray, *, embargo: int, tail_moneyness: tuple[float, ...]
) -> HeadroomResult:
    tr, ho = purged_split(len(s.y), embargo=embargo)
    # unconditional baseline on train
    base = UnconditionalBaseline().fit(
        ReturnSamples(s.anchors[tr], s.y[tr], s.sigma_hat[tr], s.spot[tr]))
    base_params = [(base.loc, base.c, base.nu)] * len(ho)
    base_crps = tail_weighted_crps(s.y[ho], base_params, s.sigma_hat[ho], tail_moneyness)
    # minimal conditional model: loc = OLS(features); log(c) = OLS(features); nu fixed.
    b_loc = _ols(features[tr], s.y[tr])
    resid_scale = np.log(np.abs(s.y[tr] - (np.column_stack([np.ones(len(tr)), features[tr]]) @ b_loc))
                         / s.sigma_hat[tr] + 1e-6)
    b_logc = _ols(features[tr], resid_scale)
    def _pred(i):
        f = np.concatenate([[1.0], features[i]])
        loc = float(f @ b_loc)
        c = float(math.exp(f @ b_logc))
        return (loc, max(c, 1e-4), max(base.nu, _NU_MIN))
    cond_params = [_pred(i) for i in ho]
    cond_crps = tail_weighted_crps(s.y[ho], cond_params, s.sigma_hat[ho], tail_moneyness)
    delta = base_crps - cond_crps  # >0 ⇒ conditional is better (lower CRPS)
    return HeadroomResult(beats_baseline=bool(delta > 0.0 and np.isfinite(delta)),
                          baseline_tail_crps=base_crps, conditional_tail_crps=cond_crps, delta=delta)
```
- [ ] **Step 4: Verify pass.**
- [ ] **Step 5: Failing test — headroom detects a tail-relevant (SCALE) signal, rejects noise**

**Load-bearing insight:** the gate scores tail-weighted CRPS at far-tail moneyness (~3-5σ out), and far-tail probability is driven by **volatility, not the mean**. So the signal the gate must detect is a predictable **scale** signal. A small *location*/mean signal barely moves the far tails and correctly reads as ~0 headroom (a 0.01 location coefficient gives delta ~ −4e-5 at far tails vs ~+5e-3 at near-money) — that is the gate working as designed for the traded far-tail brackets, not a bug.
```python
def test_headroom_detects_scale_signal_and_rejects_noise():
    rng = np.random.default_rng(2)
    n = 30_000
    from scipy.stats import t as st
    sig = rng.uniform(0.01, 0.04, n)
    feat = rng.normal(size=(n, 1))
    tm = (0.87, 0.90, 1.10, 1.13)
    # PLANTED scale signal: the feature genuinely drives the forward return's volatility
    y_signal = sig * np.exp(0.5 * feat[:, 0]) * st.rvs(6.0, size=n, random_state=rng)
    s_sig = ReturnSamples(np.arange(n), y_signal, sig, np.full(n, 60000.0))
    r_sig = conditional_headroom(s_sig, feat, embargo=10, tail_moneyness=tm)
    assert r_sig.beats_baseline and r_sig.delta > 0
    # NOISE: feature unrelated to the return → no real tail lift
    y_noise = sig * st.rvs(6.0, size=n, random_state=rng)
    s_noise = ReturnSamples(np.arange(n), y_noise, sig, np.full(n, 60000.0))
    r_noise = conditional_headroom(s_noise, rng.normal(size=(n, 1)), embargo=10, tail_moneyness=tm)
    assert r_noise.delta < r_sig.delta        # no real lift from noise
```
- [ ] **Step 6: Verify pass.**
- [ ] **Step 7: Commit** — `git -C . add <baseline.py + test> && git -C . commit -m "feat(crypto-dist): unconditional baseline + conditional-headroom gate"`

---

### Task 5: Phase-0 gate runner (`scripts/crypto_distributional_phase0.py`)

**Files:**
- Create: `scripts/crypto_distributional_phase0.py`
- Test: `tests/unit/scripts/test_crypto_distributional_phase0.py`

**Interfaces:**
- Consumes: everything above + `CryptoPriceService`/`CryptoDataStore` (real prices) + `CryptoFeatureExtractor` for the headroom features. Torch-free.
- Produces: `run_phase0(*, load_prices, assets, lookback, horizon_bars, tail_moneyness, feature_fn) -> dict` (injectable, testable with fakes) and `main(argv=None) -> int` (wires real crypto data, writes `data/research/crypto_distributional_phase0_<ts>.json`). The go/no-go verdict is `"go"` iff `conditional_headroom.beats_baseline` on a majority of assets AND the baseline's tail calibration is not already degenerate; else `"stop"` with the rationale.

- [ ] **Step 1: Failing end-to-end test (fake prices with a planted feature signal → "go")** — loads the module via the importlib-by-path convention (see `tests/unit/scripts/test_triage_v17_cohort.py`), builds a synthetic price series whose forward return depends on a causal feature, and asserts `run_phase0(...)["verdict"] == "go"` and that a no-signal series yields `"stop"`. (Full test transcribed at implementation time from the injectable `run_phase0` signature above; mirrors the triage tool's fake-injection pattern.)
- [ ] **Step 2: Verify fail.**
- [ ] **Step 3: Implement `run_phase0` + `main`.** `run_phase0` per asset: `extract_return_targets` → `UnconditionalBaseline.fit` → `tail_calibration` (baseline) → build causal features via `feature_fn` → `conditional_headroom`. Aggregate: `verdict="go"` iff majority of assets have `beats_baseline` AND baseline `tail_crps` finite. `main` wires `CryptoPriceService.get_prices(asset, lookback_bars=lookback+horizon_bars+300)` + a small causal feature set (EWMA vol, k-bar momentum, realized range) and writes the JSON via `json.dumps(_json_safe(rep), ...)` (reuse the sanitizer pattern from the triage tool). Read-only: one JSON out.
- [ ] **Step 4: Verify pass + `mypy` + `ruff check`/`ruff format`.**
- [ ] **Step 5: Commit** — `git -C . add scripts/crypto_distributional_phase0.py tests/unit/scripts/test_crypto_distributional_phase0.py && git -C . commit -m "feat(crypto-dist): Phase-0 de-risk gate runner (go/no-go)"`

---

## GATE RESULT (live, gmk, 2026-07-18) — **STOP**

Ran live on gmk against BTC+ETH, full 19,970-sample history (2020–2026 hourly), significance floor applied.

- **h=1 (the traded short horizon): STOP.** Baseline tail-CRPS = 7.6e-9 (BTC) / 4e-8 (ETH), far below the 1e-4 floor. The far-tail 13% brackets are **near-deterministic** at a 1-hour horizon (a 13% hourly crypto move ~never happens → realized exceedance 0/1), so the unconditional vol-scaled Student-t already prices them near-perfectly. **No conditional headroom** — a neural distributional head cannot improve brackets that are already essentially certain. This is **information-theoretic, not architectural**; v17's strike-blindness barely mattered for brackets that are all ~0/1.
- **h=24 (daily, boundary check): initially read GO** (delta 4.4e-5 / 3.4e-4) — but this was a POINT estimate. **Under the panel-mandated block-bootstrap significance test (see the FINAL VERDICT below), it collapses to STOP.**
- The `min_baseline_crps` floor was validated: at h=1 the raw `rel_improve` was 94% — but off an already-1e-9 baseline (meaningless); without the floor it would have been a false "go" on noise.

## FINAL VERDICT (post panel-review, 2026-07-21) — **comprehensive STOP across the whole surface**

An expert-panel review of the gate (4 legs) found the `delta>0` go-rule needed a significance test (overlapping h-bar labels ⇒ a point delta is nearly noise) and that the conditional scale was ~2× under-estimated (MoM `log|resid/σ|` absorbs `E[log|T_ν|]`). Both fixed: **conditional-scale debias** (re-anchor to the baseline MLE scale) + a **paired circular block-bootstrap CI** (block ≥ horizon); a GO now requires the CI **lower bound** to clear 0 AND the relative-improvement floor. Re-ran the full surface live on gmk (19,970-sample history), including the **actual live KXBTCD daily ladder moneyness** (0.773→1.152):

| horizon × moneyness | point delta | bootstrap 95% CI (lower bound) | verdict |
|---|---|---|---|
| h=1 far-tail (0.87–1.13) | ~1e-9 | — (baseline ~1e-8 ≪ floor) | STOP — near-deterministic brackets |
| h=1 near-money (0.97–1.03) | BTC +2.1e-5 / ETH +9.7e-5 | BTC CI-lo <0; ETH CI-lo >0 but **0.07% rel** | STOP — below the meaningful floor |
| h=24 daily (KXBTCD 0.85–1.15) | BTC +1.3e-4 / ETH +3.2e-4 | **both CI-lo < 0** (BTC −1.5e-4, ETH −8e-5) | STOP — **the earlier "GO" was noise** |

**Conclusion: an unconditional vol-scaled Student-t is a *sufficient* forecaster for crypto scalar-bracket markets across the ENTIRE horizon × moneyness surface** (hourly and daily, near-money to far-tail). There is **no statistically-significant, economically-meaningful conditional headroom beyond volatility** anywhere tested. The single flicker — ETH near-money h=1 — is significant but 0.07% relative, negligible. **candidate_4 (a neural distributional forecaster) is NOT warranted; the honest close is "vol-scaling is enough."** The panel-mandated significance test was decisive: without it the daily "GO" would have triggered a full neural build chasing noise.

**Decision: shelve candidate_4.** The unconditional vol-scaled Student-t baseline is itself a clean, coherent replacement for strike-blind v17 if a concrete forecaster is wanted (an optional "v18 baseline" — cheap, near-perfect, derives all bracket probs via the existing `band_probabilities`).

The whole-branch review (opus) returned READY with no Critical findings; its I1 (no significance test) matched the panel's headline and was fixed before this final verdict.

---

## GATE — evaluate Phase 0 before any Phase-1 (neural) work (original criteria, now resolved above)

The controller runs `scripts/crypto_distributional_phase0.py` live on gmk against real BTC+ETH data (read-only, scratch out). Then:
- **verdict `stop`** → the conditional signal at the traded tails is not distinguishable from the unconditional vol-scaled baseline. STOP. Report: the actionable levers are widening the horizon or narrowing the traded tail, NOT rearchitecting the forecaster. Phase 1 is not built.
- **verdict `go`** → conditional tail signal exists. Write the Phase-1 plan (encoder + torch Student-t head + training + serve + validation), reusing `studentt.py`, `returns_target.py`, and `calibration.py` from this plan.

---

## Self-Review

**Spec coverage:** Phase 0 of the spec = unconditional vol-scaled Student-t baseline (Task 4) + tail-stratified calibration (Task 3) + conditional-headroom go/no-go (Tasks 4–5), on the event-level forward-return target (Task 2) via the Student-t math (Task 1). The spec's Phase-1 components (`encoder.py`, torch head, `train.py`, `serve.py`, `model.py`) are intentionally deferred to a post-gate plan (documented at the GATE). Covered.

**Placeholder scan:** Tasks 1–4 carry complete code + real TDD tests. Task 5's end-to-end test is described by its exact injectable signature + the established importlib fake-injection pattern rather than transcribed in full — acceptable because the runner is thin I/O wiring over the fully-specified units; the implementer transcribes it from the interface at build time. No TBD/"handle edge cases" left in the load-bearing units.

**Type consistency:** `p_above(loc, c, nu, sigma_hat, log_moneyness)` and `params = (loc, c, nu)` tuples are consistent across studentt/calibration/baseline; `ReturnSamples(anchors, y, sigma_hat, spot)` is consistent across returns_target/baseline/runner; `tail_moneyness: tuple[float, ...]` and `tail_weighted_crps`/`tail_calibration` signatures match their call sites. `_NU_MIN` is shared from `studentt.py`.
