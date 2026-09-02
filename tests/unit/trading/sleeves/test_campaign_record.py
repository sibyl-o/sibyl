"""The FILED campaign record is what selectors key on — and it cannot drift.

Presence-selection (compute for whichever series files exist) was proved
forgeable by the #1871 producer findings; §9 amendment #2 replaces it with a
record frozen by value. These tests are the freeze mechanics: the filed
document's bytes, the record's fields, and the writer's wiring must all agree,
so editing any one of them alone is a red test.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from sibyl.trading.sleeves.campaign import WAVE_3B, CampaignRecord

REPO = Path(__file__).resolve().parents[4]


def test_the_filed_amendments_bytes_match_the_pinned_sha() -> None:
    """Editing the filed doc without re-pinning (a §9 event) must redden here."""
    doc = REPO / WAVE_3B.amendment_doc
    assert doc.exists(), f"the record points at a missing filing: {doc}"
    assert hashlib.sha256(doc.read_bytes()).hexdigest() == WAVE_3B.amendment_sha256


def test_the_record_is_the_registered_campaign_by_value() -> None:
    assert isinstance(WAVE_3B, CampaignRecord)
    assert WAVE_3B.family == "wave3b"
    assert WAVE_3B.members == ("spy_put_credit_spread",)
    assert WAVE_3B.member_series == ("ocaml_spy_put_credit_spread",)
    assert len(WAVE_3B.members) == len(WAVE_3B.member_series)
    assert WAVE_3B.benchmark_series == "benchmark_putwrite_v2"  # §2.3, frozen by value
    assert WAVE_3B.internal_control_series == "control_1n_w3b"  # secondary, ranking-only
    assert WAVE_3B.k_floor == 6  # §2.4 evaluability floor (operator 2026-08-19)


def test_the_filed_document_names_what_the_record_freezes() -> None:
    text = (REPO / WAVE_3B.amendment_doc).read_text()
    assert WAVE_3B.members[0] in text
    assert WAVE_3B.benchmark_series in text
    assert WAVE_3B.internal_control_series in text
    assert WAVE_3B.effective_date in text
    assert f"K ≥ {WAVE_3B.k_floor}" in text or f"K = {WAVE_3B.k_floor}" in text


def test_the_retired_absolute_floor_is_gone_from_the_rule() -> None:
    """MIN_CREDIT_CENTS = 60 governed until this filing; afterwards it may
    survive only as history in comments/docs — never as an assignment."""
    import re

    src = (REPO / "src/sibyl/trading/sleeves/rules/put_credit_spread.py").read_text()
    assert not re.search(r"^MIN_CREDIT_CENTS", src, re.M)
    from sibyl.trading.sleeves.rules import put_credit_spread as mod

    assert not hasattr(mod, "MIN_CREDIT_CENTS")


def test_the_returns_writer_keys_on_the_record_not_on_file_presence() -> None:
    src = (REPO / "scripts/write_options_sleeve_returns.py").read_text()
    assert "WAVE_3B.member_series" in src, (
        "the successor control must be selected by the FILED record"
    )
    assert "glob" not in src.split("WAVE_3B")[1][:400], (
        "no directory listing may feed the successor membership"
    )
