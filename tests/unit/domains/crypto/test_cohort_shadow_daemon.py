"""Tests for sibyl.domains.crypto.cohort_shadow_daemon — Phase 3b.

Cover the cycle-level orchestration: config parsing, spot snapshot,
contract enumeration, per-contract extract → buffer → sequences →
runner.record_contract, error isolation, and warmup behavior (WaveNet
skipped until buffer ≥ its lookback while shorter-lookback
architectures already score).

Real ``CryptoPriceService`` + ``CryptoFeatureExtractor`` +
``CryptoContractParser`` + ``SingleExpertPredictor`` are all mocked —
the contract under test is the daemon's wiring shape, not each
dependency's math. Real ledger writes ARE exercised via the runner so
we can verify the per-cycle row count by reading the JSONL back.
"""

from __future__ import annotations

import json
import textwrap
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.cohort_shadow import CohortShadowRunner
from sibyl.domains.crypto.cohort_shadow_daemon import (
    CohortShadowConfig,
    CohortShadowDaemon,
    CycleResult,
)
from sibyl.domains.crypto.feature_history import FeatureHistoryBuffer
from sibyl.domains.crypto.single_expert_predictor import SingleExpertPrediction

# ── fixtures + helpers ──────────────────────────────────────────────


@pytest.fixture
def decisions_path(tmp_path: Path) -> Path:
    return tmp_path / "validator_decisions.jsonl"


def _config(tmp_path: Path, decisions_path: Path) -> CohortShadowConfig:
    return CohortShadowConfig(
        cohort_version="v17",
        models_root=tmp_path / "models",
        decisions_path=decisions_path,
        assets=("BTC", "ETH"),
        interval="1h",
        cycle_seconds=60,
        predictors=(
            {"model_id": "crypto_tft_v17", "architecture": "tft"},
            {"model_id": "crypto_wavenet_v17", "architecture": "wavenet"},
        ),
        base_signal={"side": "yes", "price_cents": 47, "edge_cents": 0},
        price_lookback_bars=200,
    )


def _fake_predictor(*, model_id: str, architecture: str, lookback: int, prob: float = 0.62):
    p = MagicMock()
    p.model_id = model_id
    p.architecture = architecture
    p.lookback = lookback
    p.predict = MagicMock(
        return_value=SingleExpertPrediction(
            probability=prob,
            model_id=model_id,
            architecture=architecture,
            lookback=lookback,
            metadata={
                "model_id": model_id,
                "architecture": architecture,
                "cohort_version": "v17",
            },
        )
    )
    return p


def _fake_price_service(spots: dict[str, float] | None = None):
    """Mock CryptoPriceService that returns 1-row OHLCV df per asset."""
    spots = spots if spots is not None else {"BTC": 60000.0, "ETH": 3500.0}

    svc = MagicMock()

    def get_prices(asset: str, lookback_bars: int = 1):
        asset_u = asset.upper()
        if asset_u not in spots:
            return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
        # The extractor reads .iloc[-1]["close"] for the latest; min 1 row.
        rows = max(lookback_bars, 1)
        return pd.DataFrame(
            {
                "timestamp": pd.date_range("2026-01-01", periods=rows, freq="h", tz="UTC"),
                "open": [spots[asset_u]] * rows,
                "high": [spots[asset_u]] * rows,
                "low": [spots[asset_u]] * rows,
                "close": [spots[asset_u]] * rows,
                "volume": [100.0] * rows,
            }
        )

    svc.get_prices = MagicMock(side_effect=get_prices)
    return svc


def _fake_extractor(feature_names: list[str] | None = None):
    feature_names = feature_names or ["ret_1d", "vol_7d", "rsi_14"]
    ext = MagicMock()
    ext.feature_names = MagicMock(return_value=feature_names)
    # Each extract call returns a deterministic but varying dict so
    # buffer accumulation has signal.
    counter = {"n": 0}

    def extract(*, prices, metadata, as_of, **_kw):
        counter["n"] += 1
        return {f: float(counter["n"]) * (i + 1) for i, f in enumerate(feature_names)}

    ext.extract = MagicMock(side_effect=extract)
    return ext


