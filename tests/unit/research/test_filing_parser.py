"""Tests for the filing parser (8-K / 10-K / Form 4 / 13D / NT)."""

from __future__ import annotations

from pathlib import Path

import pytest

from sibyl.research.filing_parser import (
    EightKItem,
    Form4Filing,
    LateFilingNotice,
    Schedule13Filing,
    html_to_text,
    parse_8k_items,
    parse_10k_sections,
    parse_filing,
    parse_form4,
    parse_late_filing,
    parse_schedule_13,
)

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "sec"


def read(name: str) -> str:
    return (FIXTURES / name).read_text()


# ---------------------------------------------------------------------------
# html_to_text
# ---------------------------------------------------------------------------


def test_html_to_text_strips_tags():
    html = "<html><body><p>Hello</p><p>World</p></body></html>"
    assert "Hello" in html_to_text(html)
    assert "World" in html_to_text(html)
    assert "<p>" not in html_to_text(html)


def test_html_to_text_accepts_bytes():
    text = html_to_text(b"<p>Hi</p>")
    assert "Hi" in text


# ---------------------------------------------------------------------------
# 8-K parsing
# ---------------------------------------------------------------------------


def test_parse_8k_5_02_exec_departure():
    items = parse_8k_items(read("8-K-item-5.02-exec-departure.xml"))
    codes = [it.item for it in items]
    assert "5.02" in codes
    item = next(it for it in items if it.item == "5.02")
    assert "resignation" in item.body.lower() or "resign" in item.body.lower()


def test_parse_8k_4_02_restatement():
    items = parse_8k_items(read("8-K-item-4.02-restatement.xml"))
    codes = [it.item for it in items]
    assert "4.02" in codes
    item = next(it for it in items if it.item == "4.02")
    assert "no longer be relied upon" in item.body.lower()


def test_parse_8k_1_01_ma_has_both_items():
    items = parse_8k_items(read("8-K-item-1.01-ma.xml"))
    codes = [it.item for it in items]
    assert "1.01" in codes
    assert "8.01" in codes  # the merger filing lists both


def test_parse_8k_2_02_earnings():
    items = parse_8k_items(read("8-K-item-2.02-earnings.xml"))
    codes = [it.item for it in items]
    assert "2.02" in codes


def test_parse_8k_8_01_other():
    items = parse_8k_items(read("8-K-item-8.01-other.xml"))
    codes = [it.item for it in items]
    assert "8.01" in codes
    item = next(it for it in items if it.item == "8.01")
    assert "repurchase" in item.body.lower()


def test_parse_8k_no_items_returns_empty():
    assert parse_8k_items("this document has no item headers") == []


# ---------------------------------------------------------------------------
# Form 4
# ---------------------------------------------------------------------------


def test_parse_form4_opportunistic():
    f = parse_form4(read("form-4-opportunistic-sell.xml"))
    assert isinstance(f, Form4Filing)
    assert f.issuer_ticker == "ACME"
    assert f.reporting_owner_name == "Doe Jane"
    assert f.is_officer is True
    assert f.officer_title == "Chief Financial Officer"
    assert len(f.transactions) == 1
    txn = f.transactions[0]
    assert txn.transaction_code == "S"
    assert txn.acquired_disposed == "D"
    assert txn.shares == pytest.approx(50000.0)
    assert txn.price == pytest.approx(182.45)
    assert txn.rule_10b5_1 is False


def test_parse_form4_planned_10b5_1():
    f = parse_form4(read("form-4-planned-10b5-1.xml"))
    assert f.reporting_owner_name == "Roe Richard"
    assert f.is_director is True
    assert f.is_officer is True
    assert len(f.transactions) == 1
    txn = f.transactions[0]
    assert txn.transaction_code == "S"
    assert txn.rule_10b5_1 is True


def test_parse_form4_bad_xml_raises():
    with pytest.raises(ValueError):
        parse_form4("<not-really-xml")


# ---------------------------------------------------------------------------
# 13D / 13G
# ---------------------------------------------------------------------------


def test_parse_13d_new_stake():
    f = parse_schedule_13(read("SC-13D-new-stake.xml"), form_type="SC 13D")
    assert isinstance(f, Schedule13Filing)
    assert "Activist Capital" in f.reporter_name
    assert f.percent_of_class == pytest.approx(6.4)
    assert "discussions with management" in f.purpose.lower()


def test_parse_13g_passive():
    f = parse_schedule_13(read("13G-passive.xml"), form_type="SC 13G")
    assert "BlackRock" in f.reporter_name
    assert f.percent_of_class == pytest.approx(7.8)


# ---------------------------------------------------------------------------
# NT 10-K / NT 10-Q
# ---------------------------------------------------------------------------


def test_parse_nt_10k():
    nt = parse_late_filing(read("NT-10-K-late.xml"), form_type="NT 10-K")
    assert isinstance(nt, LateFilingNotice)
    assert "revenue recognition" in nt.reason.lower()


def test_parse_nt_10q():
    nt = parse_late_filing(read("NT-10-Q-late.xml"), form_type="NT 10-Q")
    assert "impairment" in nt.reason.lower()


# ---------------------------------------------------------------------------
# 10-K section splitter
# ---------------------------------------------------------------------------


def test_10k_sections_extract_risk_and_mdna():
    sections = parse_10k_sections(read("10-K-risk-factors-current.htm"))
    rf = sections.risk_factors
    mda = sections.mdna
    assert "Cybersecurity" in rf or "cybersecurity" in rf.lower()
    assert "cloud infrastructure" in mda.lower() or "revenue" in mda.lower()


def test_10k_sections_missing():
    sections = parse_10k_sections("no items here at all")
    assert sections.risk_factors == ""
    assert sections.mdna == ""


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------


def test_parse_filing_dispatches_8k():
    items = parse_filing("8-K", read("8-K-item-8.01-other.xml"))
    assert isinstance(items, list)
    assert items and isinstance(items[0], EightKItem)


def test_parse_filing_dispatches_form4():
    f = parse_filing("4", read("form-4-opportunistic-sell.xml"))
    assert isinstance(f, Form4Filing)


def test_parse_filing_dispatches_13d():
    f = parse_filing("SC 13D", read("SC-13D-new-stake.xml"))
    assert isinstance(f, Schedule13Filing)


def test_parse_filing_dispatches_nt():
    nt = parse_filing("NT 10-K", read("NT-10-K-late.xml"))
    assert isinstance(nt, LateFilingNotice)


def test_parse_filing_dispatches_10k_sections():
    sections = parse_filing("10-K", read("10-K-risk-factors-current.htm"))
    # FilingSections has a sections dict.
    assert hasattr(sections, "sections")
    assert "1A" in sections.sections
