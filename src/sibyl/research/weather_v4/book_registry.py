"""The Kalshi order-book recorder's SERIES REGISTRY and its venue-geometry checks: the pure half
of generalising the weather v4 recorder to a second (crypto) recorder. RESEARCH ONLY.

ONE ENGINE, TWO PROFILES. ``scripts/weather_v4_book_recorder.py`` runs either profile of
``configs/book_recorder_series.toml``:
- ``weather``: the 20 KXHIGH series (legacy discovery: one page of 200; since #2719 each page is
  stored raw (``markets_page``) and only ``tradeable`` rungs are kept, in the tickers row and
  the subscription; a continuous QA rotation; no byte cap, no row flush). A golden test pins
  its recorded output (re-pinned once, for #2719).
- ``crypto``: KXBTC + KXETH hourly bracket ladders (KXSOL listed, disabled), with verified
  discovery (below), ET-hour-aligned discovery, touch-rung QA sampling, a daily byte cap and a
  row-count flush.

VERIFIED DISCOVERY (scope G2, G3; ADR-031: the venue's own fields, never ticker parsing):
- it pages on ``cursor`` up to ``max_pages``; a failed page, or a cursor still set at the
  bound, makes the listing PARTIAL, and a partial listing is never subscribed;
- each page's bytes are stored raw (every market object, with ``strike_type``,
  ``floor_strike``, ``cap_strike``, ``rules_primary``, ``close_time``,
  ``expected_expiration_time``, ``status``, ``ticker``, ``event_ticker``);
- only rungs the venue itself calls tradeable at the discovery instant are recorded
  (``open_events``: status in ``TRADEABLE_STATUSES`` and ``close_time`` strictly after the
  instant). Just after an hourly close the venue's ``status=open`` listing still returns part
  of the just-closed event (each rung ``closed``; the recorder's own pages, 2026-10-26
  02:00:30Z KXBTC and 06:00:30Z KXETH): a closed or MIXED event (a rung with a closing
  status or a passed close_time) is never partition-checked; a non-tradeable rung with no such
  evidence fails the check (``check_event``);
- each series' ladder is cadence slots (``chosen_events``): the current period's event and the
  next ones; a current-hour event the venue has not listed yet leaves its slot empty;
- ``check_partition`` verifies each recorded event's ladder from the venue's fields. A failure
  SKIPS THAT SERIES (it is never fixed up) until a later discovery's ladder passes; the
  recorder stops (exit 6) only when every series has failed several discoveries in a row.

THE VENUE GEOMETRY (``execution/price_feed.py``, from venue records; scope §2):
- ``less``: YES iff value < ``cap_strike`` (strict; ``KXBTC-26SEP2115-T70700`` cap 70700 reads
  "$70,699.99 or below");
- ``between``: YES iff ``floor_strike`` <= value <= ``cap_strike`` (inclusive both;
  ``KXBTC-26SEP2115-B70750`` is [70700, 70799.99]; ``KXXRP-26SEP2008-B1.3899500`` [1.38,
  1.3999] paid YES at exactly 1.3800);
- ``greater``: YES iff value > ``floor_strike`` (strict; ``KXBTC-26SEP2115-T89299.99``).
So a partition is: the less tail's cap == the lowest band's floor; each next band's floor ==
the band's cap + one ``strike_tick`` (the venue's value resolution: 0.01 for BTC, 1 for the
KXHIGH degrees); the highest band's cap == the greater tail's floor. The weather venue object
in ``tests/fixtures/kalshi/venue_20261002T211721Z`` follows the same rule (less cap 68 "67° or
below", between [74, 75], greater floor 75 "76° or above").

CROSS-TRIPWIRE (scope G7). One account, one IP. Each recorder reads its peer's journal, and
the policy is ASYMMETRIC (tau 2026-10-24; ``peer_policy``, ``PEER_POLICIES``), because weather
is our only live data and crypto adds IP load:
- crypto (``yield``) YIELDS to weather: it stops for good on ANY weather ``<label> recorder:
  STOPPED FOR GOOD: …`` line (``peer_any_stop``: a REST stop after >3 suspensions is often IP
  load), and holds its REST while weather's REST is suspended (``peer_rest_change``: from a
  ``REST suspend``/``extend`` line until weather's own 30-min quiet ends or it logs ``resume``);
- weather (``auth_only``) stops only on crypto's OWN venue 401/403/429 (REST or WS handshake)
  or WS code 9/27, logged as ``<label> recorder: STOPPED FOR GOOD: own …`` (``peer_stop``). No
  other crypto line (a REST stop, a reconnect limit, a suspension, a 5xx) touches weather.
A journal a recorder cannot read, or a unit that does not exist yet, NEVER trips or holds it
(the crypto unit is absent on gmk until enabled).

PEER TRIP FILES (#2706). One account, one IP, and a third reader: the crypto determination
capture (``scripts/crypto_capture_determinations.py``) writes its trip file ONLY on a venue
429, one line ``<iso> HTTP 429 from the venue``. Each profile lists such files in
``peer_trip_files`` (absolute paths; the capture's ``DEFAULT_TRIP_FILE``, a test pins the
equality), and the recorder reads them at startup, before any venue request, and on every
peer check. ``trip_file_429`` is the predicate: a line holding the whole token ``HTTP 429``
stops the recorder for good as a PEER stop (exit 5, ``PeerYield``), under EITHER policy (a
venue 429 is a stop for ``auth_only`` and ``yield`` alike). An absent, unreadable, empty or
marker-less file never trips (weather's asymmetry, tau 10-25; crypto keeps its unreadable-peer
rule above). The file is STICKY: it stops the recorders until a human removes it.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sibyl.research.weather_v4.book_recorder import ConfigError

REGISTRY_PATH = Path(__file__).resolve().parents[4] / "configs" / "book_recorder_series.toml"
CADENCES = frozenset({"daily", "hourly_et"})
GEOMETRIES = frozenset({"partition"})
DISCOVERY_MODES = frozenset({"legacy", "verified"})
QA_MODES = frozenset({"rotation", "touch"})
#: The journal-line labels the engine prints (``<label> recorder: …``).
LOG_LABELS = ("v4-forward", "crypto-forward")
STRIKE_TYPES = frozenset({"less", "between", "greater"})
#: How a recorder reads its PEER's journal (tau, 2026-10-24: deliberately ASYMMETRIC, weather
#: is the only live data and crypto adds IP load). ``auth_only``: stop only on the peer's own
#: 401/403/429 or WS 9/27 (``peer_stop``). ``yield``: stop on ANY peer stop for good
#: (``peer_any_stop``), and hold REST while the peer's REST is suspended (``peer_rest_change``).
PEER_POLICIES = frozenset({"auth_only", "yield"})

_PROFILE_KEYS = frozenset({
    "label", "root", "unit", "peer_units", "peer_policy", "peer_trip_files", "discovery", "qa",
    "page_limit",
    "max_pages", "daily_byte_cap", "flush_rows", "max_resubscribes_per_hour",
    "max_rolls_per_series_hour", "max_relists_per_series_hour", "user_agent", "series",
})  # fmt: skip
_SERIES_KEYS = frozenset(
    {"series", "domain", "geometry", "cadence", "max_open_events", "strike_tick", "enabled"}
)


@dataclass(frozen=True)
class SeriesSpec:
    series: str
    domain: str
    geometry: str
    cadence: str
    max_open_events: int  # 0: no limit (the legacy weather listing)
    strike_tick: Decimal
    enabled: bool


@dataclass(frozen=True)
class RecorderProfile:
    name: str
    label: str
    root: Path
    unit: str
    peer_units: tuple[str, ...]
    peer_policy: str  # PEER_POLICIES
    peer_trip_files: tuple[Path, ...]  # a venue-429 line in any of them stops this recorder
    discovery: str
    qa: str
    page_limit: int
    max_pages: int
    daily_byte_cap: int  # bytes per ET day; 0 = off
    flush_rows: int  # flush when the buffer holds this many rows; 0 = time flush only
    max_resubscribes_per_hour: int
    max_rolls_per_series_hour: int  # the event SET changed (a roll); 0 = not windowed
    max_relists_per_series_hour: int  # rungs changed inside a kept event; 0 = not windowed
    user_agent: str
    series: tuple[SeriesSpec, ...]

    @property
    def enabled_series(self) -> tuple[SeriesSpec, ...]:
        return tuple(s for s in self.series if s.enabled)

    @property
    def cadence(self) -> str:
        return self.series[0].cadence


def _need(table: Mapping, key: str, typ: type | tuple[type, ...], where: str) -> Any:
    if key not in table:
        raise ConfigError(f"{where}: missing {key!r}")
    value = table[key]
    if isinstance(value, bool) and typ is int or not isinstance(value, typ):
        raise ConfigError(f"{where}: {key!r} has the wrong type ({type(value).__name__})")
    return value


def _series(table: Mapping, where: str) -> SeriesSpec:
    extra = set(table) - _SERIES_KEYS
    if extra:
        raise ConfigError(f"{where}: unknown keys {sorted(extra)}")
    tick_s = _need(table, "strike_tick", str, where)
    try:
        tick = Decimal(str(tick_s))
    except InvalidOperation:
        raise ConfigError(f"{where}: strike_tick {tick_s!r} is not a decimal") from None
    if not tick.is_finite() or tick <= 0:
        raise ConfigError(f"{where}: strike_tick must be positive")
    spec = SeriesSpec(
        series=str(_need(table, "series", str, where)),
        domain=str(_need(table, "domain", str, where)),
        geometry=str(_need(table, "geometry", str, where)),
        cadence=str(_need(table, "cadence", str, where)),
        max_open_events=int(_need(table, "max_open_events", int, where)),
        strike_tick=tick,
        enabled=bool(_need(table, "enabled", bool, where)),
    )
    if spec.geometry not in GEOMETRIES:
        raise ConfigError(f"{where}: geometry {spec.geometry!r} not in {sorted(GEOMETRIES)}")
    if spec.cadence not in CADENCES:
        raise ConfigError(f"{where}: cadence {spec.cadence!r} not in {sorted(CADENCES)}")
    if spec.max_open_events < 0:
        raise ConfigError(f"{where}: max_open_events must be >= 0")
    return spec


def _profile(name: str, table: object) -> RecorderProfile:
    where = f"recorders.{name}"
    if not isinstance(table, dict):
        raise ConfigError(f"{where}: not a [recorders.{name}] table")
    extra = set(table) - _PROFILE_KEYS
    if extra:
        raise ConfigError(f"{where}: unknown keys {sorted(extra)}")
    series_tables = _need(table, "series", list, where)
    if not all(isinstance(t, dict) for t in series_tables):
        raise ConfigError(f"{where}: every series is a [[...series]] table")
    series = tuple(_series(t, f"{where}.series[{i}]") for i, t in enumerate(series_tables))
    peers = _need(table, "peer_units", list, where)
    if not all(isinstance(u, str) and u for u in peers):
        raise ConfigError(f"{where}: peer_units are unit names")
    trips = _need(table, "peer_trip_files", list, where)
    if not all(isinstance(t, str) and t and Path(t).is_absolute() for t in trips):
        raise ConfigError(f"{where}: peer_trip_files are absolute paths")
    if len(set(trips)) != len(trips):
        raise ConfigError(f"{where}: peer_trip_files lists a file twice")
    ints = {
        k: int(_need(table, k, int, where))
        for k in ("page_limit", "max_pages", "daily_byte_cap", "flush_rows",
                  "max_resubscribes_per_hour", "max_rolls_per_series_hour",
                  "max_relists_per_series_hour")
    }  # fmt: skip
    prof = RecorderProfile(
        name=name,
        label=str(_need(table, "label", str, where)),
        root=Path(str(_need(table, "root", str, where))),
        unit=str(_need(table, "unit", str, where)),
        peer_units=tuple(peers),
        peer_policy=str(_need(table, "peer_policy", str, where)),
        peer_trip_files=tuple(Path(t) for t in trips),
        discovery=str(_need(table, "discovery", str, where)),
        qa=str(_need(table, "qa", str, where)),
        user_agent=str(_need(table, "user_agent", str, where)),
        series=series,
        **ints,
    )
    if prof.label not in LOG_LABELS:
        raise ConfigError(f"{where}: label {prof.label!r} not in {LOG_LABELS}")
    if prof.peer_policy not in PEER_POLICIES:
        raise ConfigError(
            f"{where}: peer_policy {prof.peer_policy!r} not in {sorted(PEER_POLICIES)}"
        )
    if prof.discovery not in DISCOVERY_MODES:
        raise ConfigError(f"{where}: discovery {prof.discovery!r} not in {sorted(DISCOVERY_MODES)}")
    if prof.qa not in QA_MODES:
        raise ConfigError(f"{where}: qa {prof.qa!r} not in {sorted(QA_MODES)}")
    if not series or len({s.series for s in series}) != len(series):
        raise ConfigError(f"{where}: needs one or more series, each listed once")
    if len({s.cadence for s in series}) != 1:
        raise ConfigError(f"{where}: every series of one recorder shares one cadence")
    if any(v < 0 for v in ints.values()) or prof.page_limit < 1 or prof.max_pages < 1:
        raise ConfigError(f"{where}: page_limit and max_pages >= 1, the rest >= 0")
    if prof.unit in prof.peer_units:
        raise ConfigError(f"{where}: a recorder is not its own peer")
    return prof


def _recorders(path: Path) -> dict[str, Any]:
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"registry {path} unreadable ({type(exc).__name__})") from None
    recorders = data.get("recorders")
    if not isinstance(recorders, dict) or not recorders:
        raise ConfigError(f"registry {path}: no [recorders.*] table")
    return recorders


def load_registry(path: Path = REGISTRY_PATH) -> dict[str, RecorderProfile]:
    """Every recorder profile in the registry file. Fail closed (ConfigError) on anything
    missing, mistyped or unknown, in ANY profile (the strict whole-file read; a running
    recorder uses ``load_profile``)."""
    profiles = {name: _profile(name, t) for name, t in _recorders(path).items()}
    units = [p.unit for p in profiles.values()]
    if len(set(units)) != len(units):
        raise ConfigError(f"registry {path}: two recorders share a unit")
    return profiles


def load_profile(
    name: str,
    path: Path = REGISTRY_PATH,
    enable: Iterable[str] = (),
    warn: Callable[[str], None] | None = None,
) -> RecorderProfile:
    """One profile; ``enable`` turns on series the registry lists as disabled (KXSOL).

    A recorder validates only its OWN profile (review 2): it fails closed on any error in
    ``name``'s table, while an error in ANOTHER profile is passed to ``warn`` and ignored, so a
    bad crypto entry never exits the weather recorder with 2 (its unit's
    RestartPreventExitStatus=2 would keep the only live data down). That other profile still
    fails closed when its own recorder loads it. A valid other profile on this one's unit is
    still an error."""
    recorders = _recorders(path)
    if name not in recorders:
        raise ConfigError(f"no recorder {name!r} in {path} (have {sorted(recorders)})")
    prof = _profile(name, recorders[name])
    for other, table in recorders.items():
        if other == name:
            continue
        try:
            peer = _profile(other, table)
        except ConfigError as exc:
            if warn is not None:
                warn(f"registry {path}: recorder {other!r} is invalid and ignored here ({exc})")
            continue
        if peer.unit == prof.unit:
            raise ConfigError(f"registry {path}: two recorders share a unit")
    want = set(enable)
    unknown = want - {s.series for s in prof.series}
    if unknown:
        raise ConfigError(f"--enable-series {sorted(unknown)}: not a series of {name!r}")
    if not want:
        return prof
    series = tuple(
        SeriesSpec(**{**s.__dict__, "enabled": s.enabled or s.series in want}) for s in prof.series
    )
    return RecorderProfile(**{**prof.__dict__, "series": series})


# ── the venue's partition (G3) ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PartitionResult:
    event_ticker: str
    ok: bool
    reason: str
    tickers: tuple[str, ...]  # in strike order: less, bands by floor, greater


def strike(value: object) -> Decimal | None:
    """A venue ``floor_strike`` / ``cap_strike`` (a JSON number) as an exact Decimal, or None
    when absent or not a finite number. A float goes through its shortest repr, so 70799.99
    is Decimal("70799.99"), never its binary expansion."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float | str):
        try:
            d = Decimal(repr(value) if isinstance(value, float) else str(value))
        except InvalidOperation:
            return None
        return d if d.is_finite() else None
    return None


