"""Tests for the SECScout orchestrator."""

from __future__ import annotations

import asyncio
import json
import textwrap
from pathlib import Path
from typing import Any

import pytest

from sibyl.research.edgar_client import EdgarResponse
from sibyl.research.filing_parser import (
    EightKItem,
    Form4Filing,
    Form4Transaction,
    LateFilingNotice,
    Schedule13Filing,
)
from sibyl.research.lazy_prices import LazyPricesResult
from sibyl.research.sec_scout import (
    DEFAULT_ANOMALY_THRESHOLD,
    FilingRef,
    SECScout,
    WatchEntry,
    WatchlistConfig,
    _parse_json_loose,
    build_prompt,
    load_watchlist,
    score_filing,
)

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "sec"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text()


# ---------------------------------------------------------------------------
# WatchlistConfig loader
# ---------------------------------------------------------------------------


def test_load_watchlist_missing_returns_empty(tmp_path):
    cfg = load_watchlist(tmp_path / "nope.toml")
    assert isinstance(cfg, WatchlistConfig)
    assert cfg.entries == []


def test_load_watchlist_parses(tmp_path):
    path = tmp_path / "watch.toml"
    path.write_text(
        textwrap.dedent(
            """
            form_types = ["8-K", "4"]
            anomaly_threshold = 65

            [[tickers]]
            ticker = "aapl"
            cik = "320193"
            company = "Apple Inc"
            watched = true

            [[tickers]]
            ticker = "MSFT"
            cik = "0000789019"
            """
        ).strip()
    )
    cfg = load_watchlist(path)
    assert cfg.anomaly_threshold == 65
    assert cfg.form_types == ["8-K", "4"]
    assert cfg.entries[0].ticker == "AAPL"
    assert cfg.entries[0].cik == "0000320193"
    assert cfg.entries[0].watched is True
    assert cfg.entries[1].ticker == "MSFT"


def test_ship_watchlist_toml_valid():
    """The watchlist we ship must parse cleanly and hit >=45 tickers."""
    path = Path(__file__).resolve().parents[3] / "configs" / "sec_watchlist.toml"
    cfg = load_watchlist(path)
    assert len(cfg.entries) >= 45
    assert cfg.form_types
    # CIKs must be 10-digit zero-padded
    for entry in cfg.entries:
        assert len(entry.cik) == 10
        assert entry.cik.isdigit()


# ---------------------------------------------------------------------------
# score_filing
# ---------------------------------------------------------------------------


def _fref(ticker: str, form: str) -> FilingRef:
    return FilingRef(
        ticker=ticker,
        cik="0000000001",
        accession="0000000001-26-000001",
        form_type=form,
        filing_date="2026-04-23",
        primary_document="primary.htm",
    )


def test_score_8k_restatement_is_high():
    parsed = [EightKItem(item="4.02", title="Non-reliance", body="restating")]
    score, summary = score_filing(_fref("ACME", "8-K"), parsed)
    assert score >= 85
    assert "4.02" in summary["items"]


def test_score_8k_exec_departure_scores_60():
    parsed = [EightKItem(item="5.02", title="Departure", body="resigned")]
    score, _ = score_filing(_fref("ACME", "8-K"), parsed)
    assert score == 60


def test_score_8k_merger_agreement_scores_55():
    parsed = [EightKItem(item="1.01", title="Merger", body="merger")]
    score, _ = score_filing(_fref("ACME", "8-K"), parsed)
    assert score == 55


def test_score_8k_other_event_low():
    parsed = [EightKItem(item="8.01", title="Buyback", body="buyback")]
    score, _ = score_filing(_fref("ACME", "8-K"), parsed)
    assert score == 30


def test_score_form4_opportunistic_sell_officer():
    parsed = Form4Filing(
        issuer_name="Acme",
        issuer_cik="1",
        issuer_ticker="ACME",
        reporting_owner_name="Jane Doe",
        reporting_owner_cik="2",
        is_director=False,
        is_officer=True,
        officer_title="CFO",
        is_ten_percent_owner=False,
        transactions=[
            Form4Transaction(
                security_title="Common",
                transaction_date="2026-04-22",
                transaction_code="S",
                shares=50000,
                price=200.0,
                acquired_disposed="D",
                shares_owned_after=75000,
                is_derivative=False,
                rule_10b5_1=False,
            )
        ],
    )
    score, summary = score_filing(_fref("ACME", "4"), parsed)
    # Non-planned officer sale w/ $10m value: 65 baseline + 15 size bump = 80
    assert score == 80
    assert summary["has_sales"] is True
    assert summary["all_10b5_1"] is False


