#!/usr/bin/env python3
"""Run the positions reconcilers and write outcome lessons.

Pulls broker truth into ``positions_ledger`` for paper accounts, live
Alpaca, live Kalshi, and live IBKR. Designed to be cron'd every few
minutes; the reconcilers are idempotent (UPSERT semantics) so re-running
can't double-count.

Each reconciler's outcome is also written as a
``kind=routine_outcome source=auto:positions-reconcile`` lesson so the
dashboard + flywheel can see when a broker pull failed or when drift
appeared.

Usage:
    positions-reconcile                        # all 4 reconcilers
    positions-reconcile --only paper           # paper only
    positions-reconcile --only alpaca,kalshi   # subset
    positions-reconcile --only ibkr            # IBKR only (Stream 5)
    positions-reconcile --dry-run              # write no lesson, cash, NAV or absent row
    positions-reconcile --confirm-empty live:public   # that account IS flat
    positions-reconcile --confirm-bulk broker-paper:equities-alpaca  # this run may close many

Rows the broker stopped reporting (#2508). On a COMPLETE broker snapshot (the
fetch and every row's write succeeded) the Public and Alpaca reconcilers find
the account's open rows, read BEFORE the fetch, that the broker omitted. A
holding the int-quantity parse drops (a sub-share remainder) counts as held and
is listed as ``[dropped]``. Unarmed (the default), each absent row is stamped
``extras.absent_at_broker`` and keeps its quantity; ``--dry-run`` writes nothing
about them and lists what WOULD close, per account, with ids and values. The
close is armed by the operator with ``SIBYL_RECONCILE_CLOSE_ABSENT=1`` in the
unit's environment. It never acts on an EMPTY snapshot unless ``--confirm-empty``
names the account, and closes at most max(3, 25% of the account's open rows) in
one run unless ``--confirm-bulk`` names the account (over the limit, the rows are
stamped ``held: bulk`` and none closes). A row another writer touched after the
run's ledger read is never closed on that run (``skipped_changed``).

``--dry-run`` still refreshes the rows the broker reports, as it always has, and
that refresh clears an absent stamp on a row the broker reports again. It skips
the Alpaca legacy-account adoption, and writes no lesson, cash or NAV point.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("positions_reconcile")

#: Present and "1" in the unit's environment: close rows absent at the broker.
ARM_CLOSE_ENV = "SIBYL_RECONCILE_CLOSE_ABSENT"


def absent_policy(
    *,
    dry_run: bool,
    confirm_empty: list[str],
    confirm_bulk: list[str] | None = None,
    environ: Any = os.environ,
) -> Any:
    """The run's :class:`AbsentPolicy`: a dry run writes nothing, the env var arms the close."""
    from sibyl.positions.reconcilers.base import AbsentPolicy

    return AbsentPolicy(
        write=not dry_run,
        close=environ.get(ARM_CLOSE_ENV, "") == "1",
        confirm_empty=frozenset(confirm_empty),
        confirm_bulk=frozenset(confirm_bulk or ()),
    )


def _report_absent(results: list[Any], policy: Any) -> None:
    """Per account: the rows absent at the broker, what happened to each, ids and values."""
    if not policy.write:
        mode = "dry run: nothing written"
    elif policy.close:
        mode = "close armed"
    else:
        mode = f"close not armed, stamped only; {ARM_CLOSE_ENV}=1 arms it"
    by_account: dict[str, list[dict[str, Any]]] = {}
    judged: dict[str, dict[str, Any]] = {}
    for r in results:
        for d in getattr(r, "dropped", []):
            print(
                f"[dropped] {d['account']}: {d['contract_id']}/{d['side']} "
                f"raw_quantity={d['raw_quantity']} ({d['reason']}): counted as held, row unchanged"
            )
        judged.update(getattr(r, "absent_accounts", {}))
        for e in r.absent:
            by_account.setdefault(e["account"], []).append(e)
    for account, entries in sorted(by_account.items()):
        value = sum(e["value_cents"] or 0 for e in entries)
        actions = dict(sorted(Counter(e["action"] for e in entries).items()))
        print(
            f"[absent] {account}: {len(entries)} absent at broker, "
            f"value_cents={value} {actions} ({mode})"
        )
        j = judged.get(account, {})
        if j.get("bulk_held"):
            print(
                f"[absent] {account}: {j['absent']} of {j['open_rows']} open rows absent, over "
                f"the bulk limit {j['bulk_limit']}: no close; --confirm-bulk {account} "
                "confirms this run's close"
            )
        for e in entries:
            expired = " expired" if e.get("expired") else ""
            print(
                f"[absent]   {e['action']} id={e['id']} {e['contract_id']}/{e['side']} "
                f"qty={e['qty']} mark_cents={e['mark_cents']} value_cents={e['value_cents']}"
                f"{expired} last_seen={e['last_seen_at_broker']}"
            )