#: The venue ``status`` of a tradeable rung. Every rung in the crypto recorder's own stored
#: discovery pages of 2026-10-26 (11 parquet files, 2,028 rungs) is ``active`` (1,708) or
#: ``closed`` (320, all of events whose close_time had passed). FAIL CLOSED: any other status
#: (``initialized``, ``inactive``, ``determined``, a value we have never seen) is not tradeable.
TRADEABLE_STATUSES = frozenset({"active"})


def close_instant(value: object) -> datetime | None:
    """A venue ``close_time`` (ISO-8601 WITH an offset, e.g. ``2026-10-26T02:00:00Z``) as an
    aware datetime; None when absent, not a string, unparsable or naive (fail closed)."""
    if not isinstance(value, str):
        return None
    try:
        t = datetime.fromisoformat(value)
    except ValueError:
        return None
    return t if t.tzinfo is not None else None


def tradeable(market: Mapping, at: datetime) -> bool:
    """The venue's own fields say this rung trades at ``at``: its ``status`` is in
    ``TRADEABLE_STATUSES`` AND its ``close_time`` is strictly after ``at`` (AT the close instant
    it is closed). A status that is not a string (an unhashable JSON list or object included)
    is not tradeable and never raises (#2719: the weather discovery drops it, fail closed)."""
    status = market.get("status")
    close = close_instant(market.get("close_time"))
    return (
        isinstance(status, str)
        and status in TRADEABLE_STATUSES
        and close is not None
        and close > at
    )


