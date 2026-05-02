"""Tests for regime_router (P3D) — pure path resolver, no I/O beyond .is_dir()."""

from __future__ import annotations

from pathlib import Path

from sibyl.learning.regime_router import (
    available_regime_variants,
    regime_label,
    resolve_model_dir,
)
from sibyl.learning.regime_state import RegimeState


class TestRegimeLabel:
    def test_unconditional_when_both_missing(self) -> None:
        """No HMM regime AND no vol regime → fall back to base model."""
        assert regime_label(RegimeState()) == "unconditional"

    def test_neutral_when_hmm_is_neutral(self) -> None:
        """HMM regime 1 (neutral) routes to the neutral bucket."""
        s = RegimeState(hmm_regime=1, vol_regime=0)
        assert regime_label(s) == "neutral"

    def test_bull_low_vol(self) -> None:
        s = RegimeState(hmm_regime=0, vol_regime=0)
        assert regime_label(s) == "bull_low_vol"

    def test_bull_high_vol_from_medium(self) -> None:
        """vol_regime 1 (medium) collapses into high_vol bucket."""
        s = RegimeState(hmm_regime=0, vol_regime=1)
        assert regime_label(s) == "bull_high_vol"

    def test_bull_high_vol_from_high(self) -> None:
        s = RegimeState(hmm_regime=0, vol_regime=2)
        assert regime_label(s) == "bull_high_vol"

    def test_bear_low_vol(self) -> None:
        s = RegimeState(hmm_regime=2, vol_regime=0)
        assert regime_label(s) == "bear_low_vol"

    def test_bear_high_vol(self) -> None:
        s = RegimeState(hmm_regime=2, vol_regime=2)
        assert regime_label(s) == "bear_high_vol"

    def test_bull_low_vol_when_vol_missing(self) -> None:
        """HMM bull but no vol info → defaults to low_vol bucket."""
        s = RegimeState(hmm_regime=0)
        assert regime_label(s) == "bull_low_vol"

    def test_neutral_when_only_vol_present(self) -> None:
        """vol_regime present but no hmm_regime → neutral (no direction)."""
        s = RegimeState(vol_regime=2)
        assert regime_label(s) == "neutral"


class TestResolveModelDir:
    def test_unconditional_returns_base(self, tmp_path: Path) -> None:
        """No regime data → base dir (no subdir lookup)."""
        base = tmp_path / "model"
        base.mkdir()
        out = resolve_model_dir(base, RegimeState())
        assert out == base

    def test_returns_base_when_variant_absent(self, tmp_path: Path) -> None:
        """Regime labelable but no trained variant → graceful fallback to base."""
        base = tmp_path / "model"
        base.mkdir()
        s = RegimeState(hmm_regime=0, vol_regime=0)
        out = resolve_model_dir(base, s)
        assert out == base  # no regime_bull_low_vol/ exists yet

    def test_returns_variant_when_present(self, tmp_path: Path) -> None:
        """When the regime subdir exists → use it instead of base."""
        base = tmp_path / "model"
        base.mkdir()
        variant = base / "regime_bull_low_vol"
        variant.mkdir()
        s = RegimeState(hmm_regime=0, vol_regime=0)
        out = resolve_model_dir(base, s)
        assert out == variant

    def test_neutral_routes_to_neutral_variant(self, tmp_path: Path) -> None:
        base = tmp_path / "model"
        base.mkdir()
        (base / "regime_neutral").mkdir()
        s = RegimeState(hmm_regime=1, vol_regime=0)
        out = resolve_model_dir(base, s)
        assert out == base / "regime_neutral"

    def test_accepts_string_path(self, tmp_path: Path) -> None:
        """Path argument may be string or Path."""
        base = tmp_path / "model"
        base.mkdir()
        s = RegimeState(hmm_regime=0, vol_regime=0)
        out = resolve_model_dir(str(base), s)
        assert out == base  # string-in, Path-out

    def test_custom_prefix(self, tmp_path: Path) -> None:
        """Subdir prefix is configurable (so domains with their own
        layout convention can opt in)."""
        base = tmp_path / "model"
        base.mkdir()
        variant = base / "rg_bear_high_vol"
        variant.mkdir()
        s = RegimeState(hmm_regime=2, vol_regime=2)
        out = resolve_model_dir(base, s, subdir_prefix="rg_")
        assert out == variant

    def test_nonexistent_base_returns_base(self, tmp_path: Path) -> None:
        """Even if base doesn't exist, return it (loader's problem to handle)."""
        base = tmp_path / "missing"
        s = RegimeState(hmm_regime=0, vol_regime=0)
        out = resolve_model_dir(base, s)
        assert out == base


class TestAvailableRegimeVariants:
    def test_empty_when_base_missing(self, tmp_path: Path) -> None:
        assert available_regime_variants(tmp_path / "missing") == []

    def test_empty_when_no_variants(self, tmp_path: Path) -> None:
        base = tmp_path / "model"
        base.mkdir()
        (base / "weights.pkl").write_text("")  # non-dir, ignored
        (base / "other_subdir").mkdir()  # no regime_ prefix, ignored
        assert available_regime_variants(base) == []

    def test_lists_present_variants_sorted(self, tmp_path: Path) -> None:
        base = tmp_path / "model"
        base.mkdir()
        (base / "regime_bull_low_vol").mkdir()
        (base / "regime_bear_high_vol").mkdir()
        (base / "regime_neutral").mkdir()
        out = available_regime_variants(base)
        assert out == ["bear_high_vol", "bull_low_vol", "neutral"]

    def test_custom_prefix(self, tmp_path: Path) -> None:
        base = tmp_path / "model"
        base.mkdir()
        (base / "rg_bear_low_vol").mkdir()
        (base / "regime_bull_low_vol").mkdir()  # not the right prefix
        out = available_regime_variants(base, subdir_prefix="rg_")
        assert out == ["bear_low_vol"]