def test_score_form4_planned_sale_scores_low():
    parsed = Form4Filing(
        issuer_name="Acme",
        issuer_cik="1",
        issuer_ticker="ACME",
        reporting_owner_name="Jane",
        reporting_owner_cik="2",
        is_director=False,
        is_officer=True,
        officer_title="CFO",
        is_ten_percent_owner=False,
        transactions=[
            Form4Transaction(
                security_title="Common",
                transaction_date="2026-04-22",
                transaction_code="S",
                shares=10000,
                price=400.0,
                acquired_disposed="D",
                shares_owned_after=890000,
                is_derivative=False,
                rule_10b5_1=True,
            )
        ],
    )
    score, _ = score_filing(_fref("ACME", "4"), parsed)
    # All 10b5-1 sales -> no anomaly bump.
    assert score == 0


def test_score_13d_new_stake():
    parsed = Schedule13Filing(
        form_type="SC 13D",
        subject_company="Acme",
        reporter_name="Activist",
        percent_of_class=6.4,
        shares=1000,
        purpose="engage",
    )
    score, summary = score_filing(_fref("ACME", "SC 13D"), parsed)
    assert score >= 60
    assert summary["reporter"] == "Activist"


def test_score_13d_amendment_lower():
    parsed = Schedule13Filing(
        form_type="SC 13D/A",
        subject_company="Acme",
        reporter_name="Activist",
        percent_of_class=6.4,
        shares=1000,
        purpose="engage",
    )
    score, _ = score_filing(_fref("ACME", "SC 13D/A"), parsed)
    assert score < 60


def test_score_13g_passive_is_lowest():
    parsed = Schedule13Filing(
        form_type="SC 13G",
        subject_company="Acme",
        reporter_name="BlackRock",
        percent_of_class=7.8,
        shares=1,
        purpose="",
    )
    score, _ = score_filing(_fref("ACME", "SC 13G"), parsed)
    assert score == 25


def test_score_nt_10k_70_baseline():
    parsed = LateFilingNotice(form_type="NT 10-K", reason="restatement review")
    score, _ = score_filing(_fref("ACME", "NT 10-K"), parsed)
    assert score == 70


def test_score_10k_uses_lazy_prices_score():
    lazy = LazyPricesResult(
        risk_factor_similarity=0.4,
        mdna_similarity=0.6,
        composite_similarity=0.48,
        risk_factor_change=0.6,
        mdna_change=0.4,
        score=52,
    )
    score, summary = score_filing(_fref("ACME", "10-K"), None, lazy=lazy)
    assert score == 52
    assert summary["risk_factor_change"] == pytest.approx(0.6)


# ---------------------------------------------------------------------------
# Prompt builder + JSON loose parse
# ---------------------------------------------------------------------------


def test_build_prompt_has_ticker_and_form():
    p = build_prompt(_fref("ACME", "8-K"), [], "short body")
    assert "ACME" in p
    assert "8-K" in p


def test_parse_json_loose_plain():
    assert _parse_json_loose('{"a": 1}') == {"a": 1}


def test_parse_json_loose_fenced():
    assert _parse_json_loose('```json\n{"a": 2}\n```') == {"a": 2}


def test_parse_json_loose_prose_then_json():
    out = _parse_json_loose('Sure, here you go: {"a": 3, "b": "hi"}')
    assert out["a"] == 3


def test_parse_json_loose_bad_input_returns_raw():
    out = _parse_json_loose("no json here")
    assert "raw_text" in out


# ---------------------------------------------------------------------------
# Full orchestrator — stub clients
# ---------------------------------------------------------------------------


