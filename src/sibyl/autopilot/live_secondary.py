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

import math
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import structlog

logger = structlog.get_logger(__name__)

__all__ = [
    "CheckpointResult",
    "ForwardGateVerdict",
    "LiveSecondaryVerdict",
    "MarketBaselineVerdict",
    "PregameEvent",
    "brier",
    "build_windows",
    "evaluate_forward_gate",
    "evaluate_live_secondary",
    "evaluate_market_baseline",
    "make_nhl_game_start_resolver",
    "mlb_game_start_utc",
    "reduce_pregame_events",
    "scaled_tolerance",
]

#: ADR-025 §4 constants — change only with an ADR amendment.
DEFAULT_N_TARGET = 100
DEFAULT_TOLERANCE = 0.01

#: ADR-025 §4 codification (2026-07-16, panel 6/6 + operator sign-off) — the
#: FORWARD gate for look-2+ promotions and NHL from Oct-7. Checkpoints are
#: cumulative paired-game counts; 19 deliberately matches the anchor's own
#: sample size (mlb_v1's market excess was computed over its 19 paired
#: pre-game live games), 100 is the ADR's original n_target.
FORWARD_CHECKPOINTS: tuple[int, ...] = (19, 50, 100)
#: The anchor is the last VALID production model's live market excess
#: (Brier_model − Brier_market): mlb_v1's −0.0096 over its 19-game paired
#: window. Negative = that incumbent beat the market; a future candidate must
#: not be materially worse than this anchor at any checkpoint.
DEFAULT_ANCHOR_EXCESS = -0.0096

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


def make_nhl_game_start_resolver(
    query: Callable[[str, tuple[Any, ...]], dict[str, Any] | None],
) -> Callable[[str | None, str | None], datetime | None]:
    """Build a ``(event_ticker, contract_id) -> game_start_utc`` resolver for NHL.

    NHL Kalshi tickers are date-only (no embedded start time), so the scheduled
    start is looked up from ``nhl_games.game_start_utc`` (the NHL API's
    ``startTimeUTC``, populated at schedule ingest). The lookup keys on the FULL
    ``contract_id`` (``KXNHLGAME-<date><AWAY><HOME>-<TEAM>``) because the bare
    event_ticker lacks the ``-TEAM`` suffix that ``NHLContractParser``'s
    ``$``-anchored pattern requires; the parser also carries the season-end-year
    fix (Sep-Dec → year+1) that a naive split would miss.

    Mirrors ``LiveTrader._resolve_nhl_game_start`` exactly: match on the
    (home, away) pair within a ±1-day ``game_date`` window, ordered by DATE
    PROXIMITY then start time (NHL runs same-venue back-to-backs, so two rows can
    fall in the window — earliest-start-wins would pick the wrong night). A true
    back-to-back is home-and-home (teams swap home/away), so the (home, away)
    filter selects exactly one; date-proximity resolves the residual case (a
    postponement leaving two same-matchup rows within ±1 day) to the row nearest
    the ticker's scheduled date — the intended game.

    ``query(sql, params) -> dict | None`` is injected (e.g. ``db.fetch_one_dict``)
    so the resolver is testable without a live DB and the module stays free of a
    ``sibyl.db`` import. Memoized per contract_id (re-scored rows share a ticker).
    Fail-soft: any parse/lookup problem yields None (the row drops as unparseable,
    never crashes the reduction).
    """
    from sibyl.domains.nhl.parser import NHLContractParser

    parser = NHLContractParser()
    cache: dict[str, datetime | None] = {}

    def resolve(event_ticker: str | None, contract_id: str | None = None) -> datetime | None:
        key = contract_id or event_ticker
        if not key:
            return None
        if key in cache:
            return cache[key]
        result: datetime | None = None
        try:
            meta = parser.parse(contract_id) if contract_id else None
            extra = meta.extra if (meta is not None and meta.extra) else {}
            home = extra.get("home_team")
            away = extra.get("away_team")
            game_date = extra.get("game_date")  # ET calendar date "YYYY-MM-DD"
            if home and away and game_date:
                row = query(
                    "SELECT game_start_utc FROM nhl_games WHERE home_team = %s "
                    "AND away_team = %s AND game_start_utc IS NOT NULL "
                    "AND game_date BETWEEN %s::date - 1 AND %s::date + 1 "
                    "ORDER BY ABS(game_date - %s::date), game_start_utc LIMIT 1",
                    (home, away, game_date, game_date, game_date),
                )
                start = row.get("game_start_utc") if row else None
                if start is not None:
                    # timestamptz → tz-aware datetime (psycopg2). A pandas
                    # Timestamp (fetch_dataframe path) also has to_pydatetime.
                    if hasattr(start, "to_pydatetime"):
                        start = start.to_pydatetime()
                    if isinstance(start, datetime):
                        result = start if start.tzinfo is not None else start.replace(tzinfo=UTC)
        except Exception:  # noqa: BLE001 — fail-soft; a bad row must not crash the reduction
            # Observability (panel-flagged): fail-soft returns None, which the
            # reduction counts as n_unparseable — but during the NHL off-season
            # an all-unparseable result looks identical to "no data yet". Log so
            # a SYSTEMIC failure (schema drift, SQL/column change) is grep-able
            # (`sibyl.autopilot.live_secondary` + this event) rather than silent.
            logger.warning("nhl_game_start_resolve_failed", contract_id=contract_id, exc_info=True)
            result = None
        cache[key] = result
        return result

    return resolve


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


