"""The crypto FORWARD look's source (crypto plan step 6): ``crypto_book_extract.py`` run on a
small SYNTHETIC recorder parquet (the recorder's own row shape, invented prices and strikes),
then ``look_reader.read_look_rows`` for a crypto forward charge with a fake gmk runner (no
ssh, no DB), through ``hunt_crypto.build_view``. Pins: the refusals a crypto charge's source
can make before any data is read, forward_start (strictly after ``registered_at``), the
domain-scoped ledger read, the pre-look check of the one data body, and the charge record.
"""

from __future__ import annotations

import base64
import gzip
import json
import re
import shlex
import subprocess
import sys
import zlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt, hunt_crypto
from sibyl.research import hunt_clusters as hk
from unit.research.test_hunt_crypto import _ladder, _spec
from unit.scripts.test_hunt_look_reader import _load

bp = _load("hunt_build_packets", "build_packets.py")
lr = _load("hunt_look_reader", "look_reader.py")
cx = _load("hunt_crypto_book_extract", "crypto_book_extract.py")

FP = "e" * 64
EVP, EVT = "KXBTC-26NOV0210", "KXBTC-26NOV0211"  # 15:00-16:00Z, 16:00-17:00Z (EST)
OPEN = datetime(2026, 11, 2, 16, 0, tzinfo=UTC)
REG = "2026-11-02T16:20:00.500000+00:00"
LO, HI = "2026-11-02", "2026-11-08"
LOOK_AT = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
#: the extract's last UTC date folder: HI (2026-11-08 ET) runs into 2026-11-09 UTC
EX_END = "2026-11-09"
VALUE = "80312.47"  # the prior's settlement scalar: in B80350 = [80300, 80399.99]
EVENT_REC = hk.record(hk.load("event"))
SRC = {"kind": hunt.QUOTE_SOURCE_CRYPTO_REPLAY, "cadence_s": 300, "k_bands": 1,
       "anchor_public_lag_s": hunt_crypto.ANCHOR_PUBLIC_LAG_S, "extract_file": "c.csv.gz",
       "extract_sha256": "a" * 64, "series": ["KXBTC", "KXETH"]}  # fmt: skip
SOURCES = {"crypto_quotes_source": SRC, "crypto_verdicts_source": {"sql": hunt.VERDICT_SQL_CRYPTO}}
NS = 1_000_000_000


@pytest.fixture(autouse=True)
def _scored(monkeypatch: pytest.MonkeyPatch) -> None:
    """The harness capability the look needs (tau B1, e2's helper sets it)."""
    monkeypatch.setattr(hunt, "EXPOSURE_SCORING_DOMAINS", frozenset({"crypto"}), raising=False)


def _charge(source: Mapping[str, Any] = SOURCES, partition: Any = EVENT_REC) -> dict[str, Any]:
    detail: dict[str, Any] = {"alpha": 0.0304, "n": 60, "j": 1, "registered": LO,
                              "registered_at": REG, "clock_end": HI, **source}  # fmt: skip
    if partition is not None:
        detail["cluster_partition"] = partition
    return {"subject_fingerprint": FP, "stage": hunt.STAGE_FWD_CHARGE, "verdict_id": 42,
            "reason_detail": detail, "domain": "crypto",
            "bar": {"alpha": 0.0304, "slot": 1, "test": "bootstrap_t",
                    "span": {"start": LO, "end": HI, "start_ts": REG}}}  # fmt: skip


def _markets() -> list[dict[str, Any]]:
    prior = _ladder(EVP, OPEN - timedelta(hours=1), yes="B80350", expval=VALUE)
    return prior + _ladder(EVT, OPEN)


# ---- the synthetic recorder parquet --------------------------------------------------
def _parquet(root: Path, markets: list[dict[str, Any]]) -> None:
    pq = pytest.importorskip("pyarrow.parquet")
    pa = pytest.importorskip("pyarrow")
    blank = {"sid": None, "seq": None, "ticker": None, "price_convention": None, "side": None,
             "price": None, "qty": None, "levels": None, "raw": None}  # fmt: skip
    keys = cx.MARKET_FIELDS
    t0 = int((OPEN - timedelta(minutes=2)).timestamp()) * NS
    page = {"markets": [{k: m[k] for k in keys} | {"status": "open"} for m in markets],
            "cursor": ""}  # fmt: skip
    rows = [{**blank, "recv_ns": t0, "kind": "discovery", "type": "markets_page",
             "raw": json.dumps(page).encode()}]  # fmt: skip
    for i, ev in enumerate((EVP, EVT)):
        check = {"series": "KXBTC", "event_ticker": ev, "ok": True, "reason": "ok",
                 "tickers": [m["ticker"] for m in markets if m["event_ticker"] == ev]}  # fmt: skip
        rows.append({**blank, "recv_ns": t0 + 1 + i, "kind": "discovery",
                     "type": "partition_check", "ticker": ev, "raw": json.dumps(check).encode()})  # fmt: skip
    # one snapshot per rung of EVT (the YES ask is the lowest NO-leg level), then a frame
    # every 30 s so the replay keeps the books current; B80450's NO side is empty (no ask)
    seq = 0
    for j, m in enumerate(m for m in markets if m["event_ticker"] == EVT):
        seq += 1
        no = [] if m["ticker"].endswith("B80450") else [[f"0.{45 + j:02d}00", "5"]]
        rows.append({**blank, "recv_ns": t0 + 100 + j, "kind": "ws", "type": "orderbook_snapshot",
                     "sid": 1, "seq": seq, "ticker": m["ticker"], "price_convention": "yes_leg",
                     "levels": json.dumps({"yes": [[f"0.{40 + j:02d}00", "5"]], "no": no})})  # fmt: skip
    t = t0 + 30 * NS
    while t < int((OPEN + timedelta(hours=1, minutes=5)).timestamp()) * NS:
        rows.append({**blank, "recv_ns": t, "kind": "ws", "type": "trade", "sid": 2})
        t += 30 * NS
    day = root / "2026-11-02"
    day.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist(rows), day / "155800_1_1.parquet")


