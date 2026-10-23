"""The v4 venue-determination capture (0c wx20, ruling B): ticker parse, eligibility, the
parquet plan, idempotency, pacing, the cap and the breaker. No network and no DB: the venue
is a fake client and the table is a fake handle behind the REAL ``DeterminationStore``."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from sibyl.research.weather_v4.stations import BY_SERIES, STATIONS

_REPO = Path(__file__).resolve().parents[4]
_SNAPSHOT = _REPO / "src" / "sibyl" / "domains" / "weather" / "venue_rules_snapshot.json"


class _Lazy:
    """The module under test, imported on first use, so a missing module FAILS each test
    (rc 1) instead of erroring the collection."""

    def __getattr__(self, name: str) -> object:
        import importlib

        return getattr(importlib.import_module("sibyl.research.weather_v4.determinations"), name)


det = _Lazy()

NOW = datetime(2026, 10, 23, 12, 0, tzinfo=UTC)  # 08:00 EDT: every station is on 10-23


# --------------------------------------------------------------------------- fakes


class _Resp:
    def __init__(self, status: int, body: object = None) -> None:
        self.status_code = status
        self._body = body

    def json(self) -> object:
        return self._body


def _final_body(ticker: str) -> dict:
    return {
        "market": {
            "ticker": ticker,
            "result": "no",
            "status": "finalized",
            "expiration_value": "75.00",
            "rules_primary": "If the maximum temperature recorded at X (CLIXXX) ...",
        }
    }


class FakeVenue:
    """A client factory: ``script`` maps a ticker to the statuses its successive GETs get;
    anything unscripted answers 200 finalized. Records every GET with the fake clock."""

    def __init__(self, clock: FakeClock, script: dict[str, list[int]] | None = None) -> None:
        self.clock = clock
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.gets: list[tuple[float, str]] = []

    def __call__(self, timeout_s: float) -> FakeVenue:
        return self

    def __enter__(self) -> FakeVenue:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def get(self, url: str) -> _Resp:
        self.gets.append((self.clock.t, url))
        ticker = url.rsplit("/", 1)[1]
        queue = self.script.get(ticker)
        status = queue.pop(0) if queue else 200
        return _Resp(status, _final_body(ticker) if status == 200 else None)


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


class FakeDb:
    """The two statements the capture touches: the store's INSERT (positional, the column
    order of ``determination_store._INSERT``) and ``finalized_capture_timing``'s read."""

    def __init__(self) -> None:
        self.rows: list[tuple] = []
        self.sql: list[str] = []

    def execute(self, query: str, params: tuple | None = None) -> None:
        self.sql.append(query)
        assert "INSERT INTO weather_research_determination (" in query
        assert params is not None
        self.rows.append(params)

    def fetch_all_dicts(self, query: str, params: tuple | None = None) -> list[dict]:
        self.sql.append(query)
        assert "FROM weather_research_determination d" in query
        assert params is not None
        keys, domain = params
        out: dict[str, dict] = {}
        for p in self.rows:
            (_id, _vt, result, status, _ev, fetched_at, _hs, error, _url, _v, req, dom, att) = p[
                :13
            ]
            if req not in keys or dom != domain:
                continue
            row = out.setdefault(req, {"ticker": req, "first_finalized_at": None,
                                       "last_capture_at": fetched_at})  # fmt: skip
            row["last_capture_at"] = max(row["last_capture_at"], fetched_at)
            usable_final = (
                error is None
                and att == "confirmed"
                and bool(result)
                and (status or "").lower() == "finalized"
            )
            if usable_final and (
                row["first_finalized_at"] is None or fetched_at < row["first_finalized_at"]
            ):
                row["first_finalized_at"] = fetched_at
        return [r for r in out.values() if r["first_finalized_at"] is not None]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    c = FakeClock()
    monkeypatch.setattr("sibyl.reality.kalshi_determination.time.sleep", c.sleep)
    return c


def _capture(tickers, *, venue, db, **kw):
    from sibyl.reality.determination_store import DeterminationStore

    kw.setdefault("cap", det.DEFAULT_CAP)
    kw.setdefault("throttle_s", det.MIN_THROTTLE_S)
    kw.setdefault("max_consecutive_failures", det.DEFAULT_MAX_CONSECUTIVE_FAILURES)
    store = DeterminationStore(db, table=det.RESEARCH_TABLE)
    return det.capture(list(tickers), store=store, client_factory=venue, **kw)


