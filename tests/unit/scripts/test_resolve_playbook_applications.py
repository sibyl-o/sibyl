"""Tests for scripts/resolve_playbook_applications.py.

Drives the pure decision core (``resolve_applications``) with fabricated
inputs — no gh, no PG. The conservative contract under test: success is never
credited without a merged PR + a quiet window; unknowable cases stay pending.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from resolve_playbook_applications import (  # noqa: E402
    QUIET_DAYS,
    resolve_applications,
    scan_artifacts,
)

NOW = datetime(2026, 8, 5, 12, 0, tzinfo=UTC)
T0 = NOW - timedelta(days=30)


def _art(**kw):
    base = {
        "signature": "kill_switch|drawdown|crypto",
        "created_at": T0,
        "pr_url": "https://github.com/o/r/pull/1",
        "pr_opened_at": T0,
    }
    base.update(kw)
    return base


def _resolve(pending, artifacts, pr_states, now=NOW, **kw):
    return resolve_applications(pending, artifacts, pr_states, now, **kw)


class TestDecisionTable:
    def test_merged_and_quiet_succeeds(self):
        out = _resolve(
            [(7, "trip:101", "")],
            {101: _art()},
            {
                "https://github.com/o/r/pull/1": {
                    "state": "MERGED",
                    "merged_at": T0 + timedelta(days=1),
                }
            },
        )
        assert [(r.playbook_id, r.status) for r in out] == [(7, "succeeded")]

    def test_merged_but_quiet_window_still_running_stays_pending(self):
        merged = NOW - timedelta(days=QUIET_DAYS - 1)
        out = _resolve(
            [(7, "trip:101", "")],
            {101: _art()},
            {"https://github.com/o/r/pull/1": {"state": "MERGED", "merged_at": merged}},
        )
        assert out == []

    def test_merged_but_recurred_after_merge_fails(self):
        merged = T0 + timedelta(days=1)
        arts = {
            101: _art(),
            # same signature, newer packet than the merge = the fix didn't hold
            102: _art(created_at=merged + timedelta(days=2), pr_url=None),
        }
        out = _resolve(
            [(7, "trip:101", "")],
            arts,
            {"https://github.com/o/r/pull/1": {"state": "MERGED", "merged_at": merged}},
        )
        assert [(r.playbook_id, r.status) for r in out] == [(7, "failed")]
        assert "recurred" in out[0].reason

    def test_closed_unmerged_fails(self):
        out = _resolve(
            [(7, "trip:101", "")],
            {101: _art()},
            {"https://github.com/o/r/pull/1": {"state": "CLOSED", "merged_at": None}},
        )
        assert [(r.status, "closed unmerged" in r.reason) for r in out] == [("failed", True)]

    def test_open_pr_stays_pending(self):
        out = _resolve(
            [(7, "trip:101", "")],
            {101: _art()},
            {"https://github.com/o/r/pull/1": {"state": "OPEN", "merged_at": None}},
        )
        assert out == []

    def test_gh_lookup_missing_stays_pending(self):
        assert _resolve([(7, "trip:101", "")], {101: _art()}, {}) == []

    def test_no_artifact_stays_pending(self):
        assert _resolve([(7, "trip:999", "")], {101: _art()}, {}) == []

    def test_investigation_only_with_recurrence_fails(self):
        arts = {
            101: _art(pr_url=None),
            102: _art(created_at=T0 + timedelta(days=3), pr_url=None),
        }
        out = _resolve([(7, "trip:101", "")], arts, {})
        assert [(r.status, "no fix PR" in r.reason) for r in out] == [("failed", True)]

    def test_investigation_only_same_day_echo_is_not_recurrence(self):
        # < MIN_RECURRENCE_GAP_DAYS after the packet: the dedup window's
        # business, not outcome evidence — stays pending.
        arts = {
            101: _art(pr_url=None),
            102: _art(created_at=T0 + timedelta(hours=12), pr_url=None),
        }
        assert _resolve([(7, "trip:101", "")], arts, {}) == []

    def test_investigation_only_quiet_stays_pending(self):
        assert _resolve([(7, "trip:101", "")], {101: _art(pr_url=None)}, {}) == []

    def test_malformed_refs_are_skipped(self):
        arts = {101: _art()}
        prs = {"https://github.com/o/r/pull/1": {"state": "MERGED", "merged_at": T0}}
        assert _resolve([(7, "lesson:5", ""), (8, "trip:abc", "")], arts, prs) == []

    def test_different_signature_is_not_a_recurrence(self):
        merged = T0 + timedelta(days=1)
        arts = {
            101: _art(),
            102: _art(
                signature="kill_switch|daily_loss|mlb",
                created_at=merged + timedelta(days=2),
                pr_url=None,
            ),
        }
        out = _resolve(
            [(7, "trip:101", "")],
            arts,
            {"https://github.com/o/r/pull/1": {"state": "MERGED", "merged_at": merged}},
        )
        assert [r.status for r in out] == ["succeeded"]


class TestScanArtifacts:
    def test_scan_reads_packets_and_falls_back_to_mtime(self, tmp_path):
        (tmp_path / "440.json").write_text(
            json.dumps(
                {
                    "signature": "sig-a",
                    "created_at": "2026-08-01T00:00:00+00:00",
                    "pr_url": "https://github.com/o/r/pull/9",
                    "pr_opened_at": "2026-08-01T01:00:00+00:00",
                }
            )
        )
        (tmp_path / "441.json").write_text(json.dumps({"signature": "sig-b"}))  # no created_at
        (tmp_path / "441.response.md").write_text("not a packet")
        (tmp_path / "broken.json").write_text("{nope")  # non-numeric stem anyway
        out = scan_artifacts(tmp_path)
        assert set(out) == {440, 441}
        assert out[440]["pr_url"] == "https://github.com/o/r/pull/9"
        assert out[440]["created_at"] == datetime(2026, 8, 1, tzinfo=UTC)
        assert out[441]["pr_url"] is None
        assert out[441]["created_at"] is not None  # mtime fallback

    def test_scan_skips_unreadable_packet(self, tmp_path):
        (tmp_path / "500.json").write_text("{not json")
        assert scan_artifacts(tmp_path) == {}


class TestPendingApplications:
    def test_store_extracts_pending_refs(self):
        from unittest.mock import MagicMock, patch

        from sibyl.learning.playbook_store import PlaybookStore

        cur = MagicMock()
        cur.fetchall.return_value = [
            (
                7,
                [
                    {"ref": "trip:101", "status": "pending", "at": "2026-08-01T00:00:00+00:00"},
                    {"ref": "trip:100", "status": "succeeded", "at": "x"},
                ],
            ),
            (8, None),
        ]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        db = MagicMock()
        db.transaction.return_value.__enter__.return_value = conn
        with patch("sibyl.learning.playbook_store.get_db", return_value=db):
            out = PlaybookStore().pending_applications()
        assert out == [(7, "trip:101", "2026-08-01T00:00:00+00:00")]
