"""Evaluation helpers for the S4 distributional challenger (RPS-native).

Pure functions behind ``scripts/eval_crypto_dist_v1.py`` so every metric the
pre-registered evidence bar depends on is unit-testable on synthetic data:

* event-level RPS (reuses the canonical
  :func:`sibyl.monitoring.scoreboard_metrics.ranked_probability_score` — the
  exact metric the ADR-021 scoreboard settles crypto on),
* the NAIVE baseline — trailing-30d historical bracket-frequency distribution
  (panel requirement: the challenger must beat "just use recent history"),
* PIT / central-interval coverage calibration diagnostics,
* per-difficulty-band breakdown (S1-style bands on the realized move's
  vol-normalized size),
* paired Wilcoxon signed-rank significance on per-event RPS deltas.

Measurement is fail-soft (a degenerate event returns ``None`` and is skipped,
never fabricated); the *trading-side* coherence gate lives in
``dist_model.bracket_pmf_from_cdf`` and stays fail-closed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import numpy as np

from sibyl.monitoring.scoreboard_metrics import ranked_probability_score

logger = logging.getLogger(__name__)

#: Pre-registered synthetic-ladder geometry (used when real Kalshi event
#: geometry is unavailable): brackets of relative width ``0.0025·√h`` around
#: spot, ``N_BETWEEN`` between-brackets + 2 tails — mirrors the hourly Kalshi
#: BTC ladder shape (≈$250 brackets at $100k spot for h=1).
SYNTHETIC_BRACKET_REL_WIDTH_1H: float = 0.0025
N_BETWEEN: int = 12

#: Pre-registered PIT coverage tolerances (evidence bar: within ±5 %).
COVERAGE_LEVELS: tuple[float, ...] = (0.80, 0.90)

#: S1-style difficulty bands on z = |y| / (σ_30d·√(h/8760)) — how far the
#: realized move landed from the decision-time spot in vol units. ``easy``
#: events settle near spot (the modal bracket region); ``tail`` events are
#: the far-OTM stress case the non-inferiority clause covers.
DIFFICULTY_BANDS: tuple[tuple[str, float, float], ...] = (
    ("easy_z<0.5", 0.0, 0.5),
    ("mid_0.5<=z<1.5", 0.5, 1.5),
    ("tail_z>=1.5", 1.5, float("inf")),
)


# ── synthetic ladder geometry ─────────────────────────────────────────────


def synthetic_ladder(
    spot: float,
    horizon_hours: float,
    *,
    n_between: int = N_BETWEEN,
    rel_width_1h: float = SYNTHETIC_BRACKET_REL_WIDTH_1H,
) -> list[dict[str, Any]]:
    """A Kalshi-style scalar-bracket partition centered on ``spot``.

    Bracket width scales √h (diffusive). Returns market dicts compatible with
    ``dist_model.bracket_pmf_from_cdf`` (one ``less`` tail, ``n_between``
    between-brackets, one ``greater`` tail), tickers ``B00…``/``LESS``/
    ``GREATER``, in ascending price order.
    """
    if spot <= 0:
        raise ValueError(f"spot must be positive, got {spot}")
    width = spot * rel_width_1h * float(np.sqrt(max(horizon_hours, 1e-9)))
    half = n_between // 2
    edges = [spot + (i - half) * width for i in range(n_between + 1)]
    markets: list[dict[str, Any]] = [
        {"ticker": "LESS", "strike_type": "less", "cap_strike": edges[0]}
    ]
    for i in range(n_between):
        markets.append(
            {
                "ticker": f"B{i:02d}",
                "strike_type": "between",
                "floor_strike": edges[i],
                "cap_strike": edges[i + 1],
            }
        )
    markets.append({"ticker": "GREATER", "strike_type": "greater", "floor_strike": edges[-1]})
    return markets


def realized_bracket_index(markets: list[dict[str, Any]], settle_price: float) -> int | None:
    """Index (ascending price order) of the bracket ``settle_price`` lands in.

    ``markets`` must already be in ascending price order (as produced by
    :func:`synthetic_ladder` or sorted real geometry). Between-brackets are
    half-open ``[floor, cap)`` so a boundary settle resolves uniquely; the
    ``greater`` tail is closed at its floor.
    """
    for i, m in enumerate(markets):
        st = m.get("strike_type")
        floor = m.get("floor_strike", m.get("floor"))
        cap = m.get("cap_strike", m.get("cap"))
        if st == "less" and cap is not None and settle_price <= float(cap):
            return i
        if (
            st == "between"
            and floor is not None
            and cap is not None
            and float(floor) <= settle_price < float(cap)
        ):
            return i
        if st == "greater" and floor is not None and settle_price >= float(floor):
            return i
    return None


def sort_markets_ascending(markets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort a bracket partition into ascending price order (less→…→greater)."""

    def _key(m: dict[str, Any]) -> float:
        st = m.get("strike_type")
        floor = m.get("floor_strike", m.get("floor"))
        cap = m.get("cap_strike", m.get("cap"))
        if st == "less":
            return float("-inf")
        if st == "greater":
            return float(floor) if floor is not None else float("inf")
        return float(floor) if floor is not None else float(cap or 0)

    return sorted(markets, key=_key)


