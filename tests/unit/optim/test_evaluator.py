"""Unit tests for the Evaluator seam."""

from __future__ import annotations

from sibyl.optim.candidate import Trace
from sibyl.optim.evaluator import Evaluator, ScoreResult


def test_routes_to_eval_and_holdout_splits():
    seen: list[tuple] = []

    def score(value, items):
        seen.append(tuple(items))
        return ScoreResult(reward=float(len(items)), traces=(Trace("i", ok=True, score=1.0),))

    ev = Evaluator(score_fn=score, eval_items=["a", "b"], holdout_items=["c"])
    assert ev.n_eval == 2
    assert ev.n_holdout == 1
    assert ev.evaluate({"P": "x"}).reward == 2.0
    assert ev.evaluate_holdout({"P": "x"}).reward == 1.0
    assert seen == [("a", "b"), ("c",)]


def test_holdout_falls_back_to_eval_when_unset():
    def score(value, items):
        return ScoreResult(reward=float(len(items)))

    ev = Evaluator(score_fn=score, eval_items=["a", "b", "c"])
    assert ev.evaluate_holdout({}).reward == 3.0


def test_traces_flow_through():
    def score(value, items):
        return ScoreResult(reward=0.5, traces=(Trace("x", ok=False, score=-0.1, detail={"e": 1}),))

    ev = Evaluator(score_fn=score, eval_items=["a"])
    res = ev.evaluate({"P": "v"})
    assert len(res.traces) == 1
    assert res.traces[0].ok is False
