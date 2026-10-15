#!/usr/bin/env python3
"""Pull SIP daily bars from 2016-01-04 for the equities universe into a NEW experiment store.

WHY. The live store (``data/equities``) is on the IEX feed and starts 2020-07-27. At
``--horizon 252`` the v7 recipe's split leaves val_years=3 a 13-date training window,
all of it inside the price-feature warm-up (.claude/handoff/2026-10-14/equities_geometry:
the data-span lane and synthesis step 5). On this account Alpaca's consolidated tape (SIP)
serves daily bars from 2016-01-04: 420 of 439 universe tickers have bars in the week of
2016-01-04 (measured from gmk by the data-span verify). This tool pulls that history into a
separate directory so one offline experiment can decide the geometry. The operator
authorized the pull for experiment use only, never into the live store
(.claude/handoff/2026-10-14/operator_decisions_1900Z_verbatim.md: "Authorize the SIP pull").

WHAT IT WRITES. The layout of #2559's ``remeasure_equities_gate_bar.py freeze``, so
``sibyl train equities --equities-data-dir <dest>/store`` reads it and
``cd <dest>/store && sha256sum -c ../store.sha256`` checks it:

    <dest>/run.json         the run spec: this tool's id, a run_id, window, feed, ticker
                            list (written once)
    <dest>/state.json       per-ticker status, the tickers whose price file this run has
                            written, and run.json's run_id; rewritten atomically
    <dest>/pull.log         this tool's log, appended to on every resume
    <dest>/pull.lock        held (flock) while a pull runs on this dest
    <dest>/store/prices/<TICKER>.parquet
                            the rows ``EquityDataStore.save_prices`` writes (date, open,
                            high, low, close, volume, vwap) plus volume_basis="consolidated"
    <dest>/store.sha256     sha256sum manifest of <dest>/store   } written once, when every
    <dest>/summary.json     ok/missing tickers, each one's date  } ticker is done; the
                            range, late starts and early ends    } files become read-only

THE LIVE STORE IS NEVER WRITTEN. --dest is refused if it is a live store, under one, or
contains one (``check_dest``). Every path the pull then writes (<dest>/store,
<dest>/store/prices, each ticker's parquet and the ``.lock``/``.tmp`` files
``save_prices`` makes beside it, and the dest-level files) is refused if it is a symlink,
resolves anywhere but itself, resolves on or under a live store, or is a hard link
(``check_write_paths``). That check runs before the first fetch of a fresh run and of a
resume, and again where each ticker's file and the state file are written.

THE STORE HOLDS PRICES ONLY. The trainer reads fundamentals, earnings, insider and the
other sources from the same directory, so pointed at this store every non-price feature
is NaN. Before comparing a run on this store with an IEX run, copy the non-price sources
from the SAME frozen copy the IEX run reads (and hash them), or the comparison changes two
things at once. The trainer also reads FRED macro from the CWD-relative
``data/equities`` and writes ``training_panel.parquet`` there; see the CWD sandbox in
``remeasure_equities_gate_bar.py``.

THE UNIVERSE is the trainer's: ``EquityUniverse().get_tickers()`` (the weekly retrain
passes no --universe-file), plus SPY and the sector ETFs the trainer reads from the same
``prices/`` directory for its regime features (``equity_feature_assembly``). A resumed pull
uses the list recorded in run.json, not the current one.

THE FEED is SIP, passed to ``EquityPriceFetcher`` as an explicit argument, which beats
``SIBYL_EQUITY_PRICE_FEED`` (gmk pins that variable to iex for the live store). The
variable's value is recorded in run.json as ``env_feed_ignored``, never used.

RATE. Each request is followed by PACE_SECONDS of sleep, so the pull makes at most
60 / 0.6 = 100 requests a minute. The repo documents Alpaca's budget as 200 requests a
minute (``exchanges/alpaca/client.py``) and account-wide
(``docs/runbooks/phase4_seed_dormant_strategies.md``); the bulk ingesters pace at 0.35 s
(about 170 a minute). This pull shares the key with the live fleet, so it keeps half the
budget free when nothing else is pulling, and stops when Alpaca says the budget is spent
(see FAILURES). A daily bar since 2016 is about 2,700 bars, under the fetcher's
10,000-bar page, so it is one request per ticker.

LAUNCH WINDOW. The pace alone cannot protect the fleet: with another bulk Alpaca caller
running, the account is over budget. The repo's committed timers (intended state; read
what gmk actually schedules with ``systemctl list-timers`` before launching):
  * sibyl-ingest-equities.timer  daily 06:00 America/New_York, ``sibyl ingest equities
                                 all`` (EquityPriceFetcher.fetch_daily per ticker)
  * sibyl-ingest-etfs.timer      daily 06:30 UTC, ``scripts/ingest_alpaca_etfs.py``
                                 (0.35 s pace, about 170 a minute)
  * the paper books call Alpaca from 09:45 America/New_York (sibyl-equities-paper.timer)
    to the 16:30 snapshot (sibyl-equities-snapshot.timer, Mon-Fri)
A full pull is about 451 requests, five minutes at the pace. Launch it between 17:00 and
midnight America/New_York, clear of all of the above, and never alongside a manual
``ingest_alpaca_prices.py`` or ``ingest_alpaca_etfs.py``.

FAILURES.
  * HTTP 401/403 aborts the run: a credential or data-plan rejection fails every symbol,
    and walking the universe through it writes nothing (the 2026-08-02 failure recorded
    in ``ingest_alpaca_prices.py``). An ``--end`` of today does this on this plan, because
    SIP is recency-gated, so ``--end`` defaults to yesterday (UTC).
  * HTTP 429 means the account-wide budget is spent, so the live fleet is being starved:
    the retry waits at least the response's Retry-After, and RATE_LIMIT_ABORT_COUNT 429s
    within RATE_LIMIT_WINDOW_SECONDS (or a Retry-After over MAX_RETRY_AFTER_SECONDS)
    stop the whole run, exit 2. Resume it in a quieter window.
  * HTTP 5xx and transport errors are retried, up to MAX_ATTEMPTS attempts with
    BACKOFF_SECONDS between them. Other statuses and unexpected errors fail the ticker.
  * MAX_CONSECUTIVE_FAILURES failed tickers in a row stop the run.
  * A ticker that answers with no bars (HTTP 200, an empty list) is recorded as missing
    with that reason. One such answer cannot be told from a truncated one, so it is not
    final: --resume asks again, and the ticker is final-missing only after
    MISSING_CONFIRMATIONS empty answers, each from a separate run. A pull with a
    once-empty ticker therefore exits 2 and needs one more --resume.

RESUME. ``--resume`` continues only the pull that started the dest. It refuses a dest
whose run.json lacks this tool's id or a run_id, whose state.json carries another run_id
or a different ticker list, or whose store holds a file state.json does not record as
written by this run (a resumed save overwrites, so an unaccounted file would be silently
replaced). It skips tickers recorded ok (whose file exists) or final-missing, retries the
rest, and keeps the recorded window: a different ``--start``/``--end`` is refused. One
pull at a time holds <dest>/pull.lock; a second is refused.

EXIT CODES
    0  finished: manifest and summary written, store read-only
    1  refused (dest, a link toward the live store, run/state mismatch, window, feed,
       credentials, a held lock), or aborted on HTTP 401/403
    2  incomplete: a ticker failed, answered with no bars once, or was not reached, or
       the run stopped on 429s; run again with --resume

    python scripts/pull_sip_history.py --dest /path/outside/the/repo/sip_2016
    python scripts/pull_sip_history.py --dest /path/outside/the/repo/sip_2016 --resume
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import logging
import math
import os
import sys
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, NoReturn, Protocol

import httpx
import pandas as pd

from sibyl.civil import Basis, civil_day
from sibyl.civil import today as civil_today
from sibyl.domains.equities.data.price_fetcher import (
    FEED_CONSOLIDATED,
    PRICE_FEED_ENV_VAR,
    EquityPriceFetcher,
    volume_basis_for_feed,
)
from sibyl.domains.equities.data.store import EquityDataStore

logger = logging.getLogger("pull_sip_history")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: Recorded in run.json and state.json; --resume refuses a dest another tool started.
TOOL_ID = "scripts/pull_sip_history.py"

AUTHORIZATION = (
    '.claude/handoff/2026-10-14/operator_decisions_1900Z_verbatim.md: "Authorize the SIP '
    'pull" (read-only Alpaca market-data GETs into a NEW directory, never the live store)'
)
#: The first SIP daily bar on this account (SPY 2016-01-04; nothing in December 2015).
DEFAULT_START = date(2016, 1, 4)
#: Sleep after every request: at most 100 requests a minute, half the 200 a minute budget.
PACE_SECONDS = 0.6
MAX_ATTEMPTS = 3
#: Waits between attempts on a retryable failure. 60 s outlasts a per-minute window.
BACKOFF_SECONDS: tuple[float, ...] = (15.0, 60.0)
MAX_CONSECUTIVE_FAILURES = 10
#: Statuses that fail for every symbol at once: abort instead of walking the universe.
FATAL_STATUSES = frozenset({401, 403})
#: A 429 says the account-wide budget the live fleet shares is spent: this many 429s
#: inside the trailing window stop the run instead of competing with the fleet.
RATE_LIMIT_ABORT_COUNT = 3
RATE_LIMIT_WINDOW_SECONDS = 600.0
#: A 429 whose Retry-After asks for longer than this stops the run instead of sleeping.
MAX_RETRY_AFTER_SECONDS = 900.0
#: Empty answers (HTTP 200, no bars), each from a separate run, that make a ticker
#: final-missing; fewer leave it to be asked again by --resume.
MISSING_CONFIRMATIONS = 2
#: A first bar more than this many days after --start is listed as a late start.
LATE_START_DAYS = 7
#: A last bar more than this many days before --end is listed as an early end.
EARLY_END_DAYS = 7

STORE_NAME = "store"
MANIFEST_NAME = "store.sha256"
SUMMARY_NAME = "summary.json"
RUN_NAME = "run.json"
STATE_NAME = "state.json"
LOG_NAME = "pull.log"
LOCK_NAME = "pull.lock"
#: Every file the pull writes directly under dest (``state.json.tmp`` is the temp file of
#: the atomic state write).
DEST_FILES = (
    RUN_NAME,
    STATE_NAME,
    STATE_NAME + ".tmp",
    LOG_NAME,
    LOCK_NAME,
    MANIFEST_NAME,
    SUMMARY_NAME,
)

EXIT_OK, EXIT_REFUSED, EXIT_INCOMPLETE = 0, 1, 2

OK, MISSING, FAILED = "ok", "missing", "failed"


class Refusal(Exception):
    """A precondition failed."""


class EntitlementRejected(Exception):
    """Alpaca rejected the credentials or the data plan (HTTP 401/403)."""


class RateLimited(Exception):
    """Alpaca throttled the account; the run stops rather than compete with the fleet."""


class Fetcher(Protocol):
    feed: str

    async def fetch_daily(
        self, ticker: str, start: date, end: date, *, raise_on_error: bool = ...
    ) -> pd.DataFrame: ...

    async def close(self) -> None: ...


Sleep = Callable[[float], Awaitable[None]]


# ── inputs ───────────────────────────────────────────────────────────────────────────


def default_live_stores() -> list[Path]:
    """The live store as the fleet sees it: the repo's data/equities, and the CWD's."""
    return sorted(
        {
            (PROJECT_ROOT / "data" / "equities").resolve(),
            (Path.cwd() / "data" / "equities").resolve(),
        }
    )


def default_tickers() -> list[str]:
    """The trainer's universe, then SPY and the sector ETFs it reads from ``prices/``."""
    from sibyl.domains.equities.data.universe import EquityUniverse
    from sibyl.domains.equities.regime_features import SECTOR_ETFS

    return list(dict.fromkeys([*EquityUniverse().get_tickers(), "SPY", *SECTOR_ETFS]))


