"""Monitor sub-app command implementations."""

from __future__ import annotations

from typing import Any

from rich.console import Console
from rich.table import Table

console = Console()


def _create_monitor_engine(config: str | None) -> Any:
    """Build a PaperMonitorEngine from config."""
    from sibyl.config.loader import load_config
    from sibyl.monitoring.paper_monitor import PaperMonitorEngine

    cfg = load_config(config)
    return PaperMonitorEngine(
        log_dir=cfg.monitoring.log_dir or "logs/trading",
        checkpoint_path=cfg.trader.checkpoint_path or "data/paper_state.json",
        monitor_config=cfg.monitor,
    )


def check_impl(config: str | None, dry_run: bool) -> None:
    """Run one monitor cycle."""
    engine = _create_monitor_engine(config)
    result = engine.run_cycle(dry_run=dry_run)

    if dry_run:
        console.print("[yellow]DRY RUN -- no actions taken[/]")

    r = result.reading
    console.print(f"\n[bold]Monitor Check[/] @ {r.timestamp:%Y-%m-%d %H:%M:%S}")
    table = Table(title="Readings")
    table.add_column("Metric", style="cyan")
    table.add_column("Value")
    table.add_row("Signals", str(r.total_signals))
    table.add_row("Fills", str(r.total_fills))
    table.add_row("Settlements", str(r.total_settlements))
    table.add_row("Win Rate", f"{r.win_rate:.1%}" if r.total_settlements > 0 else "N/A")
    table.add_row("Daily P&L", f"{r.daily_pnl_cents / 100:+.2f}")
    table.add_row("Equity", f"${r.equity_cents / 100:.2f}")
    table.add_row("Drawdown", f"{r.drawdown_pct:.1%}")
    table.add_row("Kill Switch", "[red]ACTIVE[/]" if r.kill_switch_active else "[green]OK[/]")
    table.add_row("Consecutive Losses", str(r.consecutive_losses))
    console.print(table)

    for rule in result.rules:
        if rule.triggered:
            console.print(f"  [red]x[/] {rule.rule_name}: {rule.action} -- {rule.detail}")
        else:
            console.print(f"  [green]v[/] {rule.rule_name}")

    if result.actions_taken:
        console.print(f"\n[bold]Actions:[/] {', '.join(result.actions_taken)}")
    else:
        console.print("\n[dim]No actions taken.[/]")


def status_impl(config: str | None) -> None:
    """Show current overrides and last cycle info."""
    engine = _create_monitor_engine(config)
    state = engine.get_status()

    console.print("[bold]Monitor Status[/]")

    overrides = state.get("overrides", {})
    if overrides:
        table = Table(title="Active Overrides")
        table.add_column("Key", style="cyan")
        table.add_column("Value")
        table.add_column("Reason", style="dim")
        reasons = state.get("reasons", {})
        for k, v in overrides.items():
            table.add_row(k, str(v), reasons.get(k, ""))
        console.print(table)
        console.print(f"  Updated: {state.get('updated_at', 'never')}")
        console.print(f"  Cycle count: {state.get('cycle_count', 0)}")
    else:
        console.print("[dim]No active overrides.[/]")

    last = state.get("last_cycle")
    if last:
        console.print(f"\n[bold]Last Cycle:[/] {last.get('timestamp', '?')}")
        triggered = [r for r in last.get("rules", []) if r.get("triggered")]
        if triggered:
            for r in triggered:
                console.print(f"  {r['rule']}: {r.get('action', '')} -- {r.get('detail', '')}")
        else:
            console.print("  [green]All rules passed[/]")


def reset_impl(config: str | None) -> None:
    """Clear all monitor overrides."""
    engine = _create_monitor_engine(config)
    engine.reset()
    console.print("[green]All overrides cleared.[/]")


