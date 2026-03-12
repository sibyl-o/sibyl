"""Tests for SVI volatility surface fitting and feature extraction."""

from __future__ import annotations

import math
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.crypto.vol_surface import (
    ESSVI_FEATURE_NAMES,
    VOL_SURFACE_FEATURE_NAMES,
    ESSVIFitter,
    ESSVIParams,
    SVIParams,
    VolPoint,
    VolSurfaceFitter,
    _essvi_phi,
    _essvi_total_variance,
    _svi_total_variance,
)

# -------------------------------------------------------------------
# Fixtures
# -------------------------------------------------------------------


@pytest.fixture
def fitter() -> VolSurfaceFitter:
    return VolSurfaceFitter()


@pytest.fixture
def known_params() -> SVIParams:
    """A realistic SVI parameterization with mild negative skew."""
    return SVIParams(a=0.04, b=0.15, rho=-0.3, m=-0.02, sigma=0.10)


def _generate_vol_points(
    params: SVIParams,
    spot: float = 60000.0,
    n_strikes: int = 15,
    tte: float = 30.0 / 365.25,
    k_range: tuple[float, float] = (-0.3, 0.3),
) -> list[VolPoint]:
    """Generate synthetic VolPoints from known SVI params."""
    ks = np.linspace(k_range[0], k_range[1], n_strikes)
    points = []
    for k in ks:
        w = float(_svi_total_variance(k, params))
        iv = math.sqrt(max(w / tte, 1e-12))
        strike = spot * math.exp(k)
        points.append(
            VolPoint(
                strike=strike,
                tte_years=tte,
                iv=iv,
                log_moneyness=k,
            )
        )
    return points


# ===================================================================
# Core SVI formula
# ===================================================================


class TestSVIFormula:
    def test_svi_formula_at_atm(self, known_params: SVIParams) -> None:
        """k=0 evaluates to a + b*(-rho*m + sqrt(m**2 + sigma**2))."""
        w = float(_svi_total_variance(0.0, known_params))
        p = known_params
        expected = p.a + p.b * (-p.rho * p.m + math.sqrt(p.m**2 + p.sigma**2))
        assert abs(w - expected) < 1e-12

    def test_svi_formula_symmetry_when_rho_zero(self) -> None:
        """rho=0 -> symmetric smile: w(k) == w(-k) for same |k|."""
        params = SVIParams(a=0.04, b=0.15, rho=0.0, m=0.0, sigma=0.10)
        k_values = [0.05, 0.1, 0.2, 0.5]
        for k in k_values:
            w_pos = float(_svi_total_variance(k, params))
            w_neg = float(_svi_total_variance(-k, params))
            assert abs(w_pos - w_neg) < 1e-12, f"Asymmetric at k={k}"

    def test_svi_formula_vectorized(self, known_params: SVIParams) -> None:
        """SVI formula works with numpy arrays."""
        ks = np.array([-0.2, -0.1, 0.0, 0.1, 0.2])
        ws = _svi_total_variance(ks, known_params)
        assert isinstance(ws, np.ndarray)
        assert ws.shape == (5,)
        assert np.all(np.isfinite(ws))


# ===================================================================
# Fitting
# ===================================================================


