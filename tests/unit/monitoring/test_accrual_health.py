"""Weekly M2/M4 accrual health (VS-13): detections, gauges, and the K clock."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

from sibyl.monitoring.accrual_health import (
    ClockReading,
    evaluate_exit_code,
    m2_legacy_reading,
    m4_reading,
    run_checks,
    wave3b_reading,
)
from sibyl.trading.sleeves.campaign import WAVE_3B

AS_OF = date(2026, 9, 7)  # a Monday
EFFECTIVE = "2026-09-02"


def _bdays_back(d: date, n: int) -> date:
    cur = d
    while n:
        cur -= timedelta(days=1)
        if cur.weekday() < 5:
            n -= 1
    return cur


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _daily(start: str, end: str) -> list[str]:
    a, b = date.fromisoformat(start), date.fromisoformat(end)
    out, cur = [], a
    while cur <= b:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _repo(tmp_path: Path, *, member_last="2026-09-04", bench_realizations=("2026-09-03",)):
    repo = tmp_path
    doc = repo / "docs/amend.md"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_bytes(b"the filed amendment, frozen\n")
    rec = replace(
        WAVE_3B,
        effective_date=EFFECTIVE,
        amendment_doc="docs/amend.md",
        amendment_sha256=hashlib.sha256(doc.read_bytes()).hexdigest(),
    )
    arm = rec.members[0]
    sessions = []
    fill_day = _bdays_back(AS_OF, 7)
    sessions.append(
        {
            "session_date": fill_day.isoformat(),
            "arm": arm,
            "status": "filled",
            "reason": "filled",
            "exchange_order_id": "ord-1",
            "filled_qty": 1,
            "max_loss_cents": 45_000,
        }
    )
    for n in range(6, 0, -1):
        sessions.append(
            {
                "session_date": _bdays_back(AS_OF, n).isoformat(),
                "arm": arm,
                "status": "no_trade",
                "reason": "no_signal",
            }
        )
    _write_jsonl(repo / f"data/sleeves/sessions_{arm}.jsonl", sessions)
    days = _daily(EFFECTIVE, member_last)
    _write_jsonl(
        repo / f"data/research/options_sleeve_returns/{rec.member_series[0]}.jsonl",
        [{"date": d, "return": 0.001} for d in days],
    )
    _write_jsonl(
        repo / f"data/research/options_sleeve_returns/{rec.benchmark_series}.jsonl",
        [{"date": d, "return": 0.0, "realization": d in bench_realizations} for d in days],
    )
    _write_jsonl(
        repo / f"data/research/options_sleeve_returns/{rec.internal_control_series}.jsonl",
        [{"date": d, "return": 0.001} for d in days],
    )
    return repo, rec


def test_an_accruing_campaign_reads_ok(tmp_path: Path) -> None:
    repo, rec = _repo(tmp_path)
    r = wave3b_reading(repo, as_of=AS_OF, record=rec)
    assert r.status == "ok", r
    assert r.measured["registration"]["verified_fills"] == 1
    assert r.measured["windows"]["k"] == 0  # one edge, no complete window yet


def test_an_edited_filing_is_a_detection_not_a_pass(tmp_path: Path) -> None:
    repo, rec = _repo(tmp_path)
    (repo / rec.amendment_doc).write_bytes(b"quietly edited\n")
    r = wave3b_reading(repo, as_of=AS_OF, record=rec)
    assert r.status == "detected" and any("no longer match" in x for x in r.inferred)


def test_a_missing_filing_is_a_detection(tmp_path: Path) -> None:
    repo, rec = _repo(tmp_path)
    (repo / rec.amendment_doc).unlink()
    r = wave3b_reading(repo, as_of=AS_OF, record=rec)
    assert r.status == "detected" and any("missing" in x for x in r.inferred)


def test_a_frozen_member_series_is_a_detection(tmp_path: Path) -> None:
    repo, rec = _repo(tmp_path, member_last="2026-09-02")
    # As of Tue 09-08 the member's last row (Wed 09-02) is 4 business days old —
    # over the 3-bday bound — while the sessions (last: Fri 09-04) are within
    # theirs: only the RETURNS series froze (the writer died), and that is the
    # one detection expected.
    r = wave3b_reading(repo, as_of=date(2026, 9, 8), record=rec)
    assert r.status == "detected"
    assert any("member_series" in x and "not being written" in x for x in r.inferred)


def test_calibration_rows_never_pair(tmp_path: Path) -> None:
    """Member rows before the effective date are excluded from the K clock."""
    repo, rec = _repo(tmp_path, bench_realizations=("2026-08-25", "2026-09-03"))
    member = repo / f"data/research/options_sleeve_returns/{rec.member_series[0]}.jsonl"
    pre = [{"date": d, "return": 0.002} for d in _daily("2026-08-21", "2026-09-01")]
    rows = [json.loads(x) for x in member.read_text().splitlines()]
    _write_jsonl(member, pre + rows)
    bench = repo / f"data/research/options_sleeve_returns/{rec.benchmark_series}.jsonl"
    brows = [
        {"date": d, "return": 0.0, "realization": d in ("2026-08-25", "2026-09-03")}
        for d in _daily("2026-08-21", "2026-09-04")
    ]
    _write_jsonl(bench, brows)
    r = wave3b_reading(repo, as_of=AS_OF, record=rec)
    assert r.measured["calibration_rows_excluded"] == len(pre)
    # the (08-25, 09-03] window spans pre-effective member dates → excluded, not paired
    assert r.measured["windows"]["k"] == 0


def test_reaching_the_k_floor_announces_the_first_look(tmp_path: Path) -> None:
    repo, rec = _repo(tmp_path, bench_realizations=("2026-09-02", "2026-09-04"))
    r = wave3b_reading(repo, as_of=AS_OF, record=replace(rec, k_floor=1))
    assert r.measured["windows"]["k"] == 1
    assert r.measured["windows"]["first_look_reached"] is True
    assert any("FIRST LOOK" in x for x in r.inferred)
    assert any("operator action" in x for x in r.inferred)


def test_m4_fresh_sidecar_and_settled_rows_read_ok(tmp_path: Path) -> None:
    side = tmp_path / "data/research/watch_mlb.json"
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text(json.dumps({"verdict": "WATCH", "candidate": "mlb_x", "n_used": 40}))
    now = side.stat().st_mtime + 3600
    r = m4_reading(tmp_path, as_of=AS_OF, now_ts=now, settled_count_fn=lambda d, w: 37)
    assert r.status == "ok" and r.measured["settled_mlb"]["rows"] == 37


def test_m4_stale_sidecar_is_a_detection(tmp_path: Path) -> None:
    side = tmp_path / "data/research/adr025_mlb_look1_latest.json"
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text(json.dumps({"verdict": "FAIL", "candidate": "mlb_20260712"}))
    now = side.stat().st_mtime + 20 * 86400
    r = m4_reading(tmp_path, as_of=AS_OF, now_ts=now, settled_count_fn=lambda d, w: 12)
    assert r.status == "detected" and any("days old" in x for x in r.inferred)


def test_m4_starvation_is_a_detection_and_pg_down_is_unmeasurable(tmp_path: Path) -> None:
    side = tmp_path / "data/research/watch_mlb.json"
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text(json.dumps({"verdict": "WATCH"}))
    now = side.stat().st_mtime + 60
    starved = m4_reading(tmp_path, as_of=AS_OF, now_ts=now, settled_count_fn=lambda d, w: 0)
    assert starved.status == "detected" and any("STARVED" in x for x in starved.inferred)
    down = m4_reading(tmp_path, as_of=AS_OF, now_ts=now, settled_count_fn=lambda d, w: None)
    assert down.status == "unmeasurable"
    unwired = m4_reading(tmp_path, as_of=AS_OF, now_ts=now, settled_count_fn=None)
    assert unwired.status == "unmeasurable"


def test_m4_without_any_sidecar_is_unmeasurable(tmp_path: Path) -> None:
    (tmp_path / "data/research").mkdir(parents=True)
    r = m4_reading(tmp_path, as_of=AS_OF, now_ts=0.0, settled_count_fn=lambda d, w: 5)
    assert r.status == "unmeasurable" and any("no face" in x for x in r.inferred)


def test_m2_legacy_is_an_echo_never_a_detection(tmp_path: Path) -> None:
    r = m2_legacy_reading(tmp_path)  # file missing entirely
    assert r.status == "ok"
    _write_jsonl(
        tmp_path / "data/research/options_sleeve_returns/control_1n.jsonl",
        [{"date": f"2026-07-{d:02d}", "return": 0.0} for d in range(1, 7)],
    )
    r = m2_legacy_reading(tmp_path)
    assert r.status == "ok" and r.measured["rows"] == 6 and "frozen" in r.inferred[0]


def test_exit_code_contract(tmp_path: Path) -> None:
    ok = ClockReading("x", "ok", {})
    assert evaluate_exit_code([ok, ok]) == 0
    assert evaluate_exit_code([ok, ClockReading("y", "detected", {})]) == 42
    # A broken gauge cannot rule the fire out — unmeasurable is exit 42, never 0.
    assert evaluate_exit_code([ok, ClockReading("y", "unmeasurable", {})]) == 42


def test_run_checks_returns_all_three_clocks(tmp_path: Path) -> None:
    repo, rec = _repo(tmp_path)
    readings = run_checks(repo, as_of=AS_OF, now_ts=0.0, settled_count_fn=None, record=rec)
    assert [r.name for r in readings] == ["wave3b", "m4", "m2_legacy"]


def test_a_frozen_internal_control_is_a_detection_not_the_m2_failure_rebuilt(
    tmp_path: Path,
) -> None:
    """The control is written fail-soft by the same writer — it can freeze while
    the member stays current, which is exactly how M2's control_1n died unseen."""
    repo, rec = _repo(tmp_path)
    ctrl = repo / f"data/research/options_sleeve_returns/{rec.internal_control_series}.jsonl"
    _write_jsonl(ctrl, [{"date": "2026-08-25", "return": 0.0}])
    r = wave3b_reading(repo, as_of=AS_OF, record=rec)
    assert r.status == "detected"
    assert any("internal_control" in x and "not being written" in x for x in r.inferred)


