"""Self-test for this package's compute-timeout fallback.

Mirrors ``tests/unit/domains/crypto/test_conftest_timeout.py``. The RSI
derivation/replicate tests do real permutation and resampling work — the
slowest run 12-16s on an idle M4 — so under a saturated self-hosted runner
pool they exceed the global 60s ``pytest-timeout`` and red the shard with a
spurious ``Timeout`` failure. This pins the ``pytest_collection_modifyitems``
hook in ``conftest.py`` so that flake class cannot quietly return if the hook
is broken or removed.
"""

from __future__ import annotations

import pytest

from .conftest import RSI_TIMEOUT_S


def test_compute_timeout_fallback_applied(request: pytest.FixtureRequest) -> None:
    # This test declares no timeout of its own, so the conftest hook must have
    # attached the fallback during collection.
    marker = request.node.get_closest_marker("timeout")
    assert marker is not None, "rsi_experiment conftest did not apply a fallback timeout"
    assert marker.args[0] == RSI_TIMEOUT_S


def test_fallback_clears_the_observed_worst_case(request: pytest.FixtureRequest) -> None:
    # The fallback exists to absorb runner contention, not to mask a hang. The
    # slowest test in this package measures ~16s locally; anything under a few
    # multiples of that would still flake, and a very large value would stop
    # catching genuine deadlocks well inside the job's ~30-min wall clock.
    assert 120 <= RSI_TIMEOUT_S <= 600


@pytest.mark.timeout(123)
def test_explicit_timeout_not_overridden(request: pytest.FixtureRequest) -> None:
    # A test that sets its own timeout keeps it — the hook only fills gaps.
    #
    # Assert on marker CARDINALITY, not merely the resolved value. ``add_marker``
    # appends and ``get_closest_marker`` returns the FIRST match, so a hook that
    # blindly stamped every item would still leave this test's own 123 winning —
    # a value-only assertion could never fail and would be vacuous. Counting the
    # markers is what actually observes the guard: drop it and there are two.
    markers = list(request.node.iter_markers("timeout"))
    assert [m.args[0] for m in markers] == [123]
