"""Re-baseline a DRIFTED paper-ledger shadow log from its canonical checkpoint.

ADR-013 phase 4: ``paper_ledger_soak.py`` folds the ``paper_ledger_events`` log
into a fresh ``PnLTracker`` and asserts it reproduces the live checkpoint. When
the live producers miss an event (un-instrumented close/settlement) or a book
was reset after seeding, the log DRIFTS — the fold no longer matches and the
soak (correctly) fails. The 2026-06-05 per-book forensic confirmed the canonical
checkpoints are INTERNALLY CONSISTENT (``cash + open_cost - realized == initial``
holds for every book); only the SHADOW log diverged. The fix is therefore to
clear each drifted log and re-seed it from its consistent checkpoint.

``paper_ledger_seed.py`` deliberately refuses a NON-empty log (re-seeding open
positions on top of existing events would double-count). This tool is the
operator counterpart: it CLEARS then re-seeds, atomically, AND verifies the
re-seeded events fold back to the checkpoint BEFORE writing — refusing the write
if they don't. It is shadow-only: it never touches a canonical ``PnLTracker``
checkpoint or the trading path. The soak failing is it correctly surfacing the
divergence; this re-baselines the monitor to the truth.

Safety:
- DRY-RUN by default. ``--execute`` performs the prod-DB write (DELETE + INSERT
  in one transaction via ``reseed_events``).
- Pure fold-verify gate: a book whose seed does NOT reproduce its checkpoint
  (cash/realized beyond ``--tolerance``) is ``refused`` — never written. This
  cannot happen for a consistent checkpoint, but guards a future inconsistent one.
- Requires an explicit ``--domain`` or ``--all`` — no accidental bulk reseed.

Examples::

    uv run python scripts/paper_ledger_reseed.py --domain economics            # preview one book
    uv run python scripts/paper_ledger_reseed.py --all --json                  # preview every book
    uv run python scripts/paper_ledger_reseed.py --domain economics --execute  # WRITE one book
    uv run python scripts/paper_ledger_reseed.py --all --execute               # WRITE every book
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Reuse the seed tool's event-builder + the soak's book-discovery so the reseed
# emits IDENTICAL events to the empty-log seed and targets the SAME books the
# soak checks (all three live in scripts/, so these are sibling imports resolved
# via sys.path[0]).
from paper_ledger_seed import build_seed_events  # type: ignore[import-not-found]
from paper_ledger_soak import (  # type: ignore[import-not-found]
    _DEFAULT_EXCLUDED,
    _copy_state_path,
    _data_dir,
    _domain_from_state_filename,
    _live_books,
)


def _verify_fold(
    events: list[Any], meta: dict[str, Any], tolerance_cents: int
) -> tuple[bool, dict]:
    """PURE check (no DB): does folding the about-to-be-written events reproduce
    the checkpoint? For a tracker book compare cash AND realized; for a realized
    residual compare realized only. Mirrors what the soak asserts post-write."""
    from sibyl.learning.paper_ledger import fold_to_tracker

    if meta.get("kind") == "tracker":
        tr = meta["tracker"]
        folded = fold_to_tracker(events, tr._initial_equity_cents)  # noqa: SLF001
        cash_delta = folded._cash_cents - tr._cash_cents  # noqa: SLF001
        realized_delta = folded.realized_pnl_cents - tr.realized_pnl_cents
        ok = abs(cash_delta) <= tolerance_cents and abs(realized_delta) <= tolerance_cents
        return ok, {
            "ckpt_cash_cents": tr._cash_cents,  # noqa: SLF001
            "fold_cash_cents": folded._cash_cents,  # noqa: SLF001
            "cash_delta_cents": cash_delta,
            "ckpt_realized_cents": tr.realized_pnl_cents,
            "fold_realized_cents": folded.realized_pnl_cents,
            "realized_delta_cents": realized_delta,
        }
    # realized residual (equities Alpaca / copy) — realized-only
    expected = int(meta.get("realized_cents", 0))
    folded = fold_to_tracker(events, 0)
    realized_delta = folded.realized_pnl_cents - expected
    ok = abs(realized_delta) <= tolerance_cents
    return ok, {
        "ckpt_realized_cents": expected,
        "fold_realized_cents": folded.realized_pnl_cents,
        "realized_delta_cents": realized_delta,
        "cash_delta_cents": 0,
    }


def reseed_one_book(
    state_path: Path,
    domain: str,
    *,
    occurred_at: datetime,
    account: str = "paper",
    tolerance_cents: int = 5,
    execute: bool = False,
    db: object | None = None,
) -> dict[str, Any]:
    """Clear + re-seed one book's log from its checkpoint. Never raises.

    ``action``: ``reseeded`` (wrote) / ``dry-run`` (would write, verify passed)
    / ``refused`` (verify FAILED, or an operator action is in flight — not
    written) / ``error`` / ``skipped``.
    """
    from sibyl.learning.paper_ledger import (
        RESEED_REASON_OPERATOR,
        load_events,
        reseed_events,
    )

    result: dict[str, Any] = {
        "book": state_path.name,
        "domain": domain,
        "account": account,
        "action": "reseed",
        "n_existing": 0,
        "n_seed": 0,
    }
    existing = load_events(domain, account=account, db=db)
    result["n_existing"] = len(existing)

    events, meta = build_seed_events(state_path, domain, occurred_at, account=account, log=existing)
    if meta["action"] != "build":
        # an operator action in flight is a REFUSAL, never a skip (#2358 round 4)
        result["action"] = {"error": "error", "refused": "refused"}.get(meta["action"], "skipped")
        result["reason"] = meta.get("reason", "")
        return result
    if meta.get("genesis"):
        result["genesis"] = True

    ok, detail = _verify_fold(events, meta, tolerance_cents)
    result.update(detail)
    result["n_seed"] = len(events)
    result["verify_ok"] = ok
    if not ok:
        result["action"] = "refused"
        result["reason"] = "seed does NOT fold back to the checkpoint — not writing"
        return result

    if execute:
        try:
            # STAMPED as an operator action, not left to default "unspecified".
            # `reseed_count_for_book` counts only `boot_drift` batches, so this
            # repair does not arm the boot-path recurrence breaker against the
            # book being repaired.
            inserted = reseed_events(
                domain, events, account=account, reason=RESEED_REASON_OPERATOR, db=db
            )
        except Exception as exc:  # noqa: BLE001 — surface a failed reseed; txn already rolled back
            result["action"] = "error"
            result["reason"] = f"write: {exc}"
            return result
        result["action"] = "reseeded"
        result["n_inserted"] = inserted
    else:
        result["action"] = "dry-run"
    return result


def run_reseed(
    data_dir: Path | None = None,
    *,
    only_domain: str | None = None,
    execute: bool = False,
    tolerance_cents: int = 5,
    db: object | None = None,
) -> list[dict[str, Any]]:
    """Reseed ``only_domain`` (operator opt-in) or every soak-tracked book.

    Discovery mirrors ``paper_ledger_seed.run_seed`` exactly so the books here
    are the books the soak checks. ``--all`` (``only_domain is None``) skips the
    cutover-excluded books; an explicit ``--domain`` on one overrides.
    """
    data_dir = data_dir or _data_dir()
    occurred_at = datetime.now(UTC)
    results: list[dict[str, Any]] = []

    def _maybe(state_path: Path, domain: str, account: str = "paper") -> None:
        if only_domain and domain != only_domain:
            return
        if not only_domain and domain in _DEFAULT_EXCLUDED:
            results.append(
                {
                    "book": state_path.name,
                    "domain": domain,
                    "account": account,
                    "action": "skipped",
                    "reason": f"excluded ({_DEFAULT_EXCLUDED[domain]})",
                    "n_existing": 0,
                    "n_seed": 0,
                }
            )
            return
        results.append(
            reseed_one_book(
                state_path,
                domain,
                occurred_at=occurred_at,
                account=account,
                tolerance_cents=tolerance_cents,
                execute=execute,
                db=db,
            )
        )

    for state_path in sorted(data_dir.glob("paper_*_state.json")):
        if state_path.name == "paper_copy_trader_state.json":
            continue
        _maybe(state_path, _domain_from_state_filename(state_path.name))

    copy_path = _copy_state_path()
    if copy_path.is_file():
        _maybe(copy_path, "copy")

    for live_path, live_domain in _live_books(data_dir):
        if live_path.is_file():
            _maybe(live_path, live_domain, account="live")

    return results


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument(
        "--domain", default=None, help="Reseed only this book (e.g. economics, equities_250d)."
    )
    g.add_argument("--all", action="store_true", help="Reseed every soak-tracked book.")
    # QUARANTINE (migration 062). Reseeds preserve what they delete; these are the
    # two operations that make that preservation usable rather than merely stored.
    g.add_argument(
        "--list-quarantine",
        action="store_true",
        help="List reseed batches held in quarantine (newest first). Read-only.",
    )
    g.add_argument(
        "--restore-batch",
        metavar="BATCH_ID",
        default=None,
        help=(
            "REPLACE the live log for a book with a quarantined batch. Destructive "
            "(the displaced rows are preserved first); requires --execute."
        ),
    )
    p.add_argument(
        "--execute",
        action="store_true",
        help="Perform the prod-DB write (DELETE + re-seed). Omit for a dry-run preview.",
    )
    p.add_argument(
        "--tolerance", type=int, default=5, help="Fold-verify tolerance in cents (default 5)."
    )
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON.")
    args = p.parse_args(argv)

    # --- quarantine modes: read-only listing, and the restore ----------------
    if args.list_quarantine:
        from sibyl.learning.paper_ledger import list_quarantine_batches

        try:
            batches = list_quarantine_batches()
        except Exception as exc:  # noqa: BLE001 — an empty list must not mean "broken"
            print(f"cannot read the quarantine: {exc}")
            return 1
        if args.as_json:
            print(json.dumps(batches, indent=2, default=str))
        elif not batches:
            print("no quarantined reseed batches")
        else:
            print(f"{len(batches)} quarantined reseed batch(es), newest first:\n")
            for b in batches:
                print(
                    f"  {b['reseed_at']}  {b['domain']:<20} {b['reason']:<16} "
                    f"{b['rows_displaced']:>5} row(s)  {b['batch_id']}"
                )
            print("\nrestore one with:  --restore-batch <BATCH_ID>")
        return 0

    if args.restore_batch:
        from sibyl.learning.paper_ledger import (
            list_quarantine_batches,
            restore_quarantined_batch,
        )

        # --execute GATED, same as a reseed. An earlier version was not, on the
        # reasoning that restore was additive and idempotent so the worst case was
        # a no-op. That reasoning died when restore became replace-with-
        # preservation to stop it double-counting: it now DELETES the live log
        # before re-inserting. Same destructiveness, same catch.
        try:
            batches = {b["batch_id"]: b for b in list_quarantine_batches()}
        except Exception as exc:  # noqa: BLE001 — surface it rather than guess
            print(f"cannot read the quarantine: {exc}")
            return 1
        target = batches.get(args.restore_batch)
        if target is None:
            print(f"no quarantine batch {args.restore_batch!r} — try --list-quarantine")
            return 1
        if not args.execute:
            print(
                f"DRY-RUN: would REPLACE the live log for {target['domain']}/"
                f"{target['account']} with {target['rows_displaced']} row(s) from "
                f"batch {args.restore_batch} ({target['reason']}, "
                f"{target['reseed_at']}).\n"
                "The rows currently live would be preserved under a new "
                "'restore_supersede' batch first, so this is reversible.\n"
                "Re-run with --execute to perform it."
            )
            return 0
        try:
            n = restore_quarantined_batch(args.restore_batch)
        except Exception as exc:  # noqa: BLE001 — surface it; the txn rolled back
            print(f"restore FAILED: {exc}")
            return 1
        print(f"restored {n} row(s) from batch {args.restore_batch}")
        return 0

    results = run_reseed(
        only_domain=args.domain, execute=args.execute, tolerance_cents=args.tolerance
    )

    n_refused = sum(1 for r in results if r["action"] == "refused")
    n_errors = sum(1 for r in results if r["action"] == "error")
    n_written = sum(1 for r in results if r["action"] == "reseeded")
    n_preview = sum(1 for r in results if r["action"] == "dry-run")

    if args.as_json:
        print(json.dumps({"results": results, "refused": n_refused, "errors": n_errors}, indent=2))
    else:
        mode = "EXECUTE" if args.execute else "DRY-RUN"
        print(f"paper-ledger reseed [{mode}]  tolerance={args.tolerance}¢\n")
        for r in results:
            if r["action"] in ("skipped",):
                print(f"  - {r['domain']:16} SKIP   {r.get('reason', '')}")
                continue
            cd = r.get("cash_delta_cents", "—")
            rd = r.get("realized_delta_cents", "—")
            tag = {
                "reseeded": "WROTE ",
                "dry-run": "would ",
                "refused": "REFUSE",
                "error": "ERROR ",
            }.get(r["action"], r["action"])
            extra = f"  ({r['reason']})" if r.get("reason") else ""
            print(
                f"  - {r['domain']:16} {tag} clear {r['n_existing']:>4} → seed {r['n_seed']:>4}"
                f"  | fold Δcash={cd} Δreal={rd}{extra}"
            )
        print(
            f"\n{mode}: {n_written} written, {n_preview} previewed, "
            f"{n_refused} refused, {n_errors} errors"
        )

    # Non-zero exit if any book was refused (verify failed) or errored — so an
    # operator / CI step notices a reseed that could not be made consistent.
    return 1 if (n_refused or n_errors) else 0


if __name__ == "__main__":
    sys.exit(main())
