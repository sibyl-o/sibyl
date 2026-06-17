"""v1.2 — cohort prediction-decorrelation metric (ADR-005 §5 diversity)."""

from __future__ import annotations

import json

from sibyl.research.tournament import (
    _pairwise_prediction_corr,
    cohort_prediction_correlation,
)


def _rows(model_preds):  # {model_id: {contract_id: prob}}
    out = []
    for m, preds in model_preds.items():
        for c, p in preds.items():
            out.append({"model_id": m, "contract_id": c, "signal_predicted_prob": p})
    return out


def test_identical_experts_corr_near_one():
    preds = {f"e{i}": {f"c{j}": j / 10 for j in range(10)} for i in range(3)}
    r = _pairwise_prediction_corr(_rows(preds), ["e0", "e1", "e2"], min_overlap=5)
    assert r["mean_pairwise"] is not None and r["mean_pairwise"] > 0.99  # 3 copies → ~1.0
    assert r["max_pairwise"] > 0.99
    assert r["n_experts_with_data"] == 3
    assert r["n_pairs"] == 3


def test_decorrelated_experts_low_corr():
    fwd = {f"c{j}": j / 10 for j in range(10)}
    rev = {f"c{j}": (9 - j) / 10 for j in range(10)}  # anti-correlated rankings
    r = _pairwise_prediction_corr(_rows({"e0": fwd, "e1": rev}), ["e0", "e1"], min_overlap=5)
    assert r["mean_pairwise"] is not None and r["mean_pairwise"] < 0


def test_insufficient_overlap_flagged():
    # no common contracts → no pair meets min_overlap → mean is None (fail-closed upstream)
    r = _pairwise_prediction_corr(
        _rows({"e0": {"c1": 0.5}, "e1": {"c2": 0.5}}), ["e0", "e1"], min_overlap=5
    )
    assert r["mean_pairwise"] is None
    assert r["n_pairs"] == 0


def test_missing_expert_excluded():
    r = _pairwise_prediction_corr(
        _rows({"e0": {f"c{j}": j / 10 for j in range(10)}}), ["e0", "e1", "e2"], min_overlap=5
    )
    assert r["n_experts_with_data"] == 1  # only e0 has rows
    assert r["mean_pairwise"] is None  # no pair (need 2 experts with overlap)


def test_file_wrapper_reads_jsonl(tmp_path):
    preds = {f"e{i}": {f"c{j}": j / 10 for j in range(8)} for i in range(2)}
    path = tmp_path / "outcomes.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in _rows(preds)))
    r = cohort_prediction_correlation(["e0", "e1"], outcomes_path=str(path), min_overlap=5)
    assert r["mean_pairwise"] is not None and r["mean_pairwise"] > 0.99


def test_file_wrapper_missing_file_failsoft():
    r = cohort_prediction_correlation(["e0", "e1"], outcomes_path="/nonexistent/x.jsonl")
    assert r["mean_pairwise"] is None  # fail-soft → upstream gate holds
