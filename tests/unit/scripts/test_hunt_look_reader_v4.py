"""look_reader (PR B2, tau 2026-10-23): the charge's recorded sources select where the
look's rows come from; a v4 charge's quotes come from a ``wx20_book_extract.py`` output
through TRAIN's own builder; a forward-only charge's range never ends; the look's rows
become a Book through TRAIN's view builder; the readiness census sees settled tickers only.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt, hunt_weather
from sibyl.research.weather_v4 import hunt_quotes as hq
from unit.research.test_hunt import _spec
from unit.scripts.test_hunt_look_reader import (
    FP,
    HI,
    LEDGER_SRC,
    LO,
    LOOK_AT,
    NWS,
    REG,
    FakeRunner,
    _forward_charge,
    _quote,
    _read,
    _refused,
    _validate_charge,
    _verdict,
    bp,
    lr,
    psql,
)

CLOCK_SHA = lr.clock_source_sha256()
V4_SRC = {
    "wx_quotes_source": {
        "kind": "v4_book_replay", "extract_file": "train.csv.gz", "extract_sha256": "a" * 64,
        "cadence_s": 3600, "max_ttc_h": hq.MAX_TTC_H, "clock_source_sha256": CLOCK_SHA,
    },
    "wx_verdicts_source": {"sql": "wx_export_verdicts.sql",
                           "research_table": bp.WX20_VERDICT_TABLE},
}  # fmt: skip
WX20_SRC = {**V4_SRC, "wx_verdicts_source": {"sql": "wx20_export_verdicts.sql",
                                             "research_table": bp.WX20_VERDICT_TABLE}}  # fmt: skip
TICKER = "KXHIGHNY-26NOV02-B70.5"
NS = 1_000_000_000


def _ns(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp()) * NS


def _extract(path: Path, tops: list[tuple[str, str, int | None, int | None]],
             stats: bool = True) -> Path:  # fmt: skip
    lines = [f"G,{t},{_ns(at)},{'' if b is None else b},{'' if a is None else a},0"
             for t, at, b, a in tops]  # fmt: skip
    if stats:
        lines.append("S," + json.dumps({"snapshots": 1, "deltas": 2}))
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return path


@pytest.fixture()
def extract(tmp_path: Path) -> Path:
    return _extract(tmp_path / "look.csv.gz", [
        (TICKER, "2026-11-02T15:00:00+00:00", 300_000, 500_000),  # before registration
        (TICKER, "2026-11-02T16:00:00+00:00", 300_000, 500_000),
        (TICKER, "2026-11-02T17:00:00+00:00", 310_000, 495_000),  # sub-cent ask -> 50
        (TICKER, "2026-11-02T17:05:00+00:00", 310_000, 490_000),  # off the 3600 s cadence
        (TICKER, "2026-11-02T18:00:00+00:00", None, 490_000),  # one-sided
    ])  # fmt: skip


class Wx20Runner(FakeRunner):
    """The FakeRunner, plus the wx20 union and its table-presence query."""

    def __init__(self, *a: Any, present: Any = True, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.out["wx20_export_verdicts.sql"] = self.out["wx_export_verdicts.sql"]
        self.present = present

    def __call__(self, *, name: str, sql: str, variables: Any, timeout_s: int) -> str:
        if name == bp.WX20_VERDICT_TABLE_SQL:
            self.calls.append({"name": name, "sql": sql, "variables": dict(variables)})
            return psql(sql, [{"present": self.present, "train_end_bound": "x",
                               "as_of_bound": "y"}])  # fmt: skip
        return super().__call__(name=name, sql=sql, variables=variables, timeout_s=timeout_s)


def _names(runner: FakeRunner) -> list[str]:
    return [c["name"] for c in runner.calls]


# ── a forward-only charge: no clock, a range with no end ───────────────────────


def test_a_forward_only_charge_reads_an_unbounded_range() -> None:
    charge = _forward_charge()
    charge["bar"]["span"]["end"] = None
    charge["reason_detail"]["clock_end"] = None
    b = lr.look_bounds([charge], FP, "forward")
    assert (b.lo, b.hi) == (LO, hunt.OPEN_END) and b.after is not None
    runner = FakeRunner([charge], quotes=[_quote(td="2027-06-01", qo="2027-06-01T16:00:00Z",
                                                 pa="2027-06-01T16:00:00Z")],
                        verdicts=[_verdict("2027-06-01")])  # fmt: skip
    rows = lr.read_look_rows(FP, "forward", runner=runner,
                             now=lambda: datetime(2027, 6, 5, tzinfo=UTC))  # fmt: skip
    assert len(rows.quotes) == 1 and rows.quotes[0]["target_date"] == "2027-06-01"
    assert runner.calls[1]["variables"]["look_hi"] == hunt.OPEN_END


@pytest.mark.parametrize("which", ["span-only", "clock-only", "clock-key-missing"])
def test_one_null_alone_refuses(which: str) -> None:
    charge = _forward_charge()
    if which == "span-only":
        charge["bar"]["span"]["end"] = None
    elif which == "clock-only":
        charge["reason_detail"]["clock_end"] = None
    else:
        charge["bar"]["span"]["end"] = None
        del charge["reason_detail"]["clock_end"]
    _refused("BAD_CHARGE", lr.look_bounds, [charge], FP, "forward")


# ── the recorded source selects the read; a mismatch reads nothing ─────────────


@pytest.mark.parametrize(
    ("source", "v4", "code"),
    [
        ({}, False, "NO_QUOTE_SOURCE"),
        ({"wx_quotes_source": {"kind": "ledger_export"}}, False, "NO_QUOTE_SOURCE"),
        ({**LEDGER_SRC, "wx_quotes_source": "ledger_export"}, False, "BAD_QUOTE_SOURCE"),
        ({**LEDGER_SRC, "wx_quotes_source": {"kind": "csv"}}, False, "BAD_QUOTE_SOURCE"),
        ({**LEDGER_SRC, "wx_verdicts_source": {"sql": "x.sql"}}, False, "BAD_QUOTE_SOURCE"),
        ({**LEDGER_SRC, "wx_verdicts_source": {"sql": "wx20_export_verdicts.sql"}}, False,
         "BAD_QUOTE_SOURCE"),
        (LEDGER_SRC, True, "QUOTE_SOURCE_MISMATCH"),
        (V4_SRC, False, "QUOTE_SOURCE_MISMATCH"),
        ({**V4_SRC, "wx_quotes_source": {**V4_SRC["wx_quotes_source"], "max_ttc_h": 24.0}},
         True, "QUOTE_SOURCE_CHANGED"),
        ({**V4_SRC, "wx_quotes_source": {**V4_SRC["wx_quotes_source"],
                                         "clock_source_sha256": "c" * 64}},
         True, "QUOTE_SOURCE_CHANGED"),
        ({**WX20_SRC, "wx_verdicts_source": {"sql": "wx20_export_verdicts.sql",
                                             "research_table": "other_table"}},
         True, "QUOTE_SOURCE_CHANGED"),
        ({**V4_SRC, "wx_quotes_source": {**V4_SRC["wx_quotes_source"], "cadence_s": "3600"}},
         True, "BAD_QUOTE_SOURCE"),
    ],
)  # fmt: skip
def test_a_source_the_look_cannot_match_refuses_before_any_data_query(
    extract: Path, source: dict[str, Any], v4: bool, code: str
) -> None:
    runner = Wx20Runner([_forward_charge(source=source)])
    _refused(code, _read, runner, "forward", wx_quotes_v4=extract if v4 else None)
    assert _names(runner) == [lr.LEDGER_QUERY]


def test_the_extract_sha_is_never_the_match_key(extract: Path) -> None:
    """The charge's extract sha256 is TRAIN's file; the look's is new data."""
    rows = _read(Wx20Runner([_forward_charge(source=V4_SRC)]), "forward", wx_quotes_v4=extract)
    assert rows.source["extract_sha256"] != V4_SRC["wx_quotes_source"]["extract_sha256"]
    assert rows.source["extract_file"] == "look.csv.gz"


