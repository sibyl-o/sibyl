#!/usr/bin/env python3
"""Detect portal page-registry drift across its three declaration sites.

The portal's routable page set is declared in three places that must stay in
lock-step:

1. The server registry — the ``PAGES`` dict in
   ``src/sibyl/monitoring/portal_routes.py`` (page name → fragment file).
2. The sidebar nav — ``<a class="nav-link" data-page="…">`` entries in
   ``src/sibyl/monitoring/static/portal/index.html``. ``portal.js`` derives
   its routable-page array from this DOM at load time, so the nav IS the
   front-end registry.
3. The fragment files — ``src/sibyl/monitoring/static/portal/pages/<name>.html``.

History: ``portal.js`` once hardcoded its own page array; it drifted to 11 of
20 pages and silently killed deep links, back/forward, and Cmd-K for the other
nine (dashboard audit 2026-06-09, F#2). This guard also fails if anyone
reintroduces a hardcoded ``const PAGES = […]`` literal in portal.js.

Checks
------
* server PAGES keys == index.html nav ``data-page`` set (both directions)
* every server PAGES value has an existing fragment file under ``pages/``
* portal.js contains no hardcoded page-list literal (``const PAGES = [``)

Exit codes
----------
0 — all three sites agree.
1 — drift detected (details on stdout).
2 — unexpected error (file missing, PAGES dict not parseable).
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PORTAL_ROUTES = REPO_ROOT / "src" / "sibyl" / "monitoring" / "portal_routes.py"
PORTAL_DIR = REPO_ROOT / "src" / "sibyl" / "monitoring" / "static" / "portal"
INDEX_HTML = PORTAL_DIR / "index.html"
PORTAL_JS = PORTAL_DIR / "js" / "portal.js"
PAGES_DIR = PORTAL_DIR / "pages"

DATA_PAGE_RE = re.compile(r'class="nav-link"[^>]*\bdata-page="([^"]+)"')
HARDCODED_PAGES_RE = re.compile(r"const\s+PAGES\s*=\s*\[")


def server_pages(source: str) -> dict[str, str]:
    """Extract the module-level ``PAGES = {…}`` dict literal via the AST.

    Raises ``ValueError`` when the assignment is missing or not a plain
    str→str dict literal — a parse failure must fail the guard loudly, not
    pass it silently.
    """
    tree = ast.parse(source)
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "PAGES" for t in node.targets):
            continue
        value = ast.literal_eval(node.value)
        if not isinstance(value, dict):
            raise ValueError("PAGES is not a dict literal")
        return {str(k): str(v) for k, v in value.items()}
    raise ValueError("module-level PAGES assignment not found")


def main() -> int:
    try:
        pages = server_pages(PORTAL_ROUTES.read_text())
        nav = DATA_PAGE_RE.findall(INDEX_HTML.read_text())
        js = PORTAL_JS.read_text()
    except (OSError, ValueError, SyntaxError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    failures: list[str] = []

    server_set, nav_set = set(pages), set(nav)
    for name in sorted(server_set - nav_set):
        failures.append(
            f"page '{name}' is in the server PAGES dict but has no "
            f'<a class="nav-link" data-page="{name}"> in index.html '
            "(not navigable, not deep-linkable)"
        )
    for name in sorted(nav_set - server_set):
        failures.append(
            f"nav entry '{name}' in index.html has no server PAGES dict entry "
            "(clicking it 404s on /pages/…)"
        )
    if len(nav) != len(nav_set):
        dupes = sorted({n for n in nav if nav.count(n) > 1})
        failures.append(f"duplicate nav data-page entries in index.html: {dupes}")

    for name, fragment in sorted(pages.items()):
        if not (PAGES_DIR / fragment).is_file():
            failures.append(f"page '{name}' maps to missing fragment pages/{fragment}")

    if HARDCODED_PAGES_RE.search(js):
        failures.append(
            "portal.js contains a hardcoded `const PAGES = [` literal — the "
            "routable set must stay derived from the index.html nav "
            "(see audit 2026-06-09 F#2)"
        )

    if failures:
        print(f"portal page-registry drift: {len(failures)} problem(s)")
        for f in failures:
            print(f"  - {f}")
        return 1

    print(
        f"portal pages OK: {len(pages)} pages consistent across "
        "portal_routes.py / index.html / pages/ / portal.js"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