#: A rung ``status`` that is EVIDENCE the event is closing (its lifecycle after the close).
#: ``closed`` is in the recorder's own pages (2026-10-26, 320 rungs, every one past its
#: close_time); the others are the venue's later lifecycle states [UNVERIFIED: none is in a
#: recorded page]. Any other non-tradeable status (``inactive``, ``initialized``, a value we
#: have never seen) on a rung whose close_time is still in the future is NOT evidence of a
#: close: that event goes down the partition-FAILED path (``check_event``), never skipped.
CLOSING_STATUSES = frozenset({"closed", "determined", "finalized", "settled"})

#: The length of one event slot of a cadence. ``hourly_et``: the CURRENT HOUR'S event is the
#: one closing within one hour of the discovery instant (``chosen_events``).
CADENCE_PERIOD = {"hourly_et": timedelta(hours=1), "daily": timedelta(days=1)}


def closing_rung(market: Mapping, at: datetime) -> bool:
    """The venue's own fields say this rung's event is closing at ``at``: a status in
    ``CLOSING_STATUSES``, or a ``close_time`` at or before ``at``."""
    close = close_instant(market.get("close_time"))
    return market.get("status") in CLOSING_STATUSES or (close is not None and close <= at)


@dataclass(frozen=True)
class NotOpen:
    """A CLOSING event of a listing: not (wholly) tradeable at the discovery instant, and at
    least one rung says it is closing (``closing_rung``)."""

    dropped: int  # rungs closed or past close_time
    listed: int  # rungs the listing returned for this event
    statuses: tuple[str, ...]  # the dropped rungs' status values, sorted

    @property
    def mixed(self) -> bool:
        """Some rungs dropped, some tradeable: the event is closing (never partition-checked)."""
        return self.dropped < self.listed


