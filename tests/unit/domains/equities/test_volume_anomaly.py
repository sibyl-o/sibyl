"""Tests for VolumeAnomalyDetector."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.equities.volume_anomaly import (
    VolumeAnomalyConfig,
    VolumeAnomalyDetector,
    VolumeAnomalySignal,
)


# ------------------------------------------------------------------ #
# Config
# ------------------------------------------------------------------ #


class TestConfig:
    def test_defaults(self) -> None:
        cfg = VolumeAnomalyConfig()
        assert cfg.lookback_days == 20
        assert cfg.z_threshold == 2.0
        assert cfg.breadth_threshold == 0.6
        assert cfg.decay_rate == 0.95

    def test_custom(self) -> None:
        cfg = VolumeAnomalyConfig(lookback_days=10, z_threshold=3.0)
        assert cfg.lookback_days == 10
        assert cfg.z_threshold == 3.0

    def test_frozen(self) -> None:
        cfg = VolumeAnomalyConfig()
        with pytest.raises(AttributeError):
            cfg.lookback_days = 99  # type: ignore[misc]


# ------------------------------------------------------------------ #
# Signal dataclass
# ------------------------------------------------------------------ #


class TestSignal:
    def test_mutable(self) -> None:
        sig = VolumeAnomalySignal(
            relative_volume=1.5,
            volume_z=2.1,
            sector_breadth=0.7,
            composite_signal=0.8,
            is_anomaly=True,
        )
        sig.relative_volume = 2.0
        assert sig.relative_volume == 2.0

    def test_fields(self) -> None:
        sig = VolumeAnomalySignal(
            relative_volume=1.0,
            volume_z=0.0,
            sector_breadth=0.5,
            composite_signal=0.15,
            is_anomaly=False,
        )
        assert sig.is_anomaly is False
        assert sig.sector_breadth == 0.5


# ------------------------------------------------------------------ #
# detect (single stock, no sector)
# ------------------------------------------------------------------ #


class TestDetect:
    def test_normal_volume(self) -> None:
        """Volume near average should not be anomalous."""
        rng = np.random.RandomState(42)
        vols = rng.normal(1_000_000, 50_000, size=30)
        detector = VolumeAnomalyDetector()
        signal = detector.detect(vols)

        assert 0.5 < signal.relative_volume < 1.5
        assert abs(signal.volume_z) < 2.0
        assert signal.is_anomaly is False
        assert signal.sector_breadth == 0.0

    def test_spike(self) -> None:
        """Volume spike should trigger anomaly."""
        # Use varied history so std > 0 for meaningful z-score.
        rng = np.random.default_rng(42)
        history = rng.normal(1_000_000, 100_000, size=20).astype(int)
        vols = np.append(history, 5_000_000)
        detector = VolumeAnomalyDetector()
        signal = detector.detect(vols)

        assert signal.relative_volume > 2.0
        assert signal.volume_z > 2.0
        assert signal.is_anomaly is True

    def test_low_volume(self) -> None:
        """Very low volume should also be anomalous if z exceeds threshold."""
        rng = np.random.default_rng(42)
        history = rng.normal(1_000_000, 100_000, size=20).astype(int)
        vols = np.append(history, 100)
        detector = VolumeAnomalyDetector()
        signal = detector.detect(vols)

        assert signal.relative_volume < 0.5
        assert signal.volume_z < -2.0
        assert signal.is_anomaly is True


# ------------------------------------------------------------------ #
# detect_with_sector
# ------------------------------------------------------------------ #


class TestDetectWithSector:
    def test_broad_sector_activity(self) -> None:
        """All sector stocks spiking → high breadth."""
        rng = np.random.default_rng(42)
        base = rng.normal(1_000_000, 100_000, size=20).astype(int)
        spike = np.append(base, 3_000_000)
        sector = {
            "AAPL": np.append(rng.normal(1_000_000, 100_000, 20).astype(int), 3_000_000),
            "MSFT": np.append(rng.normal(1_000_000, 100_000, 20).astype(int), 3_000_000),
            "GOOG": np.append(rng.normal(1_000_000, 100_000, 20).astype(int), 3_000_000),
        }
        detector = VolumeAnomalyDetector()
        signal = detector.detect_with_sector(spike, sector)

        assert signal.sector_breadth == 1.0
        assert signal.is_anomaly is True
        assert signal.composite_signal > 0.0

    def test_narrow_sector_activity(self) -> None:
        """Only target stock spiking, rest normal → low breadth."""
        rng = np.random.default_rng(42)
        base = rng.normal(1_000_000, 100_000, size=21).astype(int)
        spike = np.append(rng.normal(1_000_000, 100_000, 20).astype(int), 5_000_000)
        sector = {
            "AAPL": base.copy(),
            "MSFT": base.copy(),
            "GOOG": base.copy(),
        }
        detector = VolumeAnomalyDetector()
        signal = detector.detect_with_sector(spike, sector)

        assert signal.sector_breadth < 0.5
        assert signal.is_anomaly is True


# ------------------------------------------------------------------ #
# extract_features
# ------------------------------------------------------------------ #


class TestExtractFeatures:
    def test_without_sector(self) -> None:
        vols = np.array([1_000_000] * 21)
        detector = VolumeAnomalyDetector()
        feats = detector.extract_features(vols)

        assert "vol_relative" in feats
        assert "vol_z" in feats
        assert "vol_sector_breadth" in feats
        assert "vol_composite" in feats
        assert "vol_is_anomaly" in feats
        assert feats["vol_sector_breadth"] == 0.0

    def test_with_sector(self) -> None:
        base = np.array([1_000_000] * 20 + [3_000_000])
        sector = {"A": base.copy(), "B": base.copy()}
        detector = VolumeAnomalyDetector()
        feats = detector.extract_features(base, sector_volumes=sector)

        assert feats["vol_sector_breadth"] > 0.0
        assert isinstance(feats["vol_is_anomaly"], float)


# ------------------------------------------------------------------ #
# Edge cases
# ------------------------------------------------------------------ #


class TestEdgeCases:
    def test_short_array(self) -> None:
        """Single-element array should not crash."""
        detector = VolumeAnomalyDetector()
        signal = detector.detect(np.array([500_000]))

        assert signal.volume_z == 0.0
        assert signal.is_anomaly is False

    def test_zero_volume(self) -> None:
        """All-zero volumes should return safe defaults."""
        detector = VolumeAnomalyDetector()
        signal = detector.detect(np.zeros(25))

        assert signal.relative_volume == 0.0
        assert signal.volume_z == 0.0
        assert signal.is_anomaly is False

    def test_constant_volume(self) -> None:
        """Constant volume → zero std → z=0, not anomalous."""
        detector = VolumeAnomalyDetector()
        signal = detector.detect(np.full(25, 1_000_000))

        assert signal.volume_z == 0.0
        assert signal.is_anomaly is False
        assert signal.relative_volume == pytest.approx(1.0)

    def test_empty_sector_volumes(self) -> None:
        """Empty sector dict → breadth 0."""
        detector = VolumeAnomalyDetector()
        signal = detector.detect_with_sector(np.array([1_000_000] * 21), {})

        assert signal.sector_breadth == 0.0

    def test_custom_z_threshold(self) -> None:
        """Higher z_threshold means spike is no longer anomalous."""
        rng = np.random.default_rng(42)
        vols = np.append(rng.normal(1_000_000, 100_000, 20).astype(int), 2_500_000)
        # Default threshold=2.0 should flag it
        default_det = VolumeAnomalyDetector()
        sig_default = default_det.detect(vols)
        # Very high threshold should not
        strict_det = VolumeAnomalyDetector(VolumeAnomalyConfig(z_threshold=50.0))
        sig_strict = strict_det.detect(vols)

        assert sig_default.is_anomaly is True
        assert sig_strict.is_anomaly is False

    def test_composite_bounds(self) -> None:
        """Composite signal should stay bounded due to tanh normalization."""
        vols = np.array([100] * 20 + [100_000_000])
        sector = {"X": np.array([100] * 20 + [100_000_000])}
        detector = VolumeAnomalyDetector()
        signal = detector.detect_with_sector(vols, sector)

        # tanh caps z component to [-1,1], breadth in [0,1] → composite in [-1,1]
        assert -1.1 <= signal.composite_signal <= 1.1
