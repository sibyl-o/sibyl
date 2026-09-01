"""Daily reconciliation runner: per-paper-trader checkpoint vs exchange state.

Iterates a list of (config, exchange) pairs and runs DailyReconciler
for each. Exits non-zero if any reconciliation reports a mismatch — so
systemd flags the run as failed and the dashboard alerts pane surfaces
it. Each per-domain report is written to data/reconciliation/<target>/
<date>.json (multi-domain reports no longer collide).

After all targets are processed, the **escalation check** (A3, v1.0 GA)
reads ``data/reconciliation/<target>/_history.jsonl`` and trips a halt
via :func:`sibyl.monitoring.strategy_kill_switch.halt_file` if the last
N entries are all non-clean (N = ``reconciliation_escalation_threshold``,
default 3). Mirrors the in-process escalation in
``live_trader.py:1422–1457`` so dashboards and the halt-classifier see
the same ``reason="reconciliation_escalation"`` string for both call
sites.

Wired via deploy/systemd/sibyl-daily-reconciler.{service,timer} at
17:00 UTC daily. Add more domains here as they go live.

Usage::

    cd /home/sibyl/sibyl
    set -a && . .env && set +a
    uv run python scripts/daily_reconcile.py [--config CONFIG] [--domain DOMAIN]

With no flags, reconciles the default production-live set
(equities-Alpaca for Festina). With --config + --domain, reconciles
that single (config, domain) pair.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# Default consecutive-failure threshold matching
# `TraderConfig.reconciliation_escalation_threshold` (config/schema.py:752).
# Kept in sync with the in-process escalation in live_trader.py.
DEFAULT_ESCALATION_THRESHOLD = 3


@dataclass(frozen=True)
class ReconcileTarget:
    name: str
    config_path: str
    domain: str


# Default set: production-live paths only. Pure-simulation paper traders
# (where the "exchange" is just a PaperMarketClient) reconcile to themselves
# and don't need a daily check. Add an entry here when a domain goes live.
#
# RETIRED 2026-06-06: the former ``equities_alpaca`` target is gone. Equities
# moved off Alpaca to Public.com (PR #680 flipped paper_equities.toml to
# exchange="paper") and the live Festina equities book is now covered by the
# unified ``sibyl-positions-reconcile`` (positions_reconcile.py). The legacy
# target compared an orphan ``paper_equities_state.json`` snapshot against
# Festina's idle shared Alpaca paper account, producing a permanent spurious
# position-mismatch (equity reconciled to 0.11%; no money at risk). Re-adding
# it as exchange="paper" would NOT help — reconcile_one does not skip paper
# configs, so it would compare the $98k checkpoint against a fresh $25k
# PaperMarketClient (a worse mismatch). See docs/SESSION_LOG.md 2026-06-06.
DEFAULT_TARGETS: tuple[ReconcileTarget, ...] = ()


def _data_root() -> Path:
    """Resolve the ``data/`` directory, respecting ``SIBYL_DATA_DIR``.

    Matches the pattern in ``decision_support._project_root`` so tests can
    point at a tmp_path without monkeypatching cwd.
    """
    import os

    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        path = Path(env)
        # Allow `SIBYL_DATA_DIR=/tmp/foo` (project-root form) or
        # `SIBYL_DATA_DIR=/tmp/foo/data` (data-dir form).
        return path if path.name == "data" else (path / "data")
    return Path("data")


def _history_path(target_name: str) -> Path:
    """Path to the per-target append-only history JSONL.

    Lives next to the per-target daily JSON reports under
    ``<data>/reconciliation/<target>/_history.jsonl``. The leading
    underscore keeps it sorted away from the daily ``YYYY-MM-DD.json``
    files when operators ``ls`` the directory.
    """
    return _data_root() / "reconciliation" / target_name / "_history.jsonl"


def _append_history(
    target_name: str,
    *,
    clean: bool,
    n_mismatches: int,
    balance_diff_cents: int,
    internal_empty: bool = False,
    escalation_exempt: bool = False,
) -> None:
    """Append one outcome line to the per-target history JSONL.

    Best-effort — failure to write history MUST NOT abort the reconcile run.
    Schema is intentionally minimal; expand as escalation patterns evolve.

    ``internal_empty`` marks the "empty internal book vs populated exchange"
    case — an adoption/ghost pattern, NOT real drift. ``_check_escalation``
    uses it to refuse auto-halting on this signal (2026-05-28; see the
    equities_alpaca false-halt + PR #430/#431's mirror guard in the
    LiveTrader reconciler).

    ``escalation_exempt`` GENERALIZES that guard (2026-06-06): True when the
    ONLY discrepancy is position-level while the balance leg reconciles within
    tolerance — in EITHER direction (empty-internal/populated-exchange OR the
    inverse populated-internal/empty-exchange that the equities_alpaca red hit).
    Such a round is surfaced (the per-run alert in reconciliation_report still
    fires) but does NOT auto-halt: equity reconciles, and a balance-clean
    position mismatch is either a snapshot/adoption artifact OR a real
    liquidation — neither warrants an automatic trading halt, both warrant
    operator review. A genuine equity (balance) divergence is NOT exempt.
    """
    path = _history_path(target_name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "date": datetime.now(UTC).strftime("%Y-%m-%d"),
            "ts": datetime.now(UTC).isoformat(),
            "clean": clean,
            "n_mismatches": int(n_mismatches),
            "balance_diff_cents": int(balance_diff_cents),
            "internal_empty": bool(internal_empty),
            "escalation_exempt": bool(escalation_exempt),
        }
        with path.open("a") as f:
            f.write(json.dumps(row) + "\n")
    except OSError as exc:
        logger.warning("history append failed for %s: %s", target_name, exc)


def _last_n_history(target_name: str, n: int) -> list[dict]:
    """Return the last N rows from the per-target history, oldest-to-newest.

    Used by :func:`_check_escalation`. Returns ``[]`` if the file is missing
    or unparseable.
    """
    path = _history_path(target_name)
    if not path.exists():
        return []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return []
    rows: list[dict] = []
    # Walk last 2N lines from the tail to skip parse-broken lines without
    # rereading the whole file.
    for line in lines[-(2 * max(n, 1)) :]:
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows[-n:]


def _default_halt_fn(strategy: str, reason: str) -> None:
    """Production halt-file writer; lazy-imported so the script remains
    importable in test environments where the sibyl package isn't installed."""
    from sibyl.monitoring.strategy_kill_switch import halt_file

    halt_file(strategy, reason=reason)