def _fake_parser():
    p = MagicMock()

    def parse(cid: str) -> ContractMetadata | None:
        # Recognize the test contract IDs; everything else returns None.
        if "BTC" in cid:
            return ContractMetadata(
                domain="crypto",
                contract_type="binary",
                raw_id=cid,
                extra={
                    "asset": "BTC",
                    "strike": 95000.0,
                    "expiry": datetime(2026, 2, 15, tzinfo=UTC),
                },
            )
        if "ETH" in cid:
            return ContractMetadata(
                domain="crypto",
                contract_type="binary",
                raw_id=cid,
                extra={
                    "asset": "ETH",
                    "strike": 3000.0,
                    "expiry": datetime(2026, 2, 15, tzinfo=UTC),
                },
            )
        return None

    p.parse = MagicMock(side_effect=parse)
    return p


def _build_daemon(
    tmp_path: Path,
    decisions_path: Path,
    *,
    predictors=None,
    spots: dict[str, float] | None = None,
    feature_names: list[str] | None = None,
) -> CohortShadowDaemon:
    if predictors is None:
        predictors = [
            _fake_predictor(model_id="crypto_tft_v17", architecture="tft", lookback=3),
            _fake_predictor(model_id="crypto_wavenet_v17", architecture="wavenet", lookback=5),
        ]
    config = _config(tmp_path, decisions_path)
    return CohortShadowDaemon(
        config=config,
        price_service=_fake_price_service(spots),
        extractor=_fake_extractor(feature_names),
        parser=_fake_parser(),
        predictors=predictors,
        # Patch generate_paper_contracts via the spot snapshot — see
        # daemon.py: _list_contracts calls the production function. We
        # mock spot prices so the function returns deterministic IDs.
    )


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().strip().splitlines() if line]


# ── CohortShadowConfig parsing ──────────────────────────────────────


