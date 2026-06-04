"""Self-test for the crypto conftest's DL-timeout fallback.

Verifies that the ``pytest_collection_modifyitems`` hook in ``conftest.py``
applies a generous timeout to crypto tests that don't declare their own, so the
recurring ROCm/torch ``Timeout`` flake class can't quietly come back if the hook
is broken or removed. No torch needed — runs on every shard.
"""

from __future__ import annotations

import pytest


def test_dl_timeout_fallback_applied(request: pytest.FixtureRequest) -> None:
    # This test declares no timeout, so the conftest hook should have attached
    # the fallback (300s) during collection.
    marker = request.node.get_closest_marker("timeout")
    assert marker is not None, "crypto conftest did not apply a fallback timeout"
    assert marker.args[0] >= 300


@pytest.mark.timeout(123)
def test_explicit_timeout_not_overridden(request: pytest.FixtureRequest) -> None:
    # A test that sets its own timeout must keep it (the hook only fills gaps).
    marker = request.node.get_closest_marker("timeout")
    assert marker is not None and marker.args[0] == 123
