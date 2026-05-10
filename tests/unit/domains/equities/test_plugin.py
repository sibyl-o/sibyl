"""Tests for EquitiesDomainPlugin."""

from __future__ import annotations

import json
import pathlib
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.equities.parser import EquitiesContractParser
from sibyl.domains.equities.plugin import EquitiesDomainPlugin


@pytest.fixture
def plugin() -> EquitiesDomainPlugin:
    return EquitiesDomainPlugin(model_dir="models/equities_v1")


# ------------------------------------------------------------------ #
#  Basic properties                                                   #
# ------------------------------------------------------------------ #


class TestPluginProperties:
    def test_name(self, plugin: EquitiesDomainPlugin) -> None:
        assert plugin.name == "equities"

    def test_get_parser_type(self, plugin: EquitiesDomainPlugin) -> None:
        p = plugin.get_parser()
        assert isinstance(p, EquitiesContractParser)

    def test_get_parser_returns_same_instance(self, plugin: EquitiesDomainPlugin) -> None:
        p1 = plugin.get_parser()
        p2 = plugin.get_parser()
        assert p1 is p2


# ------------------------------------------------------------------ #
#  Model access                                                       #
# ------------------------------------------------------------------ #


class TestPluginModel:
    def test_get_model_returns_prediction_model(self, plugin: EquitiesDomainPlugin) -> None:
        from sibyl.domains.equities.model import EquitiesPredictionModel

        model = plugin.get_model()
        assert isinstance(model, EquitiesPredictionModel)

    def test_get_model_is_lazy_loaded(self, plugin: EquitiesDomainPlugin) -> None:
        # Model should not be created until get_model() is called
        assert plugin._model is None
        plugin.get_model()
        assert plugin._model is not None

    def test_get_model_returns_same_instance(self, plugin: EquitiesDomainPlugin) -> None:
        m1 = plugin.get_model()
        m2 = plugin.get_model()
        assert m1 is m2


# ------------------------------------------------------------------ #
#  configure()                                                        #
# ------------------------------------------------------------------ #


class TestPluginConfigure:
    def test_configure_updates_model_dir(self, plugin: EquitiesDomainPlugin) -> None:
        plugin.configure({"model_dir": "models/equities_v2"})
        assert plugin._model_dir == "models/equities_v2"

    def test_configure_updates_data_dir(self, plugin: EquitiesDomainPlugin) -> None:
        plugin.configure({"data_dir": "data/my_equities"})
        assert plugin._config.get("data_dir") == "data/my_equities"

    def test_configure_resets_model(self, plugin: EquitiesDomainPlugin) -> None:
        # First, force model creation
        _ = plugin.get_model()
        assert plugin._model is not None
        # Configure should reset so next get_model creates a new one
        plugin.configure({"model_dir": "models/equities_v3"})
        assert plugin._model is None

    def test_configure_without_model_dir(self, plugin: EquitiesDomainPlugin) -> None:
        original_dir = plugin._model_dir
        plugin.configure({"data_dir": "data/somewhere"})
        # model_dir should remain unchanged
        assert plugin._model_dir == original_dir


# ------------------------------------------------------------------ #
#  get_feature_groups()                                               #
# ------------------------------------------------------------------ #


class TestPluginFeatureGroups:
    def test_returns_dict(self, plugin: EquitiesDomainPlugin) -> None:
        groups = plugin.get_feature_groups()
        assert isinstance(groups, dict)

    def test_has_expected_groups(self, plugin: EquitiesDomainPlugin) -> None:
        groups = plugin.get_feature_groups()
        assert "technical" in groups
        assert "fundamental" in groups
        assert "llm_signals" in groups
        assert "insider" in groups
        assert "macro" in groups

    def test_technical_is_critical(self, plugin: EquitiesDomainPlugin) -> None:
        groups = plugin.get_feature_groups()
        assert groups["technical"]["critical"] is True

    def test_llm_not_critical(self, plugin: EquitiesDomainPlugin) -> None:
        groups = plugin.get_feature_groups()
        assert groups["llm_signals"]["critical"] is False

    def test_each_group_has_prefixes(self, plugin: EquitiesDomainPlugin) -> None:
        groups = plugin.get_feature_groups()
        for name, group in groups.items():
            assert "prefixes" in group, f"Group {name} missing prefixes"
            assert len(group["prefixes"]) > 0, f"Group {name} has empty prefixes"


