#!/usr/bin/env python3
"""Capture the venue's determination for every settled Kalshi crypto hourly event (KXBTC and
KXETH; KXSOL only with ``--include-sol``) into ``venue_determination``, domain ``crypto``
(RECORDER_SCOPE G10). Logic and the full contract: ``sibyl.research.crypto_determinations``.

One event-filtered ``GET /markets?event_ticker=…`` per event (1-3 pages, bounded), public and
unauthenticated, at least 0.15 s apart. GET only, on an allowlist of exactly that endpoint.
Never an order.

REFUSES TO RUN (exit 8, asking nothing):
- while ``--trip-file`` exists. A 429 on any run writes it (the run stops at once, exit 7); it
  stays until the operator reads the journal and removes it.
- while any ``--tripwire-unit`` (default: BOTH order-book recorders, weather and crypto) is
  STOPPED BY ITS OWN VENUE: ``systemctl --user show`` reports it loaded, not active, with
  ``ExecMainStatus=3`` (the recorder's OWN venue 401/403/429 or WS error code 9/27,
  ``OwnVenueStop``, kept down by each unit's ``RestartPreventExitStatus``). One account and
  one IP: a recorder that drew a 429 must not have this capture keep asking. ONLY 3 blocks
  (tau 2026-10-27: a crypto partition stop exited 3 and blocked this capture for ~36 h). Not
  blocking: a peer stop (5: the peer's own 3 blocks while it is down), the daily byte cap (4,
  a volume limit), a partition stop (6, a venue geometry change), a recorder limit (7: REST
  suspensions, re-request or reconnect limits, unreadable journals, roll budgets, the trip
  file below, which this capture refuses on itself), exit 0 or a config error (2). An
  unreadable state fails closed. The recorders in turn read ``--trip-file`` (#2706).

SINGLE FLIGHT. A non-blocking ``fcntl.flock`` on ``--lock-path``: another run holding it makes
this one exit 5 and ask nothing.

CATCH-UP. Each run asks every event in the last ``--lookback-hours`` (default 48) that
``--complete-log`` does not mark complete, so a run after downtime fills the gap by itself;
a longer gap takes ``--since``. No scheduler is installed by this change.

FORWARD ONLY. The first event close (``--since``, or now minus ``--lookback-hours``) may not
precede the committed split's ``forward_start`` at 00:00 America/New_York
(``configs/hunt/crypto_split.toml``): an earlier instant would plan holdout-dated events
(their outcomes are the holdout's), so the run refuses (exit 2) and asks nothing.

Usage::

    crypto_capture_determinations.py --lookback-hours 48            # the hourly timer
    crypto_capture_determinations.py --since 2026-10-20T00:00:00-04:00 --dry-run  # 00:00 ET

Exit codes::

    0  ran (or a dry run): every planned event asked, every answer recorded, no anomaly
    1  BROKEN: the store lookup, a log read, a market-row write, a completion-log append
       or an anomaly-log append failed (the event is then asked again on the next run), or
       a line of either log other than its last is damaged (only a torn tail is ignored)
    2  REFUSED: more planned events than --cap, a throttle below the floor, or a first
       event close before forward_start 00:00 ET (FORWARD ONLY); nothing asked
    3  the breaker stopped the run (consecutive transient event failures)
    4  the GET cap was reached before every planned event was asked
    5  LOCKED: another run holds --lock-path; nothing asked
    6  ANOMALY: an event's finalized partition did not have exactly one YES (its rows are
       recorded as the venue sent them), its listing was truncated, or a listed market
       could not be keyed under it. A finalized anomalous event gets its completion line
       AFTER its anomaly line is in --anomaly-log (never before: a failed anomaly append
       leaves it open and the run exits 1), so it is surfaced ONCE and the next run neither
       asks it nor exits 6 for it again; a
       truncated or unkeyable event stays open and exits 6 on every run that asks it

ANOMALY LOG (--anomaly-log). Every finding that is NOT a market row, one line per (event,
reason), plus the market's content hash for an unkeyable market (two distinct strays are two
lines), so a re-run writes nothing new: the anomalies above, and every other event-level
failure (an unlisted event, an HTTP or network error, a 429). Those last are printed as
EVENT-FAILURE on every run and do not change the exit code by themselves (the breaker, the
429 and the cap have their own). None is ever a venue_determination row (PM ruling 4).
    7  RATE LIMITED: the venue answered 429; the run stopped and wrote --trip-file
    8  TRIPWIRE: --trip-file exists, or a recorder is tripped (or unreadable); nothing asked
   11  ACCOUNT CHECK: a --signed run's startup account check refused (the read budget, the
       default cost, or a GET listed off the default outside the known-unrelated prefixes;
       the shared fail-closed matcher). Nothing else is asked; one anomaly-log line (kind
       ``startup``). RECOVERY: every run asks each event closed in the last 48 h
       (--lookback-hours 48), so once the cost list or the matcher is fixed the next hourly
       run catches up by itself; after a longer outage, run once by hand with --since.
       A network error in that check is exit 3 (as a breaker), with its own anomaly line; a
       429 there is exit 7 and writes --trip-file, as any 429.
   10  AUTH: a --signed run's key was refused (HTTP 401/403, at startup or mid-run); the run
       stopped at once and wrote --trip-file with an AUTH line (no ``HTTP 429`` token, so the
       recorders do not read it as a peer 429; this capture and the backfill still refuse on
       the file until the operator removes it). Takes precedence over every other exit.

SIGNED (``--signed``; dro 2026-10-29, "Yes, sign it", after the 10-29 incident: the unsigned
capture drew a 429 while a 4 GET/s signed backfill ran from the same IP). Every GET is signed
with the account key from the env (``KALSHI_KEY_ID``, ``KALSHI_PRIVATE_KEY``) by the
backfill's ``cb.GetSigner`` (GET only) through ``cb.SignedGetSession``, whose allowlist runs
BEFORE signing, inside this capture's own ``GetOnlyClient`` allowlist. Signed GETs are at
least ``SIGNED_MIN_GAP_S`` (1 s) apart, the startup account reads included; a shorter
--throttle-s is refused. At startup ``cb.account_problem`` reads /account/limits and
/account/endpoint_costs and refuses (exit 2) on the backfill's fail-closed terms. The key and
its ID are never printed.
"""