def _check_escalation(
    target_name: str,
    threshold: int,
    *,
    halt_fn=None,
) -> bool:
    """Return True iff the last ``threshold`` rows are all ``clean=False``.

    Side effect: when True, invoke ``halt_fn(target_name,
    "reconciliation_escalation")``. The default ``halt_fn`` calls
    ``strategy_kill_switch.halt_file`` (atomic rename, so re-running on an
    already-halted strategy just refreshes the timestamp). ``halt_fn`` is
    injectable so tests don't need the sibyl package installed.

    Strategy label: we persist the raw target name (``equities_alpaca``).
    Downstream UIs prefer just the capitalized domain — they can
    re-normalize via ``decision_support`` if needed.
    """
    rows = _last_n_history(target_name, threshold)
    if len(rows) < threshold:
        return False
    all_failed = all(not row.get("clean", True) for row in rows)
    if not all_failed:
        return False

    # Escalation-exemption guard. If EVERY non-clean round was a
    # position-only mismatch whose balance leg reconciled within tolerance,
    # do NOT auto-halt — equity agrees, so this is a snapshot/adoption
    # artifact OR a real liquidation, neither of which an automatic trading
    # halt is the right response to (both want operator review, which the
    # per-run reconciliation alert already surfaced).
    #
    # ``escalation_exempt`` (2026-06-06) covers BOTH directions
    # (empty-internal/populated-exchange AND the inverse populated-internal/
    # empty-exchange that pinned equities_alpaca red). ``internal_empty`` is
    # the legacy one-sided flag — honored as a fallback so history rows
    # written before ``escalation_exempt`` existed still suppress the old
    # empty-internal case. A balance (equity) divergence sets neither flag,
    # so genuine drift still escalates.
    def _exempt(row: dict) -> bool:
        return bool(row.get("escalation_exempt") or row.get("internal_empty"))

    if all(_exempt(row) for row in rows):
        logger.warning(
            "Reconciliation: %s had %d consecutive non-clean rounds but ALL "
            "were position-only mismatches with the balance leg reconciling "
            "(equity agrees) — NOT auto-halting. This is a snapshot/adoption "
            "artifact or a real liquidation; the per-run alert already flagged "
            "it for operator review. Investigate the checkpoint/broker positions, "
            "not a phantom equity discrepancy.",
            target_name,
            threshold,
        )
        return False

    fn = halt_fn or _default_halt_fn
    try:
        fn(target_name, "reconciliation_escalation")
        logger.error(
            "Reconciliation escalation: %s — %d consecutive non-clean rounds; halt file written",
            target_name,
            threshold,
        )
    except Exception:  # noqa: BLE001 — escalation must never abort the run
        logger.exception("Reconciliation escalation: halt_fn failed for %s", target_name)
    return True


