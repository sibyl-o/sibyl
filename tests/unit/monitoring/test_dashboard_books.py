"""B1 (DB-04, #2520): ONE book set from every dashboard reader.

Before B1 each reader globbed its own filename pattern, so Strategies, Settings, Risk,
/metrics and the LLM tools each showed a different set of books: two weather_v2
SIDECARS counted as books, weather_v2 dropped out of the risk curves, DX/v8c/the copy
trader appeared nowhere, NFL was silently absent, and dead crypto rows read ARMED.

The fixture is gmk's own ``data/`` directory: every state-related name it held when
measured (:data:`GMK_DATA_NAMES`), each written with its real file's top-level shape
(also measured). A fixture that invents names cannot model the bug; this one carries
every sidecar, backup, residual stub, lock and retired book the globs tripped on.
"""

from __future__ import annotations

import ast
import json
import re
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring import books as books_mod
from sibyl.monitoring.books import (
    BOOKS,
    BROKER_PAPER,
    HALT_IPC_NO_EFFECT,
    HALT_NO_EFFECT,
    HALT_READER_DQ,
    HALT_READER_IPC,
    HALT_READER_NONE,
    HALT_WRITTEN_IPC_NO_EFFECT,
    HALT_WRITTEN_NO_EFFECT,
    LEDGER,
    MEASURED,
    NO_CHECKPOINT,
    NOT_BOOK_UNITS,
    OCAML,
    PAPER,
    RETIRED_BOOKS,
    TRACKER,
    book_for_strategy,
    enumerate_books,
)

REPO = Path(__file__).resolve().parents[3]

#: ``ls -1 data | grep -E '^(paper_|equities_value|dx_paper)'`` plus ``ls data/equities_v8c``
#: on gmk, 2026-10-09T19:55:48Z, gmk HEAD d89b15056. Verbatim.
GMK_DATA_NAMES: tuple[str, ...] = (
    "dx_paper_alpaca_butterfly_checkpoint.json.pre-sibyl-dx-20260730T002909Z",
    "dx_paper_alpaca_calendar_spread_checkpoint.json",
    "dx_paper_alpaca_calendar_spread_checkpoint.json.pre-sibyl-dx-20260730T002909Z",
    "dx_paper_alpaca_checkpoint.json",
    "dx_paper_alpaca_checkpoint.json.bak-preflight-recovery",
    "dx_paper_alpaca_checkpoint.json.pre-sibyl-dx-20260730T002909Z",
    "dx_paper_alpaca_collar_checkpoint.json",
    "dx_paper_alpaca_collar_checkpoint.json.pre-sibyl-dx-20260730T002909Z",
    "dx_paper_alpaca_dispersion_checkpoint.json",
    "dx_paper_alpaca_dispersion_checkpoint.json.pre-sibyl-dx-20260730T002909Z",
    "dx_paper_alpaca_earnings_straddle_checkpoint.json",
    "dx_paper_alpaca_earnings_straddle_checkpoint.json.pre-sibyl-dx-20260730T002909Z",
    "dx_paper_alpaca_gamma_scalp_checkpoint.json.pre-sibyl-dx-20260730T002909Z",
    "dx_paper_alpaca_iron_condor_checkpoint.json",
    "dx_paper_alpaca_iron_condor_checkpoint.json.pre-sibyl-dx-20260730T002909Z",
    "dx_paper_alpaca_protective_put_checkpoint.json",
    "dx_paper_alpaca_protective_put_checkpoint.json.pre-sibyl-dx-20260730T002909Z",
    "dx_paper_alpaca_vol_arb_checkpoint.json",
    "dx_paper_alpaca_vol_arb_checkpoint.json.pre-sibyl-dx-20260730T002909Z",
    "dx_paper_alpaca_vrp_harvest_checkpoint.json",
    "dx_paper_alpaca_vrp_harvest_checkpoint.json.pre-sibyl-dx-20260730T002909Z",
    "dx_paper_covered_call_checkpoint.json",
    "dx_paper_covered_call_checkpoint.json.festina-20260730T213317Z",
    "dx_paper_covered_call_checkpoint.json.pre-sibyl-dx",
    "dx_paper_health_seen.json",
    "equities_value_120d_checkpoint.json",
    "equities_value_120d_checkpoint.json.signal_registry.json",
    "equities_value_120d_checkpoint_settled_contracts.json",
    "equities_value_120d_ledger.json",
    "equities_value_120d_ledger.json.lock",
    "equities_value_250d_checkpoint.json",
    "equities_value_250d_checkpoint.json.signal_registry.json",
    "equities_value_250d_checkpoint_settled_contracts.json",
    "equities_value_250d_ledger.json",
    "equities_value_250d_ledger.json.lock",
    "equities_value_30d_checkpoint.json",
    "equities_value_30d_checkpoint.json.signal_registry.json",
    "equities_value_30d_checkpoint_settled_contracts.json",
    "equities_value_30d_ledger.json",
    "equities_value_30d_ledger.json.lock",
    "equities_value_60d_checkpoint.json",
    "equities_value_60d_checkpoint.json.signal_registry.json",
    "equities_value_60d_checkpoint_settled_contracts.json",
    "equities_value_60d_ledger.json",
    "equities_value_60d_ledger.json.lock",
    "equities_value_90d_checkpoint.json",
    "equities_value_90d_checkpoint.json.signal_registry.json",
    "equities_value_90d_checkpoint_settled_contracts.json",
    "equities_value_90d_ledger.json",
    "equities_value_90d_ledger.json.lock",
    "equities_value_ledger.json",
    "equities_value_ledger.json.lock",
    "paper_copy_trader_state.json",
    "paper_crypto_state.json",
    "paper_crypto_state.json.pre-repair.20260711T165309Z",
    "paper_crypto_state_settled_contracts.json",
    "paper_economics_pid",
    "paper_economics_state.json",
    "paper_economics_state.json.bak-mesm26-20260605",
    "paper_economics_state.json.signal_registry.json",
    "paper_economics_state_settled_contracts.json",
    "paper_equities_120d_state.json",
    "paper_equities_250d_state.json",
    "paper_equities_252d_state.json",
    "paper_equities_30d_state.json",
    "paper_equities_60d_state.json",
    "paper_equities_90d_state.json",
    "paper_equities_pid",
    "paper_equities_state.json",
    "paper_equities_trades.jsonl",
    "paper_futures_commodity_state.json",
    "paper_futures_commodity_state.json.pre-mtm-reset.bak",
    "paper_futures_commodity_state.json.pre-shortfix-reset.bak",
    "paper_futures_commodity_state.json.signal_registry.json",
    "paper_futures_commodity_state_settled_contracts.json",
    "paper_futures_pid",
    "paper_futures_state.json",
    "paper_futures_state.json.bak-mesm26-20260605",
    "paper_futures_state.json.pre-mtm-reset.bak",
    "paper_futures_state.json.pre-shortfix-reset.bak",
    "paper_futures_state.json.signal_registry.json",
    "paper_futures_state_settled_contracts.json",
    "paper_harvester_state.json",
    "paper_killswitch_reset_inflight.json.lock",
    "paper_mlb_pid",
    "paper_mlb_state.json",
    "paper_mlb_state.json.bak-mesm26-20260605",
    "paper_mlb_state.json.signal_registry.json",
    "paper_mlb_state_settled_contracts.json",
    "paper_mm_economics_state.json",
    "paper_nhl_pid",
    "paper_nhl_state.json",
    "paper_nhl_state.json.bak-mesm26-20260605",
    "paper_nhl_state.json.signal_registry.json",
    "paper_nhl_state_settled_contracts.json",
    "paper_state_pid",
    "paper_state_weather_v2.json",
    "paper_state_weather_v2.json.bak-wx-cleanup-20260701",
    "paper_state_weather_v2.json.signal_registry.json",
    "paper_state_weather_v2_settled_contracts.json",
    "paper_state_weather_v2_settled_contracts.json.bak-wx-cleanup-20260701",
    "paper_vrp_pid",
    "paper_vrp_state.json",
    "paper_watchdog_status.json",
    "paper_weather_ensemble_state.json",
    "paper_weather_ensemble_state.json.bak-2026-06-05",
    "paper_weather_ensemble_state.json.signal_registry.json",
    "paper_weather_ensemble_state_settled_contracts.json",
    "paper_weather_pid",
    "equities_v8c/paper_state.json",
    "equities_v8c/paper_state.json.signal_registry.json",
    "equities_v8c/paper_state_pid",
    "equities_v8c/paper_state_settled_contracts.json",
)

#: The book keys each reader must show. Everything below is DERIVED from the book
#: table, never typed twice.
ALL = [b.key for b in enumerate_books()]
STATEFUL = [b.key for b in enumerate_books() if b.state_file is not None]
PAPER_STATEFUL = [b.key for b in enumerate_books(venues=(PAPER,)) if b.state_file is not None]
#: Measured on gmk (2026-10-09T19:57:06Z): these writers keep no equity history (the
#: copy trader's state has no pnl_history; the DX checkpoint's pnl_tracker_state has
#: none), so the risk page lists them as absent with that reason.
NO_HISTORY = {"copy_trader", "dx"}

NOW = datetime.now(UTC)


def _history(base: int, key: str = "ts") -> list[dict[str, Any]]:
    """Six in-window samples with one dip (so a downside exists and Sortino is defined)."""
    steps = (0, 1_000, 500, 1_500, 1_200, 2_000)
    return [
        {key: (NOW - timedelta(hours=6 - i)).isoformat(), "equity_cents": base + step}
        for i, step in enumerate(steps)
    ]


def _tracker() -> dict[str, Any]:
    """A PnLTracker checkpoint (the economics/futures/sports/weather/v8c shape)."""
    return {
        "cash_cents": 1_000_000,
        "cumulative_fees_cents": 0,
        "day_start_equity_cents": 1_000_000,
        "drawdown": {},
        "initial_equity_cents": 1_000_000,
        "kill_switch": {"triggered": False},
        "pnl_history": _history(1_000_000),
        "positions": {"KX-A": {"quantity": 5, "fills_fifo": [[40, 5]]}},
        "realized_pnl_cents": 0,
        "start_time": "2026-09-01T00:00:00+00:00",
        "tracked_orders": {},
        "trade_count": 4,
        "unrealized_pnl_cents": 0,
        "winning_trades": 2,
    }


def _copy_trader(*, cut_out: bool = False) -> dict[str, Any]:
    """The copy trader's own state (copy_cli.py writes it): NO pnl_history (measured),
    positions as {token: shares} with no price, and its executor's DAILY-LOSS CUTOUT
    top-level (``kill_switch_active``; its RiskManager latch is never checkpointed)."""
    return {
        "closed_trades": 3,
        "initial_equity_cents": 500_000,
        "kill_switch_active": cut_out,
        "positions": {"0xa1b2": 120, "0xc3d4": 40},
        "realized_pnl_cents": 1_200,
        "start_time": "2026-09-01T00:00:00+00:00",
        "trade_count": 3,
        "unrealized_pnl_cents": 0,
        "winning_trades": 2,
    }


def _mirror() -> dict[str, Any]:
    """The Alpaca paper account's snapshot: its history rows carry ``timestamp``."""
    return {
        "cash_cents": 2_000_000,
        "closing_trades": 1,
        "equity_cents": 10_100_000,
        "initial_equity_cents": 10_000_000,
        "kill_switch": {"triggered": False},
        "last_rebalance": "2026-10-08",
        "pnl_history": _history(10_000_000, key="timestamp"),
        "positions": {
            "SPY": {
                "quantity": 10,
                "avg_entry_price": "500.0",
                "market_value_cents": 510_000,
                "unrealized_pl_cents": 10_000,
                "side": "long",
            }
        },
        "realized_pnl_cents": 0,
        "start_time": "2026-06-01T00:00:00+00:00",
        "trade_count": 5,
        "unrealized_pnl_cents": 10_000,
        "winning_trades": 1,
    }


def _ledger(horizon: int) -> dict[str, Any]:
    return {
        "cash": 1_000.0,
        "cycle_seq": 6,
        "holdings": {"AAPL": {"shares": 10.0, "entry_price": 150.0, "entry_date": "2026-09-01"}},
        "max_holding_days": horizon,
        "model_dir": "models/equities_v7",
        "nav_history": [
            {
                "date": (NOW - timedelta(days=6 - i)).date().isoformat(),
                "ts": (NOW - timedelta(days=6 - i)).isoformat(),
                "nav": 25_000.0 + 10.0 * i,
                "cash": 1_000.0,
                "n_holdings": 1,
            }
            for i in range(6)
        ],
        "realized_cents": 0,
    }


def _load_script(name: str) -> Any:
    import importlib.util

    path = REPO / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_b1_{name}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _drive_mm(fills: dict[str, list[tuple[str, int, int]]]) -> dict[str, Any]:
    """The econ market maker's state after its WRITER's own fill arithmetic
    (``PaperMMTrader._process_fills``), never a hand-written position (fold-2 MUST 1).
    ``fills`` maps a ticker to its (side, price, qty) fills, in order."""
    import asyncio

    mm = _load_script("paper_mm_kalshi")
    trader = object.__new__(mm.PaperMMTrader)  # skip __init__ (needs clients)
    trader._state = {
        "positions": {}, "realized_pnl_cents": 0, "winning_trades": 0, "trade_count": 0,
        "total_fills": 0, "bid_fills": 0, "ask_fills": 0,
    }  # fmt: skip

    class _Inventory:
        async def on_fill(self, *_a: Any) -> None:
            return None

    trader._mm = _Inventory()
    trader._shadow_ledger_realized = lambda *_a, **_k: None
    for ticker, rows in fills.items():
        batch = [
            {"side": side, "price": price, "qty": qty, "type": "t"} for side, price, qty in rows
        ]
        asyncio.run(trader._process_fills(ticker, batch))
    return trader._state


def _mm() -> dict[str, Any]:
    """The econ market maker's state (scripts/paper_mm_kalshi.py): its own keys
    (measured on gmk), with positions and fill counters DRIVEN through the writer: a
    fresh 10-lot long, and a book flattened by a sell (so it has sold once)."""
    driven = _drive_mm(
        {"KXCPI-26OCT-T3.0": [("yes", 40, 10)], "KXCPI-26OCT-T3.1": [("yes", 40, 5), ("no", 55, 5)]}
    )
    return {
        "cash_cents": 99_600, "closing_trades": 0,
        "day_start_equity_cents": 100_000, "domain": "economics", "drawdown": {},
        "equity_cents": 100_000, "fill_log": [], "initial_equity_cents": 100_000,
        "kill_switch": {"active": False, "triggered": False},
        "last_scan_time": NOW.isoformat(), "open_positions": 1,
        "pnl_history": _history(100_000),
        "quote_log": [], "quotes_generated": 30, "scan_count": 9,
        "spread_captured_cents": 4, "start_time": "2026-09-01T00:00:00+00:00",
        "total_pnl_cents": 0, "total_pnl_pct": 0.0, "unrealized_pnl_cents": 0,
        **driven,
    }  # fmt: skip