def history_impl(config: str | None, last: int) -> None:
    """Show recent monitor experiment log entries."""
    engine = _create_monitor_engine(config)
    entries = engine.get_history(last_n=last)

    if not entries:
        console.print("[dim]No experiment log entries found.[/]")
        return

    console.print(f"[bold]Last {len(entries)} Monitor Cycles[/]\n")
    for entry in entries:
        ts = entry.get("timestamp", "?")
        reading = entry.get("reading", {})
        actions = entry.get("actions_taken", [])
        dry = entry.get("dry_run", False)
        prefix = "[yellow]DRY[/] " if dry else ""

        console.print(
            f"  {prefix}{ts}  "
            f"wins={reading.get('wins', 0)} losses={reading.get('losses', 0)} "
            f"pnl={reading.get('daily_pnl_cents', 0) / 100:+.2f}  "
            f"{'-> ' + ', '.join(actions) if actions else '[dim]no action[/]'}"
        )


def verdict_collect_impl(*, root: str, store_dir: str, dry_run: bool) -> int:
    """One pass of the B-7 research-verdict collector. Returns an exit code.

    The run path for :mod:`sibyl.monitoring.verdict_collector`. CI's wiring
    ratchet caught that module as tested-but-unwired, which was correct: without
    a caller, B-7 is a library nothing runs.

    NOT a detector — plain 0/non-zero semantics, and its unit carries
    ``sibyl: no-exit-contract``. In particular a concurrent run exits **0**: a
    timer firing while a slow tick is still going is routine, and painting that
    red would be the false-alarm shape this whole spec exists to remove.
    """
    import logging as _logging
    from pathlib import Path as _Path

    from sibyl.monitoring.verdict_collector import Collector, CollectorBusy
    from sibyl.monitoring.verdict_transport import TelegramTransport

    log = _logging.getLogger(__name__)

    class _DryRun:
        """Records what WOULD be delivered. The operator needs to see that
        before arming a channel that pages a phone."""

        def send(self, headline: str, body: str) -> bool:  # noqa: ARG002
            print(f"  [dry-run] would deliver: {headline}")
            return False  # not delivered, so not acked — stays pending

    transport = _DryRun() if dry_run else TelegramTransport()
    collector = Collector(root=_Path(root), store_dir=_Path(store_dir), transport=transport)

    try:
        delivered = collector.tick()
    except CollectorBusy:
        print("another collector holds the lock; skipping this tick")
        return 0

    pending = collector.store.pending()
    age = collector.store.oldest_pending_age()
    print(
        f"verdicts recorded={len(collector.store.read_verdicts())} "
        f"delivered={delivered} pending={len(pending)}"
        + (f" oldest_pending={age:.0f}s" if age is not None else "")
    )
    if pending:
        log.warning("%d verdict(s) still undelivered", len(pending))
    return 0