def open_events(
    markets: Iterable[dict], at: datetime
) -> tuple[dict[str, list[dict]], dict[str, NotOpen]]:
    """Group a listing on the venue's ``event_ticker`` (never a ticker's letters) and split it
    at the discovery instant ``at``: the events NOT closing (every rung of each, for
    ``check_event``), and the CLOSING ones. An event is closing only on evidence: some rung
    ``closing_rung`` (a closing status, or a close_time at or before ``at``). Wholly closed
    (the venue's ``status=open`` filter still returns a just-closed event for a while after
    its close: 2026-10-26 02:00:30Z and 06:00:30Z) and MIXED (some rungs closing) events are
    neither partition-checked nor subscribed. An event with a non-tradeable rung and NO such
    evidence (review fold F2: one ``inactive`` rung, close_time in the future) is returned
    with the open events, so ``check_event`` FAILS it loudly and the failure counts toward the
    partition stop: skipping it as closing would leave the hourly dark forever, uncounted."""
    events: dict[str, list[dict]] = {}
    for m in markets:
        events.setdefault(str(m.get("event_ticker")), []).append(m)
    whole: dict[str, list[dict]] = {}
    not_open: dict[str, NotOpen] = {}
    for ev, rungs in events.items():
        gone = [m for m in rungs if not tradeable(m, at)]
        if gone and any(closing_rung(m, at) for m in rungs):
            statuses = tuple(sorted({str(m.get("status")) for m in gone}))
            not_open[ev] = NotOpen(len(gone), len(rungs), statuses)
        else:
            whole[ev] = rungs
    return whole, not_open