def _vrp() -> dict[str, Any]:
    """The VRP book's state (scripts/paper_vrp.py): its own keys (measured on gmk; no
    cash or equity field) and its positions' real fields."""
    return {
        "drawdown": {"max_drawdown_pct": 0.0}, "errors": 0, "initial_equity_cents": 1_000_000,
        "kill_switch": {"active": False}, "last_realized_vol": 12.0, "last_scan_time": NOW.isoformat(),
        "last_vix": 18.0, "last_vrp": 6.0, "pnl_history": _history(1_000_000),
        "positions": {
            "KXINXD-26OCT31": {
                "ticker": "KXINXD-26OCT31", "side": "yes", "quantity": 3, "avg_price": 150,
                "entry_time": NOW.isoformat(), "fills_fifo": [[150, 3]],
                "model_prob_at_entry": 0.6, "vix_at_entry": 18.0, "realized_vol_at_entry": 12.0,
                "vrp_at_entry": 6.0, "signal_type": "vrp", "settlement_date": "2026-10-31",
            }
        },
        "realized_pnl_cents": 0, "scan_count": 5, "settled_positions": [],
        "signals_generated": 2, "start_time": "2026-09-01T00:00:00+00:00", "trade_count": 1,
        "trade_log": [], "unrealized_pnl_cents": 0, "vrp_snapshots": [], "winning_trades": 0,
    }  # fmt: skip


def _ocaml() -> dict[str, Any]:
    """The OCaml DX checkpoint (ocaml/lib/trading/checkpoint.ml): its pnl_tracker_state
    is the tracker's snapshot (session realized/unrealized, total_fills, last/peak/trough
    equity: NO initial equity, NO lifetime realized, NO pnl_history), its kill switch
    says ``killed``, and a position is {instrument = [kind, spec], quantity,
    avg_price_cents (per unit), unrealized_pnl_cents}; an option's spec carries its
    multiplier."""
    return {
        "available_cents": 960_000,
        "cycle_count": 50,
        "greeks_snapshot": {},
        "kill_switch_state": {"killed": False, "reason": None, "peak_equity_cents": 1_010_000},
        "order_tracker_state": {},
        "pnl_tracker_state": {
            "session_realized_cents": 1_500,
            "session_unrealized_cents": -300,
            "total_fills": 4,
            "last_equity_cents": 1_010_000,
            "peak_equity_cents": 1_012_000,
            "trough_equity_cents": 990_000,
        },  # fmt: skip
        "positions": [
            {
                "instrument": [
                    "Option",
                    {
                        "underlying": "SPY",
                        "strike_cents": 50_000,
                        "option_type": ["Put"],
                        "style": ["American"],
                        "expiry": "2026-11-20",
                        "multiplier": 100,
                        "exchange": ["Alpaca"],
                    },
                ],  # fmt: skip
                "quantity": -1,
                "avg_price_cents": 250,
                "unrealized_pnl_cents": -300,
            }
        ],
        "saved_at": NOW.isoformat(),
        "slippage_state": {},
        "total_equity_cents": 1_010_000,
        "total_orders": 2,
    }


def _content(name: str) -> str:
    """One gmk file's content, by what the file is."""
    base = name.split(".json")[0] + ".json" if ".json" in name else name
    if name.endswith("_pid"):
        return "4242"
    if name.endswith(".lock"):
        return ""
    if ".signal_registry" in name:
        return json.dumps({"KXHIGHCHI-26OCT09-B71.5": {"signal_id": "s1"}})
    if "_settled_contracts" in name:
        return json.dumps({"settled": ["KXHIGHCHI-26OCT01-B69.5"]})
    if re.fullmatch(r"paper_equities_\d+d_state\.json", name):
        return json.dumps(
            {"max_holding_days": 30, "realized_pnl_cents": 249, "source": "equities_value_residual",
             "ts": NOW.isoformat()}
        )  # fmt: skip
    if base.startswith("equities_value_") and base.endswith("ledger.json"):
        m = re.search(r"_(\d+)d_", base)
        return json.dumps(_ledger(int(m.group(1)) if m else 252))
    if base.startswith("dx_paper_"):
        return json.dumps(_ocaml())
    if base == "paper_copy_trader_state.json":
        return json.dumps(_copy_trader())
    if base == "paper_mm_economics_state.json":
        return json.dumps(_mm())
    if base == "paper_vrp_state.json":
        return json.dumps(_vrp())
    if base == "paper_equities_state.json":
        return json.dumps(_mirror())
    # Every other name (each book's checkpoint, its backups, the retired books, the
    # vestigial equities checkpoints) is a PnLTracker checkpoint, with FRESH history:
    # a retired or backup file that a glob picks up looks exactly like a live book.
    return json.dumps(_tracker())


def _build(root: Path) -> Path:
    data = root / "data"
    for name in GMK_DATA_NAMES:
        path = data / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_content(name))
    for sub in ("audit", "kill_switches", "recommendations"):
        (data / sub).mkdir(exist_ok=True)
    (root / "models").mkdir(exist_ok=True)
    (root / "research" / "categories").mkdir(parents=True, exist_ok=True)
    # The traders' committed units: dq_halt_mode reads each one's cascade from them.
    (root / "deploy").symlink_to(REPO / "deploy")
    return root


#: Every committed trader unit's WorkingDirectory: gmk's deploy checkout. A test over the
#: committed units stands its tmp root in for it through the ``books._checkout_dir``
#: seam (B1 fold-6: the path is never a literal in src/).
GMK_CHECKOUT = "/home/sibyl/sibyl"


def _dq_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, link_deploy: bool = True) -> Path:
    """A project root standing in for gmk's checkout, whose /etc/sibyl stand-in holds
    the units' env file, with no user config: the cascade dq_halt_mode resolves
    (books._trader_config_sources)."""
    from sibyl.config import loader

    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "env").write_text("FOO=1\n")
    monkeypatch.setattr(books_mod, "ETC_SIBYL", etc)
    monkeypatch.setattr(books_mod, "_checkout_dir", lambda _root: GMK_CHECKOUT)
    monkeypatch.setattr(loader, "_USER_CONFIG", tmp_path / "no_user_config.toml")
    if link_deploy:
        (tmp_path / "deploy").symlink_to(REPO / "deploy")
    return etc


@pytest.fixture()
def gmk_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # The tree stands in for gmk's checkout, the one every committed unit names (fold-6).
    monkeypatch.setattr(books_mod, "_checkout_dir", lambda _root: GMK_CHECKOUT)
    return _build(tmp_path)


@pytest.fixture()
def reader(gmk_root: Path):
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    return DashboardDataReader(gmk_root, ipc_dir=gmk_root / "ipc", cache_ttl_s=0.0)


@pytest.fixture()
def client(gmk_root: Path, monkeypatch: pytest.MonkeyPatch):
    return _make_client(gmk_root, monkeypatch)


def _make_client(gmk_root: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(gmk_root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)
    from sibyl.db import SibylDatabase

    def _no_pg(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("unit isolation: PG disabled")

    monkeypatch.setattr(SibylDatabase, "get_connection", _no_pg)
    monkeypatch.setattr(SibylDatabase, "transaction", _no_pg)
    from sibyl.monitoring.auth import reload_keys

    reload_keys()
    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import (
        _reset_halt_rate_limit,
        _reset_nav_cache,
        _reset_risk_series_cache,
        reset_event_bus,
    )

    reset_event_bus()
    _reset_halt_rate_limit()
    _reset_risk_series_cache()
    _reset_nav_cache()
    return TestClient(create_app(gmk_root))


def _label_sets(body: str, family: str) -> list[dict[str, str]]:
    """Every sample's label set for a Prometheus family."""
    out = []
    for inner in re.findall(rf"^{family}\{{([^}}]*)\}} ", body, re.M):
        out.append(dict(re.findall(r'(\w+)="([^"]*)"', inner)))
    return out


def _labels(body: str, family: str, label: str) -> set[str]:
    return {d[label] for d in _label_sets(body, family) if label in d}


# ---------------------------------------------------------------------------
# One book set, every reader
# ---------------------------------------------------------------------------


class TestOneBookSet:
    def test_the_fixture_carries_every_hazard_the_globs_tripped_on(self, gmk_root: Path):
        """CONTROL (passes on the old code): the old globs, over this fixture, see a
        DIFFERENT set: the sidecars as books, the retired books, and no copy trader,
        v8c or DX. Without this the set assertions below could pass vacuously."""
        data = gmk_root / "data"
        old_versioned = {p.name for p in data.glob("paper_state_*.json")}
        assert "paper_state_weather_v2.json.signal_registry.json" in old_versioned
        assert "paper_state_weather_v2_settled_contracts.json" in old_versioned
        old_risk = {p.name for p in data.glob("paper_*_state.json")}
        assert {"paper_crypto_state.json", "paper_harvester_state.json"} <= old_risk
        assert "paper_state_weather_v2.json" not in old_risk
        assert not (gmk_root / "ocaml" / "data" / "dx_edge_harvest_checkpoint.json").exists()
        assert (data / "equities_v8c" / "paper_state.json").is_file()

    def test_read_paper_states_is_the_book_table(self, reader: Any):
        assert [s["book"] for s in reader.read_paper_states()] == PAPER_STATEFUL
        both = reader.read_paper_states(venues=(PAPER, BROKER_PAPER))
        assert [s["book"] for s in both] == STATEFUL
        # Each row is read from its OWN declared file (never a sidecar, a backup or a
        # residual stub beside it), and no retired book is read.
        declared = {
            b.key: Path(b.state_file).relative_to("data").as_posix() for b in BOOKS if b.state_file
        }
        assert {s["book"]: s["file"] for s in both} == {k: declared[k] for k in STATEFUL}
        assert not {s["book"] for s in both} & {b.key for b in RETIRED_BOOKS}

    def test_every_reader_shows_one_book_set(self, client: Any, gmk_root: Path):
        # /api/strategies (Strategies + Settings): every live book, NFL included.
        strategies = client.get("/api/strategies").json()
        book_rows = [r for r in strategies["strategies"] if r.get("source") == "paper_book"]
        assert sorted(r["domain"] for r in book_rows) == sorted(ALL)
        assert {r["strategy"] for r in strategies["strategies"]} == {f"paper_{k}" for k in ALL}

        # /api/portal/risk/series (Risk): plotted or absent-with-reason, never dropped.
        series = client.get("/api/portal/risk/series?days=30").json()
        plotted = {s["strategy"] for s in series["strategies"]}
        absent = {a["strategy"]: a["reason"] for a in series["absent"]}
        assert sorted(plotted | set(absent)) == sorted(ALL)
        assert not plotted & set(absent)
        assert absent == {
            "nfl": NO_CHECKPOINT,
            **{k: "no samples in the 30d window" for k in NO_HISTORY},
        }

        # /metrics: one series per book with state, on every per-book family; the
        # ``domain`` label stays the REAL domain, the book key rides in ``book``.
        body = client.get("/metrics").text
        assert _labels(body, "sibyl_heartbeat_age_seconds", "book") - {""} == set(STATEFUL)
        assert _labels(body, "sibyl_account_nav_usd", "book") == set(STATEFUL)
        assert _labels(body, "sibyl_open_positions_count", "book") == set(STATEFUL)

        # The LLM tools (Slack /ask): every live book.
        from sibyl.monitoring import llm_tools

        assert [r["name"] for r in llm_tools.list_active_strategies()] == ALL

        # The paper pages (simulated books only): Live/Paper-trading rows, nav count.
        trading = client.get("/api/trading").json()
        assert [r["book"] for r in trading] == PAPER_STATEFUL
        rows = client.get("/api/portal/paper_trading").json()["rows"]
        labels = {b.key: b.label for b in BOOKS}
        assert sorted(r["book"] for r in rows) == sorted(labels[k] for k in PAPER_STATEFUL)

    def test_no_reader_shows_a_retired_book_as_live(self, client: Any):
        retired = {b.key for b in RETIRED_BOOKS}
        strategies = client.get("/api/strategies").json()
        live = {r["domain"] for r in strategies["strategies"]}
        assert not live & retired
        listed = {r["domain"]: r for r in strategies["retired"]}
        assert retired <= set(listed)
        assert all(r["state"] == "RETIRED" and r["halted"] is False for r in listed.values())
        series = client.get("/api/portal/risk/series").json()
        assert not {s["strategy"] for s in series["strategies"]} & retired
        body = client.get("/metrics").text
        assert not _labels(body, "sibyl_account_nav_usd", "domain") & retired

    def test_nfl_is_a_book_with_no_checkpoint_never_absent(self, client: Any):
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        nfl = rows["paper_nfl"]
        assert nfl["state"] == NO_CHECKPOINT
        assert nfl["n_filled"] is None and nfl["total_realized_cents"] is None
        assert nfl["halt_note"] == HALT_NO_EFFECT

    def test_the_alpaca_account_is_risk_never_a_paper_book(self, client: Any):
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        assert rows["paper_equities"]["venue"] == BROKER_PAPER
        series = client.get("/api/portal/risk/series").json()
        by_key = {s["strategy"]: s for s in series["strategies"]}
        assert by_key["equities"]["venue"] == BROKER_PAPER
        by_venue = series["summary"]["total_equity_cents_by_venue"]
        assert by_venue[BROKER_PAPER] == by_key["equities"]["equity_cents"]
        assert sum(by_venue.values()) == series["summary"]["total_equity_cents"]

    def test_the_broker_paper_books_are_the_alpaca_accounts(self, reader: Any):
        assert [b.key for b in BOOKS if b.venue == BROKER_PAPER] == ["equities", "dx"]
        # Neither enters the simulated set (paper NAV, the "N paper books" count).
        assert not {"equities", "dx"} & {s["book"] for s in reader.read_paper_states()}

    def test_v8c_is_labelled_challenger(self, client: Any):
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        assert rows["paper_equities_v8c"]["challenger"] is True
        assert [k for k, r in rows.items() if r.get("challenger")] == ["paper_equities_v8c"]


# ---------------------------------------------------------------------------
# The table against the configs and units that write the books
# ---------------------------------------------------------------------------

#: The units whose config lives under /etc/sibyl (not in the repo): the config path
#: each unit's ExecStart names and the state file that config sets, measured on gmk at
#: books.MEASURED. A later change on gmk reads as history; re-measure, then edit both.
ETC_SIBYL_MEASURED: dict[str, tuple[str, str | None]] = {
    "nfl": ("/etc/sibyl/paper_nfl.toml", None),  # checkpoint_path ''
    "weather_v2": ("/etc/sibyl/paper_weather.toml", "data/paper_state_weather_v2.json"),
    "weather_ensemble": (
        "/etc/sibyl/paper_weather_ensemble.toml",
        "data/paper_weather_ensemble_state.json",
    ),
    "vrp": ("/etc/sibyl/paper_vrp.toml", "data/paper_vrp_state.json"),
    # checkpoint_path ''; copy_cli writes /opt/sibyl/shared/state/..., which resolves
    # to /home/sibyl/sibyl/data on gmk (readlink -f, 2026-10-09T19:55:17Z).
    "copy_trader": ("/etc/sibyl/paper_copy_trader.toml", "data/paper_copy_trader_state.json"),
    "equities_v8c": ("/etc/sibyl/paper_equities_v8c.toml", "data/equities_v8c/paper_state.json"),
}
#: The scope each unit RUNS in on gmk (several have a twin in the other scope).
UNIT_SCOPE: dict[str, str] = {
    "sibyl-equities-paper": "systemd",
    "sibyl-paper-econ-mm": "systemd",
    "sibyl-paper-vrp": "systemd",
    "sibyl-equities-v8c-paper": "systemd",
    "sibyl-equities-snapshot": "systemd",
}


def _exec_start(unit: str) -> str:
    scope = UNIT_SCOPE.get(unit, "systemd-user")
    text = (REPO / "deploy" / scope / f"{unit}.service").read_text()
    joined = re.sub(r"\\\n\s*", " ", text)
    lines = [ln for ln in joined.splitlines() if ln.startswith("ExecStart=")]
    assert len(lines) == 1, f"{unit}: one ExecStart"
    return lines[0]


class TestTheTableAgainstReality:
    def test_measured_stamp(self):
        assert MEASURED == "2026-10-09T19:19Z, gmk HEAD d89b15056"
        # the plan said 16; measured 20; 18 since mlb and nhl retired (2026-11-28)
        assert len(BOOKS) == 18

    @pytest.mark.parametrize("book", [b for b in BOOKS], ids=lambda b: b.key)
    def test_each_unit_runs_the_config_the_table_names(self, book: Any):
        start = _exec_start(book.unit)
        if book.config is not None:
            assert f" {book.config}" in start or f"={book.config}" in start, start

    @pytest.mark.parametrize(
        "book",
        [b for b in BOOKS if b.config and b.config.startswith("configs/")],
        ids=lambda b: b.key,
    )
    def test_a_repo_config_writes_the_state_file_the_table_names(self, book: Any):
        cfg = tomllib.loads((REPO / book.config).read_text())
        if book.parser == LEDGER:
            ev = cfg["strategy"]["equities_value"]
            assert ev["state_path"] == book.state_file
            assert book.key == f"equities_{ev['max_holding_days']}d"
        elif book.parser == OCAML:
            assert cfg["general"]["checkpoint_path"] == book.state_file
        else:
            assert book.parser == TRACKER
            assert cfg["trader"]["checkpoint_path"] == book.state_file

    def test_the_etc_sibyl_rows_are_the_measured_ones(self):
        rows = {
            b.key: (b.config, b.state_file) for b in BOOKS if (b.config or "").startswith("/etc/")
        }
        assert rows == ETC_SIBYL_MEASURED

    def test_the_watchdog_agrees_on_which_books_are_retired(self):
        """scripts/paper_daemon_watchdog.py declares retired units with a reason; a
        unit it retires is never a live book here, and its books are retired."""
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "_wd_b1", REPO / "scripts" / "paper_daemon_watchdog.py"
        )
        assert spec is not None and spec.loader is not None
        wd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wd)
        retired_units = set(wd.RETIRED_UNITS)
        assert "sibyl-paper-crypto" in retired_units
        assert not {b.unit for b in BOOKS} & retired_units
        assert {b.key for b in RETIRED_BOOKS if b.unit in retired_units} == {
            "crypto",
            "mlb",
            "nhl",
        }

    def test_the_script_books_write_the_files_the_table_names(self):
        mm = (REPO / "scripts" / "paper_mm_kalshi.py").read_text()
        assert 'checkpoint_path = f"data/paper_mm_{domain}_state.json"' in mm
        assert "--domain economics" in _exec_start("sibyl-paper-econ-mm")
        mirror = (REPO / "scripts" / "paper_equities.py").read_text()
        assert 'STATE_FILE = PROJECT_ROOT / "data" / "paper_equities_state.json"' in mirror
        assert "scripts/paper_equities.py" in _exec_start("sibyl-equities-snapshot")
        copy = (REPO / "src" / "sibyl" / "cli" / "copy_cli.py").read_text()
        assert 'Path("/opt/sibyl/shared/state") / "paper_copy_trader_state.json"' in copy


