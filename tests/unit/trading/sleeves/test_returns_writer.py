"""tests/unit/trading/sleeves/test_returns_writer.py"""

import json

from sibyl.trading.sleeves.returns_writer import append_nav_point, write_returns_jsonl


def _read(p):
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


def test_append_and_derive_returns(tmp_path):
    hist = tmp_path / "hist.jsonl"
    out = tmp_path / "returns.jsonl"
    append_nav_point(hist, "2026-07-01", 1_000_000)
    append_nav_point(hist, "2026-07-02", 1_010_000)  # +1.0%
    append_nav_point(hist, "2026-07-03", 1_004_950)  # -0.5%
    n = write_returns_jsonl(hist, out)
    rows = _read(out)
    assert n == 2 and [r["date"] for r in rows] == ["2026-07-02", "2026-07-03"]
    assert rows[0]["return"] == 0.01
    assert rows[1]["return"] == -0.005


def test_same_date_overwrites_not_duplicates(tmp_path):
    hist = tmp_path / "hist.jsonl"
    append_nav_point(hist, "2026-07-01", 1_000_000)
    append_nav_point(hist, "2026-07-01", 1_002_000)  # intraday re-run
    assert _read(hist) == [{"date": "2026-07-01", "nav_cents": 1_002_000}]


def test_single_point_yields_empty_returns(tmp_path):
    hist = tmp_path / "hist.jsonl"
    out = tmp_path / "returns.jsonl"
    append_nav_point(hist, "2026-07-01", 1_000_000)
    assert write_returns_jsonl(hist, out) == 0
    assert out.read_text() == ""  # valid no-signal per CONTRACT.md
