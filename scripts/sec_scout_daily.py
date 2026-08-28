#!/usr/bin/env python3
"""Typer CLI for the SEC EDGAR scout.

Examples
--------

    # Full daily pass (fires 23:00 ET via systemd timer)
    uv run python scripts/sec_scout_daily.py primary

    # 24h catchup pass (fires 04:00 ET via systemd timer)
    uv run python scripts/sec_scout_daily.py catchup

    # Override watchlist / data dir / model
    uv run python scripts/sec_scout_daily.py primary \\
        --config configs/sec_watchlist.toml \\
        --data-dir data/research \\
        --llm-model claude-haiku-4-5-20251001
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

import typer

# Make ``src/`` importable when run directly (systemd uses ``uv run``, but
# an operator may invoke via python).
HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from sibyl.research.sec_scout import DEFAULT_LLM_MODEL, SECScout  # noqa: E402

app = typer.Typer(no_args_is_help=True, add_completion=False)


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


async def _run(mode: str, config: Path, data_dir: Path, llm_model: str) -> int:
    async with SECScout(
        watchlist_path=config,
        data_dir=data_dir,
        llm_model=llm_model,
    ) as scout:
        if mode == "primary":
            results = await scout.run_primary()
        else:
            results = await scout.run_catchup()

    alerts = [r for r in results if r.alert_fired]
    summary = {
        "mode": mode,
        "processed": len(results),
        "alerts": len(alerts),
        "top_scores": sorted(
            (
                {"ticker": r.filing.ticker, "form": r.filing.form_type, "score": r.anomaly_score}
                for r in results
            ),
            key=lambda x: -x["score"],
        )[:10],
    }
    typer.echo(json.dumps(summary, indent=2))
    return 0


@app.command()
def primary(
    config: Path = typer.Option(
        Path("configs/sec_watchlist.toml"), "--config", "-c", help="Watchlist TOML"
    ),
    data_dir: Path = typer.Option(Path("data/research"), "--data-dir", help="Root data directory"),
    llm_model: str = typer.Option(DEFAULT_LLM_MODEL, "--llm-model"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Full daily pass (default 7-day lookback)."""
    _setup_logging(verbose)
    rc = asyncio.run(_run("primary", config, data_dir, llm_model))
    raise typer.Exit(rc)


@app.command()
def catchup(
    config: Path = typer.Option(
        Path("configs/sec_watchlist.toml"), "--config", "-c", help="Watchlist TOML"
    ),
    data_dir: Path = typer.Option(Path("data/research"), "--data-dir", help="Root data directory"),
    llm_model: str = typer.Option(DEFAULT_LLM_MODEL, "--llm-model"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Catchup pass — last 24h of filings."""
    _setup_logging(verbose)
    rc = asyncio.run(_run("catchup", config, data_dir, llm_model))
    raise typer.Exit(rc)


if __name__ == "__main__":
    app()