#: the prior EVP settled 5 minutes after its 16:00Z close (well inside the 900 s rule)
PRIOR_SETTLED = "2026-11-02T16:05:00.123456Z"


def _completion(tmp: Path, **over: Any) -> Path:
    """The determination capture's completion log (26's shape, #2704 add-on): EVP finished,
    every market's venue settlement_ts verbatim, its one YES ticker; and a torn last line."""
    evp = [m["ticker"] for m in _markets() if m["event_ticker"] == EVP]
    line = {"event": EVP, "verdict": "one_yes", "completed_at": "2026-11-02T16:40:00Z",
            "settlement_ts": dict.fromkeys(evp, PRIOR_SETTLED),
            "yes_settlement_ts": PRIOR_SETTLED, "yes_ticker": f"{EVP}-B80350"}  # fmt: skip
    line.update(over)
    path = tmp / "complete.jsonl"
    path.write_text(json.dumps(line) + "\n" + '{"event": "KXBTC-26NOV0212", "ver')
    return path


def _extract(tmp: Path, completion: Path | None = None) -> Path:
    """The REAL remote program over the synthetic root, gzipped as write_extract does. Its
    ``extracted_at`` is the real clock (checked here), restamped as taken 5 minutes before
    the look (the tests' clock is LOOK_AT)."""
    _parquet(tmp / "root", _markets())
    det = completion if completion is not None else _completion(tmp)
    proc = subprocess.run(
        [sys.executable, "-c", cx.remote_program(), str(tmp / "root"), LO, EX_END, "300",
         "KXBTC,KXETH", str(det)], capture_output=True, text=True, check=True, cwd=tmp,
    )  # fmt: skip
    lines = proc.stdout.splitlines()
    (s,) = [i for i, ln in enumerate(lines) if ln.startswith("S,")]
    stats = json.loads(lines[s][2:])
    taken = datetime.fromisoformat(stats["extracted_at"])
    assert abs((taken - datetime.now(UTC)).total_seconds()) < 600  # the driver's own clock
    stats["extracted_at"] = (LOOK_AT - timedelta(minutes=5)).isoformat()
    lines[s] = "S," + json.dumps(stats, sort_keys=True)
    out = tmp / "crypto.csv.gz"
    with gzip.open(out, "wt", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return out


# ---- the fake gmk runner ---------------------------------------------------------------
def _verdict_rows() -> list[list[Any]]:
    return [[m["ticker"], m["result"], "finalized", m["expiration_value"], LO]
            for m in _markets() if m["event_ticker"] == EVP]  # fmt: skip


class Gmk:
    def __init__(self, ledger: list[dict[str, Any]], verdicts: list[list[Any]] | None = None):
        self.ledger, self.verdicts = ledger, _verdict_rows() if verdicts is None else verdicts
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    def __call__(self, *, name: str, sql: str, variables: Any, timeout_s: int) -> str:
        self.calls.append((name, sql, dict(variables)))
        bp.check_query(name, sql)  # every body the look sends is routable and json-projected
        if name == lr.LEDGER_QUERY:
            (domain,) = __import__("re").findall(r"domain = '(\w+)'", sql)
            rows = [r for r in self.ledger if r.get("domain", "weather") == domain]
            return "".join(json.dumps(r) + "\n" for r in rows)
        assert name == hunt.VERDICT_SQL_CRYPTO
        return "".join(json.dumps(r) + "\n" for r in self.verdicts)


def _read(tmp: Path, gmk: Gmk, **kw: Any) -> Any:
    if "crypto_quotes" not in kw:
        kw["crypto_quotes"] = _extract(tmp)
    return lr.read_look_rows(FP, "forward", runner=gmk, now=lambda: LOOK_AT, domain="crypto", **kw)


# ---- the replay, end to end ------------------------------------------------------------
def test_the_forward_look_skips_the_rules_text_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``look_view`` (the FORWARD caller) builds with ``check_rules_text=False`` (tau ruling
    (B), 2026-10-29): forward rows carry no rules text (``hunt_crypto_forward.forward_rows``
    copies the strike and time fields only; forward drift is #2755)."""
    rows = _read(tmp_path, Gmk([_charge()]))
    assert not any("raw_json" in m or "rules_primary" in m for m in rows.markets)
    seen: list[dict[str, Any]] = []
    real = hunt_crypto.build_view

    def spy(*a: Any, **kw: Any) -> hunt_crypto.CryptoView:
        seen.append(kw)
        return real(*a, **kw)

    monkeypatch.setattr(hunt_crypto, "build_view", spy)
    lr.look_view(_spec(), rows, outcomes=False)
    assert [(kw["check_rules_text"], kw["require_settlement_ts"]) for kw in seen] == [(False, True)]


def test_a_recorded_hour_replays_into_trains_view(tmp_path: Path) -> None:
    gmk = Gmk([_charge()])
    rows = _read(tmp_path, gmk)
    assert [c[0] for c in gmk.calls] == [lr.LEDGER_QUERY, hunt.VERDICT_SQL_CRYPTO]
    assert gmk.calls[1][2]["look_lo"] == LO and gmk.calls[1][2]["train_end"] == HI
    assert rows.source["kind"] == hunt.QUOTE_SOURCE_CRYPTO_REPLAY
    assert rows.source["replay"]["snapshots"] == 8 and rows.source["census"]["forward_events"] == 2
    view = lr.look_view(_spec(), rows, outcomes=False)
    assert isinstance(view, hunt_crypto.CryptoView) and view.outcomes == {}
    reg = datetime.fromisoformat(REG)
    ts = [d.decision_ts for d in view.book.decisions]
    # strictly after registration (16:20:00.5), on the 5-minute grid, before the close
    assert ts == [OPEN + timedelta(minutes=m) for m in (25, 30, 35, 40, 45, 50, 55)]
    assert all(t > reg for t in ts)
    pop = {f"{EVT}-{s}" for s in ("B80250", "B80350", "B80450")}
    assert all(set(d.tickers) == pop for d in view.book.decisions)
    assert all(d.cluster == EVT for d in view.book.decisions)  # the charge's event partition
    snaps = view.book.snapshots
    top = snaps[f"{EVT}-B80350"][0]
    assert (top.yes_bid, top.yes_ask) == (43, 48)  # 4th rung: 0.4300 bid, NO-leg level 0.4800
    assert all(s.yes_ask is None for s in snaps[f"{EVT}-B80450"])  # an empty side: no ask
    full = lr.look_view(_spec(), rows)
    assert full.outcomes == {m["ticker"]: m["result"].upper() for m in _markets()
                             if m["event_ticker"] == EVP}  # fmt: skip


def test_the_verdict_body_is_the_one_the_pre_look_check_sees(tmp_path: Path) -> None:
    gmk = Gmk([_charge()])
    _read(tmp_path, gmk)
    bounds = lr.look_bounds([_charge()], FP, "forward", domain="crypto")
    src = lr.look_source(bounds, None, tmp_path / "crypto.csv.gz")
    ((name, body),) = lr.look_query_bodies(bounds, src)
    assert (name, body) == gmk.calls[1][:2] and bp.check_query(name, body) == "data"


def test_an_unrecorded_tickers_verdict_and_an_unfinal_one_are_not_read(tmp_path: Path) -> None:
    extra = [["KXETH-26NOV0211-B1", "yes", "finalized", "1", LO],
             [f"{EVT}-B80350", "yes", "determined", "", LO]]  # fmt: skip
    rows = _read(tmp_path, Gmk([_charge()], _verdict_rows() + extra))
    assert {v["ticker"] for v in rows.verdicts} == {m["ticker"] for m in _markets()
                                                    if m["event_ticker"] == EVP}  # fmt: skip


# ---- refusals before any data query -----------------------------------------------------
@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"wx_quotes_v4": Path("x.csv.gz")}, "QUOTE_SOURCE_MISMATCH"),
        ({"crypto_quotes": None}, "QUOTE_SOURCE_MISMATCH"),
    ],
)
def test_a_crypto_charge_read_from_the_wrong_source_refuses(tmp_path, over, code) -> None:
    gmk = Gmk([_charge()])
    with pytest.raises(lr.LookRefused) as exc:
        lr.read_look_rows(FP, "forward", runner=gmk, now=lambda: LOOK_AT, domain="crypto",
                          **{"crypto_quotes": tmp_path / "c.csv.gz", **over})  # fmt: skip
    assert exc.value.code == code and [c[0] for c in gmk.calls] == [lr.LEDGER_QUERY]


