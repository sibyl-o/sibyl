"""scripts/hunt/look_reader.py: the weather HOLDOUT / FORWARD reader (PLAN §20, tau).

Driven with a fake gmk runner (no ssh, no DB): every query the reader sends is recorded,
and the canned stdout is what psql would print. Pins: the bounds come from the committed
charge row (refused without one), both sides of every date bound, the strict
``> registered_at`` of a forward look, the READ ONLY transaction, the TRAIN column set,
and the firewall (the TRAIN packet builder cannot reach the reader).
"""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt, hunt_weather
from sibyl.research import hunt_clusters as hk

REPO = Path(__file__).resolve().parents[3]
HUNT_SCRIPTS = REPO / "scripts" / "hunt"


def _load(name: str, file: str) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, HUNT_SCRIPTS / file)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bp = _load("hunt_build_packets", "build_packets.py")
lr = _load("hunt_look_reader", "look_reader.py")

FP = "f" * 64
LO, HI = "2026-11-02", "2026-11-08"  # EST (DST ended 2026-11-01): ET day = UTC - 5h
REG = "2026-11-02T15:30:00.250000+00:00"
LOOK_AT = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
QUOTE_COLS = [c for c, _ in bp.EXPORTS["weather"][0].columns]
VERDICT_COLS = [c for c, _ in bp.EXPORTS["weather"][1].columns]
NWS = hk.load("nws")
#: what a weather charge records: the packet data card's cluster_partition name, file, sha
NWS_REC = {"name": "nws", "file": NWS.file, "sha256": NWS.sha256}
#: and the sources its packet was built from (B2): a ledger-export packet's
LEDGER_SRC = {"wx_quotes_source": {"kind": "ledger_export"},
              "wx_verdicts_source": {"sql": "wx_export_verdicts.sql"}}  # fmt: skip


# ---- ledger rows ---------------------------------------------------------------------
def _validate_charge(
    lo: str = LO, hi: str = HI, fp: str = FP, partition: Any = NWS_REC,
    source: Mapping[str, Any] = LEDGER_SRC,
) -> dict[str, Any]:  # fmt: skip
    detail: dict[str, Any] = {"alpha": 0.0304, "n": 60, "window": "W1", "i": 1, **source}
    if partition is not None:
        detail["cluster_partition"] = partition
    return {
        "subject_fingerprint": fp, "stage": hunt.STAGE_CHARGE, "verdict_id": 41,
        "reason_detail": detail,
        "bar": {"alpha": 0.0304, "slot": 1, "test": "bootstrap_t",
                "window": {"start": lo, "end": hi}},
    }  # fmt: skip


def _forward_charge(
    reg: str = REG, start: str = LO, end: str = HI, start_ts: str | None = None,
    clock_end: str | None = None, partition: Any = NWS_REC,
    source: Mapping[str, Any] = LEDGER_SRC,
) -> dict[str, Any]:  # fmt: skip
    detail: dict[str, Any] = {"alpha": 0.0304, "n": 60, "j": 1, "registered": start,
                              "registered_at": reg, "clock_end": clock_end or end,
                              **source}  # fmt: skip
    if partition is not None:
        detail["cluster_partition"] = partition
    return {
        "subject_fingerprint": FP, "stage": hunt.STAGE_FWD_CHARGE, "verdict_id": 42,
        "reason_detail": detail,
        "bar": {"alpha": 0.0304, "slot": 1, "test": "bootstrap_t",
                "span": {"start": start, "end": end, "start_ts": start_ts or reg}},
    }  # fmt: skip


# ---- export rows ---------------------------------------------------------------------
def _quote(
    td: str = LO, qo: str = "2026-11-02T16:00:00.000000Z", pa: str = "2026-11-02T16:00:30.000000Z",
    pid: str = "p1", series: str = "KXHIGHNY",
) -> list[Any]:  # fmt: skip
    t = td.replace("-", "")[2:]
    mon = datetime.strptime(td, "%Y-%m-%d").strftime("%b").upper()
    ticker = f"{series}-{t[:2]}{mon}{t[4:]}-B70.5"
    qo_dt = datetime.fromisoformat(qo.replace("Z", "+00:00"))
    pa_dt = datetime.fromisoformat(pa.replace("Z", "+00:00"))
    age = int((pa_dt - qo_dt).total_seconds())
    return [pid, ticker, ticker.rsplit("-", 1)[0], series, td, pa, qo, 3, 5, age, 20.5]


