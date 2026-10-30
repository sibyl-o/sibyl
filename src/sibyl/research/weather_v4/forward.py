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
  ``active``/``closed`` row has an empty value, and so do some decided ones. A decided value
  is a number, except KXHIGHLAX-26OCT22's bracket LABEL "70° to 71°" (finalized 2026-10-27
  after a held expiration): :func:`read_venue_value` reads a 'between' label as the closed
  interval it names, and anything else as ``unparsed``, never a guessed number.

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
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sibyl.doctor.probes.venue_rules import rules_identity  # the one rules-text parser (R4)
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
#: A decided value the venue wrote as a NUMBER ("74.00", "80").
_SCALAR = re.compile(r"-?\d+(?:\.\d+)?")
#: A decided value the venue wrote as the YES rung's bracket LABEL, its ``yes_sub_title``
#: "a° to b°". Seen once: KXHIGHLAX-26OCT22, finalized 2026-10-27 16:46Z after a held
#: expiration, ``expiration_value`` "70° to 71°" on all 6 rungs, YES on B70.5 (floor 70, cap
#: 71). A 'between' bracket settles YES on floor <= high <= cap in whole °F, so the label is
#: the closed interval [a, b]: the settled high is somewhere inside it, never a number.
_LABEL = re.compile(r"(-?\d+)° to (-?\d+)°")
#: A 'between' rung's bounds in the venue's own rules text ("... is between 70-71° ..."); any
#: case, as the verdict exports' geometry (``r ~* 'between'``).
_RULES_BETWEEN = re.compile(r"\bbetween (-?\d+)-(-?\d+)°", re.IGNORECASE)


@dataclass(frozen=True)
class VenueValue:
    """One decided venue value, read only as far as the venue states it: ``scalar`` (``lo`` ==
    ``hi``, the number), ``interval`` (the closed ``[lo, hi]`` of a 'between' label) or
    ``unparsed`` (anything else; ``lo`` / ``hi`` None, never guessed)."""

    raw: str
    kind: str
    lo: Decimal | None = None
    hi: Decimal | None = None


def read_venue_value(raw: str) -> VenueValue:
    """``raw`` as a :class:`VenueValue` (whole-string matches only)."""
    if _SCALAR.fullmatch(raw):
        return VenueValue(raw, "scalar", Decimal(raw), Decimal(raw))
    m = _LABEL.fullmatch(raw)
    if m and int(m.group(1)) <= int(m.group(2)):
        return VenueValue(raw, "interval", Decimal(m.group(1)), Decimal(m.group(2)))
    return VenueValue(raw, "unparsed")


def _venue_ticker_legs(tsv: str, day: date) -> dict[str, list[tuple[str, str, str, str, str]]]:
    """Per series, the (ticker, status, result, value, rules_primary) of each of ``day``'s
    legs. A file written before the rules column (4 fields) has rules ``""``."""
    out: dict[str, list[tuple[str, str, str, str, str]]] = {}
    tok = f"-{event_suffix(day)}-"
    for line in tsv.splitlines():
        parts = line.split("|")
        if len(parts) < 4 or tok not in parts[0]:
            continue
        rules = parts[4].strip() if len(parts) > 4 else ""
        out.setdefault(parts[0].split("-", 1)[0], []).append(
            (parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip(), rules)
        )
    return out


def _venue_legs(tsv: str, day: date) -> dict[str, list[tuple[str, str, str, str]]]:
    """Per series, the (status, result, value, rules_primary) of each of ``day``'s legs."""
    return {s: [leg[1:] for leg in legs] for s, legs in _venue_ticker_legs(tsv, day).items()}


def _venue_rows(tsv: str, day: date) -> dict[str, list[tuple[str, str]]]:
    """Per series, the (status, value) of each of ``day``'s legs."""
    return {s: [(st, v) for st, _, v, _ in legs] for s, legs in _venue_legs(tsv, day).items()}


