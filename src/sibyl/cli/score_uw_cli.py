"""Scoring CLIs that produce UW-sourced FileBackedSource artifacts.

Three commands, one pattern each:

    sibyl score-uw-insider         → insider net buy-value artifact
    sibyl score-uw-dark-pool       → dark-pool buy-pressure artifact
    sibyl score-uw-options-flow    → options call/put premium skew artifact

Each writes a JSON file matching the Festina FileBackedSource contract:

    {
      "as_of": "2026-04-18T12:00:00+00:00",
      "source": "insider" | "dark_pool" | "options_flow",
      "scores": {"AAPL": 12345.0, "MSFT": -2000.0, ...}
    }

--stub writes synthetic scores for offline development so the
downstream `sibyl festina run` pipeline can be exercised without a
live UW API key. --live uses the existing async fetchers at
`sibyl.domains.equities.data.*` with a per-ticker concurrency cap to
respect UW rate limits.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.console import Console
from rich.progress import Progress

from sibyl.trading.festina.source_health import score_degeneracy

logger = logging.getLogger(__name__)
console = Console()


# ── Primary-signal picks per source ─────────────────────────────────────────
# Each returns a single scalar from the compute_signals() dict. Positive =
# bullish, negative = bearish, zero = neutral. FileBackedSource percentile-rank
# normalizes across the universe afterward.


def _insider_flow_primary(signals: dict[str, float]) -> float:
    """Net insider dollar flow from the per-ticker ticker-flow endpoint.

    Sources the `UWInsiderTickerFlowFetcher` (GET /insider/{ticker}/ticker-flow),
    which returns genuinely per-ticker buy/sell premium — unlike the legacy
    /insider/transactions call, whose ticker filter the API ignores (it returns
    one market-wide aggregate for every ticker, which collapsed this source to a
    dead constant). `premium` is signed in the API (buys positive, sells
    negative), so net flow = buy_total + sell_total. Positive = net buying.
    """
    buy = signals.get("uw_insiderflow_buy_premium_total", 0.0)
    sell = signals.get("uw_insiderflow_sell_premium_total", 0.0)
    buy = 0.0 if (buy is None or buy != buy) else float(buy)  # NaN → 0
    sell = 0.0 if (sell is None or sell != sell) else float(sell)
    return buy + sell


def _dark_pool_primary(signals: dict[str, float]) -> float:
    """Dark-pool buy pressure: buy_volume_ratio shifted to center on 0."""
    ratio = signals.get("dp_buy_volume_ratio")
    if ratio is None or ratio != ratio:  # NaN check
        return 0.0
    return float(ratio) - 0.5


def _options_flow_primary(signals: dict[str, float]) -> float:
    """Options call/put premium skew: ratio centered on 1.0 (neutral)."""
    ratio = signals.get("uw_flow_call_put_premium_ratio")
    if ratio is None or ratio != ratio:  # NaN check
        return 0.0
    return float(ratio) - 1.0


# ── Shared impl ─────────────────────────────────────────────────────────────


def _load_universe(universe_file: Path) -> list[str]:
    if not universe_file.exists():
        console.print(f"[red]Universe file not found:[/] {universe_file}")
        raise typer.Exit(code=2)
    tickers = [
        line.strip()
        for line in universe_file.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    if not tickers:
        console.print(f"[red]Empty universe in {universe_file}[/]")
        raise typer.Exit(code=2)
    return tickers


def _write_artifact(out_path: Path, source: str, scores: dict[str, float]) -> None:
    # Content-degeneracy guard: a fresh artifact whose whole universe shares one value
    # is the insider dead-constant (#998) — it passes every freshness check yet carries
    # no signal. Surface it at write time (the guardians only check timestamps) and tag
    # the artifact so a downstream content check can see it.
    report = score_degeneracy(scores)
    if report.degenerate:
        logger.warning(
            "festina source %s is DEGENERATE: %d tickers collapse to %d unique value(s) "
            "— the dead-constant signature (cf. the insider regression); the composite "
            "will treat it as a flat anchor",
            source,
            report.n,
            report.n_unique,
        )
    as_of = datetime.now(UTC)
    payload = {
        "as_of": as_of.isoformat(),
        "source": source,
        "scores": scores,
        "n_unique": report.n_unique,
        "degenerate": report.degenerate,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2))


def _stub_scores(source: str, tickers: list[str]) -> dict[str, float]:
    """Deterministic synthetic scores seeded by ticker so runs are stable.

    Uses a hash-derived value scaled to a source-specific range, which
    matches the rough magnitudes the live API would emit:
      insider:       net $ flow, typically -$5M to +$5M
      dark_pool:     ratio shift, bounded [-0.5, +0.5]
      options_flow:  ratio shift, typically -2.0 to +2.0
    """
    scale = {"insider": 5_000_000.0, "dark_pool": 0.5, "options_flow": 2.0}[source]
    scores: dict[str, float] = {}
    for ticker in tickers:
        seed = int(hashlib.sha256(f"{source}:{ticker}".encode()).hexdigest()[:8], 16)
        rng = random.Random(seed)
        # Triangular distribution skewed slightly positive, bounded by scale.
        scores[ticker] = round(rng.triangular(-scale, scale, 0.1 * scale), 4)
    return scores


async def _score_live(
    source: str,
    tickers: list[str],
    fetcher_cls: type,
    compute_fn: Callable[[list[dict]], dict[str, float]],
    primary_fn: Callable[[dict[str, float]], float],
    concurrency: int,
    min_interval_ms: int = 500,
) -> tuple[dict[str, float], list[str]]:
    """Hit the live UW API with bounded concurrency + inter-request throttle.

    Returns (scores, error_tickers). Per-ticker failures are logged at
    debug and excluded from scores — the pipeline's min_sources guard
    handles coverage gaps, we don't need to fail the whole artifact.

    Rate-limit model: `concurrency` caps in-flight requests; `min_interval_ms`
    is the minimum delay per request *within* a semaphore slot. At
    concurrency=5 and min_interval_ms=500, the steady-state rate is
    5/0.5s = 10 req/s = 600/min — below UW's documented 120-300 req/min
    limits only when paying for a higher tier. For free/basic tiers,
    drop concurrency to 1 or 2.
    """
    fetcher = fetcher_cls()
    semaphore = asyncio.Semaphore(concurrency)
    interval_s = min_interval_ms / 1000.0
    scores: dict[str, float] = {}
    errors: list[str] = []

    async def _score_one(ticker: str) -> None:
        async with semaphore:
            try:
                # Each fetcher's fetch() signature is fetch(ticker) -> list[dict]
                # except flow fetcher which uses fetch_ticker_flow(ticker).
                if hasattr(fetcher, "fetch_ticker_flow"):
                    data = await fetcher.fetch_ticker_flow(ticker)
                else:
                    data = await fetcher.fetch(ticker)
                # Throttle: sleep inside the semaphore block so the
                # slot isn't released until the interval has elapsed.
                if interval_s > 0:
                    await asyncio.sleep(interval_s)
            except Exception as exc:  # noqa: BLE001 — per-ticker isolation
                logger.debug("UW %s fetch failed for %s: %s", source, ticker, exc)
                errors.append(ticker)
                return

        # Skip tickers with no data rather than invoke compute_fn on an
        # empty list — every compute_signals impl indexes into data[0]
        # and would raise IndexError (caught below but noisy).
        if isinstance(data, list) and not data:
            logger.debug("UW %s returned empty data for %s, skipping", source, ticker)
            return

        try:
            signals = compute_fn(data)
            primary = primary_fn(signals)
            # Skip NaN/inf — FileBackedSource rejects them at SignalValue
            # construction, but the artifact shouldn't contain them either.
            if primary != primary or primary == float("inf") or primary == float("-inf"):
                return
            scores[ticker] = primary
        except (KeyError, ValueError, TypeError, IndexError) as exc:
            logger.debug("UW %s compute failed for %s: %s", source, ticker, exc)
            errors.append(ticker)

    with Progress(console=console) as progress:
        task = progress.add_task(f"UW {source} fetch...", total=len(tickers))

        async def _with_progress(ticker: str) -> None:
            await _score_one(ticker)
            progress.advance(task)

        await asyncio.gather(*(_with_progress(t) for t in tickers))

    return scores, errors


def _score_uw_impl(
    source: str,
    universe_file: str,
    out: str,
    stub: bool,
    concurrency: int,
    min_interval_ms: int = 500,
) -> None:
    tickers = _load_universe(Path(universe_file))
    console.print(
        f"[bold green]sibyl score-uw-{source.replace('_', '-')}[/] — "
        f"scoring {len(tickers)} tickers "
        f"({'stub' if stub else 'live UW API'})"
    )

    if stub:
        scores = _stub_scores(source, tickers)
        errors: list[str] = []
    else:
        # Lazy-import the fetchers so --stub mode works without the UW
        # SDK installed.
        try:
            # Each branch wires a different (fetcher_cls, compute_fn) pair;
            # compute_fn signatures vary across sources, so annotate as the
            # widest callable shape that satisfies the call site below.
            compute_fn: Callable[..., dict[str, float]]
            if source == "insider":
                from sibyl.domains.equities.data.uw_insider_ticker_flow_fetcher import (
                    UWInsiderTickerFlowFetcher,
                )

                fetcher_cls: type = UWInsiderTickerFlowFetcher
                compute_fn = UWInsiderTickerFlowFetcher.compute_signals
                primary_fn = _insider_flow_primary
            elif source == "dark_pool":
                from sibyl.domains.equities.data.dark_pool_fetcher import DarkPoolFetcher

                fetcher_cls = DarkPoolFetcher
                compute_fn = DarkPoolFetcher.compute_dark_pool_signals
                primary_fn = _dark_pool_primary
            elif source == "options_flow":
                from sibyl.domains.equities.data.uw_flow_fetcher import UWFlowFetcher

                fetcher_cls = UWFlowFetcher
                compute_fn = UWFlowFetcher.compute_flow_signals
                primary_fn = _options_flow_primary
            else:
                raise ValueError(f"unknown source {source!r}")
        except ImportError as exc:
            console.print(f"[red]Fetcher import failed:[/] {exc}")
            raise typer.Exit(code=2) from exc

        scores, errors = asyncio.run(
            _score_live(
                source,
                tickers,
                fetcher_cls,
                compute_fn,
                primary_fn,
                concurrency,
                min_interval_ms,
            )
        )

    if not scores:
        console.print("[red]No tickers scored successfully.[/]")
        raise typer.Exit(code=1)

    out_path = Path(out)
    _write_artifact(out_path, source, scores)
    console.print(
        f"[green]Wrote {len(scores)} scores to {out_path}[/]  "
        f"(errors={len(errors)}, missing={len(tickers) - len(scores) - len(errors)})"
    )


# ── Typer-visible entry points (imported + registered by sibyl.cli.__init__)


def score_uw_insider_impl(
    universe_file: str,
    out: str,
    stub: bool,
    concurrency: int,
    min_interval_ms: int = 500,
) -> None:
    """Compute UW insider net-buy-value artifact."""
    _score_uw_impl("insider", universe_file, out, stub, concurrency, min_interval_ms)


def score_uw_dark_pool_impl(
    universe_file: str,
    out: str,
    stub: bool,
    concurrency: int,
    min_interval_ms: int = 500,
) -> None:
    """Compute UW dark-pool buy-pressure artifact."""
    _score_uw_impl("dark_pool", universe_file, out, stub, concurrency, min_interval_ms)


def score_uw_options_flow_impl(
    universe_file: str,
    out: str,
    stub: bool,
    concurrency: int,
    min_interval_ms: int = 500,
) -> None:
    """Compute UW options-flow premium-skew artifact."""
    _score_uw_impl("options_flow", universe_file, out, stub, concurrency, min_interval_ms)
