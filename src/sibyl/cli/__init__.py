"""
Sibyl CLI — command-line interface for the prediction market trading system.

Commands:
    sibyl run --strategy directional --domain nfl --paper
    sibyl run --strategy arbitrage --exchange kalshi
    sibyl monitor --dashboard
    sibyl validate --signal <json>
    sibyl config --show
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

app = typer.Typer(
    name="sibyl",
    help="Sibyl — domain-agnostic prediction market trading system",
    no_args_is_help=True,
)
console = Console()


@app.command()
def run(
    strategy: str = typer.Option("directional", help="Strategy: directional, arbitrage, stat_arb, market_maker, hybrid"),
    domain: str = typer.Option("nfl", help="Domain plugin to use"),
    exchange: str = typer.Option("kalshi", help="Exchange to trade on"),
    paper: bool = typer.Option(True, help="Paper trading mode (simulated)"),
    config: Optional[str] = typer.Option(None, help="Path to config file"),
) -> None:
    """Run a trading strategy."""
    from sibyl.config.loader import load_config

    cfg = load_config(config)
    mode = "PAPER" if paper or cfg.paper_mode else "LIVE"

    console.print(f"[bold green]Sibyl[/] starting in [bold]{mode}[/] mode")
    console.print(f"  Strategy: [cyan]{strategy}[/]")
    console.print(f"  Domain:   [cyan]{domain}[/]")
    console.print(f"  Exchange: [cyan]{exchange}[/]")

    if mode == "LIVE":
        confirm = typer.confirm("You are about to trade with REAL money. Continue?")
        if not confirm:
            raise typer.Abort()

    # TODO: Wire up LiveTrader with strategy, domain, and exchange
    console.print("[yellow]LiveTrader integration coming soon[/]")


@app.command()
def monitor(
    dashboard: bool = typer.Option(False, help="Show live dashboard"),
    config: Optional[str] = typer.Option(None, help="Path to config file"),
) -> None:
    """Monitor trading activity and P&L."""
    console.print("[bold green]Sibyl Monitor[/]")
    if dashboard:
        console.print("[yellow]Dashboard mode coming soon[/]")
    else:
        console.print("Use --dashboard for live monitoring")


@app.command()
def validate(
    signal_json: str = typer.Argument(help="Signal as JSON string"),
) -> None:
    """Validate a trading signal through the risk pipeline."""
    try:
        data = json.loads(signal_json)
    except json.JSONDecodeError as e:
        console.print(f"[red]Invalid JSON: {e}[/]")
        raise typer.Exit(1) from e

    console.print("[bold]Signal Validation[/]")
    table = Table()
    table.add_column("Field", style="cyan")
    table.add_column("Value")
    for k, v in data.items():
        table.add_row(k, str(v))
    console.print(table)
    # TODO: Run through RiskManager


@app.command("config")
def show_config(
    show: bool = typer.Option(True, help="Show current configuration"),
    path: Optional[str] = typer.Option(None, help="Path to config file"),
) -> None:
    """Show current configuration."""
    from sibyl.config.loader import load_config

    cfg = load_config(path)

    console.print("[bold green]Sibyl Configuration[/]")
    table = Table(title="Active Config")
    table.add_column("Section", style="cyan")
    table.add_column("Setting")
    table.add_column("Value")

    table.add_row("General", "paper_mode", str(cfg.paper_mode))
    table.add_row("Risk", "bankroll_cents", str(cfg.risk.bankroll_cents))
    table.add_row("Risk", "max_daily_loss_pct", f"{cfg.risk.max_daily_loss_pct:.0%}")
    table.add_row("Risk", "max_drawdown_pct", f"{cfg.risk.max_drawdown_pct:.0%}")
    table.add_row("Strategy", "directional.enabled", str(cfg.strategies.directional.enabled))
    table.add_row("Strategy", "arbitrage.enabled", str(cfg.strategies.arbitrage.enabled))
    table.add_row("Strategy", "stat_arb.enabled", str(cfg.strategies.stat_arb.enabled))
    table.add_row("Strategy", "market_maker.enabled", str(cfg.strategies.market_maker.enabled))
    table.add_row("Claude", "validator.enabled", str(cfg.claude_validator.enabled))

    for name, domain_cfg in cfg.domains.items():
        table.add_row("Domain", f"{name}.enabled", str(domain_cfg.enabled))

    console.print(table)


@app.command()
def ingest(
    domain: str = typer.Argument(help="Domain (nfl)"),
    source: str = typer.Argument(help="Data source: pbp, schedule, injuries, tracking, bulk, odds, odds-backfill, scores, qbr, qbr-history, coaching, coaching-staff, news, all"),
    season: Optional[int] = typer.Option(None, help="Season year (default: current)"),
    week: Optional[int] = typer.Option(None, help="Week number (for odds/scores/qbr)"),
    seasons: Optional[str] = typer.Option(None, help="Comma-separated seasons (for bulk ingesters)"),
    start_season: Optional[int] = typer.Option(None, help="Start season (for backfill/coaching-staff)"),
    end_season: Optional[int] = typer.Option(None, help="End season (for backfill/coaching-staff)"),
    backfill: bool = typer.Option(False, help="Backfill mode for QBR/news (all weeks in range)"),
) -> None:
    """Ingest data for a domain."""
    import asyncio
    import subprocess

    if domain != "nfl":
        console.print(f"[red]Unknown domain: {domain}[/]")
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
        result = subprocess.run(cmd, capture_output=False)
        if result.returncode != 0:
            console.print(f"[red]Ingestion failed with exit code {result.returncode}[/]")
            raise typer.Exit(result.returncode)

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
            ingester = OddsIngester(config=config)
            count = asyncio.run(ingester.ingest(season=season, week=week))

        elif source == "scores":
            from sibyl.domains.nfl.ingestion.scores_ingest import ScoresIngester

            ingester = ScoresIngester()
            count = asyncio.run(ingester.ingest(season=season, week=week))

        elif source == "qbr":
            from sibyl.domains.nfl.ingestion.qbr_ingest import QBRIngester

            ingester = QBRIngester()
            count = asyncio.run(ingester.ingest(season=season, week=week))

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
    import asyncio

    console.print(f"[bold green]Backfilling[/] QBR via ESPN API ({start_season}-{end_season})")

    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
    from sibyl.domains.nfl.ingestion.qbr_ingest import QBRIngester

    db = NFLDatabase(NFLDatabaseConfig.from_env())
    ingester = QBRIngester(db=db)
    try:
        count = asyncio.run(ingester.backfill(start_season, end_season))
        console.print(f"[green]Done.[/] {count} QBR records backfilled.")
    finally:
        asyncio.run(ingester.close())
        db.close()


def _ingest_odds_backfill(start_season: int, end_season: int, console: Console) -> None:
    """Backfill historical odds via The Odds API."""
    import asyncio

    console.print(f"[bold green]Backfilling[/] historical odds ({start_season}-{end_season})")

    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
    from sibyl.domains.nfl.ingestion.odds_ingest import OddsConfig, OddsIngester

    config = OddsConfig.from_env()
    if not config.api_key:
        console.print("[red]ODDS_API_KEY environment variable is required[/]")
        raise typer.Exit(1)

    db = NFLDatabase(NFLDatabaseConfig.from_env())
    ingester = OddsIngester(config=config, db=db)
    try:
        seasons = list(range(start_season, end_season + 1))
        count = asyncio.run(ingester.backfill_historical(seasons))
        console.print(f"[green]Done.[/] {count} odds records backfilled.")
    finally:
        asyncio.run(ingester.close())
        db.close()


def _ingest_news(
    season: int | None, week: int | None, backfill: bool, console: Console,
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
            count = asyncio.run(ingester.backfill(season))
        elif season is not None and week is not None:
            console.print(f"[bold green]Ingesting[/] news for all teams S{season}W{week}")
            count = asyncio.run(ingester.ingest_all_teams(season, week))
        else:
            console.print("[red]--season and --week required (or use --backfill)[/]")
            raise typer.Exit(1)
        console.print(f"[green]Done.[/] {count} news articles stored.")
    finally:
        asyncio.run(ingester.close())
        db.close()


def _ingest_all(ingestion_dir: Path, season: int | None, console: Console) -> None:
    """Run all NFL ingestion in correct order."""
    import subprocess

    yr = season
    if yr is None:
        from datetime import date
        today = date.today()
        yr = today.year if today.month >= 9 else today.year - 1

    steps = [
        ("schedule", ["Rscript", str(ingestion_dir / "ingest_current_season.R"), "--season", str(yr)]),
        ("injuries", ["Rscript", str(ingestion_dir / "ingest_injuries.R"), "--season", str(yr)]),
        ("tracking", ["Rscript", str(ingestion_dir / "ingest_tracking.R"), "--season", str(yr)]),
        ("coaching (HC)", ["Rscript", str(ingestion_dir / "ingest_coaching.R"), "--season", str(yr)]),
        ("qbr-history", ["Rscript", str(ingestion_dir / "ingest_qbr.R"), "--season", str(yr)]),
        ("bulk (rosters+)", ["Rscript", str(ingestion_dir / "ingest_bulk.R"), "--seasons", str(yr)]),
    ]

    console.print(f"[bold green]Sibyl Ingest All[/] for season {yr}")
    console.print(f"Running {len(steps)} ingestion steps...\n")

    for name, cmd in steps:
        console.print(f"  [{name}] ", end="")
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            console.print("[green]OK[/]")
        else:
            console.print(f"[red]FAILED[/] (exit {result.returncode})")
            if result.stderr:
                console.print(f"    {result.stderr[:200]}")

    console.print(f"\n[green]All ingestion steps complete for season {yr}[/]")


@app.command()
def db(
    action: str = typer.Argument(help="Action: init, status"),
) -> None:
    """Database management for NFL domain."""
    if action == "init":
        schema_path = (
            Path(__file__).resolve().parent.parent
            / "domains" / "nfl" / "ingestion" / "schema.sql"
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
                "games", "plays", "injuries", "team_injury_load",
                "nextgen_passing", "nextgen_rushing", "nextgen_receiving",
                "odds_history", "espn_qbr", "coaching_staff",
                "rosters_weekly", "snap_counts", "pfr_passing", "pfr_defense",
                "combine", "depth_charts", "ftn_charting", "participation",
                "semantic_news",
            ]
            table = Table(title="NFL Database Status")
            table.add_column("Table", style="cyan")
            table.add_column("Rows", justify="right")

            for tbl in tables:
                try:
                    row = database.fetch_one(f"SELECT COUNT(*) FROM {tbl}")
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


@app.command()
def train(
    domain: str = typer.Argument("nfl", help="Domain to train (nfl)"),
    seasons: str = typer.Option("2022,2023,2024", help="Comma-separated training seasons"),
    val_season: int = typer.Option(2025, help="Validation season (temporal holdout)"),
    output: Optional[str] = typer.Option(None, help="Output directory for model artifacts"),
) -> None:
    """Train prediction models for a domain."""
    if domain != "nfl":
        console.print(f"[red]Unknown domain: {domain}[/]")
        raise typer.Exit(1)

    season_list = [int(s.strip()) for s in seasons.split(",")]

    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig
    from sibyl.domains.nfl.trainer import NFLModelTrainer

    db_config = NFLDatabaseConfig.from_env()
    database = NFLDatabase(db_config)

    if output:
        output_dir = output
    else:
        output_dir = str(
            Path(__file__).resolve().parent.parent
            / "domains" / "nfl" / "models" / "game_outcome_v2"
        )

    console.print(f"[bold green]Sibyl Train[/] — {domain.upper()} domain")
    console.print(f"  Seasons:    [cyan]{season_list}[/]")
    console.print(f"  Validation: [cyan]{val_season}[/]")
    console.print(f"  Output:     [cyan]{output_dir}[/]")
    console.print()

    trainer = NFLModelTrainer(db=database, output_dir=output_dir)

    from rich.progress import Progress

    with Progress(console=console) as progress:
        task = progress.add_task("Training...", total=None)

        def progress_cb(current: int, total: int) -> None:
            progress.update(task, total=total, completed=current,
                            description=f"Extracting features ({current}/{total})")

        try:
            metrics = trainer.train(
                seasons=season_list, val_season=val_season,
                progress_cb=progress_cb,
            )
        except Exception as e:
            console.print(f"[red]Training failed: {e}[/]")
            raise typer.Exit(1) from e
        finally:
            database.close()

    # Display metrics
    console.print()
    table = Table(title="Training Results")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    table.add_row("Spread MAE", f"{metrics['spread_mae']:.2f}")
    table.add_row("Spread RMSE", f"{metrics['spread_rmse']:.2f}")
    table.add_row("Total MAE", f"{metrics['total_mae']:.2f}")
    table.add_row("Total RMSE", f"{metrics['total_rmse']:.2f}")
    table.add_row("Win Accuracy", f"{metrics['win_accuracy']:.1%}")
    table.add_row("Win AUC", f"{metrics['win_auc']:.4f}")
    table.add_row("Win Brier", f"{metrics['win_brier']:.4f}")

    console.print(table)
    console.print(f"\n[green]Artifacts saved to {output_dir}[/]")


@app.command()
def version() -> None:
    """Show version information."""
    from sibyl import __version__

    console.print(f"sibyl {__version__}")


if __name__ == "__main__":
    app()
