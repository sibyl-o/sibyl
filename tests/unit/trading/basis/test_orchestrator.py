"""tests/unit/trading/basis/test_orchestrator.py — fail-closed cycle runner.

All fakes: an injected duck-typed IB (Task-7 conventions), a fake
``PaperTradingStateDB`` that mirrors the real save→load transform, a fake
scoreboard DB recording ``execute`` (INSERT) calls, a fake ``WebhookNotifier``
recording ``notify_sync`` calls, a canned ``http_get`` for the BRR page, an
injected ``dtb3_bps``, and synthetic Kraken capture parquet (book + trades) under
a tmp ``capture_dir``. No network, no Postgres.

Market-data time note: the fake IB stamps ``quote_ts`` with the REAL wall clock
(``datetime.now(UTC)`` inside ``fetch_quotes``), so the capture files are written
relative to a captured ``real_now`` and the cycle ``now`` is pinned to it so
``as_of`` aligns with ``quote_ts``. The ledger/DD/PSR logic is driven entirely by
seeded state, which is independent of the market-data clock.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import re
import statistics
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from sibyl.domains.crypto.data.bar_aggregators import Trade
from sibyl.domains.crypto.data.schema import MacroPoint
from sibyl.monitoring.scoreboard import _STRATEGY_SERIES_INSERT
from sibyl.trading.basis import orchestrator
from sibyl.trading.basis.config import BasisHarvestConfig, ContractSpec
from sibyl.trading.basis.ledger import BasisLedger
from sibyl.trading.basis.margin import MarginState
from sibyl.trading.basis.orchestrator import _sigma_daily_from_trades
from sibyl.trading.basis.planner import BasisPosition

# Derive column-name → positional-index mapping from the canonical INSERT once at import
# time — robust against future column reorders without hardcoding integers.
_m = re.search(r"INSERT INTO model_performance_series \(([^)]+)\)", _STRATEGY_SERIES_INSERT)
assert _m is not None, "could not parse _STRATEGY_SERIES_INSERT column list"
_SERIES_COL: dict[str, int] = {c.strip(): i for i, c in enumerate(_m.group(1).split(","))}

# ---------------------------------------------------------------------------
# Config fixtures
# ---------------------------------------------------------------------------

MBT_SPEC = ContractSpec(
    kraken_symbol="XBTUSD",
    contract_size_coin=0.1,
    tick_cents_per_contract=50,
    slippage_cents_per_contract=50,
    futures_fee_per_side_cents=100,
)

CONFIG = BasisHarvestConfig(
    spot_taker_fee_bps=26,
    sleeve_equity_usd=100_000.0,
    contracts={"MBT": MBT_SPEC},
)

MET_SPEC = ContractSpec(
    kraken_symbol="ETHUSD",
    contract_size_coin=0.1,
    tick_cents_per_contract=3,
    slippage_cents_per_contract=3,
    futures_fee_per_side_cents=100,
)

MET_CONFIG = BasisHarvestConfig(
    spot_taker_fee_bps=26,
    sleeve_equity_usd=100_000.0,
    contracts={"MET": MET_SPEC},
)

DUAL_CONFIG = BasisHarvestConfig(
    spot_taker_fee_bps=26,
    sleeve_equity_usd=100_000.0,
    contracts={"MBT": MBT_SPEC, "MET": MET_SPEC},
)


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Halt files go to a per-test tmp dir; no ambient webhook URLs leak in."""
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path / "kdata"))
    monkeypatch.delenv("SIBYL_WEBHOOK_URLS", raising=False)
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)


# ---------------------------------------------------------------------------
# Fake IBKR surface (Task-7 conventions)
# ---------------------------------------------------------------------------


@dataclass
class _FakeContract:
    symbol: str
    lastTradeDateOrContractMonth: str
    exchange: str = "CME"
    currency: str = "USD"


@dataclass
class _FakeContractDetail:
    contract: _FakeContract


@dataclass
class _FakeTicker:
    bid: float
    ask: float
    close: float
    futuresOpenInterest: float = field(default_factory=lambda: float("nan"))


class _FakeIB:
    """Duck-typed IB replacement recording every call."""

    def __init__(
        self,
        details_by_root: dict[str, list[_FakeContractDetail]],
        tickers_by_expiry: dict[str, object],
    ) -> None:
        self._details = details_by_root
        self._tickers = tickers_by_expiry
        self.call_log: list[tuple[str, object]] = []
        self.cancel_calls: list[str] = []

    async def reqContractDetailsAsync(self, contract: object) -> list[_FakeContractDetail]:
        self.call_log.append(("reqContractDetailsAsync", getattr(contract, "symbol", "")))
        return self._details.get(getattr(contract, "symbol", ""), [])

    def reqMarketDataType(self, market_data_type: int) -> None:
        self.call_log.append(("reqMarketDataType", market_data_type))

    def reqMktData(self, contract: object, *_a: object) -> object:
        expiry = getattr(contract, "lastTradeDateOrContractMonth", "")
        self.call_log.append(("reqMktData", expiry))
        return self._tickers[expiry]

    def cancelMktData(self, contract: object) -> None:
        self.cancel_calls.append(getattr(contract, "lastTradeDateOrContractMonth", ""))


class _RaisingIB(_FakeIB):
    """IB whose contract enumeration raises — simulates an adapter failure."""

    def __init__(self) -> None:
        super().__init__({}, {})

    async def reqContractDetailsAsync(self, contract: object) -> list[_FakeContractDetail]:
        self.call_log.append(("reqContractDetailsAsync", "raise"))
        raise RuntimeError("simulated IBKR gateway failure")


def _make_ib(rows_by_root: dict[str, list[tuple[str, float, float, float]]]) -> _FakeIB:
    """Build a fake IB from {root: [(expiry_yyyymmdd, bid, ask, close), ...]}."""
    details: dict[str, list[_FakeContractDetail]] = {}
    tickers: dict[str, object] = {}
    for root, rows in rows_by_root.items():
        details[root] = [
            _FakeContractDetail(_FakeContract(symbol=root, lastTradeDateOrContractMonth=e))
            for (e, *_r) in rows
        ]
        for e, bid, ask, close in rows:
            tickers[e] = _FakeTicker(bid=bid, ask=ask, close=close)
    return _FakeIB(details, tickers)


# ---------------------------------------------------------------------------
# Fake PaperTradingStateDB — mirrors the real save→load transform
# ---------------------------------------------------------------------------


class FakePaperStateDB:
    def __init__(self) -> None:
        self.saved_kwargs: dict[str, Any] | None = None
        self._stored: dict[str, Any] | None = None
        self.save_count = 0

    def save(self, **kwargs: Any) -> None:
        self.saved_kwargs = kwargs
        self.save_count += 1
        positions_dict: dict[str, Any] = {}
        for p in kwargs["positions"]:
            positions_dict[p["contract_id"]] = {
                "side": p["side"],
                "quantity": p["quantity"],
                "avg_price": p.get("avg_price"),
                "entry_time": p.get("entry_time"),
                "fills_fifo": p.get("fills_fifo", []),
                "extras": p.get("extras", {}),
            }
        stored = {
            "initial_equity_cents": kwargs["initial_equity_cents"],
            "cash_cents": kwargs["cash_cents"],
            "realized_pnl_cents": kwargs["realized_pnl_cents"],
            "unrealized_pnl_cents": kwargs["unrealized_pnl_cents"],
            "day_start_equity_cents": kwargs["day_start_equity_cents"],
            "trade_count": kwargs["trade_count"],
            "winning_trades": kwargs["winning_trades"],
            "start_time": kwargs["start_time"],
            "positions": positions_dict,
            "pnl_history": list(kwargs["pnl_history"]),
            "kill_switch": kwargs.get("kill_switch"),
            "drawdown": kwargs.get("drawdown"),
            "tracked_orders": list(kwargs["tracked_orders"]),
            "extras": kwargs.get("extras"),
        }
        self._stored = json.loads(json.dumps(stored))

    def load(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._stored)

    def append_pnl_snapshot(self, ts: str, equity_cents: int) -> None:  # pragma: no cover
        pass


class FakeScoreDB:
    """Records scoreboard INSERTs (persist_strategy_series_point calls db.execute)."""

    def __init__(self) -> None:
        self.executes: list[tuple[str, Any]] = []

    def execute(self, query: str, params: Any = None) -> None:
        self.executes.append((query, params))

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        return []


