"""#1 — the anomaly arm derives COMPUTABLE feature proposals.

feature_drift / alpha_decay HYPOTHESIS tickets carry no explicit feature
proposal, so for equities the bridge derives one: feature_drift → ablate the
drifting feature (feature_subset = v7 - {feature}); alpha_decay → add the next
under-used feature (feature_additions). Without this they materialize a
parent-clone that can never win.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace


def _load():
    root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "hypothesis_to_tournament", root / "scripts" / "hypothesis_to_tournament.py"
    )
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
    return m


def _tournament(challengers=None):
    return SimpleNamespace(state=SimpleNamespace(challengers=challengers or {}))


def test_anomaly_origins_are_feature_proposing():
    mod = _load()
    assert "feature_drift" in mod._FEATURE_PROPOSING_ORIGINS
    assert "alpha_decay" in mod._FEATURE_PROPOSING_ORIGINS
    assert "weekly_synthesis" in mod._FEATURE_PROPOSING_ORIGINS


def test_feature_drift_derives_ablation_subset(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: ["a", "b", "drifter"], raising=True)
    out = mod._derive_equities_anomaly_proposal(
        {"origin": "feature_drift", "domain": "equities", "feature": "drifter"},
        tournament=_tournament(),
    )
    assert out["feature_subset"] == ["a", "b"]  # v7 minus the drifting feature


def test_feature_drift_non_v7_feature_left_empty(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: ["a", "b"], raising=True)
    out = mod._derive_equities_anomaly_proposal(
        {"origin": "feature_drift", "domain": "equities", "feature": "not_in_v7"},
        tournament=_tournament(),
    )
    assert not out.get("feature_subset")  # nothing computable → downstream no-op skip


def test_alpha_decay_derives_next_under_used(monkeypatch):
    mod = _load()
    monkeypatch.setattr(
        mod, "under_used_features", lambda *a, **k: ["uu1", "uu2", "uu3"], raising=True
    )
    # uu1 already carried by an existing challenger → derive uu2
    t = _tournament({"add-uu1": {"feature_additions": ["uu1"]}})
    out = mod._derive_equities_anomaly_proposal(
        {"origin": "alpha_decay", "domain": "equities"}, tournament=t
    )
    assert out["feature_additions"] == ["uu2"]


def test_non_equities_anomaly_unchanged(monkeypatch):
    mod = _load()
    payload = {"origin": "feature_drift", "domain": "crypto", "feature": "x"}
    out = mod._derive_equities_anomaly_proposal(payload, tournament=_tournament())
    assert out == payload  # no equities catalog → untouched


def test_explicit_proposal_not_overwritten(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: ["a", "b", "drifter"], raising=True)
    payload = {
        "origin": "feature_drift",
        "domain": "equities",
        "feature": "drifter",
        "feature_subset": ["a"],  # already specified
    }
    out = mod._derive_equities_anomaly_proposal(payload, tournament=_tournament())
    assert out["feature_subset"] == ["a"]  # respected, not overwritten


def test_materialize_one_feature_drift_registers_ablation(monkeypatch):
    """End-to-end: an equities feature_drift ticket whose feature is in v7 now
    registers a feature_subset (ablation) challenger instead of a parent-clone."""
    mod = _load()
    monkeypatch.setattr(
        mod, "parent_features", lambda *a, **k: ["mom_252d", "value", "drifter"], raising=True
    )
    monkeypatch.setattr(
        mod, "under_used_features", lambda *a, **k: ["mom_252d", "value", "drifter"], raising=True
    )

    registered = []
    enqueued = []
    tournament = SimpleNamespace(
        state=SimpleNamespace(challengers={}),
        register_challenger=lambda spec: registered.append(spec),
    )

    class _Q:
        def enqueue(self, kind, payload, **k):
            enqueued.append((kind, payload))
            return 5

        def complete(self, *a, **k):
            pass

    ticket = SimpleNamespace(
        ticket_id=11,
        payload={
            "origin": "feature_drift",
            "domain": "equities",
            "feature": "drifter",
            "psi": 0.4,
            "title": "drift-drifter",
        },
    )
    out = mod.materialize_one(ticket, tournament=tournament, queue=_Q(), rounds=8, dry_run=False)
    assert out.skipped is False
    assert len(registered) == 1
    assert registered[0].feature_subset == ["mom_252d", "value"]  # ablated the drifter
    assert enqueued and enqueued[0][0] == "TOURNAMENT_RUN"
