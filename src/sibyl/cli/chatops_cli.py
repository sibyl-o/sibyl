"""sibyl chatops sub-app — drive the chat_actions queue from CLI.

OpenClaw shells out to these commands when the user taps an inline-keyboard
button. Producers (LiveTrader / KillSwitch wrapper / festina-gate-chat)
also use ``sibyl chatops request`` to write pending rows.
"""

from __future__ import annotations

import json
from dataclasses import asdict

import typer
from rich.console import Console
from rich.table import Table

console = Console()


def chatops_request_impl(
    kind: str,
    payload_json: str,
    expires_in_seconds: int,
    session_id: str | None,
    requested_by: str | None,
) -> None:
    from sibyl.chat_ops.actions import VALID_KINDS, ChatActions

    if kind not in VALID_KINDS:
        console.print(f"[red]invalid kind: {kind}[/] (valid: {sorted(VALID_KINDS)})")
        raise typer.Exit(2)
    try:
        payload = json.loads(payload_json)
    except json.JSONDecodeError as e:
        console.print(f"[red]invalid JSON payload:[/] {e}")
        raise typer.Exit(2)
    if not isinstance(payload, dict):
        console.print("[red]payload must be a JSON object[/]")
        raise typer.Exit(2)
    aid = ChatActions().request(
        kind,
        payload,
        expires_in_seconds=expires_in_seconds,
        session_id=session_id,
        requested_by=requested_by,
    )
    console.print(f"[green]requested action {aid}[/] kind={kind} expires_in={expires_in_seconds}s")
    print(json.dumps({"action_id": aid, "kind": kind}))


def chatops_resolve_impl(
    action_id: int,
    confirm: bool,
    deny: bool,
    resolved_by: str | None,
    outcome_json: str | None,
) -> None:
    from sibyl.chat_ops.actions import ChatActions

    if confirm == deny:
        console.print("[red]exactly one of --confirm or --deny is required[/]")
        raise typer.Exit(2)
    outcome: dict | None = None
    if outcome_json:
        try:
            outcome = json.loads(outcome_json)
        except json.JSONDecodeError as e:
            console.print(f"[red]invalid JSON outcome:[/] {e}")
            raise typer.Exit(2)
        if not isinstance(outcome, dict):
            console.print("[red]outcome must be a JSON object[/]")
            raise typer.Exit(2)
    ca = ChatActions()
    try:
        if confirm:
            ca.confirm(action_id, resolved_by=resolved_by, consumed_outcome=outcome)
            console.print(f"[green]confirmed action {action_id}[/]")
        else:
            ca.deny(action_id, resolved_by=resolved_by, consumed_outcome=outcome)
            console.print(f"[yellow]denied action {action_id}[/]")
    except KeyError:
        console.print(f"[red]action {action_id} not found[/]")
        raise typer.Exit(3)
    except RuntimeError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(4)


def chatops_pending_impl(kinds: list[str] | None, json_out: bool) -> None:
    from sibyl.chat_ops.actions import VALID_KINDS, ChatActions

    selected = list(kinds) if kinds else sorted(VALID_KINDS)
    for k in selected:
        if k not in VALID_KINDS:
            console.print(f"[red]invalid kind: {k}[/]")
            raise typer.Exit(2)
    actions = ChatActions().pending(kinds=selected)
    if json_out:
        rows = []
        for a in actions:
            d = asdict(a)
            for k in ("requested_at", "expires_at", "resolved_at", "consumed_at"):
                if d.get(k) is not None:
                    d[k] = d[k].isoformat()
            rows.append(d)
        print(json.dumps(rows, default=str))
        return
    if not actions:
        console.print("[yellow]no pending chat-actions[/]")
        return
    table = Table(title=f"Pending chat-actions ({len(actions)})")
    table.add_column("ID", justify="right")
    table.add_column("Kind")
    table.add_column("Session")
    table.add_column("Expires")
    table.add_column("Payload")
    for a in actions:
        table.add_row(
            str(a.action_id),
            a.kind,
            (a.session_id or "-")[:20],
            a.expires_at.strftime("%H:%M:%S"),
            json.dumps(a.payload)[:60],
        )
    console.print(table)


