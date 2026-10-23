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
a recorded window whose holdout is the card's, and n may not exceed its units.
``--forward-register`` freezes the spec for a FORWARD look and charges its beta_j slot in the
card's season (``hunt.freeze(kind="forward")``, every freeze guard applied; the card may
name no window) and reads nothing; the look itself (``hunt.forward_look``) is PR B2.

Every write names its ledger, ``--ledger {dev,gmk}``, with no default (a preflight writes
nothing and takes none). ``dev``: the Mac dev copies only (``current_database()`` in
:data:`DEV_DATABASES`). ``gmk``: the ledger of record, gmk's ``sibyl-db-1`` over ssh
(``--ssh-host``, default ``gmk``; ``gmk-ts`` off-LAN), append-only hunt rows through
:class:`sibyl.research.hunt_ledger.GmkLedger` (dro 2026-10-23).

Exit: 0 judged (PASS or FAIL) or registered, 2 refused, 1 a ledger session failed.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import sys
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from sibyl.research import hunt, hunt_ledger, hunt_rules

#: The only databases ``--validate`` may write to: the Mac dev copies (gmk's is ``sibyl``).
DEV_DATABASES = frozenset({"sibyl_gmk", "sibyl_gmk_test"})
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


def dev_db() -> Any:
    """The dev database, refused unless it IS one (by its own ``current_database()``, never
    by a host name: on gmk, localhost is production)."""
    from sibyl.db import SibylDatabase

    db = SibylDatabase()
    row = db.fetch_one_dict("SELECT current_database() AS name")
    name = str((row or {}).get("name") or "")
    if name not in DEV_DATABASES:
        raise SystemExit(
            f"--validate refused: database {name!r} is not a dev copy {sorted(DEV_DATABASES)}"
        )
    return db


def gmk_db(host: str) -> hunt_ledger.GmkLedger:
    """The ledger of record: gmk's research_verdicts, hunt rows only, over ssh."""
    return hunt_ledger.GmkLedger(host)


def _ledger_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--ledger", choices=LEDGERS, required=True,
        help="where the write goes: dev (the Mac copies) or gmk (of record)",
    )  # fmt: skip
    p.add_argument("--ssh-host", default="gmk", help="--ledger gmk: gmk's ssh alias")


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
    _ledger_args(p)
    args = p.parse_args(argv)
    db = _ledger(args, db_factory)
    try:
        w = hunt.open_window(
            db, domain=args.domain, window=args.window, start=args.start,
            end=args.end, season=args.season, units=args.units, opened_by=args.opened_by,
            today=hunt.hunt_today(),
        )  # fmt: skip
    except hunt.SpecRefused as exc:
        print(json.dumps({"mode": "open_window", "refused": exc.reason}))
        return 2
    finally:
        _close(db)
    print(json.dumps({"mode": "open_window", "window": w.window,
                      "holdout": {"start": w.start, "end": w.end}, "season": w.season,
                      "units": w.units}))  # fmt: skip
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


def _main(argv: list[str], *, db_factory: Callable[[], Any] | None) -> int:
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
    p.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    p.add_argument(
        "--validate", action="store_true", help="freeze and CHARGE alpha_i, then read the holdout"
    )
    p.add_argument(
        "--forward-register", action="store_true",
        help="freeze for a FORWARD look and CHARGE beta_j; reads nothing",
    )  # fmt: skip
    p.add_argument("--slot", type=int, default=1, help="preflight only: the prospective slot")
    p.add_argument("--ledger", choices=LEDGERS, default=None,
                   help="REQUIRED with --validate / --forward-register: dev or gmk")  # fmt: skip
    p.add_argument("--ssh-host", default="gmk", help="--ledger gmk: gmk's ssh alias")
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
    train = load_book(args.train_decisions, args.train_snapshots)
    train_outcomes = load_outcomes(args.train_outcomes)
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
    if not (args.holdout_decisions and args.holdout_snapshots and args.holdout_outcomes):
        raise SystemExit("--validate needs --holdout-decisions/-snapshots/-outcomes")
    db = _ledger(args, db_factory)
    try:
        try:
            receipt = hunt.freeze(
                spec, card, rule, train=train, train_outcomes=train_outcomes, db=db,
                cache=cache, rule_ref=args.rule,
            )  # fmt: skip
        except hunt.AlreadyCharged:
            # A committed charge with no verdict (the last run died between the two): its
            # one look runs now, from the committed charge (ADR-032 A12).
            receipt = hunt.receipt_for(db, spec, card, rule, "validate")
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


def _forward_register(
    args: argparse.Namespace, spec: Mapping[str, Any], card: Mapping[str, Any],
    rule: hunt.Rule, train: hunt.Book, train_outcomes: Mapping[str, str],
    cache: hunt.CalibrationCache, db_factory: Callable[[], Any] | None,
) -> int:  # fmt: skip
    """``--forward-register``: freeze and CHARGE the forward slot (every freeze guard), read
    nothing. A charge already committed for this fingerprint (a re-run after a lost COMMIT
    acknowledgement) is found by its key and printed, never charged again."""
    db = _ledger(args, db_factory)
    resumed = False
    try:
        try:
            receipt = hunt.freeze(
                spec, card, rule, train=train, train_outcomes=train_outcomes, db=db,
                cache=cache, kind="forward", rule_ref=args.rule,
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
    out = {
        "mode": "forward_register", "ledger": args.ledger, "digest": receipt.digest,
        "fingerprint": receipt.fingerprint, "slot": receipt.slot, "alpha": receipt.alpha,
        "n": receipt.n, "already_registered": resumed, **_unverified(spec),
    }  # fmt: skip
    print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
