"""Tests for ops dashboard — data reader, metrics, API, CLI."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from sibyl.monitoring.ops_dashboard import DashboardDataReader, _compute_metrics

# ============================================================
# Fixtures
# ============================================================


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """Minimal project root with data/, models/, research/."""
    (tmp_path / "data").mkdir()
    (tmp_path / "logs" / "trading").mkdir(parents=True)
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def reader(project_root: Path, tmp_path: Path) -> DashboardDataReader:
    ipc_dir = tmp_path / "ipc"
    ipc_dir.mkdir()
    return DashboardDataReader(project_root, ipc_dir=ipc_dir, cache_ttl_s=0.1)


# The default books the version-numbered calls write. These were invented crypto-era
# ``paper_state_v<N>.json`` files; since B1 a book is a row of the book table
# (sibyl.monitoring.books), so the fixture writes real book files instead.
# mlb and nhl were these two until their books retired (2026-11-28).
_VERSION_FILES = {11: "paper_futures_state.json", 12: "paper_weather_ensemble_state.json"}


def _write_paper_state(
    data_dir: Path,
    version: int,
    *,
    filename: str | None = None,
    cash_cents: int = 1_000_000,
    realized_pnl_cents: int = 0,
    trade_count: int = 0,
    winning_trades: int = 0,
    pnl_history: list[dict] | None = None,
    **extra: Any,
) -> Path:
    state: dict[str, Any] = {
        "initial_equity_cents": 1_000_000,
        "cash_cents": cash_cents,
        "realized_pnl_cents": realized_pnl_cents,
        "unrealized_pnl_cents": 0,
        "day_start_equity_cents": 1_000_000,
        "trade_count": trade_count,
        "winning_trades": winning_trades,
        "positions": {},
        "start_time": "2026-02-28T00:00:00+00:00",
        "pnl_history": pnl_history or [],
    }
    state.update(extra)
    fname = filename or _VERSION_FILES[version]
    path = data_dir / fname
    path.write_text(json.dumps(state))
    return path


def _write_trades_jsonl(log_dir: Path, events: list[dict]) -> Path:
    path = log_dir / "trades.jsonl"
    with open(path, "w") as f:
        for ev in events:
            f.write(json.dumps(ev) + "\n")
    return path


# ============================================================
# DashboardDataReader — paper states
# ============================================================


class TestReadPaperStates:
    def test_reads_valid_states(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(
            project_root / "data",
            11,
            cash_cents=1_050_000,
            realized_pnl_cents=50_000,
            trade_count=100,
            winning_trades=60,
        )
        _write_paper_state(
            project_root / "data",
            12,
            cash_cents=980_000,
            realized_pnl_cents=-20_000,
            trade_count=50,
            winning_trades=20,
        )

        states = reader.read_paper_states()
        assert len(states) == 2
        # The book table's display order; a tracker book's version is its key.
        assert states[0]["version"] == "futures"
        assert states[1]["version"] == "weather_ensemble"
        assert states[0]["total_pnl_cents"] == 50_000
        assert states[0]["win_rate"] == 60.0
        assert states[1]["total_pnl_cents"] == -20_000

    def test_empty_data_dir(self, reader: DashboardDataReader):
        assert reader.read_paper_states() == []

    def test_corrupt_json_is_its_own_unreadable_row(
        self, reader: DashboardDataReader, project_root: Path
    ):
        """A file that exists and does not decode is never "no file" (R1 fold-6): it
        was silently dropped, so a NAV recorded without it read as whole."""
        _write_paper_state(project_root / "data", 11, trade_count=5)
        (project_root / "data" / "paper_weather_ensemble_state.json").write_text("{bad json")

        states = {s["book"]: s for s in reader.read_paper_states()}
        assert sorted(states) == ["futures", "weather_ensemble"]
        assert "state_unreadable" not in states["futures"]
        bad = states["weather_ensemble"]
        assert bad["state_unreadable"] == "state unreadable (StateUndecodable)"
        assert "equity_cents" not in bad

    def test_pnl_percentage(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(project_root / "data", 11, realized_pnl_cents=50_000)
        states = reader.read_paper_states()
        assert states[0]["total_pnl_pct"] == pytest.approx(5.0)

    def test_futures_state_discovered(self, reader: DashboardDataReader, project_root: Path):
        """Futures paper state shows up on the dashboard (registry coverage).

        Without this entry the dashboard had no row for the new futures
        paper trader enabled 2026-05-24. The check is per-filename
        because the discovery loop reads ``_PAPER_STATE_REGISTRY`` directly.
        """
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_futures_state.json",
            cash_cents=10_050_000,
            realized_pnl_cents=50_000,
            trade_count=2,
            winning_trades=1,
        )
        states = reader.read_paper_states()
        futures_rows = [s for s in states if s.get("domain") == "futures"]
        assert len(futures_rows) == 1, "futures row missing from dashboard discovery"
        assert futures_rows[0]["label"] == "Futures"
        assert futures_rows[0]["file"] == "paper_futures_state.json"
        assert futures_rows[0]["total_pnl_cents"] == 50_000

    def test_equities_horizon_variants_discovered(
        self, reader: DashboardDataReader, project_root: Path
    ):
        """CRITICAL-3: paper_equities_<horizon>_state.json files are visible.

        These start with `paper_equities_`, not `paper_state_`, and aren't in
        the registry — the old globs never matched them, so the horizon-soak
        books were invisible on every surface.
        """
        data = project_root / "data"
        # The bare paper_equities_state.json was retired 2026-06-04 (orphan zombie
        # book) — it must NOT be discovered even though it's on disk.
        _write_paper_state(data, 0, filename="paper_equities_state.json", realized_pnl_cents=10_000)
        _write_paper_state(
            data, 0, filename="paper_equities_250d_state.json", realized_pnl_cents=25_000
        )
        _write_paper_state(
            data, 0, filename="paper_equities_120d_state.json", realized_pnl_cents=12_000
        )
        states = reader.read_paper_states()
        eq_rows = {s["file"]: s for s in states if s.get("domain") == "equities"}
        # Only the horizon cohort books are discovered; the bare orphan is gone.
        assert set(eq_rows) == {
            "paper_equities_250d_state.json",
            "paper_equities_120d_state.json",
        }
        assert eq_rows["paper_equities_250d_state.json"]["label"] == "Equities 250d"
        assert eq_rows["paper_equities_120d_state.json"]["label"] == "Equities 120d"
        assert "paper_equities_state.json" not in eq_rows  # retired orphan

    def test_equities_value_ledger_shows_real_nav(
        self, reader: DashboardDataReader, project_root: Path
    ):
        """The equities horizon book reads the value LEDGER, not the residual.

        Audit 2026-06-06: the dashboard showed every equities book at
        $0.00 / 0 pos / "—" because it read the ADR-013 residual snapshot
        (realized-only, NO equity). The real NAV + 20-holding book lives in
        ``equities_value_<H>d_ledger.json``. The ledger-first path must show
        the real NAV and suppress the residual duplicate.
        """
        data = project_root / "data"
        # 250d HAS a value ledger → must show real NAV, residual suppressed.
        (data / "equities_value_250d_ledger.json").write_text(
            json.dumps(
                {
                    "cash": 4_972.10,
                    "holdings": {
                        "AAPL": {"shares": 10.0, "entry_price": 200.0, "entry_date": "2026-01-02"},
                        "MSFT": {"shares": 5.0, "entry_price": 400.0, "entry_date": "2026-01-02"},
                    },
                    "nav_history": [
                        {
                            "date": "2026-01-02",
                            "ts": "2026-01-02T21:00:00+00:00",
                            "nav": 24_000.00,
                            "cash": 0.0,
                            "n_holdings": 2,
                        },
                        {
                            "date": "2026-06-04",
                            "ts": "2026-06-04T21:00:00+00:00",
                            "nav": 25_100.00,
                            "cash": 4_972.10,
                            "n_holdings": 2,
                        },
                        {
                            "date": "2026-06-05",
                            "ts": "2026-06-05T21:00:00+00:00",
                            "nav": 25_029.50,
                            "cash": 4_972.10,
                            "n_holdings": 2,
                        },
                    ],
                    "realized_cents": 12_345,
                    "max_holding_days": 250,
                    "model_dir": "models/equities_v7",
                }
            )
        )
        # The matching residual snapshot ($0 equity) sits alongside it.
        _write_paper_state(
            data, 0, filename="paper_equities_250d_state.json", realized_pnl_cents=12_345
        )
        # 120d has NO ledger → still surfaces via its residual snapshot.
        _write_paper_state(
            data, 0, filename="paper_equities_120d_state.json", realized_pnl_cents=8_000
        )

        states = reader.read_paper_states()
        eq_rows = {s["file"]: s for s in states if s.get("domain") == "equities"}

        # 250d comes from the ledger, NOT the residual — exactly one 250d row.
        assert "equities_value_250d_ledger.json" in eq_rows
        assert "paper_equities_250d_state.json" not in eq_rows  # residual suppressed
        row = eq_rows["equities_value_250d_ledger.json"]
        assert row["label"] == "Equities 250d"
        assert row["equity_cents"] == 2_502_950  # 25_029.50 NAV → cents
        assert row["cash_cents"] == 497_210
        assert row["open_positions"] == 2
        assert set(row["positions"]) == {"AAPL", "MSFT"}
        assert row["realized_pnl_cents"] == 12_345
        # total P&L vs first NAV snapshot (24_000 → 25_029.50)
        assert row["total_pnl_cents"] == 102_950
        # Audit 2026-06-09 F#12: pnl_history entries carry ts (Live-page age
        # derivation), version comes from the ledger model_dir basename, the
        # risk metrics are computed (not omitted), and win_rate is honest
        # None — not a hardcoded 0 pinning WIN% at 0% forever.
        assert [p["ts"] for p in row["pnl_history"]] == [
            "2026-01-02T21:00:00+00:00",
            "2026-06-04T21:00:00+00:00",
            "2026-06-05T21:00:00+00:00",
        ]
        assert row["version"] == "equities_v7"
        assert row["win_rate"] is None
        assert row["winning_trades"] is None
        assert row["sharpe"] is not None  # 3 nav points → 2 returns → computable
        assert row["max_drawdown_pct"] == pytest.approx(0.28, abs=0.01)  # 25_100 → 25_029.50 dip
        assert row["trade_count"] == 3  # rebalance cycles = nav_history length

        # 120d (no ledger) still visible via residual.
        assert "paper_equities_120d_state.json" in eq_rows
        assert eq_rows["paper_equities_120d_state.json"]["label"] == "Equities 120d"

    def test_equities_value_ledger_unpriced_falls_back_to_residual(
        self, reader: DashboardDataReader, project_root: Path
    ):
        """An empty/unpriced ledger (no NAV yet) lets the residual show instead."""
        data = project_root / "data"
        (data / "equities_value_250d_ledger.json").write_text(
            json.dumps({"cash": 25_000.0, "holdings": {}, "nav_history": [], "realized_cents": 0})
        )
        _write_paper_state(
            data, 0, filename="paper_equities_250d_state.json", realized_pnl_cents=500
        )
        states = reader.read_paper_states()
        eq_rows = {s["file"]: s for s in states if s.get("domain") == "equities"}
        # Ledger had no NAV → parser returned None → residual is the visible row.
        assert "equities_value_250d_ledger.json" not in eq_rows
        assert "paper_equities_250d_state.json" in eq_rows

    def test_bare_equities_value_ledger_is_the_252d_book(
        self, reader: DashboardDataReader, project_root: Path
    ):
        """The primary 252d book's bare ledger is discovered + the stub suppressed.

        Audit 2026-06-09 F#11: configs/paper_equities.toml writes
        ``data/equities_value_ledger.json`` (no horizon token), which the
        ``equities_value_*d_ledger.json`` glob can't match — the 252d row fell
        through to the ADR-013 residual stub and showed NAV $2.49 / 0 pos.
        The horizon label must come from the ledger's ``max_holding_days``.
        """
        data = project_root / "data"
        (data / "equities_value_ledger.json").write_text(
            json.dumps(
                {
                    "cash": 2_410.57,
                    "holdings": {
                        "BR": {"shares": 8.0, "entry_price": 154.18, "entry_date": "2026-06-05"},
                    },
                    "nav_history": [
                        {
                            "date": "2026-06-08",
                            "ts": "2026-06-08T13:22:16+00:00",
                            "nav": 25_034.06,
                            "cash": 2_046.75,
                            "n_holdings": 1,
                        },
                        {
                            "date": "2026-06-09",
                            "ts": "2026-06-09T13:22:24+00:00",
                            "nav": 24_929.15,
                            "cash": 2_410.57,
                            "n_holdings": 1,
                        },
                    ],
                    "realized_cents": 249,
                    "max_holding_days": 252,
                    "model_dir": "models/equities_v7",
                }
            )
        )
        # The ADR-013 residual stub the strategy writes alongside the ledger.
        (data / "paper_equities_252d_state.json").write_text(
            json.dumps(
                {
                    "realized_pnl_cents": 249,
                    "max_holding_days": 252,
                    "ts": "2026-06-09T13:22:24+00:00",
                    "source": "equities_value_residual",
                }
            )
        )

        states = reader.read_paper_states()
        eq_rows = {s["file"]: s for s in states if s.get("domain") == "equities"}
        # Exactly ONE 252d row, sourced from the bare ledger.
        assert set(eq_rows) == {"equities_value_ledger.json"}
        row = eq_rows["equities_value_ledger.json"]
        assert row["label"] == "Equities 252d"
        assert row["equity_cents"] == 2_492_915  # 24_929.15 NAV → cents, NOT 249
        assert row["open_positions"] == 1
        assert row["realized_pnl_cents"] == 249
        assert row["version"] == "equities_v7"
        assert row["pnl_history"][-1]["ts"] == "2026-06-09T13:22:24+00:00"

    def test_win_rate_uses_closing_trades_denominator(
        self, reader: DashboardDataReader, project_root: Path
    ):
        """CRITICAL-2: win-rate divides by closing trades, not all fills.

        2 wins / 4 closing trades = 50%, even though 100 total fills (mostly
        opens) were logged. The old denominator (trade_count) made the rate
        meaningless for the equities book.
        """
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_equities_250d_state.json",
            trade_count=100,
            winning_trades=2,
            closing_trades=4,
        )
        states = reader.read_paper_states()
        eq = next(s for s in states if s["file"] == "paper_equities_250d_state.json")
        assert eq["win_rate"] == 50.0  # 2/4, not 2/100


# ============================================================
# DashboardDataReader — trade logs
# ============================================================


class TestReadTradeLog:
    def test_reads_jsonl(self, reader: DashboardDataReader, project_root: Path):
        events = [
            {
                "timestamp": "2026-02-28T01:00:00+00:00",
                "event": "signal",
                "data": {"contract_id": "C1"},
            },
            {
                "timestamp": "2026-02-28T02:00:00+00:00",
                "event": "fill",
                "data": {"contract_id": "C1"},
            },
        ]
        _write_trades_jsonl(project_root / "logs" / "trading", events)

        trades = reader.read_trade_log()
        assert len(trades) == 2
        assert trades[0]["event"] == "fill"  # sorted desc by timestamp

    def test_empty_log(self, reader: DashboardDataReader):
        trades = reader.read_trade_log()
        assert trades == []

    def test_limit_respected(self, reader: DashboardDataReader, project_root: Path):
        events = [
            {"timestamp": f"2026-02-28T{i:02d}:00:00+00:00", "event": "signal", "data": {}}
            for i in range(20)
        ]
        _write_trades_jsonl(project_root / "logs" / "trading", events)

        trades = reader.read_trade_log(limit=5)
        assert len(trades) == 5

    def test_versioned_log_dirs(self, reader: DashboardDataReader, project_root: Path):
        v11_dir = project_root / "logs" / "trading_v11"
        v11_dir.mkdir()
        events = [
            {
                "timestamp": "2026-02-28T01:00:00+00:00",
                "event": "fill",
                "data": {"contract_id": "VERSIONTEST"},
            },
        ]
        _write_trades_jsonl(v11_dir, events)

        trades = reader.read_trade_log()
        assert len(trades) == 1
        assert trades[0]["data"]["contract_id"] == "VERSIONTEST"

    def test_corrupt_line_skipped(self, reader: DashboardDataReader, project_root: Path):
        path = project_root / "logs" / "trading" / "trades.jsonl"
        path.write_text('{"event":"ok","timestamp":"2026-02-28T01:00:00+00:00","data":{}}\n{bad\n')

        trades = reader.read_trade_log()
        assert len(trades) == 1

    def test_fills_in_versioned_dir_not_starved_by_base(
        self, reader: DashboardDataReader, project_root: Path
    ):
        # Regression: the base logs/trading dir is often a flood of fill-less
        # equity_snapshot rows. The old code read it first and `break`-ed once
        # scan_limit was filled, never reaching the fill-rich versioned dir — so
        # the Live fills tape was permanently empty. Base = 1100 snapshots (over
        # the ~1000 scan_limit), v11 = 3 fills; all 3 fills must still surface.
        base_events = [
            {"timestamp": f"2026-02-28T00:00:{i:04d}+00:00", "event": "equity_snapshot", "data": {}}
            for i in range(1100)
        ]
        _write_trades_jsonl(project_root / "logs" / "trading", base_events)
        v11 = project_root / "logs" / "trading_v11"
        v11.mkdir()
        _write_trades_jsonl(
            v11,
            [
                {
                    "timestamp": f"2026-02-28T03:00:0{i}+00:00",
                    "event": "fill",
                    "data": {"contract_id": f"FILL{i}", "price_cents": 50, "side": "yes"},
                }
                for i in range(3)
            ],
        )
        fills = [t for t in reader.read_trade_log() if t.get("event") == "fill"]
        assert len(fills) == 3

    def test_events_filter_returns_only_fills_even_when_buried(
        self, reader: DashboardDataReader, project_root: Path
    ):
        # The Live tape queries events={"fill"}: a few fills behind a wall of
        # recent signal rows must still surface (when a book is halted the most
        # recent events are all signal/order, so an unfiltered top-N has no fills).
        events = [
            {
                "timestamp": f"2026-02-28T00:00:0{i}+00:00",
                "event": "fill",
                "data": {"contract_id": f"F{i}", "price_cents": 50, "side": "yes"},
            }
            for i in range(3)
        ] + [
            {
                "timestamp": f"2026-02-28T01:{i // 60:02d}:{i % 60:02d}+00:00",
                "event": "signal",
                "data": {},
            }
            for i in range(800)
        ]
        _write_trades_jsonl(project_root / "logs" / "trading", events)
        only_fills = reader.read_trade_log(limit=30, events={"fill"})
        assert len(only_fills) == 3
        assert all(t["event"] == "fill" for t in only_fills)

    def test_weather_v2_dir_globbed(self, reader: DashboardDataReader, project_root: Path):
        # trading_weather_v2 must be picked up — the old glob `trading_v*` missed
        # it (it starts `trading_w…`); the fix globs `trading_*`.
        wdir = project_root / "logs" / "trading_weather_v2"
        wdir.mkdir()
        _write_trades_jsonl(
            wdir,
            [
                {
                    "timestamp": "2026-02-28T01:00:00+00:00",
                    "event": "fill",
                    "data": {"contract_id": "WX"},
                }
            ],
        )
        trades = reader.read_trade_log()
        assert any(t.get("data", {}).get("contract_id") == "WX" for t in trades)


# ============================================================
# DashboardDataReader — model registry
# ============================================================


class TestReadModelRegistry:
    def test_reads_registry(self, reader: DashboardDataReader, project_root: Path):
        registry = {
            "crypto_v11": {
                "domain": "crypto",
                "version": 11,
                "status": "production",
                "n_features": 31,
                "metrics": {"accuracy": 0.8745, "auc": 0.963},
                "trained_at": "2026-02-20T00:00:00+00:00",
            },
            "nfl_v3": {
                "domain": "nfl",
                "version": 3,
                "status": "production",
                "n_features": 418,
                "metrics": {"accuracy": 0.618, "auc": 0.661},
            },
        }
        (project_root / "models" / "registry.json").write_text(json.dumps(registry))

        models = reader.read_model_registry()
        assert len(models) == 2
        crypto = next(m for m in models if m["model_id"] == "crypto_v11")
        assert crypto["auc"] == 0.963
        assert crypto["status"] == "production"

    def test_missing_registry(self, reader: DashboardDataReader):
        assert reader.read_model_registry() == []

    def test_reads_pg_when_backend_pg(
        self, reader: DashboardDataReader, project_root: Path, monkeypatch
    ):
        # backend=pg → read PG (source of truth), NOT the JSON file. Write a
        # different JSON to prove PG wins.
        from dataclasses import dataclass, field

        (project_root / "models" / "registry.json").write_text(
            json.dumps({"stale_json": {"domain": "x", "status": "deprecated", "metrics": {}}})
        )
        monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "pg")

        @dataclass
        class _E:
            model_id: str
            domain: str = "crypto"
            version: int = 16
            status: str = "production"
            n_features: int = 53
            metrics: dict = field(default_factory=lambda: {"accuracy": 0.84})
            trained_at: str = "2026-06-01T00:00:00+00:00"
            description: str = ""

        class _Reg:
            def list_all(self):
                return [_E(model_id="crypto_v16b")]

        monkeypatch.setattr("sibyl.models.registry.ModelRegistry", _Reg)
        reader._pg_registry_cache = None
        models = reader.read_model_registry()
        assert {m["model_id"] for m in models} == {"crypto_v16b"}  # PG, not stale JSON
        assert next(m for m in models if m["model_id"] == "crypto_v16b")["accuracy"] == 0.84

    def test_pg_falls_back_to_json_on_error(
        self, reader: DashboardDataReader, project_root: Path, monkeypatch
    ):
        (project_root / "models" / "registry.json").write_text(
            json.dumps({"json_fallback": {"domain": "x", "status": "production", "metrics": {}}})
        )
        monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "pg")

        class _Reg:
            def list_all(self):
                raise RuntimeError("PG down")

        monkeypatch.setattr("sibyl.models.registry.ModelRegistry", _Reg)
        reader._pg_registry_cache = None
        models = reader.read_model_registry()
        assert {m["model_id"] for m in models} == {"json_fallback"}  # graceful JSON fallback

    def test_parse_surfaces_tags_and_derives_dl_expert_type(self):
        # Models page TYPE column was all "—" because the row dict never carried
        # tags and model_type was almost always absent. dl_expert-tagged models
        # must surface tags=["dl_expert"] and model_type="dl_expert".
        rows = DashboardDataReader._parse_model_registry_dict(
            {
                "crypto_wavenet_v17": {
                    "domain": "crypto",
                    "status": "experimental",
                    "tags": ["dl_expert"],
                    "metrics": {},
                },
                "equities_v7": {
                    "domain": "equities",
                    "status": "production",
                    "metrics": {"rank_ic": 0.139},
                },
            }
        )
        by_id = {r["model_id"]: r for r in rows}
        assert by_id["crypto_wavenet_v17"]["tags"] == ["dl_expert"]
        assert by_id["crypto_wavenet_v17"]["model_type"] == "dl_expert"
        # Non-DL ranker: no tags, model_type stays None (frontend derives "ranker"
        # from rank_ic), and tags is an empty list (never missing).
        assert by_id["equities_v7"]["tags"] == []
        assert by_id["equities_v7"]["model_type"] is None


# ============================================================
# DashboardDataReader — IPC status
# ============================================================


class TestReadIpcStatus:
    def test_missing_ipc_files(self, reader: DashboardDataReader):
        result = reader.read_ipc_status()
        assert result["active_files"] == 0
        assert len(result["files"]) == 10  # 10 known IPC files

    def test_present_ipc_file(self, reader: DashboardDataReader):
        ipc_dir = reader.ipc_dir
        data = {"direction": "bull", "updated_at": "2026-02-28T00:00:00Z"}
        (ipc_dir / "vol_regime.json").write_text(json.dumps(data))

        result = reader.read_ipc_status()
        assert result["active_files"] == 1
        vol = next(f for f in result["files"] if f["file"] == "vol_regime.json")
        assert vol["exists"] is True
        assert "age_seconds" in vol

    def test_stale_detection(self, reader: DashboardDataReader):
        ipc_dir = reader.ipc_dir
        path = ipc_dir / "metrics.json"
        path.write_text("{}")
        # Backdate mtime by 10 minutes
        import os

        old_time = time.time() - 600
        os.utime(path, (old_time, old_time))

        result = reader.read_ipc_status()
        metrics = next(f for f in result["files"] if f["file"] == "metrics.json")
        assert metrics["stale"] is True

    def test_ipc_files_carry_category(self, reader: DashboardDataReader):
        """Audit 2026-05-01: required vs conditional categorization
        keeps the live page from rendering operationally-expected
        absence as a red 'missing' badge."""
        result = reader.read_ipc_status()

        # These are the runtime-required IPC files: missing = real outage.
        required = {
            "heartbeat.json",
            "portfolio_greeks.json",
            "options_chain.json",
            "options_market_data.json",
        }
        # These are conditional: only written when the corresponding
        # subsystem is active. Missing = "subsystem not engaged" = normal.
        # contract_edges.json is conditional: off by design in ADR-002
        # live mode (edge scanner not active when live-routing equities).
        conditional = {
            "contract_edges.json",
            "halt.json",
            "vol_regime.json",
            "vol_arb_status.json",
            "hedge_weights.json",
            "metrics.json",
        }

        for entry in result["files"]:
            assert "category" in entry, f"{entry['file']} missing category"
            if entry["file"] in required:
                assert entry["category"] == "required", entry
            elif entry["file"] in conditional:
                assert entry["category"] == "conditional", entry


# ============================================================
# DashboardDataReader — data freshness
# ============================================================


class TestReadDataFreshness:
    """Audit 2026-05-01: each source carries warn_threshold_s +
    cadence_label, and the result is severity-sorted (stale → fresh)
    so the live page operator scans top→bottom for problems."""

    def test_source_carries_warn_threshold_and_cadence(self, reader: DashboardDataReader) -> None:
        result = reader.read_data_freshness()
        assert "sources" in result
        for s in result["sources"]:
            assert "threshold_s" in s
            assert "warn_threshold_s" in s
            # warn is 75% of stale threshold
            assert s["warn_threshold_s"] == int(s["threshold_s"] * 0.75)
            assert "cadence_label" in s
            assert s["cadence_label"] in ("minute", "hourly", "daily", "weekly")

    def test_aggregate_counters(self, reader: DashboardDataReader) -> None:
        result = reader.read_data_freshness()
        assert "stale_count" in result
        assert "warn_count" in result
        assert "total" in result
        assert result["total"] == len(result["sources"])

    def test_severity_sorted(self, reader: DashboardDataReader) -> None:
        """Stale sources must appear before non-stale, then by warn band."""
        result = reader.read_data_freshness()
        sources = result["sources"]
        # Walk the list and verify severity is monotone non-decreasing.
        prev_severity = -1
        for s in sources:
            if s.get("stale"):
                sev = 0
            elif (s.get("age_s") or 0) > s["warn_threshold_s"]:
                sev = 1
            else:
                sev = 2
            assert sev >= prev_severity, (
                f"out-of-order severity: {s['name']} sev={sev} after sev={prev_severity}"
            )
            prev_severity = sev


def test_cadence_label_buckets() -> None:
    from sibyl.monitoring.ops_dashboard import _cadence_label

    assert _cadence_label(60) == "minute"
    assert _cadence_label(600) == "minute"
    assert _cadence_label(3600) == "hourly"
    assert _cadence_label(7200) == "hourly"
    assert _cadence_label(86400) == "daily"
    assert _cadence_label(604800) == "weekly"


# ============================================================
# Audit R-P2-5 — five-state freshness classification
# ============================================================


class TestFreshnessState:
    """`_freshness_state` distinguishes writer-dead from writer-empty (sidecar
    shows zero rows produced) from missing — the visual distinction the
    operator needs to triage between "writer is broken" and "writer is fine
    but upstream API returned nothing"."""

    def _state(self, **kwargs):
        from sibyl.monitoring.ops_dashboard import _freshness_state

        return _freshness_state(**kwargs)

    def test_fresh_within_warn_band(self):
        assert (
            self._state(age_s=60, threshold_s=3600, warn_threshold_s=2700, sidecar=None) == "fresh"
        )

    def test_warn_above_warn_threshold_below_stale(self):
        assert (
            self._state(age_s=3000, threshold_s=3600, warn_threshold_s=2700, sidecar=None) == "warn"
        )

    def test_stale_above_stale_threshold(self):
        # Audit 2026-05-24 §2.1: stale boundary now uses
        # `STALE_GRACE_FACTOR=1.5` (threshold × 1.5). 4000s on a 3600s
        # threshold is only 1.11× — within grace, so the cell is `warn`,
        # not `stale`. Going to 6000s (1.67×) puts us past grace.
        assert (
            self._state(age_s=6000, threshold_s=3600, warn_threshold_s=2700, sidecar=None)
            == "stale"
        )

    def test_warn_within_grace_band(self):
        # Regression guard for §2.1: pre-fix, any age > threshold returned
        # `stale` (the bug that painted ~17 cells red every day). Post-fix,
        # the grace band (threshold..threshold×1.5) returns `warn`.
        assert (
            self._state(age_s=4000, threshold_s=3600, warn_threshold_s=2700, sidecar=None) == "warn"
        )

    def test_writer_empty_takes_precedence_over_warn_when_both_zero(self):
        # Sidecar shows the writer ran with zero rows AND zero tickers —
        # writer-empty even though age is in the warn band (since the
        # contents are the real signal).
        sidecar = {
            "checked_at": "2026-05-15T06:48:17+00:00",
            "tickers_with_signals": 0,
            "global_records_seen": 0,
        }
        assert (
            self._state(age_s=3000, threshold_s=3600, warn_threshold_s=2700, sidecar=sidecar)
            == "writer-empty"
        )

    def test_writer_empty_does_not_fire_when_either_field_missing(self):
        # Backwards-compat: older sidecars without `global_records_seen`
        # must NOT trip writer-empty (only one of two zero counters).
        sidecar = {
            "checked_at": "2026-05-15T06:48:17+00:00",
            "tickers_with_signals": 0,
            # global_records_seen omitted
        }
        assert (
            self._state(age_s=60, threshold_s=3600, warn_threshold_s=2700, sidecar=sidecar)
            == "fresh"
        )

    def test_writer_empty_does_not_fire_when_either_field_nonzero(self):
        # If the writer wrote ≥1 record, it's not empty even if other
        # counters are zero. Either-both-zero rule prevents false flags.
        sidecar = {
            "tickers_with_signals": 0,
            "global_records_seen": 5,
        }
        assert (
            self._state(age_s=60, threshold_s=3600, warn_threshold_s=2700, sidecar=sidecar)
            == "fresh"
        )

    def test_stale_takes_precedence_over_writer_empty(self):
        # If we're past the stale threshold, writer-dead is the more
        # important signal — the writer hasn't run AT ALL recently, so
        # the empty-rows signal from a prior run is moot.
        sidecar = {"tickers_with_signals": 0, "global_records_seen": 0}
        assert (
            self._state(age_s=10_000, threshold_s=3600, warn_threshold_s=2700, sidecar=sidecar)
            == "stale"
        )


