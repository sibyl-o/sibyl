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
    positions-reconcile --dry-run              # read only: write NOTHING, report
    positions-reconcile --confirm-empty live:public=13   # that account IS flat (13 rows)
    positions-reconcile --confirm-bulk broker-paper:equities-alpaca=61  # close the 61 reviewed

Rows the broker stopped reporting (#2508). On a COMPLETE broker snapshot (the
fetch and every row's write succeeded) the Public and Alpaca reconcilers find
the account's open rows, read BEFORE the fetch, that the broker omitted. A
holding the int-quantity parse drops (a sub-share remainder) counts as held and
is listed as ``[dropped]``; a position listed at quantity 0 is not a holding.
Unarmed (the default), each absent row is stamped ``extras.absent_at_broker``
and keeps its quantity. The close is armed by the operator with
``SIBYL_RECONCILE_CLOSE_ABSENT=1`` in the unit's environment. A row another
writer touched after the run's ledger read is never closed on that run
(``skipped_changed``).

Two operator confirmations, each bound to the count a ``--dry-run`` printed:
- An EMPTY snapshot never acts unless ``--confirm-empty ACCOUNT=N`` names the
  account with N = its open rows; any other count is refused.
- An account's closes within 24 h stay at most max(3, 25% of its open rows at
  the window's start); past that, the rows are stamped ``held: bulk`` and none
  closes, unless ``--confirm-bulk ACCOUNT=N`` names the account with N = the
  rows absent. The run then closes them only if it finds exactly N absent;
  any other count holds them all (``held: confirm_mismatch``) and prints the
  difference. The dry run prints the exact argument to pass.

``--dry-run`` is READ-ONLY for the ledger (changed in #2508 round 2: it used to
refresh the rows the broker reports). Public and Alpaca run without writing and
report what a real run would update, insert, close or hold; they also skip the
Alpaca legacy-account adoption. Paper, Kalshi and IBKR have no read-only mode,
so a dry run skips them. It writes no lesson, cash or NAV point.

The cash pass (#2509): each broker's cash row holds its cash. A cash read that
fails, or answers without a cash amount (``CashReadError``), writes nothing, so
the account's last good row stays; it is listed in the summary's
``cash_unreadable`` and counted as a run error (exit 1).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("positions_reconcile")

#: Present and "1" in the unit's environment: close rows absent at the broker.
ARM_CLOSE_ENV = "SIBYL_RECONCILE_CLOSE_ABSENT"


def account_count(value: str) -> tuple[str, int]:
    """``ACCOUNT=N`` for ``--confirm-empty`` / ``--confirm-bulk``: N is the dry run's count."""
    account, sep, n = value.rpartition("=")
    if not sep or not account or not (n.isascii() and n.isdigit()):
        raise argparse.ArgumentTypeError(
            f"expected ACCOUNT=N, N the count a --dry-run printed for ACCOUNT; got {value!r}"
        )
    return account, int(n)


def _by_account(pairs: list[tuple[str, int]], flag: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for account, n in pairs:
        if account in out:
            raise ValueError(f"{flag} names {account} twice")
        out[account] = n
    return out


def absent_policy(
    *,
    dry_run: bool,
    confirm_empty: list[tuple[str, int]],
    confirm_bulk: list[tuple[str, int]] | None = None,
    environ: Any = os.environ,
) -> Any:
    """The run's :class:`AbsentPolicy`: a dry run writes nothing, the env var arms the close."""
    from sibyl.positions.reconcilers.base import AbsentPolicy

    return AbsentPolicy(
        write=not dry_run,
        close=environ.get(ARM_CLOSE_ENV, "") == "1",
        confirm_empty=_by_account(confirm_empty, "--confirm-empty"),
        confirm_bulk=_by_account(confirm_bulk or [], "--confirm-bulk"),
    )


def _hint(account: str, j: dict[str, Any], policy: Any) -> str | None:
    """What the operator can do about an account's held or refused rows, or None."""
    n, named = j["absent"], j.get("confirmed")
    if j.get("refused_empty"):
        if named is None:
            return (
                f"[absent] {account}: the broker returned 0 positions: nothing closes; if the "
                f"account IS flat, --confirm-empty {account}={n}"
            )
        return (
            f"[absent] {account}: --confirm-empty {account}={named} was reviewed, this run has "
            f"{n} open rows ({n - named:+d}): refused"
        )
    if j.get("hold") == "confirm_mismatch":
        return (
            f"[absent] {account}: --confirm-bulk {account}={named} was reviewed, this run finds "
            f"{n} absent ({n - named:+d}): nothing closed; run a new --dry-run"
        )
    if j.get("hold") != "bulk":
        return None
    over = (
        f"[absent] {account}: {n} of {j['open_rows']} open rows absent, with "
        f"{j['closed_in_window']} closed in the last 24 h, over the bulk limit {j['bulk_limit']}"
    )
    if not policy.write:
        return f"{over}: a confirmed close takes --confirm-bulk {account}={n}"
    if policy.close:
        return f"{over}: nothing closed; after a --dry-run: --confirm-bulk {account}={n}"
    return (
        f"{over}: the close is not armed; an armed close of these rows would also need "
        f"--confirm-bulk {account}={n}"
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
        hint = _hint(account, judged[account], policy) if account in judged else None
        if hint:
            print(hint)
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


def _summarize(
    results: list[Any], cash_unreadable: Sequence[dict[str, str]] = ()
) -> dict[str, Any]:
    """Aggregate per-reconciler results into a flat summary.

    ``cash_unreadable``: the cash pass's unreadable cash reads, one per account
    (``account``, ``error``). Each is a run error (#2509 round 1): that account's cash
    row was not refreshed, so the run did not complete.
    """
    total_seen = sum(r.rows_seen for r in results)
    total_updated = sum(r.rows_updated for r in results)
    total_errors = sum(len(r.errors) for r in results) + len(cash_unreadable)
    return {
        "total_rows_seen": total_seen,
        "total_rows_updated": total_updated,
        "total_errors": total_errors,
        "cash_unreadable": list(cash_unreadable),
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


def escalation_for(summary: dict[str, Any], drift: dict[str, Any]) -> tuple[str, str, str] | None:
    """``(event_type, severity, message)`` for a reconcile outcome, or None if clean.

    Pure, so a test reaches the decision without a webhook. Two findings, two
    incidents:

    * a drift BREACH is a finding about the data (the ledger disagrees with the
      broker): ``positions_reconcile_drift``, CRITICAL, whatever else happened;
    * reconciler ERRORS with no breach mean the run could not read every broker
      (chronically, the IBKR gateway is unreachable): nothing was found to be
      wrong, the check just did not finish. ``positions_reconcile_error``,
      WARNING. Until 2026-11-28 this case went out as a CRITICAL
      ``positions_reconcile_drift`` with "0 drift breach(es)" in it, so every
      gateway outage paged as ledger drift.

    The error message names no reconciler (they are in ``details``): a member
    name in the message is a member name in the incident signature, and the
    set of failing reconcilers changing would open a new incident.
    """
    n_breaches = int(drift.get("n_breaches", 0) or 0)
    n_errors = int(summary.get("total_errors", 0) or 0)
    if n_breaches:
        return (
            "positions_reconcile_drift",
            "critical",
            f"positions-reconcile: {n_breaches} drift breach(es), {n_errors} error(s) "
            "across broker reconcilers (live ledger may be diverging from broker truth)",
        )
    if n_errors:
        return (
            "positions_reconcile_error",
            "warning",
            f"positions-reconcile: {n_errors} reconciler error(s) and no drift breach — "
            "the run could not read every broker, so it did not finish; the failing "
            "reconcilers and their errors are in the details",
        )
    return None


def _escalate(summary: dict[str, Any], drift: dict[str, Any]) -> bool:
    """Alert when reconcile finds drift breaches or errors (see ``escalation_for``).

    Audit H8: only the daily reconciler (equities_alpaca) was watchdog'd; live
    Kalshi/IBKR/Public reconciled via an un-monitored cron whose worst case was a
    confidence-0.6 lesson — no halt, no failed-unit, no alert. Now a breach/error
    fires a webhook (best-effort) so it surfaces on the dashboard alerts pane +
    the host's notification channel, alongside the outcome lesson. Returns True
    iff anything was escalated (the caller exits non-zero so the monitored
    systemd unit reflects it).
    """
    escalation = escalation_for(summary, drift)
    if escalation is None:
        return False
    event_type, severity, message = escalation
    errored = [
        {"reconciler": r.get("reconciler_name"), "errors": r.get("errors")}
        for r in summary.get("reconcilers") or []
        if isinstance(r, dict) and r.get("errors")
    ]
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        WebhookNotifier.from_env().notify_sync(
            event_type,
            message,
            {
                "summary": summary,
                "drift": drift,
                "errored": errored,
                "cash_unreadable": summary.get("cash_unreadable") or [],
            },
            severity=severity,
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
        elif snap.partial:
            # record_snapshot refuses a partial NAV (R1 fold-4 F2): say which book.
            print(
                f"[nav] snapshot skipped: partial (unreadable: {', '.join(snap.unreadable_books)})"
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
        help="READ-ONLY for the ledger (it used to refresh the reported rows): Public and "
        "Alpaca report what a real run would update, insert, close or hold, and print the "
        "confirmation to pass; paper, Kalshi and IBKR are skipped (they cannot run without "
        "writing). No lesson, cash or NAV point",
    )
    p.add_argument(
        "--confirm-empty",
        action="append",
        default=[],
        type=account_count,
        metavar="ACCOUNT=N",
        help="the operator confirms ACCOUNT is flat: an EMPTY broker snapshot closes its "
        "rows only if they number exactly N, the dry run's count (repeatable)",
    )
    p.add_argument(
        "--confirm-bulk",
        action="append",
        default=[],
        type=account_count,
        metavar="ACCOUNT=N",
        help="close ACCOUNT's absent rows past the 24 h bulk limit, only if this run finds "
        "exactly N absent, the count a --dry-run printed; any other count closes none "
        "(repeatable)",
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

    try:
        policy = absent_policy(
            dry_run=args.dry_run, confirm_empty=args.confirm_empty, confirm_bulk=args.confirm_bulk
        )
    except ValueError as exc:
        p.error(str(exc))
    results = []
    for rec in reconcilers:
        if args.dry_run and not getattr(rec, "dry_run_read_only", False):
            print(f"[{rec.name}] skipped: a --dry-run writes nothing, and it cannot run read-only")
            continue
        rec.absent_policy = policy
        result = rec.reconcile()
        results.append(result)
        would = (
            f" would_update={result.rows_would_update} would_insert={result.rows_would_insert}"
            if args.dry_run
            else ""
        )
        print(
            f"[{rec.name}] seen={result.rows_seen} updated={result.rows_updated}{would} "
            f"errors={len(result.errors)} duration={result.duration_s:.2f}s"
        )
    _report_absent(results, policy)

    # Cash pass: FRESH reconciler instances. reconcile()'s asyncio.run() closes
    # the event loop the broker client's async session was bound to, so calling
    # cash_balances() (a second asyncio.run) on the SAME instance fails. Fresh
    # instances each get a fresh client + first asyncio.run. A cash read that
    # fails, or answers without a cash amount, writes nothing (the account's last
    # good row stays) and is a run error naming the account (#2509 round 1).
    from sibyl.positions.reconcilers.base import CashReadError

    bal_upserts = 0
    cash_unreadable: list[dict[str, str]] = []
    if bal_ledger is not None and not args.dry_run:
        for rec in _build_reconcilers(only_set):
            try:
                cash_rows = rec.cash_balances()
            except CashReadError as exc:
                cash_unreadable.append({"account": exc.account, "error": exc.detail})
                print(
                    f"[balances] {exc.account}: cash not read, its last row is kept: {exc.detail}"
                )
                continue
            for account, broker, cents in cash_rows:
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

    summary = _summarize(results, cash_unreadable)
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
