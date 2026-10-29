#!/usr/bin/env python3
"""Build one hunt data packet (PILOT PR3, PLAN §3 "Data packets") for one domain.

Usage::

    scripts/hunt/build_packets.py --domain weather --week 2026-W43 \\
        --train-end 2026-10-18 --as-of 2026-10-19T17:00Z --cluster-partition nws \\
        --ledger gmk --out data/hunt/packets

Inputs: the committed queries in ``scripts/hunt/sql/`` (each one SELECT), run on gmk's
PostgreSQL READ-ONLY: the SQL goes to ``docker exec -i sibyl-db-1 psql`` over ssh
STDIN, wrapped in ``BEGIN READ ONLY; SET LOCAL statement_timeout ...; ...; ROLLBACK``.
``train_end`` / ``as_of`` / ``domain`` / ``window_h`` / ``max_quote_age_s`` are bound as
psql ``-v`` variables (``:'name'`` in the SQL) after a strict format check; the builder
never formats them into SQL text. Nothing is ever copied to gmk and nothing is written
there. No venue (Kalshi) call and no LLM call is made.

Ledger and data (two targets): the LEDGER reads (``hunt_windows.sql``, ``hunt_charges.sql``;
the names in :data:`LEDGER_SQL_NAMES`, the one list) run on ``--ledger`` (required, no
default): ``gmk``, gmk's ``sibyl-db-1`` at ``--ssh-host``, or ``dev``, the Mac dev
container's ``--dev-database`` (default ``sibyl_gmk``), so a dev charge reaches
``charged_fingerprints``. Every other committed query is DATA (:data:`DATA_SQL_NAMES`) and
runs on ``--data-ssh-host``'s ``sibyl-db-1`` when given, else on the ledger's target (one
copy serves both: ``--ledger gmk`` alone is the build before the routing; ``--ledger dev``
alone reads a dev copy's data, as before). A query name on neither list runs nowhere
(UNROUTED, exit 1). The data card's ``routing`` records the two targets (host, container,
database).

TRAIN only, checked three ways: every committed query restricts its rows to TRAIN
clusters (weather: contract target date <= train_end; NFL: game ET kickoff date <=
train_end) as well as to rows ingested before as_of; every query emits the column that
carries its cluster date (:data:`CLUSTER_DATE_COLUMN`), checked per source as it
arrives; and before anything is written every emitted card row, the data card's
``inputs`` digest included, is scanned again (``hunt_packets.assert_cards_train_only``).

Holdout windows: the FIRST query reads the hunt ledger (``hunt_windows.sql``:
``research_verdicts`` window_open records of the domain, their ``reason_detail.holdout``,
and its validate charges, their ``bar.window``). The build
refuses when ``train_end`` is on or after any opened window's start, or a window's start
is unreadable; an unreadable ledger is a failure (exit 1), never "no windows".

Charged ideas (audit gap 11, tau 2026-10-23): the SECOND query (``hunt_charges.sql``) reads the
domain's hunt ``validate_charge`` / ``forward_charge`` rows and their
``reason_detail.generator_fingerprint`` (``hunt.generator_fingerprint``: window-agnostic, the
key V2 checks). They go into the packet's ``graveyard.json`` as ``charged_fingerprints``, and
the cycle's V2 refuses each: a spec that spent alpha is never re-tested, whatever its look did.
A charge row without that field (written before it existed) refuses the build (exit 2,
LEDGER_CHARGE_UNKEYED, naming the rows): never skipped. An unreadable read is exit 1.

Weather quotes from the v4 book (weather-20): with ``--wx-quotes-v4 <extract.csv.gz>`` (the
output of ``scripts/hunt/wx20_book_extract.py``) the ``wx_quotes`` table is built from the v4
recorder's replayed order book for every recorded series instead of ``wx_export_quotes.sql``
(:mod:`sibyl.research.weather_v4.hunt_quotes`: same columns; the close from the venue rules
snapshot; ``--wx-train-start`` and ``--wx-cadence-s`` bound it). The manifest then hashes the
extract file in place of that query, and the data card declares the source and its row census
as ``wx_quotes_source``. Every other table and card is unchanged (``wx_verdicts`` still reads
``venue_determination``).

Weather cluster key (tau 2026-10-23): ``--cluster-partition {nws,census,event}`` is
required for weather. Every ``wx_quotes`` row gets a ``cluster_key`` column stamped by
:mod:`sibyl.research.hunt_clusters` (``event``: the event_ticker; ``nws`` / ``census``:
``<target_date>|<group>`` from the committed map), whatever the quote source. The map's
sha256 is in the manifest (``cluster_map:<file>``) and the data card's
``cluster_partition``; a series the map does not name refuses (CLUSTER_KEY).

Weather quotes (F1): a quote is used only when observed at or before the decision and at
most ``max_quote_age_s`` (120 s) before it, in the data card and in the sandbox export;
the card declares ``max_quote_age_s`` and the late / stale exclusions as X of N.

Outputs, under ``<out>/<week>/<domain>/`` (written atomically; refuses an existing
directory): ``data_card.json``, ``terms_card.json``, ``anomalies.json``,
``graveyard.json``, ``packet.json`` (manifest + content_sha256), ``build_meta.json``
(timings, never hashed) and ``train.sqlite`` (the TRAIN sandbox for kill queries; see
``sibyl.research.hunt_sandbox``). Shapes: ``sibyl.research.hunt_packets``.

Sandbox tables (TRAIN only; no table carries a row past train_end or past the cut):
  weather: wx_quotes (cohort YES touch, quote observed <= decision, + cluster_key), wx_verdicts
           (latest venue verdict + rules text per ticker; venue_expiration_value is REAL, the
           venue's value only when it is a number, else NULL, and any other non-empty value,
           e.g. a bracket label "70° to 71°", is venue_value_label TEXT).
  nfl:     nfl_games (no scores/odds), nfl_snapshots (live ladder rows observed in the
           last ``--nfl-window-hours`` (default 24) before kickoff: the full pre-kickoff
           history is ~2.5M rows, so the export keeps the decision-relevant window
           rather than sampling; the window is declared on the data card as
           ``export_window_h``, so a spec reading nfl_snapshots knows it sees only
           the last N hours), nfl_results (settled_at < as_of, for exported tickers).

Exit codes: 0 built; 2 refused (missing/malformed train_end or as_of, as_of earlier
than train_end + 1 day, train_end on/after an opened holdout window's start, a row dated
after train_end or after kickoff, a stale or late weather quote, a schema mismatch, a
ledger charge row with no generator fingerprint, an existing output directory); 1 a query
or transport failure (the ledger reads included). A refusal writes nothing.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from sibyl.research import hunt
from sibyl.research import hunt_clusters as hk
from sibyl.research import hunt_cycle as hc
from sibyl.research import hunt_packets as hp
from sibyl.research.hunt_sandbox import SandboxTable, TrainSandbox
from sibyl.research.weather_v4 import book_replay, determinations
from sibyl.research.weather_v4 import hunt_quotes as hq

SQL_DIR = Path(__file__).resolve().parent / "sql"
#: statement_timeout per domain (the NFL fact query takes 70-74 s on gmk).
QUERY_TIMEOUT_S = {"weather": 120, "nfl": 300}
#: Extra wall time the transport gets beyond the statement timeout.
TRANSPORT_SLACK_S = 120
DEFAULT_NFL_WINDOW_H = 24
WINDOWS_SQL = "hunt_windows.sql"
CHARGES_SQL = "hunt_charges.sql"
#: The research verdict table #2676 writes for the weather-20 series (a schema clone of
#: venue_determination; tau 2026-10-23: a separate TABLE, not a domain value, so
#: domain-blind readers of venue_determination never see the rows).
WX20_VERDICT_TABLE = determinations.RESEARCH_TABLE
WX20_VERDICTS_SQL = "wx20_export_verdicts.sql"
WX20_VERDICT_TABLE_SQL = "wx20_verdict_table.sql"

#: The output column carrying each committed query's cluster date (None: no cluster date;
#: nfl_export_snapshots is bound to TRAIN games through its game_key, hunt_windows is the
#: ledger read). Every committed .sql file has an entry (pinned by a test).
CLUSTER_DATE_COLUMN: dict[str, str | None] = {
    "wx_facts.sql": "max_cluster_date",
    "wx_coverage.sql": "max_cluster_date",
    "wx_inputs.sql": "max_cluster_date",
    "wx_terms.sql": "td_last",
    "nfl_terms.sql": "td",
    "wx_export_quotes.sql": "target_date",
    "wx_export_verdicts.sql": "target_date",
    WX20_VERDICTS_SQL: "target_date",
    WX20_VERDICT_TABLE_SQL: None,
    "nfl_facts.sql": "max_cluster_date",
    "nfl_coverage.sql": "max_cluster_date",
    "nfl_inputs.sql": "max_cluster_date",
    "nfl_export_games.sql": "kickoff_et_date",
    "nfl_export_results.sql": "kickoff_et_date",
    "nfl_export_snapshots.sql": None,
    "anomalies_slc.sql": "max_target_date",
    "anomalies_adc.sql": "max_day",
    WINDOWS_SQL: None,
    CHARGES_SQL: None,
    # the crypto forward look's verdicts (look_reader; no packet runs it)
    "crypto_export_verdicts.sql": "close_et_date",
}

#: The look reader's ledger read (``look_reader.LEDGER_QUERY``: a SELECT it composes, no file).
LOOK_LEDGER_QUERY = "look_ledger"
#: The LEDGER reads, by the name a Runner is called with: the one place the hunt ledger's
#: queries are listed (build_packets, look_reader, run_spec and forward_look_daily route by
#: it). They run on the ``--ledger`` target; every other committed query is DATA. A ledger
#: read added without a name here would run on the data host (a test pins every committed
#: query that reads ``research_verdicts`` to this list).
LEDGER_SQL_NAMES = frozenset({WINDOWS_SQL, CHARGES_SQL, LOOK_LEDGER_QUERY})
#: The DATA queries: every other committed query (CLUSTER_DATE_COLUMN names each file).
DATA_SQL_NAMES = frozenset(CLUSTER_DATE_COLUMN) - LEDGER_SQL_NAMES
#: ``--ledger dev``: the Mac dev container and the copy read by default.
DEV_CONTAINER = "sibyl-mac-db-1"
DEV_DATABASE = "sibyl_gmk"
#: an ssh host that is this machine: ``docker exec`` with no ssh (run_spec's ``local``)
LOCAL_HOST = "local"

_WEEK = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_.-]{0,31}$")
_VAR_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")
_VAR_VALUE = re.compile(r"^[0-9A-Za-z:_.+-]{1,40}$")
_COL = re.compile(r"^[a-z_][a-z0-9_]*$")


class BuildError(RuntimeError):
    """A query or transport failure (exit 1)."""


class Runner(Protocol):
    """Runs one read-only SQL script on gmk and returns psql's stdout."""

    def __call__(
        self, *, name: str, sql: str, variables: Mapping[str, str], timeout_s: int
    ) -> str: ...