def test_the_first_look_latch_freezes_the_window_set_once(tmp_path: Path) -> None:
    repo, rec = _repo(tmp_path, bench_realizations=("2026-09-02", "2026-09-04"))
    rec1 = replace(rec, k_floor=1)
    r = wave3b_reading(repo, as_of=AS_OF, record=rec1)
    latch = repo / "data/research/wave3b_first_look_latch.json"
    assert latch.exists() and any("LATCHED" in x for x in r.inferred)
    frozen = json.loads(latch.read_text())
    assert frozen["latched_as_of"] == AS_OF.isoformat() and frozen["k_at_latch"] == 1
    assert len(frozen["look_windows"]) == 1
    assert frozen["amendment_sha256"] == rec1.amendment_sha256
    before = latch.read_bytes()
    # a later run with MORE accrual reports the latch and never rewrites it
    r2 = wave3b_reading(repo, as_of=AS_OF, record=rec1)
    assert latch.read_bytes() == before
    assert any("accrual since is NOT part of it" in x for x in r2.inferred)


def test_m4_off_season_stale_and_starved_are_expected_not_detections(tmp_path: Path) -> None:
    side = tmp_path / "data/research/watch_mlb.json"
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text(json.dumps({"verdict": "FAIL"}))
    now = side.stat().st_mtime + 40 * 86400
    r = m4_reading(tmp_path, as_of=date(2026, 12, 15), now_ts=now, settled_count_fn=lambda d, w: 0)
    assert r.status == "ok" and r.measured["in_season"] is False
    assert any("OFF-season" in x for x in r.inferred)
    assert any("off-season" in x for x in r.inferred)


def test_m4_future_dated_sidecar_is_unmeasurable(tmp_path: Path) -> None:
    side = tmp_path / "data/research/watch_mlb.json"
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text(json.dumps({"verdict": "WATCH"}))
    now = side.stat().st_mtime - 3600  # the file claims to be from the future
    r = m4_reading(tmp_path, as_of=AS_OF, now_ts=now, settled_count_fn=lambda d, w: 5)
    assert r.status == "unmeasurable" and any("FUTURE-dated" in x for x in r.inferred)


def test_a_checker_that_measured_nothing_is_not_healthy() -> None:
    assert evaluate_exit_code([]) == 42
