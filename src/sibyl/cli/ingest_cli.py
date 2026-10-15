"""Ingest and database commands."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeVar

import typer
from rich.console import Console
from rich.table import Table

from sibyl.domains.nfl_props.box_score_ddl import (
    refresh_player_game_stats as _refresh_player_game_stats,
)

console = Console()

_T = TypeVar("_T")


def _run_then_close(
    work: Callable[[], Awaitable[_T]],
    close: Callable[[], Awaitable[None]],
) -> _T:
    """Run ``work()`` and then ``close()`` inside ONE event loop (#2571).

    Never ``asyncio.run(x.ingest())`` followed by ``asyncio.run(x.close())``:
    an ``httpx.AsyncClient`` pools keep-alive connections bound to the loop
    that opened them, so ``aclose()`` on a second loop reaches the first,
    already-closed one and raises ``RuntimeError: Event loop is closed``
    (124 of 124 ``sibyl-ingest-odds`` runs, 2026-10-10..15).
    """

    async def _run() -> _T:
        try:
            return await work()
        finally:
            await close()

    return asyncio.run(_run())


def _read_telemetry(path: str) -> dict | None:
    """Parse an R ingest telemetry sentinel (roadmap B0).

    Returns the parsed dict, or ``None`` if the file is absent/empty/invalid —
    e.g. the ingest script doesn't yet emit telemetry (backward-compatible: the
    caller then behaves exactly as before).
    """
    try:
        text = Path(path).read_text().strip()
    except OSError:
        return None
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def ingest_impl(
    domain: str,
    source: str,
    season: int | None,
    week: int | None,
    seasons: str | None,
    start_season: int | None,
    end_season: int | None,
    backfill: bool,
    tickers: str | None,
    lookback_days: int,
    include_boxscores: bool,
    include_statcast: bool,
) -> None:
    """Implementation of the 'ingest' command."""
    import subprocess

    if domain == "crypto":
        _ingest_crypto(source, season, console)
        return

    if domain == "mlb":
        _ingest_mlb(
            seasons,
            console,
            include_boxscores=include_boxscores,
            include_statcast=include_statcast,
        )
        return

    if domain == "nhl":
        _ingest_nhl(seasons, source, console)
        return

    if domain == "equities":
        _ingest_equities(source, tickers, console, lookback_days=lookback_days)
        return

    if domain != "nfl":
        console.print(f"[red]Unknown domain: {domain}. Valid: nfl, crypto, mlb, nhl, equities[/]")
        raise typer.Exit(1)

    # R-based ingestion sources
    r_sources = {
        "pbp": "ingest_pbp.R",
        "schedule": "ingest_current_season.R",
        "injuries": "ingest_injuries.R",
        "tracking": "ingest_tracking.R",
        "qbr-history": "ingest_qbr.R",
        "coaching": "ingest_coaching.R",
        "bulk": "ingest_bulk.R",
    }

    # Python-based ingestion sources
    py_sources = {"odds", "odds-backfill", "scores", "qbr", "coaching-staff", "news"}

    ingestion_dir = Path(__file__).resolve().parent.parent / "domains" / "nfl" / "ingestion"

    # Handle "all" orchestrator
    if source == "all":
        _ingest_all(ingestion_dir, season, console)
        return

    if source in r_sources:
        script = ingestion_dir / r_sources[source]
        if not script.exists():
            console.print(f"[red]R script not found: {script}[/]")
            raise typer.Exit(1)

        cmd = ["Rscript", str(script)]
        if seasons is not None:
            cmd.extend(["--seasons", seasons])
        elif season is not None:
            cmd.extend(["--season", str(season)])

        console.print(f"[bold green]Ingesting[/] {source} via [cyan]{r_sources[source]}[/]")
        # roadmap B0: hand the script a telemetry sentinel path so it can report
        # rows written. Lets us distinguish a silent upstream failure (NULL fetch
        # -> exit 0 -> 0 rows) from real success. Scripts that don't emit it
        # leave the file empty -> _read_telemetry returns None -> prior behavior.
        tfd, telemetry_path = tempfile.mkstemp(suffix=".telemetry.json")
        os.close(tfd)
        env = {**os.environ, "SIBYL_TELEMETRY_FILE": telemetry_path}
        try:
            result = subprocess.run(cmd, capture_output=False, env=env)
        finally:
            telemetry = _read_telemetry(telemetry_path)
            with contextlib.suppress(OSError):
                os.unlink(telemetry_path)
        if result.returncode != 0:
            console.print(f"[red]Ingestion failed with exit code {result.returncode}[/]")
            raise typer.Exit(result.returncode)
        if telemetry is not None:
            rows = telemetry.get("rows", 0)
            if rows == 0:
                console.print(
                    f"[yellow]WARNING: {source} exited 0 but wrote 0 rows — "
                    "likely an upstream fetch failure (no data), not success.[/]"
                )
            else:
                console.print(f"[green]{source}: {rows} rows ingested[/]")

    elif source in py_sources:
        if source == "coaching-staff":
            _ingest_coaching_staff(start_season or 2018, end_season or 2024, console)
            return

        if source == "qbr" and backfill:
            _ingest_qbr_backfill(start_season or 2006, end_season or 2025, console)
            return

        if source == "odds-backfill":
            _ingest_odds_backfill(start_season or 2022, end_season or 2024, console)
            return

        if source == "news":
            _ingest_news(season, week, backfill, console)
            return

        if season is None or week is None:
            console.print("[red]--season and --week are required for Python ingesters[/]")
            raise typer.Exit(1)

        console.print(f"[bold green]Ingesting[/] {source} for season={season} week={week}")

        if source == "odds":
            from sibyl.domains.nfl.ingestion.odds_ingest import OddsConfig, OddsIngester

            config = OddsConfig.from_env()
            if not config.api_key:
                console.print("[red]ODDS_API_KEY environment variable is required[/]")
                raise typer.Exit(1)
            from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

            # The same handle the odds backfill uses: without it ``ingest``
            # parses the bulk response and ``_store_odds_rows`` writes nothing
            # (no ``odds_history`` row captured after 2026-09-08, #2571).
            odds_db = NFLDatabase(NFLDatabaseConfig.from_env())
            try:
                ingester = OddsIngester(config=config, db=odds_db)
                s, w = season, week
                count = _run_then_close(lambda: ingester.ingest(season=s, week=w), ingester.close)
            finally:
                odds_db.close()

        elif source == "scores":
            from sibyl.domains.nfl.ingestion.scores_ingest import ScoresIngester

            scores_ing = ScoresIngester()
            s, w = season, week
            count = _run_then_close(lambda: scores_ing.ingest(season=s, week=w), scores_ing.close)

        elif source == "qbr":
            from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
            from sibyl.domains.nfl.ingestion.qbr_ingest import QBRIngester

            # Same handle as ``_ingest_qbr_backfill``: without it ``ingest``
            # counts rows and ``_upsert_qbr`` writes nothing.
            qbr_db = NFLDatabase(NFLDatabaseConfig.from_env())
            try:
                qbr_ing = QBRIngester(db=qbr_db)
                s, w = season, week
                count = _run_then_close(lambda: qbr_ing.ingest(season=s, week=w), qbr_ing.close)
            finally:
                qbr_db.close()

        console.print(f"[green]Done.[/] {count} records processed.")

    else:
        valid = sorted(list(r_sources.keys()) + list(py_sources) + ["all"])
        console.print(f"[red]Unknown source: {source}[/]")
        console.print(f"Valid sources: {', '.join(valid)}")
        raise typer.Exit(1)


def _ingest_coaching_staff(start_season: int, end_season: int, console: Console) -> None:
    """Run PFR coaching scraper for OC/DC data."""
    console.print(f"[bold green]Scraping[/] coaching staff from PFR ({start_season}-{end_season})")

    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
    from sibyl.domains.nfl.ingestion.scrape_coaching import CoachingScraper, load_into_db

    scraper = CoachingScraper()
    records = scraper.scrape_all(start_season, end_season)

    db = NFLDatabase(NFLDatabaseConfig.from_env())
    try:
        stored = load_into_db(records, db)
        console.print(f"[green]Done.[/] {stored} coaching records stored.")
    finally:
        db.close()


def _ingest_qbr_backfill(start_season: int, end_season: int, console: Console) -> None:
    """Backfill QBR via ESPN API across all seasons/weeks."""
    console.print(f"[bold green]Backfilling[/] QBR via ESPN API ({start_season}-{end_season})")

    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
    from sibyl.domains.nfl.ingestion.qbr_ingest import QBRIngester

    db = NFLDatabase(NFLDatabaseConfig.from_env())
    ingester = QBRIngester(db=db)
    try:
        count = _run_then_close(lambda: ingester.backfill(start_season, end_season), ingester.close)
        console.print(f"[green]Done.[/] {count} QBR records backfilled.")
    finally:
        db.close()


def _ingest_odds_backfill(start_season: int, end_season: int, console: Console) -> None:
    """Backfill historical odds via The Odds API (targeted -- only missing data)."""
    import asyncio

    console.print(f"[bold green]Backfilling[/] historical odds ({start_season}-{end_season})")

    from sibyl.domains.nfl.ingestion.backfill_odds import run_backfill

    seasons = list(range(start_season, end_season + 1))
    asyncio.run(run_backfill(seasons=seasons, resume=True))
    console.print("[green]Done.[/] Odds backfill complete.")


def _ingest_news(
    season: int | None,
    week: int | None,
    backfill: bool,
    console: Console,
) -> None:
    """Ingest NFL news articles into semantic_news."""
    import asyncio

    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
    from sibyl.domains.nfl.ingestion.ingest_news import NewsIngester

    db = NFLDatabase(NFLDatabaseConfig.from_env())
    ingester = NewsIngester(db=db)

    try:
        if backfill:
            if season is None:
                from datetime import date

                today = date.today()
                season = today.year if today.month >= 9 else today.year - 1
            console.print(f"[bold green]Backfilling[/] news for season {season}")
            s = season

            async def _run() -> int:
                try:
                    return await ingester.backfill(s)
                finally:
                    await ingester.close()

        elif season is not None and week is not None:
            console.print(f"[bold green]Ingesting[/] news for all teams S{season}W{week}")
            s, w = season, week

            async def _run() -> int:
                try:
                    return await ingester.ingest_all_teams(s, w)
                finally:
                    await ingester.close()

        else:
            console.print("[red]Specify --season + --week, or --backfill[/]")
            raise typer.Exit(1)

        count = asyncio.run(_run())
        console.print(f"[green]Done.[/] {count} articles ingested.")

    finally:
        db.close()


# Order here is a CORRECTNESS INVARIANT, not a preference.
#
# `games` is the parent table. `schema.sql` declares
# `plays.game_id REFERENCES games(game_id) ON DELETE CASCADE`, and
# `participation.(nflverse_game_id, play_id) REFERENCES plays(...) ON DELETE
# CASCADE`. `ingest_current_season.R` replaces a season's `games` rows via
# DELETE-then-insert, so it CASCADE-DELETES every play and participation row
# stored for that season.
#
# Running it AFTER `ingest_pbp.R` therefore destroys the ~50k plays pbp just
# wrote, every single run. That is exactly what production showed on
# 2026-08-01 — 2025 and 2026 held 285/272 games and ZERO plays, wiping the whole
# EPA / success-rate / explosive-play / third-down feature family for both
# current seasons, while 2023/2024 (no longer re-ingested) still held ~49.5k.
#
# Parents before children. Do not reorder without re-reading schema.sql.
#
# The REFRESH SQL and the create-if-missing logic live in
# sibyl.domains.nfl_props.box_score_ddl (migration 065 is conditional on
# plays/games existing, so the refresh hook below is what creates
# player_game_stats on a database where 065 no-opped).


def refresh_player_game_stats(db=None) -> None:
    """Rebuild the per-player box score AFTER ingest_pbp.R (plays is delete-then-insert).

    Delegates to `sibyl.domains.nfl_props.box_score_ddl.refresh_player_game_stats`,
    which creates the view/matview first if migration 065 no-opped for lack of
    `plays`/`games` at migration time.
    """
    from sibyl.db import SibylDatabase

    _refresh_player_game_stats(db or SibylDatabase.from_env())


NFL_ALL_INGEST_SCRIPTS: tuple[str, ...] = (
    "ingest_current_season.R",  # games   — PARENT, must precede pbp and bulk
    "ingest_pbp.R",  # plays   — child of games, parent of participation
    "ingest_injuries.R",  # (no FK to games)
    "ingest_tracking.R",  # (no FK to games)
    "ingest_qbr.R",  # (no FK to games)
    "ingest_coaching.R",  # (no FK to games)
    "ingest_bulk.R",  # participation — child of plays, must run last
)


def _ingest_all(ingestion_dir: Path, season: int | None, console: Console) -> None:
    """Run all NFL ingestion scripts, parent tables first (see the constant above)."""
    import subprocess

    failed: list[str] = []
    for script_name in NFL_ALL_INGEST_SCRIPTS:
        script = ingestion_dir / script_name
        if not script.exists():
            console.print(f"[yellow]Skipping {script_name} (not found)[/]")
            failed.append(f"{script_name} (missing)")
            continue
        cmd = ["Rscript", str(script)]
        if season is not None:
            cmd.extend(["--season", str(season)])
        console.print(f"[bold green]Ingesting[/] via [cyan]{script_name}[/]")
        result = subprocess.run(cmd, capture_output=False)
        if result.returncode != 0:
            console.print(f"[red]{script_name} failed (exit {result.returncode})[/]")
            failed.append(f"{script_name} (exit {result.returncode})")

        if script_name == "ingest_pbp.R" and result.returncode == 0:
            console.print("[bold green]Refreshing[/] player_game_stats (matview)")
            try:
                refresh_player_game_stats()
            except Exception as exc:  # noqa: BLE001
                console.print(f"[red]player_game_stats refresh failed: {exc}[/]")
                failed.append("player_game_stats (refresh)")

    # A per-script failure used to scroll past in a long journal. Restate them at
    # the end so a half-completed run isn't mistaken for a clean one.
    if failed:
        console.print(f"[red]{len(failed)} of {len(NFL_ALL_INGEST_SCRIPTS)} scripts failed:[/]")
        for entry in failed:
            console.print(f"  [red]- {entry}[/]")
    else:
        console.print("[green]All NFL ingestion scripts completed.[/]")


def _ingest_crypto(source: str, _season: int | None, console: Console) -> None:
    """Ingest crypto data."""
    import asyncio
    from datetime import UTC, datetime

    from sibyl.domains.crypto.data.store import CryptoDataStore

    store = CryptoDataStore("data/crypto")

    if source == "ohlcv":
        from sibyl.domains.crypto.data.fetcher import CryptoDataFetcher

        # Per ADR-004 multi-domain fan-out (2026-05-09): include SOL/AVAX
        # alongside BTC/ETH. Binance.US returns since-listing for assets
        # younger than the start date (SOL Apr 2020, AVAX Sep 2020).
        #
        # Single asyncio.run wraps all 4 assets — calling asyncio.run per
        # iteration closes the event loop between calls, but the fetcher's
        # httpx.AsyncClient (created in __init__) has transport state bound
        # to the first loop. The second iteration's loop tries to clean up
        # that state and raises "Event loop is closed" during GC. Observed
        # on gmk 2026-05-13: BTC saved successfully, then process exited 1
        # before ETH/SOL/AVAX. One loop, all four assets, explicit close.
        async def _run_ohlcv_daily() -> None:
            fetcher = CryptoDataFetcher()
            try:
                start = datetime(2020, 1, 1, tzinfo=UTC)
                end = datetime.now(UTC)
                for asset in ("BTC", "ETH", "SOL", "AVAX"):
                    console.print(f"  Fetching OHLCV for [cyan]{asset}[/]...")
                    bars = await fetcher.fetch_klines(asset, "1d", start, end)
                    n = store.save(asset, "1d", bars)
                    console.print(f"    -> {n} bars saved")
            finally:
                await fetcher.close()

        asyncio.run(_run_ohlcv_daily())
    elif source == "ohlcv_5m":
        # Phase 7 of tier-1-3 wiring: 5-minute intraday bars for the
        # microstructure feature pipeline. Bounded window (14 days) so
        # one ingest run stays under the rate-limiter budget — Binance
        # returns 1000 bars per page and 14 days of 5m = ~4032 bars per
        # asset, fitting in 5 pagination requests. See _run_ohlcv_daily
        # above for why this is a single asyncio.run, not one per asset.
        from datetime import timedelta

        from sibyl.domains.crypto.data.fetcher import CryptoDataFetcher

        async def _run_ohlcv_5m() -> None:
            fetcher = CryptoDataFetcher()
            try:
                end = datetime.now(UTC)
                start = end - timedelta(days=14)
                for asset in ("BTC", "ETH", "SOL", "AVAX"):
                    console.print(f"  Fetching 5m OHLCV for [cyan]{asset}[/]...")
                    bars = await fetcher.fetch_klines(asset, "5m", start, end)
                    n = store.save(asset, "5m", bars)
                    console.print(f"    -> {n} bars saved")
            finally:
                await fetcher.close()

        asyncio.run(_run_ohlcv_5m())
    elif source == "all":
        console.print("[bold green]Use 'sibyl fetch-data --all' for full crypto data fetch[/]")
    else:
        console.print(f"[yellow]Crypto ingestion source '{source}' — use fetch-data command[/]")


def _ingest_mlb(
    seasons_str: str | None,
    console: Console,
    include_boxscores: bool = False,
    include_statcast: bool = False,
) -> None:
    """Ingest MLB data."""

    from sibyl.domains.mlb.data.ingestion import MLBIngestion
    from sibyl.domains.mlb.db import MLBDatabase

    console.print("[bold green]Ingesting MLB data[/]")
    db = MLBDatabase()
    ingestion = MLBIngestion(db=db)

    season_list = [int(s.strip()) for s in seasons_str.split(",")] if seasons_str else [2024]

    for season in season_list:
        result = ingestion.ingest_season(
            season,
            include_statcast=include_statcast,
            include_boxscores=include_boxscores,
        )
        console.print(f"  Season {season}: {result}")


def _ingest_nhl(seasons_str: str | None, source: str, console: Console) -> None:
    """Ingest NHL data.

    ``source`` selects the ingestion path:

    * ``"all"`` / default → core season ingest (games, standings, rosters,
      goalie + skater stats).
    * ``"edge"`` → EDGE puck/skater tracking season aggregates (migration
      012). Per-game EDGE tracking happens in a separate timer that
      iterates recent game ids.
    """
    # Module lives at data/ingestion.py (NFL is the one that lives at
    # ingestion/). NHLIngestion is sync (psycopg2 + requests), not async,
    # and requires an explicit NHLDatabase instance (no env auto-init).
    from sibyl.domains.nhl.data.ingestion import NHLIngestion
    from sibyl.domains.nhl.db import NHLDatabase

    db = NHLDatabase()
    ingestion = NHLIngestion(db=db)

    if seasons_str:
        seasons = [int(s.strip()) for s in seasons_str.split(",")]
    else:
        # Dynamic default — the CURRENT NHL season by END-year convention
        # (Oct 2026–Jun 2027 = season 2027, matching the fetcher's rule), so a
        # hardcoded year (the old `[2026]`) never goes stale at season turnover.
        # Jul/Aug is the TRANSITION window: ingest BOTH the just-finished season
        # (late stat corrections keep flowing) and the upcoming one (its schedule
        # publishes in July; empty scans self-heal until then). Sep onward the
        # new season is unambiguous. Operator can still override via --seasons.
        from datetime import UTC, datetime

        _now = datetime.now(UTC)
        if _now.month in (7, 8):
            seasons = [_now.year, _now.year + 1]
        elif _now.month >= 9:
            seasons = [_now.year + 1]
        else:
            seasons = [_now.year]

    if source == "edge":
        console.print("[bold green]Ingesting NHL EDGE season aggregates[/]")
        for season in seasons:
            counts = ingestion.ingest_edge_season(season)
            for table, n in counts.items():
                console.print(f"  {table}: [cyan]{n}[/] rows")
        console.print("[green]NHL EDGE ingestion complete[/]")
        return

    console.print("[bold green]Ingesting NHL data[/]")
    for season in seasons:
        counts = ingestion.ingest_season(season)
        for table, n in counts.items():
            console.print(f"  {table}: [cyan]{n}[/] rows")
    console.print("[green]NHL ingestion complete[/]")


def _ingest_equities(
    source: str,
    tickers: str | None,
    console: Console,
    lookback_days: int = 1100,
) -> None:
    """Ingest equities data.

    The ``altdata`` source routes to the Pillar 4 fetchers (BLS / AIS /
    USPTO). All three are best-effort — a failure in one doesn't block
    the others. Counts of 0 are normal on quota-exhaustion days.
    """
    if source == "altdata":
        _ingest_equities_altdata(console)
        return

    from sibyl.domains.equities.ingestion import EquityIngestion

    ticker_list = [t.strip().upper() for t in tickers.split(",")] if tickers else None
    console.print(f"[bold green]Ingesting equities data[/] — source={source}")
    if ticker_list:
        console.print(f"  Tickers: {ticker_list}")

    ingestion = EquityIngestion()
    _run_then_close(
        lambda: ingestion.ingest(source, tickers=ticker_list, lookback_days=lookback_days),
        ingestion.close,
    )


def _ingest_equities_altdata(console: Console) -> None:
    """Run the BLS / AIS / USPTO altdata fetchers + persist parquet.

    Each fetcher is independent and soft-failing: an outage in one
    source doesn't prevent the others from running. Output goes to
    ``data/equities/altdata/{bls,ais,uspto}.parquet`` via the existing
    ``EquityDataStore._save_df`` helper.
    """
    import asyncio
    from pathlib import Path

    from sibyl.domains.equities.data.ais_shipping_fetcher import AISShippingFetcher
    from sibyl.domains.equities.data.bls_employment_fetcher import (
        BLSEmploymentFetcher,
    )
    from sibyl.domains.equities.data.uspto_patents_fetcher import USPTOPatentsFetcher

    out_dir = Path("data/equities/altdata")
    out_dir.mkdir(parents=True, exist_ok=True)

    async def _run() -> dict[str, int]:
        counts: dict[str, int] = {}

        bls = BLSEmploymentFetcher()
        try:
            df = await bls.fetch()
            counts["bls_employment"] = len(df)
            if not df.empty:
                df.to_parquet(out_dir / "bls_employment.parquet", index=False)
        finally:
            await bls.close()

        ais = AISShippingFetcher()
        try:
            df = await ais.fetch()
            counts["ais_shipping"] = len(df)
            if not df.empty:
                df.to_parquet(out_dir / "ais_shipping.parquet", index=False)
        finally:
            await ais.close()

        uspto = USPTOPatentsFetcher()
        try:
            df = await uspto.fetch()
            counts["uspto_patents"] = len(df)
            if not df.empty:
                df.to_parquet(out_dir / "uspto_patents.parquet", index=False)
        finally:
            await uspto.close()

        return counts

    console.print("[bold green]Ingesting equities altdata[/] — BLS + AIS + USPTO")
    counts = asyncio.run(_run())
    for source, n in counts.items():
        console.print(f"  {source}: [cyan]{n}[/] rows")
    console.print("[green]Equities altdata ingestion complete[/]")

    for src_name, count in counts.items():
        console.print(f"  {src_name}: [cyan]{count}[/] rows")
    console.print("[green]Equities ingestion complete[/]")


def db_impl(action: str) -> None:
    """Implementation of the 'db' command."""
    if action == "init":
        schema_path = (
            Path(__file__).resolve().parent.parent / "domains" / "nfl" / "ingestion" / "schema.sql"
        )
        if not schema_path.exists():
            console.print(f"[red]Schema file not found: {schema_path}[/]")
            raise typer.Exit(1)

        console.print(f"[bold green]Initializing NFL database[/] from {schema_path.name}")

        from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

        db_config = NFLDatabaseConfig.from_env()
        database = NFLDatabase(db_config)
        try:
            schema_sql = schema_path.read_text()
            database.execute(schema_sql)
            console.print("[green]Schema applied successfully.[/]")
        except Exception as e:
            console.print(f"[red]Error applying schema: {e}[/]")
            raise typer.Exit(1) from e
        finally:
            database.close()

    elif action == "status":
        from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

        db_config = NFLDatabaseConfig.from_env()
        database = NFLDatabase(db_config)
        try:
            tables = [
                "games",
                "plays",
                "injuries",
                "team_injury_load",
                "nextgen_passing",
                "nextgen_rushing",
                "nextgen_receiving",
                "odds_history",
                "espn_qbr",
                "coaching_staff",
                "rosters_weekly",
                "snap_counts",
                "pfr_passing",
                "pfr_defense",
                "combine",
                "depth_charts",
                "ftn_charting",
                "participation",
                "semantic_news",
            ]
            table = Table(title="NFL Database Status")
            table.add_column("Table", style="cyan")
            table.add_column("Rows", justify="right")

            for tbl in tables:
                try:
                    from psycopg2 import sql

                    q = sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(tbl))
                    with database.get_connection() as conn:
                        with conn.cursor() as cur:
                            cur.execute(q)
                            row = cur.fetchone()
                    count = row[0] if row else "N/A"
                except Exception:
                    count = "[red]missing[/]"
                table.add_row(tbl, str(count))

            console.print(table)
        finally:
            database.close()

    else:
        console.print(f"[red]Unknown action: {action}[/]")
        console.print("Valid actions: init, status")
        raise typer.Exit(1)