class TestFit:
    def test_fit_synthetic_smile(
        self,
        fitter: VolSurfaceFitter,
        known_params: SVIParams,
    ) -> None:
        """Generate VolPoints from known SVIParams, fit recovers params within 1e-3."""
        points = _generate_vol_points(known_params)
        result = fitter.fit(points, spot=60000.0)

        assert result is not None
        assert abs(result.a - known_params.a) < 1e-3
        assert abs(result.b - known_params.b) < 1e-3
        assert abs(result.rho - known_params.rho) < 1e-2
        assert abs(result.m - known_params.m) < 1e-3
        assert abs(result.sigma - known_params.sigma) < 1e-3

    def test_fit_real_like_skew(self, fitter: VolSurfaceFitter) -> None:
        """Negatively-skewed smile (crypto put skew), verify rho < 0."""
        params = SVIParams(a=0.05, b=0.20, rho=-0.5, m=0.0, sigma=0.15)
        points = _generate_vol_points(params, n_strikes=20)
        result = fitter.fit(points, spot=60000.0)

        assert result is not None
        assert result.rho < 0, "Expected negative rho for put skew"

    def test_fit_insufficient_strikes(self, fitter: VolSurfaceFitter) -> None:
        """4 strikes -> returns None."""
        points = _generate_vol_points(
            SVIParams(a=0.04, b=0.15, rho=0.0, m=0.0, sigma=0.10),
            n_strikes=4,
        )
        result = fitter.fit(points, spot=60000.0)
        assert result is None

    def test_fit_empty_list(self, fitter: VolSurfaceFitter) -> None:
        """Empty options list -> returns None."""
        result = fitter.fit([], spot=60000.0)
        assert result is None

    def test_fit_convergence_failure(self, fitter: VolSurfaceFitter) -> None:
        """Pathological data (all same strike) -> returns None, no exception."""
        # All points at the same log-moneyness -> degenerate
        points = [
            VolPoint(strike=60000.0, tte_years=0.1, iv=0.5, log_moneyness=0.0) for _ in range(10)
        ]
        result = fitter.fit(points, spot=60000.0)
        assert result is None

    def test_fit_exactly_five_strikes(self, fitter: VolSurfaceFitter) -> None:
        """Exactly 5 strikes (minimum) should succeed."""
        params = SVIParams(a=0.04, b=0.15, rho=0.0, m=0.0, sigma=0.10)
        points = _generate_vol_points(params, n_strikes=5)
        result = fitter.fit(points, spot=60000.0)
        assert result is not None

    def test_fit_all_same_iv(self, fitter: VolSurfaceFitter) -> None:
        """Flat smile -> b ~ 0, fit succeeds with near-zero curvature."""
        # Flat vol = 0.5 across different strikes
        tte = 30.0 / 365.25
        spot = 60000.0
        points = []
        for k in np.linspace(-0.2, 0.2, 10):
            points.append(
                VolPoint(
                    strike=spot * math.exp(k),
                    tte_years=tte,
                    iv=0.5,
                    log_moneyness=k,
                )
            )
        result = fitter.fit(points, spot=spot)
        assert result is not None
        # b should be very small for flat smile
        features = fitter.extract_features(result)
        assert abs(features["vol_surface_curvature"]) < 0.01


# ===================================================================
# Feature extraction
# ===================================================================


class TestExtractFeatures:
    def test_extract_features_from_params(
        self,
        fitter: VolSurfaceFitter,
        known_params: SVIParams,
    ) -> None:
        """5 features returned, all float, correct keys."""
        features = fitter.extract_features(known_params)
        assert set(features.keys()) == set(VOL_SURFACE_FEATURE_NAMES)
        assert len(features) == 5
        for name, val in features.items():
            assert isinstance(val, float), f"{name} is not float"
            assert math.isfinite(val), f"{name} is not finite"

    def test_extract_features_nan_on_none(
        self,
        fitter: VolSurfaceFitter,
    ) -> None:
        """None params -> dict with 5 NaN values."""
        features = fitter.extract_features(None)
        assert len(features) == 5
        for name, val in features.items():
            assert math.isnan(val), f"{name} should be NaN"

    def test_atm_level_increases_with_a(
        self,
        fitter: VolSurfaceFitter,
    ) -> None:
        """Higher 'a' -> higher vol_surface_atm_level."""
        params_low = SVIParams(a=0.02, b=0.15, rho=-0.3, m=0.0, sigma=0.10)
        params_high = SVIParams(a=0.08, b=0.15, rho=-0.3, m=0.0, sigma=0.10)

        feat_low = fitter.extract_features(params_low)
        feat_high = fitter.extract_features(params_high)

        assert feat_high["vol_surface_atm_level"] > feat_low["vol_surface_atm_level"]

    def test_skew_sign_matches_rho(
        self,
        fitter: VolSurfaceFitter,
    ) -> None:
        """rho < 0 -> vol_surface_skew < 0."""
        params_neg = SVIParams(a=0.04, b=0.15, rho=-0.5, m=0.0, sigma=0.10)
        params_pos = SVIParams(a=0.04, b=0.15, rho=0.5, m=0.0, sigma=0.10)

        feat_neg = fitter.extract_features(params_neg)
        feat_pos = fitter.extract_features(params_pos)

        assert feat_neg["vol_surface_skew"] < 0
        assert feat_pos["vol_surface_skew"] > 0

    def test_curvature_positive(
        self,
        fitter: VolSurfaceFitter,
    ) -> None:
        """Curvature b*sqrt(1-rho^2) always >= 0."""
        for rho in [-0.9, -0.5, 0.0, 0.5, 0.9]:
            params = SVIParams(a=0.04, b=0.15, rho=rho, m=0.0, sigma=0.10)
            features = fitter.extract_features(params)
            assert features["vol_surface_curvature"] >= 0

    def test_feature_names_stable(
        self,
        fitter: VolSurfaceFitter,
    ) -> None:
        """Feature names match expected list for downstream column consistency."""
        expected = [
            "vol_surface_atm_level",
            "vol_surface_skew",
            "vol_surface_curvature",
            "vol_surface_min_variance_moneyness",
            "vol_surface_smile_width",
        ]
        assert VOL_SURFACE_FEATURE_NAMES == expected


