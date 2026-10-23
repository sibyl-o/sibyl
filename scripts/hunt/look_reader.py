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
  STRICTLY after ``registered_at``.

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

Firewall: this module imports the TRAIN builder; the TRAIN builder (``build_packets``,
``hunt_packets``, ``hunt_sandbox``) never references this module (pinned by a test), so a
generator's packet stays TRAIN-only.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

from sibyl.research import hunt
from sibyl.research import hunt_clusters as hk
from sibyl.research import hunt_packets as hp
from sibyl.research.verdicts import HUNT_SUBJECT_KIND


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
LEDGER_QUERY = "look_ledger"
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
    strictly after this instant (the charge's ``registered_at``); ``cluster_partition``:
    the charge's recorded partition, verbatim (None: it records none)."""

    kind: str
    lo: str
    hi: str
    after: datetime | None
    cluster_partition: Any = None


@dataclass(frozen=True)
class LookRows:
    bounds: LookBounds
    as_of: str
    quotes: list[dict[str, Any]]
    verdicts: list[dict[str, Any]]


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
            lo, hi = hunt.iso_range(span, "the forward charge's bar.span")
            after = hunt._registration(detail)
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
    return LookBounds(kind, lo, hi, after, detail.get("cluster_partition"))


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
    body = f"SELECT row_to_json(z)::text FROM (\n{LEDGER_SQL}\n) z"
    out = runner(name=LEDGER_QUERY, sql=body, variables={}, timeout_s=bp.QUERY_TIMEOUT_S["weather"])
    rows: list[dict[str, Any]] = bp._parse_lines(LEDGER_QUERY, out, dict)
    return rows


def read_look_rows(
    fingerprint: str, kind: str, *, runner: Any, dates: tuple[str, str] | None = None,
    now: Callable[[], datetime] | None = None,
) -> LookRows:  # fmt: skip
    """``fingerprint``'s ``kind`` ("validate" | "forward") look rows: the ledger is read
    first (no data query runs for a refused look), then each TRAIN weather export inside
    the charge's bounds. ``now`` is the look instant (default: the hunt clock)."""
    bounds = look_bounds(read_ledger(runner), fingerprint, kind, dates=dates)
    at = (now or hunt._utcnow)()
    if at.tzinfo is None or at.utcoffset() is None:
        raise LookRefused("BAD_CLOCK", f"{at!r} has no zone")
    if bounds.after is not None and not at > bounds.after:
        raise LookRefused("LOOK_BEFORE_REGISTRATION", f"{at} is not after {bounds.after}")
    partition = look_partition(bounds)  # before any data query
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
    out: dict[str, list[dict[str, Any]]] = {}
    for spec in WEATHER_EXPORTS:
        names = [c for c, _ in spec.columns]
        text = runner(
            name=spec.sql, sql=export_sql(spec, bounds), variables=variables,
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
    return LookRows(bounds, as_of, out[QUOTES_TABLE], out[VERDICTS_TABLE])
