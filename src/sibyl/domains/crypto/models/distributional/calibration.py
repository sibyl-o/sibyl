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


def per_sample_tail_brier(y, params, sigma_hat, tail_moneyness):
    """Per-sample mean Brier score over the tail-moneyness threshold grid.

    Returns an array (one value per sample) of the mean over strikes K of the Brier
    score of the exceedance forecast p_above(logK) vs the realized indicator 1[y>logK].
    A sample with no finite predictions is NaN. This is the paired per-sample quantity
    the block bootstrap resamples; `tail_weighted_crps` is its nanmean.

    NOTE: this is a discrete threshold-grid Brier score (a proper scoring rule, and a
    grid approximation to CRPS), NOT the continuous CRPS. Both models are scored on the
    IDENTICAL grid, so the paired delta is a fair comparison; the absolute magnitude is
    grid-dependent.
    """
    y = np.asarray(y, float)
    out = np.full(len(y), np.nan)
    for idx, ((loc, c, nu), yi, s) in enumerate(zip(params, y, sigma_hat, strict=True)):
        total, cnt = 0.0, 0
        for m in tail_moneyness:
            lm = np.log(m)
            p = p_above(loc, c, nu, s, lm)
            if not np.isfinite(p):
                continue
            total += (p - (1.0 if yi > lm else 0.0)) ** 2
            cnt += 1
        if cnt:
            out[idx] = total / cnt
    return out


def tail_weighted_crps(y, params, sigma_hat, tail_moneyness):
    # Mean per-sample tail Brier over the moneyness grid (see per_sample_tail_brier:
    # this is a grid Brier / discrete-CRPS approximation, not continuous CRPS; the name
    # is kept for back-compat). Both models scored on the same grid → fair paired delta.
    per = per_sample_tail_brier(y, params, sigma_hat, tail_moneyness)
    finite = per[np.isfinite(per)]
    return float(finite.mean()) if finite.size else float("nan")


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
            bins.append(
                {
                    "moneyness": float(m),
                    "pred": float(np.mean(preds)),
                    "emp": float(np.mean(emps)),
                    "n": len(preds),
                }
            )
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
    return TailReport(
        bins=bins,
        pit_tail_ks=pit_ks,
        tail_crps=tail_weighted_crps(y, params, sigma_hat, tail_moneyness),
        n_tail=n_tail,
    )


def _ks_uniform(u: np.ndarray) -> float:
    u = np.sort(u)
    n = len(u)
    cdf = np.arange(1, n + 1) / n
    return float(np.max(np.abs(cdf - u)))
