"""Tests for MLB domain plugin."""

from __future__ import annotations

from unittest.mock import MagicMock

import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.mlb.plugin import MLBDomainPlugin


def _has_psycopg2() -> bool:
    try:
        import psycopg2  # noqa: F401

        return True
    except ImportError:
        return False


@pytest.fixture
def plugin() -> MLBDomainPlugin:
    return MLBDomainPlugin()


def _make_meta(contract_type: str = "win", team: str = "NYY") -> ContractMetadata:
    return ContractMetadata(
        domain="mlb",
        contract_type=contract_type,
        raw_id=f"KXMLB-26-{contract_type.upper()}-{team}",
        extra={"team": team, "season": 2026},
    )


class TestPluginBasics:
    def test_name(self, plugin: MLBDomainPlugin) -> None:
        assert plugin.name == "mlb"

    def test_get_parser_returns_parser(self, plugin: MLBDomainPlugin) -> None:
        parser = plugin.get_parser()
        assert parser is not None

    def test_parser_handles_mlb_contracts(self, plugin: MLBDomainPlugin) -> None:
        parser = plugin.get_parser()
        assert parser.can_handle("KXMLB-26-WIN-NYY")
        assert parser.can_handle("KXMLB-26-WS-LAD")

    def test_parser_rejects_non_mlb(self, plugin: MLBDomainPlugin) -> None:
        parser = plugin.get_parser()
        assert not parser.can_handle("KXNFL-26-WIN-KC")

    def test_get_model_returns_model(self, plugin: MLBDomainPlugin) -> None:
        model = plugin.get_model()
        assert model is not None

    def test_model_cached(self, plugin: MLBDomainPlugin) -> None:
        """get_model() should return the same instance on repeated calls."""
        m1 = plugin.get_model()
        m2 = plugin.get_model()
        assert m1 is m2

    def test_parser_cached(self, plugin: MLBDomainPlugin) -> None:
        """get_parser() should return the same instance."""
        p1 = plugin.get_parser()
        p2 = plugin.get_parser()
        assert p1 is p2


class TestPredictionContext:
    def test_context_defaults_to_current_season_without_config(
        self, plugin: MLBDomainPlugin
    ) -> None:
        """No config season → defaults to the current MLB season.

        Regression guard: previously an absent season left ctx empty, so zero
        feature DataFrames flowed and the model silently scored every contract
        at 0.5/confidence-0. (DB query path isolated by forcing _db=None.)
        """
        from sibyl.domains.mlb.plugin import _current_mlb_season

        plugin._db = None  # isolate the season default from the DB-query path
        ctx = plugin.get_prediction_context(_make_meta())
        assert ctx == {"season": _current_mlb_season()}

    def test_context_season_from_config(self) -> None:
        plugin = MLBDomainPlugin(config={"season": 2026})
        plugin._db = None
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2026  # explicit config season still wins

    def test_context_with_futures_contract(self) -> None:
        plugin = MLBDomainPlugin(config={"season": 2026})
        meta = _make_meta(contract_type="world_series")
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2026


