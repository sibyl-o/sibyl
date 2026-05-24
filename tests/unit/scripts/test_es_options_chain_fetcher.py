"""Unit tests for scripts/es_options_chain_fetcher.py (FU2 substrate, PR-1).

Live integration requires IB Gateway and isn't testable on Mac — these
tests cover the JSON-shape contract that the OCaml PR-2 surface fitter
consumes, plus the front-month-resolution logic with mocked ib_async.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "es_options_chain_fetcher.py"

spec = importlib.util.spec_from_file_location("es_options_chain_fetcher", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["es_options_chain_fetcher"] = mod
try:
    spec.loader.exec_module(mod)
except ImportError as exc:  # noqa: BLE001
    pytest.skip(f"fetcher import failed: {exc}", allow_module_level=True)


# ib_async is in the [ibkr] extra and isn't installed in CI/dev by default.
# The fetcher does `from ib_async import Future as IBFuture` inside each
# helper, so tests must stub the module before calling those helpers.
@pytest.fixture
def stub_ib_async(monkeypatch):
    fake = MagicMock()
    # Future / FuturesOption are classes the helpers instantiate — return
    # SimpleNamespace stand-ins that capture the constructor kwargs.
    fake.Future = lambda **kw: SimpleNamespace(**kw)
    fake.FuturesOption = lambda **kw: SimpleNamespace(**kw)
    monkeypatch.setitem(sys.modules, "ib_async", fake)
    return fake


class TestSafeFloat:
    def test_none(self):
        assert mod._safe_float(None) is None

    def test_nan(self):
        nan = float("nan")
        assert mod._safe_float(nan) is None

    def test_zero_treated_as_missing(self):
        # IBKR uses 0 as the missing-bid sentinel — the existing
        # options_chain_service.py drops contracts with bid<=0
        assert mod._safe_float(0.0) is None

    def test_negative_treated_as_missing(self):
        assert mod._safe_float(-0.5) is None

    def test_valid_positive(self):
        assert mod._safe_float(12.34) == 12.34


class TestAtomicWrite:
    def test_round_trip(self, tmp_path):
        payload = {"source": "ibkr_es", "total_contracts": 0}
        target = tmp_path / "es_options_chain.json"
        mod._atomic_write(target, payload)
        assert target.exists()
        assert json.loads(target.read_text()) == payload
        # Tmp must be cleaned up after rename
        assert not (tmp_path / "es_options_chain.json.tmp").exists()


def _make_ib_mock_for_resolve(expirations: list[str]) -> MagicMock:
    """Build a MagicMock `ib` returning contracts with the given expirations."""
    contracts = [
        SimpleNamespace(
            symbol="ES",
            exchange="CME",
            lastTradeDateOrContractMonth=exp,
            conId=hash(exp) & 0xFFFFFFFF,
        )
        for exp in expirations
    ]
    details = [SimpleNamespace(contract=c) for c in contracts]
    ib = MagicMock()
    ib.reqContractDetailsAsync = AsyncMock(return_value=details)
    return ib


class TestResolveFrontMonth:
    @pytest.mark.asyncio
    async def test_picks_earliest_future_expiry(self, stub_ib_async):
        # Mix of past, near, and far expirations — fetcher must pick the
        # earliest one that's >= today
        ib = _make_ib_mock_for_resolve(
            [
                "20200101",  # past — must be ignored
                "29990101",  # far future
                "20999999",  # garbage — must be ignored
                "29990115",  # near-far — should win over the 0101 one only if earlier
            ]
        )
        result = await mod.resolve_front_month_es(ib)
        assert result.lastTradeDateOrContractMonth == "29990101"

    @pytest.mark.asyncio
    async def test_only_past_expiries_raises(self, stub_ib_async):
        ib = _make_ib_mock_for_resolve(["20200101", "20200401"])
        with pytest.raises(RuntimeError, match="No ES futures contracts found"):
            await mod.resolve_front_month_es(ib)

    @pytest.mark.asyncio
    async def test_unparseable_expiry_skipped(self, stub_ib_async):
        # Garbage entries should be ignored; valid ones still resolve
        ib = _make_ib_mock_for_resolve(["", "garbage", "29990601"])
        result = await mod.resolve_front_month_es(ib)
        assert result.lastTradeDateOrContractMonth == "29990601"


class TestRunOnceWiring:
    """Smoke test the end-to-end `run_once` with mocks at the boundary.

    Goal: prove the script wires GatewayConnection + resolve_front_month +
    fetch_chain + atomic_write together correctly, and that the output JSON
    has the schema the OCaml reader expects.
    """

    @pytest.mark.asyncio
    async def test_writes_well_formed_json(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "CHAIN_FILE", tmp_path / "es_options_chain.json")

        # Mock the gateway connection so we don't try to reach IB Gateway
        mock_ib = MagicMock()
        mock_gateway = MagicMock()
        mock_gateway.connect = AsyncMock()
        mock_gateway.disconnect = AsyncMock()
        # The `.ib` is a property in the real class — for the mock, set it directly
        type(mock_gateway).ib = property(lambda self: mock_ib)

        mock_gateway_class = MagicMock(return_value=mock_gateway)
        mock_gateway_module = MagicMock()
        mock_gateway_module.GatewayConnection = mock_gateway_class

        mock_auth_class = MagicMock()
        mock_auth_module = MagicMock()
        mock_auth_module.IBKRAuth = mock_auth_class

        # Mock resolve + fetch_chain to inject deterministic data
        monkeypatch.setattr(
            mod,
            "resolve_front_month_es",
            AsyncMock(
                return_value=SimpleNamespace(
                    lastTradeDateOrContractMonth="20260619",
                    conId=12345678,
                )
            ),
        )
        monkeypatch.setattr(
            mod,
            "fetch_chain",
            AsyncMock(
                return_value={
                    "underlying": "ES",
                    "front_month": "20260619",
                    "spot": 5382.0,
                    "contracts": [
                        {
                            "occ_symbol": "ES_20260619_C_5400",
                            "underlying": "ES",
                            "strike": 5400.0,
                            "expiry": "20260619",
                            "type": "call",
                            "bid": 12.5,
                            "ask": 12.75,
                            "last": 12.6,
                            "iv": 0.15,
                            "delta": 0.45,
                            "gamma": 0.001,
                            "theta": -0.5,
                            "vega": 8.2,
                        },
                    ],
                }
            ),
        )

        with pytest.MonkeyPatch.context() as m:
            m.setitem(sys.modules, "sibyl.exchanges.ibkr.gateway", mock_gateway_module)
            m.setitem(sys.modules, "sibyl.exchanges.ibkr.auth", mock_auth_module)
            n = await mod.run_once(host="127.0.0.1", port=4002, client_id=99)

        assert n == 1
        payload = json.loads((tmp_path / "es_options_chain.json").read_text())
        # Schema shape — matches scripts/options_chain_service.py output, so
        # the OCaml live_surface.ml reader doesn't need a new parser.
        assert payload["source"] == "ibkr_es"
        assert payload["total_contracts"] == 1
        assert len(payload["tickers"]) == 1
        chain = payload["tickers"][0]
        assert chain["underlying"] == "ES"
        assert chain["front_month"] == "20260619"
        assert chain["contracts"][0]["strike"] == 5400.0
        assert chain["contracts"][0]["iv"] == 0.15