def venue_yes_bounds(tsv: str, day: date) -> dict[str, list[tuple[int, int]]]:
    """Per series, the sorted distinct ``(floor, cap)`` read from the rules text of each
    DECIDED YES leg that is a 'between' bracket (a YES tail, or rules not read, adds none)."""
    out: dict[str, list[tuple[int, int]]] = {}
    for series, legs in sorted(_venue_legs(tsv, day).items()):
        got = set()
        for status, result, _, rules in legs:
            m = _RULES_BETWEEN.search(rules)
            if status in VENUE_DECIDED and result == "yes" and m:
                got.add((int(m.group(1)), int(m.group(2))))
        out[series] = sorted(got)
    return out


def venue_vs_cli(
    values: Sequence[str], yes_bounds: Sequence[Sequence[int]], cli_high: int | None
) -> dict[str, Any]:
    """The day's venue values for one series against its CLI high: ``ne_cli`` (a scalar whose
    half-up rounding is not the CLI high, or an interval not containing it), ``unparsed``
    (the raw values that are neither), ``label_bounds_unknown`` (interval values with NO YES
    'between' rung read: nothing to check them against, e.g. a venue read that failed or came
    before the rules column) and ``label_mismatch`` (interval values the rungs read
    CONTRADICT: not exactly the one rung, i.e. several, or other bounds). Only a mismatch is a
    contradiction; a value in any of the last three is never compared with the CLI."""
    bounds = [tuple(b) for b in yes_bounds]
    out: dict[str, Any] = {
        "ne_cli": False, "unparsed": [], "label_bounds_unknown": [], "label_mismatch": []
    }  # fmt: skip
    for raw in values:
        v = read_venue_value(raw)
        if v.kind == "unparsed" or v.lo is None or v.hi is None:
            out["unparsed"].append(raw)
        elif v.kind == "interval":
            if not bounds:
                out["label_bounds_unknown"].append(raw)
            elif bounds != [(int(v.lo), int(v.hi))]:
                out["label_mismatch"].append(raw)
            elif cli_high is not None and not v.lo <= cli_high <= v.hi:
                out["ne_cli"] = True
        elif cli_high is not None and round_half_up(float(v.lo)) != cli_high:
            out["ne_cli"] = True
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


def strike_yes(strike: tuple[str, float | None, float | None], high: float) -> bool:
    """Does a leg settle YES at ``high``, by its rules' geometry? ``strike`` is the R4 probe
    parser's ``RulesIdentity.strike``: "between a-b" YES iff a <= high <= b (whole °F, both
    ends inclusive), "less than c" iff high < c, "greater than f" iff high > f (ADR-031: the
    direction is the TEXT's, never the ticker letter)."""
    kind, floor, cap = strike
    if kind == "between" and floor is not None and cap is not None:
        return floor <= high <= cap
    if kind == "less" and cap is not None:
        return high < cap
    if kind == "greater" and floor is not None:
        return high > floor
    raise ValueError(f"not a strike: {strike!r}")


def _num(x: object) -> float | None:
    return x if isinstance(x, int | float) and not isinstance(x, bool) else None


