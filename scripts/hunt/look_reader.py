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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

from sibyl.research import hunt, hunt_weather
from sibyl.research import hunt_clusters as hk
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
    return (LEDGER_QUERY, *exports, hunt.VERDICT_SQL_WX20, bp.WX20_VERDICT_TABLE_SQL)


_STAGES_SQL = ", ".join(f"'{s}'" for pair in KIND_STAGES.values() for s in pair)
#: The ledger read: every weather hunt charge and look row (the fingerprint is matched in
#: Python by the harness's own ``_committed_charge``).
LEDGER_SQL = (
    "SELECT subject_fingerprint, stage, reason_detail, bar, verdict_id\n"
    "FROM research_verdicts\n"
    f"WHERE subject_kind = '{HUNT_SUBJECT_KIND}' AND domain = 'weather'"
    f" AND stage IN ({_STAGES_SQL})"
)  # noqa: S608 — constants only

# The SQL day must be the harness's hunt_day: an ET civil day that starts at midnight.
if hunt.HUNT_DAY_BASIS.value.day_start != timedelta(0):  # pragma: no cover — a basis change
    raise ImportError("look_reader's SQL day assumes a midnight-start HUNT_DAY_BASIS")
_ZONE = hunt.HUNT_DAY_BASIS.zone.key


class LookRefused(Exception):
    """The reader will not read: ``code`` names the rule."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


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


@dataclass(frozen=True)
class LookSource:
    """Where the look's rows come from: the charge's recorded kind, checked."""

    kind: str
    verdicts_sql: str
    research_table: str | None = None
    extract: Path | None = None
    cadence_s: int | None = None


@dataclass(frozen=True)
class LookRows:
    bounds: LookBounds
    as_of: str
    quotes: list[dict[str, Any]]
    verdicts: list[dict[str, Any]]
    #: what was read (stdout only: the kind, the verdict export, a v4 extract's file,
    #: sha256 and replay counters); never written to a verdict row
    source: dict[str, Any] = field(default_factory=dict)


def look_bounds(
    ledger: Sequence[Mapping[str, Any]], fingerprint: str, kind: str, *,
    dates: tuple[str, str] | None = None,
) -> LookBounds:  # fmt: skip
    """The bounds of ``fingerprint``'s ``kind`` look, from its ONE committed charge row in
    ``ledger``, narrowed to ``dates`` when given (which must lie inside the charge's)."""
    if kind not in KIND_STAGES:
        raise LookRefused("BAD_KIND", repr(kind))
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
    return LookBounds(kind, lo, hi, after, detail.get("cluster_partition"),
                      detail.get("wx_quotes_source"), detail.get("wx_verdicts_source"))  # fmt: skip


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


def look_source(bounds: LookBounds, wx_quotes_v4: Path | None) -> LookSource:
    """The charge's recorded sources, checked against what this look would read. Matched on
    the KIND, the build parameters and the verdict export, never the extract's sha256."""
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


def read_ledger(runner: Any) -> list[dict[str, Any]]:
    """Every weather hunt charge / look row, read-only."""
    body = bp.json_objects_sql(LEDGER_SQL)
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
    if source.verdicts_sql == hunt.VERDICT_SQL_WX20:
        probe = bp.json_objects_sql(bp.load_sql(bp.WX20_VERDICT_TABLE_SQL))
        out.append((bp.WX20_VERDICT_TABLE_SQL, probe))
    for spec in _look_exports(source):
        if not (spec.table == QUOTES_TABLE and source.kind == hunt.QUOTE_SOURCE_V4):
            out.append((spec.sql, export_sql(spec, bounds)))
    return out


def read_look_rows(
    fingerprint: str, kind: str, *, runner: Any, dates: tuple[str, str] | None = None,
    now: Callable[[], datetime] | None = None, wx_quotes_v4: Path | None = None,
) -> LookRows:  # fmt: skip
    """``fingerprint``'s ``kind`` ("validate" | "forward") look rows: the ledger is read
    first (no data query runs for a refused look), then each TRAIN weather export inside
    the charge's bounds, from the source the charge records (``wx_quotes_v4``: the v4
    extract a v4 charge's quotes are built from). ``now`` is the look instant (default:
    the hunt clock)."""
    bounds = look_bounds(read_ledger(runner), fingerprint, kind, dates=dates)
    at = (now or hunt._utcnow)()
    if at.tzinfo is None or at.utcoffset() is None:
        raise LookRefused("BAD_CLOCK", f"{at!r} has no zone")
    if bounds.after is not None and not at > bounds.after:
        raise LookRefused("LOOK_BEFORE_REGISTRATION", f"{at} is not after {bounds.after}")
    partition = look_partition(bounds)  # before any data query
    source = look_source(bounds, wx_quotes_v4)  # and so are the sources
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


def look_view(spec: Mapping[str, Any], rows: LookRows) -> hunt_weather.WeatherView:
    """The look's book and outcomes through TRAIN's OWN view builder
    (:func:`hunt_weather.build_view`, which the packet's ``train.sqlite`` is read through),
    so a holdout or forward look is scored exactly as TRAIN was."""
    return hunt_weather.build_view(spec, rows.quotes, rows.verdicts)


def settled_tickers(verdicts: Sequence[Mapping[str, Any]]) -> frozenset[str]:
    """The tickers the venue has SETTLED, without their result: the outcome-blind
    readiness census's one read of a verdict row, projected to one bit at once (the
    result values ``build_view`` maps to a side, never which side)."""
    return frozenset(
        str(v["ticker"]) for v in verdicts
        if str(v.get("venue_result") or "").strip().lower() in hunt_weather._SIDES
    )  # fmt: skip
