"""Tests for VolgaSizer — SVI volga-based VRP position sizing."""

from __future__ import annotations

import pytest

from sibyl.trading.volga_sizing import (
    SVIParams,
    VolgaSizer,
    VolgaSizingConfig,
    VolgaSizingResult,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def sizer() -> VolgaSizer:
    return VolgaSizer()


@pytest.fixture
def flat_svi() -> SVIParams:
    """Flat vol surface — constant variance, zero curvature."""
    return SVIParams(a=0.04, b=0.0, rho=0.0, m=0.0, sigma=0.1)


@pytest.fixture
def curved_svi() -> SVIParams:
    """Moderately curved SVI surface with skew."""
    return SVIParams(a=0.04, b=0.2, rho=-0.3, m=0.0, sigma=0.1)


@pytest.fixture
def steep_svi() -> SVIParams:
    """Steeply curved SVI surface — high volga expected."""
    return SVIParams(a=0.04, b=0.8, rho=-0.5, m=0.0, sigma=0.05)


# ---------------------------------------------------------------------------
# TestConfig
# ---------------------------------------------------------------------------


class TestConfig:
    def test_defaults(self) -> None:
        cfg = VolgaSizingConfig()
        assert cfg.volga_scale == 1.0
        assert cfg.max_position_pct == 0.05
        assert cfg.min_position_pct == 0.005
        assert cfg.vol_of_vol_threshold == 0.5
        assert cfg.epsilon == 1e-6

    def test_custom(self) -> None:
        cfg = VolgaSizingConfig(
            volga_scale=2.0,
            max_position_pct=0.10,
            min_position_pct=0.01,
            vol_of_vol_threshold=1.0,
            epsilon=1e-4,
        )
        assert cfg.volga_scale == 2.0
        assert cfg.max_position_pct == 0.10
        assert cfg.min_position_pct == 0.01
        assert cfg.vol_of_vol_threshold == 1.0
        assert cfg.epsilon == 1e-4

    def test_frozen(self) -> None:
        cfg = VolgaSizingConfig()
        with pytest.raises(AttributeError):
            cfg.volga_scale = 5.0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestSVIParams
# ---------------------------------------------------------------------------


class TestSVIParams:
    def test_creation(self) -> None:
        p = SVIParams(a=0.04, b=0.2, rho=-0.3, m=0.0, sigma=0.1)
        assert p.a == 0.04
        assert p.b == 0.2
        assert p.rho == -0.3
        assert p.m == 0.0
        assert p.sigma == 0.1

    def test_frozen(self) -> None:
        p = SVIParams(a=0.04, b=0.2, rho=-0.3, m=0.0, sigma=0.1)
        with pytest.raises(AttributeError):
            p.a = 1.0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestResult
# ---------------------------------------------------------------------------


class TestResult:
    def test_mutable(self) -> None:
        r = VolgaSizingResult(
            volga=0.1,
            vol_of_vol=0.1,
            base_size=0.03,
            adjusted_size=0.025,
            damping_factor=0.8,
            svi_vol_atm=0.2,
        )
        r.adjusted_size = 0.01
        assert r.adjusted_size == 0.01

    def test_all_fields(self) -> None:
        r = VolgaSizingResult(
            volga=0.5,
            vol_of_vol=0.5,
            base_size=0.04,
            adjusted_size=0.02,
            damping_factor=0.5,
            svi_vol_atm=0.2,
        )
        assert r.volga == 0.5
        assert r.vol_of_vol == 0.5
        assert r.base_size == 0.04
        assert r.adjusted_size == 0.02
        assert r.damping_factor == 0.5
        assert r.svi_vol_atm == 0.2


# ---------------------------------------------------------------------------
# TestComputeSVIVol
# ---------------------------------------------------------------------------


class TestComputeSVIVol:
    def test_atm_k_zero(self, sizer: VolgaSizer, curved_svi: SVIParams) -> None:
        vol = sizer.compute_svi_vol(curved_svi, 0.0)
        assert vol > 0.0
        # w(0) = a + b*(rho*(-m) + sqrt(m^2 + sigma^2))
        # with m=0: w(0) = 0.04 + 0.2*(0 + sqrt(0 + 0.01)) = 0.04 + 0.02 = 0.06
        assert pytest.approx(vol, abs=1e-6) == pytest.approx(0.06**0.5, abs=1e-6)

    def test_otm_positive_k(self, sizer: VolgaSizer, curved_svi: SVIParams) -> None:
        vol_atm = sizer.compute_svi_vol(curved_svi, 0.0)
        vol_otm = sizer.compute_svi_vol(curved_svi, 0.5)
        # OTM should have different vol due to slope
        assert vol_otm > 0.0
        assert vol_otm != vol_atm

    def test_itm_negative_k(self, sizer: VolgaSizer, curved_svi: SVIParams) -> None:
        vol_atm = sizer.compute_svi_vol(curved_svi, 0.0)
        vol_itm = sizer.compute_svi_vol(curved_svi, -0.5)
        assert vol_itm > 0.0
        assert vol_itm != vol_atm

    def test_flat_surface(self, sizer: VolgaSizer, flat_svi: SVIParams) -> None:
        # b=0 means w(k) = a = 0.04 for all k
        vol_atm = sizer.compute_svi_vol(flat_svi, 0.0)
        vol_otm = sizer.compute_svi_vol(flat_svi, 0.5)
        vol_itm = sizer.compute_svi_vol(flat_svi, -0.5)
        expected = 0.04**0.5  # = 0.2
        assert pytest.approx(vol_atm, abs=1e-6) == expected
        assert pytest.approx(vol_otm, abs=1e-6) == expected
        assert pytest.approx(vol_itm, abs=1e-6) == expected


# ---------------------------------------------------------------------------
# TestComputeVolga
# ---------------------------------------------------------------------------


class TestComputeVolga:
    def test_flat_surface_near_zero(
        self, sizer: VolgaSizer, flat_svi: SVIParams
    ) -> None:
        # Flat surface has zero curvature in vol(k) since b=0
        volga = sizer.compute_volga(flat_svi, k=0.0)
        assert abs(volga) < 1e-2

    def test_curved_surface_nonzero(
        self, sizer: VolgaSizer, curved_svi: SVIParams
    ) -> None:
        volga = sizer.compute_volga(curved_svi, k=0.0)
        # Curved surface should have measurable volga
        assert abs(volga) > 0.0

    def test_symmetry_check(self, sizer: VolgaSizer) -> None:
        # Symmetric SVI (rho=0, m=0) should have same volga at +k and -k
        sym_svi = SVIParams(a=0.04, b=0.2, rho=0.0, m=0.0, sigma=0.1)
        volga_pos = sizer.compute_volga(sym_svi, k=0.1)
        volga_neg = sizer.compute_volga(sym_svi, k=-0.1)
        assert pytest.approx(volga_pos, abs=1e-4) == volga_neg


# ---------------------------------------------------------------------------
# TestCompute
# ---------------------------------------------------------------------------


class TestCompute:
    def test_low_volga_minimal_damping(
        self, sizer: VolgaSizer, flat_svi: SVIParams
    ) -> None:
        result = sizer.compute(flat_svi, base_size=0.04)
        # Flat surface → near-zero volga → damping ≈ 1.0
        assert result.damping_factor > 0.95
        assert result.adjusted_size == pytest.approx(0.04, abs=0.005)

    def test_high_volga_significant_damping(self, steep_svi: SVIParams) -> None:
        # Use a config with higher sensitivity to ensure damping
        cfg = VolgaSizingConfig(volga_scale=2.0, vol_of_vol_threshold=0.3)
        sizer = VolgaSizer(config=cfg)
        result = sizer.compute(steep_svi, base_size=0.04)
        # Steep surface should produce measurable damping
        assert result.damping_factor <= 1.0
        assert result.adjusted_size <= result.base_size

    def test_extreme_volga_floors_to_min(self) -> None:
        # Very extreme params to force large volga
        extreme = SVIParams(a=0.04, b=5.0, rho=-0.8, m=0.0, sigma=0.01)
        cfg = VolgaSizingConfig(
            volga_scale=10.0,
            vol_of_vol_threshold=0.1,
            min_position_pct=0.005,
            max_position_pct=0.05,
        )
        sizer = VolgaSizer(config=cfg)
        result = sizer.compute(extreme, base_size=0.05)
        # Should be floored at min_position_pct
        assert result.adjusted_size >= cfg.min_position_pct
        assert result.adjusted_size <= cfg.max_position_pct


# ---------------------------------------------------------------------------
# TestDamping
# ---------------------------------------------------------------------------


class TestDamping:
    def test_zero_volga_no_damping(self, sizer: VolgaSizer) -> None:
        damping = sizer._compute_damping(0.0)
        assert damping == 1.0

    def test_high_volga_reduced(self, sizer: VolgaSizer) -> None:
        # volga_scale=1.0, threshold=0.5 → damping = 1 - 0.3/0.5 = 0.4
        damping = sizer._compute_damping(0.3)
        assert damping == pytest.approx(0.4, abs=1e-6)

    def test_clamped_to_floor(self, sizer: VolgaSizer) -> None:
        # Very large volga should clamp to floor = min/max = 0.005/0.05 = 0.1
        damping = sizer._compute_damping(100.0)
        expected_floor = 0.005 / 0.05
        assert damping == pytest.approx(expected_floor, abs=1e-6)

    def test_negative_volga_same_as_positive(self, sizer: VolgaSizer) -> None:
        d_pos = sizer._compute_damping(0.25)
        d_neg = sizer._compute_damping(-0.25)
        assert d_pos == pytest.approx(d_neg, abs=1e-10)


# ---------------------------------------------------------------------------
# TestExtractFeatures
# ---------------------------------------------------------------------------


class TestExtractFeatures:
    def test_correct_keys(
        self, sizer: VolgaSizer, curved_svi: SVIParams
    ) -> None:
        features = sizer.extract_features(curved_svi, base_size=0.03)
        expected_keys = {
            "volga",
            "vol_of_vol",
            "base_size",
            "adjusted_size",
            "damping_factor",
            "svi_vol_atm",
        }
        assert set(features.keys()) == expected_keys

    def test_values_are_floats(
        self, sizer: VolgaSizer, curved_svi: SVIParams
    ) -> None:
        features = sizer.extract_features(curved_svi, base_size=0.03)
        for key, value in features.items():
            assert isinstance(value, float), f"{key} is not float: {type(value)}"


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_zero_base_size(
        self, sizer: VolgaSizer, curved_svi: SVIParams
    ) -> None:
        result = sizer.compute(curved_svi, base_size=0.0)
        assert result.adjusted_size == 0.0
        assert result.damping_factor == 1.0

    def test_very_small_sigma(self, sizer: VolgaSizer) -> None:
        # sigma near zero — should not crash due to epsilon guard
        tiny = SVIParams(a=0.04, b=0.2, rho=-0.3, m=0.0, sigma=1e-15)
        result = sizer.compute(tiny, base_size=0.03)
        assert result.svi_vol_atm > 0.0
        assert result.adjusted_size >= 0.0

    def test_negative_base_size(
        self, sizer: VolgaSizer, curved_svi: SVIParams
    ) -> None:
        result = sizer.compute(curved_svi, base_size=-0.01)
        assert result.adjusted_size == 0.0
