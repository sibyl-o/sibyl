"""Lever 2: futures-sleeve efficacy gate — returns derivation + PSR gate.

Mirrors tests/unit/research/test_strategy_tournament.py fixtures (the
``_edge_series`` helper + tmp_path json), since the gate reuses that module's
``_load_returns`` + ``probabilistic_sharpe_ratio``.
"""

from __future__ import annotations

import json
import math

from sibyl.trading.futures_efficacy import (
    MARK_FROZEN,
    MARK_PARQUET_SETTLE,
    append_daily_equity,
    futures_psr_passes,
    latest_equity_date,
    persist_futures_psr_point,
    write_futures_returns,
)


def _edge_series(mean: float, std: float, n: int = 60) -> list[float]:
    """Deterministic daily returns with ~given mean/std (sinusoid dither).

    Mirror of tests/unit/research/test_strategy_tournament.py::_edge_series.
    """
    return [mean + std * math.sin(i * 1.3) for i in range(n)]


def _write_paper_futures_state(path, equities: list[int]) -> None:
    """Write a fake paper_futures_state.json with a pnl_history equity curve.

    Mirrors the checkpoint shape extract_returns_from_checkpoints reads:
    ``pnl_history`` is a list of ``{"ts": ..., "equity_cents": ...}`` (cents).
    One entry per UTC day so the daily aggregation keeps every point.
    """
    history = [
        {"ts": f"2026-01-{i + 1:02d}T00:00:00Z", "equity_cents": eq}
        for i, eq in enumerate(equities)
    ]
    path.write_text(json.dumps({"pnl_history": history}))


def _write_settle_parquet(
    parquet_dir,
    last_date: str = "2026-01-31",
    root: str = "ES",
    skip_dates: set[str] | None = None,
) -> None:
    """Continuous-settle parquet with EVERY date 2026-01-01..``last_date`` — the
    mark-provenance source ``append_daily_equity`` checks each new row's date
    against by PER-DATE MEMBERSHIP (2026-07-02; previously a max-date coverage
    check, which this helper's 2-row shape could satisfy dishonestly).
    ``skip_dates`` punches mid-series holes (non-trading days / ingest gaps)."""
    from datetime import date, timedelta

    import pandas as pd

    skip = skip_dates or set()
    start, end = date(2026, 1, 1), date.fromisoformat(last_date)
    dates = [
        (start + timedelta(days=i)).isoformat()
        for i in range((end - start).days + 1)
        if (start + timedelta(days=i)).isoformat() not in skip
    ]
    parquet_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "observation_date": dates,
            "adjusted_settle_cents": [500000 + 100 * i for i in range(len(dates))],
        }
    ).to_parquet(parquet_dir / f"{root}_continuous.parquet")


