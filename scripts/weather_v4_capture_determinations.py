#!/usr/bin/env python3
"""Capture the venue's determination for every settled leg of the 20 v4 weather series
(0c wx20, ruling B). Logic and the full contract: ``sibyl.research.weather_v4.determinations``.

Tickers come from the v4 order-book recorder's parquet under ``--root`` (default: the
recorder's own ``DEFAULT_ROOT``). Writes ONLY through ``fetch_determinations`` +
``DeterminationStore.record_many`` into ``venue_determination``. Public, unauthenticated GETs of
Kalshi's market endpoint (and its archive after a live 404), at least 0.15 s apart.

Usage::

    # the daily timer (sibyl-v4-weather-determinations.timer)
    weather_v4_capture_determinations.py --lookback-days 7
    # the one-off backfill
    weather_v4_capture_determinations.py --since 2026-10-07 --dry-run
    weather_v4_capture_determinations.py --since 2026-10-07
    # the X-of-N agreement run: re-ask the legacy series' FINAL tickers too
    weather_v4_capture_determinations.py --since 2026-10-07 \\
        --recheck-final KXHIGHNY KXHIGHCHI KXHIGHLAX KXHIGHMIA KXHIGHDEN

Exit codes::

    0  ran (or a dry run): every planned ticker asked, every answer recorded
    1  BROKEN: the final-ticker lookup or a store write failed, or the root is unreadable
    2  REFUSED: more planned requests than --cap; nothing was asked
    3  the breaker stopped the run (--max-consecutive-failures transient failures in a row)
    4  the actual GET count reached --cap before every planned ticker was asked
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from sibyl.reality.determination_store import DeterminationStore
from sibyl.research.weather_v4 import determinations as wd


def _recorder_default_root() -> Path:
    """The recorder's ``DEFAULT_ROOT``, imported from its script (scripts are not a package)."""
    path = Path(__file__).resolve().parent / "weather_v4_book_recorder.py"
    spec = importlib.util.spec_from_file_location("_weather_v4_book_recorder_root", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return Path(mod.DEFAULT_ROOT)


DEFAULT_ROOT = _recorder_default_root()

EXIT_OK = 0
EXIT_BROKEN = 1
EXIT_REFUSED = 2
EXIT_BREAKER = 3
EXIT_CAP = 4

_TAG = "v4-determinations"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    window = p.add_mutually_exclusive_group(required=True)
    window.add_argument("--since", type=date.fromisoformat, help="first event day, YYYY-MM-DD")
    window.add_argument(
        "--lookback-days", type=int, help="first event day = UTC today minus this many days"
    )
    p.add_argument("--cap", type=int, default=wd.DEFAULT_CAP, help="hard per-run GET cap")
    p.add_argument("--throttle-s", type=float, default=wd.MIN_THROTTLE_S)
    p.add_argument(
        "--max-consecutive-failures", type=int, default=wd.DEFAULT_MAX_CONSECUTIVE_FAILURES
    )
    p.add_argument(
        "--recheck-final",
        nargs="+",
        default=[],
        metavar="SERIES",
        help="also re-ask tickers already FINAL for these series (the X-of-N run)",
    )
    p.add_argument("--dry-run", action="store_true", help="print the plan; make no request")
    return p


def main(
    argv: list[str] | None = None,
    *,
    now: datetime | None = None,
    db: Any = None,
    client_factory: Callable[[float], Any] | None = None,
) -> int:
    args = _parser().parse_args(argv)
    now = now or datetime.now(UTC)
    if args.throttle_s < wd.MIN_THROTTLE_S:
        print(f"{_TAG} REFUSED: --throttle-s {args.throttle_s} < {wd.MIN_THROTTLE_S}")
        return EXIT_REFUSED
    since = args.since or (now.astimezone(UTC).date() - timedelta(days=args.lookback_days))
    recheck = frozenset(args.recheck_final)

    try:
        scan = wd.read_tickers(args.root, since=since)
    except OSError as exc:
        print(f"{_TAG} BROKEN: cannot read {args.root}: {exc}")
        return EXIT_BROKEN
    final = wd.final_tickers(scan.tickers, db=db)
    if final is None:
        print(f"{_TAG} BROKEN: the final-ticker lookup failed; asking nothing")
        return EXIT_BROKEN
    try:
        plan = wd.build_plan(scan.tickers, since=since, now=now, final=final,
                             recheck_series=recheck)  # fmt: skip
    except ValueError as exc:
        print(f"{_TAG} BROKEN: {exc}")
        return EXIT_BROKEN

    planned = len(plan.to_ask)
    print(
        f"{_TAG} PLAN since={since} root={args.root} files={scan.n_files} "
        f"tickers={len(scan.tickers)} unparsed={scan.n_unparsed} "
        f"before_since={plan.n_before_since} not_yet_past={plan.n_not_yet_past} "
        f"eligible={plan.n_eligible} skipped_final={plan.n_skipped_final} "
        f"rechecked_final={plan.n_rechecked_final} recheck={','.join(sorted(recheck)) or '-'} "
        f"planned_requests={planned} cap={args.cap} dry_run={args.dry_run}"
    )
    if planned > args.cap:
        print(f"{_TAG} REFUSED: planned_requests={planned} > cap={args.cap}; nothing asked")
        return EXIT_REFUSED
    if args.dry_run:
        return EXIT_OK

    res = wd.capture(
        list(plan.to_ask),
        store=DeterminationStore(db),
        cap=args.cap,
        throttle_s=args.throttle_s,
        max_consecutive_failures=args.max_consecutive_failures,
        client_factory=client_factory,
    )
    s = res.summary
    attempted = s.n_attempted if s else 0
    print(
        f"{_TAG} SUMMARY planned_requests={planned} requests={res.requests} "
        f"attempted={attempted} recorded={s.n_recorded if s else 0} "
        f"usable={s.n_usable if s else 0} final={len(s.terminal_tickers) if s else 0} "
        f"fetch_error={s.n_fetch_error if s else 0} "
        f"unverifiable={s.n_unverifiable if s else 0} store_failed={s.n_failed if s else 0} "
        f"not_asked={planned - attempted} "
        f"breaker={'TRIPPED' if res.breaker_tripped else 'ok'} "
        f"cap_reached={res.cap_reached}"
    )
    if s is not None and s.n_failed:
        return EXIT_BROKEN
    if res.breaker_tripped:
        return EXIT_BREAKER
    if res.cap_reached:
        return EXIT_CAP
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
