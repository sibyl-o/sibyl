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