class TestConfigFromToml:
    def test_parses_minimal_config(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "cohort.toml"
        cfg_path.write_text(
            textwrap.dedent(
                """
                cohort_version = "v17"
                domain = "crypto"
                decisions_path = "data/validator_decisions.jsonl"
                models_root = "models"
                cycle_seconds = 90

                [[predictors]]
                model_id = "crypto_tft_v17"
                architecture = "tft"
                """
            )
        )
        config = CohortShadowConfig.from_toml(cfg_path)
        assert config.cohort_version == "v17"
        assert config.cycle_seconds == 90
        assert config.models_root == Path("models")
        assert len(config.predictors) == 1
        assert config.predictors[0]["architecture"] == "tft"
        # Defaults filled in for omitted optionals.
        assert config.assets == ("BTC", "ETH")
        assert config.price_lookback_bars == 200

    def test_rejects_missing_required_key(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "broken.toml"
        cfg_path.write_text(
            'cohort_version = "v17"\n'
            'models_root = "models"\n'
            "cycle_seconds = 60\n"
            '[[predictors]]\nmodel_id = "x"\narchitecture = "tft"\n'
        )  # missing decisions_path
        with pytest.raises(ValueError, match="missing required keys"):
            CohortShadowConfig.from_toml(cfg_path)

    def test_rejects_empty_predictors(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "empty.toml"
        cfg_path.write_text(
            'cohort_version = "v17"\ndecisions_path = "x"\nmodels_root = "y"\ncycle_seconds = 60\n'
        )
        with pytest.raises(ValueError, match=r"no.*predictors"):
            CohortShadowConfig.from_toml(cfg_path)

    def test_loads_repo_config(self) -> None:
        # Sanity: the config shipped in PR #166 should round-trip.
        repo_root = Path(__file__).resolve().parents[4]
        cfg_path = repo_root / "configs" / "paper_crypto_v17_cohort.toml"
        assert cfg_path.is_file(), f"missing config at {cfg_path}"
        config = CohortShadowConfig.from_toml(cfg_path)
        assert config.cohort_version == "v17"
        assert len(config.predictors) == 5  # 5 cohort members


# ── CohortShadowDaemon construction ─────────────────────────────────


class TestDaemonConstruction:
    def test_requires_predictors(self, tmp_path: Path, decisions_path: Path):
        with pytest.raises(ValueError, match="at least one predictor"):
            CohortShadowDaemon(
                config=_config(tmp_path, decisions_path),
                price_service=_fake_price_service(),
                extractor=_fake_extractor(),
                parser=_fake_parser(),
                predictors=[],
            )

    def test_buffer_sized_to_longest_lookback(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        # Two predictors with lookbacks 3, 5 → buffer maxlen = 5.
        assert daemon._buffer.maxlen == 5

    def test_explicit_buffer_overrides_default(self, tmp_path, decisions_path):
        config = _config(tmp_path, decisions_path)
        custom = FeatureHistoryBuffer(maxlen=42)
        daemon = CohortShadowDaemon(
            config=config,
            price_service=_fake_price_service(),
            extractor=_fake_extractor(),
            parser=_fake_parser(),
            predictors=[_fake_predictor(model_id="x", architecture="tft", lookback=3)],
            buffer=custom,
        )
        assert daemon._buffer is custom


# ── cycle() — happy path ────────────────────────────────────────────


class TestCycle:
    def test_no_spot_skips_cycle(self, tmp_path, decisions_path):
        # Empty spot dict → cycle exits early, no rows recorded.
        daemon = _build_daemon(tmp_path, decisions_path, spots={})
        result = daemon.cycle()
        assert result.n_contracts_seen == 0
        assert result.n_rows_recorded == 0
        assert result.spot_prices == {}
        assert _read_jsonl(decisions_path) == []

    def test_records_rows_once_warmup_complete(self, tmp_path, decisions_path):
        # Buffer maxlen = 5 (wavenet lookback). Run enough cycles to
        # reach that, then verify rows land.
        daemon = _build_daemon(tmp_path, decisions_path)
        for _ in range(5):
            daemon.cycle()
        # After 5 cycles the buffer is at maxlen and BOTH predictors
        # should produce rows on the next cycle (lookback 3 + 5).
        result = daemon.cycle()
        assert result.n_contracts_seen > 0
        assert result.n_rows_recorded > 0
        rows = _read_jsonl(decisions_path)
        model_ids = {row["signal"]["model_id"] for row in rows}
        # Both architectures contribute after warmup.
        assert "crypto_tft_v17" in model_ids
        assert "crypto_wavenet_v17" in model_ids

    def test_short_lookback_records_during_warmup_skip_long(self, tmp_path, decisions_path):
        # Tft lookback 3, wavenet lookback 8. Mock _list_contracts to
        # return one contract per cycle so buffer growth is one per
        # cycle (matching the test's mental model).
        predictors = [
            _fake_predictor(model_id="crypto_tft_v17", architecture="tft", lookback=3),
            _fake_predictor(model_id="crypto_wavenet_v17", architecture="wavenet", lookback=8),
        ]
        daemon = _build_daemon(tmp_path, decisions_path, predictors=predictors)
        daemon._list_contracts = MagicMock(return_value=["KXBTC-260215-T95000"])  # type: ignore[method-assign]
        # Cycles 1–2: buffer < 3, neither records.
        for _ in range(2):
            daemon.cycle()
        assert len(daemon._buffer) == 2
        # Cycle 3: buffer becomes 3 right after extract/append, so tft
        # CAN record this cycle; wavenet (lookback 8) cannot.
        daemon.cycle()
        rows = _read_jsonl(decisions_path)
        model_ids = {row["signal"]["model_id"] for row in rows}
        assert "crypto_tft_v17" in model_ids
        assert "crypto_wavenet_v17" not in model_ids


# ── failure isolation ──────────────────────────────────────────────


class TestFailureIsolation:
    def test_parse_failure_skips_contract(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        # Parser returns None for unrecognized contracts. Inject one
        # that doesn't match either asset.
        bad_cid = "KXOTHER-260215-T1000"
        # Make _list_contracts return just the bad ID.
        daemon._list_contracts = MagicMock(return_value=[bad_cid])  # type: ignore[method-assign]
        result = daemon.cycle()
        assert result.n_contracts_seen == 1
        assert result.n_contracts_extracted == 0
        assert bad_cid in result.errors_by_contract

    def test_extract_exception_isolated(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        # Override extractor to raise on first call, succeed on second.
        original = daemon._extractor.extract
        call = {"n": 0}

        def maybe_raise(*args, **kwargs):
            call["n"] += 1
            if call["n"] == 1:
                raise RuntimeError("transient extract failure")
            return original(*args, **kwargs)

        daemon._extractor.extract = MagicMock(side_effect=maybe_raise)
        # Cap the contract list at 2 so the test is deterministic.
        daemon._list_contracts = MagicMock(
            return_value=["KXBTC-260215-T95000", "KXETH-260215-T3000"]
        )  # type: ignore[method-assign]
        result = daemon.cycle()
        assert result.n_contracts_seen == 2
        # First contract failed, second extracted.
        assert result.n_contracts_extracted == 1
        assert "KXBTC-260215-T95000" in result.errors_by_contract

    def test_runner_exception_isolated(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        # Warmup the buffer so sequences are available.
        for _ in range(6):
            daemon.cycle()
        # Now make runner.record_contract raise once.
        original = daemon._runner.record_contract
        call = {"n": 0}

        def maybe_raise(**kwargs):
            call["n"] += 1
            if call["n"] == 1:
                raise RuntimeError("transient runner failure")
            return original(**kwargs)

        daemon._runner.record_contract = MagicMock(side_effect=maybe_raise)  # type: ignore[method-assign]
        # 1 cycle = multiple contracts; first contract triggers the raise,
        # subsequent ones still record.
        result = daemon.cycle()
        # Loop completed without crash; subsequent contracts recorded.
        assert isinstance(result, CycleResult)
        # At least one error logged
        assert any(err.startswith("runner:") for err in result.errors_by_contract.values())


# ── run_forever ─────────────────────────────────────────────────────


class TestRunForever:
    def test_respects_max_cycles(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        # Replace sleep with a no-op so the test isn't slow.
        daemon._sleep_fn = MagicMock()
        n = daemon.run_forever(max_cycles=3)
        assert n == 3
        # Sleep called between cycles, but not after the last one.
        assert daemon._sleep_fn.call_count == 2

    def test_continues_after_cycle_raises(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        daemon._sleep_fn = MagicMock()
        call = {"n": 0}
        original_cycle = daemon.cycle

        def flaky_cycle():
            call["n"] += 1
            if call["n"] == 1:
                raise RuntimeError("transient cycle failure")
            return original_cycle()

        daemon.cycle = MagicMock(side_effect=flaky_cycle)  # type: ignore[method-assign]
        n = daemon.run_forever(max_cycles=3)
        assert n == 3
        assert call["n"] == 3


# ── base_signal merge ───────────────────────────────────────────────


class TestBaseSignal:
    def test_includes_spot_price_in_metadata(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path, spots={"BTC": 60000.0})
        # Warmup so a row lands.
        for _ in range(6):
            daemon.cycle()
        rows = _read_jsonl(decisions_path)
        assert rows, "expected at least one row after warmup"
        # The ledger snapshot doesn't include arbitrary metadata keys —
        # but the daemon spread of spot_price into base_signal's metadata
        # is what matters for downstream consumers. Verify via the
        # daemon's helper directly.
        base = daemon._base_signal("KXBTC-260215-T95000", {"BTC": 60000.0})
        assert base["metadata"]["spot_price"] == 60000.0

    def test_no_spot_for_asset_omits_metadata(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path, spots={"BTC": 60000.0})
        base = daemon._base_signal("KXETH-260215-T3000", {"BTC": 60000.0})
        assert "spot_price" not in (base.get("metadata") or {})


# ── feature names eager-capture ─────────────────────────────────────


class TestFeatureNames:
    def test_extractor_feature_names_captured_at_init(self, tmp_path, decisions_path):
        # Construct with one feature list, then mutate the extractor's
        # return after — the daemon's captured list should not change.
        ext = _fake_extractor(["a", "b", "c"])
        config = _config(tmp_path, decisions_path)
        daemon = CohortShadowDaemon(
            config=config,
            price_service=_fake_price_service(),
            extractor=ext,
            parser=_fake_parser(),
            predictors=[_fake_predictor(model_id="crypto_tft_v17", architecture="tft", lookback=3)],
        )
        assert daemon._feature_names == ["a", "b", "c"]
        ext.feature_names = MagicMock(return_value=["x", "y"])
        # Daemon still uses its captured list.
        assert daemon._feature_names == ["a", "b", "c"]


# ── sequences dispatch ──────────────────────────────────────────────


class TestSequenceBuild:
    def test_omits_predictor_with_unmet_lookback(self, tmp_path, decisions_path):
        # Two predictors: lookback 2 and lookback 4. With 3 entries in
        # the buffer, only the first should appear in sequences.
        predictors = [
            _fake_predictor(model_id="short", architecture="tft", lookback=2),
            _fake_predictor(model_id="long", architecture="wavenet", lookback=4),
        ]
        daemon = _build_daemon(tmp_path, decisions_path, predictors=predictors)
        # Inject 3 feature dicts directly.
        daemon._buffer.append({"ret_1d": 1.0, "vol_7d": 0.2, "rsi_14": 50.0})
        daemon._buffer.append({"ret_1d": 1.1, "vol_7d": 0.3, "rsi_14": 51.0})
        daemon._buffer.append({"ret_1d": 1.2, "vol_7d": 0.4, "rsi_14": 52.0})
        sequences = daemon._build_sequences()
        assert "short" in sequences
        assert "long" not in sequences
        assert sequences["short"].shape == (2, 3)
        assert sequences["short"].dtype == np.float32

    def test_all_predictors_present_after_warmup(self, tmp_path, decisions_path):
        predictors = [
            _fake_predictor(model_id="short", architecture="tft", lookback=2),
            _fake_predictor(model_id="long", architecture="wavenet", lookback=4),
        ]
        daemon = _build_daemon(tmp_path, decisions_path, predictors=predictors)
        for _ in range(5):
            daemon._buffer.append({"ret_1d": 1.0, "vol_7d": 0.2, "rsi_14": 50.0})
        sequences = daemon._build_sequences()
        assert sequences.keys() == {"short", "long"}


# ── end-to-end smoke with real runner + ledger ──────────────────────


class TestEndToEnd:
    def test_one_cycle_produces_expected_rows(self, tmp_path, decisions_path):
        """Smoke: warmup → one cycle writes 2 rows (one per predictor)
        per BTC + ETH contract count returned by generate_paper_contracts."""
        # Pre-fill buffer so first cycle's sequences are valid for both.
        predictors = [
            _fake_predictor(model_id="crypto_tft_v17", architecture="tft", lookback=2),
            _fake_predictor(model_id="crypto_wavenet_v17", architecture="wavenet", lookback=2),
        ]
        daemon = _build_daemon(tmp_path, decisions_path, predictors=predictors)
        # Hand-fill buffer to lookback so the first cycle records.
        daemon._buffer.append({"ret_1d": 1.0, "vol_7d": 0.2, "rsi_14": 50.0})
        daemon._buffer.append({"ret_1d": 1.1, "vol_7d": 0.3, "rsi_14": 51.0})
        # Cap the contract list deterministically.
        daemon._list_contracts = MagicMock(return_value=["KXBTC-260215-T95000"])  # type: ignore[method-assign]
        result = daemon.cycle()
        assert result.n_contracts_seen == 1
        assert result.n_contracts_extracted == 1
        # 2 predictors × 1 contract = 2 rows.
        assert result.n_rows_recorded == 2
        rows = _read_jsonl(decisions_path)
        model_ids = sorted({row["signal"]["model_id"] for row in rows})
        assert model_ids == ["crypto_tft_v17", "crypto_wavenet_v17"]

    def test_runner_is_a_real_runner_by_default(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        # The runner field is a real CohortShadowRunner — Phase 3a's class.
        assert isinstance(daemon._runner, CohortShadowRunner)


# ── E10: full feature parity via data_store ─────────────────────────


class TestDataStoreContext:
    """E10: the daemon threads supplementary data into ``extractor.extract``."""

    def _fake_store(self):
        """Mock CryptoDataStore — returns a DataFrame for every loader."""
        from unittest.mock import MagicMock

        import pandas as pd

        ts = pd.Timestamp("2026-01-01", tz="UTC")
        df = pd.DataFrame({"timestamp": [ts], "value": [1.0]})
        store = MagicMock()
        store.load_funding_rates.return_value = df
        store.load_open_interest.return_value = df
        store.load_fear_greed.return_value = df
        store.load_options_chain.return_value = df
        store.load_macro.return_value = df
        store.load_onchain.return_value = df
        store.load_coinmetrics.return_value = df
        store.load_exchange_flow.return_value = df
        return store

    def _capture_extractor(self):
        """Extractor that records the kwargs of the call."""
        from unittest.mock import MagicMock

        ext = _fake_extractor()
        ext.extract = MagicMock(return_value={"feat_0": 1.0, "feat_1": 2.0})
        return ext

    def test_extract_receives_no_context_when_store_absent(self, tmp_path, decisions_path):
        ext = self._capture_extractor()
        daemon = CohortShadowDaemon(
            config=_config(tmp_path, decisions_path),
            price_service=_fake_price_service(),
            extractor=ext,
            parser=_fake_parser(),
            predictors=[_fake_predictor(model_id="m", architecture="tft", lookback=3)],
            data_store=None,
        )
        daemon._extract_features("KXBTCD-26JAN0100000-B100000", datetime.now(UTC))
        assert ext.extract.called
        kwargs = ext.extract.call_args.kwargs
        # Only the three required args, no supplementary kwargs.
        for forbidden in (
            "funding_rates",
            "open_interest",
            "fear_greed",
            "macro",
            "options_chain",
            "onchain_data",
            "coinmetrics_data",
            "exchange_flow_data",
        ):
            assert forbidden not in kwargs

    def test_extract_receives_full_context_when_store_present(self, tmp_path, decisions_path):
        ext = self._capture_extractor()
        store = self._fake_store()
        daemon = CohortShadowDaemon(
            config=_config(tmp_path, decisions_path),
            price_service=_fake_price_service(),
            extractor=ext,
            parser=_fake_parser(),
            predictors=[_fake_predictor(model_id="m", architecture="tft", lookback=3)],
            data_store=store,
        )
        daemon._extract_features("KXBTCD-26JAN0100000-B100000", datetime.now(UTC))
        kwargs = ext.extract.call_args.kwargs
        # All 8 E10 context keys present.
        for required in (
            "funding_rates",
            "open_interest",
            "fear_greed",
            "options_chain",
            "macro",
            "onchain_data",
            "coinmetrics_data",
            "exchange_flow_data",
        ):
            assert required in kwargs, required

    def test_loader_exception_swallowed_per_key(self, tmp_path, decisions_path):
        # If one loader raises, the others still populate; the cycle
        # never falls back to the 3-arg legacy path globally.
        ext = self._capture_extractor()
        store = self._fake_store()
        store.load_funding_rates.side_effect = RuntimeError("boom")
        daemon = CohortShadowDaemon(
            config=_config(tmp_path, decisions_path),
            price_service=_fake_price_service(),
            extractor=ext,
            parser=_fake_parser(),
            predictors=[_fake_predictor(model_id="m", architecture="tft", lookback=3)],
            data_store=store,
        )
        daemon._extract_features("KXBTCD-26JAN0100000-B100000", datetime.now(UTC))
        kwargs = ext.extract.call_args.kwargs
        # Failed loader's key absent; sibling keys still present.
        assert "funding_rates" not in kwargs
        assert "open_interest" in kwargs

    def test_metric_lists_match_sample_generation(self):
        """Constants are pinned to what sample_generation.py uses.

        Drift here means train + inference see different metric sets,
        re-introducing the very gap E10 closes.
        """
        from sibyl.domains.crypto import cohort_shadow_daemon as csd

        assert csd._MACRO_SERIES == ("VIXCLS", "DTWEXBGS", "DGS10", "DGS2", "DFF")
        assert csd._ONCHAIN_METRICS == ("hash-rate", "mempool-size", "n-transactions")
