"""Generate a Markdown digest of research_queue activity for Telegram.

Thin CLI wrapper — the renderer lives in
:mod:`sibyl.research.digest_renderer` so it's importable from tests.
"""

from __future__ import annotations

import argparse
import logging
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--window-hours", type=int, default=24, help="Look-back window (default 24h)"
    )
    parser.add_argument(
        "--output",
        choices=["markdown", "json"],
        default="markdown",
        help="Output format (markdown for Telegram, json for further processing)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    from sibyl.research.digest_renderer import render_digest, render_json

    if args.output == "json":
        print(render_json(window_hours=args.window_hours))
    else:
        print(render_digest(window_hours=args.window_hours))
    return 0


if __name__ == "__main__":
    sys.exit(main())