# ---------------------------------------------------------------------------
# Halt: the button's honest label, the route's honest answer, and the tripwire
# ---------------------------------------------------------------------------

#: Every src file that reads a strategy halt file (strategy_kill_switch.is_halted, or a
#: glob of its data/kill_switches directory), and what it does with it. ``acts`` names
#: the strategy keys it stops; ``display`` only shows the state. A new reader fails the
#: tripwire until it is classified here AND every book it acts on has its halt_reader
#: updated in books.BOOKS.
STRATEGY_HALT_READERS: dict[str, tuple[str, ...]] = {
    # Writes tournament-variant halts and reads them only to avoid writing one twice;
    # no tournament trader reads them (a finding of its own, outside B1).
    "scripts/tournament_rank.py": ("dedupe",),
    # Lists data/kill_switches/ to dispatch a diagnosis (Path("data/kill_switches"));
    # DORMANT: no deploy unit runs it (fold-2 MUST 7).
    "scripts/killswitch_event_dispatch.py": ("dormant",),
    # Seeds a fixture tree (data/kill_switches/*.halted); reads nothing.
    "scripts/trace_worklist.py": ("tooling",),
    "src/sibyl/cli/festina_cli.py": ("acts", "festina"),
    "src/sibyl/trading/basis/orchestrator.py": ("acts", "basis_harvest"),
    "src/sibyl/trading/put_write_orchestrator.py": ("acts", "put_write"),
    "src/sibyl/trading/funding_orchestrator.py": ("acts", "funding_harvest"),
    "src/sibyl/cli/kill_switch_cli.py": ("display",),
    "src/sibyl/monitoring/decision_support.py": ("display",),
    "src/sibyl/monitoring/llm_tools.py": ("display",),
    "src/sibyl/monitoring/metrics.py": ("display",),
    "src/sibyl/monitoring/ops_dashboard.py": ("display",),
    "src/sibyl/monitoring/portal_routes.py": ("display",),
    "src/sibyl/supervisor/analyst.py": ("display",),
}
#: Every reader of the IPC halt.json (the ChatOps /halt path), Python and OCaml
#: (ocaml/lib and ocaml/bin, the definition in bridge.ml excluded; the OCaml tests read
#: it too).
IPC_HALT_READERS = {"ocaml/lib/trading/trader.ml"}

#: The strategy-halt read functions, however they are imported.
_HALT_READ_FNS = {"is_halted", "_halt_path", "_halt_dir"}
#: A string constant that names the halt directory as a PATH SEGMENT
#: ("data/kill_switches", "kill_switches", ".../kill_switches/x.halted"), never a key
#: that merely contains the word ("kill_switches_tripped").
_HALT_DIR_LITERAL = re.compile(r"(^|/)kill_switches(/|$)")


def _docstring_nodes(tree: ast.AST) -> set[int]:
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                out.add(id(body[0].value))
    return out


def _dotted(node: ast.AST) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _strategy_halt_readers() -> set[str]:
    """Every src/ or scripts/ file that READS a strategy halt file: a call to
    ``is_halted`` / ``_halt_path`` / ``_halt_dir`` through ANY import form
    (``from ... import is_halted as x``, ``import ...strategy_kill_switch as k`` then
    ``k.is_halted``, ``from sibyl.monitoring import strategy_kill_switch as sks``), a
    ``getattr`` on such a module alias, or ANY string constant (an AST node, never a
    docstring) naming the ``kill_switches`` directory as a path segment, which is how
    ``Path("data/kill_switches")`` was missed (fold-2 MUST 7)."""
    found: set[str] = set()
    files = sorted((REPO / "src" / "sibyl").rglob("*.py")) + sorted(
        (REPO / "scripts").rglob("*.py")
    )
    for path in files:
        rel = path.relative_to(REPO).as_posix()
        if rel == "src/sibyl/monitoring/strategy_kill_switch.py":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if "strategy_kill_switch" not in text and "kill_switches" not in text:
            continue
        tree = ast.parse(text)
        modules: set[str] = set()
        functions: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.endswith("strategy_kill_switch"):
                        modules.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.endswith("strategy_kill_switch"):
                    functions |= {
                        a.asname or a.name for a in node.names if a.name in _HALT_READ_FNS
                    }
                elif node.module.endswith("monitoring"):
                    modules |= {
                        a.asname or a.name for a in node.names if a.name == "strategy_kill_switch"
                    }
        docstrings = _docstring_nodes(tree)
        reads = False
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings
                and _HALT_DIR_LITERAL.search(node.value)
            ):
                reads = True
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            if isinstance(f, ast.Name) and f.id in functions:
                reads = True
            elif isinstance(f, ast.Attribute) and f.attr in _HALT_READ_FNS:
                if _dotted(f.value) in modules:
                    reads = True
            elif isinstance(f, ast.Name) and f.id == "getattr" and node.args:
                if _dotted(node.args[0]) in modules:
                    reads = True
        if reads:
            found.add(rel)
    return found


class TestHalt:
    def test_tripwire_every_strategy_halt_reader_is_classified(self):
        assert _strategy_halt_readers() == set(STRATEGY_HALT_READERS), (
            "a strategy halt reader appeared or went: classify it here and update "
            "books.BOOKS halt_reader for every book it acts on"
        )

    def test_the_tripwire_sees_every_import_form(self, tmp_path: Path, monkeypatch):
        """CONTROL for the scanner itself: each import form is caught, a writer-only
        file is not."""
        forms = {
            "a.py": "from sibyl.monitoring.strategy_kill_switch import is_halted as q\nq('x')\n",
            "b.py": "import sibyl.monitoring.strategy_kill_switch as k\nk.is_halted('x')\n",
            "c.py": "from sibyl.monitoring import strategy_kill_switch as sks\nsks._halt_path('x').exists()\n",
            "d.py": "from sibyl.monitoring.strategy_kill_switch import halt_file\nhalt_file('x', 'r')\n",
        }  # fmt: skip
        (tmp_path / "src" / "sibyl").mkdir(parents=True)
        (tmp_path / "scripts").mkdir()
        for name, body in forms.items():
            (tmp_path / "scripts" / name).write_text(body)
        monkeypatch.setattr(sys.modules[__name__], "REPO", tmp_path)
        assert _strategy_halt_readers() == {"scripts/a.py", "scripts/b.py", "scripts/c.py"}

    def test_the_tripwire_sees_literal_paths_and_getattr(self, tmp_path: Path, monkeypatch):
        """CONTROL per fold-2 pattern: a literal path segment (``Path("data/
        kill_switches")``, the form the round-1 scanner missed) and a ``getattr`` on a
        module alias are readers; a docstring mention and a key that only contains the
        word are not."""
        forms = {
            "e.py": 'from pathlib import Path\nD = Path("data/kill_switches")\n',
            "f.py": 'from pathlib import Path\nD = Path("data") / "kill_switches"\n',
            "g.py": 'import sibyl.monitoring.strategy_kill_switch as k\ngetattr(k, "is_halted")("x")\n',
            "h.py": '"""Reads nothing from data/kill_switches/x.halted."""\nx = 1\n',
            "i.py": 'x = {"kill_switches_tripped": 1}\n',
        }  # fmt: skip
        (tmp_path / "src" / "sibyl").mkdir(parents=True)
        (tmp_path / "scripts").mkdir()
        for name, body in forms.items():
            (tmp_path / "scripts" / name).write_text(body)
        monkeypatch.setattr(sys.modules[__name__], "REPO", tmp_path)
        assert _strategy_halt_readers() == {"scripts/e.py", "scripts/f.py", "scripts/g.py"}

    def test_tripwire_every_ipc_halt_reader_is_classified(self):
        found = {
            p.relative_to(REPO).as_posix()
            for top in ("lib", "bin")
            for p in (REPO / "ocaml" / top).rglob("*.ml")
            if "/_build/" not in p.as_posix()
            and p.name != "bridge.ml"  # the definition
            and re.search(r"\bread_halt\b", p.read_text(encoding="utf-8", errors="replace"))
        }
        for top in ("src", "scripts"):
            for p in (REPO / top).rglob("*.py"):
                if p.relative_to(REPO).as_posix() == "src/sibyl/ipc/bridge.py":
                    continue
                tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
                if any(
                    isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "read_halt"
                    for n in ast.walk(tree)
                ):
                    found.add(p.relative_to(REPO).as_posix())
        assert found == IPC_HALT_READERS

    def test_converse_every_book_writing_unit_is_a_book_or_declared(self):
        """Every deploy unit that runs a book writer is a book's unit, one of its
        trader units, a retired book's unit, or declared in books.NOT_BOOK_UNITS with
        its reason; and every declared one still exists."""
        writer = re.compile(
            r"/bin/sibyl run\b|/bin/sibyl copy run\b|main\.exe\s+paper-|scripts/paper_\w+\.py"
        )
        units = set()
        for path in (REPO / "deploy").rglob("sibyl-*.service"):
            text = re.sub(r"\\\n\s*", " ", path.read_text())
            if any(writer.search(ln) for ln in text.splitlines() if ln.startswith("ExecStart=")):
                units.add(path.stem)
        known = (
            {b.unit for b in BOOKS}
            | {u for b in BOOKS for u in b.trader_units}
            | {b.unit for b in RETIRED_BOOKS}
        )
        assert units - known - set(NOT_BOOK_UNITS) == set()
        assert set(NOT_BOOK_UNITS) <= units, set(NOT_BOOK_UNITS) - units

    def test_no_reader_acts_on_a_book(self):
        acting = [keys[1:] for keys in STRATEGY_HALT_READERS.values() if keys[0] == "acts"]
        for keys in acting:
            for key in keys:
                assert book_for_strategy(key) is None, key

    def test_each_books_halt_reader_follows_from_what_its_trader_runs(self):
        """The OCaml engine polls the IPC halt.json. A value ledger runs ``sibyl run``
        but its strategy is HEADLESS (no signal reaches check_signal): none. A script
        with no RiskManager: none. A LiveTrader whose strategy emits signals, and the
        copy trader: the data-quality halt. A book traded by OTHER units (the Alpaca
        account) is judged by those."""
        headless = (REPO / "src" / "sibyl" / "trading" / "equities_value.py").read_text()
        assert "return []  # headless — all trading happens in the internal ledger" in headless
        for book in BOOKS:
            start = _exec_start(book.unit if not book.trader_units else book.trader_units[0])
            if "main.exe" in start:
                want = HALT_READER_IPC
            elif book.parser == LEDGER:
                assert "/bin/sibyl run " in start
                want = HALT_READER_NONE
            elif "/bin/sibyl run " in start or "/bin/sibyl copy run " in start:
                want = HALT_READER_DQ
            else:
                assert re.search(r"/bin/python\s+scripts/\w+\.py", start), start
                want = HALT_READER_NONE
            assert book.halt_reader == want, book.key
        assert [b.key for b in BOOKS if b.halt_reader == HALT_READER_IPC] == ["dx"]

    def test_the_dq_books_run_strategies_that_emit_signals(self):
        """A DQ book's config runs a signal-emitting strategy (never only the headless
        equities_value). Repo configs read from their bytes; the /etc/sibyl ones are
        pinned to their measurement (gmk 2026-10-09T22:47:37Z)."""
        etc_measured = {
            "/etc/sibyl/paper-mlb.toml": ["directional"],
            "/etc/sibyl/paper_nhl.toml": ["directional"],
            "/etc/sibyl/paper_nfl.toml": ["directional"],
            "/etc/sibyl/paper_weather.toml": ["directional"],
            "/etc/sibyl/paper_weather_ensemble.toml": ["weather"],
            "/etc/sibyl/paper_equities_v8c.toml": ["directional"],
            "/etc/sibyl/paper-equities-alpaca.toml": ["directional"],
        }
        for book in BOOKS:
            if book.halt_reader != HALT_READER_DQ or book.key == "copy_trader":
                continue
            cfg = book.trader_config or book.config
            assert cfg is not None, book.key
            if cfg.startswith("configs/"):
                sections = sorted(tomllib.loads((REPO / cfg).read_text()).get("strategy", {}))
            else:
                sections = etc_measured[cfg]
            assert sections and sections != ["equities_value"], book.key

    def test_the_halt_reader_classes_rest_on_the_code(self):
        def text(rel: str) -> str:
            return (REPO / rel).read_text(encoding="utf-8")

        # The two RiskManager entry points call check_signal ...
        assert "_risk_manager.check_signal(" in text("src/sibyl/execution/live_trader.py")
        assert "risk_manager.check_signal(" in text("src/sibyl/cli/copy_cli.py")
        # ... whose kill-switch layer reads the data-quality halt ...
        rm = text("src/sibyl/risk/risk_manager.py")
        assert "result = self._check_kill_switch(working)" in rm
        assert "from sibyl.risk.data_quality_halt import is_halted as _dq_is_halted" in rm
        # ... and the script-run books' code has no RiskManager at all.
        for rel in (
            "scripts/paper_mm_kalshi.py",
            "src/sibyl/trading/market_maker.py",
            "scripts/paper_vrp.py",
            "scripts/paper_equities.py",
        ):
            assert not re.search(r"RiskManager|check_signal\(|data_quality_halt", text(rel)), rel

    def test_tripwire_the_data_quality_halt_has_one_reader(self):
        found = {
            p.relative_to(REPO).as_posix()
            for p in (REPO / "src" / "sibyl").rglob("*.py")
            if re.search(
                r"data_quality_halt\s+import\s*\(?[^)]*?\bis_halted\b",
                p.read_text(encoding="utf-8"),
                re.S,
            )
        }
        assert found == {"src/sibyl/risk/risk_manager.py"}

    def test_every_book_row_carries_its_halt_note(self, client: Any):
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        for book in enumerate_books():
            want = HALT_IPC_NO_EFFECT if book.key == "dx" else HALT_NO_EFFECT
            assert rows[book.strategy]["halt_note"] == want, book.key

    @pytest.mark.parametrize(
        ("strategy", "reader", "note"),
        [
            ("paper_economics", HALT_READER_DQ, HALT_WRITTEN_NO_EFFECT),
            ("futures", HALT_READER_DQ, HALT_WRITTEN_NO_EFFECT),
            ("paper_vrp", HALT_READER_NONE, HALT_WRITTEN_NO_EFFECT),
            ("paper_dx", HALT_READER_IPC, HALT_WRITTEN_IPC_NO_EFFECT),
        ],
    )
    def test_the_halt_route_says_the_halt_has_no_effect(
        self, client: Any, gmk_root: Path, strategy: str, reader: str, note: str
    ):
        r = client.post("/api/portal/halt-strategy", json={"strategy": strategy})
        assert r.status_code == 200
        body = r.json()
        assert body["halted"] is True and body["effect"] == "none" and body["note"] == note
        assert body["halt_reader"] == reader
        # The file IS written (the button keeps working for when PO6 lands).
        assert (gmk_root / "data" / "kill_switches" / f"{strategy}.halted").is_file()

    def test_a_non_book_halt_keeps_the_plain_answer(self, client: Any):
        body = client.post("/api/portal/halt-strategy", json={"strategy": "festina"}).json()
        assert body == {"ok": True, "strategy": "festina", "halted": True}