class FakeNotifier:
    """Records notify_sync calls."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def notify_sync(
        self, event_type: str, message: str, details: Any = None, *, severity: str | None = None
    ) -> bool:
        self.calls.append({"event_type": event_type, "message": message, "severity": severity})
        return True


class _FakeMacroFetcher:
    def __init__(self, points: list[MacroPoint]) -> None:
        self._points = points

    async def fetch_series(self, series_id: str) -> list[MacroPoint]:
        return self._points

    async def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Synthetic Kraken capture helpers
# ---------------------------------------------------------------------------


def _ns(dt: datetime) -> int:
    return int(dt.timestamp() * 1e9)


def _write_book(
    cap: Path,
    symbol: str,
    ts: datetime,
    *,
    bid_usd: float,
    ask_usd: float,
    also_at: list[datetime] | None = None,
    also_prices: list[tuple[float, float]] | None = None,
) -> None:
    """One snapshot at ``ts`` (+ optional extra snapshots at ``also_at``).

    ``also_at`` (amendment #1805): RR-type BRR fixtures need a book AT the
    print's own timestamp for the contemporaneous tracking-gate read; extra
    stamps reuse ``ts``'s prices unless ``also_prices`` overrides per stamp.
    """
    stamps: list[tuple[datetime, float, float]] = [(ts, bid_usd, ask_usd)]
    for i, extra in enumerate(also_at or []):
        b, a = (also_prices or [])[i] if also_prices else (bid_usd, ask_usd)
        stamps.append((extra, b, a))
    rows: dict[str, list] = {
        "ts_ns": [],
        "symbol": [],
        "side": [],
        "price": [],
        "size": [],
        "seq": [],
        "update_type": [],
    }
    seq = 0
    for st, b, a in stamps:
        for side, price, size in (
            ("bid", b, 1.5),
            ("bid", b - 1.0, 2.0),
            ("ask", a, 0.75),
            ("ask", a + 1.0, 3.25),
        ):
            seq += 1
            rows["ts_ns"].append(_ns(st))
            rows["symbol"].append(symbol)
            rows["side"].append(side)
            rows["price"].append(price)
            rows["size"].append(size)
            rows["seq"].append(seq)
            rows["update_type"].append("snapshot")
    cap.mkdir(parents=True, exist_ok=True)
    table = pa.table(rows)
    # Write every date any stamp touches + the prior date (a test running near
    # midnight still finds the book after quote_ts−15min date-rolls back).
    dates = {st.strftime("%Y-%m-%d") for st, _, _ in stamps}
    dates |= {(st - timedelta(days=1)).strftime("%Y-%m-%d") for st, _, _ in stamps}
    for d in sorted(dates):
        pq.write_table(table, cap / f"{symbol}_{d}_book.parquet")


def _write_trades(cap: Path, symbol: str, end_ts: datetime, *, hourly_prices: list[float]) -> None:
    n = len(hourly_prices)
    times = [end_ts - timedelta(hours=(n - i)) for i in range(n)]
    rows = {
        "ts_ns": [_ns(t) for t in times],
        "symbol": [symbol] * n,
        "price": list(hourly_prices),
        "size": [1.0] * n,
        "side": ["buy" if i % 2 else "sell" for i in range(n)],
        "trade_id": [f"t{i}" for i in range(n)],
    }
    cap.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(rows), cap / f"{symbol}_{end_ts.strftime('%Y-%m-%d')}_trades.parquet")


def _brr_http_get(value_usd: float, as_of: datetime) -> Any:
    payload = {
        "props": {
            "pageProps": {
                "indexConfig": {
                    "rrs": [{"value": f"{value_usd:.2f}", "time": int(as_of.timestamp() * 1000)}]
                }
            }
        }
    }
    html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'

    async def _get(url: str) -> str:
        return html

    return _get


def _rti_http_get(value_usd: float, as_of: datetime) -> Any:
    """Canned cfbenchmarks RTI-type page: declares indexType RTI, series in ``rtis``."""
    payload = {
        "props": {
            "pageProps": {
                "externalIndexId": "ETHUSD_RTI",
                "indexType": "RTI",
                "indexConfig": {
                    "rtis": [{"value": f"{value_usd:.2f}", "time": int(as_of.timestamp() * 1000)}]
                },
            }
        }
    }
    html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'

    async def _get(url: str) -> str:
        return html

    return _get


def _yyyymmdd(d: datetime) -> str:
    return d.strftime("%Y%m%d")


def _seed_state_db(
    *,
    positions: dict[str, BasisPosition] | None = None,
    pnl_history: list[dict[str, Any]] | None = None,
    last_success: str | None = None,
    cash: int = 10_000_000,
    last_mark: dict[str, int] | None = None,
    realized_components: dict[str, int] | None = None,
    error_skip_streak: int = 0,
) -> FakePaperStateDB:
    fake = FakePaperStateDB()
    seed = BasisLedger(CONFIG, fake)
    seed.margin = MarginState(cash_cents=cash, im_reserved_cents=0, vm_net_cumulative_cents=0)
    if positions:
        seed.positions = dict(positions)
    if pnl_history:
        seed.pnl_history = list(pnl_history)
    if last_mark:
        seed.last_mark = dict(last_mark)
    if realized_components:
        seed.realized_components_cents = dict(realized_components)
    if last_success:
        seed.last_success_iso = last_success
    if error_skip_streak:
        seed.error_skip_streak = error_skip_streak
    seed.save()
    fake.save_count = 0  # reset so tests measure only run_once's own writes
    return fake


# =====================================================================
# _sigma_daily_from_trades — pure helper
# =====================================================================


class TestSigma:
    def test_multiple_buckets(self) -> None:
        prices = [100.0, 101.0, 100.5, 102.0, 101.5]
        trades = [
            Trade(timestamp=float(h * 3600), price=p, amount=1.0, direction="buy")
            for h, p in enumerate(prices)
        ]
        lr = [math.log(prices[i] / prices[i - 1]) for i in range(1, len(prices))]
        expected = statistics.stdev(lr) * math.sqrt(24.0)
        assert _sigma_daily_from_trades(trades) == pytest.approx(expected)

    def test_too_few_buckets_returns_none(self) -> None:
        trades = [
            Trade(timestamp=float(h * 3600), price=100.0 + h, amount=1.0, direction="buy")
            for h in range(3)  # 3 buckets < 4
        ]
        assert _sigma_daily_from_trades(trades) is None

    def test_single_bucket_many_trades_returns_none(self) -> None:
        trades = [
            Trade(timestamp=100.0 + i, price=100.0 + i, amount=1.0, direction="buy")
            for i in range(12)  # all inside one hourly bucket
        ]
        assert _sigma_daily_from_trades(trades) is None

    def test_empty_returns_none(self) -> None:
        assert _sigma_daily_from_trades([]) is None


# =====================================================================
# (1) Full happy cycle — OPEN
# =====================================================================


class TestHappyCycle:
    def test_open_fills_and_persists(self, tmp_path: Path) -> None:
        real_now = datetime.now(UTC)
        cap = tmp_path / "lob"
        _write_book(
            cap,
            "XBTUSD",
            real_now,
            bid_usd=59990.00,
            ask_usd=60000.00,
            also_at=[real_now - timedelta(hours=1)],  # book AT the print time (#1805)
        )
        _write_trades(
            cap, "XBTUSD", real_now, hourly_prices=[60000.0, 60300.0, 60100.0, 60400.0, 60200.0]
        )

        expiry = _yyyymmdd(real_now + timedelta(days=90))
        fake_ib = _make_ib({"MBT": [(expiry, 63000.0, 63010.0, 62950.0)]})
        state_db = _seed_state_db()

        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(59995.00, real_now - timedelta(hours=1)),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )

        assert report["skipped_reason"] is None
        assert report["halted"] is False
        assert report["quotes_fetched"] == 1
        assert report["orders_planned"] == 1
        assert report["actions"][0]["action"] == "open"
        assert report["fills_applied"] == 1
        assert report["mtm_point_written"] is True

        reloaded = BasisLedger.load(CONFIG, state_db)
        assert "MBT" in reloaded.positions
        assert reloaded.positions["MBT"].contracts >= 1
        assert reloaded.get_last_success() == real_now.isoformat()


# =====================================================================
# (2) Each missing hard input → skip
# =====================================================================


class TestMissingInputsSkip:
    def _seeded(self, real_now: datetime) -> tuple[FakePaperStateDB, str]:
        last_success = (real_now - timedelta(hours=2)).isoformat()
        return _seed_state_db(last_success=last_success), last_success

    def test_ib_raise_skips(self, tmp_path: Path) -> None:
        real_now = datetime.now(UTC)
        state_db, last_success = self._seeded(real_now)
        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=_RaisingIB(),
            dtb3_bps=435.0,
            capture_dir=tmp_path / "empty",
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )
        assert report["fills_applied"] == 0
        assert report["skipped_reason"] and "quote_fetch_error" in report["skipped_reason"]
        assert report["mtm_point_written"] is False
        assert BasisLedger.load(CONFIG, state_db).get_last_success() == last_success

    def test_no_fresh_book_skips(self, tmp_path: Path) -> None:
        real_now = datetime.now(UTC)
        state_db, last_success = self._seeded(real_now)
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        fake_ib = _make_ib({"MBT": [(expiry, 63000.0, 63010.0, 62950.0)]})
        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(59995.00, real_now),
            dtb3_bps=435.0,
            capture_dir=tmp_path / "empty",  # no book parquet
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )
        assert report["fills_applied"] == 0
        assert report["skipped_reason"] == "no_fresh_spot_book"
        assert report["mtm_point_written"] is False
        assert BasisLedger.load(CONFIG, state_db).get_last_success() == last_success

    def test_brr_reject_skips(self, tmp_path: Path) -> None:
        real_now = datetime.now(UTC)
        state_db, last_success = self._seeded(real_now)
        cap = tmp_path / "lob"
        _write_book(cap, "XBTUSD", real_now, bid_usd=59990.00, ask_usd=60000.00)
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        fake_ib = _make_ib({"MBT": [(expiry, 63000.0, 63010.0, 62950.0)]})
        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(59995.00, real_now - timedelta(hours=40)),  # 40h > 36h → stale
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )
        assert report["fills_applied"] == 0
        assert report["skipped_reason"] and report["skipped_reason"].startswith("brr_")
        assert report["mtm_point_written"] is False
        assert BasisLedger.load(CONFIG, state_db).get_last_success() == last_success

    def test_stale_futures_quotes_skips(self, tmp_path: Path) -> None:
        """6a: futures quotes older than futures_quote_max_age_s (1500s) → skip.

        ``fetch_quotes`` stamps quote_ts with the real wall clock; driving the
        cycle ``now`` 30 min ahead makes every quote stale.
        """
        real_now = datetime.now(UTC)
        state_db, last_success = self._seeded(real_now)
        cap = tmp_path / "lob"
        _write_book(cap, "XBTUSD", real_now, bid_usd=59990.00, ask_usd=60000.00)
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        fake_ib = _make_ib({"MBT": [(expiry, 63000.0, 63010.0, 62950.0)]})
        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(59995.00, real_now),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            now=real_now + timedelta(minutes=30),  # > 25 min → every quote stale
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )
        assert report["fills_applied"] == 0
        assert report["skipped_reason"] == "stale_futures_quotes"
        assert report["mtm_point_written"] is False
        assert BasisLedger.load(CONFIG, state_db).get_last_success() == last_success

    def test_dtb3_stale_skips(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        real_now = datetime.now(UTC)
        state_db, last_success = self._seeded(real_now)
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        fake_ib = _make_ib({"MBT": [(expiry, 63000.0, 63010.0, 62950.0)]})
        stale_point = MacroPoint(timestamp=real_now - timedelta(days=10), value=4.35)
        monkeypatch.setattr(orchestrator, "MacroFetcher", lambda: _FakeMacroFetcher([stale_point]))
        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(59995.00, real_now),
            dtb3_bps=None,  # force the fetch → stale
            capture_dir=tmp_path / "empty",
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )
        assert report["fills_applied"] == 0
        assert report["skipped_reason"] == "dtb3_stale"
        assert report["mtm_point_written"] is False
        assert BasisLedger.load(CONFIG, state_db).get_last_success() == last_success


# =====================================================================
# (3) Halted → immediate report, zero IB calls
# =====================================================================


class TestHalted:
    def test_halted_short_circuits(self, tmp_path: Path) -> None:
        from sibyl.monitoring.strategy_kill_switch import halt_file

        halt_file("basis_harvest", "operator test halt")
        fake_ib = _make_ib({"MBT": [("20261002", 63000.0, 63010.0, 62950.0)]})
        state_db = _seed_state_db()
        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            dtb3_bps=435.0,
            capture_dir=tmp_path / "lob",
            state_db=state_db,
            now=datetime.now(UTC),
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )
        assert report["halted"] is True
        assert report["fills_applied"] == 0
        assert fake_ib.call_log == []  # nothing fetched
        assert state_db.save_count == 0  # ledger never touched


# =====================================================================
# (4) DD flatten — planner CLOSEs, halt file + critical webhook
# =====================================================================


class TestDDFlatten:
    def test_dd_flatten_closes_and_halts(self, tmp_path: Path) -> None:
        from sibyl.monitoring.strategy_kill_switch import is_halted

        real_now = datetime.now(UTC)
        cap = tmp_path / "lob"
        _write_book(cap, "XBTUSD", real_now, bid_usd=59990.00, ask_usd=60000.00)
        expiry_dt = real_now + timedelta(days=90)
        expiry = _yyyymmdd(expiry_dt)
        fake_ib = _make_ib({"MBT": [(expiry, 63000.0, 63010.0, 62950.0)]})

        pos = BasisPosition(
            root="MBT",
            expiry=expiry_dt.date(),
            contracts=2,
            spot_qty_coin=0.2,
            entry_futures_cents=6_290_000,
            entry_spot_cents=6_000_000,
            entry_gross_basis_bps=500.0,
            opened_at_iso=(real_now - timedelta(days=3)).isoformat(),
        )
        # 12% current drawdown from peak (10.0M → 8.8M).
        pnl = [
            {"ts": (real_now - timedelta(days=2)).isoformat(), "equity_cents": 10_000_000},
            {"ts": (real_now - timedelta(days=1)).isoformat(), "equity_cents": 8_800_000},
        ]
        state_db = _seed_state_db(
            positions={"MBT": pos},
            pnl_history=pnl,
            last_success=real_now.isoformat(),
            cash=2_000_000,
            last_mark={"MBT": 6_290_000},
        )
        notifier = FakeNotifier()

        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(59995.00, real_now),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=notifier,
        )

        assert report["actions"][0]["action"] == "close"
        assert report["fills_applied"] == 1
        assert report["halted"] is True
        assert is_halted("basis_harvest") is True

        critical = [c for c in notifier.calls if c["severity"] == "critical"]
        assert len(critical) == 1
        assert critical[0]["event_type"] == "drawdown"

        reloaded = BasisLedger.load(CONFIG, state_db)
        assert "MBT" not in reloaded.positions  # flattened


# =====================================================================
# (4b) Margin-utilization breach — orchestrator computes headroom, planner CLOSEs
# =====================================================================


class TestMarginBreachWiring:
    def test_thin_cash_breach_flattens(self, tmp_path: Path) -> None:
        """B2: the orchestrator computes stressed headroom and passes it to the
        planner, which flattens the held root when the sleeve is over-levered.
        Proves ``stressed_headroom_cents`` now has a live production caller."""
        real_now = datetime.now(UTC)
        cap = tmp_path / "lob"
        _write_book(cap, "XBTUSD", real_now, bid_usd=59990.00, ask_usd=60000.00)
        _write_trades(
            cap, "XBTUSD", real_now, hourly_prices=[60000.0, 60300.0, 60100.0, 60400.0, 60200.0]
        )
        expiry_dt = real_now + timedelta(days=90)  # not in the roll window
        expiry = _yyyymmdd(expiry_dt)
        fake_ib = _make_ib({"MBT": [(expiry, 63000.0, 63010.0, 62950.0)]})

        pos = BasisPosition(
            root="MBT",
            expiry=expiry_dt.date(),
            contracts=2,
            spot_qty_coin=0.2,
            entry_futures_cents=6_290_000,
            entry_spot_cents=6_000_000,
            entry_gross_basis_bps=500.0,
            opened_at_iso=(real_now - timedelta(days=3)).isoformat(),
        )
        # Thin cash: stressed IM (~630k) ≫ 100k cash ⇒ negative headroom ⇒ breach.
        state_db = _seed_state_db(
            positions={"MBT": pos},
            last_success=real_now.isoformat(),
            cash=100_000,
            last_mark={"MBT": 6_290_000},
        )

        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(59995.00, real_now),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )

        assert report["actions"][0]["action"] == "close"
        assert "margin_utilization_breach" in report["actions"][0]["reason"]
        assert report["fills_applied"] == 1
        reloaded = BasisLedger.load(CONFIG, state_db)
        assert "MBT" not in reloaded.positions


# =====================================================================
# (5) PSR point — once per UTC day, honesty-gated
# =====================================================================


class TestPSRSeries:
    def _low_basis_ib(self, expiry: str) -> _FakeIB:
        # futures ≈ spot ⇒ planner SKIPs (no OPEN), cycle still "succeeds".
        return _make_ib({"MBT": [(expiry, 60000.0, 60010.0, 59990.0)]})

    def _varied_history(self, real_now: datetime, n: int) -> list[dict[str, Any]]:
        return [
            {
                "ts": (real_now - timedelta(days=n - i)).isoformat(),
                "equity_cents": 10_000_000 + ((i * 31) % 7000) - 3500,
            }
            for i in range(n)
        ]

    def test_psr_persist_once_per_utc_day(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            orchestrator,
            "ScoreboardConfig",
            lambda: type("C", (), {"data_root": tmp_path / "sb"})(),
        )
        real_now = datetime.now(UTC)
        cap = tmp_path / "lob"
        _write_book(cap, "XBTUSD", real_now, bid_usd=59990.00, ask_usd=60000.00)
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        state_db = _seed_state_db(
            pnl_history=self._varied_history(real_now, 35),
            last_success=(real_now - timedelta(minutes=1)).isoformat(),
        )
        score_db = FakeScoreDB()

        common = dict(
            config=CONFIG,
            http_get=_brr_http_get(59995.00, real_now),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            db=score_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )

        r1 = orchestrator.run_once_sync(ib=self._low_basis_ib(expiry), **common)
        assert r1["fills_applied"] == 0
        assert r1["mtm_point_written"] is True
        assert r1["series_point_written"] is True
        assert len(score_db.executes) == 1

        # I1 — assert the persisted params are coherent (model_id :sim, metric_kind, domain, finite psr).
        _query, params = score_db.executes[0]
        assert params[_SERIES_COL["model_id"]].endswith(":sim")
        assert params[_SERIES_COL["metric_kind"]] == "psr"
        assert params[_SERIES_COL["domain"]] == "futures"
        _psr_val = params[_SERIES_COL["psr"]]
        assert _psr_val is not None and math.isfinite(float(_psr_val))

        # Second cycle, SAME UTC day → no second MTM, no second PSR.
        r2 = orchestrator.run_once_sync(ib=self._low_basis_ib(expiry), **common)
        assert r2["mtm_point_written"] is False
        assert r2["series_point_written"] is False
        assert len(score_db.executes) == 1  # unchanged

    def test_psr_below_floor_no_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            orchestrator,
            "ScoreboardConfig",
            lambda: type("C", (), {"data_root": tmp_path / "sb"})(),
        )
        real_now = datetime.now(UTC)
        cap = tmp_path / "lob"
        _write_book(cap, "XBTUSD", real_now, bid_usd=59990.00, ask_usd=60000.00)
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        state_db = _seed_state_db(
            pnl_history=self._varied_history(real_now, 10),  # <30 returns
            last_success=(real_now - timedelta(minutes=1)).isoformat(),
        )
        score_db = FakeScoreDB()
        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=self._low_basis_ib(expiry),
            http_get=_brr_http_get(59995.00, real_now),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            db=score_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )
        assert report["mtm_point_written"] is True
        assert report["series_point_written"] is False
        assert score_db.executes == []  # never touched the DB below the floor


# =====================================================================
# (6) ROLL path — far_quote wired into the fill
# =====================================================================


class TestRoll:
    def test_roll_uses_far_quote(self, tmp_path: Path) -> None:
        real_now = datetime.now(UTC)
        cap = tmp_path / "lob"
        _write_book(cap, "XBTUSD", real_now, bid_usd=59990.00, ask_usd=60000.00)
        _write_trades(
            cap, "XBTUSD", real_now, hourly_prices=[60000.0, 60300.0, 60100.0, 60400.0, 60200.0]
        )

        near_dt = real_now + timedelta(days=1)  # inside the 2-day roll window
        far_dt = real_now + timedelta(days=90)
        near = _yyyymmdd(near_dt)
        far = _yyyymmdd(far_dt)
        fake_ib = _make_ib(
            {
                "MBT": [
                    (near, 60000.0, 60010.0, 59990.0),
                    (far, 63000.0, 63010.0, 62950.0),  # contango ⇒ qualifying roll target
                ]
            }
        )
        pos = BasisPosition(
            root="MBT",
            expiry=near_dt.date(),
            contracts=2,
            spot_qty_coin=0.2,
            entry_futures_cents=6_000_000,
            entry_spot_cents=6_000_000,
            entry_gross_basis_bps=500.0,
            opened_at_iso=(real_now - timedelta(days=20)).isoformat(),
        )
        state_db = _seed_state_db(
            positions={"MBT": pos},
            last_success=real_now.isoformat(),
            last_mark={"MBT": 6_000_000},
        )

        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(59995.00, real_now),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )

        assert report["actions"][0]["action"] == "roll"
        assert report["fills_applied"] == 1

        reloaded = BasisLedger.load(CONFIG, state_db)
        # Far leg SELL at bid − slip = 6_300_000 − 50 = 6_299_950 (≠ 0 ⇒ far_quote was used).
        # This IS fill.far_futures_price_cents — the ledger writes it as the new short's
        # entry (then the daily MTM re-marks last_mark to the far settlement).
        assert reloaded.positions["MBT"].entry_futures_cents == 6_299_950
        assert reloaded.positions["MBT"].expiry == far_dt.date()


# =====================================================================
# (7) Round-trip close — binding realized_net formula (worked integer)
# =====================================================================


class TestRoundTripClose:
    def test_close_records_round_trip(self, tmp_path: Path) -> None:
        real_now = datetime.now(UTC)
        cap = tmp_path / "lob"
        # Inverted exit basis (futures below spot) ⇒ planner CLOSEs.
        _write_book(cap, "XBTUSD", real_now, bid_usd=59900.00, ask_usd=59910.00)
        _write_trades(
            cap, "XBTUSD", real_now, hourly_prices=[60000.0, 60300.0, 60100.0, 60400.0, 60200.0]
        )
        expiry_dt = real_now + timedelta(days=90)
        expiry = _yyyymmdd(expiry_dt)
        # futures_ask 58000 → 5_800_000 < spot_bid 5_990_000 ⇒ basis_inverted CLOSE.
        fake_ib = _make_ib({"MBT": [(expiry, 57990.0, 58000.0, 57980.0)]})

        pos = BasisPosition(
            root="MBT",
            expiry=expiry_dt.date(),
            contracts=2,
            spot_qty_coin=0.2,
            entry_futures_cents=6_400_000,
            entry_spot_cents=6_000_000,
            entry_gross_basis_bps=500.0,
            opened_at_iso=(real_now.date() - timedelta(days=5)).isoformat() + "T00:00:00+00:00",
        )
        # Seed the accumulator with the ENTRY outflow this seeded position would
        # have banked at OPEN (in production apply_fill(OPEN) lands it naturally):
        #   entry_spot_notional −1_200_000 − entry_spot_fee −3_120 − entry_fut_fee −200
        #   = −1_203_320.
        state_db = _seed_state_db(
            positions={"MBT": pos},
            last_success=real_now.isoformat(),
            last_mark={"MBT": 6_400_000},
            realized_components={"MBT": -1_203_320},
        )

        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(59905.00, real_now),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )

        assert report["actions"][0]["action"] == "close"
        assert report["fills_applied"] == 1

        reloaded = BasisLedger.load(CONFIG, state_db)
        assert "MBT" not in reloaded.positions
        assert len(reloaded.round_trips) == 1
        rt = reloaded.round_trips[0]
        # Accumulator-path derivation (B4 — same value as the old formula for a
        # single-mark round-trip because last_mark == the pre-close VM baseline):
        #   entry outflow (seeded)                                        = −1_203_320
        #   CLOSE lines: +1_197_900 (spot sell) − 200 (fut fee) − 3_115 (spot fee) = +1_194_585
        #   terminal VM: RHAFZ((6_400_000 − 5_800_050) × 0.2)            = +119_990
        #   realized_net = −1_203_320 + 1_194_585 + 119_990              =   111_255
        assert rt.realized_net_cents == 111_255
        assert rt.holding_days == 5
        assert rt.root == "MBT"


# =====================================================================
# (8) Starvation tripwire — >24h since last success + a failing input
# =====================================================================


class TestStarvation:
    def test_starvation_alert_on_stale_and_skip(self, tmp_path: Path) -> None:
        real_now = datetime.now(UTC)
        state_db = _seed_state_db(last_success=(real_now - timedelta(hours=25)).isoformat())
        notifier = FakeNotifier()
        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=_RaisingIB(),  # forces a skip
            dtb3_bps=435.0,
            capture_dir=tmp_path / "empty",
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=notifier,
        )
        assert report["skipped_reason"] is not None
        system = [c for c in notifier.calls if c["event_type"] == "system"]
        assert len(system) == 1
        assert system[0]["severity"] == "warning"
        assert "starvation" in system[0]["message"]


# =====================================================================
# (8b) Orphaned expired position — flagged critical, cycle not "successful"
# =====================================================================


class TestOrphanedExpiredPosition:
    def test_orphan_flags_and_withholds_success(self, tmp_path: Path) -> None:
        """6b: a held position past its last-trade date that the planner cannot
        roll/close (IBKR delisted the contract → no matching quote) is orphaned:
        report lists it, a critical webhook fires, and last_success does NOT
        advance so the starvation tripwire eventually escalates."""
        real_now = datetime.now(UTC)
        cap = tmp_path / "lob"
        _write_book(cap, "XBTUSD", real_now, bid_usd=59990.00, ask_usd=60000.00)
        _write_trades(
            cap, "XBTUSD", real_now, hourly_prices=[60000.0, 60300.0, 60100.0, 60400.0, 60200.0]
        )
        past_expiry = (real_now - timedelta(days=1)).date()  # already past LTD
        future_expiry = _yyyymmdd(real_now + timedelta(days=90))  # only listing IBKR offers
        fake_ib = _make_ib({"MBT": [(future_expiry, 63000.0, 63010.0, 62950.0)]})

        pos = BasisPosition(
            root="MBT",
            expiry=past_expiry,
            contracts=2,
            spot_qty_coin=0.2,
            entry_futures_cents=6_000_000,
            entry_spot_cents=6_000_000,
            entry_gross_basis_bps=500.0,
            opened_at_iso=(real_now - timedelta(days=30)).isoformat(),
        )
        last_success = (real_now - timedelta(hours=2)).isoformat()
        state_db = _seed_state_db(
            positions={"MBT": pos},
            last_success=last_success,
            last_mark={"MBT": 6_000_000},
        )
        notifier = FakeNotifier()

        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(59995.00, real_now),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=notifier,
        )

        assert report["orphaned_roots"] == ["MBT"]
        assert report["actions"][0]["action"] == "hold"
        assert "no_quote_data" in report["actions"][0]["reason"]
        # last_success withheld → starvation can escalate on a stuck leg.
        assert BasisLedger.load(CONFIG, state_db).get_last_success() == last_success
        critical = [c for c in notifier.calls if c["severity"] == "critical"]
        assert len(critical) == 1
        assert "orphaned" in critical[0]["message"]


# =====================================================================
# (9) dry_run — plans but writes nothing
# =====================================================================


class TestDryRun:
    def test_dry_run_no_writes(self, tmp_path: Path) -> None:
        real_now = datetime.now(UTC)
        cap = tmp_path / "lob"
        _write_book(cap, "XBTUSD", real_now, bid_usd=59990.00, ask_usd=60000.00)
        _write_trades(
            cap, "XBTUSD", real_now, hourly_prices=[60000.0, 60300.0, 60100.0, 60400.0, 60200.0]
        )
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        fake_ib = _make_ib({"MBT": [(expiry, 63000.0, 63010.0, 62950.0)]})
        state_db = _seed_state_db()
        score_db = FakeScoreDB()

        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(59995.00, real_now),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            db=score_db,
            now=real_now,
            dry_run=True,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )

        assert report["orders_planned"] == 1
        assert report["actions"][0]["action"] == "open"
        assert report["fills_applied"] == 0
        assert state_db.save_count == 0  # nothing persisted
        assert score_db.executes == []


# =====================================================================
# (10) Skip-streak dead-man — error skips accrue, healthy cycles reset
# =====================================================================


class TestDeadmanStreak:
    """D1: consecutive ERROR-class skips accrue in durable state; HEALTHY
    cycles (planner evaluated, skipped_reason None — economic HOLD/SKIP
    included) reset; EXPECTED skips (market-closure class: no_futures_quotes /
    stale_futures_quotes — CME closes Fri 5pm→Sun 6pm ET) HOLD the streak so
    weekends never false-trip. At the threshold the report flags
    ``deadman_tripped`` and the greppable BASIS_HARVEST_DEADMAN one-liner is
    logged."""

    def _error_cycle(
        self,
        tmp_path: Path,
        state_db: FakePaperStateDB,
        config: BasisHarvestConfig = CONFIG,
        **kwargs: Any,
    ) -> dict[str, Any]:
        return orchestrator.run_once_sync(
            config=config,
            ib=_RaisingIB(),  # forces skipped_reason="quote_fetch_error: ..."
            dtb3_bps=435.0,
            capture_dir=tmp_path / "empty",
            state_db=state_db,
            now=datetime.now(UTC),
            settle_seconds=0.0,
            notifier=FakeNotifier(),
            **kwargs,
        )

    def _closure_cycle(
        self,
        tmp_path: Path,
        state_db: FakePaperStateDB,
    ) -> dict[str, Any]:
        """EXPECTED-class skip: an empty IB (weekend shape — the delayed feed
        drops NaN bid/ask so no quote survives ⇒ ``no_futures_quotes``)."""
        return orchestrator.run_once_sync(
            config=CONFIG,
            ib=_FakeIB({}, {}),
            dtb3_bps=435.0,
            capture_dir=tmp_path / "empty",
            state_db=state_db,
            now=datetime.now(UTC),
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )

    def test_streak_accumulates_only_on_error_skips(self, tmp_path: Path) -> None:
        state_db = _seed_state_db()
        r1 = self._error_cycle(tmp_path, state_db)
        assert r1["skipped_reason"] is not None
        assert r1["error_skip_streak"] == 1
        assert r1["deadman_tripped"] is False
        r2 = self._error_cycle(tmp_path, state_db)
        assert r2["error_skip_streak"] == 2
        assert r2["deadman_tripped"] is False
        # Durable: the counter survives the save→load round-trip.
        assert BasisLedger.load(CONFIG, state_db).error_skip_streak == 2

    def test_healthy_economic_skip_resets_streak(self, tmp_path: Path) -> None:
        """A cycle where the planner evaluated and decided (no fill, economic
        SKIP, skipped_reason=None) is HEALTHY — it resets the streak."""
        real_now = datetime.now(UTC)
        cap = tmp_path / "lob"
        _write_book(cap, "XBTUSD", real_now, bid_usd=59990.00, ask_usd=60000.00)
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        # futures ≈ spot ⇒ planner SKIPs the root; the cycle itself succeeds.
        fake_ib = _make_ib({"MBT": [(expiry, 60000.0, 60010.0, 59990.0)]})
        state_db = _seed_state_db(error_skip_streak=2)

        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(59995.00, real_now),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )

        assert report["skipped_reason"] is None
        assert report["fills_applied"] == 0  # economic skip, not an error
        assert report["error_skip_streak"] == 0
        assert report["deadman_tripped"] is False
        assert BasisLedger.load(CONFIG, state_db).error_skip_streak == 0

    def test_deadman_fires_at_threshold(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        state_db = _seed_state_db(error_skip_streak=2)
        with caplog.at_level(logging.ERROR, logger="sibyl.trading.basis.orchestrator"):
            report = self._error_cycle(tmp_path, state_db)  # 3rd consecutive error
        assert report["error_skip_streak"] == 3
        assert report["deadman_tripped"] is True
        assert "BASIS_HARVEST_DEADMAN streak=3" in caplog.text
        assert "quote_fetch_error" in caplog.text  # reason=<last skipped_reason>

    def test_threshold_config_surfaced(self, tmp_path: Path) -> None:
        cfg = replace(CONFIG, deadman_error_skip_threshold=1)
        state_db = _seed_state_db()
        report = self._error_cycle(tmp_path, state_db, config=cfg)
        assert report["error_skip_streak"] == 1
        assert report["deadman_tripped"] is True

    def test_below_threshold_not_tripped(self, tmp_path: Path) -> None:
        cfg = replace(CONFIG, deadman_error_skip_threshold=5)
        state_db = _seed_state_db(error_skip_streak=3)
        report = self._error_cycle(tmp_path, state_db, config=cfg)
        assert report["error_skip_streak"] == 4
        assert report["deadman_tripped"] is False

    def test_weekend_closure_skips_never_trip(self, tmp_path: Path) -> None:
        """Weekend shape: hours of market-closure skips accrue NOTHING — no
        false dead-man ~3 h after Friday close, no hourly re-page all weekend."""
        state_db = _seed_state_db()
        for _ in range(4):  # more than a threshold's worth of closure cycles
            r = self._closure_cycle(tmp_path, state_db)
            assert r["skipped_reason"] == "no_futures_quotes"
            assert r["error_skip_streak"] == 0
            assert r["deadman_tripped"] is False
        assert BasisLedger.load(CONFIG, state_db).error_skip_streak == 0

    def test_stale_quotes_closure_class_holds_streak(self, tmp_path: Path) -> None:
        """stale_futures_quotes (Friday-close quotes aging out) is closure-class:
        the streak is HELD — neither incremented nor reset."""
        real_now = datetime.now(UTC)
        cap = tmp_path / "lob"
        _write_book(cap, "XBTUSD", real_now, bid_usd=59990.00, ask_usd=60000.00)
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        fake_ib = _make_ib({"MBT": [(expiry, 63000.0, 63010.0, 62950.0)]})
        state_db = _seed_state_db(error_skip_streak=2)
        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(59995.00, real_now),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            now=real_now + timedelta(minutes=30),  # > 25 min → every quote stale
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )
        assert report["skipped_reason"] == "stale_futures_quotes"
        assert report["error_skip_streak"] == 2  # held, not incremented
        assert report["deadman_tripped"] is False
        assert BasisLedger.load(CONFIG, state_db).error_skip_streak == 2

    def test_mixed_sequence_closure_holds_then_error_trips(self, tmp_path: Path) -> None:
        """error, error, closure (hold at 2), error → trips at 3."""
        state_db = _seed_state_db()
        assert self._error_cycle(tmp_path, state_db)["error_skip_streak"] == 1
        assert self._error_cycle(tmp_path, state_db)["error_skip_streak"] == 2
        held = self._closure_cycle(tmp_path, state_db)
        assert held["error_skip_streak"] == 2
        assert held["deadman_tripped"] is False
        tripped = self._error_cycle(tmp_path, state_db)
        assert tripped["error_skip_streak"] == 3
        assert tripped["deadman_tripped"] is True

    def test_halt_gate_neither_accrues_nor_resets(self, tmp_path: Path) -> None:
        """The halt gate returns before the ledger is even read — the streak
        block must be unreachable (nothing persisted, durable streak unchanged)."""
        from sibyl.monitoring.strategy_kill_switch import halt_file

        halt_file("basis_harvest", "operator test halt")
        state_db = _seed_state_db(error_skip_streak=2)
        report = self._error_cycle(tmp_path, state_db)
        assert report["halted"] is True
        assert report["deadman_tripped"] is False
        assert state_db.save_count == 0  # ledger never touched
        assert BasisLedger.load(CONFIG, state_db).error_skip_streak == 2

    def test_dry_run_neither_accrues_nor_resets(self, tmp_path: Path) -> None:
        """dry_run skips the whole finalize block — an error skip during a
        dry-run must not mutate the durable streak."""
        state_db = _seed_state_db(error_skip_streak=2)
        report = self._error_cycle(tmp_path, state_db, dry_run=True)
        assert report["skipped_reason"] is not None
        assert report["deadman_tripped"] is False
        assert state_db.save_count == 0  # nothing persisted
        assert BasisLedger.load(CONFIG, state_db).error_skip_streak == 2

    def test_null_streak_in_stored_state_coerces_to_zero(self, tmp_path: Path) -> None:
        """A stored null (legacy/hand-edited row) must load as 0, not None —
        None + 1 would TypeError the cycle into exit 1 instead of exit 2."""
        state_db = _seed_state_db()
        assert state_db._stored is not None
        state_db._stored["extras"]["error_skip_streak"] = None
        assert BasisLedger.load(CONFIG, state_db).error_skip_streak == 0
        report = self._error_cycle(tmp_path, state_db)  # increments from 0, no crash
        assert report["error_skip_streak"] == 1


# =====================================================================
# (11) Per-index RTI-aware staleness — MET gets the tighter RTI budget
# =====================================================================


class TestPerIndexStaleness:
    """D2: MET settles on ETHUSD_RTI (real-time index). Two-tier posture:
    WARN (log, no skip) past the soft ``rti_max_age_s`` (1 h, provisional —
    the __NEXT_DATA__ cache lag is unmeasured); fail-closed skip with the
    DISTINCT reason ``rti_stale`` only past ``rti_max_age_hard_s`` (3 h).
    MBT keeps the pre-registered 36 h ``brr_max_age_s``."""

    def _met_cycle(
        self,
        tmp_path: Path,
        real_now: datetime,
        *,
        rti_age: timedelta,
        config: BasisHarvestConfig = MET_CONFIG,
    ) -> dict[str, Any]:
        cap = tmp_path / "lob"
        _write_book(cap, "ETHUSD", real_now, bid_usd=2999.00, ask_usd=3001.00)
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        fake_ib = _make_ib({"MET": [(expiry, 3150.0, 3151.0, 3149.0)]})
        state_db = _seed_state_db(last_success=(real_now - timedelta(hours=1)).isoformat())
        return orchestrator.run_once_sync(
            config=config,
            ib=fake_ib,
            http_get=_rti_http_get(3000.00, real_now - rti_age),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )

    def test_met_fresh_rti_no_warn_no_skip(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """30 min: inside the soft budget — no warn, no skip."""
        with caplog.at_level(logging.WARNING, logger="sibyl.trading.basis.orchestrator"):
            report = self._met_cycle(tmp_path, datetime.now(UTC), rti_age=timedelta(minutes=30))
        assert report["skipped_reason"] is None
        assert "soft budget" not in caplog.text

    def test_met_warn_tier_logs_but_does_not_skip(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """2 h: past the 1 h soft budget, inside the 3 h hard budget — WARN
        with the measured age (calibration data), cycle proceeds."""
        with caplog.at_level(logging.WARNING, logger="sibyl.trading.basis.orchestrator"):
            report = self._met_cycle(tmp_path, datetime.now(UTC), rti_age=timedelta(hours=2))
        assert report["skipped_reason"] is None
        assert "soft budget" in caplog.text
        assert "7200" in caplog.text  # the measured age, journaled

    def test_met_hard_stale_skips_with_rti_reason(self, tmp_path: Path) -> None:
        """4 h: past the 3 h hard budget — fail-closed skip, and the reason
        distinguishes rti_stale from the generic brr_stale."""
        report = self._met_cycle(tmp_path, datetime.now(UTC), rti_age=timedelta(hours=4))
        assert report["skipped_reason"] == "rti_stale"
        assert report["fills_applied"] == 0

    def test_rti_budgets_config_surfaced(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Both tiers honored from config: with soft=5 min / hard=10 min, a
        30 min age hard-skips; with soft=10 min / hard=2 h it only warns."""
        hard_cfg = replace(MET_CONFIG, rti_max_age_s=300.0, rti_max_age_hard_s=600.0)
        report = self._met_cycle(
            tmp_path / "hard", datetime.now(UTC), rti_age=timedelta(minutes=30), config=hard_cfg
        )
        assert report["skipped_reason"] == "rti_stale"

        warn_cfg = replace(MET_CONFIG, rti_max_age_s=600.0, rti_max_age_hard_s=7200.0)
        with caplog.at_level(logging.WARNING, logger="sibyl.trading.basis.orchestrator"):
            report = self._met_cycle(
                tmp_path / "warn",
                datetime.now(UTC),
                rti_age=timedelta(minutes=30),
                config=warn_cfg,
            )
        assert report["skipped_reason"] is None
        assert "soft budget" in caplog.text

    def test_mbt_brr_budget_unchanged(self, tmp_path: Path) -> None:
        """BRR 5 h old (> both RTI budgets, well under 36 h RR budget) still
        passes for MBT — the RR-type leg keeps the pre-registered budget."""
        real_now = datetime.now(UTC)
        cap = tmp_path / "lob"
        _write_book(
            cap,
            "XBTUSD",
            real_now,
            bid_usd=59990.00,
            ask_usd=60000.00,
            also_at=[real_now - timedelta(hours=5)],  # book AT the print time (#1805)
        )
        _write_trades(
            cap, "XBTUSD", real_now, hourly_prices=[60000.0, 60300.0, 60100.0, 60400.0, 60200.0]
        )
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        fake_ib = _make_ib({"MBT": [(expiry, 63000.0, 63010.0, 62950.0)]})
        state_db = _seed_state_db()
        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(59995.00, real_now - timedelta(hours=5)),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )
        assert report["skipped_reason"] is None
        assert report["actions"][0]["action"] == "open"

    def test_max_age_helper_returns_hard_budget_for_rti(self) -> None:
        cfg = replace(
            CONFIG, brr_max_age_s=36.0 * 3600.0, rti_max_age_s=3600.0, rti_max_age_hard_s=10800.0
        )
        assert orchestrator._brr_max_age_s("BRR", cfg) == 36.0 * 3600.0
        assert orchestrator._brr_max_age_s("ETHUSD_RTI", cfg) == 10800.0  # HARD, not soft

    # -- mixed dual-root cycles: does the ETH page couple the BTC leg? --------

    def _dual_cycle(
        self, tmp_path: Path, real_now: datetime, *, rti_age: timedelta
    ) -> dict[str, Any]:
        cap = tmp_path / "lob"
        _write_book(
            cap,
            "XBTUSD",
            real_now,
            bid_usd=59990.00,
            ask_usd=60000.00,
            also_at=[real_now - timedelta(hours=1)],  # book AT the print time (#1805)
        )
        _write_trades(
            cap, "XBTUSD", real_now, hourly_prices=[60000.0, 60300.0, 60100.0, 60400.0, 60200.0]
        )
        _write_book(cap, "ETHUSD", real_now, bid_usd=2999.00, ask_usd=3001.00)
        mbt_expiry = _yyyymmdd(real_now + timedelta(days=90))
        met_expiry = _yyyymmdd(real_now + timedelta(days=91))  # distinct ticker key
        fake_ib = _make_ib(
            {
                "MBT": [(mbt_expiry, 63000.0, 63010.0, 62950.0)],
                "MET": [(met_expiry, 3150.0, 3151.0, 3149.0)],
            }
        )
        brr_get = _brr_http_get(59995.00, real_now - timedelta(hours=1))
        rti_get = _rti_http_get(3000.00, real_now - rti_age)

        async def _get(url: str) -> str:
            return await (rti_get(url) if "ETHUSD_RTI" in url else brr_get(url))

        state_db = _seed_state_db(last_success=(real_now - timedelta(hours=1)).isoformat())
        return orchestrator.run_once_sync(
            config=DUAL_CONFIG,
            ib=fake_ib,
            http_get=_get,
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=state_db,
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )

    def test_eth_warn_does_not_couple_btc_leg(self, tmp_path: Path) -> None:
        """ETH RTI in the WARN tier: the whole cycle proceeds — MBT still opens."""
        report = self._dual_cycle(tmp_path, datetime.now(UTC), rti_age=timedelta(hours=2))
        assert report["skipped_reason"] is None
        actions = {a["root"]: a["action"] for a in report["actions"]}
        assert actions["MBT"] == "open"

    def test_eth_hard_stale_still_fail_closes_whole_cycle(self, tmp_path: Path) -> None:
        """Hard tier keeps the fail-closed whole-cycle contract (the documented
        coupling — now reserved for genuinely broken RTI data)."""
        report = self._dual_cycle(tmp_path, datetime.now(UTC), rti_age=timedelta(hours=4))
        assert report["skipped_reason"] == "rti_stale"
        assert report["fills_applied"] == 0


