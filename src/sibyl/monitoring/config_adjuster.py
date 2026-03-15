"""JSON sidecar for monitor-driven config overrides.

The ConfigAdjuster writes a JSON file (``data/monitor_overrides.json``)
that the factory reads on trader startup to patch TOML-loaded config.
This keeps the TOML file immutable and makes overrides auditable.

Usage::

    adjuster = ConfigAdjuster("data/monitor_overrides.json")
    adjuster.set("min_edge_cents", 10, reason="accuracy < 50%")
    adjuster.clear()  # Remove all overrides
    overrides = adjuster.load()  # Read current overrides
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class ConfigAdjuster:
    """Read/write JSON override sidecar for paper trading config.

    The override file has the structure::

        {
            "overrides": {"min_edge_cents": 10, "kelly_fraction_cap": 0.10},
            "reasons": {"min_edge_cents": "accuracy < 50%", ...},
            "updated_at": "2026-02-23T12:00:00Z",
            "cycle_count": 5
        }

    The factory loads TOML first, then patches with these overrides.

    Only keys listed in :attr:`ALLOWED_KEYS` are accepted by :meth:`set`.
    This prevents typos (e.g. ``min_edege_cents``) from silently creating
    new fields that are never read.
    """

    ALLOWED_KEYS: frozenset[str] = frozenset(
        {
            # Strategy parameters (DirectionalConfig / StrategyConfig)
            "min_edge_cents",
            "kelly_fraction_cap",
            "cooldown_seconds",
            "max_contracts_per_signal",
            "min_confidence",
            "enabled",
            # Paper trading
            "paper_spread_cents",
            # Kill switch (supervisor / architect pause/resume)
            "kill_switch_active",
        }
    )

    def __init__(self, path: str | Path = "data/monitor_overrides.json") -> None:
        self._path = Path(path)

    def load(self) -> dict[str, Any]:
        """Load current overrides. Returns empty dict if file doesn't exist."""
        if not self._path.exists():
            return {}
        try:
            text = self._path.read_text()
            data = json.loads(text)
            result: dict[str, Any] = data.get("overrides", {})
            return result
        except (json.JSONDecodeError, OSError):
            logger.warning("Failed to load overrides from %s", self._path)
            return {}

    def load_full(self) -> dict[str, Any]:
        """Load full override state (overrides + reasons + metadata)."""
        if not self._path.exists():
            return {"overrides": {}, "reasons": {}, "updated_at": None, "cycle_count": 0}
        try:
            result: dict[str, Any] = json.loads(self._path.read_text())
            return result
        except (json.JSONDecodeError, OSError):
            return {"overrides": {}, "reasons": {}, "updated_at": None, "cycle_count": 0}

    def set(
        self,
        key: str,
        value: Any,
        *,
        reason: str = "",
        bounds: tuple[Any, Any] | None = None,
    ) -> bool:
        """Set an override value, respecting bounds.

        Args:
            key: Config key to override (e.g., "min_edge_cents").
            value: New value.
            reason: Human-readable reason for the change.
            bounds: Optional (min, max) bounds to clamp value.

        Returns:
            True if value was changed, False if clamped to existing value.

        Raises:
            ValueError: If *key* is not in :attr:`ALLOWED_KEYS`.
        """
        if key not in self.ALLOWED_KEYS:
            logger.warning(
                "Rejected unknown config key %r (value=%r, reason=%r). "
                "Allowed keys: %s",
                key,
                value,
                reason,
                ", ".join(sorted(self.ALLOWED_KEYS)),
            )
            raise ValueError(
                f"Unknown config key {key!r}. "
                f"Allowed keys: {', '.join(sorted(self.ALLOWED_KEYS))}"
            )

        if bounds is not None:
            lo, hi = bounds
            value = max(lo, min(hi, value))

        state = self.load_full()
        old_value = state.get("overrides", {}).get(key)
        if old_value == value:
            return False  # No change

        state.setdefault("overrides", {})[key] = value
        state.setdefault("reasons", {})[key] = reason
        state["updated_at"] = datetime.now(UTC).isoformat()
        state["cycle_count"] = state.get("cycle_count", 0) + 1

        self._write(state)
        logger.info("Override set: %s = %s (reason: %s)", key, value, reason)
        return True

    def clear(self) -> None:
        """Remove all overrides."""
        if self._path.exists():
            self._path.unlink()
            logger.info("Cleared all overrides from %s", self._path)

    def _write(self, state: dict[str, Any]) -> None:
        """Write state to file atomically, creating parent dirs if needed.

        Writes to a temporary file first then renames to avoid partial
        writes corrupting the override file on crash.
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(state, indent=2, default=str) + "\n")
        tmp_path.rename(self._path)
