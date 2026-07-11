"""Per-domain routing_health() fail-closed behavior (the #1080-B preflight).

The DomainRegistry consults plugin.routing_health() before accepting can_handle()
matches when require_healthy=True (see test_registry.py). These tests lock the
sports-plugin DB-ping health logic itself: a cold/missing/erroring DB must fail
CLOSED so a contract is never scored against a plugin whose data layer is down.
"""

from __future__ import annotations

import pytest

from sibyl.domains.mlb.plugin import MLBDomainPlugin
from sibyl.domains.nfl.plugin import NFLDomainPlugin
from sibyl.domains.nhl.plugin import NHLDomainPlugin


class _OkDB:
    # Both probe styles: NFL uses fetch_one (NFLDatabase has it); MLB/NHL use
    # fetch_dataframe (their DB classes never had fetch_one — the old stub
    # pinned the PHANTOM method, which is exactly how the broken probes
    # shipped: the stub was more permissive than the real interface).
    def fetch_one(self, _query):
        return (1,)

    def fetch_dataframe(self, _query, _params=None):
        import pandas as pd

        return pd.DataFrame({"?column?": [1]})


class _BadDB:
    def fetch_one(self, _query):
        raise RuntimeError("connection refused")

    def fetch_dataframe(self, _query, _params=None):
        raise RuntimeError("connection refused")


@pytest.mark.parametrize("plugin_cls", [MLBDomainPlugin, NFLDomainPlugin, NHLDomainPlugin])
def test_routing_health_fails_closed_without_db(plugin_cls):
    plugin = plugin_cls()
    plugin._db = None
    plugin._routing_health_at = 0.0
    healthy, reason = plugin.routing_health()
    assert healthy is False
    assert reason and "db" in reason.lower()


@pytest.mark.parametrize("plugin_cls", [MLBDomainPlugin, NFLDomainPlugin, NHLDomainPlugin])
def test_routing_health_ok_when_db_pings(plugin_cls):
    plugin = plugin_cls()
    plugin._db = _OkDB()
    plugin._routing_health_at = 0.0
    assert plugin.routing_health() == (True, None)


@pytest.mark.parametrize("plugin_cls", [MLBDomainPlugin, NFLDomainPlugin, NHLDomainPlugin])
def test_routing_health_fails_closed_when_db_errors(plugin_cls):
    plugin = plugin_cls()
    plugin._db = _BadDB()
    plugin._routing_health_at = 0.0
    healthy, reason = plugin.routing_health()
    assert healthy is False
    assert reason and "unhealthy" in reason.lower()


def test_routing_health_is_cached_within_window():
    plugin = MLBDomainPlugin()
    plugin._db = _OkDB()
    plugin._routing_health_at = 0.0
    assert plugin.routing_health() == (True, None)
    # Within the 60s window the cached verdict stands even if the DB goes bad.
    plugin._db = _BadDB()
    assert plugin.routing_health() == (True, None)