# =====================================================================
# BRR tracking gate — contemporaneous measurement (amendment #1805)
# =====================================================================


class TestContemporaneousTrackingGate:
    """The gate compares the BRR print to the Kraken book at the PRINT's own
    timestamp — never the live book (the pre-amendment measurement, which
    scored drift-since-print and failed 65/77 live cycles)."""

    def _run(
        self,
        tmp_path: Path,
        real_now: datetime,
        *,
        print_books: bool,
        live_mid_usd: float,
        print_usd: float = 59995.00,
        print_book: tuple[float, float] = (59990.00, 60000.00),
        print_book_offset_s: float = 0.0,
    ):
        cap = tmp_path / "lob"
        print_ts = real_now - timedelta(hours=1)
        half = 5.0
        kwargs: dict = {}
        if print_books:
            # Book NEAR the print time (offset per scenario); the LIVE book
            # sits wherever the scenario puts it.
            kwargs = {
                "also_at": [print_ts + timedelta(seconds=print_book_offset_s)],
                "also_prices": [print_book],
            }
        _write_book(
            cap,
            "XBTUSD",
            real_now,
            bid_usd=live_mid_usd - half,
            ask_usd=live_mid_usd + half,
            **kwargs,
        )
        _write_trades(
            cap, "XBTUSD", real_now, hourly_prices=[60000.0, 60300.0, 60100.0, 60400.0, 60200.0]
        )
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        fake_ib = _make_ib({"MBT": [(expiry, 64000.0, 64010.0, 63950.0)]})
        return orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(print_usd, print_ts),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=_seed_state_db(),
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )

    def test_live_book_far_from_print_no_longer_trips_the_gate(self, tmp_path: Path) -> None:
        """Live mid 61005 vs the 1h-old 59995 print ≈ 168 bps — the OLD gate
        skipped every such cycle. With the print-time book tracking the print
        (dev ≈ 0.8 bps), the gate passes and the root OPENs."""
        report = self._run(
            tmp_path,
            datetime.now(UTC),
            print_books=True,
            live_mid_usd=61005.00,
            # NON-ZERO calibration pins (panel of #1809 — zero-valued fixtures
            # validate serialization, not operand selection or arithmetic):
            # print 60000.00, print-time book 60025/60035 → ref_mid 60030.00 →
            # dev = 3000/6_000_000 × 1e4 = exactly 5.0 bps (passes the 20 bps
            # gate); book written 30 s after the print → offset ≈ +30 s (sub-ms
            # slack only because the BRR payload encodes as_of at ms
            # resolution while the book keeps microseconds).
            print_usd=60000.00,
            print_book=(60025.00, 60035.00),
            print_book_offset_s=30.0,
        )
        assert report["skipped_reason"] is None
        assert report["actions"][0]["action"] == "open"
        tracking = report["brr_tracking"]["MBT"]
        assert tracking["measurable"] is True
        assert tracking["dev_bps"] == 5.0
        assert abs(tracking["book_offset_s"] - 30.0) < 0.001

    def test_no_book_coverage_at_print_time_is_per_root_unmeasurable(self, tmp_path: Path) -> None:
        """Books only at real_now (the fixture shape every pre-amendment test
        had): the deviation cannot be measured — the root fails closed with
        its OWN reason, and the CYCLE still completes (historical-coverage
        gap, not a live-input failure)."""
        report = self._run(tmp_path, datetime.now(UTC), print_books=False, live_mid_usd=59995.00)
        assert report["skipped_reason"] is None  # cycle NOT skipped
        assert report["actions"][0]["action"] == "skip"
        assert report["actions"][0]["reason"] == "brr_tracking_unmeasurable"
        assert report["brr_tracking"]["MBT"] == {"measurable": False}

    def test_rti_root_never_reads_the_print_time_book(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RTI exemption pin (panel of #1806): MET's reference is real-time, so
        its ref mid is the quote-matched LIVE book and read_book_at must not
        run for it — one boolean slip on is_rti would silently reinstate the
        abolished measurement for MBT, so the routing is pinned from both
        sides: MET never calls it, MBT does."""
        calls: list[str] = []
        real_read_book_at = orchestrator.read_book_at

        def _spy(capture_dir, symbol, **kw):
            calls.append(symbol)
            return real_read_book_at(capture_dir, symbol, **kw)

        monkeypatch.setattr(orchestrator, "read_book_at", _spy)

        real_now = datetime.now(UTC)
        cap = tmp_path / "lob"
        _write_book(
            cap,
            "XBTUSD",
            real_now,
            bid_usd=59990.00,
            ask_usd=60000.00,
            also_at=[real_now - timedelta(hours=1)],
        )
        _write_trades(
            cap, "XBTUSD", real_now, hourly_prices=[60000.0, 60300.0, 60100.0, 60400.0, 60200.0]
        )
        _write_book(cap, "ETHUSD", real_now, bid_usd=2999.00, ask_usd=3001.00)
        mbt_expiry = _yyyymmdd(real_now + timedelta(days=90))
        met_expiry = _yyyymmdd(real_now + timedelta(days=91))
        fake_ib = _make_ib(
            {
                "MBT": [(mbt_expiry, 63000.0, 63010.0, 62950.0)],
                "MET": [(met_expiry, 3150.0, 3151.0, 3149.0)],
            }
        )
        brr_get = _brr_http_get(59995.00, real_now - timedelta(hours=1))
        rti_get = _rti_http_get(3000.00, real_now - timedelta(minutes=5))

        async def _get(url: str) -> str:
            return await (rti_get(url) if "ETHUSD_RTI" in url else brr_get(url))

        report = orchestrator.run_once_sync(
            config=DUAL_CONFIG,
            ib=fake_ib,
            http_get=_get,
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=_seed_state_db(),
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )
        assert report["skipped_reason"] is None
        assert calls == ["XBTUSD"]  # RR root only — MET's ref is the live book

    def test_mixed_measurability_skips_only_the_unmeasurable_root(self, tmp_path: Path) -> None:
        """One root unmeasurable + one healthy (panel of #1806): MBT (1h-old
        print, no print-time book) skips per-root while MET still OPENs and
        the cycle completes — a future refactor promoting the per-root skip
        back to a whole-cycle abort must redden this."""
        real_now = datetime.now(UTC)
        cap = tmp_path / "lob"
        _write_book(cap, "XBTUSD", real_now, bid_usd=59990.00, ask_usd=60000.00)  # NO print book
        _write_trades(
            cap, "XBTUSD", real_now, hourly_prices=[60000.0, 60300.0, 60100.0, 60400.0, 60200.0]
        )
        # ETH book mid 3003.00 vs the 3000.00 RTI → RTI-branch dev = exactly
        # 10.0 bps (the non-zero RTI arithmetic pin, panel of #1809).
        _write_book(cap, "ETHUSD", real_now, bid_usd=3002.00, ask_usd=3004.00)
        _write_trades(
            cap, "ETHUSD", real_now, hourly_prices=[3000.0, 3015.0, 3005.0, 3020.0, 3010.0]
        )
        mbt_expiry = _yyyymmdd(real_now + timedelta(days=90))
        met_expiry = _yyyymmdd(real_now + timedelta(days=91))
        fake_ib = _make_ib(
            {
                "MBT": [(mbt_expiry, 63000.0, 63010.0, 62950.0)],
                "MET": [(met_expiry, 3150.0, 3151.0, 3149.0)],
            }
        )
        brr_get = _brr_http_get(59995.00, real_now - timedelta(hours=1))
        rti_get = _rti_http_get(3000.00, real_now - timedelta(minutes=5))

        async def _get(url: str) -> str:
            return await (rti_get(url) if "ETHUSD_RTI" in url else brr_get(url))

        report = orchestrator.run_once_sync(
            config=DUAL_CONFIG,
            ib=fake_ib,
            http_get=_get,
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=_seed_state_db(),
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )
        assert report["skipped_reason"] is None
        actions = {a["root"]: a for a in report["actions"]}
        assert actions["MBT"]["action"] == "skip"
        assert actions["MBT"]["reason"] == "brr_tracking_unmeasurable"
        assert report["brr_tracking"]["MBT"] == {"measurable": False}
        assert actions["MET"]["action"] == "open"
        # RTI-branch pin: dev from the live quote-matched book vs the
        # real-time index (mid 3003.00 vs 3000.00 → 10.0 bps exactly), offset
        # 0 by construction (same-instant comparison).
        assert report["brr_tracking"]["MET"] == {
            "measurable": True,
            "dev_bps": 10.0,
            "book_offset_s": 0.0,
        }

    def test_live_spot_over_band_but_print_book_in_band_does_not_trip(self, tmp_path: Path) -> None:
        """Regression for OPS #2954 (brr_sanity streak=10).

        Live spot is 3% above the BRR print (exceeds the 2% sanity band).
        Old code compared BRR against the live spot → brr_sanity cycle skip
        (error-class, accrues the dead-man counter).  Fixed code compares BRR
        against the contemporaneous book at print time (within 0.1%) → sanity
        passes, cycle completes (tracking measurable, per-root action is the
        planner's own decision based on carry, not a cycle-level abort).
        """
        real_now = datetime.now(UTC)
        print_ts = real_now - timedelta(hours=5)
        brr_usd = 60000.00
        # contemporaneous book within 0.1% of BRR (60000 ± 25):
        print_bid, print_ask = 59975.00, 60025.00  # mid = 60000.00 → 0 bps dev
        # live spot 3% above BRR — old code trips brr_sanity here:
        live_mid = brr_usd * 1.03  # 61800.00

        cap = tmp_path / "lob"
        _write_book(
            cap,
            "XBTUSD",
            real_now,
            bid_usd=live_mid - 5.0,
            ask_usd=live_mid + 5.0,
            also_at=[print_ts],
            also_prices=[(print_bid, print_ask)],
        )
        _write_trades(
            cap, "XBTUSD", real_now, hourly_prices=[60000.0, 60300.0, 60100.0, 60400.0, 60200.0]
        )
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        fake_ib = _make_ib({"MBT": [(expiry, 63000.0, 63010.0, 62950.0)]})

        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(brr_usd, print_ts),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=_seed_state_db(),
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )
        # The KEY assertion: cycle must NOT be skipped at the cycle level.
        # Old code would have raised _SkipCycle("brr_sanity") here.
        assert report["skipped_reason"] is None, (
            f"cycle should not skip: got {report['skipped_reason']!r}"
        )
        # Tracking gate correctly uses the contemporaneous print-time book:
        tracking = report["brr_tracking"]["MBT"]
        assert tracking["measurable"] is True
        assert tracking["dev_bps"] == pytest.approx(0.0, abs=1.0)
        # The planner's per-root action is its own business (not brr_sanity):
        assert report["actions"][0]["action"] != "skip" or "brr" not in report["actions"][0].get(
            "reason", ""
        )

    def test_no_print_book_and_live_spot_over_band_does_not_trip(self, tmp_path: Path) -> None:
        """Regression for OPS #2954: without a print-time book the sanity check
        is skipped (staleness still runs). Old code compared BRR to live spot
        and tripped brr_sanity; fixed code passes with tracking unmeasurable.
        """
        real_now = datetime.now(UTC)
        brr_usd = 60000.00
        live_mid = brr_usd * 1.04  # 4% above BRR — well outside the 2% band

        cap = tmp_path / "lob"
        # Only a live book — NO book at the print time (print_books=False equivalent)
        _write_book(
            cap,
            "XBTUSD",
            real_now,
            bid_usd=live_mid - 5.0,
            ask_usd=live_mid + 5.0,
        )
        _write_trades(
            cap, "XBTUSD", real_now, hourly_prices=[60000.0, 60300.0, 60100.0, 60400.0, 60200.0]
        )
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        fake_ib = _make_ib({"MBT": [(expiry, 63000.0, 63010.0, 62950.0)]})

        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_brr_http_get(brr_usd, real_now - timedelta(hours=1)),
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=_seed_state_db(),
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )
        # Cycle must NOT be skipped — sanity is bypassed, tracking unmeasurable.
        assert report["skipped_reason"] is None, (
            f"cycle should not skip: got {report['skipped_reason']!r}"
        )
        assert report["actions"][0]["action"] == "skip"
        assert report["actions"][0]["reason"] == "brr_tracking_unmeasurable"
        assert report["brr_tracking"]["MBT"] == {"measurable": False}

    def test_brr_sanity_still_trips_against_contemporaneous_print_book(
        self, tmp_path: Path
    ) -> None:
        """POSITIVE CONTROL (#1939 hardening — the gate keeps its teeth).

        Now that the sanity comparand is the CONTEMPORANEOUS print-time book
        rather than the live mid, a genuinely bad print must still trip
        ``brr_sanity`` — this PR must not have quietly turned the sanity
        check into a no-op for RR-type roots. BRR is 75% off the print-time
        book's own mid (the magnitude of the original Phase-0
        pre-rendered-HTML defect documented in brr.py's module docstring);
        the live mid is deliberately set NEAR the print so a regression that
        silently fell back to comparing against live spot would pass this
        test — only a correctly-wired contemporaneous comparison catches it.
        """
        report = self._run(
            tmp_path,
            datetime.now(UTC),
            print_books=True,
            live_mid_usd=60100.00,  # near the print — would NOT trip on its own
            print_usd=105000.00,  # 75% above the print-time book mid (60000.00)
            print_book=(59995.00, 60005.00),  # mid = 60000.00
        )
        assert report["skipped_reason"] == "brr_sanity"

    def test_no_print_book_couples_sanity_skip_with_tracking_unmeasurable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """COUPLING pin (#1939 hardening — delegated fail-closedness).

        When ``read_book_at`` finds no book at the print time for an RR-type
        root, two things must happen TOGETHER in the same cycle: (1) the
        sanity check is delegated-skipped — ``validate_brr`` is called with
        ``spot_price_cents=None``, never a silent fallback to the live mid —
        and (2) that root's ``brr_tracking`` is recorded ``measurable=False``.
        A future refactor could decouple these (e.g. by reintroducing a
        second, independent ``read_book_at`` call for the tracking block)
        and satisfy one without the other; this test fails either way. The
        live mid is set 4% off the BRR print — well outside the 2% sanity
        band — so if the fallback were ever silently reinstated, the spy
        would observe a non-``None`` ``spot_price_cents`` and/or the cycle
        would skip with ``brr_sanity`` instead of completing.
        """
        spot_args: list[int | None] = []
        real_validate_brr = orchestrator.validate_brr

        def _spy(*args: Any, **kwargs: Any) -> str | None:
            spot_args.append(kwargs.get("spot_price_cents"))
            return real_validate_brr(*args, **kwargs)

        monkeypatch.setattr(orchestrator, "validate_brr", _spy)

        report = self._run(
            tmp_path,
            datetime.now(UTC),
            print_books=False,  # no book at the print time
            live_mid_usd=62400.00,  # 4% above print_usd=60000.00
            print_usd=60000.00,
        )
        # (1) sanity was delegated-skipped, not silently defaulted to live mid.
        assert spot_args == [None]
        # (2) the SAME cycle records the root as tracking-unmeasurable.
        assert report["skipped_reason"] is None
        assert report["brr_tracking"]["MBT"] == {"measurable": False}
        assert report["actions"][0]["reason"] == "brr_tracking_unmeasurable"

    def test_brr_index_never_takes_the_live_spot_branch_even_if_response_looks_rti(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pin (#1939 hardening item c): RR/RTI dispatch (``is_rti``) is
        decided ONLY by the CONFIGURED index id's suffix
        (``_ROOT_TO_BRR_INDEX[root]`` — ``"BRR"`` for MBT), never by
        anything the fetched page says. Feed MBT (a BRR/RR-type root) a page
        that self-declares ``indexType="RTI"`` — a spoofed or malformed
        response — and confirm the orchestrator still takes the RR-type
        branch: it calls ``read_book_at`` for the print-time comparison
        rather than using the live quote-matched ``spot_mid`` directly. If
        routing were ever inferred from response data, a malformed or
        spoofed page could silently defeat the print-time reference this PR
        exists to enforce.
        """
        calls: list[str] = []
        real_read_book_at = orchestrator.read_book_at

        def _spy(capture_dir: Path, symbol: str, **kw: Any) -> Any:
            calls.append(symbol)
            return real_read_book_at(capture_dir, symbol, **kw)

        monkeypatch.setattr(orchestrator, "read_book_at", _spy)

        real_now = datetime.now(UTC)
        print_ts = real_now - timedelta(hours=1)
        cap = tmp_path / "lob"
        _write_book(
            cap,
            "XBTUSD",
            real_now,
            bid_usd=59990.00,
            ask_usd=60000.00,
            also_at=[print_ts],
            also_prices=[(59995.00, 60005.00)],
        )
        _write_trades(
            cap, "XBTUSD", real_now, hourly_prices=[60000.0, 60300.0, 60100.0, 60400.0, 60200.0]
        )
        expiry = _yyyymmdd(real_now + timedelta(days=90))
        fake_ib = _make_ib({"MBT": [(expiry, 63000.0, 63010.0, 62950.0)]})

        # Requested index_id is "BRR" (externalIndexId matches, so
        # parse_brr_next_data does not reject it), but the page's OWN
        # indexType field claims "RTI" — a payload shape that must have zero
        # influence on the orchestrator's RR/RTI dispatch.
        async def _spoofed_get(url: str) -> str:
            payload = {
                "props": {
                    "pageProps": {
                        "externalIndexId": "BRR",
                        "indexType": "RTI",
                        "indexConfig": {
                            "rtis": [
                                {"value": "60000.00", "time": int(print_ts.timestamp() * 1000)}
                            ]
                        },
                    }
                }
            }
            return (
                f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script>'
            )

        report = orchestrator.run_once_sync(
            config=CONFIG,
            ib=fake_ib,
            http_get=_spoofed_get,
            dtb3_bps=435.0,
            capture_dir=cap,
            state_db=_seed_state_db(),
            now=real_now,
            settle_seconds=0.0,
            notifier=FakeNotifier(),
        )
        assert calls == ["XBTUSD"]  # read_book_at WAS called — the RR-type branch ran
        assert report["skipped_reason"] is None