def verdict_shepherd_impl(
    *, root: str, store_dir: str, allowlist: str, general: bool, pending: bool
) -> int:
    """One Verdict Shepherd tick. Returns the CLI's 0/42/1 exit contract
    (design doc §3.6 / the M1 plan's global constraints):

        errors  > 0   -> 1    (breakage outranks detection)
        else `detected` -> 42 (a PR staged, a confirmed page, or a
                                parse-error row written — something needs
                                the operator)
        else          -> 0    (clean, quiet tick)

    An exception `tick` itself does not contain (its own body can still
    raise — see `TestLock::test_the_lock_is_released_when_the_tick_body_raises`
    in `test_verdict_shepherd_tick.py`) is caught HERE and also mapped to `1`;
    the CLI is the outermost boundary, so nothing may escape it uncaught.

    `--allowlist` resolves comma-separated tokens through `PILOT_IDENTITIES`;
    an unresolvable token fails loud (`1`) BEFORE `tick` is even called —
    silently admitting nothing would be worse than refusing to run. `--general`
    passes `allowlist=None` (unrestricted eligibility) instead — Milestone 1
    does not flip this on by default (design §5): the operator must ask for
    it explicitly per invocation.

    `--pending` is read-only: it prints `pending_summary` and exits 0, never
    calling `tick` at all (T11's launch-preflight surface, wired here early
    per the task brief). `pending_summary`'s own docstring states that being
    fail-open is the CALLER's contract, not its own — so this wraps the call
    the same way the tick call below is wrapped: a corrupt ledger prints one
    line and returns `1` rather than an uncaught traceback.

    **`--pending` with no EXPLICIT `--allowlist` reports EVERYTHING (panel
    F8, CN-8 / Ruling 24).** The `--allowlist` default is `""`, which resolves
    to the empty set — fail-closed, and correct for ACTING. Inherited by the
    read-only report it meant `eligible()` excluded every identity, so a bare
    `--pending` printed "no unadjudicated verdicts" on a store holding a live
    A7 TERMINAL row: a preflight that reports nothing pending when something
    IS pending is precisely the #2010 silence class this component exists to
    remove. It also disagreed with its own sibling — `scripts/
    rsi_launch_preflight.py` calls `pending_summary` with the `allowlist=None`
    default. So the report is unfiltered unless the operator NAMES tokens, and
    it prints the acting filter alongside so "shown" and "would be acted on"
    are never confused. An EXPLICIT `--allowlist` still filters the report.
    """
    import subprocess
    from pathlib import Path as _Path

    from sibyl.monitoring.shepherd_store import PILOT_IDENTITIES, Identity
    from sibyl.monitoring.verdict_shepherd import (
        pending_summary,
        tick,
        undelivered_detection,
    )

    store_path = _Path(store_dir)

    resolved: set[Identity] | None
    if general:
        resolved = None
    else:
        resolved = set()
        for tok in (t.strip() for t in allowlist.split(",")):
            if not tok:
                continue
            ident = PILOT_IDENTITIES.get(tok)
            if ident is None:
                print(f"unknown --allowlist identity {tok!r}; known: {sorted(PILOT_IDENTITIES)}")
                return 1
            resolved.add(ident)

    if pending:
        # CN-8: an EXPLICIT `--allowlist` filters the report; the empty
        # default does not (see the docstring). `--general` is already None.
        explicit = bool(allowlist.strip())
        report_allowlist = resolved if explicit else None
        try:
            summary = pending_summary(store_dir=store_path, allowlist=report_allowlist)
        except Exception as exc:  # noqa: BLE001 - the CLI is the outermost boundary
            print(f"pending_summary failed: {type(exc).__name__}: {exc}")
            return 1
        print(summary or "no unadjudicated verdicts")
        if general:
            print("acting filter: none (--general)")
        elif explicit:
            print(f"acting filter: --allowlist {allowlist.strip()} (report filtered to match)")
        else:
            print(
                "acting filter: none set — a tick invoked without --allowlist/--general "
                "would act on NOTHING (report above is unfiltered)"
            )
        return 0

    try:
        stats = tick(
            _Path(root),
            store_path,
            allowlist=resolved,
            run_git=subprocess.run,
            run_gh=subprocess.run,
        )
    except Exception as exc:  # noqa: BLE001 - the CLI is the outermost boundary
        print(f"shepherd tick failed: {type(exc).__name__}: {exc}")
        return 1

    print(
        f"polled_rows={stats.polled_rows} eligible={stats.eligible} prs={stats.prs} "
        f"refreshed={stats.refreshed} pages={stats.pages} repages={stats.repages} "
        f"parse_errors={stats.parse_errors} errors={stats.errors}"
    )
    if undelivered_detection(stats):
        # CN-9: exit 42 is blessed (`SuccessExitStatus=42`), so a detection
        # that delivered NO page leaves every unit green and the operator
        # unaware. The stats line alone reads `prs=1 pages=0 errors=0`, which
        # looks like a healthy staging tick. Say it in words, on stdout, so
        # the journal carries the sentence and not just the arithmetic.
        print("DETECTION NOT DELIVERED: something needs the operator, but no page was sent")

    if stats.errors > 0:
        return 1
    if stats.detected:
        return 42
    return 0