# ===================================================================
# Interpolation
# ===================================================================


class TestInterpolateVol:
    def test_interpolate_vol_at_data_points(
        self,
        fitter: VolSurfaceFitter,
        known_params: SVIParams,
    ) -> None:
        """Fit -> interpolate at original strikes, error < 0.5% of IV."""
        tte = 30.0 / 365.25
        points = _generate_vol_points(known_params, tte=tte)
        result = fitter.fit(points, spot=60000.0)
        assert result is not None

        for p in points:
            interp_iv = fitter.interpolate_vol(result, p.log_moneyness, tte)
            rel_err = abs(interp_iv - p.iv) / p.iv
            assert rel_err < 0.005, f"Error {rel_err:.4f} at k={p.log_moneyness:.3f}"

    def test_interpolate_vol_extrapolation(
        self,
        fitter: VolSurfaceFitter,
        known_params: SVIParams,
    ) -> None:
        """Extrapolate beyond data range, returns finite positive value."""
        tte = 30.0 / 365.25
        points = _generate_vol_points(known_params, k_range=(-0.2, 0.2), tte=tte)
        result = fitter.fit(points, spot=60000.0)
        assert result is not None

        # Extrapolate to k = 0.5 (well beyond data range)
        vol = fitter.interpolate_vol(result, 0.5, tte)
        assert math.isfinite(vol)
        assert vol > 0

    def test_interpolate_vol_zero_tte_raises(
        self,
        fitter: VolSurfaceFitter,
        known_params: SVIParams,
    ) -> None:
        """tte=0 raises ValueError."""
        with pytest.raises(ValueError, match="tte must be positive"):
            fitter.interpolate_vol(known_params, 0.0, 0.0)


# ===================================================================
# Edge cases
# ===================================================================


class TestEdgeCases:
    def test_log_moneyness_calculation(self) -> None:
        """spot=100, strike=110 -> k = ln(1.1) ~ 0.0953."""
        spot = 100.0
        strike = 110.0
        k = math.log(strike / spot)
        assert abs(k - math.log(1.1)) < 1e-10

    def test_nan_iv_in_input(self, fitter: VolSurfaceFitter) -> None:
        """VolPoints with NaN iv are filtered before fit."""
        params = SVIParams(a=0.04, b=0.15, rho=0.0, m=0.0, sigma=0.10)
        good_points = _generate_vol_points(params, n_strikes=8)

        # Insert NaN point
        bad = VolPoint(strike=60000.0, tte_years=0.1, iv=float("nan"), log_moneyness=0.0)
        points = good_points + [bad]

        result = fitter.fit(points, spot=60000.0)
        assert result is not None  # NaN should be filtered, not crash

    def test_negative_iv_rejected(self, fitter: VolSurfaceFitter) -> None:
        """Negative IV values filtered out."""
        params = SVIParams(a=0.04, b=0.15, rho=0.0, m=0.0, sigma=0.10)
        good_points = _generate_vol_points(params, n_strikes=8)

        bad = VolPoint(strike=60000.0, tte_years=0.1, iv=-0.5, log_moneyness=0.0)
        points = good_points + [bad]

        result = fitter.fit(points, spot=60000.0)
        assert result is not None

    def test_zero_tte_handled(self, fitter: VolSurfaceFitter) -> None:
        """tte_years=0 -> point excluded (division by zero in w)."""
        params = SVIParams(a=0.04, b=0.15, rho=0.0, m=0.0, sigma=0.10)
        good_points = _generate_vol_points(params, n_strikes=8)

        bad = VolPoint(strike=60000.0, tte_years=0.0, iv=0.5, log_moneyness=0.0)
        points = good_points + [bad]

        result = fitter.fit(points, spot=60000.0)
        assert result is not None

    def test_extreme_moneyness(
        self,
        fitter: VolSurfaceFitter,
        known_params: SVIParams,
    ) -> None:
        """Deep OTM/ITM strikes (k > 2) still produce finite SVI values."""
        for k in [-3.0, -2.0, 2.0, 3.0]:
            w = float(_svi_total_variance(k, known_params))
            assert math.isfinite(w)
            assert w > 0, f"Expected positive total variance at k={k}"