# ---- the gmk transport ---------------------------------------------------------------
def read_only_script(body: str, timeout_s: int) -> str:
    """The exact stdin psql receives: one statement inside a READ ONLY transaction."""
    return (
        "BEGIN READ ONLY;\n"
        f"SET LOCAL statement_timeout = '{int(timeout_s)}s';\n"
        f"{body};\n"
        "ROLLBACK;\n"
    )


def psql_runner(
    prefix: Sequence[str],
    *,
    container: str = "sibyl-db-1",
    database: str = "sibyl",
    user: str = "sibyl",
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> Runner:
    """A Runner that pipes the script to ``docker exec -i <container> psql`` on stdin,
    behind ``prefix`` (``["ssh", "-o", "BatchMode=yes", "gmk"]`` for gmk)."""

    def _run(*, name: str, sql: str, variables: Mapping[str, str], timeout_s: int) -> str:
        argv = ["docker", "exec", "-i", container, "psql", "-U", user, "-d", database]
        argv += ["-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"]
        for key in sorted(variables):
            val = variables[key]
            if not _VAR_NAME.match(key) or not _VAR_VALUE.match(val):
                raise hp.PacketRefused("BAD_VARIABLE", f"{key}={val!r}")
            argv += ["-v", f"{key}={val}"]
        full = [*prefix, shlex.join(argv)] if prefix else argv
        try:
            proc = run(
                full,
                input=read_only_script(sql, timeout_s),
                capture_output=True,
                text=True,
                timeout=timeout_s + TRANSPORT_SLACK_S,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise BuildError(f"{name}: transport timed out after {exc.timeout}s") from exc
        if proc.returncode != 0:
            raise BuildError(f"{name}: psql exited {proc.returncode}: {proc.stderr[-2000:]}")
        return proc.stdout

    return _run


def ssh_runner(host: str) -> Runner:
    return psql_runner(["ssh", "-o", "BatchMode=yes", host])


# ---- ledger / data routing ------------------------------------------------------------
class UnroutedQuery(BuildError):
    """A query name on neither :data:`LEDGER_SQL_NAMES` nor :data:`DATA_SQL_NAMES`: run on
    no target (fail closed), never on a guessed one."""


@dataclass(frozen=True)
class DbTarget:
    """Where one class of query runs: ``host`` (an ssh alias, or :data:`LOCAL_HOST`: this
    machine, no ssh), the container and the database psql opens."""

    host: str
    container: str = "sibyl-db-1"
    database: str = "sibyl"

    def runner(self) -> Runner:
        if self.host == LOCAL_HOST:
            if (self.container, self.database) == ("sibyl-db-1", "sibyl"):
                return psql_runner([])  # psql_runner's own defaults, as the callers made it
            return psql_runner([], container=self.container, database=self.database)
        if (self.container, self.database) != ("sibyl-db-1", "sibyl"):
            raise ValueError(f"{self}: an ssh target is gmk's sibyl-db-1 / sibyl")
        return ssh_runner(self.host)

    def record(self) -> dict[str, str]:
        return {"host": self.host, "container": self.container, "database": self.database}


def route_targets(
    ledger: str, *, ssh_host: str, dev_database: str = DEV_DATABASE,
    data_ssh_host: str | None = None,
) -> tuple[DbTarget, DbTarget]:  # fmt: skip
    """(the ledger's target, the data's target) for ``--ledger`` and the host flags.
    ``gmk``: gmk's ``sibyl-db-1`` at ``ssh_host``; ``dev``: the Mac dev container's
    ``dev_database``. The data's target is ``data_ssh_host``'s ``sibyl-db-1`` when given,
    else the ledger's own (one copy serves both: the behaviour before the routing)."""
    if ledger == "gmk":
        led = DbTarget(ssh_host)
    elif ledger == "dev":
        led = DbTarget(LOCAL_HOST, container=DEV_CONTAINER, database=dev_database)
    else:
        raise ValueError(f"--ledger {ledger!r}")
    return led, (led if data_ssh_host is None else DbTarget(data_ssh_host))


def routing_record(ledger: DbTarget, data: DbTarget) -> dict[str, dict[str, str]]:
    """What served the ledger and what served the data (the packet card's and the forward
    look's ``routing``)."""
    return {"ledger": ledger.record(), "data": data.record()}


def route_class(name: str) -> str:
    """``"ledger"`` or ``"data"`` for a query name; any other name is
    :class:`UnroutedQuery` (no default target)."""
    if name in LEDGER_SQL_NAMES:
        return "ledger"
    if name in DATA_SQL_NAMES:
        return "data"
    raise UnroutedQuery(
        f"UNROUTED {name}: neither a ledger read nor a committed data query (no default)"
    )


#: The json projections every query is sent in: psql prints one JSON text per row only
#: for these (:func:`_parse_lines` reads nothing else). A bare SELECT prints '|'-separated
#: columns (the dev canary's 10-25 dry run: ``t|2029-01-22|…`` from the wx20 table probe).
JSON_OBJECT_PREFIX = "SELECT row_to_json(z)::text FROM (\n"
JSON_ARRAY_PREFIX = "SELECT json_build_array("
JSON_PROJECTIONS = (JSON_OBJECT_PREFIX, JSON_ARRAY_PREFIX)


class BareQuery(BuildError):
    """A query sent without a json projection: refused by the runner, never sent."""


def json_objects_sql(body: str) -> str:
    """``body`` projected to one JSON object text per row."""
    return f"{JSON_OBJECT_PREFIX}{body}\n) z"


def check_query(name: str, sql: str) -> str:
    """The router's two checks on one query, without sending it: :class:`BareQuery` unless
    ``sql`` is in a json projection, else :func:`route_class` (``"ledger"`` / ``"data"``, or
    :class:`UnroutedQuery`). The forward look runs it on every body before the look."""
    if not sql.startswith(JSON_PROJECTIONS):
        raise BareQuery(
            f"BARE_QUERY {name}: not wrapped in a json projection {JSON_PROJECTIONS!r}"
            " (psql -A -t would print '|'-separated columns, which no reader parses)"
        )
    return route_class(name)


@dataclass(frozen=True)
class RoutedRunner:
    """A Runner that sends each query by its NAME: a :data:`LEDGER_SQL_NAMES` read to
    ``ledger``, a :data:`DATA_SQL_NAMES` query to ``data``, any other name nowhere
    (:class:`UnroutedQuery`); a query not in a json projection is sent nowhere
    (:class:`BareQuery`)."""

    ledger: Runner
    data: Runner

    def route(self, name: str) -> Runner:
        return self.ledger if route_class(name) == "ledger" else self.data

    def __call__(self, *, name: str, sql: str, variables: Mapping[str, str], timeout_s: int) -> str:
        target = self.ledger if check_query(name, sql) == "ledger" else self.data
        return target(name=name, sql=sql, variables=variables, timeout_s=timeout_s)


def routed_runner(ledger: DbTarget, data: DbTarget) -> RoutedRunner:
    """The two targets' runners behind one router; one runner, made once, when the two
    targets are the same (so ``--ledger gmk`` alone opens exactly what it did before)."""
    led = ledger.runner()
    return RoutedRunner(led, led if data == ledger else data.runner())


# ---- query plumbing ----------------------------------------------------------------
def load_sql(name: str) -> str:
    """Read a committed query and check it is one SELECT (no ';', no write verb, no psql
    meta-command: a line starting with a backslash would run as a psql command)."""
    text = (SQL_DIR / name).read_text(encoding="utf-8")
    if any(ln.lstrip().startswith("\\") for ln in text.splitlines()):
        raise BuildError(f"{name}: a line starts with a psql meta-command (backslash)")
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("--"))
    code = code.strip()
    if code.endswith(";"):
        code = code[:-1].rstrip()
    first = re.match(r"[A-Za-z]+", code)
    if first is None or first.group(0).upper() not in {"SELECT", "WITH"}:
        raise BuildError(f"{name}: not a SELECT")
    if ";" in code:
        raise BuildError(f"{name}: more than one statement")
    if re.search(r"(?i)\b(insert|update|delete|create|drop|alter|copy|grant|truncate)\b", code):
        raise BuildError(f"{name}: contains a write verb")
    return code


def sql_sha256(name: str) -> str:
    return hashlib.sha256((SQL_DIR / name).read_bytes()).hexdigest()


def _parse_lines(name: str, out: str, kind: type) -> list[Any]:
    rows: list[Any] = []
    for n, line in enumerate(out.splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise BuildError(f"{name}: output line {n} is not JSON: {line[:200]!r}") from exc
        if not isinstance(obj, kind):
            raise BuildError(f"{name}: output line {n} is not a JSON {kind.__name__}")
        rows.append(obj)
    return rows


@dataclass
class Session:
    runner: Runner
    variables: dict[str, str]
    timeout_s: int
    meta: dict[str, Any]

    def _exec(self, name: str, body: str) -> str:
        t0 = time.monotonic()
        out = self.runner(name=name, sql=body, variables=self.variables, timeout_s=self.timeout_s)
        self.meta.setdefault("queries", {})[name] = {"wall_s": round(time.monotonic() - t0, 2)}
        return out

    def objects(self, name: str) -> list[dict[str, Any]]:
        body = json_objects_sql(load_sql(name))
        rows = _parse_lines(name, self._exec(name, body), dict)
        self.meta["queries"][name]["rows"] = len(rows)
        return rows

    def arrays(self, name: str, columns: Sequence[str]) -> list[list[Any]]:
        for c in columns:
            if not _COL.match(c):
                raise BuildError(f"bad export column {c!r}")
        cols = ", ".join(f"z.{c}" for c in columns)
        body = f"SELECT json_build_array({cols})::text FROM (\n{load_sql(name)}\n) z"
        rows = _parse_lines(name, self._exec(name, body), list)
        for i, r in enumerate(rows):
            if len(r) != len(columns):
                raise BuildError(f"{name}: row {i} has {len(r)} values, expected {len(columns)}")
        self.meta["queries"][name]["rows"] = len(rows)
        return rows


# ---- exports -----------------------------------------------------------------------
@dataclass(frozen=True)
class ExportSpec:
    table: str
    sql: str
    columns: tuple[tuple[str, str], ...]
    date_col: str | None  # cluster date checked against train_end (None: checked otherwise)


_T, _I, _R = "TEXT", "INTEGER", "REAL"
EXPORTS: dict[str, tuple[ExportSpec, ...]] = {
    "weather": (
        ExportSpec(
            "wx_quotes",
            "wx_export_quotes.sql",
            (
                ("prediction_id", _T), ("ticker", _T), ("event_ticker", _T), ("series", _T),
                ("target_date", _T), ("predicted_at", _T), ("quote_observed_at", _T),
                ("yes_bid", _I), ("yes_ask", _I), ("quote_age_s", _I), ("ttc_h", _R),
            ),
            "target_date",
        ),
        ExportSpec(
            "wx_verdicts",
            "wx_export_verdicts.sql",
            (
                ("ticker", _T), ("event_ticker", _T), ("series", _T), ("target_date", _T),
                ("venue_result", _T), ("venue_expiration_value", _R), ("venue_value_label", _T),
                ("geometry", _T), ("rules_primary", _T),
            ),
            "target_date",
        ),
    ),
    "nfl": (
        ExportSpec(
            "nfl_games",
            "nfl_export_games.sql",
            (
                ("game_key", _T), ("game_id", _T), ("week", _I), ("away_team", _T),
                ("home_team", _T), ("kickoff", _T), ("kickoff_et_date", _T),
            ),
            "kickoff_et_date",
        ),
        ExportSpec(
            "nfl_snapshots",
            "nfl_export_snapshots.sql",
            (
                ("ticker", _T), ("series", _T), ("stat", _T), ("player_key", _T),
                ("game_key", _T), ("floor_strike", _R), ("observed_at", _T),
                ("captured_at", _T), ("mins_to_kickoff", _I), ("yes_bid", _I), ("yes_ask", _I),
                ("yes_bid_size", _I), ("yes_ask_size", _I), ("last_price", _I), ("volume", _I),
                ("open_interest", _I),
            ),
            None,  # its game_key must be an exported TRAIN game, and it must be pre-kickoff
        ),
        ExportSpec(
            "nfl_results",
            "nfl_export_results.sql",
            (
                ("ticker", _T), ("event_ticker", _T), ("result", _T), ("expiration_value", _T),
                ("settled_at", _T), ("kickoff_et_date", _T),
            ),
            "kickoff_et_date",
        ),
    ),
}  # fmt: skip


def _coerce(spec: ExportSpec, rows: list[list[Any]]) -> list[tuple[Any, ...]]:
    out: list[tuple[Any, ...]] = []
    for i, row in enumerate(rows):
        vals: list[Any] = []
        for (col, typ), v in zip(spec.columns, row, strict=True):
            if v is None:
                vals.append(None)
            elif typ == _T and isinstance(v, str):
                vals.append(v)
            elif typ == _I and isinstance(v, int) and not isinstance(v, bool):
                vals.append(v)
            elif typ == _R and isinstance(v, int | float) and not isinstance(v, bool):
                vals.append(float(v))
            else:
                raise hp.PacketRefused("SCHEMA", f"{spec.table} row {i}: {col}={v!r} is not {typ}")
        out.append(tuple(vals))
    return out


@dataclass(frozen=True)
class WxV4Source:
    """The weather-20 ``wx_quotes`` source: a ``wx20_book_extract.py`` output file."""

    path: Path
    train_start: str
    cadence_s: int = 3600

    def sha256(self) -> str:
        return hashlib.sha256(Path(self.path).read_bytes()).hexdigest()

    def build(self, train_end: str, as_of: str) -> hq.QuoteBuild:
        if hp.parse_date(self.train_start) is None or self.train_start > train_end:
            raise hp.PacketRefused("BAD_TRAIN_START", f"{self.train_start!r} vs {train_end}")
        try:
            stats = hq.read_stats(self.path)
            built = hq.quote_rows(
                hq.read_grid(self.path),
                clocks=hq.load_clocks(),
                train_start=self.train_start,
                train_end=train_end,
                as_of=as_of,
                cadence_s=self.cadence_s,
            )
        except (OSError, ValueError) as exc:
            raise BuildError(f"wx_quotes v4 source {self.path}: {exc}") from exc
        built.census.update({f"replay_{k}": v for k, v in stats.items()})
        return built


def wx20_verdicts_source(session: Session) -> dict[str, Any]:
    """Which verdict export the weather-20 packet runs: the UNION of venue_determination
    (domain='weather') and :data:`WX20_VERDICT_TABLE` when that table exists, else the
    legacy venue_determination export, declared as pending #2676 (never silently)."""
    rows = session.objects(WX20_VERDICT_TABLE_SQL)
    if len(rows) != 1 or not isinstance(rows[0].get("present"), bool):
        raise BuildError(f"{WX20_VERDICT_TABLE_SQL}: expected one row with a bool, got {rows!r}")
    present = rows[0]["present"]
    return {
        "sql": WX20_VERDICTS_SQL if present else "wx_export_verdicts.sql",
        "tables": ["venue_determination(domain='weather')"]
        + ([WX20_VERDICT_TABLE] if present else []),
        "research_table": WX20_VERDICT_TABLE,
        "research_table_present": present,
        "pending": None
        if present
        else (
            f"{WX20_VERDICT_TABLE} is absent: verdicts for series outside venue_determination "
            "are missing until #2676 lands; their quotes are in wx_quotes, unsettled"
        ),
    }


def _v4_card(src: WxV4Source, built: hq.QuoteBuild) -> dict[str, Any]:
    rows = built.rows
    events = {r["event_ticker"] for r in rows}
    dates = {r["target_date"] for r in rows}
    return {
        "kind": "v4_book_replay",
        "extract_file": Path(src.path).name,
        "extract_sha256": src.sha256(),
        "clock_source": "domains/weather/venue_rules_snapshot.json (rules CLI code -> NWS "
        "station tz; climate day = local standard time)",
        "clock_source_sha256": hashlib.sha256(hq.SNAPSHOT_PATH.read_bytes()).hexdigest(),
        "train_start": src.train_start,
        "cadence_s": src.cadence_s,
        "max_ttc_h": hq.MAX_TTC_H,
        "quote_age_s": 0,
        "series": sorted({r["series"] for r in rows}),
        "events": len(events),
        "target_dates": len(dates),
        "census": dict(sorted(built.census.items())),
    }


def build_sandbox_tables(
    domain: str,
    session: Session,
    train_end: str,
    wx_v4_rows: list[dict[str, Any]] | None = None,
    wx_verdicts_sql: str | None = None,
    partition: hk.Partition | None = None,
) -> list[SandboxTable]:
    tables: list[SandboxTable] = []
    by_name: dict[str, list[dict[str, Any]]] = {}
    if domain == "weather" and partition is None:
        raise hp.PacketRefused("NO_CLUSTER_PARTITION", "weather needs --cluster-partition")
    for spec in EXPORTS[domain]:
        names = [c for c, _ in spec.columns]
        if spec.table == "wx_quotes" and wx_v4_rows is not None:
            raw = [[r[c] for c in names] for r in wx_v4_rows]
        elif spec.table == "wx_verdicts" and wx_verdicts_sql is not None:
            raw = session.arrays(wx_verdicts_sql, names)
        else:
            raw = session.arrays(spec.sql, names)
        rows = _coerce(spec, raw)
        dicts = [dict(zip(names, r, strict=True)) for r in rows]
        if spec.date_col is not None:
            hp.assert_train_only(dicts, spec.date_col, train_end, what=spec.table)
        columns = spec.columns
        if spec.table == "wx_quotes" and partition is not None:
            try:
                dicts = hk.stamp(dicts, partition)
            except hk.ClusterKeyError as exc:
                raise hp.PacketRefused("CLUSTER_KEY", f"wx_quotes: {exc}") from None
            columns = (*spec.columns, (hk.COLUMN, _T))
            rows = [(*r, d[hk.COLUMN]) for r, d in zip(rows, dicts, strict=True)]
        by_name[spec.table] = dicts
        tables.append(SandboxTable(spec.table, columns, rows))
    if domain == "nfl":
        games = {g["game_key"] for g in by_name["nfl_games"]}
        for i, s in enumerate(by_name["nfl_snapshots"]):
            if s["game_key"] not in games:
                raise hp.PacketRefused(
                    "ROW_AFTER_TRAIN_END", f"nfl_snapshots row {i}: game {s['game_key']} not TRAIN"
                )
            if s["mins_to_kickoff"] is None or s["mins_to_kickoff"] < 0:
                raise hp.PacketRefused(
                    "ROW_AFTER_CUT", f"nfl_snapshots row {i}: observed at/after kickoff"
                )
    if domain == "weather":
        for i, q in enumerate(by_name["wx_quotes"]):
            age = hp.quote_age_class(q["predicted_at"], q["quote_observed_at"])
            if age == "late":
                raise hp.PacketRefused("ROW_AFTER_CUT", f"wx_quotes row {i}: quote after decision")
            if age == "stale":
                raise hp.PacketRefused(
                    "ROW_STALE",
                    f"wx_quotes row {i}: quote older than {hp.MAX_QUOTE_AGE_S}s at the decision",
                )
    return tables


def check_windows(session: Session, train_end: str) -> list[dict[str, Any]]:
    """Refuse unless ``train_end`` is before the start of every holdout window already
    opened for the domain (ADR-032: a window's holdout starts after TRAIN ends)."""
    rows = session.objects(WINDOWS_SQL)
    for i, w in enumerate(rows):
        start = hp.parse_date(w.get("start"))
        if start is None:
            raise hp.PacketRefused(
                "WINDOW_UNREADABLE",
                f"window row {i} ({w.get('window_id')!r}): start={w.get('start')!r}",
            )
        if train_end >= start.isoformat():
            raise hp.PacketRefused(
                "TRAIN_OVERLAPS_HOLDOUT",
                f"train_end {train_end} is on/after window {w.get('window_id')!r} start {start}",
            )
    return rows


#: hashlib's sha256 hexdigest: 64 LOWERCASE hex, used with fullmatch (``$`` would also
#: accept a trailing newline).
_GENERATOR_FP = re.compile(r"[0-9a-f]{64}")


def charged_fingerprints(session: Session) -> list[str]:
    """The generator fingerprints the domain's hunt ledger has CHARGED (audit gap 11): one
    per ``validate_charge`` / ``forward_charge`` row, sorted, once each. Fails closed: a row
    whose ``generator_fingerprint`` is missing or not a lowercase sha256 (a pre-field row)
    refuses the build naming every such row; a row of another stage is a query error."""
    rows = session.objects(CHARGES_SQL)
    unkeyed: list[Any] = []
    fps: set[str] = set()
    for i, r in enumerate(rows):
        if r.get("stage") not in hunt.CHARGE_STAGES:
            raise BuildError(f"{CHARGES_SQL}: row {i} has stage {r.get('stage')!r}, not a charge")
        fp = r.get(hunt.GENERATOR_FINGERPRINT)
        if isinstance(fp, str) and _GENERATOR_FP.fullmatch(fp):
            fps.add(fp)
        else:
            unkeyed.append(r.get("verdict_id"))
    if unkeyed:
        raise hp.PacketRefused(
            "LEDGER_CHARGE_UNKEYED",
            f"research_verdicts charge row(s) {unkeyed} carry no valid reason_detail."
            f"{hunt.GENERATOR_FINGERPRINT} (written before the field): the packet cannot"
            " say which ideas spent alpha, so it is not built",
        )
    return sorted(fps)


# ---- the build ---------------------------------------------------------------------
@dataclass(frozen=True)
class DomainQueries:
    facts: str
    terms: str | None  # None: no venue terms are stored for the domain
    coverage: str
    inputs: str

    def files(self) -> set[str]:
        return {f for f in (self.facts, self.terms, self.coverage, self.inputs) if f}


DOMAIN_QUERIES = {
    "weather": DomainQueries("wx_facts.sql", "wx_terms.sql", "wx_coverage.sql", "wx_inputs.sql"),
    "nfl": DomainQueries("nfl_facts.sql", "nfl_terms.sql", "nfl_coverage.sql", "nfl_inputs.sql"),
}


def build(
    *,
    domain: str,
    week: str,
    train_end: str | None,
    as_of: str | None,
    out: Path,
    runner: Runner,
    routing: Mapping[str, Mapping[str, str]],
    graveyard_extra: Sequence[Path] = (),
    nfl_window_h: int = DEFAULT_NFL_WINDOW_H,
    wx_v4: WxV4Source | None = None,
    cluster_partition: str | None = None,
) -> dict[str, Any]:
    """Build one packet; returns a summary. Raises PacketRefused / BuildError. ``routing``
    (:func:`routing_record`) is what ``runner`` sends the ledger and the data reads to,
    recorded on the data card."""
    te, ao = hp.check_window(train_end, as_of)
    if domain not in hp.PACKET_DOMAINS:
        raise hp.PacketRefused("BAD_DOMAIN", domain)
    if not _WEEK.match(week):
        raise hp.PacketRefused("BAD_WEEK", f"{week!r}")
    if not 1 <= nfl_window_h <= 24 * 14:
        raise hp.PacketRefused("BAD_WINDOW", str(nfl_window_h))
    if wx_v4 is not None and domain != "weather":
        raise hp.PacketRefused("BAD_DOMAIN", f"--wx-quotes-v4 is weather only, not {domain}")
    partition: hk.Partition | None = None
    if (domain == "weather") != (cluster_partition is not None):
        raise hp.PacketRefused(
            "BAD_CLUSTER_PARTITION",
            f"--cluster-partition is required for weather and weather only ({domain})",
        )
    if cluster_partition is not None:
        try:
            partition = hk.load(cluster_partition)
        except (hk.ClusterKeyError, OSError, ValueError, KeyError) as exc:
            raise hp.PacketRefused("BAD_CLUSTER_PARTITION", str(exc)) from None
    target = Path(out) / week / domain
    if target.exists():
        raise FileExistsError(target)
    graveyard = hp.GraveyardIndex.load(hp.SEED_PATH, graveyard_extra)

    meta: dict[str, Any] = {
        "built_at_utc": datetime.now(UTC).isoformat(),
        "host": socket.gethostname(),
        "builder_sha256": {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (
                Path(__file__).resolve(),
                Path(hp.__file__).resolve(),
                Path(hk.__file__).resolve(),
                *((Path(hc.__file__).resolve(),) if cluster_partition is not None else ()),
                *(
                    (Path(hq.__file__).resolve(), Path(book_replay.__file__).resolve())
                    if wx_v4 is not None
                    else ()
                ),
            )
        },
    }
    variables = {
        "train_end": te,
        "as_of": ao,
        "domain": domain,
        "window_h": str(nfl_window_h),
        "rollup_h": str(hp.nfl_rollup_hours(nfl_window_h)),
        "max_quote_age_s": str(hp.MAX_QUOTE_AGE_S),
    }
    if wx_v4 is not None:
        variables["wx20_verdict_table"] = WX20_VERDICT_TABLE
    session = Session(runner, variables, QUERY_TIMEOUT_S[domain], meta)
    names = DOMAIN_QUERIES[domain]

    windows = check_windows(session, te)  # FIRST: no data is read for a refused train_end
    meta["windows_checked"] = len(windows)
    charged = charged_fingerprints(session)  # then the ledger's charged ideas (gap 11)
    graveyard = hp.GraveyardIndex(graveyard.rows, charged)
    fact_rows: Sequence[Mapping[str, Any]] = session.objects(names.facts)
    fact_exclusions: dict[str, str] | None = None
    if domain == "nfl":  # drop the ttc buckets no test can see, BEFORE numbering (audit #9)
        fact_rows, fact_exclusions = hp.nfl_split_facts(
            fact_rows, export_window_h=nfl_window_h, train_end=te
        )
    facts = hp.build_facts(domain, week, fact_rows, train_end=te)
    term_rows = session.objects(names.terms) if names.terms else []
    terms = hp.build_terms(domain, week, term_rows, train_end=te, as_of=ao)
    coverage = session.objects(names.coverage)
    hp.assert_train_only(coverage, "max_cluster_date", te, what="coverage", allow_null=True)
    inputs_rows = session.objects(names.inputs)
    if len(inputs_rows) != 1:
        raise BuildError(f"{names.inputs}: expected 1 row, got {len(inputs_rows)}")
    if "max_cluster_date" not in inputs_rows[0]:
        raise hp.PacketRefused("ROW_UNDATED", f"{names.inputs}: no max_cluster_date")
    hp.check_coverage_inputs(domain, coverage, inputs_rows[0])  # column allowlists
    hp.assert_train_only(inputs_rows, "max_cluster_date", te, what="inputs", allow_null=True)
    anomalies = hp.build_anomalies(
        domain,
        week,
        session.objects("anomalies_slc.sql"),
        session.objects("anomalies_adc.sql"),
        train_end=te,
    )
    v4_built = wx_v4.build(te, ao) if wx_v4 is not None else None
    verdicts_source: dict[str, Any] | None = None
    if wx_v4 is not None:
        verdicts_source = wx20_verdicts_source(session)
    tables = build_sandbox_tables(
        domain,
        session,
        te,
        v4_built.rows if v4_built is not None else None,
        verdicts_source["sql"] if verdicts_source is not None else None,
        partition,
    )

    exports = {s.sql for s in EXPORTS[domain]}
    if wx_v4 is not None and verdicts_source is not None:
        exports.discard("wx_export_quotes.sql")
        exports.discard("wx_export_verdicts.sql")
        exports |= {verdicts_source["sql"], WX20_VERDICT_TABLE_SQL}
    ledger = {WINDOWS_SQL, CHARGES_SQL}
    used = sorted(names.files() | {"anomalies_slc.sql", "anomalies_adc.sql"} | ledger | exports)
    sources = {n: sql_sha256(n) for n in used}
    if wx_v4 is not None:
        sources[f"wx_quotes_v4:{Path(wx_v4.path).name}"] = wx_v4.sha256()
    if partition is not None and partition.sha256 is not None:
        sources[f"cluster_map:{partition.file}"] = partition.sha256
    inputs = dict(inputs_rows[0])
    cards = {
        "data_card": hp.data_card(
            domain,
            week,
            te,
            ao,
            facts,
            coverage=coverage,
            inputs=inputs,
            export_window_h=nfl_window_h if domain == "nfl" else None,
            fact_exclusions=fact_exclusions,
        ),
        "terms_card": hp.terms_card(domain, week, te, ao, terms),
        "anomalies": hp.anomalies_card(domain, week, te, ao, anomalies),
        "graveyard": hp.graveyard_digest(graveyard, domain),
    }
    # which database served the ledger reads and which host served the data
    cards["data_card"]["routing"] = {k: dict(v) for k, v in routing.items()}
    if partition is not None:
        cards["data_card"]["cluster_partition"] = partition.card()
        cards["data_card"]["notes"].append(
            f"wx_quotes.cluster_key is the statistical unit ({partition.rule}); a spec's "
            "unit.cluster is cluster_key and its kill query counts n_units as "
            "COUNT(DISTINCT cluster_key)."
        )
        wxq = next(t for t in tables if t.name == "wx_quotes")
        cols = [c for c, _ in wxq.columns]
        try:
            cards["data_card"]["cluster_rate"] = hc.cluster_rate(
                (dict(zip(cols, r, strict=True)) for r in wxq.rows), partition.name
            )
        except hc.CycleError as exc:
            raise hp.PacketRefused("CLUSTER_RATE", exc.detail) from None
    if wx_v4 is not None and v4_built is not None:
        cards["data_card"]["wx_quotes_source"] = _v4_card(wx_v4, v4_built)
        cards["data_card"]["wx_verdicts_source"] = verdicts_source
        hole = hq.same_day_hole(
            v4_built.rows, clocks=hq.load_clocks(), cadence_s=wx_v4.cadence_s, as_of=ao
        )
        cards["data_card"]["wx_quotes_source"]["same_day_hole"] = hole
        cards["data_card"]["notes"].append(hq.hole_note(hole))
        cards["data_card"]["notes"].append(
            "wx_quotes is the v4 recorder's replayed order book (see wx_quotes_source), "
            "not the ledger export; facts, coverage, terms and anomalies are ledger-built."
        )
    hp.assert_cards_train_only(cards, te)  # the last gate before anything is written
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".sandbox-") as tmp:
        sb_path = Path(tmp) / hp.SANDBOX_FILE
        manifest = TrainSandbox.build(sb_path, tables)
        digest = hp.write_packet(
            target,
            domain=domain,
            week=week,
            train_end=te,
            as_of=ao,
            cards=cards,
            sandbox=manifest,
            sql_sha256=sources,
            build_meta=meta,
            sandbox_file=sb_path,
        )
    return {
        "dir": str(target),
        "content_sha256": digest,
        "facts": len(facts),
        "terms": len(terms),
        "anomalies": len(anomalies),
        "graveyard_rows": len(cards["graveyard"]["rows"]),
        "charged_fingerprints": len(cards["graveyard"]["charged_fingerprints"]),
        "sandbox_rows": {t: m["rows"] for t, m in manifest.items()},
    }


def main(argv: Sequence[str] | None = None, *, runner: Runner | None = None) -> int:
    """The CLI. ``runner`` (tests) stands in for BOTH targets' transport; it is still
    routed, so a query name on neither list is refused there too."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--domain", required=True, choices=hp.PACKET_DOMAINS)
    ap.add_argument("--week", required=True, help="packet week id, e.g. 2026-W43")
    ap.add_argument("--train-end", default=None, help="last TRAIN cluster date, YYYY-MM-DD")
    ap.add_argument("--as-of", default=None, help="ingestion cutoff, YYYY-MM-DDTHH:MM[:SS]Z")
    ap.add_argument("--out", required=True, type=Path, help="packets root directory")
    ap.add_argument(
        "--graveyard-extra",
        action="append",
        type=Path,
        default=[],
        help="a graveyard.jsonl from an earlier run (repeatable)",
    )
    ap.add_argument("--nfl-window-hours", type=int, default=DEFAULT_NFL_WINDOW_H)
    ap.add_argument("--ledger", choices=("dev", "gmk"), required=True,
                    help="where the ledger reads (windows, charges) run: gmk (of record) or dev"
                    " (the Mac copy --dev-database)")  # fmt: skip
    ap.add_argument("--dev-database", default=DEV_DATABASE, help="--ledger dev: the copy read")
    ap.add_argument("--ssh-host", default="gmk",
                    help="--ledger gmk: ssh alias of gmk (gmk-ts off-LAN)")  # fmt: skip
    ap.add_argument("--data-ssh-host", default=None,
                    help="where the DATA queries run: gmk's ssh alias (default: the ledger's"
                    " target, one copy for both)")  # fmt: skip
    ap.add_argument(
        "--wx-quotes-v4",
        type=Path,
        default=None,
        help="weather: build wx_quotes from this wx20_book_extract.py output (weather-20)",
    )
    ap.add_argument("--wx-train-start", default=None, help="weather-20: first TRAIN date")
    ap.add_argument("--wx-cadence-s", type=int, default=3600, help="weather-20 grid cadence")
    ap.add_argument(
        "--cluster-partition",
        choices=hk.PARTITIONS,
        default=None,
        help="weather (required): how wx_quotes.cluster_key is stamped (nws, census, event)",
    )
    args = ap.parse_args(argv)
    led, data = route_targets(
        args.ledger, ssh_host=args.ssh_host, dev_database=args.dev_database,
        data_ssh_host=args.data_ssh_host,
    )  # fmt: skip
    wx_v4 = None
    if args.wx_quotes_v4 is not None:
        if args.wx_train_start is None:
            print("REFUSED --wx-quotes-v4 needs --wx-train-start", file=sys.stderr)
            return 2
        wx_v4 = WxV4Source(args.wx_quotes_v4, args.wx_train_start, args.wx_cadence_s)
    try:
        summary = build(
            domain=args.domain,
            week=args.week,
            train_end=args.train_end,
            as_of=args.as_of,
            out=args.out,
            runner=routed_runner(led, data) if runner is None else RoutedRunner(runner, runner),
            routing=routing_record(led, data),
            graveyard_extra=args.graveyard_extra,
            nfl_window_h=args.nfl_window_hours,
            wx_v4=wx_v4,
            cluster_partition=args.cluster_partition,
        )
    except (hp.PacketRefused, FileExistsError) as exc:
        print(f"REFUSED {exc}", file=sys.stderr)
        return 2
    except BuildError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
