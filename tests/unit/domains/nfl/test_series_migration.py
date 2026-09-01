"""NFL scanner series list vs the parser's prefixes.

The 2026 season failed silently for a specific reason: Kalshi moved game
moneylines to `KXNFLGAME`, the PARSER was migrated (`parser.py` lists it in
NFL_PREFIXES and `_GAME_ML_PATTERN` matches it), and the SCANNER's series list
was not. The parser therefore never saw a ticker it could handle, discovery
returned 0 game contracts, and the daemon ran 34,144 cycles emitting the
starved 0.5/confidence-0 stub with 0 fills.

Nothing failed. Two lists simply drifted apart, and no test compared them.
"""

from __future__ import annotations

from sibyl.domains.nfl.market_scanner import NFL_SERIES_TICKERS


def _parser_prefixes() -> tuple[str, ...]:
    from sibyl.domains.nfl.parser import NFL_PREFIXES

    return tuple(NFL_PREFIXES)


def test_the_scanner_scans_the_game_series_the_parser_can_parse():
    """The regression that cost a season. A prefix the parser handles but the
    scanner never fetches is a wire that looks connected at both ends."""
    assert "KXNFLGAME" in NFL_SERIES_TICKERS, (
        "the parser handles KXNFLGAME but the scanner never requests it, so "
        "discovery yields 0 game contracts"
    )


def test_every_game_prefix_the_parser_declares_is_actually_scanned():
    """Generalises the above: any GAME prefix the parser advertises must be
    reachable, or the same drift recurs under a different ticker."""
    unscanned = [p for p in _parser_prefixes() if "GAME" in p and p not in NFL_SERIES_TICKERS]
    assert not unscanned, f"parser declares game prefixes the scanner never fetches: {unscanned}"


def test_the_legacy_series_is_retained_not_replaced():
    """KXNFL still carries older/settled events; dropping it would orphan them."""
    assert "KXNFL" in NFL_SERIES_TICKERS
