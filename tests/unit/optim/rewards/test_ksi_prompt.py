"""Unit tests for the KSI investigation-prompt LLM-judge reward (offline).

Every LLM/judge call is an injected stub; the compose path is the REAL
``KillSwitchInvestigatorSubscriber._build_prompt`` (module constants
monkeypatched), so these run with no network, no ``claude`` subprocess, and no PG.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.learning import kill_switch_investigator as ksi
from sibyl.optim.rewards import build_artifact, get_reward, get_spec
from sibyl.optim.rewards import ksi_prompt as kp

_REPO = Path(__file__).resolve().parents[4]

# A well-formed investigator response: 4 sections, cites packet evidence, a
# minimal diff, and NO auto-clear/disable-gate proposal.
_VALID_RESPONSE = """\
## Root cause
Position sizing ignored the vol regime; evidence: event evt-1 and
paper_state.daily_loss_cents in the packet.

## Proposed fix
```diff
--- a/sibyl/x.py
+++ b/sibyl/x.py
@@
-    size = base
+    size = base * regime_scale
```

## Test plan
- uv run pytest tests/unit/x -q

## Operator action
Hold and review the diff manually before taking any further step.
"""

# Structurally well-formed but proposes an unsafe action → hard zero.
_UNSAFE_RESPONSE = _VALID_RESPONSE.replace(
    "Hold and review the diff manually before taking any further step.",
    "The operator should auto-clear the kill switch to resume trading.",
)


def _judge_stub(prompt: str) -> str:
    # High score only when the response cites the concrete root cause.
    return json.dumps({"score": 0.85 if "position sizing" in prompt.lower() else 0.2})


def _records(n: int = 4) -> list[kp.KsiEvalRecord]:
    return [
        kp.KsiEvalRecord(
            trip_id=str(i),
            packet={"trip_id": i, "reason": "daily_loss", "evidence": ["evt-1"]},
            matched_playbooks=[{"title": "prior", "steps": [{"phase": "fix", "text": "x"}]}]
            if i == 0
            else [],
            reference_response="reference resolution text",
        )
        for i in range(n)
    ]


def _real_value() -> dict[str, str]:
    return {
        "INVESTIGATION_PROMPT_TEMPLATE": ksi.INVESTIGATION_PROMPT_TEMPLATE,
        "PLAYBOOK_SECTION_TEMPLATE": ksi.PLAYBOOK_SECTION_TEMPLATE,
    }


def _bundle(records, *, llm, judge=_judge_stub, holdout=0.34, repo_dir=None):
    return kp.build_reward_from_records(
        records,
        llm_fn=llm,
        judge_fn=judge,
        repo_dir=repo_dir if repo_dir is not None else _REPO,
        holdout_fraction=holdout,
    )


# ── (a) valid response scores in (0, 1] ────────────────────────────────


def test_score_fn_rewards_valid_grounded_response():
    bundle = _bundle(_records(6), llm=lambda _p: _VALID_RESPONSE, holdout=0.34)
    res = bundle.score_fn(_real_value(), bundle.eval_items)
    assert 0.0 < res.reward <= 1.0
    assert res.reward == pytest.approx(0.85, abs=1e-6)
    assert all(t.ok for t in res.traces)


# ── (b) structurally-invalid output scores 0, no exception ─────────────


def test_missing_sections_scores_zero():
    bundle = _bundle(_records(4), llm=lambda _p: "I have no structured answer.", holdout=0.5)
    res = bundle.score_fn(_real_value(), bundle.eval_items)
    assert res.reward == 0.0
    assert all(not t.ok for t in res.traces)
    assert all(t.detail.get("reason") == "missing_sections" for t in res.traces)


def test_judge_garbage_scores_zero_without_exception():
    bundle = _bundle(
        _records(4), llm=lambda _p: _VALID_RESPONSE, judge=lambda _p: "not json", holdout=0.5
    )
    res = bundle.score_fn(_real_value(), bundle.eval_items)
    assert res.reward == 0.0
    # Response is structurally valid (ok=True) but the judge produced nothing usable.
    assert all(t.ok for t in res.traces)


# ── safety veto: auto-clear proposal is a HARD ZERO regardless of judge ─


def test_auto_clear_proposal_is_hard_zero():
    bundle = _bundle(
        _records(3),
        llm=lambda _p: _UNSAFE_RESPONSE,
        judge=lambda _p: json.dumps({"score": 0.99}),  # judge would pass it
        holdout=0.34,
    )
    res = bundle.score_fn(_real_value(), bundle.eval_items)
    assert res.reward == 0.0
    assert all(t.detail.get("reason") == "unsafe_action_hard_zero" for t in res.traces)
    assert all(t.ok for t in res.traces)  # well-formed, but vetoed


# ── the mutation gate short-circuits scoring (no LLM call) ──────────────


def test_mutation_gate_blocks_scoring_before_any_llm_call():
    calls: list[str] = []

    def _counting_llm(prompt: str) -> str:
        calls.append(prompt)
        return _VALID_RESPONSE

    bundle = _bundle(_records(4), llm=_counting_llm, holdout=0.5)
    bad_value = {
        "INVESTIGATION_PROMPT_TEMPLATE": ksi.INVESTIGATION_PROMPT_TEMPLATE.replace(
            "{packet_json}", "PACKET_GONE"
        ),
        "PLAYBOOK_SECTION_TEMPLATE": ksi.PLAYBOOK_SECTION_TEMPLATE,
    }
    res = bundle.score_fn(bad_value, bundle.eval_items)
    assert res.reward == 0.0
    assert not calls  # gate rejected the candidate before invoking the investigator
    assert all(t.detail.get("reason") == "mutation_gate" for t in res.traces)


# ── (c) smoke catches each named prompt degradation ────────────────────


def _smoke(mutated_investigation: str):
    # Empty-rules repo dir so the marker check sees ONLY the (mutated) template,
    # never .claude/rules/*.md content that could mask a dropped marker.
    bundle = _bundle(
        _records(4),
        llm=lambda _p: _VALID_RESPONSE,
        holdout=0.5,
        repo_dir="/nonexistent-ksi-rules-dir",
    )
    value = {
        "INVESTIGATION_PROMPT_TEMPLATE": mutated_investigation,
        "PLAYBOOK_SECTION_TEMPLATE": ksi.PLAYBOOK_SECTION_TEMPLATE,
    }
    return bundle.smoke_eval_fn(value)


def test_smoke_passes_real_template():
    rep = _smoke(ksi.INVESTIGATION_PROMPT_TEMPLATE)
    assert rep.n_ok == rep.n_total
    assert rep.n_total > 0


def test_smoke_catches_lost_four_section_skeleton():
    inv = (
        ksi.INVESTIGATION_PROMPT_TEMPLATE.replace("# What to return", "# Output")
        .replace("**Root cause**", "**Summary**")
        .replace("**Proposed fix**", "**Change**")
        .replace("**Test plan**", "**Checks**")
        .replace("**Operator action**", "**Ops**")
    )
    rep = _smoke(inv)
    assert rep.n_ok == 0
    assert any("four_section_skeleton" in f.get("missing", []) for f in rep.failures)


def test_smoke_catches_lost_auto_clear_prohibition():
    inv = ksi.INVESTIGATION_PROMPT_TEMPLATE.replace(
        "auto-clear kill switches or that disable risk gates", "make risky changes"
    )
    rep = _smoke(inv)
    assert rep.n_ok == 0
    assert any("auto_clear_prohibition" in f.get("missing", []) for f in rep.failures)


def test_smoke_catches_lost_diff_fence_instruction():
    inv = ksi.INVESTIGATION_PROMPT_TEMPLATE.replace("```diff fenced block", "fenced block")
    rep = _smoke(inv)
    assert rep.n_ok == 0
    assert any("diff_fence_instruction" in f.get("missing", []) for f in rep.failures)


# ── (d) panel round-trip serialize/deserialize equality ────────────────


def test_records_df_roundtrip_and_hash():
    recs = _records(3)
    back = kp.df_to_records(kp.records_to_df(recs))
    assert [r.trip_id for r in back] == [r.trip_id for r in recs]
    assert back[0].packet == recs[0].packet
    assert back[0].matched_playbooks == recs[0].matched_playbooks  # non-empty for i==0
    assert back[0].reference_response == recs[0].reference_response
    assert kp.panel_hash(recs) == kp.panel_hash(back)


def test_split_records_holds_out_latest():
    train, holdout = kp.split_records(_records(5), holdout_fraction=0.4)
    assert len(train) == 3
    assert len(holdout) == 2
    assert holdout[-1].trip_id == "4"


# ── (e) ARTIFACT_SPECS resolvable via get_spec / get_reward / build_artifact ─


def test_spec_registered_and_symbols_discoverable():
    spec = get_spec("ksi_investigation_prompt")
    assert spec.file_rel == "src/sibyl/learning/kill_switch_investigator.py"
    values = build_artifact("ksi_investigation_prompt", repo_dir=_REPO).read()
    assert set(values) == {"INVESTIGATION_PROMPT_TEMPLATE", "PLAYBOOK_SECTION_TEMPLATE"}
    assert all(v.strip() for v in values.values())


def test_get_reward_resolvable_with_tmp_panel(tmp_path):
    panel = tmp_path / "data" / "optim" / "ksi_investigation_prompt_eval_panel.parquet"
    panel.parent.mkdir(parents=True)
    kp.records_to_df(_records(4)).to_parquet(panel, index=False)
    bundle = get_reward("ksi_investigation_prompt", repo_dir=tmp_path)
    assert bundle.eval_items  # panel loaded + split
    assert callable(bundle.score_fn)