def event_close(rungs: Iterable[Mapping]) -> datetime | None:
    """The earliest parsable ``close_time`` of an event's rungs; None when no rung has one."""
    closes = [c for m in rungs if (c := close_instant(m.get("close_time"))) is not None]
    return min(closes) if closes else None


def chosen_events(
    events: Mapping[str, Sequence[Mapping]], at: datetime, spec: SeriesSpec
) -> tuple[list[str], bool]:
    """The events of one series' ladder at ``at``, and whether its CURRENT-PERIOD slot is
    empty (the series awaits its next event). Review fold F1, the rule is CADENCE SLOTS:

    - slot 1 is the current period's event: the earliest-closing event, when it closes within
      ``CADENCE_PERIOD[spec.cadence]`` of ``at`` (at most one hour away for ``hourly_et``);
    - the other ``max_open_events - 1`` slots are the next earliest-closing events.

    The FIRST returned event is slot 1 exactly when the flag is False. Second review fold (tau
    2026-10-27): a ladder ROLL is a change of slot 1 only; a change of the other slots (the
    daily listed a day ahead, the weekly) is a SLOT2 CHANGE, never a roll.

    When the venue has not listed the current hour's event yet (its roll race), slot 1 stays
    EMPTY: the ladder keeps only the other slots' events, so the far event (the weekly
    KXBTC-26OCT3017) never shifts into the hourly's place, whether or not the closed rungs are
    still listed and whether or not the recorder has a prior ladder (a fresh start). The rule
    reads only the venue's close_time and the profile's cadence. An event with no parsable
    close_time sorts first (``at``): it takes slot 1 and fails ``check_event`` loudly.
    ``max_open_events`` 0: no limit, every event, never awaiting."""
    close = {e: event_close(rungs) or at for e, rungs in events.items()}
    chosen = sorted(events, key=lambda e: (close[e], e))
    if not spec.max_open_events:
        return chosen, False
    current = bool(chosen) and close[chosen[0]] <= at + CADENCE_PERIOD[spec.cadence]
    return chosen[: spec.max_open_events - (0 if current else 1)], not current


