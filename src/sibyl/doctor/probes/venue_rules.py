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
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from typing import Any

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
            if found != want:
                return {"kind": "station_or_source", "expected": want, "found": found}
        for m in markets:
            template = vs.rules_template(m.get("rules_primary"))
            if template != want_template:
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
