"""Unit tests for the explain-prompt LLM-judge reward (offline — fake llm + judge)."""

from __future__ import annotations

import json

import pytest

from sibyl.optim.rewards.explain_prompt import (
    ExplainEvalRecord,
    build_reward_from_records,
    df_to_records,
    panel_hash,
    prompts_from_value,
    records_to_df,
    split_records,
)

# A template stand-in with the same placeholders + a MAGIC trigger the fakes key on.
_GOOD_TEMPLATE = "Diagnose {ticket_id} payload={payload} prior={prior}. MAGIC. Output JSON."
_PLAIN_TEMPLATE = "Diagnose {ticket_id} payload={payload} prior={prior}. Output JSON."


def _records(n: int = 6) -> list[ExplainEvalRecord]:
    return [ExplainEvalRecord(f"evt{i}", {"loss_cents": i * 100}, prior="") for i in range(n)]


def test_prompts_from_value_returns_template():
    assert prompts_from_value({"PROMPT_TEMPLATE": "abc"}) == "abc"


def test_split_records_holds_out_latest():
    train, holdout = split_records(_records(5), holdout_fraction=0.4)
    assert len(train) == 3
    assert len(holdout) == 2
    assert holdout[-1].event_id == "evt4"


def test_records_df_roundtrip_and_hash():
    recs = _records(2)
    back = df_to_records(records_to_df(recs))
    assert [r.event_id for r in back] == ["evt0", "evt1"]
    assert back[0].payload == {"loss_cents": 0}
    assert panel_hash(recs) == panel_hash(back)


def _fake_llm(*, good: bool, broken: bool = False):
    """Explain LLM: returns a valid root-cause JSON only when the template is 'good'."""

    def fn(prompt: str) -> str:
        if broken:
            return "not json at all"
        if "MAGIC" in prompt:
            return json.dumps(
                {
                    "root_cause": "position sizing ignored vol regime",
                    "contributing_factors": ["vol spike"],
                    "proposed_features": ["regime_vol_zscore: scale size by vol"],
                    "confidence": 0.7,
                    "is_recurring": False,
                }
            )
        # plain template → missing root_cause / bad confidence (schema-invalid)
        return json.dumps({"notes": "unsure", "confidence": 1.5})

    return fn


def _fake_judge(prompt: str) -> str:
    # Score proportional to whether the analysis names a concrete root cause.
    score = 0.9 if "position sizing" in prompt else 0.2
    return json.dumps({"score": score, "why": "stub"})


def test_score_fn_rewards_valid_grounded_analysis():
    records = _records(6)
    good = build_reward_from_records(
        records, llm_fn=_fake_llm(good=True), judge_fn=_fake_judge, holdout_fraction=0.34
    )
    good_reward = good.score_fn({"PROMPT_TEMPLATE": _GOOD_TEMPLATE}, good.eval_items).reward

    plain = build_reward_from_records(
        records, llm_fn=_fake_llm(good=False), judge_fn=_fake_judge, holdout_fraction=0.34
    )
    plain_reward = plain.score_fn({"PROMPT_TEMPLATE": _PLAIN_TEMPLATE}, plain.eval_items).reward

    assert good_reward > plain_reward
    assert good_reward == pytest.approx(0.9, abs=1e-6)  # judge score for the grounded analysis
    assert plain_reward == 0.0  # invalid analyses score 0


def test_broken_template_format_scores_zero():
    # A template with a spurious unknown {placeholder} → .format raises KeyError →
    # analysis None → 0 (the real risk when a mutation introduces a stray brace token).
    records = _records(4)
    bundle = build_reward_from_records(
        records, llm_fn=_fake_llm(good=True), judge_fn=_fake_judge, holdout_fraction=0.5
    )
    bad_template = "Diagnose {ticket_id} {oops_unknown} payload={payload} prior={prior}. MAGIC."
    res = bundle.score_fn({"PROMPT_TEMPLATE": bad_template}, bundle.eval_items)
    assert res.reward == 0.0
    assert all(not t.ok for t in res.traces)


def test_smoke_detects_invalid_output():
    records = _records(4)
    bundle = build_reward_from_records(
        records,
        llm_fn=_fake_llm(good=True, broken=True),
        judge_fn=_fake_judge,
        holdout_fraction=0.5,
    )
    rep = bundle.smoke_eval_fn({"PROMPT_TEMPLATE": _GOOD_TEMPLATE})
    assert rep.n_ok == 0
    assert rep.failures