def _verdict(td: str = LO) -> list[Any]:
    t = td.replace("-", "")[2:]
    mon = datetime.strptime(td, "%Y-%m-%d").strftime("%b").upper()
    ticker = f"KXHIGHNY-{t[:2]}{mon}{t[4:]}-B70.5"
    return [ticker, ticker.rsplit("-", 1)[0], "KXHIGHNY", td, "no", 68, None, "between",
            "If the highest temperature ... is between 70-71°"]  # fmt: skip


class FakeRunner:
    """A Runner: answers the ledger query with ``ledger`` and each export with its rows."""

    def __init__(
        self, ledger: list[Mapping[str, Any]], quotes: list[list[Any]] | None = None,
        verdicts: list[list[Any]] | None = None,
    ) -> None:  # fmt: skip
        self.ledger = ledger
        self.out = {
            "wx_export_quotes.sql": quotes if quotes is not None else [_quote()],
            "wx_export_verdicts.sql": verdicts if verdicts is not None else [_verdict()],
        }
        self.calls: list[dict[str, Any]] = []

    def __call__(self, *, name: str, sql: str, variables: Mapping[str, str], timeout_s: int) -> str:
        self.calls.append({"name": name, "sql": sql, "variables": dict(variables)})
        return psql(sql, self.ledger if name == lr.LEDGER_QUERY else self.out[name])


def psql(sql: str, rows: Sequence[Any]) -> str:
    """What ``psql -X -q -A -t`` prints: one JSON text per row only for a query in a json
    projection (``bp.JSON_PROJECTIONS``); a bare SELECT prints '|'-separated columns, a
    bool as t/f, which the reader cannot parse (the dev canary's 10-25 dry run)."""
    if sql.startswith(bp.JSON_PROJECTIONS):
        return "".join(json.dumps(r) + "\n" for r in rows)

    def cell(v: Any) -> str:
        return ("t" if v else "f") if isinstance(v, bool) else "" if v is None else str(v)

    return "".join("|".join(cell(v) for v in (r.values() if isinstance(r, Mapping) else r))
                   + "\n" for r in rows)  # fmt: skip


def _read(runner: FakeRunner, kind: str = "validate", **kw: Any) -> Any:
    return lr.read_look_rows(FP, kind, runner=runner, now=lambda: LOOK_AT, **kw)


def _refused(code: str, fn: Any, *a: Any, **kw: Any) -> None:
    with pytest.raises(lr.LookRefused) as exc:
        fn(*a, **kw)
    assert exc.value.code == code, exc.value


# ---- the record is the only source of the bounds --------------------------------------
def test_refuses_without_a_charge_record() -> None:
    runner = FakeRunner([])
    _refused("NO_CHARGE", _read, runner)
    assert [c["name"] for c in runner.calls] == [lr.LEDGER_QUERY]  # no data query ran
    _refused("NO_CHARGE", _read, FakeRunner([_forward_charge()]), "validate")
    _refused("NO_CHARGE", _read, FakeRunner([_validate_charge()]), "forward")
    _refused("NO_CHARGE", _read, FakeRunner([_validate_charge(fp="e" * 64)]))


def test_refuses_two_charges_an_unknown_kind_and_a_second_look() -> None:
    _refused("NO_CHARGE", _read, FakeRunner([_validate_charge(), _validate_charge()]))
    _refused("BAD_KIND", _read, FakeRunner([_validate_charge()]), "train")
    looked = {"subject_fingerprint": FP, "stage": hunt.STAGE_VALIDATE, "verdict_id": 43,
              "reason_detail": {}, "bar": {}}  # fmt: skip
    _refused("ALREADY_LOOKED", _read, FakeRunner([_validate_charge(), looked]))
    other = {**looked, "subject_fingerprint": "e" * 64}
    assert _read(FakeRunner([_validate_charge(), other])).bounds.lo == LO