# ── v4 quotes: TRAIN's builder, the SQL WHERE, the same checks ─────────────────


def test_v4_quotes_are_trains_rows_inside_the_look(extract: Path) -> None:
    runner = Wx20Runner([_forward_charge(source=V4_SRC)])
    rows = _read(runner, "forward", wx_quotes_v4=extract)
    assert "wx_export_quotes.sql" not in _names(runner)  # the quotes come from the extract
    assert _names(runner) == [lr.LEDGER_QUERY, "wx_export_verdicts.sql"]
    built = hq.quote_rows(hq.read_grid(extract), clocks=hq.load_clocks(), train_start=LO,
                          train_end=HI, as_of="2026-11-20T12:00:00Z", cadence_s=3600)  # fmt: skip
    after = [r for r in built.rows if r["quote_observed_at"] > "2026-11-02T15:30"]
    assert [{k: v for k, v in q.items() if k != "cluster_key"} for q in rows.quotes] == after
    assert [q["quote_observed_at"][11:16] for q in rows.quotes] == ["16:00", "17:00"]
    assert rows.quotes[1]["yes_ask"] == 50 and rows.quotes[1]["yes_bid"] == 31
    assert all(q["cluster_key"] for q in rows.quotes)
    assert rows.source["census"]["in_look"] == 2 and rows.source["kind"] == "v4_book_replay"
    assert rows.source["replay"] == {"snapshots": 1, "deltas": 2}


