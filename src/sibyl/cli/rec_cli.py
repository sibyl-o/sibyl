"""Typer sub-app for the recommendation queue.

Operator-facing commands:
    sibyl rec list              # pending recs, oldest first
    sibyl rec status            # counts by status
    sibyl rec show <req_id>     # full detail for one rec
    sibyl rec approve <req_id>  # approve + fill via broker
    sibyl rec reject <req_id> [--reason TEXT]
    sibyl rec expire            # mark all stale pendings as expired

Approve routes by strategy → broker-specific fill function. Current
wiring: funding_harvest → Kraken spot + Bybit perp; put_write → Alpaca
paper (SPY, initial validation) or IBKR SPAN (SPX, follow-up); festina
→ Alpaca/Public.com (existing Festina plan_orders path).

Until broker routers land for Tracks A/B (follow-up session), approve
short-circuits to a dry-run mode that logs what WOULD fill and marks
the rec as ``approved`` (but not ``filled``). Operator can flip
``SIBYL_REC_LIVE=1`` to enable real fills per strategy.
"""

from __future__ import annotations

import logging
import os

import typer
from rich.console import Console
from rich.table import Table

from sibyl.monitoring.recommendations import (
    RecommendationQueue,
    RecStatus,
)

console = Console()
logger = logging.getLogger(__name__)

rec_app = typer.Typer(help="Trade-recommendation queue — Slack rec → operator approve → fill")


@rec_app.command("list")
def list_cmd(
    all_status: bool = typer.Option(False, "--all", help="Include non-pending recs."),
    limit: int = typer.Option(20, "--limit"),
) -> None:
    """List pending recommendations (oldest first)."""
    q = RecommendationQueue()
    state = q.current_state()
    if all_status:
        recs = sorted(state.values(), key=lambda r: r.created_at)
    else:
        recs = sorted(
            (r for r in state.values() if r.status == "pending"),
            key=lambda r: r.created_at,
        )
    recs = recs[:limit]
    if not recs:
        console.print("[yellow]No recommendations.[/]")
        return
    t = Table(title=("All recommendations" if all_status else "Pending"))
    t.add_column("id", style="dim")
    t.add_column("strategy")
    t.add_column("ticker")
    t.add_column("side")
    t.add_column("qty", justify="right")
    t.add_column("notional", justify="right")
    t.add_column("conf", justify="right")
    t.add_column("status")
    t.add_column("created")
    for r in recs:
        t.add_row(
            r.request_id[-12:],
            r.strategy,
            r.ticker,
            r.side,
            f"{r.qty:g}",
            f"${r.est_notional_usd:,.0f}",
            f"{r.confidence:.0%}",
            r.status,
            r.created_at[:19],
        )
    console.print(t)


@rec_app.command("status")
def status_cmd() -> None:
    """Counts by status (pending / approved / filled / rejected / expired)."""
    q = RecommendationQueue()
    from collections import Counter

    counts = Counter(r.status for r in q.current_state().values())
    if not counts:
        console.print("[yellow]No recommendations on record.[/]")
        return
    t = Table(title="Recommendation status counts")
    t.add_column("status")
    t.add_column("count", justify="right")
    # Counter is keyed by RecStatus Literal; cast each known status so the
    # index typecheck passes.
    statuses: list[RecStatus] = [
        "pending",
        "approved",
        "filled",
        "rejected",
        "expired",
        "failed",
    ]
    for s in statuses:
        t.add_row(s, str(counts[s]))
    console.print(t)


@rec_app.command("show")
def show_cmd(
    request_id: str = typer.Argument(..., help="Request id (or its last 12 chars)."),
) -> None:
    """Full detail for a single rec."""
    q = RecommendationQueue()
    # Allow suffix match so the operator can paste the short id from Slack.
    state = q.current_state()
    matches = [r for r in state.values() if r.request_id.endswith(request_id)]
    if not matches:
        console.print(f"[red]No rec matching {request_id!r}[/]")
        raise typer.Exit(1)
    if len(matches) > 1:
        console.print(f"[red]Ambiguous match ({len(matches)} recs); use full id[/]")
        raise typer.Exit(1)
    rec = matches[0]
    from dataclasses import asdict

    console.print_json(data=asdict(rec))


