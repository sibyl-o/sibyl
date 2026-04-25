#!/usr/bin/env python3
"""Daily Twitter KOL monitor runner.

Single-pass entry point: load the config (TOML), build a
``TwitterKOLMonitor``, call ``run_once()``, and exit. Designed for
``sibyl-twitter-kol.service`` (oneshot, fired 04:00 UTC daily).

Usage::

    uv run python scripts/twitter_kol_daily.py run
    uv run python scripts/twitter_kol_daily.py run --config configs/twitter_kol.toml
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any

import typer

logger = logging.getLogger("sibyl.twitter_kol_daily")

# Make ``src/`` importable when run directly (systemd uses ``uv run``).
HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

app = typer.Typer(help="Twitter KOL daily monitor.", no_args_is_help=True)


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        import tomllib
    except ImportError:  # pragma: no cover — Python <3.11
        import tomli as tomllib  # type: ignore[no-redef]
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _build_monitor(config_path: Path) -> Any:
    """Construct a TwitterKOLMonitor from a TOML config.

    Imports are inside the function so the module imports cleanly even
    when ``sibyl`` isn't installed yet (matters for the smoke test).
    """
    from sibyl.monitoring.twitter_kol_monitor import (
        DEFAULT_KOLS,
        KOLMonitorConfig,
        KOLProfile,
        TwitterKOLMonitor,
    )

    if not config_path.is_file():
        logger.warning("config %s missing — falling back to defaults", config_path)
        return TwitterKOLMonitor(config=KOLMonitorConfig(), kols=list(DEFAULT_KOLS))

    raw = _load_toml(config_path)
    monitor_section = raw.get("monitor") or {}
    kol_section = raw.get("kols") or []

    cfg_kwargs: dict[str, Any] = {}
    for key in (
        "poll_interval_s",
        "sentiment_shift_threshold",
        "ipc_dir",
        "max_daily_llm_cost_usd",
        "mirror_base_url",
        "enabled",
    ):
        if key in monitor_section:
            cfg_kwargs[key] = monitor_section[key]
    config = KOLMonitorConfig(**cfg_kwargs)

    kols: list[KOLProfile] = []
    for entry in kol_section:
        if not isinstance(entry, dict):
            continue
        try:
            kols.append(
                KOLProfile(
                    handle=str(entry["handle"]),
                    name=str(entry.get("name", entry["handle"])),
                    domain_focus=list(entry.get("domain_focus") or ["crypto", "economics"]),
                    weight=float(entry.get("weight", 1.0)),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("skipping malformed KOL entry %r: %s", entry, exc)

    if not kols:
        kols = list(DEFAULT_KOLS)

    return TwitterKOLMonitor(config=config, kols=kols)


def run_once(config_path: Path) -> dict[str, Any]:
    """Build the monitor, run a single poll, return a summary dict.

    Public so the unit test can import + call without invoking Typer.
    """
    monitor = _build_monitor(config_path)
    if not getattr(monitor.config, "enabled", True):
        logger.info("KOL monitor disabled by config — skipping run.")
        return {"status": "disabled", "kols": len(monitor.kols), "snapshots": 0}

    signal = monitor.run_once()
    return {
        "status": "ok",
        "kols": len(monitor.kols),
        "snapshots": len(signal.kol_snapshots),
        "consensus_sentiment": signal.consensus_sentiment,
        "regime_shift_detected": signal.regime_shift_detected,
        "shift_direction": signal.shift_direction,
        "updated_at": signal.updated_at,
    }


@app.command()
def run(
    config: Path = typer.Option(
        Path("configs/twitter_kol.toml"),
        "--config",
        "-c",
        help="TOML config (monitor + KOL roster).",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Single poll cycle: scrape → analyze → consensus → IPC."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    summary = run_once(config)
    typer.echo(json.dumps(summary, indent=2, default=str))


if __name__ == "__main__":
    app()
