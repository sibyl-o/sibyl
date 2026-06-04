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
        """get_device() returns a valid device (cpu, cuda, or mps)."""
        device = get_device()
        assert str(device) in ("cpu", "cuda", "mps")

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

    @pytest.fixture(autouse=True)
    def _clear_device_env(self, monkeypatch):
        # These tests drive selection via a mocked torch / explicit DeviceConfig.
        # The CI `test` job sets SIBYL_DEVICE=cpu (to dodge the 8-runner/1-GPU
        # init flake), which would short-circuit _resolve_device before the
        # config/probe logic these tests exercise. Clear it so they test the
        # real selection path.
        monkeypatch.delenv("SIBYL_DEVICE", raising=False)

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


class TestMPSDevice:
    """Tests for Apple Silicon MPS backend selection."""

    @pytest.fixture(autouse=True)
    def _clear_device_env(self, monkeypatch):
        # See TestDeviceConfig._clear_device_env: SIBYL_DEVICE=cpu (CI default)
        # would short-circuit before the mocked MPS-selection logic under test.
        monkeypatch.delenv("SIBYL_DEVICE", raising=False)

    @patch("sibyl.learning.device.torch")
    def test_mps_selected_when_cuda_unavailable(self, mock_torch):
        """MPS is selected when CUDA is absent but MPS is available."""
        mock_torch.cuda.is_available.return_value = False
        mock_torch.backends.mps.is_available.return_value = True
        mps_device = MagicMock()
        mps_device.__str__ = lambda s: "mps"
        mock_torch.device.return_value = mps_device
        mock_torch.randn.return_value = MagicMock(__matmul__=lambda s, o: MagicMock())

        config = DeviceConfig(prefer_gpu=True, probe_matmul=True)
        mgr = DeviceManager.get(config)
        device = mgr.select_device()

        mock_torch.device.assert_called_with("mps")
        assert str(device) == "mps"

    @patch("sibyl.learning.device.torch")
    def test_mps_probe_failure_falls_back_to_cpu(self, mock_torch):
        """If MPS probe matmul fails, falls back to CPU."""
        mock_torch.cuda.is_available.return_value = False
        mock_torch.backends.mps.is_available.return_value = True
        mock_torch.randn.side_effect = RuntimeError("MPS not working")
        cpu_device = MagicMock()
        cpu_device.__str__ = lambda s: "cpu"
        mock_torch.device.return_value = cpu_device

        config = DeviceConfig(prefer_gpu=True, probe_matmul=True)
        mgr = DeviceManager.get(config)
        mgr.select_device()  # side-effect: calls mock_torch.device

        mock_torch.device.assert_called_with("cpu")

    @patch("sibyl.learning.device.torch")
    def test_mps_no_probe_skips_matmul(self, mock_torch):
        """MPS selected without matmul probe when probe_matmul=False."""
        mock_torch.cuda.is_available.return_value = False
        mock_torch.backends.mps.is_available.return_value = True
        mps_device = MagicMock()
        mps_device.__str__ = lambda s: "mps"
        mock_torch.device.return_value = mps_device

        config = DeviceConfig(prefer_gpu=True, probe_matmul=False)
        mgr = DeviceManager.get(config)
        device = mgr.select_device()

        mock_torch.randn.assert_not_called()
        assert str(device) == "mps"

    @patch("sibyl.learning.device.torch")
    def test_mps_device_info(self, mock_torch):
        """device_info() returns mps backend for MPS device."""
        mock_torch.cuda.is_available.return_value = False
        mock_torch.backends.mps.is_available.return_value = True
        mps_device = MagicMock()
        mps_device.__str__ = lambda s: "mps"
        mock_torch.device.return_value = mps_device
        mock_torch.randn.return_value = MagicMock(__matmul__=lambda s, o: MagicMock())

        config = DeviceConfig(prefer_gpu=True)
        mgr = DeviceManager.get(config)
        mgr.select_device()
        info = mgr.device_info()

        assert info["backend"] == "mps"
        assert info["name"] == "apple_silicon"

    @patch("sibyl.learning.device.torch")
    def test_mps_not_available_falls_to_cpu(self, mock_torch):
        """When neither CUDA nor MPS is available, CPU is returned."""
        mock_torch.cuda.is_available.return_value = False
        mock_torch.backends.mps.is_available.return_value = False
        cpu_device = MagicMock()
        cpu_device.__str__ = lambda s: "cpu"
        mock_torch.device.return_value = cpu_device

        config = DeviceConfig(prefer_gpu=True)
        mgr = DeviceManager.get(config)
        mgr.select_device()  # side-effect: calls mock_torch.device

        mock_torch.device.assert_called_with("cpu")


class TestNoTorch:
    """Tests for graceful degradation when torch is not available."""

    @patch("sibyl.learning.device.torch", None)
    def test_no_torch_returns_cpu_string(self):
        """When torch is None, get_device() returns the string 'cpu'."""
        device = get_device()
        assert device == "cpu"
        assert isinstance(device, str)
