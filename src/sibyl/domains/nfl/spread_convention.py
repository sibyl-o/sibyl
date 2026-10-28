"""The NFL spread sign convention: every cover, edge and cover probability goes through here.

``games.spread_close`` is nflverse ``spread_line`` copied verbatim. Its only writers are
``ingestion/ingest_current_season.R`` and the CI seed ``scripts/ci_seed_nfl_minimal.R``
(``spread_close = as.numeric(spread_line)`` in both). nflverse states the line as the
expected HOME margin, positive when the home team is favored:

* 2018_01_BUF_BAL is stored as ``7.5``. Baltimore (home) was the 7.5-point favorite
  (sportsbook notation "BAL -7.5", home moneyline -355) and won 47-3, so home covered:
  ``44 - 7.5 > 0``.
* 2024_01_NE_CIN is stored as ``8``. Cincinnati (home) was the 8-point favorite and lost
  10-16, so home did not cover: ``-6 - 8 < 0``.

So the home team covers when ``(home_score - away_score) - spread_close > 0``, and a
model's edge on the home side is ``predicted_home_margin - spread_close``.

The sportsbook rule adds the line to the margin, because it takes the home team's BOOK
line (favorite negative), the mirror image of ``spread_close``. Applied to
``spread_close`` it grades every favorite as if it had received the points: it calls
2024_01_NE_CIN a home cover (``-6 + 8 > 0``) although Cincinnati lost outright.
``backtest.py`` used that rule until 2026-10-25. On Game Outcome v2's 2025
regular-season predictions it graded 201 of 272 games as correct against the spread
(73.9%); this module grades the same predictions 131-140-1 (48.3%), which nfl-analytics'
independent ``market_benchmark`` also reports.
``scripts/check_spread_sign_convention.py`` fails ``just pre-push`` and CI when a spelling
of the sportsbook rule that has shipped reappears in NFL code, or the same rule with its
operands reversed or written as a comparison, on one line. Data flow is out of its reach.

Two spread conventions live in Sibyl's NFL tables, and only one of them is this one:

* ``games.spread_close``: nflverse, positive = home favored (this module).
* ``odds_history.home_spread``: The Odds API ``point`` of the home outcome in the
  ``spreads`` market (``ingestion/odds_ingest.py``, ``ingestion/backfill_odds.py``), which
  is sportsbook notation, negative = home favored (the shape the ingest tests' payloads
  model; no captured payload in this repo pins it). It reaches the model only through the
  opening market features (consensus and dispersion); the only sign-dependent use is
  ``opening_consensus``, and nothing grades a bet with it. Convert with
  :func:`book_home_line` before comparing the two.

A third number, the ``LINE`` in the legacy ``KXNFL-{YY}-SPREAD-{HOME}-{AWAY}-{LINE}``
ticker, is read by ``model.py`` and ``trading/_legacy_parsing.py`` as the home team's book
line. Its venue meaning is unverified; ``docs/MODULE_NOTES.md`` (NFL row) has the detail.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

#: Fraction of moneyline-decided games whose ``spread_close`` sign must name the same
#: favorite before :func:`check_nflverse_convention` accepts the nflverse convention.
#: Every 2018-2025 season measures 283/285 (2021) or better on nflverse ``games.csv``.
MIN_FAVORITE_AGREEMENT = 0.90

#: Below this many moneyline-decided games the check reports ``insufficient``.
MIN_DECIDED_GAMES = 20


def home_cover_margin(home_margin: float, spread_close: float) -> float:
    """Points by which the home team beat the closing line (negative = it did not cover)."""
    return home_margin - spread_close


def home_covered(home_margin: float | None, spread_close: float | None) -> bool | None:
    """Home ATS result: True for a cover, False for a loss, None for a push or no result.

    A push is neither a win nor a loss, so it is ``None`` rather than ``False``: grading
    it as a loss lowers a backtest's ATS rate and turns a refunded bet into a lost stake.
    A missing line or a missing (None or NaN) margin is ``None`` too: a game without a
    final score has no ATS result.
    """
    if home_margin is None or spread_close is None:
        return None
    if math.isnan(home_margin) or math.isnan(spread_close):
        return None
    cover_margin = home_cover_margin(home_margin, spread_close)
    if cover_margin == 0:
        return None
    return cover_margin > 0


def model_edge(predicted_home_margin: float, spread_close: float) -> float:
    """The model's edge on the HOME side in points (positive = it likes home vs the line)."""
    return predicted_home_margin - spread_close


