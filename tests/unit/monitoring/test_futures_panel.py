"""Tests for `FuturesPanelReader` and the `/api/portal/futures` endpoint.

Locks in audit 2026-05-24 §3a behavior: ADR-003 production layer
gets dashboard surface via per-section soft-fail reads + a registry-
backed roll calendar that's pure compute.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring.futures_panel import (
    BETA_HEDGE_STATE_FILENAME,
    PAPER_FUTURES_CONFIG_FILENAME,
    TSMOM_STATE_FILENAME,
    FuturesPanelReader,
)

# ───────────────────── fixtures ──────────────────────


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "configs").mkdir()
    return tmp_path


@pytest.fixture()
def reader(project_root: Path) -> FuturesPanelReader:
    # Pinned `now` so roll-calendar days_to_roll calculations are
    # deterministic across test runs.
    return FuturesPanelReader(project_root, now=datetime(2026, 6, 1, 12, 0, tzinfo=UTC))


def _write_paper_state(project_root: Path, positions: dict[str, Any]) -> None:
    (project_root / "data" / "paper_futures_state.json").write_text(
        json.dumps({"positions": positions})
    )


def _write_paper_config(
    project_root: Path,
    *,
    base_capital_cents: int = 10_000_000,
    enabled_roots: list[str] | None = None,
    max_contracts: int = 10,
    max_leverage: float = 2.0,
    target_vol: float = 0.10,
) -> None:
    if enabled_roots is None:
        enabled_roots = ["ES", "MES", "NQ"]
    roots_toml = ", ".join(f'"{r}"' for r in enabled_roots)
    body = (
        "[strategy.futures]\n"
        "enabled = true\n"
        f"enabled_roots = [{roots_toml}]\n"
        f"target_vol_annualized = {target_vol}\n"
        f"max_leverage_per_family = {max_leverage}\n"
        f"max_contracts_per_family = {max_contracts}\n"
        f"base_capital_cents = {base_capital_cents}\n"
    )
    (project_root / PAPER_FUTURES_CONFIG_FILENAME).write_text(body)


# ───────────────────── positions ──────────────────────


class TestReadPositions:
    def test_empty_when_state_file_missing(self, reader: FuturesPanelReader) -> None:
        assert reader.read_positions() == []

    def test_reads_fifo_fills_into_avg_entry(
        self, project_root: Path, reader: FuturesPanelReader
    ) -> None:
        _write_paper_state(
            project_root,
            positions={
                "ESM26": {
                    "side": "BUY",
                    "quantity": 3,
                    "fills_fifo": [[528000, 2], [530000, 1]],
                },
                "MESM26": {
                    "side": "SHORT",
                    "quantity": 5,
                    "fills_fifo": [[526000, 5]],
                },
            },
        )
        result = reader.read_positions()
        assert len(result) == 2
        es = next(p for p in result if p["contract_id"] == "ESM26")
        # weighted avg: (528000*2 + 530000*1) / 3 = 528666.66...
        assert es["avg_entry_cents"] == pytest.approx(528666.67, abs=0.5)
        assert es["side"] == "BUY"
        assert es["quantity"] == 3
        # Real prices — not the 50¢ paper placeholder.
        assert es["synthetic_pricing"] is False

    def test_handles_missing_fills_gracefully(
        self, project_root: Path, reader: FuturesPanelReader
    ) -> None:
        _write_paper_state(
            project_root,
            positions={"ESM26": {"side": "BUY", "quantity": 1}},
        )
        result = reader.read_positions()
        assert len(result) == 1
        assert result[0]["avg_entry_cents"] is None

    def test_skips_malformed_position_entries(
        self, project_root: Path, reader: FuturesPanelReader
    ) -> None:
        _write_paper_state(
            project_root,
            positions={
                "ESM26": {"side": "BUY", "quantity": 1, "fills_fifo": [[500000, 1]]},
                "GARBAGE": "not a dict",
            },
        )
        result = reader.read_positions()
        assert len(result) == 1  # GARBAGE skipped
        assert result[0]["contract_id"] == "ESM26"

    def test_corrupt_json_yields_empty(
        self, project_root: Path, reader: FuturesPanelReader
    ) -> None:
        (project_root / "data" / "paper_futures_state.json").write_text("{not json")
        assert reader.read_positions() == []


# ───────────────────── synthetic pricing ──────────────────────


class TestSyntheticPricing:
    """The futures paper book fills at the binary-market 50¢ placeholder
    until a real CME price feed is wired (dashboard audit 2026-06-09 #52).
    ``read_positions`` flags such books with ``synthetic_pricing`` so the
    dashboard can label avg-entry "prices not real" instead of $0.50.
    """

    def test_all_50c_fills_flagged_synthetic(
        self, project_root: Path, reader: FuturesPanelReader
    ) -> None:
        # Mirrors the real gmk shape: MESM26/VXM26 fill at 50¢, mark 50.
        _write_paper_state(
            project_root,
            positions={
                "MESM26": {
                    "side": "BUY",
                    "quantity": 2,
                    "fills_fifo": [[50, 1], [50, 1]],
                    "mark_cents": 50,
                },
                "VXM26": {
                    "side": "BUY",
                    "quantity": 5,
                    "fills_fifo": [[50, 4], [50, 1]],
                    "mark_cents": 50,
                },
            },
        )
        result = reader.read_positions()
        assert len(result) == 2
        assert all(p["synthetic_pricing"] is True for p in result)
        # avg-entry still computes to 50 — the flag is what makes it honest.
        assert all(p["avg_entry_cents"] == 50 for p in result)

    def test_mixed_price_book_not_synthetic(
        self, project_root: Path, reader: FuturesPanelReader
    ) -> None:
        _write_paper_state(
            project_root,
            positions={
                "ESM26": {
                    "side": "BUY",
                    "quantity": 3,
                    "fills_fifo": [[528000, 2], [530000, 1]],
                    "mark_cents": 529000,
                },
            },
        )
        result = reader.read_positions()
        assert len(result) == 1
        assert result[0]["synthetic_pricing"] is False

    def test_mark_and_avg_50_flagged_without_clean_all_50_fills(
        self, project_root: Path, reader: FuturesPanelReader
    ) -> None:
        # Fills average to exactly 50 (49 + 51) and the mark is the 50¢
        # placeholder → detector (2) catches it even though not all fills
        # are literally 50.
        _write_paper_state(
            project_root,
            positions={
                "MESM26": {
                    "side": "BUY",
                    "quantity": 2,
                    "fills_fifo": [[49, 1], [51, 1]],
                    "mark_cents": 50,
                },
            },
        )
        result = reader.read_positions()
        assert result[0]["synthetic_pricing"] is True

    def test_no_fills_no_mark_not_synthetic(
        self, project_root: Path, reader: FuturesPanelReader
    ) -> None:
        _write_paper_state(
            project_root,
            positions={"ESM26": {"side": "BUY", "quantity": 1}},
        )
        result = reader.read_positions()
        assert result[0]["synthetic_pricing"] is False

    def test_real_avg_with_placeholder_mark_not_flagged(
        self, project_root: Path, reader: FuturesPanelReader
    ) -> None:
        # Defensive: a real-priced book that happens to carry mark_cents=50
        # but whose avg entry is NOT ~50 must not be flagged (neither
        # detector fires — fills aren't all 50 and avg doesn't round to 50).
        _write_paper_state(
            project_root,
            positions={
                "ESM26": {
                    "side": "BUY",
                    "quantity": 1,
                    "fills_fifo": [[528000, 1]],
                    "mark_cents": 50,
                },
            },
        )
        result = reader.read_positions()
        assert result[0]["synthetic_pricing"] is False


# ───────────────────── tsmom ──────────────────────


class TestReadTsmom:
    def test_writer_not_wired_when_file_missing(self, reader: FuturesPanelReader) -> None:
        result = reader.read_tsmom()
        assert result["status"] == "writer_not_wired"
        assert TSMOM_STATE_FILENAME in result["detail"]
        assert result["by_root"] == {}

    def test_reads_latest_jsonl_entry(self, project_root: Path, reader: FuturesPanelReader) -> None:
        path = project_root / TSMOM_STATE_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"ts": "2026-06-01T11:00:00Z", "by_root": {"ES": {"direction": "long"}}})
            + "\n"
            + json.dumps(
                {
                    "ts": "2026-06-01T12:00:00Z",
                    "by_root": {
                        "ES": {
                            "direction": "long",
                            "tsmom_return": 0.012,
                            "lookback_observations": 252,
                        },
                        "NQ": {
                            "direction": "short",
                            "tsmom_return": -0.008,
                            "lookback_observations": 252,
                        },
                    },
                }
            )
            + "\n"
        )
        result = reader.read_tsmom()
        assert result["status"] == "ok"
        assert result["ts"] == "2026-06-01T12:00:00Z"
        # Newest line wins
        assert set(result["by_root"]) == {"ES", "NQ"}
        assert result["by_root"]["ES"]["direction"] == "long"

    def test_empty_file_yields_empty(self, project_root: Path, reader: FuturesPanelReader) -> None:
        (project_root / TSMOM_STATE_FILENAME).write_text("")
        result = reader.read_tsmom()
        assert result["status"] == "empty"


# ───────────────────── beta hedge ──────────────────────


class TestReadBetaHedge:
    def test_writer_not_wired_when_missing(self, reader: FuturesPanelReader) -> None:
        result = reader.read_beta_hedge()
        assert result["status"] == "writer_not_wired"
        assert BETA_HEDGE_STATE_FILENAME in result["detail"]

    def test_reads_state_when_present(self, project_root: Path, reader: FuturesPanelReader) -> None:
        (project_root / BETA_HEDGE_STATE_FILENAME).write_text(
            json.dumps(
                {
                    "computed_at": "2026-06-01T12:00:00Z",
                    "hedge_root": "MES",
                    "dollar_beta_cents": 1_250_000_00,
                    "target_hedge_quantity": -3,
                    "front_month": "M26",
                }
            )
        )
        result = reader.read_beta_hedge()
        assert result["status"] == "ok"
        assert result["hedge_root"] == "MES"
        assert result["dollar_beta_cents"] == 1_250_000_00
        assert result["target_hedge_quantity"] == -3


# ───────────────────── roll calendar (pure compute) ──────────────────────


class TestReadRollCalendar:
    """The roll calendar uses the real FuturesContractRegistry. Pass an
    explicit roots list to avoid depending on paper_futures.toml; that
    keeps these tests independent of the (separately-tested) config
    reader.
    """

    def test_known_roots_resolve(self, reader: FuturesPanelReader) -> None:
        rows = reader.read_roll_calendar(roots=["ES", "MES"])
        assert len(rows) == 2
        es = next(r for r in rows if r["root"] == "ES")
        assert "contract_month" in es
        assert "days_to_roll" in es
        assert es["days_to_roll"] is not None and es["days_to_roll"] >= 0

    def test_unknown_root_yields_error_row(self, reader: FuturesPanelReader) -> None:
        rows = reader.read_roll_calendar(roots=["BOGUS"])
        assert len(rows) == 1
        assert rows[0]["root"] == "BOGUS"
        assert "error" in rows[0]


# ───────────────────── allocation ──────────────────────


class TestReadAllocation:
    def test_config_missing_status(self, reader: FuturesPanelReader) -> None:
        result = reader.read_allocation()
        assert result["status"] == "config_missing"

    def test_realized_count_matches_positions(
        self, project_root: Path, reader: FuturesPanelReader
    ) -> None:
        _write_paper_config(project_root, enabled_roots=["ES", "MES"])
        _write_paper_state(
            project_root,
            positions={
                "ESM26": {"side": "BUY", "quantity": 2, "fills_fifo": [[528000, 2]]},
                "MESM26": {"side": "SHORT", "quantity": 5, "fills_fifo": [[526000, 5]]},
            },
        )
        result = reader.read_allocation()
        assert result["status"] == "ok"
        assert result["enabled_roots"] == ["ES", "MES"]
        assert result["realized_open_contracts"] == 7  # 2 + 5
        assert result["realized_open_positions"] == 2  # 2 distinct contracts


# ───────────────────── composer ──────────────────────


def test_assemble_soft_fails_per_section(project_root: Path, reader: FuturesPanelReader) -> None:
    """No state files anywhere → each section reports its status
    instead of raising. Page can still render.
    """
    payload = reader.assemble().to_dict()
    # Composer always populates these keys.
    assert set(payload) >= {
        "positions",
        "tsmom",
        "beta_hedge",
        "roll_calendar",
        "allocation",
        "generated_at",
    }
    assert payload["positions"] == []
    assert payload["tsmom"]["status"] == "writer_not_wired"
    assert payload["beta_hedge"]["status"] == "writer_not_wired"
    assert payload["allocation"]["status"] == "config_missing"
    # Roll calendar uses default ["ES", "MES", "NQ", "MNQ"] when
    # paper config is absent — must still compute.
    assert len(payload["roll_calendar"]) >= 1


def test_assemble_with_everything_populated(project_root: Path, reader: FuturesPanelReader) -> None:
    _write_paper_config(project_root, enabled_roots=["ES", "MES"])
    _write_paper_state(
        project_root,
        positions={"ESM26": {"side": "BUY", "quantity": 1, "fills_fifo": [[528000, 1]]}},
    )
    (project_root / BETA_HEDGE_STATE_FILENAME).write_text(
        json.dumps(
            {
                "computed_at": "2026-06-01T12:00:00Z",
                "hedge_root": "MES",
                "dollar_beta_cents": 1_000_00,
                "target_hedge_quantity": -2,
                "front_month": "M26",
            }
        )
    )
    payload = reader.assemble().to_dict()
    assert len(payload["positions"]) == 1
    assert payload["beta_hedge"]["status"] == "ok"
    assert payload["allocation"]["status"] == "ok"
    assert payload["allocation"]["realized_open_contracts"] == 1


# ───────────────────── endpoint integration ──────────────────────


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app

    app = create_app(project_root)
    return TestClient(app)


def test_endpoint_returns_assembled_payload(client) -> None:
    """End-to-end: GET /api/portal/futures returns the dict shape the
    page consumes. Empty project_root → all sections in their
    writer-not-wired states.
    """
    resp = client.get("/api/portal/futures")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "positions" in body
    assert "tsmom" in body
    assert "beta_hedge" in body
    assert "roll_calendar" in body
    assert "allocation" in body
    assert "generated_at" in body
    # Status field present even in empty state.
    assert body["tsmom"]["status"] in {"writer_not_wired", "empty"}
    # Roll calendar always populated (pure compute).
    assert len(body["roll_calendar"]) >= 1