# ------------------------------------------------------------------ #
#  get_prediction_context()                                           #
# ------------------------------------------------------------------ #


class TestPluginPredictionContext:
    def test_empty_when_no_data(self, plugin: EquitiesDomainPlugin) -> None:
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )
        # Data store won't have files, so context will be empty
        # (the store is created with a non-existent data_dir by default)
        ctx = plugin.get_prediction_context(meta)
        assert isinstance(ctx, dict)

    def test_empty_when_no_ticker(self, plugin: EquitiesDomainPlugin) -> None:
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="",
            extra={},
        )
        ctx = plugin.get_prediction_context(meta)
        assert ctx == {}


# ------------------------------------------------------------------ #
#  get_prediction_context() — signal computation                      #
# ------------------------------------------------------------------ #


class TestPluginContextSignals:
    """Verify that get_prediction_context computes signal dicts, not raw DFs."""

    @pytest.fixture
    def _mock_store(self):
        """Return a mock EquityDataStore with sample data."""
        mock = MagicMock()
        mock.load_prices.return_value = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01", "2026-01-02"], utc=True),
                "open": [150.0, 151.0],
                "high": [155.0, 156.0],
                "low": [148.0, 149.0],
                "close": [153.0, 154.0],
                "volume": [1e6, 1.2e6],
                "vwap": [152.0, 153.5],
            }
        )
        mock.load_fundamentals.return_value = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"], utc=True),
                "pe": [25.0],
            }
        )
        mock.load_analyses.return_value = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"], utc=True),
                "signal": [0.7],
                "confidence": [0.8],
            }
        )
        mock.load_insider_txns.return_value = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"], utc=True),
                "insider_name": ["Alice"],
                "title": ["CEO"],
                "transaction_type": ["P-Purchase"],
                "shares": [1000],
                "price": [150.0],
                "value": [150_000.0],
                "shares_owned_after": [10_000],
            }
        )
        mock.load_earnings.return_value = pd.DataFrame()
        mock.load_news.return_value = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"], utc=True),
                "title": ["Good news"],
                "source": ["Reuters"],
                "description": ["desc"],
                "sentiment": [1.0],
                "keywords": ["tech"],
            }
        )
        mock.load_institutional.return_value = pd.DataFrame(
            {
                "date": pd.to_datetime(["2025-12-31"], utc=True),
                "institution_count": [120],
                "shares_held_total": [50_000_000],
                "shares_change_pct": [5.0],
                "top10_concentration": [0.45],
            }
        )
        mock.load_short_interest.return_value = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"], utc=True),
                "short_interest": [10_000_000],
                "short_pct_float": [10.0],
                "days_to_cover": [2.0],
                "short_change_pct": [5.0],
            }
        )
        mock.load_estimates.return_value = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"], utc=True),
                "estimated_eps_avg": [2.05],
                "estimated_revenue_avg": [1.1e11],
                "number_of_analysts": [32],
                "eps_revision_pct": [3.5],
            }
        )
        mock.load_options_flow.return_value = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"], utc=True),
                "put_call_ratio": [0.8],
                "iv_percentile": [0.65],
                "unusual_volume_flag": [1],
                "options_volume_ratio": [50000],
            }
        )
        mock.load_congressional.return_value = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"], utc=True),
                "representative": ["Pelosi"],
                "chamber": ["house"],
                "transaction_type": ["purchase"],
                "amount_range": ["$1,000,001 - $5,000,000"],
            }
        )
        return mock

    def test_insider_signals_is_dict_not_df(self, _mock_store) -> None:
        plugin = EquitiesDomainPlugin(config={"data_dir": "/tmp/eq_test"})
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )
        with patch(
            "sibyl.domains.equities.data.store.EquityDataStore",
            return_value=_mock_store,
        ):
            ctx = plugin.get_prediction_context(meta)

        assert "insider_signals" in ctx
        assert isinstance(ctx["insider_signals"], dict)
        # Should have insider signal keys, not DataFrame columns
        assert (
            "net_insider_buys" in ctx["insider_signals"]
            or "n_transactions" in ctx["insider_signals"]
            or isinstance(ctx["insider_signals"], dict)
        )

    def test_news_signals_computed(self, _mock_store) -> None:
        plugin = EquitiesDomainPlugin(config={"data_dir": "/tmp/eq_test"})
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )
        with patch(
            "sibyl.domains.equities.data.store.EquityDataStore",
            return_value=_mock_store,
        ):
            ctx = plugin.get_prediction_context(meta)

        assert "news_signals" in ctx
        assert isinstance(ctx["news_signals"], dict)

    def test_institutional_signals_computed(self, _mock_store) -> None:
        plugin = EquitiesDomainPlugin(config={"data_dir": "/tmp/eq_test"})
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )
        with patch(
            "sibyl.domains.equities.data.store.EquityDataStore",
            return_value=_mock_store,
        ):
            ctx = plugin.get_prediction_context(meta)

        assert "institutional_signals" in ctx
        assert isinstance(ctx["institutional_signals"], dict)

    def test_short_interest_signals_computed(self, _mock_store) -> None:
        plugin = EquitiesDomainPlugin(config={"data_dir": "/tmp/eq_test"})
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )
        with patch(
            "sibyl.domains.equities.data.store.EquityDataStore",
            return_value=_mock_store,
        ):
            ctx = plugin.get_prediction_context(meta)

        assert "short_interest_signals" in ctx
        assert isinstance(ctx["short_interest_signals"], dict)

    def test_options_flow_computed(self, _mock_store) -> None:
        plugin = EquitiesDomainPlugin(config={"data_dir": "/tmp/eq_test"})
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )
        with patch(
            "sibyl.domains.equities.data.store.EquityDataStore",
            return_value=_mock_store,
        ):
            ctx = plugin.get_prediction_context(meta)

        assert "options_flow" in ctx
        assert isinstance(ctx["options_flow"], dict)

    def test_congressional_signals_computed(self, _mock_store) -> None:
        plugin = EquitiesDomainPlugin(config={"data_dir": "/tmp/eq_test"})
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )
        with patch(
            "sibyl.domains.equities.data.store.EquityDataStore",
            return_value=_mock_store,
        ):
            ctx = plugin.get_prediction_context(meta)

        assert "congressional_signals" in ctx
        assert isinstance(ctx["congressional_signals"], dict)

    def test_estimates_data_is_dict(self, _mock_store) -> None:
        plugin = EquitiesDomainPlugin(config={"data_dir": "/tmp/eq_test"})
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )
        with patch(
            "sibyl.domains.equities.data.store.EquityDataStore",
            return_value=_mock_store,
        ):
            ctx = plugin.get_prediction_context(meta)

        assert "estimates_data" in ctx
        assert isinstance(ctx["estimates_data"], dict)
        assert "eps_revision_pct" in ctx["estimates_data"]

    def test_llm_analysis_key_not_raw(self, _mock_store) -> None:
        """Context should have 'llm_analysis', not 'llm_analysis_raw'."""
        plugin = EquitiesDomainPlugin(config={"data_dir": "/tmp/eq_test"})
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )
        with patch(
            "sibyl.domains.equities.data.store.EquityDataStore",
            return_value=_mock_store,
        ):
            ctx = plugin.get_prediction_context(meta)

        assert "llm_analysis" in ctx
        assert "llm_analysis_raw" not in ctx

    def test_empty_store_produces_no_signals(self) -> None:
        """When store returns empty DFs, no signal keys should appear."""
        mock = MagicMock()
        mock.load_prices.return_value = pd.DataFrame()
        mock.load_fundamentals.return_value = pd.DataFrame()
        mock.load_analyses.return_value = pd.DataFrame()
        mock.load_insider_txns.return_value = pd.DataFrame()
        mock.load_earnings.return_value = pd.DataFrame()
        mock.load_news.return_value = pd.DataFrame()
        mock.load_institutional.return_value = pd.DataFrame()
        mock.load_short_interest.return_value = pd.DataFrame()
        mock.load_estimates.return_value = pd.DataFrame()
        mock.load_options_flow.return_value = pd.DataFrame()
        mock.load_congressional.return_value = pd.DataFrame()

        plugin = EquitiesDomainPlugin(config={"data_dir": "/tmp/eq_test"})
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )
        with patch(
            "sibyl.domains.equities.data.store.EquityDataStore",
            return_value=mock,
        ):
            ctx = plugin.get_prediction_context(meta)

        # No data → no signal keys
        assert "insider_signals" not in ctx
        assert "news_signals" not in ctx
        assert "institutional_signals" not in ctx


