"""v4-next forward capture, Kalshi-free (V4_NEXT_PLAN §3a and E4): the pure half.

Sources are LABELS and observations only; no venue price is read here.

- IEM's NWS CLI, ``json/cli.py?station=K…&year=Y`` (one station-year per request), is the
  official climate-day high per station-day. The NWS product id comes with it.
- IEM's ASOS archive, ``asos.py`` with ``data=metar`` (the falsifier's own request shape),
  supplies every METAR in the station's climate day: 00:00-24:00 local STANDARD time, as
  ``climate_day.climate_day_utc`` defines it.
- IEM's AFOS list, ``api/1/nws/afos/list.json?pil=CLI&date=D+1`` (ONE request for every CLI
  product issued that UTC day), lists each station's CLI products issued in the MORNING after
  day D (``cli_morning_issuances``). The venue settled KXHIGHMIA 2026-08-29 on the first of two
  such issuances (90, then 85; E4, #2445). Whether a second morning issuance is a correction is
  NOT classified here: that needs the product text, and the AFOS ids are durable at IEM, so it
  can be fetched later in a batch.
- ``cli_high`` is IEM's LATEST issuance for the day (``json/cli.py`` keeps one row per day).
- gmk's ``venue_determination`` (read-only) holds the venue's ``expiration_value``. It covers
  5 series only (CHI, DEN, LAX, MIA, NY) from 2026-09-17. Only a row whose status is DECIDED
  (``finalized`` or ``determined``) with a non-empty value counts: on gmk, 2026-10-02, every
  ``active``/``closed`` row has an empty value, and so do some decided ones.

THE METAR DAY MAX is the maximum over the climate day's readings: the T-group in tenths of °C
where present, otherwise whole °C (``metar.temp_c``), in °F. It is rounded half-up to whole
°F for comparison with the CLI, which reports whole °F. Also kept:
- the 24-hour max group ``4snTTTsnTTT``, which ASOS reports at midnight LST, from the report
  nearest the climate day's end (within 60 min);
- the largest gap between consecutive readings, including from the window's start and to its
  end. A long gap is how a sensor outage shows.
"""

from __future__ import annotations

import bisect
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta

from sibyl.research.weather_v4 import metar
from sibyl.research.weather_v4.climate_day import climate_day_utc
from sibyl.research.weather_v4.stations import STATIONS, Station

CLI_URL = "https://mesonet.agron.iastate.edu/json/cli.py"
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
AFOS_URL = "https://mesonet.agron.iastate.edu/api/1/nws/afos/list.json"
#: The CLI for day D is issued after the station's LST day ends, in the early morning local
#: of D+1; the same PIL issued later on D+1 is D+1's own afternoon preliminary, and one issued
#: on D before the LST day ends is D's evening preliminary. 17:00Z is 13:00 EDT / 12:00 EST and
#: 10:00 PDT / 09:00 PST. MEASURED on the 2026-08-30 AFOS list only (EDT/PDT): every morning
#: issuance before it, every afternoon one after. A winter (EST/PST) real-bytes check is a
#: follow-up after 2026-11-01.
MORNING_END_UTC = time(17, 0)
T24_WINDOW = timedelta(minutes=60)
_T24 = re.compile(r"(?:^|\s)4([01])(\d{3})([01])(\d{3})(?=\s|$)")


def cli_url(icao: str, year: int) -> str:
    return f"{CLI_URL}?station={icao}&year={year}"


def afos_url(issued: date) -> str:
    return f"{AFOS_URL}?pil=CLI&date={issued.isoformat()}"


def cli_pil(station: Station) -> str:
    """The station's NWS CLI product id, e.g. KMIA → CLIMIA (all 20 seen in the AFOS list)."""
    return "CLI" + station.icao[1:]