async def reconcile_one(target: ReconcileTarget) -> tuple[str, bool, str]:
    """Run one reconciliation; return (name, clean, summary).

    Also appends one row to ``data/reconciliation/<target>/_history.jsonl``
    so the escalation check can read the last N outcomes after all
    targets have been processed.
    """
    from sibyl.cli.factory import create_market_client
    from sibyl.config.loader import load_config
    from sibyl.monitoring.reconciliation_report import DailyReconciler

    if not Path(target.config_path).exists():
        # Record this as a non-clean outcome so persistent misconfig
        # eventually escalates rather than silently never running.
        _append_history(target.name, clean=False, n_mismatches=0, balance_diff_cents=0)
        return (target.name, False, f"config not found: {target.config_path}")

    config = load_config(target.config_path)
    # We only need the client, not a full LiveTrader. Pull exchange from
    # config; default to "alpaca" for equities, "kalshi" for prediction
    # markets — but the config's [trader].exchange field always wins when
    # set.
    exchange = getattr(config.trader, "exchange", None) or (
        "alpaca" if target.domain == "equities" else "kalshi"
    )
    paper = config.trader.mode != "live"
    client = create_market_client(config, exchange=exchange, paper=paper)

    checkpoint_path = config.trader.checkpoint_path or f"data/paper_{target.domain}_state.json"

    reconciler = DailyReconciler(
        client=client,
        checkpoint_path=checkpoint_path,
        output_dir=f"data/reconciliation/{target.name}",
    )
    try:
        report = await reconciler.run()
    finally:
        # Always close the client to release sockets / DB connections
        close = getattr(client, "close", None)
        if close is not None:
            try:
                if asyncio.iscoroutinefunction(close):
                    await close()
                else:
                    close()
            except Exception:  # noqa: BLE001
                logger.debug("client.close() failed", exc_info=True)

    _append_history(
        target.name,
        clean=report.clean,
        n_mismatches=len(report.position_mismatches),
        balance_diff_cents=report.balance_diff_cents,
        # Empty internal book + at least one exchange position = the
        # adoption/ghost pattern the escalation guard refuses to halt on.
        internal_empty=(not report.internal_positions and bool(report.exchange_positions)),
        # Position-only mismatch with the balance leg reconciling (either
        # direction) — surfaced via the per-run alert but not auto-halted.
        escalation_exempt=(bool(report.position_mismatches) and report.balance_clean),
    )

    summary = (
        f"{target.name}: clean={report.clean} "
        f"pos_mismatches={len(report.position_mismatches)} "
        f"balance_diff_cents={report.balance_diff_cents}"
    )
    return (target.name, report.clean, summary)


async def reconcile_all(
    targets: tuple[ReconcileTarget, ...],
    *,
    escalation_threshold: int = DEFAULT_ESCALATION_THRESHOLD,
) -> int:
    """Run all reconciliations; return number of mismatches.

    Side effect (A3): after each target's reconcile, run the escalation
    check — if the last ``escalation_threshold`` history rows are all
    non-clean, write a halt file with reason ``"reconciliation_escalation"``
    so the strategy stops trading until manual review.
    """
    n_mismatches = 0
    n_escalated = 0
    for target in targets:
        try:
            name, clean, summary = await reconcile_one(target)
            level = logger.info if clean else logger.warning
            level("Reconciled %s", summary)
            if not clean:
                n_mismatches += 1
        except Exception:  # noqa: BLE001 — never let one failure abort the rest
            logger.exception("Reconciliation failed for %s", target.name)
            n_mismatches += 1
            # Persist the exception as a non-clean row so a chronically
            # broken target eventually escalates.
            _append_history(target.name, clean=False, n_mismatches=0, balance_diff_cents=0)

        # Escalation check runs regardless of the per-target outcome — a
        # target that's been failing for days will trip on this run even
        # if today's run errored.
        try:
            if _check_escalation(target.name, escalation_threshold):
                n_escalated += 1
        except Exception:  # noqa: BLE001 — escalation must not abort the loop
            logger.exception("Escalation check failed for %s", target.name)

    if n_escalated:
        logger.error("Reconciliation: %d target(s) escalated to halt", n_escalated)
    return n_mismatches


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument(
        "--config",
        type=str,
        help="Single config to reconcile (use with --domain). Skips DEFAULT_TARGETS.",
    )
    p.add_argument(
        "--domain",
        type=str,
        help="Domain for the single --config reconciliation.",
    )
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    if args.config and args.domain:
        targets: tuple[ReconcileTarget, ...] = (
            ReconcileTarget(
                name=f"{args.domain}_custom", config_path=args.config, domain=args.domain
            ),
        )
    elif args.config or args.domain:
        logger.error("--config and --domain must be used together (or neither)")
        return 2
    else:
        targets = DEFAULT_TARGETS

    if not targets:
        logger.info("No reconciliation targets configured — exiting")
        return 0

    n_mismatches = asyncio.run(reconcile_all(targets))
    if n_mismatches:
        logger.warning("Reconciliation: %d/%d mismatches", n_mismatches, len(targets))
        # 42 = ran to completion AND detected. This returned 1 until 2026-08-26,
        # and the unit blessed 1 — so an uncaught exception (Python's default
        # exit 1) was ALSO rendered "success", i.e. a crash was indistinguishable
        # from a finding. 1 is now reserved for "the script broke".
        return 42
    logger.info("All %d reconciliations clean", len(targets))
    return 0


if __name__ == "__main__":
    sys.exit(main())
