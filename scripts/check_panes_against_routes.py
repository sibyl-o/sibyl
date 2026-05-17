#!/usr/bin/env python3
"""Detect dashboard pane → FastAPI route drift.

Every ``/api/...`` URL referenced from the portal JS/HTML/templates must map to
a real FastAPI route — either declared in ``docs/api/portal_openapi.yaml`` or
exposed by the live ``ops_dashboard`` factory. When a route is renamed or
removed but the front-end still calls it, the pane silently shows "no data"
instead of failing loudly.

This script:

1. Scans ``src/sibyl/monitoring/static/portal/**/*.{js,html}`` (and any HTML
   templates) for string literals starting with ``/api/``.
2. Normalizes each URL — strips query string, replaces JS interpolation
   (``${...}``) and OpenAPI path-parameters (``{name}``) with a single
   placeholder ``{*}``.
3. Loads ``docs/api/portal_openapi.yaml`` and normalizes its paths the same way.
4. Reports every pane URL with no matching OpenAPI route.

Limitations
-----------
* The OpenAPI yaml is the source of truth here. Routes defined by FastAPI but
  not yet declared in the spec will look like "missing". Pair this script with
  ``check_portal_api_drift.py`` (which catches the reverse direction) for full
  coverage.
* Concatenated URLs built from variables (``BASE + '/foo'``) are ignored — the
  regex only catches whole-literal URLs that start with ``/api/``.

Exit codes
----------
0  — every pane URL resolves to a declared route.
1  — at least one pane URL has no matching route.
2  — unexpected error (missing spec, bad YAML, etc.).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

try:
    import yaml
except ImportError:
    print(
        "ERROR: pyyaml not installed. Run `uv sync --extra dev`.",
        file=sys.stderr,
    )
    sys.exit(2)

REPO_ROOT = Path(__file__).resolve().parent.parent
PORTAL_ROOTS: tuple[Path, ...] = (REPO_ROOT / "src" / "sibyl" / "monitoring" / "static" / "portal",)
DECLARED_SPEC_PATH = REPO_ROOT / "docs" / "api" / "portal_openapi.yaml"

# Match every /api/ URL literal in JS/HTML. Stops at the first character that
# can't legally appear in a URL path or query (whitespace, quote, backtick).
URL_RE = re.compile(r"""(['"`])(/api/[^'"`\s]+)\1""")

# Substring fragments that should never count as a pane URL — comments,
# example strings inside markdown blocks, etc. Trim aggressively to keep the
# linter signal-to-noise high.
EXCLUDE_SUBSTR: tuple[str, ...] = (
    # Documentation example in JSDoc comments.
    "example:",
)

# Path-parameter placeholders we collapse to a single token.
_PARAM_TOKEN = "{*}"


def _normalize_path(path: str) -> str:
    """Normalize a URL path to its template form.

    * Strip the query string.
    * Replace JS string interpolation ``${...}`` with ``{*}``.
    * Replace OpenAPI path parameters ``{name}`` with ``{*}``.
    * Collapse trailing slashes.
    """
    pure, _, _ = path.partition("?")
    pure = re.sub(r"\$\{[^}]+\}", _PARAM_TOKEN, pure)
    pure = re.sub(r"\{[^}]+\}", _PARAM_TOKEN, pure)
    pure = pure.rstrip("/")
    return pure or "/"


def collect_pane_urls(roots: tuple[Path, ...]) -> dict[str, list[tuple[Path, int]]]:
    """Return ``{normalized_path: [(file, lineno), ...]}`` for every pane URL."""
    found: dict[str, list[tuple[Path, int]]] = defaultdict(list)
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix not in {".js", ".html", ".mjs"}:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                if any(sub in line for sub in EXCLUDE_SUBSTR):
                    continue
                for m in URL_RE.finditer(line):
                    url = m.group(2)
                    norm = _normalize_path(url)
                    found[norm].append((path.relative_to(REPO_ROOT), lineno))
    return found


def collect_declared_routes(spec_path: Path) -> set[str]:
    """Return the set of normalized paths declared in OpenAPI."""
    if not spec_path.is_file():
        raise SystemExit(f"declared spec not found: {spec_path}")
    with spec_path.open("r", encoding="utf-8") as fh:
        spec = yaml.safe_load(fh)
    paths = spec.get("paths", {}) or {}
    return {_normalize_path(p) for p in paths}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of a human report.",
    )
    p.add_argument(
        "--declared",
        type=Path,
        default=DECLARED_SPEC_PATH,
        help="Path to declared OpenAPI yaml.",
    )
    args = p.parse_args(argv)

    pane_urls = collect_pane_urls(PORTAL_ROOTS)
    declared = collect_declared_routes(args.declared)

    missing: dict[str, list[tuple[Path, int]]] = {
        url: sites for url, sites in pane_urls.items() if url not in declared
    }

    # Surface URLs that are dead-because-declared too — they likely shipped
    # spec-first but no pane consumes them yet. Informational only.
    unused_declared = sorted(declared - set(pane_urls.keys()) - {"/"})

    if args.json:
        print(
            json.dumps(
                {
                    "missing": {
                        url: [f"{p}:{ln}" for p, ln in sites] for url, sites in missing.items()
                    },
                    "unused_declared": unused_declared,
                    "n_pane_urls": len(pane_urls),
                    "n_declared": len(declared),
                },
                indent=2,
            )
        )
        return 1 if missing else 0

    print(f"pane URLs found:     {len(pane_urls)}")
    print(f"declared routes:     {len(declared)}")
    if not missing:
        print(
            "\nOK: every pane URL matches a declared OpenAPI route "
            "(unused declared routes are informational only).",
        )
        return 0

    print(
        f"\nFAIL: {len(missing)} pane URL(s) have no matching declared route",
    )
    print("-" * 72)
    for url, sites in sorted(missing.items()):
        print(f"\n  url: {url}")
        for path, lineno in sites:
            print(f"    · {path}:{lineno}")
    print(
        "\nWhy this matters: the pane will silently 404 or render empty in "
        "production. Either add the route to docs/api/portal_openapi.yaml or "
        "fix the front-end call.",
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
