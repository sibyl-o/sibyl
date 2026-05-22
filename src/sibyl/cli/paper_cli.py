"""Paper-trading CLI sub-app (2026-05-21 audit Phase 5b).

Terminal-friendly view of every paper book across all domains. Mirrors
the ``/api/portal/paper_trading`` endpoint's rollup so the operator can
inspect status from a shell session (gmk SSH, post-restart smoke check,
mobile shell) without opening the dashboard.

Usage::

    sibyl paper status               # one row per paper book
    sibyl paper status --json        # machine-readable
    sibyl paper status --domain crypto
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

logger = logging.getLogger(__name__)
console = Console()

paper_app = typer.Typer(
    help="Paper-trading utilities — status, audit, rollup across all books.",
    no_args_is_help=True,
)


@paper_app.command()
def status(
    domain: str = typer.Option(
        "",
        "--domain",
        help="Filter to a single domain (crypto/equities/economics/weather/mlb/nhl/nfl/futures).",
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Emit JSON (the same shape /api/portal/paper_trading returns)."
    ),
) -> None:
    """Print a one-row-per-book status table for every paper book.

    Reads the same `data/paper_*_state.json` files the dashboard reads
    via ``DashboardDataReader.read_paper_states()`` — no DB required.
    """
    from pathlib import Path

    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    reader = DashboardDataReader(Path("."))
    try:
        states = reader.read_paper_states()
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]paper status: read_paper_states failed:[/] {exc}")
        raise typer.Exit(code=1) from exc

    if domain:
        states = [s for s in states if s.get("domain") == domain]

    rows = [_state_to_row(s) for s in states]

    if as_json:
        summary = _summarize(rows)
        console.print(json.dumps({"rows": rows, "summary": summary}, default=str, indent=2))
        return

    if not rows:
        suffix = f" for domain={domain}" if domain else ""
        console.print(f"[yellow]No paper books found{suffix}.[/]")
        return

    _render_table(rows)


def _state_to_row(state: dict[str, Any]) -> dict[str, Any]:
    """Same shape as the /api/portal/paper_trading row, derived locally."""
    equity = int(state.get("equity_cents") or 0)
    initial = int(state.get("initial_equity_cents") or 0)
    pnl_history = state.get("pnl_history") or []
    now_s = time.time()

    def _pnl_window(seconds: int) -> int:
        if not pnl_history:
            return 0
        cutoff = now_s - seconds
        ref_equity: int | None = None
        for h in pnl_history:
            if not isinstance(h, dict):
                continue
            try:
                ts = float(h.get("ts") or 0)
            except (TypeError, ValueError):
                continue
            if ts <= cutoff:
                ref_equity = int(h.get("equity_cents") or 0)
        if ref_equity is None:
            first = pnl_history[0]
            ref_equity = int(first.get("equity_cents") or 0) if isinstance(first, dict) else 0
        return equity - ref_equity

    return {
        "book": state.get("label") or state.get("version") or state.get("file"),
        "domain": state.get("domain") or "",
        "model_id": state.get("version") or "",
        "bankroll_cents": initial,
        "nav_cents": equity,
        "realized_pnl_cents": int(state.get("realized_pnl_cents") or 0),
        "unrealized_pnl_cents": int(state.get("unrealized_pnl_cents") or 0),
        "day_pnl_cents": _pnl_window(24 * 3600),
        "wk_pnl_cents": _pnl_window(7 * 24 * 3600),
        "mo_pnl_cents": _pnl_window(30 * 24 * 3600),
        "n_positions": int(state.get("open_positions") or 0),
        "kill_switch_active": bool(state.get("kill_switch_active")),
        "state_age_s": state.get("state_age_s"),
        "trade_count": int(state.get("trade_count") or 0),
        "win_rate": state.get("win_rate"),
        "sharpe": state.get("sharpe"),
        "max_drawdown_pct": state.get("max_drawdown_pct"),
    }


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total_nav = sum(int(r.get("nav_cents") or 0) for r in rows)
    total_day = sum(int(r.get("day_pnl_cents") or 0) for r in rows)
    halted = sum(1 for r in rows if r.get("kill_switch_active"))
    return {
        "total_nav_cents": total_nav,
        "total_day_pnl_cents": total_day,
        "n_books": len(rows),
        "n_books_armed": len(rows) - halted,
        "n_halted": halted,
    }


def _render_table(rows: list[dict[str, Any]]) -> None:
    """Print a rich table — green/red on PnL columns, badge on status."""
    table = Table(title="Paper Trading — books across all domains")
    table.add_column("Book", style="cyan", no_wrap=True)
    table.add_column("Domain")
    table.add_column("Model")
    table.add_column("NAV", justify="right")
    table.add_column("Day", justify="right")
    table.add_column("Wk", justify="right")
    table.add_column("Mo", justify="right")
    table.add_column("Pos", justify="right")
    table.add_column("Sharpe", justify="right")
    table.add_column("Max DD %", justify="right")
    table.add_column("Status")

    for r in rows:

        def fmt_pnl(c: int) -> str:
            if c == 0:
                return "—"
            sign = "+" if c > 0 else ""
            color = "green" if c > 0 else "red"
            return f"[{color}]{sign}${c / 100:,.2f}[/{color}]"

        status_text = "[red]HALTED[/red]" if r["kill_switch_active"] else "[green]armed[/green]"
        sharpe = r.get("sharpe")
        max_dd = r.get("max_drawdown_pct")
        table.add_row(
            str(r["book"] or "-"),
            str(r["domain"] or "-"),
            str(r["model_id"] or "-"),
            f"${r['nav_cents'] / 100:,.2f}",
            fmt_pnl(r["day_pnl_cents"]),
            fmt_pnl(r["wk_pnl_cents"]),
            fmt_pnl(r["mo_pnl_cents"]),
            str(r["n_positions"]),
            f"{sharpe:.2f}" if sharpe is not None else "—",
            f"{max_dd:.1f}" if max_dd is not None else "—",
            status_text,
        )

    summary = _summarize(rows)
    console.print(table)
    console.print(
        f"\n[bold]Total NAV:[/] ${summary['total_nav_cents'] / 100:,.2f}  "
        f"[bold]Day P&L:[/] ${summary['total_day_pnl_cents'] / 100:,.2f}  "
        f"[bold]Armed/Halted:[/] {summary['n_books_armed']}/{summary['n_halted']}"
    )