def _mlb_game_start_resolver(
    event_ticker: str | None, contract_id: str | None = None
) -> datetime | None:
    """Default resolver: MLB embeds the scheduled start in the event_ticker, so
    the contract_id is unused (kept in the signature for the generic seam)."""
    return mlb_game_start_utc(event_ticker)


def reduce_pregame_events(
    rows: Iterable[tuple[str | None, float, bool, datetime]],
    *,
    game_start_resolver: Callable[
        [str | None, str | None], datetime | None
    ] = _mlb_game_start_resolver,
) -> tuple[list[PregameEvent], int, int]:
    """Collapse ledger rows to one pre-game forecast per game.

    ``rows``: (event_ticker, predicted_prob, outcome, predicted_at[, market_prob
    [, contract_id]]). Rows whose ``predicted_at`` is at/after the game's
    SCHEDULED start are DROPPED as non-forecasts (in-play or post-settlement);
    rows whose game start cannot be resolved are dropped too. Among the surviving
    pre-game rows for a game, the LAST one (max predicted_at) — the model's final
    committed forecast — represents the game. Dedup is ALWAYS on ``event_ticker``
    (the game), regardless of which field the resolver reads.

    ``game_start_resolver(event_ticker, contract_id) -> datetime | None`` decides
    the scheduled start. Default (MLB) parses it from the event_ticker. NHL passes
    ``make_nhl_game_start_resolver(...)`` — the NHL ticker is date-only, so the
    start is looked up from ``nhl_games.game_start_utc`` keyed on the FULL
    ``contract_id`` (the bare event_ticker lacks the ``-TEAM`` suffix
    ``NHLContractParser`` needs). Callers that resolve from contract_id MUST pass
    it as the 6th tuple element.

    Conservative bias (intentional): the game start is the SCHEDULED start, so a
    forecast made during a delay (after scheduled start, before actual start) is
    dropped. Safe direction — never keeps lookahead. For determinism on tied
    predicted_at within a game, pass ``rows`` in a deterministic order (the driver
    script orders by predicted_at, contract_id).

    Returns ``(events_sorted_by_game_start, n_nonforecast_dropped,
    n_unparseable_dropped)``.
    """
    by_event: dict[str, PregameEvent] = {}
    n_nonforecast = 0
    n_unparseable = 0
    for row in rows:
        # (event_ticker, prob, outcome, predicted_at[, market_prob[, contract_id]]).
        ticker, prob, outcome, predicted_at = row[0], row[1], row[2], row[3]
        market_prob = row[4] if len(row) > 4 else None
        contract_id = row[5] if len(row) > 5 else None
        game_start = game_start_resolver(ticker, contract_id)
        if game_start is None:
            n_unparseable += 1
            continue
        predicted_utc = _to_utc(predicted_at)
        if predicted_utc >= game_start:
            n_nonforecast += 1
            continue
        # Dedup is on the event_ticker (the game). MLB always has it (game_start
        # was parsed FROM it); NHL resolves game_start from contract_id, so guard
        # that the event_ticker — the dedup key — is independently present.
        if ticker is None:
            n_unparseable += 1
            continue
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