def build_fetcher(api_key: str = "", api_secret: str = "") -> EquityPriceFetcher:
    """The repo's Alpaca client, pinned to SIP by argument (the env var cannot override it)."""
    key = api_key or os.environ.get("ALPACA_API_KEY", "")
    secret = api_secret or os.environ.get("ALPACA_API_SECRET", "")
    if not key or not secret:
        raise ValueError("ALPACA_API_KEY and ALPACA_API_SECRET are required.")
    fetcher = EquityPriceFetcher(api_key=key, api_secret=secret, feed=FEED_CONSOLIDATED)
    if fetcher.feed != FEED_CONSOLIDATED or fetcher.volume_basis != "consolidated":
        raise Refusal(f"the fetcher resolved feed {fetcher.feed!r}, not {FEED_CONSOLIDATED!r}")
    return fetcher


def check_dest(dest: Path, live_stores: Sequence[Path]) -> Path:
    """Refuse a dest that is a live store, under one, or contains one. Returns it resolved
    (a symlinked parent cannot carry the pull into the live store)."""
    resolved = dest.expanduser().resolve()
    for live in live_stores:
        live_r = live.resolve()
        if resolved == live_r or live_r in resolved.parents:
            raise Refusal(
                f"{resolved} is the live store {live_r} or under it; this pull never writes there"
            )
        if resolved in live_r.parents:
            raise Refusal(f"{resolved} contains the live store {live_r}")
    return resolved


