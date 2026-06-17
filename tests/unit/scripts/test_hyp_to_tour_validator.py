"""Emission-time catalog validation in the hypothesis->tournament bridge."""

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


def test_equities_additions_filtered_to_under_used(monkeypatch):
    mod = _load()
    monkeypatch.setattr(
        mod, "under_used_features", lambda *a, **k: ["real_underused"], raising=True
    )
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: ["v7_feat"], raising=True)
    kw = mod._spec_kwargs_from_payload(
        {
            "feature_additions": ["real_underused", "HALLUCINATED"],
            "feature_subset": ["v7_feat", "NOT_V7"],
        },
        challenger_name="c",
        source_ticket_id=1,
        domain="equities",
        materialize_formulas=False,
        validate_catalog=True,
    )
    assert kw["feature_additions"] == ["real_underused"]  # hallucination dropped
    assert kw["feature_subset"] == ["v7_feat"]  # non-v7 dropped


def test_validation_is_opt_in_default_off(monkeypatch):
    """Default validate_catalog=False preserves the legacy passthrough (the
    helper is shared with non-proposing callers + the anomaly arm)."""
    mod = _load()
    monkeypatch.setattr(
        mod, "under_used_features", lambda *a, **k: ["real_underused"], raising=True
    )
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: ["v7_feat"], raising=True)
    kw = mod._spec_kwargs_from_payload(
        {"feature_additions": ["HALLUCINATED"], "feature_subset": ["NOT_V7"]},
        challenger_name="c",
        source_ticket_id=1,
        domain="equities",
        materialize_formulas=False,
    )
    assert kw["feature_additions"] == ["HALLUCINATED"]  # not filtered when off
    assert kw["feature_subset"] == ["NOT_V7"]


def test_non_equities_passes_through():
    mod = _load()
    kw = mod._spec_kwargs_from_payload(
        {"feature_additions": ["whatever"], "feature_subset": ["x"]},
        challenger_name="c",
        source_ticket_id=1,
        domain="crypto",
        materialize_formulas=False,
        validate_catalog=True,
    )
    assert kw["feature_additions"] == ["whatever"]
    assert kw["feature_subset"] == ["x"]


def test_spec_kwargs_both_empty_after_filter(monkeypatch):
    mod = _load()
    monkeypatch.setattr(
        mod, "under_used_features", lambda *a, **k: ["real_underused"], raising=True
    )
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: ["v7_feat"], raising=True)
    kw = mod._spec_kwargs_from_payload(
        {"feature_additions": ["HALLUCINATED"], "feature_subset": []},
        challenger_name="c",
        source_ticket_id=1,
        domain="equities",
        materialize_formulas=False,
        validate_catalog=True,
    )
    assert kw["feature_additions"] == []
    assert not kw["feature_subset"]


def test_materialize_one_skips_no_computable_features(monkeypatch):
    """An equities hypothesis whose features all fail catalog validation is a
    no-op (it can only score the byte-identical parent): it is completed as a
    no-op (NOT a skip — so run() doesn't fail/retry an already-completed ticket)
    and NOT registered as a parent-clone challenger."""
    mod = _load()
    monkeypatch.setattr(
        mod, "under_used_features", lambda *a, **k: ["real_underused"], raising=True
    )
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: ["v7_feat"], raising=True)

    registered = []
    completed = []
    tournament = SimpleNamespace(
        state=SimpleNamespace(challengers={}),
        register_challenger=lambda spec: registered.append(spec),
    )

    class _Q:
        def complete(self, ticket_id, **k):
            completed.append(ticket_id)

        def enqueue(self, *a, **k):
            raise AssertionError("must not enqueue a TOURNAMENT_RUN for a no-op")

    ticket = SimpleNamespace(
        ticket_id=7,
        payload={
            "origin": "weekly_synthesis",  # a feature-proposing origin
            "domain": "equities",
            "title": "add-bogus",
            "feature_additions": ["HALLUCINATED"],
            "feature_subset": [],
        },
    )
    out = mod.materialize_one(ticket, tournament=tournament, queue=_Q(), rounds=4, dry_run=False)
    assert out.no_op is True
    assert out.skipped is False  # completed cleanly — run() must not fail/retry it
    assert registered == []  # no parent-clone registered
    assert completed == [7]  # ticket completed (left the queue cleanly)


