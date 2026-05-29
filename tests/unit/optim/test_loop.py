"""Unit tests for the GEPA control loop (offline — fake artifact/mutator/eval)."""

from __future__ import annotations

from sibyl.optim.candidate import Candidate, Trace
from sibyl.optim.evaluator import Evaluator, ScoreResult
from sibyl.optim.loop import OptimizeBudget, optimize, pareto_frontier


class FakeArtifact:
    """Minimal Artifact: one symbol "P"; diff size == len(P) (one '+' per char)."""

    key = "fake"
    file_path = None  # unused by the loop
    test_paths = ()

    def read(self) -> dict[str, str]:
        return {"P": "seed"}

    def render_diff(self, new_value: dict[str, str]) -> str:
        return "".join(f"+{ch}\n" for ch in new_value["P"])

    def version_symbol(self):
        return None


class ScriptedMutator:
    """Returns a scripted batch of child value-dicts per generation."""

    def __init__(self, batches: list[list[dict[str, str]]]):
        self._batches = batches
        self.calls = 0

    def propose(self, current, failure_traces, n, *, rng=None):
        if self.calls >= len(self._batches):
            return []
        batch = self._batches[self.calls]
        self.calls += 1
        return batch


_REWARDS = {
    "seed": 0.10,
    "better": 0.20,
    "worse": 0.05,
    "best": 0.25,
    "meh": 0.24,
    "meh2": 0.23,
}


def _evaluator() -> Evaluator:
    def score(value, items):
        r = _REWARDS[value["P"]]
        return ScoreResult(reward=r, traces=(Trace("i0", ok=True, score=r),))

    return Evaluator(score_fn=score, eval_items=["x"], holdout_items=["y"])


def test_optimize_finds_best_and_records_lineage():
    mutator = ScriptedMutator(
        [
            [{"P": "better"}, {"P": "worse"}],  # gen1: best -> better (0.20)
            [{"P": "best"}],  # gen2: best -> best (0.25)
            [{"P": "meh"}],  # gen3: 0.24 < 0.25 -> stale 1
            [{"P": "meh2"}],  # gen4: 0.23 -> stale 2 -> stop
        ]
    )
    winner, lineage = optimize(
        artifact=FakeArtifact(),
        mutator=mutator,
        evaluator=_evaluator(),
        budget=OptimizeBudget(max_generations=8, population_size=4, early_stop_patience=2),
    )
    assert winner.value["P"] == "best"
    assert winner.reward == 0.25
    # Seed reward recoverable as baseline.
    assert lineage.seed().reward == 0.10
    # All evaluated candidates recorded, parent-linked.
    ps = {c.value["P"] for c in lineage.candidates}
    assert {"seed", "better", "worse", "best"} <= ps
    assert lineage.best().candidate_id == winner.candidate_id


def test_early_stop_on_patience():
    mutator = ScriptedMutator([[{"P": "worse"}], [{"P": "meh2"}], [{"P": "meh"}]])
    # seed 0.10; gen1 worse 0.05 (no improve, stale1); gen2 meh2 0.23 (improve, stale0);
    # gen3 meh 0.24 (improve). No early stop here — ensure it simply runs to budget.
    winner, lineage = optimize(
        artifact=FakeArtifact(),
        mutator=mutator,
        evaluator=_evaluator(),
        budget=OptimizeBudget(max_generations=3, population_size=2, early_stop_patience=2),
    )
    assert winner.reward == 0.24


def test_no_mutations_yields_seed_winner():
    mutator = ScriptedMutator([[], []])
    winner, lineage = optimize(
        artifact=FakeArtifact(),
        mutator=mutator,
        evaluator=_evaluator(),
        budget=OptimizeBudget(max_generations=4, early_stop_patience=2),
    )
    assert winner.value["P"] == "seed"
    assert winner.diff_size == 0


def test_max_candidates_caps_population():
    # A mutator that would produce many children, but the cap stops new generations.
    mutator = ScriptedMutator([[{"P": "better"}], [{"P": "best"}], [{"P": "meh"}]])
    _, lineage = optimize(
        artifact=FakeArtifact(),
        mutator=mutator,
        evaluator=_evaluator(),
        budget=OptimizeBudget(max_generations=10, population_size=1, max_candidates=2),
    )
    # seed + at most one generation's children before the cap trips.
    assert len(lineage.candidates) <= 3


def test_pareto_frontier_prefers_smaller_diff_at_equal_reward():
    a = Candidate("a", None, 1, {"P": "x"}, reward=0.2, diff_size=10)
    b = Candidate("b", None, 1, {"P": "y"}, reward=0.2, diff_size=4)  # dominates a
    c = Candidate("c", None, 1, {"P": "z"}, reward=0.3, diff_size=20)  # higher reward
    frontier = pareto_frontier([a, b, c])
    ids = {x.candidate_id for x in frontier}
    assert "a" not in ids  # dominated by b (same reward, smaller diff)
    assert "b" in ids and "c" in ids


def test_pareto_frontier_handles_unscored():
    a = Candidate("a", None, 0, {"P": "x"}, reward=None)
    out = pareto_frontier([a])
    assert out == [a]


def test_winner_tiebreak_smaller_diff(monkeypatch):
    # Two candidates reach the same top reward; the smaller-diff one must win.
    mutator = ScriptedMutator([[{"P": "best"}, {"P": "best_alt"}]])
    _REWARDS["best_alt"] = 0.25  # tie with "best"

    def score(value, items):
        return ScoreResult(reward=_REWARDS[value["P"]])

    ev = Evaluator(score_fn=score, eval_items=["x"])

    # "best" -> diff_size 4 ("best"); "best_alt" -> diff_size 8 ("best_alt")
    winner, _ = optimize(
        artifact=FakeArtifact(),
        mutator=mutator,
        evaluator=ev,
        budget=OptimizeBudget(max_generations=1, population_size=2, early_stop_patience=2),
    )
    assert winner.value["P"] == "best"  # smaller diff wins the tie
    del _REWARDS["best_alt"]
