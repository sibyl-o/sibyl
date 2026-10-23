#!/usr/bin/env python3
"""Build the weather decision view for the hunt harness (PLAN §20, tau's ruling #2).

Reads a weather sandbox SQLite (``wx_quotes``, ``wx_verdicts``; opened read-only) and
writes ``decisions.jsonl``, ``snapshots.jsonl`` and ``census.json`` under ``--out-dir`` in
the schema ``scripts/hunt/run_spec.py`` loads: one decision per quote, at its
``quote_observed_at``, filled at that quote's ask. The spec must be weather's canonical
shape (``decision_time = {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s":
<= 120}``, ``trade_rule = {"size": 1, "fill_mode": "size_unverified"}``: snapshots carry no
displayed size); the guards are in ``sibyl.research.hunt_weather``.

Outcome-blind by default; ``--with-outcomes`` also writes ``outcomes.jsonl`` from
``wx_verdicts`` (TRAIN only: a holdout's outcomes are read by the harness after its charge).

    python scripts/hunt/build_weather_view.py --spec G1.spec.json \\
        --sandbox packets/2026-W43/weather/train.sqlite --out-dir data/hunt/wx/train --with-outcomes

Exit: 0 written, 2 refused.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from sibyl.research import hunt, hunt_weather


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--spec", type=Path, required=True)
    p.add_argument("--sandbox", type=Path, required=True, help="the sandbox SQLite (read-only)")
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--with-outcomes", action="store_true")
    args = p.parse_args(sys.argv[1:] if argv is None else argv)
    spec = json.loads(args.spec.read_text())
    quotes, verdicts = hunt_weather.read_sandbox(args.sandbox)
    try:
        view = hunt_weather.build_view(spec, quotes, verdicts if args.with_outcomes else None)
    except hunt.SpecRefused as exc:
        print(json.dumps({"refused": exc.reason}))
        return 2
    paths = hunt_weather.write_view(view, args.out_dir, with_outcomes=args.with_outcomes)
    print(json.dumps({"files": {k: str(v) for k, v in paths.items()}, "census": view.census}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
