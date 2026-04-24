"""Tests for scripts/alpaca_fill_reconciler.py.

The reconciler bridges Festina's placed-order ledger (`status=placed`,
returned by the executor) with Alpaca broker-reported status (`filled`,
`rejected`, etc.).  It runs every 10 min on GMK and is untested in the
prior test suite.

Validates:
  - `placed` entry + Alpaca `filled` → one new ledger line with fill info
  - Running twice in a row is a no-op on the second run (no duplicate
    filled records, idempotent)
  - Alpaca 404 on an order_id is recorded as `rejected` with reason
  - Ledger-free (no placed orders) path runs cleanly
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"


@pytest.fixture
def reconciler_module():
    """Load scripts/alpaca_fill_reconciler.py as a module (no package)."""
    path = _SCRIPTS_DIR / "alpaca_fill_reconciler.py"
    spec = importlib.util.spec_from_file_location("alpaca_fill_reconciler", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["alpaca_fill_reconciler"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("alpaca_fill_reconciler", None)


def _write_placed_entry(
    ledger_path: Path,
    request_id: str,
    order_id: str,
    ticker: str = "MSFT",
    side: str = "BUY",
) -> None:
    entry = {
        "request_id": request_id,
        "order_id": order_id,
        "ticker": ticker,
        "side": side,
        "status": "placed",
        "run_id": 42,
        "paper": True,
        "recorded_at": "2026-04-19T12:00:00.000000Z",
    }
    with open(ledger_path, "a") as f:
        f.write(json.dumps(entry) + "\n")


class _FakeAlpacaResponse:
    def __init__(self, status_code: int, payload: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {}

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise AssertionError(f"HTTP {self.status_code}")


class _FakeAsyncClient:
    def __init__(self, responses: dict[str, _FakeAlpacaResponse]) -> None:
        # {path_suffix: response}
        self._responses = responses
        self.calls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, path: str) -> _FakeAlpacaResponse:
        self.calls.append(path)
        # Match by suffix (order_id)
        for suffix, resp in self._responses.items():
            if path.endswith(suffix):
                return resp
        # Default 404
        return _FakeAlpacaResponse(404)


@pytest.fixture(autouse=True)
def _patch_auth(monkeypatch):
    """Stub AlpacaAuth so the reconciler doesn't require real env vars."""

    class _FakeAuth:
        base_url = "https://paper-api.alpaca.markets"

        @staticmethod
        def from_env():
            return _FakeAuth()

        def headers(self) -> dict:
            return {"APCA-API-KEY-ID": "test", "APCA-API-SECRET-KEY": "test"}

    monkeypatch.setattr(
        "sibyl.exchanges.alpaca.auth.AlpacaAuth",
        _FakeAuth,
    )


@pytest.mark.asyncio
async def test_placed_to_filled_records_one_update(reconciler_module, tmp_path: Path):
    ledger = tmp_path / "festina_ledger.jsonl"
    _write_placed_entry(ledger, request_id="req-1", order_id="11111111-2222-3333-4444-555555555555")

    fake_client = _FakeAsyncClient(
        {
            "/v2/orders/11111111-2222-3333-4444-555555555555": _FakeAlpacaResponse(
                200,
                {
                    "id": "11111111-2222-3333-4444-555555555555",
                    "status": "filled",
                    "filled_avg_price": "425.30",
                    "filled_qty": "1",
                    "filled_at": "2026-04-19T13:00:00Z",
                },
            )
        }
    )

    with patch("httpx.AsyncClient", return_value=fake_client):
        rollup = await reconciler_module._reconcile(ledger)

    assert rollup["filled"] == 1
    lines = ledger.read_text().splitlines()
    # One placed + one filled = 2 lines
    assert len(lines) == 2
    filled = json.loads(lines[1])
    assert filled["status"] == "filled"
    assert filled["filled_avg_price_cents"] == 42530
    assert filled["ticker"] == "MSFT"


@pytest.mark.asyncio
async def test_rerun_after_fill_is_noop(reconciler_module, tmp_path: Path):
    ledger = tmp_path / "festina_ledger.jsonl"
    _write_placed_entry(ledger, request_id="req-1", order_id="11111111-2222-3333-4444-555555555555")

    filled_response = _FakeAlpacaResponse(
        200,
        {
            "id": "11111111-2222-3333-4444-555555555555",
            "status": "filled",
            "filled_avg_price": "10.0",
            "filled_qty": "1",
        },
    )

    # First run — records the fill.
    fake_client_1 = _FakeAsyncClient(
        {"/v2/orders/11111111-2222-3333-4444-555555555555": filled_response}
    )
    with patch("httpx.AsyncClient", return_value=fake_client_1):
        await reconciler_module._reconcile(ledger)
    lines_after_first = ledger.read_text().splitlines()

    # Second run — order is already resolved, no new lines.
    fake_client_2 = _FakeAsyncClient(
        {"/v2/orders/11111111-2222-3333-4444-555555555555": filled_response}
    )
    with patch("httpx.AsyncClient", return_value=fake_client_2):
        rollup2 = await reconciler_module._reconcile(ledger)

    lines_after_second = ledger.read_text().splitlines()
    assert lines_after_first == lines_after_second, "Second run wrote new lines"
    assert rollup2 == {"checked": 0}
    # And no Alpaca call should've been made on the second pass.
    assert fake_client_2.calls == []


@pytest.mark.asyncio
async def test_404_recorded_as_rejected(reconciler_module, tmp_path: Path):
    ledger = tmp_path / "festina_ledger.jsonl"
    _write_placed_entry(ledger, request_id="req-2", order_id="99999999-aaaa-bbbb-cccc-dddddddddddd")

    fake_client = _FakeAsyncClient(
        {"/v2/orders/99999999-aaaa-bbbb-cccc-dddddddddddd": _FakeAlpacaResponse(404)}
    )

    with patch("httpx.AsyncClient", return_value=fake_client):
        rollup = await reconciler_module._reconcile(ledger)

    assert rollup["rejected"] == 1
    lines = ledger.read_text().splitlines()
    assert len(lines) == 2
    rejected = json.loads(lines[1])
    assert rejected["status"] == "rejected"
    assert rejected["reason"] == "alpaca_404"


@pytest.mark.asyncio
async def test_rejects_non_uuid_order_id(reconciler_module, tmp_path: Path):
    """A path-traversal-shaped order_id must never reach httpx."""
    ledger = tmp_path / "festina_ledger.jsonl"
    _write_placed_entry(ledger, request_id="req-evil", order_id="../../v2/account")

    # httpx must not be called at all for this order.
    fake_client = _FakeAsyncClient({})
    with patch("httpx.AsyncClient", return_value=fake_client):
        rollup = await reconciler_module._reconcile(ledger)

    assert fake_client.calls == [], (
        "UUID validation failed to block a malformed order_id before HTTP"
    )
    assert rollup["rejected"] == 1
    # Reconciler must NOT write a ledger entry for invalid oid (no way to
    # form an idempotency key safely).
    lines = ledger.read_text().splitlines()
    assert len(lines) == 1  # only the original "placed" entry


@pytest.mark.asyncio
async def test_empty_ledger_clean_exit(reconciler_module, tmp_path: Path):
    ledger = tmp_path / "empty.jsonl"
    ledger.write_text("")

    fake_client = _FakeAsyncClient({})
    with patch("httpx.AsyncClient", return_value=fake_client):
        rollup = await reconciler_module._reconcile(ledger)

    assert rollup == {"checked": 0}
    assert fake_client.calls == []