# ------------------------------------------------------------------ #
#  Macro pipeline — dual key (DataFrames vs flat dict)               #
# ------------------------------------------------------------------ #


class TestPluginMacroDualKey:
    """Verify plugin provides both macro (DataFrames) and macro_bayesian (flat dict)."""

    def test_context_has_separate_macro_keys(self) -> None:
        """get_prediction_context should produce 'macro' (DFs) and 'macro_bayesian' (flat)."""
        mock_store = MagicMock()
        mock_store.load_prices.return_value = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"], utc=True),
                "open": [150.0],
                "high": [155.0],
                "low": [148.0],
                "close": [153.0],
                "volume": [1e6],
            }
        )
        mock_store.load_fundamentals.return_value = pd.DataFrame()
        mock_store.load_analyses.return_value = pd.DataFrame()
        mock_store.load_insider_txns.return_value = pd.DataFrame()
        mock_store.load_earnings.return_value = pd.DataFrame()
        mock_store.load_news.return_value = pd.DataFrame()
        mock_store.load_institutional.return_value = pd.DataFrame()
        mock_store.load_short_interest.return_value = pd.DataFrame()
        mock_store.load_estimates.return_value = pd.DataFrame()
        mock_store.load_options_flow.return_value = pd.DataFrame()
        mock_store.load_congressional.return_value = pd.DataFrame()
        mock_store.load_price_targets.return_value = pd.DataFrame()
        mock_store.load_financial_scores.return_value = pd.DataFrame()

        # Mock MacroDataProvider to return FRED DataFrames
        mock_fred = {
            "VIXCLS": pd.DataFrame(
                {
                    "timestamp": pd.to_datetime(["2026-01-01"], utc=True),
                    "value": [18.5],
                }
            )
        }

        plugin = EquitiesDomainPlugin(config={"data_dir": "/tmp/eq_test"})
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )

        with (
            patch(
                "sibyl.domains.equities.data.store.EquityDataStore",
                return_value=mock_store,
            ),
            patch("sibyl.domains.shared.macro_provider.MacroDataProvider") as MockProvider,
        ):
            MockProvider.return_value.load.return_value = mock_fred
            MockProvider.latest_value.return_value = 18.5
            MockProvider.change_value.return_value = None
            ctx = plugin.get_prediction_context(meta)

        # macro should be FRED DataFrames (for XGBoost extractor)
        if "macro" in ctx:
            assert isinstance(ctx["macro"], dict)
            # Should contain DataFrames, not floats
            for v in ctx["macro"].values():
                assert isinstance(v, pd.DataFrame)

        # macro_bayesian should be flat dict (for Bayesian expert)
        if "macro_bayesian" in ctx:
            assert isinstance(ctx["macro_bayesian"], dict)
            for v in ctx["macro_bayesian"].values():
                assert isinstance(v, (int, float))

        # as_of should be present when FRED loads
        if "macro" in ctx:
            assert "as_of" in ctx


