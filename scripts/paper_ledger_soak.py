#!/usr/bin/env python3
"""Shadow paper-ledger soak monitor (ADR-013 phase 2).

For each paper book, reconstructs a :class:`PnLTracker` by folding the
append-only ``paper_ledger_events`` log and asserts it reproduces the LIVE
tracker checkpoint (``data/paper_<domain>_state.json``). A non-zero residual
is the signature of a money store mutated without its counterpart — an
un-instrumented mutation site that MUST be found before any cutover (ADR-013
phase 5). On drift it fires a ``WebhookNotifier`` alert and exits non-zero, so
it can run as a systemd timer / CI guard.

Exit vocabulary (the repo-wide detector convention): **0** = clean, **2** = a
DETECTED condition (fold drift, or a ``--require-all`` gate failure), **1** =
broken instrument only (an unhandled crash — Python's natural traceback exit),
**64** = usage error (EX_USAGE; argparse's stock usage exit is 2, which would
forge a "detection" out of a typo'd flag — remapped, #1799 panel round).
A detection is not a failure of the soak; exiting 1 on drift made the
sibyl-paper-ledger-soak unit's ExecMainStatus indistinguishable from a crash
(the 2026-08-15 misread of issue #1799).

This NEVER switches authority — the live tracker remains canonical; the soak
only compares. It is a no-op unless the shadow producer has been writing the
log (``SIBYL_PAPER_LEDGER_SHADOW=1`` on the trader): with no events for a
domain, ``fold_matches_tracker`` returns ``(True, {skipped})``.

Usage::

    uv run python scripts/paper_ledger_soak.py            # check all books
    uv run python scripts/paper_ledger_soak.py --tolerance 1
    uv run python scripts/paper_ledger_soak.py --json --no-webhook
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from typing import NoReturn

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

# A broker-reconcile verdict older than this is no longer a CURRENT signal —
# a retired or stalled reconcile job (e.g. the now-removed equities_alpaca
# target) would otherwise leave its last row frozen and pin this soak red
# indefinitely. Past the window, treat the broker leg as "no verdict" (None).
BROKER_LEG_STALE_DAYS = 2

# domain → daily_reconcile target name for the snapshot↔broker leg. Empty since
# 2026-06-06: equities_alpaca was RETIRED (equities moved to Public.com, covered
# by the unified positions-reconcile). Register a domain here when a broker-backed
# book goes live AND daily_reconcile.DEFAULT_TARGETS gains the matching target.
_BROKER_LEG_TARGETS: dict[str, str] = {}


def _data_dir() -> Path:
    """Resolve the data dir, respecting ``SIBYL_DATA_DIR`` (matches daily_reconcile)."""
    return Path(os.environ.get("SIBYL_DATA_DIR", "data"))


def _domain_from_state_filename(name: str) -> str:
    """``paper_crypto_state.json`` -> ``crypto``; ``paper_equities_250d_state.json``
    -> ``equities_250d``.

    Delegates to the shared rule so the SOAK and the PRODUCER cannot disagree about
    which domain a checkpoint belongs to — they previously shared a bug instead of a
    function, which is why nothing looked inconsistent while 257 crypto fills sat
    under a domain named "state.json".

    Falls back to the raw stem when the name is not inferable, preserving this
    script's historical behaviour of always returning SOMETHING to label a file by;
    the ledger producer is the side that must refuse to guess.
    """
    from sibyl.learning.paper_ledger import domain_from_checkpoint_path

    return domain_from_checkpoint_path(name) or name.removesuffix(".json")


def _equities_value_ledgers(data_dir: Path) -> list[tuple[Path, str]]:
    """Discover the headless equities-value cohort dollar ledgers.

    The ``EquitiesValueRebalanceStrategy`` books (``sibyl-paper-equities*``)
    trade into an isolated dollar ledger ``data/equities_value*_ledger.json`` and
    place NO broker orders. NOTE: that file is the strategy's PRIVATE working
    book — ``{cash, holdings, nav_history, realized_cents}`` — NOT a soak target.
    Its realized total is already folded via the cohort's residual snapshot
    ``data/paper_equities_<H>d_state.json`` (which carries ``realized_pnl_cents``
    and is discovered by the main ``paper_*_state.json`` glob). The internal
    ledger persists realized under ``realized_cents`` (NOT ``realized_pnl_cents``)
    and carries none of the PnLTracker keys, so ``_soak_one_book`` recognises it
    as a foreign schema and skips it CLEANLY (see ``_is_foreign_ledger_schema``)
    rather than mis-loading it as a checkpoint. Surfacing it here keeps the cohort
    books visible in the soak output as intentional clean-skips. Domain =
    filename minus ``_ledger.json`` (``equities_value_30d_ledger.json`` →
    ``equities_value_30d``; base → ``equities_value``).
    """
    out: list[tuple[Path, str]] = []
    for p in sorted(data_dir.glob("equities_value*_ledger.json")):
        domain = p.name.removesuffix(".json").removesuffix("_ledger") or "equities_value"
        out.append((p, domain))
    return out


# The copy-trade paper book writes outside data/ (gmk: /opt/sibyl/shared/state).
# Overridable via SIBYL_COPY_STATE_PATH for tests / non-gmk hosts.
def _copy_state_path() -> Path:
    return Path(
        os.environ.get(
            "SIBYL_COPY_STATE_PATH", "/opt/sibyl/shared/state/paper_copy_trader_state.json"
        )
    )


# Live-money books (ADR-013 A1). Each entry is (checkpoint_path, domain). Live
# books fold against account='live'. Default covers configs/live_crypto.toml
# (data/live_state.json, domain=crypto). Overridable via SIBYL_LIVE_BOOKS as a
# comma-separated "path:domain" list for additional live configs / tests.
def _live_books(data_dir: Path) -> list[tuple[Path, str]]:
    raw = os.environ.get("SIBYL_LIVE_BOOKS", "")
    if raw.strip():
        out: list[tuple[Path, str]] = []
        for entry in raw.split(","):
            entry = entry.strip()
            if not entry or ":" not in entry:
                continue
            p, _, dom = entry.rpartition(":")
            out.append((Path(p), dom))
        return out
    return [(data_dir / "live_state.json", "crypto")]


# Books deliberately OUT of the --require-all cutover gate (ADR-013 PR-C audit).
# These have no money to reconcile, so an empty log is EXPECTED, not a blocker:
#   - harvester: stale — the EdgeHarvester standalone loop has no running service.
#   - weather_fx: signal-only — the ForecastEx book generates signals but executes
#     no trades (realized always 0, no positions), so there is nothing to fold.
# Every other book either flows through LiveTrader (fill/settlement producers) or
# has a residual 'adjustment' producer (equities, copy, vrp, mm_*). Extend at the
# CLI with --exclude domain[,domain...].
_DEFAULT_EXCLUDED: dict[str, str] = {
    "harvester": "stale — EdgeHarvester standalone loop, no running service",
    "weather_fx": "signal-only — ForecastEx book executes no trades (realized always 0)",
}


def _broker_leg(
    domain: str, data_dir: Path, *, now: datetime | None = None
) -> dict[str, Any] | None:
    """Read the latest broker-reconciliation verdict for a domain (phase 4).

    The fold-vs-snapshot leg is what this soak computes directly; the
    snapshot-vs-broker leg is already produced by ``daily_reconcile`` and
    persisted to ``data/reconciliation/<target>/_history.jsonl``. Composing
    both gives the three-way assert ADR-013 phase 4 calls for — fold ↔ snapshot
    ↔ broker — without re-implementing any broker I/O here.

    Returns the latest history row ({clean, balance_diff_cents, ...}) or None
    when no reconciliation has run for this domain (most paper books have no
    broker leg; only broker-backed books do) OR when the latest verdict is
    STALE (> ``BROKER_LEG_STALE_DAYS`` old) — a frozen verdict from a retired
    or stalled reconcile job must not pin this soak red forever.
    """
    target = _BROKER_LEG_TARGETS.get(domain)
    if target is None:
        return None
    hist = data_dir / "reconciliation" / target / "_history.jsonl"
    if not hist.is_file():
        return None
    try:
        lines = [ln for ln in hist.read_text().splitlines() if ln.strip()]
        if not lines:
            return None
        row = json.loads(lines[-1])
    except (OSError, ValueError):
        return None
    # Staleness guard: ignore a verdict older than BROKER_LEG_STALE_DAYS so a
    # frozen last-row from a stopped reconcile job can't pin the soak red.
    ts_raw = row.get("ts") or row.get("date")
    if ts_raw:
        try:
            ts = datetime.fromisoformat(str(ts_raw))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            cur = now or datetime.now(UTC)
            if (cur - ts).days > BROKER_LEG_STALE_DAYS:
                logger.debug(
                    "broker leg for %s is stale (%s, > %dd) — ignoring",
                    domain,
                    ts_raw,
                    BROKER_LEG_STALE_DAYS,
                )
                return None
        except ValueError:
            pass  # unparseable timestamp → fall through and use the row
    return {
        "clean": bool(row.get("clean")),
        "balance_diff_cents": int(row.get("balance_diff_cents") or 0),
        "n_mismatches": int(row.get("n_mismatches") or 0),
        "date": row.get("date"),
    }


# The 7 keys PnLTracker.from_checkpoint() requires (pnl_tracker.py::_required).
# A file carrying ANY of these has a (partial) PnLTracker shape and must NOT be
# clean-skipped as foreign — it has to reach the strict loader and fail loudly.
_PNL_TRACKER_KEYS = frozenset(
    {
        "initial_equity_cents",
        "winning_trades",
        "cash_cents",
        "day_start_equity_cents",
        "realized_pnl_cents",
        "trade_count",
        "unrealized_pnl_cents",
    }
)

# The unambiguous structural core of the equities-value cohort's dollar ledger
# (equities_value.py::_save_ledger writes {cash, holdings, nav_history,
# realized_cents, max_holding_days, model_dir}). All three required together —
# none is naming-adjacent to a PnLTracker key, so the conjunction is a strong
# foreign signature (`cash` is intentionally excluded: too generic). `realized_cents`
# alone is naming-adjacent to `realized_pnl_cents`, so it is NEVER sufficient.
_FOREIGN_LEDGER_CORE = frozenset({"holdings", "nav_history", "realized_cents"})


def _is_foreign_ledger_schema(raw: Any) -> bool:
    """True for a non-PnLTracker, non-residual-snapshot ledger the soak must
    SKIP rather than fail to load.

    The equities-value cohort's INTERNAL dollar ledger
    (``data/equities_value_<H>d_ledger.json``) is the strategy's private working
    book — ``{cash, holdings, nav_history, realized_cents}`` — NOT a soak target.
    Its realized total is already folded via the cohort's residual snapshot
    (``data/paper_equities_<H>d_state.json``, which carries ``realized_pnl_cents``
    and is discovered by the main ``paper_*_state.json`` glob). The internal
    ledger carries NONE of the 7 PnLTracker keys and persists realized under
    ``realized_cents`` (NOT ``realized_pnl_cents``), so it matches neither fold
    branch. Without this guard it fell through to ``PnLTracker.from_checkpoint``,
    which raised a spurious "missing keys" pseudo-skip that reads like a load
    failure in the service log (the reported symptom) and is a hard FAILURE under
    the ``--require-all`` cutover gate.

    Tight on purpose (two conditions, both required):

    1. **No PnLTracker-key overlap.** A file sharing ANY of ``_PNL_TRACKER_KEYS``
       has a partial checkpoint shape — including the dangerous typo case where a
       key-name bug wrote ``realized_cents`` *alongside* (or instead of) the real
       keys — and must fall through to the strict loader so the corruption the
       soak exists to catch is NOT silently clean-skipped.
    2. **Strong foreign signature.** Require the whole ``_FOREIGN_LEDGER_CORE``
       set, not an OR-of-one — ``realized_cents`` alone is naming-adjacent to
       ``realized_pnl_cents`` and must never be sufficient on its own.
    """
    if not isinstance(raw, dict):
        return False
    keys = raw.keys()
    if _PNL_TRACKER_KEYS & keys:
        # Any tracker-key overlap → NOT foreign; let it fail strictly.
        return False
    return _FOREIGN_LEDGER_CORE <= keys


def _soak_one_book(
    state_path: Path,
    domain: str,
    *,
    tolerance_cents: int,
    db: object | None,
    account: str = "paper",
) -> dict[str, Any]:
    """Fold + compare a single book. Returns a result dict (never raises).

    ``account`` selects which ledger book to fold against ('paper' or 'live',
    ADR-013 A1) — a live trader's events live under account='live'.
    """
    from sibyl.learning.paper_ledger import fold_matches_tracker, fold_realized_matches
    from sibyl.monitoring.pnl_tracker import PnLTracker

    try:
        raw = json.loads(state_path.read_text())
    except Exception as exc:  # noqa: BLE001 — corrupt file shouldn't abort the sweep
        return {"book": state_path.name, "domain": domain, "ok": True, "skipped": f"read: {exc}"}

    # A residual snapshot (equities Alpaca, copy book) persists only a realized
    # total — NOT a PnLTracker checkpoint — so it gets the realized-only fold
    # compare (ADR-013 phase 3). Discriminator sharpened 2026-07-12 (panel
    # round): a residual book's hand-rolled state dict can LOOK like a tracker
    # (the vrp book carries cash_cents/day_start_equity_cents keys while its
    # cash never moves — equity = initial + realized + unrealized), which
    # mis-routed it to the full fold and pinned the soak red at exactly
    # -realized (the vrp −105c of 2026-07-10..12, realized agreeing exactly).
    # ``cumulative_fees_cents`` is written UNCONDITIONALLY by
    # PnLTracker.save_checkpoint and absent from every hand-rolled residual
    # dict, so its presence is the true "this file was written by a
    # PnLTracker" signature. Deliberately NOT event-content routing — a
    # freshly-seeded real tracker's log is all-adjustment too, and hiding its
    # cash compare would be a real-drift blind spot.
    is_tracker_ckpt = (
        isinstance(raw, dict)
        and "cash_cents" in raw
        and "day_start_equity_cents" in raw
        and "cumulative_fees_cents" in raw
    )
    if not is_tracker_ckpt and isinstance(raw, dict) and "realized_pnl_cents" in raw:
        ok, detail = fold_realized_matches(
            domain,
            int(raw.get("realized_pnl_cents") or 0),
            tolerance_cents=tolerance_cents,
            account=account,
            db=db,
        )
    elif not is_tracker_ckpt and _is_foreign_ledger_schema(raw):
        # Foreign-schema private ledger (e.g. the equities-value cohort's dollar
        # book equities_value_<H>d_ledger.json) — NOT a soak target. Skip CLEANLY
        # (ok, foreign_schema) instead of feeding it to PnLTracker.from_checkpoint,
        # which raised the misleading "missing keys" pseudo-skip in the service
        # log and is a hard FAILURE under the --require-all cutover gate. The
        # foreign_schema flag exempts it from --require-all (see main()).
        return {
            "book": state_path.name,
            "domain": domain,
            "ok": True,
            "skipped": "foreign-schema ledger (not a PnLTracker checkpoint)",
            "foreign_schema": True,
        }
    else:
        try:
            tracker = PnLTracker.from_checkpoint(state_path)
        except Exception as exc:  # noqa: BLE001 — a corrupt book shouldn't abort the sweep
            return {
                "book": state_path.name,
                "domain": domain,
                "ok": True,
                "skipped": f"load: {exc}",
            }
        ok, detail = fold_matches_tracker(
            domain, tracker, tolerance_cents=tolerance_cents, account=account, db=db
        )

    detail = dict(detail)
    detail["book"] = state_path.name
    detail.setdefault("domain", domain)
    detail["account"] = account
    detail["ok"] = ok
    return detail


def run_soak(
    data_dir: Path | None = None,
    *,
    tolerance_cents: int = 5,
    db: object | None = None,
    include_copy_book: bool = True,
    include_live_books: bool = True,
    include_equities_value: bool = True,
    exclude: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Fold the shadow log per book and compare to the live tracker/snapshot.

    Pure + side-effect-free (no webhook, no exit) so it is unit-testable.
    Returns one result dict per discovered book; ``ok=False`` flags drift,
    ``skipped`` set when the log is empty / PG is unavailable. Covers every
    ``data/paper_*_state.json`` book plus the copy-trade book (which lives
    outside data/), so all non-LiveTrader money paths are validated.
    """
    data_dir = data_dir or _data_dir()
    results: list[dict[str, Any]] = []
    for state_path in sorted(data_dir.glob("paper_*_state.json")):
        # The copy book may also be mirrored into data/ (gmk syncs
        # /opt/sibyl/shared/state → data/). It is handled ONCE below via the
        # explicit copy path with domain="copy" — the domain the producer
        # (copy_cli._shadow_ledger_copy_realized) actually writes. Skipping it
        # here avoids a spurious second entry under domain="copy_trader" (the
        # filename-derived name) that would never match any logged events and
        # forever report a falsely-clean "skipped".
        if state_path.name == "paper_copy_trader_state.json":
            continue
        domain = _domain_from_state_filename(state_path.name)
        results.append(_soak_one_book(state_path, domain, tolerance_cents=tolerance_cents, db=db))

    if include_equities_value:
        for ev_path, ev_domain in _equities_value_ledgers(data_dir):
            results.append(
                _soak_one_book(ev_path, ev_domain, tolerance_cents=tolerance_cents, db=db)
            )

    if include_copy_book:
        copy_path = _copy_state_path()
        if copy_path.is_file():
            results.append(
                _soak_one_book(copy_path, "copy", tolerance_cents=tolerance_cents, db=db)
            )

    if include_live_books:
        for live_path, live_domain in _live_books(data_dir):
            if live_path.is_file():
                results.append(
                    _soak_one_book(
                        live_path,
                        live_domain,
                        tolerance_cents=tolerance_cents,
                        db=db,
                        account="live",
                    )
                )

    # Phase 4: attach the broker-reconciliation leg (snapshot ↔ broker) so a
    # single soak result expresses the full three-way assert. A book is only
    # ok if BOTH the fold leg (computed above) and the broker leg are clean.
    for r in results:
        leg = _broker_leg(r.get("domain", ""), data_dir)
        if leg is not None:
            r["broker_leg"] = leg
            if not leg["clean"]:
                r["ok"] = False

    # Tag books that are deliberately out of the cutover gate (PR-C audit): a
    # skipped/empty log on these is EXPECTED, so --require-all won't fail on them.
    excluded = _DEFAULT_EXCLUDED if exclude is None else exclude
    for r in results:
        reason = excluded.get(r.get("domain", ""))
        if reason is not None:
            r["excluded"] = reason
    return results


