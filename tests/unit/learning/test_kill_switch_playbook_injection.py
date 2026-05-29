"""Tests for KSI playbook injection — the no-regression invariant matters most.

Empty playbook store ⇒ byte-identical prompt vs the pre-playbook version.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from sibyl.learning.kill_switch_investigator import KillSwitchInvestigatorSubscriber


@pytest.fixture
def sub(tmp_path):
    # db=None / chat_actions=None: explicit PG opt-out (no network).
    return KillSwitchInvestigatorSubscriber(
        repo_dir=tmp_path, artifact_dir=tmp_path, db=None, chat_actions=None
    )


def _packet(signature: str = "daily_loss") -> dict:
    return {
        "schema_version": 1,
        "trip_id": 1,
        "domain": "equities",
        "signature": signature,
        "trip_payload": {"reason": "daily_loss"},
    }


_PLAYBOOK = {
    "id": 9,
    "title": "Recover from daily-loss trip",
    "success_score": 0.8,
    "times_succeeded": 4,
    "times_applied": 5,
    "steps": [
        {"phase": "diagnose", "text": "check realized pnl vs limit"},
        {"phase": "fix", "text": "confirm the trip was correct; clear manually"},
    ],
}


class TestNoRegressionInvariant:
    def test_empty_store_is_byte_identical(self, sub) -> None:
        packet = _packet()
        baseline = sub._build_prompt(packet)  # default playbooks=None
        assert sub._build_prompt(packet, []) == baseline
        assert sub._build_prompt(packet, None) == baseline
        assert "Prior playbooks" not in baseline

    def test_populated_store_inserts_section(self, sub) -> None:
        prompt = sub._build_prompt(_packet(), [_PLAYBOOK])
        assert "# Prior playbooks for this class of trip" in prompt
        assert "Recover from daily-loss trip" in prompt
        assert "check realized pnl vs limit" in prompt
        # Section sits before the investigation packet.
        assert prompt.index("Prior playbooks") < prompt.index("# Investigation packet")


class TestLookupFailSoft:
    def test_lookup_returns_empty_when_store_raises(self, sub) -> None:
        with patch(
            "sibyl.learning.playbook_store.lookup_by_signature",
            side_effect=RuntimeError("no pg"),
        ):
            assert sub._lookup_playbooks(_packet()) == []

    def test_lookup_empty_signature(self, sub) -> None:
        assert sub._lookup_playbooks(_packet(signature="")) == []

    def test_lookup_delegates_with_signature(self, sub) -> None:
        with patch(
            "sibyl.learning.playbook_store.lookup_by_signature", return_value=[_PLAYBOOK]
        ) as mock_lookup:
            out = sub._lookup_playbooks(_packet())
        assert out == [_PLAYBOOK]
        mock_lookup.assert_called_once_with("kill_switch", "daily_loss", "equities", limit=2)


class TestPacketSignature:
    def test_build_packet_sets_lowercased_signature(self, sub) -> None:
        with (
            patch.object(sub, "_fetch_related_events", return_value=[]),
            patch.object(sub, "_tail_audit_jsonl", return_value=[]),
            patch.object(sub, "_read_paper_state", return_value={}),
            patch.object(sub, "_tail_journalctl", return_value=[]),
            patch.object(sub, "_tail_trade_log", return_value=[]),
        ):
            packet = sub._build_packet(
                1, {"reason": "Daily_Loss"}, domain="equities", created_at=None
            )
        assert packet["signature"] == "daily_loss"


class TestRecordApplications:
    def test_records_pending_for_each_playbook(self, sub) -> None:
        with patch("sibyl.learning.playbook_store.PlaybookStore") as MockStore:
            inst = MockStore.return_value
            sub._record_playbook_applications([_PLAYBOOK], trip_id=42)
            inst.record_application.assert_called_once_with(9, "trip:42", "pending")

    def test_record_is_fail_soft(self, sub) -> None:
        with patch("sibyl.learning.playbook_store.PlaybookStore", side_effect=RuntimeError("boom")):
            # Must not raise.
            sub._record_playbook_applications([_PLAYBOOK], trip_id=42)