def venue_cli_check(
    tsv: str | None, day: date, stations: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """THE STANDING REALITY CONTACT (ADR-031): the venue's own YES set for each settled event
    of ``day`` against the YES set the NWS CLI high implies, read through each leg's OWN rules.

    ``tsv`` is the capture's venue read (``gmk_venue``'s rows); ``stations`` the day's join
    stations (``series``, ``cli_high`` = the LATEST issuance, ``cli_history`` = one
    ``[stamp, high, product]`` per change over the post-readiness snapshots). An event (one
    series of ``day`` that has a station) is CHECKED when every leg is decided
    (``finalized``/``determined``) with result yes/no and its CLI high is a number; each
    checked event is exactly one of:

    - ``agree``: the venue's YES tickers equal the CLI-implied ones (over the legs read);
    - ``e4_exempt``: they differ, the history's FIRST high differs from the latest (E4, #2445:
      more than one issuance, first != latest) AND the FIRST high implies the venue's set
      exactly, with the venue's YES set NOT empty (an exemption never rests on two empty
      sets). The venue settles on the first non-preliminary report (Amendment 2,
      2026-09-02), so this is the documented MIA 2026-08-29 shape (90, then 85, venue on 90);
    - ``incomplete``: the venue's YES set AND the CLI-implied set are BOTH empty over the
      legs read (a partial ladder holding neither the venue's YES rung nor the implied one):
      nothing can be compared, so it is listed, never called agree;
    - ``disagree``: any other difference (an empty venue YES set with a non-empty implied
      set included: the venue said NO on the rung the CLI implies);
    - ``unreadable``: a leg whose rules text the R4 probe parser (``rules_identity``) rejects,
      or whose metric is not the max or unit not °F (a blank rules column included). Never
      compared.

    ``disagree`` / ``e4_exempt`` rows carry series, date, venue_yes, cli_yes, cli_high_latest
    and cli_high_first (the history's first high; the latest when there is no history)."""
    out: dict[str, Any] = {"checked": 0, "agree": [], "disagree": [], "e4_exempt": [],
                           "unreadable": [], "incomplete": []}  # fmt: skip
    by_series = {s["series"]: s for s in stations}
    for series, legs in sorted(_venue_ticker_legs(tsv or "", day).items()):
        st = by_series.get(series)
        if st is None or not all(
            status in VENUE_DECIDED and result in ("yes", "no") for _, status, result, _, _ in legs
        ):
            continue
        latest = _num(st.get("cli_high"))
        if latest is None:
            continue
        out["checked"] += 1
        ids = [(t, res, rules_identity(rules)) for t, _, res, _, rules in legs]
        bad = sorted(t for t, _, i in ids if i is None or i.metric != "max" or i.unit != "F")
        if bad:
            out["unreadable"].append({"series": series, "date": day.isoformat(), "tickers": bad})
            continue
        strikes = [(t, res, i.strike) for t, res, i in ids if i is not None]
        venue_yes = sorted(t for t, res, _ in strikes if res == "yes")
        cli_yes = sorted(t for t, _, k in strikes if strike_yes(k, latest))
        if not venue_yes and not cli_yes:
            out["incomplete"].append({"series": series, "date": day.isoformat(),
                                      "tickers": sorted(t for t, _, _ in strikes)})  # fmt: skip
            continue
        if venue_yes == cli_yes:
            out["agree"].append(series)
            continue
        history = st.get("cli_history") or []
        first = _num(history[0][1]) if history else latest
        row = {"series": series, "date": day.isoformat(), "venue_yes": venue_yes,
               "cli_yes": cli_yes, "cli_high_latest": latest, "cli_high_first": first}  # fmt: skip
        e4 = first is not None and first != latest  # more than one issuance, first != latest
        # Fold 2 (tau): an exemption never rests on empty sets. With no venue YES leg read,
        # first-implied == venue == [] proves nothing; the implied rung was read (cli_yes is
        # not empty, or the event would be incomplete), and the venue said NO on it.
        if (
            e4
            and venue_yes
            and venue_yes == sorted(t for t, _, k in strikes if strike_yes(k, first or 0))
        ):
            out["e4_exempt"].append(row)
        else:
            out["disagree"].append(row)
    return out


def join_day(
    day: date,
    cli: Mapping[str, Mapping[str, dict]],
    metar_rows: Mapping[str, Sequence[Row]],
    venue: Mapping[str, list[str]] | None,
    afos: Mapping[str, list[str]] | None = None,
    yes_bounds: Mapping[str, list[tuple[int, int]]] | None = None,
) -> dict:
    """The per-station join for one day. ``cli`` maps ICAO → its ``cli_rows``;
    ``metar_rows`` is ``index_rows``'s output; ``yes_bounds`` is :func:`venue_yes_bounds`
    (each station's ``venue_yes_bounds``, ``[]`` when none was read)."""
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
                "venue_yes_bounds": [list(b) for b in (yes_bounds or {}).get(st.series, [])],
                "cli_morning_issuances": (
                    None
                    if afos is None
                    else {"count": len(afos.get(cli_pil(st), [])), "ids": afos.get(cli_pil(st), [])}
                ),
            }
        )
    return {"day": day.isoformat(), "stations": out}
