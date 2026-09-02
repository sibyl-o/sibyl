"""Pytest config for the RSI-experiment tests.

These tests do real numerical work — permutation ranks, block resampling,
replicate families and the A6/A7 derivation spine — that legitimately exceeds
the global ``pytest-timeout`` (60s, see ``pyproject.toml``) when the 8-runner
self-hosted CI pool is saturated. On an idle M4 the slowest run 12-16s; on
2026-09-01 the same tests tripped ``Timeout (>60.0s)`` on ``main`` and on two
unrelated config PRs in a shard whose wall-clock had stretched to 28 minutes,
blocking the merge queue on a failure no PR had caused.

The load is spread across the package, not concentrated in one module —
``test_a6_derivation`` (16.3s), ``test_canary_instrument`` (12.8s) and
``test_a7_derive`` (11.5s) all sit in the same band — so a per-module marker
would leave the rest one load-spike away from a red shard, which is exactly how
the crypto DL suite acquired its own fallback (see
``tests/unit/domains/crypto/conftest.py``).

A genuine hang still trips at ``RSI_TIMEOUT_S`` — an order of magnitude under
the job's ~30-min wall timeout — so this widens the flake margin without
masking real deadlocks. New RSI modules are covered automatically. Tests that
set their own timeout are left untouched.
"""

from __future__ import annotations

from pathlib import Path

import pytest

# ~15x the slowest observed local call (16.3s), leaving room for a saturated
# runner while still catching a true deadlock well inside the job wall clock.
RSI_TIMEOUT_S = 240


#: This package's directory. The filter below compares real filesystem ancestry
#: rather than a nodeid substring, because the hook receives the WHOLE session's
#: items and an unanchored `"research/rsi_experiment" in item.nodeid` also matches
#: a future sibling (`rsi_experimental/`, `rsi_experiment_v2/`) and — in a repo
#: that has path-walking tests — any parametrized id carrying this path as its
#: PARAMETER, e.g. `test_audit_wiring.py::test_x[research/rsi_experiment/...]`.
#: Those would silently inherit a 4-minute timeout, weakening the hang guard for
#: an unrelated test. `tests/unit/domains/crypto/conftest.py` has the same latent
#: weakness (`"domains/crypto"` is a prefix of `domains/cryptography`); this is
#: deliberately NOT a copy of it.
_PKG_DIR = Path(__file__).parent.resolve()


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Apply a generous timeout to RSI tests that don't set their own.

    The hook receives the whole session's item list (it's a global hook even in
    a subpackage conftest), so the filter is load-bearing, not cosmetic.
    """
    fallback = pytest.mark.timeout(RSI_TIMEOUT_S)
    for item in items:
        path = getattr(item, "path", None)
        if path is None or not Path(path).resolve().is_relative_to(_PKG_DIR):
            continue
        if item.get_closest_marker("timeout") is None:
            item.add_marker(fallback)
