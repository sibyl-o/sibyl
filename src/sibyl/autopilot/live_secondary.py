"""ADR-025 §4 live-secondary validation — pure comparison logic.

A gate-passing sports candidate that was auto-promoted (``sports_promotion``)
must not regress LIVE Brier before it sticks: its Brier over the first
~100–200 settled GAMES is compared against the incumbent's Brier over the
preceding same-length window, tolerance +0.01 (candidate may be at most 0.01
WORSE). MLB mandatory now; NHL joins once >=100 settled games exist after the
Oct-7 opener. The verdict is operator-discretionary input, not an automatic
demotion — this module only reports.

Two data hazards this module defends against, both found live in the MLB
alpha-event ledger (2026-07-12) and both able to silently invert the verdict:

1. **Repeated re-scoring** — the paper trader re-predicts each contract every
   cycle, so one game carries dozens of correlated rows. Scoring per-row
   inflates n and weights games by re-prediction count. ``reduce_pregame_events``
   collapses to ONE row per game.

2. **Non-forecasts (lookahead)** — the ledger also holds "predictions" made
   AFTER the game started, and even after it settled (a 2026-07-12 backfill
   burst re-scored already-decided June/early-July markets). Those are not
   forecasts and would corrupt Brier. ``reduce_pregame_events`` keeps only rows
   with ``predicted_at < game_start`` (the game start is parsed from the Kalshi
   ticker, ET), and returns the count it dropped so the operator sees it.

Windowing (documented, not in the ADR text): both windows are anchored on the
GAME's scheduled start (parsed from the ticker), not settled_at (scrambled by
backfill bursts) and not predicted_at (an artifact of the re-scan cadence). The
boundary is the candidate's first live game_start; the incumbent's window is
its last N games that started before that boundary. A clean production handover
(incumbent stops, candidate starts) makes these adjacent and non-overlapping.

Driven by ``scripts/check_mlb_live_secondary.py``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

__all__ = [
    "LiveSecondaryVerdict",
    "PregameEvent",
    "brier",
    "build_windows",
    "evaluate_live_secondary",
    "mlb_game_start_utc",
    "reduce_pregame_events",
]

#: ADR-025 §4 constants — change only with an ADR amendment.
DEFAULT_N_TARGET = 100
DEFAULT_TOLERANCE = 0.01

#: Kalshi MLB game tickers embed the scheduled start in ET as
#: ``KXMLBGAME-<YY><MON><DD><HHMM><AWAY><HOME>`` (e.g. KXMLBGAME-26JUL121410LAAMIN
#: = 2026-07-12 14:10 ET). 12:15 UTC would be 08:15 ET, which MLB never plays —
#: the embedded time is ET.
_MLB_TICKER_RE = re.compile(r"^KXMLBGAME-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})")
_MONTHS = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}
_ET = ZoneInfo("America/New_York")


def mlb_game_start_utc(event_ticker: str | None) -> datetime | None:
    """Parse an MLB Kalshi ticker's scheduled start (ET) → tz-aware UTC.
    Returns None if the ticker is absent or does not match the expected shape."""
    if not event_ticker:
        return None
    m = _MLB_TICKER_RE.match(event_ticker)
    if m is None:
        return None
    yy, mon, dd, hh, mm = m.groups()
    month = _MONTHS.get(mon)
    if month is None:
        return None
    try:
        local = datetime(2000 + int(yy), month, int(dd), int(hh), int(mm), tzinfo=_ET)
    except ValueError:
        return None
    return local.astimezone(UTC)


@dataclass(frozen=True)
class PregameEvent:
    event: str
    prob: float
    outcome: bool
    predicted_at: datetime
    game_start: datetime
    # Market-implied P(YES) recorded on the same row at decision time (ADR-025
    # amendment 2026-07-15: the market is the look-1 baseline when the incumbent
    # has no valid live window). None when the row had no usable market quote.
    market_prob: float | None = None


def _to_utc(dt: datetime) -> datetime:
    """Normalize a ledger timestamp to tz-aware UTC. The ``predicted_at`` column
    is ``TIMESTAMPTZ`` (psycopg2 → aware), but fail LOUD on a naive value rather
    than guess a zone and silently miscompare against the aware game_start."""
    if dt.tzinfo is None:
        raise ValueError(f"predicted_at must be tz-aware (TIMESTAMPTZ); got naive {dt!r}")
    return dt.astimezone(UTC)


def reduce_pregame_events(
    rows: Iterable[tuple[str | None, float, bool, datetime]],
) -> tuple[list[PregameEvent], int, int]:
    """Collapse ledger rows to one pre-game forecast per game.

    ``rows``: (event_ticker, predicted_prob, outcome, predicted_at). Rows whose
    ``predicted_at`` is at/after the game's SCHEDULED start are DROPPED as
    non-forecasts (in-play or post-settlement); rows with an unparseable ticker
    are dropped too. Among the surviving pre-game rows for a game, the LAST one
    (max predicted_at) — the model's final committed forecast — represents the
    game.

    Conservative bias (intentional): the game start is the ticker's SCHEDULED
    first pitch, so a forecast made during a rain delay (after scheduled start,
    before actual start) is dropped. Safe direction — never keeps lookahead.
    For determinism on tied predicted_at within a game, pass ``rows`` in a
    deterministic order (the driver script orders by predicted_at, contract_id).

    Returns ``(events_sorted_by_game_start, n_nonforecast_dropped,
    n_unparseable_dropped)``.
    """
    by_event: dict[str, PregameEvent] = {}
    n_nonforecast = 0
    n_unparseable = 0
    for row in rows:
        # 4-tuple (legacy) or 5-tuple with a trailing market-implied P(YES).
        ticker, prob, outcome, predicted_at = row[0], row[1], row[2], row[3]
        market_prob = row[4] if len(row) > 4 else None
        game_start = mlb_game_start_utc(ticker)
        if game_start is None:
            n_unparseable += 1
            continue
        predicted_utc = _to_utc(predicted_at)
        if predicted_utc >= game_start:
            n_nonforecast += 1
            continue
        assert ticker is not None  # game_start parsed => ticker present
        prior = by_event.get(ticker)
        if prior is None or predicted_utc > prior.predicted_at:
            by_event[ticker] = PregameEvent(
                event=ticker,
                prob=float(prob),
                outcome=bool(outcome),
                predicted_at=predicted_utc,
                game_start=game_start,
                market_prob=float(market_prob) if market_prob is not None else None,
            )
    events = sorted(by_event.values(), key=lambda e: (e.game_start, e.event))
    return events, n_nonforecast, n_unparseable


def build_windows(
    candidate: Sequence[PregameEvent],
    incumbent: Sequence[PregameEvent],
    n_target: int,
) -> tuple[list[tuple[float, bool]], list[tuple[float, bool]]]:
    """Candidate = its first n_target games by game_start. Incumbent = its
    latest n_target games that STARTED before the candidate's first game
    (chronological). Both inputs must be sorted by game_start ascending
    (``reduce_pregame_events`` guarantees this). No game appears in both.

    The two windows are DIFFERENT, non-overlapping game sets (candidate's first
    vs incumbent's last-before-boundary), so the Brier delta reflects model
    skill AND any temporal/market drift between the periods — a same-game A/B is
    structurally impossible across a production handover. An empty candidate
    yields empty windows (nothing to compare)."""
    if n_target <= 0:
        raise ValueError(f"n_target must be positive, got {n_target}")
    if not candidate:
        return [], []
    boundary = candidate[0].game_start
    cand_window = candidate[:n_target]
    inc_before = [e for e in incumbent if e.game_start < boundary]
    inc_window = inc_before[-n_target:]
    return (
        [(e.prob, e.outcome) for e in cand_window],
        [(e.prob, e.outcome) for e in inc_window],
    )


@dataclass(frozen=True)
class LiveSecondaryVerdict:
    verdict: str  # "PASS" | "REGRESSION" | "INSUFFICIENT_N"
    reason: str
    candidate_brier: float | None
    incumbent_brier: float | None
    delta: float | None  # candidate - incumbent; positive = candidate worse
    n_candidate: int
    n_incumbent: int
    n_compared: int  # the same-length window actually compared
    n_target: int
    tolerance: float
    provisional: bool  # True when computed below n_target

    def to_dict(self) -> dict:
        return asdict(self)


def brier(pairs: Sequence[tuple[float, bool]]) -> float | None:
    """Mean squared error of prob vs binary outcome. None on empty input."""
    if not pairs:
        return None
    return sum((p - (1.0 if y else 0.0)) ** 2 for p, y in pairs) / len(pairs)


def evaluate_live_secondary(
    candidate: Sequence[tuple[float, bool]],
    incumbent: Sequence[tuple[float, bool]],
    *,
    n_target: int = DEFAULT_N_TARGET,
    tolerance: float = DEFAULT_TOLERANCE,
) -> LiveSecondaryVerdict:
    """Compare candidate's first-N settled vs incumbent's preceding window.

    ``candidate``: (predicted_prob, outcome) in settlement order — the FIRST
    settled events after promotion, already capped by the caller.
    ``incumbent``: (predicted_prob, outcome) in settlement order — the events
    settled immediately BEFORE the candidate's first settlement.

    Both are trimmed to the same length: candidate keeps its EARLIEST rows
    (the ADR anchors on "first ~100 settled"), the incumbent keeps its LATEST
    rows (the window "preceding" the boundary).
    """
    n_compared = min(len(candidate), len(incumbent))
    if n_compared == 0:
        missing = "candidate" if not candidate else "incumbent"
        return LiveSecondaryVerdict(
            verdict="INSUFFICIENT_N",
            reason=f"no settled events for {missing} — cannot compare",
            candidate_brier=brier(candidate),
            incumbent_brier=brier(incumbent),
            delta=None,
            n_candidate=len(candidate),
            n_incumbent=len(incumbent),
            n_compared=0,
            n_target=n_target,
            tolerance=tolerance,
            provisional=True,
        )

    cand_window = list(candidate[:n_compared])
    inc_window = list(incumbent[-n_compared:])
    cand_brier = brier(cand_window)
    inc_brier = brier(inc_window)
    assert cand_brier is not None and inc_brier is not None  # n_compared > 0
    delta = cand_brier - inc_brier

    below_target = n_compared < n_target
    if below_target:
        verdict = "INSUFFICIENT_N"
        reason = (
            f"only {n_compared} comparable settled events (< n_target={n_target}); "
            f"provisional delta={delta:+.4f} "
            f"({'within' if delta <= tolerance else 'EXCEEDS'} +{tolerance} tolerance)"
        )
    elif delta <= tolerance:
        verdict = "PASS"
        reason = (
            f"candidate Brier {cand_brier:.4f} vs incumbent {inc_brier:.4f} "
            f"(delta {delta:+.4f} <= +{tolerance} tolerance) over {n_compared} events"
        )
    else:
        verdict = "REGRESSION"
        reason = (
            f"candidate Brier {cand_brier:.4f} regressed vs incumbent {inc_brier:.4f} "
            f"(delta {delta:+.4f} > +{tolerance} tolerance) over {n_compared} events"
        )

    return LiveSecondaryVerdict(
        verdict=verdict,
        reason=reason,
        candidate_brier=cand_brier,
        incumbent_brier=inc_brier,
        delta=delta,
        n_candidate=len(candidate),
        n_incumbent=len(incumbent),
        n_compared=n_compared,
        n_target=n_target,
        tolerance=tolerance,
        provisional=below_target,
    )


@dataclass(frozen=True)
class MarketBaselineVerdict:
    """ADR-025 look-1 amendment verdict (operator-adopted 2026-07-15).

    The incumbent leg is waived for the mlb_20260712 cycle (its entire live
    history was lookahead contamination — no valid window exists, ever). The
    baseline is the MARKET: same-game paired Brier of the model's forecast vs
    the market-implied P(YES) recorded on the same row at decision time.
    PASS iff brier_model <= brier_market + tolerance AND brier_model <= ceiling
    (the absolute guardrail: a "non-regressing but unskillful" forecast fails).
    Runbook: docs/runbooks/jul20-checkpoint-2026.md §1.
    """

    verdict: str  # PASS | FAIL | INSUFFICIENT_N
    reason: str
    brier_model: float | None
    brier_market: float | None
    delta: float | None  # model - market (negative = model beats market)
    n_used: int
    n_no_market: int  # pre-game events dropped for having no usable market quote
    n_target: int
    tolerance: float
    brier_ceiling: float
    provisional: bool


def evaluate_market_baseline(
    events: Sequence[PregameEvent],
    *,
    n_target: int = DEFAULT_N_TARGET,
    tolerance: float = DEFAULT_TOLERANCE,
    brier_ceiling: float = 0.25,
) -> MarketBaselineVerdict:
    """Same-game paired model-vs-market Brier over the candidate's FIRST games.

    ``events`` must be chronological by game_start (``reduce_pregame_events``
    guarantees this) and carry ``market_prob`` where a usable quote existed.
    The window is the first ``n_target`` events WITH a market quote — pairing is
    per-game, so both Briers are computed over the identical game set (the
    strongest available live baseline; no incumbent needed).
    """
    if n_target <= 0:
        raise ValueError("n_target must be positive")
    with_market = [e for e in events if e.market_prob is not None]
    n_no_market = len(events) - len(with_market)
    window = with_market[:n_target]
    n_used = len(window)
    pairs_model = [(e.prob, e.outcome) for e in window]
    pairs_market = [(e.market_prob, e.outcome) for e in window]
    brier_model = brier(pairs_model)  # type: ignore[arg-type]
    brier_market = brier(pairs_market)  # type: ignore[arg-type]
    delta = (
        brier_model - brier_market if brier_model is not None and brier_market is not None else None
    )

    if n_used < n_target:
        prov = ""
        if delta is not None:
            prov = (
                f"; provisional delta={delta:+.4f} "
                f"({'within' if delta <= tolerance else 'EXCEEDS'} +{tolerance})"
            )
        return MarketBaselineVerdict(
            verdict="INSUFFICIENT_N",
            reason=f"only {n_used} paired settled events (< n_target={n_target}){prov}",
            brier_model=brier_model,
            brier_market=brier_market,
            delta=delta,
            n_used=n_used,
            n_no_market=n_no_market,
            n_target=n_target,
            tolerance=tolerance,
            brier_ceiling=brier_ceiling,
            provisional=True,
        )

    assert brier_model is not None and brier_market is not None and delta is not None
    regressed = delta > tolerance
    unskillful = brier_model > brier_ceiling
    if not regressed and not unskillful:
        verdict, reason = (
            "PASS",
            f"model Brier {brier_model:.4f} vs market {brier_market:.4f} "
            f"(delta {delta:+.4f} <= +{tolerance}) and <= ceiling {brier_ceiling}",
        )
    else:
        parts = []
        if regressed:
            parts.append(f"regresses vs market by {delta:+.4f} (> +{tolerance})")
        if unskillful:
            parts.append(f"Brier {brier_model:.4f} > absolute ceiling {brier_ceiling}")
        verdict, reason = "FAIL", "; ".join(parts)
    return MarketBaselineVerdict(
        verdict=verdict,
        reason=reason,
        brier_model=brier_model,
        brier_market=brier_market,
        delta=delta,
        n_used=n_used,
        n_no_market=n_no_market,
        n_target=n_target,
        tolerance=tolerance,
        brier_ceiling=brier_ceiling,
        provisional=False,
    )