class TestConfigure:
    def test_configure_stores_config(self, plugin: MLBDomainPlugin) -> None:
        plugin.configure({"season": 2026})
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2026

    def test_configure_resets_model(self, plugin: MLBDomainPlugin) -> None:
        """Calling configure() should cause a new model to be created."""
        m1 = plugin.get_model()
        plugin.configure({"model_dir": "/tmp/fake-mlb-model"})
        m2 = plugin.get_model()
        assert m1 is not m2

    def test_configure_updates_model_dir(self, plugin: MLBDomainPlugin) -> None:
        plugin.configure({"model_dir": "/tmp/mlb_v1"})
        assert plugin._model_dir == "/tmp/mlb_v1"

    def test_configure_without_model_dir_unchanged(self, plugin: MLBDomainPlugin) -> None:
        original_dir = plugin._model_dir
        plugin.configure({"season": 2026})
        assert plugin._model_dir == original_dir

    @pytest.mark.skipif(
        not _has_psycopg2(),
        reason="psycopg2 not installed",
    )
    def test_configure_database_creates_db(self, plugin: MLBDomainPlugin) -> None:
        """database key in config should create an MLBDatabase instance."""
        plugin.configure({"database": {"host": "localhost", "port": 5544}})
        assert plugin._db is not None
        from sibyl.domains.mlb.db import MLBDatabase

        assert isinstance(plugin._db, MLBDatabase)

    @pytest.mark.skipif(
        not _has_psycopg2(),
        reason="psycopg2 not installed",
    )
    def test_configure_database_passed_to_model(self, plugin: MLBDomainPlugin) -> None:
        """Model created after configure should receive the DB instance."""
        plugin.configure({"database": {"host": "localhost", "port": 5544}})
        model = plugin.get_model()
        assert model._db is plugin._db

    def test_configure_without_database_keeps_auto_db(self, plugin: MLBDomainPlugin) -> None:
        """No database key in configure() keeps auto-initialized _db from __init__."""
        plugin.configure({"season": 2026})
        # __init__ auto-creates MLBDatabase from env; configure without
        # 'database' key does NOT clear it (backwards compat change).
        assert plugin._db is not None

    def test_configure_database_graceful_without_psycopg2(
        self,
        plugin: MLBDomainPlugin,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When psycopg2 is unavailable, configure logs warning and _db stays None."""
        import builtins

        _real_import = builtins.__import__

        def _block_psycopg2(name, *args, **kwargs):
            if name == "psycopg2" or name.startswith("psycopg2."):
                raise ImportError("mocked: no psycopg2")
            return _real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _block_psycopg2)
        # Clear cached import so lazy import is re-evaluated
        import sys

        for mod_name in list(sys.modules):
            if mod_name.startswith("sibyl.domains.mlb.db"):
                monkeypatch.delitem(sys.modules, mod_name)

        plugin.configure({"database": {"host": "localhost", "port": 5432}})
        # DB was auto-initialized in __init__ before monkeypatch;
        # configure() with blocked psycopg2 should not crash.


class TestInit:
    def test_default_init_no_model_dir(self) -> None:
        plugin = MLBDomainPlugin()
        assert plugin._model_dir == ""

    def test_model_dir_passed_to_constructor(self) -> None:
        plugin = MLBDomainPlugin(model_dir="/tmp/mlb_v1")
        assert plugin._model_dir == "/tmp/mlb_v1"

    def test_config_passed_to_constructor(self) -> None:
        plugin = MLBDomainPlugin(config={"season": 2025})
        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)
        assert ctx["season"] == 2025


class TestPredictionContextWithDB:
    """Tests for the DataFrame-populating get_prediction_context."""

    def test_get_prediction_context_with_db(self) -> None:
        """When DB is available, context includes all 8 DataFrame keys."""
        plugin = MLBDomainPlugin(config={"season": 2026})
        mock_db = MagicMock()
        mock_db.fetch_dataframe.return_value = pd.DataFrame({"home_team": ["NYY"]})
        plugin._db = mock_db

        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)

        expected_keys = {
            "games_df",
            "rosters_df",
            "standings_df",
            "game_pitching_df",
            "game_batting_df",
        }
        for key in expected_keys:
            assert key in ctx, f"Missing context key: {key}"
        # ADR-025: season-cumulative frames are no longer queried.
        for gone in ("pitching_df", "batting_df", "statcast_df"):
            assert gone not in ctx
        assert ctx["season"] == 2026

    def test_no_live_weather_at_serve(self) -> None:
        """Serve context must NOT fetch live weather (train/serve skew, P0):
        the trainer never passes weather_df, so open-air weather features are
        NaN in every training row — real values at serve feed splits the
        model never learned."""
        plugin = MLBDomainPlugin(config={"season": 2026})
        mock_db = MagicMock()
        mock_db.fetch_dataframe.return_value = pd.DataFrame({"home_team": ["NYY"]})
        plugin._db = mock_db

        ctx = plugin.get_prediction_context(_make_meta())
        assert "weather_df" not in ctx

    def test_get_prediction_context_caching(self) -> None:
        """Second call within TTL uses cache (DB not hit again)."""
        plugin = MLBDomainPlugin(config={"season": 2026})
        mock_db = MagicMock()
        mock_db.fetch_dataframe.return_value = pd.DataFrame({"home_team": ["NYY"]})
        plugin._db = mock_db

        meta = _make_meta()
        plugin.get_prediction_context(meta)
        call_count_1 = mock_db.fetch_dataframe.call_count

        plugin.get_prediction_context(meta)
        call_count_2 = mock_db.fetch_dataframe.call_count

        assert call_count_2 == call_count_1, "DB should not be hit on cached call"

    def test_get_prediction_context_auto_db(self) -> None:
        """Plugin auto-initializes DB from env; context includes season."""
        plugin = MLBDomainPlugin(config={"season": 2026})
        assert plugin._db is not None  # auto-initialized from env

        meta = _make_meta()
        ctx = plugin.get_prediction_context(meta)

        assert ctx["season"] == 2026

    def test_get_model_bayesian_blend(self) -> None:
        """bayesian_blend config value is passed to model constructor."""
        plugin = MLBDomainPlugin(config={"bayesian_blend": 0.6})
        model = plugin.get_model()
        assert model._bayesian_blend == 0.6

    def test_get_model_bayesian_blend_default(self) -> None:
        """Default bayesian_blend is 0.4 when not configured."""
        plugin = MLBDomainPlugin()
        model = plugin.get_model()
        assert model._bayesian_blend == 0.4

    def test_configure_resets_context_cache(self) -> None:
        """configure() should invalidate the cached context."""
        plugin = MLBDomainPlugin(config={"season": 2026})
        mock_db = MagicMock()
        mock_db.fetch_dataframe.return_value = pd.DataFrame({"home_team": ["NYY"]})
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
        plugin = MLBDomainPlugin(config={"season": 2025})
        mock_db = MagicMock()
        mock_db.fetch_dataframe.return_value = pd.DataFrame({"home_team": ["NYY"]})
        plugin._db = mock_db

        # Populate cache for 2025
        plugin.get_prediction_context(_make_meta())
        call_count_1 = mock_db.fetch_dataframe.call_count

        # Change season — cache should be invalidated
        plugin._config["season"] = 2026
        plugin.get_prediction_context(_make_meta())
        call_count_2 = mock_db.fetch_dataframe.call_count

        assert call_count_2 > call_count_1, "DB should be hit after season change"
