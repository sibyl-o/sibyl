"""Tests for sibyl.domains.crypto.cohort_shadow_daemon — Phase 3b (bracket rework).

Cover the cycle-level orchestration: config parsing, spot snapshot, live/synthetic
market discovery, per-contract sequence build (from OHLCV history via
``build_contract_sequence``), runner fan-out, and error isolation.

Real ``CryptoPriceService`` + ``CryptoFeatureExtractor`` + ``CryptoContractParser``
+ ``SingleExpertPredictor`` are mocked — the contract under test is the daemon's
wiring shape. Real ledger writes ARE exercised via the runner so per-cycle row
counts can be verified by reading the JSONL back.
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
from sibyl.domains.crypto.cohort_shadow_daemon import (
    CohortShadowConfig,
    CohortShadowDaemon,
    CycleResult,
)
from sibyl.domains.crypto.single_expert_predictor import SingleExpertPrediction

# ── fixtures + helpers ──────────────────────────────────────────────


@pytest.fixture
def decisions_path(tmp_path: Path) -> Path:
    return tmp_path / "validator_decisions.jsonl"


def _config(
    tmp_path: Path,
    decisions_path: Path,
    *,
    use_live_scan: bool = False,
    cap_between: int = 8,
) -> CohortShadowConfig:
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
        price_lookback_bars=20,
        use_live_scan=use_live_scan,
        cap_between=cap_between,
    )


def _fake_predictor(*, model_id: str, architecture: str, lookback: int, prob: float = 0.62):
    p = MagicMock()
    p.model_id = model_id
    p.architecture = architecture
    p.lookback = lookback
    p._cohort_version = "v17"  # real str (record_known_prediction guards on isinstance)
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
    """Mock CryptoPriceService returning a multi-bar OHLCV df per asset."""
    spots = spots if spots is not None else {"BTC": 60000.0, "ETH": 3500.0}
    svc = MagicMock()

    def get_prices(asset: str, lookback_bars: int = 1):
        asset_u = asset.upper()
        if asset_u not in spots:
            return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
        rows = max(lookback_bars, 1)
        # slight ramp so per-bar windows differ (point-in-time signal)
        closes = [spots[asset_u] + i for i in range(rows)]
        return pd.DataFrame(
            {
                "timestamp": pd.date_range("2026-01-01", periods=rows, freq="h", tz="UTC"),
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "volume": [100.0] * rows,
            }
        )

    svc.get_prices = MagicMock(side_effect=get_prices)
    return svc


def _fake_extractor(feature_names: list[str] | None = None):
    feature_names = feature_names or ["ret_1d", "vol_7d", "rsi_14"]
    ext = MagicMock()
    ext.feature_names = MagicMock(return_value=feature_names)
    counter = {"n": 0}

    def extract(*, prices, metadata, as_of, **_kw):
        counter["n"] += 1
        return {f: float(counter["n"]) * (i + 1) for i, f in enumerate(feature_names)}

    ext.extract = MagicMock(side_effect=extract)
    return ext


def _meta_for(cid: str) -> ContractMetadata | None:
    if "BTC" in cid:
        asset, strike = "BTC", 95000.0
    elif "ETH" in cid:
        asset, strike = "ETH", 3000.0
    else:
        return None
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id=cid,
        extra={"asset": asset, "strike": strike, "direction": "above"},
    )


def _fake_parser():
    """Mock parser exposing parse + parse_from_market (overlay geometry)."""
    p = MagicMock()
    p.parse = MagicMock(side_effect=_meta_for)

    def parse_from_market(market: dict) -> ContractMetadata | None:
        cid = market.get("ticker") or market.get("contract_id") or ""
        meta = _meta_for(cid)
        if meta is None:
            return None
        st = market.get("strike_type")
        if st:
            meta.extra["strike_type"] = st
            meta.extra["floor"] = market.get("floor_strike")
            meta.extra["cap"] = market.get("cap_strike")
            if st == "between":
                meta = ContractMetadata(
                    domain="crypto",
                    contract_type="price_between",
                    raw_id=cid,
                    extra={**meta.extra, "direction": "between"},
                )
        return meta

    p.parse_from_market = MagicMock(side_effect=parse_from_market)
    return p


def _build_daemon(
    tmp_path: Path,
    decisions_path: Path,
    *,
    predictors=None,
    spots: dict[str, float] | None = None,
    feature_names: list[str] | None = None,
    client_factory=None,
    use_live_scan: bool = False,
    cap_between: int = 8,
) -> CohortShadowDaemon:
    if predictors is None:
        predictors = [
            _fake_predictor(model_id="crypto_tft_v17", architecture="tft", lookback=3),
            _fake_predictor(model_id="crypto_wavenet_v17", architecture="wavenet", lookback=5),
        ]
    config = _config(tmp_path, decisions_path, use_live_scan=use_live_scan, cap_between=cap_between)
    return CohortShadowDaemon(
        config=config,
        price_service=_fake_price_service(spots),
        extractor=_fake_extractor(feature_names),
        parser=_fake_parser(),
        predictors=predictors,
        client_factory=client_factory,
    )


def _market(cid: str, *, strike_type=None, floor=None, cap=None) -> dict:
    return {"ticker": cid, "strike_type": strike_type, "floor_strike": floor, "cap_strike": cap}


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
        assert config.assets == ("BTC", "ETH")
        assert config.price_lookback_bars == 200
        # bracket-remediation defaults
        assert config.use_live_scan is False
        assert config.cap_between == 8

    def test_parses_bracket_knobs(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "cohort.toml"
        cfg_path.write_text(
            textwrap.dedent(
                """
                cohort_version = "v17"
                decisions_path = "x"
                models_root = "y"
                cycle_seconds = 60
                use_live_scan = true
                cap_between = 12
                [[predictors]]
                model_id = "crypto_tft_v17"
                architecture = "tft"
                """
            )
        )
        config = CohortShadowConfig.from_toml(cfg_path)
        assert config.use_live_scan is True
        assert config.cap_between == 12

    def test_rejects_missing_required_key(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "broken.toml"
        cfg_path.write_text(
            'cohort_version = "v17"\n'
            'models_root = "models"\n'
            "cycle_seconds = 60\n"
            '[[predictors]]\nmodel_id = "x"\narchitecture = "tft"\n'
        )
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
        repo_root = Path(__file__).resolve().parents[4]
        cfg_path = repo_root / "configs" / "paper_crypto_v17_cohort.toml"
        assert cfg_path.is_file(), f"missing config at {cfg_path}"
        config = CohortShadowConfig.from_toml(cfg_path)
        assert config.cohort_version == "v17"
        assert len(config.predictors) == 5  # 5 cohort members


# ── construction ────────────────────────────────────────────────────


class TestDaemonConstruction:
    def test_empty_predictors_constructs_as_noop(self, tmp_path: Path, decisions_path: Path):
        """0 loaded predictors must NOT raise — the daemon runs no-op cycles.

        Regression (2026-06-05): the runner documents 0 loaded predictors as a
        valid no-op (artifacts not yet trained), but the constructor used to
        raise ValueError, so the runner returned 1 and systemd Restart=always
        crash-looped into a start-limit-hit. The config-level guard (a config
        with no declared members) still raises — see test_rejects_empty_predictors.
        """
        daemon = CohortShadowDaemon(
            config=_config(tmp_path, decisions_path),
            price_service=_fake_price_service(),
            extractor=_fake_extractor(),
            parser=_fake_parser(),
            predictors=[],
        )
        assert daemon._max_lookback == 0  # max(..., default=0) on empty

    def test_max_lookback_captured(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        assert daemon._max_lookback == 5  # max(3, 5)


# ── cycle() — happy path (no warmup: sequences built from history) ───


class TestCycle:
    def test_no_spot_skips_cycle(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path, spots={})
        result = daemon.cycle()
        assert result.n_contracts_seen == 0
        assert result.n_rows_recorded == 0
        assert result.spot_prices == {}
        assert _read_jsonl(decisions_path) == []

    def test_records_rows_first_cycle_no_warmup(self, tmp_path, decisions_path):
        # Sequences are built from price history immediately — no cold warmup.
        daemon = _build_daemon(tmp_path, decisions_path)
        daemon._list_markets = MagicMock(  # type: ignore[method-assign]
            return_value=[_market("KXBTC-260215-T95000")]
        )
        result = daemon.cycle()
        assert result.n_contracts_extracted == 1
        assert result.n_rows_recorded == 2  # both predictors, first cycle
        model_ids = {row["signal"]["model_id"] for row in _read_jsonl(decisions_path)}
        assert model_ids == {"crypto_tft_v17", "crypto_wavenet_v17"}

    def test_between_bracket_metadata_recorded(self, tmp_path, decisions_path):
        # Strike-sensitive fakes (P0-1): a lone between-bracket is a 2-boundary
        # ladder, and a constant P(S>boundary) across it is the degenerate leak
        # the flat-sweep tripwire now (correctly) skips.
        daemon = _build_daemon(
            tmp_path,
            decisions_path,
            predictors=[
                _ladder_predictor(model_id="crypto_tft_v17", architecture="tft", probs=[0.8, 0.3]),
                _ladder_predictor(
                    model_id="crypto_wavenet_v17", architecture="wavenet", probs=[0.7, 0.4]
                ),
            ],
        )
        daemon._list_markets = MagicMock(  # type: ignore[method-assign]
            return_value=[
                _market("KXBTC-26JUN0213-B95000", strike_type="between", floor=94000, cap=95999.99)
            ]
        )
        result = daemon.cycle()
        assert result.n_rows_recorded == 2
        # parse_from_market was used (not parse) and carried bracket geometry
        daemon._parser.parse_from_market.assert_called()


# ── live scan + fallback ────────────────────────────────────────────


class TestListMarkets:
    def test_live_scan_used_when_enabled(self, tmp_path, decisions_path, monkeypatch):
        scan_client = MagicMock()
        daemon = _build_daemon(
            tmp_path, decisions_path, client_factory=lambda: scan_client, use_live_scan=True
        )
        markets = [_market("KXBTC-26JUN0213-B95000", strike_type="between", floor=94000, cap=95999)]
        called = {}

        def fake_scan_sync(client, assets, spot, *, cap_between, status="open"):
            called["client"] = client
            called["cap_between"] = cap_between
            return markets

        monkeypatch.setattr(
            "sibyl.domains.crypto.bracket_scan.scan_crypto_bracket_markets_sync", fake_scan_sync
        )
        out = daemon._list_markets({"BTC": 95000.0})
        assert out == markets
        assert called["client"] is scan_client  # the factory-built client is scanned
        assert daemon._last_markets == markets  # cached

    def test_scan_failure_falls_back_to_cache(self, tmp_path, decisions_path, monkeypatch):
        daemon = _build_daemon(
            tmp_path, decisions_path, client_factory=lambda: MagicMock(), use_live_scan=True
        )
        cached = [_market("KXETH-26JUN0213-B3000", strike_type="between", floor=2900, cap=3099)]
        daemon._last_markets = cached

        def boom(*a, **k):
            raise RuntimeError("kalshi down")

        monkeypatch.setattr(
            "sibyl.domains.crypto.bracket_scan.scan_crypto_bracket_markets_sync", boom
        )
        out = daemon._list_markets({"ETH": 3000.0})
        assert out == cached  # degrades to stale, not empty

    def test_empty_scan_falls_back_to_cache(self, tmp_path, decisions_path, monkeypatch):
        daemon = _build_daemon(
            tmp_path, decisions_path, client_factory=lambda: MagicMock(), use_live_scan=True
        )
        cached = [_market("KXETH-26JUN0213-B3000", strike_type="between", floor=2900, cap=3099)]
        daemon._last_markets = cached
        monkeypatch.setattr(
            "sibyl.domains.crypto.bracket_scan.scan_crypto_bracket_markets_sync",
            lambda *a, **k: [],
        )
        assert daemon._list_markets({"ETH": 3000.0}) == cached

    def test_synthetic_fallback_when_no_scan_client(self, tmp_path, decisions_path):
        # use_live_scan False (default) → synthetic generate_paper_contracts path
        daemon = _build_daemon(tmp_path, decisions_path)
        out = daemon._list_markets({"BTC": 60000.0, "ETH": 3500.0})
        assert out  # non-empty synthetic markets
        assert all("ticker" in m for m in out)
        # synthetic markets carry no geometry
        assert all(m.get("strike_type") is None for m in out)

    def test_live_scan_builds_fresh_client_each_cycle(self, tmp_path, decisions_path, monkeypatch):
        # The daemon must build a FRESH client per cycle via client_factory (never
        # reuse a persistent one), so the sync wrapper can close it in-loop — the
        # asyncio "Event loop is closed" fix (2652 tracebacks/day on gmk).
        built: list = []

        def factory():
            c = MagicMock()
            built.append(c)
            return c

        daemon = _build_daemon(tmp_path, decisions_path, client_factory=factory, use_live_scan=True)
        seen: list = []

        def fake_scan_sync(client, assets, spot, *, cap_between, status="open"):
            seen.append(client)
            return [
                _market("KXBTC-26JUN0213-B95000", strike_type="between", floor=94000, cap=95999)
            ]

        monkeypatch.setattr(
            "sibyl.domains.crypto.bracket_scan.scan_crypto_bracket_markets_sync", fake_scan_sync
        )
        daemon._list_markets({"BTC": 95000.0})
        daemon._list_markets({"BTC": 95000.0})
        assert len(built) == 2  # a fresh client built each cycle
        assert seen == built  # the freshly-built client is the one scanned
        assert seen[0] is not seen[1]  # never reused across cycles


# ── failure isolation ──────────────────────────────────────────────


class TestFailureIsolation:
    def test_unparseable_market_skipped(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        daemon._list_markets = MagicMock(return_value=[_market("KXOTHER-260215-T1")])  # type: ignore[method-assign]
        result = daemon.cycle()
        assert result.n_contracts_seen == 1
        assert result.n_contracts_extracted == 0
        assert "KXOTHER-260215-T1" in result.errors_by_contract

    def test_extract_exception_isolated(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        original = daemon._extractor.extract
        call = {"n": 0}

        def maybe_raise(*args, **kwargs):
            call["n"] += 1
            if call["n"] == 1:
                raise RuntimeError("transient extract failure")
            return original(*args, **kwargs)

        daemon._extractor.extract = MagicMock(side_effect=maybe_raise)
        daemon._list_markets = MagicMock(  # type: ignore[method-assign]
            return_value=[_market("KXBTC-260215-T95000"), _market("KXETH-260215-T3000")]
        )
        result = daemon.cycle()
        assert result.n_contracts_seen == 2
        # First contract's sequence build failed; second succeeded.
        assert result.n_contracts_extracted == 1
        assert "KXBTC-260215-T95000" in result.errors_by_contract

    def test_runner_exception_isolated(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        original = daemon._runner.record_contract
        call = {"n": 0}

        def maybe_raise(**kwargs):
            call["n"] += 1
            if call["n"] == 1:
                raise RuntimeError("transient runner failure")
            return original(**kwargs)

        daemon._runner.record_contract = MagicMock(side_effect=maybe_raise)  # type: ignore[method-assign]
        daemon._list_markets = MagicMock(  # type: ignore[method-assign]
            return_value=[_market("KXBTC-260215-T95000"), _market("KXETH-260215-T3000")]
        )
        result = daemon.cycle()
        assert isinstance(result, CycleResult)
        assert any(err.startswith("runner:") for err in result.errors_by_contract.values())


# ── run_forever ─────────────────────────────────────────────────────


class TestRunForever:
    def test_respects_max_cycles(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        daemon._sleep_fn = MagicMock()
        n = daemon.run_forever(max_cycles=3)
        assert n == 3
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
        meta = _meta_for("KXBTC-260215-T95000")
        base = daemon._base_signal_for("KXBTC-260215-T95000", meta, {"BTC": 60000.0})
        assert base["metadata"]["spot_price"] == 60000.0

    def test_no_spot_for_asset_omits_spot(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        meta = _meta_for("KXETH-260215-T3000")
        base = daemon._base_signal_for("KXETH-260215-T3000", meta, {"BTC": 60000.0})
        assert "spot_price" not in (base.get("metadata") or {})

    def test_bracket_geometry_in_metadata(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        meta = ContractMetadata(
            domain="crypto",
            contract_type="price_between",
            raw_id="KXBTC-26JUN0213-B95000",
            extra={"asset": "BTC", "strike_type": "between", "floor": 94000, "cap": 95999.99},
        )
        base = daemon._base_signal_for("KXBTC-26JUN0213-B95000", meta, {"BTC": 95000.0})
        assert base["metadata"]["strike_type"] == "between"
        assert base["metadata"]["floor"] == 94000
        assert base["metadata"]["cap"] == 95999.99


# ── feature names eager-capture ─────────────────────────────────────


class TestFeatureNames:
    def test_extractor_feature_names_captured_at_init(self, tmp_path, decisions_path):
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
        assert daemon._feature_names == ["a", "b", "c"]


# ── per-contract sequence build ─────────────────────────────────────


class TestSequenceBuild:
    def test_sequences_sliced_per_predictor_lookback(self, tmp_path, decisions_path):
        predictors = [
            _fake_predictor(model_id="short", architecture="tft", lookback=2),
            _fake_predictor(model_id="long", architecture="wavenet", lookback=4),
        ]
        daemon = _build_daemon(tmp_path, decisions_path, predictors=predictors)
        cid, sequences, meta = daemon._sequences_for_market(
            _market("KXBTC-260215-T95000"), datetime(2026, 2, 1, tzinfo=UTC)
        )
        assert cid == "KXBTC-260215-T95000"
        assert sequences.keys() == {"short", "long"}
        assert sequences["short"].shape == (2, 3)
        assert sequences["long"].shape == (4, 3)
        assert sequences["short"].dtype == np.float32

    def test_no_sequence_when_prices_empty(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        daemon._price_service.get_prices = MagicMock(
            return_value=pd.DataFrame(
                columns=["timestamp", "open", "high", "low", "close", "volume"]
            )
        )
        cid, sequences, meta = daemon._sequences_for_market(
            _market("KXBTC-260215-T95000"), datetime(2026, 2, 1, tzinfo=UTC)
        )
        assert cid == "KXBTC-260215-T95000"
        assert sequences == {}


# ── end-to-end smoke with real runner + ledger ──────────────────────


class TestEndToEnd:
    def test_one_cycle_two_contracts_writes_rows(self, tmp_path, decisions_path):
        predictors = [
            _fake_predictor(model_id="crypto_tft_v17", architecture="tft", lookback=2),
            _fake_predictor(model_id="crypto_wavenet_v17", architecture="wavenet", lookback=2),
        ]
        daemon = _build_daemon(tmp_path, decisions_path, predictors=predictors)
        daemon._list_markets = MagicMock(  # type: ignore[method-assign]
            return_value=[_market("KXBTC-260215-T95000"), _market("KXETH-260215-T3000")]
        )
        result = daemon.cycle()
        assert result.n_contracts_seen == 2
        assert result.n_contracts_extracted == 2
        # 2 predictors × 2 contracts = 4 rows
        assert result.n_rows_recorded == 4
        rows = _read_jsonl(decisions_path)
        model_ids = sorted({row["signal"]["model_id"] for row in rows})
        assert model_ids == ["crypto_tft_v17", "crypto_wavenet_v17"]


def _event(event="KXBTC-26JUN0213") -> list[dict]:
    """A full bracket event: less tail, 2 between brackets, greater tail."""
    return [
        {
            "ticker": f"{event}-T100",
            "event_ticker": event,
            "strike_type": "less",
            "cap_strike": 100,
        },
        {
            "ticker": f"{event}-B105",
            "event_ticker": event,
            "strike_type": "between",
            "floor_strike": 100,
            "cap_strike": 110,
        },
        {
            "ticker": f"{event}-B115",
            "event_ticker": event,
            "strike_type": "between",
            "floor_strike": 110,
            "cap_strike": 120,
        },
        {
            "ticker": f"{event}-T120",
            "event_ticker": event,
            "strike_type": "greater",
            "floor_strike": 120,
        },
    ]


class TestResolveFeatureNames:
    """P0-1 (a): sequences must be built on the MODELS' trained feature_cols,
    not the extractor's full (growing) list — the width mismatch made every
    predict() raise and the old 0.5 fallback turned that into the dead stream."""

    def test_consensus_feature_cols_win_over_extractor(self, tmp_path, decisions_path):
        cols = ["ret_1d", "moneyness", "tte_days"]
        preds = [
            _fake_predictor(model_id="crypto_tft_v17", architecture="tft", lookback=3),
            _fake_predictor(model_id="crypto_wavenet_v17", architecture="wavenet", lookback=5),
        ]
        for p in preds:
            p.feature_cols = list(cols)
        daemon = _build_daemon(tmp_path, decisions_path, predictors=preds)
        assert daemon._feature_names == cols  # NOT the extractor's default 3-name list

    def test_no_feature_cols_falls_back_to_extractor(self, tmp_path, decisions_path):
        preds = [
            _fake_predictor(model_id="crypto_tft_v17", architecture="tft", lookback=3),
        ]
        preds[0].feature_cols = None
        daemon = _build_daemon(tmp_path, decisions_path, predictors=preds)
        assert daemon._feature_names == ["ret_1d", "vol_7d", "rsi_14"]  # extractor default

    def test_divergent_member_excluded_consensus_used(self, tmp_path, decisions_path, caplog):
        # Panel (a)-review: a same-width different-order divergence would NOT
        # raise — the model would silently predict on WRONG features. Divergent
        # members are therefore EXCLUDED at startup, never left to serve.
        import logging as _logging

        a = _fake_predictor(model_id="crypto_tft_v17", architecture="tft", lookback=3)
        b = _fake_predictor(model_id="crypto_kan_v17", architecture="kan", lookback=3)
        a.feature_cols = ["ret_1d", "moneyness"]
        b.feature_cols = ["moneyness", "ret_1d"]  # same width, different ORDER
        with caplog.at_level(_logging.ERROR):
            daemon = _build_daemon(tmp_path, decisions_path, predictors=[a, b])
        assert daemon._feature_names == ["ret_1d", "moneyness"]  # first = consensus
        assert [p.model_id for p in daemon._predictors] == ["crypto_tft_v17"]  # b EXCLUDED
        assert any("EXCLUDING crypto_kan_v17" in r.message for r in caplog.records)

    def test_empty_feature_cols_treated_as_legacy(self, tmp_path, decisions_path):
        # Present-but-empty cols = corrupt train_meta → treated as no-cols; with
        # no other cols-bearing member, falls back to the extractor list and the
        # member is KEPT (its predicts fail-and-count per event, honest).
        p = _fake_predictor(model_id="crypto_tft_v17", architecture="tft", lookback=3)
        p.feature_cols = []
        daemon = _build_daemon(tmp_path, decisions_path, predictors=[p])
        assert daemon._feature_names == ["ret_1d", "vol_7d", "rsi_14"]  # extractor default
        assert len(daemon._predictors) == 1


def _ladder_predictor(*, model_id: str, architecture: str, lookback: int = 2, probs=None):
    """A strike-SENSITIVE fake: P(S>boundary) sweeps ``probs`` per boundary call.

    P0-1 (2026-07-15): the old constant-prob fakes now (correctly) trip the
    flat-sweep tripwire — a constant P(S>K) telescopes into a degenerate
    partition, which is exactly the live failure the guard exists to stop. The
    ladder tests therefore use a monotone-decreasing sweep, cycled so multiple
    events/cycles keep working.
    """
    import itertools

    p = MagicMock()
    p.model_id = model_id
    p.architecture = architecture
    p.lookback = lookback
    p._cohort_version = "v17"
    seq = itertools.cycle(probs or [0.9, 0.5, 0.2])

    def _predict(_seq):
        prob = next(seq)
        return SingleExpertPrediction(
            probability=prob,
            model_id=model_id,
            architecture=architecture,
            lookback=lookback,
            metadata={"model_id": model_id, "architecture": architecture},
        )

    p.predict = MagicMock(side_effect=_predict)
    return p


def _ladder_predictors():
    return [
        _ladder_predictor(model_id="crypto_tft_v17", architecture="tft"),
        _ladder_predictor(model_id="crypto_wavenet_v17", architecture="wavenet"),
    ]


class TestEventLadderCohort:
    """Real bracket events go through the coherent event-ladder, not per-contract."""

    def test_records_band_prob_per_bracket_per_challenger(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path, predictors=_ladder_predictors())
        daemon._list_markets = MagicMock(return_value=_event())  # type: ignore[method-assign]
        result = daemon.cycle()
        # 4 brackets × 2 challengers = 8 rows, via the event-ladder path.
        assert result.n_rows_recorded == 8
        rows = _read_jsonl(decisions_path)
        assert {r["signal"]["strategy"] for r in rows} == {"v17_cohort_shadow_ladder"}
        assert {r["signal"]["model_id"] for r in rows} == {
            "crypto_tft_v17",
            "crypto_wavenet_v17",
        }

    def test_band_probs_sum_to_one_per_challenger(self, tmp_path, decisions_path):
        # Strike-sensitive sweep → coherent PMF telescopes to 1 across the event.
        daemon = _build_daemon(tmp_path, decisions_path, predictors=_ladder_predictors())
        daemon._list_markets = MagicMock(return_value=_event())  # type: ignore[method-assign]
        daemon.cycle()
        rows = _read_jsonl(decisions_path)
        by_model: dict[str, float] = {}
        for r in rows:
            by_model[r["signal"]["model_id"]] = by_model.get(r["signal"]["model_id"], 0.0) + float(
                r["signal"]["model_prob"]
            )
        # Guard against a vacuous pass: both challengers must actually have recorded.
        assert set(by_model) == {"crypto_tft_v17", "crypto_wavenet_v17"}
        for total in by_model.values():
            assert total == pytest.approx(1.0, abs=1e-6)

    def test_mixed_bracket_and_plain_route_separately(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path, predictors=_ladder_predictors())
        markets = _event() + [_market("KXETH-260215-T3000")]  # plain (no geometry)
        daemon._list_markets = MagicMock(return_value=markets)  # type: ignore[method-assign]
        daemon.cycle()
        rows = _read_jsonl(decisions_path)
        strategies = {r["signal"]["strategy"] for r in rows}
        assert strategies == {"v17_cohort_shadow_ladder", "v17_cohort_shadow"}
        # plain ETH contract recorded via per-contract path
        eth = [r for r in rows if r["contract_id"] == "KXETH-260215-T3000"]
        assert {r["signal"]["strategy"] for r in eth} == {"v17_cohort_shadow"}

    def test_flat_sweep_challenger_skipped_sensitive_one_still_records(
        self, tmp_path, decisions_path
    ):
        # P0-1 (b): a challenger whose P(S>boundary) is CONSTANT across the ladder
        # is the degenerate class (betweens telescope to exactly 0.0) — it must be
        # SKIPPED and counted, while a strike-sensitive challenger in the same
        # event still records its 4 brackets.
        flat = _fake_predictor(model_id="crypto_kan_v17", architecture="kan", lookback=2)
        sensitive = _ladder_predictor(model_id="crypto_tft_v17", architecture="tft")
        daemon = _build_daemon(tmp_path, decisions_path, predictors=[flat, sensitive])
        daemon._list_markets = MagicMock(return_value=_event())  # type: ignore[method-assign]
        result = daemon.cycle()
        assert result.flat_sweeps == 1  # the constant challenger, skipped
        assert result.n_rows_recorded == 4  # the sensitive challenger's 4 brackets
        rows = _read_jsonl(decisions_path)
        assert {r["signal"]["model_id"] for r in rows} == {"crypto_tft_v17"}

    def test_nan_prob_skips_challenger_never_reaches_ladder(self, tmp_path, decisions_path):
        # Panel fix: float() passes NaN without raising, and NaN comparisons are
        # always False — a NaN would sail through the flat-sweep spread check into
        # the ladder. The finite guard must skip the CHALLENGER (predict_failures),
        # while a healthy challenger in the same event still records.
        nan_pred = _ladder_predictor(
            model_id="crypto_kan_v17", architecture="kan", probs=[float("nan"), 0.5, 0.2]
        )
        healthy = _ladder_predictor(model_id="crypto_tft_v17", architecture="tft")
        daemon = _build_daemon(tmp_path, decisions_path, predictors=[nan_pred, healthy])
        daemon._list_markets = MagicMock(return_value=_event())  # type: ignore[method-assign]
        result = daemon.cycle()
        assert result.predict_failures == 1  # NaN challenger skipped, loudly counted
        assert result.n_rows_recorded == 4  # healthy challenger's 4 brackets
        rows = _read_jsonl(decisions_path)
        assert {r["signal"]["model_id"] for r in rows} == {"crypto_tft_v17"}

    def test_two_boundary_constant_still_tripwired(self, tmp_path, decisions_path):
        # Panel fix (MIN_BOUNDARIES 3→2): a constant sweep across a 2-boundary
        # event still leaks a degenerate 3-bracket partition (between = p−p = 0);
        # the tripwire must catch it.
        two_boundary = [
            {
                "ticker": "KXBTC-26JUN0213-T100",
                "event_ticker": "KXBTC-26JUN0213",
                "strike_type": "less",
                "cap_strike": 100,
            },
            {
                "ticker": "KXBTC-26JUN0213-B105",
                "event_ticker": "KXBTC-26JUN0213",
                "strike_type": "between",
                "floor_strike": 100,
                "cap_strike": 110,
            },
            {
                "ticker": "KXBTC-26JUN0213-T110",
                "event_ticker": "KXBTC-26JUN0213",
                "strike_type": "greater",
                "floor_strike": 110,
            },
        ]
        flat = _fake_predictor(model_id="crypto_kan_v17", architecture="kan", lookback=2)
        daemon = _build_daemon(tmp_path, decisions_path, predictors=[flat])
        daemon._list_markets = MagicMock(return_value=two_boundary)  # type: ignore[method-assign]
        result = daemon.cycle()
        assert result.flat_sweeps == 1
        assert result.n_rows_recorded == 0
        assert _read_jsonl(decisions_path) == []

    def test_incomplete_sequences_event_skipped(self, tmp_path, decisions_path, monkeypatch):
        # P0-1 (c): ONE boundary without a sequence must skip the WHOLE event —
        # never 0.5-fill it into the ladder (the exact live regime that produced
        # 90.6% exact-0.0 recorded probs). Counters + error reason must be loud.
        import sibyl.domains.crypto.cohort_shadow_daemon as csd

        orig = csd.build_contract_sequence

        def _broken_at_110(**kw):
            if float(kw["metadata"].extra.get("strike", -1)) == 110.0:
                return None  # the far/failed boundary
            return orig(**kw)

        monkeypatch.setattr(csd, "build_contract_sequence", _broken_at_110)
        daemon = _build_daemon(tmp_path, decisions_path, predictors=_ladder_predictors())
        daemon._list_markets = MagicMock(return_value=_event())  # type: ignore[method-assign]
        result = daemon.cycle()
        assert result.n_rows_recorded == 0  # nothing recorded — honest-or-empty
        assert result.events_skipped_incomplete == 1
        assert result.boundaries_missing_seq == 1
        assert set(result.errors_by_contract.values()) == {"incomplete_sequences"}
        assert _read_jsonl(decisions_path) == []

    def test_events_processed_counted(self, tmp_path, decisions_path):
        daemon = _build_daemon(tmp_path, decisions_path)
        daemon._list_markets = MagicMock(return_value=_event())  # type: ignore[method-assign]
        result = daemon.cycle()
        assert result.events_processed == 1
        # constant predictor → monotone-flat ladder → no coherence violations
        assert result.coherence_violations == 0

    def test_coherence_violations_tracked(self, tmp_path, decisions_path):
        # A challenger whose raw P(S>boundary) is NON-monotone (0.2, 0.8, 0.5 over
        # the 3 boundaries) must register an isotonic violation.
        pred = MagicMock()
        pred.model_id = "crypto_tft_v17"
        pred.architecture = "tft"
        pred.lookback = 3
        pred._cohort_version = "v17"
        seq = iter([0.2, 0.8, 0.5])

        def _predict(_seq):
            return SingleExpertPrediction(
                probability=next(seq),
                model_id="crypto_tft_v17",
                architecture="tft",
                lookback=3,
                metadata={"model_id": "crypto_tft_v17"},
            )

        pred.predict = MagicMock(side_effect=_predict)
        daemon = _build_daemon(tmp_path, decisions_path, predictors=[pred])
        daemon._list_markets = MagicMock(return_value=_event())  # type: ignore[method-assign]
        result = daemon.cycle()
        assert result.coherence_violations >= 1

    def test_mass_violations_counted_for_a_gapped_ladder(self, tmp_path, decisions_path):
        """#2298 at the cohort level: the telemetry inherited the counter's blind spot.

        Drop the [100,110] rung from the event. The boundaries are unchanged
        (100 is the less tail's cap, 110 is the next rung's floor), the sweep is
        the same monotone [0.9, 0.5, 0.2], so ``coherence_violations`` stays 0
        — correctly — while the recorded masses are 0.1 + 0.3 + 0.2 = 0.6. The
        two readings: a cohort metric that only counts monotonicity breaks
        reports this cycle as clean; one that also checks the mass counts one
        non-partition per challenger.
        """
        gapped = [m for m in _event() if m["ticker"] != "KXBTC-26JUN0213-B105"]
        daemon = _build_daemon(tmp_path, decisions_path, predictors=_ladder_predictors())
        daemon._list_markets = MagicMock(return_value=gapped)  # type: ignore[method-assign]
        result = daemon.cycle()
        assert result.events_processed == 1
        assert result.coherence_violations == 0
        assert result.mass_violations == 2  # one per challenger, both over the same gap
        # Control: the complete event is quiet under the same challengers.
        control = _build_daemon(tmp_path, decisions_path, predictors=_ladder_predictors())
        control._list_markets = MagicMock(return_value=_event())  # type: ignore[method-assign]
        assert control.cycle().mass_violations == 0