@pytest.mark.parametrize(
    ("source", "code"),
    [
        ({**SOURCES, "crypto_quotes_source": {**SRC, "kind": "v4_book_replay"}}, "BAD_QUOTE_SOURCE"),
        ({**SOURCES, "crypto_verdicts_source": {"sql": "wx_export_verdicts.sql"}}, "BAD_QUOTE_SOURCE"),
        ({**SOURCES, "crypto_quotes_source": {**SRC, "anchor_public_lag_s": 600}},
         "QUOTE_SOURCE_CHANGED"),
        ({**SOURCES, "crypto_quotes_source": {**SRC, "k_bands": -1}}, "BAD_QUOTE_SOURCE"),
        ({**SOURCES, "crypto_quotes_source": {**SRC, "cadence_s": 90}}, "BAD_QUOTE_SOURCE"),
        ({}, "NO_QUOTE_SOURCE"),
    ],
)  # fmt: skip
def test_a_charges_recorded_crypto_source_is_checked(source, code) -> None:
    bounds = lr.look_bounds([_charge(source)], FP, "forward", domain="crypto")
    with pytest.raises(lr.LookRefused) as exc:
        lr.look_source(bounds, None, Path("c.csv.gz"))
    assert exc.value.code == code


def test_a_weather_charge_given_a_crypto_extract_refuses() -> None:
    from unit.scripts.test_hunt_look_reader import _forward_charge

    bounds = lr.look_bounds([_forward_charge()], "f" * 64, "forward")
    with pytest.raises(lr.LookRefused) as exc:
        lr.look_source(bounds, None, Path("c.csv.gz"))
    assert exc.value.code == "QUOTE_SOURCE_MISMATCH"


def _hdr(tmp: Path, **over: Any) -> Path:
    """An extract holding only its S line: the range the driver writes, with ``over``
    (a None value: the field is absent)."""
    stats = {
        "snapshots": 1,
        "extract_start": LO,
        "extract_end": EX_END,
        "grid_s": 300,
        "series": ["KXBTC", "KXETH"],
        "extracted_at": (LOOK_AT - timedelta(minutes=5)).isoformat(),
        "determinations_read": 1,
        "determinations_with_settlement": 1,
    }
    stats.update(over)
    stats = {k: v for k, v in stats.items() if v is not None}
    path = tmp / f"h{abs(hash(json.dumps(stats, sort_keys=True)))}.csv.gz"
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write("S," + json.dumps(stats) + "\n")
    return path


