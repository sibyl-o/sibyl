"""Tests for RegimeState composite dataclass."""

from __future__ import annotations

import copy

from sibyl.learning.regime_state import RegimeState


class TestRegimeStateDefaults:
    def test_all_fields_none_by_default(self) -> None:
        state = RegimeState()
        for field_name in state.__dataclass_fields__:
            assert getattr(state, field_name) is None

    def test_field_count(self) -> None:
        """Guard against accidental field removal."""
        state = RegimeState()
        assert len(state.__dataclass_fields__) >= 23


class TestRegimeStateAssignment:
    def test_hmm_fields(self) -> None:
        state = RegimeState(hmm_regime=0, hmm_bull_prob=0.8, hmm_bear_prob=0.05)
        assert state.hmm_regime == 0
        assert state.hmm_bull_prob == 0.8
        assert state.hmm_bear_prob == 0.05

    def test_correlation_fields(self) -> None:
        state = RegimeState(correlation_regime=2, cor_level=0.75)
        assert state.correlation_regime == 2
        assert state.cor_level == 0.75

    def test_vix_cor_quadrant(self) -> None:
        state = RegimeState(vix_cor_quadrant=3, vix_level=35.0)
        assert state.vix_cor_quadrant == 3
        assert state.vix_level == 35.0

    def test_hurst_fields(self) -> None:
        state = RegimeState(hurst=0.42, hurst_regime=0)
        assert state.hurst == 0.42
        assert state.hurst_regime == 0

    def test_vol_percentile_fields(self) -> None:
        state = RegimeState(vol_regime=2, vol_percentile=0.85)
        assert state.vol_regime == 2
        assert state.vol_percentile == 0.85

    def test_macro_fields(self) -> None:
        state = RegimeState(macro_regime=3, macro_regime_prob=0.92)
        assert state.macro_regime == 3
        assert state.macro_regime_prob == 0.92

    def test_rv_ratio_fields(self) -> None:
        state = RegimeState(rv_ratio=1.3, norm_momentum=0.5, rv_regime=2)
        assert state.rv_ratio == 1.3
        assert state.rv_regime == 2

    def test_inflation_fields(self) -> None:
        state = RegimeState(inflation_regime=2, stock_bond_corr=0.6)
        assert state.inflation_regime == 2
        assert state.stock_bond_corr == 0.6

    def test_credit_fields(self) -> None:
        state = RegimeState(credit_regime=0, hy_oas_bps=250.0, hy_oas_zscore=-0.5)
        assert state.credit_regime == 0
        assert state.hy_oas_bps == 250.0
        assert state.hy_oas_zscore == -0.5

    def test_crypto_hmm_fields(self) -> None:
        state = RegimeState(crypto_hmm_regime=1, crypto_hmm_confirmed=True)
        assert state.crypto_hmm_regime == 1
        assert state.crypto_hmm_confirmed is True


class TestRegimeStateBehavior:
    def test_repr_includes_fields(self) -> None:
        state = RegimeState(hmm_regime=0)
        r = repr(state)
        assert "hmm_regime=0" in r

    def test_equality(self) -> None:
        a = RegimeState(hmm_regime=1, macro_regime=2)
        b = RegimeState(hmm_regime=1, macro_regime=2)
        assert a == b

    def test_inequality(self) -> None:
        a = RegimeState(hmm_regime=0)
        b = RegimeState(hmm_regime=1)
        assert a != b

    def test_copy_independence(self) -> None:
        a = RegimeState(hmm_regime=0, macro_regime=3)
        b = copy.copy(a)
        b.hmm_regime = 2
        assert a.hmm_regime == 0
        assert b.hmm_regime == 2
