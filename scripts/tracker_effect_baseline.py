"""Plan or explicitly import a local tracker baseline; never run by the trader.

Plan reads only provided files and marks every historical operation unknown.
Review the manifest's exact classifications before importing into an owned store.
Unknown operations remain held after import; there is no automatic cutover.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sibyl.learning.local_effect_store import LocalEffectStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    plan.add_argument("--owner", required=True)
    plan.add_argument("--legacy", type=Path, required=True)
    plan.add_argument("--journal", type=Path, action="append", required=True)
    plan.add_argument("--output", type=Path, required=True)
    load = commands.add_parser("import")
    load.add_argument("--store", type=Path, required=True)
    load.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "plan":
        manifest = LocalEffectStore.plan_baseline(args.owner, args.legacy, args.journal)
        # Refuse accidental overwrite of a reviewed manifest or source path.
        with args.output.open("x") as output:
            json.dump(manifest, output, indent=2, allow_nan=False)
            output.write("\n")
    else:
        manifest = json.loads(args.manifest.read_text())
        LocalEffectStore(args.store).import_baseline(manifest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
