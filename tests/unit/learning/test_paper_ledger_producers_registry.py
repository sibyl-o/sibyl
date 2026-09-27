"""Pin the set of paper-ledger producers (ADR-013 §120 revisit trigger).

ADR-013 makes ``paper_ledger_events`` the single canonical money source; every
other money figure must be a projection of it. The revisit trigger says: "a new
money-bearing store that is neither a log producer nor a labelled projection is
a regression — add a CI test pinning 'no new independent money tally'."

This is that test. It greps the tree for callers of the two canonical ledger
WRITE primitives — ``paper_ledger.append_event`` (single-event producer) and
``paper_ledger.reseed_events`` (atomic clear+re-seed, added with the operator
reseed tool) — and asserts the set matches a known allowlist. A new writer is
fine — but it must be added here deliberately (forcing the author to confirm
it's a real ledger writer, not an accidental second tally), and removing one
flags a regression of the canonical-source design.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]

# Files allowed to append to the canonical ledger. Each is a deliberate
# producer wired in ADR-013 phases 2-3. Adding a row here is the explicit
# sign-off that a new money path is a real ledger producer.
_ALLOWED_PRODUCERS = {
    "src/sibyl/execution/live_trader.py",  # phase 2: fill + settlement producers
    "scripts/paper_equities.py",  # phase 3: equities residual 'adjustment' producer
    "src/sibyl/cli/copy_cli.py",  # phase 3 follow-up: copy-book 'adjustment' producer
    "scripts/paper_ledger_seed.py",  # cutover: one-shot backfill of empty books
    "src/sibyl/learning/paper_ledger_mtm.py",  # A2: futures daily-MTM 'mtm' producer
    "scripts/paper_vrp.py",  # PR-C: VRP residual-book 'adjustment' producer
    "scripts/paper_mm_kalshi.py",  # PR-C: economics/crypto MM residual 'adjustment' producer
    "src/sibyl/trading/equities_value.py",  # cohort value-rebalance residual 'adjustment' producer
    # reseed_events writers (atomic clear+re-seed; re-baseline the SHADOW log to
    # the canonical checkpoint — not a new money tally):
    "scripts/paper_ledger_reseed.py",  # operator tool: re-baseline a drifted shadow log
    "src/sibyl/cli/factory.py",  # boot-time shadow self-heal (_shadow_reseed_on_boot)
    # #2358 operator action: writes each restatement as a keyed `adjustment`, the
    # bankroll re-seed's audit row (realized NULL, so no money in the fold), and
    # re-baselines paper-weather through reseed_events. It inserts directly rather
    # than through append_events_atomic, because that writer is fail-soft and opens
    # its own transaction, while the restatement insert must share one with the
    # FOR UPDATE lock on the settles it restates, and must raise on failure.
    "scripts/restate_paper_books_from_venue.py",
    # The module that DEFINES append_event/reseed_events is not itself a
    # producer, but the grep matches its def/usage — allow it.
    "src/sibyl/learning/paper_ledger.py",
}


def _files_calling_append_event() -> set[str]:
    """All src/ + scripts/ files that WRITE the canonical ledger — i.e. reference
    ``append_event`` or ``reseed_events`` (excluding tests)."""
    out = subprocess.run(
        ["git", "grep", "-lE", "append_event|reseed_events", "--", "src/", "scripts/"],
        cwd=_REPO,
        capture_output=True,
        text=True,
    )
    files = {line.strip() for line in out.stdout.splitlines() if line.strip()}
    # Exclude any test files that slipped into src/scripts (none expected).
    return {f for f in files if "test" not in Path(f).name}


def test_no_unexpected_ledger_producers() -> None:
    actual = _files_calling_append_event()
    unexpected = actual - _ALLOWED_PRODUCERS
    assert not unexpected, (
        "New paper-ledger producer(s) not in the ADR-013 §120 allowlist: "
        f"{sorted(unexpected)}. If this is a deliberate, real ledger producer, "
        "add it to _ALLOWED_PRODUCERS. If it's an accidental second money tally, "
        "it violates the canonical-source invariant — route it through an "
        "existing producer or scope it out."
    )


def test_allowlisted_producers_still_present() -> None:
    """A removed producer is also a regression worth surfacing."""
    actual = _files_calling_append_event()
    missing = _ALLOWED_PRODUCERS - actual
    assert not missing, (
        f"Expected ledger producer(s) no longer reference append_event: {sorted(missing)}. "
        "If intentionally removed, update _ALLOWED_PRODUCERS + ADR-013 phase 3."
    )