def paused_statuses(markets: Sequence[Mapping]) -> tuple[str, ...] | None:
    """A UNIFORM PAUSE (second review fold, tau 2026-10-27): EVERY rung of an event that
    ``open_events`` did not call closing carries a status outside ``TRADEABLE_STATUSES`` (e.g.
    all ``inactive``). Returns those statuses, sorted; None when any rung's status is
    tradeable (or there is no rung). A paused event is skipped (never checked, never
    subscribed) and is NOT a partition failure; a PARTIAL non-tradeable ladder (some rungs
    tradeable, some not, no closing evidence) is one (``check_event``)."""
    if not markets or any(m.get("status") in TRADEABLE_STATUSES for m in markets):
        return None
    return tuple(sorted({str(m.get("status")) for m in markets}))


def check_event(
    event_ticker: str, markets: Sequence[Mapping], tick: Decimal, at: datetime
) -> PartitionResult:
    """``check_partition`` of an event ``open_events`` did not call closing (and
    ``paused_statuses`` did not call paused), after its rungs are each tradeable at ``at``: a
    non-tradeable rung with no evidence of a close (an ``inactive`` rung among active ones,
    close_time in the future) FAILS the check (review fold F2)."""
    bad = [m for m in markets if not tradeable(m, at)]
    if bad:
        statuses = sorted({str(m.get("status")) for m in bad})
        return PartitionResult(
            event_ticker,
            False,
            f"{len(bad)} of {len(markets)} rungs not tradeable (statuses {statuses}) and no "
            "evidence the event is closing (no closing status, close_time after the discovery "
            "instant)",
            tuple(sorted(str(m.get("ticker")) for m in markets)),
        )
    return check_partition(event_ticker, markets, tick)


