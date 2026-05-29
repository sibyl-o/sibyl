"""Unit tests for the Fed-statement reward layer (offline — fake analyst)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from sibyl.optim.rewards.fed_statement_prompt import (
    FedEvalRecord,
    assemble_panel,
    build_reward_from_records,
    df_to_records,
    panel_hash,
    prompts_from_value,
    records_to_df,
    split_by_date,
)


def test_assemble_panel_pairs_by_date():
    texts = {"2024-01-31": "hawkish text", "2024-03-20": "dovish text", "2024-05-01": ""}
    labels = {"2024-01-31": 0.25, "2024-03-20": -0.25, "2099-01-01": 0.0}
    records = assemble_panel(texts=texts, labels=labels)
    # Only overlapping dates with non-empty text → 2 records (05-01 empty text dropped).
    assert {r.fomc_date for r in records} == {"2024-01-31", "2024-03-20"}


def test_split_by_date_chronological_holdout():
    recs = [FedEvalRecord(d, "t", 0.1) for d in ("2024-01-31", "2024-03-20", "2024-05-01")]
    train, holdout = split_by_date(recs, holdout_fraction=0.34)
    assert [r.fomc_date for r in train] == ["2024-01-31", "2024-03-20"]
    assert [r.fomc_date for r in holdout] == ["2024-05-01"]


def test_records_df_roundtrip_and_hash():
    recs = [FedEvalRecord("2024-01-31", "txt", 0.25)]
    back = df_to_records(records_to_df(recs))
    assert back[0].fomc_date == "2024-01-31"
    assert back[0].label == 0.25
    assert panel_hash(recs) == panel_hash(back)


def test_prompts_from_value():
    p = prompts_from_value({"FED_INSTRUCTION": "be a fed analyst", "FED_OUTPUT_SPEC": "json spec"})
    assert p.instruction == "be a fed analyst"
    assert p.output_spec == "json spec"


class _FakeFed:
    """hawkish_score reads a number from the text when the prompt is 'good'."""

    def __init__(self, good: bool, *, broken: bool = False):
        self.good = good
        self.broken = broken

    def analyze(self, text, *, previous_score=None):
        if self.broken:
            return SimpleNamespace(hawkish_score=9.0)  # out of [-1,1]
        if self.good and "score=" in text:
            return SimpleNamespace(hawkish_score=float(text.split("score=")[1].split()[0]))
        return SimpleNamespace(hawkish_score=0.0)


def _records() -> list[FedEvalRecord]:
    # label increases with embedded score → a 'good' analyst yields perfect Spearman.
    vals = [-0.8, -0.3, 0.1, 0.5, 0.9]
    return [
        FedEvalRecord(f"2024-0{i + 1}-15", f"score={v}", label=float(i)) for i, v in enumerate(vals)
    ]


def test_score_fn_rewards_directional_correlation():
    records = _records()
    bundle = build_reward_from_records(
        records, analyst_factory=lambda p: _FakeFed("MAGIC" in p.instruction), holdout_fraction=0.4
    )
    base = {"FED_INSTRUCTION": "plain", "FED_OUTPUT_SPEC": "spec"}
    magic = {"FED_INSTRUCTION": "MAGIC analyst", "FED_OUTPUT_SPEC": "spec"}

    base_r = bundle.score_fn(base, bundle.eval_items).reward
    magic_r = bundle.score_fn(magic, bundle.eval_items).reward
    assert magic_r > base_r
    assert magic_r == pytest.approx(1.0, abs=1e-6)  # monotone embedded scores → Spearman 1


def test_smoke_detects_out_of_range():
    records = _records()
    bundle = build_reward_from_records(
        records, analyst_factory=lambda p: _FakeFed(True, broken=True), holdout_fraction=0.4
    )
    rep = bundle.smoke_eval_fn({"FED_INSTRUCTION": "x", "FED_OUTPUT_SPEC": "y"})
    assert rep.n_ok == 0
    assert rep.failures