def cli_morning_issuances(payload: Mapping, day: date) -> dict[str, list[str]]:
    """Per CLI PIL of the 20 stations, the products that report ``day``: entered in
    ``[the station's LST day end, (day+1) 17:00Z)``. The lower bound is PER STATION (#2472 H1):
    a product entered before the station's own climate day ends is that day's evening
    preliminary, not a report of the finished day. Other PILs are ignored."""
    upper = datetime.combine(day + timedelta(days=1), MORNING_END_UTC, tzinfo=UTC)
    lower = {cli_pil(st): climate_day_utc(st.tz, day)[1] for st in STATIONS}
    out: dict[str, list[str]] = {}
    for r in payload["data"]:
        pil = r["pil"]
        if pil not in lower:
            continue
        entered = datetime.fromisoformat(r["entered"].replace("Z", "+00:00"))
        if lower[pil] <= entered < upper:
            out.setdefault(pil, []).append(r["product_id"])
    return {k: sorted(v) for k, v in out.items()}


def round_half_up(x: float) -> int:
    return math.floor(x + 0.5)


def c_to_f(c: float) -> float:
    return c * 9 / 5 + 32


def span_window(
    days: Sequence[date], stations: Iterable[Station] = STATIONS
) -> tuple[datetime, datetime]:
    """``[start, end)`` in UTC covering every station's climate day for every day in ``days``."""
    sts = list(stations)
    start = min(climate_day_utc(s.tz, min(days))[0] for s in sts)
    end = max(climate_day_utc(s.tz, max(days))[1] for s in sts)
    return start, end


def cli_rows(payload: Mapping) -> dict[str, dict]:
    """IEM's CLI year JSON → ``{valid: {high, high_time, product}}``. A non-numeric high
    (IEM writes "M" for missing) is None."""
    out: dict[str, dict] = {}
    for row in payload["results"]:
        high = row.get("high")
        out[row["valid"]] = {
            "high": high if isinstance(high, int | float) and not isinstance(high, bool) else None,
            "high_time": row.get("high_time"),
            "product": row.get("product"),
        }
    return out


def t24_max_c(text: str) -> float | None:
    """The 24-hour max group's °C from a METAR's remarks, or None."""
    _, _, remarks = text.partition(" RMK")
    g = _T24.search(remarks)
    if not g:
        return None
    v = int(g[2]) / 10
    return -v if g[1] == "1" else v


Row = tuple[str, datetime, str]  # (iem_id, obs_utc, metar_text)


def index_rows(rows: Iterable[Row]) -> dict[str, list[Row]]:
    """Rows grouped by IEM id, each list sorted by observation time (``metar_day``'s input)."""
    out: dict[str, list[Row]] = {}
    for r in rows:
        out.setdefault(r[0], []).append(r)
    for v in out.values():
        v.sort(key=lambda r: r[1])
    return out


