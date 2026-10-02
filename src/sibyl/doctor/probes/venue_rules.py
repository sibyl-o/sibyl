"""Does the venue still settle each daily-HIGH series where our table says? (weather v4, R4)

THE INCIDENT THIS WOULD HAVE CAUGHT. Between events 26AUG13 and 26AUG14, every Kalshi
daily-temperature series stopped settling on the NWS climate report and started settling
on "The Weather Company" at a named climate station. The repo's own fixture records the
switch (``tests/unit/reality/fixtures/kxhighchi_26aug13_26aug14.json``), and nothing
noticed for weeks. The same read showed Chicago settling at Midway (``CLIMDW``) while our
fetchers read O'Hare. ADR-031: every gate here compares code to code, and a wrong event
stays invisible until something reads the venue. This probe is that read, daily.

WHAT IT WATCHES. Every series in the venue's "Climate and Weather" category whose ticker
contains ``HIGH`` and whose frequency is daily (any case): the KXHIGH* prefix, the legacy
shells (HIGHNY and similar, whose events the venue serves under the KX series) and the
alternate names (KXDENHIGH, KXHOUHIGH, KXDVHIGH). The shells have no open market today (the
snapshot records that); if one reopens, it is a new series. BLIND SPOT: a daily-maximum
series filed under another category, or named without ``HIGH``, is not watched.

WHAT IT READS. Public, unauthenticated GETs (no API key, so none of the trading account's
authenticated token budget; docs.kalshi.com/getting_started/rate_limits, read 2026-09-30):
the category's series listing, then each watched series' open markets (``limit=100``:
every leg of the open event), each collection walked cursor by cursor to its end, paced at
least ``pause_s`` (1.2 s) apart. About 57 requests, about 70 seconds. A snapshot series
listed with nothing open costs its newest markets of any status too.

WHAT IT COMPARES, against ``venue_rules_snapshot.json`` (the snapshot the station table is
pinned to):
- for EVERY snapshot series in the listing, open or not: its ``settlement_sources``, as a
  set of names;
- for every open leg (or, for a quiet series, every market that closed strictly after the
  snapshot was captured):
  - the station's city, CLI code and source parsed from ``rules_primary``;
  - the rules' WORDING, with the day and the strike masked (``rules_template``): "maximum"
    becoming "average", or fahrenheit becoming celsius, changes the event without moving
    the station;
  - the strike phrase against the leg's OWN ``strike_type`` / ``floor_strike`` /
    ``cap_strike`` (``strike_agrees``): the mask hides a direction flip, the T-letter class.

CRITICAL: a changed code, source, city or wording; text it cannot parse; a strike text that
disagrees with its fields; changed settlement sources; a snapshot series absent from the
listing (``removed_series``); a watched series open but not in the snapshot
(``new_series``). A series can drift in more than one way; each is reported. WARN: a
snapshot series listed with nothing open (``no_open_market``). A market roll (a new day, a
new strike) is not drift.

AN INSTRUMENT FAILURE IS ERROR, NEVER DRIFT. A missing or malformed collection or entry, a
cursor that is not a string, a cursor on an empty page, a repeating cursor, more than
``MAX_PAGES`` pages, a listing too small to hold the snapshot's series, unreadable
settlement sources, a leg with no strike fields, an unreadable ``close_time``, a request
that still fails after ``RETRY_BACKOFF_S`` (network errors, 5xx and 429 only), or a run past
``DEADLINE_S``: the probe raises, and the run records ERROR. Drift the listing already
proves (a removal, a sources change) and drift already seen in the markets is yielded
first, so a later failure never discards it.

READ-ONLY. No writes anywhere. The table is imported inside ``run()``, never at module
import, because the doctor is imported at every CLI start and the weather package loads
the model.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any, NamedTuple

from sibyl.doctor.probe import Finding, Severity

_CATEGORY = "Climate and Weather"
_USER_AGENT = "sibyl-doctor-venue-rules/1.0 (read-only)"
_TIMEOUT_S = 20
_PAUSE_S = 1.2
_OPEN_LIMIT = 100
_NEWEST_LIMIT = 100
MAX_PAGES = 20
RETRY_BACKOFF_S = (5.0, 15.0)
#: The probe stops itself (ERROR) once a run has lasted this long.
DEADLINE_S = 1200.0
#: The longest one request can take: every attempt timing out, plus the backoffs and ONE
#: pause (retries of the same URL are not paced again; the backoff is their pause). A
#: continuously streaming body could exceed it; these are small JSON pages.
WORST_REQUEST_S = (len(RETRY_BACKOFF_S) + 1) * _TIMEOUT_S + sum(RETRY_BACKOFF_S) + _PAUSE_S


class VenueInstrumentError(RuntimeError):
    """The venue's answer cannot be trusted: the check did not happen."""


