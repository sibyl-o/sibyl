"""Copy trader sub-app command implementations."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

console = Console()


def _shadow_ledger_copy_realized(token_id: str, realized_pnl_cents: int) -> None:
    """Append a copy-trade realized-P&L 'adjustment' to the shadow ledger.

    ADR-013 phase 3 follow-up: the copy-trade paper book runs on the
    ``sibyl copy run`` loop (NOT LiveTrader) and accumulates realized P&L per
    exit into ``paper_copy_trader_state.json`` — the last uninstrumented
    non-LiveTrader money path. Like the equities residual book it has no FIFO
    the canonical tracker can fold (discrete per-exit realized only), so it
    emits an ``adjustment`` event carrying the realized delta. The soak then
    compares Σ adjustments against the book's persisted ``realized_pnl_cents``.

    Gated behind ``SIBYL_PAPER_LEDGER_SHADOW=1``, fail-soft — never affects the
    trading loop.
    """

    if os.environ.get("SIBYL_PAPER_LEDGER_SHADOW") != "1":
        return
    try:
        from datetime import UTC, datetime

        from sibyl.learning.paper_ledger import (
            LedgerEvent,
            append_event,
            idempotency_key,
        )

        occurred = datetime.now(UTC)
        append_event(
            LedgerEvent(
                domain="copy",
                event_type="adjustment",
                contract_id=token_id,
                side="",
                quantity=0,
                price_cents=0,
                realized_pnl_cents=int(realized_pnl_cents),
                occurred_at=occurred,
                idempotency_key=idempotency_key("adjustment", token_id, occurred),
            )
        )
    except Exception:  # noqa: BLE001 — shadow path must never break the copy loop
        import logging

        logging.getLogger("copy_trader").debug("copy shadow-ledger append failed", exc_info=True)


def _restore_copy_realized_cents(state_path: Path) -> int:
    """Read the persisted cumulative realized P&L from the copy-trader state.

    Returns the persisted ``realized_pnl_cents`` (cumulative across restarts) so
    the run loop resumes its running total instead of resetting to 0 each
    session. Fail-soft to 0 on a missing / unreadable / malformed state file
    (fresh start). This keeps the tracker consistent with the append-only
    ``paper_ledger_events`` log the shadow soak folds against.

    Boot-time ledger↔checkpoint reconciliation (2026-07-12): delegated to
    ``paper_ledger.reconcile_realized_checkpoint`` — the shared, gated
    reconcile for every residual (realized-only) book (copy, vrp, mm_*).
    When adoption fires (SIBYL_PAPER_LEDGER_CANONICAL=1), the first
    heartbeat's ``_persist_copy_state`` writes the adopted value back to
    disk, healing the file.
    """
    checkpoint = 0
    try:
        if state_path.is_file():
            checkpoint = int(json.loads(state_path.read_text()).get("realized_pnl_cents") or 0)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    try:
        from sibyl.learning.paper_ledger import reconcile_realized_checkpoint

        # account='paper' matches the producer (_shadow_ledger_copy_realized
        # appends with the default paper account) — the copy book has no live
        # account variant.
        return reconcile_realized_checkpoint("copy", checkpoint, log_name="copy_trader")
    except Exception:  # noqa: BLE001 — reconcile is best-effort; checkpoint is the fallback
        logging.getLogger("copy_trader").warning(
            "copy boot reconcile skipped (ledger unreadable)", exc_info=True
        )
    return checkpoint


#: Seconds between the copy loop's stats heartbeat — the cadence at which open
#: positions are re-marked and the mark table is pruned to the live book.
_STATS_INTERVAL_S = 60.0


def _copy_equity_cents(
    *,
    bankroll_cents: int,
    realized_cents: int,
    positions: dict[str, int],
    entries: dict[str, tuple[int, float, str]],
    marks: dict[str, tuple[int, int]],
) -> int:
    """The copy book's equity right now: bankroll + realized + the open book marked.

    Module level and pure so the arithmetic can be driven directly. It is the
    number handed to :meth:`RiskManager.update_equity`, which is where the kill
    switch's daily-loss and drawdown conditions are evaluated — so an error here
    is an error in whether Layer 1 can trip at all.

    ``positions`` is read at call time, which is what keeps a just-closed
    position out of the sum. The first version of this fix added the open book
    from a cell refreshed only on the 60s heartbeat, so at the per-exit sync a
    closed position was counted twice — once inside ``realized_cents`` and again
    as a stale mark. After a winning exit that OVERSTATES equity and delays a
    real trip, the fail-open direction. The exit path pops the token before
    persisting, so reading the live dict excludes it.

    Reading the live dict is necessary and NOT sufficient. Marks are sticky — a
    held token keeps its last quote across cycles that do not re-quote it — and
    the table is keyed by token id, so a token that is exited and later
    RE-ENTERED would otherwise be marked against its previous life's quote. Two
    mechanisms close that, one of them load-bearing:

    * the caller pops the mark on the exit path, with the position it belonged
      to, so a re-entered token starts with no mark at all. This is the one that
      covers a re-entry at the SAME integer cent. It covers every close because
      that block holds the only statement that REMOVES a token from
      ``_positions``, and every write to that dict elsewhere stores a strictly
      positive quantity (the IPC sync writes only ``qty > 0``; both fill paths
      add a booked size that is refused when it is not positive) — so a token
      cannot leave the open book by being zeroed instead of popped. There is no
      ``del``, ``clear`` or ``update`` on it anywhere.
    * each mark is stored as ``(entry_cents_when_marked, mark_cents)`` and used
      only while the recorded basis still matches the position's current entry,
      which catches any mark that outlives its basis without an exit — an entry
      rewritten under a still-open position, which the executor's
      ``already_positioned`` filter makes unreachable today but does not make
      impossible.

    A token with no entry, no mark, or a mark on a superseded basis contributes
    nothing. That fallback is NOT unconditionally conservative, and calling it
    so would be wrong in the direction that matters: reading an unquoted leg as
    flat overstates equity whenever the leg is under water, which is the
    fail-open direction for a daily-loss or drawdown trip. It understates on a
    leg in profit.

    Nor is it bounded in time, and which of the two stale readings a leg gets
    depends on whether it was ever quoted. The refresh only re-quotes a held
    token that appears in THAT heartbeat's ``raw_signals`` while the IPC file
    exists, so a token whose leader has left the feed is never re-quoted: one
    that HAS been quoted keeps its last mark indefinitely (marks are sticky, and
    the prune only drops marks for tokens no longer in the open book), and one
    that never has stays on the flat entry fallback indefinitely. Neither is
    bounded by the 60s cadence. This is a limitation of the mark source, not
    something this function can fix — it is recorded here because both readings
    sit on the equity path that decides whether Layer 1 can trip.

    A mark is always a price somebody published for that position, never a
    blend of a quote with our own basis: a two-sided snapshot gives the mid, and
    a one-sided one gives the side the leg would close against — a long sells
    into the bid, a short buys at the ask.

    Quantities at or below zero are skipped; open size is a positive unit count
    on this path and direction is carried by the ``"BUY"``/``"SELL"`` leg in
    ``entries``, never by a negative quantity.
    """
    total = bankroll_cents + realized_cents
    for token_id, quantity in positions.items():
        if quantity <= 0:
            continue
        entry = entries.get(token_id)
        if entry is None:
            continue
        entry_cents, _, side_str = entry
        marked = marks.get(token_id)
        mark_cents = marked[1] if marked is not None and marked[0] == entry_cents else entry_cents
        delta = mark_cents - entry_cents if side_str == "BUY" else entry_cents - mark_cents
        total += delta * quantity
    return total


def _write_copy_state(
    state_path: Path,
    *,
    bankroll_cents: int,
    realized_cents: int,
    unrealized_cents: int,
    orders_placed: int,
    winning_trades: int,
    closed_trades: int,
    positions: dict[str, int],
    kill_switch_active: bool,
) -> None:
    """Persist the copy-trader checkpoint. Fail-soft — never raises into the loop.

    ``realized_pnl_cents`` is the load-bearing field restored by
    :func:`_restore_copy_realized_cents` on the next boot. It MUST be flushed on
    every exit and on shutdown — not only on the 60s stats heartbeat — or an
    exit landing between the heartbeat and a SIGTERM is dropped from the
    checkpoint while it survives in the append-only ``paper_ledger_events`` log,
    a monotonic realized-PnL drift (ledger > checkpoint) the ADR-013 soak flags.
    """
    from datetime import UTC, datetime

    # Same-dir temp → Path.replace is atomic (not cross-device). Atomicity
    # prevents CORRUPTION, not power-loss durability (no fsync) — a boot-time
    # ledger→checkpoint reconciliation is the deferred full fix.
    tmp_path = state_path.parent / (state_path.name + ".tmp")
    try:
        state = {
            "initial_equity_cents": bankroll_cents,
            "realized_pnl_cents": realized_cents,
            "unrealized_pnl_cents": unrealized_cents,
            "trade_count": orders_placed,
            "winning_trades": winning_trades,
            "closed_trades": closed_trades,
            "positions": {t: q for t, q in positions.items() if q > 0},
            "start_time": datetime.now(UTC).isoformat(),
            "kill_switch_active": kill_switch_active,
        }
        state_path.parent.mkdir(parents=True, exist_ok=True)
        # Torn write here would corrupt the checkpoint; since
        # _restore_copy_realized_cents fail-softs to 0, a corrupt file would WIPE
        # realized on next boot — worse than the drift. Per-exit writes make a
        # torn write likelier, so write-then-atomically-replace.
        tmp_path.write_text(json.dumps(state, indent=2))
        tmp_path.replace(state_path)
    except Exception:
        # Fail-soft (never raise into the copy loop) but NOT silent — a lost
        # durable write is the exact failure that produced the original drift, so
        # it must be observable. Best-effort tidy the temp file on failure.
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        import logging

        logging.getLogger("copy_trader").warning(
            "copy checkpoint write failed: %s", state_path, exc_info=True
        )


def copy_profile_impl(top_n: int, max_trades: int, output: str) -> None:
    import asyncio as _asyncio

    from sibyl.domains.crypto.polymarket_wallet_monitor import (
        PolymarketWalletMonitor,
        WalletMonitorConfig,
    )
    from sibyl.execution.wallet_profiler import WalletProfileConfig, WalletProfiler

    async def _run() -> None:
        console.print(f"[bold green]Sibyl Copy Profile[/] -- Profiling top {top_n} wallets")
        monitor = PolymarketWalletMonitor(config=WalletMonitorConfig(track_top_n=top_n))
        n = await monitor.refresh_leaderboard()
        wallets = list(monitor.leaders.keys())
        console.print(f"  Leaderboard: {n} leaders loaded, profiling {len(wallets)}")

        profiler = WalletProfiler(
            config=WalletProfileConfig(max_trades_per_wallet=max_trades, data_path=Path(output)),
        )
        try:
            from rich.progress import Progress

            with Progress(console=console) as progress:
                task = progress.add_task("Profiling wallets...", total=len(wallets))
                profiles = {}
                for w in wallets:
                    p = await profiler.profile_wallet(w)
                    if p is not None:
                        profiles[w] = p
                    progress.advance(task)
            profiler.save(profiles)
            console.print(f"\n[green]Profiled {len(profiles)} wallets -> {output}[/]")

            table = Table(title="Top 10 Profiled Wallets (by win rate)")
            table.add_column("Wallet", style="dim", width=12)
            table.add_column("Trades", justify="right")
            table.add_column("Win Rate", justify="right")
            table.add_column("Freq/day", justify="right")
            table.add_column("Avg Size", justify="right")
            table.add_column("HHI", justify="right")
            table.add_column("Hold (hrs)", justify="right")

            sorted_p = sorted(profiles.values(), key=lambda p: p.win_rate, reverse=True)
            for p in sorted_p[:10]:
                table.add_row(
                    p.wallet[:12],
                    str(p.total_trades),
                    f"{p.win_rate:.1%}",
                    f"{p.trade_frequency_per_day:.1f}",
                    f"${p.avg_trade_size_usd:,.0f}",
                    f"{p.domain_concentration:.2f}",
                    f"{p.avg_holding_period_hours:.0f}",
                )
            console.print(table)
        finally:
            await profiler.close()

    _asyncio.run(_run())


def copy_clusters_impl(profiles_path: str, n_clusters: int, output: str) -> None:
    from sibyl.execution.wallet_cluster import WalletClusterConfig, WalletClusterer
    from sibyl.execution.wallet_profiler import WalletProfileConfig, WalletProfiler

    console.print("[bold green]Sibyl Copy Clusters[/] -- Clustering wallets")
    profiler = WalletProfiler(config=WalletProfileConfig(data_path=Path(profiles_path)))
    profiles = profiler.load()
    if not profiles:
        console.print(f"[red]No profiles found at {profiles_path}[/]")
        console.print("Run first: sibyl copy profile")
        raise typer.Exit(1)

    console.print(f"  Loaded {len(profiles)} profiles")
    clusterer = WalletClusterer(
        config=WalletClusterConfig(n_clusters=n_clusters, data_path=Path(output))
    )
    results, centroids = clusterer.fit(profiles)
    clusterer.save(results, centroids)

    console.print(f"\n[green]{len(results)} wallets -> {len(centroids)} clusters -> {output}[/]")

    table = Table(title="Cluster Summary")
    table.add_column("Cluster", justify="right")
    table.add_column("Members", justify="right")
    table.add_column("Win Rate", justify="right")
    table.add_column("Trade Size", justify="right")
    table.add_column("Freq/day", justify="right")
    table.add_column("HHI", justify="right")
    table.add_column("Hold (hrs)", justify="right")

    for c in sorted(centroids, key=lambda x: x.n_members, reverse=True):
        table.add_row(
            str(c.cluster_id),
            str(c.n_members),
            f"{c.centroid.get('win_rate', 0):.1%}",
            f"${c.centroid.get('avg_trade_size_usd', 0):,.0f}",
            f"{c.centroid.get('trade_frequency_per_day', 0):.1f}",
            f"{c.centroid.get('domain_concentration', 0):.2f}",
            f"{c.centroid.get('avg_holding_period_hours', 0):.0f}",
        )
    console.print(table)


def copy_monitor_impl(top_n: int, poll: float, ipc_dir: str) -> None:
    import asyncio as _asyncio

    from sibyl.domains.crypto.polymarket_wallet_monitor import (
        PolymarketWalletMonitor,
        WalletMonitorConfig,
    )

    cfg = WalletMonitorConfig(track_top_n=top_n, poll_interval_s=poll, ipc_dir=ipc_dir)
    mon = PolymarketWalletMonitor(config=cfg)
    console.print(f"[green]Starting copy trader monitor[/] -- tracking top {top_n}")
    try:
        _asyncio.run(mon.run())
    except KeyboardInterrupt:
        console.print("[yellow]Monitor stopped.[/]")


def copy_leaders_impl(top_n: int) -> None:
    import asyncio as _asyncio

    from sibyl.domains.crypto.polymarket_wallet_monitor import (
        PolymarketWalletMonitor,
        WalletMonitorConfig,
    )

    async def _fetch() -> PolymarketWalletMonitor:
        cfg = WalletMonitorConfig(track_top_n=top_n)
        mon = PolymarketWalletMonitor(config=cfg)
        await mon.refresh_leaderboard()
        return mon

    mon = _asyncio.run(_fetch())

    tbl = Table(title=f"Top {len(mon.leaders)} Polymarket Leaders")
    tbl.add_column("Rank", justify="right")
    tbl.add_column("Name")
    tbl.add_column("PnL", justify="right")
    tbl.add_column("ROI", justify="right")
    tbl.add_column("Bucket")
    tbl.add_column("Wallet")

    for profile in sorted(mon.leaders.values(), key=lambda p: p.rank):
        tbl.add_row(
            str(profile.rank),
            profile.name,
            f"${profile.pnl:,.0f}",
            f"{profile.roi:.1%}",
            profile.bucket,
            profile.wallet[:10] + "...",
        )
    console.print(tbl)


def copy_signals_impl(ipc_dir: str) -> None:
    ipc_path = Path(ipc_dir) / "leader_signals.json"
    if not ipc_path.exists():
        console.print("[yellow]No leader signals file found.[/]")
        raise typer.Exit(0)

    data = json.loads(ipc_path.read_text())
    sigs = data.get("signals", [])
    exits = data.get("exits", [])

    console.print(
        f"[bold]Cycle {data.get('scan_cycle', '?')}[/] -- "
        f"{data.get('leaders_tracked', '?')} tracked, "
        f"{data.get('leaders_active', '?')} active"
    )

    if sigs:
        tbl = Table(title=f"{len(sigs)} Leader Signals")
        tbl.add_column("Leader")
        tbl.add_column("Bucket")
        tbl.add_column("Side")
        tbl.add_column("Price", justify="right")
        tbl.add_column("Conv", justify="right")
        tbl.add_column("Market")
        for s in sigs:
            tbl.add_row(
                s.get("leader_name", "?"),
                s.get("leader_bucket", "?"),
                s.get("side", "?"),
                f"{s.get('leader_price_cents', 0)}c",
                str(s.get("convergence_count", 0)),
                s.get("market_title", "")[:50],
            )
        console.print(tbl)
    else:
        console.print("[dim]No entry signals.[/]")

    if exits:
        tbl2 = Table(title=f"{len(exits)} Leader Exits")
        tbl2.add_column("Leader")
        tbl2.add_column("Side")
        tbl2.add_column("Price", justify="right")
        tbl2.add_column("Conv Exit", justify="right")
        tbl2.add_column("Token")
        for e in exits:
            tbl2.add_row(
                e.get("leader_name", "?"),
                e.get("exit_side", "?"),
                f"{e.get('exit_price_cents', 0)}c",
                str(e.get("convergence_exit_count", 0)),
                e.get("token_id", "")[:20],
            )
        console.print(tbl2)


def copy_run_impl(
    config: str,
    bankroll: int,
    kelly_cap: float,
    min_convergence: int,
    top_n: int,
    poll: float,
    ipc_dir: str,
    live: bool,
) -> None:
    """Run copy trader: full implementation delegated from __init__.py."""
    import asyncio as _asyncio
    import signal as _signal

    from sibyl.domains.crypto.polymarket_wallet_monitor import (
        PolymarketWalletMonitor,
        WalletMonitorConfig,
    )
    from sibyl.execution.copy_trade_executor import CopyExecutorConfig, CopyTradeExecutor
    from sibyl.execution.leader_scorer import LeaderScorer

    exec_kwargs: dict[str, Any] = {
        "bankroll_cents": bankroll,
        "kelly_fraction_cap": kelly_cap,
        "min_convergence": min_convergence,
        "ipc_dir": ipc_dir,
        "dry_run": not live,
        "enable_jitter": True,
        "enable_bayesian_scaling": True,
        "enable_adversarial_checks": True,
    }
    mon_kwargs: dict[str, Any] = {"track_top_n": top_n, "ipc_dir": ipc_dir}
    if config:
        import tomllib

        with open(config, "rb") as f:
            toml = tomllib.load(f)
        if "executor" in toml:
            exec_kwargs.update(toml["executor"])
        if "monitor" in toml:
            mon_kwargs.update(toml["monitor"])
        if live:
            exec_kwargs["dry_run"] = False

    exec_cfg = CopyExecutorConfig(**exec_kwargs)
    mon_cfg = WalletMonitorConfig(**mon_kwargs)

    scorer = LeaderScorer(data_path=Path("data/leader_trades.parquet"))

    # Wire the risk ladder into the copy executor. A construction failure here
    # STOPS the book: it used to be caught by a bare `except Exception`, which
    # printed a yellow warning and handed the executor `risk_check_fn=None` —
    # and `RiskManager(config=risk_cfg)` raised `TypeError` on every single
    # start, because `bankroll_cents` is a required positional. Measured on gmk
    # 2026-09-11 11:03:05, `sibyl-paper-copy-trader.service`:
    #   WARN: risk pipeline not wired (TypeError: RiskManager.__init__()
    #   missing 1 required positional argument: 'bankroll_cents')
    # so the book had run with NO ladder at all — issue #2167. The warning was
    # the whole safety mechanism and nothing read it. There is no `try` now: if
    # the ladder cannot be built the process dies and systemd's restart limit
    # makes the unit `failed`, which is visible. A risk pipeline that fails to
    # build must stop the book, not warn and continue.
    #
    # What this ladder actually enforces for THIS book — stated because the
    # replaced banner said "layers 2-6 enforced" and three of those five layers
    # have no input on this path:
    #   L1 kill switch    PARTLY REAL — daily loss and drawdown only. Both are
    #                     evaluated inside `update_equity`, which `_sync_risk_equity()`
    #                     below calls on every exit and every 60s heartbeat;
    #                     without that producer the equity never moves and
    #                     neither can trip. The switch's THIRD condition,
    #                     consecutive errors, has no producer here — nothing on
    #                     this path calls `record_error` (`rg -n record_error
    #                     src/sibyl/cli/copy_cli.py src/sibyl/execution/copy_trade_executor.py`
    #                     is empty) — so `max_consecutive_errors` is configured
    #                     and unfed. The latch is also in-process only: it is not
    #                     checkpointed and a restart clears it.
    #   L2 position limits REAL — per-contract size and total exposure, evaluated
    #                     against the executor's live book (passed in). Measured
    #                     on the production config (bankroll 10_000c): a 10-lot
    #                     at 50c passes on an empty book and is BLOCKED, not
    #                     scaled, at the 5_000c exposure ceiling. Correlation is
    #                     configured but cannot bind here: every `Position` this
    #                     book holds is tagged `domain="copy"` while each signal
    #                     carries the Polymarket title classifier's domain.
    #   L3 liquidity      INERT — the copy path has no order book to hand it, and
    #                     `LiquidityGate.check` returns
    #                     `LiquidityCheckResult(approved=True, reason="no_orderbook")`
    #                     when `orderbook is None`.
    #   L4 feature health INERT by opt-out — no feature groups are configured
    #                     because this book has no feature pipeline (leader-driven
    #                     signals, not model scores).
    #   L5 CVaR / L6 drift INERT — both gates are `None`, and each layer is
    #                     guarded by `and self._<gate> is not None`.
    # `enforce_*` stay True: setting one False trips RiskManager's own
    # SIBYL_RISK_OVERRIDE refusal, which is the correct fail-closed behaviour.
    #
    # Thresholds come from `load_config(None)` — the system/user/project cascade,
    # NOT the `--config` TOML this book is started with. That TOML declares no
    # `[risk]` section (only `[executor]` and `[monitor]`), so nothing is being
    # dropped today; routing it through `load_config` would only collide its
    # `[monitor]` table with an unrelated schema and log "unknown keys ignored".
    # Said here so the next reader does not assume the book's own file tunes the
    # ladder: adding a `[risk]` section to it would silently do nothing.
    from sibyl.config.loader import load_config
    from sibyl.markets.base import Position, Side
    from sibyl.risk.kill_switch import KillSwitchConfig
    from sibyl.risk.position_limits import LimitConfig
    from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
    from sibyl.trading.signal import Signal

    risk_cfg = load_config(None).risk  # walks the standard cascade
    # `RiskConfig` is NOT duck-compatible with `RiskManagerConfig`, whatever the
    # comment deleted here claimed: passing it through raises
    # `AttributeError: 'RiskConfig' object has no attribute 'health_config'`
    # the first time a layer is built. The sub-configs have to be mapped by hand,
    # the same way `cli/factory.py` does it for the paper/live books.
    rm_config = RiskManagerConfig(
        limit_config=LimitConfig(
            max_exposure_pct=risk_cfg.max_total_exposure_pct,
            max_correlation_pct=risk_cfg.max_correlation_pct,
        ),
        kill_switch_config=KillSwitchConfig(
            max_daily_loss_pct=risk_cfg.max_daily_loss_pct,
            max_drawdown_pct=risk_cfg.max_drawdown_pct,
            max_consecutive_errors=risk_cfg.max_consecutive_errors,
        ),
    )
    # `domain="copy"` is this book's own recorded identity — it is what
    # `_shadow_ledger_copy_realized` writes into `paper_ledger_events` and what
    # `reconcile_realized_checkpoint` reads back — so a kill-switch trip is
    # attributed to the copy book and not to somebody else's domain dashboard.
    # `"copy"` is deliberately NOT in `_DOMAIN_BASIS`: that table is pinned to an
    # exact literal, and `paper_killswitch_daily_reset.DOMAINS` is pinned equal to
    # its key set, so adding a key would also enlist this book in a recovery job
    # that looks for `data/paper_copy_state.json` — a file this book never writes.
    # The calendar is therefore DECLARED instead, which is the documented way in
    # and what the OCaml dx books already do: Polymarket is an on-chain venue that
    # never closes, so its daily-loss budget rolls on the venue's own UTC day.
    # Declared, not inherited — drop `day_basis` and `domain="copy"` raises rather
    # than defaulting, which is the direction we want that mistake to fail.
    #
    # Bankroll is `exec_cfg.bankroll_cents`, i.e. AFTER the TOML merge, not the
    # `bankroll` CLI default — the position limiter has to size off the same
    # number the executor Kelly-sizes off, or the two disagree silently whenever
    # `[executor] bankroll_cents` is set.
    risk_manager = RiskManager(
        bankroll_cents=exec_cfg.bankroll_cents,
        config=rm_config,
        domain="copy",
        day_basis="VENUE_UTC",
    )

    def _open_positions() -> list[Position]:
        """The executor's live book, as the ladder's `Position` type.

        Layer 2's exposure and correlation checks are computed over the
        portfolio they are handed. Handing them nothing (the old adapter passed
        no positions) leaves only the per-contract size limit doing any work,
        so the aggregate limits this issue is about were decorative even in the
        counterfactual where the constructor had worked.
        """
        out: list[Position] = []
        for token_id, qty in executor._positions.items():
            if qty <= 0:
                continue
            entry = executor._position_entries.get(token_id)
            if entry is None:
                continue
            entry_price, _, side = entry
            out.append(
                Position(
                    contract_id=token_id,
                    side=Side.YES if side == "BUY" else Side.SELL,
                    quantity=int(qty),
                    avg_entry_cents=int(entry_price),
                    domain="copy",
                    asset_class="prediction_market",
                )
            )
        return out

    def _adapt(d: dict) -> tuple[bool, str]:
        """Dict-shaped copy signal -> `Signal` -> ladder verdict."""
        s = Signal(
            contract_id=d["contract_id"],
            side=Side.YES if d["side"] == "BUY" else Side.SELL,
            quantity=int(d["quantity"]),
            price_cents=int(d["price_cents"]),
            edge_cents=0,  # leader-driven, no model edge in cents
            model_prob=float(d.get("model_prob", 0.5)),
            confidence=float(d.get("model_prob", 0.5)),
            strategy=str(d.get("strategy", "copy_trader")),
            domain=str(d.get("domain", "general")),
        )
        r = risk_manager.check_signal(s, positions=_open_positions())
        if not r.approved:
            return (False, r.reason or "blocked")
        # `risk_check_fn` returns `(bool, str)` and has no way to say "reduce
        # to N", while the ladder can reduce quantity in place and the executor
        # books its OWN `quantity` after this returns. Approving a reduction
        # would therefore book the full size the ladder just refused —
        # fail-open. Block instead.
        #
        # Liveness cost, measured rather than assumed: on the production config
        # the only layer that could reduce here is L2 (L3 is inert, so its
        # scaling never fires), and L2 BLOCKS at the exposure ceiling instead of
        # scaling — a 10-lot at 50c against a 10_000c bankroll passes unreduced
        # on an empty book and is refused outright at 5_000c held. So this branch
        # is a backstop for paths that do scale, not the thing that gates the
        # book's normal flow.
        if r.signal.quantity < s.quantity:
            return (
                False,
                f"risk ladder reduced {s.quantity}->{r.signal.quantity} "
                f"({r.layer or 'unknown layer'}); the copy path cannot resize, blocking",
            )
        return (True, r.reason or "approved")

    # `_open_positions` reads `executor`, which is bound on the next statement.
    # Python resolves a closed-over name at CALL time, and `CopyTradeExecutor`
    # never invokes `risk_check_fn` from its constructor, so the order is safe —
    # and it beats reaching into `executor._risk_check_fn` after the fact.
    executor = CopyTradeExecutor(
        config=exec_cfg,
        scorer=scorer,
        risk_check_fn=_adapt,
    )
    console.print(
        "[dim]Risk ladder wired: L1 kill switch + L2 position limits enforced; "
        "L3/L5/L6 inert (no order book, no CVaR/drift gate), "
        "L4 opted out (no feature groups)[/]"
    )
    mon = PolymarketWalletMonitor(config=mon_cfg)

    mode_str = "[red]LIVE[/]" if live else "[green]DRY RUN[/]"
    console.print(
        f"[bold]Copy trader {mode_str}[/] -- "
        f"bankroll={bankroll}c, kelly={kelly_cap}, "
        f"convergence>={min_convergence}, top-{top_n}"
    )

    async def _run() -> None:
        import structlog

        log = structlog.get_logger("copy_trader")
        shutdown = _asyncio.Event()
        # Restore cumulative realized from the persisted state so it survives
        # restarts and stays consistent with the append-only paper_ledger_events
        # log (ADR-013 fold). Previously this started at 0 every session and the
        # per-cycle persist overwrote the prior total — so realized silently reset
        # to $0 on each restart and the shadow soak flagged a fold-vs-tracker
        # drift forever (the events accumulate, the tracker didn't).
        _copy_state_path = Path("/opt/sibyl/shared/state") / "paper_copy_trader_state.json"
        paper_realized_cents: list[int] = [_restore_copy_realized_cents(_copy_state_path)]
        paper_trades: list[int] = [0]
        paper_wins: list[int] = [0]

        # Latest mid per held token as `(entry_cents_when_marked, mark_cents)`,
        # refreshed on the 60s heartbeat — NOT every executor cycle. It exists so
        # the equity handed to the kill switch and the unrealized written to the
        # checkpoint are computed by ONE function instead of two copies of the
        # same loop. Marks are sticky between refreshes, which is a deliberate
        # difference from the loop this replaced: that one recomputed from the
        # current `raw_signals` and silently fell back to "flat" for any held
        # token this cycle did not quote. Carrying the last quote forward is the
        # better estimate. Two things keep a sticky mark honest across a
        # re-entry: the exit path pops the token's mark, and the mark carries
        # the basis it was taken on so one that outlives its basis is ignored.
        last_marks: dict[str, tuple[int, int]] = {}

        def _equity_now() -> int:
            """The book's equity at this instant, via the module-level function."""
            return _copy_equity_cents(
                bankroll_cents=exec_cfg.bankroll_cents,
                realized_cents=paper_realized_cents[0],
                positions=executor._positions,
                entries=executor._position_entries,
                marks=last_marks,
            )

        def _unrealized_now() -> int:
            """Just the open-book mark, for the stats line and the checkpoint."""
            return _equity_now() - exec_cfg.bankroll_cents - paper_realized_cents[0]

        def _sync_risk_equity() -> None:
            """Feed the book's current equity to the kill switch (Layer 1).

            Layer 1 itself only reads ``is_triggered``; the daily-loss and
            drawdown conditions are evaluated inside ``update_equity``, whose
            only other callers in this tree are ``execution/live_trader.py`` and
            ``backtesting/walk_forward_live.py``. The copy loop is neither, so
            without this call the switch's equity would sit at its construction
            value forever and neither condition could ever fire.

            Equity is on the basis the switch was seated on: the post-TOML
            bankroll it was constructed with, plus cumulative realized, plus the
            open book marked right now.
            """
            event = risk_manager.update_equity(
                current_equity_cents=_equity_now(),
                positions_open=executor.active_position_count,
            )
            if event is not None:
                # Not a halt at this instant: the switch has LATCHED, and Layer 1
                # turns that into a block on the next and every later signal.
                log.error(
                    "KILL SWITCH LATCHED — every later copy signal will be blocked at Layer 1",
                    reason=event.reason,
                    trigger_value=event.trigger_value,
                    threshold=event.threshold,
                )

        def _persist_copy_state() -> None:
            """Flush the checkpoint, then re-mark the kill switch's equity.

            Called on the 60s heartbeat, after EVERY exit, and on shutdown, so
            realized_pnl_cents can never drift below the append-only ledger when
            a SIGTERM lands between heartbeats (see ``_write_copy_state``).

            The equity sync rides the same three moments deliberately: one
            wiring site cannot drift from the checkpoint the way two would, and
            it runs AFTER the durable write so a fault in the risk layer can
            never cost an already-earned checkpoint.

            What catches a raise from the sync differs by call site, and the
            three are not alike: the per-exit and 60s-heartbeat calls sit inside
            the executor cycle's ``except Exception: log.exception("Executor
            cycle failed")``, so a fault there is logged and the loop continues;
            the shutdown call sits in a bare ``finally`` with NO handler, so a
            fault there propagates out of ``copy_run_impl`` and the process
            exits non-zero.

            How long a swallowed raise blinds Layer 1 is measured in PERSIST
            CALLS, not in loop cycles, and the two are not the same unit: the
            loop iterates every ``poll`` seconds (5.0 by default) while this
            function runs only on an exit or on the 60s heartbeat. So a single
            swallowed raise leaves ``update_equity`` uncalled until the next
            persist attempt that gets through — the next exit, else the next
            heartbeat, so up to ``_STATS_INTERVAL_S`` and not one cycle. An
            earlier version of this docstring said "one cycle stale", and the
            version written to correct THAT said "one cycle" too; both
            understated the window by the ratio of the two cadences.

            A fault that repeats is not bounded by either cadence. It raises on
            every later persist attempt while its source lasts, each one is
            swallowed by the same handler, and for that whole period neither
            daily loss nor drawdown can trip — a fail-open behind a repeating
            log line rather than a stale reading. How long "while its source
            lasts" is depends on the source: a malformed row in the open book
            clears if that position exits, and does not if the exit path cannot
            read it either, in which case it lasts as long as the process does.

            The raise does not have to come from the sync. ``_write_copy_state``
            runs FIRST in this function, so a fault in the durable write — not
            only one in ``_copy_equity_cents`` — skips ``_sync_risk_equity()``
            for that attempt and blinds Layer 1 exactly the same way. Nothing
            here recovers on its own; the only bound is an operator reading the
            repeated ``Executor cycle failed``, which is the same channel
            #2167 was about, so it is recorded rather than implied to be safe.

            A trip is not a raise. ``update_equity`` returns an event and latches
            ``is_triggered``; Layer 1 turns that into a block on every later
            signal. The latch is in-process only — it is not in the checkpoint
            (``kill_switch_active`` there is the executor's own separate cutout,
            ``executor.stats``) and nothing restores it, so a restart clears it.
            """
            st = executor.stats
            _write_copy_state(
                _copy_state_path,
                # The POST-TOML bankroll, the same one Layer 1 is seated on and
                # the executor Kelly-sizes off. It was the raw CLI argument
                # until now, so a `[executor] bankroll_cents` override made the
                # checkpoint describe a different book from the kill switch —
                # same realized and unrealized, a different initial equity.
                bankroll_cents=exec_cfg.bankroll_cents,
                realized_cents=paper_realized_cents[0],
                # Marked at call time by `_copy_equity_cents`, which reads the
                # live book. An earlier version of this fix cached the open-book
                # mark on the 60s heartbeat and read the cache here; after an
                # exit that cache still carried the closed position, so the
                # checkpoint and the kill switch disagreed about the same
                # instant. The cache is gone — this is the same function Layer 1
                # is fed, so the two cannot drift.
                unrealized_cents=_unrealized_now(),
                orders_placed=st["orders_placed"],
                winning_trades=paper_wins[0],
                closed_trades=paper_trades[0],
                positions=executor._positions,
                kill_switch_active=st["kill_switch_active"],
            )
            _sync_risk_equity()

        def _handle_signal(*_: Any) -> None:
            log.info("Shutdown signal received")
            shutdown.set()

        loop = _asyncio.get_running_loop()
        for sig in (_signal.SIGTERM, _signal.SIGINT):
            loop.add_signal_handler(sig, _handle_signal)

        # Module-level so a test can drive more than one heartbeat: the mark
        # table's pruning is only observable across two of them.
        stats_interval = _STATS_INTERVAL_S
        # Negative, not 0.0, so the first cycle heartbeats as soon as the clock
        # has advanced at all, rather than once uptime passes 60s. The gate is
        # `_time.monotonic() - last_stats > stats_interval`, and `monotonic()` is
        # time since boot on both Linux and macOS — with 0.0 here, a process
        # started within 60s of boot (a fresh CI runner, a container with a
        # virtualised CLOCK_MONOTONIC) waits out the difference before its first
        # heartbeat, and the first `update_equity` rides that heartbeat. The
        # kill switch would sit on its construction equity until then.
        last_stats = -_STATS_INTERVAL_S
        import time as _time

        async def _monitor_task() -> None:
            while not shutdown.is_set():
                try:
                    await mon.run_once()
                except Exception:
                    log.exception("Monitor cycle failed")
                try:
                    await _asyncio.wait_for(
                        shutdown.wait(), timeout=mon_cfg.priority_poll_interval_s
                    )
                    return
                except TimeoutError:
                    pass

        async def _executor_task() -> None:
            nonlocal last_stats
            await _asyncio.sleep(mon_cfg.priority_poll_interval_s + 1)
            raw_signals: list = []

            while not shutdown.is_set():
                try:
                    ipc_path = Path(ipc_dir) / "leader_signals.json"
                    if ipc_path.exists():
                        data = json.loads(ipc_path.read_text())
                        raw_signals = data.get("signals", [])

                        if raw_signals:
                            from sibyl.domains.crypto.polymarket_wallet_monitor import LeaderSignal

                            parsed = []
                            for s in raw_signals:
                                try:
                                    parsed.append(
                                        LeaderSignal(
                                            leader_wallet=s["leader_wallet"],
                                            leader_name=s["leader_name"],
                                            leader_rank=s["leader_rank"],
                                            leader_roi=s["leader_roi"],
                                            leader_bucket=s["leader_bucket"],
                                            token_id=s["token_id"],
                                            market_title=s["market_title"],
                                            side=s["side"],
                                            leader_price_cents=s["leader_price_cents"],
                                            leader_size=s["leader_size"],
                                            current_yes_bid=s["current_yes_bid"],
                                            current_yes_ask=s["current_yes_ask"],
                                            leader_confidence=s["leader_confidence"],
                                            convergence_count=s["convergence_count"],
                                            time_to_resolution_hours=s.get(
                                                "time_to_resolution_hours", 480.0
                                            ),
                                            detected_at=s.get("detected_at", ""),
                                            domain=s.get("domain", "general"),
                                            source_exchange=s.get("source_exchange", "polymarket"),
                                        )
                                    )
                                except (KeyError, TypeError):
                                    continue
                            if parsed:
                                fills = await executor.execute_batch(parsed)
                                if fills:
                                    executor.write_fills_ipc(fills)
                                    log.info("Executed %d/%d signals", len(fills), len(parsed))

                    if exec_cfg.enable_exit_management:
                        for token_id in list(executor._positions.keys()):
                            qty = executor._positions.get(token_id, 0)
                            if qty <= 0:
                                continue
                            entry = executor._position_entries.get(token_id)
                            if entry is None:
                                continue
                            entry_price, _, side = entry
                            current = entry_price
                            ttr = 480.0
                            if ipc_path.exists():
                                for s in raw_signals:
                                    if s.get("token_id") == token_id:
                                        current = (
                                            s.get("current_yes_bid", entry_price)
                                            + s.get("current_yes_ask", entry_price)
                                        ) // 2
                                        raw_ttr = s.get("time_to_resolution_hours", 480.0)
                                        if raw_ttr > 0:
                                            ttr = raw_ttr
                                        break
                            exit_info = executor.should_exit_position(token_id, current, ttr)
                            if exit_info:
                                exit_qty = exit_info["quantity"]
                                exit_price = exit_info["exit_price_cents"]
                                if side == "BUY":
                                    pnl = (exit_price - entry_price) * exit_qty
                                else:
                                    pnl = (entry_price - exit_price) * exit_qty
                                paper_realized_cents[0] += pnl
                                paper_trades[0] += 1
                                if pnl > 0:
                                    paper_wins[0] += 1
                                _shadow_ledger_copy_realized(token_id, pnl)
                                log.info(
                                    "EXIT %s: %s qty=%d entry=%dc exit=%dc pnl=%+dc",
                                    exit_info["reason"],
                                    token_id[:10],
                                    exit_qty,
                                    entry_price,
                                    exit_price,
                                    pnl,
                                )
                                executor._positions.pop(token_id, None)
                                executor._position_entries.pop(token_id, None)
                                executor._active_leaders.pop(token_id, None)
                                # Drop the mark with the position it belonged
                                # to, and ONLY this token's mark — every other
                                # open position keeps the quote it was marked
                                # on. The table is keyed by token id and marks
                                # are sticky, so without this the NEXT life of
                                # the same token inherits this one's quote. The
                                # heartbeat prune does not rescue that: it drops
                                # marks for tokens absent from the open book,
                                # and a re-entry puts this token back in it, so
                                # the stale mark survives the prune and is
                                # applied from the re-entry until the next
                                # heartbeat that re-quotes the token — which,
                                # if the leader has left the feed, is never.
                                # The exit checkpoint reads the equity BEFORE
                                # any refresh, so even the short window counts.
                                # The basis pairing does not
                                # cover it either — a re-entry at the SAME
                                # integer cent matches the dead position's
                                # recorded basis. Popping here is what makes it
                                # unrepresentable rather than merely unlikely.
                                # `None` default: a position that was never
                                # quoted has no mark, and an exit must not raise
                                # past the durable flush below.
                                last_marks.pop(token_id, None)
                                # Durably persist realized immediately — the exit
                                # must survive a restart before the next 60s flush,
                                # else the checkpoint drifts below the ledger. A
                                # crash in the tiny window between the ledger append
                                # above and this write loses this flush; the boot
                                # reconcile in _restore_copy_realized_cents detects
                                # the mismatch on the next start (2026-07-12) —
                                # WARNING + keep checkpoint by default, adopt the
                                # ledger's fold under SIBYL_PAPER_LEDGER_CANONICAL=1.
                                _persist_copy_state()

                    now = _time.monotonic()
                    if now - last_stats > stats_interval:
                        last_stats = now
                        st = executor.stats
                        # Refresh the shared mark table, then mark through the
                        # SAME function the kill-switch sync uses. Two copies of
                        # this loop is how the stale-mark defect got in.
                        # Drop marks for anything no longer held first, so the
                        # table stays bounded by the open book rather than by
                        # every token ever traded. "Open book" is `_positions`
                        # with a positive quantity, NOT `_position_entries`:
                        # the live order path writes an entry before it knows
                        # whether the order filled (`_position_entries[...]` is
                        # set unconditionally, `_positions[...]` only when the
                        # status comes back "filled"), so a resting order leaves
                        # an entry with no position behind it. Marking off
                        # entries would take a quote for a position that does
                        # not exist yet, and a later fill at that same entry
                        # price would then satisfy the basis check and apply it.
                        open_book = {t for t, q in executor._positions.items() if q > 0}
                        for gone in set(last_marks) - open_book:
                            last_marks.pop(gone, None)
                        if ipc_path.exists():
                            for s in raw_signals:
                                tid = s.get("token_id")
                                ent = executor._position_entries.get(tid) if tid else None
                                if tid is None or ent is None or tid not in open_book:
                                    continue
                                # Two-sided: the mid. One-sided: the side this
                                # leg would CLOSE against — a long sells into
                                # the bid, a short buys at the ask — which is a
                                # real published price and the one it could
                                # actually realise.
                                #
                                # This used to default each missing side to the
                                # entry price. With both absent that returns the
                                # entry (a flat leg, harmless); with exactly one
                                # absent it blends a published quote with our
                                # own basis, which is a price nobody quoted —
                                # entry 40c, bid 88c, no ask gave a "mark" of
                                # 64c. Simply SKIPPING a one-sided snapshot is
                                # not the fix either: it leaves the previous,
                                # possibly much higher, mark standing exactly
                                # when a book goes one-sided because the market
                                # fell through it, which understates the loss
                                # Layer 1 exists to catch. Marking at the
                                # closable side is honest in both directions.
                                bid = s.get("current_yes_bid")
                                ask = s.get("current_yes_ask")
                                ep = ent[0]
                                if bid is not None and ask is not None:
                                    mark_now: int | None = (int(bid) + int(ask)) // 2
                                elif ent[2] == "BUY":
                                    mark_now = None if bid is None else int(bid)
                                else:
                                    mark_now = None if ask is None else int(ask)
                                if mark_now is None:
                                    continue
                                last_marks[tid] = (ep, mark_now)
                        unrealized = _unrealized_now()
                        total_pnl = paper_realized_cents[0] + unrealized
                        wr = (
                            f"{paper_wins[0] / paper_trades[0] * 100:.0f}%"
                            if paper_trades[0] > 0
                            else "n/a"
                        )
                        log.info(
                            "Stats: pos=%d ord=%d real=%+dc unreal=%+dc net=%+dc trds=%d wins=%s",
                            st["active_positions"],
                            st["orders_placed"],
                            paper_realized_cents[0],
                            unrealized,
                            total_pnl,
                            paper_trades[0],
                            wr,
                        )
                        _persist_copy_state()
                        from datetime import UTC, datetime

                        try:
                            fills_path = Path(ipc_dir) / "copy_fills.json"
                            fills_path.write_text(
                                json.dumps(
                                    {
                                        "fills": [],
                                        "updated_at": datetime.now(UTC).isoformat(),
                                        "positions": {
                                            t: q for t, q in executor._positions.items() if q > 0
                                        },
                                        "orders_placed": st["orders_placed"],
                                        "orders_filled": st.get("orders_filled", 0),
                                    },
                                    indent=2,
                                )
                            )
                        except Exception:
                            pass

                except Exception:
                    log.exception("Executor cycle failed")

                try:
                    await _asyncio.wait_for(shutdown.wait(), timeout=poll)
                    return
                except TimeoutError:
                    pass

        try:
            async with _asyncio.TaskGroup() as tg:
                tg.create_task(_monitor_task())
                tg.create_task(_executor_task())
        finally:
            # Final durable flush — capture any exit that fired after the last
            # 60s heartbeat before SIGTERM tears the process down.
            _persist_copy_state()

        scorer.save()
        log.info("Copy trader stopped. Final stats: %s", executor.stats)

    _asyncio.run(_run())
