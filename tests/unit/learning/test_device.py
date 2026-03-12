"""Tests for sibyl.learning.device — centralized GPU device selection."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from sibyl.learning.device import DeviceConfig, DeviceManager, get_device


@pytest.fixture(autouse=True)
def _reset_singleton():
    """Ensure clean singleton state for every test."""
    DeviceManager.reset()
    yield
    DeviceManager.reset()


class TestGetDevice:
    """Tests for the module-level get_device() convenience function."""

    def test_default_returns_device(self):
        """get_device() returns a valid device (cpu or cuda)."""
        device = get_device()
        assert str(device) in ("cpu", "cuda")

    def test_returns_consistent_type(self):
        """get_device() returns the same object on repeated calls (cached)."""
        d1 = get_device()
        d2 = get_device()
        assert d1 is d2


class TestDeviceManagerSingleton:
    """Tests for singleton behavior."""

    def test_singleton_caches(self):
        """DeviceManager.get() returns the same instance on repeated calls."""
        mgr1 = DeviceManager.get()
        mgr2 = DeviceManager.get()
        assert mgr1 is mgr2

    def test_reset_clears_singleton(self):
        """DeviceManager.reset() clears the cached instance."""
        mgr1 = DeviceManager.get()
        DeviceManager.reset()
        mgr2 = DeviceManager.get()
        assert mgr1 is not mgr2


class TestDeviceConfig:
    """Tests for device selection configuration."""

    @patch("sibyl.learning.device.torch")
    def test_force_device_cpu(self, mock_torch):
        """DeviceConfig(force_device='cpu') forces CPU regardless of GPU."""
        mock_torch.cuda.is_available.return_value = True
        mock_torch.device.return_value = MagicMock(__str__=lambda s: "cpu")

        config = DeviceConfig(force_device="cpu")
        mgr = DeviceManager.get(config)
        device = mgr.select_device()

        mock_torch.device.assert_called_with("cpu")
        assert device is not None

    @patch("sibyl.learning.device.torch")
    def test_prefer_gpu_false(self, mock_torch):
        """DeviceConfig(prefer_gpu=False) returns CPU even if CUDA available."""
        mock_torch.cuda.is_available.return_value = True
        cpu_device = MagicMock()
        cpu_device.__str__ = lambda s: "cpu"
        mock_torch.device.return_value = cpu_device

        config = DeviceConfig(prefer_gpu=False)
        mgr = DeviceManager.get(config)
        device = mgr.select_device()

        mock_torch.device.assert_called_with("cpu")
        assert device is not None

    def test_env_var_override(self, monkeypatch):
        """SIBYL_DEVICE env var overrides all other selection logic."""
        monkeypatch.setenv("SIBYL_DEVICE", "cpu")
        device = get_device()
        assert "cpu" in str(device)


class TestDeviceInfo:
    """Tests for device_info() metadata."""

    def test_device_info_cpu(self):
        """device_info() returns correct dict for CPU device."""
        mgr = DeviceManager.get(DeviceConfig(force_device="cpu"))
        mgr.select_device()
        info = mgr.device_info()

        assert info["backend"] == "cpu"
        assert info["name"] == "cpu"
        assert info["vram_mb"] == 0


class TestNoTorch:
    """Tests for graceful degradation when torch is not available."""

    @patch("sibyl.learning.device.torch", None)
    def test_no_torch_returns_cpu_string(self):
        """When torch is None, get_device() returns the string 'cpu'."""
        device = get_device()
        assert device == "cpu"
        assert isinstance(device, str)