def event_rps(
    probs_by_ticker: dict[str, float],
    markets_ascending: list[dict[str, Any]],
    realized_idx: int,
) -> float | None:
    """Event-level RPS for one probability assignment over an ordered ladder."""
    probs = []
    for m in markets_ascending:
        t = m.get("ticker") or m.get("contract_id")
        p = probs_by_ticker.get(str(t))
        if p is None:
            return None
        probs.append(float(p))
    return ranked_probability_score(np.asarray(probs, dtype=float), realized_idx)


# ── naive trailing-history baseline ───────────────────────────────────────


def naive_trailing_pmf(
    trailing_log_returns: np.ndarray,
    markets_ascending: list[dict[str, Any]],
    spot: float,
    *,
    prob_floor: float = 0.005,
) -> dict[str, float] | None:
    """Trailing historical bracket-frequency distribution (the naive baseline).

    Buckets the trailing-window realized log-returns (same horizon as the
    event) into the event's brackets, floors + renormalizes. Returns ``None``
    when the window is empty (measurement fail-soft — skip, don't fabricate).
    """
    r = np.asarray(trailing_log_returns, dtype=float)
    r = r[np.isfinite(r)]
    if r.size == 0:
        return None
    settles = spot * np.exp(r)
    counts: dict[str, float] = {}
    for m in markets_ascending:
        t = str(m.get("ticker") or m.get("contract_id"))
        counts[t] = 0.0
    for s in settles:
        idx = realized_bracket_index(markets_ascending, float(s))
        if idx is not None:
            t = str(
                markets_ascending[idx].get("ticker") or markets_ascending[idx].get("contract_id")
            )
            counts[t] += 1.0
    total_hits = sum(counts.values())
    if total_hits <= 0:
        return None
    floored = {t: max(c / total_hits, prob_floor) for t, c in counts.items()}
    z = sum(floored.values())
    return {t: p / z for t, p in floored.items()}


def implied_pmf(
    surface: Any | None,
    markets_ascending: list[dict[str, Any]],
    spot: float,
    horizon_hours: float,
    *,
    prob_floor: float = 0.005,
) -> dict[str, float] | None:
    """The IMPLIED ladder: options-surface density integrated per bracket.

    Fourth baseline (model vs incumbent/v16b vs market vs naive vs IMPLIED):
    the options-implied prior from a point-in-time
    :class:`~sibyl.domains.crypto.implied_density.FittedVolSurface`,
    floored + L1-renormalized over the partition. This is the empirical
    test of the S5a 1h-horizon extrapolation (front-smile shape + power-law
    ATM total-variance scaling — see the ``implied_density`` module
    docstring): if the approximation is mis-calibrated at our horizon, its
    RPS shows it. Fail-soft ``None`` when no surface was fittable in the
    eval window (baseline absent, counted by the caller — never fabricated).
    """
    if surface is None:
        return None
    try:
        from sibyl.domains.crypto.implied_density import implied_bracket_probs

        return implied_bracket_probs(
            surface,
            markets_ascending,
            spot,
            horizon_hours,
            prob_floor=prob_floor,
        )
    except Exception:  # measurement fail-soft — skip, don't fabricate
        logger.debug("implied baseline unavailable", exc_info=True)
        return None


def market_pmf_from_prices(
    price_cents_by_ticker: dict[str, int | float | None],
) -> dict[str, float] | None:
    """The MARKET ladder: renormalized implied probabilities from real quotes.

    ``market_price_cents`` (1–99 = implied %) per bracket, renormalized to a
    PMF. Any missing/degenerate quote voids the event for the market baseline
    (``None``) — the panel requires the market comparison be computed only
    where prices are REAL, never imputed.
    """
    probs: dict[str, float] = {}
    for t, cents in price_cents_by_ticker.items():
        if cents is None:
            return None
        c = float(cents)
        if not 0 < c < 100:
            return None
        probs[t] = c / 100.0
    total = sum(probs.values())
    if total <= 0:
        return None
    return {t: p / total for t, p in probs.items()}