# ------------------------------------------- (r) ruling B: the research table, only (#2676)


def test_the_research_table_constant():
    assert det.RESEARCH_TABLE == "weather_research_determination"


def test_a_capture_names_only_the_research_table(clock):
    """The final lookup, then the capture: every statement the run issues reads or writes
    ``weather_research_determination`` and none names ``venue_determination``."""
    db = FakeDb()
    tickers = _tickers(4)
    final = det.final_tickers(tickers, db=db)
    assert final == set()
    res = _capture(tickers, venue=FakeVenue(clock), db=db)
    assert res.summary.n_recorded == 4
    assert len(db.sql) == 1 + 4
    assert not [q for q in db.sql if "venue_determination" in q]
    assert all("weather_research_determination" in q for q in db.sql)
    # idempotency is judged against the research table: the second lookup sees the four
    assert det.final_tickers(tickers, db=db) == set(tickers)


def test_a_capture_refuses_a_store_on_the_venue_table(clock):
    from sibyl.reality.determination_store import DeterminationStore

    class _Untouchable:
        def execute(self, query, params=None):
            raise AssertionError("nothing may be written")

        def fetch_all_dicts(self, query, params=None):
            raise AssertionError("nothing may be read")

    venue = FakeVenue(clock)
    with pytest.raises(ValueError, match="weather_research_determination"):
        det.capture(_tickers(1), store=DeterminationStore(_Untouchable()), client_factory=venue)
    assert venue.gets == []


# ------------------------------------------------------- (a) ADR-031 reality contact


def test_each_series_station_is_the_station_the_venue_rules_name():
    """The station the capture files a series under is the one the venue's own rules text
    names (``(CLIxxx)`` -> ``Kxxx``), parsed from the captured snapshot, for all 20."""
    snap = json.loads(_SNAPSHOT.read_text())
    seen = 0
    for station in STATIONS:
        rules = snap["series"][station.series]["rules_primary"]
        codes = re.findall(r"\((CLI[A-Z]{3})\)", rules)
        assert len(codes) == 1, (station.series, rules)
        assert "K" + codes[0][3:] == det.station_for(station.series).icao, station.series
        seen += 1
    assert seen == 20


# --------------------------------------------------------- (b) T-prefix round trip


@pytest.mark.parametrize(
    ("ticker", "series", "day"),
    [
        ("KXHIGHTATL-26OCT22-T75", "KXHIGHTATL", date(2026, 10, 22)),
        ("KXHIGHTNOLA-26OCT22-B74.5", "KXHIGHTNOLA", date(2026, 10, 22)),
        ("KXHIGHTSATX-26OCT07-T60", "KXHIGHTSATX", date(2026, 10, 7)),
        ("KXHIGHNY-26OCT22-B75.5", "KXHIGHNY", date(2026, 10, 22)),
        ("KXHIGHCHI-26JAN05-T-3", "KXHIGHCHI", date(2026, 1, 5)),
    ],
)
def test_ticker_parse_keeps_the_t_prefixed_series(ticker, series, day):
    parsed = det.parse_ticker(ticker)
    assert parsed is not None
    assert (parsed[0].series, parsed[1]) == (series, day)


def test_every_series_round_trips_through_the_parse():
    for station in STATIONS:
        for leg in ("T75", "B74.5"):
            parsed = det.parse_ticker(f"{station.series}-26OCT22-{leg}")
            assert parsed is not None, station.series
            assert parsed[0] is BY_SERIES[station.series]


@pytest.mark.parametrize(
    "ticker",
    [
        "KXHIGHTEWR-26OCT22-T75",  # a real venue series, not one of the 20
        "KXLOWTATL-26OCT22-T50",
        "KXHIGHTATL-26OCT22",
        "KXHIGHTATL-26XYZ22-T75",
        "KXHIGHTATL-26FEB30-T75",  # not a date
        "kxhightatl-26oct22-t75",  # the venue's tickers are upper case; no case folding
        "",
    ],
)
def test_ticker_parse_refuses_anything_else(ticker):
    assert det.parse_ticker(ticker) is None