class TestWriteFuturesReturns:
    def test_write_returns_from_checkpoint(self, tmp_path) -> None:
        """A rising/falling pnl_history → futures_returns.json json array of
        the right length whose pct-changes match the equity curve (derived via
        the durable ledger)."""
        ckpt = tmp_path / "paper_futures_state.json"
        out = tmp_path / "futures_returns.json"
        ledger = tmp_path / "futures_daily_equity.jsonl"
        # Equity curve in cents: rises then dips → 4 pct-changes.
        equities = [1_000_000, 1_010_000, 1_020_100, 1_010_000, 1_030_000]
        _write_paper_futures_state(ckpt, equities)

        _write_settle_parquet(tmp_path / "pq")

        n = write_futures_returns(
            checkpoint_path=str(ckpt),
            out_path=str(out),
            ledger_path=str(ledger),
            parquet_dir=str(tmp_path / "pq"),
        )

        assert n == len(equities) - 1
        written = json.loads(out.read_text())
        assert isinstance(written, list)
        assert len(written) == len(equities) - 1
        # Spot-check the pct-changes against the equity curve.
        expected = [equities[i + 1] / equities[i] - 1.0 for i in range(len(equities) - 1)]
        for got, exp in zip(written, expected, strict=True):
            assert math.isclose(got, exp, rel_tol=1e-9, abs_tol=1e-12)

    def test_missing_checkpoint_writes_empty_returns_zero(self, tmp_path) -> None:
        """No checkpoint → write [] and return 0 (fail-soft, never raises)."""
        out = tmp_path / "futures_returns.json"
        n = write_futures_returns(
            checkpoint_path=str(tmp_path / "does_not_exist.json"),
            out_path=str(out),
            ledger_path=str(tmp_path / "futures_daily_equity.jsonl"),
            parquet_dir=str(tmp_path / "pq"),
        )
        assert n == 0
        assert json.loads(out.read_text()) == []

    def test_single_point_history_writes_empty(self, tmp_path) -> None:
        """<2 ledger points → can't form a return → [] and 0."""
        ckpt = tmp_path / "paper_futures_state.json"
        out = tmp_path / "futures_returns.json"
        _write_paper_futures_state(ckpt, [1_000_000])
        _write_settle_parquet(tmp_path / "pq")
        n = write_futures_returns(
            checkpoint_path=str(ckpt),
            out_path=str(out),
            ledger_path=str(tmp_path / "futures_daily_equity.jsonl"),
            parquet_dir=str(tmp_path / "pq"),
        )
        assert n == 0
        assert json.loads(out.read_text()) == []

    def test_returns_survive_a_book_reset(self, tmp_path) -> None:
        """The point of the durable ledger: a checkpoint that wipes
        pnl_history (book reset) must NOT wipe the returns soak. After a
        3-day book → reset to a 1-day book, the returns file still reflects
        the full 4-day ledger (3 pct-changes)."""
        ckpt = tmp_path / "paper_futures_state.json"
        out = tmp_path / "futures_returns.json"
        ledger = tmp_path / "futures_daily_equity.jsonl"

        _write_settle_parquet(tmp_path / "pq")

        # First book: 3 distinct calendar dates.
        _write_paper_futures_state(ckpt, [1_000_000, 1_010_000, 1_020_000])
        write_futures_returns(
            checkpoint_path=str(ckpt),
            out_path=str(out),
            ledger_path=str(ledger),
            parquet_dir=str(tmp_path / "pq"),
        )

        # Book reset: pnl_history now holds ONLY a single later date.
        reset_history = [{"ts": "2026-01-04T00:00:00Z", "equity_cents": 1_030_000}]
        ckpt.write_text(json.dumps({"pnl_history": reset_history}))
        n = write_futures_returns(
            checkpoint_path=str(ckpt),
            out_path=str(out),
            ledger_path=str(ledger),
            parquet_dir=str(tmp_path / "pq"),
        )

        # Ledger retained the original 3 dates + the new 1 = 4 → 3 returns.
        assert n == 3
        written = json.loads(out.read_text())
        equities = [1_000_000, 1_010_000, 1_020_000, 1_030_000]
        expected = [equities[i + 1] / equities[i] - 1.0 for i in range(len(equities) - 1)]
        for got, exp in zip(written, expected, strict=True):
            assert math.isclose(got, exp, rel_tol=1e-9, abs_tol=1e-12)

    def test_zero_equity_day_skipped_no_crash(self, tmp_path) -> None:
        """A zero/negative equity day is skipped in the return derivation
        (no div-by-zero crash)."""
        ckpt = tmp_path / "paper_futures_state.json"
        out = tmp_path / "futures_returns.json"
        ledger = tmp_path / "futures_daily_equity.jsonl"
        # Day 2 equity is 0 → the (day2-day1)/day1 return is valid (0->... no:
        # prev=1_000_000 ok), but the day3 return uses prev=0 → must skip.
        _write_paper_futures_state(ckpt, [1_000_000, 0, 1_020_000])
        _write_settle_parquet(tmp_path / "pq")
        n = write_futures_returns(
            checkpoint_path=str(ckpt),
            out_path=str(out),
            ledger_path=str(ledger),
            parquet_dir=str(tmp_path / "pq"),
        )
        written = json.loads(out.read_text())
        # day1->day2 return = -1.0 (prev=1_000_000 > 0); day2->day3 skipped
        # (prev=0). So exactly one return, no crash.
        assert n == 1
        assert math.isclose(written[0], -1.0, rel_tol=1e-9, abs_tol=1e-12)


