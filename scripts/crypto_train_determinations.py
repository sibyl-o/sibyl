#!/usr/bin/env python3
"""The crypto determination capture's TRAIN mode: the venue's verdict for TRAIN events, as files.

``sibyl.research.crypto_train_determinations`` says what is asked and where it is kept (the
historical listing; ``<train root>/determinations/``, ``venue_determination``'s columns plus
``split_sha256`` and ``role="train"``). This script is the run around it (tau 2026-10-29):

- THE RANGE: ``--train-range START..END`` (ET dates), refused (exit 2, nothing asked) unless
  ``START >= max(train_start, hunt_crypto.CRYPTO_RULE_REGIME_START)`` (2025-05-09, ET) and
  ``END <= train_end``, and on any holdout or
  excluded date. The TRAIN directory must not resolve into the holdout root
  (``hunt_crypto.assert_train_only``).
- ONE BULK JOB AT A TIME: the run takes the backfill's BATCH lock (``<train root>/
  backfill.lock``, ``crypto_backfill.BATCH_LOCK_NAME``); while either job holds it the other
  exits LOCKED (5), asking nothing.
- IT YIELDS: every GET, the signed account reads included, waits on the backfill's
  ``LiveJobWatch`` (the capture busy or about to run, its lock held, a trip file, a recorder's
  tripwire stop, a 429 in the capture's or a recorder's journal: wait, or stop with exit 8).
  At least 1 s between GETs (``--throttle-s``, floor 1).
- ITS OWN 429: a 429 writes ``<train root>/determinations/train_determinations.429-TRIPPED``
  (exit 7), which no recorder reads (a batch job's 429 trips only itself, the 10-27 lesson);
  the backfill's watch does read it, as a peer, and so does every later TRAIN run.
- SIGNED (``--signed``): as the forward capture's: the backfill's GET-only signer and session,
  the startup account check (a refusal exits 11, a 429 exits 7, a network error exits 3), a
  401/403 exits 10 with an AUTH line in the trip file. The key is never printed.
- THE ANSWER IS SCREENED (``ctd.screen_listing``): a listing with any market not keyed under
  the requested event, or closing outside START..END, refuses that event before anything of
  it is stored, logged or printed (a holdout-dated stray's outcome, or ticker, never lands).
- An event the venue lists NO market for is terminal (``train_determination_unlisted.jsonl``),
  asked again only with ``--retry-unlisted``.
- Never the forward capture's lock, logs, trip file or table.

Usage::

    crypto_train_determinations.py --train-range 2025-05-09..2025-05-15 --dry-run
    crypto_train_determinations.py --train-range 2025-05-09..2025-05-15 --signed

Exit codes::

    0  OK          1  BROKEN       2  REFUSED      3  BREAKER (or a startup network error)
    4  CAP         5  LOCKED       6  ANOMALY      7  RATE LIMITED (its own trip file)
    8  TRIPWIRE (at startup, or mid-run: the live-job watch)
   10  AUTH (a --signed run's key was refused)    11  ACCOUNT CHECK (a --signed refusal)
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from sibyl.civil import Basis, civil_day
from sibyl.research import crypto_backfill as cb
from sibyl.research import crypto_determinations as cd
from sibyl.research import crypto_train_determinations as ctd
from sibyl.research import hunt_crypto_split as hcs
from sibyl.research.hunt_crypto import CRYPTO_RULE_REGIME_START

_BACKFILL_PATH = Path(__file__).resolve().parent / "crypto_backfill.py"


def _load_backfill() -> ModuleType:
    """The backfill's script, by path (``scripts/`` is not a package): its live-job watch,
    readers, batch lock name and the capture script it loads."""
    name = "crypto_backfill_script"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _BACKFILL_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - packaging accident
        raise ImportError(f"cannot load {_BACKFILL_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bf = _load_backfill()
cap = bf.cap

_TAG = "crypto-train-determinations"
EXIT_OK, EXIT_BROKEN, EXIT_REFUSED, EXIT_BREAKER, EXIT_CAP = 0, 1, 2, 3, 4
EXIT_LOCKED, EXIT_ANOMALY, EXIT_RATE_LIMITED, EXIT_TRIPWIRE = 5, 6, 7, 8
EXIT_AUTH, EXIT_ACCOUNT_CHECK = 10, 11
#: At least this many seconds between GETs, signed or not (a batch job on gmk's IP).
MIN_GAP_S = 1.0
DEFAULT_CAP = 2000
#: The ET date of the crypto rule regime's start (#2756): no TRAIN date before it is asked.
RULE_REGIME_START = civil_day(CRYPTO_RULE_REGIME_START, Basis.KALSHI_ET)
AUTH_TRIP_LINE = "AUTH REFUSED (HTTP 401/403) on a signed TRAIN determinations run"
TRIP_429_LINE = "HTTP 429 from the venue (TRAIN determinations)"


def _range(text: str) -> tuple[date, date]:
    a, sep, b = text.partition("..")
    try:
        if not sep:
            raise ValueError(text)
        return date.fromisoformat(a), date.fromisoformat(b)
    except ValueError:
        raise argparse.ArgumentTypeError("--train-range is START..END (ISO dates)") from None


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--train-range", type=_range, required=True, metavar="START..END")
    p.add_argument("--signed", action="store_true", help="sign every GET (account key)")
    p.add_argument("--throttle-s", type=float, default=MIN_GAP_S,
                   help=f"seconds between GETs (floor {MIN_GAP_S})")  # fmt: skip
    p.add_argument("--cap", type=int, default=DEFAULT_CAP, help="hard per-run GET cap")
    p.add_argument("--max-consecutive-failures", type=int,
                   default=cd.DEFAULT_MAX_CONSECUTIVE_FAILURES)  # fmt: skip
    p.add_argument("--dry-run", action="store_true", help="print the plan; make no request")
    p.add_argument(
        "--retry-unlisted",
        action="store_true",
        help="ask again the events the venue listed no market for (terminal otherwise)",
    )
    p.add_argument("--data-base", type=Path, default=bf.DEFAULT_DATA_BASE)
    p.add_argument("--split", type=Path, default=None, help="the split toml (default: committed)")
    p.add_argument("--tripwire-unit", action="append", default=None, metavar="UNIT")
    p.add_argument(
        "--skip-recorder-check",
        action="store_true",
        help="off gmk: no unit, timer or journal reads; trip files still block",
    )
    return p


def _write_trip(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{datetime.now(UTC).isoformat()} {line}\n")


def main(
    argv: list[str] | None = None,
    *,
    client_factory: Callable[[float], Any] | None = None,
    systemctl_show: Callable[[str], dict[str, str] | None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
    unit_state: Callable[[str], str | None] | None = None,
    timer_next: Callable[[str], tuple[bool, float | None]] | None = None,
    journal: Callable[..., Any] | None = None,
    lock_held: Callable[[Path], bool | None] | None = None,
) -> int:
    args = _parser().parse_args(argv)
    if not args.throttle_s >= MIN_GAP_S:
        print(f"{_TAG} REFUSED: --throttle-s {args.throttle_s} < {MIN_GAP_S}; nothing asked")
        return EXIT_REFUSED
    try:
        split = hcs.load_crypto_split(args.split)
    except hcs.CryptoSplitError as exc:
        print(f"{_TAG} REFUSED: the split cannot be loaded: {exc}; nothing asked")
        return EXIT_REFUSED
    start, end = args.train_range
    why = ctd.train_range_problem(start, end, split, regime_start=RULE_REGIME_START)
    if why is not None:
        print(f"{_TAG} REFUSED: --train-range {start}..{end}: {why}; nothing asked")
        return EXIT_REFUSED
    train_root = Path(args.data_base) / split.train_root
    paths = ctd.train_paths(train_root)
    from sibyl.research.hunt_crypto import TrainOnlyRefused, assert_train_only

    try:
        assert_train_only([paths.root], [], split, data_base=Path(args.data_base))
    except TrainOnlyRefused as exc:
        print(f"{_TAG} REFUSED: {exc}; nothing asked")
        return EXIT_REFUSED
    # the watch reads these: its own trip file and every peer that must stop a batch job
    args.own_trip_file = paths.trip
    args.peer_trip_file = list(dict.fromkeys([
        bf.DEFAULT_PEER_TRIP_FILE, train_root / bf.TRIP_FILE_NAME]))  # fmt: skip
    show = systemctl_show or cap.systemctl_show
    with ExitStack() as held:
        lock = train_root / bf.BATCH_LOCK_NAME
        try:
            held.enter_context(cap.single_flight(lock))
        except cap.LockHeld:
            print(f"{_TAG} LOCKED: another bulk job holds {lock}; nothing asked")
            return EXIT_LOCKED
        except OSError as exc:
            print(f"{_TAG} BROKEN: cannot take the lock {lock}: {exc}")
            return EXIT_BROKEN
        watch = bf.LiveJobWatch(
            args,
            show=show,
            unit_state=unit_state or bf.read_unit_state,
            timer_next=timer_next or bf.read_timer_next,
            journal=journal or bf.read_journal,
            lock_held=lock_held or bf.read_lock_held,
            wall=wall,
            clock=clock,
            sleep=sleep,
            say=lambda msg: print(f"{_TAG} {msg}", flush=True),
        )
        return _run(args, split=split, paths=paths, start=start, end=end, watch=watch,
                    client_factory=client_factory, sleep=sleep, clock=clock)  # fmt: skip


def _run(
    args: argparse.Namespace,
    *,
    split: hcs.CryptoSplit,
    paths: ctd.TrainPaths,
    start: date,
    end: date,
    watch: Any,
    client_factory: Callable[[float], Any] | None,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> int:
    why = bf._tripwire(args, watch.show)
    if why is not None:
        print(f"{_TAG} TRIPWIRE: {why}; nothing asked")
        return EXIT_TRIPWIRE
    events = ctd.range_events(split.series, start, end)
    completions = cd.CompletionLog(paths.complete)
    unlisted = cd.CompletionLog(paths.unlisted)
    anomaly_log = cd.AnomalyLog(paths.anomalies)
    store = ctd.TrainDeterminationStore(paths.rows, split_sha256=split.sha256)
    logs = (("completion", completions), ("unlisted", unlisted), ("anomaly", anomaly_log),
            ("rows", store))  # fmt: skip
    for name, log in logs:
        try:
            log._records()
        except cd.CorruptLog as exc:
            print(f"{_TAG} BROKEN: the {name} log is damaged before its tail: {exc}")
            return EXIT_BROKEN
        except OSError as exc:
            print(f"{_TAG} BROKEN: cannot read the {name} log {log.path}: {exc}")
            return EXIT_BROKEN
    state = ctd.train_store_state(
        events,
        completions=completions,
        store=store,
        unlisted=unlisted,
        retry_unlisted=args.retry_unlisted,
    )
    if state is None:  # pragma: no cover - the reads above already succeeded
        print(f"{_TAG} BROKEN: the TRAIN store could not be read; asking nothing")
        return EXIT_BROKEN
    ask = cd.to_ask(events, state)
    print(
        f"{_TAG} PLAN range={start}..{end} series={','.join(split.series)} events={len(events)} "
        f"done={len(state.done)} planned_events={len(ask)} max_requests={len(ask) * cd.MAX_PAGES} "
        f"cap={args.cap} split_sha256={split.sha256} root={paths.root} dry_run={args.dry_run}"
    )
    if len(ask) > args.cap:
        print(f"{_TAG} REFUSED: planned_events={len(ask)} > cap={args.cap}; nothing asked")
        return EXIT_REFUSED
    if args.dry_run:
        return EXIT_OK
    if client_factory is not None:
        inner = client_factory(10.0)
    else:
        import httpx

        inner = httpx.Client(timeout=10.0)
    if args.signed:
        try:
            signer = cb.GetSigner.from_env()
        except ValueError as exc:  # names the variable, never its value
            print(f"{_TAG} REFUSED: --signed: {exc}; nothing asked")
            return EXIT_REFUSED
        inner = cb.SignedGetSession(inner, signer, clock=clock, sleep=sleep,
                                    gap_s=args.throttle_s)  # fmt: skip
        try:
            problem = cb.account_problem(inner, before=watch)
        except cb.AuthRefused as exc:
            inner.close()
            _write_trip(paths.trip, AUTH_TRIP_LINE)
            print(f"{_TAG} AUTH: {exc}; wrote {paths.trip}")
            return EXIT_AUTH
        except cb.AccountRateLimited as exc:
            inner.close()
            _write_trip(paths.trip, TRIP_429_LINE)
            print(f"{_TAG} RATE LIMITED at the --signed startup account check: {exc}; "
                  f"wrote {paths.trip}")  # fmt: skip
            return EXIT_RATE_LIMITED
        except cb.PeerUnhealthy as exc:
            inner.close()
            print(f"{_TAG} TRIPWIRE (mid-run): {exc}; stopped")
            return EXIT_TRIPWIRE
        except bf._transport_errors() as exc:
            inner.close()
            print(f"{_TAG} STARTUP-FAILURE: the --signed account check failed: "
                  f"{type(exc).__name__}; nothing else asked")  # fmt: skip
            return EXIT_BREAKER
        if problem is not None:
            inner.close()
            print(f"{_TAG} ACCOUNT-CHECK REFUSED: {problem}; nothing else asked")
            return EXIT_ACCOUNT_CHECK
    try:
        res = cd.capture(
            ask,
            store=store,  # type: ignore[arg-type]
            completions=completions,
            anomaly_log=anomaly_log,
            final=state.final,
            cap=args.cap,
            throttle_s=args.throttle_s,
            max_consecutive_failures=args.max_consecutive_failures,
            client_factory=lambda _timeout: inner,
            sleep=sleep,
            stop_on_auth=args.signed,
            url_for=ctd.train_list_url,
            guard=ctd.guard_train_url,
            health=watch,
            screen=lambda f: ctd.screen_listing(f, start, end),
        )
    except cb.PeerUnhealthy as exc:
        print(f"{_TAG} TRIPWIRE (mid-run): {exc}; stopped, {bf._watch_counts(watch)}")
        return EXIT_TRIPWIRE
    if res.auth_refused:
        _write_trip(paths.trip, AUTH_TRIP_LINE)
        print(f"{_TAG} AUTH: a market GET drew HTTP 401/403; wrote {paths.trip}")
    if res.rate_limited:
        _write_trip(paths.trip, TRIP_429_LINE)
        print(f"{_TAG} RATE LIMITED: wrote {paths.trip} (no recorder reads it); remove it "
              "after review to resume")  # fmt: skip
    # an event the venue listed NO market for is terminal (asked again with --retry-unlisted)
    unlisted_marked = unlisted_failed = 0
    for a in res.event_failures:
        if a.reason == cd.NO_MARKETS:
            if unlisted.mark(a.event, ctd.UNLISTED):
                unlisted_marked += 1
            else:
                unlisted_failed += 1
    for a in res.anomalies:
        print(f"{_TAG} ANOMALY event={a.event} kind={a.kind} reason={a.reason}")
    for a in res.event_failures:
        print(f"{_TAG} EVENT-FAILURE event={a.event} reason={a.reason}")
    s = res.summary
    print(
        f"{_TAG} SUMMARY planned_events={len(ask)} asked={res.events_asked} "
        f"requests={res.requests} event_errors={res.event_errors} recorded={s.n_recorded} "
        f"usable={s.n_usable} final={len(s.terminal_tickers)} store_failed={s.n_failed} "
        f"completed={res.events_completed} completion_failed={res.completion_failed} "
        f"anomalies={len(res.anomalies)} event_failures={len(res.event_failures)} "
        f"rate_limited={res.rate_limited} auth_refused={res.auth_refused} "
        f"breaker={'TRIPPED' if res.breaker_tripped else 'ok'} cap_reached={res.cap_reached} "
        f"unlisted_marked={unlisted_marked} unlisted_failed={unlisted_failed} "
        f"signed={args.signed} {bf._watch_counts(watch)}"
    )
    if res.auth_refused:
        return EXIT_AUTH
    if s.n_failed or res.completion_failed or res.anomaly_log_failed or unlisted_failed:
        return EXIT_BROKEN
    if res.rate_limited:
        return EXIT_RATE_LIMITED
    if res.breaker_tripped:
        return EXIT_BREAKER
    if res.cap_reached:
        return EXIT_CAP
    if res.anomalies:
        return EXIT_ANOMALY
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
