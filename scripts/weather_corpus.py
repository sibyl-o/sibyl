#!/usr/bin/env python3
"""Capture/import weather source evidence, build a corpus, or fit an offline baseline.

No model registry, deployment, database, orders or promotion operations exist here.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from sibyl.domains.weather.bias_trainer import train_bias_from_corpus
from sibyl.domains.weather.corpus import VERSION, materialize_corpus, materialize_pair
from sibyl.domains.weather.source_capture import fetch_capture, save_capture


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("capture", help="Fetch one allowlisted public document")
    capture.add_argument("--url", required=True)
    capture.add_argument("--output-dir", type=Path, required=True)
    imp = commands.add_parser("import", help="Validate and retain an existing raw capture envelope")
    imp.add_argument("--capture", type=Path, required=True)
    imp.add_argument("--output-dir", type=Path, required=True)
    build = commands.add_parser(
        "build", help="Join forecast/report/venue capture paths; reject incomplete corpus"
    )
    build.add_argument("--plan", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)
    train = commands.add_parser(
        "train-bias", help="Fit a fresh offline review candidate; never promote"
    )
    train.add_argument("--corpus", type=Path, required=True)
    train.add_argument("--output", type=Path, required=True)
    train.add_argument("--holdout-fraction", type=float, default=0.2)
    args = parser.parse_args()
    if args.command in {"capture", "import"}:
        document = (
            asyncio.run(fetch_capture(args.url))
            if args.command == "capture"
            else json.loads(args.capture.read_text())
        )
        print(save_capture(document, args.output_dir))
    elif args.command == "build":
        plan = json.loads(args.plan.read_text())
        pairs = []
        errors = []
        for i, entry in enumerate(plan["pairs"]):
            try:
                pair = {
                    key: json.loads((args.plan.parent / entry[key]).read_text())
                    for key in ("forecast", "report", "venue")
                }
                materialize_pair(pair)
                pairs.append(pair)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                errors.append({"pair": i, "reason": str(exc)})
        source = {"version": VERSION, "pairs": pairs}
        if not errors:
            try:
                materialize_corpus(source)
            except ValueError as exc:
                errors.append({"pair": "corpus", "reason": str(exc)})
        if errors:
            print(
                json.dumps(
                    {"status": "refused", "accepted_pairs": len(pairs), "errors": errors}, indent=2
                )
            )
            return 1
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x") as f:
            json.dump(source, f, indent=2)
        print(json.dumps({"status": "built", "pairs": len(pairs), "output": str(args.output)}))
    else:
        print(
            json.dumps(
                train_bias_from_corpus(
                    args.corpus, args.output, holdout_fraction=args.holdout_fraction
                ),
                indent=2,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