# ============================================================
# DashboardDataReader — experiments
# ============================================================


class TestReadExperiments:
    def test_reads_experiments(self, reader: DashboardDataReader, project_root: Path):
        path = project_root / "logs" / "trading" / "experiments.jsonl"
        lines = [json.dumps({"rule": "max_loss", "triggered": False}) for _ in range(5)]
        path.write_text("\n".join(lines))

        exps = reader.read_experiments(limit=3)
        assert len(exps) == 3


# ============================================================
# DashboardDataReader — research
# ============================================================


class TestReadResearch:
    def test_aggregates_categories(self, reader: DashboardDataReader, project_root: Path):
        cat_dir = project_root / "research" / "categories"
        (cat_dir / "monitoring.json").write_text(
            json.dumps(
                {
                    "item-a": {"status": "implemented"},
                    "item-b": {"status": "proposed"},
                    "item-c": {"status": "implemented"},
                }
            )
        )
        (cat_dir / "drift.json").write_text(
            json.dumps(
                {
                    "item-d": {"status": "implemented"},
                }
            )
        )

        result = reader.read_research()
        assert result["total"] == 4
        assert result["implemented"] == 3
        assert result["proposed"] == 1
        assert result["categories"]["monitoring"]["implemented"] == 2
        assert result["categories"]["drift"]["total"] == 1


