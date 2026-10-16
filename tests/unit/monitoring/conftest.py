"""Monitoring test fixtures — defends against dashboard-auth pollution.

`sibyl.monitoring.auth` caches API keys in a module-level `_key_table`
dict, populated at import time from `SIBYL_DASHBOARD_*_KEY` env vars.
Tests that exercise auth (e.g. `test_auth.py`) call `reload_keys()` after
mutating env vars, but if a worker process is killed mid-test (xdist
timeout, OOM) the table can leak into subsequent tests in the same
worker. The next test that hits a TestClient + endpoint guarded by
`require_role` then gets a 401 instead of the expected 200/204/etc.

This was the recurring CI flake on `test_portal_grafana_proxy.py`
(audit TODO #26): worked locally, failed sporadically in CI under
parallel-runner load. The teardown fixture below resets `_key_table` to
empty after every monitoring test, so even if a prior test leaked
state, the next one starts clean — auth defaults to open (allowed by
the `SIBYL_AUTH_DISABLED=1` set in the root conftest).

The companion *setup*-time fixture scrubs the dashboard-auth env vars
themselves. The portal app has TWO auth layers (see the `ops_dashboard.py`
W7 F3 note): the Bearer middleware reads `SIBYL_DASHBOARD_TOKEN` directly
from `os.environ` at `create_app()` time, and the role check reads
`SIBYL_DASHBOARD_*_KEY` via `reload_keys()`. The portal tests opt out
with `SIBYL_DASHBOARD_AUTH=off` + `SIBYL_AUTH_DISABLED=1`, but those
opt-outs only fire when the corresponding secret is *absent*. A developer
shell (or self-hosted runner) that exports a real `SIBYL_DASHBOARD_TOKEN`
/ `*_KEY` therefore re-arms both layers and the whole monitoring suite
401s — green in CI (vars unset), red locally. Deleting them at setup
makes the suite hermetic; a test that needs auth sets its own vars via
`monkeypatch.setenv` (which runs afterward and wins), exactly like the
root conftest's external-credential scrub.
"""

from __future__ import annotations

import sys

import pytest

import sibyl.db as _sibyl_db

# Captured at conftest-import time — before any test body can monkeypatch
# ``sibyl.db.get_db`` — so this is guaranteed to reference the genuine getter.
_CANONICAL_GET_DB = _sibyl_db.get_db

# Both dashboard-auth layers' env vars: the Bearer middleware token plus
# every role-keyed secret consumed by `auth._load_key_table()`.
_DASHBOARD_AUTH_ENV_VARS = (
    "SIBYL_DASHBOARD_TOKEN",
    "SIBYL_DASHBOARD_ADMIN_KEY",
    "SIBYL_DASHBOARD_OPENCLAW_KEY",
    "SIBYL_DASHBOARD_ANALYST_KEY",
    "SIBYL_DASHBOARD_BROTHER_KEY",
    "SIBYL_DASHBOARD_PUBLIC_KEY",
)

# A localhost port nothing listens on — pointing the DB config here makes any
# stray unit-test PG access fail fast with ECONNREFUSED, the same outcome CI
# sees (no devdb). psycopg uses libpq (C sockets), so `--disable-socket` does
# NOT block it; without this redirect a developer box with the docker PG up
# bleeds real `sibyl_events` rows into supposedly-hermetic unit tests (e.g.
# `decision_support._fetch_latest_trips_from_pg` returning a live trip reason
# instead of the no-PG fallback). Best-effort PG callers degrade gracefully;
# tests that want a DB inject a mock/fake (which wins over this redirect).
_UNREACHABLE_DB_PORT = "59999"


@pytest.fixture(autouse=True)
def _isolate_monitoring_env(monkeypatch: pytest.MonkeyPatch):
    """Make every monitoring unit test hermetic w.r.t. the ambient host.

    Runs at setup (before the test body and before the test's own
    `client` fixture), so the opt-outs/defaults the portal tests rely on
    actually fire. A test that wants the authenticated path, a specific
    registry backend, or a live/mocked DB re-sets the relevant var or
    injects a fake in its body, which runs afterward and wins — exactly
    like the root conftest's external-credential scrub.

    Three sources of host bleed are neutralized:

    1. **Dashboard auth** — clear both auth layers' secrets (Bearer token +
       role keys) and rebuild the in-memory key table empty, so
       `SIBYL_DASHBOARD_AUTH=off` + `SIBYL_AUTH_DISABLED=1` actually open
       access instead of 401-ing under a developer's exported keys.
    2. **Model registry** — drop `SIBYL_REGISTRY_BACKEND` so `ModelRegistry`
       falls back to its JSON default and reads test-seeded
       `models/registry.json` rather than the host's PostgreSQL registry.
    3. **PostgreSQL** — point `DB_HOST`/`DB_PORT` at a closed local port so
       best-effort PG reads hit ECONNREFUSED and take their no-PG path.
    """
    for var in _DASHBOARD_AUTH_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("SIBYL_REGISTRY_BACKEND", raising=False)
    monkeypatch.setenv("DB_HOST", "127.0.0.1")
    monkeypatch.setenv("DB_PORT", _UNREACHABLE_DB_PORT)
    try:
        from sibyl.monitoring import auth as _auth

        _auth.reload_keys()
    except Exception:
        # Defensive — auth module may not import in minimal monitoring
        # tests; never let scrubbing fail a test at setup.
        pass


