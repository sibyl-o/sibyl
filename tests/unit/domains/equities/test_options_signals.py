"""Tests for OptionsSignalGenerator and OptionsSignal dataclass."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sibyl.domains.equities.options_signals import (
    IPC_DIR,
    OptionsSignal,
    OptionsSignalGenerator,
)


# ============================================================
# Fixtures
# ============================================================


def _mock_contract(
    symbol: str = "AAPL250620C00150000",
    underlying: str = "AAPL",
    strike: float = 150.0,
    expiry: str = "2025-06-20",
    option_type: str = "call",
    status: str = "active",
) -> SimpleNamespace:
    """Create a mock AlpacaOptionsContract-like object."""
    return SimpleNamespace(
        symbol=symbol,
        underlying_symbol=underlying,
        strike_price=strike,
        expiration_date=expiry,
        option_type=option_type,
        status=status,
    )


def _mock_client(contracts: list | None = None) -> AsyncMock:
    """Create a mock AlpacaClient with a get_options_chain method."""
    client = AsyncMock()
    client.get_options_chain = AsyncMock(return_value=contracts or [])
    return client


@pytest.fixture
def ipc_dir(tmp_path: Path) -> Path:
    return tmp_path / "sibyl-dx"


# ============================================================
# OptionsSignal dataclass
# ============================================================


class TestOptionsSignal:
    def test_fields(self) -> None:
        sig = OptionsSignal(
            symbol="AAPL250620C00150000",
            underlying="AAPL",
            direction=1,
            confidence=0.75,
            option_type="call",
            strike_price=150.0,
            expiry="2025-06-20",
            quantity=3,
            source="equities_model",
        )
        assert sig.symbol == "AAPL250620C00150000"
        assert sig.underlying == "AAPL"
        assert sig.direction == 1
        assert sig.confidence == 0.75
        assert sig.option_type == "call"
        assert sig.strike_price == 150.0
        assert sig.quantity == 3
        assert sig.source == "equities_model"

    def test_asdict(self) -> None:
        sig = OptionsSignal(
            symbol="TSLA250718P00200000",
            underlying="TSLA",
            direction=-1,
            confidence=0.8,
            option_type="put",
            strike_price=200.0,
            expiry="2025-07-18",
            quantity=2,
            source="claude_analyst",
        )
        d = asdict(sig)
        assert d["option_type"] == "put"
        assert d["direction"] == -1
        assert d["source"] == "claude_analyst"


# ============================================================
# generate_signals — confidence filtering
# ============================================================


class TestConfidenceFiltering:
    @pytest.mark.asyncio
    async def test_low_confidence_returns_empty(self) -> None:
        gen = OptionsSignalGenerator(client=_mock_client())
        result = await gen.generate_signals("AAPL", direction=1, confidence=0.3)
        assert result == []

    @pytest.mark.asyncio
    async def test_confidence_at_threshold_returns_empty(self) -> None:
        gen = OptionsSignalGenerator(client=_mock_client())
        result = await gen.generate_signals("AAPL", direction=1, confidence=0.49)
        assert result == []

    @pytest.mark.asyncio
    async def test_confidence_exactly_50_generates_signal(self) -> None:
        contracts = [_mock_contract()]
        gen = OptionsSignalGenerator(client=_mock_client(contracts))
        result = await gen.generate_signals(
            "AAPL",
            direction=1,
            confidence=0.5,
            spot_price=150.0,
        )
        assert len(result) == 1


# ============================================================
# generate_signals — direction mapping
# ============================================================


class TestDirectionMapping:
    @pytest.mark.asyncio
    async def test_bullish_generates_call(self) -> None:
        contracts = [_mock_contract(option_type="call")]
        gen = OptionsSignalGenerator(client=_mock_client(contracts))
        result = await gen.generate_signals(
            "AAPL",
            direction=1,
            confidence=0.7,
            spot_price=150.0,
        )
        assert len(result) == 1
        assert result[0].option_type == "call"

    @pytest.mark.asyncio
    async def test_bearish_generates_put(self) -> None:
        contracts = [_mock_contract(option_type="put")]
        gen = OptionsSignalGenerator(client=_mock_client(contracts))
        result = await gen.generate_signals(
            "AAPL",
            direction=-1,
            confidence=0.7,
            spot_price=150.0,
        )
        assert len(result) == 1
        assert result[0].option_type == "put"


# ============================================================
# generate_signals — quantity scaling
# ============================================================


class TestQuantityScaling:
    @pytest.mark.asyncio
    async def test_min_confidence_gives_min_qty(self) -> None:
        contracts = [_mock_contract()]
        gen = OptionsSignalGenerator(client=_mock_client(contracts))
        result = await gen.generate_signals(
            "AAPL",
            direction=1,
            confidence=0.5,
            spot_price=150.0,
        )
        assert result[0].quantity == 1

    @pytest.mark.asyncio
    async def test_max_confidence_gives_max_qty(self) -> None:
        contracts = [_mock_contract()]
        gen = OptionsSignalGenerator(client=_mock_client(contracts))
        result = await gen.generate_signals(
            "AAPL",
            direction=1,
            confidence=1.0,
            spot_price=150.0,
            max_contracts=5,
        )
        assert result[0].quantity == 5

    @pytest.mark.asyncio
    async def test_mid_confidence_scales_qty(self) -> None:
        contracts = [_mock_contract()]
        gen = OptionsSignalGenerator(client=_mock_client(contracts))
        result = await gen.generate_signals(
            "AAPL",
            direction=1,
            confidence=0.75,
            spot_price=150.0,
            max_contracts=5,
        )
        # qty = max(1, int((0.75-0.5)*2*5 + 0.5)) = max(1, int(3.0)) = 3
        assert result[0].quantity == 3


# ============================================================
# generate_signals — ATM contract selection
# ============================================================


class TestATMContractSelection:
    @pytest.mark.asyncio
    async def test_picks_closest_to_spot(self) -> None:
        contracts = [
            _mock_contract(symbol="OTM", strike=140.0, status="active"),
            _mock_contract(symbol="ATM", strike=150.0, status="active"),
            _mock_contract(symbol="ITM", strike=160.0, status="active"),
        ]
        gen = OptionsSignalGenerator(client=_mock_client(contracts))
        result = await gen.generate_signals(
            "AAPL",
            direction=1,
            confidence=0.7,
            spot_price=151.0,
        )
        assert result[0].symbol == "ATM"
        assert result[0].strike_price == 150.0

    @pytest.mark.asyncio
    async def test_skips_inactive_contracts(self) -> None:
        contracts = [
            _mock_contract(symbol="INACTIVE", strike=150.0, status="inactive"),
            _mock_contract(symbol="ACTIVE", strike=155.0, status="active"),
        ]
        gen = OptionsSignalGenerator(client=_mock_client(contracts))
        result = await gen.generate_signals(
            "AAPL",
            direction=1,
            confidence=0.7,
            spot_price=150.0,
        )
        assert result[0].symbol == "ACTIVE"

    @pytest.mark.asyncio
    async def test_no_active_contracts_returns_empty(self) -> None:
        contracts = [
            _mock_contract(symbol="INACTIVE", strike=150.0, status="inactive"),
        ]
        gen = OptionsSignalGenerator(client=_mock_client(contracts))
        result = await gen.generate_signals(
            "AAPL",
            direction=1,
            confidence=0.7,
            spot_price=150.0,
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_no_spot_picks_first_active(self) -> None:
        """Without spot price, all distances are 0 — picks first active."""
        contracts = [
            _mock_contract(symbol="FIRST", strike=140.0, status="active"),
            _mock_contract(symbol="SECOND", strike=160.0, status="active"),
        ]
        gen = OptionsSignalGenerator(client=_mock_client(contracts))
        result = await gen.generate_signals(
            "AAPL",
            direction=1,
            confidence=0.7,
        )
        assert result[0].symbol == "FIRST"


# ============================================================
# generate_signals — no client / client error
# ============================================================


class TestClientEdgeCases:
    @pytest.mark.asyncio
    async def test_no_client_returns_empty(self) -> None:
        gen = OptionsSignalGenerator(client=None)
        result = await gen.generate_signals("AAPL", direction=1, confidence=0.7)
        assert result == []

    @pytest.mark.asyncio
    async def test_client_error_returns_empty(self) -> None:
        client = AsyncMock()
        client.get_options_chain = AsyncMock(side_effect=RuntimeError("API down"))
        gen = OptionsSignalGenerator(client=client)
        result = await gen.generate_signals(
            "AAPL",
            direction=1,
            confidence=0.7,
            spot_price=150.0,
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_empty_chain_returns_empty(self) -> None:
        gen = OptionsSignalGenerator(client=_mock_client([]))
        result = await gen.generate_signals(
            "AAPL",
            direction=1,
            confidence=0.7,
            spot_price=150.0,
        )
        assert result == []


# ============================================================
# write_signals_ipc
# ============================================================


class TestWriteSignalsIPC:
    def test_writes_json(self, ipc_dir: Path) -> None:
        gen = OptionsSignalGenerator(ipc_dir=ipc_dir)
        signals = [
            OptionsSignal(
                symbol="AAPL250620C00150000",
                underlying="AAPL",
                direction=1,
                confidence=0.75,
                option_type="call",
                strike_price=150.0,
                expiry="2025-06-20",
                quantity=3,
                source="equities_model",
            )
        ]
        path = gen.write_signals_ipc(signals)
        assert path is not None
        assert path.exists()
        data = json.loads(path.read_text())
        assert len(data["signals"]) == 1
        assert data["signals"][0]["symbol"] == "AAPL250620C00150000"
        assert "timestamp" in data

    def test_empty_signals_returns_none(self, ipc_dir: Path) -> None:
        gen = OptionsSignalGenerator(ipc_dir=ipc_dir)
        result = gen.write_signals_ipc([])
        assert result is None

    def test_creates_directory(self, ipc_dir: Path) -> None:
        gen = OptionsSignalGenerator(ipc_dir=ipc_dir)
        signals = [
            OptionsSignal(
                symbol="TSLA250718P00200000",
                underlying="TSLA",
                direction=-1,
                confidence=0.8,
                option_type="put",
                strike_price=200.0,
                expiry="2025-07-18",
                quantity=2,
                source="claude_analyst",
            )
        ]
        assert not ipc_dir.exists()
        gen.write_signals_ipc(signals)
        assert ipc_dir.exists()


# ============================================================
# Signal metadata
# ============================================================


class TestSignalMetadata:
    @pytest.mark.asyncio
    async def test_source_field_passed_through(self) -> None:
        contracts = [_mock_contract()]
        gen = OptionsSignalGenerator(client=_mock_client(contracts))
        result = await gen.generate_signals(
            "AAPL",
            direction=1,
            confidence=0.7,
            spot_price=150.0,
            source="claude_analyst",
        )
        assert result[0].source == "claude_analyst"

    @pytest.mark.asyncio
    async def test_default_source(self) -> None:
        contracts = [_mock_contract()]
        gen = OptionsSignalGenerator(client=_mock_client(contracts))
        result = await gen.generate_signals(
            "AAPL",
            direction=1,
            confidence=0.7,
            spot_price=150.0,
        )
        assert result[0].source == "equities_model"
