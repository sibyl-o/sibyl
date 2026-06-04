"""Pytest config for the crypto domain tests.

Crypto deep-learning tests do heavy torch work — model construction, training
loops, and autograd backward passes — that legitimately exceeds the global
``pytest-timeout`` (60s, see ``pyproject.toml``) when the 8-runner self-hosted
CI pool is saturated and contends for the shared AMD/ROCm GPU. That has been a
recurring ``Timeout (>Ns) from pytest-timeout`` flake class — e.g.
``test_mamba_model::test_gradient_flows`` (CPU-load contention in ``backward()``)
and ``test_chronos_lite::test_train_returns_model`` (slow ROCm device
enumeration in ``torch.cuda.is_available()``) — costing repeated manual CI
reruns. ~25 of the crypto test modules use torch; only two had a per-module
``@pytest.mark.timeout`` override, so the rest were one load-spike away from a
red shard.

Rather than sprinkle (and forget) a marker on every torch module, give every
crypto test in this package generous headroom here. A genuine hang still trips
at 300s — far under the job's ~30-min wall timeout — so this widens the flake
margin without masking real deadlocks. New DL modules are covered automatically.
Tests that set their own (possibly higher) timeout are left untouched.
"""

from __future__ import annotations

import pytest

# Headroom for cold torch/ROCm init + autograd under a saturated runner pool.
DL_TIMEOUT_S = 300


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Apply a generous timeout to crypto tests that don't set their own.

    The hook receives the whole session's item list (it's a global hook even in
    a subpackage conftest), so it filters to this package by node id.
    """
    fallback = pytest.mark.timeout(DL_TIMEOUT_S)
    for item in items:
        if "domains/crypto" not in item.nodeid:
            continue
        if item.get_closest_marker("timeout") is None:
            item.add_marker(fallback)