def home_cover_probability(
    predicted_home_margin: float, spread_close: float, spread_std: float
) -> float:
    """P(home covers): P(margin > spread_close) for margin ~ Normal(predicted, spread_std)."""
    z = model_edge(predicted_home_margin, spread_close) / spread_std
    return 0.5 * math.erfc(-z / math.sqrt(2.0))


def book_home_line(spread_close: float) -> float:
    """``spread_close`` in sportsbook notation for the home team (favorite negative)."""
    return -spread_close


def implied_probability(american: float) -> float:
    """The win probability an American moneyline price implies, vig included.

    -355 implies 0.780 and +309 implies 0.244. -100 and +100 both imply exactly 0.5.
    A price strictly between -100 and +100 is not an American price (0 would imply 1.0),
    so it raises ``ValueError``. Non-finite input (NaN, ±inf) is not checked here;
    :func:`check_nflverse_convention` drops it first.
    """
    if -100 < american < 100:
        raise ValueError(f"{american} is not an American moneyline price (|price| < 100)")
    if american < 0:
        return -american / (-american + 100.0)
    return 100.0 / (american + 100.0)


class SpreadConventionError(ValueError):
    """A set of lines does not follow the nflverse convention, so it cannot be graded."""


@dataclass(frozen=True)
class ConventionCheck:
    """Outcome of :func:`check_nflverse_convention`, with the counts it rests on."""

    verdict: Literal["nflverse", "not_nflverse", "insufficient"]
    agreeing: int  # games whose spread_close sign names the moneyline favorite
    decided: int  # games with a nonzero spread_close and a moneyline favorite

    @property
    def agreement(self) -> float | None:
        return self.agreeing / self.decided if self.decided else None


def check_nflverse_convention(
    games: Iterable[tuple[float | None, float | None, float | None]],
    *,
    min_agreement: float = MIN_FAVORITE_AGREEMENT,
    min_decided: int = MIN_DECIDED_GAMES,
) -> ConventionCheck:
    """Check that a set of lines follows the nflverse convention, against the moneylines.

    ``games`` yields ``(spread_close, home_moneyline, away_moneyline)``. The moneyline
    favorite is the side whose price implies the higher probability, which is the lower
    American price (-155 beats +130, and -115 beats -105 when both are negative) except
    for -100 against +100: both imply 50%, so neither side is favored. Testing
    ``home_moneyline < 0`` instead misreads near-pick'em games such as 2025_01_TB_ATL
    (-105 / -115, ``spread_close`` -1.5, the away team favored). Under nflverse,
    ``spread_close > 0`` exactly when home is the favorite. Games with a missing or
    non-finite value (NaN, ±inf), a price that is not American odds (strictly between -100
    and +100), prices of equal implied probability or a zero line decide nothing.

    Reads only the moneylines, never the outcome, so it can run before kickoff.
    """
    agreeing = decided = 0
    for spread_close, home_ml, away_ml in games:
        if spread_close is None or home_ml is None or away_ml is None:
            continue
        if not (math.isfinite(spread_close) and math.isfinite(home_ml) and math.isfinite(away_ml)):
            continue
        if abs(home_ml) < 100 or abs(away_ml) < 100:
            continue
        p_home, p_away = implied_probability(home_ml), implied_probability(away_ml)
        if spread_close == 0 or p_home == p_away:
            continue
        decided += 1
        agreeing += (p_home > p_away) == (spread_close > 0)
    if decided < min_decided:
        return ConventionCheck("insufficient", agreeing, decided)
    if agreeing / decided >= min_agreement:
        return ConventionCheck("nflverse", agreeing, decided)
    return ConventionCheck("not_nflverse", agreeing, decided)
