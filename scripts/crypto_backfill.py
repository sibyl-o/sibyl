#!/usr/bin/env python3
"""Backfill settled Kalshi crypto hourly events (KXBTC, KXETH): the full ladder of every event
and the per-minute candles of a band of rungs chosen OUTCOME-BLIND, as parquet files under the
hunt's TRAIN root or its HOLDOUT root (research only: the ADR-032 hunt's data). Logic and the
full contract: ``sibyl.research.crypto_backfill``.

THE SPLIT (e2's plan §9.2; ``--split``, default ``configs/hunt/crypto_split.toml``, parsed by
``sibyl.research.hunt_crypto_split``, the only parser). The script loads it first and REFUSES
(exit 2, nothing asked) when it is missing or broken, when ``--start`` is before its
``train_start``, or when ``--end`` is on or after its ``forward_start`` (the forward family is
not this writer's). Each event goes by its close's ET date: a TRAIN date to the TRAIN root, a
HOLDOUT date to the HOLDOUT root (both the split's relative roots under ``--data-base``, each
with its own ``events.jsonl``), an EXCLUDED holdout day to neither (no GET, not stored, counted
and printed by date only). The stores refuse a mis-routed write themselves. The prior event's
anchor is read from the root its date routes to, else listed (an in-process read, never
logged). This writer and e2's holdout reader are the only two readers/writers of the holdout
root.

NO LEAK. For a holdout event (and an excluded day) stdout, the SUMMARY and its events log carry
only the event ticker or date, the outcome kind and counts: every reason is
``withheld (holdout)`` and a 429 line names no rung. Never a result, an ``expiration_value``,
a settlement field, the anchor, a distance, a candle value or the YES rung.

THE MANIFEST. The HOLDOUT root's ``MANIFEST.jsonl`` (the split's ``holdout_manifest``: one
line per parquet file, path relative to the root, its sha256, event ticker, close; sorted by
path) is a PURE FUNCTION of the root's files: every run (not ``--plan``) regenerates it by
rescanning the root, atomically, at its START (a stale or missing manifest left by an earlier
broken run is repaired before anything reads the store; printed only then) and at its END,
whatever the exit: OK, BROKEN, rate limited, cap, drift, tripwire, legacy, refused by the
startup check, or an unexpected exception. A regeneration that fails is reported (BROKEN) and
never masks the run's own exit: an OK run then exits 1, any other code is kept (a failure at
the start stops the run, exit 1, nothing asked). The end line prints the manifest's sha256
for the window record. An empty-but-existing root gets an empty manifest; a missing root
gets none and no directory is created. ``--rebuild-manifest`` loads the split, regenerates
the manifest under the run lock, prints its sha256 and file count, asks nothing and touches
nothing else (no ``--start``/``--end``).

THE STARTUP CHECK (before any GET, after the lock and the start regeneration). The run
REFUSES (exit 2, nothing asked) when a file under the TRAIN root is dated (its event's close
ET date) on or after the split's ``holdout_start`` (those paths listed), when a file under
the HOLDOUT root is dated outside the holdout range or on an excluded day (counts and dates
only), or when a LEGACY markets file is under the TRAIN root, unless ``--reselect`` (the
remedy) is given. ``--plan`` stays read-only: it prints whether a run would refuse.

THE STAMP. Each event's ``selection_rule``/``rungs_band`` is what the candle set it HOLDS
after the write IS: every rung held -> ``all_rungs``; else the smallest band around the
stored anchor containing the held set, which must EQUAL that band. A narrower run never drops
candles or narrows the stamp (``--all-rungs`` then ``--rungs-band 3`` stays ``all_rungs``); a
hole inside the held band is pulled by the next run.

OUTCOME-BLIND RUNGS. The candle rungs are the ``--rungs-band`` K rungs on each side of the rung
holding the PRIOR event's index value. The prior is the same-series event whose close instant
equals this event's open (read off its own listing; accepted only when the prior's close_time
matches exactly): 1 h back for an hourly event, the PREVIOUS ET day's 16:00 event for the 25 h
17:00 ET event (KXBTC-26OCT2417 -> KXBTC-26OCT2316). The value is the prior YES rung's
``expiration_value`` string verbatim (else another market's, else its YES rung's midpoint);
``anchor_public_ts`` stores that rung's ``settlement_ts`` verbatim, an audit field only (the
hunt's anchor public time is close + ``hunt_crypto.ANCHOR_PUBLIC_LAG_S``). Nothing of the
event's own result is read. An event whose prior is not listed (every event of the daily-only
era, before ~2025-01-15) or closes elsewhere is stored without candles (``no_anchor``).
``--all-rungs`` pulls every rung. Every markets row records the rule (``selection_rule``,
``selection_version`` 2, ``rungs_band``, ``anchor_*``).

LEGACY EVENTS (stored by the earlier outcome-selected rule) are never mixed in: one under the
TRAIN root refuses the run (THE STARTUP CHECK, exit 2); one under the HOLDOUT root is reported
(exit 9) and left untouched; ``--reselect`` drops their candles and re-pulls them under the
new rule (markets claims withdrawn first, candles, then markets; a crash is redone by the
next ``--reselect`` run).

A BAD PRIOR (an ``expiration_value`` that is not a finite decimal, a bad settlement field or
timestamp, no value and no single YES rung) fails THAT event as drift (exit 6 at the end) and
the run goes on; the message names the prior, the ticker and the field, never the value.

CHUNKS. The range is processed in ``--chunk-days`` slices (default 7), newest first with
``--order newest``; each slice logs ``CHUNK <start>..<end> complete=<n>/<m>``, and ``--plan``
prints each slice's counts. A candlesticks request never spans more than 5000 periods (the
venue's 400 on a longer range); a longer window is split.

Public, unauthenticated GETs on an allowlist of exactly four venue paths (the live and the
archive listing, the live and the archive candles), one at a time, at least 0.15 s apart
(default ``--throttle-s`` 3.0: on gmk the public historical path answered 429 after 30 GETs at
5 req/s on 2026-10-27, and the public live-candles endpoint after about 75 GETs at 1 req/s
on 2026-10-28, while 8-10 s gaps drew only rare 429s). Never an order. No timer is installed
by this change.

ONE-WAY YIELD. The backfill YIELDS to the live jobs; they never yield to it. It has its OWN
trip file (``--own-trip-file``, default ``<TRAIN root>/backfill.429-TRIPPED``), which no
order-book recorder reads (``configs/book_recorder_series.toml`` ``peer_trip_files`` lists
only the capture's file; a test pins that). It never writes the capture's trip file (the
2026-10-27 incident: the backfill wrote it and stopped both live recorders).

REFUSES TO RUN (exit 8, asking nothing):
- while its own trip file exists (an earlier backfill run was rate limited);
- while the determination CAPTURE's trip file exists (ALWAYS checked: a capture 429 also
  pauses the backfill), or any other ``--peer-trip-file`` named (added, never replacing it);
- while either order-book recorder is stopped by its tripwire (``ExecMainStatus=3``), or its
  state cannot be read (fail closed), by the capture's own check
  (``scripts/crypto_capture_determinations.py``, reused, not copied).
  ``--skip-recorder-check`` drops this check (a run off gmk, where no recorder unit exists);
  the trip files are still honoured.

429: the same request is retried after the response's Retry-After (delta-seconds or an
HTTP-date), else an exponential backoff (30, 60, 120, 240 s, capped at 600 s); after every
429 the run's gap between GETs doubles (capped at 10 s). ``--max-429-retries`` N counts
RETRIES: the (N+1)-th CONSECUTIVE 429 (default 4 retries: waits 30, 60, 120, 240 s, then
the 5th 429) stops the run, writes the OWN trip file only
(``<iso> HTTP 429 from the venue (crypto backfill)``), exit 7. Any non-429 answer resets
the count. Every GET, 429s included, counts against ``--max-requests``. SINGLE FLIGHT: a
non-blocking ``flock`` on ``<TRAIN root>/backfill.lock`` (ONE lock for both roots: this
script is their only writer, so the TRAIN root's lock serializes the holdout's too, and a
TRAIN-only run never creates the holdout root).

Usage::

    crypto_backfill.py --start 2026-06-01 --end 2026-10-19 --plan
    crypto_backfill.py --start 2026-06-01 --end 2026-10-19 --max-requests 2000
    crypto_backfill.py --start 2026-10-19 --end 2026-10-19 --series KXBTC --all-rungs
    crypto_backfill.py --start 2026-06-01 --end 2026-06-21 --reselect --plan
    crypto_backfill.py --rebuild-manifest

Exit codes::

    0  ran (or --plan, or --rebuild-manifest): every event in range is complete, pending, or
       terminal (unlisted)
    1  BROKEN: the lock, an events log, a parquet write or the manifest regeneration failed
       (at the end: only an otherwise-OK run becomes 1), a log is damaged, or a store refused
       a mis-routed write
    2  REFUSED: a bad argument (throttle below the floor, --max-requests over the ceiling,
       --end before --start, a missing --start/--end, --max-429-retries < 1, the own trip
       file named as a peer's), a missing or broken --split, --start before its train_start
       or --end on or after its forward_start, or THE STARTUP CHECK; nothing asked
    3  the breaker stopped the run (consecutive network/5xx event failures), or a --signed
       run's startup account check met a network error (STARTUP-FAILURE; nothing else asked)
    4  CAP: the request budget stopped the run before every event was done; rerun
    5  LOCKED: another run holds the lock; nothing asked
    6  an event FAILED (HTTP error, schema drift, truncated listing, unkeyed market; not
       stored, asked again next run), a stored event's partition is ANOMALOUS (stored once,
       logged once), or a stored event holds candles of another --period (left untouched;
       pass --replace-period to swap them)
    7  RATE LIMITED: a 429 after --max-429-retries retries (or a Retry-After over 600 s), or
       at once on a --signed run's startup account read; the run stopped and wrote
       --own-trip-file (never the capture's trip file)
    8  TRIPWIRE: --own-trip-file or a --peer-trip-file exists, or a recorder is tripped (or
       unreadable); nothing asked. MID-RUN (the live-job watch): the same, or the capture's
       or a recorder's journal shows its own 429 (or is unreadable), or a yield to the
       capture ran over MAX_YIELD_S; the run stopped at once and wrote NO trip file
    9  LEGACY: the run was otherwise clean, but stored HOLDOUT events selected by the old
       outcome-selected rule were left untouched (nothing asked for them); rerun with
       --reselect (a TRAIN-root legacy file refuses the run instead, exit 2). Exits 1, 7,
       3, 4 and 6 take precedence, in that order.
   10  AUTH: a --signed run's key was refused (HTTP 401 or 403, at startup or mid-run); the
       run stopped at once and wrote --own-trip-file. The key is never printed.

SIGNED READ-ONLY RUNS (``--signed``; dro 2026-10-29, "Yes, read-only at 4 req/s"). Every GET
is signed with the account's key from the existing env (``KALSHI_KEY_ID``,
``KALSHI_PRIVATE_KEY``) by ``cb.GetSigner``, which signs GET only; ``cb.SignedGetSession``
admits the market-data allowlist and two account reads, nothing else. At startup the run
reads ``/account/limits`` and ``/account/endpoint_costs`` and REFUSES (exit 2) unless the read
budget is at least ``cb.SIGNED_MIN_READ_TOKENS`` tokens a second and every market-data GET is
at the default cost. The gap defaults to ``cb.SIGNED_DEFAULT_GAP_S`` (1 GET a second; it was
4 until the 10-29 incident) and may not be shorter than ``cb.SIGNED_THROTTLE_S`` (4 a
second); 429s back off as unsigned runs do, into the run's own trip file. Neither the key nor
its ID is printed, logged or put in an error.

THE LIVE-JOB WATCH (tau, after 10-29: a 4 GET/s signed run overlapped the unsigned capture's
hourly run, which drew a 429 on its 2nd GET; the trip file then stopped both recorders). Every
GET, the signed account reads included, waits on ``LiveJobWatch``:
- YIELD: while ``sibyl-crypto-determinations.service`` is anything but inactive/failed, its
  single-flight lock is held (a hand-run capture too; read from /proc/locks, never taken; on a
  filesystem whose /proc/locks identity differs from stat's, e.g. btrfs or overlay, this check
  fails OPEN: gmk's data is on nvme, 103:06), or
  its timer fires within ``CAPTURE_LEAD_S``, no GET is sent; once idle, ``CAPTURE_SETTLE_S`` more.
  An unreadable state or timer counts as busy; a yield over ``MAX_YIELD_S`` stops (exit 8).
- HEALTH, before the first GET, every ``HEALTH_EVERY`` GETs and after each yield: the startup
  tripwire again (trip files, recorder tripwire stops), and the capture's and both recorders'
  user journals since the run started, for their OWN 429 (the capture's ``EVENT-FAILURE ...
  reason=HTTP 429`` line; a recorder's ``bk.peer_stop`` line). A hit or an unreadable journal
  stops the run (exit 8) and it never proceeds.
``--skip-recorder-check`` (off gmk: no systemd, no journal) keeps only the trip-file re-reads.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

from sibyl.research import crypto_backfill as cb
from sibyl.research import crypto_train_determinations as ctd
from sibyl.research import hunt_crypto_split as hcs
from sibyl.research.weather_v4 import book_registry as bk

_CAPTURE_PATH = Path(__file__).resolve().parent / "crypto_capture_determinations.py"


def _load_capture() -> ModuleType:
    """The determination capture's script, by path (``scripts/`` is not a package)."""
    name = "crypto_capture_determinations"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _CAPTURE_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - packaging accident
        raise ImportError(f"cannot load {_CAPTURE_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


cap = _load_capture()

#: gmk's repo: the split's relative roots are joined to it (``--data-base``).
DEFAULT_DATA_BASE = Path("/home/sibyl/sibyl")
#: The BATCH lock under the TRAIN root: the backfill's single-flight lock, which the TRAIN
#: determination capture (scripts/crypto_train_determinations.py) takes too, so only one bulk
#: Kalshi job runs at a time (tau 2026-10-29).
BATCH_LOCK_NAME = "backfill.lock"
#: The TRAIN root under the default data base (a test pins it to the committed split's).
DEFAULT_TRAIN_ROOT = DEFAULT_DATA_BASE / "data" / "crypto_backfill"
#: The backfill's OWN trip file, under the TRAIN root (no recorder reads it).
TRIP_FILE_NAME = "backfill.429-TRIPPED"
DEFAULT_OWN_TRIP_FILE = DEFAULT_TRAIN_ROOT / TRIP_FILE_NAME
#: The trip file the backfill YIELDS to and never writes: the determination capture's.
DEFAULT_PEER_TRIP_FILE: Path = cap.DEFAULT_TRIP_FILE
TRIP_LINE = "HTTP 429 from the venue (crypto backfill)"
DEFAULT_MARGIN_MIN = int(cb.DEFAULT_MARGIN.total_seconds() // 60)

EXIT_OK = 0
EXIT_BROKEN = 1
EXIT_REFUSED = 2
EXIT_BREAKER = 3
EXIT_CAP = 4
EXIT_LOCKED = 5
EXIT_FAILED = 6
EXIT_RATE_LIMITED = 7
EXIT_TRIPWIRE = 8
EXIT_LEGACY = 9
EXIT_AUTH = 10

_TAG = "crypto-backfill"


def _date(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {text!r}") from exc


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="crypto_backfill.py", description=(__doc__ or "").split("\n\n")[0]
    )
    p.add_argument(
        "--start",
        type=_date,
        default=None,
        help="first ET civil date (YYYY-MM-DD); required unless --rebuild-manifest",
    )
    p.add_argument(
        "--end",
        type=_date,
        default=None,
        help="last ET civil date, inclusive; required unless --rebuild-manifest",
    )
    p.add_argument(
        "--series",
        action="append",
        choices=cb.SERIES,
        default=None,
        help="a series to backfill (repeatable; default both)",
    )
    p.add_argument(
        "--order",
        choices=("newest", "oldest"),
        default="newest",
        help="event order (default newest: a capped run holds the newest data)",
    )
    rung = p.add_mutually_exclusive_group()
    rung.add_argument(
        "--rungs-band",
        type=int,
        default=cb.DEFAULT_RUNGS_BAND,
        metavar="K",
        help=f"pull candles for the rung holding the PRIOR event's value and the K rungs on "
        f"each side of it (default {cb.DEFAULT_RUNGS_BAND}: up to "
        f"{2 * cb.DEFAULT_RUNGS_BAND + 1} rungs); never reads the event's own outcome",
    )
    rung.add_argument("--all-rungs", action="store_true", help="pull candles for every rung")
    p.add_argument(
        "--reselect",
        action="store_true",
        help="re-pull the candles of events stored under the old outcome-selected rule "
        "under the new rule (default: report them, exit 9, leave them untouched)",
    )
    p.add_argument(
        "--chunk-days",
        type=int,
        default=cb.DEFAULT_CHUNK_DAYS,
        metavar="D",
        help=f"process the range in D-day chunks, in --order (default {cb.DEFAULT_CHUNK_DAYS})",
    )
    p.add_argument(
        "--period",
        type=int,
        choices=cb.PERIODS,
        default=cb.DEFAULT_PERIOD,
        help="candle period in minutes (default 1)",
    )
    p.add_argument(
        "--replace-period",
        action="store_true",
        help="for an event stored at another --period, drop those candles and pull this "
        "period (default: refuse the event, keep its candles)",
    )
    p.add_argument(
        "--max-requests",
        type=int,
        default=cb.DEFAULT_MAX_REQUESTS,
        help=f"hard per-run GET budget (ceiling {cb.MAX_REQUESTS_CEILING})",
    )
    p.add_argument(
        "--throttle-s",
        type=float,
        default=None,
        help=f"seconds between GETs (default {cb.DEFAULT_THROTTLE_S}, or {cb.SIGNED_DEFAULT_GAP_S} "
        f"with --signed; floor {cb.MIN_THROTTLE_S}, {cb.SIGNED_THROTTLE_S} with --signed; "
        f"doubled after each 429, up to {cb.MAX_GAP_S:g})",
    )
    p.add_argument(
        "--signed",
        action="store_true",
        help="sign every GET with the account's key from the env (read-only market data at "
        "4 GETs a second; see SIGNED READ-ONLY RUNS)",
    )
    p.add_argument(
        "--max-429-retries",
        type=int,
        default=cb.DEFAULT_MAX_429_RETRIES,
        metavar="N",
        help=f"retry a 429 up to N times in a row, then stop (default "
        f"{cb.DEFAULT_MAX_429_RETRIES}; each wait is Retry-After, else {cb.BACKOFF_BASE_S:g} s "
        f"doubling, cap {cb.MAX_BACKOFF_S:g} s); a non-429 answer resets the count",
    )
    p.add_argument(
        "--margin-min",
        type=int,
        default=DEFAULT_MARGIN_MIN,
        help="only events closed at least this many minutes ago",
    )
    p.add_argument(
        "--max-consecutive-failures", type=int, default=cb.DEFAULT_MAX_CONSECUTIVE_FAILURES
    )
    p.add_argument(
        "--retry-unlisted",
        action="store_true",
        help="ask again events an earlier run found in neither listing",
    )
    p.add_argument("--plan", action="store_true", help="print the plan; make ZERO requests")
    p.add_argument(
        "--rebuild-manifest",
        action="store_true",
        help="load the split, regenerate the HOLDOUT root's manifest from the files there, "
        "print its sha256 and file count; make ZERO requests and touch nothing else "
        "(--start/--end not needed)",
    )
    p.add_argument(
        "--split",
        type=Path,
        default=hcs.DEFAULT_SPLIT_PATH,
        metavar="PATH",
        help="the hunt's TRAIN/HOLDOUT split (default configs/hunt/crypto_split.toml); a "
        "missing or broken file refuses the run",
    )
    p.add_argument(
        "--data-base",
        type=Path,
        default=DEFAULT_DATA_BASE,
        metavar="DIR",
        help=f"the directory the split's relative TRAIN and HOLDOUT roots are under (default "
        f"{DEFAULT_DATA_BASE})",
    )
    p.add_argument(
        "--own-trip-file",
        type=Path,
        default=None,
        help=f"the backfill's OWN 429 trip file: written on exit 7, blocks every later run "
        f"until removed; no recorder reads it (default <TRAIN root>/{TRIP_FILE_NAME})",
    )
    p.add_argument(
        "--peer-trip-file",
        type=Path,
        action="append",
        default=None,
        metavar="PATH",
        help=f"another trip file whose presence blocks this run; never written (repeatable). "
        f"The capture's {DEFAULT_PEER_TRIP_FILE} is ALWAYS checked as well",
    )
    p.add_argument(
        "--tripwire-unit",
        action="append",
        default=None,
        metavar="UNIT",
        help="a recorder unit whose tripwire stop blocks this run (repeatable)",
    )
    p.add_argument(
        "--no-cutoff-routing",
        action="store_true",
        help="list every event live first (as before); default: read GET /historical/cutoff "
        "per chunk and list an archived event archive first (an empty answer still asks the "
        "other; sibyl.research.crypto_backfill, ROUTING BY THE CUTOFF)",
    )
    p.add_argument(
        "--no-live-batch",
        action="store_true",
        help="pull every candle per market; default: a live-listed event's band rungs in one "
        "batch GET (byte-identical rows; whatever the batch omits is pulled per market)",
    )
    p.add_argument(
        "--skip-recorder-check",
        action="store_true",
        help="skip the recorder-unit check and the live-job watch's unit, timer and journal "
        "reads (off gmk); the trip files still block, at startup and mid-run",
    )
    return p


def main(
    argv: list[str] | None = None,
    *,
    now: datetime | None = None,
    client_factory: Callable[[], Any] | None = None,
    systemctl_show: Callable[[str], dict[str, str] | None] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    unit_state: Callable[[str], str | None] | None = None,
    timer_next: Callable[[str], tuple[bool, float | None]] | None = None,
    journal: Callable[[str, str | None, int], JournalRead | None] | None = None,
    lock_held: Callable[[Path], bool | None] | None = None,
    wall: Callable[[], float] = time.time,
) -> int:
    args = _parser().parse_args(argv)
    if args.throttle_s is None:
        args.throttle_s = _default_throttle(signed=args.signed)
    show = systemctl_show or cap.systemctl_show

    def watch_factory(say: Callable[[str], None]) -> LiveJobWatch:
        # the readers resolve HERE, at call time, so a test's module-level stand-ins apply
        return LiveJobWatch(
            args,
            show=show,
            unit_state=unit_state or read_unit_state,
            timer_next=timer_next or read_timer_next,
            journal=journal or read_journal,
            lock_held=lock_held or read_lock_held,
            wall=wall,
            clock=clock,
            sleep=sleep,
            say=say,
        )

    try:
        split = hcs.load_crypto_split(args.split)
    except hcs.CryptoSplitError as exc:
        print(f"{_TAG} REFUSED: the split cannot be loaded: {exc}; nothing asked")
        return EXIT_REFUSED
    router = cb.open_router(split, args.data_base)
    if args.rebuild_manifest:
        return _rebuild_manifest(args, router)
    if args.own_trip_file is None:
        args.own_trip_file = router.train.root / TRIP_FILE_NAME
    # ADDITIVE, never a replacement: the backfill yields to the capture's trip file whatever
    # else is named, so an extra --peer-trip-file cannot drop that one-way yield. The other
    # bulk job's (the TRAIN determination capture's) 429 file stops it too: one IP.
    train_trip = ctd.train_paths(router.train.root).trip
    peers = [DEFAULT_PEER_TRIP_FILE, train_trip, *(args.peer_trip_file or [])]
    args.peer_trip_file = list(dict.fromkeys(peers))
    why = _refusal(args, split)
    if why is not None:
        print(f"{_TAG} REFUSED: {why}; nothing asked")
        return EXIT_REFUSED
    with ExitStack() as held:
        lock = router.train.root / BATCH_LOCK_NAME  # one lock for both roots
        try:
            held.enter_context(cap.single_flight(lock))
        except cap.LockHeld:
            print(f"{_TAG} LOCKED: another run holds {lock}; nothing asked")
            return EXIT_LOCKED
        except OSError as exc:
            print(f"{_TAG} BROKEN: cannot take the lock {lock}: {exc}")
            return EXIT_BROKEN

        def body() -> int:
            why = _startup_refusal(router, args)
            if why is not None and not args.plan:
                print(f"{_TAG} REFUSED: {why}; nothing asked")
                return EXIT_REFUSED
            if args.plan:  # the plan is read-only: it says what a run would do
                verdict = "ok" if why is None else f"a run would refuse (exit 2): {why}"
                print(f"{_TAG} PLAN startup-check: {verdict}")
            return _run(
                args,
                router=router,
                now=now or datetime.now(UTC),
                client_factory=client_factory,
                show=show,
                clock=clock,
                sleep=sleep,
                watch_factory=watch_factory,
            )

        if args.plan:  # read-only: no manifest is written
            return body()
        # THE MANIFEST is a pure function of the holdout root: regenerated at the START (a
        # stale one from an earlier broken run is repaired before anything reads the store)
        # and at the END of every run, whatever its exit (the original exit code is kept
        # unless it was OK; an exception still propagates).
        if not _regenerate_manifest(router, when="start"):
            return EXIT_BROKEN
        try:
            code = body()
        except BaseException:
            _regenerate_manifest(router, when="end")
            raise
        if not _regenerate_manifest(router, when="end") and code == EXIT_OK:
            return EXIT_BROKEN
        return code


def _regenerate_manifest(router: cb.Router, *, when: str) -> bool:
    """Regenerate the holdout manifest (:func:`sibyl.research.crypto_backfill.
    regenerate_manifest`); print it (at the end always, at the start only when it was stale
    or missing). Never raises: False when it failed (reported; the exception's message only for
    the expected I/O and manifest errors, which carry paths and line numbers, not values)."""
    if router.holdout is None:
        return True
    try:
        got = cb.regenerate_manifest(router.holdout)
    except (OSError, ValueError, hcs.CryptoSplitError) as exc:
        print(f"{_TAG} BROKEN: the holdout manifest was not regenerated ({when}): {exc}")
        return False
    except Exception as exc:  # noqa: BLE001 — never masks the run's own exit
        print(f"{_TAG} BROKEN: the holdout manifest was not regenerated ({when}): "
              f"{type(exc).__name__} (message withheld)")  # fmt: skip
        return False
    if got is None:  # no holdout root: no manifest, and no directory created
        return True
    if when == "end" or got.changed:
        note = "" if when == "end" else " (regenerated at start: the manifest was stale or missing)"
        print(f"{_TAG} MANIFEST {got.path} files={got.files} sha256={got.sha256}{note}")
    return True


def _rebuild_manifest(args: argparse.Namespace, router: cb.Router) -> int:
    """``--rebuild-manifest``: regenerate the manifest under the run lock, print it, ask
    nothing. A missing holdout root has no manifest: nothing is created (not even the lock)."""
    assert router.holdout is not None  # a split router always has one
    if not router.holdout.root.is_dir():
        print(f"{_TAG} REBUILD-MANIFEST: no holdout root {router.holdout.root}; no manifest "
              f"(nothing asked, nothing written)")  # fmt: skip
        return EXIT_OK
    with ExitStack() as held:
        lock = router.train.root / BATCH_LOCK_NAME
        try:
            held.enter_context(cap.single_flight(lock))
        except cap.LockHeld:
            print(f"{_TAG} LOCKED: another run holds {lock}; nothing rebuilt")
            return EXIT_LOCKED
        except OSError as exc:
            print(f"{_TAG} BROKEN: cannot take the lock {lock}: {exc}")
            return EXIT_BROKEN
        try:
            got = cb.regenerate_manifest(router.holdout)
        except (OSError, ValueError, hcs.CryptoSplitError) as exc:
            print(f"{_TAG} BROKEN: the holdout manifest was not rebuilt: {exc}")
            return EXIT_BROKEN
        if got is None:  # removed while the lock was taken
            print(f"{_TAG} REBUILD-MANIFEST: no holdout root {router.holdout.root}; no manifest")
            return EXIT_OK
        print(f"{_TAG} MANIFEST {got.path} files={got.files} sha256={got.sha256} (rebuilt; "
              f"{'rewritten' if got.changed else 'unchanged'}; nothing asked)")  # fmt: skip
        return EXIT_OK


#: At most this many TRAIN-root paths are listed in a startup refusal (the count is exact).
_MAX_LISTED = 20


def _startup_refusal(router: cb.Router, args: argparse.Namespace) -> str | None:
    """THE STARTUP CHECK (before any GET): why this run must refuse, or None. TRAIN-root
    paths are listed; HOLDOUT-root findings are counts and dates only."""
    found = cb.startup_check(router)
    split = router.split
    why: list[str] = []
    if found.train_forward and split is not None:
        shown = ", ".join(str(p) for p in found.train_forward[:_MAX_LISTED])
        more = len(found.train_forward) - _MAX_LISTED
        why.append(
            f"{len(found.train_forward)} files under the TRAIN root are dated on or after the "
            f"split's holdout_start {split.holdout_start}: {shown}"
            + (f" (and {more} more)" if more > 0 else "")
        )
    if found.holdout_outside and split is not None:
        n = sum(c for _, c in found.holdout_outside)
        dates = ", ".join(f"{d}={c}" for d, c in found.holdout_outside)
        why.append(
            f"{n} files under the HOLDOUT root are dated outside {split.holdout_start}.."
            f"{split.holdout_end} or on an excluded day (date=files: {dates})"
        )
    if found.train_legacy and not args.reselect:
        why.append(
            f"{found.train_legacy} markets files under the TRAIN root are LEGACY (selected by "
            f"the old outcome-selected rule); pass --reselect to re-pull them"
        )
    return "; ".join(why) or None


def _refusal(args: argparse.Namespace, split: hcs.CryptoSplit) -> str | None:
    if args.start is None or args.end is None:
        return "--start and --end are required (unless --rebuild-manifest)"
    if args.start < split.train_start:
        return (f"--start {args.start} is before the split's train_start {split.train_start} "
                f"(no root holds it)")  # fmt: skip
    if args.end >= split.forward_start:
        return (f"--end {args.end} is on or after the split's forward_start "
                f"{split.forward_start} (the boundary: dates from it on belong to the forward "
                f"family, never to this backfill)")  # fmt: skip
    if args.throttle_s < cb.MIN_THROTTLE_S:
        return f"--throttle-s {args.throttle_s} < {cb.MIN_THROTTLE_S}"
    if args.signed and args.throttle_s < cb.SIGNED_THROTTLE_S:
        return (f"--throttle-s {args.throttle_s} < {cb.SIGNED_THROTTLE_S}: a --signed run asks "
                f"at most 4 GETs a second")  # fmt: skip
    if not 1 <= args.max_requests <= cb.MAX_REQUESTS_CEILING:
        return f"--max-requests {args.max_requests} is outside 1..{cb.MAX_REQUESTS_CEILING}"
    if args.end < args.start:
        return f"--end {args.end} is before --start {args.start}"
    if args.rungs_band < 0:
        return "--rungs-band must be >= 0"
    if args.chunk_days < 1:
        return "--chunk-days must be >= 1"
    if args.margin_min < 0 or args.max_consecutive_failures < 1:
        return "--margin-min must be >= 0 and --max-consecutive-failures >= 1"
    if args.max_429_retries < 1:
        return "--max-429-retries must be >= 1"
    own = args.own_trip_file.resolve()  # resolve: a symlinked alias is the same file
    if any(own == peer.resolve() for peer in args.peer_trip_file):
        return (
            f"--own-trip-file {args.own_trip_file} is a --peer-trip-file "
            "(the backfill never writes a peer's trip file)"
        )
    return None


def _hmm(seconds: float) -> str:
    """``h:mm``, rounded up to the minute."""
    minutes = -(-int(round(seconds)) // 60)
    return f"{minutes // 60}:{minutes % 60:02d}"


#: The signed run's account reads, as answered (tau's #2749 review: the first signed run's
#: real /account/endpoint_costs body becomes a fixture). Tier and cost metadata only.
ACCOUNT_CAPTURE_NAME = "signed_account_check.json"


def _capture_account(root: Path, bodies: dict[str, Any]) -> None:
    """Write the account reads' 200 bodies to ``root``/:data:`ACCOUNT_CAPTURE_NAME`
    (best-effort: a failed write never stops the run)."""
    import json

    try:
        root.mkdir(parents=True, exist_ok=True)
        doc = {"captured_at": datetime.now(UTC).isoformat(), "bodies": bodies}
        (root / ACCOUNT_CAPTURE_NAME).write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")
    except OSError:
        print(f"{_TAG} note: could not write {root / ACCOUNT_CAPTURE_NAME}")


def _default_throttle(*, signed: bool) -> float:
    """The gap when --throttle-s is not given: 3 s public, 1 s signed (the 0.25 s signed floor
    only by an explicit --throttle-s)."""
    return cb.SIGNED_DEFAULT_GAP_S if signed else cb.DEFAULT_THROTTLE_S


def _transport_errors() -> tuple[type[BaseException], ...]:
    """What a network failure raises: OSError (ConnectionError, socket errors) and httpx's
    TransportError (its timeouts included). Anything else is a code bug and crashes with its
    traceback, never a retried "network error" (tau, #2752)."""
    import httpx

    return (OSError, httpx.TransportError)


def _watch_counts(watch: LiveJobWatch) -> str:
    return (f"health_checks={watch.checks} yields={watch.yields} "
            f"yield_s={watch.yield_s:.0f}")  # fmt: skip


def _peer_stop(exc: cb.PeerUnhealthy, watch: LiveJobWatch, client: Any = None) -> int:
    """A live job the backfill yields to is unhealthy: stop at once (exit 8), never proceed.
    The backfill's own trip file is NOT written: nothing of its own drew a 429."""
    sent = f"requests={client.requests} " if client is not None else ""
    print(f"{_TAG} TRIPWIRE (mid-run): {exc}; stopped, {sent}{_watch_counts(watch)}")
    return EXIT_TRIPWIRE


def _auth_stop(args: argparse.Namespace, exc: cb.AuthRefused) -> int:
    """A --signed run's key was refused: write the own trip file, stop (exit 10)."""
    own = args.own_trip_file
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text(f"{datetime.now(UTC).isoformat()} AUTH REFUSED (HTTP 401/403)\n")
    print(f"{_TAG} AUTH: {exc}; wrote {own}; remove it after review to resume")
    return EXIT_AUTH


def _tripwire(args: argparse.Namespace, show: Callable[[str], dict[str, str] | None]) -> str | None:
    """Why this run must not ask the venue, or None (the recorder check is the capture's)."""
    if args.own_trip_file.exists():
        return f"{args.own_trip_file} exists (a 429 stopped an earlier backfill run)"
    for peer in args.peer_trip_file:
        if peer.exists():
            return f"{peer} exists (a peer job was rate limited)"
    if args.skip_recorder_check:
        return None
    for unit in args.tripwire_unit or cap.DEFAULT_TRIPWIRE_UNITS:
        tripped = cap.recorder_tripped(show(unit))
        if tripped is None:
            return f"cannot read {unit}'s state (fail closed)"
        if tripped:
            return (
                f"{unit} is stopped by its tripwire (ExecMainStatus={cap.RECORDER_TRIPPED_STATUS})"
            )
    return None


# ── the live-job watch: the backfill YIELDS (tau, after the 10-29 incident) ─────────────────

#: The capture the backfill yields to. While its unit is starting or running, or its timer
#: fires within :data:`CAPTURE_LEAD_S`, no GET is sent; once idle, :data:`CAPTURE_SETTLE_S`
#: more. On 10-29 its hourly run drew a 429 on its 2nd GET inside a 4 GET/s signed run.
CAPTURE_UNIT = "sibyl-crypto-determinations.service"
CAPTURE_TIMER = "sibyl-crypto-determinations.timer"
CAPTURE_LEAD_S = 60.0
CAPTURE_SETTLE_S = 60.0
YIELD_POLL_S = 5.0
#: A yield longer than this stops the run (exit 8): a capture stuck running, or a state that
#: stays unreadable, never becomes an unbounded wait.
MAX_YIELD_S = 1800.0
#: The mid-run health check (trip files, recorder tripwires, journals) runs before the first
#: GET, every this many GETs after it, and right after every yield.
HEALTH_EVERY = 25
#: Unit states that are idle; anything else (activating, active, deactivating, reloading, an
#: unknown state) is busy.
_IDLE_STATES = frozenset({"inactive", "failed"})
#: The capture's OWN 429 lines, anchored at the message start, so a 429 quoted inside another
#: line never matches: a market GET's (``EVENT-FAILURE event=<e> reason=HTTP 429``) and a
#: signed run's startup account read's (``cap.STARTUP_429_LINE``; tau, #2752).
_CAPTURE_429 = re.compile(
    rf"{re.escape(cap._TAG)} (?:EVENT-FAILURE event=\S+ reason=HTTP 429$"
    rf"|{re.escape(cap.STARTUP_429_LINE)}: )"
)
#: A journal read never blocks a run for long.
JOURNAL_TIMEOUT_S = 20

#: ``(entries, cursor)``: ``[(µs timestamp, message)]`` after the cursor, and the next cursor.
JournalRead = tuple[list[tuple[int, str]], str | None]


def read_unit_state(unit: str) -> str | None:
    """A user unit's ActiveState, or None when it cannot be read."""
    props = cap.systemctl_show(unit)
    return None if props is None else props.get("ActiveState") or None


def lock_ident(st: os.stat_result) -> str:
    """A file's identity as ``/proc/locks`` prints it: ``<MAJ>:<MIN>:<inode>``, major and minor
    in hex as ``%02x`` (gmk: ``103:06:35673761`` for the capture's lock, 2026-10-29)."""
    return f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"


def locks_hold(text: str, ident: str) -> bool:
    """Whether ``/proc/locks`` text shows a lock HELD on the file ``ident``
    (:func:`lock_ident`). A holder's line reads ``1: FLOCK  ADVISORY  WRITE <pid> <ident> 0
    EOF``, its ident the SIXTH field; a blocked waiter's line (``1: -> FLOCK ...``) holds
    nothing and has its pid there instead, so it never matches."""
    want = ident.lower()
    for line in text.splitlines():
        f = line.split()
        if len(f) >= 6 and f[5].lower() == want:
            return True
    return False


def read_lock_held(path: Path) -> bool | None:
    """Whether some process holds the capture's single-flight lock (a timer run OR a hand-run
    recovery capture; tau, #2752), read from ``/proc/locks``: NEVER by taking the lock, which
    would make a capture starting that instant exit LOCKED. False when the file is absent;
    None when unreadable."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        text = Path("/proc/locks").read_text()
    except OSError:
        return None
    return locks_hold(text, lock_ident(st))


def read_timer_next(timer: str) -> tuple[bool, float | None]:
    """``(readable, next elapse as epoch seconds or None when not scheduled)``, from
    ``systemctl --user list-timers --output=json`` (``next`` is in µs)."""
    try:
        res = subprocess.run(
            ["systemctl", "--user", "list-timers", "--all", "--output=json", timer],
            capture_output=True, text=True, timeout=10, check=False,
        )  # fmt: skip
        if res.returncode != 0:
            return False, None
        rows = json.loads(res.stdout)
        row = next(r for r in rows if r.get("unit") == timer)
        nxt = row.get("next")
    except (OSError, subprocess.SubprocessError, ValueError, StopIteration, AttributeError):
        return False, None
    if nxt in (None, 0):
        return True, None
    if type(nxt) is not int or nxt < 0:
        return False, None
    return True, nxt / 1_000_000


def read_journal(unit: str, cursor: str | None, since_s: int) -> JournalRead | None:
    """A user unit's journal entries after ``cursor`` (on the first read, since ``since_s``),
    and the cursor to resume from; None when unreadable."""
    where = ["--after-cursor", cursor] if cursor else ["--since", f"@{since_s}"]
    try:
        res = subprocess.run(
            ["journalctl", "--user", "-u", unit, *where, "-o", "json", "--no-pager", "-q"],
            capture_output=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, timeout=JOURNAL_TIMEOUT_S, check=False,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    entries: list[tuple[int, str]] = []
    last = cursor
    try:
        for line in res.stdout.splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            msg = rec.get("MESSAGE")
            if isinstance(msg, list):  # journald's byte-array form for a non-UTF-8 message
                msg = bytes(msg).decode("utf-8", errors="replace")
            entries.append((int(rec["__REALTIME_TIMESTAMP"]), str(msg)))
            last = str(rec["__CURSOR"])
    except (ValueError, KeyError, TypeError):
        return None
    return entries, last


def journal_429(unit: str, message: str) -> str | None:
    """Why ``message`` from ``unit`` stops the backfill, else None: the capture's own 429 line,
    or a recorder's own venue stop (``bk.peer_stop``: its own 401/403/429 or WS 9/27, the
    recorders' single-sourced format). A recorder's REST suspension is a 5xx or a book error,
    never a 429, and does not stop it."""
    if unit == CAPTURE_UNIT:
        return "its own HTTP 429" if _CAPTURE_429.match(message) else None
    why = bk.peer_stop(message)
    return None if why is None else f"its own stop ({why})"


class LiveJobWatch:
    """``BackfillClient``'s ``health`` hook: called before EVERY GET. It YIELDS while the
    capture is busy (:data:`CAPTURE_UNIT`), and before the first GET, every
    :data:`HEALTH_EVERY` GETs and after each yield it re-runs the startup tripwire (trip files,
    recorder tripwire stops) and reads the capture's and the recorders' journals since the run
    started for their OWN 429. Any of those, or an unreadable state, timer or journal, raises
    ``cb.PeerUnhealthy``: the run stops (exit 8) and never proceeds. With
    ``--skip-recorder-check`` (off gmk: no systemd, no journal) only the trip files are
    re-read."""

    def __init__(
        self,
        args: argparse.Namespace,
        *,
        show: Callable[[str], dict[str, str] | None],
        unit_state: Callable[[str], str | None],
        timer_next: Callable[[str], tuple[bool, float | None]],
        journal: Callable[[str, str | None, int], JournalRead | None],
        lock_held: Callable[[Path], bool | None],
        wall: Callable[[], float],
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        say: Callable[[str], None],
    ) -> None:
        self.args, self.show, self.unit_state = args, show, unit_state
        self.timer_next, self.journal, self.lock_held = timer_next, journal, lock_held
        self.wall, self.clock, self.sleep, self.say = wall, clock, sleep, say
        self.start_s = int(wall())
        self.cursor: dict[str, str | None] = {}
        self.gets = 0
        self.checks = 0
        self.yields = 0
        self.yield_s = 0.0

    @property
    def systemd(self) -> bool:
        return not self.args.skip_recorder_check

    def __call__(self) -> None:
        yielded = self.systemd and self._yield_to_capture()
        if yielded or self.gets % HEALTH_EVERY == 0:
            self.check()
        self.gets += 1

    def capture_busy(self) -> str | None:
        """Why the capture counts as busy now, or None when it is idle and not about to run."""
        state = self.unit_state(CAPTURE_UNIT)
        if state is None:
            return f"{CAPTURE_UNIT}'s state is unreadable"
        if state not in _IDLE_STATES:
            return f"{CAPTURE_UNIT} is {state}"
        held = self.lock_held(cap.DEFAULT_LOCK_PATH)
        if held is None:
            return f"{cap.DEFAULT_LOCK_PATH}'s holder is unreadable"
        if held:
            return f"{cap.DEFAULT_LOCK_PATH} is held (a capture is running)"
        readable, nxt = self.timer_next(CAPTURE_TIMER)
        if not readable:
            return f"{CAPTURE_TIMER} is unreadable"
        if nxt is not None and nxt - self.wall() <= CAPTURE_LEAD_S:
            return f"{CAPTURE_TIMER} fires in {max(nxt - self.wall(), 0):.0f} s"
        return None

    def _yield_to_capture(self) -> bool:
        why = self.capture_busy()
        if why is None:
            return False
        t0 = self.clock()
        self.yields += 1
        self.say(f"YIELD: {why}; no GET until it is idle + {CAPTURE_SETTLE_S:g} s")
        while why is not None:
            while why is not None:
                if self.clock() - t0 > MAX_YIELD_S:
                    raise cb.PeerUnhealthy(f"yielded over {MAX_YIELD_S:g} s and {why}")
                self.sleep(YIELD_POLL_S)
                why = self.capture_busy()
            self.sleep(CAPTURE_SETTLE_S)
            why = self.capture_busy()
        waited = self.clock() - t0
        self.yield_s += waited
        self.say(f"YIELD over after {waited:.0f} s")
        return True

    def check(self) -> None:
        """The trip files, the recorders' tripwire stops, and the journals; raises
        ``cb.PeerUnhealthy`` on any trouble or anything unreadable."""
        self.checks += 1
        why = _tripwire(self.args, self.show)
        if why is not None:
            raise cb.PeerUnhealthy(why)
        if not self.systemd:
            return
        for unit in (CAPTURE_UNIT, *(self.args.tripwire_unit or cap.DEFAULT_TRIPWIRE_UNITS)):
            got = self.journal(unit, self.cursor.get(unit), self.start_s)
            if got is None:
                raise cb.PeerUnhealthy(f"cannot read {unit}'s journal (fail closed)")
            entries, self.cursor[unit] = got
            for _ts, msg in entries:
                hit = journal_429(unit, msg)
                if hit is not None:
                    raise cb.PeerUnhealthy(f"{unit} logged {hit}: {msg[:160]}")


def _run(
    args: argparse.Namespace,
    *,
    router: cb.Router,
    now: datetime,
    client_factory: Callable[[], Any] | None,
    show: Callable[[str], dict[str, str] | None],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    watch_factory: Callable[[Callable[[str], None]], LiveJobWatch],
) -> int:
    band: int | None = None if args.all_rungs else args.rungs_band
    series = tuple(dict.fromkeys(args.series or cb.SERIES))
    chunks = cb.chunks_in_range(
        series,
        start=args.start,
        end=args.end,
        now=now,
        margin=timedelta(minutes=args.margin_min),
        order=args.order,
        chunk_days=args.chunk_days,
    )
    events = [e for c in chunks for e in c.events]
    filt = (
        f"rungs={'all' if band is None else f'band{band}'} period={args.period} "
        f"chunk_days={args.chunk_days} reselect={args.reselect}"
    )
    for log in router.logs():
        try:
            log.read()
        except cb.CorruptLog as exc:
            print(f"{_TAG} BROKEN: an events log is damaged before its tail: {exc}")
            return EXIT_BROKEN
        except OSError as exc:
            print(f"{_TAG} BROKEN: cannot read the events log {log.path}: {exc}")
            return EXIT_BROKEN

    if args.plan:
        p = cb.Plan()
        for c in chunks:
            cp = cb.plan(
                c.events,
                router=router,
                band=band,
                period=args.period,
                retry_unlisted=args.retry_unlisted,
                replace_period=args.replace_period,
                reselect=args.reselect,
                run_events=events,
            )
            print(
                f"{_TAG} PLAN CHUNK {c.start}..{c.end} events={cp.events} "
                f"complete={cp.complete} new={cp.new} stored_needing_candles={cp.stored_partial} "
                f"legacy={cp.legacy} reselect={cp.reselect} terminal_skipped={cp.terminal} "
                f"period_mismatch={cp.period_mismatch} requests~{cp.total} "
                f"train={cp.train_events} holdout={cp.holdout_events} "
                f"excluded_day={cp.excluded_day}"
            )
            p.add(cp)
        print(
            f"{_TAG} PLAN start={args.start} end={args.end} series={','.join(series)} "
            f"order={args.order} {filt} chunks={len(chunks)} events={p.events} "
            f"complete={p.complete} terminal_skipped={p.terminal} "
            f"stored_needing_candles={p.stored_partial} new={p.new} "
            f"period_mismatch={p.period_mismatch} legacy={p.legacy} reselect={p.reselect}"
        )
        print(
            f"{_TAG} PLAN roots: train_events={p.train_events} "
            f"holdout_events={p.holdout_events} excluded_day={p.excluded_day} (never asked) "
            f"forward_start={router.split.forward_start if router.split else '-'} (refused)"
        )
        print(
            f"{_TAG} PLAN requests: listing<={p.listing_upper} (upper bound) "
            f"prior_listing<={p.prior_listing_upper} (upper bound: the anchors' prior events) "
            f"candles_exact={p.candles_exact} (stored events) "
            f"candles_estimate~{p.candles_estimate} (ESTIMATE: new and reselected events, "
            f"{cb.MARKETS_PER_EVENT} markets per event) total~{p.total} "
            f"max_requests={args.max_requests} fits={p.total <= args.max_requests}"
        )
        planned = min(p.total, args.max_requests)
        print(
            f"{_TAG} PLAN runtime~{_hmm(planned * args.throttle_s)} (h:mm; {planned} requests "
            f"x throttle_s={args.throttle_s}; EXCLUDES any 429 backoff and raised gap)"
        )
        if p.legacy:
            print(
                f"{_TAG} PLAN LEGACY: {p.legacy} stored events were selected by the old "
                f"outcome-selected rule; a run leaves them untouched (exit {EXIT_LEGACY}) "
                f"unless --reselect"
            )
        return EXIT_OK

    why = _tripwire(args, show)
    if why is not None:
        print(f"{_TAG} TRIPWIRE: {why}; nothing asked")
        return EXIT_TRIPWIRE
    # the live-job watch: every GET waits on it, the signed account reads included
    watch = watch_factory(lambda msg: print(f"{_TAG} {msg}", flush=True))
    if args.signed:
        try:
            signer = cb.GetSigner.from_env()
        except ValueError as exc:  # names the variable, never its value
            print(f"{_TAG} REFUSED: --signed: {exc}; nothing asked")
            return EXIT_REFUSED
    if client_factory is not None:
        inner = client_factory()
    else:
        import httpx

        inner = httpx.Client(timeout=30.0, headers={"User-Agent": "sibyl-research-backfill"})
    if args.signed:
        inner = cb.SignedGetSession(
            inner, signer, clock=clock, sleep=sleep, gap_s=args.throttle_s
        )  # the account reads too
        bodies: dict[str, Any] = {}
        try:
            # the two account reads are GETs too: the watch runs before EACH of them
            problem = cb.account_problem(inner, bodies=bodies, before=watch)
        except cb.AuthRefused as exc:
            inner.close()
            return _auth_stop(args, exc)
        except cb.PeerUnhealthy as exc:
            inner.close()
            return _peer_stop(exc, watch)
        except cb.AccountRateLimited as exc:
            inner.close()
            own = args.own_trip_file
            own.parent.mkdir(parents=True, exist_ok=True)
            own.write_text(f"{datetime.now(UTC).isoformat()} {TRIP_LINE}\n")
            print(f"{_TAG} RATE LIMITED at the --signed startup check: {exc}; wrote {own}; "
                  "remove it after review to resume")  # fmt: skip
            return EXIT_RATE_LIMITED
        except _transport_errors() as exc:  # a network error: a recorded stop, no traceback
            inner.close()
            print(f"{_TAG} STARTUP-FAILURE: the --signed account check failed: "
                  f"{type(exc).__name__}; nothing else asked")  # fmt: skip
            return EXIT_BREAKER
        _capture_account(router.train.root, bodies)
        if problem is not None:
            inner.close()
            print(f"{_TAG} REFUSED: --signed startup check: {problem}; nothing else asked")
            return EXIT_REFUSED
    print(
        f"{_TAG} START events={len(events)} chunks={len(chunks)} {filt} "
        f"max_requests={args.max_requests} throttle_s={args.throttle_s} "
        f"train={router.train.root} holdout={router.holdout.root if router.holdout else '-'} "
        f"split_sha256={router.split.sha256 if router.split else '-'} "
        f"route_by_cutoff={not args.no_cutoff_routing} live_batch={not args.no_live_batch} "
        f"signed={args.signed}"
    )
    # Every line a run prints while it works goes through ONE gate: it names no rung while a
    # holdout event is in hand (sibyl.research.crypto_backfill, NO LEAK).
    gate = cb.LogGate(lambda msg: print(f"{_TAG} {msg}", flush=True))
    watch.say = gate
    try:
        client = cb.BackfillClient(
            inner,
            throttle_s=args.throttle_s,
            max_requests=args.max_requests,
            max_429_retries=args.max_429_retries,
            clock=clock,
            sleep=sleep,
            log=gate,
            stop_on_auth=args.signed,
            health=watch,
        )
        try:
            res = cb.backfill_chunks(
                chunks,
                client=client,
                router=router,
                gate=gate,
                band=band,
                period=args.period,
                retry_unlisted=args.retry_unlisted,
                max_consecutive_failures=args.max_consecutive_failures,
                replace_period=args.replace_period,
                reselect=args.reselect,
                say=gate,
                route_by_cutoff=not args.no_cutoff_routing,
                live_batch=not args.no_live_batch,
            )
        except OSError as exc:
            print(f"{_TAG} BROKEN: a store write failed: {exc}")
            return EXIT_BROKEN
        except cb.MisroutedWrite as exc:
            print(f"{_TAG} BROKEN: a store refused a mis-routed write: {exc}")
            return EXIT_BROKEN
        except cb.AuthRefused as exc:
            return _auth_stop(args, exc)
        except cb.PeerUnhealthy as exc:
            return _peer_stop(exc, watch, client)
    finally:
        close = getattr(inner, "close", None)
        if callable(close):
            close()
    if res.rate_limited:
        own = args.own_trip_file
        own.parent.mkdir(parents=True, exist_ok=True)
        own.write_text(f"{datetime.now(UTC).isoformat()} {TRIP_LINE}\n")
        print(f"{_TAG} RATE LIMITED: wrote {own} (the backfill's own; no recorder reads it); "
              f"remove it after review to resume")  # fmt: skip
    for o in res.outcomes:
        print(f"{_TAG} {o.outcome.upper()} event={o.event} reason={o.reason}")
    for o in res.anomalies:
        print(f"{_TAG} ANOMALOUS-PARTITION event={o.event} reason={o.reason} (stored)")
    for o in res.no_anchor:
        print(f"{_TAG} NO-ANCHOR event={o.event} reason={o.no_anchor} (ladder stored, no candles)")
    for d in sorted(res.excluded_dates):
        print(f"{_TAG} EXCLUDED-DAY date={d} (the split's excluded holdout day: nothing asked, "
              f"nothing stored)")  # fmt: skip
    print(
        f"{_TAG} SUMMARY events={res.planned} requests={res.requests} "
        f"skipped_complete={res.skipped_complete} skipped_terminal={res.skipped_terminal} "
        f"stored={res.completed} train_stored={res.stored_by_root[cb.ROUTE_TRAIN]} "
        f"holdout_stored={res.stored_by_root[cb.ROUTE_HOLDOUT]} "
        f"excluded_day={res.excluded_day} candle_markets={res.candles_pulled} "
        f"rungs_skipped={res.rungs_skipped} failed={len(res.failures)} "
        f"anomalous={len(res.anomalies)} no_anchor={len(res.no_anchor)} "
        f"legacy={len(res.legacy)} reselected={res.reselected} "
        f"other={len(res.outcomes) - len(res.failures) - len(res.legacy)} "
        f"log_failed={res.log_failed} rate_limited={res.rate_limited} "
        f"cap_reached={res.cap_reached} breaker={'TRIPPED' if res.breaker_tripped else 'ok'} "
        f"http_429={client.http_429} gap_s={client.gap_s:g} "
        f"requests_by_class={cb._counts(client.requests_by_class)} "
        f"http_429_by_class={cb._counts(client.http_429_by_class)} "
        f"cutoff_unreadable={res.cutoff_unreadable} live_batch_fallback={res.live_batch_fallback} "
        f"{_watch_counts(watch)}"
    )
    if res.log_failed:
        return EXIT_BROKEN
    if res.rate_limited:
        return EXIT_RATE_LIMITED
    if res.breaker_tripped:
        return EXIT_BREAKER
    if res.cap_reached:
        return EXIT_CAP
    if res.failures or res.anomalies:
        return EXIT_FAILED
    if res.legacy:
        return EXIT_LEGACY
    return EXIT_OK


def cli() -> int:
    """The entry point. An UNEXPECTED exception (not the handled drift/error/429 paths) prints
    its type and its stack frames, never its message: a message can carry a value from the
    event being processed, and that event may be in the HOLDOUT (plan §9.2: no holdout outcome
    in any log). The frames name files, lines and code, not data."""
    try:
        return main()
    except Exception as exc:  # noqa: BLE001 — the last line of the no-leak rule
        import traceback

        print(
            f"{_TAG} CRASH {type(exc).__name__}: message withheld (it may carry holdout "
            "values); frames follow",
            file=sys.stderr,
        )
        traceback.print_tb(exc.__traceback__, file=sys.stderr)
        return EXIT_BROKEN


if __name__ == "__main__":
    sys.exit(cli())
