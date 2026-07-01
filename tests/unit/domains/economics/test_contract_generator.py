"""Economics paper contract generator (ADR-021: no unsettleable fictions).

Strike-less KXCPI-{YY}{MON} / KXPAYROLLS-{YY}{MON} / KXGDP-{YY}Q{N} ids are
event-level fictions, not real Kalshi market tickers (real ones carry strikes,
e.g. KXPAYROLLS-26NOV-T20000). The parser gives them threshold=None, so the
settler (cli/factory._make_economics_settler) skips them forever — every
recorded prediction became an unsettleable ledger orphan. The generator must
never emit them.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sibyl.domains.economics.contract_generator import generate_paper_contracts


def test_emits_only_year_end_rate_cut_count() -> None:
    contracts = generate_paper_contracts(as_of=datetime(2026, 3, 15, tzinfo=UTC))
    assert contracts == ["KXRATECUTCOUNT-26DEC31"]


def test_never_emits_strike_less_indicator_ids() -> None:
    for month in range(1, 13):
        contracts = generate_paper_contracts(as_of=datetime(2026, month, 15, tzinfo=UTC))
        for cid in contracts:
            assert not cid.startswith(("KXCPI-", "KXPAYROLLS-", "KXGDP-"))


def test_year_rolls_with_as_of() -> None:
    contracts = generate_paper_contracts(as_of=datetime(2027, 1, 2, tzinfo=UTC))
    assert contracts == ["KXRATECUTCOUNT-27DEC31"]
