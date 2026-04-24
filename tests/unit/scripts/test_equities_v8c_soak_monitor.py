"""Tests for scripts/equities_v8c_soak_monitor.py.

Covers:
  * parquet output structure + idempotent re-append
  * rank IC / Sharpe / hit-rate computation
  * early-stop gate triggers after 2 consecutive weeks below 0.08
  * webhook dispatcher is wired (we stub it out) and decision JSONL
    is appended exactly once per trip
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"


@pytest.fixture
def soak_module():
    path = _SCRIPTS_DIR / "equities_v8c_soak_monitor.py"
    spec = importlib.util.spec_from_file_location("equities_v8c_soak_monitor", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["equities_v8c_soak_monitor"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("equities_v8c_soak_monitor", None)


# ----------------------------------------------------------- stub rec queue


class _StubRec:
    def __init__(
        self,
        *,
        strategy: str,
        confidence: float,
        realized_pnl_cents: int,
        updated_at: str,
        status: str = "filled",
    ) -> None:
        self.strategy = strategy
        self.confidence = confidence
        self.realized_pnl_cents = realized_pnl_cents
        self.updated_at = updated_at
        self.status = status


class _StubQueue:
    """Minimal stand-in for ``RecommendationQueue`` used by the monitor."""

    def __init__(self, recs: list[_StubRec]) -> None:
        self._recs = recs

    def current_state(self) -> dict[str, _StubRec]:
        return {str(i): rec for i, rec in enumerate(self._recs)}


def _iso(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---------------------------------------------------------- stat primitives


def test_spearman_ic_monotone(soak_module):
    # Perfectly positively correlated ranks → IC == 1
    xs = [0.1, 0.2, 0.3, 0.4, 0.5]
    ys = [10, 20, 30, 40, 50]
    assert soak_module.spearman_ic(xs, ys) == pytest.approx(1.0, abs=1e-9)


def test_spearman_ic_anti(soak_module):
    xs = [0.1, 0.2, 0.3, 0.4, 0.5]
    ys = [50, 40, 30, 20, 10]
    assert soak_module.spearman_ic(xs, ys) == pytest.approx(-1.0, abs=1e-9)


def test_spearman_ic_empty(soak_module):
    assert soak_module.spearman_ic([], []) == 0.0
    assert soak_module.spearman_ic([1.0], [1.0]) == 0.0


def test_hit_rate_and_sharpe(soak_module):
    assert soak_module.hit_rate([1, -1, 1, 1]) == pytest.approx(0.75)
    assert soak_module.hit_rate([]) == 0.0
    # All same → sharpe = 0 (zero variance)
    assert soak_module.sharpe_annualized([5, 5, 5]) == 0.0
    assert soak_module.sharpe_annualized([]) == 0.0


# --------------------------------------------------------- parquet output


def test_run_writes_parquet_with_both_variants(tmp_path, soak_module):
    now = datetime(2026, 4, 30, 5, 0, tzinfo=UTC)
    # Positive correlation for v8c
    v8c_recs = [
        _StubRec(
            strategy="equities_v8c_shadow",
            confidence=0.1 * i,
            realized_pnl_cents=i * 100,
            updated_at=_iso(now - timedelta(days=i % 7)),
        )
        for i in range(1, 10)
    ]
    # Flat for v7
    v7_recs = [
        _StubRec(
            strategy="equities_baseline",
            confidence=0.5,
            realized_pnl_cents=10 * (i % 3 - 1),
            updated_at=_iso(now - timedelta(days=i % 7)),
        )
        for i in range(1, 10)
    ]
    queue = _StubQueue(v8c_recs + v7_recs)

    parquet = tmp_path / "soak.parquet"
    decisions = tmp_path / "decisions.jsonl"

    summary = soak_module.run(
        now=now,
        parquet_path=parquet,
        decisions_path=decisions,
        queue=queue,
        fire_webhook=False,
    )

    assert summary["rows_written"] == 4  # 2 variants × 2 windows
    assert set(summary["variants"].keys()) == {
        "equities_baseline",
        "equities_v8c_shadow",
    }
    # v8c should have strong positive IC, v7 should not
    assert summary["variants"]["equities_v8c_shadow"]["rank_ic_14d"] > 0.5
    assert summary["variants"]["equities_baseline"]["rank_ic_14d"] <= 0.5

    import pandas as pd

    df = pd.read_parquet(parquet)
    assert set(df["variant"].unique()) == {
        "equities_baseline",
        "equities_v8c_shadow",
    }
    assert set(df["window_days"].unique()) == {7, 14}
    assert len(df) == 4


def test_run_is_idempotent_same_day(tmp_path, soak_module):
    now = datetime(2026, 4, 30, 5, 0, tzinfo=UTC)
    queue = _StubQueue(
        [
            _StubRec(
                strategy="equities_v8c_shadow",
                confidence=0.5,
                realized_pnl_cents=100,
                updated_at=_iso(now - timedelta(days=1)),
            ),
            _StubRec(
                strategy="equities_baseline",
                confidence=0.5,
                realized_pnl_cents=100,
                updated_at=_iso(now - timedelta(days=1)),
            ),
        ]
    )
    parquet = tmp_path / "soak.parquet"
    decisions = tmp_path / "decisions.jsonl"
    for _ in range(3):
        soak_module.run(
            now=now,
            parquet_path=parquet,
            decisions_path=decisions,
            queue=queue,
            fire_webhook=False,
        )

    import pandas as pd

    df = pd.read_parquet(parquet)
    # Even after three runs on the same day, we should still have
    # exactly 4 rows (2 variants × 2 windows).
    assert len(df) == 4


# --------------------------------------------------------- early-stop gate


def _seed_soak_parquet(
    parquet: Path,
    soak_module: Any,
    *,
    variant: str,
    ic_values: list[tuple[str, float]],
) -> None:
    """Write pre-computed (as_of, rank_ic) rows directly to parquet."""
    import pandas as pd

    rows = []
    for as_of, ic in ic_values:
        rows.append(
            {
                "as_of": as_of,
                "variant": variant,
                "window_days": 14,
                "n_fills": 30,
                "rank_ic": ic,
                "sharpe": 1.0,
                "hit_rate": 0.55,
            }
        )
    pd.DataFrame(rows).to_parquet(parquet, index=False)


def test_check_early_stop_trips_after_two_bad_weeks(tmp_path, soak_module):
    parquet = tmp_path / "soak.parquet"
    # 14 daily rows, IC well below 0.08 across two consecutive weeks
    base = datetime(2026, 5, 5, tzinfo=UTC)
    rows = []
    for i in range(14):
        rows.append(((base + timedelta(days=i)).date().isoformat(), 0.02))
    _seed_soak_parquet(parquet, soak_module, variant="equities_v8c_shadow", ic_values=rows)

    tripped, reason = soak_module.check_early_stop(
        parquet, variant="equities_v8c_shadow"
    )
    assert tripped is True
    assert "below" in reason.lower() or "0.08" in reason


def test_check_early_stop_not_tripped_when_ic_healthy(tmp_path, soak_module):
    parquet = tmp_path / "soak.parquet"
    base = datetime(2026, 5, 5, tzinfo=UTC)
    rows = [((base + timedelta(days=i)).date().isoformat(), 0.15) for i in range(14)]
    _seed_soak_parquet(parquet, soak_module, variant="equities_v8c_shadow", ic_values=rows)
    tripped, _ = soak_module.check_early_stop(parquet, variant="equities_v8c_shadow")
    assert tripped is False


def test_check_early_stop_insufficient_history(tmp_path, soak_module):
    parquet = tmp_path / "soak.parquet"
    base = datetime(2026, 5, 5, tzinfo=UTC)
    # Only 3 rows — not enough
    rows = [((base + timedelta(days=i)).date().isoformat(), 0.01) for i in range(3)]
    _seed_soak_parquet(parquet, soak_module, variant="equities_v8c_shadow", ic_values=rows)
    tripped, reason = soak_module.check_early_stop(parquet, variant="equities_v8c_shadow")
    assert tripped is False
    assert "insufficient" in reason.lower()


def test_run_writes_demote_decision_when_tripped(tmp_path, soak_module, monkeypatch):
    parquet = tmp_path / "soak.parquet"
    decisions = tmp_path / "decisions.jsonl"

    # Pre-seed two consecutive weeks of low IC
    base = datetime(2026, 5, 5, tzinfo=UTC)
    rows = [((base + timedelta(days=i)).date().isoformat(), 0.02) for i in range(14)]
    _seed_soak_parquet(parquet, soak_module, variant="equities_v8c_shadow", ic_values=rows)

    # Also seed v7 rows so both variants appear
    rows_v7 = [((base + timedelta(days=i)).date().isoformat(), 0.14) for i in range(14)]
    import pandas as pd

    v7_df = pd.DataFrame(
        [
            {
                "as_of": a,
                "variant": "equities_baseline",
                "window_days": 14,
                "n_fills": 30,
                "rank_ic": ic,
                "sharpe": 1.0,
                "hit_rate": 0.55,
            }
            for a, ic in rows_v7
        ]
    )
    combined = pd.concat([pd.read_parquet(parquet), v7_df], ignore_index=True)
    combined.to_parquet(parquet, index=False)

    # Make sure webhook dispatch is a no-op
    called: list[str] = []
    monkeypatch.setattr(soak_module, "_fire_webhook", lambda reason: called.append(reason))

    queue = _StubQueue([])  # no recent fills; we only care about the gate

    now = base + timedelta(days=15)
    summary = soak_module.run(
        now=now,
        parquet_path=parquet,
        decisions_path=decisions,
        queue=queue,
        fire_webhook=True,
    )

    assert summary["early_stop_tripped"] is True
    assert summary["demote_recommended"] is True
    assert decisions.exists()
    contents = decisions.read_text().strip().splitlines()
    assert len(contents) == 1
    rec = json.loads(contents[0])
    assert rec["decision"] == "RECOMMENDED_DEMOTE"
    assert rec["variant"] == "equities_v8c_shadow"
    assert called, "webhook dispatcher should have been invoked"

    # Running again same day: the decisions file must NOT grow again
    soak_module.run(
        now=now,
        parquet_path=parquet,
        decisions_path=decisions,
        queue=queue,
        fire_webhook=True,
    )
    contents2 = decisions.read_text().strip().splitlines()
    assert len(contents2) == 1