def _fetch_json_public(url: str) -> dict[str, Any]:
    """An unauthenticated GET. No Authorization header, ever."""
    req = urllib.request.Request(
        url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
        body: dict[str, Any] = json.loads(resp.read())
    return body


def _instant(value: Any, what: str) -> datetime:
    """An ISO-8601 instant that names its offset, or VenueInstrumentError."""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise VenueInstrumentError(f"{what} is not a readable instant") from None
    if not value or moment.tzinfo is None:
        raise VenueInstrumentError(f"{what} is not a readable instant")
    return moment


def _source_names(entry: dict[str, Any]) -> list[str]:
    raw = entry.get("settlement_sources")
    if not isinstance(raw, list) or not all(
        isinstance(s, dict) and isinstance(s.get("name"), str) for s in raw
    ):
        raise VenueInstrumentError(f"{entry.get('ticker')}: unreadable settlement_sources")
    return sorted({s["name"] for s in raw if s["name"]})


def _detail(d: dict[str, Any]) -> str:
    exp, found = d.get("expected"), d.get("found")
    if d["kind"] == "station_or_source" and exp and found:
        i = 1 if exp[1] != found[1] else 2 if exp[2] != found[2] else 0
        return f": {exp[i]} -> {found[i]}"
    return ""


class VenueRulesProbe:
    name = "venue_rules"
    summary = "The venue's daily-HIGH settlement station and source vs the committed snapshot."

    def __init__(
        self,
        fetch_json: Callable[[str], dict[str, Any]] | None = None,
        pause_s: float = _PAUSE_S,
        *,
        deadline_s: float = DEADLINE_S,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self._fetch = fetch_json or _fetch_json_public
        self.pause_s = pause_s
        self.deadline_s = deadline_s
        self._monotonic = monotonic or time.monotonic
        self._requests = 0
        self._started = 0.0

    def _get(self, url: str) -> dict[str, Any]:
        failure: Exception | None = None
        for attempt in range(len(RETRY_BACKOFF_S) + 1):
            if self._monotonic() - self._started > self.deadline_s:
                raise VenueInstrumentError(f"the run passed its {self.deadline_s:.0f} s deadline")
            if attempt == 0 and self._requests and self.pause_s > 0:
                time.sleep(self.pause_s)
            self._requests += 1
            try:
                return self._fetch(url)
            except urllib.error.HTTPError as exc:
                if exc.code != 429 and exc.code < 500:
                    raise
                failure = exc
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                failure = exc
            if attempt < len(RETRY_BACKOFF_S):
                time.sleep(RETRY_BACKOFF_S[attempt])
        assert failure is not None
        raise failure

    def _walk(self, first: str, key: str, what: str) -> list[dict[str, Any]]:
        """Every entry of a cursor-paginated collection, read to its end, or an ERROR."""
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        url = first
        for _ in range(MAX_PAGES):
            body = self._get(url)
            if not isinstance(body, dict) or not isinstance(body.get(key), list):
                raise VenueInstrumentError(f"the {what} has no '{key}' list")
            page: list[Any] = body[key]
            if not all(isinstance(i, dict) for i in page):
                raise VenueInstrumentError(f"the {what} has a '{key}' entry that is not an object")
            items += page
            cursor = body.get("cursor")
            if cursor is None or cursor == "":
                return items
            if not isinstance(cursor, str):
                raise VenueInstrumentError(f"the {what} has a cursor that is not a string")
            if not page:
                raise VenueInstrumentError(f"the {what} has a cursor on an empty page")
            if cursor in seen:
                raise VenueInstrumentError(f"the {what} repeats a cursor")
            seen.add(cursor)
            url = f"{first}&cursor={urllib.parse.quote(cursor)}"
        raise VenueInstrumentError(f"the {what} ran past {MAX_PAGES} pages")

    def _listing(self, base: str) -> dict[str, dict[str, Any]]:
        entries = self._walk(
            f"{base}/series?category={urllib.parse.quote(_CATEGORY)}", "series", "series listing"
        )
        listing: dict[str, dict[str, Any]] = {}
        for s in entries:
            ticker, frequency = s.get("ticker"), s.get("frequency")
            if not isinstance(ticker, str) or not isinstance(frequency, str):
                raise VenueInstrumentError(
                    "the series listing has an entry with no string ticker or frequency"
                )
            if "HIGH" in ticker and frequency.lower() == "daily":
                listing[ticker] = s
        return listing

    def run(self) -> Iterable[Finding]:
        from sibyl.domains.weather import venue_stations as vs

        snapshot = vs.load_snapshot()
        base = snapshot["kalshi_base"]
        expected = snapshot["series"]
        captured = _instant(snapshot["captured_at"], "the snapshot's captured_at")
        self._requests = 0
        self._started = self._monotonic()

        listing = self._listing(base)
        if len(listing) < len(expected):
            raise VenueInstrumentError(
                f"the listing holds {len(listing)} daily-HIGH series, fewer than the "
                f"snapshot's {len(expected)}: not trusted"
            )

        # What the listing alone proves, BEFORE any markets request can fail.
        drift: dict[str, list[dict[str, Any]]] = {}
        quiet: dict[str, dict[str, Any]] = {}
        for ticker in sorted(expected):
            if ticker not in listing:
                drift[ticker] = [{"kind": "removed_series", "expected": ticker, "found": None}]
                continue
            want = sorted({n for n in expected[ticker]["settlement_sources"] if n})
            found = _source_names(listing[ticker])
            if found != want:
                drift[ticker] = [{"kind": "settlement_sources", "expected": want, "found": found}]

        open_series: set[str] = set()
        try:
            for ticker in sorted(listing):
                q = urllib.parse.quote(ticker)
                markets = self._walk(
                    f"{base}/markets?series_ticker={q}&status=open&limit={_OPEN_LIMIT}",
                    "markets",
                    f"open markets of {ticker}",
                )
                if not markets:
                    if ticker in expected:
                        newest = [
                            m
                            for m in self._walk(
                                f"{base}/markets?series_ticker={q}&limit={_NEWEST_LIMIT}",
                                "markets",
                                f"markets of {ticker}",
                            )
                            if _instant(m.get("close_time"), f"a {ticker} close_time") > captured
                        ]
                        quiet[ticker] = {
                            "kind": "no_open_market",
                            "expected": ticker,
                            "rules_read": len(newest),
                        }
                        self._record(drift, ticker, self._compare(vs, expected[ticker], newest))
                    continue
                open_series.add(ticker)
                if ticker not in expected:
                    new = {"kind": "new_series", "expected": None, "found": ticker}
                    self._record(drift, ticker, new)
                    continue
                self._record(drift, ticker, self._compare(vs, expected[ticker], markets))
        except Exception:
            # A drift already proven is real: report it before the failure ends the run.
            yield from self._findings(drift, quiet, snapshot, listing, open_series)
            raise

        findings = list(self._findings(drift, quiet, snapshot, listing, open_series))
        if not findings:
            findings = [
                Finding(
                    probe=self.name,
                    severity=Severity.OK,
                    headline=(
                        f"all {len(expected)} daily-HIGH series settle where the snapshot says"
                    ),
                    measured=self._measured(snapshot, listing, open_series),
                )
            ]
        yield from findings

    @staticmethod
    def _record(
        drift: dict[str, list[dict[str, Any]]], ticker: str, entry: dict[str, Any] | None
    ) -> None:
        if entry is not None:
            drift.setdefault(ticker, []).append(entry)

    @staticmethod
    def _compare(
        vs: Any, want_row: dict[str, Any], markets: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """The first way these legs' RULES differ from the snapshot's, or None."""
        want = vs.parse_rules(want_row["rules_primary"])
        want_template = vs.rules_template(want_row["rules_primary"])
        for m in markets:
            found = vs.parse_rules(m.get("rules_primary"))
            if found is None:
                return {"kind": "unparseable_rules", "expected": want, "found": None}
            if _folded(found) != _folded(want):  # case is spelling (#2397 round 3)
                return {"kind": "station_or_source", "expected": want, "found": found}
        for m in markets:
            template = vs.rules_template(m.get("rules_primary"))
            if (template or "").casefold() != (want_template or "").casefold():
                return {
                    "kind": "rules_wording_changed",
                    "expected": want_template,
                    "found": template,
                }
        for m in markets:
            agrees = vs.strike_agrees(m)
            if agrees is None:
                raise VenueInstrumentError(f"{m.get('ticker')}: a leg with no strike fields")
            if agrees is False:
                return {
                    "kind": "rules_strike_mismatch",
                    "expected": vs.strike_phrase(m.get("rules_primary")),
                    "found": [m.get(k) for k in ("strike_type", "floor_strike", "cap_strike")],
                }
        return None

    def _measured(
        self, snapshot: dict[str, Any], listing: dict[str, Any], open_series: set[str]
    ) -> dict[str, Any]:
        return {
            "series_checked": len(snapshot["series"]),
            "daily_high_series_listed": len(listing),
            "daily_high_series_open": len(open_series),
            "requests": self._requests,
            "snapshot_captured_at": snapshot["captured_at"],
        }

    def _findings(
        self,
        drift: dict[str, list[dict[str, Any]]],
        quiet: dict[str, dict[str, Any]],
        snapshot: dict[str, Any],
        listing: dict[str, Any],
        open_series: set[str],
    ) -> Iterator[Finding]:
        measured = self._measured(snapshot, listing, open_series)
        if drift:
            names = ", ".join(
                f"{t} ({'; '.join(d['kind'] + _detail(d) for d in ds)})"
                for t, ds in sorted(drift.items())
            )
            yield Finding(
                probe=self.name,
                severity=Severity.CRITICAL,
                headline=f"venue settlement rules DRIFTED on {len(drift)} series: {names}",
                measured=measured | {"drift_count": len(drift), "drift": drift},
                inferred=(
                    "The venue now settles these series somewhere, or on something, other "
                    "than the committed snapshot and the station table pinned to it."
                ),
                remedy=(
                    "Read the series' rules_primary on the venue, then re-capture "
                    "venue_rules_snapshot.json and update VENUE_STATIONS in one reviewed PR."
                ),
            )
        if quiet:
            unread = sorted(t for t, q in quiet.items() if not q["rules_read"])
            names = ", ".join(sorted(quiet))
            headline = f"{len(quiet)} snapshot series listed with no open market: {names}"
            if unread:
                headline += (
                    f"; no market closed since the snapshot to compare for {', '.join(unread)}"
                )
            yield Finding(
                probe=self.name,
                severity=Severity.WARN,
                headline=headline,
                measured=measured
                | {"drift_count": len(quiet), "drift": {t: [q] for t, q in quiet.items()}},
                inferred=(
                    "The venue lists these series but trades none of their markets today; "
                    "their settlement sources and the rules of every market closed since "
                    "the snapshot were still compared."
                ),
                remedy="Check whether the venue paused or retired the series.",
            )


# ══ The captured half (#2397, R4 B9): what each captured market said it settles on ══════
#
# The network half above reads the venue's CURRENT text once a day. Two things it cannot
# see are on our own record since migration 074, which keeps each capture's
# ``rules_primary`` verbatim (``venue_determination.venue_rules_primary``). Every clean
# capture is read, whatever its verdict, so OPEN markets count (round 1, K1).
#
# Each text is read as a contract IDENTITY (``rules_identity``, round 2, M1): the station
# phrase and its climate code, the WHOLE source phrase, the metric, the strike and the
# unit, from every wording the venue has used (the TWC era and the NWS era's four forms;
# 10,560 TRAIN markets parse, one identity per series). Spelling is normalised first, the
# same way the network half reads it (``venue_stations.normalise_rules_text``), and the
# identity is KEYS: station and source case folded with double quotes dropped, the strike
# as numbers, so typography (case, curly quotes, a zero-width space, "70 °", "69–70")
# never moves a term (round 3). Findings carry the raw text.
#
# - ONE MARKET OVER TIME (``requested_ticker``), every era, its own reference. The venue
#   may edit a market's rules mid-life (rule 7.2(a)) and its API serves only the current
#   text, so this is visible only in our captures.
#   - ``rules_changed_in_market`` (CRITICAL): a contract term moved, and the finding names
#     which (a station by its code when it has one).
#   - ``rules_changed_identity_unknown`` (CRITICAL): a text whose wording is unknown beside
#     one that parses, or two unknown wordings whose day/strike-masked templates differ.
#     An unknown wording is never reported as a moved station.
#   - ``rules_text_varied_in_market`` (WARN): any other difference (a month spelled two
#     ways, "recorded at" or "in", a city respelt around the same code, whitespace).
#     ``spelling_only`` marks a whitespace/NFC-only change.
# - AGAINST THE STATION TABLE, for a snapshot series whose target day is ON OR AFTER the
#   snapshot's UTC capture day, and only for captures FETCHED AT OR AFTER the snapshot was
#   read (round 2, M2: the table describes the venue from that read on):
#   - ``captured_terms_differ`` (CRITICAL): a climate code other than the table row's, a
#     source phrase not EQUAL to it ("The Weather Company, using AccuWeather" is not "The
#     Weather Company"), or a metric or unit other than the snapshot text's own (round 3).
#     A city respelt around the same code is not a move.
#   - ``captured_unparseable_rules`` (CRITICAL): a wording the identity parse does not know.
#   The cut moves with the table: an approved venue move re-captures the snapshot and
#   updates VENUE_STATIONS in one PR, so the old station's markets fall before the new
#   cut and never re-trip (round 1, K5; a test pins the snapshot's day to its read).
# - THE DAY (``rules_day_not_ticker_day``, CRITICAL, every market): a text naming a day
#   other than its ticker's, a single off-day capture or a day moving inside one market
#   (round 3). All 10,560 TRAIN texts name their ticker's day.
# - COVERAGE (WARN, never OK): no captured market was checked against the table, or a
#   table series has captures since the read on or after the cut and none carries rules.
#
# Every finding carries the texts it rests on, bounded: each clipped to
# ``_CAPTURED_TEXT_CHARS``, at most ``_CAPTURED_TEXTS`` per kind and series and
# ``_CAPTURED_TEXTS_TOTAL`` per finding, the rest counted (round 2, M5; round 3). Texts are
# deduplicated on the full text, never on the clipped one. Every market is named.
#
# PERSISTENCE: a finding reads the last 7 days of captures, and a market is re-captured
# while it is open and, once finalized, re-asked weekly for 45 days (#2460). So one
# market's varied texts keep the WARN up for as long as it keeps being captured, about 6-7
# weeks at most, and the WARN can come and go between runs as the market's captures enter
# and leave the window. It is a fact about the record, not a fault to clear.
#
# Not a settle, flip or look-1 gate (tau, 2026-10-01): the label is the venue's verdict,
# copied; a substitution moves the PRICER's station, which this pages about.
#
# FAIL CLOSED: the check not happening is ERROR, never OK:
# - a connection, query or missing-column error (074 not applied);
# - a clean capture with NULL rules fetched INSIDE the window after its series' first
#   capture that carried rules (round 1, K3: one transitional NULL ages out with the
#   window): the decode dropped it, the venue sent it as a non-string (the capture logs
#   that as a "scalar anomaly" naming ``rules_primary``), or a daemon runs pre-074 code;
# - an empty window, or one where no capture carries rules (the first run after deploy,
#   before a capture sweep, returns this);
# - a snapshot series' ticker naming no readable day.
# Proven drift and warnings are yielded first.
#
# INDEPENDENT of what it audits (ADR-031), as BEHAVIOUR: it reads the table directly, its
# clean-capture predicate and its identity and day parses are its own (the predicate
# pinned to the store's, the day to the weather parser's ``target_day_end``), and a test
# runs it with the audited parser's and store's entry points poisoned. Honestly stated:
# importing the station table runs the weather package's ``__init__``, which loads the
# weather model and with it ``sibyl.domains.weather.parser``; it is loaded, never called.
# Nothing from ``sibyl.reality`` is loaded.

#: How far back (by ``fetched_at``) a run looks for captured tickers. Every capture of a
#: ticker seen in the window is compared, older ones included.
CAPTURED_WINDOW = timedelta(days=7)
_CAPTURED_STATEMENT_TIMEOUT_MS = 30_000
#: How many markets an ERROR names; the count is whole.
_CAPTURED_NAMED = 10
#: A finding's texts are bounded (round 2, M5: a re-render storm wrote a 136 KB journal
#: line): each text clipped to this many characters, and this many texts per kind and
#: series, the rest counted in ``texts_omitted``. Every market is still named.
_CAPTURED_TEXT_CHARS = 500
_CAPTURED_TEXTS = 20
#: And this many texts per FINDING, across its kinds and series (round 3: a venue-wide
#: change would otherwise still write one large line).
_CAPTURED_TEXTS_TOTAL = 60

#: A CLEAN capture: the fetch succeeded and the venue echoed our ticker. Unlike the
#: store's usability predicate it does NOT require a verdict: an OPEN market
#: (``result=''``) carries its rules text too (round 1, K1). Copied, not imported (the
#: instrument must not depend on the code it audits); a test pins the store's
#: ``_USABLE_SQL`` to exactly this plus the two verdict clauses.
CAPTURED_CLEAN_SQL = """
    d.fetch_error IS NULL
    AND d.attachment = 'confirmed'
"""

CAPTURED_ROWS_SQL = f"""
SELECT d.requested_ticker AS ticker, d.fetched_at, d.venue_rules_primary AS rules
  FROM venue_determination d
 WHERE d.domain = 'weather'
   AND {CAPTURED_CLEAN_SQL}
   AND d.requested_ticker IN (
       SELECT w.requested_ticker
         FROM venue_determination w
        WHERE w.domain = 'weather'
          AND w.fetched_at >= %s
   )
 ORDER BY d.requested_ticker, d.fetched_at
"""

_MONTHS = {
    m: i
    for i, m in enumerate(
        ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"),
        start=1,
    )
}
_TICKER_DAY = re.compile(r"^[A-Z0-9]+-(?P<yy>\d{2})(?P<mon>[A-Z]{3})(?P<dd>\d{2})(?:-|$)")


def ticker_day(ticker: str) -> date | None:
    """The calendar day a daily weather ticker names (``KXHIGHCHI-26AUG14-B80.5`` ->
    2026-08-14), or None when it names none or an impossible one. The probe's own parse:
    pinned to ``weather.parser.target_day_end`` on the committed fixtures by a test."""
    m = _TICKER_DAY.match(ticker)
    month = _MONTHS.get(m["mon"]) if m else None
    if m is None or month is None:
        return None
    try:
        return date(2000 + int(m["yy"]), month, int(m["dd"]))
    except ValueError:
        return None


def normalised_rules(text: str) -> str:
    """The text with its SPELLING normalised, exactly as the network half reads it
    (``venue_stations.normalise_rules_text``: NFC, curly quotes and apostrophes folded,
    invisible format characters dropped, every whitespace run one space). Every word is
    kept."""
    from sibyl.domains.weather.venue_stations import normalise_rules_text

    return normalise_rules_text(text)


def _key(phrase: str) -> str:
    """A station or source as a KEY (round 3): case folded and double quotes dropped, so
    "The Weather Company", "the Weather Company" and a quoted "The Weather Company" are one
    source. Both halves compare through this."""
    return phrase.casefold().replace('"', "")


def _folded(parsed: tuple[str, ...] | None) -> tuple[str, ...] | None:
    """A parse as keys (``_key``), for the network half's comparison."""
    return None if parsed is None else tuple(_key(x) for x in parsed)


def _series(ticker: str) -> str:
    return ticker.split("-", 1)[0]


class RulesIdentity(NamedTuple):
    """The contract terms one ``rules_primary`` text settles on (round 2, M1): everything
    but the day, which rolls with every market (``rules_day`` reads it on its own). Every
    field is a KEY, compared, never shown: the findings carry the raw text (round 3)."""

    #: The phrase between "recorded at|in" and " for <day>", code included, case folded
    #: ("chicago (climdw)", "chicago midway, il").
    station: str
    #: The climate report code when the phrase names one ("CLIMDW"); None in the NWS era.
    cli_code: str | None
    #: The WHOLE source phrase after "according to" / "as reported by", never cut at a
    #: comma, case folded ("the weather company, using accuweather" is not "the weather
    #: company").
    source: str
    #: "max", "min" or "avg" ("maximum" and "highest" are one metric).
    metric: str
    #: The strike as NUMBERS: ("between", 80.0, 81.0), ("less", None, 76.0), ("greater",
    #: 83.0, None). "69-70", "69 - 70", "69–70" and "70 °" are one strike.
    strike: tuple[str, float | None, float | None]
    #: "F" unless the text says celsius.
    unit: str

    @property
    def station_key(self) -> str:
        """A station is its climate code when it has one: a city respelt around the same
        code is not a move."""
        return self.cli_code or self.station


_METRICS = {
    "maximum": "max",
    "highest": "max",
    "minimum": "min",
    "lowest": "min",
    "average": "avg",
    "mean": "avg",
}
#: Every wording the venue has used, both eras (the TWC snapshot and fixtures; the TRAIN
#: corpus's four NWS forms): "according to <source>" after the strike, or "as reported by
#: <source>" after the day. Anchored at both ends: any other wording is unknown, never a
#: guess.
_IDENTITY = re.compile(
    r"^If the (?P<metric>" + "|".join(_METRICS) + r") temperature "
    r"recorded (?:at|in) (?P<station>.+?) for [A-Z][a-z]{2,8} \d{1,2}, \d{4}"
    r"(?:, is (?P<strike_a>.+?)°(?P<unit_a> fahrenheit| celsius)? according to (?P<source_a>.+?)"
    r"| as reported by (?P<source_b>.+?), is (?P<strike_b>.+?)°(?P<unit_b> fahrenheit| celsius)?)"
    r", then the market resolves to Yes\.?$"
)
_STATION_CODE = re.compile(r"^(?P<city>.+?) ?\((?P<cli>CLI[A-Z]{3})\)$")
_N = r"-?\d+(?:\.\d+)?"
_STRIKE_TERMS = re.compile(
    rf"^(?:between (?P<a>{_N}) ?[-\u2013] ?(?P<b>{_N})"
    rf"|less than (?P<c>{_N})|greater than (?P<f>{_N}))$"
)
_TEXT_DAY = re.compile(r"\bfor (?P<mon>[A-Za-z]{3,9}) (?P<dd>\d{1,2}), (?P<yy>\d{4})\b")


def _strike_terms(phrase: str) -> tuple[str, float | None, float | None] | None:
    m = _STRIKE_TERMS.match(phrase.strip())
    if m is None:
        return None
    if m["a"] is not None:
        return "between", float(m["a"]), float(m["b"])
    if m["c"] is not None:
        return "less", None, float(m["c"])
    return "greater", float(m["f"]), None


def rules_day(text: str | None) -> date | None:
    """The day a ``rules_primary`` text names ("for Oct 1, 2026", "for June 09, 2026"), or
    None. The probe's own read, compared with the ticker's day (round 3)."""
    if not text:
        return None
    m = _TEXT_DAY.search(normalised_rules(text))
    month = _MONTHS.get(m["mon"][:3].upper()) if m else None
    if m is None or month is None:
        return None
    try:
        return date(int(m["yy"]), month, int(m["dd"]))
    except ValueError:
        return None


def rules_identity(text: str | None) -> RulesIdentity | None:
    """The :class:`RulesIdentity` of a ``rules_primary`` text, read after normalising its
    spelling, or None when its wording is not one the venue has used."""
    if not text:
        return None
    m = _IDENTITY.match(normalised_rules(text))
    if m is None:
        return None
    code = _STATION_CODE.match(m["station"])
    after_strike = m["source_a"] is not None
    unit = (m["unit_a"] if after_strike else m["unit_b"]) or ""
    strike = _strike_terms(m["strike_a"] if after_strike else m["strike_b"])
    if strike is None:
        return None
    return RulesIdentity(
        station=_key(m["station"]),
        cli_code=code["cli"] if code else None,
        source=_key(m["source_a"] if after_strike else m["source_b"]),
        metric=_METRICS[m["metric"]],
        strike=strike,
        unit="C" if "celsius" in unit else "F",
    )


def moved_fields(identities: Iterable[RulesIdentity]) -> list[str]:
    """Which contract terms differ among ``identities`` (the station by its code)."""
    ids = list(identities)
    keys = {
        "station": lambda i: i.station_key,
        "source": lambda i: i.source,
        "metric": lambda i: i.metric,
        "strike": lambda i: i.strike,
        "unit": lambda i: i.unit,
    }
    return [name for name, key in keys.items() if len({key(i) for i in ids}) > 1]


def _clip(text: str) -> str:
    over = len(text) - _CAPTURED_TEXT_CHARS
    return text if over <= 0 else f"{text[:_CAPTURED_TEXT_CHARS]}…[+{over} chars]"


class _CapturedReadOnly:
    """``fetch_all_dicts`` on one cursor inside the probe's read-only transaction."""

    def __init__(self, cur: Any) -> None:
        self._cur = cur

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        self._cur.execute(query, params)
        return [dict(r) for r in self._cur.fetchall()]


class VenueRulesCapturedProbe:
    """Did any captured market change its rules text, or name a station or source other
    than the table's? (#2397, R4 B9; the captured half of the venue-rules check.)"""

    name = "venue_rules_captured"
    summary = (
        "Captured weather markets' rules text (074) vs itself over time and vs the station table."
    )

    def __init__(
        self,
        db: Any | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = db
        self._clock = clock or (lambda: datetime.now(UTC))

    @contextmanager
    def _read_only(self) -> Iterator[Any]:
        """One read-only transaction with a statement timeout. A handle with no
        ``get_connection`` (a test's fake) is used as it is. Only a missing or unconfigured
        ``sibyl.db`` is a SKIP (a location, as for every DB probe); a connection that
        fails is ERROR: the check did not happen."""
        from sibyl.doctor.probes.ledger import _resolve_db

        db = _resolve_db(self._db)
        if not hasattr(db, "get_connection"):
            yield db
            return
        import psycopg2.extras

        with (
            db.get_connection() as conn,
            conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur,
        ):
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {_CAPTURED_STATEMENT_TIMEOUT_MS}")
            yield _CapturedReadOnly(cur)

    def run(self) -> Iterable[Finding]:
        from sibyl.civil import Basis, civil_day
        from sibyl.domains.weather import venue_stations as vs

        snapshot = vs.load_snapshot()
        # The cut's day is the snapshot's UTC capture day, a declared basis (ADR-029):
        # 2026-09-30T16:38:56Z is 2026-09-30 in every US zone too.
        read_at = _instant(snapshot["captured_at"], "the snapshot's captured_at")
        captured_on = civil_day(read_at, Basis.INTERNAL_UTC)
        #: The metric and unit each table series settles on, from the snapshot's own text
        #: (round 3: the table rows hold the station and the source only).
        terms = {s: rules_identity(r["rules_primary"]) for s, r in snapshot["series"].items()}
        unread = sorted(s for s in vs.VENUE_STATIONS if terms.get(s) is None)
        if unread:
            raise VenueInstrumentError(
                f"the snapshot's text for {', '.join(unread)} has no readable identity"
            )
        since = self._clock() - CAPTURED_WINDOW
        with self._read_only() as ro:
            rows = ro.fetch_all_dicts(CAPTURED_ROWS_SQL, (since,))
        yield from self._judge(vs, rows, since, captured_on, read_at, terms)

    def _judge(
        self,
        vs: Any,
        rows: list[dict[str, Any]],
        since: datetime,
        captured_on: date,
        read_at: datetime,
        terms: dict[str, RulesIdentity | None],
    ) -> Iterator[Finding]:
        self._listed: dict[tuple[int, str, str, str], set[str]] = {}
        self._stored: dict[int, int] = {}
        texts: dict[str, set[str]] = {}
        #: Texts of captures fetched AT OR AFTER the snapshot was read (round 2, M2): only
        #: those are compared with the table, which describes the venue from that read on.
        texts_since_read: dict[str, set[str]] = {}
        fetched_since_read: set[str] = set()
        first_rules: dict[str, datetime] = {}
        for r in rows:
            series = _series(r["ticker"])
            if r["fetched_at"] >= read_at:
                fetched_since_read.add(r["ticker"])
            if r["rules"] is not None:
                texts.setdefault(r["ticker"], set()).add(r["rules"])
                if r["fetched_at"] >= read_at:
                    texts_since_read.setdefault(r["ticker"], set()).add(r["rules"])
                if series not in first_rules or r["fetched_at"] < first_rules[series]:
                    first_rules[series] = r["fetched_at"]
        regressed = sorted(
            {
                r["ticker"]
                for r in rows
                if r["rules"] is None
                and r["fetched_at"] >= since
                and (first := first_rules.get(_series(r["ticker"]))) is not None
                and r["fetched_at"] > first
            }
        )
        in_window = [r for r in rows if r["fetched_at"] >= since]

        drift: dict[str, list[dict[str, Any]]] = {}
        varied: dict[str, list[dict[str, Any]]] = {}
        undated: list[str] = []
        on_or_after_cut: dict[str, int] = {}
        checked_in: dict[str, int] = {}
        for ticker in sorted({r["ticker"] for r in rows}):
            series = _series(ticker)
            own = texts.get(ticker, set())
            if len(own) > 1:
                self._in_market(vs, drift, varied, series, ticker, own)
            named_day = ticker_day(ticker)
            off_day = {t for t in own if (d := rules_day(t)) is not None and d != named_day}
            if named_day is not None and off_day:
                self._add(
                    drift, series, "rules_day_not_ticker_day", ticker, off_day,
                    expected=named_day.isoformat(),
                    found=sorted({str(rules_day(t)) for t in off_day}),
                )  # fmt: skip
            row = vs.VENUE_STATIONS.get(series)
            if row is None:
                continue
            day = ticker_day(ticker)
            if day is None:
                undated.append(ticker)
                continue
            if day < captured_on or ticker not in fetched_since_read:
                continue
            on_or_after_cut[series] = on_or_after_cut.get(series, 0) + 1
            since_read = texts_since_read.get(ticker, set())
            if not since_read:
                continue
            checked_in[series] = checked_in.get(series, 0) + 1
            snap = terms[series]
            assert snap is not None  # run() refuses a table series whose snapshot is unread
            want = [row.cli_code, _key(row.source), snap.metric, snap.unit]
            for text in sorted(since_read):
                got = rules_identity(text)
                if got is None:
                    self._add(
                        drift, series, "captured_unparseable_rules", ticker, {text},
                        expected=want,
                    )  # fmt: skip
                    continue
                found = [got.cli_code, got.source, got.metric, got.unit]
                moved = [
                    name
                    for name, w, g in zip(("station", "source", "metric", "unit"), want, found)
                    if w != g
                ]
                if moved:
                    self._add(
                        drift, series, "captured_terms_differ", ticker, {text},
                        expected=want, found=[found], moved=moved,
                    )  # fmt: skip
        checked = sum(checked_in.values())
        unchecked = sorted(s for s in on_or_after_cut if not checked_in.get(s))

        measured: dict[str, Any] = {
            "captures_read": len(rows),
            "captures_in_window": len(in_window),
            "captures_in_window_with_rules": sum(r["rules"] is not None for r in in_window),
            "tickers_with_rules": len(texts),
            "tickers_checked_against_the_table": checked,
            "window_days": CAPTURED_WINDOW.days,
            "snapshot_captured_on": captured_on.isoformat(),
        }
        if drift:
            yield Finding(
                probe=self.name,
                severity=Severity.CRITICAL,
                headline=(f"captured venue rules DRIFTED on {len(drift)} series: {_named(drift)}"),
                measured=measured | {"drift_count": len(drift), "drift": drift},
                inferred=(
                    "A captured market's station or source changed during its life, or a "
                    "market settling on or after the snapshot's day names a station or "
                    "source other than the station table's. The label is the venue's and is "
                    "unaffected; the pricer's station may be wrong."
                ),
                remedy=_REMEDY,
            )
        if varied:
            yield Finding(
                probe=self.name,
                severity=Severity.WARN,
                headline=(
                    f"captured rules text VARIED within a market, station and source "
                    f"unchanged, on {len(varied)} series: {_named(varied)}"
                ),
                measured=measured | {"varied_count": len(varied), "varied": varied},
                inferred=(
                    "One market was captured with two texts that name the same station and "
                    "source (a spelling, wording or whitespace change). Benign until shown "
                    "otherwise; the texts are attached."
                ),
                remedy=_REMEDY,
            )
        if in_window and (not checked or unchecked):
            yield Finding(
                probe=self.name,
                severity=Severity.WARN,
                headline=(
                    f"{checked} captured market(s) on or after the snapshot's day were "
                    f"checked against the station table"
                    + (
                        f"; table series with such captures but no rules text: "
                        f"{', '.join(unchecked)}"
                        if unchecked
                        else ""
                    )
                ),
                measured=measured | {"unchecked_series": len(unchecked)},
                inferred="A check over nothing is not a pass: the station table was not tested.",
                remedy=(
                    "Check that the weather books are capturing markets on or after the "
                    "snapshot's day, and that their captures carry rules_primary."
                ),
            )
        if regressed:
            raise VenueInstrumentError(
                f"{len(regressed)} captured market(s) have a clean capture INSIDE the window "
                f"with NO rules text after their series' first capture that carried it: the "
                f"decode dropped it, the venue sent rules_primary as a non-string (the capture "
                f"logs a 'scalar anomaly' naming it), or a daemon runs code older than "
                f"migration 074 (restart it): {', '.join(regressed[:_CAPTURED_NAMED])}"
            )
        if not in_window:
            raise VenueInstrumentError(
                f"no clean weather capture in the last {CAPTURED_WINDOW.days} days: "
                f"nothing was checked (the capture path is not running, or not writing here)"
            )
        if not measured["captures_in_window_with_rules"]:
            raise VenueInstrumentError(
                f"{len(in_window)} clean weather capture(s) in the last "
                f"{CAPTURED_WINDOW.days} days and none carries rules text: the capture "
                f"does not record it (before migration 074's first capture sweep, or the "
                f"decode dropped it)"
            )
        if undated:
            raise VenueInstrumentError(
                f"{len(undated)} captured ticker(s) of a snapshot series name no readable "
                f"day: {', '.join(undated[:_CAPTURED_NAMED])}"
            )
        if not drift and not varied and checked and not unchecked:
            yield Finding(
                probe=self.name,
                severity=Severity.OK,
                headline=(
                    f"{len(texts)} captured weather markets each kept one station and source; "
                    f"the {checked} on or after the snapshot's day name the table's"
                ),
                measured=measured,
            )

    def _in_market(
        self,
        vs: Any,
        drift: dict[str, list[dict[str, Any]]],
        varied: dict[str, list[dict[str, Any]]],
        series: str,
        ticker: str,
        own: set[str],
    ) -> None:
        """One market's texts against each other (round 2, M1). A moved contract term is
        CRITICAL and named; a text whose wording is unknown, beside one that parses or
        another unknown wording, is a DISTINCT CRITICAL (never "a moved station"); anything
        else is the named spelling/wording WARN."""
        ids = {t: rules_identity(t) for t in own}
        parsed = {i for i in ids.values() if i is not None}
        unknown = [t for t, i in ids.items() if i is None]
        critical = False
        if unknown and (
            parsed or len({vs.rules_template(normalised_rules(t)) for t in unknown}) > 1
        ):
            self._add(drift, series, "rules_changed_identity_unknown", ticker, own)
            critical = True
        moved = moved_fields(parsed)
        if moved:
            found = sorted(list(i) for i in parsed)
            self._add(
                drift, series, "rules_changed_in_market", ticker, own, found=found, moved=moved
            )
            critical = True
        if not critical:
            spelling_only = len({normalised_rules(t) for t in own}) == 1
            self._add(
                varied, series, "rules_text_varied_in_market", ticker, own,
                spelling_only=spelling_only,
            )  # fmt: skip

    def _add(
        self,
        store: dict[str, list[dict[str, Any]]],
        series: str,
        kind: str,
        ticker: str,
        texts: set[str],
        *,
        expected: Any = None,
        found: list[Any] | None = None,
        moved: list[str] | None = None,
        spelling_only: bool | None = None,
    ) -> None:
        entries = store.setdefault(series, [])
        entry = next((d for d in entries if d["kind"] == kind), None)
        if entry is None:
            entry = {
                "kind": kind,
                "expected": expected,
                "found": [],
                "moved": [],
                "tickers": [],
                "texts": {},
                "texts_omitted": 0,
            }
            entries.append(entry)
        if ticker not in entry["tickers"]:
            entry["tickers"].append(ticker)
        for f in found or []:
            if f not in entry["found"]:
                entry["found"].append(f)
        for m in moved or []:
            if m not in entry["moved"]:
                entry["moved"].append(m)
        # Deduplicated on the FULL text (round 3: two texts that clip alike are two texts);
        # bounded per kind and series, and per finding.
        seen = self._listed.setdefault((id(store), series, kind, ticker), set())
        for text in sorted(texts):
            if text in seen:
                continue
            seen.add(text)
            in_entry = sum(len(v) for v in entry["texts"].values())
            if (
                in_entry >= _CAPTURED_TEXTS
                or self._stored.get(id(store), 0) >= _CAPTURED_TEXTS_TOTAL
            ):
                entry["texts_omitted"] += 1
                continue
            entry["texts"].setdefault(ticker, []).append(_clip(text))
            self._stored[id(store)] = self._stored.get(id(store), 0) + 1
        if spelling_only is not None:
            entry.setdefault("spelling_only", []).append(spelling_only)


_REMEDY = (
    "Read the named markets' rules_primary (attached, and SELECT requested_ticker, "
    "fetched_at, venue_rules_primary FROM venue_determination WHERE requested_ticker = "
    "'<ticker>' ORDER BY fetched_at), then, if the venue moved, re-capture "
    "venue_rules_snapshot.json and update VENUE_STATIONS in one reviewed PR."
)


def _named(store: dict[str, list[dict[str, Any]]]) -> str:
    return ", ".join(
        s + " (" + "; ".join(f"{d['kind']}: {len(d['tickers'])} market(s)" for d in ds) + ")"
        for s, ds in sorted(store.items())
    )