def test_no_crypto_look_until_the_harness_scores_one_exposure_per_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tau B1: until every scoring site routes crypto fills through the exposure adapter
    (it lists the domain in hunt.EXPOSURE_SCORING_DOMAINS), a crypto look refuses; the
    weather look is untouched."""
    bounds = lr.look_bounds([_charge()], FP, "forward", domain="crypto")
    ex = _hdr(tmp_path)
    monkeypatch.delattr(hunt, "EXPOSURE_SCORING_DOMAINS", raising=False)
    with pytest.raises(lr.LookRefused) as exc:
        lr.look_source(bounds, None, ex, at=LOOK_AT)
    assert exc.value.code == "EXPOSURE_SCORING_ABSENT"
    monkeypatch.setattr(hunt, "EXPOSURE_SCORING_DOMAINS", frozenset({"weather"}), raising=False)
    with pytest.raises(lr.LookRefused):
        lr.look_source(bounds, None, ex, at=LOOK_AT)
    assert lr.exposure_scoring_problem("weather") is None
    monkeypatch.setattr(hunt, "EXPOSURE_SCORING_DOMAINS", frozenset({"crypto"}), raising=False)
    assert lr.look_source(bounds, None, ex, at=LOOK_AT).k_bands == 1


# ---- EXTRACT_RANGE_*: a short extract refuses BEFORE the look (tau 2026-10-28) ---------
def _src(tmp: Path, charge: dict[str, Any] | None = None, at: datetime = LOOK_AT,
         **over: Any) -> Any:  # fmt: skip
    bounds = lr.look_bounds([charge or _charge()], FP, "forward", domain="crypto")
    return lr.look_source(bounds, None, _hdr(tmp, **over), at=at)


def _code(tmp: Path, **kw: Any) -> str | None:
    try:
        _src(tmp, **kw)
    except lr.LookRefused as exc:
        return exc.code
    return None


@pytest.mark.parametrize("field", ["extract_start", "extract_end", "grid_s"])
def test_an_extract_that_names_no_range_refuses(tmp_path: Path, field: str) -> None:
    """Fail closed on ABSENT: an older or hand-built extract never skips the check."""
    assert _code(tmp_path, **{field: None}) == "EXTRACT_RANGE_UNKNOWN"
    junk = {"grid_s": "300"} if field == "grid_s" else {field: "yesterday"}
    assert _code(tmp_path, **junk) == "EXTRACT_RANGE_UNKNOWN"
    assert _code(tmp_path) is None


def test_the_grid_must_be_the_charges_cadence(tmp_path: Path) -> None:
    assert _code(tmp_path, grid_s=600) == "EXTRACT_GRID_MISMATCH"
    assert _code(tmp_path, grid_s=60) == "EXTRACT_GRID_MISMATCH"
    assert _code(tmp_path, grid_s=300) is None


def test_the_start_bound_from_both_sides(tmp_path: Path) -> None:
    assert _code(tmp_path, extract_start="2026-11-03") == "EXTRACT_RANGE_SHORT"  # a day late
    assert _code(tmp_path, extract_start=LO) is None  # exactly the span's first day
    assert _code(tmp_path, extract_start="2026-11-01") is None


def test_the_end_bound_of_a_closed_span_from_both_sides(tmp_path: Path) -> None:
    """Looked at after the span: the extract must reach the UTC day after its last ET day."""
    assert _code(tmp_path, extract_end="2026-11-08") == "EXTRACT_RANGE_SHORT"  # a day short
    assert _code(tmp_path, extract_end=EX_END) is None  # exactly HI + 1
    assert _code(tmp_path, extract_end="2026-11-20") is None


def test_the_end_bound_during_the_span_is_the_look_day(tmp_path: Path) -> None:
    at = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    assert _code(tmp_path, at=at, extract_end="2026-11-04") == "EXTRACT_RANGE_SHORT"
    assert _code(tmp_path, at=at, extract_end="2026-11-05") is None


def test_the_end_bound_of_an_open_span_is_the_look_day(tmp_path: Path) -> None:
    charge = _charge()
    charge["reason_detail"]["clock_end"] = None
    charge["bar"]["span"]["end"] = None
    assert _code(tmp_path, charge=charge, extract_end="2026-11-19") == "EXTRACT_RANGE_SHORT"
    assert _code(tmp_path, charge=charge, extract_end="2026-11-20") is None


def test_a_missing_extract_refuses_before_the_look(tmp_path: Path) -> None:
    bounds = lr.look_bounds([_charge()], FP, "forward", domain="crypto")
    with pytest.raises(lr.LookRefused) as exc:
        lr.look_source(bounds, None, tmp_path / "absent.csv.gz", at=LOOK_AT)
    assert exc.value.code == "EXTRACT_UNREADABLE"
    two = tmp_path / "two.csv.gz"
    with gzip.open(two, "wt", encoding="utf-8") as fh:
        fh.write('S,{"grid_s": 300}\nS,{"grid_s": 300}\n')
    with pytest.raises(lr.LookRefused) as exc:
        lr.look_source(bounds, None, two, at=LOOK_AT)
    assert exc.value.code == "EXTRACT_UNREADABLE"


def test_the_driver_writes_its_range(tmp_path: Path) -> None:
    from sibyl.research import hunt_crypto_forward as hcf

    stats = hcf.extract_stats(_extract(tmp_path))
    assert (stats["extract_start"], stats["extract_end"], stats["grid_s"]) == (LO, EX_END, 300)


def test_the_ledger_read_is_one_domains_rows() -> None:
    assert "domain = 'crypto'" in lr.ledger_sql("crypto")
    assert lr.ledger_sql("weather") == lr.LEDGER_SQL and "domain = 'weather'" in lr.LEDGER_SQL
    with pytest.raises(lr.LookRefused):
        lr.ledger_sql("nfl")
    gmk = Gmk([_charge()])
    with pytest.raises(lr.LookRefused) as exc:  # the weather read does not see a crypto charge
        lr.read_look_rows(FP, "forward", runner=gmk, now=lambda: LOOK_AT)
    assert exc.value.code == "NO_CHARGE"


def test_a_crypto_charge_with_no_partition_refuses_before_any_data(tmp_path: Path) -> None:
    gmk = Gmk([_charge(partition=None)])
    with pytest.raises(lr.LookRefused) as exc:
        _read(tmp_path, gmk, crypto_quotes=tmp_path / "unread.csv.gz")
    assert exc.value.code == "NO_CLUSTER_PARTITION" and len(gmk.calls) == 1


# ---- the extract's command and the charge record ----------------------------------------
def test_the_crypto_extract_is_one_read_only_ssh_command_on_the_crypto_root() -> None:
    argv = cx.remote_argv("2026-11-02", "2026-11-09", 300, "gmk")
    assert argv[:4] == ["ssh", "-o", "BatchMode=yes", "gmk"] and len(argv) == 5
    remote = shlex.split(argv[4])
    assert remote[6:] == [
        cx.REMOTE_ROOT,
        "2026-11-02",
        "2026-11-09",
        "300",
        "KXBTC,KXETH",
        cx.DETERMINATIONS_FILE,
    ]
    assert cx.REMOTE_ROOT.endswith("data/crypto_forward/kalshi_book")
    blob = remote[5].split("b64decode('")[1].split("')")[0]
    assert zlib.decompress(base64.b64decode(blob)).decode() == cx.remote_program()
    for verb in ("write_table", "unlink", "rename", "mkdir", "subprocess", "requests"):
        assert verb not in cx.DRIVER
    # the one open is the completion log's, read-only
    assert re.findall(r"open\([^)]*\)", cx.DRIVER) == ['open(_det_path, encoding="utf-8")']
    assert cx.remote_argv("2026-11-02", "2026-11-02", 300, None)[0] == "nice"  # --local


def _card(**over: Any) -> dict[str, Any]:
    return {"crypto_quotes_source": {**SRC, **over}}


def test_the_charge_records_the_crypto_source_and_a_forward_card_must_declare_it() -> None:
    got = hunt._source_detail("crypto", _card(), "forward")
    assert got == {"crypto_quotes_source": SRC,
                   "crypto_verdicts_source": {"sql": hunt.VERDICT_SQL_CRYPTO}}  # fmt: skip
    with pytest.raises(hunt.SpecRefused, match="declares no crypto_quotes_source"):
        hunt._source_detail("crypto", {}, "forward")
    assert hunt._source_detail("crypto", {}, "validate") == {}  # a validate reads the backfill
    for over in ({"kind": "v4_book_replay"}, {"cadence_s": 90}, {"cadence_s": 7200},
                 {"k_bands": -1}, {"k_bands": True}, {"anchor_public_lag_s": 600},
                 {"extract_sha256": "x"}, {"extract_file": ""}):  # fmt: skip
        with pytest.raises(hunt.SpecRefused):
            hunt._source_detail("crypto", _card(**over), "forward")
    assert hunt._source_detail("weather", {}, "forward")["wx_quotes_source"] == {
        "kind": hunt.QUOTE_SOURCE_LEDGER}  # fmt: skip


# ---- run_spec --forward-look dispatches a crypto charge ---------------------------------
def _run_spec() -> Any:
    return _load("hunt_run_spec", "run_spec.py")


def _dispatch(
    tmp: Path, monkeypatch: pytest.MonkeyPatch, *extra: str, clock: Any = None
) -> tuple[int, Any, Any]:
    """``forward_look_main --dry-run`` for a crypto spec with the fake gmk and the REAL
    extract: the receipt, the rule and the readiness count are stubs (a crypto charge
    cannot be frozen before crypto TRAIN packets exist, step 5); the ledger read, the crypto
    source checks, the replay and hunt_crypto.build_view are not."""
    cli = _run_spec()
    files = tmp / "f"
    files.mkdir()
    spec = _spec()
    (files / "spec.json").write_text(json.dumps(spec))
    (files / "card.json").write_text(json.dumps({"season_id": "c1"}))
    receipt = hunt.FreezeReceipt("forward", "d" * 64, FP, 1, 0.0304, 60, [], [])
    seen: dict[str, Any] = {}
    monkeypatch.setattr(cli.hunt, "_utcnow", clock or (lambda: LOOK_AT))
    monkeypatch.setattr(cli.hunt, "python_minor_problem", lambda *a, **k: None)
    monkeypatch.setattr(cli, "load_rule", lambda ref, spec=None: lambda rows: [])
    monkeypatch.setattr(cli.hunt, "receipt_for", lambda *a, **k: receipt)

    def readiness(spec, card, rule, receipt, *, book, settled, db):  # noqa: ANN001
        seen["book"], seen["settled"] = book, settled
        return {"n": 60, "ready": False}

    monkeypatch.setattr(cli.hunt, "forward_readiness", readiness)
    gmk = Gmk([_charge()])
    argv = ["--forward-look", FP, "--spec", str(files / "spec.json"), "--card",
            str(files / "card.json"), "--rule", "x:y", "--ledger", "gmk", "--ssh-host", "gmk-ts",
            "--dry-run", *extra]  # fmt: skip
    rc = cli.forward_look_main(argv, db_factory=lambda: object(), runner_factory=lambda a: gmk)
    return rc, seen, gmk


def test_run_spec_dry_runs_a_crypto_charge_through_the_crypto_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ex = _extract(tmp_path)
    rc, seen, gmk = _dispatch(tmp_path, monkeypatch, "--crypto-quotes", str(ex))
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["readiness"] == {"n": 60, "ready": False}, out
    assert out["read"]["kind"] == hunt.QUOTE_SOURCE_CRYPTO_REPLAY
    assert out["read"]["extract_file"] == ex.name
    book = seen["book"]
    assert len(book.decisions) == 7 and book.decisions[0].cluster == EVT
    assert seen["settled"] == {m["ticker"] for m in _markets() if m["event_ticker"] == EVP}
    # the ledger read is the crypto domain's, the data read the crypto verdict export
    assert [c[0] for c in gmk.calls] == [lr.LEDGER_QUERY, lr.LEDGER_QUERY,
                                         hunt.VERDICT_SQL_CRYPTO]  # fmt: skip
    assert all("domain = 'crypto'" in c[1] for c in gmk.calls[:2])


def test_run_spec_dry_run_refuses_a_short_extract_before_any_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The dry run refuses as the look would: readiness is never under-counted from a
    short extract."""
    short = _hdr(tmp_path, extract_end="2026-11-08")
    rc, seen, gmk = _dispatch(tmp_path, monkeypatch, "--crypto-quotes", str(short))
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["refused"].startswith("EXTRACT_RANGE_SHORT"), out
    assert seen == {} and [c[0] for c in gmk.calls] == [lr.LEDGER_QUERY]