# ============================================================
# Cache behavior
# ============================================================


class TestCaching:
    def test_mtime_invalidation(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(project_root / "data", 11, trade_count=5)
        first = reader.read_paper_states()
        assert first[0]["trade_count"] == 5

        # Wait for TTL to expire
        time.sleep(0.15)

        # Overwrite with new data
        _write_paper_state(project_root / "data", 11, trade_count=10)
        second = reader.read_paper_states()
        assert second[0]["trade_count"] == 10

    def test_ttl_serves_cached(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(project_root / "data", 11, trade_count=5)
        reader.read_paper_states()

        # Overwrite immediately (within TTL)
        _write_paper_state(project_root / "data", 11, trade_count=99)
        cached = reader.read_paper_states()
        # Should still be 5 — TTL not expired
        assert cached[0]["trade_count"] == 5


# ============================================================
# Metrics computation
# ============================================================


class TestMetrics:
    def test_sharpe(self):
        # Constant returns: 1000 → 1010 → 1020 → 1030 → 1040
        equity = [1000, 1010, 1020, 1030, 1040]
        m = _compute_metrics(equity, 1000)
        assert m["sharpe"] is not None
        assert m["sharpe"] > 0

    @pytest.mark.parametrize(
        "equity",
        [
            [1000, float("nan"), 1020],
            [1000, 1010, float("nan")],
            [float("inf"), 1010, 1020],
            [float("-inf"), 1010],
            [float("nan")],
        ],
    )
    def test_a_non_finite_sample_is_our_value_error_on_every_python(self, equity):
        """stdlib stdev's error class on NaN differs by patch version (AttributeError
        on CI's 3.13.5, ValueError on 3.13.12), and the unreadable row names the
        class. Matching OUR message fails on either Python if the guard is removed.
        Two of these cases never reached stdev, so they returned NaN metrics."""
        with pytest.raises(ValueError, match="non-finite equity in history"):
            _compute_metrics(equity, 1000)

    def test_sortino_no_downside(self):
        # All positive returns: Sortino is mathematically +inf, but
        # serializing float('inf') as JSON produces invalid output that
        # breaks browser JSON.parse. Audit 2026-05-02 W3 H6: emit None
        # instead so the dashboard renders an em-dash (its convention
        # for "no signal").
        equity = [1000, 1010, 1020, 1030]
        m = _compute_metrics(equity, 1000)
        assert m["sortino"] is None

    def test_sortino_with_downside(self):
        equity = [1000, 990, 1010, 995]
        m = _compute_metrics(equity, 1000)
        assert m["sortino"] is not None

    def test_metrics_are_json_serializable_strict(self):
        """Pin that no metric value ever reaches stdlib json with allow_nan
        defaults producing the literal `Infinity` token (invalid per RFC 8259,
        breaks browser JSON.parse). Audit 2026-05-02 W3 H6 regression guard."""
        import json as _json

        # All-positive series previously produced sortino=float('inf').
        equity = [1000, 1010, 1020, 1030]
        m = _compute_metrics(equity, 1000)
        # allow_nan=False raises ValueError on inf/nan — this is the strict
        # JSON RFC 8259 mode and the contract we want at every metrics edge.
        _json.dumps(m, allow_nan=False)

    def test_calmar(self):
        equity = [1000, 1100, 900, 1050]
        m = _compute_metrics(equity, 1000)
        assert m["calmar"] is not None
        assert m["max_drawdown_pct"] > 0

    def test_max_drawdown(self):
        equity = [1000, 1200, 800, 1000]  # 33.3% drawdown from 1200→800
        m = _compute_metrics(equity, 1000)
        assert m["max_drawdown_pct"] == pytest.approx(33.33, abs=0.1)

    def test_no_history(self):
        m = _compute_metrics([], 1000)
        assert m["sharpe"] is None
        assert m["sortino"] is None
        assert m["calmar"] is None

    def test_single_point(self):
        m = _compute_metrics([1000], 1000)
        assert m["sharpe"] is None

    def test_flat_equity(self):
        m = _compute_metrics([1000, 1000, 1000], 1000)
        # All returns are 0, stdev is 0 → sharpe should be None
        assert m["sharpe"] is None
        assert m["max_drawdown_pct"] == 0.0


# ============================================================
# FastAPI endpoints
# ============================================================


class TestAPI:
    @pytest.fixture()
    def client(self, project_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi not installed")

        # Existing tests expected pre-fail-closed behavior; opt out explicitly.
        monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
        from sibyl.monitoring.ops_dashboard import create_app

        app = create_app(project_root)
        return TestClient(app)

    def test_status(self, client):
        r = client.get("/api/status")
        assert r.status_code == 200
        data = r.json()
        assert "total_pnl_cents" in data
        assert "timestamp" in data

    def test_trading(self, client, project_root: Path):
        _write_paper_state(project_root / "data", 11, trade_count=5)
        r = client.get("/api/trading")
        assert r.status_code == 200
        data = r.json()
        assert len(data) == 1
        assert data[0]["version"] == "futures"

    def test_models_empty(self, client):
        r = client.get("/api/models")
        assert r.status_code == 200
        assert r.json() == []

    def test_ipc(self, client):
        r = client.get("/api/ipc")
        assert r.status_code == 200
        data = r.json()
        assert "files" in data

    def test_trades_with_limit(self, client):
        r = client.get("/api/trades?limit=10")
        assert r.status_code == 200

    def test_experiments(self, client):
        r = client.get("/api/experiments")
        assert r.status_code == 200

    def test_risk(self, client):
        r = client.get("/api/risk")
        assert r.status_code == 200
        data = r.json()
        assert "kill_switch_active" in data

    def test_research(self, client):
        r = client.get("/api/research")
        assert r.status_code == 200
        data = r.json()
        assert "total" in data

    def test_equities_empty(self, client):
        r = client.get("/api/equities")
        assert r.status_code == 200
        data = r.json()
        assert data["holdings"] == []
        assert data["total_value_cents"] == 0

    def test_equities_with_data(self, client, project_root: Path):
        eq_dir = project_root / "data" / "equities" / "paper"
        eq_dir.mkdir(parents=True)
        state = {
            "positions": [
                {
                    "ticker": "AAPL",
                    "shares": 10,
                    "cost_basis_cents": 17500,
                    "current_price_cents": 18000,
                    "pnl_cents": 5000,
                },
            ],
            "total_value_cents": 180000,
            "pnl_cents": 5000,
        }
        (eq_dir / "state.json").write_text(json.dumps(state))

        r = client.get("/api/equities")
        assert r.status_code == 200
        data = r.json()
        assert len(data["holdings"]) == 1
        assert data["holdings"][0]["ticker"] == "AAPL"
        assert data["total_value_cents"] == 180000
        assert data["pnl_cents"] == 5000

    def test_allocation_not_configured(self, client):
        r = client.get("/api/allocation")
        assert r.status_code == 200
        data = r.json()
        assert data["configured"] is False

    def test_allocation_with_data(self, client, project_root: Path):
        alloc = {
            "updated_at": "2026-02-28T12:00:00Z",
            "total_bankroll_cents": 2000000,
            "correlation_regime": 1,
            "exposure_factor": 1.0,
            "domains": {
                "crypto": {"weight": 0.3, "bankroll_cents": 600000},
                "nfl": {"weight": 0.2, "bankroll_cents": 400000},
            },
        }
        (project_root / "data" / "allocation.json").write_text(json.dumps(alloc))

        r = client.get("/api/allocation")
        assert r.status_code == 200
        data = r.json()
        assert data["configured"] is True
        assert "domains" in data
        assert data["domains"]["crypto"]["weight"] == 0.3

    def test_allocation_corrupt_json(self, client, project_root: Path):
        (project_root / "data" / "allocation.json").write_text("{bad json")
        r = client.get("/api/allocation")
        assert r.status_code == 200
        data = r.json()
        assert data["configured"] is False


# ============================================================
# DashboardDataReader — equities
# ============================================================


class TestReadEquities:
    def test_empty_when_no_dir(self, reader: DashboardDataReader):
        result = reader.read_equities()
        assert result["holdings"] == []
        assert result["total_value_cents"] == 0

    def test_reads_state_file(self, reader: DashboardDataReader, project_root: Path):
        eq_dir = project_root / "data" / "equities" / "paper"
        eq_dir.mkdir(parents=True)
        state = {
            "positions": [{"ticker": "MSFT", "shares": 5}],
            "total_value_cents": 250000,
            "pnl_cents": 10000,
        }
        (eq_dir / "state.json").write_text(json.dumps(state))

        result = reader.read_equities()
        assert len(result["holdings"]) == 1
        assert result["total_value_cents"] == 250000


# ============================================================
# DashboardDataReader — allocation
# ============================================================


class TestReadAllocation:
    def test_not_configured_when_missing(self, reader: DashboardDataReader):
        result = reader.read_allocation()
        assert result["configured"] is False

    def test_reads_allocation_json(self, reader: DashboardDataReader, project_root: Path):
        alloc = {
            "total_bankroll_cents": 1000000,
            "domains": {"crypto": {"weight": 0.5, "bankroll_cents": 500000}},
        }
        (project_root / "data" / "allocation.json").write_text(json.dumps(alloc))

        # Wait for TTL
        time.sleep(0.15)
        result = reader.read_allocation()
        assert result["configured"] is True
        assert "domains" in result

    def test_corrupt_json_returns_not_configured(
        self, reader: DashboardDataReader, project_root: Path
    ):
        (project_root / "data" / "allocation.json").write_text("{bad")
        result = reader.read_allocation()
        assert result["configured"] is False


# ============================================================
# CLI registration
# ============================================================


# ============================================================
# Universal paper state discovery
# ============================================================


class TestUniversalDiscovery:
    def test_discovers_economics_state(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_economics_state.json",
            trade_count=12,
        )
        states = reader.read_paper_states()
        econ = [s for s in states if s["domain"] == "economics"]
        assert len(econ) == 1
        assert econ[0]["label"] == "Economics"
        assert econ[0]["trade_count"] == 12

    def test_a_retired_books_state_is_not_discovered(
        self, reader: DashboardDataReader, project_root: Path
    ):
        """NHL was discovered here until its book retired (2026-11-28); its file stays
        on gmk and is never a row."""
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_nhl_state.json",
            trade_count=30,
        )
        assert [s for s in reader.read_paper_states() if s["domain"] == "nhl"] == []

    def test_discovers_vrp_state(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_vrp_state.json",
            signals_generated=5,
            last_vix=23.5,
            last_vrp=10.0,
            last_realized_vol=13.5,
            scan_count=3,
        )
        states = reader.read_paper_states()
        vrp = [s for s in states if s["domain"] == "vrp"]
        assert len(vrp) == 1
        assert vrp[0]["label"] == "VRP Harvest"
        assert vrp[0]["signals_generated"] == 5
        assert vrp[0]["last_vix"] == 23.5

    def test_discovers_ocaml_checkpoint(self, reader: DashboardDataReader, project_root: Path):
        # The DX book is the file sibyl-dx-paper's config writes
        # (configs/paper_alpaca_delta_hedge.toml). The dashboard read
        # ocaml/data/dx_edge_harvest_checkpoint.json, which does not exist on gmk
        # (measured 2026-10-09), so DX never appeared (B1).
        dx_dir = project_root / "data"
        dx_dir.mkdir(parents=True, exist_ok=True)
        checkpoint = {
            "total_equity_cents": 1_010_000,
            "available_cents": 960_000,
            "positions": [
                {
                    "instrument": ["Binary", {"contract_id": "ABC-123"}],
                    "quantity": 10,
                    "avg_price_cents": 45,
                },
            ],
            "cycle_count": 50,
            "total_orders": 15,
            "saved_at": "2026-03-01T12:00:00Z",
            # The OCaml writers' real shapes (B1 fold): the kill switch says "killed",
            # the tracker's snapshot carries session realized/unrealized and equity
            # marks, NO initial equity and NO lifetime realized (pnl_tracker.ml).
            "kill_switch_state": {"killed": False},
            "pnl_tracker_state": {
                "session_realized_cents": 10_000,
                "session_unrealized_cents": 0,
                "total_fills": 8,
                "last_equity_cents": 1_010_000,
                "peak_equity_cents": 1_010_000,
                "trough_equity_cents": 1_000_000,
            },
            "greeks_snapshot": {"delta": 0.5, "gamma": 0.1},
        }
        (dx_dir / "dx_paper_alpaca_checkpoint.json").write_text(json.dumps(checkpoint))

        # DX is an Alpaca paper ACCOUNT (broker-paper): never in the simulated default.
        assert not [s for s in reader.read_paper_states() if s["domain"] == "dx"]
        states = reader.read_paper_states(venues=("paper", "broker_paper"))
        dx = [s for s in states if s["domain"] == "dx"]
        assert len(dx) == 1
        assert dx[0]["label"] == "DX (paper-alpaca)"
        # Nothing the checkpoint does not carry is derived (the old parser assumed a
        # $1M initial and computed realized = equity - initial).
        assert dx[0]["initial_equity_cents"] is None
        assert dx[0]["realized_pnl_cents"] is None
        assert dx[0]["session_realized_cents"] == 10_000
        assert dx[0]["positions"]["ABC-123"]["multiplier"] == 1  # a binary contract
        assert dx[0]["open_positions"] == 1
        assert "ABC-123" in dx[0]["positions"]
        assert dx[0]["cycle_count"] == 50
        assert dx[0]["greeks_snapshot"]["delta"] == 0.5

    def test_mixed_discovery(self, reader: DashboardDataReader, project_root: Path):
        # Futures
        _write_paper_state(project_root / "data", 11, trade_count=100)
        # Economics domain
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_economics_state.json",
            trade_count=20,
        )
        # VRP domain
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_vrp_state.json",
            trade_count=5,
        )
        states = reader.read_paper_states()
        assert len(states) == 3
        domains = {s["domain"] for s in states}
        assert domains == {"futures", "economics", "vrp"}

    def test_kill_switch_normalization_triggered(
        self, reader: DashboardDataReader, project_root: Path
    ):
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_economics_state.json",
            kill_switch={"triggered": True, "peak_equity_cents": 1_000_000},
        )
        states = reader.read_paper_states()
        econ = [s for s in states if s["domain"] == "economics"]
        assert econ[0]["kill_switch_active"] is True

    def test_kill_switch_normalization_active(
        self, reader: DashboardDataReader, project_root: Path
    ):
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_weather_ensemble_state.json",
            kill_switch={"active": True},
        )
        states = reader.read_paper_states()
        ens = [s for s in states if s["book"] == "weather_ensemble"]
        assert ens[0]["kill_switch_active"] is True

    def test_kill_switch_not_triggered(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(
            project_root / "data",
            11,
            kill_switch={"triggered": False},
        )
        states = reader.read_paper_states()
        assert states[0]["kill_switch_active"] is False

    def test_state_age_present(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(project_root / "data", 11)
        states = reader.read_paper_states()
        assert states[0]["state_age_s"] is not None
        assert states[0]["state_age_s"] >= 0

    def test_domain_and_label_come_from_the_book_table(
        self, reader: DashboardDataReader, project_root: Path
    ):
        _write_paper_state(project_root / "data", 11)
        states = reader.read_paper_states()
        assert states[0]["domain"] == "futures"
        assert states[0]["label"] == "Futures"
        assert states[0]["book"] == "futures"

    def test_weather_version_gets_weather_domain(
        self, reader: DashboardDataReader, project_root: Path
    ):
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_state_weather_v2.json",
        )
        states = reader.read_paper_states()
        assert states[0]["domain"] == "weather"

    def test_status_includes_by_domain(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(project_root / "data", 11, realized_pnl_cents=5000, trade_count=10)
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_economics_state.json",
            realized_pnl_cents=2000,
            trade_count=5,
        )
        status = reader.read_status()
        assert "by_domain" in status
        assert status["by_domain"]["futures"]["pnl_cents"] == 5000
        assert status["by_domain"]["economics"]["pnl_cents"] == 2000

    def test_mm_economics_extras(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_mm_economics_state.json",
            quotes_generated=10,
            total_fills=4,
            bid_fills=2,
            ask_fills=2,
            spread_captured_cents=30,
        )
        states = reader.read_paper_states()
        mm = [s for s in states if s["label"] == "Econ MM"]
        assert len(mm) == 1
        assert mm[0]["quotes_generated"] == 10
        assert mm[0]["total_fills"] == 4
        assert mm[0]["spread_captured_cents"] == 30

    def test_retired_weather_fx_book_not_discovered(
        self, reader: DashboardDataReader, project_root: Path
    ):
        # paper_weather_fx_state.json was retired 2026-06-04 (orphan zombie book,
        # unit inactive+disabled). Even on disk it must not surface as a book.
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_weather_fx_state.json",
            signals_generated=481,
            contracts_scanned=483,
            last_scan="2026-03-01T12:00:00Z",
        )
        states = reader.read_paper_states()
        assert not [s for s in states if s["label"] == "Weather FX"]

    def test_signal_only_extras_parsed_for_live_book(
        self, reader: DashboardDataReader, project_root: Path
    ):
        # signals_generated / contracts_scanned extras still parse for a
        # still-registered signal-style book (VRP Harvest).
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_vrp_state.json",
            signals_generated=481,
            contracts_scanned=483,
            last_scan="2026-03-01T12:00:00Z",
        )
        states = reader.read_paper_states()
        vrp = [s for s in states if s["label"] == "VRP Harvest"]
        assert len(vrp) == 1
        assert vrp[0]["signals_generated"] == 481
        assert vrp[0]["contracts_scanned"] == 483


