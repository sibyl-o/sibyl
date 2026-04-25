#!/usr/bin/env python3
"""Diff dashboard endpoints vs. MCP tool wrappers.

Thin wrapper around `sibyl mcp coverage` so it's runnable without the Typer
CLI installed (e.g. from a CI step that hits the venv directly).

Usage:
    scripts/audit_mcp_coverage.py [--base-url http://localhost:8271]
"""

from __future__ import annotations

import argparse
import sys


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base-url", default="http://localhost:8271")
    args = ap.parse_args()

    try:
        from sibyl.cli.mcp_cli import coverage
    except ImportError as exc:
        print(f"failed to import sibyl.cli.mcp_cli: {exc}", file=sys.stderr)
        return 2

    coverage(base_url=args.base_url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