def _build_reconcilers(only: set[str] | None) -> list[Any]:
    from sibyl.positions.reconcilers import (
        AlpacaReconciler,
        IbkrReconciler,
        KalshiReconciler,
        PaperStateReconciler,
        PublicReconciler,
    )

    all_recs: list[tuple[str, Any]] = [
        ("paper", PaperStateReconciler()),
        ("alpaca", AlpacaReconciler()),
        ("kalshi", KalshiReconciler()),
        ("ibkr", IbkrReconciler()),
        ("public", PublicReconciler()),
    ]
    if only:
        return [rec for name, rec in all_recs if name in only]
    return [rec for _, rec in all_recs]


def _summarize(results: list[Any]) -> dict[str, Any]:
    """Aggregate per-reconciler results into a flat summary."""
    total_seen = sum(r.rows_seen for r in results)
    total_updated = sum(r.rows_updated for r in results)
    total_errors = sum(len(r.errors) for r in results)
    return {
        "total_rows_seen": total_seen,
        "total_rows_updated": total_updated,
        "total_errors": total_errors,
        "reconcilers": [r.to_dict() for r in results],
    }


def _check_drift_after() -> dict[str, Any]:
    """Run a drift evaluation pass right after reconciling.

    The drift policy is the source of truth for what counts as a real
    breach; the reconcilers themselves don't filter. Returning the
    breach summary in the outcome lesson keeps everything in one
    artifact for the dashboard.
    """
    from sibyl.positions.drift import DriftEvaluator

    return DriftEvaluator().evaluate().to_dict()


# Daily-rollover state for clean-cycle heartbeats (flywheel audit #7).
_HEARTBEAT_STATE = Path(__file__).resolve().parent.parent / "data" / "reconcile_heartbeat.json"


