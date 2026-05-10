"""Tests for Kalshi event-level deduplication — prevent correlated-bet trap."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from sibyl.exchanges.kalshi.dedup import (
    dedupe_by_event,
    dedupe_contract_ids_by_event,
    event_ticker_of,
    is_correlated_pair,
)


@dataclass
class _Signal:
    """Minimal signal-like object for testing."""

    contract_id: str
    edge_cents: int


class TestEventTickerOf:
    def test_nhl_game_contract(self) -> None:
        assert event_ticker_of("KXNHLGAME-26APR16STLUTA-STL") == "KXNHLGAME-26APR16STLUTA"

    def test_nhl_opposite_side_same_event(self) -> None:
        a = event_ticker_of("KXNHLGAME-26APR16STLUTA-STL")
        b = event_ticker_of("KXNHLGAME-26APR16STLUTA-UTA")
        assert a == b  # same event, different outcomes

    def test_nfl_contract(self) -> None:
        assert event_ticker_of("KXNFLGAME-26SEP08KCBAL-KC") == "KXNFLGAME-26SEP08KCBAL"

    def test_no_hyphens_returns_unchanged(self) -> None:
        assert event_ticker_of("ABC123") == "ABC123"

    def test_single_hyphen(self) -> None:
        # "FOO-BAR" → event="FOO", outcome="BAR"
        assert event_ticker_of("FOO-BAR") == "FOO"


class TestIsCorrelatedPair:
    def test_opposite_sides_same_game_correlated(self) -> None:
        assert is_correlated_pair(
            "KXNHLGAME-26APR16STLUTA-STL",
            "KXNHLGAME-26APR16STLUTA-UTA",
        )

    def test_different_games_not_correlated(self) -> None:
        assert not is_correlated_pair(
            "KXNHLGAME-26APR16STLUTA-STL",
            "KXNHLGAME-26APR16LACGY-LA",
        )

    def test_same_contract_not_correlated(self) -> None:
        """A contract is not correlated with itself (deduping would break)."""
        assert not is_correlated_pair(
            "KXNHLGAME-26APR16STLUTA-STL",
            "KXNHLGAME-26APR16STLUTA-STL",
        )

    def test_different_sports(self) -> None:
        assert not is_correlated_pair(
            "KXNHLGAME-26APR16STLUTA-STL",
            "KXNFLGAME-26SEP08KCBAL-KC",
        )


class TestDedupeByEvent:
    def test_keeps_higher_edge_signal(self) -> None:
        sigs = [
            _Signal("KXNHLGAME-26APR16STLUTA-STL", edge_cents=18),
            _Signal("KXNHLGAME-26APR16STLUTA-UTA", edge_cents=16),
        ]
        result = dedupe_by_event(sigs)
        assert len(result) == 1
        assert result[0].contract_id == "KXNHLGAME-26APR16STLUTA-STL"
        assert result[0].edge_cents == 18

    def test_keeps_both_from_different_events(self) -> None:
        sigs = [
            _Signal("KXNHLGAME-26APR16STLUTA-STL", edge_cents=18),
            _Signal("KXNHLGAME-26APR16LACGY-LA", edge_cents=26),
        ]
        result = dedupe_by_event(sigs)
        assert len(result) == 2

    def test_actual_incident_data(self) -> None:
        """The exact 6-signal case from 2026-04-16 NHL session.

        Should reduce from 6 signals across 3 games to 3 signals.
        """
        sigs = [
            _Signal("KXNHLGAME-26APR16LACGY-LA", edge_cents=26),
            _Signal("KXNHLGAME-26APR16LACGY-CGY", edge_cents=24),  # correlated
            _Signal("KXNHLGAME-26APR16SJWPG-WPG", edge_cents=26),
            _Signal("KXNHLGAME-26APR16SJWPG-SJS", edge_cents=25),  # correlated
            _Signal("KXNHLGAME-26APR16STLUTA-STL", edge_cents=18),
            _Signal("KXNHLGAME-26APR16STLUTA-UTA", edge_cents=16),  # correlated
        ]
        result = dedupe_by_event(sigs)
        assert len(result) == 3
        # Higher-edge side wins each game
        survivors = {s.contract_id for s in result}
        assert survivors == {
            "KXNHLGAME-26APR16LACGY-LA",
            "KXNHLGAME-26APR16SJWPG-WPG",
            "KXNHLGAME-26APR16STLUTA-STL",
        }

    def test_empty_input(self) -> None:
        assert dedupe_by_event([]) == []

    def test_single_signal(self) -> None:
        sigs = [_Signal("KXNHLGAME-26APR16STLUTA-STL", edge_cents=18)]
        assert dedupe_by_event(sigs) == sigs

    def test_preserves_order(self) -> None:
        """Output order should match input order among survivors."""
        sigs = [
            _Signal("KXNHLGAME-26APR16LACGY-LA", edge_cents=26),
            _Signal("KXNHLGAME-26APR16STLUTA-STL", edge_cents=18),
            _Signal("KXNHLGAME-26APR16STLUTA-UTA", edge_cents=16),  # dropped
            _Signal("KXNHLGAME-26APR16SJWPG-WPG", edge_cents=26),
        ]
        result = dedupe_by_event(sigs)
        ids = [s.contract_id for s in result]
        assert ids == [
            "KXNHLGAME-26APR16LACGY-LA",
            "KXNHLGAME-26APR16STLUTA-STL",
            "KXNHLGAME-26APR16SJWPG-WPG",
        ]

    def test_tied_edge_keeps_first(self) -> None:
        """On tie, the first signal wins (>, not >=)."""
        sigs = [
            _Signal("KXNHLGAME-26APR16STLUTA-STL", edge_cents=18),
            _Signal("KXNHLGAME-26APR16STLUTA-UTA", edge_cents=18),
        ]
        result = dedupe_by_event(sigs)
        assert len(result) == 1
        assert result[0].contract_id == "KXNHLGAME-26APR16STLUTA-STL"

    def test_invalid_keep_strategy(self) -> None:
        with pytest.raises(ValueError, match="highest_edge"):
            dedupe_by_event([], keep="random")

    def test_handles_non_kalshi_contracts(self) -> None:
        """Works with any contract_id format, not just Kalshi."""
        sigs = [
            _Signal("BTC-YES", edge_cents=10),
            _Signal("ETH-YES", edge_cents=5),
        ]
        result = dedupe_by_event(sigs)
        # BTC and ETH are different "events" under this naive split
        assert len(result) == 2


class TestDedupeContractIdsByEvent:
    """String-level defense-in-depth dedup at config-load time."""

    def test_dedupes_nhl_binary_pair(self) -> None:
        """NHL game contracts encode date+matchup in the contract_id, so
        string-level event_ticker_of() is safe to dedup on."""
        ids = [
            "KXNHLGAME-26APR16STLUTA-STL",
            "KXNHLGAME-26APR16STLUTA-UTA",
        ]
        result = dedupe_contract_ids_by_event(ids)
        assert len(result) == 1
        # Alphabetical tie-break: STL < UTA
        assert result[0] == "KXNHLGAME-26APR16STLUTA-STL"

    def test_keeps_distinct_nhl_games(self) -> None:
        ids = [
            "KXNHLGAME-26APR16STLUTA-STL",
            "KXNHLGAME-26APR16LACGY-LA",
        ]
        result = dedupe_contract_ids_by_event(ids)
        assert set(result) == set(ids)

    def test_passes_mlb_through_unchanged(self) -> None:
        """MLB contract_ids drop the game date — string-level dedup would
        over-collapse across the season. They rely on contract_generator."""
        ids = [
            "KXMLB-26-WIN-NYY",
            "KXMLB-26-WIN-BOS",
            "KXMLB-26-WIN-LAD",
        ]
        result = dedupe_contract_ids_by_event(ids)
        assert result == ids

    def test_passes_nfl_through_unchanged(self) -> None:
        """NFL KXNFL-{YY}-WIN-{TEAM} pattern lacks game date too."""
        ids = [
            "KXNFL-26-WIN-KC",
            "KXNFL-26-WIN-BAL",
        ]
        result = dedupe_contract_ids_by_event(ids)
        assert result == ids

    def test_passes_crypto_strikes_through(self) -> None:
        """Crypto strike contracts at different levels are independent."""
        ids = [
            "KXBTCD-26MAY10-100000",
            "KXBTCD-26MAY10-110000",
        ]
        result = dedupe_contract_ids_by_event(ids)
        assert result == ids

    def test_preserves_input_order(self) -> None:
        ids = [
            "KXNHLGAME-26APR16LACGY-LA",
            "KXNHLGAME-26APR16STLUTA-UTA",  # dropped
            "KXBTCD-26MAY10-100000",
            "KXNHLGAME-26APR16STLUTA-STL",  # kept (alphabetical)
        ]
        result = dedupe_contract_ids_by_event(ids)
        assert result == [
            "KXNHLGAME-26APR16LACGY-LA",
            "KXBTCD-26MAY10-100000",
            "KXNHLGAME-26APR16STLUTA-STL",
        ]

    def test_empty_input(self) -> None:
        assert dedupe_contract_ids_by_event([]) == []

    def test_mixed_nhl_and_passthrough(self) -> None:
        ids = [
            "KXNHLGAME-26APR16STLUTA-STL",
            "KXNHLGAME-26APR16STLUTA-UTA",
            "KXMLB-26-WIN-NYY",
            "KXMLB-26-WIN-BOS",
        ]
        result = dedupe_contract_ids_by_event(ids)
        # NHL pair collapses to one, MLB both pass through
        assert len(result) == 3
        assert "KXNHLGAME-26APR16STLUTA-STL" in result
        assert "KXMLB-26-WIN-NYY" in result
        assert "KXMLB-26-WIN-BOS" in result
