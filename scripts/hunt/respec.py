#!/usr/bin/env python3
"""Re-check one finished DRY cycle's specs under other packets' cluster partitions.

Usage::

    scripts/hunt/respec.py --cycle-dir reports/hunt/2026-W43-c4 \\
        --packets data/hunt/packets_r4_census/2026-W43/weather \\
        --packets data/hunt/packets_r4_event/2026-W43/weather \\
        --out reports/hunt/2026-W43-c4/respec.json

tau 2026-10-23 (dro: "try all three"): ONE generator run, on the packet built under the
pre-committed freeze partition (NWS regions); each spec it emitted that passed
spec_validate is then read under every other partition by
:func:`sibyl.research.hunt_cycle.respec`: its kill query (``n_units``) and the TRAIN stage
(population gate, R_train + cap, power floor, calendar). No generator, no panel, no model
call and no network; nothing is written but ``--out`` (refused if it exists). The cycle's
own report is the freeze-relevant result; this file is sensitivity only.

Prints one line per spec x packet: partition, stage, reason, n_units, the matched TRAIN
clusters / days and the calendar reach date.

Exit codes: 0 written; 2 refused (not a run dir, not a packet dir, a packet of another
domain, week or train_end, an existing ``--out``, a run-dir integrity failure).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sibyl.research import hunt_cycle as hc
from sibyl.research.hunt_packets import PacketIntegrityError


def _line(result: dict[str, Any], row: dict[str, Any]) -> str:
    part = (result.get("cluster_partition") or {}).get("name", "?")
    train = row.get("train") or {}
    cal = train.get("calendar") or {}
    return (
        f"{row['id']} {row['name']} [{part}] {row['stage']} {row['reason'] or '-'}; "
        f"n_units={train.get('kill_units', '-')} rule_clusters={train.get('rule_clusters', '-')} "
        f"train_days={train.get('train_days', '-')} reach={cal.get('reach') or '-'}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--cycle-dir", required=True, type=Path, help="a finished cycle's run dir")
    ap.add_argument(
        "--packets",
        required=True,
        action="append",
        type=Path,
        help="a packets/<week>/<domain>/ dir to re-check under (repeatable)",
    )
    ap.add_argument("--out", required=True, type=Path, help="the JSON written (must not exist)")
    args = ap.parse_args(argv)
    if args.out.exists():
        print(f"REFUSED {args.out} exists", file=sys.stderr)
        return 2
    try:
        results = [hc.respec(args.cycle_dir, p) for p in args.packets]
    except hc.CycleError as exc:  # RunDirIntegrityError included
        print(f"REFUSED {exc}", file=sys.stderr)
        return 2
    except PacketIntegrityError as exc:
        print(f"REFUSED PACKET_INTEGRITY: {exc}", file=sys.stderr)
        return 2
    with open(args.out, "x", encoding="utf-8") as fh:
        fh.write(json.dumps({"respec": results}, indent=1, sort_keys=True) + "\n")
    for result in results:
        for row in result["specs"]:
            print(_line(result, row))
    print(f"respec: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