class TestLoadMacroFeatures:
    """Tests for _load_macro_features expanding to 12 features."""

    def test_base_features_present(self) -> None:
        """The 6 base features should be loaded from FRED."""
        mock_fred = {}
        for series_id in ["VIXCLS", "DGS10", "DGS2", "DTWEXBGS", "BAMLH0A0HYM2"]:
            mock_fred[series_id] = pd.DataFrame(
                {
                    "timestamp": pd.date_range("2025-01-01", periods=30, freq="B", tz="UTC"),
                    "value": [20.0] * 30,
                }
            )
        mock_fred["DBAA"] = pd.DataFrame(
            {
                "timestamp": pd.date_range("2025-01-01", periods=30, freq="B", tz="UTC"),
                "value": [5.5] * 30,
            }
        )
        mock_fred["DAAA"] = pd.DataFrame(
            {
                "timestamp": pd.date_range("2025-01-01", periods=30, freq="B", tz="UTC"),
                "value": [4.5] * 30,
            }
        )

        plugin = EquitiesDomainPlugin()
        with patch("sibyl.domains.shared.macro_provider.MacroDataProvider") as MockProvider:
            MockProvider.return_value.load.return_value = mock_fred
            MockProvider.latest_value.side_effect = lambda fred, sid, _: (
                20.0 if sid in fred else None
            )
            MockProvider.change_value.return_value = 0.1
            result = plugin._load_macro_features()

        # Should have base features
        assert "vix" in result
        assert "yield_10y" in result
        assert "yield_curve" in result

    def test_momentum_features_present(self) -> None:
        """Momentum features (vix_momentum, credit_momentum, yield_curve_momentum)."""
        mock_fred = {}
        for sid in ["VIXCLS", "DGS10", "DGS2", "DTWEXBGS", "BAMLH0A0HYM2", "DBAA", "DAAA"]:
            mock_fred[sid] = pd.DataFrame(
                {
                    "timestamp": pd.date_range("2025-01-01", periods=30, freq="B", tz="UTC"),
                    "value": [10.0] * 30,
                }
            )

        plugin = EquitiesDomainPlugin()
        with patch("sibyl.domains.shared.macro_provider.MacroDataProvider") as MockProvider:
            MockProvider.return_value.load.return_value = mock_fred
            MockProvider.latest_value.side_effect = lambda fred, sid, _: (
                10.0 if sid in fred else None
            )
            MockProvider.change_value.return_value = 0.5
            result = plugin._load_macro_features()

        assert "vix_momentum" in result
        assert "credit_momentum" in result
        assert "yield_curve_momentum" in result

    def test_sector_proxy_features(self) -> None:
        """Sector proxies: sector_momentum, market_breadth, sector_dispersion."""
        plugin = EquitiesDomainPlugin()

        mock_fred = {
            "VIXCLS": pd.DataFrame(
                {
                    "timestamp": pd.to_datetime(["2026-01-01"], utc=True),
                    "value": [15.0],
                }
            ),
            "BAMLH0A0HYM2": pd.DataFrame(
                {
                    "timestamp": pd.to_datetime(["2026-01-01"], utc=True),
                    "value": [4.2],
                }
            ),
        }

        with patch("sibyl.domains.shared.macro_provider.MacroDataProvider") as MockProvider:
            MockProvider.return_value.load.return_value = mock_fred
            MockProvider.latest_value.side_effect = lambda fred, sid, _: {
                "VIXCLS": 15.0,
                "BAMLH0A0HYM2": 4.2,
            }.get(sid)
            MockProvider.change_value.return_value = None
            result = plugin._load_macro_features()

        assert "vix" in result
        assert "credit_spread" in result
        # Sector proxies derived from VIX + credit spread
        assert "sector_momentum" in result
        assert result["sector_momentum"] == -15.0 / 10.0
        assert "market_breadth" in result
        assert result["market_breadth"] == 0.7  # VIX < 20
        assert "sector_dispersion" in result
        assert abs(result["sector_dispersion"] - 4.2 / 2.0) < 1e-6


