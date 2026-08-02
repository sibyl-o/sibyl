"""A frozen spot must not produce an edge.

``scripts/edge_scanner_service.py`` and ``scripts/paper_edge_harvester.py`` are
long-lived daemons that built ``CryptoPriceService(store, interval=interval)``
with **no fetcher** and called only ``preload()`` — never ``refresh()``. The spot
they priced every Kalshi scalar bracket against was therefore whatever the
parquet happened to hold at process start, frozen for the entire process
lifetime (days). The 2026-08-01 ``refresh()`` honesty fix (re-read the parquet +
warn once for a fetcher-less service) could not reach them, because they never
call ``refresh()`` at all — they would not even emit the warning.

An edge is ``model_prob(spot) - market_mid``. The market mid keeps moving; a
frozen spot does not. So the edge does not decay to zero — it grows without
bound in whichever direction spot has drifted, and the scanner writes it to
``/tmp/sibyl-dx/contract_edges.json`` where the OCaml EdgeHarvester executes it.
A fabricated edge is worse than no edge.

The contract pinned here: each domain adapter refreshes its spot per cycle and
ABSTAINS on any asset whose newest bar is too old (``spot_is_stale``, the same
assertion ``run_crypto_rv_soak.py`` uses). Every test has a fresh-spot control
so it can distinguish "abstained correctly" from "pipeline is simply broken".
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load(name: str) -> Any:
    path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


harvester = _load("paper_edge_harvester")
# edge_scanner_service imports paper_edge_harvester by sys.path insertion; the
# line above already registered it in sys.modules, so this is a cache hit.
scanner_mod = _load("edge_scanner_service")


# ── Test doubles ───────────────────────────────────────────────────────────


class _StubPriceService:
    """Minimal CryptoPriceService surface used by the spot gate."""

    def __init__(self, *, stale: bool, age: float = 999_999.0) -> None:
        self._stale = stale
        self._age = age
        self.refresh_calls: list[str] = []

    async def refresh(self, asset: str) -> int:
        self.refresh_calls.append(asset)
        return 0

    def spot_is_stale(self, asset: str, *, max_intervals: float = 3.0, **_: Any) -> bool:
        return self._stale

    def newest_bar_age_seconds(self, asset: str, **_: Any) -> float:
        return self._age


class _StubMeta:
    def __init__(self, asset: str) -> None:
        self.extra = {"asset": asset}


class _StubParser:
    def parse(self, ticker: str) -> _StubMeta | None:
        return _StubMeta("BTC") if ticker.startswith("KXBTC") else None


class _StubModel:
    def predict_full(self, *_a: Any, **_k: Any) -> dict[str, Any]:
        return {"probability": 0.90, "confidence": 0.8, "model_type": "stub"}


class _StubPlugin:
    def get_prediction_context(self, _meta: Any) -> dict[str, Any]:
        return {}


class _StubScanner:
    async def scan(self) -> Any:  # pragma: no cover - discovery disabled in tests
        raise AssertionError("discovery should be disabled in these tests")


class _StubBridge:
    base_dir = "/tmp/sibyl-dx-test"

    def __init__(self) -> None:
        self.edges: list[Any] = []
        self.heartbeats = 0

    def write_edges(self, edges: list[Any], scan_cycle: int = 0) -> None:
        self.edges.append(list(edges))

    def write_heartbeat(self) -> None:
        self.heartbeats += 1


_MARKET = {
    "ticker": "KXBTCD-26AUG01-B100000",
    "yes_bid": 40,
    "yes_ask": 42,
    "last_price": 41,
    "volume": 5000,
    "open_interest": 900,
    "mid": 41.0,
    "spread": 2,
}


def _adapter(price_service: Any) -> Any:
    return harvester.DomainAdapter(
        name="crypto",
        scanner=_StubScanner(),
        model=_StubModel(),
        plugin=_StubPlugin(),
        parser=_StubParser(),
        allocation_pct=0.6,
        price_service=price_service,
        spot_assets=("BTC",),
    )


# ── edge_scanner_service ───────────────────────────────────────────────────


def _run_scanner_cycle(price_service: Any) -> _StubBridge:
    svc = scanner_mod.EdgeScannerService({"trader": {"auto_discover_contracts": False}})
    svc._auto_discover = False
    svc._bridge = _StubBridge()
    adapter = _adapter(price_service)
    adapter._contract_cache = ["KXBTCD-26AUG01-B100000"]
    svc._domains = [adapter]

    async def _fetch(_ticker: str) -> dict[str, Any]:
        return dict(_MARKET)

    svc._fetch_market = _fetch  # type: ignore[method-assign]
    asyncio.run(svc._scan_cycle())
    return svc._bridge


def test_scanner_control_fresh_spot_writes_an_edge() -> None:
    """CONTROL: with a fresh spot the same wiring produces exactly one edge.

    Without this, the stale-spot test below would also pass if the scan cycle
    were broken for any unrelated reason.
    """
    bridge = _run_scanner_cycle(_StubPriceService(stale=False, age=60.0))
    assert bridge.edges and len(bridge.edges[0]) == 1


def test_scanner_stale_spot_writes_no_edge() -> None:
    bridge = _run_scanner_cycle(_StubPriceService(stale=True))
    assert bridge.edges == [[]], (
        "the scanner emitted an edge computed from a spot it knows is stale — "
        "that edge is fabricated and OCaml will execute it"
    )


def test_scanner_refreshes_spot_every_cycle() -> None:
    """Abstaining is only half the fix: the service must also TRY to move.

    Without a per-cycle ``refresh()`` the cache can never un-stale itself, so
    the gate would latch the daemon permanently silent after the first stale
    cycle instead of recovering when new bars land.
    """
    ps = _StubPriceService(stale=False, age=60.0)
    _run_scanner_cycle(ps)
    assert ps.refresh_calls == ["BTC"]


def test_scanner_wires_a_real_fetcher_into_the_price_service() -> None:
    """The construction site must pass a fetcher, not just call refresh().

    A fetcher-less ``refresh()`` can only re-read the parquet; nothing in this
    process ingests, and the 1h bars these services price against are not
    written on any timer at an hourly cadence — so refresh-alone would leave
    the gate permanently closed (correct, but silent forever).
    """
    src = (REPO_ROOT / "scripts" / "edge_scanner_service.py").read_text()
    assert "self._price_fetcher = CryptoDataFetcher()" in src
    assert "fetcher=self._price_fetcher" in src


# ── paper_edge_harvester ───────────────────────────────────────────────────


def _run_harvester_cycle(price_service: Any, tmp_path: Path) -> list[dict[str, Any]]:
    cfg = {
        "trader": {
            "checkpoint_path": str(tmp_path / "state.json"),
            "auto_discover_contracts": False,
        },
        "risk": {"bankroll_cents": 100_000},
        "strategy": {"directional": {}},
    }
    h = harvester.EdgeHarvester(cfg)
    h._auto_discover = False
    adapter = _adapter(price_service)
    adapter._contract_cache = ["KXBTCD-26AUG01-B100000"]
    h._domains = [adapter]

    async def _fetch(_ticker: str) -> dict[str, Any]:
        return dict(_MARKET)

    h._fetch_market = _fetch  # type: ignore[method-assign]
    edges, _trades = asyncio.run(h._evaluate_cycle())
    return edges


def test_harvester_control_fresh_spot_produces_an_edge(tmp_path: Path) -> None:
    edges = _run_harvester_cycle(_StubPriceService(stale=False, age=60.0), tmp_path)
    assert len(edges) == 1


def test_harvester_stale_spot_produces_no_edge(tmp_path: Path) -> None:
    edges = _run_harvester_cycle(_StubPriceService(stale=True), tmp_path)
    assert edges == [], (
        "the harvester priced a contract off a spot it knows is stale — every "
        "downstream paper fill and its recorded PnL is then fiction"
    )


def test_harvester_wires_a_real_fetcher_into_the_price_service() -> None:
    src = (REPO_ROOT / "scripts" / "paper_edge_harvester.py").read_text()
    assert "self._price_fetcher = CryptoDataFetcher()" in src
    assert "fetcher=self._price_fetcher" in src


# ── the gate itself ────────────────────────────────────────────────────────


def test_adapter_without_a_price_service_is_unconstrained() -> None:
    """Non-price domains (economics) must not be gated by a spot they never use."""
    econ = harvester.DomainAdapter(
        name="economics",
        scanner=_StubScanner(),
        model=_StubModel(),
        plugin=_StubPlugin(),
        parser=_StubParser(),
        allocation_pct=0.3,
    )
    fresh = asyncio.run(econ.refresh_spot_assets())
    assert fresh == frozenset()
    assert econ.spot_is_usable("CPI-26AUG", fresh) is True


def test_unparseable_ticker_on_a_spot_gated_domain_fails_closed() -> None:
    """If the asset behind a contract can't be identified, its spot's freshness
    cannot be verified — abstain rather than assume."""
    adapter = _adapter(_StubPriceService(stale=False, age=60.0))
    fresh = asyncio.run(adapter.refresh_spot_assets())
    assert adapter.spot_is_usable("KXETH-WHATEVER", fresh) is False


def test_refresh_failure_does_not_crash_the_cycle() -> None:
    """A network blip in refresh() must abstain, not kill the daemon."""

    class _Exploding(_StubPriceService):
        async def refresh(self, asset: str) -> int:
            raise RuntimeError("binance down")

    adapter = _adapter(_Exploding(stale=False, age=60.0))
    fresh = asyncio.run(adapter.refresh_spot_assets())
    assert fresh == frozenset()


class _FakeFetcher:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def test_scanner_closes_its_fetcher_on_shutdown() -> None:
    """An httpx.AsyncClient left open leaks a connection pool per restart.

    ``sibyl-edge-scanner.service`` is ``Restart=always``, so an unclosed pool
    accumulates across every restart of a long-lived daemon.
    """
    svc = scanner_mod.EdgeScannerService({"trader": {}})
    svc._client = None
    svc._poly_scanner = None
    fetcher = _FakeFetcher()
    svc._price_fetcher = fetcher
    asyncio.run(svc._close_components())
    assert fetcher.closed


def test_harvester_closes_its_fetcher_on_shutdown(tmp_path: Path) -> None:
    h = harvester.EdgeHarvester(
        {"trader": {"checkpoint_path": str(tmp_path / "s.json")}, "risk": {}}
    )
    h._client = None
    fetcher = _FakeFetcher()
    h._price_fetcher = fetcher
    asyncio.run(h._close_components())
    assert fetcher.closed
