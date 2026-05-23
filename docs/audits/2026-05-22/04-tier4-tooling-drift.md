# Tier 4 — Audit Tool's Own Page-Registry Drift

## Finding

`scripts/dashboard_visual_audit.py::DEFAULT_PAGES` listed **12** pages. The portal `index.html` nav and `pages/*.html` filesystem expose **17** pages. The 5 absent from the visual audit registry are exactly the ones never visited by any prior audit:

* `paper-soak.html` (audited 2026-05-21 as shipped via Phase B)
* `paper-trading.html` (NEW from PR #351, 2 days before this audit)
* `prs.html` (NEW Tier-1 audit page)
* `sports.html`
* `tomorrow.html`

**Consequence**: the hourly Telegram alerter (`sibyl-dashboard-audit-hourly.timer` → `dashboard_audit_runner.sh` → `dashboard_visual_audit.py`) couldn't regress these pages. No baseline screenshot, no console-error capture, no XHR diff. They were silently unobservable since they shipped.

This is the audit's own tooling drifting behind its target.

## Fix

`scripts/dashboard_visual_audit.py:DEFAULT_PAGES` is now **derived from the filesystem**, not hardcoded:

```python
def _discover_pages() -> list[str]:
    if not _PORTAL_PAGES_DIR.is_dir():
        return [<historical fallback list>]
    discovered = sorted(p.stem for p in _PORTAL_PAGES_DIR.glob("*.html"))
    pinned = "live"
    if pinned in discovered:
        discovered.remove(pinned)
        return [pinned, *discovered]
    return discovered

DEFAULT_PAGES: list[str] = _discover_pages()
```

`live` stays first by convention (`/api/portal/halts/active` is the highest-edited endpoint). The rest are alphabetical so audit summary output is stable across sessions.

`IFRAME_HEAVY = {"markets", "cicd"}` unchanged — those two pages are expected to produce more network errors against a localhost base URL because they embed third-party content; their visual-audit verdicts already discount network failures.

## Regression guard

`tests/unit/scripts/test_dashboard_visual_audit.py`:

```python
def test_default_pages_matches_filesystem(visual_audit_module) -> None:
    assert visual_audit_module.DEFAULT_PAGES == _expected_pages_sorted_pinned()
```

The fixture stubs out the playwright import (visual-audit extra is not installed in the unit-test CI stage), then exercises the actual `DEFAULT_PAGES` computed by `_discover_pages()`. If a new page lands without the derivation finding it (e.g. a refactor that moves `pages/` elsewhere without updating `_PORTAL_PAGES_DIR`), the test fails in CI.

## Operator runbook (post-deploy on gmk)

After this PR ships, the existing baseline at `data/dashboard-audit/baseline/` is stale (12-page). The new 17-page registry needs a fresh baseline:

```bash
ssh gmk
cd /home/sibyl/sibyl
# Wipe the stale baseline so the next hourly tick writes a fresh 17-page one.
rm -rf data/dashboard-audit/baseline
# Force one hourly cycle now instead of waiting up to 59 minutes.
systemctl --user start sibyl-dashboard-audit-hourly.service
# Wait ~30s for completion, then verify:
journalctl --user -u sibyl-dashboard-audit-hourly.service -n 30
# Expect: "first run, writing baseline" — should write to a new timestamped dir
# and symlink it as baseline/.
ls data/dashboard-audit/baseline/screenshots/
# Expect: 17 .png files matching DEFAULT_PAGES (live, alpha-health, ...).
```

Subsequent hourly cycles will diff against the 17-page baseline and Telegram-alert on regressions across the full surface.

## Verdict

| Item | State |
|---|---|
| Audit tool DEFAULT_PAGES drift | **closed** (filesystem-derived) |
| Regression guard | **shipped** (unit test) |
| gmk baseline refresh | **operator action** (one-time after deploy) |
| IFRAME_HEAVY allowlist | unchanged (still correct for `markets` + `cicd`) |