def test_known_gap_normalize_city_drops_tatl_and_the_capture_does_not_route_through_it():
    """KNOWN, OUT OF SCOPE: the weather parser reads ``KXHIGHTATL-…`` as city ``TATL``, and
    ``normalize_city('TATL')`` is None, so any path through ``normalize_city`` drops the
    T-prefixed series. The capture deliberately parses tickers itself against
    ``stations.py`` and never calls it (the import allowlist test pins that)."""
    from sibyl.domains.weather.city_codes import normalize_city

    assert normalize_city("TATL") is None
    assert det.parse_ticker("KXHIGHTATL-26OCT22-T75") is not None


# ---------------------------------------------------------------- (f) series set


def test_series_set_is_the_twenty_stations():
    assert det.SERIES == frozenset(s.series for s in STATIONS)
    assert len(det.SERIES) == 20


# ------------------------------------------------------------------- eligibility


def test_eligible_window_is_since_inclusive_and_before_the_station_local_today():
    ny, chi = BY_SERIES["KXHIGHNY"], BY_SERIES["KXHIGHCHI"]
    since = date(2026, 10, 20)
    assert det.is_eligible(ny, date(2026, 10, 20), since=since, now=NOW)
    assert not det.is_eligible(ny, date(2026, 10, 19), since=since, now=NOW)
    assert det.is_eligible(ny, date(2026, 10, 22), since=since, now=NOW)
    assert not det.is_eligible(ny, date(2026, 10, 23), since=since, now=NOW)  # today
    # 04:30Z on 10-23 is 00:30 EDT (10-23) in New York but 23:30 CDT (10-22) in Chicago:
    # 10-22 is past for New York and still today for Chicago.
    edge = datetime(2026, 10, 23, 4, 30, tzinfo=UTC)
    assert det.is_eligible(ny, date(2026, 10, 22), since=since, now=edge)
    assert not det.is_eligible(chi, date(2026, 10, 22), since=since, now=edge)


def test_day_has_ended_matches_the_wall_clock_local_day_on_every_station_hourly():
    """The instant-boundary form equals ``day < now's wall-clock local day`` for all 20 zones,
    hourly across both 2026 DST transitions. No US zone shifts at midnight, so local midnight
    always exists and the two forms cannot disagree."""
    days = [date(2026, 3, 7), date(2026, 3, 8), date(2026, 3, 9),
            date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2)]  # fmt: skip
    checked = 0
    for station in STATIONS:
        zone = ZoneInfo(station.tz)
        for d in days:
            base = datetime(d.year, d.month, d.day, tzinfo=UTC) - timedelta(days=1)
            for h in range(96):
                now = base + timedelta(hours=h)
                expected = d < now.astimezone(zone).date()  # the oracle: the old narrowing form
                assert det.day_has_ended(station, d, now=now) is expected, (station, d, now)
                checked += 1
    assert checked == 20 * len(days) * 96


def test_day_has_ended_refuses_a_naive_now():
    with pytest.raises(ValueError):
        det.day_has_ended(BY_SERIES["KXHIGHNY"], date(2026, 10, 22), now=datetime(2026, 10, 23))


def test_eligible_refuses_a_naive_now():
    with pytest.raises(ValueError):
        det.is_eligible(
            BY_SERIES["KXHIGHNY"], date(2026, 10, 22), since=date(2026, 10, 1),
            now=datetime(2026, 10, 23, 12),
        )  # fmt: skip


# ------------------------------------------------------------- (g) parquet reader


def _write(root: Path, day: str, name: str, tickers: list[str | None]) -> None:
    d = root / day
    d.mkdir(parents=True, exist_ok=True)
    table = pa.table({"ticker": pa.array(tickers, pa.string()), "kind": ["x"] * len(tickers)})
    pq.write_table(table, d / name)


