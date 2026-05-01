"""Tests for binary-event contract dedup."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sibyl.domains.shared.binary_event_dedup import dedupe_binary_pairs


@dataclass
class _FakeMeta:
    contract_type: str
    extra: dict[str, Any]


@dataclass
class _FakeResult:
    ticker: str
    event_ticker: str
    parsed: _FakeMeta | None


def _ml(ticker: str, event: str) -> _FakeResult:
    return _FakeResult(ticker, event, _FakeMeta("moneyline", {}))


def _win(ticker: str, event: str) -> _FakeResult:
    return _FakeResult(ticker, event, _FakeMeta("win", {}))


def _puck_line(ticker: str, event: str, line: float) -> _FakeResult:
    return _FakeResult(ticker, event, _FakeMeta("puck_line", {"line": line}))


def _total(ticker: str, event: str, line: float, direction: str) -> _FakeResult:
    return _FakeResult(
        ticker,
        event,
        _FakeMeta("total", {"line": line, "direction": direction}),
    )


def _futures(ticker: str, event: str, ctype: str = "stanley_cup") -> _FakeResult:
    return _FakeResult(ticker, event, _FakeMeta(ctype, {}))


# ---------------------------------------------------------------------------
# Moneyline (NHL) — the primary bug target
# ---------------------------------------------------------------------------


def test_moneyline_pair_collapses_to_one():
    results = [
        _ml("KXNHLGAME-26MAY01BUFBOS-BUF", "KXNHLGAME-26MAY01BUFBOS"),
        _ml("KXNHLGAME-26MAY01BUFBOS-BOS", "KXNHLGAME-26MAY01BUFBOS"),
    ]
    out = dedupe_binary_pairs(results)
    assert len(out) == 1
    # Alphabetically first wins → BOS comes before BUF
    assert out[0].ticker == "KXNHLGAME-26MAY01BUFBOS-BOS"


def test_multiple_independent_games_all_kept():
    results = [
        _ml("KXNHLGAME-26MAY01BUFBOS-BUF", "KXNHLGAME-26MAY01BUFBOS"),
        _ml("KXNHLGAME-26MAY01BUFBOS-BOS", "KXNHLGAME-26MAY01BUFBOS"),
        _ml("KXNHLGAME-26MAY01TBMTL-TB", "KXNHLGAME-26MAY01TBMTL"),
        _ml("KXNHLGAME-26MAY01TBMTL-MTL", "KXNHLGAME-26MAY01TBMTL"),
        _ml("KXNHLGAME-26MAY01VGKUTA-VGK", "KXNHLGAME-26MAY01VGKUTA"),
        _ml("KXNHLGAME-26MAY01VGKUTA-UTA", "KXNHLGAME-26MAY01VGKUTA"),
    ]
    out = dedupe_binary_pairs(results)
    assert len(out) == 3
    events = {r.event_ticker for r in out}
    assert events == {
        "KXNHLGAME-26MAY01BUFBOS",
        "KXNHLGAME-26MAY01TBMTL",
        "KXNHLGAME-26MAY01VGKUTA",
    }


def test_dedup_is_deterministic():
    """Same input → same output, regardless of input order."""
    a = [
        _ml("KXNHLGAME-26MAY01BUFBOS-BUF", "KXNHLGAME-26MAY01BUFBOS"),
        _ml("KXNHLGAME-26MAY01BUFBOS-BOS", "KXNHLGAME-26MAY01BUFBOS"),
    ]
    b = list(reversed(a))
    out_a = dedupe_binary_pairs(a)
    out_b = dedupe_binary_pairs(b)
    assert out_a[0].ticker == out_b[0].ticker == "KXNHLGAME-26MAY01BUFBOS-BOS"


# ---------------------------------------------------------------------------
# Win (MLB) — same dedup, different ticker shape
# ---------------------------------------------------------------------------


def test_mlb_win_pair_collapses():
    results = [
        _win("KXMLB-26-WIN-NYY", "KXMLB-26MAY01NYYBOS"),
        _win("KXMLB-26-WIN-BOS", "KXMLB-26MAY01NYYBOS"),
    ]
    out = dedupe_binary_pairs(results)
    assert len(out) == 1
    # BOS sorts before NYY
    assert out[0].ticker == "KXMLB-26-WIN-BOS"


# ---------------------------------------------------------------------------
# Futures (independent) — must pass through unchanged
# ---------------------------------------------------------------------------


def test_stanley_cup_futures_not_deduped():
    """Each Cup contract is a different event — exactly one team wins."""
    results = [
        _futures("KXNHL-26-COL", "KXNHL-26"),
        _futures("KXNHL-26-MIN", "KXNHL-26"),
        _futures("KXNHL-26-CAR", "KXNHL-26"),
    ]
    out = dedupe_binary_pairs(results)
    assert len(out) == 3


def test_world_series_futures_not_deduped():
    results = [
        _futures("KXMLB-26-WS-NYY", "KXMLB-26-WS", ctype="world_series"),
        _futures("KXMLB-26-WS-LAD", "KXMLB-26-WS", ctype="world_series"),
    ]
    out = dedupe_binary_pairs(results)
    assert len(out) == 2


# ---------------------------------------------------------------------------
# Mixed: games + futures together
# ---------------------------------------------------------------------------


def test_games_deduped_futures_kept():
    results = [
        _ml("KXNHLGAME-26MAY01BUFBOS-BUF", "KXNHLGAME-26MAY01BUFBOS"),
        _ml("KXNHLGAME-26MAY01BUFBOS-BOS", "KXNHLGAME-26MAY01BUFBOS"),
        _futures("KXNHL-26-COL", "KXNHL-26"),
        _futures("KXNHL-26-MIN", "KXNHL-26"),
    ]
    out = dedupe_binary_pairs(results)
    assert len(out) == 3  # 1 game + 2 futures


# ---------------------------------------------------------------------------
# Puck line / spread — collapse same |line|, keep different lines
# ---------------------------------------------------------------------------


def test_puck_line_same_magnitude_collapses():
    """BUF -1.5 and BOS +1.5 are the same bet."""
    results = [
        _puck_line("KXNHLGAME-26MAY01BUFBOS-PL-BUF-1.5", "KXNHLGAME-26MAY01BUFBOS", -1.5),
        _puck_line("KXNHLGAME-26MAY01BUFBOS-PL-BOS-1.5", "KXNHLGAME-26MAY01BUFBOS", 1.5),
    ]
    out = dedupe_binary_pairs(results)
    assert len(out) == 1


def test_puck_line_different_magnitudes_kept():
    """-1.5 line and -2.5 line are different bets, both should survive."""
    results = [
        _puck_line("KXNHLGAME-26MAY01BUFBOS-PL-BUF-1.5", "KXNHLGAME-26MAY01BUFBOS", -1.5),
        _puck_line("KXNHLGAME-26MAY01BUFBOS-PL-BUF-2.5", "KXNHLGAME-26MAY01BUFBOS", -2.5),
    ]
    out = dedupe_binary_pairs(results)
    assert len(out) == 2


# ---------------------------------------------------------------------------
# Total — collapse over/under at same line, keep different lines
# ---------------------------------------------------------------------------


def test_total_over_under_same_line_collapses():
    results = [
        _total("KXNHLGAME-26MAY01BUFBOS-TOTAL-O5.5", "KXNHLGAME-26MAY01BUFBOS", 5.5, "over"),
        _total("KXNHLGAME-26MAY01BUFBOS-TOTAL-U5.5", "KXNHLGAME-26MAY01BUFBOS", 5.5, "under"),
    ]
    out = dedupe_binary_pairs(results)
    assert len(out) == 1


def test_total_different_lines_kept():
    results = [
        _total("KXNHLGAME-26MAY01BUFBOS-TOTAL-O5.5", "KXNHLGAME-26MAY01BUFBOS", 5.5, "over"),
        _total("KXNHLGAME-26MAY01BUFBOS-TOTAL-O6.5", "KXNHLGAME-26MAY01BUFBOS", 6.5, "over"),
    ]
    out = dedupe_binary_pairs(results)
    assert len(out) == 2


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


def test_unparsed_results_pass_through():
    results = [_FakeResult("UNKNOWN-TICKER", "UNKNOWN-EVENT", None)]
    out = dedupe_binary_pairs(results)
    assert len(out) == 1


def test_empty_input():
    assert dedupe_binary_pairs([]) == []


def test_single_side_only():
    """If only one side of a pair appears, it's kept (no doubling possible)."""
    results = [_ml("KXNHLGAME-26MAY01BUFBOS-BUF", "KXNHLGAME-26MAY01BUFBOS")]
    out = dedupe_binary_pairs(results)
    assert len(out) == 1
    assert out[0].ticker == "KXNHLGAME-26MAY01BUFBOS-BUF"


def test_order_preserved_for_kept_results():
    """First-occurrence order is preserved among results that survive dedup."""
    results = [
        _futures("KXNHL-26-COL", "KXNHL-26"),
        _ml("KXNHLGAME-26MAY01BUFBOS-BUF", "KXNHLGAME-26MAY01BUFBOS"),
        _futures("KXNHL-26-MIN", "KXNHL-26"),
        _ml("KXNHLGAME-26MAY01BUFBOS-BOS", "KXNHLGAME-26MAY01BUFBOS"),
        _futures("KXNHL-26-CAR", "KXNHL-26"),
    ]
    out = dedupe_binary_pairs(results)
    tickers = [r.ticker for r in out]
    # Futures stay in original order; the surviving game contract appears
    # at the position of its first-encountered side (the BOS one wins
    # alphabetically but BUF appears first).
    assert tickers == [
        "KXNHL-26-COL",
        "KXNHL-26-MIN",
        "KXNHLGAME-26MAY01BUFBOS-BOS",
        "KXNHL-26-CAR",
    ]
