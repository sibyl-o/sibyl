"""The crypto determination capture (RECORDER_SCOPE G10): per settled KXBTC/KXETH hourly
event, ONE event-filtered ``GET /markets?event_ticker=…`` (paginated on ``cursor``, bounded),
transcribed into ``venue_determination`` (domain ``crypto``) by the existing decode and store.

FIXTURES. Every market object here is the venue's own bytes, from
``tests/unit/reality/fixtures/kxbtc_26aug2909.json`` (four markets of the SETTLED partition
KXBTC-26AUG2909, captured live 2026-09-20 from ``/markets/{ticker}``: the two tails, the one
YES bracket and its lower neighbour; the fixture's own ``_note`` says which fields were kept).
The LISTING envelope (``{"cursor": …, "markets": [...]}``, and a cursor present on a short
final page) is the shape of ``tests/fixtures/kalshi/venue_20261002T211721Z/
markets_open_kxhighny.json`` (a captured ``GET /markets?series_ticker=KXHIGHNY&status=open``).
A DERIVED variant (one field changed to build an anomaly) says so where it is built. No venue
call, no DB, no gmk.
"""

from __future__ import annotations

import copy
import itertools
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from sibyl.reality.determination_store import DeterminationStore
from sibyl.reality.kalshi_determination import (
    ATTACHMENT_CONFIRMED,
    ATTACHMENT_UNVERIFIABLE,
    determination_from_listing,
)
from sibyl.research import crypto_determinations as cd

_FIX = Path(__file__).resolve().parents[1] / "reality" / "fixtures"
_LIST_FIX = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "kalshi"
    / "venue_20261002T211721Z"
    / "markets_open_kxhighny.json"
)
EVENT = "KXBTC-26AUG2909"
#: The venue's ``close_time`` on every market of that event (the fixture's bytes).
CLOSE = datetime(2026, 8, 29, 13, 0, tzinfo=UTC)
NOW = CLOSE + timedelta(hours=1)


def _venue_markets() -> list[dict]:
    raw = json.loads((_FIX / "kxbtc_26aug2909.json").read_text())
    return [copy.deepcopy(v["market"]) for v in raw["markets"].values()]


def _zero_yes() -> list[dict]:
    """DERIVED: the venue partition with its one YES bracket flipped to ``no``."""
    ms = _venue_markets()
    for m in ms:
        if m["result"] == "yes":
            m["result"] = "no"
    return ms


def _two_yes() -> list[dict]:
    """DERIVED: the venue partition with a second bracket flipped to ``yes``."""
    ms = _venue_markets()
    next(m for m in ms if m["ticker"] == "KXBTC-26AUG2909-B77450")["result"] = "yes"
    return ms


class _Resp:
    def __init__(self, status_code: int, body: object = None) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> object:
        return self._body


class _Venue:
    """A fake HTTP client: ``pages[event]`` is the list of (status, body) it answers, in order;
    past the end it answers an empty final page. Records every URL."""

    def __init__(self, pages: dict[str, list[tuple[int, object]]] | None = None) -> None:
        self.pages = pages or {}
        self.urls: list[str] = []
        self.built = 0

    def __call__(self, timeout_s: float) -> _Venue:
        self.built += 1
        return self

    def __enter__(self) -> _Venue:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def get(self, url: str) -> _Resp:
        self.urls.append(url)
        event = parse_qs(urlsplit(url).query)["event_ticker"][0]
        queue = self.pages.setdefault(event, [])
        status, body = queue.pop(0) if queue else (200, {"cursor": "", "markets": []})
        return _Resp(status, body)


def _one_page(markets: list[dict]) -> list[tuple[int, object]]:
    return [(200, {"cursor": "", "markets": markets})]


_TMP: list[Path] = []
_SEQ = itertools.count()


@pytest.fixture(autouse=True)
def _log_dir(tmp_path):
    """Each ``_Db`` gets its own completion log under this test's ``tmp_path``."""
    _TMP[:] = [tmp_path]
    yield
    _TMP.clear()


