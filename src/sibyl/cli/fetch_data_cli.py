"""Fetch data command implementation.

Per-source isolation (panel-approved 2026-07-02): EVERY source fetch runs in its
own try/except — a failure logs a structlog WARNING and the chain CONTINUES (the
old shape isolated only macro, so an ohlcv/derivatives/iv failure aborted the
whole `--all` chain before macro ever ran and silently starved the economics
settler + crypto macro features). Per-source ok/fail is collected, a final
summary line is logged, and the exit code is meaningful for cron alerting:

  * 0 — every requested source succeeded;
  * 3 — at least one source failed (partial failure; the others still ran);
  * 1 — infrastructure error before/outside the per-source loop (bad --start
    date, store construction, asyncio failure).
"""

from __future__ import annotations

import structlog
import typer
from rich.console import Console

console = Console()
logger = structlog.get_logger(__name__)

# Exit code for a partial failure (>=1 source failed, others continued). Distinct
# from 1 (infra error) so gmk's cron timer can alert on source-level degradation.
EXIT_PARTIAL_FAILURE = 3


def fetch_data_impl(
    assets: str,
    start: str,
    ohlcv: bool,
    derivatives: bool,
    iv: bool,
    macro: bool,
    fear_greed: bool,
    onchain: bool,
    defi: bool,
    options: bool,
    network_health: bool,
    exchange_flows: bool,
    all_sources: bool,
    data_dir: str,
) -> None:
    if all_sources:
        # --all must also force macro: the FRED parquet feeds economics settlement
        # + crypto macro features, and a caller passing --all --no-macro (or a
        # programmatic macro=False) would otherwise silently starve both.
        macro = True
        onchain = defi = options = network_health = exchange_flows = True
    import asyncio
    from datetime import UTC, datetime

    asset_list = [a.strip().upper() for a in assets.split(",")]
    start_dt = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=UTC)
    end_dt = datetime.now(UTC)

    console.print("[bold green]Sibyl Fetch Data[/]")
    console.print(f"  Assets:      [cyan]{asset_list}[/]")
    console.print(f"  Range:       [cyan]{start} -> now[/]")
    console.print(
        f"  Sources:     [cyan]{'OHLCV ' if ohlcv else ''}"
        f"{'Derivatives ' if derivatives else ''}"
        f"{'IV ' if iv else ''}{'Macro ' if macro else ''}"
        f"{'F&G ' if fear_greed else ''}"
        f"{'OnChain ' if onchain else ''}"
        f"{'DeFi ' if defi else ''}"
        f"{'Options ' if options else ''}"
        f"{'NetworkHealth ' if network_health else ''}"
        f"{'ExchangeFlows' if exchange_flows else ''}[/]"
    )
    console.print()

    from sibyl.domains.crypto.data.store import CryptoDataStore

    store = CryptoDataStore(data_dir)

    # source name -> "ok" | "failed" (only sources actually requested appear).
    results: dict[str, str] = {}

    async def _fetch_ohlcv() -> None:
        from sibyl.domains.crypto.data.fetcher import CryptoDataFetcher

        fetcher = CryptoDataFetcher()
        for asset in asset_list:
            console.print(f"  Fetching OHLCV for [cyan]{asset}[/]...")
            bars = await fetcher.fetch_klines(asset, "1d", start_dt, end_dt)
            n = store.save(asset, "1d", bars)
            console.print(f"    -> {n} bars saved")

    async def _fetch_derivatives() -> None:
        from sibyl.domains.crypto.data.derivatives_fetcher import DerivativesFetcher

        dfetcher = DerivativesFetcher()
        for asset in asset_list:
            console.print(f"  Fetching funding rates for [cyan]{asset}[/]...")
            rates = await dfetcher.fetch_funding_rates(asset, start_dt, end_dt)
            n = store.save_funding_rates(asset, rates)
            console.print(f"    -> {n} funding rate records")
            console.print(f"  Fetching open interest for [cyan]{asset}[/]...")
            oi = await dfetcher.fetch_open_interest(asset, start_dt, end_dt)
            n = store.save_open_interest(asset, oi)
            console.print(f"    -> {n} OI records")

    async def _fetch_iv() -> None:
        from sibyl.domains.crypto.data.iv_fetcher import IVFetcher

        ivf = IVFetcher()
        for asset in asset_list:
            console.print(f"  Fetching historical vol for [cyan]{asset}[/]...")
            vols = await ivf.fetch_historical_vol(asset)
            n = store.save_iv(asset, vols)
            console.print(f"    -> {n} vol records")

    async def _fetch_macro() -> None:
        from sibyl.domains.crypto.data.macro_fetcher import MacroFetcher

        mf = MacroFetcher()
        console.print("  Fetching macro indicators from FRED...")
        all_macro = await mf.fetch_all(start_dt, end_dt)
        for series_id, points in all_macro.items():
            n = store.save_macro(series_id, points)
            console.print(f"    -> {series_id}: {n} records")

    async def _fetch_fear_greed() -> None:
        from sibyl.domains.crypto.data.fear_greed_fetcher import FearGreedFetcher

        fgf = FearGreedFetcher()
        console.print("  Fetching Fear & Greed Index...")
        fg_points = await fgf.fetch()
        n = store.save_fear_greed(fg_points)
        console.print(f"    -> {n} records")
        await fgf.close()

    async def _fetch_onchain() -> None:
        from sibyl.domains.crypto.data.onchain_fetcher import OnChainFetcher

        ocf = OnChainFetcher()
        console.print("  Fetching on-chain metrics (Blockchain.com)...")
        all_onchain = await ocf.fetch_all()
        for metric_name, oc_points in all_onchain.items():
            n = store.save_onchain(metric_name, oc_points)
            console.print(f"    -> {metric_name}: {n} records")
        await ocf.close()

    async def _fetch_defi() -> None:
        from sibyl.domains.crypto.data.defi_fetcher import DeFiFetcher

        dff = DeFiFetcher()
        console.print("  Fetching stablecoin supply (DeFi Llama)...")
        supply = await dff.fetch_stablecoin_supply()
        n = store.save_stablecoin_supply(supply)
        console.print(f"    -> {n} stablecoin supply records")
        console.print("  Fetching TVL (DeFi Llama)...")
        tvl = await dff.fetch_tvl()
        n = store.save_tvl(tvl)
        console.print(f"    -> {n} TVL records")
        await dff.close()

    async def _fetch_options() -> None:
        from sibyl.domains.crypto.data.options_fetcher import OptionsFetcher

        optf = OptionsFetcher()
        for asset in asset_list:
            console.print(f"  Fetching options chain for [cyan]{asset}[/] (Deribit)...")
            chain = await optf.fetch_options_chain(asset)
            if chain is not None:
                n = store.save_options_chain(asset, [chain])
                console.print(f"    -> {n} options chain records")
            else:
                console.print("    -> no data available")
        await optf.close()

    async def _fetch_network_health() -> None:
        from sibyl.domains.crypto.data.coinmetrics_fetcher import CoinMetricsFetcher

        cmf = CoinMetricsFetcher()
        console.print("  Fetching on-chain network health (Coin Metrics)...")
        all_cm = await cmf.fetch_all(assets=[a.lower() for a in asset_list], start_time=start)
        for asset_key, metrics in all_cm.items():
            for metric_name, cm_points in metrics.items():
                n = store.save_coinmetrics(asset_key, metric_name, cm_points)
                console.print(f"    -> {asset_key}/{metric_name}: {n} records")
        await cmf.close()

    async def _fetch_exchange_flows() -> None:
        from sibyl.domains.crypto.data.cryptoquant_fetcher import CryptoQuantFetcher

        cqf = CryptoQuantFetcher()
        console.print("  Fetching exchange flow metrics (CryptoQuant)...")
        all_ef = await cqf.fetch_all(assets=[a.lower() for a in asset_list])
        for ef_asset, ef_metrics in all_ef.items():
            for metric_name, ef_points in ef_metrics.items():
                n = store.save_exchange_flow(ef_asset, metric_name, ef_points)
                console.print(f"    -> {ef_asset}/{metric_name}: {n} records")
        await cqf.close()

    async def _fetch() -> None:
        sources = [
            ("ohlcv", ohlcv, _fetch_ohlcv),
            ("derivatives", derivatives, _fetch_derivatives),
            ("iv", iv, _fetch_iv),
            ("macro", macro, _fetch_macro),
            ("fear_greed", fear_greed, _fetch_fear_greed),
            ("onchain", onchain, _fetch_onchain),
            ("defi", defi, _fetch_defi),
            ("options", options, _fetch_options),
            ("network_health", network_health, _fetch_network_health),
            ("exchange_flows", exchange_flows, _fetch_exchange_flows),
        ]
        for name, enabled, fn in sources:
            if not enabled:
                continue
            try:
                await fn()
                results[name] = "ok"
            except Exception:
                results[name] = "failed"
                if name == "macro":
                    # Keep the FRED-specific message: the macro parquet feeds the
                    # economics settler + crypto macro features (visible-not-silent).
                    logger.warning(
                        "fetch_data: FRED macro fetch failed — macro parquet NOT "
                        "refreshed (economics settlement + crypto macro features "
                        "starve on stale/empty data); continuing with other sources",
                        exc_info=True,
                    )
                    console.print("  [red]Macro (FRED) fetch failed — continuing[/]")
                else:
                    logger.warning(
                        f"fetch_data: {name} fetch failed — continuing with other sources",
                        exc_info=True,
                    )
                    console.print(f"  [red]{name} fetch failed — continuing[/]")

    try:
        asyncio.run(_fetch())
    except Exception as e:
        # Infra failure outside the per-source isolation (event-loop error etc.).
        console.print(f"\n[red]Fetch failed: {e}[/]")
        raise typer.Exit(1) from e

    failed = sorted(name for name, status in results.items() if status == "failed")
    summary = ", ".join(f"{name}={status}" for name, status in results.items())
    logger.info(f"fetch_data: summary — {summary or 'no sources requested'}")
    if failed:
        console.print(
            f"\n[yellow]Done with failures ({len(failed)}/{len(results)} sources "
            f"failed: {', '.join(failed)})[/]"
        )
        console.print(f"  [cyan]{summary}[/]")
        raise typer.Exit(EXIT_PARTIAL_FAILURE)
    console.print(f"\n[bold green]Done![/] [cyan]{summary or 'no sources requested'}[/]")
