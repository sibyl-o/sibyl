"""Unit tests for the SEC-scout event-study reward (offline — fake LLM)."""

from __future__ import annotations

import json

import pandas as pd
import pytest

from sibyl.optim.rewards.sec_scout_prompt import (
    SecEvalRecord,
    assemble_panel,
    build_panel,
    build_reward_from_records,
    df_to_records,
    panel_hash,
    prompts_from_value,
    records_to_df,
    split_by_date,
)

_TEMPLATE = (
    "Filing: {form_type} {ticker} {cik} {accession} {filing_date}\n"
    "{parsed}\nBody:\n{body_excerpt}\nOutput JSON."
)


def test_prompts_from_value_returns_system_and_template():
    system, template = prompts_from_value(
        {"SYSTEM_PROMPT": "sys", "FILING_PROMPT_TEMPLATE": "tmpl {ticker}"}
    )
    assert system == "sys"
    assert template == "tmpl {ticker}"


def test_assemble_panel_pairs_filing_to_post_return():
    filings = {
        "AAA": pd.DataFrame(
            [{"date": "2025-01-10", "form_type": "8-K", "accession_number": "acc1", "cik": "1"}]
        )
    }
    prices = {
        "AAA": pd.DataFrame(
            {"date": pd.to_datetime(["2025-01-10", "2025-01-20"]), "close": [100.0, 110.0]}
        )
    }
    texts = {"acc1": "material event"}
    records = assemble_panel(filings=filings, prices=prices, texts=texts, horizon_days=5)
    assert len(records) == 1
    assert records[0].fwd_return == pytest.approx(0.10, abs=1e-9)
    assert records[0].filing_text == "material event"


def test_assemble_panel_skips_filing_without_text():
    filings = {
        "AAA": pd.DataFrame(
            [{"date": "2025-01-10", "form_type": "8-K", "accession_number": "acc1", "cik": "1"}]
        )
    }
    prices = {
        "AAA": pd.DataFrame(
            {"date": pd.to_datetime(["2025-01-10", "2025-01-20"]), "close": [100.0, 110.0]}
        )
    }
    assert assemble_panel(filings=filings, prices=prices, texts={}, horizon_days=5) == []


def _events(n: int = 6) -> list[SecEvalRecord]:
    return [
        SecEvalRecord(
            ticker=f"T{j}",
            accession=f"acc{j}",
            filing_date=f"2025-01-{10 + j:02d}",
            form_type="8-K",
            cik=str(j),
            filing_text=f"signal={j}",
            fwd_return=float(j),
        )
        for j in range(n)
    ]


def test_records_df_roundtrip_and_hash():
    recs = _events(2)
    back = df_to_records(records_to_df(recs))
    assert [r.accession for r in back] == ["acc0", "acc1"]
    assert back[0].fwd_return == 0.0
    assert panel_hash(recs) == panel_hash(back)


def test_split_by_date_holds_out_latest():
    recs = _events(6)
    train, holdout = split_by_date(recs, holdout_fraction=0.34)
    assert all(r.filing_date < "2025-01-14" for r in train)
    assert holdout  # latest dates held out


def _fake_llm(*, good: bool, broken: bool = False):
    def fn(system: str, user: str) -> str:
        if broken:
            return "not json"
        if good and "MAGIC" in system and "signal=" in user:
            n = int(user.split("signal=")[1].split()[0].split("\n")[0])
            return json.dumps(
                {"suggested_direction": "long", "confidence": n / 6.0, "material": True}
            )
        return json.dumps({"suggested_direction": "neutral", "confidence": 0.0, "material": False})

    return fn


def test_score_fn_rewards_signed_conviction_vs_return():
    records = _events(6)
    good = build_reward_from_records(records, llm_fn=_fake_llm(good=True), holdout_fraction=0.34)
    plain = build_reward_from_records(records, llm_fn=_fake_llm(good=False), holdout_fraction=0.34)

    good_v = {"SYSTEM_PROMPT": "scan filings MAGIC", "FILING_PROMPT_TEMPLATE": _TEMPLATE}
    plain_v = {"SYSTEM_PROMPT": "scan filings", "FILING_PROMPT_TEMPLATE": _TEMPLATE}

    good_r = good.score_fn(good_v, good.eval_items).reward
    plain_r = plain.score_fn(plain_v, plain.eval_items).reward
    assert good_r > plain_r
    assert good_r == pytest.approx(1.0, abs=1e-6)  # monotone signed conviction vs return


def test_smoke_detects_unparseable_output():
    records = _events(6)
    bundle = build_reward_from_records(
        records, llm_fn=_fake_llm(good=True, broken=True), holdout_fraction=0.34
    )
    rep = bundle.smoke_eval_fn({"SYSTEM_PROMPT": "MAGIC", "FILING_PROMPT_TEMPLATE": _TEMPLATE})
    assert rep.n_ok == 0
    assert rep.failures


def test_build_panel_requires_fetcher(tmp_path):
    with pytest.raises(ValueError, match="fetch_fn"):
        build_panel(repo_dir=tmp_path)