@rec_app.command("approve")
def approve_cmd(
    request_id: str = typer.Argument(...),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Don't call broker — just flip status to approved."
    ),
) -> None:
    """Approve + fill a pending rec.

    Routes by strategy:
      funding_harvest → dry-run (orchestrator not yet wired)
      put_write       → dry-run (IBKR wiring follow-up session)
      festina         → Festina executor plan_orders path (existing)

    When all routers land, ``--dry-run`` becomes the operator safety
    shim; default will call the broker. Until then, default IS dry-run
    and ``SIBYL_REC_LIVE=1`` env var is required to enable live fills
    on whichever strategy has a router.
    """
    q = RecommendationQueue()
    matches = [r for r in q.current_state().values() if r.request_id.endswith(request_id)]
    if not matches:
        console.print(f"[red]No rec matching {request_id!r}[/]")
        raise typer.Exit(1)
    rec = matches[0]
    if rec.status != "pending":
        console.print(f"[yellow]rec is {rec.status}, cannot approve[/]")
        raise typer.Exit(1)

    live = (not dry_run) and os.environ.get("SIBYL_REC_LIVE", "0") == "1"
    if not live:
        console.print(
            f"[cyan]DRY-RUN approve[/] {rec.request_id} "
            f"({rec.strategy} {rec.ticker} {rec.side} {rec.qty})"
        )
        q.mark(rec.request_id, "approved", notes="dry-run approval (no broker call)")
        return

    # Broker routers — stubbed until Tracks A/B orchestrators land.
    # The Festina path goes through festina_cli.execute — existing.
    try:
        if rec.strategy == "festina":
            console.print(
                "[yellow]Festina approval: run `sibyl festina execute --run-id <id>` "
                "directly for now; rec-queue routing coming follow-up session.[/]"
            )
            q.mark(rec.request_id, "approved", notes="deferred to festina execute CLI")
            return
        if rec.strategy == "funding_harvest":
            console.print(
                "[yellow]funding_harvest broker router not yet wired. "
                "Placing in 'approved' state for manual fill on Kraken+Bybit.[/]"
            )
            q.mark(rec.request_id, "approved", notes="awaiting orchestrator wiring")
            return
        if rec.strategy == "put_write":
            console.print(
                "[yellow]put_write broker router not yet wired. "
                "Placing in 'approved' state for manual Alpaca/IBKR fill.[/]"
            )
            q.mark(rec.request_id, "approved", notes="awaiting orchestrator wiring")
            return
        console.print(f"[red]unknown strategy {rec.strategy!r}; staying pending[/]")
    except Exception as exc:  # noqa: BLE001 — CLI boundary
        q.mark(rec.request_id, "failed", notes=f"exception: {exc}")
        console.print(f"[red]approval failed: {exc}[/]")
        raise typer.Exit(1) from exc


@rec_app.command("record-fill")
def record_fill_cmd(
    request_id: str = typer.Argument(..., help="Request id suffix (from Slack)."),
    price: float = typer.Option(..., "--price", help="Fill price per unit."),
    qty: float = typer.Option(..., "--qty", help="Fill quantity."),
    order_id: str = typer.Option("", "--order-id", help="Broker order id."),
    realized_pnl_cents: int = typer.Option(
        0,
        "--realized-pnl-cents",
        help="Realized PnL in cents (only for CLOSE fills; omit for opens).",
    ),
) -> None:
    """Record a broker fill for an approved rec (manual reconciliation).

    When the operator approves a rec via ``sibyl rec approve`` and places
    the order manually on Fidelity/IBKR, they run this to record the
    fill back into the queue. Status moves from ``approved`` → ``filled``;
    the rec now has concrete fill_price / fill_qty for attribution.
    """
    q = RecommendationQueue()
    matches = [r for r in q.current_state().values() if r.request_id.endswith(request_id)]
    if not matches:
        console.print(f"[red]No rec matching {request_id!r}[/]")
        raise typer.Exit(1)
    rec = matches[0]
    if rec.status not in ("pending", "approved"):
        console.print(f"[yellow]rec is {rec.status} (not approvable for fill)[/]")
        raise typer.Exit(1)
    q.mark(
        rec.request_id,
        "filled",
        notes=f"manual fill recorded (order_id={order_id or 'na'})",
        broker_order_id=order_id,
        fill_price=price,
        fill_qty=qty,
        realized_pnl_cents=realized_pnl_cents,
    )
    console.print(
        f"[green]filled[/] {rec.request_id}  qty={qty:g} @ ${price:.2f}"
        + (f"  order_id={order_id}" if order_id else "")
        + (f"  realized=${realized_pnl_cents / 100:+,.2f}" if realized_pnl_cents else "")
    )


@rec_app.command("reject")
def reject_cmd(
    request_id: str = typer.Argument(...),
    reason: str = typer.Option("", "--reason", help="Optional rejection reason."),
) -> None:
    """Reject a pending rec. Records the reason in the queue."""
    q = RecommendationQueue()
    matches = [r for r in q.current_state().values() if r.request_id.endswith(request_id)]
    if not matches:
        console.print(f"[red]No rec matching {request_id!r}[/]")
        raise typer.Exit(1)
    rec = matches[0]
    q.mark(rec.request_id, "rejected", notes=reason or "operator reject")
    console.print(f"[green]rejected[/] {rec.request_id}")


@rec_app.command("expire")
def expire_cmd() -> None:
    """Force TTL expiration on stale pending recs (normally automatic on read)."""
    q = RecommendationQueue()
    state = q.current_state()  # applies TTL
    n = 0
    for rec in state.values():
        if rec.status == "expired":
            q.mark(rec.request_id, "expired", notes="ttl")
            n += 1
    console.print(f"[green]expired {n} recs[/]")