def _price_paths(dest: Path, ticker: str) -> list[Path]:
    """The three paths ``EquityDataStore.save_prices`` writes for a ticker: the parquet,
    the ``.lock`` its ``_file_lock`` opens for writing, and the ``.tmp`` it writes and
    renames over the parquet (the same expressions as ``store.py``)."""
    parquet = _price_file(dest, ticker)
    return [parquet, parquet.with_name(parquet.name + ".lock"), parquet.with_suffix(".parquet.tmp")]


def _store_dirs(dest: Path) -> list[Path]:
    return [dest / STORE_NAME, dest / STORE_NAME / "prices"]


def _refuse_unsafe_write_path(
    path: Path, live_stores: Sequence[Path], *, directory: bool = False
) -> None:
    """Refuse a path the pull writes unless a write to it can only land at itself.

    ``path`` is built from the resolved dest, so ``path.resolve() == path`` exactly when
    no component below dest is a link."""
    if path.is_symlink():
        raise Refusal(
            f"{path} is a symlink to {os.readlink(path)}; a write through it can land in "
            "the live store"
        )
    resolved = path.resolve()
    for live in live_stores:
        live_r = live.resolve()
        if resolved == live_r or live_r in resolved.parents:
            raise Refusal(f"{path} resolves to {resolved}, on or under the live store {live_r}")
    if resolved != path:
        raise Refusal(
            f"{path} resolves to {resolved}; a linked directory on the way would carry the "
            "write out of the dest"
        )
    if not path.exists():
        return
    if directory:
        if not path.is_dir():
            raise Refusal(f"{path} is not a directory")
    elif path.stat().st_nlink > 1:
        raise Refusal(
            f"{path} is a hard link ({path.stat().st_nlink} names); a write to it changes "
            "another file's bytes"
        )


def check_write_paths(dest: Path, tickers: Sequence[str], live_stores: Sequence[Path]) -> None:
    """Refuse unless every path the pull writes under ``dest`` can only be written at
    itself. The store directories go first, so nothing is looked up through a linked one.

    Raises:
        Refusal: naming the first unsafe path and why.
    """
    for d in _store_dirs(dest):
        _refuse_unsafe_write_path(d, live_stores, directory=True)
    for name in DEST_FILES:
        _refuse_unsafe_write_path(dest / name, live_stores)
    for ticker in tickers:
        for p in _price_paths(dest, ticker):
            _refuse_unsafe_write_path(p, live_stores)


def check_ticker_write_paths(dest: Path, ticker: str, live_stores: Sequence[Path]) -> None:
    """The same check for one ticker, run where its file is written: a link can appear
    after the pre-fetch check."""
    for d in _store_dirs(dest):
        _refuse_unsafe_write_path(d, live_stores, directory=True)
    for p in _price_paths(dest, ticker):
        _refuse_unsafe_write_path(p, live_stores)


