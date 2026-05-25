"""Tests for the continuous-futures parquet builder (#55)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "build_futures_continuous_parquet.py"


@pytest.fixture(scope="module")
def builder():
    spec = importlib.util.spec_from_file_location("build_futures_continuous_parquet", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["build_futures_continuous_parquet"] = module
    spec.loader.exec_module(module)
    return module


class TestRootMapping:
    def test_all_paper_futures_enabled_roots_covered(self, builder):
        # configs/paper_futures.toml enabled_roots = ES, MES, ZN, ZB, VX.
        # All five must be in ROOT_TO_YF or TSMOM will silently skip them.
        for root in ("ES", "MES", "ZN", "ZB", "VX"):
            assert root in builder.ROOT_TO_YF, f"missing yfinance mapping for {root}"

    def test_micro_contracts_mirror_parent(self, builder):
        # MES/MNQ/M2K/MYM share their parent's yfinance series — TSMOM
        # is contract-size-agnostic. If this pairing breaks, downstream
        # signals will differ between micros and parents.
        assert builder.ROOT_TO_YF["MES"] == builder.ROOT_TO_YF["ES"]
        assert builder.ROOT_TO_YF["MNQ"] == builder.ROOT_TO_YF["NQ"]
        assert builder.ROOT_TO_YF["M2K"] == builder.ROOT_TO_YF["RTY"]
        assert builder.ROOT_TO_YF["MYM"] == builder.ROOT_TO_YF["YM"]
        # VXM (Micro VIX) also shares the ^VIX proxy with VX.
        assert builder.ROOT_TO_YF["VXM"] == builder.ROOT_TO_YF["VX"]

    def test_all_specs_mapped(self, builder):
        """Every root in configs/futures_specs.json must have a yfinance
        mapping (FU1 PR-2, audit 2026-05-24). Catches the recurring
        "spec adds a root but builder forgets the mapping" drift."""
        import json
        from pathlib import Path

        repo = Path(__file__).resolve().parents[3]
        specs = json.loads((repo / "configs" / "futures_specs.json").read_text())
        spec_roots = set(specs["families"].keys())
        mapped = set(builder.ROOT_TO_YF.keys())
        missing = spec_roots - mapped
        assert not missing, (
            f"{len(missing)} root(s) in configs/futures_specs.json have no yfinance "
            f"mapping in ROOT_TO_YF: {sorted(missing)}. Add =F mapping or document the "
            f"IBKR-fallback case in docs/scoping/2026-05-24_fu1_root_list.md."
        )


class TestIbkrMapping:
    """FU1 PR-3 (2026-05-25) — IBKR ContFuture source as substrate for
    adding roots yfinance doesn't carry."""

    def test_every_yfinance_root_has_ibkr_mapping(self, builder):
        """The two source dicts should stay in lock-step until we
        deliberately add an ibkr-only root. Today they're identical
        in coverage; if a future PR diverges them, this test fails
        loudly so the operator sees the asymmetry."""
        yf_roots = set(builder.ROOT_TO_YF.keys())
        ibkr_roots = set(builder.ROOT_TO_IBKR_EXCHANGE.keys())
        missing = yf_roots - ibkr_roots
        assert not missing, (
            f"{len(missing)} root(s) in ROOT_TO_YF have no IBKR exchange "
            f"mapping: {sorted(missing)}. Add to ROOT_TO_IBKR_EXCHANGE."
        )

    def test_vix_routes_to_cfe_not_cme(self, builder):
        """Common gotcha: VIX futures trade on CFE (Cboe Futures Exchange),
        not CME. Mis-routing VX to CME triggers IBKR error 200 (no
        security definition) — fail fast in the lookup table instead."""
        assert builder.ROOT_TO_IBKR_EXCHANGE["VX"] == ("CFE", "USD")
        assert builder.ROOT_TO_IBKR_EXCHANGE["VXM"] == ("CFE", "USD")

    def test_ym_routes_to_cbot(self, builder):
        """Dow E-mini (YM) historically migrated from CBOT to CME GLOBEX
        but IBKR still routes it as CBOT. Operator-confirmed gotcha."""
        assert builder.ROOT_TO_IBKR_EXCHANGE["YM"] == ("CBOT", "USD")

    def test_treasuries_route_to_cbot(self, builder):
        """Treasury futures (ZN/ZB/ZF/ZT) all on CBOT."""
        for root in ("ZN", "ZB", "ZF", "ZT"):
            assert builder.ROOT_TO_IBKR_EXCHANGE[root] == ("CBOT", "USD")

    def test_metals_route_to_correct_exchange(self, builder):
        """GC/SI/HG on COMEX; PL/PA on NYMEX (gotcha — platinum +
        palladium are technically NYMEX-listed metals contracts)."""
        assert builder.ROOT_TO_IBKR_EXCHANGE["GC"][0] == "COMEX"
        assert builder.ROOT_TO_IBKR_EXCHANGE["SI"][0] == "COMEX"
        assert builder.ROOT_TO_IBKR_EXCHANGE["HG"][0] == "COMEX"
        assert builder.ROOT_TO_IBKR_EXCHANGE["PL"][0] == "NYMEX"
        assert builder.ROOT_TO_IBKR_EXCHANGE["PA"][0] == "NYMEX"


