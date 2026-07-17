"""Visual + integration audit of the Sibyl ops dashboard.

Drives a headless Chromium against the running dashboard (default
``http://127.0.0.1:8272`` — an SSH tunnel to gmk, see RUNBOOK below) and
captures, per page:

  * Full-page screenshot (1920x1080 viewport)
  * Console messages (log / warn / error)
  * Page errors (uncaught exceptions in the SPA JS)
  * Network failures (XHR requests that never returned 2xx)
  * Visible text snapshot (cleaner than HTML for diffing render output)
  * Total load time + count of XHR calls

Outputs land in ``data/dashboard-audit/<timestamp>/`` plus an
``index.html`` summary with thumbnails so the operator can scan all
pages at once instead of taking ten manual screenshots.

Auth: the portal reads its bearer token from ``localStorage["sibyl-api-key"]``.
The script seeds that on the first load (via ``--api-key`` or
``SIBYL_DASHBOARD_KEY``/``SIBYL_DASHBOARD_TOKEN`` env vars). Without a key
the static shell renders but every XHR returns 401 — which is itself a
useful signal: missing-key audits will show every panel error-state at
once.

Usage:

    # 1. Open SSH tunnel to gmk's dashboard (one-time per session):
    ssh -fNL 8272:127.0.0.1:8271 gmk

    # 2. Run the audit (key from env or flag):
    SIBYL_DASHBOARD_KEY=<gmk-token> \
      uv run --extra visual-audit python scripts/dashboard_visual_audit.py

    # Or against any other URL:
    uv run --extra visual-audit python scripts/dashboard_visual_audit.py \
      --base-url http://127.0.0.1:8271 --pages live,risk

The script exits 0 always — failures are reported in the summary, not as
exit codes, because most "failures" are observations to review, not
break-the-build assertions.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:
    from playwright.sync_api import (
        ConsoleMessage,
        Page,
        Request,
        Response,
        sync_playwright,
    )
    from playwright.sync_api import (
        Error as PlaywrightError,
    )
except ImportError:
    print("playwright not installed. run: uv sync --extra visual-audit", file=sys.stderr)
    sys.exit(1)


# ─── Page registry ─────────────────────────────────────────────────────

# Source-of-truth: every ``*.html`` under the portal's ``pages/`` directory.
# Derived from the filesystem so adding a new page doesn't silently leave it
# unaudited — the 2026-05-22 5th-pass audit caught this drift when 5 newer
# pages (paper-soak, paper-trading, prs, sports, tomorrow) had shipped without
# a registry update and the hourly Telegram alerter therefore couldn't
# regress them.
#
# Pinned head: ``live`` first so /api/portal/halts/active is exercised early —
# it's the most-edited endpoint in the current rebuild. The remainder are
# alphabetical so audit summary output is stable session-to-session.
_PORTAL_PAGES_DIR = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "sibyl"
    / "monitoring"
    / "static"
    / "portal"
    / "pages"
)


def _discover_pages() -> list[str]:
    """Return all ``*.html`` page slugs from the portal directory."""
    if not _PORTAL_PAGES_DIR.is_dir():
        # Fallback to the historical 12-page list if the layout ever moves.
        # The downstream registry-drift assertion test catches this case in CI.
        return [
            "live",
            "strategies",
            "risk",
            "festina",
            "models",
            "markets",
            "audit",
            "chatops",
            "alpha-health",
            "synthesis",
            "cicd",
            "settings",
        ]
    discovered = sorted(p.stem for p in _PORTAL_PAGES_DIR.glob("*.html"))
    pinned = "live"
    if pinned in discovered:
        discovered.remove(pinned)
        return [pinned, *discovered]
    return discovered


DEFAULT_PAGES: list[str] = _discover_pages()

# Pages whose primary reason for existing is to display third-party
# embedded content (Grafana iframes, etc.). They legitimately produce
# more network errors against a localhost / off-network base URL.
IFRAME_HEAVY = {"markets", "cicd"}


# ─── Page-failure classification ───────────────────────────────────────

# Substring Chromium stamps into a navigation error when the dashboard
# refuses the socket — i.e. the process is down or restarting. A restart
# landing mid-sweep (e.g. a post-merge `sibyl-dashboard` bounce) makes
# page.goto() fail with `net::ERR_CONNECTION_REFUSED`, which the capture loop
# records as a "navigation failed: …" page_errors row. Such a page was never
# actually reached, so it is *incomplete*, not *regressed* — telling the two
# apart stops a restart from masquerading as a wall of ok→error regressions
# (2026-06-09 20:02 EDT incident: 13 pages flagged, zero real findings).
CONNECTION_REFUSED_MARKER = "ERR_CONNECTION_REFUSED"
# Page-root settle timeout (see capture loop). When a per-page DATA fetch is
# refused mid-sweep, the navigation to "/" itself succeeds but App.navigate()'s
# fetch is refused — the refusal lands in ``network_failures`` (via
# on_requestfailed) while the page never settles, producing THIS page_errors
# string rather than a refusal string. It is a *symptom* of the refused socket,
# not a real JS error, so it must not by itself force an "error" classification.
NEVER_SETTLED_MARKER = "never settled"
# Playwright raises "Execution context was destroyed, most likely because of a
# navigation" when a client-side redirect/reload races our page.evaluate(). It
# is the audit harness colliding with the SPA's own navigation, NOT a dashboard
# fault — so it must not force an "error". Most common on the SPA's default
# route (the capture loop skips the re-navigate when already settled there).
NAV_RACE_MARKER = "Execution context was destroyed"


def _only_connection_refused(page_errors: list[str]) -> bool:
    """True iff there is ≥1 page error and every one is a connection-refused."""
    return bool(page_errors) and all(CONNECTION_REFUSED_MARKER in str(e) for e in page_errors)


def _network_connection_refused(network_failures: list[dict[str, Any]]) -> bool:
    """True iff any captured network failure is a connection-refused."""
    return any(CONNECTION_REFUSED_MARKER in str(nf.get("failure", "")) for nf in network_failures)


def _is_refusal_artifact(page_error: str) -> bool:
    """A page_error that is a *symptom* of a refused socket — the navigation
    refusal itself, or the page-root settle timeout a refused fetch causes —
    not a genuine JS/page error."""
    s = str(page_error)
    return CONNECTION_REFUSED_MARKER in s or NEVER_SETTLED_MARKER in s


def _is_nav_race_artifact(page_error: str) -> bool:
    """A page_error that is the audit harness's own navigation race (the SPA
    redirect/reload destroying Playwright's execution context mid-evaluate),
    not a genuine page fault. Mirrors the ``net::ERR_ABORTED`` audit-flow
    filter in ``on_requestfailed``."""
    return NAV_RACE_MARKER in str(page_error)


def classify_page_detail(detail: dict[str, Any]) -> str:
    """Classify a per-page ``*.detail.json`` payload into a coarse status.

    Operates on the persisted detail dict (``page_errors`` + ``network_failures``),
    so a stored run can be reclassified without re-instantiating a ``PageResult``.
    Shared by ``PageResult.severity()`` (the live path) and the baseline diff
    (the historical path):

      * ``"incomplete"`` — every failure traces to a refused socket (the
        dashboard was down/restarting): the navigation goto was refused, OR a
        per-page fetch was refused (``network_failures``) and the only page
        errors are its symptoms (the settle timeout). Excluded from regression
        counting — a restart must never masquerade as a regression.
      * ``"error"`` — there is a genuine (non-refusal) page error.
      * ``"ok"`` — no page errors and no refusal.

    A refused fetch is judged from ``network_failures`` too, not only
    ``page_errors`` — a mid-fetch refusal produces a "never settled" page error,
    not a refusal string, and used to be mis-classified "error" (re-audit
    2026-06-10). A genuine page error alongside a refusal still classifies
    "error" — a real bug is never hidden behind a restart.
    """
    page_errors = detail.get("page_errors") or []
    network_failures = detail.get("network_failures") or []
    # Strip harness navigation-race artifacts first — they are the audit's own
    # double-navigation destroying the JS context, not a page fault (mirrors the
    # ERR_ABORTED audit-flow filter). A page whose ONLY error is a nav-race is
    # "incomplete" (excluded from regression counting), never "error".
    nav_race = [e for e in page_errors if _is_nav_race_artifact(e)]
    page_errors = [e for e in page_errors if not _is_nav_race_artifact(e)]
    real_errors = [e for e in page_errors if not _is_refusal_artifact(e)]
    if real_errors:
        return "error"
    refused = _only_connection_refused(page_errors) or _network_connection_refused(network_failures)
    if refused:
        return "incomplete"
    if page_errors:
        # Only refusal-artifact page errors (e.g. a settle timeout) but NO
        # refusal was observed → a genuine hang, not a restart. Real error.
        return "error"
    if nav_race:
        return "incomplete"
    return "ok"


# ─── Per-page result ───────────────────────────────────────────────────


@dataclass
class PageResult:
    page: str
    url: str
    load_time_ms: int = 0
    screenshot_path: str | None = None
    text_path: str | None = None
    html_path: str | None = None
    console: list[dict[str, Any]] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    # Non-fatal capture-loop findings that must NOT force "error" — currently
    # only the networkidle-timeout-after-a-successful-settle case (2026-07-17
    # panel review): content rendered (the settle predicate passed — skeletons
    # cleared, real text present) but a slow/long-poll request outlived
    # settle_ms, so quiescence can't be proven. That is unprovable, not
    # broken, so it demotes to "warn" via severity() rather than "error".
    page_warnings: list[str] = field(default_factory=list)
    network_failures: list[dict[str, Any]] = field(default_factory=list)
    xhr_calls: int = 0
    xhr_4xx_5xx: int = 0
    visible_chars: int = 0
    # Per-element DOM assertions (WS-1a) — declared in
    # configs/dashboard_visual_assertions.yml. Each failure is a string
    # describing what was expected vs what was found. Feeds severity().
    assertion_failures: list[str] = field(default_factory=list)
    assertions_run: int = 0
    skipped: bool = False
    skip_reason: str | None = None

    def severity(self) -> str:
        """Roll up findings into a single severity label."""
        if self.skipped:
            return "skip"
        # page_errors dominate. A connection-refused-only failure means the
        # dashboard was down (restart mid-sweep) and the page never loaded —
        # classify "incomplete" (not a regression) rather than "error". Pass
        # network_failures too: a mid-fetch refusal shows up there, not as a
        # refusal string in page_errors (re-audit 2026-06-10).
        pe_class = classify_page_detail(
            {"page_errors": self.page_errors, "network_failures": self.network_failures}
        )
        if pe_class in ("incomplete", "error"):
            return pe_class
        # page_warnings — settled-but-noisy findings (see field docstring).
        # Checked before the console/xhr warn heuristics below purely because
        # it's the most direct signal; order among the "warn" checks doesn't
        # matter since they all return the same label.
        if self.page_warnings:
            return "warn"
        n_errors = sum(1 for c in self.console if c["type"] == "error")
        if n_errors > 0 or self.xhr_4xx_5xx > 2:
            return "warn"
        if self.network_failures:
            return "warn"
        if self.assertion_failures:
            return "warn"
        if self.visible_chars < 200:
            return "warn"  # blank-ish render
        return "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "url": self.url,
            "severity": self.severity(),
            "load_time_ms": self.load_time_ms,
            "xhr_calls": self.xhr_calls,
            "xhr_4xx_5xx": self.xhr_4xx_5xx,
            "console_errors": sum(1 for c in self.console if c["type"] == "error"),
            "console_warnings": sum(1 for c in self.console if c["type"] == "warning"),
            "page_errors": len(self.page_errors),
            "page_warnings": len(self.page_warnings),
            "network_failures": len(self.network_failures),
            "visible_chars": self.visible_chars,
            "assertions_run": self.assertions_run,
            "assertions_failed": len(self.assertion_failures),
            "screenshot": self.screenshot_path,
            "skipped": self.skipped,
            "skip_reason": self.skip_reason,
        }


# ─── Per-element assertions (WS-1a) ────────────────────────────────────


def _load_assertions(path: Path | None) -> dict[str, list[dict[str, Any]]]:
    """Load per-page DOM assertions from YAML.

    Schema (configs/dashboard_visual_assertions.yml)::

        pages:
          live:
            - selector: "[data-widget-id=live-traders] .widget-body"
              min_chars: 20
              label: "what's-trading body has content"
            - selector: "[id=live-stat-strip] [data-stat]"
              min_count: 5
              label: "5 stat cards"

    Each assertion is one of:
      - ``min_count``: at least N elements match the selector.
      - ``min_chars``: the FIRST matching element's inner_text has at least N chars.
      - both: counted AND first-element text length checked.

    Returns ``{page_name: [assertion, ...]}``. Empty dict if no path given
    or file missing — assertions are opt-in, not required.
    """
    if path is None or not path.is_file():
        return {}
    try:
        import yaml  # PyYAML is a transitive dep (configs/*.yaml elsewhere).

        data = yaml.safe_load(path.read_text()) or {}
    except Exception as exc:  # noqa: BLE001
        print(f"[audit] WARNING: failed to load assertions from {path}: {exc}", file=sys.stderr)
        return {}
    pages = data.get("pages") or {}
    if not isinstance(pages, dict):
        return {}
    return {p: (a or []) for p, a in pages.items() if isinstance(a, list)}


def _run_assertions(
    page: Page,
    assertions: list[dict[str, Any]],
    result: PageResult,
) -> None:
    """Run per-element DOM checks against the live Playwright page.

    Each failure is appended to ``result.assertion_failures`` as a short
    human-readable string. Severity is rolled up by ``PageResult.severity()``.

    Defensive: any exception in a single assertion is caught and recorded;
    one broken selector never aborts the run.
    """
    for spec in assertions:
        selector = spec.get("selector")
        if not isinstance(selector, str):
            continue
        label = spec.get("label") or selector
        min_count = spec.get("min_count")
        min_chars = spec.get("min_chars")
        result.assertions_run += 1
        try:
            loc = page.locator(selector)
            count = loc.count()
            if min_count is not None and count < int(min_count):
                result.assertion_failures.append(
                    f"{label}: count={count} < min_count={min_count} (selector={selector})"
                )
                continue
            if min_chars is not None:
                if count == 0:
                    result.assertion_failures.append(f"{label}: not present (selector={selector})")
                    continue
                txt = loc.first.inner_text(timeout=1500) or ""
                if len(txt.strip()) < int(min_chars):
                    result.assertion_failures.append(
                        f"{label}: text length {len(txt.strip())} < min_chars={min_chars}"
                    )
        except Exception as exc:  # noqa: BLE001
            result.assertion_failures.append(f"{label}: assertion error: {exc!s:.140}")


# ─── Capture loop ──────────────────────────────────────────────────────


def _seed_storage(page: Page, api_key: str | None) -> None:
    """Seed localStorage["sibyl-api-key"] AND the matching cookie.

    The portal JS reads localStorage on every fetch (and now mirrors
    into a cookie via portal.js _syncApiKeyCookie). The Grafana iframe's
    WebSocket handshake reads the cookie. Without seeding both, the WS
    auth fails with 4401 even when --api-key is passed.

    Phase L.13 (visual audit): the cookie write below mirrors the
    portal.js fix — only stamp ``Secure`` when the page is actually
    served over HTTPS. On HTTP origins (127.0.0.1, ssh tunnel),
    Secure-flagged cookies were rejected by Chromium and surfaced as
    "Failed to set cookie" page errors in every audit run.
    """
    if not api_key:
        return
    page.add_init_script(
        "try { window.localStorage.setItem('sibyl-api-key', "
        f"{json.dumps(api_key)}"
        ") } catch (_) {}"
    )
    # Guard with try/catch — Chromium throws "Access is denied for this
    # document" when the init script fires on the implicit about:blank
    # navigation (no cookie permission on opaque origins). The error is
    # benign (cookie has no destination on about:blank) but surfaces as
    # a page_errors row for every audit, which masks real regressions.
    page.add_init_script(
        "try {"
        "  var s = location.protocol === 'https:' ? '; Secure' : '';"
        "  document.cookie = 'sibyl-api-key=' + encodeURIComponent("
        f"{json.dumps(api_key)}"
        ") + '; path=/; SameSite=Strict' + s;"
        "} catch (_) {}"
    )


_TUNNEL_HOSTS = ("127.0.0.1", "localhost", "0.0.0.0", "::1")


def _is_tunnel(base_url: str) -> bool:
    """True when base_url is a local tunnel rather than the public hostname.

    Grafana iframes embed `https://sibyl.oldham.io/grafana/...` and the
    dashboard's CSP allows `frame-ancestors 'self' https://sibyl.oldham.io`.
    Loaded via the public hostname, parent and iframe origins match → ok.
    Loaded via the SSH tunnel (127.0.0.1:8272), the parent is localhost →
    Chromium refuses to render the frame. That's expected env behavior, not
    a dashboard bug — downgrade related console/network errors to info.
    """
    return any(h in base_url for h in _TUNNEL_HOSTS)


# 2026-07-17 review: the settle predicate used to be `innerText.length > 100`,
# which a page's own loading SKELETONS satisfy instantly — so the audit
# screenshotted mid-load and still reported "ok". A settle predicate must
# assert that DATA arrived, which means asserting the skeletons are GONE.
_LOADING_MARKERS = ("loading…", "loading...", "reading…", "gathering ")


def _settle_predicate_js(page_name: str) -> str:
    """JS returning true only when the router placeholder AND every loading
    skeleton are gone. Pure + string-returning so it is unit-testable without
    a browser."""
    markers = json.dumps(list(_LOADING_MARKERS))
    return f"""() => {{
        const r = document.getElementById('page-root');
        if (!r) return false;
        const t = (r.innerText || '');
        if (t.startsWith('Loading {page_name}')) return false;
        if (t.length <= 100) return false;
        const lower = t.toLowerCase();
        return !{markers}.some(m => lower.includes(m));
    }}"""


def _count_loading_markers(text: str) -> int:
    lower = (text or "").lower()
    return sum(lower.count(m) for m in _LOADING_MARKERS)


def _capture_page(  # noqa: PLR0915 — long capture loop is clearer in one place
    page: Page,
    *,
    base_url: str,
    page_name: str,
    out_dir: Path,
    settle_ms: int,
    assertions: list[dict[str, Any]] | None = None,
) -> PageResult:
    tunnel = _is_tunnel(base_url)
    # We *don't* navigate by hash (`/#festina`) because:
    # 1. Playwright's goto() is a no-op when only the fragment changes
    #    (we'd screenshot the previous page).
    # 2. The portal's PAGES array (portal.js line 14) is incomplete — e.g.
    #    "festina" is missing from it (a real bug surfaced by this audit),
    #    so the SPA routes /#festina → live and we'd screenshot the wrong
    #    page even with cache-busting.
    # Instead: navigate to / once (in main()), then call App.navigate()
    # directly via evaluate(). That uses the same code path as topbar
    # clicks and bypasses the PAGES whitelist.
    url = f"{base_url.rstrip('/')}/  (#{page_name} via App.navigate)"
    result = PageResult(page=page_name, url=url)

    # Per-page event collectors. Each one closes over `result`.
    def on_console(msg: ConsoleMessage) -> None:
        # Skip security-noise that's expected (CSP nonce-style, devtools).
        text = msg.text
        if "Refused to load" in text and "extension" in text:
            return
        msg_type = msg.type
        # Tunnel-only Grafana frame-ancestors CSP rejections aren't real
        # findings — downgrade error→info so they don't gate severity.
        if (
            tunnel
            and msg_type == "error"
            and "frame-ancestors" in text
            and "sibyl.oldham.io" in text
        ):
            msg_type = "info"
        result.console.append({"type": msg_type, "text": text[:500]})

    def on_pageerror(exc: PlaywrightError) -> None:
        text = str(exc)
        # Cross-origin localStorage reads fired by Grafana iframes (origin
        # https://sibyl.oldham.io) when the parent is the tunnel origin
        # (http://127.0.0.1:8272). Same env-only root cause as the
        # frame-ancestors CSP block. In prod via the public hostname these
        # never fire.
        if (
            tunnel
            and "Failed to read the 'localStorage' property" in text
            and "Access is denied" in text
        ):
            return
        result.page_errors.append(text[:500])

    def on_response(resp: Response) -> None:
        # Track XHR-style calls only (api/portal/* + api/* + pages/*),
        # not asset fetches (static js/css/img).
        path = resp.url.split(base_url, 1)[-1] if base_url in resp.url else resp.url
        if not (
            "/api/" in path or "/pages/" in path or path.startswith("/api/") or "/portal/" in path
        ):
            return
        result.xhr_calls += 1
        if resp.status >= 400:
            result.xhr_4xx_5xx += 1
            result.network_failures.append(
                {"url": path[:200], "status": resp.status, "method": resp.request.method}
            )

    def on_requestfailed(req: Request) -> None:
        # Tunnel-only Grafana iframe blocks aren't real failures.
        if tunnel and "/grafana/" in req.url and "sibyl.oldham.io" in req.url:
            return
        # ERR_ABORTED fires when the page navigates away mid-fetch — common
        # because the audit's cache-bust + App.navigate() flow reloads the
        # SPA shell and immediately re-routes, aborting in-flight initial
        # fetches. Audit-flow artifact, not a dashboard bug.
        if (req.failure or "").endswith("net::ERR_ABORTED"):
            return
        result.network_failures.append(
            {"url": req.url[:200], "status": 0, "method": req.method, "failure": req.failure}
        )

    page.on("console", on_console)
    page.on("pageerror", on_pageerror)
    page.on("response", on_response)
    page.on("requestfailed", on_requestfailed)

    # Listeners are closures over `result` and outlive this function unless
    # we detach them, so subsequent pages would leak events into an already-
    # finalized `result`. The first run showed 6 ok / 0 warn / 4 error in
    # the rollup vs 7 ok / 1 warn / 2 error in the per-page log because of
    # exactly this leak. Detach in the finally block.
    listeners_to_detach = (
        ("console", on_console),
        ("pageerror", on_pageerror),
        ("response", on_response),
        ("requestfailed", on_requestfailed),
    )

    t0 = time.monotonic()
    try:
        # Force a hard reload on the SPA shell so per-page state doesn't
        # leak across captures (in-flight fetches, dirty WS subscriptions).
        # Then call App.navigate(name) — same code path as a topbar click.
        page.goto(
            f"{base_url.rstrip('/')}/?_audit={int(time.time() * 1000)}",
            wait_until="domcontentloaded",
            timeout=15000,
        )
        # The shell installs window.SibylPortal during init(). Wait for it.
        page.wait_for_function(
            "() => !!(window.SibylPortal && typeof window.SibylPortal.navigate === 'function')",
            timeout=5000,
        )
        # CRITICAL: wait for the initial route (App.init() calls navigate('live')
        # by default unless hash is set) to finish loading. If we call
        # App.navigate(name) too early, the in-flight initial fetch races
        # ours and whichever completes last wins — and live's fetch is
        # usually faster, so we'd screenshot live for every page.
        try:
            page.wait_for_function(
                """() => {
                    const r = document.getElementById('page-root');
                    if (!r) return false;
                    const t = r.innerText || '';
                    return !t.startsWith('Loading') && t.length > 50;
                }""",
                timeout=5000,
            )
        except PlaywrightError:
            pass  # initial route never settled — proceed and let next wait surface it
        # Now navigate to the target page — UNLESS the SPA has ALREADY settled on
        # it. App.init() auto-navigates to its default route on the hash-less
        # `/?_audit=…` goto above, so for that route a re-navigate collides with
        # the still-settling nav and destroys Playwright's execution context
        # mid-evaluate ("Execution context was destroyed") — a harness artifact
        # that graded the healthy `live` page a hard `error`. Ask the app which
        # route it is on (robust if the default ever changes) rather than
        # hard-coding it; on any read failure, fall back to navigating.
        try:
            current_page = page.evaluate(
                "() => (window.SibylPortal && window.SibylPortal.state"
                " && window.SibylPortal.state.page) || null"
            )
        except PlaywrightError:
            current_page = None
        if current_page != page_name:
            page.evaluate(f"window.SibylPortal.navigate({json.dumps(page_name)})")
        # The navigate() call sets innerHTML to "Loading <page>…" THEN fetches.
        # Wait for the router placeholder to clear AND every per-panel loading
        # skeleton to be gone — not just "a render attempt completed" (see
        # _settle_predicate_js).
        settle_ok = False
        try:
            page.wait_for_function(_settle_predicate_js(page_name), timeout=settle_ms)
            settle_ok = True
        except PlaywrightError:
            # NOT a soft warning: if the skeletons never cleared, every
            # assertion and every pixel below is about a half-rendered page.
            n = _count_loading_markers(page.evaluate("document.body.innerText"))
            result.page_errors.append(
                f"page-root never settled within {settle_ms}ms "
                f"(still showing {n} loading skeleton(s) or empty)"
            )
        # In-page XHR settle. Honour settle_ms — a hardcoded 2000ms silently
        # truncated every page with an endpoint slower than ~2.25s
        # (validator_progress is 2.87s).
        try:
            page.wait_for_load_state("networkidle", timeout=settle_ms)
        except PlaywrightError:
            if settle_ok:
                # 2026-07-17 panel review: the settle predicate already proved
                # the page rendered real content (skeletons gone) — a single
                # slow/long-poll request outliving settle_ms cannot prove
                # quiescence, but it is not proof of a broken page either.
                # Demoted to a warning so it can't page as an error (a shared
                # ~14s slow request flipped 9/23 otherwise-healthy pages to
                # "error" in the same sweep). Message says "content settled" —
                # NOT "mid-load" — so an operator isn't sent chasing a broken
                # page that actually rendered.
                result.page_warnings.append(
                    f"network not idle within {settle_ms}ms after content settled — "
                    "cannot prove quiescence (slow/long-poll request)"
                )
            else:
                # Settle predicate ALSO failed — this is a genuine mid-load
                # capture, not settled-but-noisy. Stays a page_errors entry so
                # severity() can never call it anything but "error".
                result.page_errors.append(
                    f"network never idled within {settle_ms}ms — capture may be mid-load"
                )
        page.wait_for_timeout(250)  # RAF-driven chart paints
        # WS-1a: per-element DOM assertions, run AFTER content settles +
        # RAF paint pause to avoid false negatives from in-flight widgets.
        if assertions:
            _run_assertions(page, assertions, result)
    except Exception as exc:  # noqa: BLE001
        result.page_errors.append(f"navigation failed: {exc}")
    finally:
        result.load_time_ms = int((time.monotonic() - t0) * 1000)
        for event, fn in listeners_to_detach:
            try:
                page.remove_listener(event, fn)
            except Exception:  # noqa: BLE001 — listener already gone is fine
                pass

    # ── artifacts ──
    shot = out_dir / f"{page_name}.png"
    try:
        page.screenshot(path=str(shot), full_page=True)
        result.screenshot_path = shot.name
    except Exception as exc:  # noqa: BLE001
        result.page_errors.append(f"screenshot failed: {exc}")

    try:
        text = page.evaluate("document.body.innerText || ''")
        # Strip tab-like whitespace runs so the diff stays readable.
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        result.visible_chars = len(text)
        text_path = out_dir / f"{page_name}.txt"
        text_path.write_text(text, encoding="utf-8")
        result.text_path = text_path.name
    except Exception as exc:  # noqa: BLE001
        result.page_errors.append(f"text extract failed: {exc}")

    try:
        html = page.content()
        html_path = out_dir / f"{page_name}.html"
        html_path.write_text(html, encoding="utf-8")
        result.html_path = html_path.name
    except Exception as exc:  # noqa: BLE001
        result.page_errors.append(f"html extract failed: {exc}")

    # Per-page raw artifacts (separate file so the index.json stays small).
    detail_path = out_dir / f"{page_name}.detail.json"
    detail_path.write_text(
        json.dumps(
            {
                "url": url,
                "console": result.console,
                "page_errors": result.page_errors,
                "page_warnings": result.page_warnings,
                "network_failures": result.network_failures,
                "load_time_ms": result.load_time_ms,
                "xhr_calls": result.xhr_calls,
                "visible_chars": result.visible_chars,
                "assertions_run": result.assertions_run,
                "assertion_failures": result.assertion_failures,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return result


# ─── Summary rendering ────────────────────────────────────────────────


def _render_index_html(out_dir: Path, results: list[PageResult], meta: dict[str, Any]) -> None:
    sev_color = {
        "ok": "#1a4d1a",
        "warn": "#665522",
        "error": "#7a1a1a",
        "skip": "#444",
        "incomplete": "#553a66",
    }
    rows = []
    for r in results:
        d = r.to_dict()
        sev = d["severity"]
        thumb = (
            f'<img src="{r.screenshot_path}" loading="lazy" '
            f'style="max-width:100%;border:2px solid {sev_color[sev]};">'
            if r.screenshot_path
            else "<em>no screenshot</em>"
        )
        details = (
            f'<a href="{r.page}.detail.json">json</a> · '
            f'<a href="{r.text_path}">text</a> · '
            f'<a href="{r.html_path}">html</a>'
            if r.text_path
            else "—"
        )
        rows.append(
            f"""
        <tr>
          <td><strong>{r.page}</strong><br/><span class="sev sev-{sev}">{sev}</span></td>
          <td>{r.load_time_ms} ms<br/>{d["xhr_calls"]} XHR · {d["xhr_4xx_5xx"]} 4xx/5xx</td>
          <td>err: {d["console_errors"]} · warn: {d["console_warnings"]}<br/>
              page-err: {d["page_errors"]} · net-fail: {d["network_failures"]}<br/>
              text: {d["visible_chars"]} chars</td>
          <td><a href="#{r.page}-shot">screenshot</a> · {details}</td>
        </tr>
        <tr id="{r.page}-shot"><td colspan="4">{thumb}</td></tr>
        """
        )
    body = "\n".join(rows)
    auth_status = (
        "key set"
        if meta["api_key_set"]
        else "<strong style='color:#f99'>no key — XHR will 401</strong>"
    )
    html = f"""<!doctype html><meta charset="utf-8">
