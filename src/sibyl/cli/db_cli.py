"""`sibyl db` Typer sub-app — migrations + diagnostics + seed.

Replaces the prior bare `sibyl db` command (which only handled NFL
schema init). The new shape:

    sibyl db status     # Current alembic revision + DB connectivity
    sibyl db migrate    # Apply migrations to head (idempotent)
    sibyl db seed       # Insert minimal festina fixture data
    sibyl db nfl-init   # Re-homed NFL schema initializer (legacy)

Why this exists: the loop test at the end of last session showed that
every Festina CLI fails until `cd migrations && uv run alembic upgrade
head` is run manually — operators shouldn't have to know that incantation
or remember to `cd` first. Wrapping alembic programmatically also
sidesteps the env-discovery weirdness where alembic and the app read
different env var conventions (now unified in `migrations/env.py`).
"""

from __future__ import annotations

import logging
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

logger = logging.getLogger(__name__)
console = Console()

db_app = typer.Typer(
    help=(
        "Database migrations + diagnostics. Wraps alembic so operators "
        "don't need to cd into migrations/."
    ),
    no_args_is_help=True,
)


def _alembic_config():
    """Build an alembic Config pointed at our migrations dir.

    Mirrors what `cd migrations && alembic ...` would resolve, but
    callable from anywhere — no `cd` needed.
    """
    from alembic.config import Config

    repo_root = Path(__file__).resolve().parents[3]  # src/sibyl/cli/db_cli.py → repo
    ini_path = repo_root / "migrations" / "alembic.ini"
    if not ini_path.exists():
        raise FileNotFoundError(f"alembic.ini not found at {ini_path}")
    cfg = Config(str(ini_path))
    # Override script_location to absolute so we don't depend on cwd.
    cfg.set_main_option("script_location", str(repo_root / "migrations"))
    return cfg


@db_app.command("status")
def status() -> None:
    """Show current alembic revision and DB connectivity."""
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy import create_engine

    from sibyl.db import SibylDatabaseConfig

    cfg = _alembic_config()
    db_cfg = SibylDatabaseConfig.from_env()

    table = Table(title="Sibyl database")
    table.add_column("field", style="cyan")
    table.add_column("value")
    table.add_row("host", db_cfg.host)
    table.add_row("port", str(db_cfg.port))
    table.add_row("dbname", db_cfg.dbname)
    table.add_row("user", db_cfg.user)
    console.print(table)

    # Try to read current revision from the DB. Connection failures are
    # the most common operator pain point; surface them clearly.
    try:
        url = db_cfg.to_url()
        engine = create_engine(url)
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn)
            current_rev = ctx.get_current_revision()
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        console.print(f"[red]DB connection failed:[/] {exc}")
        console.print(
            "[yellow]Check DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD env vars "
            "(or DATABASE_URL override).[/]"
        )
        raise typer.Exit(code=1) from exc

    if current_rev is None:
        console.print("[yellow]No alembic version table — migrations have never run.[/]")
    else:
        console.print(f"[green]Current revision:[/] {current_rev}")

    # Show what head is so operator can see if a migrate is needed.
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(cfg)
    head_rev = script.get_current_head()
    console.print(f"[green]Head revision:[/]    {head_rev}")
    if current_rev != head_rev:
        console.print("[yellow]Database is behind head — run 'sibyl db migrate'.[/]")


@db_app.command("migrate")
def migrate(
    revision: str = typer.Option("head", "--revision", help="Target revision (default: head)."),
) -> None:
    """Apply alembic migrations up to the target revision (idempotent)."""
    from alembic import command

    cfg = _alembic_config()
    try:
        command.upgrade(cfg, revision)
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        console.print(f"[red]Migration failed:[/] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(f"[green]Migrations applied to {revision}.[/]")


@db_app.command("seed")
def seed(
    confirm: bool = typer.Option(
        False, "--yes", "-y", help="Skip the safety prompt."
    ),
) -> None:
    """Insert minimal festina fixture data so the loop has something to read.

    Inserts: 1 festina_runs row with 2 tickers (AAPL, XOM) under
    config_hash 'fixture'. Useful for local development + smoke tests
    when no real Festina has run yet. Idempotent — checks for the
    fixture row before inserting.
    """
    if not confirm:
        proceed = typer.confirm(
            "Insert minimal festina fixture into the configured DB?", default=False
        )
        if not proceed:
            console.print("[yellow]Aborted.[/]")
            raise typer.Exit(code=1)

    import json
    from datetime import UTC, datetime

    from sibyl.db import get_db

    db = get_db()
    fixture_hash = "fixture"
    fixture_scores = {
        "AAPL": {
            "composite": 0.8,
            "by_source": {"equities_v7": 0.5},
            "raw_magnitudes": {"equities_v7": 0.8},
            "acceleration": 0.0,
            "missing_sources": [],
            "n_sources": 1,
        },
        "XOM": {
            "composite": -0.3,
            "by_source": {"equities_v7": -0.3},
            "raw_magnitudes": {"equities_v7": -0.3},
            "acceleration": 0.0,
            "missing_sources": [],
            "n_sources": 1,
        },
    }

    try:
        with db.transaction() as conn:
            with conn.cursor() as cur:
                # Idempotency: skip if a fixture row already exists.
                cur.execute(
                    "SELECT run_id FROM festina_runs WHERE config_hash = %s LIMIT 1",
                    (fixture_hash,),
                )
                existing = cur.fetchone()
                if existing:
                    console.print(
                        f"[yellow]Fixture run already exists at run_id={existing[0]}.[/]"
                    )
                    return

                cur.execute(
                    """
                    INSERT INTO festina_runs
                        (run_at, config_hash, n_tickers, n_sources,
                         scores, briefing_md, operator_override, notes)
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s, '{}'::jsonb, %s)
                    RETURNING run_id
                    """,
                    (
                        datetime.now(UTC),
                        fixture_hash,
                        len(fixture_scores),
                        1,
                        json.dumps(fixture_scores),
                        "Fixture briefing — inserted by `sibyl db seed`",
                        "fixture",
                    ),
                )
                run_id = cur.fetchone()[0]
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        console.print(f"[red]Seed failed:[/] {exc}")
        console.print(
            "[yellow]Have you run 'sibyl db migrate' first? Festina tables are migration 004+.[/]"
        )
        raise typer.Exit(code=1) from exc

    console.print(f"[green]Inserted fixture festina_runs row at run_id={run_id}.[/]")


@db_app.command("nfl-init")
def nfl_init(
    action: str = typer.Argument("init", help="Action: init, status (legacy NFL schema helper)"),
) -> None:
    """Re-homed NFL schema initializer (legacy).

    Was previously the bare `sibyl db` command. Kept under the new sub-app
    for back-compat — operators with scripts calling the old command should
    update to `sibyl db nfl-init`.
    """
    from sibyl.cli.ingest_cli import db_impl

    db_impl(action)