def chatops_list_impl(
    session_id: str | None,
    kind: str | None,
    limit: int,
    json_out: bool,
) -> None:
    from sibyl.chat_ops.actions import VALID_KINDS, ChatActions

    if kind is not None and kind not in VALID_KINDS:
        console.print(f"[red]invalid kind: {kind}[/]")
        raise typer.Exit(2)
    actions = ChatActions().list_recent(session_id=session_id, kind=kind, limit=limit)
    if json_out:
        rows = []
        for a in actions:
            d = asdict(a)
            for k in ("requested_at", "expires_at", "resolved_at", "consumed_at"):
                if d.get(k) is not None:
                    d[k] = d[k].isoformat()
            rows.append(d)
        print(json.dumps(rows, default=str))
        return
    if not actions:
        console.print("[yellow]no chat-actions match filters[/]")
        return
    table = Table(title=f"Recent chat-actions ({len(actions)})")
    table.add_column("ID", justify="right")
    table.add_column("Kind")
    table.add_column("Status", style="bold")
    table.add_column("Requested")
    table.add_column("Resolved By")
    for a in actions:
        table.add_row(
            str(a.action_id),
            a.kind,
            a.status,
            a.requested_at.strftime("%Y-%m-%d %H:%M"),
            (a.resolved_by or "-")[:30],
        )
    console.print(table)


def chatops_expire_impl() -> None:
    from sibyl.chat_ops.actions import ChatActions

    n = ChatActions().expire_pending()
    console.print(f"[green]expired {n} pending action(s)[/]")


def chatops_session_total_impl(session_id: str, kind: str) -> None:
    from sibyl.chat_ops.actions import VALID_KINDS, ChatActions

    if kind not in VALID_KINDS:
        console.print(f"[red]invalid kind: {kind}[/]")
        raise typer.Exit(2)
    total = ChatActions().session_cumulative_notional(session_id, kind=kind)
    console.print(f"[bold]{session_id}[/] cumulative {kind} notional: ${total:,.2f}")
    print(json.dumps({"session_id": session_id, "kind": kind, "total_usd": total}))


def chatops_consume_impl() -> None:
    """Run all consumers (HALT + PROMOTE + PR; GATE/TRADE/DEPRECATE in later PRs)."""
    from sibyl.dispatch.pr_merge_consumer import consume_pending_prs
    from sibyl.research.promote_consumer import consume_pending_promotes
    from sibyl.risk.halt_consumer import consume_pending_halts

    combined = {
        "halt": consume_pending_halts(),
        "promote": consume_pending_promotes(),
        "pr": consume_pending_prs(),
    }
    console.print(f"[green]consumer pass complete[/]: {combined}")
    print(json.dumps(combined))


def risk_halt_impl(reason: str, expires_in_seconds: int) -> None:
    """Producer side: request a HALT with operator confirmation.

    Writes a pending HALT action and prints its id. OpenClaw delivers
    a Telegram message with CONFIRM/DENY; on confirmation, the
    halt-consumer (running every 60s via cron) writes the GLOBAL IPC
    ``/tmp/sibyl-dx/halt.json``, and each OCaml sibyl-dx trader halts on
    its next cycle. No Python trader reads that file: the ``sibyl run``
    books and the copy trader keep trading (``HALT_EFFECT_NOTE``).
    """
    from sibyl.chat_ops.actions import HALT_EFFECT, HALT_EFFECT_NOTE, ChatActions

    if not reason or not reason.strip():
        console.print("[red]--reason is required (audit-trail input)[/]")
        raise typer.Exit(2)
    aid = ChatActions().request(
        "HALT",
        {"reason": reason.strip()},
        expires_in_seconds=expires_in_seconds,
    )
    console.print(
        f"[bold red]HALT requested[/] (action {aid}). "
        f"Confirm via Telegram within {expires_in_seconds}s."
    )
    console.print(
        f"If confirmed: {HALT_EFFECT_NOTE}.", markup=False, highlight=False, soft_wrap=True
    )
    print(
        json.dumps(
            {
                "action_id": aid,
                "kind": "HALT",
                "reason": reason,
                "effect": HALT_EFFECT,
                "note": HALT_EFFECT_NOTE,
            }
        )
    )
