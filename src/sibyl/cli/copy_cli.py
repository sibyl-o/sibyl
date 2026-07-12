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
    import os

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

    Boot-time ledger↔checkpoint reconciliation (2026-07-12, panel round): the
    exit path appends the realized adjustment to the ledger BEFORE flushing
    the checkpoint, so a SIGKILL in that window loses the flush while the
    ledger keeps the event — the checkpoint then understates realized forever
    (the +350c copy drift of 2026-07-09..11). Both stores can miss events
    (``append_event`` is fail-soft on PG-down, the flush is lost on SIGKILL),
    so which one wins is an AUTHORITY question, and per ADR-013 checkpoints
    stay canonical until the phase-5 cutover: adoption of the ledger's fold is
    gated behind ``SIBYL_PAPER_LEDGER_CANONICAL=1`` (the same gate as
    ``paper_ledger.reconcile_on_boot``). Un-gated, a mismatch logs a loud
    WARNING and keeps the checkpoint — the soak stays the alarm, nothing is
    silently rewritten. When adoption fires, the first heartbeat's
    ``_persist_copy_state`` writes the adopted value back to disk, healing
    the file. Empty log / PG-down keeps the checkpoint (fail-soft; shadow
    never enabled ⇒ no-op).
    """
    checkpoint = 0
    try:
        if state_path.is_file():
            checkpoint = int(json.loads(state_path.read_text()).get("realized_pnl_cents") or 0)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    try:
        from sibyl.learning.paper_ledger import fold_to_tracker, load_events

        # account='paper' matches the producer (_shadow_ledger_copy_realized
        # appends with the default paper account) — the copy book has no live
        # account variant.
        events = load_events("copy", account="paper")
        if events:
            folded_realized = fold_to_tracker(events, 0).realized_pnl_cents
            if folded_realized != checkpoint:
                if os.environ.get("SIBYL_PAPER_LEDGER_CANONICAL") == "1":
                    logging.getLogger("copy_trader").warning(
                        "copy realized checkpoint %dc != ledger fold %dc over %d "
                        "events — ADOPTING the ledger (SIBYL_PAPER_LEDGER_CANONICAL=1; "
                        "a lost checkpoint flush cannot understate realized anymore)",
                        checkpoint,
                        folded_realized,
                        len(events),
                    )
                    return folded_realized
                logging.getLogger("copy_trader").warning(
                    "copy realized checkpoint %dc != ledger fold %dc over %d events "
                    "— keeping the checkpoint (ledger not canonical; set "
                    "SIBYL_PAPER_LEDGER_CANONICAL=1 to adopt the fold at boot, or "
                    "correct the state file once after verifying the ledger)",
                    checkpoint,
                    folded_realized,
                    len(events),
                )
    except Exception:  # noqa: BLE001 — reconcile is best-effort; checkpoint is the fallback
        logging.getLogger("copy_trader").warning(
            "copy boot reconcile skipped (ledger unreadable)", exc_info=True
        )
    return checkpoint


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

    # Wire the full risk pipeline (Layers 2-6) into the copy executor — the
    # KillSwitch is checked separately at the top of execute_signal. Pre-fix
    # the executor only consulted the kill switch and bypassed PositionLimits/
    # LiquidityGate/FeatureHealth/CVaRGate/DriftGate. Adapter converts the
    # dict-shaped signal-from-copy-executor into the Signal dataclass that
    # RiskManager.check_signal() expects.
    risk_check_fn = None
    try:
        from sibyl.config.loader import load_config
        from sibyl.markets.base import Side
        from sibyl.risk.risk_manager import RiskManager
        from sibyl.trading.signal import Signal

        risk_cfg = load_config(None).risk  # walks the standard cascade
        # config: RiskConfig is duck-compatible with RiskManagerConfig at
        # runtime; bankroll_cents default applied via TOML cascade. mypy
        # can't see this — silence the strict-arg-type check here.
        risk_manager = RiskManager(config=risk_cfg)  # type: ignore[call-arg,arg-type]

        def _adapt(d: dict) -> tuple[bool, str]:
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
            r = risk_manager.check_signal(s)
            return (r.approved, r.reason or "blocked")

        risk_check_fn = _adapt
        console.print("[dim]Risk pipeline wired (layers 2-6 enforced)[/]")
    except Exception as e:
        console.print(
            f"[yellow]WARN: risk pipeline not wired ({type(e).__name__}: {e}); "
            "copy executor will rely on KillSwitch only — NOT recommended for live[/]"
        )

    executor = CopyTradeExecutor(
        config=exec_cfg,
        scorer=scorer,
        risk_check_fn=risk_check_fn,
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
        last_unrealized: list[int] = [0]

        def _persist_copy_state() -> None:
            """Flush the checkpoint from the current in-memory counters.

            Called on the 60s heartbeat, after EVERY exit, and on shutdown, so
            realized_pnl_cents can never drift below the append-only ledger when
            a SIGTERM lands between heartbeats (see ``_write_copy_state``).
            """
            st = executor.stats
            _write_copy_state(
                _copy_state_path,
                bankroll_cents=bankroll,
                realized_cents=paper_realized_cents[0],
                unrealized_cents=last_unrealized[0],
                orders_placed=st["orders_placed"],
                winning_trades=paper_wins[0],
                closed_trades=paper_trades[0],
                positions=executor._positions,
                kill_switch_active=st["kill_switch_active"],
            )

        def _handle_signal(*_: Any) -> None:
            log.info("Shutdown signal received")
            shutdown.set()

        loop = _asyncio.get_running_loop()
        for sig in (_signal.SIGTERM, _signal.SIGINT):
            loop.add_signal_handler(sig, _handle_signal)

        stats_interval = 60.0
        last_stats = 0.0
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
                        unrealized = 0
                        for tid, qty in executor._positions.items():
                            if qty <= 0:
                                continue
                            ent = executor._position_entries.get(tid)
                            if ent is None:
                                continue
                            ep, _, sd = ent
                            cp = ep
                            if ipc_path.exists():
                                for s in raw_signals:
                                    if s.get("token_id") == tid:
                                        cp = (
                                            s.get("current_yes_bid", ep)
                                            + s.get("current_yes_ask", ep)
                                        ) // 2
                                        break
                            if sd == "BUY":
                                unrealized += (cp - ep) * qty
                            else:
                                unrealized += (ep - cp) * qty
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
                        last_unrealized[0] = unrealized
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
