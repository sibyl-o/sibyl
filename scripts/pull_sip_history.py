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

    <dest>/run.json         the run spec: window, feed, ticker list (written once)
    <dest>/state.json       per-ticker status, rewritten atomically after every ticker
    <dest>/pull.log         this tool's log, appended to on every resume
    <dest>/store/prices/<TICKER>.parquet
                            the rows ``EquityDataStore.save_prices`` writes (date, open,
                            high, low, close, volume, vwap) plus volume_basis="consolidated"
    <dest>/store.sha256     sha256sum manifest of <dest>/store     } written once, when every
    <dest>/summary.json     ok/missing tickers, date range of each } ticker is done; the
                                                                     files become read-only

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
budget free. A daily bar since 2016 is about 2,700 bars, under the fetcher's 10,000-bar
page, so it is one request per ticker.

FAILURES.
  * HTTP 401/403 aborts the run: a credential or data-plan rejection fails every symbol,
    and walking the universe through it writes nothing (the 2026-08-02 failure recorded
    in ``ingest_alpaca_prices.py``). An ``--end`` of today does this on this plan, because
    SIP is recency-gated, so ``--end`` defaults to yesterday (UTC).
  * HTTP 429, 5xx and transport errors are retried, up to MAX_ATTEMPTS attempts with
    BACKOFF_SECONDS between them. Other statuses and unexpected errors fail the ticker.
  * MAX_CONSECUTIVE_FAILURES failed tickers in a row stop the run.
  * A ticker that answers with no bars is recorded as missing, not failed, and is not
    fetched again on resume.

RESUME. ``--resume`` continues a pull this tool started and has not finished. It skips
tickers recorded ok (whose file exists) or missing, retries the rest, and keeps the
recorded window: a different ``--start``/``--end`` is refused.

EXIT CODES
    0  finished: manifest and summary written, store read-only
    1  refused (dest, window, feed, credentials), or aborted on HTTP 401/403
    2  incomplete: a ticker failed or was not reached; run again with --resume

    python scripts/pull_sip_history.py --dest /path/outside/the/repo/sip_2016
    python scripts/pull_sip_history.py --dest /path/outside/the/repo/sip_2016 --resume
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn, Protocol

import httpx
import pandas as pd

from sibyl.domains.equities.data.price_fetcher import (
    FEED_CONSOLIDATED,
    PRICE_FEED_ENV_VAR,
    EquityPriceFetcher,
    volume_basis_for_feed,
)
from sibyl.domains.equities.data.store import EquityDataStore

logger = logging.getLogger("pull_sip_history")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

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
#: A first bar more than this many days after --start is listed as a late start.
LATE_START_DAYS = 7

STORE_NAME = "store"
MANIFEST_NAME = "store.sha256"
SUMMARY_NAME = "summary.json"
RUN_NAME = "run.json"
STATE_NAME = "state.json"
LOG_NAME = "pull.log"

EXIT_OK, EXIT_REFUSED, EXIT_INCOMPLETE = 0, 1, 2

OK, MISSING, FAILED = "ok", "missing", "failed"


class Refusal(Exception):
    """A precondition failed."""


class EntitlementRejected(Exception):
    """Alpaca rejected the credentials or the data plan (HTTP 401/403)."""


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


def _yesterday_utc() -> date:
    return datetime.now(UTC).date() - timedelta(days=1)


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


