"""Tests for the S5a live surface fit + options-implied bracket priors.

Synthetic chains only — no network. Covers:

* surface fit un-starves the 6 previously-NaN surface features,
* the per-asset TTL cache (second call within TTL does not refit),
* fit-failure fail-soft (features NaN + deduped WARNING, extract unaffected),
* implied-ladder coherence (sum-to-1, floor, monotone CDF integration),
* horizon scaling math (flat known-sigma surface → hand-computed lognormal
  bracket probabilities),
* the 3 new extractor features (present, NaN-safe without a chain),
* dist_eval implied-baseline plumbing.
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from sibyl.cache import TTLCache
from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto import implied_density
from sibyl.domains.crypto.dist_eval import (
    event_rps,
    implied_pmf,
    realized_bracket_index,
    synthetic_ladder,
)
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
from sibyl.domains.crypto.implied_density import (
    FittedVolSurface,
    build_vol_points,
    fit_surface,
    get_fitted_surface,
    implied_bracket_probs,
    implied_ladder_entropy,
    implied_prob_single,
    ladder_entropy,
)
from sibyl.domains.crypto.vol_surface import SVIParams, _svi_total_variance

SPOT = 60000.0
AS_OF = datetime(2026, 7, 3, 12, 0, 0, tzinfo=UTC)

#: The six features the S5a work un-starves.
STARVED_SIX = (
    "iv_skew_25d",
    "implied_skewness_25d",
    "btc_eth_iv_divergence",
    "vol_surface_skew",
    "vol_surface_term_slope",
    "vol_arb_net_skew",
)

NEW_THREE = (
    "implied_bracket_prob",
    "implied_ladder_entropy",
    "implied_vs_market_prob_gap",
)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _lognormal_p_above(strike: float, spot: float, sigma: float, tau: float) -> float:
    d2 = (math.log(spot / strike) - 0.5 * sigma * sigma * tau) / (sigma * math.sqrt(tau))
    return _norm_cdf(d2)


def _make_chain(
    *,
    spot: float = SPOT,
    tte_days: tuple[float, ...] = (1.0, 7.0),
    n_strikes: int = 11,
    params: SVIParams | None = None,
) -> pd.DataFrame:
    """Synthetic per-strike Deribit-like chain a fitter can fit.

    IVs generated from a known SVI smile per expiry (total variance scaled
    to each slice's tte so ATM vol is roughly flat across the term).
    Mirrors ``price_service.get_per_strike_chain`` columns, INCLUDING its
    expiry-in-``timestamp`` quirk.
    """
    p = params or SVIParams(a=0.0016, b=0.02, rho=-0.4, m=0.0, sigma=0.15)
    rows = []
    for days in tte_days:
        tte = days / 365.25
        expiry = AS_OF + timedelta(days=days)
        for k in np.linspace(-0.06, 0.06, n_strikes):
            # Scale the reference (1d) smile total variance linearly in tte
            # → flat-ish ATM term structure with a skewed smile.
            w = float(_svi_total_variance(float(k), p)) * (days / tte_days[0])
            iv = math.sqrt(max(w / tte, 1e-12))
            rows.append(
                {
                    "strike": spot * math.exp(float(k)),
                    "iv": iv,
                    "timestamp": expiry,  # the documented quirk: expiry, not obs time
                    "option_type": "call",
                    "delta": 0.5,
                    "gamma": 0.0001,
                    "nearest_expiry": expiry,
                    "tte_years": tte,
                }
            )
    return pd.DataFrame(rows)


def _make_prices(n: int = 400, start_price: float = SPOT) -> pd.DataFrame:
    rng = np.random.default_rng(7)
    dates = [AS_OF - timedelta(days=n - i) for i in range(n)]
    closes = [start_price]
    for _ in range(n - 1):
        closes.append(closes[-1] * (1 + rng.normal(0.0, 0.02)))
    arr = np.array(closes)
    # Anchor the last close at spot so moneyness is exact.
    arr[-1] = start_price
    return pd.DataFrame(
        {
            "timestamp": pd.to_datetime(dates, utc=True),
            "open": arr,
            "high": arr * 1.01,
            "low": arr * 0.99,
            "close": arr,
            "volume": rng.uniform(100, 1000, n),
        }
    )


def _make_meta(*, hours_out: float = 1.0) -> ContractMetadata:
    expiry = AS_OF + timedelta(hours=hours_out)
    return ContractMetadata(
        domain="crypto",
        contract_type="price_between",
        raw_id="KXBTC-TEST-B60250",
        extra={
            "asset": "BTC",
            "strike": 60000,
            "strike_type": "between",
            "floor": 59750.0,
            "cap": 60250.0,
            "expiry_year": expiry.year,
            "expiry_month": expiry.month,
            "expiry_day": expiry.day,
            "expiry_hour_utc": expiry.hour,
            "expiry_minute_utc": expiry.minute,
        },
    )


def _flat_surface(sigma: float = 0.5, tte_days: float = 1.0) -> FittedVolSurface:
    """Single-slice, no-smile surface with a known flat sigma."""
    tte = tte_days / 365.25
    return FittedVolSurface(
        asset="BTC",
        spot=SPOT,
        fitted_at=AS_OF,
        svi=None,
        essvi=None,
        slice_thetas=((tte, sigma * sigma * tte),),
        front_tte_years=tte,
        n_points=10,
    )


@pytest.fixture(autouse=True)
def _clear_module_state():
    implied_density._surface_cache.clear()
    implied_density._fit_warn_seen.clear()
    yield
    implied_density._surface_cache.clear()
    implied_density._fit_warn_seen.clear()


# ── surface fitting ───────────────────────────────────────────────────────


class TestSurfaceFit:
    def test_fit_synthetic_chain(self):
        surface = fit_surface(_make_chain(), SPOT, AS_OF, asset="BTC")
        assert surface is not None
        assert surface.usable_for_density
        assert surface.svi is not None  # front slice has 11 strikes
        assert surface.essvi is not None  # two expiry slices
        assert len(surface.slice_thetas) == 2
        # Slice keys are rounded to 4 dp for expiry grouping.
        assert surface.front_tte_years == pytest.approx(1.0 / 365.25, abs=1e-4)

    def test_expiry_in_timestamp_quirk_does_not_empty_chain(self):
        # No tte_years column — points must derive tte from the future
        # `timestamp` (the get_per_strike_chain quirk that starved the
        # legacy extractor path).
        chain = _make_chain().drop(columns=["tte_years", "nearest_expiry"])
        points = build_vol_points(chain, SPOT, AS_OF)
        assert len(points) == len(chain)
        ttes = sorted({round(p.tte_years, 4) for p in points})
        assert len(ttes) == 2  # both expiry slices survive

    def test_sparse_chain_returns_none(self):
        chain = _make_chain(n_strikes=1, tte_days=(1.0,))
        assert fit_surface(chain, SPOT, AS_OF) is None

    def test_aggregated_chain_returns_none(self):
        # The store's aggregated chain has no strike/iv columns.
        chain = pd.DataFrame({"timestamp": [AS_OF], "total_oi": [1000.0]})
        assert fit_surface(chain, SPOT, AS_OF) is None
        assert build_vol_points(chain, SPOT, AS_OF) == []

    def test_negative_rho_gives_positive_rr25(self):
        surface = fit_surface(_make_chain(), SPOT, AS_OF)
        assert surface is not None
        # rho < 0 → downside vol rich → positive risk reversal.
        assert surface.rr25_skew() > 0

    def test_fit_residual_stats_finite(self):
        surface = fit_surface(_make_chain(), SPOT, AS_OF)
        assert surface is not None
        assert math.isfinite(surface.fit_mean_abs_rel_residual)
        assert math.isfinite(surface.fit_net_rel_residual)
        # Fit + residuals from the same snapshot → dislocation near zero.
        assert abs(surface.fit_net_rel_residual) < 0.1


class TestTTLCache:
    def test_second_call_within_ttl_does_not_refit(self, monkeypatch):
        calls = {"n": 0}
        real_fit = implied_density.fit_surface

        def counting_fit(*args, **kwargs):
            calls["n"] += 1
            return real_fit(*args, **kwargs)

        monkeypatch.setattr(implied_density, "fit_surface", counting_fit)
        cache: TTLCache[str, FittedVolSurface] = TTLCache(ttl_seconds=300.0)
        chain = _make_chain()

        s1 = get_fitted_surface("BTC", chain, SPOT, AS_OF, cache=cache)
        s2 = get_fitted_surface("BTC", chain, SPOT, AS_OF, cache=cache)
        assert s1 is not None
        assert s2 is s1  # cache hit — the SAME fitted object
        assert calls["n"] == 1

    def test_expired_ttl_refits(self, monkeypatch):
        calls = {"n": 0}
        real_fit = implied_density.fit_surface

        def counting_fit(*args, **kwargs):
            calls["n"] += 1
            return real_fit(*args, **kwargs)

        monkeypatch.setattr(implied_density, "fit_surface", counting_fit)
        cache: TTLCache[str, FittedVolSurface] = TTLCache(ttl_seconds=0.0)
        chain = _make_chain()
        get_fitted_surface("BTC", chain, SPOT, AS_OF, cache=cache)
        get_fitted_surface("BTC", chain, SPOT, AS_OF, cache=cache)
        assert calls["n"] == 2

    def test_cache_keyed_per_asset(self):
        cache: TTLCache[str, FittedVolSurface] = TTLCache(ttl_seconds=300.0)
        chain = _make_chain()
        s_btc = get_fitted_surface("BTC", chain, SPOT, AS_OF, cache=cache)
        s_eth = get_fitted_surface("ETH", chain, SPOT, AS_OF, cache=cache)
        assert s_btc is not None and s_eth is not None
        assert s_btc is not s_eth
        assert s_btc.asset == "BTC" and s_eth.asset == "ETH"


class TestFitFailureFailSoft:
    def test_failure_warns_once_then_debug(self, caplog):
        chain = pd.DataFrame({"timestamp": [AS_OF], "total_oi": [1.0]})
        cache: TTLCache[str, FittedVolSurface] = TTLCache(ttl_seconds=300.0)
        with caplog.at_level(logging.DEBUG, logger="sibyl.domains.crypto.implied_density"):
            assert get_fitted_surface("BTC", chain, SPOT, AS_OF, cache=cache) is None
            assert get_fitted_surface("BTC", chain, SPOT, AS_OF, cache=cache) is None
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1  # fingerprint-deduped (#1188 pattern)

    def test_prediction_unaffected_without_surface(self):
        extractor = CryptoFeatureExtractor(interval="1d")
        features = extractor.extract(_make_prices(), _make_meta(), AS_OF, fitted_surface=None)
        for name in NEW_THREE:
            assert name in features
            assert math.isnan(features[name])
        # Surface features NaN, but the extract itself is intact.
        assert math.isnan(features["vol_surface_skew"])
        assert math.isfinite(features["ret_1d"])


# ── extractor un-starving ─────────────────────────────────────────────────


class TestExtractorUnstarving:
    def test_surface_unstarves_the_six(self):
        surface = fit_surface(_make_chain(), SPOT, AS_OF, asset="BTC")
        assert surface is not None
        extractor = CryptoFeatureExtractor(interval="1h")
        features = extractor.extract(
            _make_prices(),
            _make_meta(),
            AS_OF,
            implied_vol=74.5,
            cross_asset_iv=70.0,  # plugin now wires this (S5a)
            fitted_surface=surface,
        )
        for name in STARVED_SIX:
            assert math.isfinite(features[name]), f"{name} still NaN"

    def test_iv_skew_25d_surface_fallback_only_when_legacy_nan(self):
        surface = fit_surface(_make_chain(), SPOT, AS_OF)
        assert surface is not None
        extractor = CryptoFeatureExtractor(interval="1h")
        # Hourly bars → per-bar vol_30d < 0.01 → legacy proxy NaN → fallback.
        features = extractor.extract(
            _make_prices(), _make_meta(), AS_OF, implied_vol=74.5, fitted_surface=surface
        )
        assert features["iv_skew_25d"] == pytest.approx(surface.rr25_skew())

    def test_vol_arb_ipc_wins_over_surface_fallback(self):
        surface = fit_surface(_make_chain(), SPOT, AS_OF)
        extractor = CryptoFeatureExtractor(interval="1d")
        features = extractor.extract(
            _make_prices(),
            _make_meta(),
            AS_OF,
            fitted_surface=surface,
            ipc_vol_arb={"mean_zscore": 1.5, "net_skew": -0.25},
        )
        assert features["vol_arb_net_skew"] == -0.25
        assert features["vol_arb_mean_zscore"] == 1.5

    def test_new_features_finite_with_surface_and_quote(self):
        surface = fit_surface(_make_chain(), SPOT, AS_OF)
        extractor = CryptoFeatureExtractor(interval="1d")
        features = extractor.extract(
            _make_prices(),
            _make_meta(hours_out=1.0),
            AS_OF,
            fitted_surface=surface,
            kalshi_market={"yes_bid": 40, "yes_ask": 44, "mid": 42, "spread": 4},
        )
        assert math.isfinite(features["implied_bracket_prob"])
        assert 0.0 < features["implied_bracket_prob"] < 1.0
        assert math.isfinite(features["implied_ladder_entropy"])
        assert 0.0 <= features["implied_ladder_entropy"] <= 1.0
        assert features["implied_vs_market_prob_gap"] == pytest.approx(
            features["implied_bracket_prob"] - 0.42
        )

    def test_gap_nan_without_real_quote(self):
        surface = fit_surface(_make_chain(), SPOT, AS_OF)
        extractor = CryptoFeatureExtractor(interval="1d")
        features = extractor.extract(
            _make_prices(),
            _make_meta(),
            AS_OF,
            fitted_surface=surface,
            kalshi_market={"yes_bid": 0, "yes_ask": 0, "mid": 0, "spread": 0},
        )
        assert math.isfinite(features["implied_bracket_prob"])
        assert math.isnan(features["implied_vs_market_prob_gap"])  # never imputed

    def test_expired_contract_gives_nan_priors(self):
        surface = fit_surface(_make_chain(), SPOT, AS_OF)
        extractor = CryptoFeatureExtractor(interval="1d")
        features = extractor.extract(
            _make_prices(),
            _make_meta(hours_out=-2.0),
            AS_OF,
            fitted_surface=surface,
        )
        for name in NEW_THREE:
            assert math.isnan(features[name])

    def test_feature_names_include_new_three(self):
        names = CryptoFeatureExtractor().feature_names()
        for name in NEW_THREE:
            assert name in names


# ── implied ladder coherence ──────────────────────────────────────────────


class TestLadderCoherence:
    def test_full_partition_sums_to_one(self):
        surface = fit_surface(_make_chain(), SPOT, AS_OF)
        markets = synthetic_ladder(SPOT, 1.0)
        probs = implied_bracket_probs(surface, markets, SPOT, 1.0)
        assert probs is not None
        assert len(probs) == len(markets)
        assert sum(probs.values()) == pytest.approx(1.0, abs=1e-9)

    def test_floor_applied(self):
        surface = _flat_surface(sigma=0.3)
        markets = synthetic_ladder(SPOT, 1.0)
        probs = implied_bracket_probs(surface, markets, SPOT, 1.0)
        assert probs is not None
        # Far tails would be ~0 without the floor; post-renorm they stay
        # near (floored) small but strictly positive.
        assert min(probs.values()) > 0.004

    def test_monotone_cdf_integration(self):
        # Bracket probs from the surface must telescope: P(less) + sum(between)
        # + P(greater) built from a monotone survival function.
        surface = _flat_surface(sigma=0.5)
        tau = 1.0 / implied_density.HOURS_PER_YEAR
        p_above = surface.p_above_fn(spot=SPOT, tau=tau)
        boundaries = np.linspace(SPOT * 0.99, SPOT * 1.01, 15)
        values = [p_above(float(b)) for b in boundaries]
        assert all(values[i] >= values[i + 1] for i in range(len(values) - 1))

    def test_none_when_no_surface(self):
        markets = synthetic_ladder(SPOT, 1.0)
        assert implied_bracket_probs(None, markets, SPOT, 1.0) is None

    def test_entropy_bounds(self):
        surface = fit_surface(_make_chain(), SPOT, AS_OF)
        e = implied_ladder_entropy(surface, SPOT, 1.0)
        assert 0.0 <= e <= 1.0
        # Longer horizon → wider density over the same √h-scaled ladder is
        # still well-defined.
        assert math.isfinite(implied_ladder_entropy(surface, SPOT, 6.0))

    def test_entropy_uniform_is_one(self):
        n = 10
        assert ladder_entropy({str(i): 1.0 / n for i in range(n)}) == pytest.approx(1.0)

    def test_entropy_degenerate_is_nan(self):
        assert math.isnan(ladder_entropy({"only": 1.0}))


# ── horizon scaling math ──────────────────────────────────────────────────


class TestHorizonScaling:
    def test_flat_surface_matches_hand_computed_lognormal(self):
        """Known flat sigma → bracket probs equal the analytic lognormal."""
        sigma = 0.5
        surface = _flat_surface(sigma=sigma, tte_days=1.0)
        horizon_hours = 1.0
        tau = horizon_hours / implied_density.HOURS_PER_YEAR

        floor, cap = 59800.0, 60200.0
        expected = _lognormal_p_above(floor, SPOT, sigma, tau) - _lognormal_p_above(
            cap, SPOT, sigma, tau
        )
        got = implied_prob_single(
            surface,
            strike_type="between",
            floor=floor,
            cap=cap,
            spot=SPOT,
            horizon_hours=horizon_hours,
        )
        assert got == pytest.approx(expected, abs=1e-9)

    def test_single_slice_sqrt_tau_scaling(self):
        """One expiry slice → ATM vol flat in tau (pure sqrt-tau variance)."""
        sigma = 0.6
        surface = _flat_surface(sigma=sigma, tte_days=1.0)
        for hours in (0.5, 1.0, 24.0, 24.0 * 7):
            tau = hours / implied_density.HOURS_PER_YEAR
            assert surface.atm_iv_at(tau) == pytest.approx(sigma, rel=1e-9)

    def test_two_slice_power_law_extrapolation_clamped(self):
        """Term structure elasticity is estimated then clamped to [0.5, 2]."""
        t1, t2 = 1.0 / 365.25, 7.0 / 365.25
        s1, s2 = 0.5, 0.6  # rising term structure
        surface = FittedVolSurface(
            asset="BTC",
            spot=SPOT,
            fitted_at=AS_OF,
            svi=None,
            essvi=None,
            slice_thetas=((t1, s1 * s1 * t1), (t2, s2 * s2 * t2)),
            front_tte_years=t1,
            n_points=20,
        )
        tau = 1.0 / implied_density.HOURS_PER_YEAR  # 1h << front expiry
        p = math.log((s2 * s2 * t2) / (s1 * s1 * t1)) / math.log(t2 / t1)
        p = min(max(p, 0.5), 2.0)
        expected_theta = (s1 * s1 * t1) * (tau / t1) ** p
        expected_iv = math.sqrt(expected_theta / tau)
        # Clamp vs front ATM vol
        expected_iv = min(max(expected_iv, 0.25 * s1), 4.0 * s1)
        assert surface.atm_iv_at(tau) == pytest.approx(expected_iv, rel=1e-9)

    def test_extrapolated_atm_vol_clamped_to_front_anchor(self):
        """A pathological term structure cannot blow up the 1h extrapolation."""
        t1, t2 = 1.0 / 365.25, 7.0 / 365.25
        surface = FittedVolSurface(
            asset="BTC",
            spot=SPOT,
            fitted_at=AS_OF,
            svi=None,
            essvi=None,
            # Wildly increasing total variance → elasticity clamp kicks in.
            slice_thetas=((t1, 1e-6), (t2, 1.0)),
            front_tte_years=t1,
            n_points=20,
        )
        front_atm = surface.front_atm_iv
        tau = 0.5 / implied_density.HOURS_PER_YEAR
        iv = surface.atm_iv_at(tau)
        assert 0.25 * front_atm - 1e-12 <= iv <= 4.0 * front_atm + 1e-12


# ── dist_eval plumbing ────────────────────────────────────────────────────


class TestDistEvalImpliedBaseline:
    def test_none_surface_absent(self):
        markets = synthetic_ladder(SPOT, 1.0)
        assert implied_pmf(None, markets, SPOT, 1.0) is None

    def test_implied_baseline_scores(self):
        surface = fit_surface(_make_chain(), SPOT, AS_OF)
        markets = synthetic_ladder(SPOT, 1.0)
        pmf = implied_pmf(surface, markets, SPOT, 1.0)
        assert pmf is not None
        assert sum(pmf.values()) == pytest.approx(1.0, abs=1e-9)
        realized = realized_bracket_index(markets, SPOT * 1.001)
        assert realized is not None
        rps = event_rps(pmf, markets, realized)
        assert rps is not None and 0.0 <= rps <= float(len(markets))

    def test_unfittable_surface_object_fail_soft(self):
        markets = synthetic_ladder(SPOT, 1.0)
        # An object without the FittedVolSurface API must not raise.
        assert implied_pmf(object(), markets, SPOT, 1.0) is None