def _yesterday_utc(now: datetime | None = None) -> date:
    """The default --end: the UTC day before today. UTC is a declared choice kept from the
    first version (the SIP recency gate is on the instant), not a venue calendar."""
    return civil_today(Basis.INTERNAL_UTC, now=now) - timedelta(days=1)


def _session_day(bar_ts: datetime) -> str:
    """The NYSE session a daily bar belongs to, as an ISO date. A daily bar is stamped at
    midnight America/New_York of its session (04:00 UTC in EDT, the stamp
    ``sibyl/civil.py`` records for #2108), so the session is the stamp's Eastern day."""
    return civil_day(bar_ts, Basis.NYSE_SESSION).isoformat()


def _parse_day(value: str | None, flag: str) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise Refusal(f"{flag} {value!r} is not an ISO date") from None


@dataclass
class Plan:
    dest: Path
    spec: dict[str, Any]
    fresh: bool
    live_stores: list[Path]


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise Refusal(f"{path} cannot be read as JSON ({exc})") from None


def _check_spec(spec: Any, run_path: Path) -> dict[str, Any]:
    """Refuse a run.json this tool did not write, or one whose fields do not agree."""
    if not isinstance(spec, dict):
        raise Refusal(f"--resume: {run_path} is not a run spec")
    if spec.get("tool") != TOOL_ID:
        raise Refusal(
            f"--resume: {run_path} records tool {spec.get('tool')!r}, not this tool "
            f"({TOOL_ID}); it is not a pull this tool started"
        )
    run_id = spec.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise Refusal(f"--resume: {run_path} has no run_id; it is not a pull this tool started")
    if spec.get("feed") != FEED_CONSOLIDATED:
        raise Refusal(f"--resume: {run_path} records feed {spec.get('feed')!r}")
    names = spec.get("tickers")
    if (
        not isinstance(names, list)
        or not names
        or not all(isinstance(t, str) and t for t in names)
        or len({t.upper() for t in names}) != len(names)
    ):
        raise Refusal(f"--resume: {run_path} has no usable ticker list (empty or repeated)")
    if spec.get("n_tickers") != len(names):
        raise Refusal(
            f"--resume: {run_path} records n_tickers {spec.get('n_tickers')!r} but lists "
            f"{len(names)} tickers"
        )
    for key in ("start", "end"):
        if not isinstance(spec.get(key), str) or _parse_day(spec[key], f"{run_path} {key}") is None:
            raise Refusal(f"--resume: {run_path} has no {key}")
    return spec


