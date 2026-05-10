"""Unit tests for ModelRevalidationsRepository (mocked DB)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.models.revalidations import ModelRevalidationsRepository

NOW = datetime(2026, 5, 10, 12, 0, 0, tzinfo=UTC)


def _mock_db_with_cursor(cursor_mock: MagicMock) -> MagicMock:
    """Build a db mock whose transaction()/get_connection() yield a conn
    whose cursor() yields ``cursor_mock``. Mirrors the pattern at
    tests/unit/trading/test_festina_repo.py."""
    db = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor_mock
    conn.cursor.return_value.__exit__.return_value = False
    db.transaction.return_value.__enter__.return_value = conn
    db.transaction.return_value.__exit__.return_value = False
    db.get_connection.return_value.__enter__.return_value = conn
    db.get_connection.return_value.__exit__.return_value = False
    return db


class TestInsertVerdict:
    def test_returns_inserted_id(self):
        cur = MagicMock()
        cur.fetchone.return_value = (42,)
        repo = ModelRevalidationsRepository(db=_mock_db_with_cursor(cur))

        rid = repo.insert_verdict(
            "equities_v7",
            "PASS",
            new_ic=0.139,
            new_ic_ir=1.05,
            new_hit_rate=0.89,
        )

        assert rid == 42
        # Confirm the INSERT bound the seven positional args in order.
        sql, args = cur.execute.call_args[0]
        assert "INSERT INTO model_revalidations" in sql
        assert args == (
            "equities_v7",
            "PASS",
            0.139,
            1.05,
            0.89,
            None,
            None,
        )

    def test_passes_optional_config_hash_and_notes(self):
        cur = MagicMock()
        cur.fetchone.return_value = (7,)
        repo = ModelRevalidationsRepository(db=_mock_db_with_cursor(cur))

        repo.insert_verdict(
            "equities_v7",
            "WARN",
            new_ic=0.10,
            new_ic_ir=0.8,
            new_hit_rate=0.85,
            config_hash="abc123",
            notes="below PASS threshold",
        )

        _, args = cur.execute.call_args[0]
        assert args[5] == "abc123"
        assert args[6] == "below PASS threshold"

    def test_rejects_unknown_verdict(self):
        cur = MagicMock()
        repo = ModelRevalidationsRepository(db=_mock_db_with_cursor(cur))
        with pytest.raises(ValueError, match="PASS/WARN/HALT"):
            repo.insert_verdict(
                "equities_v7",
                "MAYBE",  # invalid
                new_ic=None,
                new_ic_ir=None,
                new_hit_rate=None,
            )
        # No DB call should have been issued before the validation fired.
        cur.execute.assert_not_called()

    def test_accepts_halt_verdict(self):
        cur = MagicMock()
        cur.fetchone.return_value = (99,)
        repo = ModelRevalidationsRepository(db=_mock_db_with_cursor(cur))
        rid = repo.insert_verdict(
            "equities_v7",
            "HALT",
            new_ic=0.05,
            new_ic_ir=0.4,
            new_hit_rate=0.7,
        )
        assert rid == 99


class TestLatest:
    def test_returns_none_when_no_rows(self):
        cur = MagicMock()
        cur.fetchone.return_value = None
        repo = ModelRevalidationsRepository(db=_mock_db_with_cursor(cur))
        assert repo.latest("equities_v7") is None

    def test_maps_row_to_dict(self):
        cur = MagicMock()
        cur.fetchone.return_value = (
            1,
            "equities_v7",
            "PASS",
            0.139,
            1.056,
            0.898,
            "cfg_abc",
            "first revalidation",
            NOW,
        )
        repo = ModelRevalidationsRepository(db=_mock_db_with_cursor(cur))
        out = repo.latest("equities_v7")
        assert out is not None
        assert out["model_id"] == "equities_v7"
        assert out["verdict"] == "PASS"
        assert out["new_ic"] == pytest.approx(0.139)
        assert out["new_ic_ir"] == pytest.approx(1.056)
        assert out["new_hit_rate"] == pytest.approx(0.898)
        assert out["config_hash"] == "cfg_abc"
        assert out["notes"] == "first revalidation"
        assert out["ran_at"] == NOW.isoformat()

    def test_handles_null_metric_columns(self):
        """If the operator inserts a verdict before metrics are computed
        (e.g. a manual HALT during a data outage), the float columns
        will be NULL — the dict shape must surface them as ``None`` not
        crash on float() coercion."""
        cur = MagicMock()
        cur.fetchone.return_value = (
            1,
            "equities_v7",
            "HALT",
            None,
            None,
            None,
            None,
            "manual halt",
            NOW,
        )
        repo = ModelRevalidationsRepository(db=_mock_db_with_cursor(cur))
        out = repo.latest("equities_v7")
        assert out is not None
        assert out["new_ic"] is None
        assert out["new_ic_ir"] is None
        assert out["new_hit_rate"] is None


class TestLatestN:
    def test_zero_returns_empty_list_without_query(self):
        cur = MagicMock()
        repo = ModelRevalidationsRepository(db=_mock_db_with_cursor(cur))
        assert repo.latest_n(0) == []
        cur.execute.assert_not_called()

    def test_returns_rows_in_order(self):
        cur = MagicMock()
        cur.fetchall.return_value = [
            (
                2,
                "equities_v7",
                "WARN",
                0.10,
                0.8,
                0.85,
                None,
                None,
                NOW,
            ),
            (
                1,
                "equities_v8c",
                "PASS",
                0.112,
                1.10,
                0.892,
                None,
                None,
                NOW,
            ),
        ]
        repo = ModelRevalidationsRepository(db=_mock_db_with_cursor(cur))
        out = repo.latest_n(10)
        assert [r["revalidation_id"] for r in out] == [2, 1]
        assert out[0]["verdict"] == "WARN"
        assert out[1]["verdict"] == "PASS"
