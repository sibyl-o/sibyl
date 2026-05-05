"""Tests for KalshiReconciler — pulls live prediction-market positions."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.positions.reconcilers.kalshi import (
    KalshiReconciler,
    _classify_kalshi_ticker,
)


def _kalshi_position(
    *,
    contract_id: str = "KXCPI-26MAY-T3.0",
    side: str = "yes",
    quantity: int = 37,
    avg_entry_cents: int = 55,
):
    p = MagicMock()
    p.contract_id = contract_id
    s = MagicMock()
    s.value = side
    p.side = s
    p.quantity = quantity
    p.avg_entry_cents = avg_entry_cents
    return p


@pytest.fixture
def fake_ledger() -> MagicMock:
    led = MagicMock()
    led.upsert.return_value = 0
    led.apply_broker_truth.return_value = True
    return led


@pytest.fixture
def fake_client() -> MagicMock:
    cli = MagicMock()
    cli.get_positions = AsyncMock(return_value=[])
    return cli


# ── ticker classifier ─────────────────────────────────────────────────


class TestClassifyKalshiTicker:
    def test_economics_prefixes(self) -> None:
        assert _classify_kalshi_ticker("KXCPI-26MAY-T3.0") == "economics"
        assert _classify_kalshi_ticker("KXPAYROLLS-26MAR-T150") == "economics"
        assert _classify_kalshi_ticker("KXFEDDECISION-26JUL-H25") == "economics"

    def test_crypto_prefixes(self) -> None:
        assert _classify_kalshi_ticker("KXBTC-26DEC-100K") == "crypto"
        assert _classify_kalshi_ticker("KXETH-26DEC-5K") == "crypto"

    def test_weather_prefixes(self) -> None:
        assert _classify_kalshi_ticker("KXHIGHTEMP-NYC-26MAY") == "weather"
        assert _classify_kalshi_ticker("KXRAIN-LAX-26MAY") == "weather"

    def test_sports_via_existing_inference(self) -> None:
        # _infer_domain in kalshi/schemas.py handles these.
        assert _classify_kalshi_ticker("MLB-25YANKEES-NYA") == "mlb"
        assert _classify_kalshi_ticker("NHL-26FINALS-EDM") == "nhl"

    def test_unknown_falls_back_to_other(self) -> None:
        assert _classify_kalshi_ticker("UNKNOWN-PREFIX-XYZ") == "other"
        assert _classify_kalshi_ticker("") == "other"


# ── reconcile ─────────────────────────────────────────────────────────


class TestReconcile:
    def test_writes_each_position_with_classified_domain(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [
            _kalshi_position(contract_id="KXCPI-26MAY-T3.0", side="yes"),
            _kalshi_position(contract_id="KXBTC-26DEC-100K", side="no", quantity=5),
        ]
        rec = KalshiReconciler(client=fake_client, ledger=fake_ledger)
        result = rec.reconcile()

        assert result.rows_seen == 2
        assert result.rows_updated == 2
        assert result.errors == []

        domains_written = [c.kwargs["domain"] for c in fake_ledger.upsert.call_args_list]
        assert "economics" in domains_written
        assert "crypto" in domains_written

    def test_side_normalized_to_uppercase(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [
            _kalshi_position(side="no"),
        ]
        rec = KalshiReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        assert fake_ledger.upsert.call_args.kwargs["side"] == "NO"

    def test_account_label_default(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [_kalshi_position()]
        rec = KalshiReconciler(client=fake_client, ledger=fake_ledger)
        rec.reconcile()
        assert fake_ledger.upsert.call_args.kwargs["account"] == "live:kalshi"

    def test_get_positions_failure_recorded(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.side_effect = RuntimeError("auth fail")
        rec = KalshiReconciler(client=fake_client, ledger=fake_ledger)
        result = rec.reconcile()
        assert result.ok is False
        assert any("kalshi get_positions failed" in e for e in result.errors)

    def test_per_row_exception_isolates(self, fake_ledger, fake_client) -> None:
        fake_client.get_positions.return_value = [
            _kalshi_position(contract_id="KXCPI-A"),
            _kalshi_position(contract_id="KXBTC-B"),
        ]
        fake_ledger.upsert.side_effect = [RuntimeError("boom"), 0]
        rec = KalshiReconciler(client=fake_client, ledger=fake_ledger)
        result = rec.reconcile()
        assert len(result.errors) == 1
        assert "KXCPI-A" in result.errors[0]
        assert fake_ledger.upsert.call_count == 2
