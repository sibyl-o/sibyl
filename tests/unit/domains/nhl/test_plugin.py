"""Tests for NHL domain plugin."""

from __future__ import annotations

import datetime as _dt
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nhl.plugin import NHLDomainPlugin, _current_nhl_season


@pytest.mark.parametrize(
    ("month", "expected_offset"),
    [(6, 0), (8, 0), (9, 1), (10, 1), (12, 1), (1, 0), (4, 0)],
)
def test_current_nhl_season_end_year_boundary(month: int, expected_offset: int) -> None:
    """NHL seasons key by END year: Sept–Dec belong to next year's season."""

    class _FixedDateTime(_dt.datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return cls(2026, month, 15, tzinfo=tz)

    with patch("sibyl.domains.nhl.plugin.datetime", _FixedDateTime):
        assert _current_nhl_season() == 2026 + expected_offset


def _has_psycopg2() -> bool:
    try:
        import psycopg2  # noqa: F401

        return True
    except ImportError:
        return False


@pytest.fixture
def plugin() -> NHLDomainPlugin:
    return NHLDomainPlugin()


def _make_meta(contract_type: str = "moneyline", team: str = "BOS") -> ContractMetadata:
    return ContractMetadata(
        domain="nhl",
        contract_type=contract_type,
        raw_id=f"KXNHL-26-{team}",
        extra={"team": team, "season": 2026},
    )


class TestPluginBasics:
    def test_name(self, plugin: NHLDomainPlugin) -> None:
        assert plugin.name == "nhl"

    def test_get_parser_returns_parser(self, plugin: NHLDomainPlugin) -> None:
        parser = plugin.get_parser()
        assert parser is not None

    def test_parser_handles_nhl_contracts(self, plugin: NHLDomainPlugin) -> None:
        parser = plugin.get_parser()
        assert parser.can_handle("KXNHLGAME-26JAN15BOSTOR-BOS")
        assert parser.can_handle("KXNHL-26-BOS")

    def test_parser_rejects_non_nhl(self, plugin: NHLDomainPlugin) -> None:
        parser = plugin.get_parser()
        assert not parser.can_handle("KXNFL-26-WIN-KC")

    def test_get_model_returns_model(self, plugin: NHLDomainPlugin) -> None:
        model = plugin.get_model()
        assert model is not None

    def test_model_cached(self, plugin: NHLDomainPlugin) -> None:
        m1 = plugin.get_model()
        m2 = plugin.get_model()
        assert m1 is m2

    def test_parser_cached(self, plugin: NHLDomainPlugin) -> None:
        p1 = plugin.get_parser()
        p2 = plugin.get_parser()
        assert p1 is p2


class TestPredictionContext:
    def test_context_defaults_to_current_season_without_config(
        self, plugin: NHLDomainPlugin
    ) -> None:
        """No config season → defaults to the current NHL season (end-year).

        Regression guard: previously an absent season left ctx empty, so zero
        feature DataFrames flowed and the model silently scored every contract
        at the neutral 0.5/0.0/6.0 stub. (DB query path isolated by _db=None.)
        """
        from sibyl.domains.nhl.plugin import _current_nhl_season

        plugin._db = None  # isolate the season default from the DB-query path
        ctx = plugin.get_prediction_context(_make_meta())
        assert ctx == {"season": _current_nhl_season()}

    def test_context_season_from_config(self) -> None:
        plugin = NHLDomainPlugin(config={"season": 2026})
        plugin._db = None
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2026  # explicit config season still wins

    def test_context_with_futures_contract(self) -> None:
        plugin = NHLDomainPlugin(config={"season": 2026})
        meta = _make_meta(contract_type="stanley_cup")
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2026


class TestConfigure:
    def test_configure_stores_config(self, plugin: NHLDomainPlugin) -> None:
        plugin.configure({"season": 2026})
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2026

    def test_configure_resets_model(self, plugin: NHLDomainPlugin) -> None:
        m1 = plugin.get_model()
        plugin.configure({"model_dir": "/tmp/fake-nhl-model"})
        m2 = plugin.get_model()
        assert m1 is not m2

    def test_configure_updates_model_dir(self, plugin: NHLDomainPlugin) -> None:
        plugin.configure({"model_dir": "/tmp/nhl_v1"})
        assert plugin._model_dir == "/tmp/nhl_v1"

    def test_configure_without_model_dir_unchanged(self, plugin: NHLDomainPlugin) -> None:
        original_dir = plugin._model_dir
        plugin.configure({"season": 2026})
        assert plugin._model_dir == original_dir

    @pytest.mark.skipif(
        not _has_psycopg2(),
        reason="psycopg2 not installed",
    )
    def test_configure_database_creates_db(self, plugin: NHLDomainPlugin) -> None:
        """database key in config should create an NHLDatabase instance."""
        plugin.configure({"database": {"host": "localhost", "port": 5544}})
        assert plugin._db is not None
        from sibyl.domains.nhl.db import NHLDatabase

        assert isinstance(plugin._db, NHLDatabase)

    @pytest.mark.skipif(
        not _has_psycopg2(),
        reason="psycopg2 not installed",
    )
    def test_configure_database_passed_to_model(self, plugin: NHLDomainPlugin) -> None:
        """Model created after configure should receive the DB instance."""
        plugin.configure({"database": {"host": "localhost", "port": 5544}})
        model = plugin.get_model()
        assert model._db is plugin._db

    def test_configure_without_database_keeps_auto_db(self, plugin: NHLDomainPlugin) -> None:
        """No database key in configure() keeps auto-initialized _db from __init__."""
        plugin.configure({"season": 2026})
        assert plugin._db is not None


class TestInit:
    def test_default_init_no_model_dir(self) -> None:
        plugin = NHLDomainPlugin()
        assert plugin._model_dir == ""

    def test_model_dir_passed_to_constructor(self) -> None:
        plugin = NHLDomainPlugin(model_dir="/tmp/nhl_v1")
        assert plugin._model_dir == "/tmp/nhl_v1"

    def test_config_passed_to_constructor(self) -> None:
        plugin = NHLDomainPlugin(config={"season": 2025})
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2025


class TestPredictionContextWithDB:
    """Tests for the DataFrame-populating get_prediction_context."""

    def test_get_prediction_context_with_db(self) -> None:
        """When DB is available, context includes all 5 DataFrame keys."""
        plugin = NHLDomainPlugin(config={"season": 2026})
        mock_db = MagicMock()
        mock_db.fetch_dataframe.return_value = pd.DataFrame({"team": ["BOS"]})
        plugin._db = mock_db

        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)

        expected_keys = {
            "games_df",
            "goalie_df",
            "skater_df",
            "rosters_df",
            "standings_df",
        }
        for key in expected_keys:
            assert key in ctx, f"Missing context key: {key}"
        assert ctx["season"] == 2026

    def test_get_prediction_context_caching(self) -> None:
        """Second call within TTL uses cache (DB not hit again)."""
        plugin = NHLDomainPlugin(config={"season": 2026})
        mock_db = MagicMock()
        mock_db.fetch_dataframe.return_value = pd.DataFrame({"team": ["BOS"]})
        plugin._db = mock_db

        meta = _make_meta()
        plugin.get_prediction_context(meta)
        call_count_1 = mock_db.fetch_dataframe.call_count

        plugin.get_prediction_context(meta)
        call_count_2 = mock_db.fetch_dataframe.call_count

        assert call_count_2 == call_count_1, "DB should not be hit on cached call"

    def test_get_prediction_context_auto_db(self) -> None:
        """Plugin auto-initializes DB from env; context includes season."""
        plugin = NHLDomainPlugin(config={"season": 2026})
        assert plugin._db is not None  # auto-initialized from env

        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)

        assert ctx["season"] == 2026

    def test_configure_resets_context_cache(self) -> None:
        """configure() should invalidate the cached context."""
        plugin = NHLDomainPlugin(config={"season": 2026})
        mock_db = MagicMock()
        mock_db.fetch_dataframe.return_value = pd.DataFrame({"team": ["BOS"]})
        plugin._db = mock_db

        # Populate the cache
        plugin.get_prediction_context(_make_meta())
        assert plugin._cached_context  # not empty

        # Reconfigure should clear it
        plugin.configure({"season": 2026})
        assert plugin._cached_context == {}
        assert plugin._cache_time == 0.0

    def test_cache_invalidated_on_season_change(self) -> None:
        """Cache should be invalidated when season changes."""
        plugin = NHLDomainPlugin(config={"season": 2025})
        mock_db = MagicMock()
        mock_db.fetch_dataframe.return_value = pd.DataFrame({"team": ["BOS"]})
        plugin._db = mock_db

        # Populate cache for 2025
        plugin.get_prediction_context(_make_meta())
        call_count_1 = mock_db.fetch_dataframe.call_count

        # Change season — cache should be invalidated
        plugin._config["season"] = 2026
        plugin.get_prediction_context(_make_meta())
        call_count_2 = mock_db.fetch_dataframe.call_count

        assert call_count_2 > call_count_1, "DB should be hit after season change"

    def test_db_query_failure_returns_empty_dataframes(self) -> None:
        """Query failures should return empty DataFrames, not crash."""
        plugin = NHLDomainPlugin(config={"season": 2026})
        mock_db = MagicMock()
        mock_db.fetch_dataframe.side_effect = Exception("DB connection error")
        plugin._db = mock_db

        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)

        # Should have all keys with empty DataFrames
        for key in ("games_df", "goalie_df", "skater_df", "rosters_df", "standings_df"):
            assert key in ctx
            assert isinstance(ctx[key], pd.DataFrame)
            assert ctx[key].empty