class _StubLLM:
    """Tiny stand-in that mimics the anthropic SDK's `.messages.create()` shape."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload
        self.calls: list[dict[str, Any]] = []

        class _Messages:
            def create(inner_self, **kwargs):  # type: ignore[no-self-argument, misc]
                self.calls.append(kwargs)
                text = json.dumps(self._payload)

                class _Block:
                    def __init__(self, t: str) -> None:
                        self.text = t

                class _Msg:
                    content = [_Block(text)]

                return _Msg()

        self.messages = _Messages()


class _StubEdgarClient:
    """Implements the slice of EdgarClient SECScout calls."""

    def __init__(self, submissions: dict[str, Any], docs: dict[str, bytes]) -> None:
        self._submissions = submissions
        self._docs = docs
        self._closed = False

    async def get_submissions(self, cik: str) -> dict[str, Any]:
        return self._submissions.get(str(cik).zfill(10), {})

    async def get_filing_document(self, cik: str, accession: str, filename: str) -> EdgarResponse:
        body = self._docs.get(accession, b"")
        return EdgarResponse(
            url=f"stub://{accession}/{filename}",
            status_code=200 if body else 404,
            text=body.decode("utf-8", errors="replace"),
            content=body,
            headers={},
        )

    async def aclose(self) -> None:
        self._closed = True


def _make_scout(tmp_path: Path, *, llm=None, edgar=None) -> SECScout:
    wl = tmp_path / "watch.toml"
    wl.write_text(
        textwrap.dedent(
            """
            form_types = ["8-K", "4", "10-K", "NT 10-K", "SC 13D"]
            anomaly_threshold = 50

            [[tickers]]
            ticker = "ACME"
            cik = "0000000001"
            company = "Acme"

            [[tickers]]
            ticker = "WATCH"
            cik = "0000000002"
            watched = true
            """
        ).strip()
    )
    return SECScout(
        watchlist_path=wl,
        data_dir=tmp_path / "data",
        client=edgar,
        llm_client=llm,
    )


def test_alert_uses_sec_scout_event_type_not_risk_breach(tmp_path):
    """OPS 2026-07: the SEC scout previously fired notify("risk_breach", ...),
    which defaulted to CRITICAL and flooded the incident tracker (issue #1520,
    'risk_breach||tsla|[sec scout] ...'). It must now use its own 'sec_scout'
    event type so severity routing + the incident allowlist treat it as a
    research notice, not a critical risk breach."""
    from unittest.mock import AsyncMock

    scout = _make_scout(tmp_path)
    mock_notifier = AsyncMock()
    scout._webhook = mock_notifier
    scout._webhook_probed = True
    filing = FilingRef(
        ticker="ACME",
        cik="0000000001",
        accession="0000000001-26-000001",
        form_type="8-K",
        filing_date="2026-04-23",
        primary_document="restatement.htm",
    )
    asyncio.run(scout._alert(filing, 90, {"score_breakdown": {}}, {"summary": "s"}))
    assert mock_notifier.notify.await_count == 1
    assert mock_notifier.notify.call_args[0][0] == "sec_scout"


def test_process_8k_fires_alert_and_writes_jsonl(tmp_path):
    body = _read("8-K-item-4.02-restatement.xml").encode("utf-8")
    submissions = {
        "0000000001": {
            "filings": {
                "recent": {
                    "form": ["8-K"],
                    "filingDate": ["2026-04-23"],
                    "accessionNumber": ["0000000001-26-000001"],
                    "primaryDocument": ["restatement.htm"],
                    "size": [len(body)],
                }
            }
        }
    }
    edgar = _StubEdgarClient(submissions, {"0000000001-26-000001": body})
    llm = _StubLLM(
        {
            "summary": "Company restated financials",
            "material": True,
            "suggested_direction": "short",
            "confidence": 0.85,
            "rationale": "Accounting restatement",
        }
    )

    scout = _make_scout(tmp_path, llm=llm, edgar=edgar)
    filing = FilingRef(
        ticker="ACME",
        cik="0000000001",
        accession="0000000001-26-000001",
        form_type="8-K",
        filing_date="2026-04-23",
        primary_document="restatement.htm",
    )
    result = asyncio.run(scout.process_filing(filing))
    assert result.anomaly_score >= 85
    assert result.alert_fired is True
    assert result.llm_extraction.get("suggested_direction") == "short"

    # Alert JSONL was written
    alerts_dir = tmp_path / "data" / "alerts"
    jsonl_files = list(alerts_dir.glob("*.jsonl"))
    assert jsonl_files
    content = jsonl_files[0].read_text().strip()
    rec = json.loads(content.splitlines()[0])
    assert rec["ticker"] == "ACME"
    assert rec["anomaly_score"] >= 85


def test_alert_webhook_is_informational_not_risk_breach(tmp_path):
    """Scout findings are analyst output — system/info, never risk_breach.

    Regression for TSLA incident #1520 (2026-07-29): the old "risk_breach"
    event type defaults to critical severity, so every material filing minted
    a critical incident + GitHub issue + Slack page. Info severity is not
    incident-actionable (INCIDENT_SEVERITIES = {critical, warning}).
    """
    calls: list[dict[str, Any]] = []

    class _FakeNotifier:
        async def notify(self, event_type, message, details=None, *, severity=None):
            calls.append({"event_type": event_type, "message": message, "severity": severity})
            return True

    scout = _make_scout(tmp_path)
    scout._webhook = _FakeNotifier()
    scout._webhook_probed = True
    filing = FilingRef(
        ticker="ACME",
        cik="0000000001",
        accession="0000000001-26-000001",
        form_type="8-K",
        filing_date="2026-04-23",
        primary_document="restatement.htm",
    )
    fired = asyncio.run(scout._alert(filing, 90, {"summary": "x"}, {"material": True}))
    assert fired is True
    assert len(calls) == 1
    assert calls[0]["event_type"] == "system"
    assert calls[0]["severity"] == "info"
    assert "[SEC scout] ACME" in calls[0]["message"]


def test_process_watched_ticker_always_alerts(tmp_path):
    body = _read("8-K-item-8.01-other.xml").encode("utf-8")  # scores 30, below threshold
    submissions: dict[str, Any] = {}
    edgar = _StubEdgarClient(submissions, {"0000000002-26-000001": body})
    llm = _StubLLM({"summary": "Buyback", "material": False, "suggested_direction": "neutral"})

    scout = _make_scout(tmp_path, llm=llm, edgar=edgar)
    filing = FilingRef(
        ticker="WATCH",
        cik="0000000002",
        accession="0000000002-26-000001",
        form_type="8-K",
        filing_date="2026-04-23",
        primary_document="primary.htm",
    )
    result = asyncio.run(scout.process_filing(filing))
    # Under-threshold score, but ticker is "watched" -> alert fires.
    assert result.anomaly_score < 50
    assert result.alert_fired is True


def test_extraction_cache_hit_avoids_second_llm_call(tmp_path):
    body = _read("8-K-item-4.02-restatement.xml").encode("utf-8")
    submissions: dict[str, Any] = {}
    edgar = _StubEdgarClient(submissions, {"A-B-C": body})
    llm = _StubLLM({"summary": "cached", "material": True})

    scout = _make_scout(tmp_path, llm=llm, edgar=edgar)
    filing = FilingRef(
        ticker="ACME",
        cik="0000000001",
        accession="A-B-C",
        form_type="8-K",
        filing_date="2026-04-23",
        primary_document="primary.htm",
    )
    asyncio.run(scout.process_filing(filing))
    asyncio.run(scout.process_filing(filing))
    # Second call must be served from the on-disk cache, not a fresh LLM call.
    assert len(llm.calls) == 1


def test_list_new_filings_filters_by_form(tmp_path):
    # Submissions doc with one 8-K and one 4 and one unrelated form.
    submissions = {
        "0000000001": {
            "filings": {
                "recent": {
                    "form": ["8-K", "4", "13F-HR"],
                    "filingDate": ["2026-04-23", "2026-04-22", "2026-04-21"],
                    "accessionNumber": [
                        "0000000001-26-000001",
                        "0000000001-26-000002",
                        "0000000001-26-000003",
                    ],
                    "primaryDocument": ["a.htm", "b.xml", "c.html"],
                    "size": [10, 20, 30],
                }
            }
        }
    }
    edgar = _StubEdgarClient(submissions, {})
    scout = _make_scout(tmp_path, edgar=edgar)

    from datetime import UTC, datetime, timedelta

    # Wide window so calendar-rot doesn't tip the 2026-04-22 row past the
    # since boundary on a fresh runner clock (failed at days=5 once the
    # wall clock crossed 2026-04-27).
    filings = asyncio.run(scout.list_new_filings(since=datetime.now(UTC) - timedelta(days=365)))
    forms = sorted(f.form_type for f in filings)
    # 13F-HR is NOT in watchlist form_types.
    assert "13F-HR" not in forms
    assert "8-K" in forms
    assert "4" in forms


def test_anomaly_threshold_default():
    assert DEFAULT_ANOMALY_THRESHOLD == 70


def test_watch_entry_dataclass():
    e = WatchEntry(ticker="X", cik="0000000001", company="X Inc", watched=True)
    assert e.ticker == "X"
    assert e.watched is True
