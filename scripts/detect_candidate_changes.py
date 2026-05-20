#!/usr/bin/env python3
"""Detect candidate model changes in a PR (F4 / A13, v1.0 GA).

Parses ``git diff origin/main..HEAD -- models/registry.json`` to identify
which models the PR adds or modifies, so the downstream backtest harness
(``ci_backtest_candidate.py``) only re-runs against the touched ones.

Emits JSON on stdout::

    {
      "added": ["model_id_a", ...],
      "modified": [
        {"model_id": "x", "old_status": "experimental", "new_status": "candidate"},
        ...
      ],
      "domains_touched": ["equities", "crypto"]
    }

The harness consumes the ``added`` + ``modified`` lists. ``domains_touched``
is the union of all affected domains — useful for CI matrix scoping.

Heuristic for "meaningful change":
  * Added: model_id wasn't in registry on base ref.
  * Modified: model_id existed on both sides AND its ``status`` field
    differs. Pure metadata changes (e.g. updating ``trained_at``) don't
    count — they don't warrant a backtest re-run.

Usage::

    uv run python scripts/detect_candidate_changes.py [--base origin/main]

CI uses default ``origin/main``; local debugging accepts any base ref.
Exits 0 even when no changes are detected — the harness inspects the
JSON to decide whether to proceed.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

REGISTRY_PATH = Path("models/registry.json")


def _load_registry_at_ref(ref: str) -> dict[str, dict]:
    """Read ``models/registry.json`` at a given git ref. Returns empty
    dict when the file is absent on that ref (defensive — e.g. brand-new
    branch that hasn't touched the registry yet).
    """
    try:
        out = subprocess.check_output(
            ["git", "show", f"{ref}:{REGISTRY_PATH}"],
            stderr=subprocess.PIPE,
            text=True,
        )
    except subprocess.CalledProcessError:
        return {}
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return {}
    # Registry entries are the dict-valued top-level keys; ignore scalars
    # (the file occasionally has metadata scalars at the top level).
    return {k: v for k, v in data.items() if isinstance(v, dict)}


def detect(base: str, head: str = "HEAD") -> dict:
    """Compute the structured diff between two refs."""
    base_reg = _load_registry_at_ref(base)
    head_reg = _load_registry_at_ref(head)

    added = sorted(set(head_reg) - set(base_reg))
    modified: list[dict] = []
    for model_id in sorted(set(head_reg) & set(base_reg)):
        old_status = base_reg[model_id].get("status")
        new_status = head_reg[model_id].get("status")
        if old_status != new_status:
            modified.append(
                {
                    "model_id": model_id,
                    "old_status": old_status,
                    "new_status": new_status,
                }
            )

    domains: set[str] = set()
    for model_id in added:
        domain = head_reg.get(model_id, {}).get("domain")
        if domain:
            domains.add(domain)
    for entry in modified:
        domain = head_reg.get(entry["model_id"], {}).get("domain")
        if domain:
            domains.add(domain)

    return {
        "added": added,
        "modified": modified,
        "domains_touched": sorted(domains),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--base",
        default="origin/main",
        help="Base ref to diff against (default: origin/main)",
    )
    parser.add_argument(
        "--head",
        default="HEAD",
        help="Head ref to diff (default: HEAD)",
    )
    args = parser.parse_args(argv)

    result = detect(args.base, args.head)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