def check_resumable(
    dest: Path, live_stores: Sequence[Path]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Every refusal for continuing ``dest``; returns its (run spec, state).

    Run before the fetcher is built and again under the run lock."""
    if not dest.is_dir():
        raise Refusal(f"--resume: {dest} does not exist")
    run_path = dest / RUN_NAME
    if not run_path.is_file():
        raise Refusal(f"--resume: {dest} has no {RUN_NAME}; it is not a pull this tool started")
    if os.path.lexists(dest / MANIFEST_NAME):
        raise Refusal(f"--resume: {dest} is finished ({MANIFEST_NAME} exists); it is written once")
    spec = _check_spec(_read_json(run_path), run_path)
    check_write_paths(dest, spec["tickers"], live_stores)
    state = load_state(dest, spec)
    check_store_files(dest, state)
    return spec, state


def plan_run(
    args: argparse.Namespace, live_stores: Sequence[Path], tickers: list[str] | None
) -> Plan:
    """Every refusal that needs no network and writes nothing."""
    dest = check_dest(Path(args.dest), live_stores)
    start = _parse_day(args.start, "--start")
    end = _parse_day(args.end, "--end")

    if args.resume:
        spec, _ = check_resumable(dest, live_stores)
        for flag, given, key in (("--start", start, "start"), ("--end", end, "end")):
            if given is not None and given.isoformat() != spec[key]:
                raise Refusal(
                    f"--resume: {flag} {given} differs from the recorded {spec[key]}; a resumed "
                    "pull keeps the window it started with"
                )
        return Plan(dest=dest, spec=spec, fresh=False, live_stores=list(live_stores))

    if os.path.lexists(dest):
        raise Refusal(
            f"{dest} exists; a pull writes a new directory (pass --resume to continue one "
            "this tool started)"
        )
    start = start or DEFAULT_START
    end = end or _yesterday_utc()
    if end < start:
        raise Refusal(f"--end {end} is before --start {start}")
    names = tickers if tickers is not None else default_tickers()
    spec = {
        "tool": TOOL_ID,
        "run_id": uuid.uuid4().hex,
        "authorization": AUTHORIZATION,
        "created_at": datetime.now(UTC).isoformat(),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "feed": FEED_CONSOLIDATED,
        "volume_basis": volume_basis_for_feed(FEED_CONSOLIDATED),
        "adjustment": "all",
        "env_feed_ignored": os.environ.get(PRICE_FEED_ENV_VAR),
        "pace_seconds": PACE_SECONDS,
        "max_attempts": MAX_ATTEMPTS,
        "store": STORE_NAME,
        "n_tickers": len(names),
        "tickers": names,
    }
    return Plan(dest=dest, spec=spec, fresh=True, live_stores=list(live_stores))


# ── files ────────────────────────────────────────────────────────────────────────────


def _write_json(path: Path, payload: Any, *, exclusive: bool = False) -> None:
    """Write JSON without writing through an existing name: an exclusive create, or a
    fresh temp file (a leftover is removed first, never opened) renamed over ``path``."""
    text = json.dumps(payload, indent=2, default=str) + "\n"
    if exclusive:
        with open(path, "x") as f:
            f.write(text)
        return
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644), "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _tickers_sha256(tickers: Sequence[str]) -> str:
    return hashlib.sha256(json.dumps(list(tickers)).encode()).hexdigest()


def new_state(spec: dict[str, Any]) -> dict[str, Any]:
    """state.json of a run: its run_id and ticker-list digest echo run.json; ``written``
    lists the tickers whose price file this run has begun to write (append-only)."""
    return {
        "tool": TOOL_ID,
        "run_id": spec["run_id"],
        "tickers_sha256": _tickers_sha256(spec["tickers"]),
        "written": [],
        "tickers": {},
    }


def load_state(dest: Path, spec: dict[str, Any]) -> dict[str, Any]:
    """This run's state.json (a new one when none was written yet).

    Raises:
        Refusal: when state.json belongs to another run, or disagrees with run.json.
    """
    path = dest / STATE_NAME
    if not os.path.lexists(path):
        return new_state(spec)
    state = _read_json(path)
    if not isinstance(state, dict) or state.get("tool") != TOOL_ID:
        raise Refusal(f"{path} was not written by this tool")
    if state.get("run_id") != spec["run_id"]:
        raise Refusal(
            f"{path} records run_id {state.get('run_id')!r}, not run.json's {spec['run_id']!r}; "
            "it belongs to another run"
        )
    if state.get("tickers_sha256") != _tickers_sha256(spec["tickers"]):
        raise Refusal(
            f"the ticker list in {dest / RUN_NAME} differs from the one {path} recorded; "
            "run.json changed after the run started"
        )
    entries, written = state.get("tickers"), state.get("written")
    if not isinstance(entries, dict) or not isinstance(written, list):
        raise Refusal(f"{path} has no per-ticker entries or written list")
    stray = sorted((set(entries) | set(written)) - set(spec["tickers"]))
    if stray:
        raise Refusal(f"{path} records tickers not in run.json, e.g. {stray[:5]}")
    return state


def _write_state(dest: Path, state: dict[str, Any], live_stores: Sequence[Path]) -> None:
    """Rewrite state.json, after checking the two names the write touches."""
    for name in (STATE_NAME, STATE_NAME + ".tmp"):
        _refuse_unsafe_write_path(dest / name, live_stores)
    _write_json(dest / STATE_NAME, state)


def check_store_files(dest: Path, state: dict[str, Any]) -> None:
    """Refuse a store holding anything this run did not write. A resumed save overwrites,
    so a file the run cannot account for would be replaced without a trace."""
    store = dest / STORE_NAME
    if not store.is_dir():
        return
    allowed = {"prices"}
    for ticker in state["written"]:
        allowed |= {p.relative_to(store).as_posix() for p in _price_paths(dest, ticker)}
    for p in sorted(store.rglob("*")):
        rel = p.relative_to(store).as_posix()
        if rel not in allowed or p.is_symlink() or (rel == "prices") != p.is_dir():
            raise Refusal(
                f"{p} is not a file this run wrote ({STATE_NAME} records "
                f"{len(state['written'])} tickers written); a resume never overwrites a file "
                "it cannot account for"
            )


def _price_file(dest: Path, ticker: str) -> Path:
    return dest / STORE_NAME / "prices" / f"{ticker.upper()}.parquet"


def _is_done(dest: Path, ticker: str, entry: dict[str, Any] | None) -> bool:
    if entry is None:
        return False
    if entry["status"] == MISSING:
        return int(entry.get("empty_answers", 0)) >= MISSING_CONFIRMATIONS
    return entry["status"] == OK and _price_file(dest, ticker).is_file()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def store_files(store: Path) -> dict[str, Path]:
    """Every regular file under the store by relative path; a symlink is refused."""
    out: dict[str, Path] = {}
    for p in sorted(store.rglob("*")):
        if p.is_symlink():
            raise Refusal(f"{p}: a symlink in a frozen store can point at live data")
        if p.is_file():
            out[p.relative_to(store).as_posix()] = p
    return out


def write_manifest(store: Path, path: Path) -> str:
    """Write a sha256sum manifest (``<hex>  ./<relpath>``) exclusively; return its sha256."""
    lines = [f"{sha256_file(p)}  ./{rel}" for rel, p in store_files(store).items()]
    with open(path, "x") as f:
        f.write("\n".join(lines) + "\n")
    return sha256_file(path)


def verify_store(store: Path, manifest: Path) -> str:
    """Refuse unless the store holds exactly the manifest's files and bytes."""
    expected: dict[str, str] = {}
    for line in manifest.read_text().splitlines():
        digest, _, rel = line.partition("  ")
        expected[rel.removeprefix("./")] = digest
    actual = store_files(store)
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    changed = sorted(
        r for r in set(expected) & set(actual) if sha256_file(actual[r]) != expected[r]
    )
    if missing or extra or changed:
        raise Refusal(
            f"{store} does not match {manifest}: {len(missing)} missing, {len(extra)} extra, "
            f"{len(changed)} changed (e.g. {(missing + extra + changed)[:3]})"
        )
    return sha256_file(manifest)


# ── the rate budget ──────────────────────────────────────────────────────────────────


def retry_after_seconds(value: str | None, now: datetime | None = None) -> float | None:
    """The wait a Retry-After header asks for (delta-seconds or an HTTP date), or None
    when there is none or it cannot be read."""
    if value is None or not value.strip():
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0.0, (when - (now or datetime.now(UTC))).total_seconds())
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


