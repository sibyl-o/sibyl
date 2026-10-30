#!/usr/bin/env python3
"""Judge one ``hunt-spec-1`` trade spec (PLAN.md PR1): the thin CLI over
:mod:`sibyl.research.hunt`.

Every invocation runs the spec's refusals, controls (a) venue-identity and (b) oracle on
the TRAIN slice, the spec's own rule on TRAIN with ADR-032 §6's TRAIN checks, and the
cached (c) size certificate and (d) target-power check. A validate prints its mode,
digest, fingerprint and result only; a FAIL's result is the pass bit only.

Inputs are files, never the venue (no Kalshi call is possible from here):

* ``--spec`` / ``--card``: JSON. The card names ``window_id`` and ``holdout {start, end}``.
* ``--rule``: ``path/to/file.py:function`` or ``package.module:function``, a pure
  ``(decision_rows) -> [(ticker, side, size)]``; or a catalog rule
  ``sibyl.research.hunt_rules:<name>``, bound to the spec's ``signal.params`` (PLAN §20 #1).
* ``--{train,holdout}-decisions``: JSONL ``{decision_id, decision_ts, cluster, tickers,
  features?, features_as_of?}`` (features need their ``features_as_of`` stamp).
* ``--{train,holdout}-snapshots``: JSONL ``{ticker, observed_at, yes_bid, yes_ask,
  yes_bid_size, yes_ask_size}`` (cents). A missing size reads 0, which fills nothing unless
  the spec DECLARES ``trade_rule.fill_mode = "size_unverified"`` at ``size`` 1 (tau's
  ruling #2, for weather); the report then carries ``"size_unverified": true``.
* ``--{train,holdout}-outcomes``: JSONL ``{ticker, settled_side}`` (YES / NO).
* ``--holdout-source crypto:<window_id>`` (crypto only, and REQUIRED for a crypto
  ``--validate``: the ``--holdout-*`` files refuse HOLDOUT_SOURCE_REQUIRED before freeze):
  the crypto holdout store, read by ``hunt_crypto.load_holdout`` INSIDE the look (after
  the committed charge, from that charge's id) and built in memory at the card's
  ``crypto_quotes_source`` ``k_bands`` / ``cadence_s`` (else ``--holdout-k-bands`` /
  ``--holdout-cadence-s``); the validate row records what it read
  (``reason_detail.holdout_read``).
  ``--holdout-data-base`` is the directory the split's roots live under (default: this
  checkout).
* ``--from-cycle RUN_DIR`` (crypto; REQUIRED for a crypto ``--validate``): the hunt cycle
  run dir the spec came from. Freeze verifies, before any ledger read, that the run dir's
  recorded generator request passes the steering ban and its recorded reply and
  ``survivors.jsonl`` hold this spec's canonical bytes (``hunt_crypto_provenance``), and
  records it on the charge (``reason_detail.provenance``); a hand-written crypto spec
  refuses ``CRYPTO_SPEC_NOT_FROM_CYCLE`` (ADR-032 Amendment 2026-10-29 (c)).

Without ``--validate`` it is a PREFLIGHT: the refusals, controls (a)/(b) and the (c)/(d)
checks at a prospective slot (``--slot``, default 1), writing nothing. ``--validate``
freezes the spec and CHARGES its slot (ADR-032: at freeze, through the strict writer, on
the slot's idempotency key), then reads the holdout once at the committed alpha_i. The
holdout is loaded inside the look (a malformed file is the one non-PASS bit), and a spec
already charged with no verdict (a crash between the two) resumes its look from the
committed charge. ``--open-season S --domain D [--clock-end YYYY-MM-DD] --opened-by WHO`` is
the operator's season record (ADR-032 B2): a charge commits only in its domain's open
season; with no ``--clock-end`` the season is FORWARD-ONLY (open with no end; no window opens
in it). ``--open-window W --domain D --start YYYY-MM-DD --end YYYY-MM-DD --season S --units
N --opened-by WHO`` is the operator's window record (ADR-032 §3): a validate charges only in
a recorded window whose holdout is the card's, and n may not exceed its units. A CRYPTO
window also takes ``--holdout-manifest-sha SHA`` (required; the holdout store's
``MANIFEST.jsonl`` sha256, printed by ``scripts/crypto_backfill.py``) and refuses unless
``--start``/``--end`` are the committed split's holdout range; before it, the operator runs
``hunt_crypto.holdout_vd_count_sql`` read-only on gmk and passes its count as
``--holdout-vd-count`` (anything but the literal string ``0`` refuses: a crypto
``venue_determination`` row dated in the holdout, or a spelling such as ``00`` / ``-0``). The
window record stores the attestation: ``holdout_vd_count_attested_by = "operator"``,
``holdout_vd_count = 0`` and the sha256 of that SQL's exact text. The ledger session cannot
run that query (``hunt_ledger.ALLOWED``).
``--forward-register`` freezes the spec for a FORWARD look and charges its beta_j slot in the
card's season (``hunt.freeze(kind="forward")``, every freeze guard applied; the card may
name no window) and reads nothing.

``--forward-look FP --spec S --card C --rule R --ledger {gmk,dev} [--wx-quotes-v4 X]
[--crypto-quotes Y] [--data-ssh-host H]`` is the
fingerprint's ONE forward look (PR B2): the committed charge (``hunt.receipt_for``; FP must be
the spec/card/rule's), the look reader's bounds, partition and source checks (a refusal
writes nothing), then ``hunt.forward_look`` reads the rows (``look_reader.read_look_rows``:
the read-only psql path; a v4 charge's quotes from the extract ``X``, a crypto charge's from
the crypto recorder extract ``Y``) INSIDE the look,
builds the book through TRAIN's view builder (the spec's domain's) and writes the one
verdict row to the ledger.
It prints the identity and the result only (and what was read: the source kind and a v4
extract's file and sha256). ``--dry-run`` is OUTCOME-BLIND: the same reads, the book
built with no verdicts, the rule run, and a readiness census (decisions the look would
count, clusters filled, clusters with a settled fill, vs n); no result, P&L, bound or
pass bit, and nothing written. The look's reads are routed by query name
(``build_packets.LEDGER_SQL_NAMES``, the one list): the ledger read on the ``--ledger``
target, the exports (DATA) on ``--data-ssh-host``'s ``sibyl-db-1`` when given, else on the
ledger's target (``--ledger gmk`` alone is unchanged; ``--ledger dev`` alone still reads the
dev copy's data: pass ``--data-ssh-host gmk`` for gmk's current rows). An unknown name runs
nowhere. Both outputs carry ``routing``: the ledger's and the data's host, container and
database.

Every write names its ledger, ``--ledger {dev,gmk}``, with no default (a preflight writes
nothing and takes none). ``dev``: the copy the environment names (``DB_NAME``/``DB_PORT``,
the repo's dev convention), and only a Mac dev copy (``current_database()`` in
:data:`DEV_DATABASES`); a dev ``--forward-look`` also refuses (DEV_COPY_MISMATCH) unless that
copy is the one it reads, ``--dev-database``. ``gmk``: the ledger of record, gmk's
``sibyl-db-1`` over ssh (``--ssh-host``, default ``gmk``; ``gmk-ts`` off-LAN), append-only
hunt rows through
:class:`sibyl.research.hunt_ledger.GmkLedger` (dro 2026-10-23).

Exit: 0 judged (PASS or FAIL) or registered, 2 refused, 1 a ledger session failed.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import sys
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from sibyl.research import hunt, hunt_ledger, hunt_rules
from sibyl.research import hunt_forward as hf

#: The only databases ``--validate`` may write to: the Mac dev copies (gmk's is ``sibyl``).
#: ``sibyl_gmk_canary`` is the disposable copy the dev canary runs on (tau 2026-10-24: its
#: append-only rows are permanent, so a rerun drops and recreates it, never sibyl_gmk_test).
DEV_DATABASES = frozenset({"sibyl_gmk", "sibyl_gmk_test", "sibyl_gmk_canary"})
DEFAULT_CACHE = Path("data/hunt/calibration_cache.json")
LEDGERS = ("dev", "gmk")


def _ts(raw: Any) -> datetime:
    t = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError(f"timestamp without a zone: {raw!r}")
    return t


def _jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def load_book(decisions: Path, snapshots: Path) -> hunt.Book:
    ds = [
        hunt.Decision(
            str(r["decision_id"]),
            _ts(r["decision_ts"]),
            str(r["cluster"]),
            tuple(str(t) for t in r["tickers"]),
            dict(r.get("features") or {}),
            _ts(r["features_as_of"]) if r.get("features_as_of") else None,
        )
        for r in _jsonl(decisions)
    ]
    ss = [
        hunt.Snapshot(
            str(r["ticker"]),
            _ts(r["observed_at"]),
            r.get("yes_bid"),
            r.get("yes_ask"),
            int(r.get("yes_bid_size") or 0),
            int(r.get("yes_ask_size") or 0),
        )
        for r in _jsonl(snapshots)
    ]
    return hunt.Book.build(ds, ss)


def load_outcomes(path: Path) -> dict[str, str]:
    return {str(r["ticker"]): str(r["settled_side"]) for r in _jsonl(path)}


def load_rule(ref: str, spec: Mapping[str, Any] | None = None) -> hunt.Rule:
    """``--rule``. A ``sibyl.research.hunt_rules:<name>`` ref is a CATALOG rule: it is bound
    to the spec's ``signal.params`` by :func:`hunt_rules.rule_for` (the cycle's own
    binding), and must be the spec's ``signal.rule_ref``; a bad binding refuses
    (:class:`hunt.SpecRefused`). Every ref it cannot load or bind is a refusal (the CLI's
    exit 2), never an exit 1."""
    target, _, name = ref.rpartition(":")
    if not target or not name:
        raise hunt.SpecRefused(f"--rule must be <file.py|module>:<function>, got {ref!r}")
    if target == hunt_rules.MODULE:
        if spec is None:
            raise hunt.SpecRefused(f"--rule {ref!r} is a catalog rule: it needs the spec")
        declared = (spec.get("signal") or {}).get("rule_ref")
        if declared != ref:
            raise hunt.SpecRefused(f"--rule {ref!r} is not the spec's signal.rule_ref {declared!r}")
        return hunt_rules.rule_for(spec)
    try:
        if target.endswith(".py"):
            mspec = importlib.util.spec_from_file_location(
                f"_hunt_rule_{Path(target).stem}", target
            )
            if mspec is None or mspec.loader is None:
                raise ImportError(target)
            mod = importlib.util.module_from_spec(mspec)
            sys.modules[mspec.name] = mod
            mspec.loader.exec_module(mod)
        else:
            mod = importlib.import_module(target)
    except (ImportError, OSError, SyntaxError) as exc:
        raise hunt.SpecRefused(f"--rule {ref!r}: cannot load {target} ({exc})") from None
    if not hasattr(mod, name):
        raise hunt.SpecRefused(f"--rule {ref!r}: {target} has no {name!r}")
    rule = getattr(mod, name)
    if not callable(rule):
        raise hunt.SpecRefused(f"--rule {ref!r} is not callable")
    return rule  # type: ignore[no-any-return]


_CURRENT_DATABASE = "SELECT current_database() AS name"


def current_database(db: Any) -> str:
    row = db.fetch_one_dict(_CURRENT_DATABASE)
    return str((row or {}).get("name") or "")


def dev_db() -> Any:
    """The dev database the environment names (``DB_HOST``/``DB_PORT``/``DB_NAME``, which
    win over ``.env``: the repo's dev convention; the bare ``SibylDatabase()`` is the
    config DEFAULTS, port 5432 and database 'sibyl', which on the Mac is a stray host
    postgres, not the dev container), refused unless it IS a dev copy (by its own
    ``current_database()``, never by a host name: on gmk, localhost is production)."""
    from sibyl.db import SibylDatabase

    db = SibylDatabase.from_env()
    name = current_database(db)
    if name not in DEV_DATABASES:
        raise SystemExit(
            f"--validate refused: database {name!r} is not a dev copy {sorted(DEV_DATABASES)}"
        )
    return db


#: ``--ssh-host local``: the run is ON gmk (the daily look's timer), so the ledger and the
#: look reader exec into the container directly, with no ssh (the same allowlist).
LOCAL_HOST = "local"


def gmk_db(host: str) -> hunt_ledger.GmkLedger:
    """The ledger of record: gmk's research_verdicts, hunt rows only, over ssh (or, with
    ``host`` "local", by ``docker exec`` on gmk itself)."""
    return hunt_ledger.GmkLedger(None if host == LOCAL_HOST else host)


def _ledger_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--ledger", choices=LEDGERS, required=True,
        help="where the write goes: dev (the Mac copies) or gmk (of record)",
    )  # fmt: skip
    p.add_argument("--ssh-host", default="gmk",
                   help="--ledger gmk: gmk's ssh alias ('local': running on gmk)")  # fmt: skip


def _ledger(args: argparse.Namespace, db_factory: Callable[[], Any] | None) -> Any:
    """The named ledger (``db_factory``, when given, stands in for it: tests)."""
    if db_factory is not None:
        return db_factory()
    return gmk_db(args.ssh_host) if args.ledger == "gmk" else dev_db()


def _close(db: Any) -> None:
    close = getattr(db, "close", None)
    if callable(close):
        close()


def _unverified(spec: Mapping[str, Any]) -> dict[str, Any]:
    """tau's ruling #2: a spec that DECLARES the size-agnostic fill mode is reported as
    such, beside its identity (a property of the spec, never of the result); a sized spec's
    report is unchanged."""
    return {"size_unverified": True} if hunt.size_unverified(spec) else {}


def _plain(obj: Any) -> Any:
    return [c.__dict__ for c in obj]


def open_season_main(argv: list[str], *, db_factory: Callable[[], Any] | None) -> int:
    """``--open-season``: the OPERATOR records a domain's season and its clock (ADR-032 B2).
    One season per domain is open at a time; no charge commits outside the open one. With
    no ``--clock-end`` the season is forward-only: open with no end."""
    p = argparse.ArgumentParser(prog="run_spec.py --open-season")
    p.add_argument("--open-season", dest="season", required=True)
    p.add_argument("--domain", required=True)
    p.add_argument("--clock-end", default=None,
                   help="ISO date: the season clock (omitted: forward-only, no end)")  # fmt: skip
    p.add_argument("--opened-by", required=True, help="the operator recording it")
    _ledger_args(p)
    args = p.parse_args(argv)
    db = _ledger(args, db_factory)
    try:
        s = hunt.open_season(
            db, domain=args.domain, season=args.season, clock_end=args.clock_end,
            opened_by=args.opened_by, today=hunt.hunt_today(),
        )  # fmt: skip
    except hunt.SpecRefused as exc:
        print(json.dumps({"mode": "open_season", "refused": exc.reason}))
        return 2
    finally:
        _close(db)
    print(json.dumps({"mode": "open_season", "season": s.season, "clock_end": s.clock_end}))
    return 0


def open_window_main(argv: list[str], *, db_factory: Callable[[], Any] | None) -> int:
    """``--open-window``: the OPERATOR records a validate window (ADR-032 §3): its holdout
    range, its season and the unseen clusters (units) the holdout holds."""
    p = argparse.ArgumentParser(prog="run_spec.py --open-window")
    p.add_argument("--open-window", dest="window", required=True)
    p.add_argument("--domain", required=True)
    p.add_argument("--start", required=True, help="ISO date: the holdout's first day")
    p.add_argument("--end", required=True, help="ISO date: the holdout's last day")
    p.add_argument("--season", required=True, help="the domain's open season")
    p.add_argument("--units", type=int, required=True, help="the holdout's unseen clusters")
    p.add_argument("--opened-by", required=True, help="the operator recording it")
    p.add_argument(
        "--holdout-manifest-sha",
        default=None,
        help="crypto (required): the holdout store's MANIFEST.jsonl sha256",
    )
    p.add_argument(
        "--holdout-vd-count",
        default=None,
        help='crypto (required): hunt_crypto.holdout_vd_count_sql\'s count on gmk, the literal "0"',
    )
    _ledger_args(p)
    args = p.parse_args(argv)
    if args.domain == "crypto":
        from sibyl.research import hunt_crypto

        problem = hunt_crypto.holdout_vd_count_arg_problem(args.holdout_vd_count)
        if problem:
            print(json.dumps({"mode": "open_window", "refused": problem}))
            return 2
    elif args.holdout_vd_count is not None:
        why = "--holdout-vd-count is a crypto window's check only"
        print(json.dumps({"mode": "open_window", "refused": why}))
        return 2
    db = _ledger(args, db_factory)
    try:
        w = hunt.open_window(
            db, domain=args.domain, window=args.window, start=args.start,
            end=args.end, season=args.season, units=args.units, opened_by=args.opened_by,
            today=hunt.hunt_today(), holdout_manifest_sha=args.holdout_manifest_sha,
            holdout_vd_count=0 if args.domain == "crypto" else None,
        )  # fmt: skip
    except hunt.SpecRefused as exc:
        print(json.dumps({"mode": "open_window", "refused": exc.reason}))
        return 2
    finally:
        _close(db)
    out = {
        "mode": "open_window",
        "window": w.window,
        "holdout": {"start": w.start, "end": w.end},
        "season": w.season,
        "units": w.units,
    }
    if w.holdout_manifest_sha is not None:
        out["holdout_manifest_sha"] = w.holdout_manifest_sha
    print(json.dumps(out))
    return 0


def main(argv: list[str] | None = None, *, db_factory: Callable[[], Any] | None = None) -> int:
    """The CLI. A ledger session that fails (:class:`hunt_ledger.LedgerError`: transport,
    psql, deadline) is exit 1 with the reason; its open transaction rolled back. A lost
    COMMIT acknowledgement says so: the write may have committed, and a re-run is safe
    (the slot's idempotency key finds it: a validate resumes its look, a forward
    registration prints its committed charge)."""
    argv = sys.argv[1:] if argv is None else argv
    try:
        return _main(argv, db_factory=db_factory)
    except hunt_ledger.LedgerError as exc:
        print(json.dumps({
            "ledger_error": str(exc),
            "commit_unacknowledged": isinstance(exc, hunt_ledger.CommitUnacknowledged),
        }, indent=1))  # fmt: skip
        return 1


def _look_reader() -> Any:
    """``scripts/hunt/look_reader.py`` (a script), under the name its tests load it by."""
    name = "hunt_look_reader"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent
                                                      / "look_reader.py")  # fmt: skip
        if spec is None or spec.loader is None:
            raise ImportError("scripts/hunt/look_reader.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


def look_targets(args: argparse.Namespace) -> tuple[Any, Any]:
    """(the ledger's target, the data's target), ``build_packets.route_targets``: the
    ledger read on ``--ledger`` (gmk at ``--ssh-host``, ``local`` on gmk itself; or the Mac
    dev container's ``--dev-database``), the data on ``--data-ssh-host`` when given, else
    on the ledger's target (one copy for both, the look before the routing)."""
    targets: tuple[Any, Any] = _look_reader().bp.route_targets(
        args.ledger, ssh_host=args.ssh_host, dev_database=args.dev_database,
        data_ssh_host=args.data_ssh_host,
    )  # fmt: skip
    return targets


def look_runner(args: argparse.Namespace) -> Any:
    """The look's READ path: the read-only psql runner of each target, routed by query name
    (``build_packets.RoutedRunner``: the ledger read to the ledger, the exports to the data
    host, an unknown name nowhere)."""
    return _look_reader().bp.routed_runner(*look_targets(args))


def forward_look_main(
    argv: list[str], *, db_factory: Callable[[], Any] | None,
    runner_factory: Callable[[argparse.Namespace], Any] = look_runner,
) -> int:  # fmt: skip
    """``--forward-look``: the fingerprint's ONE forward look, or (``--dry-run``) its
    outcome-blind readiness census."""
    p = argparse.ArgumentParser(prog="run_spec.py --forward-look")
    p.add_argument("--forward-look", dest="fingerprint", required=True)
    p.add_argument("--spec", type=Path, required=True)
    p.add_argument("--card", type=Path, required=True)
    p.add_argument("--rule", required=True)
    p.add_argument(
        "--wx-quotes-v4",
        type=Path,
        default=None,
        help="a v4 charge's quotes: a wx20_book_extract.py output over the span",
    )
    p.add_argument(
        "--crypto-quotes",
        type=Path,
        default=None,
        help="a crypto charge's quotes: a crypto_book_extract.py output over the span",
    )
    p.add_argument("--dry-run", action="store_true",
                   help="outcome-blind readiness only: no result, nothing written")  # fmt: skip
    p.add_argument("--dev-database", default="sibyl_gmk", help="--ledger dev: the copy read")
    p.add_argument("--data-ssh-host", default=None,
                   help="where the look's DATA (the exports) is read: gmk's ssh alias"
                   " (default: the ledger's target)")  # fmt: skip
    _ledger_args(p)
    args = p.parse_args(argv)
    mode = "forward_look_dry_run" if args.dry_run else "forward_look"
    # which database serves the ledger read and which host the data (both outputs)
    routing = _look_reader().bp.routing_record(*look_targets(args))
    spec: Mapping[str, Any] = json.loads(args.spec.read_text())
    card: Mapping[str, Any] = json.loads(args.card.read_text())
    lr = _look_reader()
    domain = str(spec.get("domain") or "")
    # ONE look instant for the pre-look checks and the read inside the look: a second clock
    # read could cross 00:00Z and refuse inside the look, where it is the spent bit
    at = hunt._utcnow()
    db = _ledger(args, db_factory)
    try:
        try:
            if args.ledger == "dev" and (name := current_database(db)) != args.dev_database:
                # the look READS the ledger from --dev-database (look_runner) and WRITES
                # through dev_db() (DB_NAME): two copies would read one ledger and write
                # its verdict into another
                raise hunt.SpecRefused(
                    f"DEV_COPY_MISMATCH: the ledger is {name!r}, the look reads"
                    f" --dev-database {args.dev_database!r}"
                )
            # the data reads run INSIDE hunt.forward_look, where any exception is the one
            # non-PASS bit: a name with no route is refused here, before the look spends
            for q in lr.look_query_names():
                try:
                    lr.bp.route_class(q)
                except lr.bp.UnroutedQuery as exc:
                    raise hunt.SpecRefused(f"UNROUTED_QUERY: {exc}") from None
            # before the fingerprint is recomputed: under another Python minor it may differ
            problem = hunt.python_minor_problem(db, str(spec.get("domain") or ""), args.fingerprint)
            if problem:
                raise hunt.SpecRefused(problem)
            rule = load_rule(args.rule, spec)
            receipt = hunt.receipt_for(db, spec, card, rule, "forward")
            if receipt.fingerprint != args.fingerprint:
                raise hunt.SpecRefused(
                    f"--forward-look {args.fingerprint} is not this spec/card/rule's forward"
                    f" fingerprint {receipt.fingerprint}"
                )
            runner = runner_factory(args)
            # every refusal the reader can make from the ledger alone, before the look
            bounds = lr.look_bounds(lr.read_ledger(runner, domain), args.fingerprint, "forward",
                                    domain=domain)  # fmt: skip
            lr.look_partition(bounds)
            source = lr.look_source(bounds, args.wx_quotes_v4, args.crypto_quotes, at=at)
            # the data reads run INSIDE hunt.forward_look, where any exception is the one
            # non-PASS bit: every body the look will send is checked here, where it is free
            for name, sql in lr.look_query_bodies(bounds, source):
                try:
                    lr.bp.check_query(name, sql)
                except (lr.bp.BareQuery, lr.bp.UnroutedQuery) as exc:
                    raise hunt.SpecRefused(str(exc)) from None
        except (hunt.SpecRefused, lr.LookRefused) as exc:
            why = exc.reason if isinstance(exc, hunt.SpecRefused) else str(exc)
            print(json.dumps({"mode": mode, "refused": why, "result": None}, indent=1))
            return 2
        read: dict[str, Any] = {}

        def rows() -> Any:
            got = lr.read_look_rows(args.fingerprint, "forward", runner=runner,
                                    wx_quotes_v4=args.wx_quotes_v4, domain=domain,
                                    crypto_quotes=args.crypto_quotes, now=lambda: at)  # fmt: skip
            read.update({k: got.source[k] for k in
                         ("kind", "verdicts_sql", "extract_file", "extract_sha256")
                         if k in got.source})  # fmt: skip
            return got

        if args.dry_run:
            try:
                got = rows()
                view = lr.look_view(spec, got, outcomes=False)  # outcome-blind
                readiness = hunt.forward_readiness(
                    spec, card, rule, receipt, book=view.book,
                    settled=lr.settled_tickers(got.verdicts), db=db,
                )  # fmt: skip
            except (hunt.SpecRefused, lr.LookRefused) as exc:
                why = exc.reason if isinstance(exc, hunt.SpecRefused) else str(exc)
                print(json.dumps({"mode": mode, "refused": why, "result": None}, indent=1))
                return 2
            print(json.dumps({"mode": mode, "ledger": args.ledger,
                              "fingerprint": receipt.fingerprint, "readiness": readiness,
                              "read": read, "routing": routing}, indent=1))  # fmt: skip
            return 0
        views: list[Any] = []

        def book() -> hunt.Book:
            # read INSIDE the look (after the lock and the re-checked charge): a failure
            # here is the one non-PASS bit, never a stranded charge (ADR-032 A12)
            views.append(lr.look_view(spec, rows()))
            return views[-1].book  # type: ignore[no-any-return]

        try:
            verdict = hunt.forward_look(
                spec, card, rule, receipt, book=book,
                read_outcomes=lambda: views[-1].outcomes, db=db,
                read_source=lambda: dict(read),  # the v4 extract's sha256, stored with the P&L
            )  # fmt: skip
        except hunt.SpecRefused as exc:
            print(json.dumps({"mode": mode, "refused": exc.reason, "result": None}, indent=1))
            return 2
    finally:
        _close(db)
    print(json.dumps({
        "mode": mode, "ledger": args.ledger, "digest": receipt.digest,
        "fingerprint": receipt.fingerprint, **_unverified(spec), "result": verdict.public(),
        "read": read, "routing": routing,
    }, indent=1, default=str))  # fmt: skip
    return 0


def _main(argv: list[str], *, db_factory: Callable[[], Any] | None) -> int:
    if "--forward-look" in argv:
        return forward_look_main(argv, db_factory=db_factory)
    if "--open-season" in argv:
        return open_season_main(argv, db_factory=db_factory)
    if "--open-window" in argv:
        return open_window_main(argv, db_factory=db_factory)
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--spec", type=Path, required=True)
    p.add_argument("--card", type=Path, required=True)
    p.add_argument("--rule", required=True)
    for part in ("train", "holdout"):
        for what in ("decisions", "snapshots", "outcomes"):
            p.add_argument(f"--{part}-{what}", type=Path, required=part == "train")
    p.add_argument(
        "--holdout-source",
        default=None,
        help="--validate, crypto: crypto:<window_id> (instead of the --holdout-* files)",
    )
    p.add_argument(
        "--holdout-data-base",
        type=Path,
        default=None,
        help="crypto: where the split's roots live, for --holdout-source and the --train-*"
        " firewall (default: the checkout)",
    )
    p.add_argument(
        "--holdout-k-bands",
        type=int,
        default=None,
        help="--holdout-source: the view's k_bands (when the card declares none)",
    )
    p.add_argument(
        "--holdout-cadence-s",
        type=int,
        default=None,
        help="--holdout-source: the view's cadence_s (when the card declares none)",
    )
    p.add_argument(
        "--from-cycle", type=Path, default=None, metavar="RUN_DIR",
        help="crypto: the hunt cycle run dir the spec came from (REQUIRED with a crypto"
        " --validate; verified at freeze, recorded on the charge as reason_detail.provenance)",
    )  # fmt: skip
    p.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    p.add_argument(
        "--validate", action="store_true", help="freeze and CHARGE alpha_i, then read the holdout"
    )
    p.add_argument(
        "--forward-register", action="store_true",
        help="freeze for a FORWARD look and CHARGE beta_j; reads nothing",
    )  # fmt: skip
    p.add_argument("--slot", type=int, default=1, help="preflight only: the prospective slot")
    p.add_argument("--bundle-dir", type=Path, default=hf.BUNDLE_DIR,
                   help="--forward-register: where the registration bundle is written")  # fmt: skip
    p.add_argument("--ledger", choices=LEDGERS, default=None,
                   help="REQUIRED with --validate / --forward-register: dev or gmk")  # fmt: skip
    p.add_argument("--ssh-host", default="gmk",
                   help="--ledger gmk: gmk's ssh alias ('local': running on gmk)")  # fmt: skip
    args = p.parse_args(argv)
    if args.validate and args.forward_register:
        p.error("--validate and --forward-register are two kinds: one per run")
    if (args.validate or args.forward_register) and args.ledger is None:
        p.error("a write names its ledger: --ledger {dev,gmk} (no default)")

    spec: Mapping[str, Any] = json.loads(args.spec.read_text())
    card: Mapping[str, Any] = json.loads(args.card.read_text())
    mode = (
        "validate" if args.validate
        else "forward_register" if args.forward_register else "preflight"
    )  # fmt: skip
    try:
        rule = load_rule(args.rule, spec)
    except hunt.SpecRefused as exc:
        print(json.dumps({"mode": mode, "refused": exc.reason, "result": None}, indent=1))
        return 2
    train_paths = (args.train_decisions, args.train_snapshots, args.train_outcomes)
    try:
        _crypto_train_paths(spec, train_paths, args.holdout_data_base)  # before any open
        train = load_book(args.train_decisions, args.train_snapshots)
        train_outcomes = load_outcomes(args.train_outcomes)
        _crypto_train_rows(spec, train, train_outcomes)  # before any scoring
    except hunt.SpecRefused as exc:
        print(json.dumps({"mode": mode, "refused": exc.reason, "result": None}, indent=1))
        return 2
    cache = hunt.CalibrationCache(args.cache)
    if args.forward_register:
        return _forward_register(args, spec, card, rule, train, train_outcomes, cache,
                                 db_factory)  # fmt: skip
    if not args.validate:
        pre = hunt.preflight(
            spec, card, rule, train=train, train_outcomes=train_outcomes, cache=cache,
            slot=args.slot, rule_ref=args.rule,
        )  # fmt: skip
        out = {
            "mode": "preflight", "digest": pre.digest, "fingerprint": pre.fingerprint,
            "slot": pre.slot, "alpha": pre.alpha, "n": pre.n, "controls": _plain(pre.controls),
            "calibration": _plain(pre.calibration), "refused": pre.refused, "result": None,
            # the sd-ratio guard's measurement, run before any (c)/(d) check
            "sd_ratio": pre.sd_ratio.detail() if pre.sd_ratio else None,
        }  # fmt: skip
        out.update(_unverified(spec))
        print(json.dumps(out, indent=1, default=str))
        return 2 if pre.refused else 0
    files = (args.holdout_decisions, args.holdout_snapshots, args.holdout_outcomes)
    if args.holdout_source is not None:
        if any(f is not None for f in files):
            raise SystemExit("--holdout-source and the --holdout-* files are two forms: one")
        try:
            crypto_window, view_args = _crypto_holdout_source(
                args.holdout_source, spec, card, k_bands=args.holdout_k_bands,
                cadence_s=args.holdout_cadence_s,
            )  # fmt: skip
        except hunt.SpecRefused as exc:
            print(json.dumps({"mode": "validate", "refused": exc.reason, "result": None},
                             indent=1))  # fmt: skip
            return 2
    elif spec.get("domain") in hunt.HOLDOUT_SOURCE_DOMAINS:
        # crypto's holdout has one reader (load_holdout, via --holdout-source): the files
        # form would skip its checks. Refused before any ledger session, freeze or open.
        print(json.dumps({"mode": "validate", "refused": f"{hunt.HOLDOUT_SOURCE_REQUIRED}:"
                          f" a {spec.get('domain')} --validate reads its holdout through"
                          " --holdout-source crypto:<window_id> only, never the --holdout-*"
                          " files", "result": None}, indent=1))  # fmt: skip
        return 2
    elif not all(files):
        raise SystemExit("--validate needs --holdout-decisions/-snapshots/-outcomes"
                         " or --holdout-source crypto:<window_id>")  # fmt: skip
    db = _ledger(args, db_factory)
    try:
        try:
            receipt = hunt.freeze(
                spec, card, rule, train=train, train_outcomes=train_outcomes, db=db,
                cache=cache, rule_ref=args.rule, cycle_run_dir=args.from_cycle,
            )  # fmt: skip
        except hunt.AlreadyCharged:
            # A committed charge with no verdict (the last run died between the two): its
            # one look runs now, from the committed charge (ADR-032 A12).
            receipt = hunt.receipt_for(db, spec, card, rule, "validate")
        if args.holdout_source is not None:
            verdict = _validate_crypto(spec, card, rule, receipt, db=db, window=crypto_window,
                                       data_base=args.holdout_data_base, **view_args)  # fmt: skip
        else:
            decisions: Path = args.holdout_decisions
            snapshots: Path = args.holdout_snapshots
            path: Path = args.holdout_outcomes
            verdict = hunt.validate(
                spec, card, rule, receipt,
                # Both are loaded only inside hunt.validate: after the committed charge, where
                # a crash is the one non-PASS bit, never a stranded charge.
                holdout=lambda: load_book(decisions, snapshots),
                read_holdout_outcomes=lambda: load_outcomes(path), db=db,
            )  # fmt: skip
    except hunt.SpecRefused as exc:
        print(json.dumps({"mode": "validate", "refused": exc.reason, "result": None}, indent=1))
        return 2
    finally:
        _close(db)
    # ADR-032 §4: a validate prints its identity and its result only; nothing beside a
    # non-PASS (no slot, alpha, n, controls or calibration).
    out = {
        "mode": "validate", "digest": receipt.digest, "fingerprint": receipt.fingerprint,
        **_unverified(spec), "result": verdict.public(),
    }  # fmt: skip
    print(json.dumps(out, indent=1, default=str))
    return 0


def _data_base(data_base: Path | None) -> Path:
    """The directory the crypto split's roots live under: ``--holdout-data-base``, else
    this checkout (the writer's base on gmk). Never None past here."""
    from sibyl.research import hunt_crypto_split

    return Path(data_base) if data_base is not None else hunt_crypto_split.REPO_ROOT


def _crypto_train_paths(
    spec: Mapping[str, Any], paths: Iterable[Path], data_base: Path | None
) -> None:
    """Crypto only (plan step 1b): the ``--train-*`` paths, resolved, are not under the
    split's holdout root (``hunt_crypto.assert_train_only``), before any of them is read."""
    if spec.get("domain") != HOLDOUT_SOURCE_CRYPTO:
        return
    from sibyl.research import hunt_crypto

    hunt_crypto.assert_train_only(list(paths), [], hunt_crypto.load_crypto_split(),
                                  data_base=_data_base(data_base))  # fmt: skip


def _crypto_train_rows(
    spec: Mapping[str, Any], train: hunt.Book, outcomes: Mapping[str, str]
) -> None:
    """Crypto only: every loaded TRAIN row is dated on or before ``train_end``
    (``hunt_crypto.assert_train_book``), before any scoring."""
    if spec.get("domain") != HOLDOUT_SOURCE_CRYPTO:
        return
    from sibyl.research import hunt_crypto

    hunt_crypto.assert_train_book(train, outcomes, hunt_crypto.load_crypto_split())


#: ``--holdout-source``'s one kind (the crypto holdout store, plan step 1b).
HOLDOUT_SOURCE_CRYPTO = "crypto"


def _crypto_holdout_source(
    raw: str, spec: Mapping[str, Any], card: Mapping[str, Any], *,
    k_bands: int | None = None, cadence_s: int | None = None,
) -> tuple[str, dict[str, int]]:  # fmt: skip
    """``crypto:<window_id>`` -> (the window id, the view's ``k_bands`` / ``cadence_s``: the
    card's ``crypto_quotes_source`` when it declares one, which the charge then records and
    ``load_holdout`` re-checks; else the two flags). Refuses (before any ledger session) a
    kind that is not crypto, a spec that is not crypto, a window that is not the card's
    ``window_id``, flags that disagree with the card, or no int build parameters."""
    kind, sep, window = raw.partition(":")
    if kind != HOLDOUT_SOURCE_CRYPTO or not sep or not window:
        raise hunt.SpecRefused(f"--holdout-source {raw!r} is not crypto:<window_id>")
    if spec.get("domain") != HOLDOUT_SOURCE_CRYPTO:
        raise hunt.SpecRefused(f"--holdout-source crypto: the spec's domain is"
                               f" {spec.get('domain')!r}")  # fmt: skip
    if card.get("window_id") != window:
        raise hunt.SpecRefused(f"--holdout-source window {window!r} is not the card's"
                               f" window_id {card.get('window_id')!r}")  # fmt: skip
    quotes = card.get("crypto_quotes_source")
    if isinstance(quotes, Mapping):
        got = (quotes.get("k_bands"), quotes.get("cadence_s"))
        if (k_bands, cadence_s) not in ((None, None), got):
            raise hunt.SpecRefused(f"--holdout-k-bands/--holdout-cadence-s {(k_bands, cadence_s)}"
                                   f" are not the card's crypto_quotes_source {got}")  # fmt: skip
        k_bands, cadence_s = got
    if type(k_bands) is not int or type(cadence_s) is not int:
        raise hunt.SpecRefused("--holdout-source crypto: no int k_bands / cadence_s (the view's"
                               " build parameters: the card's crypto_quotes_source, else"
                               " --holdout-k-bands / --holdout-cadence-s)")  # fmt: skip
    return window, {"k_bands": k_bands, "cadence_s": cadence_s}


def _validate_crypto(
    spec: Mapping[str, Any], card: Mapping[str, Any], rule: hunt.Rule,
    receipt: hunt.FreezeReceipt, *, db: Any, window: str, data_base: Path | None,
    k_bands: int, cadence_s: int,
) -> Any:  # fmt: skip
    """``hunt.validate`` on the crypto holdout store: its holdout is a
    ``hunt_crypto.holdout_reader`` (the only form ``hunt.validate`` accepts for crypto), so
    the book, the outcomes and the read record come from ONE ``hunt_crypto.load_holdout``
    call made inside the look (after the committed charge; any failure there is the one
    non-PASS bit), with the receipt's committed charge id."""
    from sibyl.research import hunt_crypto

    reader = hunt_crypto.holdout_reader(
        window, receipt.charge_verdict_id, db, k_bands=k_bands, cadence_s=cadence_s,
        spec=spec, data_base=_data_base(data_base),
    )  # fmt: skip
    return hunt.validate(spec, card, rule, receipt, holdout=reader, db=db)


def _forward_register(
    args: argparse.Namespace, spec: Mapping[str, Any], card: Mapping[str, Any],
    rule: hunt.Rule, train: hunt.Book, train_outcomes: Mapping[str, str],
    cache: hunt.CalibrationCache, db_factory: Callable[[], Any] | None,
) -> int:  # fmt: skip
    """``--forward-register``: freeze and CHARGE the forward slot (every freeze guard), read
    nothing. A charge already committed for this fingerprint (a re-run after a lost COMMIT
    acknowledgement) is found by its key and printed, never charged again.

    The registration bundle (:mod:`sibyl.research.hunt_forward`: the spec, card and rule
    the daily look will run) is checked BEFORE the charge (the rule must be the catalog's
    or a tracked repo-relative file; a different bundle already on disk for this
    fingerprint refuses), its sha256 is recorded on the charge, and it is written after
    the charge, for the operator to commit."""
    problem = hf.rule_ref_problem(args.rule)
    fp = hunt.spec_fingerprint(spec, card, rule, "forward")
    try:
        data = hf.bundle_bytes(fingerprint=fp, spec=spec, card=card, rule_ref=args.rule)
        path = hf.bundle_path(fp, args.bundle_dir)
    except (hf.BundleError, ValueError, TypeError) as exc:
        problem = problem or f"the registration bundle: {exc}"
    else:
        if path.exists() and path.read_bytes() != data:
            problem = problem or f"{path} exists with other bytes: a different registration"
    if problem:
        print(json.dumps({"mode": "forward_register", "refused": problem}, indent=1))
        return 2
    sha = hf.sha256(data)
    db = _ledger(args, db_factory)
    resumed = False
    try:
        try:
            receipt = hunt.freeze(
                spec, card, rule, train=train, train_outcomes=train_outcomes, db=db,
                cache=cache, kind="forward", rule_ref=args.rule, bundle_sha256=sha,
                cycle_run_dir=args.from_cycle,
            )  # fmt: skip
        except hunt.SpecRefused as exc:
            try:
                receipt = hunt.receipt_for(db, spec, card, rule, "forward")
            except hunt.SpecRefused:
                print(json.dumps({"mode": "forward_register", "refused": exc.reason}, indent=1))
                return 2
            resumed = True
    finally:
        _close(db)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        tmp = path.with_name(path.name + ".partial")
        tmp.write_bytes(data)
        tmp.replace(path)
    out = {
        "mode": "forward_register", "ledger": args.ledger, "digest": receipt.digest,
        "fingerprint": receipt.fingerprint, "slot": receipt.slot, "alpha": receipt.alpha,
        "n": receipt.n, "already_registered": resumed, **_unverified(spec),
        # commit it through a PR: the daily look runs only these bytes
        "bundle": {"path": str(path), "sha256": sha},
    }  # fmt: skip
    print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
