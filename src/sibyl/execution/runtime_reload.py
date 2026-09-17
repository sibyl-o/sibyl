"""Bounded runtime mutations with field-specific, non-secret observations.

These receipts do not attest an entire running configuration. Unsupported TOML
changes require restart; sidecar application covers existing directional controls.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from dataclasses import fields, is_dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _changed_fields(before: Any, after: Any, prefix: str = "") -> list[str]:
    """Compare full resolved input structure; report paths without secret values."""
    if is_dataclass(before) and is_dataclass(after):
        return [
            path
            for field in fields(before)
            if not field.name.startswith("_")
            for path in _changed_fields(
                getattr(before, field.name),
                getattr(after, field.name),
                f"{prefix}.{field.name}".lstrip("."),
            )
        ]
    if isinstance(before, dict) and isinstance(after, dict):
        changed = []
        for key in sorted(before.keys() | after.keys()):
            path = f"{prefix}.{key}".lstrip(".")
            if key not in before or key not in after:
                changed.append(path)
            else:
                changed.extend(_changed_fields(before[key], after[key], path))
        return changed
    return [prefix] if before != after else []


def reload_toml(trader: Any) -> dict[str, Any]:
    """Apply only the runtime field actually wired from a TOML reload."""
    report: dict[str, Any] = {
        "observed_at": datetime.now(UTC).isoformat(),
        "status": "unconfigured",
        "applied": {},
        "restart_required": [],
    }
    if trader._sibyl_config is None or trader._config_path is None:
        return report
    try:
        from sibyl.config.loader import load_config

        requested = load_config(trader._config_path, read_source=_read_snapshot)
        paths = _changed_fields(trader._sibyl_config, requested)
        interval = requested.trader.poll_interval_seconds
        if isinstance(interval, bool) or not math.isfinite(interval) or interval <= 0:
            raise ValueError("Invalid polling interval")
        # Risk, strategy and paper client configs are distinct objects built by
        # the factory. Mutating only the source dataclass never updated those.
        field = "trader.poll_interval_seconds"
        if field in paths or trader._config.poll_interval_seconds != interval:
            trader._config.poll_interval_seconds = interval
            trader._sibyl_config.trader.poll_interval_seconds = interval
            report["applied"][field] = interval
        trader._sibyl_config._reload_count += 1
        trader._sibyl_config._last_reload_at = datetime.now(UTC)
        report["restart_required"] = sorted(path for path in paths if path != field)
        report["status"] = "restart_required" if report["restart_required"] else "applied"
    except Exception as exc:
        report.update(status="rejected", error=type(exc).__name__)
    return report


def directional_configs(strategy: Any) -> list[Any]:
    """Visit known child seams once; do not mistake an ensemble config for a leaf."""
    from sibyl.trading.directional import DirectionalConfig

    pending = [strategy]
    seen: set[int] = set()
    configs: dict[int, Any] = {}
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        config = getattr(current, "_config", None)
        if isinstance(config, DirectionalConfig):
            configs[id(config)] = config
        children = getattr(current, "strategies", getattr(current, "_strategies", []))
        if isinstance(children, (list, tuple)):
            pending.extend(children)
        child = getattr(current, "_child", None)
        if child is not None:
            pending.append(child)
    return list(configs.values())


def _validate_numeric(values: dict[str, Any]) -> None:
    edge = values.get("min_edge_cents")
    if edge is not None and (type(edge) is not int or edge < 0):
        raise ValueError("Invalid minimum edge")
    cap = values.get("kelly_fraction_cap")
    if cap is not None and (
        type(cap) not in (int, float) or not math.isfinite(cap) or not 0 < cap <= 1
    ):
        raise ValueError("Invalid Kelly cap")
    if any(values.get(key) is None for key in values):
        raise ValueError("Null control value")


def _read_snapshot(path: Path) -> bytes | None:
    """Bound a regular-file read; only a genuinely absent entry means cleared."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Reload source must be a regular file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Reload source must be a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError("Reload source exceeds 64KiB")
        return raw
    finally:
        os.close(fd)


def reload_overrides(trader: Any) -> dict[str, Any]:
    """Read one configured snapshot, validate, apply, then report actual fields."""
    report: dict[str, Any] = {
        "observed_at": datetime.now(UTC).isoformat(),
        "status": "unconfigured",
        "source_sha256": None,
        "applied": {},
        "unapplied": [],
        "recipient_count": 0,
    }
    declared = trader._sibyl_config
    if declared is None:
        return report
    try:
        path = Path(declared.monitor.overrides_path)
        report["source_path"] = str(path.resolve())
        raw = _read_snapshot(path)
        if raw is None:
            overrides = {}
        else:
            report["source_sha256"] = hashlib.sha256(raw).hexdigest()
            payload = json.loads(raw)
            if not isinstance(payload, dict) or not isinstance(payload.get("overrides"), dict):
                raise ValueError("Invalid override envelope")
            overrides = payload["overrides"]
        numeric_keys = {"min_edge_cents", "kelly_fraction_cap"}
        numeric = {key: value for key, value in overrides.items() if key in numeric_keys}
        _validate_numeric(numeric)
        if "kill_switch_active" in overrides and type(overrides["kill_switch_active"]) is not bool:
            raise ValueError("Invalid stop request")
        report["unapplied"] = sorted(set(overrides) - numeric_keys - {"kill_switch_active"})
        targets = directional_configs(trader._strategy)
        report["recipient_count"] = len(targets)
        if declared.monitor.enabled and targets:
            baseline = declared.strategies.directional
            values = {key: numeric.get(key, getattr(baseline, key)) for key in numeric_keys}
            _validate_numeric(values)
            # All values and recipients are known before touching live configs.
            for config in targets:
                for key, value in values.items():
                    setattr(config, key, value)
            report["applied"].update(values)
        else:
            report["unapplied"].extend(sorted(numeric))
        if overrides.get("kill_switch_active") is True:
            kill = trader._risk_manager.kill_switch
            if not kill.is_triggered:
                kill.trigger("supervisor emergency pause")
            if kill.is_triggered is True:
                report["applied"]["kill_switch_active"] = True
            else:
                report["unapplied"].append("kill_switch_active")
        elif "kill_switch_active" in overrides:
            # This legacy sidecar cannot authorize a risk reset.
            report["unapplied"].append("kill_switch_active")
        if not declared.monitor.enabled and numeric:
            report["status"] = "monitor_disabled"
        elif report["unapplied"]:
            report["status"] = "partial"
        elif not targets and declared.monitor.enabled:
            report["status"] = "unsupported_strategy"
        else:
            report["status"] = "applied"
    except Exception as exc:
        report.update(status="rejected", error=type(exc).__name__)
    return report