class TestAppendDailyEquity:
    def test_resamples_intraday_to_last_per_date(self, tmp_path) -> None:
        """Multiple intraday entries per date → one ledger row per date with
        the LAST equity_cents of that date."""
        ckpt = tmp_path / "paper_futures_state.json"
        ledger = tmp_path / "futures_daily_equity.jsonl"
        history = [
            {"ts": "2026-01-01T09:00:00Z", "equity_cents": 1_000_000},
            {"ts": "2026-01-01T16:00:00Z", "equity_cents": 1_005_000},  # last of 1/1
            {"ts": "2026-01-02T09:00:00Z", "equity_cents": 1_010_000},
            {"ts": "2026-01-02T16:00:00Z", "equity_cents": 1_012_000},  # last of 1/2
            {"ts": "2026-01-03T12:00:00Z", "equity_cents": 1_020_000},  # last of 1/3
        ]
        ckpt.write_text(json.dumps({"pnl_history": history}))
        _write_settle_parquet(tmp_path / "pq")

        appended = append_daily_equity(
            checkpoint_path=str(ckpt), ledger_path=str(ledger), parquet_dir=str(tmp_path / "pq")
        )

        assert appended == 3
        rows = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
        assert rows == [
            {"date": "2026-01-01", "equity_cents": 1_005_000, "mark_source": MARK_PARQUET_SETTLE},
            {"date": "2026-01-02", "equity_cents": 1_012_000, "mark_source": MARK_PARQUET_SETTLE},
            {"date": "2026-01-03", "equity_cents": 1_020_000, "mark_source": MARK_PARQUET_SETTLE},
        ]

    def test_dedup_same_checkpoint_appends_zero(self, tmp_path) -> None:
        """Calling twice with the same checkpoint appends 0 new rows."""
        ckpt = tmp_path / "paper_futures_state.json"
        ledger = tmp_path / "futures_daily_equity.jsonl"
        _write_paper_futures_state(ckpt, [1_000_000, 1_010_000, 1_020_000])
        _write_settle_parquet(tmp_path / "pq")

        kw = {
            "checkpoint_path": str(ckpt),
            "ledger_path": str(ledger),
            "parquet_dir": str(tmp_path / "pq"),
        }
        first = append_daily_equity(**kw)
        second = append_daily_equity(**kw)

        assert first == 3
        assert second == 0
        rows = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
        assert len(rows) == 3

    def test_survives_reset_retains_old_dates(self, tmp_path) -> None:
        """THE key property: a book reset wipes pnl_history but the ledger
        retains the old 3 + adds the new 1 = 4 rows, sorted by date."""
        ckpt = tmp_path / "paper_futures_state.json"
        ledger = tmp_path / "futures_daily_equity.jsonl"
        _write_paper_futures_state(ckpt, [1_000_000, 1_010_000, 1_020_000])
        _write_settle_parquet(tmp_path / "pq")
        kw = {
            "checkpoint_path": str(ckpt),
            "ledger_path": str(ledger),
            "parquet_dir": str(tmp_path / "pq"),
        }
        assert append_daily_equity(**kw) == 3

        # Reset: only one new, later date survives in the book.
        ckpt.write_text(
            json.dumps({"pnl_history": [{"ts": "2026-01-04T00:00:00Z", "equity_cents": 1_030_000}]})
        )
        appended = append_daily_equity(**kw)

        assert appended == 1
        rows = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
        assert [r["date"] for r in rows] == [
            "2026-01-01",
            "2026-01-02",
            "2026-01-03",
            "2026-01-04",
        ]
        assert rows[-1]["equity_cents"] == 1_030_000

    def test_missing_checkpoint_returns_zero(self, tmp_path) -> None:
        """Missing checkpoint → 0, never raises, no ledger written."""
        ledger = tmp_path / "futures_daily_equity.jsonl"
        n = append_daily_equity(
            checkpoint_path=str(tmp_path / "nope.json"), ledger_path=str(ledger)
        )
        assert n == 0
        assert not ledger.exists()


