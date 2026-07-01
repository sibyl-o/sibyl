"""Economics paper contract generator (ADR-021: no unsettleable fictions).

Strike-less event-level ids (KXCPI-{YY}{MON} / KXPAYROLLS-{YY}{MON} /
KXGDP-{YY}Q{N} / KXRATECUTCOUNT-{YY}DEC31) are fictions, not real Kalshi
market tickers (real ones carry strikes, e.g. KXPAYROLLS-26NOV-T20000,
KXRATECUTCOUNT-26DEC31-T3). The parser gives them threshold=None, so the
settler (cli/factory._make_economics_settler) skips them forever — every
recorded prediction became an unsettleable ledger orphan. The generator must
never emit them; it returns [] until it can source real strike ladders.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sibyl.domains.economics.contract_generator import generate_paper_contracts


def test_emits_nothing_until_strike_ful_generation_exists() -> None:
    assert generate_paper_contracts(as_of=datetime(2026, 3, 15, tzinfo=UTC)) == []


def test_never_emits_strike_less_indicator_ids() -> None:
    for month in range(1, 13):
        contracts = generate_paper_contracts(as_of=datetime(2026, month, 15, tzinfo=UTC))
        for cid in contracts:
            assert "-T" in cid.rsplit("-", 1)[-1] or cid.rsplit("-", 1)[-1].startswith(
                ("T", "B", "H", "C")
            ), f"strike-less id emitted: {cid}"