class _Db:
    """An in-memory ``venue_determination``: INSERTs append; the two reads this capture makes
    (the event-prefix scan and ``finalized_capture_timing``) are answered from those rows with
    the store's own predicates (usable: no fetch_error, confirmed, non-empty result; final:
    lower(status) = 'finalized')."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.queries: list[str] = []
        #: The capture's OWN completion log (not a table): one per fake store.
        self.log = cd.CompletionLog(_TMP[0] / f"complete-{next(_SEQ)}.jsonl")
        #: ...and its anomaly log, written per event BEFORE the completion line.
        self.anomalies = cd.AnomalyLog(_TMP[0] / f"anomalies-{next(_SEQ)}.jsonl")

    def execute(self, query: str, params: tuple | None = None) -> None:
        assert "INSERT INTO venue_determination" in query
        assert params is not None
        (_id, vt, res, st, ev, at, hs, fe, url, venue, req, dom, att, sv, rp) = params
        self.rows.append(
            dict(venue_ticker=vt, venue_result=res, venue_status=st, fetched_at=at,
                 fetch_error=fe, requested_ticker=req, domain=dom, attachment=att,
                 venue_rules_primary=rp, source_url=url)
        )  # fmt: skip

    def _final(self, r: dict) -> bool:
        return (
            r["fetch_error"] is None
            and r["attachment"] == "confirmed"
            and bool(r["venue_result"])
            and (r["venue_status"] or "").lower() == "finalized"
        )

    def fetch_all_dicts(self, query: str, params: tuple | None = None) -> list[dict]:
        self.queries.append(query)
        assert params is not None
        if "LIKE ANY" in query:
            domain, patterns = params
            prefixes = [p[:-1] for p in patterns]
            assert all(p.endswith("%") for p in patterns)
            return [
                {"ticker": t}
                for t in sorted(
                    {
                        r["requested_ticker"]
                        for r in self.rows
                        if r["domain"] == domain
                        and any(r["requested_ticker"].startswith(p) for p in prefixes)
                    }
                )
            ]
        keys, domain = params
        out = []
        for t in keys:
            mine = [r for r in self.rows if r["requested_ticker"] == t and r["domain"] == domain]
            fin = [r["fetched_at"] for r in mine if self._final(r)]
            if fin:
                out.append(
                    {
                        "ticker": t,
                        "first_finalized_at": min(fin),
                        "last_capture_at": max(r["fetched_at"] for r in mine),
                    }
                )
        return out


def _capture(events, venue, db, **kw):
    kw.setdefault("sleep", lambda s: None)
    kw.setdefault("completions", db.log)
    kw.setdefault("anomaly_log", db.anomalies)
    return cd.capture(
        list(events),
        store=DeterminationStore(db),
        client_factory=venue,
        **kw,
    )


def _log_lines(db: _Db) -> list[str]:
    p = db.log.path
    return p.read_text().splitlines() if p.exists() else []


# ───────────────────────────────────────────────────────── the event calendar (ET hours)


class TestEventCalendar:
    def test_the_event_ticker_is_the_eastern_close_hour_of_the_venue_object(self):
        # KXBTC-26AUG2909 carries close_time 2026-08-29T13:00:00Z = 09:00 EDT (the fixture).
        assert cd.event_ticker("KXBTC", CLOSE) == EVENT
        assert {m["close_time"] for m in _venue_markets()} == {"2026-08-29T13:00:00Z"}

    @pytest.mark.parametrize(
        ("close_utc", "expected"),
        [
            # spring-forward 2026-03-08: 06:59Z = 01:59 EST, 07:00Z = 03:00 EDT (02:xx never exists)
            (datetime(2026, 3, 8, 6, 59, tzinfo=UTC), "KXBTC-26MAR0801"),
            (datetime(2026, 3, 8, 7, 0, tzinfo=UTC), "KXBTC-26MAR0803"),
            # fall-back 2026-11-01: 05:30Z = 01:30 EDT and 06:30Z = 01:30 EST share a wall hour
            (datetime(2026, 11, 1, 5, 30, tzinfo=UTC), "KXBTC-26NOV0101"),
            (datetime(2026, 11, 1, 6, 30, tzinfo=UTC), "KXBTC-26NOV0101"),
            (datetime(2026, 11, 1, 7, 0, tzinfo=UTC), "KXBTC-26NOV0102"),
            # the UTC day is already the next one; the ET day is not (month and year rollover)
            (datetime(2026, 8, 30, 3, 0, tzinfo=UTC), "KXBTC-26AUG2923"),
            (datetime(2027, 1, 1, 4, 0, tzinfo=UTC), "KXBTC-26DEC3123"),
            (datetime(2027, 1, 1, 5, 0, tzinfo=UTC), "KXBTC-27JAN0100"),
        ],
    )
    def test_the_event_ticker_day_and_hour_are_the_eastern_wall_clock(self, close_utc, expected):
        assert cd.event_ticker("KXBTC", close_utc) == expected

    def test_the_event_ticker_names_its_civil_day_basis(self):
        # scripts/check_civil_day_basis.py: the YYMONDD is a civil day, so it must come from
        # sibyl.civil (Basis.KALSHI_ET), not a bare date-only format spec on an ET datetime.
        import ast
        import importlib.util
        import sys

        root = Path(__file__).resolve().parents[3]
        spec = importlib.util.spec_from_file_location(
            "check_civil_day_basis", root / "scripts" / "check_civil_day_basis.py"
        )
        assert spec and spec.loader
        gate = importlib.util.module_from_spec(spec)
        sys.modules.setdefault(spec.name, gate)
        spec.loader.exec_module(gate)
        rel = "src/sibyl/research/crypto_determinations.py"
        src = (root / rel).read_text()
        v = gate._Visitor(rel, src.splitlines())
        v.visit(ast.parse(src))
        assert [(f.line, f.rule, f.snippet) for f in v.found] == []

    def test_plan_lists_each_closed_hour_once_and_none_inside_the_margin(self):
        now = datetime(2026, 10, 24, 22, 0, tzinfo=UTC)  # 18:00 EDT
        plan = cd.planned_events(
            ("KXBTC", "KXETH"), since=now - timedelta(hours=3), now=now,
            margin=timedelta(minutes=30),
        )  # fmt: skip
        assert plan == [
            "KXBTC-26OCT2415", "KXBTC-26OCT2416", "KXBTC-26OCT2417",
            "KXETH-26OCT2415", "KXETH-26OCT2416", "KXETH-26OCT2417",
        ]  # fmt: skip
        # 17:00 EDT closes at 21:00Z; inside the margin at 21:29Z, eligible at 21:30Z.
        assert "KXBTC-26OCT2417" not in cd.planned_events(
            ("KXBTC",), since=now - timedelta(hours=3),
            now=datetime(2026, 10, 24, 21, 29, tzinfo=UTC), margin=timedelta(minutes=30),
        )  # fmt: skip
        assert "KXBTC-26OCT2417" in cd.planned_events(
            ("KXBTC",), since=now - timedelta(hours=3),
            now=datetime(2026, 10, 24, 21, 30, tzinfo=UTC), margin=timedelta(minutes=30),
        )  # fmt: skip

    def test_the_repeated_fall_back_hour_is_one_event(self):
        # 2026-11-01: 05:00Z is 01:00 EDT and 06:00Z is 01:00 EST: one wall-clock ticker.
        plan = cd.planned_events(
            ("KXBTC",), since=datetime(2026, 11, 1, 4, 30, tzinfo=UTC),
            now=datetime(2026, 11, 1, 8, 0, tzinfo=UTC), margin=timedelta(minutes=30),
        )  # fmt: skip
        assert plan == ["KXBTC-26NOV0101", "KXBTC-26NOV0102"]

    def test_sol_is_off_by_default(self):
        assert cd.DEFAULT_SERIES == ("KXBTC", "KXETH")
        assert cd.series_for(include_sol=False) == ("KXBTC", "KXETH")
        assert cd.series_for(include_sol=True) == ("KXBTC", "KXETH", "KXSOL")


# ────────────────────────────────────────────────────── the allowlist: GET /markets only


class TestAllowlist:
    @pytest.mark.parametrize(
        "url",
        [
            "https://api.elections.kalshi.com/trade-api/v2/portfolio/orders",
            "https://api.elections.kalshi.com/trade-api/v2/portfolio/orders?event_ticker=X",
            "https://api.elections.kalshi.com/trade-api/v2/markets/KXBTC-26AUG2909-B77550",
            "https://api.elections.kalshi.com/trade-api/v2/markets/X/orderbook?limit=1",
            "https://api.elections.kalshi.com/trade-api/v2/historical/markets?event_ticker=X",
            "https://evil.example/trade-api/v2/markets?event_ticker=X",
            "http://api.elections.kalshi.com/trade-api/v2/markets?event_ticker=X",
            "https://api.elections.kalshi.com/trade-api/v2/markets?event_ticker=X&status=open&x=1",
            "https://api.elections.kalshi.com/trade-api/v2/markets?series_ticker=KXBTC",
            # a sub-path of the allowed path, carrying the allowed parameter
            "https://api.elections.kalshi.com/trade-api/v2/markets/X/orderbook?event_ticker=X",
            "https://api.elections.kalshi.com/trade-api/v2/marketsX?event_ticker=X",
            # the allowed path with allowed parameters but NOT event-filtered (a full listing)
            "https://api.elections.kalshi.com/trade-api/v2/markets?limit=200",
        ],
    )
    def test_every_other_url_is_refused_before_the_inner_client_sees_it(self, url):
        venue = _Venue()
        client = cd.GetOnlyClient(venue)
        with pytest.raises(cd.ForbiddenRequest):
            client.get(url)
        assert venue.urls == []

    def test_the_listing_url_passes(self):
        venue = _Venue()
        url = cd.list_url(EVENT, cursor="abc")
        cd.GetOnlyClient(venue).get(url)
        assert venue.urls == [url]
        q = parse_qs(urlsplit(url).query)
        assert q == {"event_ticker": [EVENT], "limit": [str(cd.PAGE_LIMIT)], "cursor": ["abc"]}

    def test_the_wrapper_exposes_get_and_nothing_that_writes(self):
        class _Full(_Venue):
            """An inner client that HAS every write verb, as httpx.Client does."""

            def post(self, *a, **k):
                raise AssertionError("post reached")

            def put(self, *a, **k):
                raise AssertionError("put reached")

            def patch(self, *a, **k):
                raise AssertionError("patch reached")

            def delete(self, *a, **k):
                raise AssertionError("delete reached")

            def request(self, *a, **k):
                raise AssertionError("request reached")

            def send(self, *a, **k):
                raise AssertionError("send reached")

            def stream(self, *a, **k):
                raise AssertionError("stream reached")

        client = cd.GetOnlyClient(_Full())
        for name in ("post", "put", "patch", "delete", "request", "send", "stream", "_inner",
                     "_guard"):  # fmt: skip
            assert not hasattr(client, name), name
        # the allowlist is a slot too (the TRAIN capture passes its historical one)
        assert type(client).__slots__ == ("__inner", "__guard")
        with client as entered:
            assert entered is client
            for name in ("post", "delete", "request"):
                assert not hasattr(entered, name), name

    def test_capture_sends_every_request_through_the_guard(self, monkeypatch):
        # Point the listing URL at an order path: the capture must refuse before the
        # inner client sees anything, so nothing but the allowlist is reachable from it.
        monkeypatch.setattr(
            cd, "MARKETS_URL", "https://api.elections.kalshi.com/trade-api/v2/portfolio/orders"
        )
        venue = _Venue()
        with pytest.raises(cd.ForbiddenRequest):
            _capture([EVENT], venue, _Db())
        assert venue.urls == []

    def test_the_page_bound_fits_the_largest_ladder_and_no_more(self):
        # KXETH lists 300 markets per event (the scope's ledger count): it must fit, with the
        # trailing empty page the venue's cursor asks for, and the bound stays small.
        assert cd.PAGE_LIMIT == 200
        assert cd.MAX_PAGES == 4
        assert (cd.MAX_PAGES - 1) * cd.PAGE_LIMIT >= 300

    def test_the_module_text_names_no_write_verb_and_no_order_path(self):
        src = Path(cd.__file__).read_text()
        for needle in (".post(", ".put(", ".patch(", ".delete(", ".request(", "/portfolio"):
            assert needle not in src, needle

    def test_capture_refuses_a_store_on_another_table(self):
        with pytest.raises(ValueError):
            cd.capture(
                [EVENT], store=DeterminationStore(_Db(), table="weather_research_determination"),
                client_factory=_Venue(), sleep=lambda s: None, completions=_Db().log,
                anomaly_log=_Db().anomalies,
            )  # fmt: skip


# ─────────────────────────────────────────────────────────────── pagination, bounded


class TestPagination:
    def test_follows_the_cursor_until_an_empty_page(self):
        ms = _venue_markets()
        venue = _Venue(
            {EVENT: [(200, {"cursor": "c1", "markets": ms[:2]}),
                     (200, {"cursor": "c2", "markets": ms[2:]}),
                     (200, {"cursor": "c3", "markets": []})]}
        )  # fmt: skip
        got = cd.fetch_event(cd.GetOnlyClient(venue), EVENT, sleep=lambda s: None)
        assert [m["ticker"] for m in got.markets] == [m["ticker"] for m in ms]
        assert got.pages == 3 and not got.truncated and got.error is None
        assert [parse_qs(urlsplit(u).query).get("cursor") for u in venue.urls] == [
            None, ["c1"], ["c2"]
        ]  # fmt: skip

    def test_stops_on_an_absent_or_empty_cursor(self):
        venue = _Venue({EVENT: [(200, {"markets": _venue_markets()})]})
        got = cd.fetch_event(cd.GetOnlyClient(venue), EVENT, sleep=lambda s: None)
        assert got.pages == 1 and len(got.markets) == 4

    def test_an_endless_cursor_stops_at_the_bound_and_is_truncated(self):
        m = _venue_markets()[0]
        venue = _Venue({EVENT: [(200, {"cursor": f"c{i}", "markets": [m]}) for i in range(50)]})
        got = cd.fetch_event(cd.GetOnlyClient(venue), EVENT, sleep=lambda s: None)
        assert len(venue.urls) == cd.MAX_PAGES == got.pages
        assert got.truncated

    def test_a_ladder_that_ends_exactly_on_the_last_allowed_page_is_whole(self):
        m = _venue_markets()[0]
        pages = [(200, {"cursor": f"c{i}", "markets": [m]}) for i in range(cd.MAX_PAGES - 1)]
        pages.append((200, {"cursor": "", "markets": [m]}))
        venue = _Venue({EVENT: pages})
        got = cd.fetch_event(cd.GetOnlyClient(venue), EVENT, sleep=lambda s: None)
        assert got.pages == cd.MAX_PAGES and not got.truncated

    def test_a_truncated_event_writes_no_row_and_is_an_anomaly(self):
        m = _venue_markets()[0]
        venue = _Venue({EVENT: [(200, {"cursor": f"c{i}", "markets": [m]}) for i in range(50)]})
        db = _Db()
        res = _capture([EVENT], venue, db)
        assert db.rows == []  # never a partial ladder, and never an event-keyed failure row
        (a,) = res.anomalies
        assert (a.event, a.kind) == (EVENT, cd.KIND_EVENT) and a.reason.startswith("truncated")
        assert res.event_failures == [] and db.log.read() == {}

    def test_429_stops_the_run_at_once_with_no_retry(self):
        venue = _Venue({EVENT: [(429, None)], "KXETH-26AUG2909": _one_page(_venue_markets())})
        db = _Db()
        res = _capture([EVENT, "KXETH-26AUG2909"], venue, db)
        assert res.rate_limited
        assert len(venue.urls) == 1
        assert db.rows == []
        assert res.event_failures == [cd.Anomaly(EVENT, "HTTP 429", kind=cd.KIND_EVENT)]

    def test_the_breaker_stops_after_consecutive_transient_failures(self):
        events = [f"KXBTC-26AUG29{h:02d}" for h in range(5)]
        venue = _Venue({e: [(503, None)] for e in events})
        res = _capture(events, venue, _Db(), max_consecutive_failures=3)
        assert res.breaker_tripped and len(venue.urls) == 3

    def test_the_cap_never_starts_an_event_it_cannot_finish(self):
        events = [EVENT, "KXETH-26AUG2909"]
        venue = _Venue({e: _one_page(_venue_markets()) for e in events})
        res = _capture(events, venue, _Db(), cap=cd.MAX_PAGES)
        assert len(venue.urls) == 1 and res.cap_reached

    def test_refuses_before_any_request_when_more_events_than_the_cap(self):
        # one GET per event at the least, so more events than GETs cannot all be asked
        venue = _Venue()
        res = _capture([EVENT, "KXETH-26AUG2909"], venue, _Db(), cap=1)
        assert res.refused and venue.urls == [] and venue.built == 0
        assert not _capture([EVENT], _Venue(), _Db(), cap=cd.MAX_PAGES).refused


# ─────────────────────────────────────────── the venue's partition: exactly one YES (§1b)


class TestPartition:
    def test_the_venue_partition_has_exactly_one_yes(self):
        assert cd.partition_verdict(_venue_markets()) == (cd.PARTITION_OK, None)

    def test_zero_yes_is_anomalous(self):
        verdict, reason = cd.partition_verdict(_zero_yes())
        assert verdict == cd.PARTITION_ANOMALOUS and "0 of 4" in reason

    def test_two_yes_is_anomalous(self):
        verdict, reason = cd.partition_verdict(_two_yes())
        assert verdict == cd.PARTITION_ANOMALOUS and "2 of 4" in reason

    def test_a_result_that_is_neither_yes_nor_no_is_anomalous(self):
        ms = _venue_markets()
        ms[0]["result"] = "scalar"  # DERIVED: the venue's last-fair-price verdict string
        assert cd.partition_verdict(ms)[0] == cd.PARTITION_ANOMALOUS

    def test_a_partition_not_all_finalized_is_pending_not_judged(self):
        ms = _zero_yes()
        ms[1]["status"] = "determined"  # DERIVED
        assert cd.partition_verdict(ms) == (cd.PARTITION_PENDING, None)

    def test_an_anomalous_event_is_recorded_as_the_venue_said_and_surfaced(self):
        venue = _Venue({EVENT: _one_page(_zero_yes())})
        db = _Db()
        res = _capture([EVENT], venue, db)
        rows = db.rows
        assert len(rows) == 4 and {r["venue_result"] for r in rows} == {"no"}
        # finalized, so complete: the verdict is in the capture's own completion log
        assert db.log.read() == {EVENT: cd.PARTITION_ANOMALOUS}
        (a,) = res.anomalies
        assert a.event == EVENT and "0 of 4" in a.reason
        # the evidence is the venue's strike fields, verbatim (ADR-031)
        by = {e["ticker"]: e for e in a.evidence}
        assert by["KXBTC-26AUG2909-B77550"]["floor_strike"] == 77500
        assert by["KXBTC-26AUG2909-B77550"]["cap_strike"] == 77599.99
        assert by["KXBTC-26AUG2909-T69700"]["strike_type"] == "less"

    def test_a_clean_event_surfaces_nothing(self):
        res = _capture([EVENT], _Venue({EVENT: _one_page(_venue_markets())}), _Db())
        assert res.anomalies == []


# ────────────────────────────────────────────────── the rows: the venue's bytes, domain crypto


class TestRows:
    def test_each_market_is_one_row_in_venue_determination_domain_crypto(self):
        db = _Db()
        res = _capture([EVENT], _Venue({EVENT: _one_page(_venue_markets())}), db)
        rows = db.rows
        assert sorted(r["requested_ticker"] for r in rows) == sorted(
            m["ticker"] for m in _venue_markets()
        )
        assert {r["domain"] for r in db.rows} == {"crypto"}
        assert {r["attachment"] for r in rows} == {"confirmed"}
        # every row is a market; the completion lives in the capture's own log, not the table
        assert all(r["venue_ticker"] for r in rows) and EVENT not in {
            r["requested_ticker"] for r in rows
        }
        assert db.log.read() == {EVENT: cd.PARTITION_OK} and res.events_completed == 1
        yes = next(r for r in rows if r["venue_result"] == "yes")
        assert yes["venue_ticker"] == "KXBTC-26AUG2909-B77550"
        assert yes["venue_status"] == "finalized"
        assert yes["venue_rules_primary"].startswith("If the simple average of the sixty")

    def test_an_unlisted_event_writes_no_row_is_surfaced_and_stays_open(self):
        db = _Db()
        res = _capture([EVENT], _Venue(), db)
        assert db.rows == []
        assert res.event_failures == [cd.Anomaly(EVENT, cd.NO_MARKETS, kind=cd.KIND_EVENT)]
        assert res.event_errors == 1 and res.anomalies == []
        assert cd.store_state([EVENT], domain="crypto", db=db, completions=db.log).done == set()

    def test_a_listed_market_with_no_ticker_writes_no_event_keyed_row(self):
        # an attachment failure keyed on the EVENT is not a market: the anomaly log, not
        # venue_determination; the other markets are rows; the event stays open
        ms = _venue_markets()
        del ms[0]["ticker"]  # DERIVED
        db = _Db()
        res = _capture([EVENT], _Venue({EVENT: _one_page(ms)}), db)
        assert len(db.rows) == 3 and all(r["requested_ticker"].startswith(EVENT + "-")
                                         for r in db.rows)  # fmt: skip
        (a,) = res.anomalies
        assert (a.event, a.kind) == (EVENT, cd.KIND_ATTACHMENT)
        assert a.evidence and a.evidence[0]["event_ticker"] == EVENT
        assert db.log.read() == {} and res.events_completed == 0

    def test_decode_from_a_listing_keeps_the_venue_bytes(self):
        m = _venue_markets()[2]
        d = determination_from_listing(
            m, requested_event=EVENT, source_url="u", http_status=200, fetched_at=NOW
        )
        assert (d.venue_ticker, d.venue_result, d.venue_status) == (m["ticker"], "yes", "finalized")
        assert d.venue_expiration_value == "77583.15"
        assert d.attachment == ATTACHMENT_CONFIRMED and d.is_usable

    def test_a_listed_market_from_another_event_is_never_confirmed_evidence(self):
        m = _venue_markets()[2]
        d = determination_from_listing(
            m, requested_event="KXBTC-26AUG2910", source_url="u", http_status=200, fetched_at=NOW
        )
        assert not d.is_usable and "event_ticker" in (d.fetch_error or "")

    def test_a_listed_market_with_no_ticker_is_unverifiable(self):
        m = _venue_markets()[2]
        del m["ticker"]
        d = determination_from_listing(
            m, requested_event=EVENT, source_url="u", http_status=200, fetched_at=NOW
        )
        assert d.attachment == ATTACHMENT_UNVERIFIABLE and d.requested_ticker == EVENT

    def test_the_listing_envelope_is_the_captured_shape(self):
        body = json.loads(_LIST_FIX.read_text())
        assert set(body) == {"cursor", "markets"} and body["cursor"]
        assert {"event_ticker", "strike_type", "floor_strike", "ticker", "result"} <= set(
            body["markets"][0]
        )


# ─────────────────────────────────────────────────────── idempotent; catches up after downtime


class TestIdempotency:
    def test_a_second_run_asks_nothing_and_writes_nothing(self):
        db = _Db()
        venue = _Venue({EVENT: _one_page(_venue_markets())})
        _capture([EVENT], venue, db)
        n_rows, n_urls = len(db.rows), len(venue.urls)
        state = cd.store_state([EVENT], domain="crypto", db=db, completions=db.log)
        assert state is not None and state.done == {EVENT}
        res = _capture(cd.to_ask([EVENT], state), venue, db)
        assert (len(db.rows), len(venue.urls)) == (n_rows, n_urls)
        assert res.planned == 0

    def test_a_failed_ask_writes_no_row_and_the_next_answer_completes_the_event(self):
        db = _Db()
        venue = _Venue({EVENT: [(503, None)] + _one_page(_venue_markets())})
        res = _capture([EVENT], venue, db)  # the failure: an event-level anomaly, no row
        assert db.rows == [] and [a.reason for a in res.event_failures] == ["HTTP 503"]
        _capture([EVENT], venue, db)  # the answer
        assert len(db.rows) == 4
        state = cd.store_state([EVENT], domain="crypto", db=db, completions=db.log)
        assert state is not None and state.done == {EVENT}

    def test_a_partly_final_event_is_asked_again_and_writes_only_the_unfinished(self):
        first = _venue_markets()
        for m in first:
            if m["ticker"] != "KXBTC-26AUG2909-B77550":
                m["status"] = "determined"  # DERIVED: the venue not yet final on three
        db = _Db()
        venue = _Venue({EVENT: _one_page(first) + _one_page(_venue_markets())})
        _capture([EVENT], venue, db)
        state = cd.store_state([EVENT], domain="crypto", db=db, completions=db.log)
        assert state is not None and state.done == set()
        assert db.log.read() == {}  # not all finalized: no completion marker
        assert state.final == {"KXBTC-26AUG2909-B77550"}
        _capture(cd.to_ask([EVENT], state), venue, db, final=state.final)
        second = [r["requested_ticker"] for r in db.rows[4:]]
        assert sorted(second) == sorted(
            m["ticker"] for m in first if m["ticker"] != "KXBTC-26AUG2909-B77550"
        )
        assert cd.store_state([EVENT], domain="crypto", db=db, completions=db.log).done == {EVENT}

    def test_a_failed_market_insert_leaves_the_event_open_until_the_partition_is_whole(self):
        # Review finding 1 (PR #2704): the store held 3 of the 4 venue markets, all final,
        # because one INSERT failed; "every row it holds is final" called the event done and
        # the missing market was never asked for again.
        class _Flaky(_Db):
            def __init__(self) -> None:
                super().__init__()
                self.n, self.fail_at = 0, {2}

            def execute(self, query, params=None):
                self.n += 1
                if self.n in self.fail_at:
                    raise RuntimeError("transient insert failure")
                return super().execute(query, params)

        db = _Flaky()
        venue = _Venue({EVENT: _one_page(_venue_markets()) + _one_page(_venue_markets())})
        state = cd.store_state([EVENT], domain="crypto", db=db, completions=db.log)
        res = _capture(cd.to_ask([EVENT], state), venue, db, final=state.final)
        assert res.summary.n_failed == 1
        assert db.log.read() == {} and res.events_completed == 0  # n_failed > 0: no marker
        state = cd.store_state([EVENT], domain="crypto", db=db, completions=db.log)
        assert state is not None and state.done == set()
        assert cd.to_ask([EVENT], state) == [EVENT]
        db.fail_at = set()
        res = _capture(cd.to_ask([EVENT], state), venue, db, final=state.final)
        assert len(venue.urls) == 2 and res.summary.n_failed == 0
        markets = {r["requested_ticker"] for r in db.rows if r["venue_ticker"] is not None}
        assert markets == {m["ticker"] for m in _venue_markets()}
        # the re-ask wrote only the market that was missing (the three final are not repeated)
        assert sum(r["venue_ticker"] is not None for r in db.rows) == 4
        assert cd.store_state([EVENT], domain="crypto", db=db, completions=db.log).done == {EVENT}

    def test_a_finalized_anomalous_partition_is_done_and_its_anomaly_surfaces_once(self):
        # Review finding 2 (PR #2704): a finalized market whose result is '' is never "final"
        # to the store, so the event was re-asked every run, a duplicate row and a duplicate
        # anomaly each time. DERIVED: the venue partition with one result emptied.
        def ms() -> list[dict]:
            m = _venue_markets()
            m[0]["result"] = ""
            return m

        db = _Db()
        seen = []
        for _ in range(3):
            state = cd.store_state([EVENT], domain="crypto", db=db, completions=db.log)
            venue = _Venue({EVENT: _one_page(ms())})
            res = _capture(cd.to_ask([EVENT], state), venue, db, final=state.final)
            seen.append((len(venue.urls), len(db.rows), [a.event for a in res.anomalies]))
        n_rows = seen[0][1]
        assert seen[0][0] == 1 and seen[0][2] == [EVENT]
        assert seen[1:] == [(0, n_rows, []), (0, n_rows, [])]
        assert len(_log_lines(db)) == 1 and db.log.read() == {EVENT: cd.PARTITION_ANOMALOUS}

    def test_an_unfinalized_partition_stays_open(self):
        first = _venue_markets()
        first[1]["status"] = "determined"  # DERIVED
        db = _Db()
        _capture([EVENT], _Venue({EVENT: _one_page(first)}), db)
        assert cd.store_state([EVENT], domain="crypto", db=db, completions=db.log).done == set()

    def test_the_prefix_scan_is_scoped_to_the_domain_and_the_event_dash(self):
        db = _Db()
        db.rows.append(
            dict(venue_ticker="KXBTC-26AUG2909-B1", venue_result="yes", venue_status="finalized",
                 fetched_at=NOW, fetch_error=None, requested_ticker="KXBTC-26AUG2909-B1",
                 domain="weather", attachment="confirmed", venue_rules_primary=None,
                 source_url="u")
        )  # fmt: skip
        state = cd.store_state([EVENT], domain="crypto", db=db, completions=db.log)
        assert state is not None and state.done == set()
        assert cd.event_like_patterns([EVENT]) == [EVENT + "-%"]

    def test_a_failed_lookup_is_unknown_never_nothing_done(self):
        class _Broken(_Db):
            def fetch_all_dicts(self, query, params=None):
                raise RuntimeError("db down")

        b = _Broken()
        assert cd.store_state([EVENT], domain="crypto", db=b, completions=b.log) is None

    def test_an_event_ticker_with_a_like_wildcard_is_refused(self):
        with pytest.raises(ValueError):
            cd.event_like_patterns(["KXBTC-26AUG29_9"])


# ──────────────────────── the completion marker: the capture's own JSONL, never a table row


class TestCompletionLog:
    """PM ruling (tau, PR #2704): the event-completion marker is NOT a ``venue_determination``
    row (settlers, the reality decode, calibration and every domain='crypto' reader read that
    table, and a marker row reads as a market with a NULL result). It is one line per completed
    event in the capture's own append-only JSONL under ``data/crypto_forward/``."""

    def test_after_a_full_run_every_stored_row_is_a_real_market_row(self):
        # PM ruling 4 (PR #2704): nothing non-market goes into venue_determination: not a
        # marker, and not an EVENT-level failure (unlisted, truncated, failed, attachment)
        tickers = {m["ticker"] for m in _venue_markets()}
        pending = _venue_markets()
        pending[1]["status"] = "determined"  # DERIVED: one market not yet final
        no_ticker = _venue_markets()
        del no_ticker[0]["ticker"]  # DERIVED
        endless = [(200, {"cursor": f"c{i}", "markets": [_venue_markets()[0]]})
                   for i in range(50)]  # fmt: skip
        for pages, done, n_rows in (
            (_one_page(_venue_markets()), True, 4),
            (_one_page(_zero_yes()), True, 4),
            (_one_page(pending) + _one_page(_venue_markets()), True, 5),
            ([], False, 0),  # the venue lists no market for the event, every run
            ([(503, None)] * 3, False, 0),
            ([(404, None)] * 3, False, 0),
            ([(200, "not an envelope")] * 3, False, 0),
            (endless, False, 0),
            (_one_page(no_ticker) * 3, False, 3),  # the 3 with a ticker, final, once
        ):
            db = _Db()
            venue = _Venue({EVENT: list(pages)})
            for _ in range(3):
                state = cd.store_state([EVENT], domain="crypto", db=db, completions=db.log)
                assert state is not None
                _capture(cd.to_ask([EVENT], state), venue, db, final=state.final)
            assert db.log.read().keys() == ({EVENT} if done else set())
            assert len(db.rows) == n_rows, pages[:1]
            assert all(r["venue_ticker"] in tickers for r in db.rows)
            assert all(r["requested_ticker"] in tickers for r in db.rows)
            assert not any(str(r["source_url"]).startswith("sibyl:") for r in db.rows)

    def test_no_code_path_can_write_a_marker_row_any_more(self):
        repo = Path(__file__).resolve().parents[3]
        for rel in (
            "src/sibyl/research/crypto_determinations.py",
            "scripts/crypto_capture_determinations.py",
        ):
            text = (repo / rel).read_text()
            assert "sibyl:crypto-event-complete" not in text, rel
            assert "_EVENT_COMPLETE_SQL" not in text, rel
        for gone in ("completion_row", "COMPLETE_SOURCE_PREFIX", "_EVENT_COMPLETE_SQL"):
            assert not hasattr(cd, gone), gone

    def test_a_rerun_over_a_marked_event_appends_no_duplicate_marker(self):
        db = _Db()
        venue = _Venue({EVENT: _one_page(_venue_markets()) * 2})
        _capture([EVENT], venue, db)
        state = cd.store_state([EVENT], domain="crypto", db=db, completions=db.log)
        assert state is not None and state.done == {EVENT}
        # asked again regardless (a caller that ignored to_ask): still ONE marker line
        res = _capture([EVENT], venue, db, final=state.final)
        assert res.events_completed == 1 and res.completion_failed == 0
        assert len(_log_lines(db)) == 1

    def test_mark_is_idempotent(self):
        log = _Db().log
        assert log.mark(EVENT, cd.PARTITION_OK) and log.mark(EVENT, cd.PARTITION_OK)
        assert len(log.path.read_text().splitlines()) == 1
        rec = json.loads(log.path.read_text())
        assert (rec["event"], rec["verdict"]) == (EVENT, cd.PARTITION_OK)

    def test_a_torn_last_line_is_tolerated_and_the_next_append_is_its_own_line(self):
        log = _Db().log
        assert log.mark(EVENT, cd.PARTITION_OK)
        with open(log.path, "a") as fh:
            fh.write('{"event": "KXETH-26AUG29')  # a write cut short: no newline, no close
        assert log.read() == {EVENT: cd.PARTITION_OK}
        assert log.mark("KXETH-26AUG2909", cd.PARTITION_OK)
        assert log.read() == {EVENT: cd.PARTITION_OK, "KXETH-26AUG2909": cd.PARTITION_OK}
        assert json.loads(log.path.read_text().splitlines()[-1])["event"] == "KXETH-26AUG2909"
        # the torn fragment is dropped, not left as a middle line that would read as BROKEN
        assert len(log.path.read_text().splitlines()) == 2
        assert log.mark("KXSOL-26AUG2909", cd.PARTITION_OK) and len(log.read()) == 3

    def test_a_corrupt_middle_line_is_broken_never_skipped(self):
        # PM ruling 5 (PR #2704): an fsync'd append-only log tears only at its TAIL; damage
        # anywhere else is disk trouble or a hand edit, so the read is BROKEN, not "skip it".
        db = _Db()
        good = json.dumps({"completed_at": "t", "event": EVENT, "verdict": cd.PARTITION_OK})
        other = json.dumps(
            {"completed_at": "t", "event": "KXETH-26AUG2909", "verdict": cd.PARTITION_OK}
        )
        for bad in ("not json", '{"event": 7}', ""):
            db.log.path.write_text(f"{good}\n{bad}\n{other}\n")
            with pytest.raises(cd.CorruptLog):
                db.log.read()
            assert cd.store_state([EVENT], domain="crypto", db=db, completions=db.log) is None
            assert db.log.mark("KXSOL-26AUG2909", cd.PARTITION_OK) is False
            assert db.log.path.read_text() == f"{good}\n{bad}\n{other}\n"  # untouched

    def test_an_unparseable_final_line_is_ignored_and_the_next_append_replaces_it(self):
        log = _Db().log
        assert log.mark(EVENT, cd.PARTITION_OK)
        with open(log.path, "a") as fh:
            fh.write("{garbled\n")  # the final line, newline-terminated but not a record
        assert log.read() == {EVENT: cd.PARTITION_OK}
        assert log.mark("KXETH-26AUG2909", cd.PARTITION_OK)
        # the ignored fragment is gone, so it never becomes a corrupt MIDDLE line
        assert log.read() == {EVENT: cd.PARTITION_OK, "KXETH-26AUG2909": cd.PARTITION_OK}
        assert len(log.path.read_text().splitlines()) == 2

    def test_a_torn_last_line_never_marks_its_event_done(self):
        log = _Db().log
        rec = {"completed_at": "t", "event": EVENT, "verdict": cd.PARTITION_OK}
        log.path.write_text(json.dumps(rec))  # a whole record, but its newline never landed
        assert log.read() == {}
        assert log.mark(EVENT, cd.PARTITION_OK)
        assert log.path.read_text().count("\n") == 1 and log.read() == {EVENT: cd.PARTITION_OK}

    def test_a_failed_marker_append_keeps_the_event_open(self, tmp_path):
        db = _Db()
        (tmp_path / "a_file").write_text("")
        db.log = cd.CompletionLog(tmp_path / "a_file" / "complete.jsonl")  # unwritable
        res = _capture([EVENT], _Venue({EVENT: _one_page(_venue_markets())}), db)
        assert res.summary.n_failed == 0 and len(db.rows) == 4
        assert (res.events_completed, res.completion_failed) == (0, 1)
        state = cd.store_state([EVENT], domain="crypto", db=db, completions=db.log)
        assert state is not None and cd.to_ask([EVENT], state) == [EVENT]

    def test_an_unreadable_log_is_unknown_never_nothing_done(self, tmp_path):
        db = _Db()
        (tmp_path / "a_dir").mkdir()
        db.log = cd.CompletionLog(tmp_path / "a_dir")
        assert cd.store_state([EVENT], domain="crypto", db=db, completions=db.log) is None


# ─────────────── the anomaly log: every non-market finding, each (event, reason) ONCE


class TestAnomalyLog:
    """PM ruling 4 (PR #2704): event-level failures live in the anomaly JSONL, deduped on
    ``(event, reason)``, so a re-run over the same failure writes nothing new."""

    def _log(self) -> cd.AnomalyLog:
        return cd.AnomalyLog(_TMP[0] / f"anomalies-{next(_SEQ)}.jsonl")

    def test_each_event_and_reason_is_recorded_once(self):
        log = self._log()
        a = cd.Anomaly(EVENT, cd.NO_MARKETS, kind=cd.KIND_EVENT)
        b = cd.Anomaly(EVENT, "HTTP 503", kind=cd.KIND_EVENT)
        assert log.record([a, a]) == 1
        assert log.record([a]) == 0  # a re-run: nothing new
        assert log.record([a, b]) == 1
        lines = log.path.read_text().splitlines()
        assert [(json.loads(x)["event"], json.loads(x)["reason"]) for x in lines] == [
            (EVENT, cd.NO_MARKETS), (EVENT, "HTTP 503")
        ]  # fmt: skip
        assert json.loads(lines[0])["kind"] == cd.KIND_EVENT and "observed_at" in lines[0]

    def test_a_rerun_over_an_unlisted_event_writes_no_new_line(self):
        db, log = _Db(), self._log()
        for _ in range(3):
            res = _capture([EVENT], _Venue(), db)
            log.record(res.anomalies + res.event_failures)
        assert len(log.path.read_text().splitlines()) == 1 and db.rows == []

    def test_a_corrupt_middle_line_is_broken_and_writes_nothing(self):
        log = self._log()
        log.record([cd.Anomaly(EVENT, "x", kind=cd.KIND_EVENT)])
        log.record([cd.Anomaly(EVENT, "y", kind=cd.KIND_EVENT)])
        lines = log.path.read_text().splitlines()
        log.path.write_text(f"{lines[0]}\nnot json\n{lines[1]}\n")
        before = log.path.read_text()
        with pytest.raises(cd.CorruptLog):
            log.read()
        with pytest.raises(cd.CorruptLog):
            log.record([cd.Anomaly(EVENT, "z", kind=cd.KIND_EVENT)])
        assert log.path.read_text() == before

    def test_a_torn_last_line_is_ignored_and_the_next_append_is_its_own_line(self):
        log = self._log()
        log.record([cd.Anomaly(EVENT, "x", kind=cd.KIND_EVENT)])
        with open(log.path, "a") as fh:
            fh.write('{"event": "KXBTC-26AUG29')
        assert [r["reason"] for r in log.read()] == ["x"]
        assert log.record([cd.Anomaly(EVENT, "y", kind=cd.KIND_EVENT)]) == 1
        assert [r["reason"] for r in log.read()] == ["x", "y"]
        assert len(log.path.read_text().splitlines()) == 2


# ──────────── the ordering: an event's anomaly lines FIRST, its completion line after (B)


def _emptied() -> list[dict]:
    """DERIVED: the venue partition with one result emptied (a finalized anomaly)."""
    ms = _venue_markets()
    ms[0]["result"] = ""
    return ms


class TestAnomalyBeforeCompletion:
    """Review 3 finding B (PR #2704): the completion line was written before the anomaly
    line, so a failed anomaly append (or a kill in between) marked an anomalous partition
    done and its anomaly was never recorded."""

    def _run(self, db: _Db, **kw) -> cd.RunResult:
        state = cd.store_state([EVENT], domain="crypto", db=db, completions=db.log)
        assert state is not None
        venue = _Venue({EVENT: _one_page(_emptied())})
        return _capture(cd.to_ask([EVENT], state), venue, db, final=state.final, **kw)

    def test_a_failed_anomaly_append_writes_no_completion_line(self, tmp_path):
        db = _Db()
        (tmp_path / "a_file").write_text("")
        bad = cd.AnomalyLog(tmp_path / "a_file" / "anomalies.jsonl")  # unwritable
        res = self._run(db, anomaly_log=bad)
        assert (res.anomaly_log_failed, res.events_completed) == (1, 0)
        assert db.log.read() == {} and _log_lines(db) == []
        # the next run re-asks it, records the anomaly, THEN marks it
        res = self._run(db)
        assert res.events_asked == 1 and res.anomaly_lines_new == 1
        assert [r["event"] for r in db.anomalies.read()] == [EVENT]
        assert db.log.read() == {EVENT: cd.PARTITION_ANOMALOUS}

    def test_a_kill_between_the_anomaly_line_and_the_mark_is_healed_without_a_duplicate(self):
        class _Killed(BaseException):
            pass

        db = _Db()

        def killed(event, verdict, *settlement):
            assert len(db.anomalies.read()) == 1  # the anomaly line landed FIRST
            raise _Killed

        real = db.log.mark
        db.log.mark = killed  # type: ignore[method-assign]
        with pytest.raises(_Killed):
            self._run(db)
        db.log.mark = real  # type: ignore[method-assign]
        assert db.log.read() == {}
        res = self._run(db)
        assert res.events_asked == 1 and res.anomaly_lines_new == 0  # deduped, not doubled
        assert len(db.anomalies.read()) == 1
        assert db.log.read() == {EVENT: cd.PARTITION_ANOMALOUS}

    def test_a_clean_partition_writes_no_anomaly_line_and_is_marked(self):
        db = _Db()
        res = _capture([EVENT], _Venue({EVENT: _one_page(_venue_markets())}), db)
        assert (res.anomaly_lines_new, res.anomaly_log_failed, res.events_completed) == (0, 0, 1)
        assert not db.anomalies.path.exists()


# ──────────── an attachment anomaly is keyed on the offending MARKET too (C)


class TestStrayDedupe:
    """Review 3 finding C (PR #2704): two DISTINCT unkeyable markets in one event share
    ``(event, reason)``, so the second one's evidence was dropped as a duplicate. An
    attachment anomaly's dedupe key carries a content hash of the offending market."""

    def _strays(self) -> list[dict]:
        """DERIVED: two different venue markets with their ``ticker`` removed."""
        ms = _venue_markets()
        del ms[0]["ticker"], ms[1]["ticker"]
        return ms

    def _attachment_lines(self, db: _Db) -> list[dict]:
        if not db.anomalies.path.exists():
            return []
        return [r for r in db.anomalies.read() if r["kind"] == cd.KIND_ATTACHMENT]

    def test_two_distinct_strays_are_two_lines_and_a_rerun_adds_none(self):
        db = _Db()
        for _ in range(2):
            res = _capture([EVENT], _Venue({EVENT: _one_page(self._strays())}), db)
            assert [a.kind for a in res.anomalies] == [cd.KIND_ATTACHMENT] * 2
            assert res.anomalies[0].reason == res.anomalies[1].reason  # the same reason text
            lines = self._attachment_lines(db)
            assert len(lines) == 2
        # each line carries ITS market's evidence and hash: both strays survive
        assert {r["market_sha256"] for r in lines} == {
            cd.market_sha256(m) for m in self._strays()[:2]
        }
        assert {r["evidence"][0]["strike_type"] for r in lines} == {"less", "between"}

    def test_the_same_stray_twice_is_one_line(self):
        ms = self._strays()
        db = _Db()
        _capture([EVENT], _Venue({EVENT: _one_page([ms[0], copy.deepcopy(ms[0])])}), db)
        assert len(self._attachment_lines(db)) == 1

    def test_the_hash_is_of_the_canonical_market_object(self):
        m = self._strays()[0]
        reordered = dict(reversed(list(m.items())))
        assert cd.market_sha256(m) == cd.market_sha256(reordered)
        assert len(cd.market_sha256(m)) == 64
        assert cd.market_sha256(m) != cd.market_sha256(self._strays()[1])

    def test_the_same_stray_with_moved_quotes_is_one_line(self):
        """DERIVED: the same unkeyable market seen on two runs with its volume and bid moved
        (quote fields the venue sends beside the evidence) is one anomaly line, not two."""
        db = _Db()
        for volume, bid in ((10, "0.0100"), (250, "0.0300")):
            m = {**self._strays()[0], "volume": volume, "yes_bid_dollars": bid}
            _capture([EVENT], _Venue({EVENT: _one_page([m])}), db)
        assert len(self._attachment_lines(db)) == 1

    def test_the_hash_is_over_the_evidence_keys_only(self):
        m = self._strays()[0]
        quoted = {**m, "volume": 999, "yes_bid_dollars": "0.4200", "rules_primary": "changed"}
        assert cd.market_sha256(quoted) == cd.market_sha256(m)
        evidence = {k: m[k] for k in cd.EVIDENCE_KEYS if k in m}
        assert cd.market_sha256(m) == cd.market_sha256(evidence)
        moved = {**m, "floor_strike": 1.0}  # a different evidence field: a different stray
        assert cd.market_sha256(moved) != cd.market_sha256(m)

    def test_different_evidence_is_two_lines(self):
        db = _Db()
        a = self._strays()[0]
        b = {**a, "cap_strike": (a.get("cap_strike") or 0) + 100}
        _capture([EVENT], _Venue({EVENT: _one_page([a, b])}), db)
        assert len(self._attachment_lines(db)) == 2

    def test_partition_and_event_anomalies_keep_the_event_reason_key(self):
        log = cd.AnomalyLog(_TMP[0] / f"anomalies-{next(_SEQ)}.jsonl")
        a = cd.Anomaly(EVENT, "x", ({"floor_strike": 1},), kind=cd.KIND_PARTITION)
        b = cd.Anomaly(EVENT, "x", ({"floor_strike": 2},), kind=cd.KIND_PARTITION)
        assert log.record([a, b]) == 1


# ───────────────────────────────────────── settlement times (tau 2026-10-28, for #2740)


def _settled(ms: list[dict]) -> list[dict]:
    """DERIVED: the venue partition with a distinct verbatim ``settlement_ts`` per market (the
    venue's microsecond ``Z`` form; the fixture predates the field)."""
    for i, m in enumerate(ms):
        m["settlement_ts"] = f"2026-08-29T13:0{3 + i % 6}:36.{875756 + i:06d}Z"
    return ms


def _line(db: _Db) -> dict:
    (line,) = _log_lines(db)
    return json.loads(line)


class TestSettlementTimes:
    def test_the_completion_line_maps_every_listed_market_to_its_settlement_ts(self):
        db = _Db()
        markets = _settled(_venue_markets())
        _capture([EVENT], _Venue({EVENT: _one_page(copy.deepcopy(markets))}), db, final=set())
        line = _line(db)
        # exactly the venue's listing: the map's tickers ARE the event-filtered partition
        assert line["settlement_ts"] == {m["ticker"]: m["settlement_ts"] for m in markets}
        (yes,) = [m["ticker"] for m in markets if m["result"] == "yes"]
        assert line["settlement_ts_unparsed"] == []
        assert line["yes_ticker"] == yes  # the consumer checks it against the determination's
        assert line["yes_settlement_ts"] == line["settlement_ts"][yes]  # one copy, never two
        assert line["verdict"] == cd.PARTITION_OK and line["event"] == EVENT

    def test_values_are_the_venues_strings_verbatim(self):
        db = _Db()
        markets = _settled(_venue_markets())
        markets[0]["settlement_ts"] = "2026-08-29T13:03:36.875756Z"
        markets[1]["settlement_ts"] = "2026-08-29T09:03:36-04:00"  # an offset form, kept as sent
        _capture([EVENT], _Venue({EVENT: _one_page(copy.deepcopy(markets))}), db, final=set())
        got = _line(db)["settlement_ts"]
        assert got[markets[0]["ticker"]] == "2026-08-29T13:03:36.875756Z"
        assert got[markets[1]["ticker"]] == "2026-08-29T09:03:36-04:00"

    @pytest.mark.parametrize(
        "bad",
        ["", 1798547016, "2026-08-29T13:03:36", "yesterday", {"t": 1}, "MISSING"],
        ids=["empty", "int", "naive", "unparsable", "dict", "missing"],
    )
    def test_anything_but_an_aware_iso_instant_is_null_and_listed_unparsed(self, bad):
        """tau's #2745 fold: only a tz-aware ISO-8601 instant is stored (verbatim); anything
        else is null AND named in settlement_ts_unparsed, so a venue format change is seen."""
        db = _Db()
        markets = _settled(_venue_markets())
        (yes,) = [m for m in markets if m["result"] == "yes"]
        if bad == "MISSING":
            del yes["settlement_ts"]
        else:
            yes["settlement_ts"] = bad
        _capture([EVENT], _Venue({EVENT: _one_page(copy.deepcopy(markets))}), db, final=set())
        line = _line(db)
        assert line["settlement_ts"][yes["ticker"]] is None
        assert line["settlement_ts_unparsed"] == [yes["ticker"]]
        assert (line["yes_ticker"], line["yes_settlement_ts"]) == (yes["ticker"], None)
        others = {m["ticker"]: m["settlement_ts"] for m in markets if m is not yes}
        assert {t: line["settlement_ts"][t] for t in others} == others  # untouched

    @pytest.mark.parametrize(
        "good", ["2026-08-29T13:03:36.875756Z", "2026-08-29T13:03:36Z", "2026-08-29T09:03:36-04:00"]
    )
    def test_an_aware_instant_is_kept_verbatim(self, good):
        assert cd.is_aware_instant(good)
        markets = _settled(_venue_markets())
        markets[0]["settlement_ts"] = good
        st = cd.settlement_times(markets)
        assert st.times[markets[0]["ticker"]] == good and st.unparsed == ()

    @pytest.mark.parametrize("partition", [_zero_yes, _two_yes], ids=["zero_yes", "two_yes"])
    def test_an_anomalous_partition_has_no_yes_settlement_ts(self, partition):
        db = _Db()
        markets = _settled(partition())
        _capture([EVENT], _Venue({EVENT: _one_page(copy.deepcopy(markets))}), db, final=set())
        line = _line(db)
        assert line["verdict"] == cd.PARTITION_ANOMALOUS
        assert line["yes_ticker"] is None and line["yes_settlement_ts"] is None
        assert line["settlement_ts_unparsed"] == []
        assert line["settlement_ts"] == {m["ticker"]: m["settlement_ts"] for m in markets}

    def test_an_anomaly_carries_settlement_ts_outside_the_markets_identity(self):
        db = _Db()
        markets = _settled(_zero_yes())
        _capture([EVENT], _Venue({EVENT: _one_page(copy.deepcopy(markets))}), db, final=set())
        (rec,) = db.anomalies.read()
        assert [e["settlement_ts"] for e in rec["evidence"]] == [
            m["settlement_ts"] for m in markets
        ]
        # a stray that settles later is the SAME stray: the identity hash ignores the field
        bare = {k: v for k, v in markets[0].items() if k != "settlement_ts"}
        assert cd.market_sha256(markets[0]) == cd.market_sha256(bare)
        assert "settlement_ts" not in cd.EVIDENCE_KEYS

    def test_a_line_written_before_the_change_still_reads(self, tmp_path):
        log = cd.CompletionLog(tmp_path / "complete.jsonl")
        old = {"completed_at": "2026-10-25T07:00:00+00:00", "event": EVENT, "verdict": "ok"}
        log.path.write_text(json.dumps(old) + "\n")
        assert log.read() == {EVENT: "ok"}
        st = cd.SettlementTimes({"T": "2026-08-29T13:03:36Z"}, (), "T", "2026-08-29T13:03:36Z")
        assert log.mark(EVENT, "ok", st)  # already marked: no second line
        assert log.path.read_text().count("\n") == 1

    def test_the_capture_writes_where_the_forward_reader_looks(self):
        """The unit's ExecStart passes no --complete-log (gmk, read 2026-10-28T19:05:39Z):
        the path a reader imports is the path the capture writes."""
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "ccd",
            Path(__file__).resolve().parents[3] / "scripts" / "crypto_capture_determinations.py",
        )
        assert spec is not None and spec.loader is not None
        ccd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ccd)
        root = Path("/home/sibyl/sibyl")
        assert ccd.DEFAULT_COMPLETE_LOG == root / cd.FORWARD_DATA_DIR / cd.COMPLETION_LOG_NAME
        assert ccd.DEFAULT_ANOMALY_LOG == root / cd.FORWARD_DATA_DIR / cd.ANOMALY_LOG_NAME
        assert str(ccd.DEFAULT_COMPLETE_LOG) == (
            "/home/sibyl/sibyl/data/crypto_forward/crypto_determination_complete.jsonl"
        )


def test_only_a_yes_result_counts_as_the_yes_rung():
    """An unreadable result ('' or anything not yes/no) is not a YES: with one real YES the
    YES time is that market's, never null and never the unreadable one's."""
    markets = _settled(_venue_markets())
    no = next(m for m in markets if m["result"] == "no")
    no["result"] = ""  # DERIVED: an unreadable result beside the one YES
    (yes,) = [m for m in markets if m["result"] == "yes"]
    st = cd.settlement_times(markets)
    assert st.yes_ticker == yes["ticker"]
    assert st.yes_settlement_ts == yes["settlement_ts"] == st.times[yes["ticker"]]