def test_validate_bounds_are_the_charged_window() -> None:
    runner = FakeRunner([_validate_charge()])
    rows = _read(runner)
    assert (rows.bounds.kind, rows.bounds.lo, rows.bounds.hi, rows.bounds.after) == (
        "validate",
        LO,
        HI,
        None,
    )
    data = [c for c in runner.calls if c["name"] != lr.LEDGER_QUERY]
    assert [c["name"] for c in data] == ["wx_export_quotes.sql", "wx_export_verdicts.sql"]
    for c in data:
        v = c["variables"]
        assert (v["look_lo"], v["look_hi"], v["train_end"]) == (LO, HI, HI)
        assert "look_after" not in v
        assert v["as_of"] == "2026-11-20T12:00:00Z"
        assert LO not in c["sql"] and HI not in c["sql"]  # bound as -v, never formatted


@pytest.mark.parametrize(
    ("dates", "ok"),
    [
        (("2026-11-01", HI), False),  # one day before lo
        ((LO, "2026-11-09"), False),  # one day after hi
        (("2026-11-01", "2026-11-09"), False),
        ((LO, HI), True),
        ((LO, LO), True),
        ((HI, HI), True),
        (("2026-11-03", "2026-11-07"), True),
    ],
)
def test_validate_requested_dates_must_be_inside_the_window(
    dates: tuple[str, str], ok: bool
) -> None:
    runner = FakeRunner([_validate_charge()], quotes=[], verdicts=[])
    if not ok:
        _refused("DATE_OUTSIDE_CHARGE", _read, runner, dates=dates)
        assert [c["name"] for c in runner.calls] == [lr.LEDGER_QUERY]
        return
    rows = _read(runner, dates=dates)
    assert (rows.bounds.lo, rows.bounds.hi) == dates
    assert runner.calls[-1]["variables"]["look_hi"] == dates[1]


def test_a_malformed_requested_range_refuses() -> None:
    _refused("DATE_OUTSIDE_CHARGE", _read, FakeRunner([_validate_charge()]), dates=(HI, LO))
    _refused("DATE_OUTSIDE_CHARGE", _read, FakeRunner([_validate_charge()]), dates=("x", HI))


# ---- every returned row is re-checked (both sides of each bound) ------------------------
@pytest.mark.parametrize(
    ("td", "ok"), [("2026-11-01", False), (LO, True), (HI, True), ("2026-11-09", False)]
)
def test_verdict_row_target_date_bounds(td: str, ok: bool) -> None:
    runner = FakeRunner([_validate_charge()], quotes=[], verdicts=[_verdict(td)])
    if ok:
        assert _read(runner).verdicts[0]["target_date"] == td
    else:
        _refused("ROW_OUTSIDE_LOOK", _read, runner)


@pytest.mark.parametrize(
    ("td", "ok"), [("2026-11-01", False), (LO, True), (HI, True), ("2026-11-09", False)]
)
def test_quote_row_target_date_bounds(td: str, ok: bool) -> None:
    q = _quote(td=td, qo="2026-11-05T16:00:00.000000Z", pa="2026-11-05T16:00:30.000000Z")
    runner = FakeRunner([_validate_charge()], quotes=[q], verdicts=[])
    if ok:
        assert _read(runner).quotes[0]["target_date"] == td
    else:
        _refused("ROW_OUTSIDE_LOOK", _read, runner)