class TestFuturesPsrPasses:
    def test_psr_passes_strong_edge(self, tmp_path) -> None:
        """A strong positive edge over 60 returns → passes with PSR > 0.9."""
        p = tmp_path / "futures_returns.json"
        p.write_text(json.dumps(_edge_series(0.004, 0.004, n=60)))
        passes, psr, n = futures_psr_passes(str(p), min_returns=30, min_psr=0.5)
        assert passes is True
        assert psr is not None and psr > 0.9
        assert n == 60

    def test_psr_fails_too_few_returns(self, tmp_path) -> None:
        """10 returns < min_returns=30 → fail closed, psr None, n=10."""
        p = tmp_path / "futures_returns.json"
        p.write_text(json.dumps(_edge_series(0.004, 0.004, n=10)))
        passes, psr, n = futures_psr_passes(str(p), min_returns=30, min_psr=0.5)
        assert passes is False
        assert psr is None
        assert n == 10

    def test_psr_fails_zero_edge(self, tmp_path) -> None:
        """A ~zero-mean series scores PSR < 0.6 (the strategy_tournament
        zero-edge bound) → fails the gate (psr computed, not None).

        The deterministic sinusoid is not EXACTLY zero-Sharpe, so PSR lands
        just below the neutral region rather than below 0.5; we gate at the
        same 0.6 the tournament uses for its zero-edge case so this is an
        honest "no real edge → clamp" assertion."""
        p = tmp_path / "futures_returns.json"
        p.write_text(json.dumps(_edge_series(0.0, 0.01, n=60)))
        passes, psr, n = futures_psr_passes(str(p), min_returns=30, min_psr=0.6)
        assert passes is False
        assert psr is not None and psr < 0.6
        assert n == 60

    def test_missing_returns_file_fails_closed(self) -> None:
        """Nonexistent path → fail closed: (False, None, 0)."""
        passes, psr, n = futures_psr_passes(
            "/nonexistent/futures_returns.json", min_returns=30, min_psr=0.5
        )
        assert passes is False
        assert psr is None
        assert n == 0