def test_run_spec_refuses_a_crypto_charge_read_from_a_v4_extract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, seen, gmk = _dispatch(tmp_path, monkeypatch, "--wx-quotes-v4", str(tmp_path / "v.gz"))
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["refused"].startswith("QUOTE_SOURCE_MISMATCH"), out
    assert seen == {} and [c[0] for c in gmk.calls] == [lr.LEDGER_QUERY]  # no data read


# ---- the series (tau 2026-10-28): required, compared as a set, a duplicate refuses ------
def test_the_extracts_series_must_be_the_charges_as_a_set(tmp_path: Path) -> None:
    assert _code(tmp_path, series=["KXETH", "KXBTC"]) is None  # order never matters
    assert _code(tmp_path, series=["KXBTC"]) == "EXTRACT_SERIES_MISMATCH"
    assert _code(tmp_path, series=["KXBTC", "KXETH", "KXSOL"]) == "EXTRACT_SERIES_MISMATCH"
    assert _code(tmp_path, series=["KXBTC", "KXETH", "KXETH"]) == "EXTRACT_SERIES_MISMATCH"
    assert _code(tmp_path, series=None) == "EXTRACT_RANGE_UNKNOWN"  # absent: fail closed


@pytest.mark.parametrize("series", [None, [], ["KXBTC", "KXBTC"], ["kxbtc"], "KXBTC,KXETH"])
def test_a_charge_without_a_valid_series_refuses(tmp_path: Path, series: Any) -> None:
    src = {k: v for k, v in SRC.items() if k != "series"}
    if series is not None:
        src["series"] = series
    charge = _charge({**SOURCES, "crypto_quotes_source": src})
    assert _code(tmp_path, charge=charge) == "BAD_QUOTE_SOURCE"
    with pytest.raises(hunt.SpecRefused, match="series"):
        hunt._source_detail("crypto", {"crypto_quotes_source": src}, "forward")