@pytest.mark.parametrize(
    ("qo", "ok"),
    [
        ("2026-11-02T04:59:59.000000Z", False),  # 23:59:59 ET on 11-01: before lo
        ("2026-11-02T05:00:00.000000Z", True),  # 00:00:00 ET on lo
    ],
)
def test_quote_observed_day_lower_bound_is_the_et_day(qo: str, ok: bool) -> None:
    pa = (datetime.fromisoformat(qo.replace("Z", "+00:00")) + timedelta(seconds=30)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    runner = FakeRunner([_validate_charge()], quotes=[_quote(qo=qo, pa=pa)], verdicts=[])
    if ok:
        assert len(_read(runner).quotes) == 1
    else:
        _refused("ROW_OUTSIDE_LOOK", _read, runner)


@pytest.mark.parametrize(
    ("pa", "ok"),
    [
        ("2026-11-09T04:59:59.000000Z", True),  # 23:59:59 ET on hi
        ("2026-11-09T05:00:00.000000Z", False),  # 00:00:00 ET on hi + 1
    ],
)
def test_quote_decision_day_upper_bound_is_the_et_day(pa: str, ok: bool) -> None:
    qo = (datetime.fromisoformat(pa.replace("Z", "+00:00")) - timedelta(seconds=30)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    runner = FakeRunner([_validate_charge()], quotes=[_quote(td=HI, qo=qo, pa=pa)], verdicts=[])
    if ok:
        assert len(_read(runner).quotes) == 1
    else:
        _refused("ROW_OUTSIDE_LOOK", _read, runner)


@pytest.mark.parametrize(
    ("age_s", "code"), [(0, None), (120, None), (121, "ROW_STALE"), (-1, "ROW_AFTER_CUT")]
)
def test_quote_freshness_matches_train(age_s: int, code: str | None) -> None:
    pa = datetime(2026, 11, 3, 16, 0, tzinfo=UTC)
    qo = pa - timedelta(seconds=age_s)
    f = "%Y-%m-%dT%H:%M:%S.%fZ"
    runner = FakeRunner(
        [_validate_charge()], quotes=[_quote(qo=qo.strftime(f), pa=pa.strftime(f))], verdicts=[]
    )
    if code is None:
        assert _read(runner).quotes[0]["quote_age_s"] == age_s
    else:
        _refused(code, _read, runner)


def test_an_undated_or_malformed_row_refuses() -> None:
    bad = _verdict()
    bad[3] = None
    _refused("ROW_OUTSIDE_LOOK", _read, FakeRunner([_validate_charge()], quotes=[], verdicts=[bad]))
    q = _quote()
    q[7] = "3"  # yes_bid not an INTEGER: the TRAIN coercion refuses
    with pytest.raises(bp.hp.PacketRefused):
        _read(FakeRunner([_validate_charge()], quotes=[q], verdicts=[]))


# ---- forward: strictly after registered_at, inside the span ---------------------------
def _at(delta_us: int) -> str:
    t = datetime.fromisoformat(REG) + timedelta(microseconds=delta_us)
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@pytest.mark.parametrize(("delta_us", "ok"), [(-1, False), (0, False), (1, True)])
def test_forward_refuses_a_quote_at_or_before_registration(delta_us: int, ok: bool) -> None:
    qo = _at(delta_us)
    pa = _at(delta_us + 30_000_000)
    runner = FakeRunner([_forward_charge()], quotes=[_quote(qo=qo, pa=pa)], verdicts=[])
    if ok:
        rows = _read(runner, "forward")
        assert rows.bounds.after == datetime.fromisoformat(REG)
        assert rows.quotes[0]["quote_observed_at"] == qo
    else:
        _refused("ROW_OUTSIDE_LOOK", _read, runner, "forward")


def test_forward_bounds_and_variables_come_from_the_charge() -> None:
    runner = FakeRunner([_forward_charge()])
    rows = _read(runner, "forward")
    assert (rows.bounds.lo, rows.bounds.hi) == (LO, HI)
    quotes = next(c for c in runner.calls if c["name"] == "wx_export_quotes.sql")
    assert quotes["variables"]["look_after"] == REG
    assert "look_after" in quotes["sql"]


@pytest.mark.parametrize(
    ("dates", "ok"),
    [
        (("2026-11-01", HI), False),
        ((LO, "2026-11-09"), False),
        ((LO, HI), True),
        ((HI, HI), True),
    ],
)
def test_forward_requested_dates_must_be_inside_the_span(dates: tuple[str, str], ok: bool) -> None:
    runner = FakeRunner([_forward_charge()], quotes=[], verdicts=[])
    if ok:
        assert (_read(runner, "forward", dates=dates).bounds.hi) == dates[1]
    else:
        _refused("DATE_OUTSIDE_CHARGE", _read, runner, "forward", dates=dates)


def test_forward_charge_inconsistencies_refuse() -> None:
    other = "2026-11-02T15:30:00.250001+00:00"
    _refused("BAD_CHARGE", _read, FakeRunner([_forward_charge(start_ts=other)]), "forward")
    _refused("BAD_CHARGE", _read, FakeRunner([_forward_charge(clock_end="2026-11-07")]), "forward")
    _refused("BAD_CHARGE", _read, FakeRunner([_forward_charge(reg="not-a-time")]), "forward")
    _refused(
        "BAD_CHARGE", _read, FakeRunner([_forward_charge(reg="2026-11-02T15:30:00")]), "forward"
    )
    # registered on another ET day than the span's start
    _refused(
        "BAD_CHARGE",
        _read,
        FakeRunner([_forward_charge(reg="2026-11-03T15:30:00+00:00")]),
        "forward",
    )
    nospan = _forward_charge()
    del nospan["bar"]["span"]
    _refused("BAD_CHARGE", _read, FakeRunner([nospan]), "forward")
    nowin = _validate_charge()
    del nowin["bar"]["window"]
    _refused("BAD_CHARGE", _read, FakeRunner([nowin]))


@pytest.mark.parametrize(("delta_us", "ok"), [(0, False), (1, True)])
def test_a_look_at_or_before_registration_refuses(delta_us: int, ok: bool) -> None:
    now = datetime.fromisoformat(REG) + timedelta(microseconds=delta_us)
    runner = FakeRunner([_forward_charge()], quotes=[], verdicts=[])
    if ok:
        lr.read_look_rows(FP, "forward", runner=runner, now=lambda: now)
    else:
        with pytest.raises(lr.LookRefused) as exc:
            lr.read_look_rows(FP, "forward", runner=runner, now=lambda: now)
        assert exc.value.code == "LOOK_BEFORE_REGISTRATION"


# ---- the SQL: TRAIN bodies, read-only transaction --------------------------------------
def test_export_sql_wraps_the_train_body_verbatim_with_the_look_bounds() -> None:
    validate = lr.LookBounds("validate", LO, HI, None)
    forward = lr.LookBounds("forward", LO, HI, datetime.fromisoformat(REG))
    for spec in bp.EXPORTS["weather"]:
        for b in (validate, forward):
            sql = lr.export_sql(spec, b)
            assert bp.load_sql(spec.sql) in sql
            # target_date is the venue's own day as 'YYYY-MM-DD' text (parsed from the
            # ticker by the TRAIN body): a parse, never a session-zone coercion of an instant.
            assert "to_date(z.target_date, 'YYYY-MM-DD') >= DATE :'look_lo'" in sql
            assert "to_date(z.target_date, 'YYYY-MM-DD') <= DATE :'look_hi'" in sql
            assert "target_date::date" not in sql
    q, v = bp.EXPORTS["weather"]
    fq = lr.export_sql(q, forward)
    assert "z.quote_observed_at::timestamptz > :'look_after'::timestamptz" in fq
    assert "look_after" not in lr.export_sql(q, validate)
    assert "look_after" not in lr.export_sql(v, forward)  # a verdict has no observed instant
    assert "AT TIME ZONE 'America/New_York'" in fq
    for b in (validate, forward):  # the quote's ET-day bounds, each inclusive
        sql = lr.export_sql(q, b)
        assert (
            "((z.quote_observed_at)::timestamptz AT TIME ZONE 'America/New_York')::date"
            " >= DATE :'look_lo'"
        ) in sql
        assert (
            "((z.predicted_at)::timestamptz AT TIME ZONE 'America/New_York')::date"
            " <= DATE :'look_hi'"
        ) in sql


def test_the_psql_stdin_is_a_read_only_transaction() -> None:
    seen: list[str] = []

    def run(argv: list[str], *, input: str, **_: Any) -> subprocess.CompletedProcess[str]:
        seen.append(input)
        if "research_verdicts" in input:
            out = json.dumps(_validate_charge()) + "\n"
        elif "alpha_event_ledger" in input:
            out = json.dumps(_quote()) + "\n"
        else:
            out = json.dumps(_verdict()) + "\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    runner = bp.psql_runner([], run=run)
    rows = lr.read_look_rows(FP, "validate", runner=runner, now=lambda: LOOK_AT)
    assert len(rows.quotes) == len(rows.verdicts) == 1
    assert len(seen) == 3
    for stdin in seen:
        assert stdin.startswith("BEGIN READ ONLY;\nSET LOCAL statement_timeout")
        assert stdin.endswith("ROLLBACK;\n")
        assert stdin.count(";") == 4  # BEGIN, SET, the one SELECT, ROLLBACK: nothing else


def test_the_ledger_query_reads_only_hunt_weather_charge_and_look_rows() -> None:
    sql = lr.LEDGER_SQL
    assert sql.lstrip().upper().startswith("SELECT")
    assert "subject_kind = 'hunt_spec'" in sql and "domain = 'weather'" in sql
    for stage in (hunt.STAGE_CHARGE, hunt.STAGE_FWD_CHARGE, hunt.STAGE_VALIDATE,
                  hunt.STAGE_FORWARD):  # fmt: skip
        assert f"'{stage}'" in sql


# ---- the TRAIN shape ------------------------------------------------------------------
def test_rows_have_exactly_the_train_columns_in_train_order() -> None:
    rows = _read(FakeRunner([_validate_charge()]))
    assert list(rows.quotes[0]) == [*QUOTE_COLS, "cluster_key"]  # TRAIN's wx_quotes, stamped
    assert list(rows.verdicts[0]) == VERDICT_COLS
    assert lr.QUOTE_COLUMNS == (*QUOTE_COLS, "cluster_key") == hunt_weather.QUOTE_COLUMNS
    assert lr.VERDICT_COLUMNS == tuple(VERDICT_COLS)
    assert QUOTE_COLS == [
        "prediction_id", "ticker", "event_ticker", "series", "target_date", "predicted_at",
        "quote_observed_at", "yes_bid", "yes_ask", "quote_age_s", "ttc_h",
    ]  # fmt: skip
    q = rows.quotes[0]
    assert isinstance(q["yes_bid"], int) and isinstance(q["ttc_h"], float)


def test_the_reader_reuses_the_train_specs_not_a_copy() -> None:
    # The SPEC OBJECTS of the build_packets the reader loaded, and that module is the real
    # scripts/hunt/build_packets.py. Not module identity in sys.modules:
    # test_hunt_build_packets.py loads its own copy under the same name at collection, so
    # which copy is registered there depends on the collection order.
    assert lr.WEATHER_EXPORTS is lr.bp.EXPORTS["weather"]
    assert Path(lr.bp.__file__).resolve() == (HUNT_SCRIPTS / "build_packets.py").resolve()


# ---- the firewall ---------------------------------------------------------------------
def _references(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    hits: list[str] = []
    for node in ast.walk(tree):
        text = None
        if isinstance(node, ast.Import):
            text = " ".join(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            text = f"{node.module} " + " ".join(a.name for a in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        elif isinstance(node, ast.Name):
            text = node.id
        elif isinstance(node, ast.Attribute):
            text = node.attr
        if text and ("look_reader" in text or "read_look_rows" in text):
            hits.append(text)
    return hits


@pytest.mark.parametrize(
    "path",
    [
        HUNT_SCRIPTS / "build_packets.py",
        REPO / "src" / "sibyl" / "research" / "hunt_packets.py",
        REPO / "src" / "sibyl" / "research" / "hunt_sandbox.py",
    ],
)
def test_the_train_packet_builder_does_not_reference_the_reader(path: Path) -> None:
    assert _references(path) == []


def test_the_scan_sees_a_reference() -> None:  # the firewall scan is not vacuous
    assert _references(HUNT_SCRIPTS / "look_reader.py")


def test_loading_the_train_builder_does_not_load_the_reader() -> None:
    code = (
        "import importlib.util, sys\n"
        f"s = importlib.util.spec_from_file_location('bp', {str(HUNT_SCRIPTS / 'build_packets.py')!r})\n"
        "m = importlib.util.module_from_spec(s); sys.modules['bp'] = m; s.loader.exec_module(m)\n"
        "bad = [n for n, v in list(sys.modules.items())\n"
        "       if 'look_reader' in n or 'look_reader' in str(getattr(v, '__file__', '') or '')]\n"
        "print(bad)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=120
    )
    assert out.stdout.strip() == "[]"


# ---- the cluster key: the charge's partition, the packet's keys (tau 2026-10-23) ------
@pytest.mark.parametrize("kind", ["validate", "forward"])
def test_refuses_a_weather_look_whose_charge_records_no_partition(kind: str) -> None:
    charge = (_validate_charge if kind == "validate" else _forward_charge)(partition=None)
    runner = FakeRunner([charge])
    _refused("NO_CLUSTER_PARTITION", _read, runner, kind)
    assert [c["name"] for c in runner.calls] == [lr.LEDGER_QUERY]  # never defaults to event


@pytest.mark.parametrize("kind", ["validate", "forward"])
def test_refuses_a_look_when_the_map_file_is_not_the_recorded_one(kind: str) -> None:
    make = _validate_charge if kind == "validate" else _forward_charge
    for bad in ({**NWS_REC, "sha256": "0" * 64}, {**NWS_REC, "file": "census_divisions.json"}):
        runner = FakeRunner([make(partition=bad)])
        _refused("CLUSTER_MAP_CHANGED", _read, runner, kind)
        assert [c["name"] for c in runner.calls] == [lr.LEDGER_QUERY]


@pytest.mark.parametrize(
    "bad", ["nws", {"name": "zip3"}, {"file": NWS.file, "sha256": NWS.sha256}, {"name": 7}]
)
def test_refuses_a_malformed_recorded_partition(bad: Any) -> None:
    runner = FakeRunner([_validate_charge(partition=bad)])
    _refused("BAD_CLUSTER_PARTITION", _read, runner)
    assert [c["name"] for c in runner.calls] == [lr.LEDGER_QUERY]


def test_an_event_charge_reads_with_event_keys() -> None:
    rows = _read(FakeRunner([_validate_charge(partition={"name": "event"})]))
    assert rows.quotes[0]["cluster_key"] == rows.quotes[0]["event_ticker"]


def test_a_series_the_recorded_map_does_not_name_refuses() -> None:
    runner = FakeRunner([_validate_charge()], quotes=[_quote(series="KXHIGHNOWHERE")])
    _refused("CLUSTER_KEY", _read, runner)


class _TrainSession:
    """The TRAIN builder's Session, answering each export with the same rows as the look."""

    def __init__(self, out: Mapping[str, list[list[Any]]]) -> None:
        self.out = out

    def arrays(self, name: str, columns: Any) -> list[list[Any]]:
        return [list(r) for r in self.out[name]]


def test_look_nws_keys_equal_the_packets_for_the_same_series_and_date() -> None:
    series = ("KXHIGHNY", "KXHIGHPHIL", "KXHIGHCHI", "KXHIGHMIA", "KXHIGHLAX")
    quotes = [
        _quote(td=td, qo=f"{td}T16:00:00.000000Z", pa=f"{td}T16:00:30.000000Z",
               pid=f"p{i}{j}", series=s)
        for i, td in enumerate((LO, "2026-11-03")) for j, s in enumerate(series)
    ]  # fmt: skip
    verdicts = [_verdict(LO)]
    look = _read(FakeRunner([_validate_charge()], quotes=quotes, verdicts=verdicts))
    session = _TrainSession({"wx_export_quotes.sql": quotes, "wx_export_verdicts.sql": verdicts})
    tables = bp.build_sandbox_tables("weather", session, HI, partition=hk.load("nws"))
    train = next(t for t in tables if t.name == "wx_quotes")
    names = [c for c, _ in train.columns]
    packet = {
        (r[names.index("series")], r[names.index("target_date")]): r[names.index("cluster_key")]
        for r in train.rows
    }
    got = {(q["series"], q["target_date"]): q["cluster_key"] for q in look.quotes}
    assert got == packet and len(got) == 10
    assert len(set(got.values())) == 8  # NY+PHIL share 'eastern' on each date
    assert got[("KXHIGHNY", LO)] == got[("KXHIGHPHIL", LO)] == f"{LO}|eastern"


def test_look_rows_build_the_weather_view_clustered_by_the_charges_partition() -> None:
    """The consumer, driven: before the stamp build_view refused every look row."""
    quotes = [_quote(pid="p1"), _quote(pid="p2", series="KXHIGHPHIL")]
    rows = _read(FakeRunner([_validate_charge()], quotes=quotes))
    spec = {
        "domain": "weather", "trade_rule": {"size": 1, "fill_mode": "size_unverified"},
        "decision_time": {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 120},
    }  # fmt: skip
    view = hunt_weather.build_view(spec, rows.quotes, None)
    assert {d.cluster for d in view.book.decisions} == {f"{LO}|eastern"}
    assert len(view.book.decisions) == 2