def metar_day(rows: Sequence[Row], station: Station, day: date) -> dict:
    """One station's climate-day summary from its ``index_rows`` list (sorted by obs)."""
    start, end = climate_day_utc(station.tz, day)
    temps: list[tuple[datetime, float, bool]] = []
    t24: tuple[timedelta, float, bool] | None = None
    chosen: dict[datetime, tuple[float, bool, bool]] = {}  # obs -> (temp_c, tenths, is_cor)
    keys = [r[1] for r in rows]
    lo = bisect.bisect_left(keys, start - T24_WINDOW)
    hi = bisect.bisect_right(keys, end + T24_WINDOW)
    for sid, obs, text in rows[lo:hi]:
        if sid != station.iem_id:
            continue
        g = t24_max_c(text)
        if g is not None and abs(obs - end) <= T24_WINDOW:
            cand = (abs(obs - end), g, " COR " in f" {text} ")
            # nearest the day's end wins; at the same distance a COR replaces the original
            if t24 is None or cand[0] < t24[0] or (cand[0] == t24[0] and cand[2] and not t24[2]):
                t24 = cand
        if not (start <= obs < end):
            continue
        t = metar.temp_c(text)
        if t is None:
            continue
        cor = " COR " in f" {text} "
        if obs not in chosen or (cor and not chosen[obs][2]):  # a same-minute COR wins
            chosen[obs] = (t[0], t[1], cor)
    temps = sorted((obs, c, tenths) for obs, (c, tenths, _) in chosen.items())
    stamps = [start] + [t[0] for t in temps] + [end]
    gap = max((b - a for a, b in zip(stamps, stamps[1:], strict=False)), default=end - start)
    top = max(temps, key=lambda t: t[1]) if temps else None
    return {
        "n": len(temps),
        "n_tgroup": sum(1 for t in temps if t[2]),
        "max_f": None if top is None else round(c_to_f(top[1]), 2),
        "max_f_round": None if top is None else round_half_up(c_to_f(top[1])),
        "max_obs": None if top is None else f"{top[0]:%Y-%m-%dT%H:%MZ}",
        "max_gap_min": int(gap.total_seconds() // 60),
        "t24_max_f_round": None if t24 is None else round_half_up(c_to_f(t24[1])),
    }


def event_suffix(day: date) -> str:
    """Kalshi's event date token, e.g. 2026-10-02 → ``26OCT02``."""
    # ``day`` is already the contract's civil day; this only spells it (no instant is coerced).
    return f"{day.year % 100:02d}{_MONTHS[day.month - 1]}{day.day:02d}"


VENUE_DECIDED = frozenset({"finalized", "determined"})


def _venue_rows(tsv: str, day: date) -> dict[str, list[tuple[str, str]]]:
    """Per series, the (status, value) of each of ``day``'s legs."""
    out: dict[str, list[tuple[str, str]]] = {}
    tok = f"-{event_suffix(day)}-"
    for line in tsv.splitlines():
        parts = line.split("|")
        if len(parts) < 4 or tok not in parts[0]:
            continue
        out.setdefault(parts[0].split("-", 1)[0], []).append((parts[1].strip(), parts[3].strip()))
    return out


def venue_values(tsv: str, day: date) -> dict[str, list[str]]:
    """``venue_determination`` rows (ticker, status, result, expiration_value) → per series the
    sorted distinct non-empty values of that day's DECIDED legs (``[]`` until one decides)."""
    return {
        series: sorted({v for status, v in rows if status in VENUE_DECIDED and v})
        for series, rows in sorted(_venue_rows(tsv, day).items())
    }


def venue_decided(tsv: str, day: date) -> bool:
    """True when ``day`` has venue rows and EVERY series present has a decided, non-empty value.
    The capture's SUMMARY reads it as OK (True) vs PENDING (False); the venue is re-read every
    run either way (#2472 round 3)."""
    values = venue_values(tsv, day)
    return bool(values) and all(values.values())


def join_day(
    day: date,
    cli: Mapping[str, Mapping[str, dict]],
    metar_rows: Mapping[str, Sequence[Row]],
    venue: Mapping[str, list[str]] | None,
    afos: Mapping[str, list[str]] | None = None,
) -> dict:
    """The per-station join for one day. ``cli`` maps ICAO → its ``cli_rows``;
    ``metar_rows`` is ``index_rows``'s output."""
    out = []
    for st in STATIONS:
        c = cli.get(st.icao, {}).get(day.isoformat())
        m = metar_day(metar_rows.get(st.iem_id, []), st, day)
        v = None if venue is None else venue.get(st.series)
        high = None if c is None else c["high"]
        out.append(
            {
                "series": st.series,
                "icao": st.icao,
                "cli_high": high,
                "cli_high_time": None if c is None else c["high_time"],
                "cli_product": None if c is None else c["product"],
                **{f"metar_{k}": val for k, val in m.items()},
                "cli_minus_metar": (
                    None if high is None or m["max_f_round"] is None else high - m["max_f_round"]
                ),
                "venue_values": v,
                "cli_morning_issuances": (
                    None
                    if afos is None
                    else {"count": len(afos.get(cli_pil(st), [])), "ids": afos.get(cli_pil(st), [])}
                ),
            }
        )
    return {"day": day.isoformat(), "stations": out}
