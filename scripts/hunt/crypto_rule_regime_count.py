#!/usr/bin/env python3
"""The crypto rule-regime count (tau rulings 2026-10-29): an OUTCOME-BLIND counter tau runs
on gmk against the crypto TRAIN root, before any TRAIN look, to report how many events on or
after ``hunt_crypto.CRYPTO_RULE_REGIME_START`` still carry old-regime rules text.

    python scripts/hunt/crypto_rule_regime_count.py --root <TRAIN root>

It reads ONLY ``<root>/markets/**/*.parquet`` (the backfill writer's market files), with an
explicit ``columns=`` list (:data:`READ_COLUMNS`), and keeps, per market row, the
:data:`ROW_COLUMNS` plus the venue object's :data:`RAW_KEYS` (:func:`project_raw` decodes
``raw_json`` and immediately builds a NEW dict from that allowlist; the decoded object is
never passed on). Outcome fields (``result``, ``expiration_value``, settlement fields) are
never read from the columns and never kept from ``raw_json``.

The firewall (``hunt_crypto.assert_train_only``, the split's own guard): the root refuses
when it resolves into the split's holdout store; each file refuses BEFORE it is read when
the event its name dates is not TRAIN (before ``train_start``, in the holdout, or after
``train_end``); each row refuses when its ``close_time`` is not TRAIN.

Each event is classified by ``hunt_crypto``'s own rules (the same functions
``build_view`` uses): ``pre_start`` (closes before the regime start), else ``plain`` /
``old_regime`` / ``unrecognised`` (``hunt_crypto.event_rules_class``: each market by its own
text). Output: per series, those counts and ``total``, plus ``X of N`` lines. Counts only:
no ticker, no outcome, no value.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from sibyl.research import hunt, hunt_crypto
from sibyl.research.hunt_crypto_split import CryptoSplit, load_crypto_split

#: The market-row columns kept (whatever else the writer stores is never read).
ROW_COLUMNS = ("ticker", "event_ticker", "series", "close_time", "strike_type")
#: The columns read from each parquet file (``columns=``): the kept ones plus ``raw_json``,
#: which is decoded and projected at once (:func:`project_raw`).
READ_COLUMNS = (*ROW_COLUMNS, "raw_json")
#: The venue-object keys kept from ``raw_json``: exactly what
#: ``hunt_crypto_terms.template_sha256`` and ``hunt_crypto.old_regime_markers`` read.
RAW_KEYS = ("rules_primary", "rules_secondary", "custom_strike", "settlement_timer_seconds",
            "price_level_structure")  # fmt: skip
#: The per-series count keys, in report order.
COUNT_KEYS = ("pre_start", "plain", "old_regime", "unrecognised", "total")
_CLASS_KEY = {hunt_crypto.RULES_PLAIN: "plain", hunt_crypto.RULES_OLD: "old_regime",
              hunt_crypto.RULES_UNRECOGNISED: "unrecognised"}  # fmt: skip


def project_raw(raw: Any) -> dict[str, Any]:
    """``raw_json`` decoded and projected to :data:`RAW_KEYS` (a new dict; anything that is
    not a JSON object projects to every key None)."""
    try:
        obj = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        obj = None
    if not isinstance(obj, Mapping):
        return dict.fromkeys(RAW_KEYS)
    return {k: obj.get(k) for k in RAW_KEYS}


def read_markets_file(path: Path) -> list[dict[str, Any]]:
    """One market file's rows: :data:`ROW_COLUMNS` plus ``market`` (:func:`project_raw`)."""
    table = pq.read_table(path, columns=list(READ_COLUMNS))
    out = [{**{k: r[k] for k in ROW_COLUMNS}, "market": project_raw(r["raw_json"])}
           for r in table.to_pylist()]  # fmt: skip
    del table
    return out


def _event_class(series: str, rows: Sequence[Mapping[str, Any]]) -> str:
    """``pre_start`` or the event's text class key (one ``close_time`` per event)."""
    closes = {str(r["close_time"]) for r in rows}
    if len(closes) != 1:
        raise SystemExit(f"an event of {series} has {len(closes)} close_time values")
    close = hunt_crypto._ts(closes.pop(), "close_time")
    if close < hunt_crypto.CRYPTO_RULE_REGIME_START:
        return "pre_start"
    got, _ = hunt_crypto.event_rules_class(
        series, [(str(r["ticker"]), str(r["strike_type"]), r["market"]) for r in rows]
    )
    return _CLASS_KEY[got]


def count_root(root: Path, *, split: CryptoSplit | None = None,
               data_base: Path = hunt_crypto.REPO_ROOT) -> dict[str, dict[str, int]]:  # fmt: skip
    """Per series: :data:`COUNT_KEYS` over the events of ``root``'s market files, refusing
    (``hunt_crypto.TrainOnlyRefused``) a holdout root, a non-TRAIN file (before its read)
    or a non-TRAIN row."""
    split = split if split is not None else load_crypto_split()
    root = Path(root)
    hunt_crypto.assert_train_only([root], [], split, data_base=data_base)
    markets = root / "markets"
    if not markets.is_dir():
        raise SystemExit(f"{markets} is not a directory")
    by_event: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for path in sorted(markets.rglob("*.parquet")):
        # the file's own name dates its event: refused BEFORE a byte of it is read
        hunt_crypto.assert_train_only([path], [{"ticker": path.stem}], split,
                                      data_base=data_base)  # fmt: skip
        rows = read_markets_file(path)
        hunt_crypto.assert_train_only(
            [], [{k: r[k] for k in ("ticker", "close_time")} for r in rows], split,
            data_base=data_base,
        )  # fmt: skip
        for r in rows:
            by_event.setdefault((str(r["series"]), str(r["event_ticker"])), []).append(r)
    counts: dict[str, dict[str, int]] = {}
    for (series, _event), rows in sorted(by_event.items()):
        c = counts.setdefault(series, dict.fromkeys(COUNT_KEYS, 0))
        c[_event_class(series, rows)] += 1
        c["total"] += 1
    return counts


def report_lines(counts: Mapping[str, Mapping[str, int]]) -> list[str]:
    """``X of N`` lines per series: each text class of the events on or after the start,
    and ``pre_start`` of all."""
    start = hunt_crypto.CRYPTO_RULE_REGIME_START.isoformat()
    out: list[str] = []
    for series in sorted(counts):
        c = counts[series]
        post = c["total"] - c["pre_start"]
        for key in ("old_regime", "unrecognised", "plain"):
            out.append(f"{series}: {key} {c[key]} of {post} events closing >= {start}")
        out.append(f"{series}: pre_start {c['pre_start']} of {c['total']} events")
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", required=True, type=Path, help="the crypto TRAIN root")
    ap.add_argument("--data-base", type=Path, default=hunt_crypto.REPO_ROOT,
                    help="the checkout the split's roots join to (default: this one)")  # fmt: skip
    args = ap.parse_args(argv)
    try:
        counts = count_root(args.root, data_base=args.data_base)
    except hunt.SpecRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    for line in report_lines(counts):
        print(line)
    print(json.dumps({"counts": counts}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
