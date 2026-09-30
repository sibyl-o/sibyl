"""Pin the set of files that touch a restatement key (#2358 round 6).

A restatement row is keyed ``<settle key>:venue_restatement``. The boot refuses a paper book
whose checkpoint has booked a restatement and no ``:bankroll_reseed:`` key: that is the
action in flight (S2-S4, ``paper_ledger.checkpoint_in_flight``). So a NEW writer of
restatement keys that does not also book the re-seed completion marker would strand its book
at every boot. It must trip this test and be reviewed. Like the ledger-producer registry
(``test_paper_ledger_producers_registry.py``), a new file here is fine only when added on
purpose, with its role.

Code only: a doc naming the suffix writes nothing.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]

_ALLOWED = {
    # builds the keys (restatement_key) and prices the settles they restate
    "src/sibyl/learning/account_reconciliation.py",
    # THE writer: the #2358 operator action, which also books the :bankroll_reseed:
    # completion marker in the same action
    "scripts/restate_paper_books_from_venue.py",
    # the suffix's definition and its readers (is_checkpoint_keyed, checkpoint_in_flight)
    "src/sibyl/learning/paper_ledger.py",
    # a READER: R3 counts a DISAGREE as reconciled when the ledger holds its restatement
    "scripts/check_r3.py",
}


def _touching() -> set[str]:
    out = subprocess.run(
        [
            "git",
            "grep",
            "-lE",
            r"restatement_key\(|RESTATEMENT_KEY_SUFFIX|venue_restatement",
            "--",
            # git's `*` crosses `/`: every .py under src/ and scripts/, and every script .sh.
            "src/*.py",
            "scripts/*.py",
            "scripts/*.sh",
        ],
        cwd=_REPO,
        capture_output=True,
        text=True,
    )
    return {line.strip() for line in out.stdout.splitlines() if line.strip()}


def test_no_new_file_touches_a_restatement_key():
    unexpected = _touching() - _ALLOWED
    assert not unexpected, (
        f"new file(s) touching restatement keys: {sorted(unexpected)}. A writer that does not "
        "also book the ':bankroll_reseed:' completion marker strands its book at boot "
        "(paper_ledger.checkpoint_in_flight). Review it, then add it here with its role."
    )


def test_the_known_files_still_touch_it():
    missing = _ALLOWED - _touching()
    assert not missing, f"no longer touching restatement keys: {sorted(missing)}; update the pin"