def test_parquet_reader_builds_the_plan_and_counts_the_unparsed(tmp_path):
    _write(
        tmp_path,
        "2026-10-21",
        "000000_1_0.parquet",
        ["KXHIGHNY-26OCT21-T75", "KXHIGHTATL-26OCT21-B74.5", None, "KXHIGHNY-26OCT21-T75"],
    )
    _write(tmp_path, "2026-10-22", "000000_1_1.parquet",
           ["KXHIGHTNOLA-26OCT22-T80", "KXBTCD-26OCT22-T100000", "KXHIGHTEWR-26OCT22-T70",
            "KXHIGHNY-26OCT23-T70"])  # fmt: skip
    _write(tmp_path, "2026-09-01", "000000_1_2.parquet", ["KXHIGHNY-26SEP01-T80"])
    (tmp_path / "2026-10-22" / ".000000_1_3.parquet.tmp").write_bytes(b"not parquet")

    scan = det.read_tickers(tmp_path, since=date(2026, 10, 21))
    assert scan.tickers == frozenset(
        {"KXHIGHNY-26OCT21-T75", "KXHIGHTATL-26OCT21-B74.5", "KXHIGHTNOLA-26OCT22-T80",
         "KXHIGHNY-26OCT23-T70"}
    )  # fmt: skip
    assert scan.n_unparsed == 2  # the KXBTCD leg and the 21st venue series
    assert scan.n_files == 2  # 09-01 is pruned by its folder date; the .tmp is not a file

    plan = det.build_plan(scan.tickers, since=date(2026, 10, 21), now=NOW, final=set())
    assert plan.to_ask == ("KXHIGHNY-26OCT21-T75", "KXHIGHTATL-26OCT21-B74.5",
                           "KXHIGHTNOLA-26OCT22-T80")  # fmt: skip
    assert plan.n_not_yet_past == 1


def test_build_plan_skips_final_tickers_unless_their_series_is_rechecked():
    tickers = {"KXHIGHNY-26OCT21-T75", "KXHIGHTATL-26OCT21-T75"}
    since = date(2026, 10, 1)
    plan = det.build_plan(tickers, since=since, now=NOW, final=set(tickers))
    assert plan.to_ask == ()
    assert plan.n_skipped_final == 2
    plan = det.build_plan(
        tickers, since=since, now=NOW, final=set(tickers), recheck_series=frozenset({"KXHIGHNY"})
    )
    assert plan.to_ask == ("KXHIGHNY-26OCT21-T75",)
    assert plan.n_skipped_final == 1
    assert plan.n_rechecked_final == 1


def test_recheck_of_an_unknown_series_is_refused():
    with pytest.raises(ValueError):
        det.build_plan(set(), since=date(2026, 10, 1), now=NOW, final=set(),
                       recheck_series=frozenset({"KXHIGHTEWR"}))  # fmt: skip


# ---------------------------------------------------------- (c) pacing and the cap


def _tickers(n: int) -> list[str]:
    return [f"KXHIGHNY-26OCT{d:02d}-T{t}" for d in range(7, 23) for t in range(70, 76)][:n]


def test_requests_are_at_least_the_floor_apart(clock):
    venue, db = FakeVenue(clock), FakeDb()
    res = _capture(_tickers(5), venue=venue, db=db)
    times = [t for t, _ in venue.gets]
    assert len(times) == 5
    # rounded: the fake clock sums floats, so 0.30 - 0.15 can land a ulp under 0.15
    gaps = [round(b - a, 9) for a, b in zip(times, times[1:], strict=False)]
    assert gaps and min(gaps) >= 0.15  # the brief's floor, a literal: the constant can't move it
    assert res.requests == 5
    assert res.summary.n_recorded == 5


def test_the_default_throttle_is_the_floor():
    assert det.MIN_THROTTLE_S == 0.15


def test_a_throttle_below_the_floor_is_refused(clock):
    with pytest.raises(ValueError):
        _capture(_tickers(1), venue=FakeVenue(clock), db=FakeDb(), throttle_s=0.149)


def test_a_429_backs_off_then_records_the_answer(clock):
    t = _tickers(1)[0]
    venue, db = FakeVenue(clock, {t: [429, 429, 200]}), FakeDb()
    res = _capture([t], venue=venue, db=db)
    times = [x for x, _ in venue.gets]
    assert len(times) == 3
    assert round(times[1] - times[0], 9) >= 0.15
    assert times[2] - times[1] > times[1] - times[0]  # exponential, not flat
    assert res.summary.n_usable == 1 and res.summary.n_recorded == 1
    assert not res.breaker_tripped


