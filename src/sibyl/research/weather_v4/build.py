"""One falsifier event, assembled from the held files (FALSIFIER_PREREG rev 3 §1-§3, §7 step 1).

``assemble`` turns an event's six legs, its station's METARs and two NBM loaders into one row:
t_c, the quotes and de-vigged masses at t_c, the edges, the floor and its margin flag, features
A and N, and every exclusion reason in a FIXED order (the first is the primary reason, which
the report counts; all are kept):

  not_a_partition, no_common_candle, t_c_too_early, unquotable, no_reading_90min, no_txn,
  a_unbracketed, floor_kills_all

LABEL-BLIND: each leg's venue ``result`` is copied verbatim and never read here. The QA fields
(floor_active for the overlap report, the TXN cycle's age and walk-back depth, NBM LastModified
≤ t_c) are label-free.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from sibyl.research.weather_v4 import dataset as ds
from sibyl.research.weather_v4 import features as ft
from sibyl.research.weather_v4 import members as mb
from sibyl.research.weather_v4 import metar
from sibyl.research.weather_v4 import nbm_text as nt
from sibyl.research.weather_v4.climate_day import climate_day_utc, cutoff_utc
from sibyl.research.weather_v4.stations import BY_SERIES

#: Pre-unseal correction (7), #2445: a date is excluded whole when its open-data feature bulletin
#: is shown to differ from the real-time disseminated bulletin (independent copy: IEM NBS 12Z).
#: Applied at date level by the build CLI (``apply_date_exclusions``), not inside ``assemble``.
NOT_REAL_TIME_DATES = {
    "2026-05-05": "https://github.com/sibyl-o/sibyl/issues/2445#issuecomment-5955705117",
}

REASONS = (
    "bulletin_not_real_time",
    "not_a_partition",
    "no_common_candle",
    "t_c_too_early",
    "unquotable",
    "no_reading_90min",
    "no_txn",
    "a_unbracketed",
    "floor_kills_all",
)
MAX_T_C_LAG = timedelta(minutes=120)

Loader = Callable[[datetime], nt.StationBulletin | None]


def _iso(t: datetime | None) -> str | None:
    return None if t is None else t.strftime("%Y-%m-%dT%H:%M:%SZ")


def assemble(
    series: str,
    event: str,
    day: date,
    split: str,
    legs: Sequence[ds.Leg],
    readings: Sequence[metar.Reading],
    get_nbs: Loader,
    get_nbh: Loader,
    last_modified: Callable[[str, datetime], datetime | None] = lambda product, cycle: None,
) -> dict:
    st = BY_SERIES[series]
    cutoff = cutoff_utc(st.tz, day)
    day_start = climate_day_utc(st.tz, day)[0]
    legs = ds.order_legs(legs)
    reasons: list[str] = []
    row: dict = {"event": event, "series": series, "day": day.isoformat(), "split": split,
                 "station": st.icao, "tz": st.tz, "cutoff": _iso(cutoff)}  # fmt: skip

    edges = ds.partition_edges(legs)
    if edges is None:
        reasons.append("not_a_partition")
    tc_ts = ds.common_t_c(legs, int(cutoff.timestamp()))
    t_c = None if tc_ts is None else datetime.fromtimestamp(tc_ts, UTC)
    if t_c is None:
        reasons.append("no_common_candle")
    elif cutoff - t_c > MAX_T_C_LAG:
        reasons.append("t_c_too_early")
    row["t_c"] = _iso(t_c)

    mids: list[float | None] = []
    row["legs"] = []
    for leg in legs:
        bid, ask = leg.quotes.get(tc_ts, (None, None)) if tc_ts is not None else (None, None)
        mid = ds.leg_mid(bid, ask) if tc_ts is not None else None
        mids.append(mid)
        row["legs"].append({"ticker": leg.ticker, "strike_type": leg.strike_type,
                            "floor_strike": leg.floor_strike, "cap_strike": leg.cap_strike,
                            "bid": bid, "ask": ask, "mid": mid, "result": leg.result})  # fmt: skip
    if t_c is not None and any(m is None for m in mids):
        reasons.append("unquotable")
    quoted = [m for m in mids if m is not None]
    q = ds.devig(quoted) if mids and len(quoted) == len(mids) else None
    row["edges"], row["q"] = edges, q

    station_readings = [r for r in readings if r.station == st.iem_id]
    last = metar.last_reading(station_readings, t_c) if t_c else None
    if t_c is not None and not ft.reading_is_recent(last, t_c):
        reasons.append("no_reading_90min")
    floor = ft.floor_reading(station_readings, day_start, t_c) if t_c else None
    row["floor_f"], row["floor_tenths"] = floor if floor else (None, None)
    row["last_reading_obs"] = _iso(last.obs) if last else None
    row["last_reading_f"] = last.temp_f if last else None

    median = mb.median(q, edges) if q and edges else None
    row["median"] = median
    # The TXN walk-back runs whether or not the market has a median, so `no_txn` means only
    # that no landed cycle carries the day's max; N itself needs both.
    pick = nt.txn_walk_back(t_c, day, get_nbs) if t_c else None
    if t_c is not None and pick is None:
        reasons.append("no_txn")
    row.update(
        N=pick.value - median if pick and median is not None else None,
        N_txn=pick.value if pick else None,
        N_cycle=_iso(pick.cycle) if pick else None,
        N_depth=pick.depth if pick else None,
        N_age_h=(t_c - pick.cycle) / timedelta(hours=1) if pick and t_c else None,
    )

    a = ft.feature_a(last, t_c, get_nbh) if t_c else None
    if t_c is not None and a is None:
        reasons.append("a_unbracketed")
    row.update(A=a.value if a else None, A_nbh_tmp=a.nbh_tmp if a else None,
               A_cycle=_iso(a.cycle) if a else None, A_depth=a.depth if a else None)  # fmt: skip

    # floor_active (the overlap report's flag) reads only the edges and the floor, never q.
    row["floor_active"] = any(mb.dead_cells(edges, floor[0], floor[1])) if edges and floor else None
    if q and edges and floor and mb.m1_probs(q, edges, floor[0], floor[1]) is None:
        reasons.append("floor_kills_all")

    used = []
    if pick:
        used.append(("nbs", pick.cycle))
    if a:
        used.append(("nbh", a.cycle))
    stamps = [last_modified(p, c) for p, c in used]
    row["nbm_landed_by_t_c"] = (
        None if not used or any(s is None for s in stamps) or t_c is None
        else all(s <= t_c for s in stamps if s is not None)
    )  # fmt: skip

    ordered = [r for r in REASONS if r in reasons]
    row["reasons"] = ordered
    row["excluded"] = ordered[0] if ordered else None
    return row


# ---------------------------------------------------------------- files


def event_legs(root: Path, split: str, series: str, event: str) -> list[ds.Leg]:
    legs = []
    for market_file in sorted((root / split / "markets" / series).glob(f"{event}-*.json")):
        market = json.loads(market_file.read_text())
        candle_file = root / split / "candles" / series / market_file.name
        body = json.loads(candle_file.read_text())["body"] if candle_file.exists() else {}
        legs.append(ds.leg_from_records(market, body))
    return legs


def iem_readings(iem_root: Path, day: date, tz: str) -> list[metar.Reading]:
    path = iem_root / f"{day:%Y%m%d}_{cutoff_utc(tz, day):%H%M}Z.csv"
    return metar.parse_iem_csv(path.read_text()) if path.exists() else []


def apply_date_exclusions(row: dict) -> dict:
    """Correction (7): a row on a NOT_REAL_TIME_DATES date is excluded, that reason first."""
    if row["day"] not in NOT_REAL_TIME_DATES or "bulletin_not_real_time" in row["reasons"]:
        return row
    reasons = ["bulletin_not_real_time", *row["reasons"]]
    return {**row, "reasons": reasons, "excluded": reasons[0]}