from __future__ import annotations

import argparse
import fcntl
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sibyl.reality.determination_store import DeterminationStore
from sibyl.research import crypto_backfill as cb
from sibyl.research import crypto_determinations as cd
from sibyl.research.hunt_crypto_split import load_crypto_split

_DATA = Path("/home/sibyl/sibyl") / cd.FORWARD_DATA_DIR
DEFAULT_LOCK_PATH = _DATA / "crypto_determinations.lock"
#: Written ONLY on a venue 429 (one line, ``<iso> HTTP 429 from the venue``). Both order-book
#: recorders read it as a peer 429 (configs/book_recorder_series.toml ``peer_trip_files``; a
#: test pins that path == this constant).
DEFAULT_TRIP_FILE = _DATA / "crypto_determinations.429-TRIPPED"
DEFAULT_ANOMALY_LOG = _DATA / cd.ANOMALY_LOG_NAME
#: The capture's OWN event-completion marker (``cd.CompletionLog``): never a table row.
DEFAULT_COMPLETE_LOG = _DATA / cd.COMPLETION_LOG_NAME
#: The recorders whose tripwire stop blocks this capture: the weather recorder and the crypto
#: recorder (#2705, #2706). Both run scripts/weather_v4_book_recorder.py, so both exit 3 on
#: their own tripwire. A ``--tripwire-unit`` replaces this whole list.
DEFAULT_TRIPWIRE_UNITS: tuple[str, ...] = (
    "sibyl-v4-kalshi-book-recorder.service",
    "sibyl-crypto-kalshi-book-recorder.service",
)
#: The recorders' OWN venue stop (``br.OwnVenueStop.exit_code``: their own 401/403/429 or WS
#: 9/27). Every other stop has its own code and never blocks this capture: a peer stop (5),
#: the byte cap (4), a partition stop (6), a recorder limit (7).
RECORDER_TRIPPED_STATUS = "3"
DEFAULT_LOOKBACK_HOURS = 48
DEFAULT_MARGIN_MIN = int(cd.DEFAULT_MARGIN.total_seconds() // 60)

EXIT_OK = 0
EXIT_BROKEN = 1
EXIT_REFUSED = 2
EXIT_BREAKER = 3
EXIT_CAP = 4
EXIT_LOCKED = 5
EXIT_ANOMALY = 6
EXIT_RATE_LIMITED = 7
EXIT_TRIPWIRE = 8
EXIT_AUTH = 10
EXIT_ACCOUNT_CHECK = 11

#: The journal line a signed run's startup account read prints on a 429 (``<tag> <this>:
#: <why>; wrote <trip file>``); the backfill's live-job watch matches it (tau, #2752).
STARTUP_429_LINE = "RATE LIMITED at the --signed startup account check"
#: The anomaly-log ``kind`` of a signed run's failed startup account check (no event).
KIND_STARTUP = "startup"

#: A signed run's minimum spacing between GETs (tau, after the 10-29 incident), the startup
#: account reads included; also its default gap.
SIGNED_MIN_GAP_S = 1.0
#: The --trip-file line a refused key writes: deliberately WITHOUT the ``HTTP 429`` token.
AUTH_TRIP_LINE = "AUTH REFUSED (HTTP 401/403) on a signed crypto-determinations run"

_TAG = "crypto-determinations"
_ET = ZoneInfo("America/New_York")


def forward_floor() -> datetime:
    """The first instant this capture may plan from: the committed split's
    ``forward_start`` at 00:00 America/New_York (module docstring FORWARD ONLY)."""
    d = load_crypto_split().forward_start
    return datetime(d.year, d.month, d.day, tzinfo=_ET)


class LockHeld(Exception):
    """Another run holds the single-flight lock."""


@contextmanager
def single_flight(path: Path) -> Iterator[None]:
    """Exclusive, NON-blocking ``fcntl.flock`` on ``path`` (as the weather capture's)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LockHeld(str(path)) from None
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def parse_show(text: str) -> dict[str, str]:
    """``systemctl show -p …`` output → ``{key: value}``."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key.strip()] = value.strip()
    return out


def systemctl_show(unit: str) -> dict[str, str] | None:
    """The unit's LoadState/ActiveState/ExecMainStatus, or None when it cannot be read."""
    try:
        res = subprocess.run(
            ["systemctl", "--user", "show", "-p", "LoadState,ActiveState,ExecMainStatus", unit],
            capture_output=True, text=True, timeout=10, check=False,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_show(res.stdout) if res.returncode == 0 else None


def recorder_tripped(props: dict[str, str] | None) -> bool | None:
    """True iff the recorder is loaded, not active, and last exited with the tripwire status;
    None when the state is unreadable (the caller fails closed)."""
    if props is None or not {"LoadState", "ActiveState", "ExecMainStatus"} <= set(props):
        return None
    return (
        props["LoadState"] == "loaded"
        and props["ActiveState"] != "active"
        and props["ExecMainStatus"] == RECORDER_TRIPPED_STATUS
    )


def _since(text: str) -> datetime:
    t = datetime.fromisoformat(text)
    if t.tzinfo is None:
        raise argparse.ArgumentTypeError("--since needs a UTC offset")
    return t


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    window = p.add_mutually_exclusive_group(required=True)
    window.add_argument("--since", type=_since, help="first event close, ISO with offset")
    window.add_argument("--lookback-hours", type=int, help="first event close = now - N hours")
    p.add_argument("--include-sol", action="store_true", help="also KXSOL (off by default)")
    p.add_argument("--margin-min", type=int, default=DEFAULT_MARGIN_MIN)
    p.add_argument("--cap", type=int, default=cd.DEFAULT_CAP, help="hard per-run GET cap")
    p.add_argument(
        "--throttle-s",
        type=float,
        default=None,
        help=f"seconds between GETs (default {cd.MIN_THROTTLE_S}, or {SIGNED_MIN_GAP_S} with "
        f"--signed, which is also the signed floor)",
    )
    p.add_argument(
        "--signed",
        action="store_true",
        help="sign every GET with the account key (GET only, >= 1 s apart, startup account "
        "check; a 401/403 stops the run, exit 10)",
    )
    p.add_argument(
        "--max-consecutive-failures", type=int, default=cd.DEFAULT_MAX_CONSECUTIVE_FAILURES
    )
    p.add_argument("--dry-run", action="store_true", help="print the plan; make no request")
    p.add_argument("--lock-path", type=Path, default=DEFAULT_LOCK_PATH)
    p.add_argument("--trip-file", type=Path, default=DEFAULT_TRIP_FILE)
    p.add_argument("--anomaly-log", type=Path, default=DEFAULT_ANOMALY_LOG)
    p.add_argument("--complete-log", type=Path, default=DEFAULT_COMPLETE_LOG)
    p.add_argument(
        "--tripwire-unit",
        action="append",
        default=None,
        metavar="UNIT",
        help="a recorder unit whose tripwire stop blocks this run (repeatable)",
    )
    return p


def main(
    argv: list[str] | None = None,
    *,
    now: datetime | None = None,
    db: Any = None,
    client_factory: Callable[[float], Any] | None = None,
    systemctl_show: Callable[[str], dict[str, str] | None] = systemctl_show,
    sleep: Callable[[float], None] = time.sleep,
    floor: datetime | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """``floor`` (tests only): the FORWARD ONLY floor; default :func:`forward_floor`."""
    args = _parser().parse_args(argv)
    if args.throttle_s is None:
        args.throttle_s = SIGNED_MIN_GAP_S if args.signed else cd.MIN_THROTTLE_S
    with ExitStack() as held:
        try:
            held.enter_context(single_flight(args.lock_path))
        except LockHeld:
            print(f"{_TAG} LOCKED: another run holds {args.lock_path}; nothing asked")
            return EXIT_LOCKED
        except OSError as exc:
            print(f"{_TAG} BROKEN: cannot take the lock {args.lock_path}: {exc}")
            return EXIT_BROKEN
        return _run(args, now=now, db=db, client_factory=client_factory,
                    show=systemctl_show, sleep=sleep, floor=floor, clock=clock)  # fmt: skip


def _httpx_transport_error() -> type[BaseException]:
    """httpx's TransportError (its timeouts included): with OSError, the only failures the
    signed startup check records as a network error; a code bug crashes (tau, #2752)."""
    import httpx

    return httpx.TransportError


def _startup_anomaly(log: cd.AnomalyLog, why: str) -> None:
    """One anomaly-log line for a failed signed startup check (once per reason); a failed
    append is printed, and the run's exit code stands."""
    try:
        log.record([cd.Anomaly("startup", why, kind=KIND_STARTUP)])
    except (OSError, cd.CorruptLog) as exc:
        print(f"{_TAG} BROKEN: could not append to the anomaly log {log.path}: {exc}")


def _auth_stop(args: argparse.Namespace, why: str) -> int:
    """A --signed run's key was refused: write --trip-file (an AUTH line, no ``HTTP 429``
    token), stop (exit 10). ``why`` never carries the key."""
    args.trip_file.parent.mkdir(parents=True, exist_ok=True)
    args.trip_file.write_text(f"{datetime.now(UTC).isoformat()} {AUTH_TRIP_LINE}\n")
    print(f"{_TAG} AUTH: {why}; wrote {args.trip_file}; remove it after review to resume")
    return EXIT_AUTH


def _tripwire(args: argparse.Namespace, show: Callable[[str], dict[str, str] | None]) -> str | None:
    """Why this run must not ask the venue, or None."""
    if args.trip_file.exists():
        return f"{args.trip_file} exists (a 429 stopped an earlier run)"
    for unit in args.tripwire_unit or DEFAULT_TRIPWIRE_UNITS:
        tripped = recorder_tripped(show(unit))
        if tripped is None:
            return f"cannot read {unit}'s state (fail closed)"
        if tripped:
            return f"{unit} is stopped by its tripwire (ExecMainStatus={RECORDER_TRIPPED_STATUS})"
    return None


def _run(
    args: argparse.Namespace,
    *,
    now: datetime | None,
    db: Any,
    client_factory: Callable[[float], Any] | None,
    show: Callable[[str], dict[str, str] | None],
    sleep: Callable[[float], None],
    floor: datetime | None = None,
    clock: Callable[[], float],
) -> int:
    now = now or datetime.now(UTC)
    if args.throttle_s < cd.MIN_THROTTLE_S:
        print(f"{_TAG} REFUSED: --throttle-s {args.throttle_s} < {cd.MIN_THROTTLE_S}")
        return EXIT_REFUSED
    since = args.since or (now - timedelta(hours=args.lookback_hours))
    try:
        first = floor if floor is not None else forward_floor()
    except Exception as exc:  # noqa: BLE001 — no readable split: fail closed, ask nothing
        print(f"{_TAG} REFUSED: cannot read the committed split's forward_start: {exc}")
        return EXIT_REFUSED
    if since < first:
        print(f"{_TAG} REFUSED: since={since.isoformat()} precedes forward_start 00:00 ET"
              f" ({first.isoformat()}): holdout-dated events; nothing asked")  # fmt: skip
        return EXIT_REFUSED
    if args.signed and not args.throttle_s >= SIGNED_MIN_GAP_S:
        print(f"{_TAG} REFUSED: --throttle-s {args.throttle_s} < {SIGNED_MIN_GAP_S}: a --signed "
              "run asks at most 1 GET a second; nothing asked")  # fmt: skip
        return EXIT_REFUSED
    if args.signed and args.include_sol:
        print(f"{_TAG} REFUSED: --signed with --include-sol: the signed session's allowlist "
              "(the backfill's: KXBTC, KXETH) refuses KXSOL; nothing asked")  # fmt: skip
        return EXIT_REFUSED
    why = _tripwire(args, show)
    if why is not None:
        print(f"{_TAG} TRIPWIRE: {why}; nothing asked")
        return EXIT_TRIPWIRE
    series = cd.series_for(include_sol=args.include_sol)
    events = cd.planned_events(
        series, since=since, now=now, margin=timedelta(minutes=args.margin_min)
    )
    completions = cd.CompletionLog(args.complete_log)
    anomaly_log = cd.AnomalyLog(args.anomaly_log)
    for name, log in (("completion", completions), ("anomaly", anomaly_log)):
        try:
            log.read()
        except cd.CorruptLog as exc:
            print(f"{_TAG} BROKEN: the {name} log is damaged before its tail: {exc}; "
                  "asking nothing (disk trouble or a hand edit: inspect it)")  # fmt: skip
            return EXIT_BROKEN
        except OSError as exc:
            print(f"{_TAG} BROKEN: cannot read the {name} log {log.path}: {exc}")
            return EXIT_BROKEN
    state = cd.store_state(events, completions=completions, domain=cd.DOMAIN, db=db)
    if state is None:
        print(f"{_TAG} BROKEN: the store or completion-log lookup failed; asking nothing")
        return EXIT_BROKEN
    ask = cd.to_ask(events, state)
    print(
        f"{_TAG} PLAN since={since.isoformat()} series={','.join(series)} "
        f"events={len(events)} done={len(state.done)} planned_events={len(ask)} "
        f"max_requests={len(ask) * cd.MAX_PAGES} cap={args.cap} dry_run={args.dry_run}"
    )
    if len(ask) > args.cap:
        print(f"{_TAG} REFUSED: planned_events={len(ask)} > cap={args.cap}; nothing asked")
        return EXIT_REFUSED
    if args.dry_run:
        return EXIT_OK

    if args.signed:
        try:
            signer = cb.GetSigner.from_env()
        except ValueError as exc:  # names the variable, never its value
            print(f"{_TAG} REFUSED: --signed: {exc}; nothing asked")
            return EXIT_REFUSED
        if client_factory is not None:
            inner = client_factory(10.0)
        else:
            import httpx

            inner = httpx.Client(timeout=10.0)
        session = cb.SignedGetSession(inner, signer, clock=clock, sleep=sleep,
                                      gap_s=args.throttle_s)  # fmt: skip
        try:
            problem = cb.account_problem(session)
        except cb.AuthRefused as exc:
            session.close()
            return _auth_stop(args, str(exc))
        except cb.AccountRateLimited as exc:
            session.close()
            args.trip_file.parent.mkdir(parents=True, exist_ok=True)
            args.trip_file.write_text(f"{datetime.now(UTC).isoformat()} HTTP 429 from the venue\n")
            print(f"{_TAG} {STARTUP_429_LINE}: {exc}; wrote {args.trip_file}")
            return EXIT_RATE_LIMITED
        except (OSError, _httpx_transport_error()) as exc:  # a network error, never a code bug
            session.close()
            why = f"--signed startup account check: network error: {type(exc).__name__}"
            _startup_anomaly(anomaly_log, why)
            print(f"{_TAG} STARTUP-FAILURE: {why}; nothing else asked")
            return EXIT_BREAKER
        if problem is not None:
            session.close()
            why = f"--signed startup account check refused: {problem}"
            _startup_anomaly(anomaly_log, why)
            print(f"{_TAG} ACCOUNT-CHECK REFUSED: {problem}; nothing else asked (exit "
                  f"{EXIT_ACCOUNT_CHECK}; each run asks the last {DEFAULT_LOOKBACK_HOURS} h "
                  "of events, so a fix in time loses nothing)")  # fmt: skip
            return EXIT_ACCOUNT_CHECK
        client_factory = lambda _timeout: session  # noqa: E731 — the signed session, as built

    res = cd.capture(
        ask,
        store=DeterminationStore(db),
        completions=completions,
        anomaly_log=anomaly_log,
        final=state.final,
        cap=args.cap,
        throttle_s=args.throttle_s,
        max_consecutive_failures=args.max_consecutive_failures,
        client_factory=client_factory,
        sleep=sleep,
        stop_on_auth=args.signed,
    )
    if res.auth_refused:
        _auth_stop(args, "a market GET drew HTTP 401/403")
    if res.rate_limited:
        args.trip_file.parent.mkdir(parents=True, exist_ok=True)
        args.trip_file.write_text(f"{datetime.now(UTC).isoformat()} HTTP 429 from the venue\n")
    for a in res.anomalies:
        print(f"{_TAG} ANOMALY event={a.event} kind={a.kind} reason={a.reason}")
    for a in res.event_failures:
        print(f"{_TAG} EVENT-FAILURE event={a.event} reason={a.reason}")
    # capture() appended every non-market finding to the anomaly log, per event and BEFORE
    # that event's completion line; never a venue_determination row.
    if res.anomaly_log_failed:
        print(f"{_TAG} BROKEN: {res.anomaly_log_failed} event(s) could not append to the "
              f"anomaly log {args.anomaly_log}; those events stay open")  # fmt: skip
    s = res.summary
    print(
        f"{_TAG} SUMMARY planned_events={len(ask)} asked={res.events_asked} "
        f"requests={res.requests} event_errors={res.event_errors} "
        f"recorded={s.n_recorded} usable={s.n_usable} final={len(s.terminal_tickers)} "
        f"fetch_error={s.n_fetch_error} unverifiable={s.n_unverifiable} "
        f"store_failed={s.n_failed} completed={res.events_completed} "
        f"completion_failed={res.completion_failed} anomalies={len(res.anomalies)} "
        f"event_failures={len(res.event_failures)} anomaly_lines_new={res.anomaly_lines_new} "
        f"anomaly_log_failed={res.anomaly_log_failed} "
        f"rate_limited={res.rate_limited} breaker={'TRIPPED' if res.breaker_tripped else 'ok'} "
        f"cap_reached={res.cap_reached} signed={args.signed} auth_refused={res.auth_refused}"
    )
    if res.auth_refused:
        return EXIT_AUTH
    if s.n_failed or res.completion_failed or res.anomaly_log_failed:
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
