"""Tests for the Recommended-Actions worklist reader.

Covers WorklistReader.assemble end-to-end against a faked DB + faked
positions ledger:
  * rows ranked by conviction composite DESC
  * reason → action verb mapping (NEW_POSITION→BUY, INCREASE→ADD, …)
  * discounted-limit math: round(market × (1 − pct/100))
  * has_order flag + HOLD fallback for scored-but-not-ordered names
  * fail-soft: a sub-read raising lands in errors{} instead of crashing
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.monitoring import recommendations_panel as rp
from sibyl.monitoring.recommendations_panel import WorklistReader

# ── fakes ──────────────────────────────────────────────────────────────


def _score_blob(composite: float, accel: float = 0.0, last_price_cents: int | None = None) -> dict:
    """A ConvictionScore.to_dict()-shaped blob as stored in scores JSONB.

    ``last_price_cents`` is an optional price the reader falls back to when
    the live ledger has no mark for the name (e.g. a brand-new BUY the
    operator doesn't yet hold).
    """
    blob: dict = {
        "composite": composite,
        "by_source": {},
        "raw_magnitudes": {},
        "acceleration": accel,
        "missing_sources": [],
        "n_sources": 5,
        "timestamp": "2026-06-20T00:00:00+00:00",
        "uncertainty": 0.0,
    }
    if last_price_cents is not None:
        blob["last_price_cents"] = last_price_cents
    return blob


class _FakeCursor:
    """Cursor that returns the run row then the shadow rows per execute()."""

    def __init__(self, run_row, shadow_rows):
        self._run_row = run_row
        self._shadow_rows = shadow_rows
        self._mode = None

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return None

    def execute(self, sql, _params=None):
        self._mode = "run" if "FROM festina_runs" in sql else "shadow"

    def fetchone(self):
        return self._run_row

    def fetchall(self):
        return self._shadow_rows


class _FakeConn:
    def __init__(self, run_row, shadow_rows):
        self._run_row = run_row
        self._shadow_rows = shadow_rows

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return None

    def cursor(self):
        return _FakeCursor(self._run_row, self._shadow_rows)


class _FakeDB:
    def __init__(self, run_row, shadow_rows):
        self._run_row = run_row
        self._shadow_rows = shadow_rows

    def get_connection(self):
        return _FakeConn(self._run_row, self._shadow_rows)


class _FakePos:
    """Minimal positions_ledger Position stand-in for the ledger snapshot."""

    def __init__(self, contract_id, local_qty, basis_cents, mark_cents, ts):
        self.contract_id = contract_id
        self.local_qty = local_qty
        self.broker_qty = local_qty
        self.local_basis_cents = basis_cents
        self.mark_cents = mark_cents
        self.broker_reconciled_ts = ts
        self.mark_ts = ts


class _FakeLedger:
    def __init__(self, positions):
        self._positions = positions

    def snapshot(self, *, account, open_only=True):  # noqa: ARG002
        return list(self._positions)


@pytest.fixture(autouse=True)
def _clear_cache():
    rp._reset_worklist_cache()
    yield
    rp._reset_worklist_cache()


def _patch_sources(monkeypatch, *, run_row, shadow_rows, positions):
    monkeypatch.setattr("sibyl.db.get_db", lambda: _FakeDB(run_row, shadow_rows))
    monkeypatch.setattr("sibyl.positions.ledger.PositionsLedger", lambda: _FakeLedger(positions))


# ── tests ──────────────────────────────────────────────────────────────


def test_rows_ranked_by_composite_desc(monkeypatch, tmp_path: Path):
    now = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)
    run_at = datetime(2026, 6, 17, 13, 0, tzinfo=UTC)
    scores = {
        "AAPL": _score_blob(0.40, accel=0.5),
        "MSFT": _score_blob(0.80, accel=-0.2),
        "NVDA": _score_blob(0.60, accel=0.0),
    }
    run_row = (101, run_at, scores)
    # Shadow rows deliberately NOT in composite order to prove the reader sorts.
    shadow_rows = [
        ("AAPL", "HOLD", 0.40, 0.5),
        ("NVDA", "HOLD", 0.60, 0.0),
        ("MSFT", "HOLD", 0.80, -0.2),
    ]
    _patch_sources(monkeypatch, run_row=run_row, shadow_rows=shadow_rows, positions=[])

    payload = WorklistReader(tmp_path, now=now).assemble(capital_dollars=10000.0, discount_pct=2.0)

    tickers = [r["ticker"] for r in payload.rows]
    assert tickers == ["MSFT", "NVDA", "AAPL"]  # composite DESC
    assert payload.header["run_id"] == 101
    assert payload.header["n_scored"] == 3
    assert payload.header["stale"] is False  # 3 days < 10-day threshold
    assert payload.errors == {}


def test_store_close_fallback_makes_buy_new_actionable(monkeypatch, tmp_path: Path):
    """A high-conviction BUY-new name (not held, no score-blob price) is sized off the
    EquityDataStore last close. Without this fallback only already-HELD names would ever
    be actionable — the gmk-verified gap (Festina scores carry no prices; marks cover
    held names only)."""
    now = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)
    run_at = datetime(2026, 6, 17, 13, 0, tzinfo=UTC)
    scores = {"AAPL": _score_blob(0.90)}  # no last_price_cents in the blob
    run_row = (7, run_at, scores)
    shadow_rows = [("AAPL", "HOLD", 0.90, 0.0)]
    _patch_sources(monkeypatch, run_row=run_row, shadow_rows=shadow_rows, positions=[])
    # Not held → no mark; blob has no price → the store close is the only price.
    monkeypatch.setattr(WorklistReader, "_store_close_cents", lambda self, tickers: {"AAPL": 20000})

    payload = WorklistReader(tmp_path, now=now).assemble(capital_dollars=10000.0, discount_pct=2.0)

    row = next(r for r in payload.rows if r["ticker"] == "AAPL")
    assert row["has_order"] is True
    assert row["action"] == "BUY" and row["side"] == "BUY"
    assert row["limit_market_cents"] == 20000
    assert row["price_source"] == "store_close"
    assert row["shares"] is not None and row["shares"] > 0
    assert payload.header["n_actionable"] >= 1


def test_unpriceable_target_stays_ranked_without_order(monkeypatch, tmp_path: Path):
    """If even the store has no close, a target name is still SHOWN (ranked) but
    carries no order — never crashes, never a phantom order."""
    now = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)
    run_at = datetime(2026, 6, 17, 13, 0, tzinfo=UTC)
    scores = {"ZZZZ": _score_blob(0.90)}
    run_row = (7, run_at, scores)
    shadow_rows = [("ZZZZ", "HOLD", 0.90, 0.0)]
    _patch_sources(monkeypatch, run_row=run_row, shadow_rows=shadow_rows, positions=[])
    monkeypatch.setattr(WorklistReader, "_store_close_cents", lambda self, tickers: {})

    payload = WorklistReader(tmp_path, now=now).assemble(capital_dollars=10000.0, discount_pct=2.0)

    row = next(r for r in payload.rows if r["ticker"] == "ZZZZ")
    assert row["has_order"] is False
    assert row["limit_market_cents"] is None and row["shares"] is None


def test_action_mapping_and_discount_math(monkeypatch, tmp_path: Path):
    now = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)
    run_at = datetime(2026, 6, 17, 13, 0, tzinfo=UTC)
    # One high-conviction name, no current holding ⇒ NEW_POSITION ⇒ BUY.
    # Price comes from the score's last_price_cents fallback (the operator
    # doesn't yet hold it, so the ledger has no mark).
    scores = {"AAPL": _score_blob(0.90, last_price_cents=20000)}
    run_row = (7, run_at, scores)
    shadow_rows = [("AAPL", "HOLD", 0.90, 0.0)]
    _patch_sources(monkeypatch, run_row=run_row, shadow_rows=shadow_rows, positions=[])

    payload = WorklistReader(tmp_path, now=now).assemble(capital_dollars=10000.0, discount_pct=5.0)

    row = next(r for r in payload.rows if r["ticker"] == "AAPL")
    assert row["has_order"] is True
    assert row["action"] == "BUY"  # NEW_POSITION → BUY
    assert row["side"] == "BUY"
    assert row["limit_market_cents"] == 20000
    # BUY offset is BELOW market: round(20000 × (1 − 5/100)) == 19000
    assert row["limit_offset_cents"] == 19000
    assert row["side"] == "BUY"
    assert row["price_source"] == "score_fallback"  # no ledger mark; from the run
    assert row["shares"] is not None and row["shares"] > 0
    assert payload.header["n_actionable"] >= 1


def test_sell_offset_is_above_market_not_below(monkeypatch, tmp_path: Path):
    """The 'favorable' offset must flip direction for SELLs — an EXIT/TRIM should
    suggest a limit ABOVE the mark (sell higher), never below it (the bug a flat
    `market × (1 − pct)` would create: telling the operator to sell cheaper)."""
    now = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)
    run_at = datetime(2026, 6, 17, 13, 0, tzinfo=UTC)
    # Strongly bearish composite ⇒ EXIT verdict ⇒ a SELL of a held position.
    scores = {"AAPL": _score_blob(-0.90)}
    run_row = (7, run_at, scores)
    shadow_rows = [("AAPL", "EXIT", -0.90, 0.0)]
    pos = _FakePos("AAPL", local_qty=5, basis_cents=20000, mark_cents=20000, ts=now)
    _patch_sources(monkeypatch, run_row=run_row, shadow_rows=shadow_rows, positions=[pos])

    payload = WorklistReader(tmp_path, now=now).assemble(capital_dollars=10000.0, discount_pct=5.0)

    row = next(r for r in payload.rows if r["ticker"] == "AAPL")
    assert row["side"] == "SELL"
    assert row["limit_market_cents"] == 20000
    # SELL offset is ABOVE market: round(20000 × (1 + 5/100)) == 21000 — never 19000.
    assert row["limit_offset_cents"] == 21000
    assert row["price_source"] == "mark"  # held → priced off the ledger mark


def test_increase_maps_to_add(monkeypatch, tmp_path: Path):
    now = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)
    run_at = datetime(2026, 6, 17, 13, 0, tzinfo=UTC)
    scores = {"AAPL": _score_blob(0.90)}
    run_row = (7, run_at, scores)
    shadow_rows = [("AAPL", "HOLD", 0.90, 0.0)]
    # Already hold 1 share at $200; 10% of $10k = $1000 target ⇒ ~5 shares ⇒ ADD.
    pos = _FakePos("AAPL", local_qty=1, basis_cents=20000, mark_cents=20000, ts=now)
    _patch_sources(monkeypatch, run_row=run_row, shadow_rows=shadow_rows, positions=[pos])

    payload = WorklistReader(tmp_path, now=now).assemble(capital_dollars=10000.0, discount_pct=2.0)

    row = next(r for r in payload.rows if r["ticker"] == "AAPL")
    assert row["action"] == "ADD"  # INCREASE → ADD
    assert row["current_shares"] == 1
    assert row["current_value_cents"] == 20000  # 1 × 20000c mark


def test_hold_fallback_when_below_min_conviction(monkeypatch, tmp_path: Path):
    now = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)
    run_at = datetime(2026, 6, 17, 13, 0, tzinfo=UTC)
    # Composite 0.10 is below the 0.3 min-conviction gate ⇒ no order ⇒ HOLD.
    scores = {"XYZ": _score_blob(0.10)}
    run_row = (3, run_at, scores)
    shadow_rows = [("XYZ", "WATCH", 0.10, 0.0)]
    pos = _FakePos("XYZ", local_qty=0, basis_cents=0, mark_cents=5000, ts=now)
    _patch_sources(monkeypatch, run_row=run_row, shadow_rows=shadow_rows, positions=[pos])

    payload = WorklistReader(tmp_path, now=now).assemble()

    row = next(r for r in payload.rows if r["ticker"] == "XYZ")
    assert row["has_order"] is False
    assert row["action"] == "HOLD"
    assert row["side"] is None
    assert row["limit_market_cents"] is None
    assert payload.header["n_actionable"] == 0


def test_db_read_failure_soft_fails_into_errors(monkeypatch, tmp_path: Path):
    def _boom():
        raise RuntimeError("relation festina_runs does not exist")

    monkeypatch.setattr("sibyl.db.get_db", _boom)
    monkeypatch.setattr("sibyl.positions.ledger.PositionsLedger", lambda: _FakeLedger([]))

    payload = WorklistReader(tmp_path).assemble()

    # No raise — degraded to empty rows + an error key.
    assert payload.rows == []
    assert "run" in payload.errors
    assert payload.header["n_scored"] == 0
    assert payload.header["stale"] is True  # no run ⇒ stale


def test_ledger_failure_still_shows_conviction(monkeypatch, tmp_path: Path):
    now = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)
    run_at = datetime(2026, 6, 17, 13, 0, tzinfo=UTC)
    scores = {"AAPL": _score_blob(0.90)}
    run_row = (7, run_at, scores)
    shadow_rows = [("AAPL", "HOLD", 0.90, 0.0)]
    monkeypatch.setattr("sibyl.db.get_db", lambda: _FakeDB(run_row, shadow_rows))

    def _boom_ledger():
        raise RuntimeError("ledger unreachable")

    monkeypatch.setattr("sibyl.positions.ledger.PositionsLedger", _boom_ledger)

    payload = WorklistReader(tmp_path, now=now).assemble()

    assert "holdings" in payload.errors
    # Conviction row still present even though holdings couldn't be read.
    assert [r["ticker"] for r in payload.rows] == ["AAPL"]
    assert payload.rows[0]["composite"] == 0.90