# ---------------------------------------------------------------------------
# The client: no filter of its own, the labels rendered
# ---------------------------------------------------------------------------

PAGES = REPO / "src" / "sibyl" / "monitoring" / "static" / "portal" / "pages"


class TestClientPages:
    @pytest.mark.parametrize("page", ["live.html", "paper-trading.html"])
    def test_no_client_ghost_filter(self, page: str):
        text = (PAGES / page).read_text()
        assert "settled[_-]?contracts" not in text
        assert "ghostRe" not in text

    def test_strategies_page_renders_the_book_fields(self):
        text = (PAGES / "strategies.html").read_text()
        for needle in (
            "s.halt_note",
            "s.challenger",
            's.venue === "broker_paper"',
            "s.state",
            "data.retired",
            'class="pill retired">RETIRED',
            "res.note",
        ):
            assert needle in text, needle
        # The Retired group never renders ARMED or a halt button.
        retired_fn = text[
            text.index("function renderRetired") : text.index("// ── page entry-point")
        ]
        assert "armed" not in retired_fn.lower() and "data-halt" not in retired_fn

    def test_settings_page_renders_the_book_fields(self):
        text = (PAGES / "settings.html").read_text()
        for needle in ("r.halt_note", 'r.venue === "broker_paper"', "r.state", "res.note"):
            assert needle in text, needle


def test_the_module_docstring_names_every_halt_reader_class():
    doc = books_mod.__doc__ or ""
    assert "festina, basis" in doc and "halt.json" in doc


# ---------------------------------------------------------------------------
# Each reader's own book-specific rule (one test per guard the sweep found open)
# ---------------------------------------------------------------------------