<title>Sibyl dashboard visual audit — {meta["timestamp"]}</title>
<style>
  body {{ font: 13px/1.4 -apple-system, BlinkMacSystemFont, sans-serif;
          background:#111; color:#ddd; margin: 1em; max-width: 1400px; }}
  h1 {{ font-size: 1.4em; }}
  .meta {{ color:#888; font-size: 11px; }}
  table {{ border-collapse: collapse; width: 100%; margin-top: 1em; }}
  td {{ padding: 8px; border-top: 1px solid #333; vertical-align: top; }}
  td:first-child {{ width: 100px; }}
  td:nth-child(2),td:nth-child(3) {{ width: 200px; }}
  .sev {{ display:inline-block; padding: 1px 6px; border-radius: 3px;
          font-size: 11px; font-weight: bold; text-transform: uppercase; }}
  .sev-ok    {{ background:#1a4d1a; color:#cfc; }}
  .sev-warn  {{ background:#665522; color:#fec; }}
  .sev-error {{ background:#7a1a1a; color:#fcc; }}
  .sev-skip  {{ background:#444;    color:#bbb; }}
  .sev-incomplete {{ background:#553a66; color:#ecf; }}
  a {{ color: #6cf; text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  img {{ border-radius: 3px; margin-top: 6px; }}
</style>
<h1>Sibyl dashboard visual audit</h1>
<div class="meta">
  <strong>{meta["timestamp"]}</strong> ·
  base: <code>{meta["base_url"]}</code> ·
  auth: {auth_status} ·
  pages: {len(results)} ·
  errors: {meta["totals"]["error"]} · warnings: {meta["totals"]["warn"]} ·
  ok: {meta["totals"]["ok"]} · skipped: {meta["totals"]["skip"]} ·
  incomplete: {meta["totals"].get("incomplete", 0)}
</div>
<table>
  <thead><tr><th>page</th><th>load</th><th>findings</th><th>artifacts</th></tr></thead>
  <tbody>{body}</tbody>
</table>
"""
    (out_dir / "index.html").write_text(html, encoding="utf-8")


# ─── Main ──────────────────────────────────────────────────────────────


# ─── Baseline diffing (WS-1b) ──────────────────────────────────────────


# "skip" and "incomplete" are negative-ranked: neither is a real severity on
# the ok→warn→error ladder, so the diff never treats them as a regression. An
# "incomplete" page (connection-refused — dashboard restarting mid-sweep) is
# additionally excluded explicitly in _diff_run_vs_baseline so it can't even
# register as a spurious improvement.
SEVERITY_RANK = {"ok": 0, "warn": 1, "error": 2, "skip": -1, "incomplete": -1}


def _read_baseline_summary(baseline_dir: Path | None) -> dict[str, Any] | None:
    """Read summary.json from a prior audit run. None if missing/unparseable."""
    if baseline_dir is None or not baseline_dir.is_dir():
        return None
    p = baseline_dir / "summary.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        return None
    # json.loads returns Any — a summary.json holding a list/str would flow
    # untyped into _diff_run_vs_baseline's dict indexing. Non-dict ⇒ treat
    # as no baseline (same as unparseable).
    return data if isinstance(data, dict) else None


def _diff_run_vs_baseline(current: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    """Compute per-page severity delta + supporting metrics.

    Returns a dict with:
      - regressions: pages whose severity worsened (ok→warn, warn→error, etc.)
      - improvements: pages whose severity improved
      - incomplete_pages: pages excluded from the comparison because either
        side was "incomplete" (connection-refused — dashboard restarting
        mid-sweep). These are NEVER counted as regressions: a restart must not
        masquerade as a wall of ok→error regressions.
      - new_pages: pages in current but not baseline
      - dropped_pages: pages in baseline but not current
      - load_time_outliers: pages where load_time_ms grew >50% AND >1000ms
        (catches a "still ok but suddenly slow" class of regression)
    """
    cur_pages = {p["page"]: p for p in current.get("pages") or []}
    base_pages = {p["page"]: p for p in baseline.get("pages") or []}
    regressions: list[dict[str, Any]] = []
    improvements: list[dict[str, Any]] = []
    incomplete_pages: list[str] = []
    new_pages: list[str] = []
    dropped_pages: list[str] = []
    load_outliers: list[dict[str, Any]] = []

    for name, cur in cur_pages.items():
        base = base_pages.get(name)
        if base is None:
            new_pages.append(name)
            continue
        # A page is "incomplete" when its only failure was connection-refused
        # (the dashboard was down/restarting mid-sweep — it never loaded). Such
        # a page was never reached, so a clean before/after comparison is
        # impossible: exclude it from regressions AND improvements rather than
        # let it register as a bogus ok→error regression (2026-06-09 incident).
        if "incomplete" in (cur.get("severity"), base.get("severity")):
            incomplete_pages.append(name)
            continue
        cs = SEVERITY_RANK.get(cur.get("severity", "ok"), 0)
        bs = SEVERITY_RANK.get(base.get("severity", "ok"), 0)
        if cs > bs:
            regressions.append(
                {
                    "page": name,
                    "from": base.get("severity"),
                    "to": cur.get("severity"),
                    "load_time_delta_ms": cur.get("load_time_ms", 0) - base.get("load_time_ms", 0),
                    "assertions_failed_delta": cur.get("assertions_failed", 0)
                    - base.get("assertions_failed", 0),
                    "console_errors_delta": cur.get("console_errors", 0)
                    - base.get("console_errors", 0),
                }
            )
        elif cs < bs:
            improvements.append(
                {
                    "page": name,
                    "from": base.get("severity"),
                    "to": cur.get("severity"),
                }
            )

        # Load-time outlier check (independent of severity ladder).
        cur_lt = cur.get("load_time_ms", 0)
        base_lt = base.get("load_time_ms", 0)
        if base_lt > 0 and cur_lt > 1000 and cur_lt > base_lt * 1.5:
            load_outliers.append(
                {
                    "page": name,
                    "baseline_ms": base_lt,
                    "current_ms": cur_lt,
                    "delta_pct": int((cur_lt - base_lt) * 100 / base_lt),
                }
            )

    for name in base_pages:
        if name not in cur_pages:
            dropped_pages.append(name)

    return {
        "baseline_timestamp": baseline.get("timestamp"),
        "current_timestamp": current.get("timestamp"),
        "regressions": regressions,
        "improvements": improvements,
        "incomplete_pages": incomplete_pages,
        "new_pages": new_pages,
        "dropped_pages": dropped_pages,
        "load_time_outliers": load_outliers,
    }


def _write_baseline_symlink(out_dir: Path, audit_root: Path) -> None:
    """Point ``<audit_root>/baseline`` at the just-completed run.

    Implemented as a symlink so old runs remain on disk and are still
    diffable via ``--baseline <ts>`` if needed. Replaces any existing
    symlink/dir at the same path.
    """
    baseline_link = audit_root / "baseline"
    try:
        if baseline_link.is_symlink():
            baseline_link.unlink()
        elif baseline_link.is_dir():
            import shutil

            shutil.rmtree(baseline_link)
        baseline_link.symlink_to(out_dir.resolve(), target_is_directory=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[audit] WARNING: failed to update baseline symlink: {exc}", file=sys.stderr)


# ─── Health gating (restart-aware sweep) ───────────────────────────────

# Marker emitted to stderr when the dashboard goes unreachable mid-sweep and
# does not recover within the restart window. ``dashboard_audit_runner.sh``
# greps for this exact substring to send ONE distinct "unreachable" alert
# instead of parsing the (bogus, connection-refused) per-page regressions.
# Keep the literal in sync with the runner.
UNREACHABLE_MARKER = "DASHBOARD UNREACHABLE MID-AUDIT"

# Total budget to wait for a mid-sweep restart to recover before giving up on
# the whole sweep. A migration-bearing deploy can take well over one stop+start
# window, so we POLL (every RESTART_PROBE_INTERVAL_S) up to this budget and
# resume the sweep the instant the socket returns — a fixed single 45s wait used
# to false-alarm "unreachable" on any deploy slower than 45s (re-audit
# 2026-06-10). Env-overridable for slower hosts.
RESTART_RETRY_WAIT_S = int(os.environ.get("SIBYL_AUDIT_RESTART_WAIT_S", "150"))
RESTART_PROBE_INTERVAL_S = 5


def _dashboard_reachable(base_url: str, timeout_s: float = 5.0) -> bool:
    """True if ``{base_url}/health`` answers at all, False on a refused socket.

    We care about *connection-refused* (the dashboard process is down or
    restarting), NOT the health payload — a 5xx still means the socket is up,
    so the sweep can proceed. Mirrors the runner's pre-flight ``curl /health``,
    which likewise ignores the HTTP status code. Stdlib urllib only (the audit
    already drives its own browser; no extra dependency needed here).
    """
    health_url = base_url.rstrip("/") + "/health"
    try:
        urllib.request.urlopen(health_url, timeout=timeout_s).close()  # noqa: S310 — fixed http(s) URL
        return True
    except urllib.error.HTTPError:
        return True  # got an HTTP response → socket is up → reachable
    except Exception:  # noqa: BLE001 — URLError / ConnectionRefused / timeout → down
        return False


def _ensure_reachable_or_wait(base_url: str, *, wait_s: int = RESTART_RETRY_WAIT_S) -> bool:
    """Health-gate a navigation, polling until the dashboard recovers.

    Returns True if the dashboard is reachable now, or becomes reachable within
    ``wait_s`` (probing every ``RESTART_PROBE_INTERVAL_S``). Returns False only
    if it is still unreachable after the full budget — the caller should then
    abort the sweep and emit ``UNREACHABLE_MARKER`` rather than record a
    connection-refused page error for every remaining page.

    Polling (vs a single fixed sleep) means a deploy that takes longer than one
    restart window still resumes the sweep the moment the socket returns,
    instead of false-alarming after a hard-coded wait.
    """
    if _dashboard_reachable(base_url):
        return True
    print(
        f"[audit] dashboard unreachable (connection refused) — polling up to {wait_s}s "
        f"(every {RESTART_PROBE_INTERVAL_S}s) for the restart to recover…",
        file=sys.stderr,
        flush=True,
    )
    attempts = max(1, wait_s // RESTART_PROBE_INTERVAL_S)
    for _ in range(attempts):
        time.sleep(RESTART_PROBE_INTERVAL_S)
        if _dashboard_reachable(base_url):
            return True
    return False


def _resolve_api_key(args_key: str | None) -> str | None:
    if args_key:
        return args_key
    for env_var in ("SIBYL_DASHBOARD_KEY", "SIBYL_DASHBOARD_TOKEN", "SIBYL_DASHBOARD_ADMIN_KEY"):
        v = os.environ.get(env_var, "").strip()
        if v:
            return v
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base-url", default="http://127.0.0.1:8272")
    ap.add_argument(
        "--pages",
        default=",".join(DEFAULT_PAGES),
        help=f"comma-separated subset of {','.join(DEFAULT_PAGES)} (or 'all')",
    )
    ap.add_argument(
        "--api-key", default=None, help="Bearer token; defaults to SIBYL_DASHBOARD_KEY/TOKEN env"
    )
    ap.add_argument(
        "--out",
        default="data/dashboard-audit",
        help="output root; a timestamped subdir is created under this",
    )
    ap.add_argument("--settle-ms", type=int, default=4000, help="max wait for networkidle per page")
    ap.add_argument("--viewport-width", type=int, default=1920)
    ap.add_argument("--viewport-height", type=int, default=1080)
    ap.add_argument(
        "--headed", action="store_true", help="run in headed mode for debugging (default headless)"
    )
    ap.add_argument(
        "--assertions",
        default="configs/dashboard_visual_assertions.yml",
        help="YAML manifest of per-page DOM assertions (set to empty string to disable)",
    )
    ap.add_argument(
        "--baseline",
        default=None,
        help="path to a prior audit dir for severity-diff (default: <out>/baseline if present)",
    )
    ap.add_argument(
        "--no-baseline-diff",
        action="store_true",
        help="skip baseline diff even if <out>/baseline exists",
    )
    ap.add_argument(
        "--write-baseline",
        action="store_true",
        help="after audit, point <out>/baseline at this run (used by hourly audit timer)",
    )
    args = ap.parse_args()

    pages = (
        DEFAULT_PAGES
        if args.pages.lower() == "all"
        else [p.strip() for p in args.pages.split(",") if p.strip()]
    )
    api_key = _resolve_api_key(args.api_key)
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_dir = Path(args.out) / ts
    out_dir.mkdir(parents=True, exist_ok=True)
    assertions_by_page = _load_assertions(Path(args.assertions)) if args.assertions else {}
    n_assert = sum(len(v) for v in assertions_by_page.values())

    print(f"[audit] base={args.base_url} pages={','.join(pages)} out={out_dir}", file=sys.stderr)
    if n_assert:
        print(
            f"[audit] {n_assert} DOM assertions loaded from {args.assertions} "
            f"({len(assertions_by_page)} pages covered)",
            file=sys.stderr,
        )
    if not api_key:
        print(
            "[audit] NO API KEY — XHR endpoints will return 401. Pass --api-key or set "
            "SIBYL_DASHBOARD_KEY env. Static shell will still render.",
            file=sys.stderr,
        )

    results: list[PageResult] = []
    sweep_aborted = False
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not args.headed)
        context = browser.new_context(
            viewport={"width": args.viewport_width, "height": args.viewport_height},
            ignore_https_errors=True,
        )
        page = context.new_page()
        _seed_storage(page, api_key)
        # Health-gate the seeding visit too — a restart can land between the
        # runner's pre-flight curl and here. Wait out the restart window once
        # before declaring the dashboard down.
        if not _ensure_reachable_or_wait(args.base_url):
            print(
                f"[audit] {UNREACHABLE_MARKER}: dashboard did not recover within "
                f"{RESTART_RETRY_WAIT_S}s before any page loaded — aborting sweep.",
                file=sys.stderr,
            )
            browser.close()
            return 0
        # Visit "/" once so localStorage gets set on the right origin.
        try:
            page.goto(args.base_url.rstrip("/") + "/", wait_until="domcontentloaded", timeout=10000)
        except Exception as exc:  # noqa: BLE001
            # The health gate passed a moment ago; a refusal here means the
            # dashboard dropped in the sub-second TOCTOU window. Treat it the
            # same as the abort path (one distinct "unreachable" alert) instead
            # of rc=1, which the runner reports as "audit script crashed".
            if CONNECTION_REFUSED_MARKER in str(exc):
                print(
                    f"[audit] {UNREACHABLE_MARKER}: base URL refused during seed goto.",
                    file=sys.stderr,
                )
                browser.close()
                return 0
            print(f"[audit] base URL unreachable: {exc}", file=sys.stderr)
            browser.close()
            return 1

        for name in pages:
            # Health-gate every navigation. A dashboard restart mid-sweep would
            # otherwise record net::ERR_CONNECTION_REFUSED for every remaining
            # page and fire a wall of bogus ok→error regressions (2026-06-09
            # 20:02 EDT). Tolerate one restart window; if still down, abort the
            # sweep and let the runner send ONE distinct "unreachable" alert.
            if not _ensure_reachable_or_wait(args.base_url):
                print(
                    f"[audit] {UNREACHABLE_MARKER}: dashboard did not recover within "
                    f"{RESTART_RETRY_WAIT_S}s before page '{name}' — aborting sweep after "
                    f"{len(results)} page(s).",
                    file=sys.stderr,
                )
                sweep_aborted = True
                break
            print(f"[audit] {name} …", file=sys.stderr, flush=True)
            r = _capture_page(
                page,
                base_url=args.base_url,
                page_name=name,
                out_dir=out_dir,
                settle_ms=args.settle_ms,
                assertions=assertions_by_page.get(name),
            )
            results.append(r)
            d = r.to_dict()
            assert_str = (
                f" assert={d['assertions_run'] - d['assertions_failed']}/{d['assertions_run']}"
                if d["assertions_run"]
                else ""
            )
            print(
                f"[audit]   {name:12s} {d['severity']:5s} {d['load_time_ms']:>5d}ms "
                f"xhr={d['xhr_calls']:>3d} 4xx/5xx={d['xhr_4xx_5xx']:>2d} "
                f"console-err={d['console_errors']} text={d['visible_chars']}{assert_str}",
                file=sys.stderr,
            )
            for fail in r.assertion_failures[:3]:
                print(f"[audit]     FAIL: {fail}", file=sys.stderr)
            if len(r.assertion_failures) > 3:
                print(
                    f"[audit]     ... +{len(r.assertion_failures) - 3} more failures",
                    file=sys.stderr,
                )

        browser.close()

    totals = {"ok": 0, "warn": 0, "error": 0, "skip": 0, "incomplete": 0}
    for r in results:
        totals[r.severity()] = totals.get(r.severity(), 0) + 1

    summary = {
        "timestamp": ts,
        "base_url": args.base_url,
        "api_key_set": bool(api_key),
        "totals": totals,
        "pages": [r.to_dict() for r in results],
    }

    # WS-1b: baseline diff. Auto-detect <out>/baseline if --baseline not
    # passed and --no-baseline-diff not set.
    audit_root = Path(args.out)
    baseline_dir: Path | None = None
    if args.baseline:
        baseline_dir = Path(args.baseline)
    elif not args.no_baseline_diff:
        candidate = audit_root / "baseline"
        if candidate.is_dir():
            baseline_dir = candidate
    baseline_summary = _read_baseline_summary(baseline_dir)
    diff: dict[str, Any] | None = None
    if baseline_summary is not None:
        diff = _diff_run_vs_baseline(summary, baseline_summary)
        summary["diff_vs_baseline"] = diff

    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    _render_index_html(out_dir, results, summary)

    # Never promote a partial (aborted) run to baseline — it would poison
    # future diffs with dropped/incomplete pages.
    if args.write_baseline and not sweep_aborted:
        _write_baseline_symlink(out_dir, audit_root)
        print(f"[audit] baseline → {out_dir.name}", file=sys.stderr)

    print(file=sys.stderr)
    print(f"[audit] DONE. {totals}", file=sys.stderr)
    # Sweep aborted mid-run (dashboard unreachable): emit the single distinct
    # marker the runner greps for, and skip per-page regression output entirely
    # — the unreached pages are "dropped", not "regressed", and any captured
    # connection-refused page is "incomplete", so there is nothing real to
    # report. This is what turns 13 bogus regressions into one honest alert.
    if sweep_aborted:
        print(
            f"[audit] {UNREACHABLE_MARKER} — sweep aborted after {len(results)} "
            "page(s); emitting one distinct alert instead of per-page regressions.",
            file=sys.stderr,
        )
        print(f"[audit] open {out_dir / 'index.html'}", file=sys.stderr)
        return 0
    if diff is not None:
        regs = diff["regressions"]
        imps = diff["improvements"]
        outliers = diff["load_time_outliers"]
        if regs:
            print(
                f"[audit] REGRESSIONS vs baseline ({diff['baseline_timestamp']}): {len(regs)}",
                file=sys.stderr,
            )
            for r in regs:
                print(
                    f"  • {r['page']:12} {r['from']} → {r['to']}  "
                    f"(load Δ{r['load_time_delta_ms']:+d}ms, "
                    f"assert-fail Δ{r['assertions_failed_delta']:+d}, "
                    f"console-err Δ{r['console_errors_delta']:+d})",
                    file=sys.stderr,
                )
        if outliers:
            print(f"[audit] LOAD-TIME OUTLIERS: {len(outliers)}", file=sys.stderr)
            for o in outliers:
                print(
                    f"  • {o['page']:12} {o['baseline_ms']}ms → {o['current_ms']}ms "
                    f"(+{o['delta_pct']}%)",
                    file=sys.stderr,
                )
        if imps:
            print(f"[audit] improvements vs baseline: {len(imps)}", file=sys.stderr)
        if not (regs or outliers or imps):
            print("[audit] no severity changes vs baseline", file=sys.stderr)
    print(f"[audit] open {out_dir / 'index.html'}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