class TestMarkProvenance:
    def test_no_parquet_stamps_frozen(self, tmp_path) -> None:
        """No continuous parquet at all (the frozen-book failure mode) → every
        new daily row is stamped mark_source='frozen'."""
        ckpt = tmp_path / "paper_futures_state.json"
        ledger = tmp_path / "futures_daily_equity.jsonl"
        _write_paper_futures_state(ckpt, [1_000_000, 1_010_000])
        append_daily_equity(
            checkpoint_path=str(ckpt),
            ledger_path=str(ledger),
            parquet_dir=str(tmp_path / "no_such_dir"),
        )
        rows = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
        assert [r["mark_source"] for r in rows] == [MARK_FROZEN, MARK_FROZEN]

    def test_stale_parquet_stamps_frozen_beyond_coverage(self, tmp_path) -> None:
        """Days beyond the parquet's max observation_date are frozen; covered
        days are parquet_settle."""
        ckpt = tmp_path / "paper_futures_state.json"
        ledger = tmp_path / "futures_daily_equity.jsonl"
        _write_paper_futures_state(ckpt, [1_000_000, 1_010_000, 1_020_000])  # 1/1..1/3
        _write_settle_parquet(tmp_path / "pq", last_date="2026-01-02")
        append_daily_equity(
            checkpoint_path=str(ckpt), ledger_path=str(ledger), parquet_dir=str(tmp_path / "pq")
        )
        rows = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
        assert [r["mark_source"] for r in rows] == [
            MARK_PARQUET_SETTLE,
            MARK_PARQUET_SETTLE,
            MARK_FROZEN,
        ]

    def test_frozen_day_yields_no_return_point(self, tmp_path) -> None:
        """THE ADR-021 assertion: a frozen-mark day is DROPPED — no flat 0.0
        return point. 1/1 and 1/2 are parquet-covered, 1/3 is frozen (equity
        flat at the stale mark) → exactly ONE return (1/1→1/2), not two."""
        ckpt = tmp_path / "paper_futures_state.json"
        out = tmp_path / "futures_returns.json"
        ledger = tmp_path / "futures_daily_equity.jsonl"
        _write_paper_futures_state(ckpt, [1_000_000, 1_010_000, 1_010_000])  # 1/3 flat
        _write_settle_parquet(tmp_path / "pq", last_date="2026-01-02")
        n = write_futures_returns(
            checkpoint_path=str(ckpt),
            out_path=str(out),
            ledger_path=str(ledger),
            parquet_dir=str(tmp_path / "pq"),
        )
        assert n == 1
        written = json.loads(out.read_text())
        assert math.isclose(written[0], 0.01, rel_tol=1e-9)
        assert 0.0 not in written  # the frozen day never becomes a fake-zero point

    def test_legacy_rows_without_mark_source_are_kept(self, tmp_path) -> None:
        """Pre-provenance ledger rows (no mark_source) are NOT dropped — unknown
        provenance is not evidence of a frozen mark (forward-only change)."""
        out = tmp_path / "futures_returns.json"
        ledger = tmp_path / "futures_daily_equity.jsonl"
        ledger.write_text(
            json.dumps({"date": "2026-01-01", "equity_cents": 1_000_000})
            + "\n"
            + json.dumps({"date": "2026-01-02", "equity_cents": 1_010_000})
            + "\n"
        )
        n = write_futures_returns(
            checkpoint_path=str(tmp_path / "nope.json"),
            out_path=str(out),
            ledger_path=str(ledger),
            parquet_dir=str(tmp_path / "pq"),
        )
        assert n == 1

    def test_mid_series_gap_stays_frozen_after_parquet_advances(self, tmp_path) -> None:
        """Item-5 regression (panel-approved 2026-07-02): a mid-series
        non-trading-day / ingest-hole date — ABSENT from the parquet but BELOW
        its max — must stamp 'frozen'. The old max-date coverage check stamped
        it parquet_settle the moment the parquet advanced past it."""
        ckpt = tmp_path / "paper_futures_state.json"
        ledger = tmp_path / "futures_daily_equity.jsonl"
        _write_paper_futures_state(ckpt, [1_000_000, 1_000_000, 1_020_000])  # 1/1..1/3
        # Parquet advanced to 1/3 but 1/2 is a hole (no real settle existed).
        _write_settle_parquet(tmp_path / "pq", last_date="2026-01-03", skip_dates={"2026-01-02"})
        append_daily_equity(
            checkpoint_path=str(ckpt), ledger_path=str(ledger), parquet_dir=str(tmp_path / "pq")
        )
        rows = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
        assert [r["mark_source"] for r in rows] == [
            MARK_PARQUET_SETTLE,
            MARK_FROZEN,  # mid-series gap: below parquet max, still honest-frozen
            MARK_PARQUET_SETTLE,
        ]

    def test_rewrite_preserves_existing_mark_source(self, tmp_path) -> None:
        """Absorbing a later day rewrites the ledger file but must preserve the
        earlier rows' mark_source verbatim."""
        ckpt = tmp_path / "paper_futures_state.json"
        ledger = tmp_path / "futures_daily_equity.jsonl"
        ledger.write_text(
            json.dumps(
                {"date": "2026-01-01", "equity_cents": 1_000_000, "mark_source": MARK_FROZEN}
            )
            + "\n"
        )
        ckpt.write_text(
            json.dumps({"pnl_history": [{"ts": "2026-01-02T00:00:00Z", "equity_cents": 1_010_000}]})
        )
        _write_settle_parquet(tmp_path / "pq")
        append_daily_equity(
            checkpoint_path=str(ckpt), ledger_path=str(ledger), parquet_dir=str(tmp_path / "pq")
        )
        rows = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
        assert rows[0]["mark_source"] == MARK_FROZEN
        assert rows[1]["mark_source"] == MARK_PARQUET_SETTLE