# ============================================================
# Process health
# ============================================================


class TestProcessHealth:
    def test_process_alive_via_mtime(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(project_root / "data", 11)
        result = reader.read_process_health()
        assert result["total"] >= 1
        # Recently written → alive
        procs = [p for p in result["processes"] if p["label"] == "Futures"]
        assert len(procs) == 1
        assert procs[0]["alive"] is True

    def test_process_dead_stale_mtime(self, reader: DashboardDataReader, project_root: Path):
        path = _write_paper_state(project_root / "data", 11)
        old_time = time.time() - 300  # 5 minutes ago
        os.utime(path, (old_time, old_time))
        # Clear cache so re-read picks up new mtime
        reader._cache.clear()
        result = reader.read_process_health()
        procs = [p for p in result["processes"] if p["label"] == "Futures"]
        assert len(procs) == 1
        assert procs[0]["alive"] is False

    def test_pid_file_found(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(project_root / "data", 11)
        # Write a PID file — use PID 1 which always exists on Linux
        pid_file = project_root / "data" / "paper_futures_pid"
        pid_file.write_text("1")
        result = reader.read_process_health()
        procs = [p for p in result["processes"] if p["label"] == "Futures"]
        assert procs[0]["pid"] == 1
        assert procs[0]["alive"] is True

    def test_alive_count(self, reader: DashboardDataReader, project_root: Path):
        _write_paper_state(project_root / "data", 11)
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_economics_state.json",
        )
        result = reader.read_process_health()
        assert result["alive"] >= 2
        assert result["total"] >= 2


# ============================================================
# Supervisor state
# ============================================================


class TestSupervisorState:
    def test_reads_supervisor(self, reader: DashboardDataReader, project_root: Path):
        state = {
            "last_watch_cycle": "2026-03-01T12:00:00+00:00",
            "pending_refits": [],
            "domain_cooldowns": {},
        }
        (project_root / "data" / "supervisor_state.json").write_text(json.dumps(state))
        result = reader.read_supervisor_state()
        assert result["available"] is True
        assert "cycle_age_s" in result

    def test_supervisor_stale_detection(self, reader: DashboardDataReader, project_root: Path):
        # 20 minutes ago → stale
        old_time = "2020-01-01T00:00:00+00:00"
        state = {"last_watch_cycle": old_time}
        (project_root / "data" / "supervisor_state.json").write_text(json.dumps(state))
        result = reader.read_supervisor_state()
        assert result["available"] is True
        assert result["stale"] is True

    def test_supervisor_missing(self, reader: DashboardDataReader):
        result = reader.read_supervisor_state()
        assert result["available"] is False


# ============================================================
# Data freshness
# ============================================================


class TestDataFreshness:
    def test_fresh_file(self, reader: DashboardDataReader, project_root: Path):
        # Create a data file that's in the freshness check list
        p = project_root / "models" / "registry.json"
        p.write_text("{}")
        result = reader.read_data_freshness()
        registry_entry = next((s for s in result["sources"] if s["name"] == "Model Registry"), None)
        assert registry_entry is not None
        assert registry_entry["exists"] is True
        assert registry_entry["stale"] is False

    def test_stale_file(self, reader: DashboardDataReader, project_root: Path):
        p = project_root / "models" / "registry.json"
        p.write_text("{}")
        # Audit 2026-05-24 §2.1: stale boundary uses 1.5× grace factor.
        # Model registry is weekly cadence (604800s); 1.5× = 907200s.
        # 1_100_000s (~12.7 days) is comfortably past grace → stale.
        old_time = time.time() - 1_100_000
        os.utime(p, (old_time, old_time))
        result = reader.read_data_freshness()
        registry_entry = next((s for s in result["sources"] if s["name"] == "Model Registry"), None)
        assert registry_entry is not None
        assert registry_entry["stale"] is True

    def test_missing_file(self, reader: DashboardDataReader):
        result = reader.read_data_freshness()
        # BTC parquet won't exist in tmp_path
        btc_entry = next((s for s in result["sources"] if s["name"] == "BTC OHLCV (1h)"), None)
        assert btc_entry is not None
        assert btc_entry["exists"] is False
        assert btc_entry["stale"] is True

    def test_stale_count(self, reader: DashboardDataReader):
        result = reader.read_data_freshness()
        # All missing → all stale
        assert result["stale_count"] == len(result["sources"])


# ============================================================
# API endpoints — new
# ============================================================


class TestAPINew:
    @pytest.fixture()
    def client(self, project_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi not installed")

        # Existing tests expected pre-fail-closed behavior; opt out explicitly.
        monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
        from sibyl.monitoring.ops_dashboard import create_app

        app = create_app(project_root)
        return TestClient(app)

    def test_processes_endpoint(self, client):
        r = client.get("/api/processes")
        assert r.status_code == 200
        data = r.json()
        assert "processes" in data
        assert "alive" in data
        assert "total" in data

    def test_supervisor_endpoint(self, client):
        r = client.get("/api/supervisor")
        assert r.status_code == 200
        data = r.json()
        assert "available" in data

    def test_data_freshness_endpoint(self, client):
        r = client.get("/api/data-freshness")
        assert r.status_code == 200
        data = r.json()
        assert "sources" in data
        assert "stale_count" in data

    def test_status_has_by_domain(self, client, project_root: Path):
        _write_paper_state(project_root / "data", 11, realized_pnl_cents=1000)
        r = client.get("/api/status")
        data = r.json()
        assert "by_domain" in data

    def test_trading_domain_status_fallback(self, client, project_root: Path):
        """Domain-specific traders get model status from domain when version key misses."""
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_economics_state.json",
            trade_count=5,
        )
        # Write model registry with economics production model
        registry = {
            "economics_bayesian_v3": {
                "domain": "economics",
                "version": 3,
                "status": "production",
                "metrics": {},
            },
        }
        (project_root / "models" / "registry.json").write_text(json.dumps(registry))

        r = client.get("/api/trading")
        data = r.json()
        econ = [s for s in data if s.get("domain") == "economics"]
        assert len(econ) == 1
        assert econ[0]["model_status"] == "production"

    def test_the_alpaca_account_row_is_broker_paper_never_a_paper_book(
        self, client, reader: DashboardDataReader, project_root: Path
    ):
        """paper_equities_state.json is the Alpaca paper ACCOUNT's snapshot
        (scripts/paper_equities.py, written by the equities snapshot/rebalance
        units: measured on gmk 2026-10-09), not the orphan the 2026-06-09 audit
        (F#10) took it for. B1 (tau's decision B): it is a row of the Strategies
        and Settings sets tagged ``broker_paper``, and never a simulated paper
        book, so read_paper_states' default (paper NAV, the "N paper books" count)
        never includes it."""
        _write_paper_state(
            project_root / "data",
            0,
            filename="paper_equities_state.json",
            realized_pnl_cents=10_000,
            trade_count=3,
        )
        r = client.get("/api/strategies")
        assert r.status_code == 200
        rows = {s["strategy"]: s for s in r.json()["strategies"]}
        assert rows["paper_equities"]["venue"] == "broker_paper"
        assert rows["paper_equities"]["label"] == "Equities (Alpaca paper account)"
        assert not [s for s in reader.read_paper_states() if s["book"] == "equities"]

    def test_strategies_equities_rows_from_value_ledger(self, client, project_root: Path):
        """Audit 2026-06-09 F#10: a residual stub alongside a value ledger
        yields ONE equities row with ledger-derived numbers (not the stub's
        +$2.49 / FILLS 0)."""
        data = project_root / "data"
        (data / "equities_value_30d_ledger.json").write_text(
            json.dumps(
                {
                    "cash": 2_410.57,
                    "holdings": {
                        "BR": {"shares": 8.0, "entry_price": 154.18, "entry_date": "2026-06-05"},
                        "RMD": {"shares": 6.0, "entry_price": 194.22, "entry_date": "2026-06-05"},
                    },
                    "nav_history": [
                        {"ts": "2026-06-08T13:22:16+00:00", "nav": 25_034.06, "cash": 2_046.75},
                        {"ts": "2026-06-09T13:22:24+00:00", "nav": 24_929.15, "cash": 2_410.57},
                    ],
                    "realized_cents": 12_345,
                    "max_holding_days": 30,
                    "model_dir": "models/equities_v7",
                }
            )
        )
        # ADR-013 residual stub — only realized_pnl_cents, no equity/positions.
        (data / "paper_equities_30d_state.json").write_text(
            json.dumps(
                {
                    "realized_pnl_cents": 249,
                    "max_holding_days": 30,
                    "ts": "2026-06-09T13:22:24+00:00",
                    "source": "equities_value_residual",
                }
            )
        )
        r = client.get("/api/strategies")
        assert r.status_code == 200
        rows = [s for s in r.json()["strategies"] if "equities_30d" in s["strategy"]]
        assert len(rows) == 1, rows
        row = rows[0]
        assert row["strategy"] == "paper_equities_30d"
        assert row["source"] == "paper_book"
        # Ledger numbers, not the stub's 249/0.
        assert row["n_filled"] == 2  # nav_history rebalance cycles
        assert row["total_realized_cents"] == 12_345
        assert row["realized_90d_cents"] == 12_345
        assert row["open_positions"] == 2
        # Rolling windows intentionally not tracked for paper books.
        assert row["realized_7d_cents"] is None
        assert row["realized_30d_cents"] is None
        # Value ledgers can't score round-trips — honest None, not 0.
        assert row["win_rate"] is None


# ============================================================
# CLI registration
# ============================================================


class TestDBHealth:
    """Tests for /api/db-health endpoint."""

    @pytest.fixture()
    def client(self, project_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi not installed")

        # Existing tests expected pre-fail-closed behavior; opt out explicitly.
        monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
        from sibyl.monitoring.ops_dashboard import create_app

        app = create_app(project_root)
        return TestClient(app)

    def test_db_health_returns_all_domains(self, client):
        """Endpoint returns entries for nfl, mlb, nhl."""
        with patch("importlib.import_module") as mock_import:
            mock_db = MagicMock()
            mock_db.pool_stats.return_value = {
                "min_connections": 1,
                "max_connections": 4,
                "used_connections": 0,
                "available_connections": 1,
            }
            mock_mod = MagicMock()
            mock_mod.NFLDatabase.return_value = mock_db
            mock_mod.MLBDatabase.return_value = mock_db
            mock_mod.NHLDatabase.return_value = mock_db
            mock_import.return_value = mock_mod

            r = client.get("/api/db-health")
        assert r.status_code == 200
        data = r.json()
        assert "nfl" in data
        assert "mlb" in data
        assert "nhl" in data

    def test_db_health_error_handling(self, client):
        """Endpoint returns error dict for unreachable DBs."""
        with patch("importlib.import_module", side_effect=ImportError("no psycopg2")):
            r = client.get("/api/db-health")
        assert r.status_code == 200
        data = r.json()
        for domain in ("nfl", "mlb", "nhl"):
            assert "error" in data[domain]

    def test_db_health_caching(self, client):
        """Endpoint caches results for 30 seconds."""
        call_count = 0

        def _fake_import(name):
            nonlocal call_count
            call_count += 1
            mock_db = MagicMock()
            mock_db.pool_stats.return_value = {
                "min_connections": 1,
                "max_connections": 4,
                "used_connections": 0,
                "available_connections": 1,
            }
            mock_mod = MagicMock()
            for attr in ("NFLDatabase", "MLBDatabase", "NHLDatabase"):
                getattr(mock_mod, attr).return_value = mock_db
            return mock_mod

        with patch("importlib.import_module", side_effect=_fake_import):
            r1 = client.get("/api/db-health")
            r2 = client.get("/api/db-health")

        assert r1.status_code == 200
        assert r2.status_code == 200
        # Second call should use cache (import called 3 times for first, 0 for second)
        assert call_count == 3


class TestCLI:
    def test_dashboard_command_exists(self):
        from typer.testing import CliRunner

        from sibyl.cli import app

        runner = CliRunner()
        result = runner.invoke(app, ["dashboard", "--help"])
        assert result.exit_code == 0
        assert "ops dashboard" in result.output.lower() or "port" in result.output.lower()


# ============================================================
# Bearer token authentication middleware
# ============================================================


class TestBearerAuth:
    """Tests for SIBYL_DASHBOARD_TOKEN bearer auth middleware."""

    @pytest.fixture()
    def authed_client(self, project_root: Path, monkeypatch: pytest.MonkeyPatch):
        """Client with auth token required."""
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi not installed")

        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "test-secret-123")
        from sibyl.monitoring.ops_dashboard import create_app

        app = create_app(project_root)
        return TestClient(app)

    @pytest.fixture()
    def noauth_client(self, project_root: Path, monkeypatch: pytest.MonkeyPatch):
        """Client with explicit auth opt-out (dev mode)."""
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi not installed")

        monkeypatch.delenv("SIBYL_DASHBOARD_TOKEN", raising=False)
        # Explicit opt-out needed now that unset-token fails closed.
        monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
        from sibyl.monitoring.ops_dashboard import create_app

        app = create_app(project_root)
        return TestClient(app)

    @pytest.fixture()
    def failclosed_client(self, project_root: Path, monkeypatch: pytest.MonkeyPatch):
        """Client with neither token nor opt-out — must fail closed."""
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi not installed")

        monkeypatch.delenv("SIBYL_DASHBOARD_TOKEN", raising=False)
        monkeypatch.delenv("SIBYL_DASHBOARD_AUTH", raising=False)
        from sibyl.monitoring.ops_dashboard import create_app

        app = create_app(project_root)
        return TestClient(app)

    # -- Token-protected mode --

    # /api/status is now exempt at the middleware (route-level
    # require_role(Role.PUBLIC) — audit 2026-05-02 M9). Use a
    # protected endpoint like /api/trading to exercise the bearer
    # middleware paths.
    def test_api_rejected_without_header(self, authed_client):
        r = authed_client.get("/api/trading")
        assert r.status_code == 401
        assert "Authorization" in r.json()["detail"]

    def test_api_rejected_with_wrong_token(self, authed_client):
        r = authed_client.get("/api/trading", headers={"Authorization": "Bearer wrong-token"})
        assert r.status_code == 401
        assert "Invalid" in r.json()["detail"]

    def test_api_rejected_with_malformed_header(self, authed_client):
        r = authed_client.get("/api/trading", headers={"Authorization": "Basic abc123"})
        assert r.status_code == 401

    def test_api_accepted_with_valid_token(self, authed_client):
        r = authed_client.get("/api/trading", headers={"Authorization": "Bearer test-secret-123"})
        assert r.status_code == 200

    def test_api_status_is_exempt_from_bearer_middleware(self, authed_client):
        """Audit 2026-05-02 M9: /api/status uses route-level require_role(Role.PUBLIC).
        It must NOT be blocked by the bearer middleware before the role check runs."""
        r = authed_client.get("/api/status")
        assert r.status_code == 200, "PUBLIC route should not require Bearer token"

    def test_metrics_exempt_from_auth(self, authed_client):
        # /metrics is the only non-/health exempt path post-Phase-A;
        # /health is covered separately below.
        r = authed_client.get("/metrics")
        assert r.status_code == 200

    def test_health_exempt_from_auth(self, authed_client):
        r = authed_client.get("/health")
        assert r.status_code == 200
        assert r.json() == {"status": "ok"}

    def test_multiple_api_endpoints_require_auth(self, authed_client):
        for path in ["/api/trading", "/api/models", "/api/ipc", "/api/trades", "/api/risk"]:
            r = authed_client.get(path)
            assert r.status_code == 401, f"{path} should require auth"

    def test_multiple_api_endpoints_pass_with_token(self, authed_client):
        headers = {"Authorization": "Bearer test-secret-123"}
        for path in ["/api/trading", "/api/models", "/api/ipc", "/api/risk"]:
            r = authed_client.get(path, headers=headers)
            assert r.status_code == 200, f"{path} should pass with valid token"

    # -- Dev mode (no token set) --

    def test_dev_mode_allows_all_requests(self, noauth_client):
        r = noauth_client.get("/api/status")
        assert r.status_code == 200

    def test_dev_mode_health_works(self, noauth_client):
        r = noauth_client.get("/health")
        assert r.status_code == 200
        assert r.json() == {"status": "ok"}

    def test_dev_mode_api_no_header_needed(self, noauth_client):
        for path in ["/api/trading", "/api/models", "/api/risk"]:
            r = noauth_client.get(path)
            assert r.status_code == 200, f"{path} should work without token in dev mode"

    # -- Fail-closed mode (no token, no opt-out) --

    def test_failclosed_api_returns_503(self, failclosed_client):
        """Unconfigured auth must refuse API requests with 503.

        /api/status is now exempt at the middleware (audit M9) so it's
        excluded from this list — its require_role(Role.PUBLIC)
        decorator handles the auth contract directly.
        """
        for path in ["/api/trading", "/api/models", "/api/festina"]:
            r = failclosed_client.get(path)
            assert r.status_code == 503, f"{path} must 503 when auth unconfigured"
            assert "SIBYL_DASHBOARD_TOKEN" in r.json()["detail"]

    def test_failclosed_health_still_works(self, failclosed_client):
        """Health probe must work even without auth config (Cloudflare pings)."""
        r = failclosed_client.get("/health")
        assert r.status_code == 200
        assert r.json() == {"status": "ok"}

    def test_failclosed_metrics_still_works(self, failclosed_client):
        """Localhost Prometheus scrape must keep working without auth config."""
        r = failclosed_client.get("/metrics")
        assert r.status_code == 200


class TestReadFestina:
    """ADR-002 dashboard widget: latest run + staleness + override rate."""

    def test_repo_read_failure_degrades_to_enabled_false(self, reader: DashboardDataReader):
        bad_repo = MagicMock()
        bad_repo.get_latest.side_effect = RuntimeError("pg down")
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=bad_repo):
            out = reader.read_festina()
        assert out["enabled"] is False
        assert "pg down" in out["message"]

    def test_no_runs_returns_stale_with_null_override_rate(self, reader: DashboardDataReader):
        repo = MagicMock()
        repo.get_latest.return_value = None
        with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=repo):
            out = reader.read_festina()
        assert out["enabled"] is True
        assert out["latest"] is None
        assert out["staleness"]["is_stale"] is True
        assert out["override_rate_30d"] is None

    def test_fresh_run_emits_full_widget(self, reader: DashboardDataReader):
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        recent = now - timedelta(days=2)
        repo = MagicMock()
        repo.get_latest.return_value = {
            "run_id": 42,
            "run_at": recent,
            "config_hash": "abc123",
            "n_tickers": 100,
            "n_sources": 5,
            "operator_override": {"AAPL": "TRIM"},
            "notes": "weekly",
        }
        # Override-rate query: 3 rows, 2 with overrides, 1 without.
        conn = MagicMock()
        cur = MagicMock()
        cur.fetchall.return_value = [
            ({"AAPL": "TRIM"},),
            ({"XOM": "EXIT"},),
            ({},),
        ]
        conn.cursor.return_value.__enter__.return_value = cur
        conn.cursor.return_value.__exit__.return_value = False
        db = MagicMock()
        db.get_connection.return_value.__enter__.return_value = conn
        db.get_connection.return_value.__exit__.return_value = False
        repo.db = db

        probe = MagicMock()
        probe.check.return_value = MagicMock(
            is_stale=False,
            probe_error=False,
            message="fresh",
            age=timedelta(days=2),
        )
        with (
            patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=repo),
            patch(
                "sibyl.supervisor.festina_check.FestinaStalenessCheck",
                return_value=probe,
            ),
        ):
            out = reader.read_festina()
        assert out["enabled"] is True
        assert out["latest"]["run_id"] == 42
        assert out["latest"]["has_override"] is True
        assert out["latest"]["override_count"] == 1
        assert out["staleness"]["is_stale"] is False
        assert out["staleness"]["age_days"] == 2.0
        assert out["override_rate_30d"] == pytest.approx(round(2 / 3, 3))


