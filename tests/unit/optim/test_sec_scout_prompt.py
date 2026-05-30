"""Unit tests for the SEC-scout event-study reward (offline — fake LLM)."""

from __future__ import annotations

import json

import pandas as pd
import pytest

from sibyl.optim.rewards.sec_scout_prompt import (
    SecEvalRecord,
    _eligible_filings,
    assemble_panel,
    build_panel,
    build_reward_from_records,
    df_to_records,
    make_edgar_fetch_fn,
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


# ── filing selection + build_panel wiring ──────────────────────────────


def _filings_df(rows):
    return pd.DataFrame(
        [
            {"date": d, "form_type": ft, "accession_number": acc, "primary_document_url": url}
            for d, ft, acc, url in rows
        ]
    ).assign(date=lambda x: pd.to_datetime(x["date"]))


def _prices_df(dates_closes):
    return pd.DataFrame(
        {
            "date": pd.to_datetime([d for d, _ in dates_closes]),
            "close": [c for _, c in dates_closes],
        }
    )


def test_eligible_filings_filters_and_caps():
    filings = {
        "AAA": _filings_df(
            [
                ("2025-01-10", "8-K", "a1", "http://x/a1.htm"),  # eligible
                ("2025-02-10", "8-K", "a2", "http://x/a2.htm"),  # eligible (newer)
                ("2025-01-10", "10-K", "a3", "http://x/a3.htm"),  # wrong form type
                ("2026-12-01", "8-K", "a4", "http://x/a4.htm"),  # no post-filing return
            ]
        )
    }
    prices = {
        "AAA": _prices_df([("2025-01-10", 100.0), ("2025-02-10", 105.0), ("2025-03-01", 110.0)])
    }
    elig = _eligible_filings(filings, prices, horizon_days=5, form_types=("8-K",), max_filings=10)
    accs = [e[2] for e in elig]
    assert "a3" not in accs  # 10-K filtered out
    assert "a4" not in accs  # no future price for the return
    assert accs == ["a2", "a1"]  # newest first


def test_eligible_filings_respects_cap():
    filings = {
        "AAA": _filings_df(
            [(f"2025-01-{10 + i:02d}", "8-K", f"a{i}", f"http://x/a{i}.htm") for i in range(5)]
        )
    }
    prices = {"AAA": _prices_df([("2025-01-01", 100.0), ("2025-06-01", 120.0)])}
    elig = _eligible_filings(filings, prices, horizon_days=5, form_types=("8-K",), max_filings=2)
    assert len(elig) == 2


def test_build_panel_with_injected_fetcher(tmp_path):
    data = tmp_path / "data" / "equities"
    (data / "filings").mkdir(parents=True)
    (data / "prices").mkdir(parents=True)
    _filings_df(
        [
            ("2025-01-10", "8-K", "a1", "http://x/a1.htm"),
            ("2025-02-10", "8-K", "a2", "http://x/a2.htm"),
            ("2025-01-10", "10-K", "skip", "http://x/skip.htm"),  # filtered
        ]
    ).to_parquet(data / "filings" / "AAA.parquet", index=False)
    _prices_df([("2025-01-10", 100.0), ("2025-02-10", 105.0), ("2025-03-01", 110.0)]).to_parquet(
        data / "prices" / "AAA.parquet", index=False
    )

    fetched: list[str] = []

    def fake_fetch(url: str) -> str:
        fetched.append(url)
        return "material 8-K body text"

    out = build_panel(repo_dir=tmp_path, data_dir=data, fetch_fn=fake_fetch, horizon_days=5)
    assert out.is_file()
    recs = df_to_records(pd.read_parquet(out))
    assert {r.accession for r in recs} == {"a1", "a2"}  # only the 8-Ks with returns
    assert "http://x/skip.htm" not in fetched  # 10-K never fetched


def test_make_edgar_fetch_fn_strips_html_and_caches(tmp_path, monkeypatch):
    import httpx

    calls = {"n": 0}

    class _Resp:
        text = "<html><body><p>Hello&nbsp;<b>EDGAR</b></p></body></html>"

        def raise_for_status(self):
            return None

    class _Client:
        def __init__(self, *a, **k):
            pass

        def get(self, url):
            calls["n"] += 1
            return _Resp()

    monkeypatch.setattr(httpx, "Client", _Client)
    fetch = make_edgar_fetch_fn(cache_dir=tmp_path / "cache", min_interval_s=0.0)

    t1 = fetch("http://sec/doc.htm")
    assert "Hello" in t1 and "EDGAR" in t1
    assert "<" not in t1  # HTML stripped
    assert calls["n"] == 1
    # Second call for the same URL is served from cache (no new GET).
    t2 = fetch("http://sec/doc.htm")
    assert t2 == t1
    assert calls["n"] == 1