def check_partition(
    event_ticker: str, markets: Sequence[Mapping], tick: Decimal
) -> PartitionResult:
    """The venue's own fields say this event's rungs are a partition: exactly one ``less``,
    exactly one ``greater``, one or more ``between``, contiguous with no gap and no overlap
    under the geometry in the module docstring. Never reads a ticker's letters."""

    def fail(reason: str) -> PartitionResult:
        tks = tuple(sorted(str(m.get("ticker")) for m in markets))
        return PartitionResult(event_ticker, False, reason, tks)

    if not markets:
        return fail("no markets")
    tickers = [m.get("ticker") for m in markets]
    if not all(isinstance(t, str) and t for t in tickers) or len(set(tickers)) != len(tickers):
        return fail("a missing or duplicated ticker")
    if any(m.get("event_ticker") != event_ticker for m in markets):
        return fail("a market of another event")
    kinds = [m.get("strike_type") for m in markets]
    unknown = sorted({str(k) for k in kinds if k not in STRIKE_TYPES})
    if unknown:
        return fail(f"strike_type {unknown} is not in the known geometry {sorted(STRIKE_TYPES)}")
    less = [m for m in markets if m["strike_type"] == "less"]
    greater = [m for m in markets if m["strike_type"] == "greater"]
    bands = [m for m in markets if m["strike_type"] == "between"]
    if len(less) != 1:
        return fail(f"{len(less)} less tails (exactly one expected)")
    if len(greater) != 1:
        return fail(f"{len(greater)} greater tails (exactly one expected)")
    if not bands:
        return fail("no between rungs")
    lo_cap = strike(less[0].get("cap_strike"))
    hi_floor = strike(greater[0].get("floor_strike"))
    if lo_cap is None or less[0].get("floor_strike") is not None:
        return fail("the less tail needs a cap_strike and no floor_strike")
    if hi_floor is None or greater[0].get("cap_strike") is not None:
        return fail("the greater tail needs a floor_strike and no cap_strike")
    spans: list[tuple[Decimal, Decimal, str]] = []
    for b in bands:
        f, c = strike(b.get("floor_strike")), strike(b.get("cap_strike"))
        if f is None or c is None or f > c:
            return fail(f"{b['ticker']}: a between rung needs floor_strike <= cap_strike")
        spans.append((f, c, b["ticker"]))
    spans.sort()
    if lo_cap < spans[0][0]:
        return fail(f"gap: the less tail ends below {lo_cap}, the first band starts {spans[0][0]}")
    if lo_cap > spans[0][0]:
        return fail(
            f"overlap: the less tail (< {lo_cap}) covers {spans[0][2]}'s floor {spans[0][0]}"
        )
    for (_f, cap, tk), (nxt, _c, tk2) in zip(spans, spans[1:], strict=False):
        if nxt <= cap:
            return fail(f"overlap: {tk} [.., {cap}] and {tk2} [{nxt}, ..]")
        if nxt != cap + tick:
            return fail(f"gap: {tk} ends {cap}, {tk2} starts {nxt} (tick {tick})")
    top = spans[-1][1]
    if hi_floor > top:
        return fail(f"gap: the last band ends {top}, the greater tail starts above {hi_floor}")
    if hi_floor < top:
        return fail(f"overlap: the greater tail (> {hi_floor}) covers {spans[-1][2]}'s cap {top}")
    order = (less[0]["ticker"], *(t for _f, _c, t in spans), greater[0]["ticker"])
    return PartitionResult(event_ticker, True, "ok", order)


def touch_sample(order: Sequence[str], markets: Mapping[str, Mapping]) -> list[str]:
    """QA's sample for one event (G6): the rung with the highest venue ``yes_bid_dollars``
    (the YES-bid touch, where the ladder's mass sits) and its two strike-order neighbours.
    Empty when no rung carries a positive bid."""
    best, best_i = Decimal(0), None
    for i, t in enumerate(order):
        raw = markets.get(t, {}).get("yes_bid_dollars")
        try:
            bid = Decimal(raw) if isinstance(raw, str) else None
        except InvalidOperation:
            bid = None
        if bid is not None and bid.is_finite() and bid > best:
            best, best_i = bid, i
    if best_i is None:
        return []
    return list(order[max(0, best_i - 1) : best_i + 2])


# ── discovery schedule (G4) ──────────────────────────────────────────────────────────────

#: Offsets after each ET half hour: :00:30 (30 s after an hourly close) and :30:30 (the
#: mid-hour refresh, for rungs relisted inside the hour).
ALIGN_OFFSET = timedelta(seconds=30)


def next_aligned(now: datetime) -> datetime:
    """The next :00:30 or :30:30. America/New_York's offset is a whole number of hours (-4 or
    -5) on every day, so a UTC :00:30 IS an ET :00:30."""
    base = now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0) + ALIGN_OFFSET
    while base <= now:
        base += timedelta(minutes=30)
    return base


