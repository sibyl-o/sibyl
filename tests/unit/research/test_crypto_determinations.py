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


class _Db:
    """An in-memory ``venue_determination``: INSERTs append; the two reads this capture makes
    (the event-prefix scan and ``finalized_capture_timing``) are answered from those rows with
    the store's own predicates (usable: no fetch_error, confirmed, non-empty result; final:
    lower(status) = 'finalized')."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.queries: list[str] = []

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
        if "source_url LIKE" in query:
            domain, events, pattern = params
            assert pattern.endswith("%") and "%" not in pattern[:-1]
            return [
                {"ticker": t}
                for t in sorted(
                    {
                        r["requested_ticker"]
                        for r in self.rows
                        if r["domain"] == domain
                        and r["requested_ticker"] in events
                        and r["fetch_error"] is None
                        and r["venue_ticker"] is None
                        and r["source_url"].startswith(pattern[:-1])
                    }
                )
            ]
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


def _market_rows(db: _Db) -> list[dict]:
    """The rows that transcribe a venue market or a failure: everything but completion rows."""
    return [r for r in db.rows if not r["source_url"].startswith(cd.COMPLETE_SOURCE_PREFIX)]


def _completion_rows(db: _Db) -> list[dict]:
    return [r for r in db.rows if r["source_url"].startswith(cd.COMPLETE_SOURCE_PREFIX)]


def _capture(events, venue, db, **kw):
    kw.setdefault("sleep", lambda s: None)
    return cd.capture(
        list(events),
        store=DeterminationStore(db),
        client_factory=venue,
        **kw,
    )


# ───────────────────────────────────────────────────────── the event calendar (ET hours)


class TestEventCalendar:
    def test_the_event_ticker_is_the_eastern_close_hour_of_the_venue_object(self):
        # KXBTC-26AUG2909 carries close_time 2026-08-29T13:00:00Z = 09:00 EDT (the fixture).
        assert cd.event_ticker("KXBTC", CLOSE) == EVENT
        assert {m["close_time"] for m in _venue_markets()} == {"2026-08-29T13:00:00Z"}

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
        for name in ("post", "put", "patch", "delete", "request", "send", "stream", "_inner"):
            assert not hasattr(client, name), name
        assert type(client).__slots__ == ("__inner",)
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
                client_factory=_Venue(), sleep=lambda s: None,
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

    def test_a_truncated_event_writes_no_market_row_only_its_failure(self):
        m = _venue_markets()[0]
        venue = _Venue({EVENT: [(200, {"cursor": f"c{i}", "markets": [m]}) for i in range(50)]})
        db = _Db()
        res = _capture([EVENT], venue, db)
        assert [r["requested_ticker"] for r in db.rows] == [EVENT]
        assert "truncated" in db.rows[0]["fetch_error"]
        assert res.anomalies and res.anomalies[0].reason.startswith("truncated")

    def test_429_stops_the_run_at_once_with_no_retry(self):
        venue = _Venue({EVENT: [(429, None)], "KXETH-26AUG2909": _one_page(_venue_markets())})
        db = _Db()
        res = _capture([EVENT, "KXETH-26AUG2909"], venue, db)
        assert res.rate_limited
        assert len(venue.urls) == 1
        assert [r["fetch_error"] for r in db.rows] == ["HTTP 429"]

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
        rows = _market_rows(db)
        assert len(rows) == 4 and {r["venue_result"] for r in rows} == {"no"}
        # finalized, so complete: the verdict is in its one completion row
        (c,) = _completion_rows(db)
        assert c["source_url"] == cd.COMPLETE_SOURCE_PREFIX + cd.PARTITION_ANOMALOUS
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
        rows = _market_rows(db)
        assert sorted(r["requested_ticker"] for r in rows) == sorted(
            m["ticker"] for m in _venue_markets()
        )
        assert {r["domain"] for r in db.rows} == {"crypto"}
        assert {r["attachment"] for r in rows} == {"confirmed"}
        # plus ONE completion row: keyed by the event, never evidence, no venue field
        (c,) = _completion_rows(db)
        assert c["requested_ticker"] == EVENT and c["source_url"].endswith(cd.PARTITION_OK)
        assert (c["venue_ticker"], c["venue_result"], c["venue_status"], c["fetch_error"]) == (
            None, None, None, None
        )  # fmt: skip
        assert c["attachment"] == ATTACHMENT_UNVERIFIABLE
        assert c["requested_ticker"] not in {r["requested_ticker"] for r in rows}
        assert db.rows[-1] is c and res.events_completed == 1
        yes = next(r for r in rows if r["venue_result"] == "yes")
        assert yes["venue_ticker"] == "KXBTC-26AUG2909-B77550"
        assert yes["venue_status"] == "finalized"
        assert yes["venue_rules_primary"].startswith("If the simple average of the sixty")

    def test_an_event_listing_no_market_is_a_recorded_failure_and_stays_open(self):
        db = _Db()
        _capture([EVENT], _Venue(), db)
        assert [r["requested_ticker"] for r in db.rows] == [EVENT]
        assert "no markets" in db.rows[0]["fetch_error"]
        assert cd.store_state([EVENT], domain="crypto", db=db).done == set()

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
        state = cd.store_state([EVENT], domain="crypto", db=db)
        assert state is not None and state.done == {EVENT}
        res = _capture(cd.to_ask([EVENT], state), venue, db)
        assert (len(db.rows), len(venue.urls)) == (n_rows, n_urls)
        assert res.planned == 0

    def test_an_event_failure_row_does_not_keep_a_finished_event_open(self):
        db = _Db()
        venue = _Venue({EVENT: [(503, None)] + _one_page(_venue_markets())})
        _capture([EVENT], venue, db)  # the failure row, keyed by the EVENT ticker
        _capture([EVENT], venue, db)  # the answer
        assert [r["requested_ticker"] for r in db.rows][0] == EVENT
        state = cd.store_state([EVENT], domain="crypto", db=db)
        assert state is not None and state.done == {EVENT}

    def test_a_partly_final_event_is_asked_again_and_writes_only_the_unfinished(self):
        first = _venue_markets()
        for m in first:
            if m["ticker"] != "KXBTC-26AUG2909-B77550":
                m["status"] = "determined"  # DERIVED: the venue not yet final on three
        db = _Db()
        venue = _Venue({EVENT: _one_page(first) + _one_page(_venue_markets())})
        _capture([EVENT], venue, db)
        state = cd.store_state([EVENT], domain="crypto", db=db)
        assert state is not None and state.done == set()
        assert _completion_rows(db) == []  # not all finalized: no completion row
        assert state.final == {"KXBTC-26AUG2909-B77550"}
        _capture(cd.to_ask([EVENT], state), venue, db, final=state.final)
        second = [r["requested_ticker"] for r in _market_rows(db)[4:]]
        assert sorted(second) == sorted(
            m["ticker"] for m in first if m["ticker"] != "KXBTC-26AUG2909-B77550"
        )
        assert cd.store_state([EVENT], domain="crypto", db=db).done == {EVENT}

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
        state = cd.store_state([EVENT], domain="crypto", db=db)
        res = _capture(cd.to_ask([EVENT], state), venue, db, final=state.final)
        assert res.summary.n_failed == 1
        state = cd.store_state([EVENT], domain="crypto", db=db)
        assert state is not None and state.done == set()
        assert cd.to_ask([EVENT], state) == [EVENT]
        db.fail_at = set()
        res = _capture(cd.to_ask([EVENT], state), venue, db, final=state.final)
        assert len(venue.urls) == 2 and res.summary.n_failed == 0
        markets = {r["requested_ticker"] for r in db.rows if r["venue_ticker"] is not None}
        assert markets == {m["ticker"] for m in _venue_markets()}
        # the re-ask wrote only the market that was missing (the three final are not repeated)
        assert sum(r["venue_ticker"] is not None for r in db.rows) == 4
        assert cd.store_state([EVENT], domain="crypto", db=db).done == {EVENT}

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
            state = cd.store_state([EVENT], domain="crypto", db=db)
            venue = _Venue({EVENT: _one_page(ms())})
            res = _capture(cd.to_ask([EVENT], state), venue, db, final=state.final)
            seen.append((len(venue.urls), len(db.rows), [a.event for a in res.anomalies]))
        n_rows = seen[0][1]
        assert seen[0][0] == 1 and seen[0][2] == [EVENT]
        assert seen[1:] == [(0, n_rows, []), (0, n_rows, [])]

    def test_an_unfinalized_partition_stays_open(self):
        first = _venue_markets()
        first[1]["status"] = "determined"  # DERIVED
        db = _Db()
        _capture([EVENT], _Venue({EVENT: _one_page(first)}), db)
        assert cd.store_state([EVENT], domain="crypto", db=db).done == set()

    def test_the_prefix_scan_is_scoped_to_the_domain_and_the_event_dash(self):
        db = _Db()
        db.rows.append(
            dict(venue_ticker="KXBTC-26AUG2909-B1", venue_result="yes", venue_status="finalized",
                 fetched_at=NOW, fetch_error=None, requested_ticker="KXBTC-26AUG2909-B1",
                 domain="weather", attachment="confirmed", venue_rules_primary=None,
                 source_url="u")
        )  # fmt: skip
        state = cd.store_state([EVENT], domain="crypto", db=db)
        assert state is not None and state.done == set()
        assert cd.event_like_patterns([EVENT]) == [EVENT + "-%"]

    def test_a_failed_lookup_is_unknown_never_nothing_done(self):
        class _Broken(_Db):
            def fetch_all_dicts(self, query, params=None):
                raise RuntimeError("db down")

        assert cd.store_state([EVENT], domain="crypto", db=_Broken()) is None

    def test_an_event_ticker_with_a_like_wildcard_is_refused(self):
        with pytest.raises(ValueError):
            cd.event_like_patterns(["KXBTC-26AUG29_9"])
