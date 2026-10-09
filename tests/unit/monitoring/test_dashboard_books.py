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

import json
import re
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


def _copy_trader() -> dict[str, Any]:
    """The copy trader's own state: NO pnl_history (measured)."""
    return {
        "closed_trades": 3,
        "initial_equity_cents": 500_000,
        "kill_switch_active": False,
        "positions": {},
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


def _ocaml() -> dict[str, Any]:
    """The OCaml DX checkpoint: its pnl_tracker_state holds NO pnl_history (measured)."""
    return {
        "available_cents": 960_000,
        "cycle_count": 50,
        "greeks_snapshot": {},
        "kill_switch_state": {"triggered": False},
        "order_tracker_state": {},
        "pnl_tracker_state": {"initial_equity_cents": 1_000_000, "realized_pnl_cents": 0},
        "positions": [],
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
    return root


@pytest.fixture()
def gmk_root(tmp_path: Path) -> Path:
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


def _labels(body: str, family: str, label: str) -> set[str]:
    return set(re.findall(rf'^{family}\{{{label}="([^"]+)"\}}', body, re.M))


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

        # /metrics: one series per book with state, on every per-book family.
        body = client.get("/metrics").text
        assert _labels(body, "sibyl_heartbeat_age_seconds", "domain") - {"live_trader"} == set(
            STATEFUL
        )
        assert _labels(body, "sibyl_account_nav_usd", "domain") == set(STATEFUL)
        assert _labels(body, "sibyl_open_positions_count", "domain") == set(STATEFUL)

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
    "mlb": ("/etc/sibyl/paper-mlb.toml", "data/paper_mlb_state.json"),
    "nhl": ("/etc/sibyl/paper_nhl.toml", "data/paper_nhl_state.json"),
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
        assert len(BOOKS) == 20  # the plan said 16; measured 20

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
        assert {b.key for b in RETIRED_BOOKS if b.unit in retired_units} == {"crypto"}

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
#: (ocaml/lib and ocaml/bin; the OCaml tests read it too).
IPC_HALT_READERS = {"ocaml/lib/trading/trader.ml"}

_IS_HALTED = re.compile(
    r"strategy_kill_switch\s+import\s*\(?[^)]*?\bis_halted\b"
    r"|\bsks\.is_halted\(|strategy_kill_switch\.is_halted\(",
    re.S,
)
_HALT_DIR = re.compile(r'"kill_switches"')


class TestHalt:
    def test_tripwire_every_strategy_halt_reader_is_classified(self):
        found = set()
        for path in sorted((REPO / "src" / "sibyl").rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            if rel == "src/sibyl/monitoring/strategy_kill_switch.py":
                continue
            text = path.read_text(encoding="utf-8")
            if _IS_HALTED.search(text) or _HALT_DIR.search(text):
                found.add(rel)
        assert found == set(STRATEGY_HALT_READERS), (
            "a strategy halt reader appeared or went: classify it here and update "
            "books.BOOKS halt_reader for every book it acts on"
        )

    def test_tripwire_every_ipc_halt_reader_is_classified(self):
        found = {
            p.relative_to(REPO).as_posix()
            for top in ("lib", "bin")
            for p in (REPO / "ocaml" / top).rglob("*.ml")
            if "/_build/" not in p.as_posix()
            and "Bridge.read_halt" in p.read_text(encoding="utf-8", errors="replace")
        }
        found |= {
            p.relative_to(REPO).as_posix()
            for p in (REPO / "src" / "sibyl").rglob("*.py")
            if re.search(r"\.read_halt\(", p.read_text(encoding="utf-8"))
        }
        assert found == IPC_HALT_READERS

    def test_no_reader_acts_on_a_book(self):
        acting = [keys[1:] for keys in STRATEGY_HALT_READERS.values() if keys[0] == "acts"]
        for keys in acting:
            for key in keys:
                assert book_for_strategy(key) is None, key

    def test_each_books_halt_reader_follows_from_what_its_unit_runs(self):
        """``sibyl run`` (LiveTrader) and ``sibyl copy run`` go through
        RiskManager.check_signal, which reads the data-quality halt; the Python scripts
        use no RiskManager; the OCaml binary polls the IPC halt.json."""
        for book in BOOKS:
            start = _exec_start(book.unit)
            if "main.exe" in start:
                want = HALT_READER_IPC
            elif "/bin/sibyl run " in start or "/bin/sibyl copy run " in start:
                want = HALT_READER_DQ
            else:
                assert re.search(r"/bin/python\s+scripts/\w+\.py", start), start
                want = HALT_READER_NONE
            assert book.halt_reader == want, book.key
        assert [b.key for b in BOOKS if b.halt_reader == HALT_READER_IPC] == ["dx"]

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
            ("nhl", HALT_READER_DQ, HALT_WRITTEN_NO_EFFECT),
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

    def test_the_risk_report_counts_the_alpaca_account_and_each_ledger_once(self, client: Any):
        report = client.get("/api/risk-report").json()
        ledgers = [b for b in BOOKS if b.parser == LEDGER]
        # Each ledger holds AAPL 10 sh @ $150 (cents); the Alpaca account marks SPY at
        # 510_000c; each tracker book holds 5 contracts at 40c; the copy trader and DX
        # hold nothing.
        trackers = [
            b
            for b in BOOKS
            if b.parser == TRACKER and b.state_file and b.key not in ("copy_trader", "equities")
        ]
        assert report["domain_exposure"]["equities"] == len(ledgers) * 150_000 + 510_000 + 200
        assert report["position_count"] == len(ledgers) + 1 + len(trackers)

    def test_metrics_exposure_and_realized_follow_each_books_schema(self, client: Any):
        body = client.get("/metrics").text

        def value(line: str) -> float | None:
            m = re.search(rf"^{re.escape(line)} (\S+)$", body, re.M)
            return float(m.group(1)) if m else None

        # The Alpaca account: its own market_value_cents; a ledger: shares x mark.
        assert value('sibyl_gross_exposure_usd{domain="equities"}') == 5_100.0
        assert value('sibyl_gross_exposure_usd{domain="equities_30d"}') == 1_500.0
        assert value('sibyl_gross_exposure_usd{domain="economics"}') == 2.0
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

    def test_llm_tools_reads_each_book_by_its_parser_and_honours_its_halt(self, client: Any):
        from sibyl.monitoring import llm_tools

        client.post("/api/portal/halt-strategy", json={"strategy": "paper_economics"})
        rows = {r["name"]: r for r in llm_tools.list_active_strategies()}
        assert rows["economics"]["armed"] is False
        assert rows["nhl"]["armed"] is True
        assert rows["equities_30d"]["open_positions"] == 1  # the ledger's holdings
        assert rows["dx"]["open_positions"] == 0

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
        assert rows["paper_nhl"]["halted"] is False  # a CONTROL: an untripped book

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