# ===================================================================
# Extractor integration
# ===================================================================


class TestExtractorIntegration:
    """Test vol surface features via the CryptoFeatureExtractor."""

    def _make_prices(self, n: int = 100) -> pd.DataFrame:
        """Create minimal OHLCV DataFrame."""
        base = 60000.0
        rng = np.random.RandomState(42)
        close = base + np.cumsum(rng.randn(n) * 100)
        close = np.maximum(close, 1000.0)  # keep positive
        return pd.DataFrame(
            {
                "timestamp": pd.date_range("2025-01-01", periods=n, freq="D"),
                "open": close * 0.999,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "volume": rng.uniform(1e6, 1e8, n),
            }
        )

    def _make_metadata(self) -> object:
        """Create minimal ContractMetadata."""
        from sibyl.domains.base import ContractMetadata

        return ContractMetadata(
            domain="crypto",
            contract_type="binary",
            raw_id="BTC-70000-UP",
            extra={"strike": 70000, "expiry_year": 2025, "expiry_month": 6, "expiry_day": 27},
        )

    def _make_options_chain(self, spot: float = 60000.0) -> pd.DataFrame:
        """Create mock options chain with per-strike IV data."""
        strikes = np.linspace(50000, 70000, 10)
        # Simulated smile: IV increases away from ATM
        ivs = []
        for s in strikes:
            k = math.log(s / spot)
            iv = 0.5 + 0.3 * k**2  # quadratic smile
            ivs.append(iv)

        return pd.DataFrame(
            {
                "timestamp": [pd.Timestamp("2025-04-01")] * len(strikes),
                "strike": strikes,
                "iv": ivs,
                "nearest_expiry": [pd.Timestamp("2025-04-25")] * len(strikes),
                "total_oi": [100000.0] * len(strikes),
                "max_pain_strike": [60000.0] * len(strikes),
                "net_gamma": [1000.0] * len(strikes),
                "put_call_oi_ratio": [0.8] * len(strikes),
            }
        )

    def test_extractor_includes_vol_surface_features(self) -> None:
        """Full extractor with mock options chain includes 5 vol_surface_* keys."""
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        extractor = CryptoFeatureExtractor()
        prices = self._make_prices()
        metadata = self._make_metadata()
        options_chain = self._make_options_chain()

        features = extractor.extract(
            prices,
            metadata,
            datetime(2025, 4, 1, tzinfo=UTC),
            options_chain=options_chain,
        )

        for name in VOL_SURFACE_FEATURE_NAMES:
            assert name in features, f"Missing feature: {name}"
            # With valid options data, at least some should be finite
        finite_count = sum(1 for n in VOL_SURFACE_FEATURE_NAMES if math.isfinite(features[n]))
        assert finite_count == 5, f"Expected 5 finite features, got {finite_count}"

    def test_extractor_nan_without_options(self) -> None:
        """No options data -> 5 vol_surface_* features are NaN."""
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        extractor = CryptoFeatureExtractor()
        prices = self._make_prices()
        metadata = self._make_metadata()

        features = extractor.extract(
            prices,
            metadata,
            datetime(2025, 4, 1, tzinfo=UTC),
        )

        for name in VOL_SURFACE_FEATURE_NAMES:
            assert name in features, f"Missing feature: {name}"
            assert math.isnan(features[name]), f"{name} should be NaN without options"

    def test_extractor_feature_names_include_vol_surface(self) -> None:
        """feature_names() includes vol surface features."""
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        extractor = CryptoFeatureExtractor()
        names = extractor.feature_names()
        for name in VOL_SURFACE_FEATURE_NAMES:
            assert name in names

    def test_extractor_nan_when_no_strike_column(self) -> None:
        """Options chain without 'strike' column -> NaN features."""
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        extractor = CryptoFeatureExtractor()
        prices = self._make_prices()
        metadata = self._make_metadata()

        # Options chain without per-strike data (aggregated format)
        chain = pd.DataFrame(
            {
                "timestamp": [pd.Timestamp("2025-04-01")],
                "total_oi": [100000.0],
                "max_pain_strike": [60000.0],
                "net_gamma": [1000.0],
                "nearest_expiry": [pd.Timestamp("2025-04-25")],
                "put_call_oi_ratio": [0.8],
            }
        )

        features = extractor.extract(
            prices,
            metadata,
            datetime(2025, 4, 1, tzinfo=UTC),
            options_chain=chain,
        )

        for name in VOL_SURFACE_FEATURE_NAMES:
            assert math.isnan(features[name])


