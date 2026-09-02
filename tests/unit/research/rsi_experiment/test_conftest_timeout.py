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
    #
    # The expected value is the LITERAL 240, not `RSI_TIMEOUT_S`. Comparing the
    # applied marker against the constant it was built from is a self-comparison
    # — it moves with any edit and so cannot observe a wrong value. Pinning the
    # literal means changing the timeout is a deliberate, reviewable edit.
    marker = request.node.get_closest_marker("timeout")
    assert marker is not None, "rsi_experiment conftest did not apply a fallback timeout"
    assert marker.args[0] == 240
    assert RSI_TIMEOUT_S == 240


def test_the_fallback_does_not_escape_this_package() -> None:
    """Drive the HOOK, not the predicate it happens to use.

    The hook receives the WHOLE session's items, so its filter is load-bearing.
    An earlier version of this test asserted that `Path.is_relative_to` returns
    False for a sibling directory — which tests the standard library, passes no
    matter what the hook does, and duly survived a mutation reverting the filter
    to the unanchored substring.

    This feeds the hook the exact input where the two filters DISAGREE: a nodeid
    containing "research/rsi_experiment" whose file lives outside the package.
    Under the substring match it inherits a 4-minute timeout; under path
    ancestry it keeps the global 60s hang-guard.
    """
    from .conftest import _PKG_DIR, pytest_collection_modifyitems

    class _Item:
        def __init__(self, path, nodeid):
            self.path = path
            self.nodeid = nodeid
            self.markers: list = []

        def get_closest_marker(self, name):
            return next((m for m in self.markers if m.name == name), None)

        def add_marker(self, marker):
            self.markers.append(marker)

    inside = _Item(_PKG_DIR / "test_a6_derivation.py", "tests/unit/research/rsi_experiment/x.py::t")
    # Outside the package, but its nodeid carries the path as a PARAMETER — the
    # shape a repo-walking parametrized test actually produces here.
    outside = _Item(
        _PKG_DIR.parent.parent / "test_audit_wiring.py",
        "tests/unit/test_audit_wiring.py::test_x[research/rsi_experiment/conftest.py]",
    )
    sibling = _Item(
        _PKG_DIR.parent / "rsi_experimental" / "test_x.py",
        "tests/unit/research/rsi_experimental/test_x.py::t",
    )

    pytest_collection_modifyitems([inside, outside, sibling])

    assert inside.get_closest_marker("timeout") is not None, (
        "an in-package test must get the fallback"
    )
    assert outside.get_closest_marker("timeout") is None, (
        "a test outside this package must keep the 60s hang-guard — its nodeid "
        "merely MENTIONS the path"
    )
    assert sibling.get_closest_marker("timeout") is None, (
        "a sibling directory whose name starts with this package's must not inherit it"
    )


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
