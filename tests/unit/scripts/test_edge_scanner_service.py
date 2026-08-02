"""Tests for EdgeScannerService per-contract prediction-result caching.

The scanner re-prices the full Kalshi universe (~830 contracts) every cycle.
Each `domain.predict()` runs the full ML stack (XGBoost on 170+ features + BS
baseline + a fresh BAW American-option solver). Without a result cache that
work is repeated every ~30-180s even when the contract's mid hasn't moved.

These tests prove the cache:
  (a) skips predict on a cache hit (same ticker, mid within the quantization
      bucket, within TTL),
  (b) re-runs predict when the mid moves beyond the quantization bucket OR the
      TTL expires,
  (c) is disabled when prediction_cache_seconds == 0,
  (d) does not change the emitted edge when inputs are unchanged,
  (e) is bounded (expired/over-cap entries evicted).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

# ── Import the service directly from the script ──────────────
_spec = importlib.util.spec_from_file_location(
    "edge_scanner_service",
    str(Path(__file__).resolve().parents[3] / "scripts" / "edge_scanner_service.py"),
)
_mod = importlib.util.module_from_spec(_spec)
sys.modules["edge_scanner_service"] = _mod
_spec.loader.exec_module(_mod)  # type: ignore[union-attr]

EdgeScannerService = _mod.EdgeScannerService


# ── Test doubles ─────────────────────────────────────────────


class _StubDomain:
    """Minimal DomainAdapter stand-in that counts predict() calls."""

    def __init__(self, name: str, tickers: list[str], pred: dict[str, Any]) -> None:
        self.name = name
        self._contract_cache = tickers
        self._last_discovery = 0.0
        self._pred = pred
        self.predict_calls = 0
        self.ctx_clears = 0

    def clear_ctx_cache(self) -> None:
        self.ctx_clears += 1

    async def discover_contracts(self) -> list[str]:  # pragma: no cover - not exercised
        return self._contract_cache

    # Spot-freshness gate (2026-08-01). A real DomainAdapter refreshes its spot
    # cache once per cycle and abstains on contracts whose underlying spot has
    # gone stale. This stub carries no price service, which for a real adapter
    # means "not spot-gated" (the economics case): no fresh assets to report,
    # nothing gated. The gate's own behaviour is owned by
    # tests/unit/scripts/test_edge_services_stale_spot.py.
    async def refresh_spot_assets(self) -> frozenset[str]:
        return frozenset()

    def spot_is_usable(self, ticker: str, fresh_assets: frozenset[str]) -> bool:
        return True

    def predict(self, ticker: str) -> dict[str, Any]:
        self.predict_calls += 1
        return dict(self._pred)


class _StubBridge:
    def __init__(self) -> None:
        self.written: list[Any] = []

    def write_edges(self, edges: list, *, scan_cycle: int) -> None:
        self.written.append((scan_cycle, list(edges)))

    def write_heartbeat(self) -> None:
        pass


def _make_service(
    cache_seconds: int,
    domain: _StubDomain,
    market: dict[str, Any],
) -> EdgeScannerService:
    """Build an EdgeScannerService wired to a stub domain + bridge.

    Pins discovery far in the future, stubs _fetch_market to return a fixed
    market, and configures prediction_cache_seconds on the directional strategy.
    """
    config = {
        "trader": {
            "auto_discover_contracts": False,
            "poll_interval_seconds": 30,
            "contract_refresh_interval_seconds": 1e9,
        },
        "strategy": {"directional": {"prediction_cache_seconds": cache_seconds}},
    }
    svc = EdgeScannerService(config)
    svc._domains = [domain]
    svc._bridge = _StubBridge()

    async def _fake_fetch(ticker: str) -> dict[str, Any]:
        return dict(market)

    svc._fetch_market = _fake_fetch  # type: ignore[assignment]
    return svc


def _market(mid: float) -> dict[str, Any]:
    """A market dict shaped like _fetch_market output that yields an edge."""
    return {
        "ticker": "KXBTC-T",
        "yes_bid": int(mid) - 2,
        "yes_ask": int(mid) + 2,
        "last_price": int(mid),
        "volume": 100,
        "open_interest": 50,
        "mid": float(mid),
        "spread": 4,
    }


# A prediction far from the market mid so a real edge is emitted.
_PRED = {"probability": 0.90, "confidence": 0.8, "model_type": "crypto"}


# ── Tests ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cache_hit_skips_predict_within_ttl(monkeypatch):
    """(a) Two scans, unchanged mid, within TTL → predict runs ONCE."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock["t"])

    domain = _StubDomain("crypto", ["KXBTC-T"], _PRED)
    svc = _make_service(300, domain, _market(40.0))

    await svc._scan_cycle()
    clock["t"] += 30.0  # well within the 300s TTL
    await svc._scan_cycle()

    assert domain.predict_calls == 1