def test_v4_cluster_keys_equal_the_train_builders(extract: Path) -> None:
    rows = _read(Wx20Runner([_forward_charge(source=V4_SRC)]), "forward", wx_quotes_v4=extract)
    built = hq.quote_rows(hq.read_grid(extract), clocks=hq.load_clocks(), train_start=LO,
                          train_end=HI, as_of="2026-11-20T12:00:00Z", cadence_s=3600)  # fmt: skip
    tables = bp.build_sandbox_tables("weather", _NoSession(), HI, built.rows,
                                     "wx_export_verdicts.sql", NWS)  # fmt: skip
    wxq = next(t for t in tables if t.name == "wx_quotes")
    cols = [c for c, _ in wxq.columns]
    train = {r[cols.index("prediction_id")]: r[cols.index("cluster_key")] for r in wxq.rows}
    assert {q["prediction_id"]: q["cluster_key"] for q in rows.quotes} == {
        pid: k for pid, k in train.items() if pid in {q["prediction_id"] for q in rows.quotes}
    }


class _NoSession:
    """build_sandbox_tables' session: the verdict export only (the quotes are given)."""

    def arrays(self, name: str, names: list[str]) -> list[list[Any]]:
        return [_verdict()]


def test_a_v4_extract_that_did_not_finish_is_a_transport_error(tmp_path: Path) -> None:
    bad = _extract(tmp_path / "x.csv.gz", [(TICKER, "2026-11-02T16:00:00+00:00", 1, 2)],
                   stats=False)  # fmt: skip
    # lr.bp, not bp: the class look_reader raises. Another test file can swap
    # sys.modules["hunt_build_packets"] after look_reader bound its copy, and then the two
    # differ (test_hunt_module_order.py runs that order).
    with pytest.raises(lr.bp.BuildError, match="no S"):
        _read(Wx20Runner([_forward_charge(source=V4_SRC)]), "forward", wx_quotes_v4=bad)


def test_a_missing_extract_is_a_transport_error(tmp_path: Path) -> None:
    with pytest.raises(lr.bp.BuildError):
        _read(Wx20Runner([_forward_charge(source=V4_SRC)]), "forward",
              wx_quotes_v4=tmp_path / "absent.csv.gz")  # fmt: skip


@pytest.mark.parametrize(
    ("td", "qo", "pa", "kept"),
    [
        (LO, "2026-11-02T16:00:00Z", "2026-11-02T16:00:00Z", True),
        ("2026-11-01", "2026-11-02T16:00:00Z", "2026-11-02T16:00:00Z", False),  # td < lo
        ("2026-11-09", "2026-11-08T16:00:00Z", "2026-11-08T16:00:00Z", False),  # td > hi
        (HI, "2026-11-08T16:00:00Z", "2026-11-08T16:00:00Z", True),
        (LO, "2026-11-02T04:59:59Z", "2026-11-02T16:00:00Z", False),  # observed 11-01 ET
        (LO, "2026-11-02T15:30:00.250000Z", "2026-11-02T15:30:00.250000Z", False),  # == REG
        (LO, "2026-11-02T15:30:00.250001Z", "2026-11-02T15:30:00.250001Z", True),
        (HI, "2026-11-08T16:00:00Z", "2026-11-09T05:00:00Z", False),  # decided 11-09 ET
        (HI, "2026-11-08T16:00:00Z", "2026-11-09T04:59:59Z", True),
        ("bad", "2026-11-02T16:00:00Z", "2026-11-02T16:00:00Z", True),  # kept -> refused
    ],
)  # fmt: skip
def test_in_look_is_the_export_where_both_sides(td: str, qo: str, pa: str, kept: bool) -> None:
    b = lr.look_bounds([_forward_charge(source=V4_SRC)], FP, "forward")
    row = {"target_date": td, "quote_observed_at": qo, "predicted_at": pa}
    assert lr.in_look(row, b) is kept
    where = lr.export_sql(bp.EXPORTS["weather"][0], b)
    assert "quote_observed_at::timestamptz > :'look_after'" in where  # the same four bounds
    assert where.count(":'look_lo'") == 2 and where.count(":'look_hi'") == 2


# ── verdicts: the recorded export ──────────────────────────────────────────────


def test_a_wx20_charge_reads_the_union_after_checking_its_table(extract: Path) -> None:
    runner = Wx20Runner([_forward_charge(source=WX20_SRC)])
    rows = _read(runner, "forward", wx_quotes_v4=extract)
    assert _names(runner) == [lr.LEDGER_QUERY, bp.WX20_VERDICT_TABLE_SQL,
                              "wx20_export_verdicts.sql"]  # fmt: skip
    union = runner.calls[2]
    assert union["variables"]["wx20_verdict_table"] == bp.WX20_VERDICT_TABLE
    assert bp.load_sql("wx20_export_verdicts.sql") in union["sql"]
    assert rows.source["verdicts_sql"] == "wx20_export_verdicts.sql" and rows.verdicts