class TestIbkrFetcher:
    """FU1 PR-3 — IBKR ContFuture fetcher with mocked ib_async.

    Verifies the contract-construction logic + the bar-mapping path.
    Live validation is gmk-only (no IB Gateway on Mac).
    """

    def test_unknown_root_returns_empty(self, builder, monkeypatch):
        import asyncio

        # Root not in ROOT_TO_IBKR_EXCHANGE should short-circuit with
        # an empty list (operator misconfiguration; not a hard error).
        rows = asyncio.run(builder._fetch_continuous_rows_ibkr("NONEXISTENT", 30))
        assert rows == []

    def test_connect_failure_returns_empty(self, builder, monkeypatch):
        """A connect timeout/error returns [] — TSMOM's 'no signal'
        convention. Critical: must not raise upstream."""
        import asyncio
        import sys
        import types

        # Build minimal fake ib_async module shape
        mod = types.ModuleType("ib_async")

        class FakeIB:
            async def connectAsync(self, *a, **kw):
                raise ConnectionRefusedError("simulated gateway down")

            def disconnect(self):
                pass

        def fake_contfuture(**kwargs):
            return ("ContFuture", kwargs)

        mod.IB = FakeIB
        mod.ContFuture = fake_contfuture
        monkeypatch.setitem(sys.modules, "ib_async", mod)

        rows = asyncio.run(builder._fetch_continuous_rows_ibkr("ES", 30))
        assert rows == []

    def test_happy_path_maps_bars_to_rows(self, builder, monkeypatch):
        """Mocked IB returns 3 daily bars; verify the row-mapping logic
        produces the exact ContinuousPoint shape parquet_series_fetcher
        expects, with the cents-rounding convention."""
        import asyncio
        import datetime as dt
        import sys
        import types
        from types import SimpleNamespace

        captured = {}

        class FakeIB:
            async def connectAsync(self, host, port, **kw):
                captured["host"] = host
                captured["port"] = port
                captured["client_id"] = kw.get("clientId")

            async def reqHistoricalDataAsync(self, contract, **kw):
                captured["contract"] = contract
                captured["duration"] = kw.get("durationStr")
                captured["whatToShow"] = kw.get("whatToShow")
                return [
                    SimpleNamespace(date=dt.date(2026, 5, 21), close=5278.0),
                    SimpleNamespace(date=dt.date(2026, 5, 22), close=5281.5),
                    SimpleNamespace(date=dt.date(2026, 5, 23), close=5280.25),
                ]

            def disconnect(self):
                captured["disconnected"] = True

        def fake_contfuture(**kwargs):
            return ("ContFuture", kwargs)

        mod = types.ModuleType("ib_async")
        mod.IB = FakeIB
        mod.ContFuture = fake_contfuture
        monkeypatch.setitem(sys.modules, "ib_async", mod)

        rows = asyncio.run(
            builder._fetch_continuous_rows_ibkr("ES", 30, host="testhost", port=4002, client_id=99)
        )
        assert len(rows) == 3
        assert rows[0]["observation_date"] == "2026-05-21"
        assert rows[0]["adjusted_settle_cents"] == 527800
        assert rows[0]["raw_settle_cents"] == 527800
        assert rows[0]["front_month"] == "continuous"
        # Half-cent rounds half-to-even (banker's rounding) — Python default
        assert rows[1]["adjusted_settle_cents"] == 528150
        assert rows[2]["adjusted_settle_cents"] == 528025

        # Connect args + contract construction
        assert captured["host"] == "testhost"
        assert captured["port"] == 4002
        assert captured["client_id"] == 99
        assert captured["whatToShow"] == "TRADES"
        # Contract is the tuple our fake_contfuture returned; verify it
        # carries the right exchange routing
        _, contract_kwargs = captured["contract"]
        assert contract_kwargs["symbol"] == "ES"
        assert contract_kwargs["exchange"] == "CME"
        assert contract_kwargs["currency"] == "USD"
        assert captured["disconnected"] is True

    def test_lookback_days_converts_to_compact_duration(self, builder, monkeypatch):
        """IBKR's durationStr daily limit is hit on multi-year lookbacks;
        the fetcher should convert >=365d into '<n> Y' form."""
        import asyncio
        import sys
        import types

        captured = {}

        class FakeIB:
            async def connectAsync(self, *a, **kw):
                pass

            async def reqHistoricalDataAsync(self, contract, **kw):
                captured["duration"] = kw.get("durationStr")
                return []

            def disconnect(self):
                pass

        def fake_contfuture(**kwargs):
            return ("ContFuture", kwargs)

        mod = types.ModuleType("ib_async")
        mod.IB = FakeIB
        mod.ContFuture = fake_contfuture
        monkeypatch.setitem(sys.modules, "ib_async", mod)

        # 504d (default 2y backfill) → 2 Y
        asyncio.run(builder._fetch_continuous_rows_ibkr("ES", 504))
        assert captured["duration"] == "2 Y"

        # 30d stays as "30 D"
        asyncio.run(builder._fetch_continuous_rows_ibkr("ES", 30))
        assert captured["duration"] == "30 D"

        # exact 365 → "1 Y"
        asyncio.run(builder._fetch_continuous_rows_ibkr("ES", 365))
        assert captured["duration"] == "1 Y"

    def test_nan_close_bar_dropped(self, builder, monkeypatch):
        """A bar with NaN close (illiquid session) should be dropped,
        not propagate a NaN into the parquet."""
        import asyncio
        import datetime as dt
        import sys
        import types
        from types import SimpleNamespace

        class FakeIB:
            async def connectAsync(self, *a, **kw):
                pass

            async def reqHistoricalDataAsync(self, contract, **kw):
                return [
                    SimpleNamespace(date=dt.date(2026, 5, 21), close=5278.0),
                    SimpleNamespace(date=dt.date(2026, 5, 22), close=float("nan")),
                    SimpleNamespace(date=dt.date(2026, 5, 23), close=5280.0),
                ]

            def disconnect(self):
                pass

        def fake_contfuture(**kwargs):
            return ("ContFuture", kwargs)

        mod = types.ModuleType("ib_async")
        mod.IB = FakeIB
        mod.ContFuture = fake_contfuture
        monkeypatch.setitem(sys.modules, "ib_async", mod)

        rows = asyncio.run(builder._fetch_continuous_rows_ibkr("ES", 30))
        # The NaN bar is dropped; 2 valid bars remain
        assert len(rows) == 2
        assert {r["observation_date"] for r in rows} == {"2026-05-21", "2026-05-23"}


