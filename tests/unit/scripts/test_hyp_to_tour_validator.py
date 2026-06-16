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
    no-op (it can only score the byte-identical parent) and must be skipped +
    completed, NOT registered as a parent-clone challenger."""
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
    assert out.skipped is True
    assert out.skip_reason == "no_computable_features"
    assert registered == []  # no parent-clone registered
    assert completed == [7]  # ticket completed (permanent no-op, not retriable)


def test_anomaly_origin_not_catalog_validated(monkeypatch):
    """feature_drift / alpha_decay (anomaly arm) are OUT of scope for catalog
    validation — an empty-feature anomaly hypothesis must NOT be no-op-skipped
    by this change (it keeps its existing materialization behavior)."""
    mod = _load()
    # even if the catalog would reject everything, the anomaly origin bypasses it
    monkeypatch.setattr(mod, "under_used_features", lambda *a, **k: [], raising=True)
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: [], raising=True)
    assert "feature_drift" not in mod._FEATURE_PROPOSING_ORIGINS
    # the helper passes through (validate_catalog defaults off for this path)
    kw = mod._spec_kwargs_from_payload(
        {"feature_additions": ["x"], "feature_subset": None},
        challenger_name="c",
        source_ticket_id=1,
        domain="equities",
        materialize_formulas=False,
    )
    assert kw["feature_additions"] == ["x"]