# ── ADR-025 §4 codification: the FORWARD gate (2026-07-16, panel 6/6) ─────────
#
# Governs look-2+ MLB promotions, NHL from Oct-7, and all future sports
# promotions. Look-1 of mlb_20260712 is EXPLICITLY EXCLUDED — it stays under
# the market-baseline rule signed 2026-07-15 and already deployed
# (sibyl-adr025-mlb-look1.timer); the panel ruled 6/6 that the
# first-signed-and-deployed rule stands and no advisory looks run this cycle.
#
# The gate: same-game market-paired excess (Brier_model − Brier_market) over
# the candidate's first-n genuine pre-game settled games, compared against the
# last valid production model's live excess (the ANCHOR) at fixed cumulative
# checkpoints with a √-scaled noise tolerance τ(n) = base·√(n_final/n). A
# breach at ANY reached checkpoint renders FAIL; PASS renders only at the
# final checkpoint; otherwise the verdict is ACCUMULATING and the candidate
# keeps serving (default-stick). The codified fail action is AUTO-REVOKE
# (production falls back to the market-follower baseline) with a narrow
# pre-declared process-failure exception set — see ADR-025 §4 codification.


def scaled_tolerance(n: int, *, base: float = DEFAULT_TOLERANCE, n_full: int = 100) -> float:
    """τ(n) = base·√(n_full/n) — wider tolerance at smaller n.

    The Brier-delta sampling noise shrinks ~1/√n, so scaling the tolerance by
    √(n_full/n) keeps the implied z-threshold roughly constant across
    checkpoints instead of making the earliest (noisiest) checkpoint the
    strictest. τ(n_full) = base exactly — the final checkpoint applies the
    ADR's original tolerance unchanged."""
    if n <= 0:
        raise ValueError(f"n must be positive, got {n}")
    if n_full <= 0:
        raise ValueError(f"n_full must be positive, got {n_full}")
    return base * math.sqrt(n_full / n)


@dataclass(frozen=True)
class CheckpointResult:
    """One reached checkpoint's evaluation (prefix window of the first n
    paired games — prefixes never change as data accrues, so re-runs replay
    identically and a FAIL is stable at its original checkpoint)."""

    n: int
    brier_model: float
    brier_market: float
    excess: float  # brier_model - brier_market
    tolerance: float  # τ(n)
    bound: float  # anchor_excess + tolerance — the pass bound at this n
    breach: bool  # excess > bound
    ceiling_breach: bool  # final checkpoint only; False elsewhere


@dataclass(frozen=True)
class ForwardGateVerdict:
    verdict: str  # "PASS" | "FAIL" | "ACCUMULATING"
    reason: str
    anchor_excess: float
    base_tolerance: float
    brier_ceiling: float | None
    checkpoints: tuple[int, ...]
    results: tuple[CheckpointResult, ...]  # reached checkpoints, in order
    failed_at: int | None  # checkpoint n that rendered FAIL (None otherwise)
    n_paired: int  # pre-game games with a usable market quote
    n_no_market: int  # pre-game games dropped for having no usable quote

    def to_dict(self) -> dict:
        return asdict(self)