class TestParseTimerStatus:
    """_parse_timer_status — markets ingestion-timer parse (2026-05-29 audit).

    The old `"active" in line` substring test reported a dead/disabled timer
    as ACTIVE because "active" is a substring of "inactive"."""

    def test_inactive_dead_is_not_active(self):
        from sibyl.monitoring.ops_dashboard import _parse_timer_status

        out = _parse_timer_status(
            "● sibyl-ingest-equities.timer - Equities ingest\n"
            "   Active: inactive (dead)\n"
            "  Trigger: n/a\n"
        )
        assert out["timer_active"] is False  # NOT True (the substring bug)
        assert out["next_trigger"] is None  # "n/a" normalized

    def test_active_waiting_is_active(self):
        from sibyl.monitoring.ops_dashboard import _parse_timer_status

        out = _parse_timer_status(
            "   Active: active (waiting) since Thu 2026-05-29 06:00:00 UTC\n"
            "  Trigger: Fri 2026-05-30 06:00:00 UTC; 18h left\n"
        )
        assert out["timer_active"] is True
        assert out["next_trigger"] == "Fri 2026-05-30 06:00:00 UTC; 18h left"

    def test_failed_state_is_not_active(self):
        from sibyl.monitoring.ops_dashboard import _parse_timer_status

        out = _parse_timer_status("   Active: failed (Result: exit-code)\n")
        assert out["timer_active"] is False

    def test_dash_trigger_normalized(self):
        from sibyl.monitoring.ops_dashboard import _parse_timer_status

        out = _parse_timer_status("   Active: active (waiting)\n  Trigger: -\n")
        assert out["timer_active"] is True
        assert out["next_trigger"] is None

    def test_empty_output_yields_no_keys(self):
        from sibyl.monitoring.ops_dashboard import _parse_timer_status

        assert _parse_timer_status("") == {}