class _FakeDb:
    """Captures execute() calls — the scoreboard _DbLike slice the writer needs.

    ``last_anchor`` (optional datetime) is served to the writer's
    last-persisted-anchor probe (the item-4 idempotency skip)."""

    def __init__(self, last_anchor=None) -> None:
        self.executed: list[tuple[str, tuple]] = []
        self.anchor_queries: list[tuple[str, tuple]] = []
        self._last_anchor = last_anchor

    def execute(self, query: str, params=None) -> None:
        self.executed.append((query, params))

    def fetch_all_dicts(self, query: str, params=None) -> list[dict]:
        if "max(window_anchor)" in query:
            self.anchor_queries.append((query, params))
            return [{"last_anchor": self._last_anchor}]
        return []


class TestPersistFuturesPsrPoint:
    def _ledger(self, tmp_path, n: int = 40) -> str:
        from datetime import date, timedelta

        ledger = tmp_path / "futures_daily_equity.jsonl"
        lines = [
            json.dumps(
                {
                    "date": (date(2026, 2, 1) + timedelta(days=i)).isoformat(),
                    "equity_cents": 1_000_000 + i * 1_000,
                }
            )
            for i in range(n)
        ]
        ledger.write_text("\n".join(lines) + "\n")
        return str(ledger)

    def test_persists_point_with_sim_suffix(self, tmp_path, monkeypatch) -> None:
        """A ≥floor series persists one row; model_id carries ':sim' (paper
        fills) and the sidecar lands in data/futures/rolling_ic.jsonl."""
        from sibyl.monitoring import scoreboard as sb

        # data_root's default_factory reads sb._REPO_ROOT at call time.
        monkeypatch.setattr(sb, "_REPO_ROOT", tmp_path)
        returns = tmp_path / "futures_returns.json"
        returns.write_text(json.dumps(_edge_series(0.004, 0.004, n=39)))
        db = _FakeDb()
        point = persist_futures_psr_point(
            min_returns=30,
            returns_path=str(returns),
            ledger_path=self._ledger(tmp_path, n=40),
            db=db,
        )
        assert point is not None
        assert point["model_id"] == "futures_paper_book:sim"
        assert point["metric_kind"] == "psr"
        assert point["psr"] is not None and point["psr"] > 0.9
        assert len(db.executed) == 1
        sidecar = tmp_path / "data" / "futures" / "rolling_ic.jsonl"
        rec = json.loads(sidecar.read_text().splitlines()[-1])
        assert rec["rank_ic"] is None  # a PSR is never mislabelled as an IC
        assert rec["psr"] == point["psr"]

    def test_below_floor_refused(self, tmp_path) -> None:
        """n below the futures_psr_passes floor → None, nothing written."""
        returns = tmp_path / "futures_returns.json"
        returns.write_text(json.dumps(_edge_series(0.004, 0.004, n=10)))
        db = _FakeDb()
        point = persist_futures_psr_point(
            min_returns=30,
            returns_path=str(returns),
            ledger_path=self._ledger(tmp_path, n=11),
            db=db,
        )
        assert point is None
        assert db.executed == []

    def test_no_anchor_refused(self, tmp_path) -> None:
        """No daily-equity ledger → no window_anchor → None, nothing written."""
        returns = tmp_path / "futures_returns.json"
        returns.write_text(json.dumps(_edge_series(0.004, 0.004, n=40)))
        db = _FakeDb()
        point = persist_futures_psr_point(
            min_returns=30,
            returns_path=str(returns),
            ledger_path=str(tmp_path / "missing.jsonl"),
            db=db,
        )
        assert point is None
        assert db.executed == []

    def test_latest_equity_date(self, tmp_path) -> None:
        assert latest_equity_date(str(tmp_path / "missing.jsonl")) is None
        assert latest_equity_date(self._ledger(tmp_path, n=3)) == "2026-02-03"

    def _ledger_with_frozen_tail(self, tmp_path, n: int = 40, n_frozen: int = 3) -> str:
        """A ledger whose LAST ``n_frozen`` days are frozen-mark rows (a parquet
        freeze) — the shape that made the old latest-equity-date anchor advance
        daily with zero new information."""
        from datetime import date, timedelta

        ledger = tmp_path / "futures_daily_equity.jsonl"
        lines = []
        for i in range(n):
            row = {
                "date": (date(2026, 2, 1) + timedelta(days=i)).isoformat(),
                "equity_cents": 1_000_000 + i * 1_000,
            }
            if i >= n - n_frozen:
                row["mark_source"] = MARK_FROZEN
            lines.append(json.dumps(row))
        ledger.write_text("\n".join(lines) + "\n")
        return str(ledger)

    def test_latest_equity_date_exclude_frozen(self, tmp_path) -> None:
        path = self._ledger_with_frozen_tail(tmp_path, n=5, n_frozen=2)
        assert latest_equity_date(path) == "2026-02-05"
        # Non-frozen anchor: the frozen tail is ignored; legacy rows (no
        # mark_source) count as non-frozen.
        assert latest_equity_date(path, exclude_frozen=True) == "2026-02-03"

    def test_anchor_is_last_nonfrozen_date(self, tmp_path, monkeypatch) -> None:
        """Item-4 (panel-approved 2026-07-02): window_anchor = the last NON-frozen
        mark date, so a parquet freeze cannot advance the anchor."""
        from datetime import UTC, datetime

        from sibyl.monitoring import scoreboard as sb

        monkeypatch.setattr(sb, "_REPO_ROOT", tmp_path)
        returns = tmp_path / "futures_returns.json"
        returns.write_text(json.dumps(_edge_series(0.004, 0.004, n=36)))
        db = _FakeDb()  # no prior point → writes
        point = persist_futures_psr_point(
            min_returns=30,
            returns_path=str(returns),
            ledger_path=self._ledger_with_frozen_tail(tmp_path, n=5, n_frozen=2),
            db=db,
        )
        assert point is not None
        assert len(db.executed) == 1
        # window_anchor param = 2026-02-03 (last non-frozen), NOT 2026-02-05
        # (the frozen tail's latest date).
        _query, params = db.executed[0]
        anchors = [p for p in params if str(p).startswith("2026-02")]
        assert anchors == [datetime(2026, 2, 3, tzinfo=UTC)]

    def test_skips_write_when_no_new_nonfrozen_date(self, tmp_path) -> None:
        """Item-4 idempotency: when the last persisted point already covers the
        last non-frozen date, the write is SKIPPED entirely — the series must not
        grow (or churn) a row per run during a freeze."""
        from datetime import UTC, datetime

        returns = tmp_path / "futures_returns.json"
        returns.write_text(json.dumps(_edge_series(0.004, 0.004, n=36)))
        ledger = self._ledger_with_frozen_tail(tmp_path, n=5, n_frozen=2)
        # Last persisted anchor == the ledger's last non-frozen date (2026-02-03).
        db = _FakeDb(last_anchor=datetime(2026, 2, 3, tzinfo=UTC))
        point = persist_futures_psr_point(
            min_returns=30, returns_path=str(returns), ledger_path=ledger, db=db
        )
        assert point is None
        assert db.executed == []  # nothing written
        # The probe queried the ':sim'-suffixed series identity.
        assert db.anchor_queries and db.anchor_queries[0][1][0] == "futures_paper_book:sim"

    def test_writes_when_nonfrozen_date_advances(self, tmp_path, monkeypatch) -> None:
        """A genuinely-new non-frozen mark date advances past the last persisted
        anchor → the point IS written."""
        from datetime import UTC, datetime

        from sibyl.monitoring import scoreboard as sb

        monkeypatch.setattr(sb, "_REPO_ROOT", tmp_path)
        returns = tmp_path / "futures_returns.json"
        returns.write_text(json.dumps(_edge_series(0.004, 0.004, n=36)))
        ledger = self._ledger_with_frozen_tail(tmp_path, n=5, n_frozen=2)
        db = _FakeDb(last_anchor=datetime(2026, 2, 2, tzinfo=UTC))  # behind 2026-02-03
        point = persist_futures_psr_point(
            min_returns=30, returns_path=str(returns), ledger_path=ledger, db=db
        )
        assert point is not None
        assert len(db.executed) == 1