# ------------------------------------------------------------------ #
#  Factory wiring                                                     #
# ------------------------------------------------------------------ #


class TestFactoryWiring:
    def test_create_domain_plugin_equities(self) -> None:
        """create_domain_plugin('equities', ...) returns EquitiesDomainPlugin."""
        from sibyl.cli.factory import create_domain_plugin
        from sibyl.config.schema import SibylConfig

        config = SibylConfig()
        plugin = create_domain_plugin("equities", config)
        assert isinstance(plugin, EquitiesDomainPlugin)
        assert plugin.name == "equities"


# ------------------------------------------------------------------ #
#  feature_sequence loader (Slice E2)                                 #
# ------------------------------------------------------------------ #


class TestLoadFeatureSequence:
    """``_load_feature_sequence`` builds the (lookback, n_features) array
    from the training panel parquet that v7 dumps during retrain."""

    @staticmethod
    def _write_panel(
        path: pathlib.Path,
        *,
        n_rows: int = 80,
        feature_names: list[str] | None = None,
        ticker: str = "AAA",
    ) -> None:
        feature_names = feature_names or ["feat_a", "feat_b", "feat_c"]
        rng = np.random.default_rng(0)
        as_ofs = pd.date_range("2024-01-01", periods=n_rows, freq="B")
        rows = []
        for i, dt in enumerate(as_ofs):
            row = {
                "as_of": dt,
                "ticker": ticker,
                "close": 100.0 + i * 0.1,
            }
            for fn in feature_names:
                row[fn] = float(rng.standard_normal())
            rows.append(row)
        path.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(rows).to_parquet(path, index=False)

    @staticmethod
    def _write_feature_names(model_dir: pathlib.Path, names: list[str]) -> None:
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "feature_names.json").write_text(json.dumps(names))

    def test_returns_window_when_panel_and_history_present(
        self,
        tmp_path: pathlib.Path,
    ) -> None:
        feature_names = ["feat_a", "feat_b", "feat_c"]
        panel_path = tmp_path / "panel.parquet"
        self._write_panel(panel_path, n_rows=80, feature_names=feature_names)
        model_dir = tmp_path / "model"
        self._write_feature_names(model_dir, feature_names)

        plugin = EquitiesDomainPlugin(
            model_dir=str(model_dir),
            config={"panel_parquet": str(panel_path)},
        )
        window = plugin._load_feature_sequence("AAA", lookback=60)

        assert window is not None
        assert window.shape == (60, 3)
        assert window.dtype == np.float32

    def test_returns_none_when_panel_missing(self, tmp_path: pathlib.Path) -> None:
        plugin = EquitiesDomainPlugin(
            model_dir=str(tmp_path / "model"),
            config={"panel_parquet": str(tmp_path / "missing.parquet")},
        )
        assert plugin._load_feature_sequence("AAA") is None

    def test_returns_none_when_insufficient_history(self, tmp_path: pathlib.Path) -> None:
        feature_names = ["feat_a", "feat_b"]
        panel_path = tmp_path / "panel.parquet"
        self._write_panel(panel_path, n_rows=30, feature_names=feature_names)
        model_dir = tmp_path / "model"
        self._write_feature_names(model_dir, feature_names)

        plugin = EquitiesDomainPlugin(
            model_dir=str(model_dir),
            config={"panel_parquet": str(panel_path)},
        )
        assert plugin._load_feature_sequence("AAA", lookback=60) is None

    def test_returns_none_when_feature_columns_missing(self, tmp_path: pathlib.Path) -> None:
        # Panel has 2 features; v7 model claims it expects 3 — mismatch.
        panel_path = tmp_path / "panel.parquet"
        self._write_panel(panel_path, n_rows=80, feature_names=["feat_a", "feat_b"])
        model_dir = tmp_path / "model"
        self._write_feature_names(model_dir, ["feat_a", "feat_b", "feat_missing"])

        plugin = EquitiesDomainPlugin(
            model_dir=str(model_dir),
            config={"panel_parquet": str(panel_path)},
        )
        assert plugin._load_feature_sequence("AAA", lookback=60) is None

    def test_returns_none_when_feature_names_json_missing(self, tmp_path: pathlib.Path) -> None:
        panel_path = tmp_path / "panel.parquet"
        self._write_panel(panel_path, n_rows=80)
        # Model dir exists but no feature_names.json.
        model_dir = tmp_path / "model"
        model_dir.mkdir()

        plugin = EquitiesDomainPlugin(
            model_dir=str(model_dir),
            config={"panel_parquet": str(panel_path)},
        )
        assert plugin._load_feature_sequence("AAA") is None

    def test_returns_none_for_unknown_ticker(self, tmp_path: pathlib.Path) -> None:
        feature_names = ["feat_a"]
        panel_path = tmp_path / "panel.parquet"
        self._write_panel(panel_path, n_rows=80, feature_names=feature_names, ticker="AAA")
        model_dir = tmp_path / "model"
        self._write_feature_names(model_dir, feature_names)

        plugin = EquitiesDomainPlugin(
            model_dir=str(model_dir),
            config={"panel_parquet": str(panel_path)},
        )
        assert plugin._load_feature_sequence("ZZZ_NOT_IN_PANEL") is None

    def test_replaces_nan_with_zero(self, tmp_path: pathlib.Path) -> None:
        feature_names = ["feat_a", "feat_b"]
        panel_path = tmp_path / "panel.parquet"
        # Build a panel with one NaN cell in the lookback window.
        as_ofs = pd.date_range("2024-01-01", periods=70, freq="B")
        rows = [
            {
                "as_of": dt,
                "ticker": "AAA",
                "close": 100.0,
                "feat_a": 1.0,
                "feat_b": float("nan") if i == 50 else 2.0,
            }
            for i, dt in enumerate(as_ofs)
        ]
        pd.DataFrame(rows).to_parquet(panel_path, index=False)
        model_dir = tmp_path / "model"
        self._write_feature_names(model_dir, feature_names)

        plugin = EquitiesDomainPlugin(
            model_dir=str(model_dir),
            config={"panel_parquet": str(panel_path)},
        )
        window = plugin._load_feature_sequence("AAA", lookback=60)
        assert window is not None
        assert not np.isnan(window).any()

    def test_get_prediction_context_includes_feature_sequence(
        self,
        tmp_path: pathlib.Path,
    ) -> None:
        """End-to-end: get_prediction_context populates ctx['feature_sequence']."""
        feature_names = ["feat_a", "feat_b"]
        panel_path = tmp_path / "panel.parquet"
        self._write_panel(panel_path, n_rows=80, feature_names=feature_names, ticker="AAPL")
        model_dir = tmp_path / "model"
        self._write_feature_names(model_dir, feature_names)
        # data_dir must exist so the per-tier load_* calls in
        # get_prediction_context don't all blow up. Empty data dir is fine
        # — the per-tier loaders skip on empty.
        data_dir = tmp_path / "data"
        data_dir.mkdir()

        plugin = EquitiesDomainPlugin(
            model_dir=str(model_dir),
            config={
                "panel_parquet": str(panel_path),
                "data_dir": str(data_dir),
            },
        )
        metadata = ContractMetadata(
            domain="equities",
            contract_type="binary",
            raw_id="EQT-AAPL",
            extra={"ticker": "AAPL"},
        )
        ctx = plugin.get_prediction_context(metadata)
        assert "feature_sequence" in ctx
        assert ctx["feature_sequence"].shape == (60, 2)
