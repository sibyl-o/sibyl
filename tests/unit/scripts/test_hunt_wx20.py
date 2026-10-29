"""Weather-20: build_packets' v4 wx_quotes source, the gmk extract's command shape, and the
cross-city dependence report. No ssh, no DB: the builder runs on the canned fake runner of
test_hunt_build_packets.py."""

from __future__ import annotations

import base64
import gzip
import importlib.util
import json
import shlex
import sqlite3
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest

from sibyl.research.hunt_packets import PacketIndex
from sibyl.research.weather_v4 import hunt_quotes as hq

REPO = Path(__file__).resolve().parents[3]


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


tbp = _load("test_hunt_build_packets_for_wx20", "tests/unit/scripts/test_hunt_build_packets.py")
bp = tbp.bp
ex = _load("hunt_wx20_book_extract", "scripts/hunt/wx20_book_extract.py")
cc = _load("hunt_wx20_cross_city", "scripts/hunt/wx20_cross_city.py")


def _extract(path: Path, lines: list[str], stats: dict[str, int] | None = None) -> Path:
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.writelines(lines)
        fh.write("S," + json.dumps(stats or {"deltas": 1}) + "\n")
    return path


# 2026-10-16T12:00:00Z and 13:00Z; TE = 2026-10-18 in the canned data
G1 = "G,KXHIGHTPHX-26OCT16-B90.5,1792152000000000000,320000,350000,1\n"
G2 = "G,KXHIGHTBOS-26OCT17-T60,1792155600000000000,10000,30000,1\n"
G_LATE = "G,KXHIGHTBOS-26OCT19-T60,1792155600000000000,10000,30000,1\n"  # target after TE


def _v4_argv(tmp: Path, extract: Path, **over: str | None) -> list[str]:
    extra = ["--wx-quotes-v4", str(extract), "--wx-train-start", "2026-10-07"]
    return tbp._argv(tmp / "out", **over) + extra


def test_v4_source_replaces_the_ledger_quote_export(tmp_path: Path) -> None:
    data = tbp._canned("weather")
    data.pop("wx_export_quotes.sql")  # the ledger export must NOT be queried
    fake = tbp.FakeRunner(data)
    extract = _extract(tmp_path / "tops.csv.gz", [G1, G2, G_LATE], {"deltas": 5, "qa_match": 2})
    assert bp.main(_v4_argv(tmp_path, extract), runner=fake) == 0
    assert "wx_export_quotes.sql" not in {c["name"] for c in fake.calls}
    d = tmp_path / "out" / "2026-W43" / "weather"
    idx = PacketIndex.load(d)
    con = sqlite3.connect(f"file:{idx.sandbox_paths['weather']}?mode=ro", uri=True)
    rows = con.execute("SELECT ticker, yes_bid, yes_ask, quote_age_s, cluster_key FROM wx_quotes "
                       "ORDER BY ticker").fetchall()  # fmt: skip
    con.close()
    # the v4 rows are stamped by the same partition as the ledger export's (nws here)
    assert rows == [("KXHIGHTBOS-26OCT17-T60", 1, 3, 0, "2026-10-17|eastern"),
                    ("KXHIGHTPHX-26OCT16-B90.5", 32, 35, 0, "2026-10-16|western")]  # fmt: skip
    manifest = json.loads((d / "packet.json").read_text())
    assert "wx_export_quotes.sql" not in manifest["sql_sha256"]
    assert manifest["sql_sha256"]["wx_quotes_v4:tops.csv.gz"] == ex_sha(extract)
    card = json.loads((d / "data_card.json").read_text())
    src = card["wx_quotes_source"]
    assert src["kind"] == "v4_book_replay" and src["series"] == ["KXHIGHTBOS", "KXHIGHTPHX"]
    assert src["census"]["outside_train_dates"] == 1 and src["census"]["rows"] == 2
    assert src["census"]["replay_qa_match"] == 2
    assert any("v4 recorder" in n for n in card["notes"])
    hole = src["same_day_hole"]
    assert hole["zone"] == "America/New_York" and hole["series"] == ["KXHIGHTBOS"]
    assert hq.hole_note(hole) in card["notes"]


def test_v4_verdicts_fall_back_to_the_legacy_export_until_the_research_table_exists(
    tmp_path: Path,
) -> None:
    data = tbp._canned("weather")
    data.pop("wx20_export_verdicts.sql")  # must not run while the table is absent
    fake = tbp.FakeRunner(data)
    extract = _extract(tmp_path / "tops.csv.gz", [G1])
    assert bp.main(_v4_argv(tmp_path, extract), runner=fake) == 0
    names = [c["name"] for c in fake.calls]
    assert "wx20_verdict_table.sql" in names and "wx_export_verdicts.sql" in names
    assert {c["variables"]["wx20_verdict_table"] for c in fake.calls} == {bp.WX20_VERDICT_TABLE}
    d = tmp_path / "out" / "2026-W43" / "weather"
    src = json.loads((d / "data_card.json").read_text())["wx_verdicts_source"]
    assert src["research_table_present"] is False and "#2676" in src["pending"]
    assert src["sql"] == "wx_export_verdicts.sql"
    sql = json.loads((d / "packet.json").read_text())["sql_sha256"]
    assert {"wx_export_verdicts.sql", "wx20_verdict_table.sql"} <= set(sql)
    assert "wx20_export_verdicts.sql" not in sql


