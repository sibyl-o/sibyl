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
from typing import Any, cast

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


@paper_app.command()
def reconcile(
    tolerance_cents: int = typer.Option(
        5, "--tolerance", help="Max |residual| in cents before a book is flagged."
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON."),
) -> None:
    """Audit every paper book's accounting self-consistency.

    Checks the conserved identity ``cash + open_cost_basis - realized ==
    initial`` per book straight from ``data/paper_*_state.json``. A non-zero
    residual is the signature of a money store mutated without its
    counterpart (the 2026-05-30 audit's whole bug class). Exits non-zero if
    any book is out of balance — usable as a cron/CI guard.
    """
    import glob
    import json as _json
    from pathlib import Path

    from sibyl.monitoring.pnl_tracker import paper_state_residual_cents

    rows: list[dict[str, Any]] = []
    for path in sorted(glob.glob("data/paper_*_state.json")):
        try:
            state = _json.loads(Path(path).read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(state, dict):
            continue
        residual = paper_state_residual_cents(state)
        rows.append(
            {
                "book": Path(path).name,
                "residual_cents": residual,
                "checkable": residual is not None,
                "balanced": (residual is not None and abs(residual) <= tolerance_cents),
            }
        )

    n_unbalanced = sum(1 for r in rows if r["checkable"] and not r["balanced"])

    if as_json:
        console.print(_json.dumps({"rows": rows, "n_unbalanced": n_unbalanced}, indent=2))
    else:
        table = Table(title="Paper Trading — accounting consistency")
        table.add_column("Book", style="cyan", no_wrap=True)
        table.add_column("Residual", justify="right")
        table.add_column("Status")
        for r in rows:
            if not r["checkable"]:
                status, resid = "[dim]n/a (no fills_fifo)[/]", "—"
            elif r["balanced"]:
                status = "[green]balanced[/]"
                resid = f"${r['residual_cents'] / 100:,.2f}"
            else:
                status = "[red]OUT OF BALANCE[/]"
                resid = f"[red]${r['residual_cents'] / 100:,.2f}[/]"
            table.add_row(r["book"], resid, status)
        console.print(table)
        if n_unbalanced:
            console.print(f"\n[red]✗ {n_unbalanced} book(s) out of balance[/]")
        else:
            console.print("\n[green]✓ all checkable books balanced[/]")

    if n_unbalanced:
        raise typer.Exit(code=1)


# Domain -> venue cost model for the re-fold audit. Most paper books are Kalshi
# prediction markets; futures books are IBKR; equities notional books are $0.
_AUDIT_DOMAIN_COSTS: dict[str, str] = {
    "crypto": "kalshi",
    "economics": "kalshi",
    "weather": "kalshi",
    "weather_ensemble": "kalshi",
    "nfl": "kalshi",
    "mlb": "kalshi",
    "nhl": "kalshi",
    "futures": "ibkr",
    "futures_commodity": "ibkr",
}


@paper_app.command(name="fee-audit")
def fee_audit(
    domain: str = typer.Option("", "--domain", help="Audit a single ledger domain."),
    account: str = typer.Option("paper", "--account", help="Ledger account tag."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON."),
) -> None:
    """Re-fold the paper ledger with real venue fees (READ-ONLY).

    Reports gross / fees / net realized per book. Does not write any state
    file or mutate ledger rows. Example: crypto +$7,702 -> ~-$12,040.
    """
    from sibyl.execution.trade_executor import cost_model_for_exchange
    from sibyl.learning.paper_ledger import (
        fold_to_tracker,
        fold_with_synthetic_fees,
        load_events,
    )

    domains = [domain] if domain else list(_AUDIT_DOMAIN_COSTS)
    out = []
    for dom in domains:
        events = load_events(dom, account=account)
        if not events:
            continue
        product = "futures" if dom.startswith("futures") else None
        cm = cost_model_for_exchange(_AUDIT_DOMAIN_COSTS.get(dom, "kalshi"), product=product)
        gross = fold_to_tracker(events, 1_000_000)
        net = fold_with_synthetic_fees(events, 1_000_000, cm)
        fees = gross.realized_pnl_cents - net.realized_pnl_cents
        out.append(
            {
                "domain": dom,
                "fills": sum(1 for e in events if e.event_type == "fill"),
                "gross_realized_cents": gross.realized_pnl_cents,
                "fees_cents": fees,
                "net_realized_cents": net.realized_pnl_cents,
            }
        )

    if as_json:
        console.print(json.dumps(out, default=str, indent=2))
        return
    if not out:
        console.print("[yellow]No ledger events found.[/]")
        return
    table = Table(title="Paper fee audit (read-only re-fold)")
    for col in ("domain", "fills", "gross $", "fees $", "net $"):
        table.add_column(col, justify="right" if col != "domain" else "left")
    for r in out:
        table.add_row(
            str(r["domain"]),
            str(r["fills"]),
            f"{cast(int, r['gross_realized_cents']) / 100:,.2f}",
            f"-{cast(int, r['fees_cents']) / 100:,.2f}",
            f"{cast(int, r['net_realized_cents']) / 100:,.2f}",
        )
    console.print(table)


def _state_to_row(state: dict[str, Any]) -> dict[str, Any]:
    """Same shape as the /api/portal/paper_trading row, derived locally. Wk / Mo are
    the portal's own (``pnl_history.state_window_pnl_cents``): None, with the coverage
    saying why, when the history cannot cover the window (R1 fold-2)."""
    from sibyl.monitoring.pnl_history import pnl_window_cents, state_window_pnl_cents

    equity = int(state.get("equity_cents") or 0)
    initial = int(state.get("initial_equity_cents") or 0)
    pnl_history = state.get("pnl_history") or []
    now_s = time.time()

    def _pnl_window(seconds: int) -> int:
        return pnl_window_cents(pnl_history, equity, seconds, now_s)

    wk_pnl, wk_cov = state_window_pnl_cents(state, 7 * 24 * 3600, now_s)
    mo_pnl, mo_cov = state_window_pnl_cents(state, 30 * 24 * 3600, now_s)
    row: dict[str, Any] = {
        "book": state.get("label") or state.get("version") or state.get("file"),
        "domain": state.get("domain") or "",
        "model_id": state.get("version") or "",
        "bankroll_cents": initial,
        "nav_cents": equity,
        "realized_pnl_cents": int(state.get("realized_pnl_cents") or 0),
        "unrealized_pnl_cents": int(state.get("unrealized_pnl_cents") or 0),
        "day_pnl_cents": _pnl_window(24 * 3600),
        "wk_pnl_cents": wk_pnl,
        "mo_pnl_cents": mo_pnl,
        "wk_coverage": wk_cov,
        "mo_coverage": mo_cov,
        "n_positions": int(state.get("open_positions") or 0),
        "kill_switch_active": state.get("kill_switch_latch") is True,
        # The book's tri-state status (B1 fold-4): HALTED, ARMED, unknown or "no kill
        # switch"; a row without one is never "armed".
        "kill_switch_status": state.get("kill_switch_status")
        or ("HALTED" if state.get("kill_switch_latch") is True else "unknown"),
        "state_age_s": state.get("state_age_s"),
        "trade_count": int(state.get("trade_count") or 0),
        "win_rate": state.get("win_rate"),
        "sharpe": state.get("sharpe"),
        "max_drawdown_pct": state.get("max_drawdown_pct"),
        "state_unreadable": state.get("state_unreadable"),
    }
    if row["state_unreadable"]:
        # R1 fold-4 F2, the route's rule: a book whose state could not be read claims
        # no number, never the casts' 0; its latch and status are still its own.
        for key in (
            "bankroll_cents",
            "nav_cents",
            "realized_pnl_cents",
            "unrealized_pnl_cents",
            "day_pnl_cents",
            "n_positions",
            "trade_count",
        ):
            row[key] = None
    return row


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    # A NAV / day total over a book that could not be read is no total (R1 fold-4 F2,
    # the route's rule): None, with the books named.
    unreadable = [str(r.get("book")) for r in rows if r.get("state_unreadable")]
    total_nav = sum(int(r.get("nav_cents") or 0) for r in rows)
    total_day = sum(int(r.get("day_pnl_cents") or 0) for r in rows)
    statuses = [r.get("kill_switch_status") for r in rows]
    return {
        "total_nav_cents": None if unreadable else total_nav,
        "total_day_pnl_cents": None if unreadable else total_day,
        "unreadable": unreadable,
        "n_books": len(rows),
        # ARMED only: an unknown latch or a book with no kill switch is never armed.
        "n_books_armed": statuses.count("ARMED"),
        "n_books_unknown": statuses.count("unknown"),
        "n_books_no_kill_switch": statuses.count("no kill switch"),
        "n_halted": statuses.count("HALTED"),
        # The copy trader's daily-loss cutout: a halt, never armed and never the
        # kill-switch latch (K1+K2 fold-2).
        "n_cut_out": sum(1 for x in statuses if str(x).startswith("halted:")),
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

        def fmt_pnl(c: int | None) -> str:
            if c is None or c == 0:
                return "—"
            sign = "+" if c > 0 else ""
            color = "green" if c > 0 else "red"
            return f"[{color}]{sign}${c / 100:,.2f}[/{color}]"

        def fmt_window(c: int | None, cov: dict[str, Any] | None) -> str:
            # An uncovered window prints its coverage, never a number (R1 fold-2).
            if c is None:
                return f"[dim]— {(cov or {}).get('label', '')}[/dim]"
            return fmt_pnl(c)

        status = r.get("kill_switch_status") or "unknown"
        status_text = (
            "[red]HALTED[/red]"
            if status == "HALTED"
            else "[green]armed[/green]"
            if status == "ARMED"
            else f"[yellow]{status}[/yellow]"
            if status.startswith("halted:")
            else f"[dim]{status}[/dim]"
        )
        sharpe = r.get("sharpe")
        max_dd = r.get("max_drawdown_pct")
        table.add_row(
            str(r["book"] or "-"),
            str(r["domain"] or "-"),
            str(r["model_id"] or "-"),
            "[red]unreadable[/red]"
            if r.get("state_unreadable") or r["nav_cents"] is None
            else f"${r['nav_cents'] / 100:,.2f}",
            fmt_pnl(r["day_pnl_cents"]),
            fmt_window(r["wk_pnl_cents"], r.get("wk_coverage")),
            fmt_window(r["mo_pnl_cents"], r.get("mo_coverage")),
            "—" if r["n_positions"] is None else str(r["n_positions"]),
            f"{sharpe:.2f}" if sharpe is not None else "—",
            f"{max_dd:.1f}" if max_dd is not None else "—",
            status_text,
        )

    summary = _summarize(rows)
    console.print(table)

    def fmt_total(c: int | None) -> str:
        if c is None:
            return "— (unreadable: " + ", ".join(summary["unreadable"]) + ")"
        return f"${c / 100:,.2f}"

    console.print(
        f"\n[bold]Total NAV:[/] {fmt_total(summary['total_nav_cents'])}  "
        f"[bold]Day P&L:[/] {fmt_total(summary['total_day_pnl_cents'])}  "
        f"[bold]Armed/Halted/Cut out:[/] {summary['n_books_armed']}/{summary['n_halted']}/"
        f"{summary['n_cut_out']}  "
        f"[bold]Unknown/No kill switch:[/] {summary['n_books_unknown']}/"
        f"{summary['n_books_no_kill_switch']}"
    )
