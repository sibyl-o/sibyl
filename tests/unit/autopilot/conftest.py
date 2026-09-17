"""External evidence fixtures for the existing pure promotion-policy tests."""

import pytest


@pytest.fixture
def registry_metric_policy_evidence(monkeypatch):
    """Keep legacy threshold/window fixtures independent of artifact I/O.

    Their dummy head files deliberately cannot be loaded. The real artifact,
    row-count and comparability boundary runs in test_sports_validation_gate.
    """
    from sibyl.domains.shared import sports_validation

    monkeypatch.setattr(
        sports_validation,
        "read_validation",
        lambda entry, **kwargs: {
            "game_ids": list(range(getattr(entry, "n_val", 500) or 500)),
            "fixture_metrics": entry.metrics,
        },
    )
    monkeypatch.setattr(
        sports_validation, "validation_metrics", lambda evidence: evidence["fixture_metrics"]
    )
    monkeypatch.setattr(sports_validation, "require_common_games", lambda *args: None)
