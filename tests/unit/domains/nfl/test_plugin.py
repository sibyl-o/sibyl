"""Tests for NFL domain plugin."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from sibyl.domains.base import ContractParser, PredictionModel
from sibyl.domains.nfl.model import NFLPredictionModel
from sibyl.domains.nfl.plugin import NFL_FEATURE_GROUPS, NFLDomainPlugin


class TestNFLPlugin:
    def test_name(self):
        plugin = NFLDomainPlugin()
        assert plugin.name == "nfl"

    def test_get_parser_returns_parser(self):
        plugin = NFLDomainPlugin()
        parser = plugin.get_parser()
        assert isinstance(parser, ContractParser)

    def test_get_model_returns_model(self):
        plugin = NFLDomainPlugin()
        model = plugin.get_model()
        assert isinstance(model, PredictionModel)

    def test_parser_handles_nfl(self):
        plugin = NFLDomainPlugin()
        parser = plugin.get_parser()
        assert parser.can_handle("KXNFL-26-WIN-KC")
        assert not parser.can_handle("KXNBA-26-FINALS")

    def test_configure_model_dir(self):
        plugin = NFLDomainPlugin()
        plugin.configure({"model_dir": "/tmp/nfl-models"})
        assert plugin._model_dir == "/tmp/nfl-models"

    def test_configure_resets_model(self):
        plugin = NFLDomainPlugin()
        _ = plugin.get_model()  # Cache a model
        assert plugin._model is not None
        plugin.configure({"model_dir": "/new/path"})
        assert plugin._model is None  # Cleared

    def test_db_auto_inits_from_env_in_constructor(self):
        """NFLDomainPlugin() auto-inits self._db from env (mirrors MLB/NHL).

        Regression guard: previously self._db stayed None unless configure()
        carried a "database" key (which the paper configs never do), so every
        db-backed sub-extractor failed with 'NoneType has no attribute fetch_one'
        and the model silently scored on degraded features.
        """
        with (
            patch("sibyl.domains.nfl.db.NFLDatabase") as mock_db_cls,
            patch("sibyl.domains.nfl.db.NFLDatabaseConfig") as mock_cfg_cls,
        ):
            mock_cfg = MagicMock()
            mock_cfg_cls.from_env.return_value = mock_cfg
            mock_db = MagicMock()
            mock_db_cls.return_value = mock_db

            plugin = NFLDomainPlugin()

            mock_cfg_cls.from_env.assert_called_once_with()  # call-time env read
            mock_db_cls.assert_called_once_with(mock_cfg)
            assert plugin._db is mock_db
            # And the live handle reaches the model.
            assert plugin.get_model()._db is mock_db

    def test_db_auto_init_failure_degrades_to_none(self):
        """If env DB construction raises, the plugin still builds (db=None)."""
        with patch("sibyl.domains.nfl.db.NFLDatabase", side_effect=RuntimeError("no pg")):
            plugin = NFLDomainPlugin()
            assert plugin._db is None  # graceful — never blocks plugin init

    def test_configure_database_overrides_env_default(self):
        """An explicit configure(database=...) still overrides the env default."""
        with (
            patch("sibyl.domains.nfl.db.NFLDatabase") as mock_db_cls,
            patch("sibyl.domains.nfl.db.NFLDatabaseConfig") as mock_cfg_cls,
        ):
            mock_cfg_cls.from_env.return_value = MagicMock()
            mock_cfg_cls.from_dict.return_value = MagicMock()
            mock_db_cls.return_value = MagicMock()

            plugin = NFLDomainPlugin()
            plugin.configure({"database": {"host": "override"}})

            # from_dict path ran for the explicit override (in addition to the
            # from_env auto-init at construction).
            mock_cfg_cls.from_dict.assert_called_once_with({"host": "override"})

    def test_configure_with_database(self):
        """configure() with database config creates NFLDatabase."""
        with (
            patch("sibyl.domains.nfl.db.NFLDatabase") as mock_db_cls,
            patch("sibyl.domains.nfl.db.NFLDatabaseConfig") as mock_cfg_cls,
        ):
            mock_cfg_instance = MagicMock()
            mock_cfg_cls.from_dict.return_value = mock_cfg_instance
            mock_db_cls.return_value = MagicMock()

            plugin = NFLDomainPlugin()
            plugin.configure(
                {
                    "database": {"host": "localhost", "port": 5544, "dbname": "testdb"},
                }
            )

            mock_cfg_cls.from_dict.assert_called_once_with(
                {"host": "localhost", "port": 5544, "dbname": "testdb"}
            )
            # NFLDatabase is now constructed twice — once from_env in __init__,
            # once from_dict in configure; assert the configure (last) call.
            mock_db_cls.assert_called_with(mock_cfg_instance)
            assert plugin._db is not None

    def test_configure_db_passed_to_model(self):
        """After configure(database=...), get_model() passes db to model."""
        with (
            patch("sibyl.domains.nfl.db.NFLDatabase") as mock_db_cls,
            patch("sibyl.domains.nfl.db.NFLDatabaseConfig") as mock_cfg_cls,
        ):
            mock_db = MagicMock()
            mock_cfg_cls.from_dict.return_value = MagicMock()
            mock_db_cls.return_value = mock_db

            plugin = NFLDomainPlugin()
            plugin.configure({"database": {"host": "localhost"}})
            model = plugin.get_model()

            assert isinstance(model, NFLPredictionModel)
            assert model._db is mock_db

    def test_init_with_config(self):
        plugin = NFLDomainPlugin(config={"model_dir": "/custom"})
        assert plugin._config == {"model_dir": "/custom"}

    def test_feature_groups_method(self):
        plugin = NFLDomainPlugin()
        assert plugin.get_feature_groups() is NFL_FEATURE_GROUPS


class TestNFLPredictionContext:
    def test_empty_when_no_config(self):
        """Returns empty dict when no season/week configured."""
        from sibyl.domains.base import ContractMetadata

        plugin = NFLDomainPlugin()
        metadata = ContractMetadata(domain="nfl", contract_type="win", raw_id="KXNFL-26-WIN-KC")
        assert plugin.get_prediction_context(metadata) == {}

    def test_returns_season_week_from_config(self):
        from sibyl.domains.base import ContractMetadata

        plugin = NFLDomainPlugin()
        plugin.configure({"model_dir": "", "season": 2026, "week": 5})
        metadata = ContractMetadata(domain="nfl", contract_type="win", raw_id="KXNFL-26-WIN-KC")
        ctx = plugin.get_prediction_context(metadata)
        assert ctx["season"] == 2026
        assert ctx["week"] == 5

    def test_partial_config_only_season(self):
        from sibyl.domains.base import ContractMetadata

        plugin = NFLDomainPlugin()
        plugin.configure({"season": 2026})
        metadata = ContractMetadata(domain="nfl", contract_type="win", raw_id="KXNFL-26-WIN-KC")
        ctx = plugin.get_prediction_context(metadata)
        assert ctx == {"season": 2026}


class TestNFLFeatureGroups:
    def test_critical_groups_exist(self):
        critical = [k for k, v in NFL_FEATURE_GROUPS.items() if v["critical"]]
        assert "base_offensive" in critical
        assert "base_defensive" in critical
        assert "nextgen" in critical
        assert "qbr" in critical
        assert "injury" in critical

    def test_all_groups_have_prefixes(self):
        for name, gdef in NFL_FEATURE_GROUPS.items():
            assert "prefixes" in gdef, f"{name} missing prefixes"
            assert len(gdef["prefixes"]) > 0, f"{name} has empty prefixes"

    def test_all_groups_have_min_count(self):
        for name, gdef in NFL_FEATURE_GROUPS.items():
            assert "min_count" in gdef, f"{name} missing min_count"
            assert gdef["min_count"] > 0, f"{name} has zero min_count"
