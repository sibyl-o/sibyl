"""The restore script must pick the newest PUBLISHED backup release.

This exists because the bug it guards is invisible to an end-to-end restore.
`scripts/restore_db_from_github.sh` selects a release with a jq filter; on
2026-09-20 that filter keyed on `createdAt`, which GitHub reports as the date of
the COMMIT the tag points at, not the publish time. A backup repo's HEAD rarely
moves, so every release reports the SAME `createdAt` and `max_by` picks
arbitrarily among the ties.

The reason it needs a unit test rather than a drill: the backup repo currently
holds exactly ONE release, so `max_by(.createdAt)`, `max_by(.publishedAt)` and
even `min_by(.publishedAt)` all return the same tag. Every restore, gate and
end-to-end run passes identically under all three. Reverting the fix is a
mutation that survives the entire suite — unless something exercises the filter
against more than one release, which is what this does.

The filter is READ OUT OF THE SCRIPT rather than copied here, so this fails on
behaviour when the script changes, not on a string comparison drifting.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "restore_db_from_github.sh"

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")


def _filter_from_script() -> str:
    """The live `--jq '...'` expression used for release selection."""
    text = SCRIPT.read_text()
    match = re.search(r"--jq '(\[\.\[\].*?max_by.*?)'", text, re.DOTALL)
    assert match, "release-selection --jq filter not found in the script"
    return match.group(1)


def _select(releases: list[dict]) -> str | None:
    proc = subprocess.run(
        ["jq", "-r", _filter_from_script()],
        input=json.dumps(releases),
        capture_output=True,
        text=True,
        check=True,
    )
    out = proc.stdout.strip()
    return None if out == "null" else out


def _release(tag: str, created: str, published: str, draft: bool = False) -> dict:
    return {"tagName": tag, "createdAt": created, "publishedAt": published, "isDraft": draft}


# Every release points at the same commit, so createdAt is identical across all
# of them — the exact shape that makes max_by(.createdAt) arbitrary.
SAME_COMMIT = "2026-07-10T21:33:58Z"


def test_picks_newest_published_when_created_dates_all_tie():
    """The regression guard. Under max_by(.createdAt) this is a coin flip."""
    selected = _select(
        [
            _release("backup-2026-07-12", SAME_COMMIT, "2026-07-12T04:03:16Z"),
            _release("backup-2026-09-20", SAME_COMMIT, "2026-09-20T04:03:16Z"),
            _release("backup-2026-08-16", SAME_COMMIT, "2026-08-16T04:03:16Z"),
        ]
    )
    assert selected == "backup-2026-09-20"


def test_newest_published_wins_even_when_created_order_disagrees():
    """createdAt and publishedAt actively disagree: publishedAt must decide.

    A release whose tag targets an OLDER commit can still be the newest backup.
    Keying on createdAt returns the wrong one here, so this fails on a revert
    rather than merely being unlucky about tie-break order.
    """
    selected = _select(
        [
            _release("backup-2026-09-20", "2026-07-10T21:33:58Z", "2026-09-20T04:03:16Z"),
            _release("backup-2026-07-12", "2026-08-30T12:00:00Z", "2026-07-12T04:03:16Z"),
        ]
    )
    assert selected == "backup-2026-09-20"


def test_drafts_are_excluded():
    """A draft is a partially-uploaded release; restoring it would be silent data loss."""
    selected = _select(
        [
            _release("backup-2026-09-20", SAME_COMMIT, "2026-09-20T04:03:16Z"),
            _release("backup-2026-09-27", SAME_COMMIT, "2026-09-27T04:03:16Z", draft=True),
        ]
    )
    assert selected == "backup-2026-09-20"


def test_non_backup_tags_are_ignored():
    selected = _select(
        [
            _release("v1.2.3", SAME_COMMIT, "2026-09-25T04:03:16Z"),
            _release("backup-2026-09-20", SAME_COMMIT, "2026-09-20T04:03:16Z"),
        ]
    )
    assert selected == "backup-2026-09-20"


def test_no_backup_releases_yields_null():
    """The script checks for 'null' and exits 1; that contract must hold."""
    assert _select([_release("v1.2.3", SAME_COMMIT, "2026-09-25T04:03:16Z")]) is None


def test_single_release_is_selected():
    """A control: this is the ONLY case the live repo exercises today.

    It passes under createdAt, publishedAt and min_by alike — which is precisely
    why it cannot be the whole test, and why it is labelled as a control.
    """
    assert _select([_release("backup-2026-09-20", SAME_COMMIT, "2026-09-20T04:03:16Z")]) == (
        "backup-2026-09-20"
    )