def test_the_card_records_its_series_sorted() -> None:
    got = hunt._source_detail("crypto", _card(series=["KXETH", "KXBTC"]), "forward")
    assert got["crypto_quotes_source"]["series"] == ["KXBTC", "KXETH"]


def test_an_extract_with_no_stats_line_refuses_before_the_look(tmp_path: Path) -> None:
    bare = tmp_path / "bare.csv.gz"
    with gzip.open(bare, "wt", encoding="utf-8") as fh:
        fh.write("G,KXBTC-26NOV0211-B80350,1793638800000000000,430000,480000,1\n")
    bounds = lr.look_bounds([_charge()], FP, "forward", domain="crypto")
    with pytest.raises(lr.LookRefused) as exc:
        lr.look_source(bounds, None, bare, at=LOOK_AT)
    assert exc.value.code == "EXTRACT_RANGE_UNKNOWN"


def test_the_driver_names_its_series(tmp_path: Path) -> None:
    from sibyl.research import hunt_crypto_forward as hcf

    assert hcf.extract_stats(_extract(tmp_path))["series"] == ["KXBTC", "KXETH"]


def test_a_recorder_price_finer_than_a_micro_dollar_refuses_never_rounds(tmp_path: Path) -> None:
    """book_replay.fixed refuses more than six decimals: the remote program exits non-zero,
    so write_extract leaves no extract and no look runs (the daily runner's ERROR)."""
    pq = pytest.importorskip("pyarrow.parquet")
    pa = pytest.importorskip("pyarrow")
    root = tmp_path / "root"
    _parquet(root, _markets())
    day = root / "2026-11-02"
    (path,) = list(day.glob("*.parquet"))
    rows = pq.read_table(path).to_pylist()
    snap = next(r for r in rows if r["type"] == "orderbook_snapshot")
    snap["levels"] = json.dumps({"yes": [["0.4250001", "5"]], "no": [["0.4800", "5"]]})
    pq.write_table(pa.Table.from_pylist(rows), path)
    proc = subprocess.run(
        [sys.executable, "-c", cx.remote_program(), str(root), LO, EX_END, "300", "KXBTC,KXETH",
         str(_completion(tmp_path))],
        capture_output=True, text=True, cwd=tmp_path,
    )  # fmt: skip
    assert proc.returncode != 0 and "more than 6 decimals" in proc.stderr
    out = tmp_path / "x.csv.gz"
    wx = sys.modules["hunt_wx20_book_extract"]
    argv = [
        sys.executable,
        "-c",
        cx.remote_program(),
        str(root),
        LO,
        EX_END,
        "300",
        "KXBTC",
        str(tmp_path / "complete.jsonl"),
    ]
    assert wx.write_extract(argv, out) == 1
    assert not out.exists() and not out.with_name(out.name + ".partial").exists()


