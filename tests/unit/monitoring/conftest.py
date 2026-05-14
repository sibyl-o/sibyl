"""Monitoring test fixtures — defends against `auth._key_table` pollution.

`sibyl.monitoring.auth` caches API keys in a module-level `_key_table`
dict, populated at import time from `SIBYL_DASHBOARD_*_KEY` env vars.
Tests that exercise auth (e.g. `test_auth.py`) call `reload_keys()` after
mutating env vars, but if a worker process is killed mid-test (xdist
timeout, OOM) the table can leak into subsequent tests in the same
worker. The next test that hits a TestClient + endpoint guarded by
`require_role` then gets a 401 instead of the expected 200/204/etc.

This was the recurring CI flake on `test_portal_grafana_proxy.py`
(audit TODO #26): worked locally, failed sporadically in CI under
parallel-runner load. The autouse fixture below resets `_key_table` to
empty before every monitoring test, so even if a prior test leaked
state, the next one starts clean — auth defaults to open (allowed by
the `SIBYL_AUTH_DISABLED=1` set in the root conftest).
"""

from __future__ import annotations

import pytest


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