def plan_run(
    args: argparse.Namespace, live_stores: Sequence[Path], tickers: list[str] | None
) -> Plan:
    """Every refusal that needs no network and writes nothing."""
    dest = check_dest(Path(args.dest), live_stores)
    start = _parse_day(args.start, "--start")
    end = _parse_day(args.end, "--end")

    if args.resume:
        if not dest.is_dir():
            raise Refusal(f"--resume: {dest} does not exist")
        run_path = dest / RUN_NAME
        if not run_path.is_file():
            raise Refusal(f"--resume: {dest} has no {RUN_NAME}; it is not a pull this tool started")
        if (dest / MANIFEST_NAME).exists():
            raise Refusal(
                f"--resume: {dest} is finished ({MANIFEST_NAME} exists); it is written once"
            )
        spec = json.loads(run_path.read_text())
        if spec.get("feed") != FEED_CONSOLIDATED:
            raise Refusal(f"--resume: {run_path} records feed {spec.get('feed')!r}")
        for flag, given, key in (("--start", start, "start"), ("--end", end, "end")):
            if given is not None and given.isoformat() != spec[key]:
                raise Refusal(
                    f"--resume: {flag} {given} differs from the recorded {spec[key]}; a resumed "
                    "pull keeps the window it started with"
                )
        return Plan(dest=dest, spec=spec, fresh=False)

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
        "tool": "scripts/pull_sip_history.py",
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
    return Plan(dest=dest, spec=spec, fresh=True)


# ── files ────────────────────────────────────────────────────────────────────────────


def _write_json(path: Path, payload: Any, *, exclusive: bool = False) -> None:
    text = json.dumps(payload, indent=2, default=str) + "\n"
    if exclusive:
        with open(path, "x") as f:
            f.write(text)
        return
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _load_state(dest: Path) -> dict[str, dict[str, Any]]:
    path = dest / STATE_NAME
    return json.loads(path.read_text()) if path.is_file() else {}


def _price_file(dest: Path, ticker: str) -> Path:
    return dest / STORE_NAME / "prices" / f"{ticker.upper()}.parquet"


def _is_done(dest: Path, ticker: str, entry: dict[str, Any] | None) -> bool:
    if entry is None:
        return False
    if entry["status"] == MISSING:
        return True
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


# ── the pull ─────────────────────────────────────────────────────────────────────────


async def fetch_one(
    fetcher: Fetcher, ticker: str, start: date, end: date, sleep: Sleep
) -> tuple[pd.DataFrame | None, str | None, int]:
    """(frame, None, attempts) on an answer, (None, error, attempts) on a failure.

    Raises:
        EntitlementRejected: on HTTP 401/403.
    """
    error: str | None = None
    attempt = 0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        retryable = False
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
        wait = BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)]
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


async def pull(dest: Path, spec: dict[str, Any], fetcher: Fetcher, *, sleep: Sleep) -> int:
    """Fetch every ticker not yet done; EXIT_OK when all are ok or missing."""
    start, end = date.fromisoformat(spec["start"]), date.fromisoformat(spec["end"])
    tickers: list[str] = spec["tickers"]
    store = EquityDataStore(dest / STORE_NAME)
    basis = volume_basis_for_feed(fetcher.feed)
    state = _load_state(dest)
    todo = [t for t in tickers if not _is_done(dest, t, state.get(t))]
    logger.info(
        "%d of %d tickers to fetch (%d already done)",
        len(todo),
        len(tickers),
        len(tickers) - len(todo),
    )

    consecutive = 0
    for i, ticker in enumerate(todo, 1):
        df, error, attempts = await fetch_one(fetcher, ticker, start, end, sleep)
        entry: dict[str, Any] = {"attempts": attempts, "at": datetime.now(UTC).isoformat()}
        if df is None:
            entry.update(status=FAILED, error=error)
        elif df.empty:
            entry.update(status=MISSING, rows=0)
        else:
            df = df.copy()
            df["volume_basis"] = basis
            rows = store.save_prices(ticker, df, overwrite=True)
            days = pd.to_datetime(df["date"], utc=True)
            entry.update(
                status=OK,
                rows=rows,
                first=days.min().date().isoformat(),
                last=days.max().date().isoformat(),
            )
        state[ticker] = entry
        _write_json(dest / STATE_NAME, state)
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

    remaining = [t for t in tickers if not _is_done(dest, t, state.get(t))]
    if remaining:
        failed = [t for t in remaining if state.get(t, {}).get("status") == FAILED]
        logger.error(
            "INCOMPLETE: %d of %d tickers not done (%d failed, e.g. %s); run again with --resume",
            len(remaining),
            len(tickers),
            len(failed),
            remaining[:5],
        )
        return EXIT_INCOMPLETE
    return EXIT_OK