@pytest.fixture(autouse=True)
def _reset_auth_key_table_between_tests():
    """Wipe `sibyl.monitoring.auth._key_table` after every monitoring test.

    Runs as a teardown so the test itself can populate the table for its
    own scenario. After teardown, the next test sees an empty table,
    which combined with `SIBYL_AUTH_DISABLED=1` (root conftest) yields
    open-access semantics — the default for tests that don't opt in
    to auth.
    """
    yield
    try:
        from sibyl.monitoring import auth as _auth

        _auth._key_table.clear()
    except Exception:
        # Defensive — auth module may not be importable in some
        # extremely minimal monitoring tests; don't make teardown fail
        # the test.
        pass


@pytest.fixture(autouse=True)
def _heal_get_db_import_capture():
    """Undo cross-test ``get_db`` import-capture leaks (xdist ordering flake).

    Many modules bind the DB-singleton getter at import time via
    ``from sibyl.db import get_db`` (``sibyl.positions.ledger``,
    ``sibyl.trading.festina.repo``, ...).  When a test monkeypatches
    ``sibyl.db.get_db`` and then triggers the *first* import of such a module
    inside that patched window, the module permanently captures the stub:
    ``monkeypatch`` restores ``sibyl.db.get_db`` on teardown but cannot reach
    the already-copied module-level reference.  The stale stub then bleeds
    into later tests in the same xdist worker —

      * a ``boom``-stub raises in ``PositionsLedger.__init__`` and 500s
        ``/api/portal/positions/ledger`` (``TestPositionsLedgerEndpoint``);
      * a fake-DB stub makes ``FestinaRunRepository.get_latest`` return a
        phantom run, so ``/api/portal/festina/details`` emits 20 conviction
        buckets where ``test_conviction_distribution_empty_when_no_run``
        asserts ``[]``.

    Only ``sibyl.db`` defines ``get_db``; every other binding is a copy of it,
    so after each test we reset any *other* sibyl module whose ``get_db``
    drifted away from the canonical function.  Runs as teardown so a test's own
    (monkeypatch-tracked) patches stay live for its body; ``sibyl.db`` itself is
    left to ``monkeypatch`` (the patch target it owns directly).
    """
    yield
    for name, mod in list(sys.modules.items()):
        if mod is None or name == "sibyl.db" or not name.startswith("sibyl."):
            continue
        current = getattr(mod, "get_db", None)
        if callable(current) and current is not _CANONICAL_GET_DB:
            try:
                mod.get_db = _CANONICAL_GET_DB
            except Exception:
                # Some module objects forbid attribute assignment; never let
                # the heal fail a test at teardown.
                pass


@pytest.fixture(autouse=True)
def _reset_portal_hot_caches():
    """Clear the hot-endpoint TTL caches (_NAV_CACHE, _WORKLIST_CACHE,
    _FESTINA_COHORT_CACHE) before and after every monitoring test.

    These are module-level process-global dicts.  Without this fixture a
    cached response from one test bleeds into the next test that runs in
    the same worker process, causing spurious passes or failures depending
    on execution order (pytest-randomly makes this non-deterministic).

    Run at both setup and teardown — before so a prior test's residue
    doesn't affect this test, after so this test's residue doesn't affect
    the next.
    """
    try:
        from sibyl.monitoring import decision_support as _ds
        from sibyl.monitoring import portal_routes as _pr

        _pr._reset_nav_cache()
        _pr._reset_worklist_cache()
        _pr._reset_live_composite_cache()
        _pr._reset_measurement_health_cache()
        _pr._reset_crypto_flywheel_cache()
        _ds._reset_units_cache()
        from sibyl.monitoring import portal_routes_rsi as _rsi

        _rsi._reset_rsi_cache()
    except Exception:
        pass
    yield
    try:
        from sibyl.monitoring import decision_support as _ds
        from sibyl.monitoring import portal_routes as _pr

        _pr._reset_nav_cache()
        _pr._reset_worklist_cache()
        _pr._reset_live_composite_cache()
        _pr._reset_measurement_health_cache()
        _pr._reset_crypto_flywheel_cache()
        _ds._reset_units_cache()
        from sibyl.monitoring import portal_routes_rsi as _rsi

        _rsi._reset_rsi_cache()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _reset_incident_ingress_singleton():
    """Reset the incident-ingress module singleton after each test.

    ``incident_hook.get_ingress()`` caches ``_INGRESS``/``_BUILT`` process-wide;
    a test that builds it (e.g. the singleton-identity test) would otherwise leak
    a live ingress into later tests' ``WebhookNotifier.from_env()`` calls under
    xdist. Mirrors the other singleton-reset fixtures in this file.
    """
    yield
    try:
        from sibyl.monitoring import incident_hook

        incident_hook.reset_ingress()
    except Exception:  # noqa: BLE001 — teardown must never fail a test
        pass
