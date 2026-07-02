"""persist_csp_expectancy_points — per-(config_id, params_version) expectancy
series glue (ADR-015/021). Fakes only: an in-memory db + a tmp ledger."""

from __future__ import annotations

import json

from sibyl.execution.csp_executor.expectancy import EXPIRED_WORTHLESS, CSPTrade
from sibyl.execution.csp_executor.measurement import persist_csp_expectancy_points


class FakeDb:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple]] = []

    def execute(self, query: str, params=None) -> None:
        self.executed.append((query, params))

    def fetch_all_dicts(self, query: str, params=None) -> list[dict]:
        return []


def _trade(i: int, config_id: str = "csp-aaaa1111", params_version: int = 1, pnl: int = 100):
    return CSPTrade(
        ticker="AAPL",
        festina_run_id=90 + i,
        strike_cents=9200,
        quantity=1,
        premium_cents=12000,
        outcome=EXPIRED_WORTHLESS,
        realized_pnl_cents=pnl,
        occ_symbol=f"AAPL2608{i:02d}P00092000",
        opened_at=f"2026-06-{i + 1:02d}T00:00:00.000000Z",
        settled_at=f"2026-07-{i + 1:02d}T00:00:00.000000Z",
        config_id=config_id,
        params_version=params_version,
    )


def test_persists_one_point_per_config(tmp_path, monkeypatch) -> None:
    """Two configs × ≥8 trades each → two rows, keyed per (config_id, version),
    sim-suffixed, with the sidecar mirrored to data/options/rolling_ic.jsonl."""
    from sibyl.monitoring import scoreboard as sb

    monkeypatch.setattr(sb, "_REPO_ROOT", tmp_path)
    trades = [_trade(i, config_id="csp-aaaa1111", pnl=100 + i) for i in range(9)]
    trades += [_trade(i, config_id="csp-bbbb2222", params_version=2, pnl=-50 - i) for i in range(8)]
    db = FakeDb()

    points = persist_csp_expectancy_points(trades, db=db, sim=True)

    assert len(points) == 2
    assert len(db.executed) == 2
    by_id = {p["model_id"]: p for p in points}
    assert set(by_id) == {"csp-aaaa1111:sim", "csp-bbbb2222:sim"}
    assert by_id["csp-aaaa1111:sim"]["model_version"] == 1
    assert by_id["csp-bbbb2222:sim"]["model_version"] == 2
    assert by_id["csp-aaaa1111:sim"]["expectancy_cents"] > 0
    assert by_id["csp-bbbb2222:sim"]["expectancy_cents"] < 0
    lines = (tmp_path / "data" / "options" / "rolling_ic.jsonl").read_text().splitlines()
    assert len(lines) == 2
    assert all(json.loads(ln)["metric_kind"] == "expectancy" for ln in lines)
    assert all(json.loads(ln)["rank_ic"] is None for ln in lines)


def test_below_min_trades_refused(monkeypatch, tmp_path) -> None:
    """A config with fewer than MIN_TRADES_FOR_FITNESS closed trades gets NO
    point (the expectancy estimate is noise — fail closed)."""
    from sibyl.monitoring import scoreboard as sb

    monkeypatch.setattr(sb, "_REPO_ROOT", tmp_path)
    db = FakeDb()
    points = persist_csp_expectancy_points([_trade(i) for i in range(7)], db=db)
    assert points == []
    assert db.executed == []


def test_legacy_identityless_trades_skipped(monkeypatch, tmp_path) -> None:
    """Legacy trades (config_id="") are never pooled into a config's series —
    even when numerous enough to clear the floor."""
    from sibyl.monitoring import scoreboard as sb

    monkeypatch.setattr(sb, "_REPO_ROOT", tmp_path)
    db = FakeDb()
    points = persist_csp_expectancy_points([_trade(i, config_id="") for i in range(10)], db=db)
    assert points == []
    assert db.executed == []


def test_empty_ledger_noop(tmp_path) -> None:
    db = FakeDb()
    assert persist_csp_expectancy_points(ledger_path=tmp_path / "nope.jsonl", db=db) == []
    assert db.executed == []


def test_db_failure_is_swallowed(monkeypatch, tmp_path) -> None:
    """A raising db must not propagate — measurement is off the order path."""
    from sibyl.monitoring import scoreboard as sb

    monkeypatch.setattr(sb, "_REPO_ROOT", tmp_path)

    class BoomDb:
        def execute(self, query, params=None):
            raise RuntimeError("pg down")

        def fetch_all_dicts(self, query, params=None):
            return []

    points = persist_csp_expectancy_points([_trade(i) for i in range(9)], db=BoomDb())
    assert points == []