# ===================================================================
# eSSVI (extended SSVI) — Hendriks & Martini 2019
# ===================================================================


def _generate_essvi_points(
    params: ESSVIParams,
    spot: float = 60000.0,
    ttes: tuple[float, ...] = (7 / 365.25, 30 / 365.25, 90 / 365.25),
    n_strikes: int = 10,
    k_range: tuple[float, float] = (-0.3, 0.3),
) -> list[VolPoint]:
    """Generate synthetic VolPoints from known eSSVI params across multiple expiries."""
    points: list[VolPoint] = []
    for tte in ttes:
        # Compute ATM total variance (theta) at this tte
        # For synthetic data, assume theta scales linearly with tte (simple model)
        theta = 0.5**2 * tte  # ATM vol ~50%, total var = vol^2 * tte
        ks = np.linspace(k_range[0], k_range[1], n_strikes)
        for k in ks:
            w = float(_essvi_total_variance(k, theta, params))
            iv = math.sqrt(max(w / tte, 1e-12))
            strike = spot * math.exp(k)
            points.append(
                VolPoint(
                    strike=strike,
                    tte_years=tte,
                    iv=iv,
                    log_moneyness=k,
                )
            )
    return points


class TestESSVIFormula:
    def test_phi_positive_for_positive_theta(self) -> None:
        """φ(θ) > 0 for θ > 0."""
        for theta in [0.01, 0.1, 0.5, 1.0, 5.0]:
            phi = _essvi_phi(theta, eta=1.0, gamma=0.5)
            assert phi > 0, f"phi({theta}) should be positive"

    def test_phi_zero_for_zero_theta(self) -> None:
        """φ(0) = 0 (boundary)."""
        assert _essvi_phi(0.0, eta=1.0, gamma=0.5) == 0.0

    def test_phi_decreases_with_theta(self) -> None:
        """φ(θ) decreases as θ increases (smile flattens with tenor)."""
        phis = [_essvi_phi(t, eta=1.0, gamma=0.5) for t in [0.01, 0.05, 0.1, 0.5]]
        for i in range(len(phis) - 1):
            assert phis[i] > phis[i + 1]

    def test_total_variance_positive(self) -> None:
        """eSSVI total variance is positive for reasonable params."""
        params = ESSVIParams(eta=1.0, rho=-0.3, gamma=0.5)
        for theta in [0.01, 0.05, 0.1]:
            for k in [-0.2, 0.0, 0.2]:
                w = float(_essvi_total_variance(k, theta, params))
                assert w > 0, f"w({k}, {theta}) = {w} should be positive"

    def test_total_variance_symmetry_rho_zero(self) -> None:
        """ρ=0 → symmetric smile."""
        params = ESSVIParams(eta=1.0, rho=0.0, gamma=0.5)
        theta = 0.05
        for k in [0.05, 0.1, 0.2]:
            w_pos = float(_essvi_total_variance(k, theta, params))
            w_neg = float(_essvi_total_variance(-k, theta, params))
            assert abs(w_pos - w_neg) < 1e-12

    def test_total_variance_vectorized(self) -> None:
        """eSSVI works with numpy arrays."""
        params = ESSVIParams(eta=1.0, rho=-0.3, gamma=0.5)
        ks = np.array([-0.2, -0.1, 0.0, 0.1, 0.2])
        ws = _essvi_total_variance(ks, 0.05, params)
        assert isinstance(ws, np.ndarray)
        assert ws.shape == (5,)
        assert np.all(ws > 0)