def _fire_webhook(drifted: list[dict[str, Any]]) -> None:
    """Alert on drifted books; best-effort (swallow failures)."""
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        notifier = WebhookNotifier.from_env()
        books = ", ".join(
            f"{d.get('domain')}(Δcash={d.get('cash_delta_cents')}c,"
            f"Δreal={d.get('realized_delta_cents')}c)"
            for d in drifted
        )
        # GRADUATION (operator directive, 2026-07-30): while the fold is a
        # SHADOW (ADR-013 phase 2) a mismatch means "the fold isn't trusted
        # yet" -> warning. Once SIBYL_PAPER_LEDGER_CANONICAL=1 the fold IS the
        # money source-of-truth, so a mismatch is a books-disagree fault and
        # pages critical (the registry default for ledger_drift). This is the
        # scheduler the deferred-graduations sweep found missing: the flip is
        # now automatic with the cutover instead of living in a comment.
        canonical = os.environ.get("SIBYL_PAPER_LEDGER_CANONICAL") == "1"
        notifier.notify_sync(
            "ledger_drift",
            f"paper-ledger {'CANONICAL' if canonical else 'shadow'} fold MISMATCH "
            f"on {len(drifted)} book(s): {books}",
            {"drifted": drifted, "canonical": canonical},
            severity="critical" if canonical else "warning",
        )
    except Exception as exc:  # noqa: BLE001 — best-effort alerting
        logger.warning("ledger-soak webhook dispatch failed: %s", exc)