# ── calibration diagnostics ───────────────────────────────────────────────


@dataclass(frozen=True)
class CalibrationReport:
    """PIT + central-interval coverage over a held-out sample."""

    n: int
    pit_values: np.ndarray
    coverage: dict[float, float]  # nominal → empirical

    def to_dict(self) -> dict[str, Any]:
        hist, _ = np.histogram(self.pit_values, bins=10, range=(0.0, 1.0))
        return {
            "n": self.n,
            "coverage": {f"{k:.2f}": v for k, v in self.coverage.items()},
            "coverage_gap": {f"{k:.2f}": abs(v - k) for k, v in self.coverage.items()},
            "pit_histogram_10bin": hist.tolist(),
            "pit_mean": float(np.mean(self.pit_values)) if self.n else None,
        }


def calibration_report(
    pit_values: np.ndarray,
    *,
    levels: tuple[float, ...] = COVERAGE_LEVELS,
) -> CalibrationReport:
    """Empirical central-interval coverage from PIT values.

    The realized outcome falls inside the central ``c`` interval exactly when
    its PIT lies in ``[(1−c)/2, (1+c)/2]`` — so coverage is computable from
    PITs alone.
    """
    pit = np.asarray(pit_values, dtype=float)
    pit = pit[np.isfinite(pit)]
    cov: dict[float, float] = {}
    for c in levels:
        lo, hi = (1.0 - c) / 2.0, (1.0 + c) / 2.0
        cov[c] = float(np.mean((pit >= lo) & (pit <= hi))) if pit.size else float("nan")
    return CalibrationReport(n=int(pit.size), pit_values=pit, coverage=cov)


# ── difficulty bands ──────────────────────────────────────────────────────


def difficulty_band(
    y_log_return: float, vol_30d_annualized: float, horizon_hours: float
) -> str | None:
    """S1-style band from the vol-normalized realized move size.

    ``z = |y| / (σ_30d·√(h/8760))`` — 8760 = hours/year, matching the
    annualized ``vol_30d`` feature convention. ``None`` when the vol input is
    degenerate (band unknown; the event still scores in the headline metric).
    """
    if not np.isfinite(vol_30d_annualized) or vol_30d_annualized <= 0 or horizon_hours <= 0:
        return None
    z = abs(y_log_return) / (vol_30d_annualized * np.sqrt(horizon_hours / 8760.0))
    for name, lo, hi in DIFFICULTY_BANDS:
        if lo <= z < hi:
            return name
    return None  # pragma: no cover — bands partition [0, inf)


# ── paired significance ───────────────────────────────────────────────────


def wilcoxon_paired(rps_a: np.ndarray, rps_b: np.ndarray) -> dict[str, float | int | str | None]:
    """Wilcoxon signed-rank on per-event RPS deltas (a − b), two-sided.

    ``a`` beating ``b`` (lower RPS) shows as a negative median delta with
    small p. Ties (zero deltas) are dropped per the standard ``wilcox``
    zero-handling; degenerate inputs return ``p=None`` rather than a
    fabricated significance.
    """
    a = np.asarray(rps_a, dtype=float)
    b = np.asarray(rps_b, dtype=float)
    if a.shape != b.shape:
        raise ValueError(f"paired arrays must match: {a.shape} vs {b.shape}")
    ok = np.isfinite(a) & np.isfinite(b)
    d = a[ok] - b[ok]
    d = d[d != 0.0]
    out: dict[str, float | int | str | None] = {
        "n_pairs": int(ok.sum()),
        "n_nonzero": int(d.size),
        "mean_delta": float(np.mean(a[ok] - b[ok])) if ok.any() else None,
        "median_delta": float(np.median(a[ok] - b[ok])) if ok.any() else None,
    }
    if d.size < 10:
        out["statistic"] = None
        out["p_value"] = None
        out["note"] = "fewer than 10 non-tied pairs — significance not computable"
        return out
    from scipy.stats import wilcoxon

    res = wilcoxon(d, alternative="two-sided")
    out["statistic"] = float(res.statistic)
    out["p_value"] = float(res.pvalue)
    return out


# ── aggregation ───────────────────────────────────────────────────────────


def summarize_rps(per_event: np.ndarray) -> dict[str, Any]:
    """Headline mean RPS + count for one scorer (lower is better)."""
    v = np.asarray(per_event, dtype=float)
    v = v[np.isfinite(v)]
    return {
        "n_events": int(v.size),
        "mean_rps": float(np.mean(v)) if v.size else None,
        "median_rps": float(np.median(v)) if v.size else None,
    }
