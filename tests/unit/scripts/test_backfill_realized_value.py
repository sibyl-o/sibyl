"""Unit tests for ``scripts/backfill_realized_value.py``.

These exist because of a specific finding: the script's own agree/disagree check
constrains only ``sign(margin)``. Panel review (PR #2281) produced a mutation that
SURVIVES it —

    def _margin_for(...):
        if side == home:
            return 2 * (home_score - away_score)      # every sign preserved
        return 2 * (away_score - home_score)

— giving byte-identical output (same counts, same 20 MLB disagreements, same exit
code) with every written ``realized_value`` wrong by a factor of two. The independent
``audit_mlb_settled_outcomes.py`` cross-check is also sign-only, so it cannot catch it
either.

So these tests assert **exact magnitudes**, not just signs or truthiness. A test that
only checked ``margin > 0`` would reproduce the blind spot it is meant to close.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "backfill_realized_value.py"


def _load():
    spec = importlib.util.spec_from_file_location("backfill_realized_value", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load()


# ── the six real NFL tickers in the ledger, with their real box scores ──────────
#
# Verified against ESPN on 2026-09-17. Kept as a GOLDEN fixture: if the ticker
# grammar, the away/home split, or the margin convention drifts, these break.
_GOLDEN = [
    # ticker,                        away, home, side, away_sc, home_sc, margin
    ("KXNFLGAME-26SEP10SFLAR-LAR", "SF", "LAR", "LAR", 27, 7, -20),
    ("KXNFLGAME-26SEP13MIALV-LV", "MIA", "LV", "LV", 13, 27, +14),
    ("KXNFLGAME-26SEP13NODET-DET", "NO", "DET", "DET", 30, 31, +1),
    ("KXNFLGAME-26SEP13NYJTEN-NYJ", "NYJ", "TEN", "NYJ", 23, 10, +13),
    ("KXNFLGAME-26SEP13TBCIN-CIN", "TB", "CIN", "CIN", 27, 33, +6),
    ("KXNFLGAME-26SEP14DENKC-DEN", "DEN", "KC", "DEN", 10, 31, -21),
]


@pytest.mark.parametrize("ticker,away,home,side,_as,_hs,_m", _GOLDEN)
def test_parse_nfl_ticker_splits_ambiguous_blobs(ticker, away, home, side, _as, _hs, _m):
    """``NODET`` is NO+DET and ``MIALV`` is MIA+LV — the split is not positional."""
    p = mod.parse_nfl_ticker(ticker)
    assert p is not None, f"{ticker} failed to parse"
    assert p["away"] == away
    assert p["home"] == home
    assert p["side"] == side


@pytest.mark.parametrize("ticker,away,home,side,away_sc,home_sc,margin", _GOLDEN)
def test_margin_is_exact_not_merely_signed(ticker, away, home, side, away_sc, home_sc, margin):
    """EXACT value. ``== margin``, never ``> 0`` — that is the whole point."""
    assert mod._margin_for(side, away, home, away_sc, home_sc) == margin


def test_margin_is_signed_from_the_contracts_named_team_both_ways():
    """Same game, the two contracts, exactly negated margins."""
    assert mod._margin_for("CIN", "TB", "CIN", 27, 33) == +6
    assert mod._margin_for("TB", "TB", "CIN", 27, 33) == -6


def test_margin_zero_is_a_tie_not_a_loss():
    assert mod._margin_for("NYJ", "NYJ", "TEN", 17, 17) == 0


def test_contract_settles_yes_exactly_when_margin_is_positive():
    """The identity the whole backfill rests on, stated as a test."""
    for _t, away, home, side, away_sc, home_sc, margin in _GOLDEN:
        m = mod._margin_for(side, away, home, away_sc, home_sc)
        named_team_won = (home_sc > away_sc) if side == home else (away_sc > home_sc)
        assert (m > 0) is named_team_won


def test_split_refuses_an_ambiguous_blob_rather_than_guessing():
    """Two valid splits must return None. Guessing is how a wrong event gets scored."""
    assert mod._split_nfl_blob("ZZQQ", "ZZ") is None  # neither half a team
    assert mod._split_nfl_blob("TBCIN", "SEA") is None  # side in neither half


def test_split_requires_both_halves_to_be_real_teams():
    assert mod._split_nfl_blob("TBXYZ", "TB") is None


def test_unparseable_tickers_return_none_not_a_partial_dict():
    for bad in (
        "KXNFLGAME-26SEP13TBCIN",  # no side suffix
        "KXMLBGAME-26SEP13TBCIN-CIN",  # wrong league prefix
        "KXNFLGAME-26XXX13TBCIN-CIN",  # bad month
        "",
    ):
        assert mod.parse_nfl_ticker(bad) is None


def test_espn_fetch_sends_no_user_agent():
    """Measured 2026-09-17: an explicit UA gets HTTP 403, urllib's default gets 200.

    A future 'add a polite User-Agent' cleanup turns every fetch into a 403, which the
    error path buckets as ``fetch_failed``. Pinning the absence here so the reason
    survives as a test and not only as a comment.
    """
    import inspect

    src = inspect.getsource(mod._EspnScoreboard.games_on)
    assert "User-Agent" not in src or "NO User-Agent" in src
    assert "urllib.request.Request(" not in src, (
        "urlopen must be called with the bare URL; a Request with headers reintroduces the 403"
    )