# ---- tau (#2740 @ 65e4c3533): one clock, the extract's own instant, the anchor's time ------
def test_the_coverage_is_the_extracts_instant_not_its_folder_range(tmp_path: Path) -> None:
    """An old extract asked with a far --end names folders it could not have read: its
    extracted_at bounds what it covers (less the recorder's flush margin)."""
    span_end = datetime(2026, 11, 9, 5, 0, tzinfo=UTC)  # the end of ET day HI (EST)
    margin = timedelta(seconds=lr.RECORDER_FLUSH_MARGIN_S)
    ok = (span_end + margin).isoformat()
    short = (span_end + margin - timedelta(seconds=1)).isoformat()
    assert _code(tmp_path, extract_end="2026-12-31", extracted_at=ok) is None
    assert _code(tmp_path, extract_end="2026-12-31", extracted_at=short) == "EXTRACT_RANGE_SHORT"
    assert _code(tmp_path, extracted_at=None) == "EXTRACT_RANGE_UNKNOWN"
    assert _code(tmp_path, extracted_at="yesterday") == "EXTRACT_RANGE_UNKNOWN"


def test_during_the_span_the_extract_must_be_at_most_an_hour_behind_the_look(tmp_path) -> None:
    at = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    margin = timedelta(seconds=lr.RECORDER_FLUSH_MARGIN_S)
    edge = at - timedelta(seconds=lr.EXTRACT_MAX_AGE_S) + margin
    assert _code(tmp_path, at=at, extract_end="2026-11-05", extracted_at=edge.isoformat()) is None
    late = (edge - timedelta(seconds=1)).isoformat()
    assert (
        _code(tmp_path, at=at, extract_end="2026-11-05", extracted_at=late) == "EXTRACT_RANGE_SHORT"
    )


@pytest.mark.parametrize(
    ("over", "unverified"),
    [({}, False), ({"determinations_read": None}, True),
     ({"determinations_with_settlement": 0}, True), ({"determinations_read": "3"}, True)],
)  # fmt: skip
def test_no_crypto_look_without_the_priors_real_settlement_time(tmp_path, over, unverified) -> None:
    """ANCHOR_PUBLIC_UNVERIFIED: an extract that read no completion log, or a log recording no
    settlement_ts (the capture before #2704's add-on), refuses before the look."""
    assert (_code(tmp_path, **over) == "ANCHOR_PUBLIC_UNVERIFIED") is unverified


def test_the_driver_reads_the_completion_log_tail_only_and_never_its_verdict(tmp_path) -> None:
    from sibyl.research import hunt_crypto_forward as hcf

    ex = hcf.read_extract(_extract(tmp_path))
    assert ex.stats["determinations_read"] == 1  # the torn LAST line ignored, not counted
    assert ex.stats["determinations_unreadable"] == 0
    assert ex.stats["determinations_with_settlement"] == 1
    (rec,) = ex.settlement.values()
    assert set(rec) == {"settlement_ts", "yes_ticker"} and rec["yes_ticker"] == f"{EVP}-B80350"
    assert set(rec["settlement_ts"].values()) == {PRIOR_SETTLED}  # verbatim
    torn = tmp_path / "torn.jsonl"
    good = (tmp_path / "complete.jsonl").read_text().splitlines()[0]
    torn.write_text("{bad\n" + good + "\n")
    (tmp_path / "root").rename(tmp_path / "root0")
    stats = hcf.read_extract(_extract(tmp_path, torn)).stats
    assert stats["determinations_unreadable"] == 1  # a damaged line that is not the last


def test_the_driver_emits_d_lines_only_for_forward_events_in_its_range(tmp_path) -> None:
    """tau 10-29 (minor): a D line (with its yes_ticker) only for an event whose ET date is
    in the extract's range (the UTC folders [start, end] reach back to start's previous ET
    day) and on or after the split's forward_start; every other is dropped and counted."""
    from sibyl.research import hunt_crypto_forward as hcf

    def rec(ev: str) -> dict[str, Any]:
        return {"event": ev, "verdict": "one_yes", "settlement_ts": {f"{ev}-B1": PRIOR_SETTLED},
                "yes_ticker": f"{ev}-B1"}  # fmt: skip

    keep_edge = "KXBTC-26NOV0123"  # 11-01 ET: start's previous day, inside the 11-02 folder
    drop = ["KXBTC-26OCT1912",  # holdout-dated (the split's holdout_end)
            "KXBTC-26OCT3110",  # forward, before the range
            "KXBTC-26NOV1012",  # forward, after the range
            "KXBTC-NODATE"]  # an unparseable ticker date  # fmt: skip
    path = _completion(tmp_path)
    head = path.read_text().split("\n")[0]
    extra = "".join(json.dumps(rec(ev)) + "\n" for ev in [keep_edge, *drop])
    path.write_text(head + "\n" + extra)
    ex = hcf.read_extract(_extract(tmp_path, path))
    lines = gzip.open(tmp_path / "crypto.csv.gz", "rt").read().splitlines()
    events = sorted(json.loads(ln[2:])["event"] for ln in lines if ln.startswith("D,"))
    assert events == sorted([EVP, keep_edge])
    assert ex.stats["determinations_out_of_range"] == len(drop)
    assert ex.stats["determinations_with_settlement"] == 2
    assert ex.stats["determinations_read"] == 2 + len(drop)


def test_the_driver_itself_drops_a_holdout_dated_event_on_a_range_main_refuses(tmp_path) -> None:
    """The program run directly (main's forward_range_problem bypassed) on [10-20, 10-21]:
    its range reaches back to 10-19 ET, but the baked-in forward_start still drops a
    holdout-dated event; the forward one is kept."""
    root = tmp_path / "root"
    root.mkdir()
    ev_hold, ev_fwd = "KXBTC-26OCT1923", "KXBTC-26OCT2010"
    path = tmp_path / "complete.jsonl"
    path.write_text("".join(
        json.dumps({"event": ev, "settlement_ts": {f"{ev}-B1": PRIOR_SETTLED},
                    "yes_ticker": f"{ev}-B1"}) + "\n" for ev in (ev_hold, ev_fwd)))  # fmt: skip
    proc = subprocess.run(
        [sys.executable, "-c", cx.remote_program(), str(root), "2026-10-20", "2026-10-21", "300",
         "KXBTC,KXETH", str(path)], capture_output=True, text=True, check=True, cwd=tmp_path,
    )  # fmt: skip
    lines = proc.stdout.splitlines()
    assert [json.loads(ln[2:])["event"] for ln in lines if ln.startswith("D,")] == [ev_fwd]
    (stats,) = [json.loads(ln[2:]) for ln in lines if ln.startswith("S,")]
    assert stats["determinations_out_of_range"] == 1