def _flush_daily_heartbeat(date_str: str, n_cycles: int) -> int | None:
    """Write ONE aggregate heartbeat lesson for a completed day."""
    from sibyl.learning.lessons import LessonsStore

    try:
        return int(
            LessonsStore().write(
                source="auto:positions-reconcile",
                kind="routine_outcome",
                domain="meta",
                summary=(
                    f"positions-reconcile: {n_cycles} clean cycle(s) on {date_str} "
                    "(daily heartbeat)"
                )[:120],
                detail={"date": date_str, "n_clean_cycles": n_cycles, "aggregated": True},
                confidence=1.0,
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("daily heartbeat flush failed: %s", exc)
        return None


def _record_clean_heartbeat() -> int | None:
    """Roll clean reconcile cycles into ONE lesson per day.

    A clean cycle (no errors, no drift) is pure heartbeat noise — ~137/day
    drowned the weekly synthesizer's 500-row/7d window (flywheel audit #7).
    Instead of a lesson every cycle, accumulate the clean count in a small
    state file and FLUSH a single aggregate lesson when the day rolls over (so
    the lesson carries an accurate n_clean_cycles for the completed day).
    Returns the flushed lesson id on a day-rollover, else None. Breach/error
    cycles bypass this and write a verbatim lesson immediately.
    """
    today = datetime.now(UTC).date().isoformat()
    prev_date: str | None = None
    prev_cycles = 0
    try:
        if _HEARTBEAT_STATE.exists():
            st = json.loads(_HEARTBEAT_STATE.read_text())
            prev_date = st.get("date")
            prev_cycles = int(st.get("clean_cycles", 0) or 0)
    except Exception:  # noqa: BLE001 — corrupt state → treat as fresh
        prev_date, prev_cycles = None, 0

    flushed: int | None = None
    if prev_date == today:
        new_state = {"date": today, "clean_cycles": prev_cycles + 1}
    else:
        # New day: flush the prior day's accumulated count (if any), reset to 1.
        if prev_date and prev_cycles > 0:
            flushed = _flush_daily_heartbeat(prev_date, prev_cycles)
        new_state = {"date": today, "clean_cycles": 1}

    try:
        _HEARTBEAT_STATE.parent.mkdir(parents=True, exist_ok=True)
        _HEARTBEAT_STATE.write_text(json.dumps(new_state))
    except Exception as exc:  # noqa: BLE001
        logger.warning("heartbeat state write failed: %s", exc)
    return flushed


def _write_outcome_lesson(summary: dict[str, Any], drift: dict[str, Any]) -> int | None:
    from sibyl.learning.lessons import LessonsStore

    n_breaches = drift.get("n_breaches", 0)
    n_seen = summary["total_rows_seen"]
    n_errors = summary["total_errors"]

    # Clean cycle → daily-rollover heartbeat, NOT a per-cycle lesson (audit #7).
    if n_errors == 0 and n_breaches == 0:
        return _record_clean_heartbeat()

    # Signal (breach/error) → verbatim lesson immediately, every time.
    parts = [f"reconciled {n_seen} positions"]
    if n_errors:
        parts.append(f"{n_errors} errors")
    if n_breaches:
        parts.append(f"{n_breaches} drift breach(es)")
    headline = "positions-reconcile: " + ", ".join(parts)

    try:
        return int(
            LessonsStore().write(
                source="auto:positions-reconcile",
                kind="routine_outcome",
                domain="meta",
                summary=headline[:120],
                detail={"summary": summary, "drift": drift},
                confidence=0.6,
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("outcome lesson write failed: %s", exc)
        return None


def exit_code_for(summary: dict[str, Any], drift: dict[str, Any], *, escalated: bool) -> int:
    """Map a reconcile outcome onto the house exit contract.

    Pure on purpose: ``main()`` cannot be unit-tested without live brokers, so
    the decision that carries the contract lives here where a test can reach it.
    A first version of the test reimplemented this arithmetic inline and was
    TAUTOLOGICAL — it passed against a mutated production path.

        0   ran clean, nothing found
        42  ran to completion AND detected drift
        1   a reconciler ERRORED, so the run did not complete: "the script
            broke", not a finding. Errors win over breaches — a partial
            reconcile must never render as a successful detection.
    """
    if int(summary.get("total_errors", 0) or 0):
        return 1
    return 42 if escalated else 0


def _escalate(summary: dict[str, Any], drift: dict[str, Any]) -> bool:
    """Fire a CRITICAL alert when reconcile finds drift breaches or errors.

    Audit H8: only the daily reconciler (equities_alpaca) was watchdog'd; live
    Kalshi/IBKR/Public reconciled via an un-monitored cron whose worst case was a
    confidence-0.6 lesson — no halt, no failed-unit, no alert. Now a breach/error
    fires a webhook (best-effort) so it surfaces on the dashboard alerts pane +
    the host's notification channel, alongside the outcome lesson. Returns True
    iff anything was escalated (the caller exits non-zero so the monitored
    systemd unit reflects it).
    """
    n_breaches = int(drift.get("n_breaches", 0) or 0)
    n_errors = int(summary.get("total_errors", 0) or 0)
    if n_breaches == 0 and n_errors == 0:
        return False
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        WebhookNotifier.from_env().notify_sync(
            "positions_reconcile_drift",
            f"positions-reconcile: {n_breaches} drift breach(es), {n_errors} error(s) "
            "across broker reconcilers (live ledger may be diverging from broker truth)",
            {"summary": summary, "drift": drift},
            severity="critical",
        )
    except Exception as exc:  # noqa: BLE001 — best-effort alerting, never block
        logger.warning("positions-reconcile escalation dispatch failed: %s", exc)
    return True


def _record_nav_snapshot() -> bool:
    """Persist a unified-NAV point each cycle so the dashboard has a real curve.

    Sources paper-book equity (state files) + live-broker cash/marks (the ledgers
    this script just reconciled). Best-effort — a failure here must never fail the
    reconcile run, so everything is wrapped and a False return is non-fatal.
    """
    try:
        from sibyl.monitoring.ops_dashboard import DashboardDataReader
        from sibyl.positions.nav import compute_snapshot, record_snapshot

        repo_root = Path(__file__).resolve().parent.parent
        states = DashboardDataReader(repo_root).read_paper_states()
        snap = compute_snapshot(states)
        ok: bool = record_snapshot(snap)
        if ok:
            print(
                f"[nav] total={snap.total_nav_cents / 100:.2f} "
                f"(paper={snap.paper_equity_cents / 100:.2f} "
                f"broker_paper_cash={snap.broker_paper_cash_cents / 100:.2f} "
                f"broker_paper_value={snap.broker_paper_value_cents / 100:.2f} "
                f"live_cash={snap.live_cash_cents / 100:.2f} "
                f"live_value={snap.live_value_cents / 100:.2f})"
            )
        return ok
    except Exception as exc:  # noqa: BLE001 — never break reconcile
        print(f"[nav] snapshot skipped: {exc}")
        return False


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--only",
        type=str,
        default=None,
        help="comma-separated reconciler names: paper,alpaca,kalshi",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="write no lesson, cash or NAV point, no Alpaca legacy adoption, and nothing "
        "about rows absent at the broker: list what would close instead. The rows the broker "
        "reports are still refreshed, which clears an absent stamp on a row reported again",
    )
    p.add_argument(
        "--confirm-empty",
        action="append",
        default=[],
        metavar="ACCOUNT",
        help="the operator confirms ACCOUNT is flat: an EMPTY broker snapshot may act on "
        "its rows (repeatable)",
    )
    p.add_argument(
        "--confirm-bulk",
        action="append",
        default=[],
        metavar="ACCOUNT",
        help="the operator confirms this run may close more than max(3, 25%%) of ACCOUNT's "
        "open rows (repeatable); review a --dry-run first",
    )
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    only_set = {x.strip() for x in args.only.split(",") if x.strip()} if args.only else None
    reconcilers = _build_reconcilers(only_set)
    if not reconcilers:
        print(f"[positions-reconcile] no reconcilers selected (only={args.only!r})")
        # 2 = getopt usage error, NOT a detection. This returned 1 while the unit
        # blessed 1, so a typo in --only rendered as a clean successful run.
        return 2

    # Cash side (dashboard audit H3/M3): a ledger to park each broker's balance.
    # Best-effort — if PG is down we still reconcile positions.
    try:
        from sibyl.positions.balances import BalancesLedger

        bal_ledger: Any = BalancesLedger()
    except Exception:  # noqa: BLE001
        bal_ledger = None

    policy = absent_policy(
        dry_run=args.dry_run, confirm_empty=args.confirm_empty, confirm_bulk=args.confirm_bulk
    )
    results = []
    for rec in reconcilers:
        rec.absent_policy = policy
        result = rec.reconcile()
        results.append(result)
        print(
            f"[{rec.name}] seen={result.rows_seen} updated={result.rows_updated} "
            f"errors={len(result.errors)} duration={result.duration_s:.2f}s"
        )
    _report_absent(results, policy)

    # Cash pass: FRESH reconciler instances. reconcile()'s asyncio.run() closes
    # the event loop the broker client's async session was bound to, so calling
    # cash_balances() (a second asyncio.run) on the SAME instance fails. Fresh
    # instances each get a fresh client + first asyncio.run. Best-effort.
    bal_upserts = 0
    if bal_ledger is not None and not args.dry_run:
        for rec in _build_reconcilers(only_set):
            for account, broker, cents in rec.cash_balances():
                try:
                    bal_ledger.upsert(account=account, broker=broker, cash_cents=cents)
                    bal_upserts += 1
                except Exception:  # noqa: BLE001 — cash row is non-critical
                    pass
    if bal_upserts:
        print(f"[balances] upserted {bal_upserts} broker cash balance(s)")

    # Unified-NAV equity-curve point (paper + live), best-effort.
    if not args.dry_run:
        _record_nav_snapshot()

    summary = _summarize(results)
    drift = _check_drift_after()
    print(
        f"[summary] total_seen={summary['total_rows_seen']} "
        f"total_errors={summary['total_errors']} drift_breaches={drift['n_breaches']}"
    )

    if args.dry_run:
        print(json.dumps({"dry_run": True, **summary, "drift": drift}))
        return 0

    lesson_id = _write_outcome_lesson(summary, drift)
    print(json.dumps({"lesson_id": lesson_id, **summary, "drift": drift}))
    # Escalate breaches/errors loudly (audit H8) — the webhook + lesson are the
    # primary signals either way. The EXIT code then splits the two cases, which
    # _escalate deliberately does not:
    #
    #   drift breaches -> 42  a finding ABOUT THE DATA; the run completed.
    #   reconciler errors -> 1  the reconciler could not do its job, so the run
    #                           did NOT complete. Under the house rule that is
    #                           "the script broke", not "detected".
    #
    # Both were 1 (blessed) until 2026-08-26, then briefly both 42 — which would
    # have rendered a half-finished reconcile as a successful finding.
    return exit_code_for(summary, drift, escalated=_escalate(summary, drift))


if __name__ == "__main__":
    sys.exit(main())
