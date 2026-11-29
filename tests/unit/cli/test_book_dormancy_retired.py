"""`sibyl monitor book-dormancy` skips a RETIRED book (monitoring.books.RETIRED_BOOKS): its
writer no longer runs, so its equity is flat by design, and judging it frozen would page
on the retirement itself (mlb and nhl, retired 2026-11-28)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from typer.testing import CliRunner

from sibyl.cli import app
from sibyl.monitoring.books import RETIRED_BOOKS


def _flat_state(path: Path) -> None:
    now = datetime.now(UTC)
    history = [
        {"ts": (now - timedelta(hours=h)).isoformat(), "equity_cents": 1_000_000} for h in range(30)
    ]
    path.write_text(json.dumps({"pnl_history": history}))


def test_a_retired_book_is_skipped_and_a_live_one_still_judged(tmp_path: Path) -> None:
    assert {"mlb", "nhl"} <= {b.key for b in RETIRED_BOOKS}
    for name in ("paper_mlb_state.json", "paper_nhl_state.json", "paper_economics_state.json"):
        _flat_state(tmp_path / name)
    res = CliRunner().invoke(
        app, ["monitor", "book-dormancy", "--no-alert", "--data-dir", str(tmp_path)]
    )
    assert res.exit_code == 0, res.output
    assert "skip mlb (retired)" in res.output and "skip nhl (retired)" in res.output
    assert "economics: FROZEN" in res.output
    assert "mlb: FROZEN" not in res.output and "nhl: FROZEN" not in res.output