def test_shared_helper_passthrough_when_validation_off(monkeypatch):
    """The anomaly origins are now feature-proposing (#1 — the bridge derives a
    computable proposal for feature_drift/alpha_decay; covered by
    test_anomaly_computable_proposal.py). The SHARED helper still passes through
    when validate_catalog is off — its contract for non-proposing/direct callers."""
    mod = _load()
    assert "feature_drift" in mod._FEATURE_PROPOSING_ORIGINS
    assert "alpha_decay" in mod._FEATURE_PROPOSING_ORIGINS
    # the helper passes through (validate_catalog defaults off for this path)
    kw = mod._spec_kwargs_from_payload(
        {"feature_additions": ["x"], "feature_subset": None},
        challenger_name="c",
        source_ticket_id=1,
        domain="equities",
        materialize_formulas=False,
    )
    assert kw["feature_additions"] == ["x"]


# ── Approach C-A: emission gate for pointwise formula features ──────────────


def test_emission_admits_pointwise_formula_when_flagged(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "derived_formulas_enabled", lambda: True, raising=True)
    monkeypatch.setattr(
        mod, "equities_formula_vocabulary", lambda *a, **k: {"mom_21d", "mom_252d"}, raising=True
    )
    monkeypatch.setattr(mod, "under_used_features", lambda *a, **k: ["x"], raising=True)
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: ["y"], raising=True)
    kw = mod._spec_kwargs_from_payload(
        {"feature_additions": [{"name": "mr", "formula": "ratio(mom_21d, mom_252d)"}]},
        challenger_name="c",
        source_ticket_id=1,
        domain="equities",
        materialize_formulas=False,
        validate_catalog=True,
    )
    assert kw["formula_features"] == [{"name": "mr", "formula": "ratio(mom_21d, mom_252d)"}]
    assert kw["feature_additions"] == []  # the formula left the bare-name list


def test_emission_drops_formula_when_flag_off(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "derived_formulas_enabled", lambda: False, raising=True)
    monkeypatch.setattr(mod, "under_used_features", lambda *a, **k: ["x"], raising=True)
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: ["y"], raising=True)
    kw = mod._spec_kwargs_from_payload(
        {"feature_additions": [{"name": "mr", "formula": "ratio(a, b)"}]},
        challenger_name="c",
        source_ticket_id=1,
        domain="equities",
        materialize_formulas=False,
        validate_catalog=True,
    )
    assert kw["formula_features"] == []  # flag off → not admitted (and no TypeError on the dict)


def test_emission_drops_temporal_formula(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "derived_formulas_enabled", lambda: True, raising=True)
    monkeypatch.setattr(
        mod, "equities_formula_vocabulary", lambda *a, **k: {"mom_21d"}, raising=True
    )
    monkeypatch.setattr(mod, "under_used_features", lambda *a, **k: ["x"], raising=True)
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: ["y"], raising=True)
    kw = mod._spec_kwargs_from_payload(
        {"feature_additions": [{"name": "rm", "formula": "rolling_mean(mom_21d, 30)"}]},
        challenger_name="c",
        source_ticket_id=1,
        domain="equities",
        materialize_formulas=False,
        validate_catalog=True,
    )
    assert kw["formula_features"] == []  # temporal function rejected


def test_emission_caps_formula_features(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "derived_formulas_enabled", lambda: True, raising=True)
    monkeypatch.setattr(
        mod, "equities_formula_vocabulary", lambda *a, **k: {"mom_21d"}, raising=True
    )
    monkeypatch.setattr(mod, "under_used_features", lambda *a, **k: ["x"], raising=True)
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: ["y"], raising=True)
    additions = [{"name": f"f{i}", "formula": "sign(mom_21d)"} for i in range(8)]
    kw = mod._spec_kwargs_from_payload(
        {"feature_additions": additions},
        challenger_name="c",
        source_ticket_id=1,
        domain="equities",
        materialize_formulas=False,
        validate_catalog=True,
    )
    assert len(kw["formula_features"]) == mod.MAX_FORMULA_FEATURES_PER_CHALLENGER  # capped