def test_v4_verdicts_read_the_union_once_the_research_table_exists(tmp_path: Path) -> None:
    data = tbp._canned("weather")
    data["wx20_verdict_table.sql"][0]["present"] = True
    data.pop("wx_export_verdicts.sql")  # the legacy export must not run
    fake = tbp.FakeRunner(data)
    extract = _extract(tmp_path / "tops.csv.gz", [G1])
    assert bp.main(_v4_argv(tmp_path, extract), runner=fake) == 0
    assert "wx20_export_verdicts.sql" in [c["name"] for c in fake.calls]
    d = tmp_path / "out" / "2026-W43" / "weather"
    src = json.loads((d / "data_card.json").read_text())["wx_verdicts_source"]
    assert src["research_table_present"] is True and src["pending"] is None
    assert src["tables"] == ["venue_determination(domain='weather')", bp.WX20_VERDICT_TABLE]
    sql = json.loads((d / "packet.json").read_text())["sql_sha256"]
    assert "wx20_export_verdicts.sql" in sql and "wx_export_verdicts.sql" not in sql


def test_an_unreadable_table_probe_is_an_error(tmp_path: Path) -> None:
    data = tbp._canned("weather")
    data["wx20_verdict_table.sql"] = []
    extract = _extract(tmp_path / "tops.csv.gz", [G1])
    assert bp.main(_v4_argv(tmp_path, extract), runner=tbp.FakeRunner(data)) == 1


def test_the_legacy_verdict_export_is_unchanged() -> None:
    # tau 2026-10-23: the legacy 5-series packet keeps domain='weather' on venue_determination
    body = bp.load_sql("wx_export_verdicts.sql")
    assert "FROM venue_determination, p WHERE domain='weather'" in body
    assert "wx20_verdict_table" not in body


def ex_sha(p: Path) -> str:
    import hashlib

    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_without_the_flag_the_ledger_export_is_still_used(tmp_path: Path) -> None:
    fake = tbp.FakeRunner(tbp._canned("weather"))
    assert bp.main(tbp._argv(tmp_path), runner=fake) == 0
    assert "wx_export_quotes.sql" in {c["name"] for c in fake.calls}
    card = json.loads((tmp_path / "2026-W43" / "weather" / "data_card.json").read_text())
    assert "wx_quotes_source" not in card


def test_v4_source_needs_a_train_start_and_refuses_one_after_train_end(tmp_path: Path) -> None:
    extract = _extract(tmp_path / "tops.csv.gz", [G1])
    argv = tbp._argv(tmp_path / "out") + ["--wx-quotes-v4", str(extract)]
    assert bp.main(argv, runner=tbp.FakeRunner(tbp._canned("weather"))) == 2
    argv = _v4_argv(tmp_path, extract)
    argv[argv.index("2026-10-07")] = "2026-10-19"
    assert bp.main(argv, runner=tbp.FakeRunner(tbp._canned("weather"))) == 2
    assert not (tmp_path / "out" / "2026-W43").exists()


def test_v4_source_is_refused_for_nfl(tmp_path: Path) -> None:
    extract = _extract(tmp_path / "tops.csv.gz", [G1])
    argv = _v4_argv(tmp_path, extract, **{"--domain": "nfl"})
    assert bp.main(argv, runner=tbp.FakeRunner(tbp._canned("nfl"))) == 2


def test_an_unfinished_extract_is_an_error_and_writes_nothing(tmp_path: Path) -> None:
    p = tmp_path / "tops.csv.gz"
    with gzip.open(p, "wt") as fh:
        fh.write(G1)  # no S line: the remote run did not finish
    assert bp.main(_v4_argv(tmp_path, p), runner=tbp.FakeRunner(tbp._canned("weather"))) == 1
    assert not (tmp_path / "out" / "2026-W43").exists()


# ── the gmk extract ───────────────────────────────────────────────────────────────────


