"""The venue-vs-CLI X-of-N script (scripts/hunt/wx_venue_cli_xofn.py): its pure half on
synthetic rows. No gmk, no database, no network."""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from sibyl.research.weather_v4 import forward as fw

_PATH = Path(__file__).resolve().parents[3] / "scripts" / "hunt" / "wx_venue_cli_xofn.py"
_spec = importlib.util.spec_from_file_location("wx_venue_cli_xofn", _PATH)
assert _spec is not None and _spec.loader is not None
x = importlib.util.module_from_spec(_spec)
sys.modules["wx_venue_cli_xofn"] = x
_spec.loader.exec_module(x)

D = date(2026, 10, 2)


def _rules(phrase, src="according to The Weather Company", code="CLIMIA"):
    return (f"If the maximum temperature recorded at Miami ({code}) for Oct 2, 2026, is {phrase}° "
            f"fahrenheit {src}, then the market resolves to Yes.")  # fmt: skip


def _legs(venue_high=90, status="finalized", code="CLIMIA", drop=()):
    legs = [("T88", "less than 88", venue_high < 88)]
    legs += [
        (f"B{a}.5", f"between {a}-{a + 1}", a <= venue_high <= a + 1) for a in range(88, 98, 2)
    ]
    legs += [("T97", "greater than 97", venue_high > 97)]
    return [
        (f"KXHIGHMIA-26OCT02-{s}", status, "yes" if y else "no", _rules(p, code=code))
        for s, p, y in legs
        if s not in drop
    ]


def _snap(day_iso, ts, high):
    return (datetime.strptime(ts, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC), {day_iso: high})


@pytest.mark.parametrize("h", [86, 87, 88, 89, 90, 91, 96, 97, 98, 99])
@pytest.mark.parametrize(
    "strike", [("between", 88.0, 89.0), ("less", None, 88.0), ("greater", 97.0, None)]
)
def test_the_scripts_geometry_is_the_captures(strike, h):
    assert x.strike_yes(strike, h) is fw.strike_yes(strike, h)


def test_ladder_complete_needs_both_tails_and_contiguous_rungs():
    from sibyl.doctor.probes.venue_rules import rules_identity

    strikes = [rules_identity(r).strike for *_, r in _legs()]
    assert x.ladder_complete(strikes)
    assert not x.ladder_complete([s for s in strikes if s != ("between", 92.0, 93.0)])  # a gap
    assert not x.ladder_complete([s for s in strikes if s[0] != "less"])
    assert not x.ladder_complete([s for s in strikes if s[0] != "greater"])
    assert not x.ladder_complete([("less", None, 87.0), *strikes[1:]])  # tail off the first rung


def test_classify_agree_disagree_and_both_e4_outcomes():
    agree = x.classify(_legs(90), "KXHIGHMIA", D, 90, [("S1", 90)])
    assert agree["cls"] == "agree" and agree["src"] == "TWC" and agree["ladder_complete"]
    assert agree["rung_agree"] == 7
    dis = x.classify(_legs(90), "KXHIGHMIA", D, 92, [("S1", 92)])
    assert dis["cls"] == "disagree" and dis["e4"] is False and dis["rung_agree"] == 5
    assert dis["cli_yes"] == ["KXHIGHMIA-26OCT02-B92.5"]
    mia = x.classify(_legs(90), "KXHIGHMIA", D, 85, [("S1", 90), ("S2", 85)])
    assert (mia["cls"], mia["e4"], mia["cli_high_first"]) == ("disagree", True, 90)
    neither = x.classify(_legs(90), "KXHIGHMIA", D, 85, [("S1", 92), ("S2", 85)])
    assert neither["e4"] is False


def test_classify_no_cli_unreadable_and_station_code():
    assert x.classify(_legs(), "KXHIGHMIA", D, None, [])["cls"] == "no_cli"
    assert x.classify(_legs(), "KXHIGHMIA", D, "M", [])["cls"] == "no_cli"
    bad = [
        (t, s, r, rules.replace("between 92-93", "between 92 and 93")) for t, s, r, rules in _legs()
    ]
    got = x.classify(bad, "KXHIGHMIA", D, 90, [])
    assert got["cls"] == "rules_unreadable" and got["unreadable"] == ["KXHIGHMIA-26OCT02-B92.5"]
    blank = [(t, s, r, "") for t, s, r, _ in _legs()]
    got = x.classify(blank, "KXHIGHMIA", D, 90, [])
    assert got["cls"] == "rules_unreadable" and got["src"] == "TWC(date)"
    assert x.classify(blank, "KXHIGHMIA", date(2026, 8, 13), 90, [])["src"] == "NWS(date)"
    assert x.classify(_legs(code="CLIMDW"), "KXHIGHMIA", D, 90, [])["code_mismatch"]