class RateLimitBreaker:
    """Counts 429s in a trailing window; the RATE_LIMIT_ABORT_COUNT-th stops the run."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._hits: deque[float] = deque()

    def record_429(self, ticker: str) -> None:
        """Raises:
        RateLimited: on the RATE_LIMIT_ABORT_COUNT-th 429 inside the window.
        """
        now = self._clock()
        self._hits.append(now)
        while self._hits[0] <= now - RATE_LIMIT_WINDOW_SECONDS:
            self._hits.popleft()
        if len(self._hits) >= RATE_LIMIT_ABORT_COUNT:
            raise RateLimited(
                f"{len(self._hits)} HTTP 429s within {RATE_LIMIT_WINDOW_SECONDS:.0f}s (the last "
                f"on {ticker}): the account-wide budget the live fleet shares is spent"
            )


# ── the pull ─────────────────────────────────────────────────────────────────────────


async def fetch_one(
    fetcher: Fetcher,
    ticker: str,
    start: date,
    end: date,
    sleep: Sleep,
    breaker: RateLimitBreaker,
) -> tuple[pd.DataFrame | None, str | None, int]:
    """(frame, None, attempts) on an answer, (None, error, attempts) on a failure.

    Raises:
        EntitlementRejected: on HTTP 401/403.
        RateLimited: on repeated 429s, or a Retry-After over MAX_RETRY_AFTER_SECONDS.
    """
    error: str | None = None
    attempt = 0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        retryable = False
        retry_after: float | None = None
        try:
            df = await fetcher.fetch_daily(ticker, start, end, raise_on_error=True)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in FATAL_STATUSES:
                raise EntitlementRejected(
                    f"HTTP {status} on {ticker}: Alpaca rejected the credentials or the SIP "
                    "entitlement, which fails every symbol (an --end of today does this: SIP "
                    "is recency-gated on this plan)"
                ) from exc
            error = f"HTTP {status}"
            retryable = status == 429 or status >= 500
            if status == 429:
                breaker.record_429(ticker)
                retry_after = retry_after_seconds(exc.response.headers.get("Retry-After"))
                if retry_after is not None and retry_after > MAX_RETRY_AFTER_SECONDS:
                    raise RateLimited(
                        f"HTTP 429 on {ticker} asks for a {retry_after:.0f}s wait, more than "
                        f"{MAX_RETRY_AFTER_SECONDS:.0f}s"
                    ) from exc
        except httpx.TransportError as exc:
            error = f"{type(exc).__name__}: {exc}"
            retryable = True
        except Exception as exc:  # noqa: BLE001 - one bad ticker must not kill the pull
            error = f"{type(exc).__name__}: {exc}"
        else:
            await sleep(PACE_SECONDS)
            return df, None, attempt
        await sleep(PACE_SECONDS)
        if not retryable or attempt == MAX_ATTEMPTS:
            break
        wait = max(BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)], retry_after or 0.0)
        logger.warning(
            "%s: %s (attempt %d of %d); retrying in %.0fs",
            ticker,
            error,
            attempt,
            MAX_ATTEMPTS,
            wait,
        )
        await sleep(wait)
    return None, error, attempt


async def pull(
    dest: Path,
    spec: dict[str, Any],
    fetcher: Fetcher,
    *,
    sleep: Sleep,
    live_stores: Sequence[Path],
    breaker: RateLimitBreaker,
) -> int:
    """Fetch every ticker not yet done; EXIT_OK when all are ok or final-missing.

    The caller has run ``check_write_paths`` on every path; each ticker's paths are
    checked again just before its file is written."""
    start, end = date.fromisoformat(spec["start"]), date.fromisoformat(spec["end"])
    tickers: list[str] = spec["tickers"]
    store = EquityDataStore(dest / STORE_NAME)
    basis = volume_basis_for_feed(fetcher.feed)
    state = load_state(dest, spec)
    entries: dict[str, dict[str, Any]] = state["tickers"]
    todo = [t for t in tickers if not _is_done(dest, t, entries.get(t))]
    logger.info(
        "%d of %d tickers to fetch (%d already done)",
        len(todo),
        len(tickers),
        len(tickers) - len(todo),
    )

    consecutive = 0
    for i, ticker in enumerate(todo, 1):
        df, error, attempts = await fetch_one(fetcher, ticker, start, end, sleep, breaker)
        entry: dict[str, Any] = {"attempts": attempts, "at": datetime.now(UTC).isoformat()}
        if df is None:
            entry.update(status=FAILED, error=error)
        elif df.empty:
            prev = entries.get(ticker) or {}
            n = (int(prev.get("empty_answers", 0)) if prev.get("status") == MISSING else 0) + 1
            entry.update(
                status=MISSING,
                rows=0,
                empty_answers=n,
                reason=(
                    f"HTTP 200 with no bars for {start}..{end} (empty answer {n}; "
                    f"{MISSING_CONFIRMATIONS} from separate runs make it final)"
                ),
            )
        else:
            # The write site: refuse a link that appeared after the pre-fetch check,
            # before any byte of this ticker (or its state) is written.
            check_ticker_write_paths(dest, ticker, live_stores)
            if ticker not in state["written"]:
                state["written"].append(ticker)
                _write_state(dest, state, live_stores)
            df = df.copy()
            df["volume_basis"] = basis
            rows = store.save_prices(ticker, df, overwrite=True)
            days = pd.to_datetime(df["date"], utc=True)
            entry.update(
                status=OK,
                rows=rows,
                first=_session_day(days.min()),
                last=_session_day(days.max()),
            )
        entries[ticker] = entry
        _write_state(dest, state, live_stores)
        logger.info(
            "[%d/%d] %s: %s%s",
            i,
            len(todo),
            ticker,
            entry["status"],
            f" {entry['rows']} bars {entry['first']}..{entry['last']}"
            if entry["status"] == OK
            else (f" ({error})" if error else ""),
        )
        consecutive = consecutive + 1 if entry["status"] == FAILED else 0
        if consecutive >= MAX_CONSECUTIVE_FAILURES:
            logger.error(
                "%d tickers failed in a row; stopping (resume later with --resume)", consecutive
            )
            break

    remaining = [t for t in tickers if not _is_done(dest, t, entries.get(t))]
    if remaining:
        failed = [t for t in remaining if entries.get(t, {}).get("status") == FAILED]
        once_empty = [t for t in remaining if entries.get(t, {}).get("status") == MISSING]
        logger.error(
            "INCOMPLETE: %d of %d tickers not done (%d failed, %d answered with no bars once %s, "
            "e.g. %s); run again with --resume",
            len(remaining),
            len(tickers),
            len(failed),
            len(once_empty),
            once_empty[:5],
            remaining[:5],
        )
        return EXIT_INCOMPLETE
    return EXIT_OK


def finalize(dest: Path, spec: dict[str, Any], live_stores: Sequence[Path]) -> int:
    """Write the manifest and summary once every ticker is ok or final-missing; freeze."""
    store = dest / STORE_NAME
    entries: dict[str, dict[str, Any]] = load_state(dest, spec)["tickers"]
    tickers: list[str] = spec["tickers"]
    ok = [t for t in tickers if entries[t]["status"] == OK]
    missing = [t for t in tickers if entries[t]["status"] == MISSING]
    if not ok:
        logger.error("no ticker returned a bar; not finalizing %s", dest)
        return EXIT_INCOMPLETE

    check_write_paths(dest, ok, live_stores)
    prices = store / "prices"
    for leftover in [*prices.glob("*.lock"), *prices.glob("*.tmp")]:
        leftover.unlink()
    files = store_files(store)
    expected = {f"prices/{t.upper()}.parquet" for t in ok}
    not_ok = sorted(set(files) - expected)
    if not_ok:
        raise Refusal(
            f"{store} holds files for tickers not marked ok, e.g. {not_ok[:5]}; only ok "
            "tickers' files are frozen"
        )
    lacking = sorted(expected - set(files))
    if lacking:
        raise Refusal(f"{store} lacks the files of ok tickers, e.g. {lacking[:5]}")

    start, end = date.fromisoformat(spec["start"]), date.fromisoformat(spec["end"])
    per_ticker: dict[str, dict[str, Any]] = {}
    for t in tickers:
        if t not in ok:
            per_ticker[t] = {
                "status": MISSING,
                "rows": 0,
                "first": None,
                "last": None,
                "empty_answers": entries[t].get("empty_answers"),
                "reason": entries[t].get("reason"),
            }
            continue
        days = pd.to_datetime(
            pd.read_parquet(_price_file(dest, t), columns=["date"])["date"], utc=True
        )
        per_ticker[t] = {
            "status": OK,
            "rows": int(len(days)),
            "first": _session_day(days.min()),
            "last": _session_day(days.max()),
        }
    firsts = [v["first"] for v in per_ticker.values() if v["first"]]
    lasts = [v["last"] for v in per_ticker.values() if v["last"]]
    late = [
        t
        for t, v in per_ticker.items()
        if v["first"] and date.fromisoformat(v["first"]) > start + timedelta(days=LATE_START_DAYS)
    ]
    early = [
        t
        for t, v in per_ticker.items()
        if v["last"] and date.fromisoformat(v["last"]) < end - timedelta(days=EARLY_END_DAYS)
    ]

    manifest = dest / MANIFEST_NAME
    manifest_sha = write_manifest(store, manifest)
    summary = {
        "finalized_at": datetime.now(UTC).isoformat(),
        "run_id": spec["run_id"],
        "equities_data_dir": str(store),
        "prices_only": True,
        "start": spec["start"],
        "end": spec["end"],
        "feed": spec["feed"],
        "volume_basis": spec["volume_basis"],
        "n_tickers": len(tickers),
        "n_ok": len(ok),
        "n_missing": len(missing),
        "missing": missing,
        "late_start_days": LATE_START_DAYS,
        "n_late_start": len(late),
        "late_start": late,
        "early_end_days": EARLY_END_DAYS,
        "n_early_end": len(early),
        "early_end": early,
        "first_bar_min": min(firsts),
        "last_bar_max": max(lasts),
        "manifest": MANIFEST_NAME,
        "manifest_sha256": manifest_sha,
        "n_files": len(files),
        "tickers": per_ticker,
    }
    _write_json(dest / SUMMARY_NAME, summary, exclusive=True)
    for p in [*files.values(), manifest, dest / SUMMARY_NAME]:
        p.chmod(0o444)
    logger.info(
        "DONE: %d of %d tickers ok, %d missing %s, %d start more than %d days after %s, "
        "%d end more than %d days before %s %s; bars %s..%s; manifest sha256 %s; "
        "--equities-data-dir %s (prices only)",
        len(ok),
        len(tickers),
        len(missing),
        missing,
        len(late),
        LATE_START_DAYS,
        spec["start"],
        len(early),
        EARLY_END_DAYS,
        spec["end"],
        early[:10],
        min(firsts),
        max(lasts),
        manifest_sha,
        store,
    )
    return EXIT_OK


def acquire_lock(dest: Path) -> int:
    """Hold an exclusive flock on <dest>/pull.lock for the run, so a second pull on the
    dest cannot double the request rate or race the state file. The kernel drops it when
    the process dies, so a crash leaves no stale lock.

    Raises:
        Refusal: when another pull holds it, or the lock file cannot be opened (a symlink
            is refused by O_NOFOLLOW).
    """
    path = dest / LOCK_NAME
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    except OSError as exc:
        raise Refusal(f"{path}: cannot open the run lock ({exc})") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise Refusal(
            f"{path} is held by another pull on this dest; two pulls would double the request "
            "rate against the budget the live fleet shares"
        ) from None
    return fd


def release_lock(fd: int) -> None:
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


async def run(
    plan: Plan, fetcher: Fetcher, sleep: Sleep, clock: Callable[[], float] = time.monotonic
) -> int:
    rc = EXIT_REFUSED
    handler: logging.Handler | None = None
    lock_fd: int | None = None
    try:
        if fetcher.feed != FEED_CONSOLIDATED:
            raise Refusal(
                f"the fetcher is on feed {fetcher.feed!r}; this pull is {FEED_CONSOLIDATED!r} only"
            )
        if plan.fresh:
            try:
                plan.dest.mkdir(parents=True)
            except FileExistsError:
                raise Refusal(
                    f"{plan.dest} appeared after the checks; a pull writes a new directory"
                ) from None
            lock_fd = acquire_lock(plan.dest)
            check_write_paths(plan.dest, plan.spec["tickers"], plan.live_stores)
            _write_json(plan.dest / RUN_NAME, plan.spec, exclusive=True)
            _write_state(plan.dest, new_state(plan.spec), plan.live_stores)
        else:
            lock_fd = acquire_lock(plan.dest)
            # Again under the lock: another pull may have finished or moved on meanwhile.
            spec_now, _ = check_resumable(plan.dest, plan.live_stores)
            if spec_now != plan.spec:
                raise Refusal(f"{plan.dest / RUN_NAME} changed after the checks")
        handler = logging.FileHandler(plan.dest / LOG_NAME)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logging.getLogger().addHandler(handler)
        spec = plan.spec
        logger.info(
            "SIP pull %s: %d tickers, %s..%s, feed=%s (%s=%r ignored), %.2fs pace, dest %s",
            "started" if plan.fresh else "resumed",
            spec["n_tickers"],
            spec["start"],
            spec["end"],
            spec["feed"],
            PRICE_FEED_ENV_VAR,
            os.environ.get(PRICE_FEED_ENV_VAR),
            PACE_SECONDS,
            plan.dest,
        )
        rc = await pull(
            plan.dest,
            spec,
            fetcher,
            sleep=sleep,
            live_stores=plan.live_stores,
            breaker=RateLimitBreaker(clock),
        )
        if rc == EXIT_OK:
            rc = finalize(plan.dest, spec, plan.live_stores)
    except Refusal as exc:
        logger.error("REFUSED: %s", exc)
        rc = EXIT_REFUSED
    except EntitlementRejected as exc:
        logger.error("ABORTED: %s", exc)
        rc = EXIT_REFUSED
    except RateLimited as exc:
        logger.error("ABORTED: %s; resume with --resume in a launch window (see --help)", exc)
        rc = EXIT_INCOMPLETE
    finally:
        await fetcher.close()
        logger.info("pull_sip_history: exit %d", rc)
        if lock_fd is not None:
            release_lock(lock_fd)
        if handler is not None:
            logging.getLogger().removeHandler(handler)
            handler.close()
    return rc


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:  # exit 1, not argparse's 2 (= incomplete)
        raise Refusal(f"usage: {message}")


def _parser() -> argparse.ArgumentParser:
    ap = _Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dest", required=True, help="New directory (never the live data/equities).")
    ap.add_argument("--start", default=None, help=f"First day, ISO (default {DEFAULT_START}).")
    ap.add_argument("--end", default=None, help="Last day, ISO (default yesterday, UTC).")
    ap.add_argument("--resume", action="store_true", help="Continue an unfinished pull in --dest.")
    return ap


def main(
    argv: Sequence[str] | None = None,
    *,
    fetcher_factory: Callable[[], Fetcher] | None = None,
    sleep: Sleep = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
    live_stores: Sequence[Path] | None = None,
    tickers: list[str] | None = None,
) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logger.setLevel(logging.INFO)
    try:
        args = _parser().parse_args(argv)
        plan = plan_run(
            args, default_live_stores() if live_stores is None else live_stores, tickers
        )
        fetcher = (fetcher_factory or build_fetcher)()
    except (Refusal, ValueError) as exc:
        logger.error("REFUSED: %s", exc)
        return EXIT_REFUSED
    return asyncio.run(run(plan, fetcher, sleep, clock))


if __name__ == "__main__":
    sys.exit(main())