@pytest.mark.asyncio
async def test_mid_move_busts_cache(monkeypatch):
    """(b) A mid move beyond the quantization bucket re-runs predict."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock["t"])

    domain = _StubDomain("crypto", ["KXBTC-T"], _PRED)
    svc = _make_service(300, domain, _market(40.0))

    await svc._scan_cycle()

    # Move the mid by several cents — beyond the 1-cent quantization bucket.
    async def _fetch45(ticker: str) -> dict[str, Any]:
        return _market(45.0)

    svc._fetch_market = _fetch45  # type: ignore[assignment]
    clock["t"] += 5.0
    await svc._scan_cycle()

    assert domain.predict_calls == 2


@pytest.mark.asyncio
async def test_ttl_expiry_busts_cache(monkeypatch):
    """(b) TTL expiry re-runs predict even with an unchanged mid."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock["t"])

    domain = _StubDomain("crypto", ["KXBTC-T"], _PRED)
    svc = _make_service(300, domain, _market(40.0))

    await svc._scan_cycle()
    clock["t"] += 301.0  # past the 300s TTL
    await svc._scan_cycle()

    assert domain.predict_calls == 2


@pytest.mark.asyncio
async def test_tiny_tick_within_bucket_is_a_hit(monkeypatch):
    """A sub-cent tick must NOT bust the cache (quantize to nearest cent)."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock["t"])

    domain = _StubDomain("crypto", ["KXBTC-T"], _PRED)
    svc = _make_service(300, domain, _market(40.0))

    await svc._scan_cycle()

    async def _fetch_tick(ticker: str) -> dict[str, Any]:
        return _market(40.3)  # rounds to the same 40-cent bucket

    svc._fetch_market = _fetch_tick  # type: ignore[assignment]
    clock["t"] += 5.0
    await svc._scan_cycle()

    assert domain.predict_calls == 1


@pytest.mark.asyncio
async def test_cache_disabled_when_zero_seconds(monkeypatch):
    """(c) prediction_cache_seconds == 0 disables caching entirely."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock["t"])

    domain = _StubDomain("crypto", ["KXBTC-T"], _PRED)
    svc = _make_service(0, domain, _market(40.0))

    await svc._scan_cycle()
    clock["t"] += 1.0
    await svc._scan_cycle()

    assert domain.predict_calls == 2


@pytest.mark.asyncio
async def test_cached_edge_matches_uncached(monkeypatch):
    """(d) A cache hit must emit a byte-identical edge to the cold path."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock["t"])

    domain = _StubDomain("crypto", ["KXBTC-T"], _PRED)
    svc = _make_service(300, domain, _market(40.0))

    await svc._scan_cycle()
    clock["t"] += 10.0
    await svc._scan_cycle()

    bridge = svc._bridge
    assert len(bridge.written) == 2
    cold_edges = bridge.written[0][1]
    warm_edges = bridge.written[1][1]
    assert len(cold_edges) == 1
    assert len(warm_edges) == 1
    assert cold_edges[0] == warm_edges[0]


@pytest.mark.asyncio
async def test_cache_is_bounded(monkeypatch):
    """(e) The cache evicts so it cannot grow without bound."""
    clock = {"t": 1000.0}
    monkeypatch.setattr(_mod.time, "monotonic", lambda: clock["t"])

    tickers = [f"KX-{i}" for i in range(50)]
    domain = _StubDomain("crypto", tickers, _PRED)
    svc = _make_service(300, domain, _market(40.0))
    # Force a small cap so the test is fast and deterministic.
    svc._pred_cache_max_entries = 10

    await svc._scan_cycle()

    assert len(svc._pred_cache) <= 10