# ── the cross-tripwire (G7) ──────────────────────────────────────────────────────────────

#: A PEER's stop on its own venue limit or auth. The WS codes are their WS twins (asyncapi: 27
#: "Too many requests", 9 "Authentication required"). Anything else never trips a peer.
PEER_STOP_STATUSES = frozenset({401, 403, 429})
PEER_STOP_WS_CODES = frozenset({9, 27})
_LABELS = "|".join(re.escape(x) for x in LOG_LABELS)
_PEER_HTTP = re.compile(
    rf"(?:{_LABELS}) recorder: STOPPED FOR GOOD: own (?:REST|WS handshake) (\d{{3}})\b"
)
_PEER_WS = re.compile(rf"(?:{_LABELS}) recorder: STOPPED FOR GOOD: own WS error code (\d+):")


def peer_stop(message: str) -> str | None:
    """The reason to stop when a PEER recorder logged ``message``, else None. Anchored at the
    line's start, so venue text quoted inside another line can never match."""
    m = _PEER_HTTP.match(message)
    if m and int(m.group(1)) in PEER_STOP_STATUSES:
        return f"venue {m.group(1)}"
    m = _PEER_WS.match(message)
    if m and int(m.group(1)) in PEER_STOP_WS_CODES:
        return f"WS error code {m.group(1)}"
    return None


#: The engine's ``run`` logs every stop for good as ``<label> recorder: STOPPED FOR GOOD: <why>``
#: (a REST stop after >3 suspensions, the reconnect or re-request limit, unreadable journals,
#: the byte cap, its own 401/403/429, a peer's stop).
_PEER_ANY = re.compile(rf"(?:{_LABELS}) recorder: STOPPED FOR GOOD: (.+)")
#: ``Recorder.transition`` logs ``<label> recorder: REST <change> (<why>); suspensions today <n>``.
_PEER_REST = re.compile(rf"(?:{_LABELS}) recorder: REST (suspend|extend|resume|stop) \(")


def peer_any_stop(message: str) -> str | None:
    """The ``yield`` policy's stop rule: the reason when a PEER logged ANY stop for good, else
    None. Anchored at the line's start, like ``peer_stop``."""
    m = _PEER_ANY.match(message)
    if m is None:
        return None
    return peer_stop(message) or f"stop for good ({m.group(1)})"


def peer_rest_change(message: str) -> str | None:
    """The peer's REST transition ('suspend', 'extend', 'resume' or 'stop') when ``message`` is
    one, else None. Anchored at the line's start."""
    m = _PEER_REST.match(message)
    return m.group(1) if m else None


#: The capture's trip-file marker: the WHOLE token ``HTTP 429`` (not ``HTTP 4290``, not
#: ``XHTTP 429``, case as the capture writes it), anywhere in a line.
_TRIP_429 = re.compile(r"(?<![\w])HTTP 429(?!\w)")
#: How much of an unparsable 429 line the stop message quotes.
TRIP_LINE_QUOTE = 80


def trip_file_429(text: str) -> str | None:
    """The capture's 429 instant when ``text`` (a peer trip file's contents) holds a line with
    the token ``HTTP 429``, else None. The LAST such line wins (the newest). Its instant is the
    line's first word when that is an ISO timestamp WITH an offset; otherwise the line itself,
    truncated, as ``<unparsed: …>`` (still a stop: the message is never dropped)."""
    hits = [ln.strip() for ln in text.splitlines() if _TRIP_429.search(ln)]
    if not hits:
        return None
    line = hits[-1]
    head = line.split(maxsplit=1)[0]
    try:
        stamped = datetime.fromisoformat(head).tzinfo is not None
    except ValueError:
        stamped = False
    return head if stamped else f"<unparsed: {line[:TRIP_LINE_QUOTE]}>"


def peer_trip_message(path: Path, ts: str) -> str:
    """The stop line's reason for a peer trip file: names the file, the 429 instant and how to
    clear it (tau 10-25: a silent stop of our only live feed is the failure to avoid)."""
    return f"PEER TRIP FILE {path} (capture HTTP 429 at {ts}): remove it after review to resume"


# ── byte cap (G8) ────────────────────────────────────────────────────────────────────────


def over_cap(written: int, cap: int) -> bool:
    """True when ``written`` bytes reach ``cap`` (0 = no cap). AT the cap stops."""
    return cap > 0 and written >= cap