class TestESSVIFit:
    def test_fit_synthetic_surface(self) -> None:
        """Fit eSSVI to synthetic multi-expiry data, recovers params."""
        true_params = ESSVIParams(eta=1.5, rho=-0.3, gamma=0.5)
        points = _generate_essvi_points(true_params)
        fitter = ESSVIFitter()
        result = fitter.fit(points, spot=60000.0)
        assert result is not None
        assert abs(result.rho - true_params.rho) < 0.15
        assert 0.01 < result.eta < 10.0
        assert 0.01 < result.gamma < 0.99

    def test_fit_insufficient_slices(self) -> None:
        """Only 1 expiry slice → returns None."""
        params = ESSVIParams(eta=1.0, rho=-0.3, gamma=0.5)
        # Only one tte value
        points = _generate_essvi_points(params, ttes=(30 / 365.25,))
        fitter = ESSVIFitter()
        result = fitter.fit(points, spot=60000.0)
        assert result is None

    def test_fit_empty(self) -> None:
        """Empty list → None."""
        fitter = ESSVIFitter()
        assert fitter.fit([], spot=60000.0) is None

    def test_fit_too_few_strikes_per_slice(self) -> None:
        """Slices with < 3 strikes each → None."""
        points = [
            VolPoint(strike=60000.0, tte_years=0.1, iv=0.5, log_moneyness=0.0),
            VolPoint(strike=60000.0, tte_years=0.2, iv=0.5, log_moneyness=0.0),
        ]
        fitter = ESSVIFitter()
        assert fitter.fit(points, spot=60000.0) is None


class TestESSVIFeatures:
    def test_extract_features_keys(self) -> None:
        """3 features returned with correct keys."""
        params = ESSVIParams(eta=1.5, rho=-0.3, gamma=0.5)
        fitter = ESSVIFitter()
        features = fitter.extract_features(params)
        assert set(features.keys()) == set(ESSVI_FEATURE_NAMES)
        assert len(features) == 3
        for v in features.values():
            assert isinstance(v, float)
            assert math.isfinite(v)

    def test_extract_features_nan_on_none(self) -> None:
        """None → 3 NaN features."""
        fitter = ESSVIFitter()
        features = fitter.extract_features(None)
        assert len(features) == 3
        for v in features.values():
            assert math.isnan(v)

    def test_gamma_in_range(self) -> None:
        """Fitted gamma is bounded in (0.01, 0.99)."""
        params = ESSVIParams(eta=1.0, rho=-0.2, gamma=0.6)
        points = _generate_essvi_points(params)
        fitter = ESSVIFitter()
        result = fitter.fit(points, spot=60000.0)
        assert result is not None
        features = fitter.extract_features(result)
        assert 0.01 <= features["vol_surface_power_law_gamma"] <= 0.99

    def test_vol_of_vol_positive(self) -> None:
        """η > 0."""
        params = ESSVIParams(eta=2.0, rho=0.1, gamma=0.4)
        fitter = ESSVIFitter()
        features = fitter.extract_features(params)
        assert features["vol_surface_vol_of_vol"] > 0

    def test_feature_names_stable(self) -> None:
        """Feature name list matches expected."""
        expected = [
            "vol_surface_term_slope",
            "vol_surface_power_law_gamma",
            "vol_surface_vol_of_vol",
        ]
        assert ESSVI_FEATURE_NAMES == expected
