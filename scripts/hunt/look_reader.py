"""The weather HOLDOUT / FORWARD reader (PLAN §20, tau 2026-10-22): the rows a weather
spec's ONE look is judged on, read at LOOK time, never at packet time.

Rows: ``wx_quotes`` and ``wx_verdicts`` with exactly the TRAIN sandbox tables' columns,
types and semantics. The SQL is the TRAIN export's own committed body
(``build_packets.EXPORTS["weather"]`` and ``scripts/hunt/sql/wx_export_*.sql``, read
through ``build_packets.load_sql``), wrapped in an outer ``WHERE`` that bounds it to the
look; nothing is hand-copied, so the two cannot drift. The TRAIN body's own upper bound
(``:'train_end'``) is bound to the look's last day, its ``:'as_of'`` to the look instant,
and its freshness cap (``:'max_quote_age_s'``, 120 s) is unchanged: a holdout or forward
quote is used only when observed at or before its decision and at most 120 s before it,
exactly as in TRAIN (weather fills at the triggering quote).

The bounds come from the COMMITTED charge row, read here from the ledger, never from the
caller:

* ``validate``: the ``validate_charge`` row's ``bar.window`` ``[lo, hi]``.
* ``forward``: the ``forward_charge`` row's ``bar.span`` ``[start, end]`` plus its
  ``reason_detail.registered_at`` (which must equal ``bar.span.start_ts``, fall on the ET
  day ``start``, and whose ``clock_end`` must equal ``end``); every quote is observed
  STRICTLY after ``registered_at``. A forward-only season's charge records BOTH ``end``
  and ``clock_end`` null: its range never ends (``hunt.OPEN_END``); one null alone refuses.

Sources (tau 2026-10-23, B2): the rows come from the KIND of source the charge records
(``reason_detail.wx_quotes_source`` / ``wx_verdicts_source``, copied at freeze from the
packet data card), never the caller's choice. ``ledger_export``: the TRAIN export SQL
below. ``v4_book_replay``: a ``wx20_book_extract.py`` output the operator passes
(``wx_quotes_v4``), turned into rows by the TRAIN builder's own
:func:`sibyl.research.weather_v4.hunt_quotes.quote_rows` at the charge's ``cadence_s``, then
bounded by the SAME predicates the SQL ``WHERE`` applies and checked as every row is; the
charge's ``max_ttc_h`` and venue clock snapshot sha256 must be today's
(QUOTE_SOURCE_CHANGED). The extract's own sha256 is never matched (a look reads new data);
it is reported in :attr:`LookRows.source`. The verdicts run the recorded export: the
wx20 union needs its research table to exist (VERDICT_TABLE_ABSENT). A charge recording no
source refuses (NO_QUOTE_SOURCE); a v4 charge read without an extract, or a ledger charge
with one, refuses (QUOTE_SOURCE_MISMATCH).

Cluster key: every quote row gets ``cluster_key`` (:mod:`sibyl.research.hunt_clusters`)
under the partition the CHARGE row records (``reason_detail.cluster_partition``, copied at
freeze from the packet data card), so a look counts the units TRAIN counted. A charge
recording none refuses (never a default ``event``), and so does a committed map that is
not the recorded file and sha256.

A caller may narrow the range (``dates``), never widen it: a requested range not inside
the charge's refuses. Every row is in the range by its ``target_date`` (the cluster date,
TRAIN's ``CLUSTER_DATE_COLUMN``); a quote additionally is observed on or after ``lo`` and
decided on or before ``hi`` (ET days, the harness's ``hunt_day``). The SQL selects only
such rows and every returned row is checked again in Python (a row outside refuses the
whole read, as the TRAIN builder refuses a row after train_end).

Refuses (:class:`LookRefused`): no committed charge row for the fingerprint (or two), a
look verdict already recorded, a malformed charge, a requested range outside the charge's,
a look at or before a forward charge's registration, no / a malformed / a changed cluster
partition, a quote the partition cannot key, a row outside the bounds, a late or stale
quote. Transport errors are ``build_packets.BuildError``.

Read-only: every query goes through ``build_packets.psql_runner`` (or another Runner), whose
stdin is ``BEGIN READ ONLY; SET LOCAL statement_timeout ...; <one SELECT>; ROLLBACK``.
Callers pass a ``build_packets.RoutedRunner``: the ledger read (:data:`LEDGER_QUERY`) goes to
the ``--ledger`` target, the exports to the data host, by name (an unknown name refuses).

Firewall: this module imports the TRAIN builder; the TRAIN builder (``build_packets``,
``hunt_packets``, ``hunt_sandbox``) never references this module (pinned by a test), so a
generator's packet stays TRAIN-only.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

from sibyl.research import hunt, hunt_crypto, hunt_weather
from sibyl.research import hunt_clusters as hk
from sibyl.research import hunt_crypto_forward as hcf
from sibyl.research import hunt_packets as hp
from sibyl.research.verdicts import HUNT_SUBJECT_KIND
from sibyl.research.weather_v4 import hunt_quotes as hq


def _train_builder() -> ModuleType:
    """``scripts/hunt/build_packets.py`` (a script, not a package): the loaded module when
    there is one, else loaded from this directory under the name its tests use."""
    name = "hunt_build_packets"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parent / "build_packets.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError("scripts/hunt/build_packets.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bp = _train_builder()

#: The TRAIN sandbox exports this reader reproduces (the same objects, not a copy).
WEATHER_EXPORTS: tuple[Any, ...] = bp.EXPORTS["weather"]
#: TRAIN's wx_quotes: the export's columns, then the stamped cluster key (as the builder).
QUOTE_COLUMNS: tuple[str, ...] = (*(c for c, _ in WEATHER_EXPORTS[0].columns), hk.COLUMN)
VERDICT_COLUMNS: tuple[str, ...] = tuple(c for c, _ in WEATHER_EXPORTS[1].columns)
QUOTES_TABLE, VERDICTS_TABLE = WEATHER_EXPORTS[0].table, WEATHER_EXPORTS[1].table
#: The crypto look's verdict export (crypto plan step 6): ``venue_determination`` rows of
#: ``domain='crypto'``, bounded by the event's close day (no packet runs it).
CRYPTO_VERDICTS = bp.ExportSpec(
    "crypto_verdicts", hunt.VERDICT_SQL_CRYPTO,
    (("ticker", "TEXT"), ("venue_result", "TEXT"), ("venue_status", "TEXT"),
     ("venue_expiration_value", "TEXT"), ("close_et_date", "TEXT")),
    "close_et_date",
)  # fmt: skip
#: The domains a look reads, and the charge's record of each one's sources.
SOURCE_KEYS = {
    "weather": ("wx_quotes_source", "wx_verdicts_source"),
    "crypto": ("crypto_quotes_source", "crypto_verdicts_source"),
}

#: kind -> (its charge stage, its look stage)
KIND_STAGES = {
    "validate": (hunt.STAGE_CHARGE, hunt.STAGE_VALIDATE),
    "forward": (hunt.STAGE_FWD_CHARGE, hunt.STAGE_FORWARD),
}
#: the ledger read's name: on build_packets.LEDGER_SQL_NAMES, so a routed runner sends it to
#: the ledger's target and the exports to the data's
LEDGER_QUERY: str = bp.LOOK_LEDGER_QUERY


def look_query_names() -> tuple[str, ...]:
    """Every query name :func:`read_look_rows` can send (the ledger read, each weather
    export, the wx20 verdict export and its table probe): the forward look routes each
    before the look, where an unroutable name would otherwise be the non-PASS bit."""
    exports = (s.sql for s in WEATHER_EXPORTS)
    return (LEDGER_QUERY, *exports, hunt.VERDICT_SQL_WX20, bp.WX20_VERDICT_TABLE_SQL,
            CRYPTO_VERDICTS.sql)  # fmt: skip


_STAGES_SQL = ", ".join(f"'{s}'" for pair in KIND_STAGES.values() for s in pair)


def ledger_sql(domain: str) -> str:
    """The ledger read: every ``domain`` hunt charge and look row (the fingerprint is matched
    in Python by the harness's own ``_committed_charge``)."""
    if domain not in SOURCE_KEYS:
        raise LookRefused("BAD_DOMAIN", f"a look reads {sorted(SOURCE_KEYS)}, not {domain!r}")
    return (
        "SELECT subject_fingerprint, stage, reason_detail, bar, verdict_id\n"
        "FROM research_verdicts\n"
        f"WHERE subject_kind = '{HUNT_SUBJECT_KIND}' AND domain = '{domain}'"
        f" AND stage IN ({_STAGES_SQL})"
    )  # noqa: S608 — constants only (domain is one of SOURCE_KEYS)


# The SQL day must be the harness's hunt_day: an ET civil day that starts at midnight.
if hunt.HUNT_DAY_BASIS.value.day_start != timedelta(0):  # pragma: no cover — a basis change
    raise ImportError("look_reader's SQL day assumes a midnight-start HUNT_DAY_BASIS")
_ZONE = hunt.HUNT_DAY_BASIS.zone.key


Row = dict[str, Any]


class LookRefused(Exception):
    """The reader will not read: ``code`` names the rule."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


#: The weather ledger read (as before ``ledger_sql`` took a domain).
LEDGER_SQL = ledger_sql("weather")
#: A crypto extract covers the recorder's data to ``extracted_at`` less this: the recorder
#: writes its parquet every 5 minutes (``weather_v4_book_recorder.py``), so rows of the last
#: minutes before the listing may not be on disk yet.
RECORDER_FLUSH_MARGIN_S = 600
#: While a span is running, a look's extract must cover up to the look instant less this.
EXTRACT_MAX_AGE_S = 3600


@dataclass(frozen=True)
class LookBounds:
    """The look's range: ``[lo, hi]`` ET days; ``after`` (forward only): quotes observed
    strictly after this instant (the charge's ``registered_at``); ``cluster_partition``,
    ``quotes_source`` and ``verdicts_source``: the charge's records, verbatim (None: it
    records none)."""

    kind: str
    lo: str
    hi: str
    after: datetime | None
    cluster_partition: Any = None
    quotes_source: Any = None
    verdicts_source: Any = None
    domain: str = "weather"


@dataclass(frozen=True)
class LookSource:
    """Where the look's rows come from: the charge's recorded kind, checked."""

    kind: str
    verdicts_sql: str
    research_table: str | None = None
    extract: Path | None = None
    cadence_s: int | None = None
    #: crypto: the view's ±band count, from the charge (``build_view(k_bands=)``)
    k_bands: int | None = None


@dataclass(frozen=True)
class LookRows:
    bounds: LookBounds
    as_of: str
    quotes: list[dict[str, Any]]
    verdicts: list[dict[str, Any]]
    #: what was read (stdout only: the kind, the verdict export, a v4 extract's file,
    #: sha256 and replay counters); never written to a verdict row
    source: dict[str, Any] = field(default_factory=dict)
    #: crypto: ``build_view``'s market rows (``quotes`` holds its candle-shaped rows)
    markets: list[dict[str, Any]] = field(default_factory=list)
    look_source: LookSource | None = None


def look_bounds(
    ledger: Sequence[Mapping[str, Any]], fingerprint: str, kind: str, *,
    dates: tuple[str, str] | None = None, domain: str = "weather",
) -> LookBounds:  # fmt: skip
    """The bounds of ``fingerprint``'s ``kind`` look, from its ONE committed charge row in
    ``ledger`` (``domain``'s), narrowed to ``dates`` when given (which must lie inside the
    charge's)."""
    if kind not in KIND_STAGES:
        raise LookRefused("BAD_KIND", repr(kind))
    if domain not in SOURCE_KEYS:
        raise LookRefused("BAD_DOMAIN", repr(domain))
    charge_stage, look_stage = KIND_STAGES[kind]
    try:
        detail, bar = hunt._committed_charge(ledger, fingerprint, charge_stage)
    except hunt.SpecRefused as exc:
        raise LookRefused("NO_CHARGE", exc.reason) from None
    if any(
        r.get("stage") == look_stage and str(r.get("subject_fingerprint")) == fingerprint
        for r in ledger
    ):
        raise LookRefused("ALREADY_LOOKED", f"this fingerprint already has a {look_stage} verdict")
    after: datetime | None = None
    try:
        if kind == "validate":
            lo, hi = hunt.iso_range(bar.get("window"), "the charge's bar.window")
        else:
            span = bar.get("span")
            if not isinstance(span, Mapping):
                raise LookRefused("BAD_CHARGE", "the forward charge records no bar.span")
            after = hunt._registration(detail)
            if hunt._open_span(span) and "clock_end" in detail and detail["clock_end"] is None:
                # a forward-only season's charge: no clock, a span that never ends
                lo = hunt.iso_day(span.get("start"), "the forward charge's bar.span start")
                hi = hunt.OPEN_END
            else:
                lo, hi = hunt.iso_range(span, "the forward charge's bar.span")
                clock = hunt.iso_day(detail.get("clock_end"), "the forward charge's clock_end")
                if clock != hi:
                    raise LookRefused("BAD_CHARGE", f"clock_end {clock} is not bar.span.end {hi}")
            start_ts = _instant(span.get("start_ts"))
            if start_ts is None or start_ts != after:
                raise LookRefused(
                    "BAD_CHARGE",
                    f"bar.span.start_ts {span.get('start_ts')!r} is not registered_at {after}",
                )
            if hunt.hunt_day(after) != lo:
                raise LookRefused(
                    "BAD_CHARGE", f"registered on {hunt.hunt_day(after)}, not span start {lo}"
                )
    except hunt.SpecRefused as exc:
        raise LookRefused("BAD_CHARGE", exc.reason) from None
    if dates is not None:
        try:
            s, e = hunt.iso_range({"start": dates[0], "end": dates[1]}, "the requested dates")
        except hunt.SpecRefused as exc:
            raise LookRefused("DATE_OUTSIDE_CHARGE", exc.reason) from None
        if s < lo or e > hi:
            raise LookRefused(
                "DATE_OUTSIDE_CHARGE",
                f"requested [{s}, {e}] is not inside the charge's [{lo}, {hi}]",
            )
        lo, hi = s, e
    qkey, vkey = SOURCE_KEYS[domain]
    return LookBounds(kind, lo, hi, after, detail.get("cluster_partition"),
                      detail.get(qkey), detail.get(vkey), domain)  # fmt: skip


def look_partition(bounds: LookBounds) -> hk.Partition:
    """The partition the charge recorded, re-read from the committed map."""
    rec = bounds.cluster_partition
    if rec is None:
        raise LookRefused(
            "NO_CLUSTER_PARTITION", "the charge records no cluster_partition (no default)"
        )
    try:
        return hk.from_record(rec)
    except hk.ClusterMapChanged as exc:
        raise LookRefused("CLUSTER_MAP_CHANGED", str(exc)) from None
    except (hk.ClusterKeyError, OSError, ValueError) as exc:
        raise LookRefused("BAD_CLUSTER_PARTITION", str(exc)) from None


def clock_source_sha256() -> str:
    """Today's venue clock snapshot (the v4 builder's ``hq.SNAPSHOT_PATH``)."""
    return hashlib.sha256(hq.SNAPSHOT_PATH.read_bytes()).hexdigest()


def exposure_scoring_problem(domain: str) -> str | None:
    """Why a ``domain`` look cannot be scored yet, else None. A crypto look's fills must be
    one exposure unit per event (``hunt_crypto.exposure_rule``) at EVERY scoring site the
    look reaches (``hunt._judge_once``, ``forward_readiness``); until the harness routes them
    (it then lists the domain in ``hunt.EXPOSURE_SCORING_DOMAINS``, tau 2026-10-28 B1) a
    look would score every matching rung of a partition as its own fill."""
    if domain not in hunt.PICK_ONE_DOMAINS:
        return None
    if domain in getattr(hunt, "EXPOSURE_SCORING_DOMAINS", frozenset()):
        return None
    return (f"the harness does not yet score {domain} one exposure unit per event"
            " (hunt.EXPOSURE_SCORING_DOMAINS)")  # fmt: skip


def extract_range_problem(
    stats: Mapping[str, Any], bounds: LookBounds, cadence_s: int, at: datetime,
    series: Sequence[str] = (),
) -> tuple[str, str] | None:  # fmt: skip
    """``(code, detail)`` unless the extract's own range covers the look, else None. A
    short extract would not refuse: the look would read fewer decisions and spend its one
    bit on a shortfall (ADR-032 A10), so this runs before the look. The extract must name
    its ``extract_start`` / ``extract_end`` (UTC date folders) and ``grid_s``, or it refuses
    (EXTRACT_RANGE_UNKNOWN: an older or hand-built extract never skips the check); start
    on or before the span's first day; ``grid_s`` the charge's ``cadence_s``; its ``series``
    the charge's ``series`` as a set (EXTRACT_SERIES_MISMATCH; a duplicate refuses). Its
    COVERAGE is the earlier of the end of its last UTC date folder and its ``extracted_at``
    (the instant gmk listed the files) less :data:`RECORDER_FLUSH_MARGIN_S`: a folder range
    alone would let an old extract with a future ``--end`` pass. The coverage must reach the
    end of the span's last ET day, or, while the span is open or still running, the look
    instant less :data:`EXTRACT_MAX_AGE_S` (EXTRACT_RANGE_SHORT)."""
    raw = {k: stats.get(k) for k in ("extract_start", "extract_end", "grid_s")}
    try:
        start = date.fromisoformat(str(raw["extract_start"]))
        end = date.fromisoformat(str(raw["extract_end"]))
    except ValueError:
        return "EXTRACT_RANGE_UNKNOWN", f"the extract names no date range: {raw}"
    grid = raw["grid_s"]
    if type(grid) is not int:
        return "EXTRACT_RANGE_UNKNOWN", f"the extract names no grid_s: {raw}"
    if grid != cadence_s:
        return "EXTRACT_GRID_MISMATCH", f"grid_s {grid} is not the charge's cadence_s {cadence_s}"
    got = hunt.crypto_series(stats.get("series"))
    if isinstance(got, str):
        code = "EXTRACT_RANGE_UNKNOWN" if stats.get("series") is None else "EXTRACT_SERIES_MISMATCH"
        return code, f"the extract's {got}"
    if got != sorted(series):
        return "EXTRACT_SERIES_MISMATCH", f"the extract reads {got}, the charge {sorted(series)}"
    taken = _instant(stats.get("extracted_at"))
    if taken is None:
        return (
            "EXTRACT_RANGE_UNKNOWN",
            f"the extract names no extracted_at: {stats.get('extracted_at')!r}",
        )
    lo = date.fromisoformat(bounds.lo)
    if start > lo:
        return "EXTRACT_RANGE_SHORT", f"the extract starts {start}, after the look's {lo}"
    folders_end = datetime.combine(end + timedelta(days=1), time(0), tzinfo=UTC)
    covered = min(folders_end, taken - timedelta(seconds=RECORDER_FLUSH_MARGIN_S))
    need = at - timedelta(seconds=EXTRACT_MAX_AGE_S)
    if bounds.hi != hunt.OPEN_END:
        last_day_end = datetime.combine(
            date.fromisoformat(bounds.hi) + timedelta(days=1),
            time(0),
            tzinfo=hunt.HUNT_DAY_BASIS.zone,
        )
        need = min(need, last_day_end)
    if covered < need:
        return "EXTRACT_RANGE_SHORT", (
            f"the extract covers to {covered.astimezone(UTC).isoformat()} (folders to {end},"
            f" taken {taken.isoformat()}), before {need.astimezone(UTC).isoformat()}"
        )
    return None


def anchor_public_problem(stats: Mapping[str, Any]) -> str | None:
    """Why the extract cannot verify the priors' public time, else None (tau 2026-10-28):
    forward rows must carry the venue's real settlement instants (the determination
    capture's ``settlement_ts``, the extract's ``D`` lines), or no late settlement could be
    seen. Refuses when the extract read no completion log, or a log with no settlement
    instant at all (the capture before it records them)."""
    read, with_ts = stats.get("determinations_read"), stats.get("determinations_with_settlement")
    if type(read) is not int:
        return f"the extract read no determination log (determinations_read {read!r})"
    if not (type(with_ts) is int and with_ts > 0):
        return (f"the determination log ({read} events) records no settlement_ts: the priors'"
                " public time cannot be verified")  # fmt: skip
    return None


def _crypto_source(bounds: LookBounds, wx_quotes_v4: Path | None,
                   crypto_quotes: Path | None, at: datetime) -> LookSource:  # fmt: skip
    """A crypto charge's recorded source, checked: ``crypto_book_replay`` with today's
    anchor rule, and the crypto verdict export; the look's extract is ``crypto_quotes``,
    whose range must cover the look at ``at`` (:func:`extract_range_problem`)."""
    q, v = bounds.quotes_source, bounds.verdicts_source
    if q is None or v is None:
        raise LookRefused("NO_QUOTE_SOURCE", "the charge records no crypto_quotes_source /"
                          " crypto_verdicts_source (no default)")  # fmt: skip
    if not (isinstance(q, Mapping) and isinstance(v, Mapping)):
        raise LookRefused("BAD_QUOTE_SOURCE", f"{q!r} / {v!r} are not mappings")
    if q.get("kind") != hunt.QUOTE_SOURCE_CRYPTO_REPLAY:
        raise LookRefused("BAD_QUOTE_SOURCE", f"quote source kind {q.get('kind')!r}")
    if v.get("sql") != hunt.VERDICT_SQL_CRYPTO:
        raise LookRefused("BAD_QUOTE_SOURCE", f"verdict export {v.get('sql')!r}")
    if wx_quotes_v4 is not None:
        raise LookRefused(
            "QUOTE_SOURCE_MISMATCH", "a crypto charge reads the crypto recorder, not a v4 extract"
        )
    if crypto_quotes is None:
        raise LookRefused("QUOTE_SOURCE_MISMATCH", "the charge was built from the crypto"
                          " recorder's book: pass its crypto_quotes extract")  # fmt: skip
    cadence, k = q.get("cadence_s"), q.get("k_bands")
    if not (type(cadence) is int and 60 <= cadence <= 3600 and cadence % 60 == 0):
        raise LookRefused("BAD_QUOTE_SOURCE", f"cadence_s {cadence!r}")
    if not (type(k) is int and k >= 0):
        raise LookRefused("BAD_QUOTE_SOURCE", f"k_bands {k!r}")
    series = hunt.crypto_series(q.get("series"))
    if isinstance(series, str):
        raise LookRefused("BAD_QUOTE_SOURCE", f"the charge's {series}")
    if q.get("anchor_public_lag_s") != hunt_crypto.ANCHOR_PUBLIC_LAG_S:
        raise LookRefused(
            "QUOTE_SOURCE_CHANGED", f"anchor_public_lag_s {q.get('anchor_public_lag_s')!r} is"
            f" not today's {hunt_crypto.ANCHOR_PUBLIC_LAG_S}",
        )  # fmt: skip
    problem = exposure_scoring_problem(bounds.domain)
    if problem:
        raise LookRefused("EXPOSURE_SCORING_ABSENT", problem)
    try:
        # the WHOLE extract is parsed here, before the look, where a refusal is free: a
        # malformed line or a conflicting duplicate (two venue objects for one ticker, two
        # settlement records for one event) would otherwise refuse inside the look
        stats = hcf.read_extract(Path(crypto_quotes)).stats
    except (OSError, ValueError, EOFError) as exc:
        raise LookRefused("EXTRACT_UNREADABLE", f"{crypto_quotes}: {exc}") from None
    short = extract_range_problem(stats, bounds, cadence, at, series)
    if short:
        raise LookRefused(*short)
    unverified = anchor_public_problem(stats)
    if unverified:
        raise LookRefused("ANCHOR_PUBLIC_UNVERIFIED", unverified)
    return LookSource(hunt.QUOTE_SOURCE_CRYPTO_REPLAY, hunt.VERDICT_SQL_CRYPTO,
                      extract=Path(crypto_quotes), cadence_s=cadence, k_bands=k)  # fmt: skip


def look_source(
    bounds: LookBounds, wx_quotes_v4: Path | None, crypto_quotes: Path | None = None, *,
    at: datetime | None = None,
) -> LookSource:  # fmt: skip
    """The charge's recorded sources, checked against what this look would read. Matched on
    the KIND, the build parameters and the verdict export, never the extract's sha256.
    ``at``: the look instant (default: the hunt clock), which a crypto extract must cover."""
    if bounds.domain == "crypto":
        return _crypto_source(bounds, wx_quotes_v4, crypto_quotes, at or hunt._utcnow())
    if crypto_quotes is not None:
        raise LookRefused("QUOTE_SOURCE_MISMATCH",
                          "a weather charge does not read the crypto recorder")  # fmt: skip
    q, v = bounds.quotes_source, bounds.verdicts_source
    if q is None or v is None:
        raise LookRefused("NO_QUOTE_SOURCE", "the charge records no wx_quotes_source /"
                          " wx_verdicts_source (no default)")  # fmt: skip
    if not (isinstance(q, Mapping) and isinstance(v, Mapping)):
        raise LookRefused("BAD_QUOTE_SOURCE", f"{q!r} / {v!r} are not mappings")
    vsql = v.get("sql")
    if vsql not in (hunt.VERDICT_SQL_LEDGER, hunt.VERDICT_SQL_WX20):
        raise LookRefused("BAD_QUOTE_SOURCE", f"verdict export {vsql!r}")
    kind = q.get("kind")
    if kind == hunt.QUOTE_SOURCE_LEDGER:
        if wx_quotes_v4 is not None:
            raise LookRefused(
                "QUOTE_SOURCE_MISMATCH",
                "the charge was built from the ledger export, not a v4 extract",
            )
        if vsql != hunt.VERDICT_SQL_LEDGER:
            raise LookRefused("BAD_QUOTE_SOURCE", f"a ledger-export charge with {vsql!r}")
        return LookSource(kind, vsql)
    if kind != hunt.QUOTE_SOURCE_V4:
        raise LookRefused("BAD_QUOTE_SOURCE", f"quote source kind {kind!r}")
    if wx_quotes_v4 is None:
        raise LookRefused(
            "QUOTE_SOURCE_MISMATCH",
            "the charge was built from the v4 book: pass its wx_quotes_v4 extract",
        )
    cadence = q.get("cadence_s")
    if not (type(cadence) is int and cadence > 0):
        raise LookRefused("BAD_QUOTE_SOURCE", f"cadence_s {cadence!r}")
    if q.get("max_ttc_h") != hq.MAX_TTC_H:
        raise LookRefused(
            "QUOTE_SOURCE_CHANGED",
            f"max_ttc_h {q.get('max_ttc_h')!r} is not today's {hq.MAX_TTC_H}",
        )
    if q.get("clock_source_sha256") != clock_source_sha256():
        raise LookRefused("QUOTE_SOURCE_CHANGED",
                          "the venue clock snapshot changed since the charge")  # fmt: skip
    table = v.get("research_table")
    if vsql == hunt.VERDICT_SQL_WX20 and table != bp.WX20_VERDICT_TABLE:
        raise LookRefused("QUOTE_SOURCE_CHANGED",
                          f"research table {table!r} is not {bp.WX20_VERDICT_TABLE!r}")  # fmt: skip
    return LookSource(kind, vsql, table if isinstance(table, str) else None,
                      Path(wx_quotes_v4), cadence)  # fmt: skip


def in_look(row: Mapping[str, Any], bounds: LookBounds) -> bool:
    """The export SQL's ``WHERE`` (:func:`export_sql`), for rows built in Python: a quote's
    target day in ``[lo, hi]``, observed on or after ``lo``, decided on or before ``hi``,
    and (forward) observed after the registration. A row whose fields cannot be read is
    KEPT, so :func:`check_rows` refuses the read (never a silent drop)."""
    td = hp.parse_date(row.get("target_date"))
    qo, pa = _instant(row.get("quote_observed_at")), _instant(row.get("predicted_at"))
    if td is None or qo is None or pa is None:
        return True
    if not bounds.lo <= td.isoformat() <= bounds.hi:
        return False
    if hunt.hunt_day(qo) < bounds.lo or hunt.hunt_day(pa) > bounds.hi:
        return False
    return bounds.after is None or qo > bounds.after


def v4_quote_rows(source: LookSource, bounds: LookBounds, as_of: str) -> tuple[
    list[list[Any]], dict[str, Any]
]:  # fmt: skip
    """The v4 extract's ``wx_quotes`` rows inside the look (as TRAIN's builder makes them),
    and what was read."""
    assert source.extract is not None and source.cadence_s is not None
    names = [c for c, _ in WEATHER_EXPORTS[0].columns]
    try:
        stats = hq.read_stats(source.extract)
        built = hq.quote_rows(
            hq.read_grid(source.extract), clocks=hq.load_clocks(), train_start=bounds.lo,
            train_end=bounds.hi, as_of=as_of, cadence_s=source.cadence_s,
        )  # fmt: skip
        sha = hashlib.sha256(Path(source.extract).read_bytes()).hexdigest()
    except (OSError, ValueError, EOFError) as exc:
        raise bp.BuildError(f"wx_quotes v4 extract {source.extract}: {exc}") from exc
    kept = [r for r in built.rows if in_look(r, bounds)]
    read = {"extract_file": Path(source.extract).name, "extract_sha256": sha,
            "replay": stats, "census": {**built.census, "in_look": len(kept)}}  # fmt: skip
    return [[r[c] for c in names] for r in kept], read


def _instant(raw: Any) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo is not None and t.utcoffset() is not None else None


def _et_day(col: str) -> str:
    return f"(({col})::timestamptz AT TIME ZONE '{_ZONE}')::date"


def export_sql(spec: Any, bounds: LookBounds) -> str:
    """The TRAIN export ``spec``'s committed body, as JSON arrays of its columns, inside
    the look's bounds (bound as psql variables, never formatted into the text)."""
    cols = ", ".join(f"z.{c}" for c, _ in spec.columns)
    # target_date is the venue's own day, 'YYYY-MM-DD' text the TRAIN body parses from the
    # ticker: parsed as text, no instant and no session zone involved.
    td = "to_date(z.target_date, 'YYYY-MM-DD')"
    where = [f"{td} >= DATE :'look_lo'", f"{td} <= DATE :'look_hi'"]
    if spec.table == QUOTES_TABLE:
        where += [
            f"{_et_day('z.quote_observed_at')} >= DATE :'look_lo'",
            f"{_et_day('z.predicted_at')} <= DATE :'look_hi'",
        ]
        if bounds.after is not None:
            where.append("z.quote_observed_at::timestamptz > :'look_after'::timestamptz")
    return (
        f"SELECT json_build_array({cols})::text FROM (\n{bp.load_sql(spec.sql)}\n) z\n"
        "WHERE " + "\n  AND ".join(where)
    )


def check_rows(table: str, rows: Sequence[Mapping[str, Any]], bounds: LookBounds) -> None:
    """Refuse unless every row is inside ``bounds`` (and every quote is fresh, as TRAIN)."""
    lo, hi = bounds.lo, bounds.hi
    for i, r in enumerate(rows):
        td = hp.parse_date(r.get("target_date"))
        if td is None or not lo <= td.isoformat() <= hi:
            raise LookRefused(
                "ROW_OUTSIDE_LOOK", f"{table} row {i}: target_date {r.get('target_date')!r}"
                f" is not in [{lo}, {hi}]"
            )  # fmt: skip
        if table != QUOTES_TABLE:
            continue
        qo, pa = _instant(r.get("quote_observed_at")), _instant(r.get("predicted_at"))
        if qo is None or pa is None:
            raise LookRefused("ROW_OUTSIDE_LOOK", f"{table} row {i}: an unreadable instant")
        if hunt.hunt_day(qo) < lo or hunt.hunt_day(pa) > hi:
            raise LookRefused(
                "ROW_OUTSIDE_LOOK", f"{table} row {i}: observed {hunt.hunt_day(qo)} /"
                f" decided {hunt.hunt_day(pa)} outside [{lo}, {hi}]"
            )  # fmt: skip
        if bounds.after is not None and not qo > bounds.after:
            raise LookRefused(
                "ROW_OUTSIDE_LOOK",
                f"{table} row {i}: observed at/before registration {bounds.after}",
            )
        age = hp.quote_age_class(str(r["predicted_at"]), str(r["quote_observed_at"]))
        if age == "late":
            raise LookRefused("ROW_AFTER_CUT", f"{table} row {i}: quote after decision")
        if age == "stale":
            raise LookRefused(
                "ROW_STALE", f"{table} row {i}: quote older than {hp.MAX_QUOTE_AGE_S}s"
            )


def read_ledger(runner: Any, domain: str = "weather") -> list[dict[str, Any]]:
    """Every ``domain`` hunt charge / look row, read-only."""
    body = bp.json_objects_sql(ledger_sql(domain))
    out = runner(name=LEDGER_QUERY, sql=body, variables={}, timeout_s=bp.QUERY_TIMEOUT_S["weather"])
    rows: list[dict[str, Any]] = bp._parse_lines(LEDGER_QUERY, out, dict)
    return rows


def _look_exports(source: LookSource) -> list[Any]:
    """The weather exports a look reads for ``source``: a wx20 charge's verdicts are the
    union export."""
    specs = list(WEATHER_EXPORTS)
    if source.verdicts_sql == hunt.VERDICT_SQL_WX20:
        specs[1] = dataclasses.replace(specs[1], sql=hunt.VERDICT_SQL_WX20)
    return specs


def look_query_bodies(bounds: LookBounds, source: LookSource) -> list[tuple[str, str]]:
    """Every query the look sends after its ledger read, ``(name, sql)``, exactly as
    :func:`read_look_rows` sends it (it sends these bodies): the wx20 table probe, then
    each export not built from a v4 extract. Rendered from the ledger alone, so the forward
    look checks them all (``bp.check_query``) BEFORE the look, where a refusal is free."""
    out: list[tuple[str, str]] = []
    if source.kind == hunt.QUOTE_SOURCE_CRYPTO_REPLAY:
        cols = ", ".join(f"z.{c}" for c, _ in CRYPTO_VERDICTS.columns)
        body = (
            f"SELECT json_build_array({cols})::text FROM (\n{bp.load_sql(CRYPTO_VERDICTS.sql)}\n) z"
        )
        return [(CRYPTO_VERDICTS.sql, body)]
    if source.verdicts_sql == hunt.VERDICT_SQL_WX20:
        probe = bp.json_objects_sql(bp.load_sql(bp.WX20_VERDICT_TABLE_SQL))
        out.append((bp.WX20_VERDICT_TABLE_SQL, probe))
    for spec in _look_exports(source):
        if not (spec.table == QUOTES_TABLE and source.kind == hunt.QUOTE_SOURCE_V4):
            out.append((spec.sql, export_sql(spec, bounds)))
    return out


def crypto_look_rows(
    source: LookSource, bounds: LookBounds, partition: hk.Partition, *, runner: Any,
    variables: Mapping[str, str], body: str,
) -> tuple[list[Row], list[Row], list[Row], dict[str, Any]]:  # fmt: skip
    """A crypto look's ``(markets, candles, verdicts, read)``: the verdict export (finalized
    rows of the tickers the extract recorded), then the extract turned into ``build_view``'s
    rows inside the look (:func:`hunt_crypto_forward.forward_rows`), every market row keyed
    under the charge's partition."""
    assert source.extract is not None and source.cadence_s is not None
    text = runner(name=CRYPTO_VERDICTS.sql, sql=body, variables=dict(variables),
                  timeout_s=bp.QUERY_TIMEOUT_S["weather"])  # fmt: skip
    raw = bp._parse_lines(CRYPTO_VERDICTS.sql, text, list)
    names = [c for c, _ in CRYPTO_VERDICTS.columns]
    for i, r in enumerate(raw):
        if len(r) != len(names):
            raise bp.BuildError(
                f"{CRYPTO_VERDICTS.sql}: row {i} has {len(r)} values, not {len(names)}"
            )
    verdicts = [dict(zip(names, r, strict=True)) for r in bp._coerce(CRYPTO_VERDICTS, raw)]
    try:
        ex = hcf.read_extract(source.extract)
        sha = hashlib.sha256(Path(source.extract).read_bytes()).hexdigest()
    except (OSError, ValueError, EOFError) as exc:
        raise bp.BuildError(f"crypto_quotes extract {source.extract}: {exc}") from exc
    try:
        built = hcf.forward_rows(ex, verdicts, cadence_s=source.cadence_s, lo=bounds.lo,
                                 hi=bounds.hi, after=bounds.after)  # fmt: skip
        markets = hk.stamp(built.markets, partition)
    except hk.ClusterKeyError as exc:
        raise LookRefused("CLUSTER_KEY", f"crypto markets: {exc}") from None
    except hunt.SpecRefused as exc:
        raise LookRefused("BAD_SOURCE_ROWS", exc.reason) from None
    recorded = {m["ticker"] for m in markets}
    final = [v for v in verdicts if v["ticker"] in recorded
             and str(v.get("venue_status") or "").strip().lower() == "finalized"]  # fmt: skip
    read = {"extract_file": Path(source.extract).name, "extract_sha256": sha,
            "replay": ex.stats, "census": built.census}  # fmt: skip
    return markets, built.candles, final, read


def read_look_rows(
    fingerprint: str, kind: str, *, runner: Any, dates: tuple[str, str] | None = None,
    now: Callable[[], datetime] | None = None, wx_quotes_v4: Path | None = None,
    domain: str = "weather", crypto_quotes: Path | None = None,
) -> LookRows:  # fmt: skip
    """``fingerprint``'s ``kind`` ("validate" | "forward") look rows: the ledger is read
    first (no data query runs for a refused look), then each TRAIN weather export inside
    the charge's bounds, from the source the charge records (``wx_quotes_v4``: the v4
    extract a v4 charge's quotes are built from). A crypto charge (``domain="crypto"``)
    reads the crypto verdict export and its ``crypto_quotes`` extract
    (:func:`crypto_look_rows`). ``now`` is the look instant (default: the hunt clock)."""
    bounds = look_bounds(read_ledger(runner, domain), fingerprint, kind, dates=dates,
                         domain=domain)  # fmt: skip
    at = (now or hunt._utcnow)()
    if at.tzinfo is None or at.utcoffset() is None:
        raise LookRefused("BAD_CLOCK", f"{at!r} has no zone")
    if bounds.after is not None and not at > bounds.after:
        raise LookRefused("LOOK_BEFORE_REGISTRATION", f"{at} is not after {bounds.after}")
    partition = look_partition(bounds)  # before any data query
    source = look_source(bounds, wx_quotes_v4, crypto_quotes, at=at)  # and so are the sources
    as_of = at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    variables = {
        "domain": "weather",
        "train_end": bounds.hi,  # the TRAIN body's own upper bound: the look's last day
        "as_of": as_of,
        "max_quote_age_s": str(hp.MAX_QUOTE_AGE_S),
        "look_lo": bounds.lo,
        "look_hi": bounds.hi,
    }
    if bounds.after is not None:
        variables["look_after"] = bounds.after.isoformat()
    read: dict[str, Any] = {"kind": source.kind, "verdicts_sql": source.verdicts_sql}
    if source.kind == hunt.QUOTE_SOURCE_CRYPTO_REPLAY:
        ((name, body),) = look_query_bodies(bounds, source)  # what the pre-look check saw
        markets, candles, verdicts, got = crypto_look_rows(
            source, bounds, partition, runner=runner, variables=variables, body=body
        )
        read.update(got)
        return LookRows(bounds, as_of, candles, verdicts, read, markets, source)
    specs = _look_exports(source)
    bodies = dict(look_query_bodies(bounds, source))  # exactly what the pre-look check saw
    if source.verdicts_sql == hunt.VERDICT_SQL_WX20:
        variables["wx20_verdict_table"] = bp.WX20_VERDICT_TABLE
        text = runner(name=bp.WX20_VERDICT_TABLE_SQL, sql=bodies[bp.WX20_VERDICT_TABLE_SQL],
                      variables=variables, timeout_s=bp.QUERY_TIMEOUT_S["weather"])  # fmt: skip
        present = bp._parse_lines(bp.WX20_VERDICT_TABLE_SQL, text, dict)
        if len(present) != 1 or present[0].get("present") is not True:
            raise LookRefused("VERDICT_TABLE_ABSENT",
                              f"{bp.WX20_VERDICT_TABLE} is not present ({present!r})")  # fmt: skip
    out: dict[str, list[dict[str, Any]]] = {}
    for spec in specs:
        names = [c for c, _ in spec.columns]
        if spec.table == QUOTES_TABLE and source.kind == hunt.QUOTE_SOURCE_V4:
            raw, v4_read = v4_quote_rows(source, bounds, as_of)
            read.update(v4_read)
        else:
            text = runner(
                name=spec.sql, sql=bodies[spec.sql], variables=variables,
                timeout_s=bp.QUERY_TIMEOUT_S["weather"],
            )  # fmt: skip
            raw = bp._parse_lines(spec.sql, text, list)
        for i, r in enumerate(raw):
            if len(r) != len(names):
                raise bp.BuildError(f"{spec.sql}: row {i} has {len(r)} values, not {len(names)}")
        dicts = [dict(zip(names, r, strict=True)) for r in bp._coerce(spec, raw)]
        check_rows(spec.table, dicts, bounds)
        if spec.table == QUOTES_TABLE:
            try:
                dicts = hk.stamp(dicts, partition)
            except hk.ClusterKeyError as exc:
                raise LookRefused("CLUSTER_KEY", f"{spec.table}: {exc}") from None
        out[spec.table] = dicts
    return LookRows(bounds, as_of, out[QUOTES_TABLE], out[VERDICTS_TABLE], read)


def look_view(
    spec: Mapping[str, Any], rows: LookRows, *, outcomes: bool = True
) -> hunt_weather.WeatherView | hunt_crypto.CryptoView:
    """The look's book and outcomes through TRAIN's OWN view builder
    (:func:`hunt_weather.build_view`, which the packet's ``train.sqlite`` is read through;
    crypto: :func:`hunt_crypto.build_view` at the charge's ``k_bands`` and ``cadence_s``),
    so a holdout or forward look is scored exactly as TRAIN was. ``outcomes=False`` (the
    dry run): outcome-blind, no verdict handed to the view."""
    verdicts = rows.verdicts if outcomes else None
    src = rows.look_source
    if src is not None and src.kind == hunt.QUOTE_SOURCE_CRYPTO_REPLAY:
        assert src.k_bands is not None and src.cadence_s is not None
        # check_rules_text=False (tau ruling (B), 2026-10-29): forward rows carry no rules
        # text (hunt_crypto_forward.forward_rows copies only the ticker, event, strike and
        # time fields), so the per-market rules-text check cannot run here; forward
        # rules-text drift is follow-up #2755. The rule-regime date check still runs.
        return hunt_crypto.build_view(spec, rows.markets, rows.quotes, verdicts,
                                      k_bands=src.k_bands, cadence_s=src.cadence_s,
                                      require_settlement_ts=True,
                                      check_rules_text=False)  # fmt: skip
    return hunt_weather.build_view(spec, rows.quotes, verdicts)


def settled_tickers(verdicts: Sequence[Mapping[str, Any]]) -> frozenset[str]:
    """The tickers the venue has SETTLED, without their result: the outcome-blind
    readiness census's one read of a verdict row, projected to one bit at once (the
    result values ``build_view`` maps to a side, never which side)."""
    return frozenset(
        str(v["ticker"]) for v in verdicts
        if str(v.get("venue_result") or "").strip().lower() in hunt_weather._SIDES
    )  # fmt: skip
