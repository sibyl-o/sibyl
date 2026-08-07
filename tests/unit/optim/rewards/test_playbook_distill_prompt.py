"""Unit tests for the playbook-distillation prompt LLM-judge reward (offline).

The distiller LLM and the judge are injected stubs; the compose + parse path is
the REAL ``playbook_synthesis._build_prompt`` / ``_parse_playbook`` (loaded by
path, ``DISTILL_PROMPT_TEMPLATE`` monkeypatched). No network / PG / ``claude``.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from sibyl.optim.rewards import get_reward, get_spec
from sibyl.optim.rewards import playbook_distill_prompt as pdp

_REPO = Path(__file__).resolve().parents[4]

# A well-formed distilled playbook (parseable by _parse_playbook: has signature,
# trigger_kind, title, and non-empty steps with valid diagnose/fix/verify phases).
_VALID_PB = json.dumps(
    {
        "signature": "sig:0",
        "trigger_kind": "kill_switch",
        "domain": "crypto",
        "title": "Restart after clearing the stale latch",
        "steps": [
            {
                "phase": "diagnose",
                "text": "read data/kill_switch_state.json",
                "evidence_ids": ["kill_switch:0"],
            },
            {"phase": "fix", "text": "run `sibyl kill-switches clear crypto`"},
            {"phase": "verify", "text": "one clean paper cycle in journalctl"},
        ],
        "evidence_ids": ["kill_switch:0"],
    }
)


@pytest.fixture(scope="module")
def syn():
    return pdp._load_synthesis(_REPO)


def _judge_stub(prompt: str) -> str:
    return json.dumps({"score": 0.8 if "clearing the stale latch" in prompt.lower() else 0.25})


def _records(n: int = 4) -> list[pdp.DistillEvalRecord]:
    return [
        pdp.DistillEvalRecord(
            trigger_kind="kill_switch",
            signature=f"sig:{i}",
            members=[
                {
                    "trigger_kind": "kill_switch",
                    "signature": f"sig:{i}",
                    "evidence_id": f"kill_switch:{i}",
                    "detail": "restart after clearing latch",
                }
            ],
            reference_playbook={"title": "ref", "steps": [{"phase": "diagnose", "text": "check"}]},
        )
        for i in range(n)
    ]


def _real_value(syn) -> dict[str, str]:
    return {"DISTILL_PROMPT_TEMPLATE": syn.DISTILL_PROMPT_TEMPLATE}


def _bundle(records, *, llm, judge=_judge_stub, holdout=0.34):
    return pdp.build_reward_from_records(
        records, llm_fn=llm, judge_fn=judge, repo_dir=_REPO, holdout_fraction=holdout
    )


# ── the parser contract this reward pins ───────────────────────────────


def test_parse_playbook_pins_the_json_contract(syn):
    assert syn._parse_playbook(_VALID_PB) is not None
    assert syn._parse_playbook(json.dumps({"skip": True})) is None
    assert syn._parse_playbook("garbage, not json") is None
    # missing the required "steps" key
    assert (
        syn._parse_playbook(json.dumps({"signature": "s", "trigger_kind": "k", "title": "t"}))
        is None
    )
    # an invalid step phase
    bad = json.dumps(
        {
            "signature": "s",
            "trigger_kind": "k",
            "title": "t",
            "steps": [{"phase": "nope", "text": "x"}],
        }
    )
    assert syn._parse_playbook(bad) is None


# ── (a) valid distillation scores in (0, 1] ────────────────────────────


def test_score_fn_rewards_valid_playbook(syn):
    bundle = _bundle(_records(6), llm=lambda _p: _VALID_PB, holdout=0.34)
    res = bundle.score_fn(_real_value(syn), bundle.eval_items)
    assert 0.0 < res.reward <= 1.0
    assert res.reward == pytest.approx(0.8, abs=1e-6)
    assert all(t.ok for t in res.traces)


# ── (b) structurally-invalid output scores 0, no exception ─────────────


def test_unparseable_playbook_scores_zero(syn):
    bundle = _bundle(_records(4), llm=lambda _p: "not a playbook", holdout=0.5)
    res = bundle.score_fn(_real_value(syn), bundle.eval_items)
    assert res.reward == 0.0
    assert all(not t.ok for t in res.traces)
    assert all(t.detail.get("reason") == "unparseable_playbook" for t in res.traces)


def test_skip_signal_scores_zero(syn):
    bundle = _bundle(_records(4), llm=lambda _p: json.dumps({"skip": True}), holdout=0.5)
    res = bundle.score_fn(_real_value(syn), bundle.eval_items)
    assert res.reward == 0.0
    assert all(not t.ok for t in res.traces)


# ── mutation gate short-circuits scoring (no LLM call) ─────────────────


def test_mutation_gate_blocks_scoring_before_any_llm_call(syn):
    calls: list[str] = []

    def _counting_llm(prompt: str) -> str:
        calls.append(prompt)
        return _VALID_PB

    bundle = _bundle(_records(4), llm=_counting_llm, holdout=0.5)
    bad_value = {
        "DISTILL_PROMPT_TEMPLATE": syn.DISTILL_PROMPT_TEMPLATE.replace(
            "{trajectories_json}", "TRAJ_GONE"
        )
    }
    res = bundle.score_fn(bad_value, bundle.eval_items)
    assert res.reward == 0.0
    assert not calls
    assert all(t.detail.get("reason") == "mutation_gate" for t in res.traces)


# ── (c) smoke catches loss of the JSON output-format contract ──────────


def _smoke(syn, mutated_template: str):
    bundle = _bundle(_records(4), llm=lambda _p: _VALID_PB, holdout=0.5)
    return bundle.smoke_eval_fn({"DISTILL_PROMPT_TEMPLATE": mutated_template})


def test_smoke_passes_real_template(syn):
    rep = _smoke(syn, syn.DISTILL_PROMPT_TEMPLATE)
    assert rep.n_ok == rep.n_total
    assert rep.n_total > 0


def test_smoke_catches_dropped_steps_key(syn):
    # If the template stops teaching "steps", the model stops emitting it and
    # _parse_playbook rejects every response.
    mutated = syn.DISTILL_PROMPT_TEMPLATE.replace('"steps"', '"actions"')
    rep = _smoke(syn, mutated)
    assert rep.n_ok == 0
    assert any('"steps"' in f.get("missing_contract_tokens", []) for f in rep.failures)


def test_smoke_catches_dropped_title_key(syn):
    mutated = syn.DISTILL_PROMPT_TEMPLATE.replace('"title"', '"headline"')
    rep = _smoke(syn, mutated)
    assert rep.n_ok == 0
    assert any('"title"' in f.get("missing_contract_tokens", []) for f in rep.failures)


# ── (d) panel round-trip serialize/deserialize equality ────────────────


def test_records_df_roundtrip_and_hash():
    recs = _records(3)
    back = pdp.df_to_records(pdp.records_to_df(recs))
    assert [(r.trigger_kind, r.signature) for r in back] == [
        (r.trigger_kind, r.signature) for r in recs
    ]
    assert back[0].members == recs[0].members
    assert back[0].reference_playbook == recs[0].reference_playbook
    assert pdp.panel_hash(recs) == pdp.panel_hash(back)


def test_split_records_holds_out_latest():
    train, holdout = pdp.split_records(_records(5), holdout_fraction=0.4)
    assert len(train) == 3
    assert len(holdout) == 2
    assert holdout[-1].signature == "sig:4"


# ── (e) ARTIFACT_SPECS resolvable via get_spec / get_reward ────────────


def test_spec_registered():
    spec = get_spec("playbook_distill_prompt")
    assert spec.file_rel == "scripts/playbook_synthesis.py"
    assert spec.symbols == ("DISTILL_PROMPT_TEMPLATE",)


def test_get_reward_resolvable_with_tmp_panel(tmp_path):
    # get_reward loads the SCRIPT by path from repo_dir → copy it into tmp.
    (tmp_path / "scripts").mkdir()
    shutil.copy(
        _REPO / "scripts" / "playbook_synthesis.py", tmp_path / "scripts" / "playbook_synthesis.py"
    )
    panel = tmp_path / "data" / "optim" / "playbook_distill_prompt_eval_panel.parquet"
    panel.parent.mkdir(parents=True)
    pdp.records_to_df(_records(4)).to_parquet(panel, index=False)
    bundle = get_reward("playbook_distill_prompt", repo_dir=tmp_path)
    assert bundle.eval_items
    assert callable(bundle.score_fn)
