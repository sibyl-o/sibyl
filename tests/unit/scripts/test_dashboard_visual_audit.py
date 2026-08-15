"""Tests for ``scripts/dashboard_visual_audit.py``.

Audit 2026-05-22 (5th-pass dashboard audit) found ``DEFAULT_PAGES`` had drifted
behind the filesystem: 5 pages (paper-soak, paper-trading, prs, sports,
tomorrow) had shipped without a registry update, so the hourly Telegram audit
couldn't regress them. The fix made ``DEFAULT_PAGES`` derived; this test
guards against the inverse — derivation breaking and silently shrinking the
audited surface.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PORTAL_DIR = _REPO_ROOT / "src" / "sibyl" / "monitoring" / "static" / "portal"
_PAGES_DIR = _PORTAL_DIR / "pages"
_ASSERTIONS_YML = _REPO_ROOT / "configs" / "dashboard_visual_assertions.yml"


def _expected_pages_sorted_pinned() -> list[str]:
    pages = sorted(p.stem for p in _PAGES_DIR.glob("*.html"))
    pinned = "live"
    if pinned in pages:
        pages.remove(pinned)
        return [pinned, *pages]
    return pages


@pytest.fixture
def visual_audit_module(monkeypatch):
    """Import ``dashboard_visual_audit`` with playwright stubbed.

    Playwright is a visual-audit-only extra; CI's unit-tests stage doesn't
    install it. Stub the import so the module loads with its DEFAULT_PAGES
    derivation intact.
    """
    fake_playwright = MagicMock()
    fake_playwright.sync_api = MagicMock(
        ConsoleMessage=MagicMock,
        Page=MagicMock,
        Request=MagicMock,
        Response=MagicMock,
        sync_playwright=MagicMock(),
        Error=Exception,
    )
    monkeypatch.setitem(sys.modules, "playwright", fake_playwright)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_playwright.sync_api)
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    try:
        import importlib

        if "dashboard_visual_audit" in sys.modules:
            del sys.modules["dashboard_visual_audit"]
        return importlib.import_module("dashboard_visual_audit")
    finally:
        sys.path.pop(0)


def test_default_pages_matches_filesystem(visual_audit_module) -> None:
    """Every ``pages/*.html`` is covered by the visual-audit registry."""
    assert visual_audit_module.DEFAULT_PAGES == _expected_pages_sorted_pinned(), (
        "DEFAULT_PAGES drifted from pages/*.html — derivation broken?"
    )


def test_pages_directory_has_pages() -> None:
    """Sanity: the pages directory exists and has > 10 page fragments."""
    found = list(_PAGES_DIR.glob("*.html"))
    assert len(found) >= 10, f"expected ≥10 page fragments under {_PAGES_DIR}, got {len(found)}"


# ─── Connection-refused → "incomplete" classification (2026-06-09 incident) ──
#
# A post-merge sibyl-dashboard restart landed mid-sweep; 13 pages recorded
# net::ERR_CONNECTION_REFUSED in 4-19ms and the hourly audit fired a
# 15-regression Telegram alert with zero real regressions. The harness now
# classifies a connection-refused-only page as "incomplete" (not "error") and
# excludes it from the regression count.


def _detail(page_errors: list[str], network_failures: list[dict] | None = None) -> dict:
    """A per-page ``*.detail.json`` payload, shaped like the real artifact
    (e.g. gmk data/dashboard-audit/<ts>/festina.detail.json)."""
    return {
        "url": "http://127.0.0.1:8271/  (#festina via App.navigate)",
        "console": [],
        "page_errors": page_errors,
        "network_failures": network_failures or [],
        "load_time_ms": 12,
        "xhr_calls": 0,
        "visible_chars": 0,
        "assertions_run": 0,
        "assertion_failures": [],
    }


# The exact failure shape the incident produced: page.goto() raised while the
# dashboard socket was refused mid-restart.
_CONN_REFUSED_ERR = (
    "navigation failed: Page.goto: net::ERR_CONNECTION_REFUSED at "
    "http://127.0.0.1:8271/?_audit=1749513776123\n"
    'Call log:\n  - navigating to "http://127.0.0.1:8271/?_audit=1749513776123"'
)


def test_classify_connection_refused_detail_is_incomplete(visual_audit_module, tmp_path) -> None:
    """A detail.json whose only page_error is ERR_CONNECTION_REFUSED must
    classify "incomplete", not "error" (the core fix)."""
    mod = visual_audit_module
    detail = _detail([_CONN_REFUSED_ERR])
    # Round-trip through a real file to mirror the on-disk artifact path.
    p = tmp_path / "festina.detail.json"
    p.write_text(json.dumps(detail, indent=2), encoding="utf-8")
    loaded = json.loads(p.read_text(encoding="utf-8"))
    assert mod.classify_page_detail(loaded) == "incomplete"


def test_classify_real_page_error_is_error(visual_audit_module) -> None:
    """A genuine page error (not connection-refused) still classifies "error"."""
    mod = visual_audit_module
    detail = _detail(["Uncaught TypeError: Cannot read properties of undefined (reading 'map')"])
    assert mod.classify_page_detail(detail) == "error"


def test_classify_never_settled_without_refusal_is_error(visual_audit_module) -> None:
    """A settle timeout with NO connection-refused is a genuine hang → error
    (the page really failed to load, not a restart)."""
    mod = visual_audit_module
    detail = _detail(["page-root never settled within 4000ms (still showing 'Loading…')"])
    assert mod.classify_page_detail(detail) == "error"


def test_classify_mid_fetch_refusal_is_incomplete(visual_audit_module) -> None:
    """The re-audit 2026-06-10 case: a per-page DATA fetch is refused mid-sweep
    (recorded in network_failures), so the page never settles (a page_errors
    'never settled' string, NOT a refusal string). This must classify
    "incomplete", not "error" — it was the phantom-regression the PR set out to
    kill, just via the fetch path instead of the goto path."""
    mod = visual_audit_module
    detail = _detail(
        page_errors=["page-root never settled within 4000ms (still showing 'Loading…')"],
        network_failures=[{"url": "/api/portal/festina", "failure": "net::ERR_CONNECTION_REFUSED"}],
    )
    assert mod.classify_page_detail(detail) == "incomplete"


def test_classify_bare_network_refusal_is_incomplete(visual_audit_module) -> None:
    """A refused fetch with no page errors at all (page settled from cache) is
    still incomplete — the server refused the socket, so the page's data is
    suspect; never a clean 'ok'."""
    mod = visual_audit_module
    detail = _detail(
        page_errors=[],
        network_failures=[{"url": "/api/portal/x", "failure": "net::ERR_CONNECTION_REFUSED"}],
    )
    assert mod.classify_page_detail(detail) == "incomplete"


def test_classify_real_error_plus_network_refusal_is_error(visual_audit_module) -> None:
    """A genuine JS error alongside a network refusal is still error — a real
    bug is never hidden behind a restart."""
    mod = visual_audit_module
    detail = _detail(
        page_errors=["Uncaught TypeError: boom"],
        network_failures=[{"url": "/api/x", "failure": "net::ERR_CONNECTION_REFUSED"}],
    )
    assert mod.classify_page_detail(detail) == "error"


def test_severity_incomplete_for_mid_fetch_refusal(visual_audit_module) -> None:
    """PageResult.severity() consults network_failures too: a never-settled page
    with a refused fetch rolls up to 'incomplete', not 'error'."""
    mod = visual_audit_module
    r = mod.PageResult(
        page="festina",
        url="x",
        page_errors=["page-root never settled within 4000ms (still showing 'Loading…')"],
        network_failures=[{"url": "/api/portal/festina", "failure": "net::ERR_CONNECTION_REFUSED"}],
    )
    assert r.severity() == "incomplete"


def test_classify_no_page_errors_is_ok(visual_audit_module) -> None:
    mod = visual_audit_module
    assert mod.classify_page_detail(_detail([])) == "ok"


def test_classify_mixed_errors_is_error_not_incomplete(visual_audit_module) -> None:
    """Connection-refused PLUS a real error is "error" — only an all-refused
    page is incomplete, so a real regression hidden behind a flake isn't lost."""
    mod = visual_audit_module
    detail = _detail([_CONN_REFUSED_ERR, "screenshot failed: Timeout 30000ms exceeded"])
    assert mod.classify_page_detail(detail) == "error"


# The nav-race string the audit harness records when a client redirect/reload
# destroys Playwright's execution context mid-evaluate (the `live` ok→error flake).
_NAV_RACE_ERR = (
    "navigation failed: Page.evaluate: Execution context was destroyed, "
    "most likely because of a navigation."
)


def test_classify_nav_race_only_is_incomplete(visual_audit_module) -> None:
    """A page whose ONLY error is the harness navigation race is "incomplete"
    (excluded from regression counting), not "error" — this is the `live`
    ok→error flake, where /api/portal/live actually serves 200."""
    mod = visual_audit_module
    assert mod.classify_page_detail(_detail([_NAV_RACE_ERR])) == "incomplete"


def test_classify_nav_race_plus_real_error_is_error(visual_audit_module) -> None:
    """A genuine JS error alongside a nav-race is still "error" — the harness
    filter must never mask a real regression."""
    mod = visual_audit_module
    detail = _detail([_NAV_RACE_ERR, "Uncaught TypeError: boom"])
    assert mod.classify_page_detail(detail) == "error"


def test_severity_nav_race_only_is_incomplete(visual_audit_module) -> None:
    """PageResult.severity() rolls a nav-race-only page up to 'incomplete'."""
    mod = visual_audit_module
    r = mod.PageResult(page="live", url="x", page_errors=[_NAV_RACE_ERR])
    assert r.severity() == "incomplete"


def test_severity_incomplete_for_connection_refused(visual_audit_module) -> None:
    """PageResult.severity() rolls a connection-refused-only page up to
    "incomplete" and surfaces it through to_dict()."""
    mod = visual_audit_module
    r = mod.PageResult(page="festina", url="x", page_errors=[_CONN_REFUSED_ERR])
    assert r.severity() == "incomplete"
    assert r.to_dict()["severity"] == "incomplete"


def test_severity_error_for_real_page_error(visual_audit_module) -> None:
    mod = visual_audit_module
    r = mod.PageResult(page="models", url="x", page_errors=["text extract failed: boom"])
    assert r.severity() == "error"


def test_diff_excludes_incomplete_from_regressions(visual_audit_module) -> None:
    """A page that went incomplete (connection-refused) is NOT a regression,
    while a genuine ok→error page still is."""
    mod = visual_audit_module
    baseline = {
        "timestamp": "B",
        "pages": [
            {"page": "festina", "severity": "ok", "load_time_ms": 100},
            {"page": "models", "severity": "ok", "load_time_ms": 100},
        ],
    }
    current = {
        "timestamp": "C",
        "pages": [
            {"page": "festina", "severity": "incomplete", "load_time_ms": 5},
            {"page": "models", "severity": "error", "load_time_ms": 120},
        ],
    }
    diff = mod._diff_run_vs_baseline(current, baseline)
    reg_pages = {r["page"] for r in diff["regressions"]}
    assert "festina" not in reg_pages, "incomplete page must not count as a regression"
    assert "models" in reg_pages, "a real ok→error regression must still be caught"
    assert diff["incomplete_pages"] == ["festina"]


# ─── Health-gate: retry once over the restart window, else abort ────────────


def test_dashboard_reachable_connection_refused_is_false(visual_audit_module, monkeypatch) -> None:
    mod = visual_audit_module

    def _refused(*_a, **_k):
        raise mod.urllib.error.URLError("Connection refused")

    monkeypatch.setattr(mod.urllib.request, "urlopen", _refused)
    assert mod._dashboard_reachable("http://127.0.0.1:8271") is False


def test_dashboard_reachable_http_response_is_true(visual_audit_module, monkeypatch) -> None:
    mod = visual_audit_module

    class _Resp:
        def close(self) -> None:  # urlopen result is closed by the helper
            pass

    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *_a, **_k: _Resp())
    assert mod._dashboard_reachable("http://127.0.0.1:8271") is True


def test_dashboard_reachable_5xx_still_reachable(visual_audit_module, monkeypatch) -> None:
    """A 5xx /health means the socket is up — reachable, sweep proceeds."""
    mod = visual_audit_module

    def _http_error(*_a, **_k):
        raise mod.urllib.error.HTTPError("http://x/health", 503, "Service Unavailable", {}, None)

    monkeypatch.setattr(mod.urllib.request, "urlopen", _http_error)
    assert mod._dashboard_reachable("http://127.0.0.1:8271") is True


def test_ensure_reachable_immediate_no_wait(visual_audit_module, monkeypatch) -> None:
    mod = visual_audit_module
    slept: list[float] = []
    monkeypatch.setattr(mod, "_dashboard_reachable", lambda *_a, **_k: True)
    monkeypatch.setattr(mod.time, "sleep", lambda s: slept.append(s))
    assert mod._ensure_reachable_or_wait("http://127.0.0.1:8271") is True
    assert slept == [], "must not wait when the dashboard is already reachable"


def test_ensure_reachable_recovers_after_one_poll(visual_audit_module, monkeypatch) -> None:
    """Down on first probe, up after one poll interval → reachable."""
    mod = visual_audit_module
    seq = iter([False, True])
    slept: list[float] = []
    monkeypatch.setattr(mod, "_dashboard_reachable", lambda *_a, **_k: next(seq))
    monkeypatch.setattr(mod.time, "sleep", lambda s: slept.append(s))
    assert mod._ensure_reachable_or_wait("http://127.0.0.1:8271") is True
    assert slept == [mod.RESTART_PROBE_INTERVAL_S], "one poll interval, not a fixed window"


def test_ensure_reachable_recovers_after_long_restart(visual_audit_module, monkeypatch) -> None:
    """A deploy that takes longer than the old fixed 45s window still resumes
    the sweep — the poll keeps probing and returns True the moment it recovers
    (re-audit 2026-06-10: a migration-bearing deploy >45s used to false-alarm)."""
    mod = visual_audit_module
    # Down for 12 polls (60s > the old 45s window), then up.
    seq = iter([False] + [False] * 12 + [True] + [True] * 50)
    slept: list[float] = []
    monkeypatch.setattr(mod, "_dashboard_reachable", lambda *_a, **_k: next(seq))
    monkeypatch.setattr(mod.time, "sleep", lambda s: slept.append(s))
    assert mod._ensure_reachable_or_wait("http://127.0.0.1:8271") is True
    assert len(slept) == 13, "kept polling past one fixed window until recovery"


def test_ensure_reachable_still_down_after_budget_aborts(visual_audit_module, monkeypatch) -> None:
    """Still down after the full poll budget → False (caller aborts the sweep)."""
    mod = visual_audit_module
    slept: list[float] = []
    monkeypatch.setattr(mod, "_dashboard_reachable", lambda *_a, **_k: False)
    monkeypatch.setattr(mod.time, "sleep", lambda s: slept.append(s))
    assert mod._ensure_reachable_or_wait("http://127.0.0.1:8271") is False
    expected_polls = max(1, mod.RESTART_RETRY_WAIT_S // mod.RESTART_PROBE_INTERVAL_S)
    assert len(slept) == expected_polls
    assert all(s == mod.RESTART_PROBE_INTERVAL_S for s in slept)


# ─── Assertion-config widget-id staleness guard ─────────────────────────────
#
# The live page's `live-worklist` widget was deleted in PR #685 (Live-page
# rewrite), but configs/dashboard_visual_assertions.yml kept asserting on it —
# a selector that can never match, so the hourly visual audit flapped ok→warn
# on every run. This guard keeps every `data-widget-id=...` referenced by the
# assertions config grounded in a widget that actually ships in the portal
# source, so a future widget rename/removal fails a fast unit test instead of
# silently degrading the audit signal.

_WIDGET_ID_IN_SELECTOR = re.compile(r"data-widget-id\s*=\s*['\"]?([A-Za-z0-9_-]+)")


def _asserted_widget_ids() -> dict[str, set[str]]:
    """Map page-name → set of widget-ids referenced in its assertion selectors."""
    import yaml

    data = yaml.safe_load(_ASSERTIONS_YML.read_text(encoding="utf-8")) or {}
    pages = data.get("pages") or {}
    out: dict[str, set[str]] = {}
    for page, checks in pages.items():
        ids: set[str] = set()
        for check in checks or []:
            selector = str(check.get("selector", ""))
            ids.update(_WIDGET_ID_IN_SELECTOR.findall(selector))
        if ids:
            out[page] = ids
    return out


def _shipped_widget_ids() -> set[str]:
    """Every `data-widget-id="..."` attribute present anywhere in the portal source."""
    ids: set[str] = set()
    pat = re.compile(r"data-widget-id\s*=\s*['\"]([A-Za-z0-9_-]+)['\"]")
    for path in _PORTAL_DIR.rglob("*.html"):
        ids.update(pat.findall(path.read_text(encoding="utf-8")))
    return ids


def test_asserted_widget_ids_exist_in_portal_source() -> None:
    """Every widget-id referenced in dashboard_visual_assertions.yml must ship.

    A selector against a deleted widget can never match → a permanent
    assertion failure that flaps the hourly visual audit ok→warn (the #685
    `live-worklist` staleness). Catch it here, not in production.
    """
    shipped = _shipped_widget_ids()
    assert shipped, "found no data-widget-id attributes in the portal source — globbing broke?"

    missing: dict[str, set[str]] = {}
    for page, ids in _asserted_widget_ids().items():
        gone = {wid for wid in ids if wid not in shipped}
        if gone:
            missing[page] = gone

    assert not missing, (
        "dashboard_visual_assertions.yml references widget-ids absent from the "
        f"portal source (deleted/renamed?): {missing}"
    )


# ─── Settle predicate must not pass on a skeleton (2026-07-17 review) ───────
#
# The hourly audit reported paper-trading "ok" while capturing all 8 panels
# on 'loading…'. Its predicate was `innerText.length > 100`, which the
# skeletons themselves satisfy — so `--settle-ms` was satisfied at ~0ms; the
# only in-page XHR wait was hardcoded to 2000ms and ignored the flag; and
# that timeout was swallowed by `except PlaywrightError: pass`. Fixed so the
# predicate requires the skeletons to be GONE, the wait honours --settle-ms,
# and a timeout is reported (never silently passed).
#
# These reuse the `visual_audit_module` fixture (playwright stubbed via
# sys.modules) rather than the raw `spec_from_file_location` + exec_module
# pattern — this repo's fixture already fully imports the module (PageResult,
# classify_page_detail, _settle_predicate_js, everything) without playwright
# installed, so there is no SystemExit-on-missing-playwright hazard to work
# around here.


def test_settle_predicate_rejects_skeletons(visual_audit_module) -> None:
    """The predicate must look for loading markers, not merely a length floor."""
    mod = visual_audit_module
    js = mod._settle_predicate_js("paper-trading")
    assert "loading" in js.lower()
    assert "length > 100" not in js


def test_settle_predicate_still_rejects_router_placeholder(visual_audit_module) -> None:
    """The pre-existing "Loading <page>…" router-placeholder check survives."""
    mod = visual_audit_module
    js = mod._settle_predicate_js("pulse")
    assert "Loading pulse" in js


def test_settle_predicate_marker_list_is_pinned(visual_audit_module) -> None:
    """Locks the exact marker set the predicate (and _count_loading_markers)
    key off — a silent edit here would silently change what "still loading"
    means without any other test catching it."""
    mod = visual_audit_module
    assert mod._LOADING_MARKERS == ("loading…", "loading...", "reading…", "gathering ")


def test_count_loading_markers(visual_audit_module) -> None:
    mod = visual_audit_module
    assert mod._count_loading_markers("loading… loading… reading…") == 2 + 1
    assert mod._count_loading_markers("all settled, no markers here") == 0
    assert mod._count_loading_markers(None) == 0  # defensive: page.evaluate can return null


def test_networkidle_wait_honours_settle_ms() -> None:
    """The only in-page XHR wait must not be hardcoded to 2000ms."""
    src = (_REPO_ROOT / "scripts" / "dashboard_visual_audit.py").read_text(encoding="utf-8")
    assert 'wait_for_load_state("networkidle", timeout=2000)' not in src
    assert 'wait_for_load_state("networkidle", timeout=settle_ms)' in src


def test_settle_timeout_is_not_swallowed() -> None:
    """A mid-load capture must be reported, never silently passed."""
    src = (_REPO_ROOT / "scripts" / "dashboard_visual_audit.py").read_text(encoding="utf-8")
    body = src[src.find("def _capture_page") :]
    idle = body.find("networkidle")
    following = body[idle : idle + 400]
    assert "pass" not in following.split("except")[1][:80], (
        "networkidle timeout is swallowed — a mid-load capture would be reported ok"
    )


def test_page_errors_forbid_ok_status(visual_audit_module) -> None:
    """A genuine (non-refusal) page_errors entry must never classify 'ok'.

    Pins the pre-existing PageResult.severity()/classify_page_detail()
    invariant the new networkidle-timeout page_errors row (added above)
    relies on: a real page_errors entry that is not a connection-refused or
    "never settled" artifact always demotes the verdict to "error", never
    "ok". The rollup logic already enforced this before this change (see
    classify_page_detail's `if page_errors: return "error"` fallthrough) —
    this test only pins it, it does not duplicate the implementation.
    """
    mod = visual_audit_module
    r = mod.PageResult(
        page="paper-trading",
        url="http://x",
        page_errors=["network never idled within 4000ms — capture may be mid-load"],
    )
    assert r.severity() != "ok"
    assert r.severity() == "error"


def test_networkidle_timeout_after_settle_is_warn_not_error(visual_audit_module) -> None:
    """2026-07-17 panel review: cannot-prove-quiescence-with-content-rendered
    must not page as "error". When the settle predicate succeeded (skeletons
    cleared, real content painted) but the in-page XHR wait still timed out —
    e.g. one shared ~14s slow request — the capture loop routes that finding
    into ``page_warnings`` (not ``page_errors``), which rolls up to "warn".
    """
    mod = visual_audit_module
    r = mod.PageResult(
        page="paper-trading",
        url="http://x",
        # Message mirrors the settled-branch wording (panel review: it must
        # say "content settled", never "mid-load" — settle already proved
        # the page rendered).
        page_warnings=[
            "network not idle within 4000ms after content settled — "
            "cannot prove quiescence (slow/long-poll request)"
        ],
    )
    assert r.severity() == "warn"


def test_settle_failure_plus_networkidle_failure_is_error(visual_audit_module) -> None:
    """When the settle predicate ALSO failed (skeletons never cleared), the
    capture is a genuine mid-load capture — it must stay "error" regardless
    of the networkidle outcome. Mirrors _capture_page's else-branch, which
    routes the networkidle message into page_errors (not page_warnings) when
    settle_ok is False."""
    mod = visual_audit_module
    r = mod.PageResult(
        page="paper-trading",
        url="http://x",
        page_errors=[
            "page-root never settled within 4000ms (still showing 2 loading skeleton(s) or empty)",
            "network never idled within 4000ms — capture may be mid-load",
        ],
    )
    assert r.severity() == "error"


# ─── Oneshot unit start-timeout vs the script's own budgets (#1825) ─────────
#
# 2026-08-15 journal: a post-merge deploy restarted the dashboard mid-sweep.
# The audit script behaved exactly as designed — detected the refused socket
# and entered its recovery poll (RESTART_RETRY_WAIT_S, 150s, resuming the page
# loop the moment the socket returns) — but the poll pushed the ONESHOT unit
# past its TimeoutStartSec=300, so systemd SIGTERM'd the run mid-poll ("start
# operation timed out", status=15/TERM, "Failed with result 'timeout'") and
# the unit latched failed on every deploy day. The 300s was sized "~30s for
# 10 pages" in 2026-05; the portal is 23 pages now and the recovery poll
# didn't exist then. Script-side behavior needed NO change; these tests keep
# the unit's budget derived from the script's own numbers so page growth or a
# poll-budget raise red-bars here before it latches the unit on gmk again.

_AUDIT_UNIT = _REPO_ROOT / "deploy" / "systemd-user" / "sibyl-dashboard-audit-hourly.service"

# Observed per-page capture cost on gmk: ~15-20s (goto + settle + networkidle
# + full-page screenshot); budget the top of the range. The script's per-page
# HARD ceiling (every timeout firing: goto 15s + portal-wait 5s + initial-route
# 5s + settle 6s + networkidle 6s + artifacts) is ~40s+/page — but a run shaped
# like that IS stuck, and killing it is what the timeout is for, so the floor
# uses the observed budget, not the pathological one.
_PER_PAGE_BUDGET_S = 20
# uv startup + `uv run playwright install chromium`: a fast no-op normally, but
# after a playwright version bump it downloads a fresh browser build — a real
# deploy-day event (2026-06-02), so it belongs in the same worst case as the
# restart poll.
_STARTUP_BUDGET_S = 180


# Bare seconds, optionally 's'-suffixed (systemd: `1200` == `1200s`). Other
# valid systemd spans (20min, 1h, infinity) are deliberately NOT implemented —
# the parser fails loudly and the unit file keeps plain seconds, so the floor
# arithmetic below always compares like units.
_TIMEOUT_SPAN_RE = re.compile(r"^(\d+)s?$")


def _unit_timeout_start_sec(unit_path: Path = _AUDIT_UNIT) -> int:
    """``TimeoutStartSec=`` from the unit's ``[Service]`` section, in seconds.

    SECTION-AWARE (#1825 panel round): systemd only honors this key under
    [Service] — the same key under [Unit]/[Install] is silently ignored, and
    for Type=oneshot the start timeout then defaults to INFINITY. So a
    wrong-section key means the stuck-run kill does not exist and must FAIL
    here, exactly like a missing key. Last key wins (systemd assignment
    semantics); ``1200s`` is tolerated; other span forms fail with a
    rewrite-as-seconds message.
    """
    section: str | None = None
    found: int | None = None
    for raw in unit_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        if section != "Service" or not line.startswith("TimeoutStartSec="):
            continue
        value = line.split("=", 1)[1].strip()
        m = _TIMEOUT_SPAN_RE.match(value)
        if m is None:
            raise AssertionError(
                f"TimeoutStartSec={value!r} in {unit_path} is not a bare-seconds "
                "value (optionally 's'-suffixed) — rewrite 20min/1h/infinity "
                "style spans as plain seconds so this parser and the floor "
                "arithmetic below can read them"
            )
        found = int(m.group(1))  # keep scanning: last key wins
    if found is None:
        raise AssertionError(
            f"TimeoutStartSec not set under [Service] in {unit_path} — a key in "
            "any other section is systemd-IGNORED, and Type=oneshot then "
            "defaults the start timeout to infinity, losing the stuck-run kill"
        )
    return found


# ─── Parser self-tests (#1825 panel round) ───────────────────────────────────
#
# systemd only honors TimeoutStartSec= under [Service]; the same key under
# [Unit]/[Install] is silently ignored, and for Type=oneshot the start timeout
# then defaults to INFINITY — i.e. a wrong-section key means NO stuck-run kill
# at all. A section-blind parser would read the phantom value and let the
# floor tests pass while the real unit runs unbounded, so the parser itself is
# pinned to systemd's semantics here.


def test_unit_parser_rejects_key_outside_service_section(tmp_path: Path) -> None:
    """TimeoutStartSec under [Unit] is systemd-IGNORED (oneshot start timeout
    defaults to infinity) — the parser must FAIL, not report the phantom value."""
    unit = tmp_path / "wrong-section.service"
    unit.write_text(
        "[Unit]\nDescription=x\nTimeoutStartSec=1200\n\n[Service]\nType=oneshot\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match=r"not set under \[Service\]"):
        _unit_timeout_start_sec(unit)


def test_unit_parser_accepts_trailing_s_suffix(tmp_path: Path) -> None:
    """``1200s`` is the same systemd value as ``1200`` — tolerated."""
    unit = tmp_path / "suffixed.service"
    unit.write_text("[Service]\nTimeoutStartSec=1200s\n", encoding="utf-8")
    assert _unit_timeout_start_sec(unit) == 1200


def test_unit_parser_fails_clearly_on_other_span_forms(tmp_path: Path) -> None:
    """``20min``/``1h``/``infinity`` are valid systemd spans this parser
    deliberately does not implement — they must fail with a rewrite-as-seconds
    message, never be mis-parsed or die with a bare ValueError."""
    for span in ("20min", "1h", "infinity"):
        unit = tmp_path / f"span-{span}.service"
        unit.write_text(f"[Service]\nTimeoutStartSec={span}\n", encoding="utf-8")
        with pytest.raises(AssertionError, match="bare-seconds"):
            _unit_timeout_start_sec(unit)


def test_unit_parser_last_key_wins(tmp_path: Path) -> None:
    """systemd assignment semantics: a repeated key's LAST value is effective."""
    unit = tmp_path / "repeated.service"
    unit.write_text("[Service]\nTimeoutStartSec=300\nTimeoutStartSec=1200\n", encoding="utf-8")
    assert _unit_timeout_start_sec(unit) == 1200


def test_audit_unit_is_a_oneshot() -> None:
    """The arithmetic below is about a oneshot's START timeout — pin the type
    so a Type change forces this whole section to be revisited."""
    lines = {raw.strip() for raw in _AUDIT_UNIT.read_text(encoding="utf-8").splitlines()}
    assert "Type=oneshot" in lines, f"{_AUDIT_UNIT} is no longer Type=oneshot"


# Red-before-latch margin (#1825 panel round): the floor test asserts
# timeout >= floor + this margin, so the test goes red a comfortable 300s
# BEFORE portal growth actually reaches the latch threshold — by construction
# the unit test fails first, the gmk unit never latches first.
_RED_BEFORE_LATCH_MARGIN_S = 300


def test_unit_timeout_covers_deploy_day_worst_case(visual_audit_module) -> None:
    """TimeoutStartSec must cover a full sweep PLUS one mid-sweep dashboard
    restart recovery poll PLUS a post-bump browser download, with margin.

    Derived from the script's own numbers — the page count comes from the SAME
    collection the audit iterates (``DEFAULT_PAGES``), and the poll budget from
    ``RESTART_RETRY_WAIT_S`` — not hardcoded, so adding portal pages or raising
    the poll budget moves the floor and the unit can't silently fall behind the
    script again (#1825: 23 pages × ~20s + 150s poll already exceeded the old
    300s cap on its own). The +300s margin (``_RED_BEFORE_LATCH_MARGIN_S``)
    makes this test redden comfortably before the latch threshold —
    red-before-latch is by construction, not luck.
    """
    mod = visual_audit_module
    # The audit script iterates DEFAULT_PAGES — size the floor off that exact
    # collection, never an independent re-glob that could silently diverge.
    n_pages = len(mod.DEFAULT_PAGES)
    assert n_pages >= 10, f"DEFAULT_PAGES suspiciously small — derivation broke? found {n_pages}"
    # Parity guard: DEFAULT_PAGES is itself filesystem-derived, but it carries
    # a hardcoded 12-page fallback for a moved layout. If that fallback (or any
    # future derivation change) disagrees with the shipped page fragments, the
    # floor here would be sized for the wrong sweep — fail instead.
    fs_pages = len(list(_PAGES_DIR.glob("*.html")))
    assert n_pages == fs_pages, (
        f"DEFAULT_PAGES ({n_pages}) diverged from pages/*.html ({fs_pages}) — "
        "the floor below would be sized for a sweep the script won't run"
    )
    floor = n_pages * _PER_PAGE_BUDGET_S + mod.RESTART_RETRY_WAIT_S + _STARTUP_BUDGET_S
    timeout = _unit_timeout_start_sec()
    assert timeout >= floor + _RED_BEFORE_LATCH_MARGIN_S, (
        f"TimeoutStartSec={timeout} in {_AUDIT_UNIT.name} is within "
        f"{_RED_BEFORE_LATCH_MARGIN_S}s of the deploy-day worst case {floor}s "
        f"({n_pages} pages × {_PER_PAGE_BUDGET_S}s + {mod.RESTART_RETRY_WAIT_S}s "
        f"recovery poll + {_STARTUP_BUDGET_S}s startup) — raise the unit's "
        "timeout now, before systemd SIGTERMs a healthy deploy-day audit "
        "again (#1825)"
    )


def test_unit_timeout_is_pinned_and_below_the_hourly_cadence() -> None:
    """Pin the exact value (drift must be deliberate — update the unit AND this
    pin together) and keep it under the hourly timer cadence. systemd SKIPS a
    timer trigger that fires while the unit is still active — triggers are
    dropped, never overlapped — so a start timeout allowed to exceed one
    cadence would let a single stuck run silently swallow the next hourly
    audit(s). The <3600 pin prevents skipped audits, not overlap."""
    timeout = _unit_timeout_start_sec()
    assert timeout == 1200, (
        f"TimeoutStartSec changed to {timeout} — if deliberate, update this pin "
        "and re-check the arithmetic comment in the unit file"
    )
    assert timeout < 3600, (
        "start timeout must stay below the hourly timer cadence — a run that "
        "outlives one cadence makes systemd DROP the next trigger (a skipped "
        "hourly audit; systemd never overlaps a oneshot with itself)"
    )