def test_the_extract_is_one_read_only_ssh_command_that_ships_source_not_files() -> None:
    argv = ex.remote_argv("2026-10-07", "2026-10-22", 300, "gmk")
    assert argv[:4] == ["ssh", "-o", "BatchMode=yes", "gmk"] and len(argv) == 5
    remote = shlex.split(argv[4])
    assert remote[:4] == ["nice", "-n", "19", ex.REMOTE_PYTHON]
    assert remote[4] == "-c" and remote[6:] == [ex.REMOTE_ROOT, "2026-10-07", "2026-10-22", "300"]
    blob = remote[5].split("b64decode('")[1].split("')")[0]
    program = zlib.decompress(base64.b64decode(blob)).decode()
    assert program == ex.remote_program()
    for verb in ("open(", "write_table", "unlink", "rename", "mkdir", "subprocess", "requests"):
        assert verb not in ex.DRIVER
    assert "scp" not in " ".join(argv) and "rsync" not in " ".join(argv)


def test_the_remote_program_runs_against_a_local_parquet_root(tmp_path: Path) -> None:
    pq = pytest.importorskip("pyarrow.parquet")
    pa = pytest.importorskip("pyarrow")
    day = tmp_path / "2026-10-16"
    day.mkdir()
    t0 = 1792152000 * 10**9 - 10
    rows = [
        {"recv_ns": t0, "kind": "ws", "type": "orderbook_snapshot", "sid": 1, "seq": 1,
         "ticker": "KXHIGHCHI-26OCT16-B71.5", "price_convention": "yes_leg", "side": None,
         "price": None, "qty": None, "raw": None,
         "levels": json.dumps({"yes": [["0.30", "1"]], "no": [["0.35", "1"]]})},
    ]  # fmt: skip
    pq.write_table(pa.Table.from_pylist(rows), day / "115959_1_1.parquet")
    import subprocess

    proc = subprocess.run(
        [sys.executable, "-c", ex.remote_program(), str(tmp_path), "2026-10-16", "2026-10-16",
         "3600"],
        input="k,KXHIGHCHI-26OCT16-B71.5,1792152000000000000\n", capture_output=True, text=True,
        check=True, cwd=tmp_path,
    )  # fmt: skip
    lines = proc.stdout.splitlines()
    assert "G,KXHIGHCHI-26OCT16-B71.5,1792152000000000000,300000,350000," + str(t0) in lines
    assert "P,k,KXHIGHCHI-26OCT16-B71.5,1792152000000000000,300000,350000," + str(t0) in lines
    assert lines[-1].startswith("S,")


# ── cross-city dependence ─────────────────────────────────────────────────────────────


def test_centre_reads_the_rules_text_not_the_ticker() -> None:
    assert cc.centre("is between 75-76° fahrenheit") == 75.5
    assert cc.centre("is less than 75° fahrenheit") == 73.5
    assert cc.centre("is greater than 82° fahrenheit") == 83.5
    assert cc.centre("") is None


def _v(ev: str, t: str, rules: str, value: str) -> dict[str, Any]:
    series, td = ev.split("-")
    return {"event_ticker": ev, "ticker": t, "series": series, "target_date": td,
            "rules_primary": rules, "venue_expiration_value": value}  # fmt: skip


def _q(ev: str, t: str, at: str, bid: int, ask: int, ttc: float) -> dict[str, Any]:
    return {"event_ticker": ev, "ticker": t, "quote_observed_at": at, "yes_bid": bid,
            "yes_ask": ask, "ttc_h": ttc}  # fmt: skip


def test_residual_is_settled_high_minus_the_full_ladder_implied_mean() -> None:
    ev = "A-D1"
    verdicts = [_v(ev, "a1", "between 70-71", "72"), _v(ev, "a2", "between 72-73", "72")]
    quotes = [
        _q(ev, "a1", "2026-10-16T12:00", 49, 51, 24.0),
        _q(ev, "a2", "2026-10-16T12:01", 49, 51, 24.0),
        _q(ev, "a1", "2026-10-16T20:00", 90, 92, 16.0),
    ]  # no full ladder in that bucket
    res, census = cc.residuals(quotes, verdicts)
    assert res == {("A", "D1"): pytest.approx(72 - 71.5)}
    assert census["events_used"] == 1


def test_an_event_with_an_unreadable_ticker_or_no_settlement_is_left_out() -> None:
    verdicts = [_v("A-D1", "a1", "between 70-71", "72"), _v("A-D1", "a2", "", "72"),
                _v("B-D1", "b1", "between 70-71", "")]  # fmt: skip
    quotes = [_q("A-D1", "a1", "2026-10-16T12:00", 49, 51, 24.0),
              _q("B-D1", "b1", "2026-10-16T12:00", 49, 51, 24.0)]  # fmt: skip
    res, census = cc.residuals(quotes, verdicts)
    assert res == {}
    assert census["events_ladder_rules_unreadable"] == 1 and census["events_unsettled"] == 1