def test_cli_history_starts_at_readiness_and_keeps_one_entry_per_change():
    iso = D.isoformat()
    snaps = [_snap(iso, "20261003T120000Z", 77), _snap(iso, "20261003T171800Z", 90),
             _snap(iso, "20261004T171800Z", 90), _snap(iso, "20261005T171800Z", 85)]  # fmt: skip
    assert x.cli_history(snaps, D) == [("20261003T171800Z", 90), ("20261005T171800Z", 85)]
    assert x.cli_history([_snap(iso, "20261003T170000Z", 91)], D) == [("20261003T170000Z", 91)]


def test_run_counts_scope_census_and_wording():
    rows = [[t, s, r, rules, True] for t, s, r, rules in _legs(90)]
    rows += [
        [t.replace("26OCT02", "26OCT03"), "active", "", rules, True] for t, _, _, rules in _legs()
    ]
    rows += [
        [t.replace("26OCT02", "26SEP01"), "", "", "", i != 0] for i, (t, *_) in enumerate(_legs())
    ]
    rows += [[t.replace("26OCT02", "26JUN30"), s, r, rules, True] for t, s, r, rules in _legs(90)]
    rows += [["KXHIGHZZZ-26OCT02-T1", "finalized", "no", "", True]]
    cli = {"KMIA": [_snap(D.isoformat(), "20261003T171800Z", 90)]}
    got = x.run(rows, cli, date(2026, 7, 1))
    assert got["census"] == {"not_settled": 1, "no_verdict": 1, "ticker_or_series_unknown": 1}
    assert got["by"] == {"KXHIGHMIA|TWC": {
        "in_scope": 1, "agree": 1, "rungs": 7, "compared": 1, "rung_compared": 7,
        "rung_agree": 7, "ladder_complete": 1, "e4": 0, "station_code_mismatch": 0,
    }}  # fmt: skip
    assert got["detail"] == []


def test_the_query_is_one_read_only_select_per_table():
    for table in x.TABLES.values():
        q = x.sql(table).lower()
        assert q.startswith("select ") and f"from {table} " in q
        assert not any(w in q for w in ("insert", "update ", "delete", "create", "drop", "alter"))
        assert "fetch_error is null and attachment = 'confirmed'" in q


def test_classify_incomplete_and_no_e4_on_empty_sets():
    """Fold 2 (tau): both YES sets empty is ``incomplete``, never agree; and an E4 flag
    never rests on an empty venue YES set (every read leg NO, latest 89 implies B88.5)."""
    part = x.classify(_legs(90, drop=("T88", "B90.5", "B92.5", "B94.5", "B96.5", "T97")),
                      "KXHIGHMIA", D, 92, [("S1", 92)])  # fmt: skip
    assert part["cls"] == "incomplete"
    no = x.classify(_legs(90, drop=("T88", "B90.5", "B92.5", "B94.5", "B96.5", "T97")),
                    "KXHIGHMIA", D, 89, [("S1", 90), ("S2", 89)])  # fmt: skip
    assert no["cls"] == "disagree" and no["venue_yes"] == [] and no["e4"] is False


def test_load_cli_merges_every_year_it_is_given(tmp_path):
    import gzip
    import json

    snap = tmp_path / "cli" / "20270102T171900Z"
    snap.mkdir(parents=True)
    for year, day, high in ((2026, "2026-12-31", 50), (2027, "2027-01-01", 51)):
        payload = {"results": [{"valid": day, "high": high}]}
        (snap / f"KMIA_{year}.json.gz").write_bytes(gzip.compress(json.dumps(payload).encode()))
    got = x.load_cli(tmp_path, ["KMIA"], range(2026, 2028))
    assert got["KMIA"][0][1] == {"2026-12-31": 50, "2027-01-01": 51}
    assert x.load_cli(tmp_path, ["KMIA"], [2027])["KMIA"][0][1] == {"2027-01-01": 51}
