"""Does the venue still settle each daily-HIGH series where our table says? (weather v4, R4)

THE INCIDENT THIS WOULD HAVE CAUGHT. Between events 26AUG13 and 26AUG14, every Kalshi
daily-temperature series stopped settling on the NWS climate report and started settling
on "The Weather Company" at a named climate station. The repo's own fixture records the
switch (``tests/unit/reality/fixtures/kxhighchi_26aug13_26aug14.json``), and nothing
noticed for weeks. The same read showed Chicago settling at Midway (``CLIMDW``) while our
fetchers read O'Hare. ADR-031: every gate here compares code to code, and a wrong event
stays invisible until something reads the venue. This probe is that read, daily.

WHAT IT READS. Public, unauthenticated GETs: one listing of the Climate and Weather series,
then one open market per daily-HIGH series (its ``rules_primary``), paced at least
``pause_s`` (1.2 s) apart. That is about 57 requests, about 70 seconds, from the doctor
digest. A daily-HIGH series is any DAILY series whose ticker contains ``HIGH``, not only
the ``KXHIGH`` prefix. The venue also lists legacy shells (HIGHNY and similar, whose
events it serves under the KX series) and retired or alternate names (KXDENHIGH,
KXHOUHIGH, KXDVHIGH). They have no open market today (the snapshot records that), so none
pages; if one reopens, it is a new series.

No API key is used, so it spends none of the trading account's authenticated token
budget (docs.kalshi.com/getting_started/rate_limits, read 2026-09-30, documents budgets
for authenticated requests only).

WHAT IT COMPARES, against ``venue_rules_snapshot.json`` (the snapshot the station table
is pinned to), per series:
- the station's city, CLI code and source parsed from ``rules_primary``;
- the series' ``settlement_sources``;
- the set of daily-HIGH series with an open market.

Any difference is CRITICAL: a changed code, source or city; text it cannot parse; a
snapshot series with no open market; or a daily-HIGH series that is open but not in the
snapshot. A market roll (a new day, a new strike) parses to the same station and is not
drift. A failed fetch raises, so the run records ERROR (the instrument broke), never a pass.

READ-ONLY. No writes anywhere. The table is imported inside ``run()``, never at module
import, because the doctor is imported at every CLI start and the weather package loads
the model.
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from typing import Any

from sibyl.doctor.probe import Finding, Severity

_CATEGORY = "Climate and Weather"
_USER_AGENT = "sibyl-doctor-venue-rules/1.0 (read-only)"
_TIMEOUT_S = 20


def _fetch_json_public(url: str) -> dict[str, Any]:
    """An unauthenticated GET. No Authorization header, ever."""
    req = urllib.request.Request(
        url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
        body: dict[str, Any] = json.loads(resp.read())
    return body


class VenueRulesProbe:
    name = "venue_rules"
    summary = "The venue's daily-HIGH settlement station and source vs the committed snapshot."

    def __init__(
        self,
        fetch_json: Callable[[str], dict[str, Any]] | None = None,
        pause_s: float = 1.2,
    ) -> None:
        self._fetch = fetch_json or _fetch_json_public
        self.pause_s = pause_s
        self._requests = 0

    def _get(self, url: str) -> dict[str, Any]:
        if self._requests and self.pause_s > 0:
            time.sleep(self.pause_s)
        self._requests += 1
        return self._fetch(url)

    def run(self) -> Iterable[Finding]:
        from sibyl.domains.weather import venue_stations as vs

        snapshot = vs.load_snapshot()
        base = snapshot["kalshi_base"]
        expected = snapshot["series"]
        self._requests = 0

        listing: dict[str, dict[str, Any]] = {}
        cursor = ""
        while True:
            url = f"{base}/series?category={urllib.parse.quote(_CATEGORY)}"
            if cursor:
                url += f"&cursor={urllib.parse.quote(cursor)}"
            page = self._get(url)
            for s in page.get("series") or []:
                ticker = str(s.get("ticker") or "")
                if "HIGH" in ticker and s.get("frequency") == "daily":
                    listing[ticker] = s
            cursor = page.get("cursor") or ""
            if not cursor:
                break

        drift: dict[str, dict[str, Any]] = {}
        open_series: set[str] = set()
        for ticker in sorted(listing):
            markets = (
                self._get(
                    f"{base}/markets?series_ticker={urllib.parse.quote(ticker)}&status=open&limit=1"
                ).get("markets")
                or []
            )
            if not markets:
                continue
            open_series.add(ticker)
            if ticker not in expected:
                drift[ticker] = {"kind": "new_series", "expected": None, "found": ticker}
                continue
            want = vs.parse_rules(expected[ticker]["rules_primary"])
            found = vs.parse_rules(markets[0].get("rules_primary"))
            if found is None:
                drift[ticker] = {"kind": "unparseable_rules", "expected": want, "found": None}
                continue
            if found != want:
                drift[ticker] = {"kind": "station_or_source", "expected": want, "found": found}
                continue
            sources = [
                str(x.get("name")) for x in (listing[ticker].get("settlement_sources") or [])
            ]
            if sources != expected[ticker]["settlement_sources"]:
                drift[ticker] = {
                    "kind": "settlement_sources",
                    "expected": expected[ticker]["settlement_sources"],
                    "found": sources,
                }
        for ticker in sorted(set(expected) - open_series):
            drift[ticker] = {"kind": "removed_series", "expected": ticker, "found": None}

        measured: dict[str, Any] = {
            "series_checked": len(expected),
            "daily_high_series_listed": len(listing),
            "daily_high_series_open": len(open_series),
            "requests": self._requests,
            "snapshot_captured_at": snapshot["captured_at"],
        }
        if not drift:
            yield Finding(
                probe=self.name,
                severity=Severity.OK,
                headline=(f"all {len(expected)} daily-HIGH series settle where the snapshot says"),
                measured=measured,
            )
            return
        names = ", ".join(f"{t} ({d['kind']})" for t, d in sorted(drift.items()))
        yield Finding(
            probe=self.name,
            severity=Severity.CRITICAL,
            headline=f"venue settlement rules DRIFTED on {len(drift)} series: {names}",
            measured=measured | {"drift_count": len(drift), "drift": drift},
            inferred=(
                "The venue now settles these series somewhere, or on something, other than "
                "the committed snapshot and the station table pinned to it."
            ),
            remedy=(
                "Read the series' rules_primary on the venue, then re-capture "
                "venue_rules_snapshot.json and update VENUE_STATIONS in one reviewed PR."
            ),
        )