def test_the_driver_reads_no_log_when_there_is_none(tmp_path: Path) -> None:
    from sibyl.research import hunt_crypto_forward as hcf

    stats = hcf.read_extract(_extract(tmp_path, tmp_path / "absent.jsonl")).stats
    assert stats["determinations_read"] is None and lr.anchor_public_problem(stats)


def test_the_completion_log_path_is_the_captures_own() -> None:
    cap = _load("crypto_capture_determinations", "../crypto_capture_determinations.py")
    assert cx.DETERMINATIONS_FILE == str(cap.DEFAULT_COMPLETE_LOG)


def test_one_look_instant_even_when_the_clock_crosses_midnight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """run_spec reads the clock ONCE: an extract that covers the instant of the first read
    but not of a second, one minute later across 00:00Z, must not refuse inside the look."""
    first = datetime(2026, 11, 5, 23, 59, 30, tzinfo=UTC)
    second = datetime(2026, 11, 6, 0, 0, 30, tzinfo=UTC)
    margin = timedelta(seconds=lr.RECORDER_FLUSH_MARGIN_S)
    taken = first - timedelta(seconds=lr.EXTRACT_MAX_AGE_S) + margin + timedelta(seconds=15)
    ex = _hdr(tmp_path, extract_end="2026-11-05", extracted_at=taken.isoformat())
    bounds = lr.look_bounds([_charge()], FP, "forward", domain="crypto")
    lr.look_source(bounds, None, ex, at=first)  # covers the first instant
    with pytest.raises(lr.LookRefused):
        lr.look_source(bounds, None, ex, at=second)  # a second read would refuse
    ticks = iter([first, second, second, second])
    rc, seen, gmk = _dispatch(tmp_path, monkeypatch, "--crypto-quotes", str(ex),
                              clock=lambda: next(ticks))  # fmt: skip
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out  # the pre-check and the read used the one instant
    (verdict_call,) = [c for c in gmk.calls if c[0] == hunt.VERDICT_SQL_CRYPTO]
    assert verdict_call[2]["as_of"] == first.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_the_looks_view_drops_an_event_whose_priors_settlement_is_unknown(tmp_path: Path) -> None:
    """The gate passes (the log records settlement_ts for SOME event), but not for this
    event's prior: look_view builds with require_settlement_ts, so the dependent event is
    dropped, never kept on the fixed rule alone."""
    evt = [m["ticker"] for m in _markets() if m["event_ticker"] == EVT]
    log = _completion(tmp_path, event=EVT, settlement_ts=dict.fromkeys(evt, PRIOR_SETTLED),
                      yes_ticker=None, yes_settlement_ts=None)  # fmt: skip
    rows = _read(tmp_path, Gmk([_charge()]), crypto_quotes=_extract(tmp_path, log))
    view = lr.look_view(_spec(), rows, outcomes=False)
    assert not view.book.decisions
    assert view.census["dropped_event:anchor_settlement_unknown"] == 1


# ---- tau (#2740 @ a7388bf44): the last fold ------------------------------------------------
@pytest.mark.parametrize("dup", ["M", "D"])
def test_a_conflicting_duplicate_refuses_before_the_look(tmp_path: Path, dup: str) -> None:
    """The whole extract is parsed in the free pre-look check: two different venue objects
    for one ticker, or two settlement records for one event, never reach the look."""
    ex = _hdr(tmp_path)
    with gzip.open(ex, "rt", encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    if dup == "M":
        lines += ['M,{"ticker": "KXBTC-X-B1", "floor_strike": "1"}',
                  'M,{"ticker": "KXBTC-X-B1", "floor_strike": "2"}']  # fmt: skip
    else:
        lines += ['D,{"event": "KXBTC-X", "settlement_ts": {}, "yes_ticker": null}',
                  'D,{"event": "KXBTC-X", "settlement_ts": {"a": null}, "yes_ticker": null}']  # fmt: skip
    with gzip.open(ex, "wt", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    gmk = Gmk([_charge()])
    with pytest.raises(lr.LookRefused) as exc:
        lr.read_look_rows(FP, "forward", runner=gmk, now=lambda: LOOK_AT, domain="crypto",
                          crypto_quotes=ex)  # fmt: skip
    assert exc.value.code == "EXTRACT_UNREADABLE"
    assert [c[0] for c in gmk.calls] == [lr.LEDGER_QUERY]  # no data read


def test_a_complete_invalid_last_line_is_counted_a_torn_one_is_not(tmp_path: Path) -> None:
    from sibyl.research import hunt_crypto_forward as hcf

    good = (_completion(tmp_path)).read_text().splitlines()[0]
    complete = tmp_path / "complete_bad.jsonl"
    complete.write_text(good + "\n" + "{not json\n")  # newline-terminated: damage
    stats = hcf.read_extract(_extract(tmp_path, complete)).stats
    assert (stats["determinations_read"], stats["determinations_unreadable"]) == (1, 1)
    torn = tmp_path / "torn_tail.jsonl"
    torn.write_text(good + "\n" + '{"event": "KXBTC-26NOV0212", "ver')  # no newline: torn
    (tmp_path / "root").rename(tmp_path / "root1")
    stats = hcf.read_extract(_extract(tmp_path, torn)).stats
    assert (stats["determinations_read"], stats["determinations_unreadable"]) == (1, 0)
