"""Tests for scripts/backfill_settlement_event_orphans.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

# Import the script as a module.
_SCRIPT_PATH = (
    Path(__file__).resolve().parents[3] / "scripts" / "backfill_settlement_event_orphans.py"
)
_spec = importlib.util.spec_from_file_location("backfill_settlement_event_orphans", _SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
backfill_module = sys.modules.setdefault(
    "backfill_settlement_event_orphans", importlib.util.module_from_spec(_spec)
)
_spec.loader.exec_module(backfill_module)


class TestResolveDomain:
    def test_known_economics_prefixes(self):
        assert backfill_module.resolve_domain("KXFEDDECISION-26APR-H26") == "economics"
        assert backfill_module.resolve_domain("KXPAYROLLS-26APR-T200") == "economics"
        assert backfill_module.resolve_domain("KXCPI-26MAY-T3.5") == "economics"

    def test_known_sports_prefixes(self):
        assert backfill_module.resolve_domain("KXNHLGAME-26APR23CAROTT-CAR") == "nhl"
        assert backfill_module.resolve_domain("KXMLBGAME-26MAY10-NYYBOS") == "mlb"
        assert backfill_module.resolve_domain("KXNFL-26-AFC-KC") == "nfl"

    def test_known_crypto_prefixes(self):
        assert backfill_module.resolve_domain("KXETH-26APR3017-T2370") == "crypto"
        assert backfill_module.resolve_domain("KXBTC-26MAY10-T60000") == "crypto"

    def test_known_weather_prefixes(self):
        assert backfill_module.resolve_domain("KXHIGH-26MAY10-NY-T79") == "weather"
        assert backfill_module.resolve_domain("KXHIGHNY-26MAY10-T79") == "weather"

    def test_forecastex_fx_prefix_stripped(self):
        assert backfill_module.resolve_domain("FX-KXHIGH-26MAY10-NY-T79") == "weather"

    def test_longest_prefix_wins(self):
        # KXFEDDECISION (specific) beats KXFED (generic); KXNHLGAME beats KXNHL.
        assert backfill_module.resolve_domain("KXFEDDECISION-26APR-H26") == "economics"
        assert backfill_module.resolve_domain("KXNHLGAME-26APR23CAROTT-CAR") == "nhl"

    def test_lowercase_handled(self):
        assert backfill_module.resolve_domain("kxfeddecision-26apr-h26") == "economics"

    def test_unknown_prefix_returns_none(self):
        assert backfill_module.resolve_domain("KXFICTIONAL-26-X") is None
        assert backfill_module.resolve_domain("ZZZ-12345") is None

    def test_empty_returns_none(self):
        assert backfill_module.resolve_domain("") is None
        assert backfill_module.resolve_domain(None) is None  # type: ignore[arg-type]


class TestBuildParser:
    def test_dry_run_is_default(self):
        parser = backfill_module._build_parser()
        args = parser.parse_args([])
        assert args.execute is False
        assert args.limit == 1000

    def test_execute_flag(self):
        parser = backfill_module._build_parser()
        args = parser.parse_args(["--execute"])
        assert args.execute is True

    def test_limit_override(self):
        parser = backfill_module._build_parser()
        args = parser.parse_args(["--limit", "5"])
        assert args.limit == 5


class TestBackfillRow:
    def test_updates_both_column_and_payload(self):
        """The UPDATE must touch BOTH the ``domain`` column AND
        ``payload->>'domain'`` because downstream readers consult both
        depending on the code path.
        """
        cursor = MagicMock()
        backfill_module._backfill_row(cursor, event_id=42, domain="economics")
        cursor.execute.assert_called_once()
        sql, params = cursor.execute.call_args[0]
        # SQL touches both column and payload jsonb_set
        assert "SET domain = %s" in sql
        assert "jsonb_set(payload" in sql
        # Params: (domain, domain, event_id)
        assert params == ("economics", "economics", 42)


class TestRun:
    """Integration-shape tests for the run() orchestrator, with the DB
    layer fully mocked. The real script depends on SibylDatabase +
    psycopg/pg8000 which CI doesn't expose; mocking the connection
    surface keeps these unit tests fast and hermetic.
    """

    def _make_db(self, orphans):
        """Build a mock SibylDatabase that yields the given orphan rows."""
        cursor = MagicMock()
        cursor.fetchall.return_value = orphans
        cursor_cm = MagicMock()
        cursor_cm.__enter__ = MagicMock(return_value=cursor)
        cursor_cm.__exit__ = MagicMock(return_value=False)

        conn = MagicMock()
        conn.cursor.return_value = cursor_cm
        conn_cm = MagicMock()
        conn_cm.__enter__ = MagicMock(return_value=conn)
        conn_cm.__exit__ = MagicMock(return_value=False)

        db = MagicMock(spec=["get_connection"])
        db.get_connection.return_value = conn_cm
        return db, conn, cursor

    def test_dry_run_does_not_commit(self):
        orphans = [
            (1, "KXFEDDECISION-26APR-H26"),
            (2, "KXPAYROLLS-26APR-T200"),
            (3, "KXETH-26APR3017-T2370"),
        ]
        db, conn, cursor = self._make_db(orphans)
        with patch.object(backfill_module, "_open_db", return_value=db):
            summary = backfill_module.run(execute=False, limit=100)

        assert summary["n_orphans"] == 3
        assert summary["n_backfilled"] == 3  # would-have-backfilled count
        assert summary["by_domain"] == {"economics": 2, "crypto": 1}
        assert summary["unmapped"] == []
        # No UPDATE called in dry-run.
        # cursor.execute is called once for the SELECT.
        assert cursor.execute.call_count == 1
        # Connection rolled back, not committed.
        conn.commit.assert_not_called()
        conn.rollback.assert_called_once()

    def test_execute_commits_and_updates(self):
        orphans = [
            (1, "KXFEDDECISION-26APR-H26"),
            (2, "KXNHLGAME-26APR23CAROTT-CAR"),
        ]
        db, conn, cursor = self._make_db(orphans)
        with patch.object(backfill_module, "_open_db", return_value=db):
            summary = backfill_module.run(execute=True, limit=100)

        assert summary["n_orphans"] == 2
        assert summary["n_backfilled"] == 2
        assert summary["by_domain"] == {"economics": 1, "nhl": 1}
        # 1 SELECT + 2 UPDATEs = 3 cursor.execute calls
        assert cursor.execute.call_count == 3
        conn.commit.assert_called_once()

    def test_unmapped_prefix_reported(self):
        orphans = [
            (1, "KXFEDDECISION-26APR-H26"),
            (2, "KXFICTIONAL-26-XYZ"),  # unknown prefix
        ]
        db, conn, cursor = self._make_db(orphans)
        with patch.object(backfill_module, "_open_db", return_value=db):
            summary = backfill_module.run(execute=True, limit=100)

        assert summary["n_orphans"] == 2
        assert summary["n_backfilled"] == 1  # only the known one
        assert len(summary["unmapped"]) == 1
        assert summary["unmapped"][0]["contract_id"] == "KXFICTIONAL-26-XYZ"


class TestMain:
    def test_main_returns_nonzero_on_unmapped(self, capsys):
        orphans = [(1, "KXFICTIONAL-26-XYZ")]

        cursor = MagicMock()
        cursor.fetchall.return_value = orphans
        cursor_cm = MagicMock()
        cursor_cm.__enter__ = MagicMock(return_value=cursor)
        cursor_cm.__exit__ = MagicMock(return_value=False)
        conn = MagicMock()
        conn.cursor.return_value = cursor_cm
        conn_cm = MagicMock()
        conn_cm.__enter__ = MagicMock(return_value=conn)
        conn_cm.__exit__ = MagicMock(return_value=False)
        db = MagicMock(spec=["get_connection"])
        db.get_connection.return_value = conn_cm

        with patch.object(backfill_module, "_open_db", return_value=db):
            rc = backfill_module.main([])

        # Returns non-zero so CI / cron notices.
        assert rc == 1
        # Still emits a parseable JSON summary on the last line.
        out_lines = capsys.readouterr().out.strip().splitlines()
        summary = json.loads(out_lines[-1])
        assert summary["unmapped"][0]["contract_id"] == "KXFICTIONAL-26-XYZ"

    def test_main_returns_zero_on_clean_run(self, capsys):
        orphans = [(1, "KXFEDDECISION-26APR-H26")]

        cursor = MagicMock()
        cursor.fetchall.return_value = orphans
        cursor_cm = MagicMock()
        cursor_cm.__enter__ = MagicMock(return_value=cursor)
        cursor_cm.__exit__ = MagicMock(return_value=False)
        conn = MagicMock()
        conn.cursor.return_value = cursor_cm
        conn_cm = MagicMock()
        conn_cm.__enter__ = MagicMock(return_value=conn)
        conn_cm.__exit__ = MagicMock(return_value=False)
        db = MagicMock(spec=["get_connection"])
        db.get_connection.return_value = conn_cm

        with patch.object(backfill_module, "_open_db", return_value=db):
            rc = backfill_module.main([])

        assert rc == 0
        out_lines = capsys.readouterr().out.strip().splitlines()
        summary = json.loads(out_lines[-1])
        assert summary["by_domain"] == {"economics": 1}
        assert summary["unmapped"] == []