def evaluate_forward_gate(
    events: Sequence[PregameEvent],
    *,
    anchor_excess: float = DEFAULT_ANCHOR_EXCESS,
    checkpoints: tuple[int, ...] = FORWARD_CHECKPOINTS,
    base_tolerance: float = DEFAULT_TOLERANCE,
    brier_ceiling: float | None = 0.25,
) -> ForwardGateVerdict:
    """ADR-025 §4 forward gate — checkpointed market-paired excess vs anchor.

    ``events`` must be chronological by game_start (``reduce_pregame_events``
    guarantees this); only events with a ``market_prob`` pair. At each reached
    checkpoint c the window is the FIRST c paired games:

    - FAIL iff excess(c) > anchor_excess + τ(c). The earliest breaching
      checkpoint renders the verdict — later data cannot un-fail it (prefix
      windows are immutable), matching the auto-revoke fail action.
    - The absolute-skill ceiling (look-1's "non-regressing but unskillful
      still fails" guardrail) applies at the FINAL checkpoint only: at n=19 a
      genuinely-skillful model breaches a plain ceiling too often on sampling
      noise alone, and the paired excess test already kills catastrophic
      models early (a broken model regresses vs its own games' market).
    - PASS renders only at the final checkpoint; below it, all-held verdicts
      are ACCUMULATING (default-stick: the candidate keeps serving).
    """
    if not checkpoints:
        raise ValueError("checkpoints must be non-empty")
    if any(c <= 0 for c in checkpoints) or list(checkpoints) != sorted(set(checkpoints)):
        raise ValueError(f"checkpoints must be positive and strictly increasing: {checkpoints}")

    n_full = checkpoints[-1]
    with_market = [e for e in events if e.market_prob is not None]
    # Fail LOUD on non-finite probabilities: NaN silently evades every breach
    # comparison (NaN > bound is False) — the sentinel-above-a-comparison class
    # (#1331/#1352/#1363). Never drop silently, never let it through.
    for e in with_market:
        if not math.isfinite(e.prob) or not math.isfinite(e.market_prob):  # type: ignore[arg-type]
            raise ValueError(
                f"non-finite probability in paired event {e.event!r} "
                f"(prob={e.prob!r}, market_prob={e.market_prob!r})"
            )
    n_paired = len(with_market)
    n_no_market = len(events) - n_paired

    results: list[CheckpointResult] = []
    failed_at: int | None = None
    fail_reason = ""
    for c in checkpoints:
        if n_paired < c:
            break
        window = with_market[:c]
        brier_model = brier([(e.prob, e.outcome) for e in window])
        brier_market = brier([(e.market_prob, e.outcome) for e in window])  # type: ignore[misc]
        assert brier_model is not None and brier_market is not None  # c > 0
        excess = brier_model - brier_market
        tol = scaled_tolerance(c, base=base_tolerance, n_full=n_full)
        bound = anchor_excess + tol
        breach = excess > bound
        ceiling_breach = c == n_full and brier_ceiling is not None and brier_model > brier_ceiling
        results.append(
            CheckpointResult(
                n=c,
                brier_model=brier_model,
                brier_market=brier_market,
                excess=excess,
                tolerance=tol,
                bound=bound,
                breach=breach,
                ceiling_breach=ceiling_breach,
            )
        )
        if breach or ceiling_breach:
            failed_at = c
            parts = []
            if breach:
                parts.append(
                    f"excess {excess:+.4f} > anchor {anchor_excess:+.4f} + τ({c})={tol:.4f} "
                    f"(bound {bound:+.4f})"
                )
            if ceiling_breach:
                parts.append(f"Brier {brier_model:.4f} > absolute ceiling {brier_ceiling}")
            fail_reason = f"checkpoint n={c}: " + "; ".join(parts)
            break

    if failed_at is not None:
        verdict, reason = "FAIL", fail_reason + " — pre-declared fail action: auto-revoke"
    elif n_paired >= n_full:
        final = results[-1]
        verdict = "PASS"
        reason = (
            f"all checkpoints held; final excess {final.excess:+.4f} <= "
            f"anchor {anchor_excess:+.4f} + τ({n_full})={final.tolerance:.4f}"
            + (
                f", Brier {final.brier_model:.4f} <= ceiling {brier_ceiling}"
                if brier_ceiling is not None
                else ""
            )
        )
    else:
        next_cp = next(c for c in checkpoints if n_paired < c)
        held = f"{len(results)} checkpoint(s) held; " if results else ""
        verdict = "ACCUMULATING"
        reason = (
            f"{held}{n_paired}/{next_cp} paired games toward the next checkpoint "
            "(default-stick: candidate keeps serving)"
        )

    return ForwardGateVerdict(
        verdict=verdict,
        reason=reason,
        anchor_excess=anchor_excess,
        base_tolerance=base_tolerance,
        brier_ceiling=brier_ceiling,
        checkpoints=tuple(checkpoints),
        results=tuple(results),
        failed_at=failed_at,
        n_paired=n_paired,
        n_no_market=n_no_market,
    )
