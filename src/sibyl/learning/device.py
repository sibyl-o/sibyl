"""Centralized GPU device selection for all DL modules.

Replaces the _get_device() copy-paste across 10+ files with a single
source of truth. Handles CUDA, ROCm (via HIP), MPS (Apple Silicon),
and CPU fallback.

Usage:
    from sibyl.learning.device import get_device
    device = get_device()  # torch.device("cuda") / "mps" / "cpu"
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from typing import Any, ClassVar

logger = logging.getLogger(__name__)

try:
    import torch
except ImportError:
    torch = None  # type: ignore[assignment]


@dataclass
class DeviceConfig:
    """Configuration for device selection."""

    force_device: str | None = None  # "cpu", "cuda", "cuda:0" — None = auto
    prefer_gpu: bool = True
    probe_matmul: bool = True  # Verify GPU with small matmul
    memory_budget_mb: int = 0  # 0 = no limit


class DeviceManager:
    """Singleton GPU device selector. Single source of truth for all DL modules."""

    _instance: ClassVar[DeviceManager | None] = None
    _lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self, config: DeviceConfig | None = None) -> None:
        self._config = config or DeviceConfig()
        self._cached_device: Any = None
        self._device_info: dict[str, Any] = {}

    @classmethod
    def get(cls, config: DeviceConfig | None = None) -> DeviceManager:
        """Get or create the singleton instance (thread-safe)."""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls(config)
        return cls._instance

    @classmethod
    def reset(cls) -> None:
        """Reset singleton (for testing)."""
        with cls._lock:
            cls._instance = None

    def select_device(self, memory_required_mb: int = 0) -> Any:
        """Select the best available device.

        Returns torch.device (typed as Any to avoid import error when torch missing).

        Priority:
        1. SIBYL_DEVICE env var
        2. force_device config
        3. CUDA/ROCm if available and probe passes
        4. CPU fallback
        """
        if torch is None:
            self._device_info = {"backend": "cpu", "name": "cpu", "vram_mb": 0}
            return "cpu"  # No torch — return string for compatibility

        if self._cached_device is not None:
            return self._cached_device

        device = self._resolve_device(memory_required_mb)
        self._cached_device = device
        self._populate_info(device)
        logger.info(
            "DeviceManager selected: %s (backend=%s)",
            device,
            self._device_info.get("backend", "cpu"),
        )
        return device

    def _resolve_device(self, memory_required_mb: int) -> Any:
        """Internal resolution logic."""
        # 1. SIBYL_DEVICE env var (highest priority, for systemd services)
        env_device = os.environ.get("SIBYL_DEVICE", "").strip()
        if env_device:
            dev = torch.device(env_device)
            logger.info("Using SIBYL_DEVICE=%s", env_device)
            return dev

        # 2. force_device config
        if self._config.force_device:
            dev = torch.device(self._config.force_device)
            logger.info("Using force_device=%s", self._config.force_device)
            return dev

        # 3. Auto-detect GPU
        if not self._config.prefer_gpu:
            return torch.device("cpu")

        if not torch.cuda.is_available():
            return self._try_mps()

        # Memory check
        if memory_required_mb > 0 or self._config.memory_budget_mb > 0:
            try:
                free_mb, _ = torch.cuda.mem_get_info()
                free_mb = free_mb // (1024 * 1024)
                required = max(memory_required_mb, self._config.memory_budget_mb)
                if free_mb < required:
                    logger.warning(
                        "GPU has %dMB free, need %dMB — falling back to CPU",
                        free_mb,
                        required,
                    )
                    return torch.device("cpu")
            except Exception:
                pass  # mem_get_info not available on all backends

        # Probe matmul to verify GPU actually works
        if self._config.probe_matmul:
            try:
                t = torch.randn(2, 2, device="cuda")
                _ = t @ t
            except Exception:
                logger.warning("GPU probe matmul failed, falling back to CPU")
                return torch.device("cpu")

        return torch.device("cuda")

    def _try_mps(self) -> Any:
        """Try Apple Metal Performance Shaders backend, fall back to CPU."""
        if not hasattr(torch.backends, "mps") or not torch.backends.mps.is_available():
            return torch.device("cpu")

        if self._config.probe_matmul:
            try:
                t = torch.randn(2, 2, device="mps")
                _ = (t @ t).cpu()  # .cpu() forces sync — catches lazy MPS errors
            except Exception:
                logger.warning("MPS probe matmul failed, falling back to CPU")
                return torch.device("cpu")

        return torch.device("mps")

    def _populate_info(self, device: Any) -> None:
        """Populate device info dict."""
        if torch is None or str(device) == "cpu":
            self._device_info = {"backend": "cpu", "name": "cpu", "vram_mb": 0}
            return

        if str(device) == "mps":
            self._device_info = {"backend": "mps", "name": "apple_silicon", "vram_mb": 0}
            return

        backend = "rocm" if getattr(torch.version, "hip", None) is not None else "cuda"
        name = "unknown"
        vram_mb = 0
        try:
            if torch.cuda.is_available():
                name = torch.cuda.get_device_name(0)
                _, total = torch.cuda.mem_get_info()
                vram_mb = total // (1024 * 1024)
        except Exception:
            pass

        self._device_info = {"backend": backend, "name": name, "vram_mb": vram_mb}

    def device_info(self) -> dict[str, Any]:
        """Return device info dict. Call select_device() first."""
        if not self._device_info:
            self.select_device()
        return dict(self._device_info)


def get_device(memory_required_mb: int = 0) -> Any:
    """Module-level drop-in replacement for all _get_device() calls.

    Returns torch.device when torch is available, "cpu" string otherwise.
    """
    return DeviceManager.get().select_device(memory_required_mb)
