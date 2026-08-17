"""tests/unit/trading/sleeves/test_returns_writer.py"""

import json

from sibyl.trading.sleeves.returns_writer import append_nav_point, write_returns_jsonl


def _read(p):
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


def test_append_and_derive_returns(tmp_path):
    hist = tmp_path / "hist.jsonl"
    out = tmp_path / "returns.jsonl"
    append_nav_point(hist, "2026-07-01", 1_000_000, attested_by="fixture")
    append_nav_point(hist, "2026-07-02", 1_010_000, attested_by="fixture")  # +1.0%
    append_nav_point(hist, "2026-07-03", 1_004_950, attested_by="fixture")  # -0.5%
    n = write_returns_jsonl(hist, out)
    rows = _read(out)
    assert n == 2 and [r["date"] for r in rows] == ["2026-07-02", "2026-07-03"]
    assert rows[0]["return"] == 0.01
    assert rows[1]["return"] == -0.005


def test_same_date_overwrites_not_duplicates(tmp_path):
    hist = tmp_path / "hist.jsonl"
    append_nav_point(hist, "2026-07-01", 1_000_000, attested_by="fixture")
    append_nav_point(hist, "2026-07-01", 1_002_000, attested_by="fixture")  # intraday re-run
    assert _read(hist) == [{"date": "2026-07-01", "nav_cents": 1_002_000, "attested_by": "fixture"}]


def test_single_point_yields_empty_returns(tmp_path):
    hist = tmp_path / "hist.jsonl"
    out = tmp_path / "returns.jsonl"
    append_nav_point(hist, "2026-07-01", 1_000_000, attested_by="fixture")
    assert write_returns_jsonl(hist, out) == 0
    assert out.read_text() == ""  # valid no-signal per CONTRACT.md


# --- Fix H: business-day gap filter — a withheld day withholds the spanning return ---


def test_friday_to_monday_is_one_business_day_and_emits(tmp_path):
    hist = tmp_path / "hist.jsonl"
    out = tmp_path / "returns.jsonl"
    append_nav_point(hist, "2026-07-03", 1_000_000, attested_by="fixture")  # Friday
    append_nav_point(hist, "2026-07-06", 1_010_000, attested_by="fixture")  # Monday
    n = write_returns_jsonl(hist, out)
    rows = _read(out)
    assert n == 1
    assert rows[0]["date"] == "2026-07-06"
    assert rows[0]["return"] == 0.01


def test_gap_spanning_a_withheld_weekday_does_not_emit(tmp_path):
    hist = tmp_path / "hist.jsonl"
    out = tmp_path / "returns.jsonl"
    append_nav_point(hist, "2026-07-06", 1_000_000, attested_by="fixture")  # Monday
    append_nav_point(
        hist, "2026-07-08", 1_050_000, attested_by="fixture"
    )  # Wednesday (Tuesday withheld)
    n = write_returns_jsonl(hist, out)
    assert n == 0
    assert out.read_text() == ""


def test_consecutive_weekdays_emit(tmp_path):
    hist = tmp_path / "hist.jsonl"
    out = tmp_path / "returns.jsonl"
    append_nav_point(hist, "2026-07-01", 1_000_000, attested_by="fixture")  # Wednesday
    append_nav_point(hist, "2026-07-02", 1_010_000, attested_by="fixture")  # Thursday
    n = write_returns_jsonl(hist, out)
    assert n == 1


# --- Fix J: a corrupt history line is skipped, not fatal ---


def test_corrupt_history_line_in_append_is_skipped(tmp_path):
    hist = tmp_path / "hist.jsonl"
    hist.write_text('{"date": "2026-07-01", "nav_cents": 1000000}\nNOT JSON\n')
    append_nav_point(hist, "2026-07-02", 1_010_000, attested_by="fixture")
    rows = _read(hist)
    assert [r["date"] for r in rows] == ["2026-07-01", "2026-07-02"]


def test_corrupt_history_line_in_write_returns_is_skipped(tmp_path):
    hist = tmp_path / "hist.jsonl"
    out = tmp_path / "returns.jsonl"
    hist.write_text(
        '{"date": "2026-07-01", "nav_cents": 1000000}\n'
        "NOT JSON\n"
        '{"date": "2026-07-02", "nav_cents": 1010000}\n'
    )
    n = write_returns_jsonl(hist, out)
    assert n == 1
    rows = _read(out)
    assert rows[0]["date"] == "2026-07-02"
    assert rows[0]["return"] == 0.01
