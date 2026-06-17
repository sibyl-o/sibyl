"""Deterministic under-used-feature proposer."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace


def _load():
    root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "propose_underused_equities_features",
        root / "scripts" / "propose_underused_equities_features.py",
    )
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
    return m


def test_select_batch_skips_proposed_and_respects_budget():
    mod = _load()
    out = mod.select_underused_batch(["a", "b", "c", "d"], already_proposed={"b"}, budget=2)
    assert out == ["a", "c"]  # skip b, take 2, deterministic order


def test_select_batch_empty_when_all_proposed():
    mod = _load()
    assert mod.select_underused_batch(["a", "b"], already_proposed={"a", "b"}, budget=5) == []


def test_already_proposed_collects_feature_additions():
    mod = _load()
    tournament = SimpleNamespace(
        state=SimpleNamespace(
            challengers={
                "add-x": {"feature_additions": ["x"]},
                "v7-sub": {"feature_additions": [], "feature_subset": ["a"]},
                "add-y": {"feature_additions": ["y", "z"]},
            }
        )
    )
    assert mod._already_proposed(tournament) == {"x", "y", "z"}


def _fake_tournament():
    registered = []
    t = SimpleNamespace(
        registered=registered,
        state=SimpleNamespace(challengers={}),
        register_challenger=lambda s: registered.append(s),
    )
    return t


class _Q:
    def __init__(self):
        self.enqueued = []

    def enqueue(self, kind, payload, **k):
        self.enqueued.append((kind, payload))
        return 7


def test_propose_dry_run_does_not_register_or_enqueue():
    mod = _load()
    t = _fake_tournament()
    q = _Q()
    out = mod.propose(["accruals_ratio"], tournament=t, queue=q, rounds=8, dry_run=True)
    assert t.registered == []
    assert q.enqueued == []
    assert any("would" in line for line in out)


def test_propose_stops_at_capacity_without_crashing():
    """register_challenger raising ValueError(max_active) must stop the sweep
    cleanly (no crash, nothing enqueued), not propagate out of propose()."""
    mod = _load()
    t = _fake_tournament()

    def _refuse(spec):
        raise ValueError("max_active=10 challengers already registered")

    t.register_challenger = _refuse
    q = _Q()
    out = mod.propose(
        ["accruals_ratio", "altman_z_score"], tournament=t, queue=q, rounds=8, dry_run=False
    )
    assert any("at-capacity" in line for line in out)
    assert q.enqueued == []  # nothing registered → nothing enqueued


def test_propose_registers_additions_challenger_and_enqueues_run():
    mod = _load()
    t = _fake_tournament()
    q = _Q()
    out = mod.propose(["accruals_ratio"], tournament=t, queue=q, rounds=8, dry_run=False)
    assert len(t.registered) == 1
    spec = t.registered[0]
    assert spec.feature_additions == ["accruals_ratio"]
    assert spec.parent_model_id == "equities_v7"
    assert q.enqueued and q.enqueued[0][0] == "TOURNAMENT_RUN"
    assert q.enqueued[0][1]["challenger_name"] == spec.name
    assert any("accruals_ratio" in line for line in out)
