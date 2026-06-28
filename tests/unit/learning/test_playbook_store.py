"""Tests for PlaybookStore — the procedural how-to memory surface."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from sibyl.learning.playbook_store import (
    DEPRECATE_MIN_APPLICATIONS,
    Playbook,
    PlaybookStore,
    lookup_by_signature,
)


def _row(
    *,
    id: int = 1,
    trigger_kind: str = "kill_switch",
    signature: str = "daily_loss",
    domain: str | None = "equities",
    title: str = "Fix daily loss trip",
    steps: list | None = None,
    applies_to: dict | None = None,
    times_applied: int = 4,
    times_succeeded: int = 3,
    success_score: float = 0.75,
    applications: list | None = None,
    source_trajectory_ids: list | None = None,
    transferable: bool = False,
    status: str = "active",
    superseded_by: int | None = None,
) -> tuple:
    ts = datetime(2026, 5, 28, 12, 0, 0, tzinfo=UTC)
    return (
        id,
        ts,
        ts,
        trigger_kind,
        signature,
        domain,
        title,
        steps if steps is not None else [{"phase": "diagnose", "text": "check pnl"}],
        applies_to if applies_to is not None else {},
        times_applied,
        times_succeeded,
        success_score,
        applications if applications is not None else [],
        source_trajectory_ids,
        transferable,
        status,
        superseded_by,
    )


@pytest.fixture
def fake_db():
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    conn.cursor.return_value.__exit__.return_value = False
    db = MagicMock()
    db.transaction.return_value.__enter__.return_value = conn
    db.transaction.return_value.__exit__.return_value = False
    db.get_connection.return_value.__enter__.return_value = conn
    db.get_connection.return_value.__exit__.return_value = False
    return db, cur


# ---- Playbook dataclass ----------------------------------------------


class TestPlaybookDataclass:
    def test_from_row_native_jsonb(self) -> None:
        pb = Playbook.from_row(_row(steps=[{"phase": "fix", "text": "x"}]))
        assert pb.id == 1
        assert pb.trigger_kind == "kill_switch"
        assert pb.steps == [{"phase": "fix", "text": "x"}]
        assert pb.success_score == 0.75

    def test_from_row_string_jsonb_parsed(self) -> None:
        # psycopg2 may hand back JSONB as a string depending on driver.
        row = list(_row())
        row[7] = json.dumps([{"phase": "diagnose", "text": "y"}])  # steps
        row[8] = json.dumps({"regimes": ["high_vol"]})  # applies_to
        pb = Playbook.from_row(tuple(row))
        assert pb.steps == [{"phase": "diagnose", "text": "y"}]
        assert pb.applies_to == {"regimes": ["high_vol"]}

    def test_to_dict_roundtrip(self) -> None:
        d = Playbook.from_row(_row()).to_dict()
        assert d["trigger_kind"] == "kill_switch"
        assert d["signature"] == "daily_loss"
        assert "created_at" in d


# ---- write validation ------------------------------------------------


class TestWrite:
    @patch("sibyl.learning.playbook_vector.index_playbook")
    def test_write_inserts_and_returns_id(self, mock_index, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = (42,)
        with patch("sibyl.learning.playbook_store.get_db", return_value=db):
            pid = PlaybookStore().write(
                trigger_kind="kill_switch",
                signature="daily_loss",
                title="Fix it",
                steps=[{"phase": "diagnose", "text": "check"}],
            )
        assert pid == 42
        assert cur.execute.called

    def test_write_rejects_bad_trigger_kind(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.learning.playbook_store.get_db", return_value=db):
            with pytest.raises(ValueError, match="invalid trigger_kind"):
                PlaybookStore().write(
                    trigger_kind="nope",
                    signature="s",
                    title="t",
                    steps=[{"phase": "fix", "text": "x"}],
                )

    def test_write_rejects_bad_step_phase(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.learning.playbook_store.get_db", return_value=db):
            with pytest.raises(ValueError, match="step phase"):
                PlaybookStore().write(
                    trigger_kind="trade",
                    signature="s",
                    title="t",
                    steps=[{"phase": "bogus", "text": "x"}],
                )

    def test_write_requires_signature_and_title(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.learning.playbook_store.get_db", return_value=db):
            with pytest.raises(ValueError):
                PlaybookStore().write(trigger_kind="trade", signature="", title="t", steps=[])


# ---- lookup ----------------------------------------------------------


class TestLookup:
    def test_lookup_by_signature_returns_playbooks(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = [_row(id=7)]
        with patch("sibyl.learning.playbook_store.get_db", return_value=db):
            out = PlaybookStore().lookup_by_signature("kill_switch", "daily_loss", "equities")
        assert len(out) == 1
        assert out[0].id == 7

    def test_lookup_empty_signature_returns_empty(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.learning.playbook_store.get_db", return_value=db):
            assert PlaybookStore().lookup_by_signature("kill_switch", "") == []

    def test_module_wrapper_fail_soft(self) -> None:
        # No DB / store raises → wrapper returns [] (informational, not load-bearing).
        with patch(
            "sibyl.learning.playbook_store.PlaybookStore", side_effect=RuntimeError("no pg")
        ):
            assert lookup_by_signature("kill_switch", "daily_loss") == []


# ---- record_application + scoring -----------------------------------


class TestRecordApplication:
    def test_new_succeeded_increments_both_counters(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = ([], 0, 0)  # applications, times_applied, times_succeeded
        with patch("sibyl.learning.playbook_store.get_db", return_value=db):
            PlaybookStore().record_application(5, "trip:1", "succeeded")
        update_call = cur.execute.call_args_list[-1]
        params = update_call[0][1]
        # params: (apps_json, times_applied, times_succeeded, score, id)
        assert params[1] == 1  # times_applied
        assert params[2] == 1  # times_succeeded
        assert params[3] == 1.0  # score

    def test_pending_then_succeeded_resolves_same_ref(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = (
            [{"ref": "trip:1", "status": "pending", "at": "t"}],
            1,
            0,
        )
        with patch("sibyl.learning.playbook_store.get_db", return_value=db):
            PlaybookStore().record_application(5, "trip:1", "succeeded")
        params = cur.execute.call_args_list[-1][0][1]
        assert params[1] == 1  # times_applied unchanged (same ref)
        assert params[2] == 1  # times_succeeded now 1

    def test_invalid_status_rejected(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.learning.playbook_store.get_db", return_value=db):
            with pytest.raises(ValueError):
                PlaybookStore().record_application(5, "trip:1", "bogus")


class TestRecomputeScores:
    def test_recompute_deprecates_low_scorers(self, fake_db, monkeypatch) -> None:
        # ADR-021: auto-deprecate requires the opt-in flag AND a live resolver
        # (MAX(times_succeeded) > 0). Both satisfied here → deprecation runs.
        monkeypatch.setenv("SIBYL_PLAYBOOK_AUTODEPRECATE", "1")
        db, cur = fake_db
        cur.rowcount = 2
        cur.fetchone.return_value = (5,)  # MAX(times_succeeded) > 0 → resolver active
        with patch("sibyl.learning.playbook_store.get_db", return_value=db):
            out = PlaybookStore().recompute_scores(auto_deprecate=True)
        assert out["rescored"] == 2
        assert out["deprecated"] == 2
        # The deprecate UPDATE uses the floor + min-applications constants.
        deprecate_call = cur.execute.call_args_list[-1]
        assert DEPRECATE_MIN_APPLICATIONS in deprecate_call[0][1]

    def test_no_deprecate_without_flag(self, fake_db, monkeypatch) -> None:
        # ADR-021 quarantine: default-off. Even auto_deprecate=True is a no-op
        # unless SIBYL_PLAYBOOK_AUTODEPRECATE is set — the deprecate UPDATE never
        # runs, and rescoring still happens.
        monkeypatch.delenv("SIBYL_PLAYBOOK_AUTODEPRECATE", raising=False)
        db, cur = fake_db
        cur.rowcount = 4
        with patch("sibyl.learning.playbook_store.get_db", return_value=db):
            out = PlaybookStore().recompute_scores(auto_deprecate=True)
        assert out["rescored"] == 4
        assert out["deprecated"] == 0
        sqls = [c.args[0] for c in cur.execute.call_args_list]
        assert not any("status = 'deprecated'" in s for s in sqls)

    def test_failsafe_no_deprecate_when_resolver_idle(self, fake_db, monkeypatch) -> None:
        # ADR-021 fail-safe: an applied-but-unresolved playbook (pending, score 0)
        # must NOT be deprecated. Flag is SET, but MAX(times_succeeded)==0 storewide
        # (resolver never marks succeeded) → the sweep is refused.
        monkeypatch.setenv("SIBYL_PLAYBOOK_AUTODEPRECATE", "1")
        db, cur = fake_db
        cur.rowcount = 4
        cur.fetchone.return_value = (0,)  # MAX(times_succeeded) == 0 → resolver idle
        with patch("sibyl.learning.playbook_store.get_db", return_value=db):
            out = PlaybookStore().recompute_scores(auto_deprecate=True)
        assert out["rescored"] == 4
        assert out["deprecated"] == 0
        sqls = [c.args[0] for c in cur.execute.call_args_list]
        # Rescore + the MAX fail-safe probe ran, but never the deprecate UPDATE.
        assert any("MAX(times_succeeded)" in s for s in sqls)
        assert not any("status = 'deprecated'" in s for s in sqls)


# ---- cross-domain transfer (bridges disabled by default) ------------


class TestLookupWithBridges:
    def test_no_enabled_bridges_equals_in_domain(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = [_row(id=1)]
        with (
            patch("sibyl.learning.playbook_store.get_db", return_value=db),
            patch("sibyl.learning.playbook_bridges.enabled_source_domains", return_value=[]),
        ):
            out = PlaybookStore().lookup_with_bridges("kill_switch", "daily_loss", "equities")
        assert [p.id for p in out] == [1]