class TestWriteParquet:
    def test_round_trip(self, builder, tmp_path):
        # Output shape must match what parquet_series_fetcher.py:48
        # reads — the four ContinuousPoint fields.
        rows = [
            {
                "observation_date": "2026-05-19",
                "adjusted_settle_cents": 527800,
                "raw_settle_cents": 527800,
                "front_month": "continuous",
            },
            {
                "observation_date": "2026-05-20",
                "adjusted_settle_cents": 528100,
                "raw_settle_cents": 528100,
                "front_month": "continuous",
            },
        ]
        out = tmp_path / "ES_continuous.parquet"
        n = builder._write_parquet(rows, out)
        assert n == 2
        assert out.exists()

        import pyarrow.parquet as pq

        table = pq.read_table(out)
        got = table.to_pylist()
        assert len(got) == 2
        # Must be sorted by observation_date ascending
        assert got[0]["observation_date"] == "2026-05-19"
        assert got[1]["observation_date"] == "2026-05-20"
        assert got[0]["adjusted_settle_cents"] == 527800

    def test_empty_rows_writes_empty_parquet(self, builder, tmp_path):
        # Defensive: even an empty rows list should not raise. The
        # consumer's `if not path.exists()` guard skips empty files;
        # an existing empty parquet just means yfinance returned 0
        # rows for that root that day.
        out = tmp_path / "empty.parquet"
        n = builder._write_parquet([], out)
        assert n == 0
