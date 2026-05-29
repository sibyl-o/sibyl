"""Unit tests for the optional explain downstream-tournament check (all fakes)."""

from __future__ import annotations

import json
from types import SimpleNamespace

from sibyl.optim.rewards.explain_downstream import (
    DownstreamReport,
    downstream_feature_check,
    extract_proposed_features,
)
from sibyl.optim.rewards.explain_prompt import ExplainEvalRecord

_TEMPLATE = "Diagnose {ticket_id} payload={payload} prior={prior}. Output JSON."


def _records(n: int = 3) -> list[ExplainEvalRecord]:
    return [ExplainEvalRecord(f"e{i}", {"loss": i}) for i in range(n)]


def test_extract_proposed_features_dedupes():
    def fake_llm(prompt: str) -> str:
        return json.dumps(
            {
                "root_cause": "x",
                "confidence": 0.6,
                "proposed_features": [
                    {"name": "regime_vol_z", "formula": "zscore(vol_30d)"},
                    "bare_name_feat",
                ],
            }
        )

    feats = extract_proposed_features({"PROMPT_TEMPLATE": _TEMPLATE}, _records(3), llm_fn=fake_llm)
    # 3 records each propose the same 2 → deduped to 2.
    assert len(feats) == 2
    assert {"bare_name_feat"} <= {f for f in feats if isinstance(f, str)}


def test_extract_skips_unparseable_analyses():
    feats = extract_proposed_features(
        {"PROMPT_TEMPLATE": _TEMPLATE}, _records(2), llm_fn=lambda p: "not json"
    )
    assert feats == []


def test_downstream_check_scores_registered_features():
    def materialize_fn(features):
        return SimpleNamespace(
            registered=["regime_vol_z", "mom_resid"],
            skipped=[("bare_name_feat", "no_formula")],
        )

    ics = {"regime_vol_z": 0.07, "mom_resid": None}  # one scores, one returns None

    report = downstream_feature_check(
        [{"name": "regime_vol_z", "formula": "..."}, "bare_name_feat"],
        materialize_fn=materialize_fn,
        tournament_fn=lambda name: ics[name],
    )
    assert isinstance(report, DownstreamReport)
    assert report.n_registered == 2
    assert report.feature_ics == {"regime_vol_z": 0.07}  # None dropped
    assert report.mean_ic == 0.07
    assert report.max_ic == 0.07
    assert report.skipped == [("bare_name_feat", "no_formula")]


def test_downstream_check_empty_proposed():
    report = downstream_feature_check(
        [], materialize_fn=lambda f: SimpleNamespace(registered=[]), tournament_fn=lambda n: 1.0
    )
    assert report.n_proposed == 0
    assert report.mean_ic is None


def test_downstream_check_tournament_exception_is_skipped():
    def boom(name):
        raise RuntimeError("tournament down")

    report = downstream_feature_check(
        ["f1"],
        materialize_fn=lambda f: SimpleNamespace(registered=["f1"], skipped=[]),
        tournament_fn=boom,
    )
    assert report.n_registered == 1
    assert report.feature_ics == {}  # failure skipped, no crash


def test_prose_only_features_yield_no_ic():
    # Mirrors the real prerequisite: bare-name (prose) features don't register →
    # no quantitative IC, reported honestly.
    report = downstream_feature_check(
        ["recurring_vol: size ignored vol regime"],
        materialize_fn=lambda f: SimpleNamespace(
            registered=[], skipped=[("recurring_vol", "no_formula")]
        ),
        tournament_fn=lambda n: 0.5,
    )
    assert report.n_registered == 0
    assert report.feature_ics == {}
    assert report.mean_ic is None