def test_the_breaker_stops_after_n_consecutive_failures(clock):
    tickers = _tickers(10)
    venue = FakeVenue(clock, {t: [503] * 4 for t in tickers})
    res = _capture(tickers, venue=venue, db=FakeDb(), max_consecutive_failures=3)
    assert res.breaker_tripped
    assert res.summary.n_attempted == 3  # each failure is still RECORDED
    assert res.requests == 3 * 4  # 1 + max_retries, per ticker, then it stopped


def test_a_success_resets_the_breaker(clock):
    tickers = _tickers(6)
    script = {t: [503] * 4 for i, t in enumerate(tickers) if i != 2}
    res = _capture(tickers, venue=FakeVenue(clock, script), db=FakeDb(),
                   max_consecutive_failures=3)  # fmt: skip
    # fail, fail, ok, fail, fail, fail -> trips on the 6th, not the 3rd
    assert res.breaker_tripped
    assert res.summary.n_attempted == 6


def test_a_404_answer_is_not_a_breaker_failure(clock):
    tickers = _tickers(4)
    script = {t: [404, 404] for t in tickers}  # live 404, then the archive 404
    res = _capture(tickers, venue=FakeVenue(clock, script), db=FakeDb(),
                   max_consecutive_failures=2)  # fmt: skip
    assert not res.breaker_tripped
    assert res.summary.n_attempted == 4 and res.requests == 8


def test_planned_over_the_cap_refuses_with_zero_requests(clock):
    venue = FakeVenue(clock)
    res = _capture(_tickers(4), venue=venue, db=FakeDb(), cap=3)
    assert res.refused
    assert venue.gets == []
    assert res.requests == 0


def test_planned_at_the_cap_runs(clock):
    venue = FakeVenue(clock)
    res = _capture(_tickers(3), venue=venue, db=FakeDb(), cap=3)
    assert not res.refused
    assert len(venue.gets) == 3


def test_actual_requests_stop_at_the_cap(clock):
    tickers = _tickers(3)
    venue = FakeVenue(clock, {tickers[0]: [429, 200]})  # one retry spends a request
    res = _capture(tickers, venue=venue, db=FakeDb(), cap=3)
    assert res.cap_reached
    assert res.summary.n_attempted == 2
    assert len(venue.gets) == 3


# --------------------------------------------------------------- (d) idempotency


def test_a_second_run_asks_nothing_final_and_writes_nothing(clock):
    db = FakeDb()
    tickers = set(_tickers(6))
    since = date(2026, 10, 1)

    final = det.final_tickers(tickers, db=db)
    assert final == set()
    plan = det.build_plan(tickers, since=since, now=NOW, final=final)
    first = FakeVenue(clock)
    _capture(plan.to_ask, venue=first, db=db)
    assert len(first.gets) == 6 and len(db.rows) == 6

    final = det.final_tickers(tickers, db=db)
    assert final == tickers
    plan = det.build_plan(tickers, since=since, now=NOW, final=final)
    second = FakeVenue(clock)
    res = _capture(plan.to_ask, venue=second, db=db)
    assert plan.to_ask == ()
    assert second.gets == []
    assert len(db.rows) == 6
    assert res.summary.n_recorded == 0


def test_a_non_final_answer_is_asked_again():
    """`determined` is not final (``_FINALIZED_SQL``): the next run asks again."""
    from datetime import timedelta

    db = FakeDb()
    t = "KXHIGHNY-26OCT21-T75"
    when = NOW - timedelta(hours=1)
    db.rows.append(("id", t, "no", "determined", "75", when, 200, None, "u", "kalshi", t,
                    "weather", "confirmed", None, None))  # fmt: skip
    assert det.final_tickers({t}, db=db) == set()


def test_an_unreadable_final_lookup_is_none_not_empty():
    class Broken(FakeDb):
        def fetch_all_dicts(self, query, params=None):
            raise RuntimeError("db down")

    assert det.final_tickers({"KXHIGHNY-26OCT21-T75"}, db=Broken()) is None