@pytest.mark.parametrize("present", [False, None, "true"])
def test_a_wx20_charge_refuses_when_its_table_is_absent(extract: Path, present: Any) -> None:
    runner = Wx20Runner([_forward_charge(source=WX20_SRC)], present=present)
    _refused("VERDICT_TABLE_ABSENT", _read, runner, "forward", wx_quotes_v4=extract)
    assert _names(runner) == [lr.LEDGER_QUERY, bp.WX20_VERDICT_TABLE_SQL]


def test_a_ledger_charge_reads_as_before() -> None:
    runner = FakeRunner([_validate_charge()])
    rows = _read(runner)
    assert _names(runner) == [lr.LEDGER_QUERY, "wx_export_quotes.sql", "wx_export_verdicts.sql"]
    assert rows.source == {"kind": "ledger_export", "verdicts_sql": "wx_export_verdicts.sql"}


# ── LookRows -> Book through TRAIN's view builder ──────────────────────────────


def _sandbox(path: Path, quotes: list[dict[str, Any]], verdicts: list[dict[str, Any]]) -> Path:
    con = sqlite3.connect(path)
    qc, vc = hunt_weather.QUOTE_COLUMNS, hunt_weather.VERDICT_COLUMNS
    con.execute(f"CREATE TABLE wx_quotes ({', '.join(qc)})")
    con.execute(f"CREATE TABLE wx_verdicts ({', '.join(vc)})")
    con.executemany(f"INSERT INTO wx_quotes VALUES ({', '.join('?' * len(qc))})",
                    [tuple(q[c] for c in qc) for q in quotes])  # fmt: skip
    con.executemany(f"INSERT INTO wx_verdicts VALUES ({', '.join('?' * len(vc))})",
                    [tuple(v[c] for c in vc) for v in verdicts])  # fmt: skip
    con.commit()
    con.close()
    return path


def test_the_look_view_is_trains_view_of_the_same_rows(extract: Path, tmp_path: Path) -> None:
    spec = _spec()
    rows = _read(Wx20Runner([_forward_charge(source=V4_SRC)], verdicts=[_verdict()]),
                 "forward", wx_quotes_v4=extract)  # fmt: skip
    view = lr.look_view(spec, rows)
    train_book, train_out = hunt_weather.train_book(
        spec, _sandbox(tmp_path / "t.sqlite", rows.quotes, rows.verdicts)
    )
    assert view.book == train_book and view.outcomes == train_out == {TICKER: "NO"}
    assert len(view.book.decisions) == 2


# ── the readiness census reads settled-or-not, never the result ────────────────


@pytest.mark.parametrize(
    ("result", "settled"),
    [("yes", True), ("no", True), ("YES", True), (" No ", True), ("", False), (None, False),
     ("void", False), ("68", False)],
)  # fmt: skip
def test_settled_tickers_is_one_bit_per_ticker(result: Any, settled: bool) -> None:
    out = lr.settled_tickers([{"ticker": "T", "venue_result": result}])
    assert out == (frozenset({"T"}) if settled else frozenset())


def test_settled_tickers_cannot_tell_yes_from_no() -> None:
    yes = lr.settled_tickers([{"ticker": "T", "venue_result": "yes"}])
    no = lr.settled_tickers([{"ticker": "T", "venue_result": "no"}])
    assert yes == no == frozenset({"T"})


def test_the_look_instant_must_follow_registration(extract: Path) -> None:
    runner = Wx20Runner([_forward_charge(source=V4_SRC)])
    _refused("LOOK_BEFORE_REGISTRATION", lr.read_look_rows, FP, "forward", runner=runner,
             now=lambda: datetime.fromisoformat(REG), wx_quotes_v4=extract)  # fmt: skip
    assert LOOK_AT > datetime.fromisoformat(REG)


@pytest.mark.parametrize(
    ("qo", "kept"),
    [("2026-11-02T04:59:59Z", False), ("2026-11-02T05:00:00Z", True)],  # 11-01 / 11-02 ET
)
def test_in_look_bounds_the_observed_day_with_no_registration(qo: str, kept: bool) -> None:
    """A validate window has no registration instant: only the observed-day bound holds."""
    b = lr.look_bounds([_validate_charge()], FP, "validate")
    assert b.after is None
    row = {"target_date": LO, "quote_observed_at": qo, "predicted_at": "2026-11-02T16:00:00Z"}
    assert lr.in_look(row, b) is kept