class TestRiskReportEquitiesLedgers:
    """Audit 2026-06-09 F#20: /api/risk-report must include the equities value
    books. Their holdings ({shares, entry_price, entry_date}) live in
    data/equities_value_*ledger.json — not the paper-state checkpoints — so the
    risk surface (VaR base, domain exposure, concentration) excluded the
    dominant ~$25k books and computed VaR on ~$852 of contracts."""

    @pytest.fixture()
    def client(self, project_root: Path, monkeypatch: pytest.MonkeyPatch):
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi not installed")
        monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
        from sibyl.monitoring.ops_dashboard import create_app

        return TestClient(create_app(project_root))

    @staticmethod
    def _write_value_ledger(
        project_root: Path,
        name: str,
        *,
        holdings: dict[str, dict[str, Any]],
        navs: list[float],
        max_holding_days: int,
    ) -> None:
        (project_root / "data" / name).write_text(
            json.dumps(
                {
                    "cash": 1_000.0,
                    "holdings": holdings,
                    "nav_history": [
                        {
                            "ts": "2026-06-08T13:22:16+00:00",
                            "nav": navs[0],
                            "cash": 900.0,
                            "n_holdings": len(holdings),
                        },
                        {
                            "ts": "2026-06-09T13:22:24+00:00",
                            "nav": navs[1],
                            "cash": 1_000.0,
                            "n_holdings": len(holdings),
                        },
                    ],
                    "realized_cents": 249,
                    "max_holding_days": max_holding_days,
                    "model_dir": "models/equities_v7",
                }
            )
        )

    def test_holdings_enter_domain_exposure_and_var_base(self, client, project_root: Path):
        self._write_value_ledger(
            project_root,
            "equities_value_30d_ledger.json",
            holdings={
                "AAPL": {"shares": 10.0, "entry_price": 150.0, "entry_date": "2026-06-05"},
                "MSFT": {"shares": 5.0, "entry_price": 400.0, "entry_date": "2026-06-05"},
            },
            navs=[24_800.0, 24_929.15],
            max_holding_days=30,
        )
        data = client.get("/api/risk-report").json()
        # Domain exposure now carries an equities row...
        assert "equities" in data["domain_exposure"]
        # ...summing both holdings at cost basis: 10×$150 + 5×$400 = $3,500.
        assert data["domain_exposure"]["equities"] == 350_000
        # Both holdings counted as positions and folded into the VaR base.
        assert data["position_count"] >= 2
        assert data["portfolio_value_cents"] >= 350_000

    def test_bare_252d_ledger_counted(self, client, project_root: Path):
        # The bare equities_value_ledger.json (252d book, no horizon token) is
        # matched by the same glob as the horizon ledgers.
        self._write_value_ledger(
            project_root,
            "equities_value_ledger.json",
            holdings={"NVDA": {"shares": 2.0, "entry_price": 1_000.0, "entry_date": "2026-06-05"}},
            navs=[24_900.0, 25_000.0],
            max_holding_days=252,
        )
        data = client.get("/api/risk-report").json()
        assert data["domain_exposure"].get("equities") == 200_000  # 2×$1,000

    def test_no_ledger_means_no_equities_exposure(self, client, project_root: Path):
        # Without a value ledger the risk report has no equities row (guards
        # against the fix fabricating exposure out of nothing).
        data = client.get("/api/risk-report").json()
        assert "equities" not in data["domain_exposure"]