# ── Wave-3: dated CONTRACT-shape twin for the §3 Family-B paired comparison ──


class TestDatedReturnsTwin:
    """write_futures_returns also emits data/research/futures_paper_book.jsonl:
    same frozen-drop rows as the PSR array, but gap-spanning returns WITHHELD
    (a multi-day unit date-paired against a single-day MOP return would be
    apples-to-oranges — the sleeve returns-writer's 1-business-day rule)."""

    @staticmethod
    def _ledger(tmp_path, rows):
        p = tmp_path / "ledger.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        return p

    def test_dated_rows_written_contract_shape(self, tmp_path) -> None:
        from sibyl.trading.futures_efficacy import write_futures_returns

        ledger = self._ledger(
            tmp_path,
            [
                {"date": "2026-07-06", "equity_cents": 100_000},  # Mon
                {"date": "2026-07-07", "equity_cents": 101_000},  # Tue
                {"date": "2026-07-08", "equity_cents": 100_500},  # Wed
            ],
        )
        dated = tmp_path / "futures_paper_book.jsonl"
        n = write_futures_returns(
            checkpoint_path=str(tmp_path / "missing.json"),
            out_path=str(tmp_path / "returns.json"),
            ledger_path=str(ledger),
            parquet_dir=str(tmp_path),
            dated_out_path=str(dated),
        )
        assert n == 2  # flat PSR array count
        rows = [json.loads(x) for x in dated.read_text().splitlines()]
        assert [r["date"] for r in rows] == ["2026-07-07", "2026-07-08"]
        assert abs(rows[0]["return"] - 0.01) < 1e-9

    def test_gap_spanning_return_withheld_from_dated_only(self, tmp_path) -> None:
        from sibyl.trading.futures_efficacy import write_futures_returns

        # Tue then Thu (Wed missing): the PSR array keeps the spanning return;
        # the dated twin withholds it.
        ledger = self._ledger(
            tmp_path,
            [
                {"date": "2026-07-07", "equity_cents": 100_000},  # Tue
                {"date": "2026-07-09", "equity_cents": 102_000},  # Thu
            ],
        )
        dated = tmp_path / "futures_paper_book.jsonl"
        n = write_futures_returns(
            checkpoint_path=str(tmp_path / "missing.json"),
            out_path=str(tmp_path / "returns.json"),
            ledger_path=str(ledger),
            parquet_dir=str(tmp_path),
            dated_out_path=str(dated),
        )
        assert n == 1  # spanning return kept in the flat array
        assert dated.read_text() == ""  # withheld from the paired series

    def test_frozen_mark_dropped_from_both(self, tmp_path) -> None:
        from sibyl.trading.futures_efficacy import write_futures_returns

        ledger = self._ledger(
            tmp_path,
            [
                {"date": "2026-07-06", "equity_cents": 100_000},
                {"date": "2026-07-07", "equity_cents": 999_999, "mark_source": "frozen"},
                {"date": "2026-07-08", "equity_cents": 101_000},
            ],
        )
        dated = tmp_path / "futures_paper_book.jsonl"
        write_futures_returns(
            checkpoint_path=str(tmp_path / "missing.json"),
            out_path=str(tmp_path / "returns.json"),
            ledger_path=str(ledger),
            parquet_dir=str(tmp_path),
            dated_out_path=str(dated),
        )
        # Mon->Wed spans 2 business days after the frozen Tue drop: dated
        # twin withholds it; nothing references the frozen equity.
        assert dated.read_text() == ""