def finalize(dest: Path, spec: dict[str, Any]) -> int:
    """Write the manifest and summary once every ticker is ok or missing; freeze the files."""
    store = dest / STORE_NAME
    state = _load_state(dest)
    tickers: list[str] = spec["tickers"]
    ok = [t for t in tickers if state[t]["status"] == OK]
    missing = [t for t in tickers if state[t]["status"] == MISSING]
    if not ok:
        logger.error("no ticker returned a bar; not finalizing %s", dest)
        return EXIT_INCOMPLETE

    prices = store / "prices"
    for leftover in [*prices.glob("*.lock"), *prices.glob("*.tmp")]:
        leftover.unlink()
    files = store_files(store)
    expected = {f"prices/{t.upper()}.parquet" for t in ok}
    if set(files) != expected:
        raise Refusal(
            f"{store} holds {sorted(set(files) - expected)[:5]} beyond the ok tickers' files "
            f"and lacks {sorted(expected - set(files))[:5]}"
        )

    start = date.fromisoformat(spec["start"])
    per_ticker: dict[str, dict[str, Any]] = {}
    for t in tickers:
        if t not in ok:
            per_ticker[t] = {"status": MISSING, "rows": 0, "first": None, "last": None}
            continue
        days = pd.to_datetime(
            pd.read_parquet(_price_file(dest, t), columns=["date"])["date"], utc=True
        )
        per_ticker[t] = {
            "status": OK,
            "rows": int(len(days)),
            "first": days.min().date().isoformat(),
            "last": days.max().date().isoformat(),
        }
    firsts = [v["first"] for v in per_ticker.values() if v["first"]]
    lasts = [v["last"] for v in per_ticker.values() if v["last"]]
    late = [
        t
        for t, v in per_ticker.items()
        if v["first"] and date.fromisoformat(v["first"]) > start + timedelta(days=LATE_START_DAYS)
    ]

    manifest = dest / MANIFEST_NAME
    manifest_sha = write_manifest(store, manifest)
    summary = {
        "finalized_at": datetime.now(UTC).isoformat(),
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
        "DONE: %d of %d tickers ok, %d missing %s, %d start more than %d days after %s; "
        "bars %s..%s; manifest sha256 %s; --equities-data-dir %s (prices only)",
        len(ok),
        len(tickers),
        len(missing),
        missing,
        len(late),
        LATE_START_DAYS,
        spec["start"],
        min(firsts),
        max(lasts),
        manifest_sha,
        store,
    )
    return EXIT_OK


async def run(plan: Plan, fetcher: Fetcher, sleep: Sleep) -> int:
    rc = EXIT_REFUSED
    handler: logging.Handler | None = None
    try:
        if fetcher.feed != FEED_CONSOLIDATED:
            raise Refusal(
                f"the fetcher is on feed {fetcher.feed!r}; this pull is {FEED_CONSOLIDATED!r} only"
            )
        if plan.fresh:
            plan.dest.mkdir(parents=True)
            _write_json(plan.dest / RUN_NAME, plan.spec, exclusive=True)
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
        rc = await pull(plan.dest, spec, fetcher, sleep=sleep)
        if rc == EXIT_OK:
            rc = finalize(plan.dest, spec)
    except Refusal as exc:
        logger.error("REFUSED: %s", exc)
        rc = EXIT_REFUSED
    except EntitlementRejected as exc:
        logger.error("ABORTED: %s", exc)
        rc = EXIT_REFUSED
    finally:
        await fetcher.close()
        logger.info("pull_sip_history: exit %d", rc)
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
    return asyncio.run(run(plan, fetcher, sleep))


if __name__ == "__main__":
    sys.exit(main())
