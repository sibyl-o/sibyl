"""Tests for the OCaml paper-book returns tap (stateful equity accumulator)."""

from __future__ import annotations

import json
from pathlib import Path

from sibyl.trading.ocaml_paper_returns import (
    EquityObservation,
    derive_daily_returns,
    read_checkpoint_equity,
    update_equity_history,
    write_ocaml_paper_returns,
)


def _write_checkpoint(path: Path, *, equity_cents: int, cycle_count: int, date: str) -> None:
    path.write_text(
        json.dumps(
            {
                "positions": [],
                "available_cents": equity_cents,
                "total_equity_cents": equity_cents,
                "cycle_count": cycle_count,
                "total_orders": 0,
                "saved_at": f"{date}T12:00:00.000000Z",
            }
        )
    )


# ── read_checkpoint_equity ──────────────────────────────────────────────


def test_read_checkpoint_parses_snapshot(tmp_path) -> None:
    ckpt = tmp_path / "ckpt.json"
    _write_checkpoint(ckpt, equity_cents=1_000_000, cycle_count=42, date="2026-06-20")
    obs = read_checkpoint_equity(str(ckpt))
    assert obs == EquityObservation(
        date="2026-06-20",
        equity_cents=1_000_000,
        cycle_count=42,
        saved_at="2026-06-20T12:00:00.000000Z",
    )


def test_read_checkpoint_missing_or_malformed_is_none(tmp_path) -> None:
    assert read_checkpoint_equity(str(tmp_path / "nope.json")) is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert read_checkpoint_equity(str(bad)) is None
    incomplete = tmp_path / "incomplete.json"
    incomplete.write_text(json.dumps({"saved_at": "2026-06-20T00:00:00Z"}))  # no equity
    assert read_checkpoint_equity(str(incomplete)) is None


# ── update_equity_history (dedup by date) ───────────────────────────────


def test_history_dedupes_by_date_last_wins(tmp_path) -> None:
    hist_path = str(tmp_path / "hist.json")
    update_equity_history(
        hist_path, EquityObservation("2026-06-20", 100, 1, "2026-06-20T09:00:00Z")
    )
    history = update_equity_history(
        hist_path, EquityObservation("2026-06-20", 150, 2, "2026-06-20T16:00:00Z")
    )
    assert set(history) == {"2026-06-20"}
    assert history["2026-06-20"]["equity_cents"] == 150  # later intraday obs wins
    # Persisted.
    assert json.loads(Path(hist_path).read_text())["2026-06-20"]["equity_cents"] == 150


# ── derive_daily_returns ────────────────────────────────────────────────


def test_derive_fractional_returns_in_date_order() -> None:
    history = {
        "2026-06-18": {"equity_cents": 1000, "cycle_count": 1},
        "2026-06-19": {"equity_cents": 1100, "cycle_count": 2},
        "2026-06-20": {"equity_cents": 1045, "cycle_count": 3},
    }
    rets = derive_daily_returns(history)
    assert rets == [1100 / 1000 - 1.0, 1045 / 1100 - 1.0]


def test_derive_skips_reset_boundary() -> None:
    # cycle_count drops 5 → 1 between 06-19 and 06-20: a paper restart. No return
    # may bridge that discontinuity, but the next pair resumes.
    history = {
        "2026-06-18": {"equity_cents": 1000, "cycle_count": 4},
        "2026-06-19": {"equity_cents": 1200, "cycle_count": 5},
        "2026-06-20": {"equity_cents": 1000, "cycle_count": 1},  # restart
        "2026-06-21": {"equity_cents": 1050, "cycle_count": 2},
    }
    rets = derive_daily_returns(history)
    assert rets == [1200 / 1000 - 1.0, 1050 / 1000 - 1.0]  # the reset pair is skipped


def test_derive_skips_nonpositive_base() -> None:
    history = {
        "2026-06-19": {"equity_cents": 0, "cycle_count": 1},
        "2026-06-20": {"equity_cents": 500, "cycle_count": 2},
    }
    assert derive_daily_returns(history) == []  # base equity 0 → undefined, skipped


# ── write_ocaml_paper_returns (end to end) ──────────────────────────────


def test_end_to_end_accumulates_across_invocations(tmp_path) -> None:
    ckpt = tmp_path / "ckpt.json"
    hist = str(tmp_path / "hist.json")
    out = str(tmp_path / "returns.json")

    # Day 1: one equity point → not enough for a return.
    _write_checkpoint(ckpt, equity_cents=1000, cycle_count=1, date="2026-06-18")
    assert write_ocaml_paper_returns(str(ckpt), hist, out) == 0
    assert json.loads(Path(out).read_text()) == []

    # Day 2 + Day 3: now two returns derivable.
    _write_checkpoint(ckpt, equity_cents=1100, cycle_count=2, date="2026-06-19")
    write_ocaml_paper_returns(str(ckpt), hist, out)
    _write_checkpoint(ckpt, equity_cents=1045, cycle_count=3, date="2026-06-20")
    n = write_ocaml_paper_returns(str(ckpt), hist, out)

    assert n == 2
    rets = json.loads(Path(out).read_text())
    assert rets == [1100 / 1000 - 1.0, 1045 / 1100 - 1.0]


def test_missing_checkpoint_is_failsoft(tmp_path) -> None:
    out = str(tmp_path / "returns.json")
    n = write_ocaml_paper_returns(str(tmp_path / "nope.json"), str(tmp_path / "h.json"), out)
    assert n == 0
    assert json.loads(Path(out).read_text()) == []


def test_checkpoint_glitch_preserves_prior_history(tmp_path) -> None:
    ckpt = tmp_path / "ckpt.json"
    hist = str(tmp_path / "hist.json")
    out = str(tmp_path / "returns.json")
    # Build three days of real history (→ two returns, past the min-2 guard).
    for day, equity, cycle in [
        ("2026-06-18", 1000, 1),
        ("2026-06-19", 1100, 2),
        ("2026-06-20", 1045, 3),
    ]:
        _write_checkpoint(ckpt, equity_cents=equity, cycle_count=cycle, date=day)
        write_ocaml_paper_returns(str(ckpt), hist, out)
    # Now the checkpoint vanishes — the tap must still emit the existing series.
    ckpt.unlink()
    n = write_ocaml_paper_returns(str(ckpt), hist, out)
    assert n == 2
    assert json.loads(Path(out).read_text()) == [1100 / 1000 - 1.0, 1045 / 1100 - 1.0]
