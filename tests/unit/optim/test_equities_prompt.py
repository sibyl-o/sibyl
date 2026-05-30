"""Unit tests for the equity-analyst reward layer (offline — fake analyst)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from sibyl.optim.evaluator import Evaluator
from sibyl.optim.loop import OptimizeBudget, optimize
from sibyl.optim.mutator import ReflectiveMutator
from sibyl.optim.rewards import build_artifact
from sibyl.optim.rewards.equities_prompt import (
    EvalRecord,
    assemble_panel,
    build_reward_from_records,
    df_to_records,
    panel_hash,
    prompts_from_value,
    records_to_df,
    split_by_date,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
PROMPTS_REL = "src/sibyl/domains/equities/analysis_prompts.py"


# ── pure panel assembly ────────────────────────────────────────────────


def _price_frame(closes: list[tuple[str, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        {"date": pd.to_datetime([d for d, _ in closes]), "close": [c for _, c in closes]}
    )


def _news_frame(rows: list[tuple[str, str, str]]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.to_datetime([d for d, _, _ in rows]),
            "title": [t for _, t, _ in rows],
            "description": [x for _, _, x in rows],
        }
    )


def test_assemble_panel_builds_records_and_fwd_return():
    prices, news = {}, {}
    for j in range(12):
        prices[f"T{j}"] = _price_frame(
            [("2024-12-01", 100.0), ("2025-01-31", 110.0), ("2025-03-15", 120.0 + j)]
        )
        news[f"T{j}"] = _news_frame([("2025-01-15", f"signal={j}", "ctx")])
    records = assemble_panel(
        prices=prices,
        news=news,
        as_of_dates=[pd.Timestamp("2025-01-31")],
        horizon_days=30,
        min_names_per_date=10,
    )
    assert len(records) == 12
    r0 = records[0]
    assert r0.as_of_date == "2025-01-31"
    assert "signal=0" in r0.news_text
    # fwd_return = close(>=as_of+30) / close(<=as_of) - 1 = (120)/110 - 1
    assert r0.fwd_return == pytest.approx(120.0 / 110.0 - 1.0, abs=1e-6)


def test_assemble_panel_drops_sparse_dates():
    prices, news = {}, {}
    for j in range(5):  # below min_names_per_date
        prices[f"T{j}"] = _price_frame([("2024-12-01", 100.0), ("2025-03-15", 120.0)])
        news[f"T{j}"] = _news_frame([("2025-01-15", "t", "d")])
    records = assemble_panel(
        prices=prices,
        news=news,
        as_of_dates=[pd.Timestamp("2025-01-31")],
        horizon_days=30,
        min_names_per_date=10,
    )
    assert records == []


def test_assemble_panel_skips_missing_news_or_return():
    prices = {"A": _price_frame([("2024-12-01", 100.0), ("2025-03-15", 120.0)])}
    news = {"A": _news_frame([("2025-06-01", "future", "d")])}  # news AFTER as_of → no text
    records = assemble_panel(
        prices=prices,
        news=news,
        as_of_dates=[pd.Timestamp("2025-01-31")],
        horizon_days=30,
        min_names_per_date=1,
    )
    assert records == []


def test_split_by_date_holds_out_latest():
    recs = [
        EvalRecord(f"T{j}", d, "n", 0.1) for d in ("2025-01-31", "2025-02-28") for j in range(3)
    ]
    train, holdout = split_by_date(recs, holdout_fraction=0.5)
    assert {r.as_of_date for r in train} == {"2025-01-31"}
    assert {r.as_of_date for r in holdout} == {"2025-02-28"}


def test_records_df_roundtrip_and_hash():
    recs = [EvalRecord("AAPL", "2025-01-31", "news", 0.05, fundamentals={"pe": 30})]
    df = records_to_df(recs)
    back = df_to_records(df)
    assert back[0].ticker == "AAPL"
    assert back[0].fundamentals == {"pe": 30}
    assert panel_hash(recs) == panel_hash(back)


def test_prompts_from_value():
    p = prompts_from_value(
        {
            "EQUITY_ANALYSIS_SYSTEM_PROMPT": "sys",
            "_FILING_FIELDS": "ff",
            "_NEWS_FIELDS": "nf",
            "_COMPOSITE_FIELDS": "cf",
        }
    )
    assert p.system == "sys"
    assert "ff" in p.filing_prompt
    assert "cf" in p.composite_prompt


# ── reward bundle (fake analyst) ───────────────────────────────────────


class _FakeAnalyst:
    """conviction reads 'signal=N' from news (if prompt has MAGIC), else constant 0.5."""

    def __init__(self, magic: bool, *, broken: bool = False):
        self.magic = magic
        self.broken = broken

    def analyze_stock(
        self, ticker, filing_text="", news_text="", fundamentals=None, company_name=""
    ):
        if self.broken:
            return SimpleNamespace(overall_conviction=5.0)  # out of range
        if self.magic and "signal=" in news_text:
            n = int(news_text.split("signal=")[1].split(".")[0].split()[0])
            return SimpleNamespace(overall_conviction=n / 12.0)
        return SimpleNamespace(overall_conviction=0.5)


def _signal_records(n_names: int = 12, dates=("2025-01-31", "2025-02-28")) -> list[EvalRecord]:
    recs = []
    for d in dates:
        for j in range(n_names):
            recs.append(EvalRecord(f"T{j}", d, f"signal={j}.", fwd_return=float(j)))
    return recs


def test_score_fn_rewards_correlated_conviction():
    records = _signal_records()
    bundle = build_reward_from_records(
        records, analyst_factory=lambda p: _FakeAnalyst("MAGIC" in p.system), holdout_fraction=0.5
    )
    seed_value = {
        "EQUITY_ANALYSIS_SYSTEM_PROMPT": "plain analyst",
        "_FILING_FIELDS": "f",
        "_NEWS_FIELDS": "n",
        "_COMPOSITE_FIELDS": "c",
    }
    magic_value = {**seed_value, "EQUITY_ANALYSIS_SYSTEM_PROMPT": "analyst MAGIC"}

    seed_ic = bundle.score_fn(seed_value, bundle.eval_items).reward
    magic_ic = bundle.score_fn(magic_value, bundle.eval_items).reward
    assert magic_ic > seed_ic
    assert magic_ic == pytest.approx(1.0, abs=1e-6)  # perfect rank correlation


def test_smoke_eval_detects_schema_break():
    records = _signal_records()
    ok_bundle = build_reward_from_records(
        records, analyst_factory=lambda p: _FakeAnalyst(True), holdout_fraction=0.5
    )
    rep_ok = ok_bundle.smoke_eval_fn(
        {
            "EQUITY_ANALYSIS_SYSTEM_PROMPT": "MAGIC",
            "_FILING_FIELDS": "f",
            "_NEWS_FIELDS": "n",
            "_COMPOSITE_FIELDS": "c",
        }
    )
    assert rep_ok.n_ok == rep_ok.n_total

    broken_bundle = build_reward_from_records(
        records, analyst_factory=lambda p: _FakeAnalyst(True, broken=True), holdout_fraction=0.5
    )
    rep_bad = broken_bundle.smoke_eval_fn(
        {
            "EQUITY_ANALYSIS_SYSTEM_PROMPT": "MAGIC",
            "_FILING_FIELDS": "f",
            "_NEWS_FIELDS": "n",
            "_COMPOSITE_FIELDS": "c",
        }
    )
    assert rep_bad.n_ok == 0
    assert rep_bad.failures


# ── end-to-end loop on the real reward shape ───────────────────────────


@pytest.fixture
def prompts_repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    dest = r / PROMPTS_REL
    dest.parent.mkdir(parents=True)
    dest.write_text((REPO_ROOT / PROMPTS_REL).read_text())
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=r, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=r, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=r, check=True)
    subprocess.run(["git", "add", "-A"], cwd=r, check=True)
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "seed"], cwd=r, check=True
    )
    return r


def test_optimize_finds_magic_prompt_with_real_reward(prompts_repo):
    import json

    records = _signal_records()
    bundle = build_reward_from_records(
        records, analyst_factory=lambda p: _FakeAnalyst("MAGIC" in p.system), holdout_fraction=0.5
    )
    artifact = build_artifact("equities_analysis_prompts", repo_dir=prompts_repo)
    # Mutator returns a system prompt containing MAGIC (the fake analyst's trigger).
    payload = json.dumps(
        {
            "EQUITY_ANALYSIS_SYSTEM_PROMPT": "You are a senior equity research analyst. MAGIC. JSON only."
        }
    )
    mutator = ReflectiveMutator(llm_fn=lambda s, u, t: payload)
    evaluator = Evaluator(
        score_fn=bundle.score_fn, eval_items=bundle.eval_items, holdout_items=bundle.holdout_items
    )
    winner, lineage = optimize(
        artifact=artifact,
        mutator=mutator,
        evaluator=evaluator,
        budget=OptimizeBudget(max_generations=2, population_size=2, early_stop_patience=1),
    )
    assert "MAGIC" in winner.value["EQUITY_ANALYSIS_SYSTEM_PROMPT"]
    assert winner.reward == pytest.approx(1.0, abs=1e-6)
    assert lineage.seed().reward < winner.reward