class _UsageExits64Parser(argparse.ArgumentParser):
    """argparse exits 2 on usage errors, but 2 means DETECTION in this script's
    exit vocabulary — a typo'd flag in the unit's ExecStart would read as
    "drift detected" to every ExecMainStatus consumer. Usage errors exit 64
    (BSD EX_USAGE), which carries no detector meaning."""

    def error(self, message: str) -> NoReturn:  # type: ignore[override]
        self.print_usage(sys.stderr)
        self.exit(64, f"{self.prog}: error: {message}\n")


def main(argv: list[str] | None = None) -> int:
    p = _UsageExits64Parser(description=__doc__.split("\n")[0])
    p.add_argument("--tolerance", type=int, default=5, help="Max |residual| cents per book.")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")
    p.add_argument("--no-webhook", action="store_true", help="Skip webhook on drift.")
    p.add_argument(
        "--require-all",
        action="store_true",
        help=(
            "Phase-7 cutover gate: a 'skipped' book (empty log) is treated as a "
            "FAILURE, not a pass. Run this immediately before flipping "
            "SIBYL_PAPER_LEDGER_CANONICAL=1 — it asserts EVERY book has a "
            "non-empty, matching log, so cutover can't proceed on partial data."
        ),
    )
    p.add_argument(
        "--exclude",
        default="",
        help=(
            "Comma-separated domains to exclude from the --require-all gate (added "
            f"to the defaults: {','.join(sorted(_DEFAULT_EXCLUDED))}). An excluded "
            "book's empty log is expected, not a cutover blocker."
        ),
    )
    args = p.parse_args(argv)

    exclude = dict(_DEFAULT_EXCLUDED)
    for dom in args.exclude.split(","):
        dom = dom.strip()
        if dom:
            exclude.setdefault(dom, "operator --exclude")

    results = run_soak(tolerance_cents=args.tolerance, exclude=exclude)
    drifted = [r for r in results if not r.get("ok")]
    # audit M2: a book with an empty log folds to (True, {skipped}) — a vacuous
    # pass. If EVERY book is skipped the soak validates nothing, yet returned a
    # silent green, making "not running" (shadow producer off) indistinguishable
    # from "everything reconciles". Surface that as a YELLOW health state.
    n_skipped = sum(1 for r in results if "skipped" in r)
    all_skipped = bool(results) and n_skipped == len(results)
    health = "yellow" if (all_skipped and not args.require_all) else "green"
    if all_skipped and not args.require_all:
        logger.warning(
            "paper-ledger soak is VACUOUS: all %d book(s) have empty logs "
            "(shadow producer SIBYL_PAPER_LEDGER_SHADOW likely off) — the "
            "fold-vs-tracker reconcile is not validating anything.",
            len(results),
        )
    if args.require_all:
        # A skipped book (empty log) is acceptable during the soak but NOT at
        # the cutover gate — cutover on a partial log is exactly the
        # clobber-risk reconcile_on_boot's completeness guard protects against.
        # EXCEPT books deliberately excluded (no money to reconcile) — their
        # empty log is expected (PR-C audit) — and foreign-schema ledgers, which
        # are intentional clean-skips (not soak targets, no log to complete).
        skipped = [
            r
            for r in results
            if "skipped" in r and "excluded" not in r and not r.get("foreign_schema")
        ]
        for r in skipped:
            if r not in drifted:
                drifted.append(r)

    if args.as_json:
        print(
            json.dumps(
                {
                    "results": results,
                    "n_drifted": len(drifted),
                    "n_skipped": n_skipped,
                    "n_excluded": sum(1 for r in results if "excluded" in r),
                    "all_skipped": all_skipped,
                    "health": health,
                },
                indent=2,
                default=str,
            )
        )
    else:
        for r in results:
            if "excluded" in r:
                logger.info("%s: excluded from gate (%s)", r["book"], r["excluded"])
            elif "skipped" in r:
                logger.info("%s: skipped (%s)", r["book"], r["skipped"])
            elif r["ok"]:
                logger.info(
                    "%s: OK (%d events, Δcash=%dc Δreal=%dc)",
                    r["book"],
                    r.get("n_events", 0),
                    r.get("cash_delta_cents", 0),
                    r.get("realized_delta_cents", 0),
                )
            else:
                logger.warning(
                    "%s: DRIFT Δcash=%dc Δreal=%dc",
                    r["book"],
                    r.get("cash_delta_cents", 0),
                    r.get("realized_delta_cents", 0),
                )

    if drifted:
        if not args.no_webhook:
            _fire_webhook(drifted)
        # DETECTION exits 2, never 1: exit 1 is reserved for a broken
        # instrument (an unhandled crash), so ExecMainStatus alone tells ops
        # "the soak found drift" from "the soak itself is broken".
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