@pytest.mark.parametrize(
    ("value", "label", "bucket"),
    [(None, "70° to 71°", "events_venue_value_not_scalar"),  # the sandbox's columns now
     ("70° to 71°", None, "events_venue_value_not_scalar"),  # a sandbox built before the split
     (None, None, "events_unsettled"), ("", None, "events_unsettled")],
)  # fmt: skip
def test_a_settled_label_is_counted_not_scalar_never_unsettled(value, label, bucket) -> None:
    """KXHIGHLAX-26OCT22 settled to the label "70° to 71°": no residual, and named so."""
    v = {**_v("L-D1", "l1", "between 70-71", ""), "venue_expiration_value": value,
         "venue_value_label": label}  # fmt: skip
    res, census = cc.residuals([_q("L-D1", "l1", "2026-10-16T12:00", 49, 51, 24.0)], [v])
    assert res == {} and census[bucket] == 1 and census["events"] == 1
    other = {"events_venue_value_not_scalar", "events_unsettled"} - {bucket}
    assert all(census.get(k, 0) == 0 for k in other)


def test_a_real_number_from_the_numeric_column_still_settles() -> None:
    ev = "A-D1"
    verdicts = [{**_v(ev, "a1", "between 70-71", ""), "venue_expiration_value": 72.0,
                 "venue_value_label": None}]  # fmt: skip
    res, _ = cc.residuals([_q(ev, "a1", "2026-10-16T12:00", 49, 51, 24.0)], verdicts)
    assert res == {("A", "D1"): pytest.approx(72 - 70.5)}


def test_dependence_pearson_and_effective_clusters() -> None:
    res = {("A", f"d{i}"): float(i) for i in range(10)}
    res |= {("B", f"d{i}"): float(i) for i in range(10)}  # r = 1 with A
    rep = cc.dependence(res, min_n=8)
    assert rep["pairs"] == [{"a": "A", "b": "B", "n_dates": 10, "r": 1.0}]
    assert rep["rbar"] == 1.0 and rep["mean_effective"] == 1.0  # two identical cities = one
    res_ind = {
        ("A", "d0"): 1.0,
        ("A", "d1"): -1.0,
        ("A", "d2"): 1.0,
        ("A", "d3"): -1.0,
        ("B", "d0"): 1.0,
        ("B", "d1"): 1.0,
        ("B", "d2"): -1.0,
        ("B", "d3"): -1.0,
    }
    rep = cc.dependence(res_ind, min_n=4)
    assert rep["rbar"] == 0.0 and rep["mean_effective"] == 2.0


# ── the reality check ─────────────────────────────────────────────────────────────────

rc = _load("hunt_wx20_reality_check", "scripts/hunt/wx20_reality_check.py")


def test_reality_check_probes_then_compare_round_trip(tmp_path: Path, capsys: Any) -> None:
    sb = tmp_path / "train.sqlite"
    con = sqlite3.connect(sb)
    con.execute("CREATE TABLE wx_quotes (prediction_id, ticker, series, target_date, "
                "quote_observed_at, yes_bid, yes_ask)")  # fmt: skip
    con.executemany("INSERT INTO wx_quotes VALUES (?,?,?,?,?,?,?)", [
        ("p1", "KXHIGHNY-26OCT10-B60.5", "KXHIGHNY", "2026-10-10", "2026-10-09T15:00:00Z", 30, 33),
        ("p2", "KXHIGHNY-26OCT10-B62.5", "KXHIGHNY", "2026-10-10", "2026-10-09T15:00:00Z", 40, 44),
        ("p0", "KXHIGHNY-26OCT05-B62.5", "KXHIGHNY", "2026-10-05", "2026-10-04T15:00:00Z", 1, 2),
    ])  # fmt: skip
    con.commit()
    con.close()
    assert rc.main(["probes", str(sb), "--since", "2026-10-07"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [ln.split(",")[0] for ln in lines] == ["p1", "p2"]  # p0 is before --since
    at = int(lines[0].split(",")[2])
    ext = _extract(tmp_path / "t.csv.gz", [
        f"P,p1,KXHIGHNY-26OCT10-B60.5,{at},300000,330000,{at - 10**10}\n",  # 10 s old: match
        f"P,p2,KXHIGHNY-26OCT10-B62.5,{at},410000,440000,{at - 5 * 10**8}\n",  # 0.5 s: mismatch
    ])  # fmt: skip
    assert rc.main(["compare", str(sb), str(ext), "--since", "2026-10-07"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["n_ledger_quotes"] == 2
    assert out["tol_0c"]["classes"] == {"match": 1, "mismatch": 1}
    assert out["tol_1c"]["classes"] == {"match": 2}
    assert out["tol_0c_by_book_age"] == {"<1s": {"match": 0, "mismatch": 1},
                                         "<30s": {"match": 1, "mismatch": 0}}  # fmt: skip
