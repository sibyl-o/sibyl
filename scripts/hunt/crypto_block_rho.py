#!/usr/bin/env python3
"""Measure the crypto block length L* on TRAIN (crypto hunt plan §2 / §8 A1-A2, step 4).

Reads the backfill's TRAIN store ONLY (``<data-base>/<split train_root>/markets|candles/
<SERIES>/<EVENT>.parquet``), computes the PRE-REGISTERED estimators and decision rule of
:mod:`sibyl.research.hunt_crypto_rho`, and writes one JSON report. Read-only: no network, no
database, no write but ``--out``. The report's ``l_star`` is the value a follow-up PR commits
as ``block_h`` in ``src/sibyl/research/hunt_cluster_maps/crypto_blocks.json``.

THE TRAIN-ONLY GUARD (plan §9.2). Before any value is computed, every market file is read and
checked, and ANY failure refuses the whole run (exit 2, printing tickers and dates, never a
value). ``hunt_crypto.assert_train_only`` (step 1b, the one firewall every crypto TRAIN reader
calls) runs on each market file's path and rows and each candle file's path, beside this
script's own checks:

- its ``realpath`` (symlinks resolved) must lie under the TRAIN root's ``realpath``: an
  allowlist, so a symlink into any other root refuses;
- every row's venue ``close_time`` must be an ET date the split routes ``train``: a row dated
  ``holdout_start`` or later (or before ``train_start``, or undated) refuses;
- every row's ``selection_rule`` must be outcome-blind (``prior_anchor_band`` or
  ``all_rungs``): a legacy ``outcome_selected_v1`` file chose its rungs with the outcome.

Exit codes: 0 report written, L* CERTIFIED; 3 report written, NOT certified (the status says
why: ``UNCERTIFIED_CROSS_DAY`` or ``UNCERTIFIED_NO_L``; there is no fallback L, so the crypto
hunt fails closed); 2 refused (the guard, a missing root, no events; no report).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from sibyl.research import hunt_crypto
from sibyl.research import hunt_crypto_rho as hr
from sibyl.research.hunt_crypto_split import (
    DEFAULT_SPLIT_PATH,
    ROUTE_TRAIN,
    CryptoSplit,
    CryptoSplitError,
    load_crypto_split,
)
from sibyl.research.hunt_crypto_terms import close_et_date

EXIT_OK, EXIT_REFUSED, EXIT_UNCERTIFIED = 0, 2, 3
OUTCOME_BLIND_RULES = frozenset({"prior_anchor_band", "all_rungs"})
CANDLE_COLUMNS = ["ticker", "end_period_ts", "yes_bid_close_dollars", "yes_ask_close_dollars",
                  "has_bid", "has_ask"]  # fmt: skip


class Refused(Exception):
    """The run cannot proceed without reading something it must not (the guard)."""


def _under(path: Path, root: Path) -> bool:
    return Path(os.path.realpath(path)).is_relative_to(root)


def train_files(split: CryptoSplit, data_base: Path) -> tuple[Path, list[Path]]:
    """The TRAIN root's realpath and its market files (the split's series only), each
    checked to resolve under it."""
    root = Path(os.path.realpath(data_base / split.train_root))
    if not root.is_dir():
        raise Refused(f"the TRAIN root {root} is not a directory")
    files = sorted(p for s in split.series for p in (root / "markets" / s).glob("*.parquet"))
    for p in files:
        if not _under(p, root):
            raise Refused(f"{p.relative_to(root)} resolves outside the TRAIN root")
    return root, files


def guard_markets(split: CryptoSplit, path: Path, rows: Sequence[dict[str, Any]]) -> None:
    """Refuse unless every row is a TRAIN-dated, outcome-blind row of one event."""
    for row in rows:
        d = close_et_date(row) if row.get("close_time") else None
        if d is None:
            raise Refused(f"{path.name}: a row has no venue close_time")
        try:
            route = split.route(d)
        except CryptoSplitError:
            route = "before train_start"
        if route != ROUTE_TRAIN:
            raise Refused(
                f"{row.get('event_ticker')}: closes {d}, routed {route}, not train"
                f" (TRAIN ends {split.train_end}; holdout_start {split.holdout_start})"
            )
        if row.get("selection_rule") not in OUTCOME_BLIND_RULES:
            raise Refused(f"{row.get('event_ticker')}: selection_rule"
                          f" {row.get('selection_rule')!r} is not outcome-blind")  # fmt: skip


def _firewall(
    split: CryptoSplit, paths: Sequence[Path], rows: Sequence[dict[str, Any]], data_base: Path
) -> None:
    """``hunt_crypto.assert_train_only`` (TRAIN) against the holdout root under this run's
    ``data_base``, its refusal as this script's."""
    try:
        hunt_crypto.assert_train_only(paths, rows, split, data_base=data_base)
    except hunt_crypto.TrainOnlyRefused as exc:
        raise Refused(str(exc)) from None


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def measure_train(
    split: CryptoSplit, data_base: Path, *, n_boot: int = hr.N_BOOT
) -> dict[str, Any]:
    root, files = train_files(split, data_base)
    markets: list[tuple[Path, list[dict[str, Any]]]] = []
    for p in files:  # the whole guard runs before any value is computed
        _firewall(split, [p], [], data_base)  # the path, before a byte is read
        rows = pq.read_table(p).to_pylist()
        guard_markets(split, p, rows)
        _firewall(split, [p], rows, data_base)
        markets.append((p, rows))
    census: Counter[str] = Counter()
    obs: list[hr.EventObs] = []
    digest = hashlib.sha256()
    for p, rows in markets:
        rel = p.relative_to(root)
        cpath = root / "candles" / rel.parent.name / p.name
        digest.update(f"{rel.as_posix()} {_sha256(p)}\n".encode())
        if not cpath.is_file():
            census["no_candles"] += 1
            continue
        if not _under(cpath, root):
            raise Refused(f"candles/{rel.parent.name}/{p.name} resolves outside the TRAIN root")
        _firewall(split, [cpath], [], data_base)
        digest.update(f"candles/{rel.parent.name}/{p.name} {_sha256(cpath)}\n".encode())
        candles = pq.read_table(cpath, columns=CANDLE_COLUMNS).to_pylist()
        o = hr.event_obs(rows, candles)
        if isinstance(o, str):
            census[o] += 1
            continue
        census["used"] += 1
        if o.band:
            census[o.band] += 1
        obs.append(o)
    if not obs:
        raise Refused(f"no usable TRAIN events (census {dict(sorted(census.items()))})")
    report = hr.measure(obs, n_boot=n_boot)
    report.update(
        script="scripts/hunt/crypto_block_rho.py",
        split_sha256=split.sha256,
        train_root=str(split.train_root),
        inputs={"market_files": len(files), "sha256": digest.hexdigest()},
        census=dict(sorted(census.items())),
    )
    return report


def _write_json(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument(
        "--data-base",
        type=Path,
        required=True,
        help="the directory the split's relative roots live under (gmk's checkout)",
    )
    ap.add_argument("--split", type=Path, default=DEFAULT_SPLIT_PATH)
    ap.add_argument("--out", type=Path, required=True, help="the JSON report to write")
    args = ap.parse_args(argv)
    try:
        split = load_crypto_split(args.split)
        report = measure_train(split, args.data_base)
    except (Refused, CryptoSplitError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    _write_json(args.out, report)
    print(
        f"{report['status']}: L* = {report['l_star']};"
        f" {sum(report['n_events'].values())} events over {report['span']['n_days']} ET days;"
        f" census {report['census']}; report {args.out}"
    )
    return EXIT_OK if report["certified"] else EXIT_UNCERTIFIED


if __name__ == "__main__":
    sys.exit(main())