class TestReaderRules:
    def test_retired_attribution_rows_go_to_the_retired_group(self, client: Any, gmk_root: Path):
        from sibyl.monitoring.recommendations import RecommendationQueue, TradeRecommendation

        q = RecommendationQueue(gmk_root / "data" / "recommendations")
        for strategy in ("crypto_aggressive", "put_write"):
            rec = TradeRecommendation.create(
                strategy=strategy, ticker="T", side="BUY", qty=1.0, est_price=10.0,
                reason="r", confidence=0.5, risk_cents=100,
            )  # fmt: skip
            q.append(rec)
        body = client.get("/api/strategies").json()
        live = {r["strategy"] for r in body["strategies"]}
        retired = {r["strategy"]: r for r in body["retired"]}
        assert "put_write" in live
        assert "crypto_aggressive" not in live
        assert retired["crypto_aggressive"]["state"] == "RETIRED"
        assert retired["crypto_aggressive"]["halted"] is False

    def test_a_halt_file_for_a_retired_book_is_no_live_row(self, client: Any, gmk_root: Path):
        halts = gmk_root / "data" / "halts"
        halts.mkdir()
        (halts / "paper_crypto.halt").write_text("{}")
        (halts / "paper_somebook.halt").write_text("{}")
        rows = {r["strategy"] for r in client.get("/api/strategies").json()["strategies"]}
        assert "paper_crypto" not in rows
        assert "paper_somebook" in rows  # a CONTROL: the loop still lists other halt files

    def test_a_missing_state_file_is_absent_with_its_reason(self, client: Any, gmk_root: Path):
        (gmk_root / "data" / "paper_vrp_state.json").unlink()
        series = client.get("/api/portal/risk/series").json()
        absent = {a["strategy"]: a["reason"] for a in series["absent"]}
        assert absent["vrp"] == "state file missing"
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        assert rows["paper_vrp"]["state"] == "state file missing"

    def test_an_unreadable_state_file_is_absent_with_its_reason(self, client: Any, gmk_root: Path):
        (gmk_root / "data" / "paper_vrp_state.json").write_text("{not json")
        series = client.get("/api/portal/risk/series").json()
        absent = {a["strategy"]: a["reason"] for a in series["absent"]}
        assert absent["vrp"] == "state file unreadable"

    def test_the_ocaml_checkpoint_series_reads_its_tracker_history(self):
        from sibyl.monitoring.portal_routes import _book_series_points

        dx = book_for_strategy("dx")
        hist = _history(1_000_000)
        raw = {"pnl_tracker_state": {"pnl_history": hist}, "pnl_history": [{"ts": "x"}]}
        assert dx is not None and _book_series_points(dx, raw) == hist
        econ = book_for_strategy("economics")
        assert econ is not None and _book_series_points(econ, raw) == [{"ts": "x"}]

    def test_the_risk_report_keeps_the_venues_apart(self, client: Any):
        """The top level is the simulated paper books (as before B1); the Alpaca paper
        accounts are their own report; a position the file cannot size is listed."""
        report = client.get("/api/risk-report").json()
        assert report["scope"] == "paper (simulated books)"
        ledgers = [b for b in BOOKS if b.parser == LEDGER]
        # PnLTracker books holding KX-A (5 @ 40c), each in the paper venue.
        trackers = [
            b
            for b in BOOKS
            if b.parser == TRACKER
            and b.venue == PAPER
            and b.state_file
            and b.key not in ("copy_trader", "mm_economics", "vrp")
        ]
        # Paper: each ledger's AAPL 10 sh @ $150, v8c's 200c, the VRP's 3 @ 150c. The
        # MM has sold once, so its file cannot size its long (fold-2 MUST 1): listed
        # as unknown, never its stale cost.
        assert report["domain_exposure"]["equities"] == len(ledgers) * 150_000 + 200
        assert report["position_count"] == len(ledgers) + len(trackers) + 1
        # Broker paper: the Alpaca snapshot's 510,000c, and DX's short put at 250c x 100.
        bp = report["by_venue"]["broker_paper"]
        assert bp["domain_exposure"] == {"equities": 510_000, "dx": 25_000}
        assert bp["position_count"] == 2
        # The copy trader's positions are share counts with no price: unknown.
        assert report["unknown_exposure"] == [
            {"book": "mm_economics", "position": "KXCPI-26OCT-T3.0"},
            {"book": "copy_trader", "position": "0xa1b2"},
            {"book": "copy_trader", "position": "0xc3d4"},
        ]

    def test_metrics_exposure_and_realized_follow_each_books_schema(self, client: Any):
        body = client.get("/metrics").text

        def value(line: str) -> float | None:
            m = re.search(rf"^{re.escape(line)} (\S+)$", body, re.M)
            return float(m.group(1)) if m else None

        # The Alpaca account: its own market_value_cents; a ledger: shares x mark; DX:
        # quantity x price x the option's multiplier. A book holding a position its
        # file cannot size (the copy trader: no price; the MM: it has sold) emits NO
        # gross sample, and its unsized count (fold-2 MUST 2): never $0.00 beside a
        # nonzero count.
        assert value('sibyl_gross_exposure_usd{book="equities",domain="equities"}') == 5_100.0
        assert value('sibyl_gross_exposure_usd{book="equities_30d",domain="equities"}') == 1_500.0
        assert value('sibyl_gross_exposure_usd{book="economics",domain="economics"}') == 2.0
        assert value('sibyl_gross_exposure_usd{book="dx",domain="dx"}') == 250.0
        assert value('sibyl_gross_exposure_usd{book="mm_economics",domain="economics"}') is None
        assert value('sibyl_gross_exposure_usd{book="copy_trader",domain="copy"}') is None
        assert value('sibyl_unsized_positions_count{book="copy_trader",domain="copy"}') == 2.0
        assert value('sibyl_unsized_positions_count{book="mm_economics",domain="economics"}') == 1.0
        assert value('sibyl_unsized_positions_count{book="economics",domain="economics"}') == 0.0
        assert _label_sets(body, "sibyl_unsized_positions_count") == _label_sets(
            body, "sibyl_open_positions_count"
        )
        assert value('sibyl_open_positions_count{book="copy_trader",domain="copy"}') == 2.0
        assert value('sibyl_open_positions_count{book="mm_economics",domain="economics"}') == 1.0
        # Sortino per book: every book whose history has a downside (the trackers and the
        # Alpaca account; the ledgers' NAV only rises; the copy trader and DX keep none).
        with_dip = {
            b.key for b in BOOKS if b.state_file and b.parser == TRACKER and b.key != "copy_trader"
        }
        assert _labels(body, "sibyl_strategy_sortino", "strategy") == with_dip
        # Realized only: the Alpaca account has $100 unrealized and $0 realized.
        assert value('sibyl_realized_pnl_usd_total{strategy="equities"}') is None
        assert value('sibyl_realized_pnl_usd_total{strategy="copy_trader"}') == 12.0

    def test_metrics_slippage_reads_every_live_domains_trade_log(self, client: Any, gmk_root: Path):
        d = gmk_root / "data" / "futures"
        d.mkdir()
        (d / "trades.jsonl").write_text(
            json.dumps({"model_price": 100.0, "fill_price": 101.0}) + "\n"
        )
        body = client.get("/metrics").text
        assert re.search(r'^sibyl_strategy_slippage_bps\{strategy="futures"\} 100\.0$', body, re.M)

    def test_llm_tools_reads_each_book_by_its_parser(self, client: Any):
        from sibyl.monitoring import llm_tools

        rows = {r["name"]: r for r in llm_tools.list_active_strategies()}
        assert rows["equities_30d"]["open_positions"] == 1  # the ledger's holdings
        assert rows["dx"]["open_positions"] == 1  # the short put
        assert rows["copy_trader"]["open_positions"] == 2  # {token: shares}
        assert rows["mm_economics"]["open_positions"] == 1  # net_yes != 0 only

    def test_v8c_version_is_its_book_key(self, reader: Any):
        rows = {s["book"]: s for s in reader.read_paper_states()}
        assert rows["equities_v8c"]["version"] == "equities_v8c"
        assert rows["equities_30d"]["version"] == "equities_v7"  # a ledger: its model

    def test_a_books_own_kill_switch_trip_reads_halted(self, client: Any, gmk_root: Path):
        state = _tracker()
        state["kill_switch"] = {"triggered": True}
        (gmk_root / "data" / "paper_economics_state.json").write_text(json.dumps(state))
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        assert rows["paper_economics"]["halted"] is True
        assert rows["paper_futures"]["halted"] is False  # a CONTROL: an untripped book

    def test_the_risk_report_pools_each_ledgers_nav_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A ledger's NAV enters VaR once, from the ledger. The parsed row keeps only
        its last 64 points, so pooling it as well would over-weight the recent
        window: here the last 63 returns are calm and six earlier ones are -10%."""
        from sibyl.monitoring.risk_analytics import PortfolioRiskAnalyzer

        navs = [25_000.0]
        for i in range(1, 37):
            navs.append(navs[-1] * (0.90 if i % 6 == 0 else 1.002))
        for _ in range(63):
            navs.append(navs[-1] * 1.001)
        ledger = _ledger(30)
        ledger["nav_history"] = [
            {"date": f"d{i}", "ts": (NOW - timedelta(days=100 - i)).isoformat(), "nav": nav,
             "cash": 1_000.0, "n_holdings": 1}
            for i, nav in enumerate(navs)
        ]  # fmt: skip
        root = tmp_path / "ledger_only"
        (root / "data").mkdir(parents=True)
        for sub in ("audit", "kill_switches", "recommendations"):
            (root / "data" / sub).mkdir()
        (root / "models").mkdir()
        (root / "research" / "categories").mkdir(parents=True)
        (root / "data" / "equities_value_30d_ledger.json").write_text(json.dumps(ledger))
        report = _make_client(root, monkeypatch).get("/api/risk-report").json()

        analyzer = PortfolioRiskAnalyzer()
        positions = [{"value_cents": 150_000, "domain": "equities"}]
        full = [round(nav * 100) for nav in navs]
        once = analyzer.daily_report(positions, equity_series_by_strategy=[full])
        twice = analyzer.daily_report(positions, equity_series_by_strategy=[full[-64:], full])
        assert once.var_95_cents != twice.var_95_cents  # CONTROL: the test can tell them apart
        assert report["var_95_cents"] == once.var_95_cents
        assert report["position_count"] == 1


# ---------------------------------------------------------------------------
# B1 fold (panel round 1): surfacing a book means owning its numbers
# ---------------------------------------------------------------------------


class TestFold:
    def test_dx_reports_what_its_checkpoint_says_and_nothing_derived(
        self, client: Any, reader: Any
    ):
        """MUST 1: the old parser assumed a $1M initial and derived realized = equity
        - initial ($87.8k of fabricated P&L on gmk). The OCaml checkpoint carries no
        initial and no lifetime realized: both are None."""
        from sibyl.monitoring import llm_tools

        dx = {s["book"]: s for s in reader.read_paper_states(venues=(PAPER, BROKER_PAPER))}["dx"]
        assert dx["initial_equity_cents"] is None and dx["realized_pnl_cents"] is None
        assert dx["total_pnl_cents"] is None and dx["total_pnl_pct"] is None
        assert dx["session_realized_cents"] == 1_500
        assert dx["unrealized_pnl_cents"] == -300
        assert dx["equity_cents"] == 1_010_000
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        assert rows["paper_dx"]["total_realized_cents"] is None
        body = client.get("/metrics").text
        assert "dx" not in _labels(body, "sibyl_realized_pnl_usd_total", "strategy")
        llm = {r["name"]: r for r in llm_tools.list_active_strategies()}
        assert llm["dx"]["day_pnl_usd"] is None

    def test_dx_option_exposure_keeps_its_multiplier_or_is_unknown(
        self, client: Any, gmk_root: Path
    ):
        """MUST 2: an option's exposure is quantity x price x its contract multiplier
        (25,000c in test_the_risk_report_keeps_the_venues_apart); one with no
        multiplier in the file is unknown, never x1."""
        ckpt = gmk_root / "data" / "dx_paper_alpaca_checkpoint.json"
        raw = json.loads(ckpt.read_text())
        del raw["positions"][0]["instrument"][1]["multiplier"]
        ckpt.write_text(json.dumps(raw))
        report = client.get("/api/risk-report").json()
        assert "dx" not in report["by_venue"]["broker_paper"]["domain_exposure"]
        assert {"book": "dx", "position": "SPY:2026-11-20:50000:['Put']"} in report[
            "unknown_exposure"
        ]

    def test_a_binary_contract_is_one_unit(self, gmk_root: Path):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        ckpt = gmk_root / "data" / "dx_paper_alpaca_checkpoint.json"
        raw = json.loads(ckpt.read_text())
        raw["positions"] = [
            {
                "instrument": ["Binary", {"contract_id": "KX-1"}],
                "quantity": 10,
                "avg_price_cents": 40,
                "unrealized_pnl_cents": 0,
            }
        ]
        ckpt.write_text(json.dumps(raw))
        parsed = DashboardDataReader._parse_ocaml_checkpoint(ckpt)
        assert parsed is not None
        assert parsed["positions"]["KX-1"]["multiplier"] == 1

    def test_a_list_of_positions_never_breaks_the_read(self, gmk_root: Path):
        """A checkpoint whose positions are a list (the OCaml shape) is read without
        raising, whichever parser it reaches: a raise there emptied every reader."""
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        path = gmk_root / "data" / "paper_mlb_state.json"
        raw = json.loads(path.read_text())
        raw["positions"] = [{"quantity": 2}, {"quantity": 0}]
        path.write_text(json.dumps(raw))
        assert DashboardDataReader._parse_paper_state(path)["open_positions"] == 1

    def test_each_writers_position_shape_is_sized(self):
        from sibyl.monitoring.books import position_exposure_cents as pe

        assert pe({"quantity": 5, "fills_fifo": [[40, 5]], "mark_cents": 41, "side": "yes"}) == 200
        assert pe({"shares": 10.0, "entry_price": 150.0}) == 150_000
        assert pe({"quantity": -1, "fills_fifo": [[250, 1]], "multiplier": 100}) == 25_000
        assert pe({"quantity": -1, "fills_fifo": [[250, 1]], "multiplier": None}) is None
        assert pe({"market_value_cents": -510_000}) == 510_000
        assert pe({"quantity": 3, "fills_fifo": []}) is None
        assert pe(120) is None  # the copy trader's bare share count

    def test_a_tripped_copy_trader_reads_halted(self, client: Any, gmk_root: Path, reader: Any):
        """MUST 3: copy_cli persists a TOP-LEVEL kill_switch_active. K1+K2 fold: that is
        the executor's daily-loss cutout (copy_trade_executor; it stays until reset by
        hand, fold-2), so the book reads HALTED with that label, and it is
        never its kill-switch latch."""
        from sibyl.monitoring import llm_tools
        from sibyl.monitoring.books import DAILY_LOSS_CUTOUT_LABEL

        (gmk_root / "data" / "paper_copy_trader_state.json").write_text(
            json.dumps(_copy_trader(cut_out=True))
        )
        state = {s["book"]: s for s in reader.read_paper_states()}["copy_trader"]
        assert state["kill_switch_active"] is False  # not a latch
        assert state["kill_switch_latch"] is None  # its RiskManager latch: not persisted
        assert state["daily_loss_cutout"] is True
        assert state["halt_label"] == DAILY_LOSS_CUTOUT_LABEL
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        assert rows["paper_copy_trader"]["halted"] is True
        assert rows["paper_copy_trader"]["halt_label"] == DAILY_LOSS_CUTOUT_LABEL
        # Its status IS the cutout's label: a halt, never its kill switch (fold-2's
        # tri-state status carries it).
        assert rows["paper_copy_trader"]["kill_switch_status"] == DAILY_LOSS_CUTOUT_LABEL
        assert rows["paper_copy_trader"]["kill_switch_latch"] is None
        llm = {r["name"]: r for r in llm_tools.list_active_strategies()}
        assert llm["copy_trader"]["armed"] is False
        assert llm["copy_trader"]["halt_label"] == DAILY_LOSS_CUTOUT_LABEL
        assert llm["copy_trader"]["kill_switch_status"] == DAILY_LOSS_CUTOUT_LABEL
        assert reader.read_process_health()["kill_switches_tripped"] == 0

    def test_a_copy_trader_without_its_cutout_has_an_unknown_latch(
        self, client: Any, gmk_root: Path
    ):
        """The cutout off says nothing about the RiskManager latch (in-process only):
        "armed" is unknown, never a claimed True."""
        from sibyl.monitoring import llm_tools

        (gmk_root / "data" / "paper_copy_trader_state.json").write_text(
            json.dumps(_copy_trader(cut_out=False))
        )
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        assert rows["paper_copy_trader"]["halted"] is False
        assert rows["paper_copy_trader"]["halt_label"] is None
        llm = {r["name"]: r for r in llm_tools.list_active_strategies()}
        assert llm["copy_trader"]["armed"] is None
        assert llm["copy_trader"]["halt_label"] is None

    def test_a_ledgers_latch_reads_the_same_on_every_page(
        self, client: Any, gmk_root: Path, reader: Any
    ):
        """K1+K2 fold: a value ledger's kill switch lives in its LiveTrader's checkpoint
        (Book.kill_switch_file). Risk read it there while Strategies and llm_tools read
        the ledger (which carries none) and showed ARMED: one reader now (own_latch)."""
        from sibyl.monitoring import llm_tools

        (gmk_root / "data" / "equities_value_30d_checkpoint.json").write_text(
            json.dumps({"kill_switch": {"triggered": True}})
        )
        state = {s["book"]: s for s in reader.read_paper_states()}["equities_30d"]
        assert state["kill_switch_active"] is True and state["kill_switch_latch"] is True
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        assert rows["paper_equities_30d"]["halted"] is True
        assert rows["paper_equities_30d"]["kill_switch_status"] == "HALTED"
        llm = {r["name"]: r for r in llm_tools.list_active_strategies()}
        assert llm["equities_30d"]["armed"] is False
        series = client.get("/api/portal/risk/series?days=30").json()
        judged = {e["strategy"]: e for e in series["strategies"] + series["absent"]}
        assert judged["equities_30d"]["kill_switch_triggered"] is True
        # CONTROL: a ledger whose trader persists no kill switch (252d) is unknown.
        assert rows["paper_equities_252d"]["kill_switch_status"] == "unknown"
        assert llm["equities_252d"]["armed"] is None

    def test_a_latched_ledger_with_no_state_still_reads_halted(self, client: Any, gmk_root: Path):
        """SHOULD (DeepSeek, GLM): "latched (no data)", never a quiet ARMED."""
        book = next(b for b in BOOKS if b.key == "equities_60d")
        for rel in (book.state_file, book.fallback_file):
            assert rel is not None
            (gmk_root / rel).unlink(missing_ok=True)
        assert book.kill_switch_file is not None
        (gmk_root / book.kill_switch_file).write_text(
            json.dumps({"kill_switch": {"triggered": True}})
        )
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        assert rows["paper_equities_60d"]["state"] == "state file missing"
        assert rows["paper_equities_60d"]["halted"] is True
        assert rows["paper_equities_60d"]["kill_switch_status"] == "HALTED"

    @pytest.mark.parametrize("ckpt", ["missing", "empty", "corrupt"])
    def test_a_ledgers_unreadable_checkpoint_is_an_unknown_latch_never_armed(
        self, client: Any, gmk_root: Path, ckpt: str
    ):
        """K1+K2 review M1 / M2 / M9: a priced ledger whose LiveTrader checkpoint is
        missing, carries no latch, or is not JSON reads unknown on /api/trading and in
        Slack's Kill switch field, never ARMED.

        #2589: a checkpoint that EXISTS but carries no latch or is not JSON is the book's
        unreadable row, naming the checkpoint (a latch None with no state_unreadable read
        clean to C4 and halts/active). Only an ABSENT checkpoint (#2583's case) still
        reads the ledger with an unknown latch."""
        from sibyl.monitoring.slack_app import render_status_blocks

        path = gmk_root / "data" / "equities_value_30d_checkpoint.json"
        assert path.is_file()
        if ckpt == "missing":
            path.unlink()
        elif ckpt == "empty":
            path.write_text("{}")
        else:
            path.write_text("{not json")
        rows = client.get("/api/trading").json()
        row = next(r for r in rows if r["book"] == "equities_30d")
        assert row["kill_switch_latch"] is None
        assert row["kill_switch_status"] == "unknown"
        if ckpt == "missing":
            assert not row.get("state_unreadable")
            assert isinstance(row["equity_cents"], int)
        else:
            why = "no kill-switch latch" if ckpt == "empty" else "JSONDecodeError"
            assert row["state_unreadable"] == (
                f"kill-switch checkpoint unreadable (equities_value_30d_checkpoint.json: {why})"
            )
            assert row["kill_switch_active"] is False
        field = render_status_blocks({"trading": rows, "status": {}, "risk": {}})[1]["fields"][4]
        assert field["text"].startswith("*Kill switch*")
        assert "equities_30d" in field["text"].split("unknown:")[-1]

    def test_the_latch_outranks_a_cutout_in_the_status(self):
        """K1+K2 review M5: a latched book that is also cut out is HALTED (its kill
        switch), never only the cutout's label."""
        from sibyl.monitoring.books import DAILY_LOSS_CUTOUT_LABEL, KS_HALTED, kill_switch_status

        book = next(b for b in BOOKS if b.key == "economics")
        assert kill_switch_status(book, True, True) == KS_HALTED
        assert kill_switch_status(book, False, True) == DAILY_LOSS_CUTOUT_LABEL  # the control

    def test_a_challenger_is_never_production(self, client: Any, gmk_root: Path):
        """MUST 4: v8c fell back to the domain's production status."""
        registry = {
            "equities_v7": {
                "domain": "equities",
                "version": 7,
                "status": "production",
                "metrics": {},
            }
        }
        (gmk_root / "models" / "registry.json").write_text(json.dumps(registry))
        trading = {r["book"]: r for r in client.get("/api/trading").json()}
        assert trading["equities_v8c"]["model_status"] == "challenger"
        assert trading["equities_30d"]["model_status"] == "production"  # CONTROL

    def test_the_dq_halt_says_whether_it_is_enforced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """MUST 5: enforce_data_quality_halt defaults False (it only logs); the copy
        trader's RiskManager never reads it; a headless ledger reads no DQ halt."""
        from sibyl.monitoring.books import DQ_ENFORCED, DQ_LOGGED_ONLY, dq_halt_mode

        etc = _dq_root(tmp_path, monkeypatch)
        (etc / "paper_nfl.toml").write_text("[risk]\nenforce_data_quality_halt = true\n")
        (etc / "paper_weather_ensemble.toml").write_text("[risk]\nmax_drawdown_pct = 0.1\n")
        (etc / "paper_copy_trader.toml").write_text("[risk]\nenforce_data_quality_halt = true\n")
        (etc / "paper_weather.toml").write_text("not [toml")
        book = {b.key: b for b in BOOKS}
        assert dq_halt_mode(book["nfl"], tmp_path) == DQ_ENFORCED
        assert dq_halt_mode(book["weather_ensemble"], tmp_path) == DQ_LOGGED_ONLY
        assert dq_halt_mode(book["copy_trader"], tmp_path) == DQ_LOGGED_ONLY
        assert dq_halt_mode(book["weather_v2"], tmp_path) == "unknown"  # unreadable
        # A headless ledger and DX read no DQ halt, even with a readable [risk].
        (tmp_path / "configs").mkdir()
        (tmp_path / "configs" / "paper_equities_30d.toml").write_text("[risk]\n")
        (tmp_path / "configs" / "paper_alpaca_delta_hedge.toml").write_text("[risk]\n")
        assert dq_halt_mode(book["equities_30d"], tmp_path) is None  # headless
        assert dq_halt_mode(book["dx"], tmp_path) is None  # the IPC halt instead
        factory = (REPO / "src" / "sibyl" / "cli" / "factory.py").read_text()
        assert "enforce_data_quality_halt=risk.enforce_data_quality_halt" in factory
        copy = (REPO / "src" / "sibyl" / "cli" / "copy_cli.py").read_text()
        block = copy[copy.index("    rm_config = RiskManagerConfig(") :][:600]
        assert "enforce_data_quality_halt" not in block

    def test_the_dq_halt_reads_the_trader_s_merged_cascade(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Fold-2 MUST 3: `sibyl run --config X` builds RiskConfig from load_config's
        MERGED cascade, so a flag in /etc/sibyl/config.toml flips the row, the last
        source that sets it wins, and a source that cannot be read is "unknown"."""
        from sibyl.monitoring.books import DQ_ENFORCED, DQ_LOGGED_ONLY, dq_halt_mode

        etc = _dq_root(tmp_path, monkeypatch)
        mlb = next(b for b in BOOKS if b.key == "weather_ensemble")  # mlb retired 11-28
        (etc / "paper_weather_ensemble.toml").write_text("[risk]\nmax_drawdown_pct = 0.1\n")
        assert dq_halt_mode(mlb, tmp_path) == DQ_LOGGED_ONLY
        # A system-config flag flips the row (the book's own file never sets it).
        (etc / "config.toml").write_text("[risk]\nenforce_data_quality_halt = true\n")
        assert dq_halt_mode(mlb, tmp_path) == DQ_ENFORCED
        # ./sibyl.toml in the trader's WorkingDirectory (the deploy checkout) wins over it.
        (tmp_path / "sibyl.toml").write_text("[risk]\nenforce_data_quality_halt = false\n")
        assert dq_halt_mode(mlb, tmp_path) == DQ_LOGGED_ONLY
        # SIBYL_CONFIG, from the unit's EnvironmentFile, wins over everything.
        (etc / "override.toml").write_text("[risk]\nenforce_data_quality_halt = true\n")
        (etc / "env").write_text("FOO=1\nSIBYL_CONFIG=/etc/sibyl/override.toml\n")
        assert dq_halt_mode(mlb, tmp_path) == DQ_ENFORCED
        # A source the dashboard cannot read is unknown, never "logged only".
        (etc / "override.toml").write_text("not [toml")
        assert dq_halt_mode(mlb, tmp_path) == "unknown"
        # An unreadable or missing required env file: unknown.
        (etc / "env").unlink()
        assert dq_halt_mode(mlb, tmp_path) == "unknown"

    def test_a_unit_the_dashboard_cannot_resolve_is_unknown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from sibyl.monitoring.books import DQ_LOGGED_ONLY, Book, dq_halt_mode

        _dq_root(tmp_path, monkeypatch, link_deploy=False)
        units = tmp_path / "deploy" / "systemd-user"
        units.mkdir(parents=True)
        body = "[Service]\nWorkingDirectory=/home/sibyl/sibyl\nEnvironmentFile=/etc/sibyl/env\n"
        (units / "sibyl-x.service").write_text(body)
        (books_mod.ETC_SIBYL / "x.toml").write_text("[risk]\n")
        book = Book("x", "x", "X", "data/x.json", "sibyl-x", "/etc/sibyl/x.toml")
        assert dq_halt_mode(book, tmp_path) == DQ_LOGGED_ONLY  # CONTROL
        (units / "sibyl-x.service").write_text(body.replace("/home/sibyl/sibyl", "/srv/other"))
        assert dq_halt_mode(book, tmp_path) == "unknown"  # another cwd: another sibyl.toml
        (units / "sibyl-x.service").write_text(body + "User=root\n")
        assert dq_halt_mode(book, tmp_path) == "unknown"  # another user config
        (units / "sibyl-x.service").unlink()
        assert dq_halt_mode(book, tmp_path) == "unknown"  # no unit to read
        # systemd: an EnvironmentFile overrides Environment= (the file wins).
        (units / "sibyl-x.service").write_text(
            body + "Environment=SIBYL_CONFIG=/etc/sibyl/a.toml\n"
        )
        etc = books_mod.ETC_SIBYL
        (etc / "a.toml").write_text("[risk]\nenforce_data_quality_halt = true\n")
        assert dq_halt_mode(book, tmp_path) == "enforced"
        (etc / "env").write_text("SIBYL_CONFIG=/etc/sibyl/b.toml\n")
        (etc / "b.toml").write_text("[risk]\nenforce_data_quality_halt = false\n")
        assert dq_halt_mode(book, tmp_path) == DQ_LOGGED_ONLY

    def test_the_unit_parse_edges(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Scopes that disagree are unknown; an optional env file may be missing; a
        non-bool flag is unknown. B1 R4: the unit and the env file are ALLOW-listed:
        only the plain forms resolve; every other form (each repro'd one pinned below)
        is unknown, never a parsed value, and the reason echoes no value."""
        from sibyl.monitoring.books import (
            DQ_ENFORCED,
            DQ_LOGGED_ONLY,
            ENV_SYNTAX,
            UNIT_SYNTAX,
            Book,
            dq_halt_mode,
        )

        etc = _dq_root(tmp_path, monkeypatch, link_deploy=False)
        user = tmp_path / "deploy" / "systemd-user"
        system = tmp_path / "deploy" / "systemd"
        user.mkdir(parents=True)
        system.mkdir(parents=True)
        head = "[Service]\nWorkingDirectory=/home/sibyl/sibyl\n"
        body = head + "EnvironmentFile=/etc/sibyl/env\n"
        book = Book("x", "x", "X", "data/x.json", "sibyl-x", "/etc/sibyl/x.toml")
        (etc / "x.toml").write_text("[risk]\n")
        (user / "sibyl-x.service").write_text(body)
        (system / "sibyl-x.service").write_text(body + "User=sibyl\n")
        assert dq_halt_mode(book, tmp_path) == DQ_LOGGED_ONLY  # the scopes agree
        (system / "sibyl-x.service").write_text(
            body + "User=sibyl\nEnvironment=SIBYL_CONFIG=/etc/sibyl/other.toml\n"
        )
        assert dq_halt_mode(book, tmp_path) == "unknown"  # they would merge differently
        (system / "sibyl-x.service").unlink()
        (user / "sibyl-x.service").write_text(head + "EnvironmentFile=-/etc/sibyl/absent.env\n")
        assert dq_halt_mode(book, tmp_path) == DQ_LOGGED_ONLY  # optional, missing: skipped
        (user / "sibyl-x.service").write_text(body)
        (etc / "on.toml").write_text("[risk]\nenforce_data_quality_halt = true\n")
        (etc / "env").write_text(
            "# note=it's a comment\n; another\n\nSIBYL_CONFIG=/etc/sibyl/on.toml\n"
        )
        assert dq_halt_mode(book, tmp_path) == DQ_ENFORCED  # CONTROL: the plain form resolves
        (etc / "on.toml").write_text('[risk]\nenforce_data_quality_halt = "yes"\n')
        assert dq_halt_mode(book, tmp_path) == "unknown"  # not a bool: never guessed
        (etc / "on.toml").write_text("[risk]\nenforce_data_quality_halt = true\n")
        for env, why in (
            ("export SIBYL_CONFIG=/etc/sibyl/on.toml\n", "export: systemd has no such prefix"),
            ('SIBYL_CONFIG="/etc/sibyl/on.toml"\n', "any quote"),
            ('A="one\ntwo"\nSIBYL_CONFIG=/etc/sibyl/on.toml\n', "a quote spanning lines"),
            ('A="x\\"\nSIBYL_CONFIG=/etc/sibyl/on.toml\n"\n', "an escaped quote spanning lines"),
            ("SIBYL_CONFIG=/etc/sibyl/o\\n.toml\n", "an unquoted backslash"),
            ("A=x \\\nSIBYL_CONFIG=/etc/sibyl/on.toml\n", "a backslash continuation"),
            ("SIBYL_CONFIG=$HOME/on.toml\n", "a $ expansion"),
            ("SIBYL_CONFIG=`x`\n", "a backtick"),
            ("SIBYL_CONFIG=/etc/sibyl/o n.toml\n", "whitespace in a value"),
            ("1A=x\nSIBYL_CONFIG=/etc/sibyl/on.toml\n", "a key that is not a name"),
        ):
            (etc / "env").write_text(env)
            assert books_mod.dq_halt_detail(book, tmp_path) == ("unknown", ENV_SYNTAX), why
        assert ENV_SYNTAX == "env file uses syntax the dashboard does not parse"
        (etc / "env").write_text("SIBYL_CONFIG=/etc/sibyl/on.toml\n")
        for directive, why in (
            ("Environment=\n", "an empty Environment= reset"),
            ('Environment="A=b c"\n', "a quoted token holding whitespace"),
            ("Environment=SIBYL_CONFIG=%h/on.toml\n", "a % specifier"),
            ('Environment="SIBYL_CONFIG=/etc/sibyl/\\x6fn.toml"\n', "a C-escape"),
            ("Environment=A=1 \\\n SIBYL_CONFIG=/etc/sibyl/on.toml\n", "a continuation"),
            ("UnsetEnvironment=SIBYL_CONFIG\n", "UnsetEnvironment="),
            ("PassEnvironment=SIBYL_CONFIG\n", "PassEnvironment="),
            ("EnvironmentFile=-/etc/sibyl/other.env\n", "a second EnvironmentFile="),
        ):
            (user / "sibyl-x.service").write_text(body + directive)
            assert books_mod.dq_halt_detail(book, tmp_path) == ("unknown", UNIT_SYNTAX), why
        for entry, why in (("/etc/sibyl/*.env", "a glob"), ("env", "a relative path")):
            (user / "sibyl-x.service").write_text(head + f"EnvironmentFile={entry}\n")
            assert books_mod.dq_halt_detail(book, tmp_path) == ("unknown", UNIT_SYNTAX), why
        (user / "sibyl-x.service").write_text(
            body + 'Environment="HOME=/home/sibyl" PATH=/usr/bin:/bin\n'
        )
        assert dq_halt_mode(book, tmp_path) == DQ_ENFORCED  # CONTROL: plain tokens resolve

    def test_a_missing_explicit_config_is_unknown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """B1 R3 MUST 2a: load_config raises on a missing --config, so the row is
        "unknown (config missing)", never "logged only"."""
        from sibyl.config import loader
        from sibyl.monitoring.books import DQ_BASIS, dq_halt_detail

        etc = _dq_root(tmp_path, monkeypatch)
        nhl = next(b for b in BOOKS if b.key == "nfl")  # nhl retired 11-28
        assert dq_halt_detail(nhl, tmp_path) == ("unknown", "config missing")
        with pytest.raises(FileNotFoundError):
            loader.load_config(etc / "paper_nfl.toml")
        (etc / "paper_nfl.toml").write_text("[risk]\n")
        assert dq_halt_detail(nhl, tmp_path) == ("logged only", DQ_BASIS)
        assert DQ_BASIS == "per the committed unit"

    def test_sibyl_toml_is_read_from_the_traders_working_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """B1 R3 MUST 2c, as fold-6 settles it: ./sibyl.toml is read from the trader's
        WorkingDirectory, which must be the checkout this dashboard reads; a trader
        running anywhere else is unknown, never this checkout's file read as its."""
        from sibyl.monitoring.books import dq_halt_mode

        etc = _dq_root(tmp_path, monkeypatch)
        (etc / "paper_nfl.toml").write_text("[risk]\n")
        nhl = next(b for b in BOOKS if b.key == "nfl")  # nhl retired 11-28
        assert dq_halt_mode(nhl, tmp_path) == "logged only"
        (tmp_path / "sibyl.toml").write_text("[risk]\nenforce_data_quality_halt = true\n")
        assert dq_halt_mode(nhl, tmp_path) == "enforced"
        monkeypatch.setattr(books_mod, "_checkout_dir", lambda _root: "/srv/elsewhere")
        assert dq_halt_mode(nhl, tmp_path) == "unknown"

    @pytest.mark.parametrize(
        "system,project,explicit,override",
        [
            (None, None, None, None),
            (True, None, None, None),
            (True, False, None, None),
            (None, True, False, None),
            (False, None, True, None),
            (None, None, False, True),
            (True, True, True, False),
        ],
    )
    def test_the_cascade_matches_load_config(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        system: bool | None,
        project: bool | None,
        explicit: bool | None,
        override: bool | None,
    ):
        """The resolution is pinned to the REAL loader: for each combination, the row
        says what load_config(X).risk.enforce_data_quality_halt is."""
        from sibyl.config import loader
        from sibyl.monitoring.books import DQ_ENFORCED, dq_halt_mode

        etc = _dq_root(tmp_path, monkeypatch)

        def flag(path: Path, value: bool | None) -> None:
            body = "" if value is None else f"enforce_data_quality_halt = {str(value).lower()}\n"
            path.write_text("[risk]\n" + body)

        flag(etc / "config.toml", system)
        flag(tmp_path / "sibyl.toml", project)
        flag(etc / "paper_nfl.toml", explicit)
        if override is not None:
            flag(etc / "override.toml", override)
            (etc / "env").write_text("SIBYL_CONFIG=/etc/sibyl/override.toml\n")
            monkeypatch.setenv("SIBYL_CONFIG", str(etc / "override.toml"))
        else:
            monkeypatch.delenv("SIBYL_CONFIG", raising=False)
        monkeypatch.setattr(loader, "_SYSTEM_CONFIG", etc / "config.toml")
        monkeypatch.chdir(tmp_path)
        nhl = next(b for b in BOOKS if b.key == "nfl")  # nhl retired 11-28
        want = loader.load_config(etc / "paper_nfl.toml").risk.enforce_data_quality_halt
        assert (dq_halt_mode(nhl, tmp_path) == DQ_ENFORCED) is want

    def test_every_dq_book_s_unit_resolves_on_the_deploy_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The cascade's inputs, read from the checkout's COMMITTED units: every
        data-quality book's trader runs in the deploy checkout, as sibyl, with no
        unmodelled environment construct. A change to these committed units reads
        "unknown"; installed host drop-ins and the user manager's environment are NOT
        read (the label says "per the committed unit"; systemctl show is a follow-up)."""
        _dq_root(tmp_path, monkeypatch, link_deploy=False)
        for book in BOOKS:
            if book.halt_reader != books_mod.HALT_READER_DQ or not book.dq_flag_honoured:
                continue
            sources, note = books_mod._trader_config_sources(book, REPO)
            assert sources is not None, (book.key, note)
            assert note == books_mod.DQ_BASIS

    def test_a_portal_halt_file_is_shown_never_a_halt(self, client: Any):
        """MUST 6: no book's trader reads the portal file, so it never makes a book
        HALTED (Strategies) or un-armed (llm_tools)."""
        from sibyl.monitoring import llm_tools
        from sibyl.monitoring.books import PORTAL_FILE_NOTE

        client.post("/api/portal/halt-strategy", json={"strategy": "paper_economics"})
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        assert rows["paper_economics"]["halted"] is False
        assert rows["paper_economics"]["portal_halt_file"] is True
        assert rows["paper_economics"]["portal_halt_note"] == PORTAL_FILE_NOTE
        llm = {r["name"]: r for r in llm_tools.list_active_strategies()}
        assert llm["economics"]["armed"] is True and llm["economics"]["portal_halt_file"] is True

    def test_the_metrics_domain_label_is_the_real_domain(self, client: Any):
        """MUST 8: the Grafana $domain selector keys on ``domain``; the book key rides
        in ``book``."""
        body = client.get("/metrics").text
        pairs = {(d["domain"], d["book"]) for d in _label_sets(body, "sibyl_account_nav_usd")}
        assert pairs == {(b.domain, b.key) for b in BOOKS if b.key in STATEFUL}

    def test_the_challenger_share_is_shown(self, client: Any):
        """SHOULD: v8c is a running paper book, in the paper totals, shown as a line."""
        nav = client.get("/api/portal/portfolio/nav").json()
        assert nav["n_paper_books_challenger"] == 1
        assert nav["paper_equity_challenger_cents"] == 1_000_000
        series = client.get("/api/portal/risk/series").json()
        assert series["summary"]["total_equity_cents_challenger"] == 1_002_000

    def test_a_killed_dx_engine_reads_halted(self, client: Any, gmk_root: Path):
        ckpt = gmk_root / "data" / "dx_paper_alpaca_checkpoint.json"
        raw = json.loads(ckpt.read_text())
        raw["kill_switch_state"]["killed"] = True
        ckpt.write_text(json.dumps(raw))
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        assert rows["paper_dx"]["halted"] is True

    def test_positions_are_counted_in_each_writers_shape(self, reader: Any):
        rows = {s["book"]: s for s in reader.read_paper_states()}
        assert rows["mm_economics"]["open_positions"] == 1  # the flat net_yes=0 one is not
        assert rows["copy_trader"]["open_positions"] == 2
        assert rows["vrp"]["open_positions"] == 1

    def test_a_challengers_production_registry_row_still_reads_challenger(
        self, client: Any, gmk_root: Path
    ):
        registry = {
            "equities_v8c": {
                "domain": "equities",
                "version": 8,
                "status": "production",
                "metrics": {},
            }
        }
        (gmk_root / "models" / "registry.json").write_text(json.dumps(registry))
        trading = {r["book"]: r for r in client.get("/api/trading").json()}
        assert trading["equities_v8c"]["model_status"] == "challenger"

    def test_the_strategies_row_states_its_dq_halt_mode(
        self, client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        etc = tmp_path / "etc_dq"
        etc.mkdir()
        (etc / "env").write_text("")
        (etc / "paper_nfl.toml").write_text("[risk]\nenforce_data_quality_halt = true\n")
        (etc / "paper_weather_ensemble.toml").write_text("[risk]\n")
        monkeypatch.setattr(books_mod, "ETC_SIBYL", etc)
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        assert rows["paper_nfl"]["dq_halt"] == "enforced"
        assert rows["paper_weather_ensemble"]["dq_halt"] == "logged only"
        assert rows["paper_vrp"]["dq_halt"] is None

    def test_a_book_with_no_equity_and_no_base_has_no_nav_series(self, client: Any, gmk_root: Path):
        ckpt = gmk_root / "data" / "dx_paper_alpaca_checkpoint.json"
        raw = json.loads(ckpt.read_text())
        del raw["total_equity_cents"]
        raw["total_equity_cents_unused"] = 0
        ckpt.write_text(json.dumps(raw))
        body = client.get("/metrics").text
        assert "dx" not in _labels(body, "sibyl_account_nav_usd", "book")
        # Non-vacuous: the book is still READ (its age and positions are series);
        # only its NAV, which the file does not carry, is missing.
        assert "dx" in _labels(body, "sibyl_heartbeat_age_seconds", "book")
        assert "dx" in _labels(body, "sibyl_open_positions_count", "book")


# ---------------------------------------------------------------------------
# Fold-2 (review_b1r2/ADJUDICATION_R2.md)
# ---------------------------------------------------------------------------


def _mm_exposure(fills: list[tuple[str, int, int]], **force: bool) -> int | None:
    from sibyl.monitoring.books import mm_never_sold, position_exposure_cents

    state = _drive_mm({"KX-1": fills})
    never_sold = force.get("never_sold", mm_never_sold(state))
    return position_exposure_cents(state["positions"]["KX-1"], mm_never_sold=never_sold)


class TestMMExposure:
    """MUST 1: every state DRIVEN through the writer's own fill arithmetic."""

    def test_a_fresh_long_is_its_cost(self):
        assert _mm_exposure([("yes", 40, 10)]) == 400
        assert _mm_exposure([("yes", 40, 10), ("yes", 47, 3)]) == 541
        # The writer stores avg = cost / qty as a float: 61 / 11 x 11 is
        # 61.00000000000001, so the check is to its rounding, never exact.
        assert _mm_exposure([("yes", 1, 1), ("yes", 6, 10)]) == 61

    def test_a_partial_sell_is_unknown(self):
        """buy 10@40, sell 5: the writer keeps cost 400 for a 200 basis."""
        state = _drive_mm({"KX-1": [("yes", 40, 10), ("no", 55, 5)]})
        assert state["positions"]["KX-1"]["cost_cents"] == 400  # the writer's own bytes
        assert _mm_exposure([("yes", 40, 10), ("no", 55, 5)]) is None
        # Even were the book proven never-sold, cost != net x avg rejects it.
        assert _mm_exposure([("yes", 40, 10), ("no", 55, 5)], never_sold=True) is None

    def test_a_short_from_flat_is_unknown(self):
        state = _drive_mm({"KX-1": [("no", 55, 10)]})
        assert state["positions"]["KX-1"]["cost_cents"] == 0  # zeroed by the writer
        assert _mm_exposure([("no", 55, 10)]) is None

    def test_buy_then_oversell_is_unknown(self):
        assert _mm_exposure([("yes", 40, 10), ("no", 55, 15)]) is None

    def test_a_reduce_then_rebuy_is_unknown(self):
        """buy 10@40, sell 5, buy 5@60: the writer writes cost 700 / avg 70 for a true
        basis of 500. cost == net x avg HOLDS, so only "the book has sold" can tell."""
        fills = [("yes", 40, 10), ("no", 55, 5), ("yes", 60, 5)]
        pos = _drive_mm({"KX-1": fills})["positions"]["KX-1"]
        assert (pos["net_yes"], pos["cost_cents"], pos["avg_entry_cents"]) == (10, 700, 70)
        assert _mm_exposure(fills) is None
        # CONTROL: the consistency check alone would size it at the fabricated 700.
        assert _mm_exposure(fills, never_sold=True) == 700

    def test_a_flat_position_is_zero(self):
        assert _mm_exposure([("yes", 40, 10), ("no", 55, 10)]) == 0

    def test_never_sold_reads_the_writer_s_sell_counter(self):
        from sibyl.monitoring.books import mm_never_sold

        assert mm_never_sold(_drive_mm({"KX-1": [("yes", 40, 10)]})) is True
        assert mm_never_sold(_drive_mm({"KX-1": [("no", 55, 1)]})) is False
        assert mm_never_sold({"positions": {}}) is False  # no counter: not provable
        assert mm_never_sold({"ask_fills": False}) is False
        mm = (REPO / "scripts" / "paper_mm_kalshi.py").read_text()
        assert '"ask_fills": 0,' in mm  # the fresh state starts the counter at 0

    def test_an_mm_book_that_never_sold_is_sized_in_the_risk_report(
        self, client: Any, gmk_root: Path
    ):
        state = {**_mm(), **_drive_mm({"KXCPI-26OCT-T3.0": [("yes", 40, 10)]})}
        (gmk_root / "data" / "paper_mm_economics_state.json").write_text(json.dumps(state))
        report = client.get("/api/risk-report").json()
        assert {"book": "mm_economics", "position": "KXCPI-26OCT-T3.0"} not in report[
            "unknown_exposure"
        ]
        body = client.get("/metrics").text
        assert re.search(
            r'^sibyl_gross_exposure_usd\{book="mm_economics",domain="economics"\} 4\.0$', body, re.M
        )


class TestFold2:
    def test_a_fractional_alpaca_holding_still_counts(
        self, client: Any, gmk_root: Path, reader: Any, monkeypatch: pytest.MonkeyPatch
    ):
        """MUST 4: the snapshot writer truncates qty "0.5" to quantity 0 and keeps its
        market value; the state is built by the WRITER (build_state)."""
        eq = _load_script("paper_equities")
        monkeypatch.setattr(eq, "realized_from_trade_log", lambda *_a, **_k: (0, 0, 0))
        monkeypatch.setattr(eq, "load_state", lambda *_a, **_k: {})
        state = eq.build_state(
            {"portfolio_value": "100000.00", "cash": "99750.00"},
            [{"symbol": "SPY", "qty": "0.5", "market_value": "250.00", "unrealized_pl": "1.00",
              "avg_entry_price": "498.00", "side": "long"}],
            [],
            10_000_000,
            "2026-09-01T00:00:00+00:00",
        )  # fmt: skip
        assert state["positions"]["SPY"]["quantity"] == 0  # the writer's truncation
        (gmk_root / "data" / "paper_equities_state.json").write_text(json.dumps(state))
        snap = {s["book"]: s for s in reader.read_paper_states(venues=(PAPER, BROKER_PAPER))}
        assert snap["equities"]["open_positions"] == 1
        # llm_tools counts the raw snapshot (it carries no open_positions of its own).
        from sibyl.monitoring import llm_tools

        assert "open_positions" not in state
        llm = {r["name"]: r for r in llm_tools.list_active_strategies()}
        assert llm["equities"]["open_positions"] == 1
        from sibyl.monitoring.books import position_is_open

        assert position_is_open({"quantity": 0, "market_value_cents": 25_000}) is True
        assert position_is_open({"quantity": 0, "market_value_cents": 0}) is False
        assert position_is_open(0) is False and position_is_open(3) is True
        assert position_is_open(True) is False

    def test_a_book_with_no_kill_switch_never_reads_armed(self, client: Any):
        """MUST 5a: the MM, VRP and Alpaca-snapshot writers persist a constant block
        they never set: "no kill switch" (MM, VRP) / "unknown" (the Alpaca account's
        LiveTrader latch is in-process only); llm_tools agrees."""
        from sibyl.monitoring import llm_tools

        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        llm = {r["name"]: r for r in llm_tools.list_active_strategies()}
        for key, status in (("mm_economics", "no kill switch"), ("vrp", "no kill switch"),
                            ("equities", "unknown")):  # fmt: skip
            assert rows[f"paper_{key}"]["kill_switch_status"] == status, key
            assert rows[f"paper_{key}"]["halted"] is False
            assert llm[key]["armed"] is None and llm[key]["kill_switch_status"] == status
        # CONTROL: a book whose state carries its latch reads ARMED.
        assert rows["paper_economics"]["kill_switch_status"] == "ARMED"
        assert llm["economics"]["armed"] is True
        for mod in ("paper_mm_kalshi", "paper_vrp", "paper_equities"):
            text = (REPO / "scripts" / f"{mod}.py").read_text()
            assert text.count("kill_switch") == 1, mod  # one constant, never set

    def test_an_unknown_latch_is_unknown_end_to_end(self, client: Any, reader: Any):
        """MUST 5b: a latch no file carries is None, never a known False: the primary
        value ledger (its config sets no trader.checkpoint_path) and NFL (no
        checkpoint). K1+K2: the other ledgers' latch IS read, from their LiveTrader
        checkpoints (Book.kill_switch_file), so it is known."""
        from sibyl.monitoring import llm_tools

        states = {s["book"]: s for s in reader.read_paper_states()}
        led = states["equities_252d"]
        assert led["kill_switch_latch"] is None and led["kill_switch_active"] is False
        assert states["equities_30d"]["kill_switch_latch"] is False  # its trader's checkpoint
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        assert rows["paper_equities_252d"]["kill_switch_status"] == "unknown"
        assert rows["paper_equities_30d"]["kill_switch_status"] == "ARMED"
        assert rows["paper_nfl"]["kill_switch_status"] == "unknown"
        assert "kill_switch_known" not in rows["paper_equities_252d"]
        llm = {r["name"]: r for r in llm_tools.list_active_strategies()}
        assert llm["equities_252d"]["armed"] is None

    def test_the_pages_never_render_armed_for_an_unknown_latch(self):
        text = (PAGES / "strategies.html").read_text()
        assert (
            'const ksStatus = s => s.kill_switch_status || (s.halted ? "HALTED" : "ARMED");' in text
        )
        assert "halted_str: ksStatus(s)" in text
        assert 'halted_str: s.halted ? "HALTED" : "ARMED"' not in text
        assert 'const halted  = strategies.filter(s => ksStatus(s) === "HALTED").length;' in text
        settings = (PAGES / "settings.html").read_text()
        assert "r.kill_switch_status ||" in settings
        assert "${r.halted ? 'HALTED' : 'ARMED'}" not in settings

    def test_the_dx_panel_never_renders_a_missing_pnl_as_zero(self, client: Any):
        """MUST 6: the OCaml checkpoint carries no root realized/unrealized; the route
        passes None plus the tracker's SESSION fields; the page shows "—"."""
        rows = {
            r["checkpoint"]: r for r in client.get("/api/portal/dx-strategies").json()["strategies"]
        }
        dx = rows["dx_paper_alpaca_checkpoint.json"]
        assert dx["realized_pnl_cents"] is None and dx["unrealized_pnl_cents"] is None
        raw = json.loads(_content("dx_paper_alpaca_checkpoint.json"))
        tracker = raw["pnl_tracker_state"]
        assert dx["session_realized_pnl_cents"] == tracker["session_realized_cents"]
        assert dx["session_unrealized_pnl_cents"] == tracker["session_unrealized_cents"]
        page = (PAGES / "paper-trading.html").read_text()
        assert "dxPnl(r.realized_pnl_cents, r.session_realized_pnl_cents)" in page
        assert "(r.realized_pnl_cents || 0)" not in page
        assert "(r.unrealized_pnl_cents || 0)" not in page
        assert "fmtCents(r.cumulative_fees_cents || 0)" not in page

    def test_the_risk_page_labels_its_venues(self):
        """MUST 8: the pooled total is "all venues"; the domain chart is simulated
        paper; the broker-paper exposure is drawn as its own group."""
        text = (PAGES / "risk.html").read_text()
        assert '" strategies · all venues $"' in text
        assert '" strategies · total $"' not in text
        assert 'Domain exposure <span class="muted">· simulated paper' in text
        assert "r.by_venue.broker_paper.domain_exposure" in text

    def test_the_challenger_totals_are_rendered(self):
        live = (PAGES / "live.html").read_text()
        assert "navData.paper_equity_challenger_cents" in live
        risk = (PAGES / "risk.html").read_text()
        assert "s.summary.total_equity_cents_challenger" in risk

    def test_a_non_dict_history_entry_never_empties_the_read(self, gmk_root: Path):
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        path = gmk_root / "data" / "paper_mlb_state.json"
        raw = json.loads(path.read_text())
        raw["pnl_history"] = [*raw["pnl_history"], "garbage", 7]
        path.write_text(json.dumps(raw))
        parsed = DashboardDataReader._parse_paper_state(path)
        assert parsed is not None
        assert all(isinstance(h, dict) for h in parsed["pnl_history"])

    def test_the_grafana_legends_name_the_book(self):
        """SHOULD: $domain=equities drew 8 identically named series."""
        dash = REPO / "deploy" / "observability" / "grafana" / "dashboards"
        booked = (
            "sibyl_open_positions_count",
            "sibyl_heartbeat_age_seconds",
            "sibyl_gross_exposure_usd",
        )

        def panels(node: Any) -> Any:
            for panel in node.get("panels", []):
                yield panel
                yield from panels(panel)

        seen = 0
        for name in ("sibyl-domain.json", "sibyl-live.json", "sibyl-infra.json"):
            for panel in panels(json.loads((dash / name).read_text())):
                for target in panel.get("targets", []):
                    # A target that draws a legend per series (an aggregate has none).
                    if "legendFormat" in target and any(
                        m in target.get("expr", "") for m in booked
                    ):
                        seen += 1
                        assert target.get("legendFormat") == "{{domain}} / {{book}}", (name, target)
        assert seen == 6


class TestFold3:
    """B1 R3 (review_b1r3/ADJUDICATION_R3.md)."""

    def test_paper_trading_carries_the_tri_state_status(self, client: Any):
        """MUST 1: /api/portal/paper_trading counted every not-halted book as armed, so
        the MM and VRP (no kill switch) and the value ledgers (unknown) read armed."""
        body = client.get("/api/portal/paper_trading").json()
        rows = {r["domain"]: r for r in body["rows"]}
        statuses = [r["kill_switch_status"] for r in body["rows"]]
        summ = body["summary"]
        assert summ["n_books_armed"] == statuses.count("ARMED")
        assert summ["n_books_unknown"] == statuses.count("unknown")
        assert summ["n_books_no_kill_switch"] == statuses.count("no kill switch")
        assert summ["n_books_no_kill_switch"] >= 2  # the MM and VRP
        assert summ["n_books_unknown"] >= 1  # a value ledger carries no latch
        assert summ["n_books_armed"] < summ["n_books"] - summ["n_halted"]
        assert all(s in {"HALTED", "ARMED", "unknown", "no kill switch"} for s in statuses)
        assert rows  # CONTROL: the route returned books

    def test_the_paper_trading_page_renders_all_four_states(self):
        text = (PAGES / "paper-trading.html").read_text()
        assert (
            'return r.kill_switch_status || (r.kill_switch_active ? "HALTED" : "unknown");' in text
        )
        assert '_verdict.armed  = displayed.filter(r => ptStatus(r) === "ARMED").length;' in text
        assert "displayed.filter(r => !r.kill_switch_active).length" not in text
        assert 'text: "armed" }) },' not in text  # the old two-state cell
        assert 'return el("span", { cls: "pu-pill mute", text: st });' in text

    def test_strategies_never_says_none_latched(self):
        text = (PAGES / "strategies.html").read_text()
        assert 'state   = "NONE LATCHED"' not in text
        assert 'state   = "NONE HALTED"' in text
        assert (
            'sub     = "none halted · " + (_h.unknown || 0) + " unknown · " + (_h.noKs || 0)'
            in text
        )

    def test_broker_paper_exposure_is_never_hidden_by_an_empty_paper_section(self):
        """MUST 3: bootDomainExposure returned on an empty paper section before the
        broker-paper block."""
        text = (PAGES / "risk.html").read_text()
        fn = text[text.index("function bootDomainExposure") : text.index("/* ── 2: equity curve")]
        assert 'App.renderEmpty(mount, "no exposure data")' not in fn
        assert fn.count("return;") == 2  # only the no-report and no-mount exits
        assert fn.index('"simulated paper: no sized exposure"') < fn.index(
            "r.by_venue.broker_paper"
        )

    def test_the_dq_row_states_its_basis(
        self, client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """MUST 2d: the label carries its basis, or why it is unknown."""
        etc = tmp_path / "etc_dq"
        etc.mkdir()
        (etc / "env").write_text("")
        (etc / "paper_nfl.toml").write_text("[risk]\nenforce_data_quality_halt = true\n")
        monkeypatch.setattr(books_mod, "ETC_SIBYL", etc)
        rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
        assert (rows["paper_nfl"]["dq_halt"], rows["paper_nfl"]["dq_halt_note"]) == (
            "enforced",
            "per the committed unit",
        )
        assert (
            rows["paper_weather_ensemble"]["dq_halt"],
            rows["paper_weather_ensemble"]["dq_halt_note"],
        ) == (
            "unknown",
            "config missing",
        )
        assert (
            rows["paper_copy_trader"]["dq_halt"],
            rows["paper_copy_trader"]["dq_halt_note"],
        ) == (
            "logged only",
            "its RiskManager is built without the flag",
        )
        for page in ("strategies.html", "settings.html"):
            assert "dq_halt_note" in (PAGES / page).read_text(), page

    def test_the_gross_exposure_panel_says_sized_books_only(self):
        dash = REPO / "deploy" / "observability" / "grafana" / "dashboards" / "sibyl-live.json"
        assert '"title": "Gross exposure % (sized books only)"' in dash.read_text()


class TestFold4:
    """B1 R4 (review_b1r4/ADJUDICATION_R4.md)."""

    def test_paper_cli_carries_the_four_state_status(
        self, reader: Any, monkeypatch: pytest.MonkeyPatch
    ):
        """MUST 2: `sibyl paper status` collapsed unknown to armed."""
        from sibyl.cli.paper_cli import _state_to_row, _summarize

        states = reader.read_paper_states()
        rows = [_state_to_row(s) for s in states]
        by_book = {s["book"]: r for s, r in zip(states, rows, strict=True)}
        assert by_book["mm_economics"]["kill_switch_status"] == "no kill switch"
        # K1+K2: the 30d ledger's latch is read from its trader's checkpoint; the
        # primary ledger (no trader.checkpoint_path) is the unknown one.
        assert by_book["equities_252d"]["kill_switch_status"] == "unknown"
        assert by_book["equities_30d"]["kill_switch_status"] == "ARMED"
        assert by_book["economics"]["kill_switch_status"] == "ARMED"  # CONTROL
        summ = _summarize(rows)
        statuses = [r["kill_switch_status"] for r in rows]
        assert summ["n_books_armed"] == statuses.count("ARMED") < len(rows) - summ["n_halted"]
        assert summ["n_books_unknown"] == statuses.count("unknown") >= 1
        assert summ["n_books_no_kill_switch"] == statuses.count("no kill switch") >= 2
        # Fold-5 SHOULD: the RENDERED table, not a source substring.
        from rich.console import Console

        from sibyl.cli import paper_cli

        def row(book: str, status: str) -> dict[str, Any]:
            return {"book": book, "domain": "x", "model_id": "m", "nav_cents": 0,
                    "day_pnl_cents": 0, "wk_pnl_cents": 0, "mo_pnl_cents": 0,
                    "n_positions": 0, "sharpe": None, "max_drawdown_pct": None,
                    "kill_switch_status": status}  # fmt: skip

        recorder = Console(record=True, width=240, color_system=None)
        monkeypatch.setattr(paper_cli, "console", recorder)
        paper_cli._render_table(
            [row("book-a", "ARMED"), row("book-u", "unknown"), row("book-n", "no kill switch"),
             row("book-h", "HALTED")]
        )  # fmt: skip
        lines = {ln.split()[1]: ln for ln in recorder.export_text().splitlines() if "book-" in ln}
        assert "armed" in lines["book-a"]
        for book, word in (
            ("book-u", "unknown"),
            ("book-n", "no kill switch"),
            ("book-h", "HALTED"),
        ):
            assert word in lines[book] and "armed" not in lines[book].replace(word, ""), book

    def test_an_execstart_continuation_is_not_a_directive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Logical lines, as systemd joins them: an ExecStart argument line that reads
        like a directive is never one, and the real units' multi-line ExecStart does
        not make them unknown."""
        from sibyl.monitoring.books import Book, dq_halt_mode

        etc = _dq_root(tmp_path, monkeypatch, link_deploy=False)
        user = tmp_path / "deploy" / "systemd-user"
        user.mkdir(parents=True)
        (etc / "x.toml").write_text("[risk]\n")
        (etc / "on.toml").write_text("[risk]\nenforce_data_quality_halt = true\n")
        (user / "sibyl-x.service").write_text(
            "[Service]\nWorkingDirectory=/home/sibyl/sibyl\nEnvironmentFile=/etc/sibyl/env\n"
            "ExecStart=/bin/sibyl run \\\n  Environment=SIBYL_CONFIG=/etc/sibyl/on.toml\n"
        )
        book = Book("x", "x", "X", "data/x.json", "sibyl-x", "/etc/sibyl/x.toml")
        assert dq_halt_mode(book, tmp_path) == "logged only"


class TestFold5:
    """B1 fold-4 delta panel (review_b1_fold4/ADJUDICATION.md): two unit forms systemd 257
    parses that _directives read wrongly (tau verified both with systemd-analyze on gmk)."""

    def _unit(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tail: str) -> Any:
        from sibyl.monitoring.books import Book

        etc = _dq_root(tmp_path, monkeypatch, link_deploy=False)
        units = tmp_path / "deploy" / "systemd-user"
        units.mkdir(parents=True, exist_ok=True)
        (etc / "x.toml").write_text("[risk]\n")
        (etc / "on.toml").write_text("[risk]\nenforce_data_quality_halt = true\n")
        (units / "sibyl-x.service").write_text(
            "[Service]\nWorkingDirectory=/home/sibyl/sibyl\nEnvironmentFile=/etc/sibyl/env\n" + tail
        )
        return Book("x", "x", "X", "data/x.json", "sibyl-x", "/etc/sibyl/x.toml")

    def test_a_spaced_key_resolves_like_the_canonical_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """systemd accepts `Environment =X=…` without a warning; _directives dropped it
        and resolved (None, None): a concrete wrong value."""
        from sibyl.monitoring.books import dq_halt_detail

        canonical = self._unit(
            tmp_path, monkeypatch, "Environment=SIBYL_CONFIG=/etc/sibyl/on.toml\n"
        )
        want = dq_halt_detail(canonical, tmp_path)
        assert want[0] == "enforced"  # CONTROL: the canonical form resolves
        units = tmp_path / "deploy" / "systemd-user"
        (units / "sibyl-x.service").write_text(
            "[Service]\nWorkingDirectory=/home/sibyl/sibyl\nEnvironmentFile=/etc/sibyl/env\n"
            "Environment =SIBYL_CONFIG=/etc/sibyl/on.toml\n"
        )
        assert dq_halt_detail(canonical, tmp_path) == want

    def test_a_continuation_at_eof_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """systemd parses a trailing `X=… \\` at EOF; it was silently dropped."""
        from sibyl.monitoring.books import UNIT_SYNTAX, dq_halt_detail

        book = self._unit(tmp_path, monkeypatch, "Environment=SIBYL_CONFIG=/etc/sibyl/on.toml \\")
        assert dq_halt_detail(book, tmp_path) == ("unknown", UNIT_SYNTAX)


class TestFold6:
    """B1 fold-6 (tau, 2026-10-14): no deploy path in src/ (check_hardcoded_paths). A
    trader resolves only when its unit's WorkingDirectory is the checkout this dashboard
    reads (``project_root``): its ``./sibyl.toml`` and relative paths are then that
    checkout's files. Any other directory is unknown from here: on a host that is not
    gmk, a resolved label was never real."""

    def _setup(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cwd: str) -> Path:
        from sibyl.config import loader

        etc = tmp_path / "etc"
        etc.mkdir()
        (etc / "env").write_text("FOO=1\n")
        monkeypatch.setattr(books_mod, "ETC_SIBYL", etc)
        monkeypatch.setattr(loader, "_USER_CONFIG", tmp_path / "no_user_config.toml")
        units = tmp_path / "deploy" / "systemd-user"
        units.mkdir(parents=True)
        (units / "sibyl-x.service").write_text(
            f"[Service]\nWorkingDirectory={cwd}\nEnvironmentFile=/etc/sibyl/env\n"
        )
        return etc

    def test_a_unit_running_in_another_checkout_is_unknown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from sibyl.monitoring.books import Book, dq_halt_detail

        etc = self._setup(tmp_path, monkeypatch, "/home/sibyl/sibyl")
        (etc / "x.toml").write_text("[risk]\n")
        book = Book("x", "x", "X", "data/x.json", "sibyl-x", "/etc/sibyl/x.toml")
        assert dq_halt_detail(book, tmp_path) == (
            "unknown",
            "it runs outside the checkout this dashboard reads",
        )

    def test_a_unit_running_in_this_checkout_resolves_and_reads_its_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from sibyl.monitoring.books import DQ_BASIS, Book, dq_halt_detail

        etc = self._setup(tmp_path, monkeypatch, str(tmp_path))
        (etc / "x.toml").write_text("[risk]\n")
        book = Book("x", "x", "X", "data/x.json", "sibyl-x", "/etc/sibyl/x.toml")
        assert dq_halt_detail(book, tmp_path) == ("logged only", DQ_BASIS)  # CONTROL
        # ./sibyl.toml is the trader's: this checkout's.
        (tmp_path / "sibyl.toml").write_text("[risk]\nenforce_data_quality_halt = true\n")
        assert dq_halt_detail(book, tmp_path) == ("enforced", DQ_BASIS)

    def test_a_relative_config_resolves_under_this_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from sibyl.monitoring.books import DQ_BASIS, Book, dq_halt_detail

        self._setup(tmp_path, monkeypatch, str(tmp_path))
        book = Book("x", "x", "X", "data/x.json", "sibyl-x", "configs/x.toml")
        assert dq_halt_detail(book, tmp_path) == ("unknown", "config missing")
        (tmp_path / "configs").mkdir()
        (tmp_path / "configs" / "x.toml").write_text("[risk]\nenforce_data_quality_halt = true\n")
        assert dq_halt_detail(book, tmp_path) == ("enforced", DQ_BASIS)
