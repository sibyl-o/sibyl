"""Options-implied density + bracket priors from a live-fitted vol surface (S5a).

Bridges the Deribit per-strike options chain to the crypto event-ladder:

1. :func:`fit_surface` fits the chain into a :class:`FittedVolSurface`
   (eSSVI across expiry slices when the chain supports it, per-expiry SVI
   fallback for sparse chains) with the butterfly-arbitrage checks the
   fitters already enforce.
2. :func:`get_fitted_surface` is the serve-time entry point — a per-asset
   TTL cache (:data:`SURFACE_TTL_SECONDS`, default 300s: the surface moves
   much slower than quotes) so the fit runs once per asset per window, not
   per contract. Fit failure is fail-soft: ``None`` + a fingerprint-deduped
   WARNING (the #1188 NaN-observability pattern) — downstream features stay
   NaN, never a guess.
3. :func:`implied_bracket_probs` / :func:`implied_prob_single` integrate the
   implied density over Kalshi scalar-bracket boundaries, reusing the
   coherent-ladder machinery in :mod:`sibyl.domains.crypto.event_ladder`.

HORIZON APPROXIMATION (prominent, read before trusting the numbers)
-------------------------------------------------------------------
Deribit's shortest expiries are daily+; our Kalshi events settle in ~1h.
The implied density at the event horizon ``tau`` is therefore an
EXTRAPOLATION, not an observation:

* **ATM anchor** — ATM total variance is scaled from the fitted expiry
  slices to the target ``tau``. With >= 2 slices a local power law
  ``theta(tau) = theta_ref * (tau/t_ref)**p`` is used (elasticity ``p``
  estimated from the two nearest slices, clamped to [0.5, 2.0]); with one
  slice ``theta`` scales linearly in ``tau`` — i.e. flat ATM vol, the pure
  sqrt-tau scaling of a lognormal diffusion. The extrapolated ATM vol is
  additionally clamped to [0.25, 4.0] x the front-expiry ATM vol.
* **Smile shape** — the FRONT-expiry smile is applied in log-moneyness:
  eSSVI evaluates ``w(k, theta(tau))`` directly (its power-law ``phi``
  steepens the smile at short tenor); the SVI fallback transfers the front
  smile multiplicatively (``iv(k,tau) = atm(tau) * front_iv(k)/front_iv(0)``,
  a sticky-log-moneyness assumption that UNDERSTATES how much very-short
  smiles steepen).
* **Density** — a lognormal-with-smile-skew: ``P(S_tau > K) = N(d2)`` with
  the strike-dependent ``sigma(k_K, tau)`` plugged into the Black-Scholes
  survival function. This drops the ``dsigma/dK`` term of the full
  Breeden-Litzenberger density. Full B-L was evaluated and REJECTED for v1:
  the serve-time chain's IVs are themselves Brenner-Subrahmanyam
  approximations from mark prices (see ``price_service.get_per_strike_chain``)
  and the horizon extrapolation dominates any second-derivative refinement —
  differentiating an approximated, extrapolated smile twice only amplifies
  noise. Revisit if Deribit mark-IVs are stored per strike.

Whether this extrapolated prior is actually calibrated at our ~1h horizon is
an EMPIRICAL question — that is exactly what the ``implied`` baseline added
to ``dist_eval.py`` measures (RPS vs model / market / naive on settled
events). Treat the prior as a feature, not a truth.

Coherence: over a full event partition the floored (:data:`IMPLIED_PROB_FLOOR`)
probabilities are L1-renormalized and ``|sum - 1|`` is asserted; a single
contract without its siblings uses the monotone-CDF single-bracket path
(no renormalization possible — documented on the function).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sibyl.cache import TTLCache
from sibyl.domains.crypto.event_ladder import (
    band_probabilities,
    band_probability_single,
)
from sibyl.domains.crypto.vol_surface import (
    ESSVIFitter,
    ESSVIParams,
    SVIParams,
    VolPoint,
    VolSurfaceFitter,
    _essvi_total_variance,
    _svi_total_variance,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    import pandas as pd

logger = logging.getLogger(__name__)

#: Surface refit cadence (per asset). The smile moves much slower than spot;
#: 300s mirrors the price service's own options-summaries refresh cooldown.
SURFACE_TTL_SECONDS: float = 300.0

#: Per-bracket probability floor before L1 renormalization (matches the
#: ``naive_trailing_pmf`` floor in ``dist_eval.py``).
IMPLIED_PROB_FLOOR: float = 0.005

#: 24/7 crypto calendar (matches ``OptionsImpliedCalculator`` non-trading-day
#: convention and ``dist_eval.difficulty_band``).
HOURS_PER_YEAR: float = 8760.0

#: ATM-vol extrapolation guards (see module docstring).
_THETA_ELASTICITY_BOUNDS: tuple[float, float] = (0.5, 2.0)
_ATM_VOL_CLAMP: tuple[float, float] = (0.25, 4.0)

#: Fallback tte when the chain carries no usable expiry information.
_DEFAULT_TTE_YEARS: float = 7.0 / 365.25

_SECONDS_PER_YEAR: float = 365.25 * 86400.0

# Fingerprint-deduped fit-failure observability (#1188 pattern: WARNING the
# first time a (asset, reason) fingerprint appears, DEBUG thereafter; never
# raises, never blocks prediction).
_fit_warn_seen: set[str] = set()

_surface_cache: TTLCache[str, FittedVolSurface] = TTLCache(ttl_seconds=SURFACE_TTL_SECONDS)


def _warn_deduped(fingerprint: str, msg: str, *args: Any) -> None:
    first = fingerprint not in _fit_warn_seen
    _fit_warn_seen.add(fingerprint)
    (logger.warning if first else logger.debug)(msg, *args)


# ── fitted surface ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FittedVolSurface:
    """A point-in-time fitted vol surface + the pieces needed to extrapolate.

    ``slice_thetas`` is the ascending ``(tte_years, atm_total_variance)``
    ladder observed on the chain — the term-structure anchor for the horizon
    scaling described in the module docstring. ``svi`` is the front-expiry
    (or, for single-expiry chains, whole-chain) SVI smile; ``essvi`` the
    cross-expiry surface when >= 2 slices supported it.

    ``fit_mean_abs_rel_residual`` / ``fit_net_rel_residual`` are the mean
    |(market_iv - fitted_iv)/fitted_iv| and its signed mean over the points
    used in the fit — the same dislocation statistic OCaml ``vol_arb.ml``
    exports as ``mean_zscore`` / ``net_skew`` (negative = market IVs cheap vs
    the surface). NOTE: because the fit and the residuals come from the SAME
    chain snapshot, ``net`` is near zero right after a fit by construction;
    it only becomes informative as quotes drift within the surface TTL.
    """

    asset: str
    spot: float
    fitted_at: datetime
    svi: SVIParams | None
    essvi: ESSVIParams | None
    slice_thetas: tuple[tuple[float, float], ...]
    front_tte_years: float
    n_points: int
    fit_mean_abs_rel_residual: float = float("nan")
    fit_net_rel_residual: float = float("nan")

    @property
    def usable_for_density(self) -> bool:
        """True when the surface can price an implied density at any tau."""
        return (
            bool(self.slice_thetas)
            and self.front_tte_years > 0
            and math.isfinite(self.front_atm_iv)
            and self.front_atm_iv > 0
        )

    @property
    def front_atm_iv(self) -> float:
        """ATM implied vol of the front expiry slice (annualized)."""
        if not self.slice_thetas:
            return float("nan")
        tte, theta = self.slice_thetas[0]
        if tte <= 0 or theta <= 0:
            return float("nan")
        return math.sqrt(theta / tte)

    def theta_at(self, tau: float) -> float:
        """ATM total variance extrapolated/interpolated to ``tau`` (years)."""
        if tau <= 0 or not self.slice_thetas:
            return float("nan")
        ladder = [(t, th) for t, th in self.slice_thetas if t > 0 and th > 0]
        if not ladder:
            return float("nan")
        if len(ladder) == 1:
            # Single slice: flat ATM vol (pure sqrt-tau total-variance scaling).
            t0, th0 = ladder[0]
            return th0 * (tau / t0)
        # Local power law theta(tau) = theta_ref * (tau/t_ref)**p from the two
        # nearest slices; p clamped so a noisy term structure can't blow up the
        # short-horizon extrapolation.
        if tau <= ladder[0][0]:
            (t0, th0), (t1, th1) = ladder[0], ladder[1]
        elif tau >= ladder[-1][0]:
            (t0, th0), (t1, th1) = ladder[-2], ladder[-1]
        else:
            (t0, th0), (t1, th1) = ladder[0], ladder[1]
            for i in range(1, len(ladder)):
                if ladder[i][0] >= tau:
                    (t0, th0), (t1, th1) = ladder[i - 1], ladder[i]
                    break
        p = math.log(th1 / th0) / math.log(t1 / t0) if t1 != t0 else 1.0
        p = min(max(p, _THETA_ELASTICITY_BOUNDS[0]), _THETA_ELASTICITY_BOUNDS[1])
        return float(th0 * (tau / t0) ** p)

    def atm_iv_at(self, tau: float) -> float:
        """ATM implied vol at ``tau``, clamped vs the front-expiry ATM vol."""
        theta = self.theta_at(tau)
        if not math.isfinite(theta) or theta <= 0 or tau <= 0:
            return float("nan")
        iv = math.sqrt(theta / tau)
        anchor = self.front_atm_iv
        if math.isfinite(anchor) and anchor > 0:
            iv = min(max(iv, _ATM_VOL_CLAMP[0] * anchor), _ATM_VOL_CLAMP[1] * anchor)
        return iv

    def iv_at(self, log_moneyness: float, tau: float) -> float:
        """Implied vol at (k, tau) — front smile shape + ATM term anchor."""
        base = self.atm_iv_at(tau)
        if not math.isfinite(base) or base <= 0:
            return float("nan")
        if self.essvi is not None:
            theta = self.theta_at(tau)
            if math.isfinite(theta) and theta > 0:
                w = float(_essvi_total_variance(log_moneyness, theta, self.essvi))
                if w > 0:
                    return math.sqrt(w / tau)
            return base
        if self.svi is not None and self.front_tte_years > 0:
            w_k = max(float(_svi_total_variance(log_moneyness, self.svi)), 0.0)
            w_0 = max(float(_svi_total_variance(0.0, self.svi)), 0.0)
            if w_0 > 0:
                ratio = math.sqrt(w_k / w_0)
                ratio = min(max(ratio, _ATM_VOL_CLAMP[0]), _ATM_VOL_CLAMP[1])
                return base * ratio
        return base

    def p_above_fn(self, spot: float, tau: float) -> Callable[[float], float]:
        """``p_above(K) = P(S_tau > K)`` under the smile-skewed lognormal.

        ``N(d2)`` with the strike-dependent ``sigma(k_K, tau)`` (rate 0 — a
        ~1h crypto horizon has negligible carry). Degenerate inputs return
        0.5 (mirrors ``event_ladder.lognormal_p_above``); the ladder's
        isotonic step corrects any residual non-monotonicity introduced by
        the strike-dependent vol.
        """

        def _p(strike: float) -> float:
            if strike <= 0 or spot <= 0 or tau <= 0:
                return 0.5
            k = math.log(strike / spot)
            vol = self.iv_at(k, tau)
            if not math.isfinite(vol) or vol <= 0:
                return 0.5
            d2 = (math.log(spot / strike) - 0.5 * vol * vol * tau) / (vol * math.sqrt(tau))
            return 0.5 * (1.0 + math.erf(d2 / math.sqrt(2.0)))

        return _p

    def rr25_skew(self) -> float:
        """Normalized 25%-log-moneyness risk-reversal of the front smile.

        ``(iv(k=-0.25) - iv(k=+0.25)) / iv(0)`` at the front expiry — the
        surface-based stand-in for the extractor's ``iv_skew_25d`` when the
        legacy IV-vs-realized-vol proxy is starved. Positive = downside
        (put) vol rich, the usual crypto/equity fear direction.
        """
        tau = self.front_tte_years
        if tau <= 0:
            return float("nan")
        iv_dn = self.iv_at(-0.25, tau)
        iv_up = self.iv_at(0.25, tau)
        iv_atm = self.iv_at(0.0, tau)
        if (
            not (math.isfinite(iv_dn) and math.isfinite(iv_up) and math.isfinite(iv_atm))
            or iv_atm <= 0
        ):
            return float("nan")
        return (iv_dn - iv_up) / iv_atm


# ── chain → VolPoints ─────────────────────────────────────────────────────


def _tte_years_from(value: Any, as_of: datetime) -> float | None:
    """Seconds-to-expiry as year-fraction, tz-defensive. None when unusable."""
    if value is None:
        return None
    try:
        import pandas as pd

        ts = pd.Timestamp(value)
        if pd.isna(ts):
            return None
        expiry = ts.to_pydatetime()
    except Exception:
        return None
    ref = as_of
    if expiry.tzinfo is None and ref.tzinfo is not None:
        from datetime import UTC as _UTC

        expiry = expiry.replace(tzinfo=_UTC)
    elif expiry.tzinfo is not None and ref.tzinfo is None:
        expiry = expiry.replace(tzinfo=None)
    seconds = float((expiry - ref).total_seconds())
    if seconds <= 0:
        return None
    return seconds / _SECONDS_PER_YEAR


def build_vol_points(
    options_chain: pd.DataFrame,
    spot: float,
    as_of: datetime,
) -> list[VolPoint]:
    """Per-strike chain rows → :class:`VolPoint` list for surface fitting.

    Requires ``strike`` + ``iv`` columns (the per-strike chain; the
    aggregated store chain has neither and yields ``[]`` — fail-soft).
    Per-row time-to-expiry, in preference order: a ``tte_years`` column;
    a ``nearest_expiry`` datetime; the ``timestamp`` column IF it lies in
    the future — ``price_service.get_per_strike_chain`` stores each row's
    EXPIRY in ``timestamp`` (documented quirk; it's also exactly why the
    extractor's legacy ``timestamp <= as_of`` filter emptied the chain and
    starved the surface features live); else :data:`_DEFAULT_TTE_YEARS`.
    """
    if spot <= 0 or options_chain is None or options_chain.empty:
        return []
    if "strike" not in options_chain.columns or "iv" not in options_chain.columns:
        return []

    has_tte = "tte_years" in options_chain.columns
    has_expiry = "nearest_expiry" in options_chain.columns
    has_ts = "timestamp" in options_chain.columns

    points: list[VolPoint] = []
    for _, row in options_chain.iterrows():
        try:
            strike = float(row["strike"])
            iv = float(row["iv"])
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(strike) and strike > 0 and math.isfinite(iv) and iv > 0):
            continue

        tte: float | None = None
        if has_tte:
            try:
                cand = float(row["tte_years"])
                if math.isfinite(cand) and cand > 0:
                    tte = cand
            except (TypeError, ValueError):
                tte = None
        if tte is None and has_expiry:
            tte = _tte_years_from(row.get("nearest_expiry"), as_of)
        if tte is None and has_ts:
            # Future timestamp == expiry-in-timestamp quirk (see docstring).
            tte = _tte_years_from(row.get("timestamp"), as_of)
        if tte is None:
            tte = _DEFAULT_TTE_YEARS

        points.append(
            VolPoint(
                strike=strike,
                tte_years=tte,
                iv=iv,
                log_moneyness=math.log(strike / spot),
            )
        )
    return points


def _slice_thetas(points: list[VolPoint]) -> tuple[tuple[float, float], ...]:
    """Ascending (tte, ATM total variance) per expiry slice (interp at k=0)."""
    import numpy as np

    slices: dict[float, list[VolPoint]] = {}
    for p in points:
        slices.setdefault(round(p.tte_years, 4), []).append(p)

    out: list[tuple[float, float]] = []
    for tte, pts in sorted(slices.items()):
        ks = np.array([p.log_moneyness for p in pts])
        ws = np.array([p.iv**2 * p.tte_years for p in pts])
        order = np.argsort(ks)
        theta = float(np.interp(0.0, ks[order], ws[order]))
        if theta <= 0:
            theta = float(np.mean(ws))
        if theta > 0:
            out.append((tte, theta))
    return tuple(out)


def fit_surface(
    options_chain: pd.DataFrame | None,
    spot: float,
    as_of: datetime,
    *,
    asset: str = "",
) -> FittedVolSurface | None:
    """Fit the chain into a :class:`FittedVolSurface` (eSSVI preferred).

    eSSVI needs >= 2 expiry slices with >= 3 strikes each; the SVI fallback
    fits the front expiry slice when it has >= 5 strikes, else the whole
    chain jointly (the legacy extractor behaviour). Returns ``None`` when
    the chain is too sparse or both fits fail/violate no-arbitrage —
    fail-soft, the caller keeps features NaN.
    """
    points = build_vol_points(options_chain, spot, as_of) if options_chain is not None else []
    if len(points) < 3:
        return None

    essvi: ESSVIParams | None = ESSVIFitter().fit(points, spot=spot)

    thetas = _slice_thetas(points)
    front_tte = thetas[0][0] if thetas else _DEFAULT_TTE_YEARS

    front_points = [p for p in points if round(p.tte_years, 4) == round(front_tte, 4)]
    svi_fitter = VolSurfaceFitter()
    svi: SVIParams | None = None
    if len(front_points) >= svi_fitter.MIN_STRIKES:
        svi = svi_fitter.fit(front_points, spot=spot)
    if svi is None and len(points) >= svi_fitter.MIN_STRIKES:
        svi = svi_fitter.fit(points, spot=spot)

    if svi is None and essvi is None:
        return None

    surface = FittedVolSurface(
        asset=asset.upper(),
        spot=spot,
        fitted_at=as_of,
        svi=svi,
        essvi=essvi,
        slice_thetas=thetas,
        front_tte_years=front_tte,
        n_points=len(points),
    )

    # Relative-IV dislocation stats vs the fit (OCaml vol_arb parity).
    rels: list[float] = []
    for p in points:
        fair = surface.iv_at(p.log_moneyness, p.tte_years)
        if math.isfinite(fair) and fair > 1e-12:
            rels.append((p.iv - fair) / fair)
    if rels:
        n = float(len(rels))
        surface = replace(
            surface,
            fit_mean_abs_rel_residual=sum(abs(r) for r in rels) / n,
            fit_net_rel_residual=sum(rels) / n,
        )
    return surface


def get_fitted_surface(
    asset: str,
    options_chain: pd.DataFrame | None,
    spot: float,
    as_of: datetime,
    *,
    cache: TTLCache[str, FittedVolSurface] | None = None,
) -> FittedVolSurface | None:
    """TTL-cached serve-time surface fit (one fit per asset per 300s window).

    Only successful fits are cached; failures re-attempt on the next call
    (the fit is milliseconds) and emit a fingerprint-deduped WARNING so a
    persistently unfittable chain is visible without log spam.
    """
    key = asset.upper()
    c = cache if cache is not None else _surface_cache
    hit = c.get(key)
    if hit is not None:
        return hit
    try:
        surface = fit_surface(options_chain, spot, as_of, asset=key)
    except Exception:
        logger.debug("vol surface fit raised for %s", key, exc_info=True)
        surface = None
    if surface is None:
        n_rows = 0 if options_chain is None else len(options_chain)
        per_strike = options_chain is not None and "strike" in getattr(options_chain, "columns", ())
        _warn_deduped(
            f"{key}:surface_fit_failed:per_strike={per_strike}",
            "vol surface fit failed for %s (chain rows=%d, per_strike=%s) — "
            "surface features stay NaN",
            key,
            n_rows,
            per_strike,
        )
        return None
    c.set(key, surface)
    return surface


# ── implied bracket priors ────────────────────────────────────────────────


def implied_bracket_probs(
    surface: FittedVolSurface | None,
    markets: list[dict[str, Any]],
    spot: float,
    horizon_hours: float,
    *,
    prob_floor: float = IMPLIED_PROB_FLOOR,
) -> dict[str, float] | None:
    """Options-implied P(bracket) over a FULL event partition.

    Integrates the implied density (module-docstring approximation) over
    every bracket via the coherent ladder (isotonic survival function →
    telescoping), then floors each bracket at ``prob_floor`` and
    L1-renormalizes over the partition; ``|sum - 1|`` is asserted after
    renormalization. Only call with a complete partition (one ``less`` tail
    + betweens + one ``greater`` tail) — renormalizing a partial ladder
    would fabricate mass. Fail-soft ``None`` when the surface is missing or
    unusable.
    """
    if (
        surface is None
        or not surface.usable_for_density
        or spot <= 0
        or horizon_hours <= 0
        or not markets
    ):
        return None
    tau = horizon_hours / HOURS_PER_YEAR
    result = band_probabilities(markets, surface.p_above_fn(spot=spot, tau=tau))
    if not result.probs:
        return None
    floored = {t: max(p, prob_floor) for t, p in result.probs.items()}
    z = sum(floored.values())
    if z <= 0:
        return None
    out = {t: p / z for t, p in floored.items()}
    total = sum(out.values())
    assert abs(total - 1.0) < 1e-6, f"implied ladder incoherent after renorm: sum={total}"
    return out


def implied_prob_single(
    surface: FittedVolSurface | None,
    *,
    strike_type: str | None,
    floor: float | None,
    cap: float | None,
    spot: float,
    horizon_hours: float,
    prob_floor: float = IMPLIED_PROB_FLOOR,
) -> float:
    """Implied prior for ONE contract's bracket (degenerate 1-bracket ladder).

    Used at feature-extraction time where sibling brackets are not in scope:
    the monotone smile-skewed survival function feeds
    :func:`event_ladder.band_probability_single`, floored into
    ``[prob_floor, 1 - prob_floor]``. No partition renormalization is
    possible (or needed — a monotone CDF's single-band probability is
    already coherent). NaN when the surface/geometry is unusable.
    """
    if (
        surface is None
        or not surface.usable_for_density
        or spot <= 0
        or horizon_hours <= 0
        or strike_type not in ("greater", "less", "between")
    ):
        return float("nan")
    tau = horizon_hours / HOURS_PER_YEAR
    try:
        p = band_probability_single(
            strike_type=strike_type,
            floor=floor,
            cap=cap,
            p_above=surface.p_above_fn(spot=spot, tau=tau),
        )
    except ValueError:
        return float("nan")
    return min(max(p, prob_floor), 1.0 - prob_floor)


def ladder_entropy(probs: Mapping[str, float]) -> float:
    """Shannon entropy of a bracket PMF, normalized to [0, 1] by ln(n).

    1.0 = maximally uncertain implied distribution (uniform over brackets),
    0.0 = all mass in one bracket. NaN for degenerate (< 2 bracket) input —
    matching the extractor's normalized-entropy feature convention.
    """
    values = [p for p in probs.values() if p > 0]
    if len(values) < 2:
        return float("nan")
    h = -sum(p * math.log(p) for p in values)
    return h / math.log(len(values))


def implied_ladder_entropy(
    surface: FittedVolSurface | None,
    spot: float,
    horizon_hours: float,
    markets: list[dict[str, Any]] | None = None,
) -> float:
    """Entropy of the implied distribution over an event ladder.

    When ``markets`` is not supplied (feature-extraction time — sibling
    brackets unknown) the pre-registered synthetic Kalshi-style partition
    from ``dist_eval.synthetic_ladder`` is used, making the feature a pure
    function of (surface, spot, horizon). NaN when no usable surface.
    """
    if surface is None or not surface.usable_for_density or spot <= 0 or horizon_hours <= 0:
        return float("nan")
    if markets is None:
        from sibyl.domains.crypto.dist_eval import synthetic_ladder

        markets = synthetic_ladder(spot, horizon_hours)
    probs = implied_bracket_probs(surface, markets, spot, horizon_hours)
    if probs is None:
        return float("nan")
    return ladder_entropy(probs)
