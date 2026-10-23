#!/usr/bin/env python3
"""Build one hunt data packet (PILOT PR3, PLAN §3 "Data packets") for one domain.

Usage::

    scripts/hunt/build_packets.py --domain weather --week 2026-W43 \\
        --train-end 2026-10-18 --as-of 2026-10-19T17:00Z --out data/hunt/packets

Inputs: the committed queries in ``scripts/hunt/sql/`` (each one SELECT), run on gmk's
PostgreSQL READ-ONLY: the SQL goes to ``docker exec -i sibyl-db-1 psql`` over ssh
STDIN, wrapped in ``BEGIN READ ONLY; SET LOCAL statement_timeout ...; ...; ROLLBACK``.
``train_end`` / ``as_of`` / ``domain`` / ``window_h`` / ``max_quote_age_s`` are bound as
psql ``-v`` variables (``:'name'`` in the SQL) after a strict format check; the builder
never formats them into SQL text. Nothing is ever copied to gmk and nothing is written
there. No venue (Kalshi) call and no LLM call is made.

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

Weather quotes (F1): a quote is used only when observed at or before the decision and at
most ``max_quote_age_s`` (120 s) before it, in the data card and in the sandbox export;
the card declares ``max_quote_age_s`` and the late / stale exclusions as X of N.

Outputs, under ``<out>/<week>/<domain>/`` (written atomically; refuses an existing
directory): ``data_card.json``, ``terms_card.json``, ``anomalies.json``,
``graveyard.json``, ``packet.json`` (manifest + content_sha256), ``build_meta.json``
(timings, never hashed) and ``train.sqlite`` (the TRAIN sandbox for kill queries; see
``sibyl.research.hunt_sandbox``). Shapes: ``sibyl.research.hunt_packets``.

Sandbox tables (TRAIN only; no table carries a row past train_end or past the cut):
  weather: wx_quotes (cohort YES touch, quote observed <= decision), wx_verdicts
           (latest venue verdict + rules text per ticker).
  nfl:     nfl_games (no scores/odds), nfl_snapshots (live ladder rows observed in the
           last ``--nfl-window-hours`` (default 24) before kickoff: the full pre-kickoff
           history is ~2.5M rows, so the export keeps the decision-relevant window
           rather than sampling; the window is declared on the data card as
           ``export_window_h``, so a spec reading nfl_snapshots knows it sees only
           the last N hours), nfl_results (settled_at < as_of, for exported tickers).

Exit codes: 0 built; 2 refused (missing/malformed train_end or as_of, as_of earlier
than train_end + 1 day, train_end on/after an opened holdout window's start, a row dated
after train_end or after kickoff, a stale or late weather quote, a schema mismatch, an
existing output directory); 1 a query or transport failure (the ledger read included). A
refusal writes nothing.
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

from sibyl.research import hunt_packets as hp
from sibyl.research.hunt_sandbox import SandboxTable, TrainSandbox

SQL_DIR = Path(__file__).resolve().parent / "sql"
#: statement_timeout per domain (the NFL fact query takes 70-74 s on gmk).
QUERY_TIMEOUT_S = {"weather": 120, "nfl": 300}
#: Extra wall time the transport gets beyond the statement timeout.
TRANSPORT_SLACK_S = 120
DEFAULT_NFL_WINDOW_H = 24
WINDOWS_SQL = "hunt_windows.sql"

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
    "nfl_facts.sql": "max_cluster_date",
    "nfl_coverage.sql": "max_cluster_date",
    "nfl_inputs.sql": "max_cluster_date",
    "nfl_export_games.sql": "kickoff_et_date",
    "nfl_export_results.sql": "kickoff_et_date",
    "nfl_export_snapshots.sql": None,
    "anomalies_slc.sql": "max_target_date",
    "anomalies_adc.sql": "max_day",
    WINDOWS_SQL: None,
}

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
        body = f"SELECT row_to_json(z)::text FROM (\n{load_sql(name)}\n) z"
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
                ("venue_result", _T), ("venue_expiration_value", _T), ("geometry", _T),
                ("rules_primary", _T),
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


def build_sandbox_tables(domain: str, session: Session, train_end: str) -> list[SandboxTable]:
    tables: list[SandboxTable] = []
    by_name: dict[str, list[dict[str, Any]]] = {}
    for spec in EXPORTS[domain]:
        names = [c for c, _ in spec.columns]
        rows = _coerce(spec, session.arrays(spec.sql, names))
        dicts = [dict(zip(names, r, strict=True)) for r in rows]
        if spec.date_col is not None:
            hp.assert_train_only(dicts, spec.date_col, train_end, what=spec.table)
        by_name[spec.table] = dicts
        tables.append(SandboxTable(spec.table, spec.columns, rows))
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
    graveyard_extra: Sequence[Path] = (),
    nfl_window_h: int = DEFAULT_NFL_WINDOW_H,
) -> dict[str, Any]:
    """Build one packet; returns a summary. Raises PacketRefused / BuildError."""
    te, ao = hp.check_window(train_end, as_of)
    if domain not in hp.PACKET_DOMAINS:
        raise hp.PacketRefused("BAD_DOMAIN", domain)
    if not _WEEK.match(week):
        raise hp.PacketRefused("BAD_WEEK", f"{week!r}")
    if not 1 <= nfl_window_h <= 24 * 14:
        raise hp.PacketRefused("BAD_WINDOW", str(nfl_window_h))
    target = Path(out) / week / domain
    if target.exists():
        raise FileExistsError(target)
    graveyard = hp.GraveyardIndex.load(hp.SEED_PATH, graveyard_extra)

    meta: dict[str, Any] = {
        "built_at_utc": datetime.now(UTC).isoformat(),
        "host": socket.gethostname(),
        "builder_sha256": {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (Path(__file__).resolve(), Path(hp.__file__).resolve())
        },
    }
    variables = {
        "train_end": te,
        "as_of": ao,
        "domain": domain,
        "window_h": str(nfl_window_h),
        "max_quote_age_s": str(hp.MAX_QUOTE_AGE_S),
    }
    session = Session(runner, variables, QUERY_TIMEOUT_S[domain], meta)
    names = DOMAIN_QUERIES[domain]

    windows = check_windows(session, te)  # FIRST: no data is read for a refused train_end
    meta["windows_checked"] = len(windows)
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
    tables = build_sandbox_tables(domain, session, te)

    used = sorted(
        names.files()
        | {"anomalies_slc.sql", "anomalies_adc.sql", WINDOWS_SQL}
        | {s.sql for s in EXPORTS[domain]}
    )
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
            sql_sha256={n: sql_sha256(n) for n in used},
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
        "sandbox_rows": {t: m["rows"] for t, m in manifest.items()},
    }


def main(argv: Sequence[str] | None = None, *, runner: Runner | None = None) -> int:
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
    ap.add_argument("--ssh-host", default="gmk", help="ssh alias of gmk (gmk-ts off-LAN)")
    args = ap.parse_args(argv)
    try:
        summary = build(
            domain=args.domain,
            week=args.week,
            train_end=args.train_end,
            as_of=args.as_of,
            out=args.out,
            runner=runner or ssh_runner(args.ssh_host),
            graveyard_extra=args.graveyard_extra,
            nfl_window_h=args.nfl_window_hours,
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
