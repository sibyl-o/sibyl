"""Analytical equity-index beta-hedge snapshot — observability-only.

Computes the analytical MES beta-hedge target for the **Festina equity sleeve**
when available (falling back to the live equity ledger) and
persists it to ``data/equity_index_beta_hedge.json`` so the ``/portal/futures``
dashboard widget renders live values instead of the "writer not wired"
placeholder. This is the *consumption* half that was always missing:
``EquityIndexBetaHedge._write_state_snapshot`` (the writer) has shipped for a
while, but nothing ever called the hedger on a cycle, so the artifact was never
produced (see ``futures_panel.read_beta_hedge``'s corrected message).

OBSERVABILITY ONLY — never routes a trade. The beta-hedge overlay has no live
executor; this surfaces what its analytical overlay *would* target. It mirrors
the festina-writer family (a one-shot, timer-driven IPC artifact).

Every input is real (the #679 lesson: a snapshot that *looks* precise but is
sourced from garbage is worse than an honest empty state):

* **equity book** — open positions from the Festina sleeve checkpoint
  (``festina_sleeve_pnl_checkpoint.json``); if unavailable, falls back to
  ``live:*`` equity rows from the positions ledger.
* **per-ticker β** — trailing OLS of daily returns vs SPY (``EquityDataStore``).
  Unknown / thin-history tickers fall back to the hedger's ``default_beta`` (1.0).
* **index level** — SPY latest close × 1000 → cents. SPY ≈ SPX/10, so ×10 lifts
  it to the SPX level and ×100 converts dollars→cents (the unit the hedger's
  ``latest_index_price_cents`` expects). A standard <1% proxy; immaterial once the
  target rounds to integer MES contracts.
* **current hedge** — 0. The beta-overlay sleeve has never run; the TSMOM ES/MES
  book is a *different* strategy and is deliberately NOT counted as the hedge.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from sibyl.domains.equities.data.store import EquityDataStore
from sibyl.markets.base import Position, Side
from sibyl.positions.ledger import PositionsLedger
from sibyl.trading.futures.equity_index_beta_hedge import (
    BetaFetcher,
    EquityIndexBetaHedge,
    EquityIndexBetaHedgeConfig,
)

logger = logging.getLogger(__name__)

# SPX ≈ SPY × 10 (point level); ×100 converts the dollar level to cents, the
# unit `latest_index_price_cents` is expressed in (test: SPX $5,280 → 528_000).
_SPY_TO_INDEX_CENTS = 1000

_DEFAULT_WINDOW = 252  # trailing trading days for the beta regression
_MIN_BETA_OBS = 60  # below this many overlapping return days → no beta (use default)
_LIVE_PREFIX = "live:"
_LONG_SIDES = frozenset({"BUY", "LONG", "YES"})


def _daily_returns(close: pd.Series) -> pd.Series:
    """Simple daily returns from a close series, NaNs/zeros dropped."""
    rets = close.astype(float).pct_change()
    return rets.replace([np.inf, -np.inf], np.nan).dropna()


def trailing_beta(
    ticker_close: pd.Series,
    spy_close: pd.Series,
    *,
    window: int = _DEFAULT_WINDOW,
    min_obs: int = _MIN_BETA_OBS,
) -> float | None:
    """OLS market beta of a ticker vs SPY over the trailing ``window`` days.

    ``beta = cov(r_ticker, r_spy) / var(r_spy)`` on date-aligned daily returns.
    Returns ``None`` when there is too little overlapping history or SPY has zero
    variance — the caller then falls back to the hedger's ``default_beta``.
    """
    r_t = _daily_returns(ticker_close)
    r_m = _daily_returns(spy_close)
    joined = pd.concat([r_t.rename("t"), r_m.rename("m")], axis=1, join="inner").dropna()
    if window > 0:
        joined = joined.tail(window)
    if len(joined) < min_obs:
        return None
    m = joined["m"].to_numpy()
    t = joined["t"].to_numpy()
    # OLS slope from dot-products (NOT np.cov/np.var — those use different ddof,
    # which biases an identical series to N/(N-1) instead of exactly 1.0).
    m_dev = m - m.mean()
    denom = float(np.dot(m_dev, m_dev))
    if denom <= 0.0:  # zero-variance market → beta undefined
        return None
    return float(np.dot(t - t.mean(), m_dev) / denom)


def make_beta_fetcher(
    store: EquityDataStore,
    *,
    as_of: datetime | None = None,
    window: int = _DEFAULT_WINDOW,
    min_obs: int = _MIN_BETA_OBS,
) -> BetaFetcher:
    """Build a ``BetaFetcher`` closure that computes trailing β vs SPY on demand.

    SPY's return series is loaded once and reused; per-ticker results are cached.
    A ticker with no parquet / thin history yields ``None`` (→ hedger default 1.0).
    """
    spy = store.load_prices("SPY", end=as_of)
    spy_close: pd.Series | None = None
    if spy is not None and not spy.empty and "close" in spy:
        spy_close = spy.set_index("date")["close"]
    cache: dict[str, float | None] = {}

    def fetch(ticker: str) -> float | None:
        if spy_close is None:
            return None
        if ticker in cache:
            return cache[ticker]
        beta: float | None = None
        try:
            df = store.load_prices(ticker, end=as_of)
            if df is not None and not df.empty and "close" in df:
                beta = trailing_beta(
                    df.set_index("date")["close"], spy_close, window=window, min_obs=min_obs
                )
        except Exception as exc:  # noqa: BLE001 — a bad parquet must not kill the snapshot
            logger.debug("beta fetch failed for %s: %s", ticker, exc)
        cache[ticker] = beta
        return beta

    return fetch


def index_price_cents(store: EquityDataStore, *, as_of: datetime | None = None) -> int | None:
    """Latest SPY close → ``latest_index_price_cents`` (SPX level in cents).

    Returns ``None`` when SPY history is unavailable.
    """
    spy = store.load_prices("SPY", end=as_of)
    if spy is None or spy.empty or "close" not in spy:
        return None
    last_close = float(spy["close"].iloc[-1])
    if last_close <= 0:
        return None
    return round(last_close * _SPY_TO_INDEX_CENTS)


def live_equity_positions(
    ledger: PositionsLedger,
    *,
    account_prefix: str = _LIVE_PREFIX,
) -> list[Position]:
    """Project open ``live:*`` equity ledger rows to the hedger's ``Position``.

    Long-only book: only long-side rows are kept (the overlay refuses to hedge a
    short equity book — defensive). Per-unit value uses the current ``mark_cents``
    when marked, else cost basis (``local_basis_cents / local_qty``), so the
    dollar-beta reflects live exposure rather than stale entry.
    """
    rows = ledger.snapshot(domain="equities", open_only=True)
    out: list[Position] = []
    for r in rows:
        if not r.account.startswith(account_prefix):
            continue
        if r.side.upper() not in _LONG_SIDES:
            continue
        qty = int(r.local_qty)
        if qty <= 0:
            continue
        if r.mark_cents is not None and r.mark_cents > 0:
            per_unit = int(r.mark_cents)
        else:
            per_unit = int(round(r.local_basis_cents / qty)) if qty else 0
        out.append(
            Position(
                contract_id=r.contract_id,
                side=Side.BUY,
                quantity=qty,
                avg_entry_cents=per_unit,
                multiplier=1,
                domain="equities",
                asset_class="us_equity",
            )
        )
    return out


def sleeve_equity_positions() -> tuple[list[Position], int | None]:
    """Open Festina sleeve positions + sleeve NAV from the sleeve checkpoint.

    Returns ``([], None)`` when the checkpoint is missing/unreadable. This is a
    pure-read path: no broker calls, no writes.
    """
    try:
        from sibyl.monitoring.pnl_tracker import PnLTracker
        from sibyl.trading.festina.sleeve_nav import sleeve_checkpoint_path

        ckpt = sleeve_checkpoint_path()
        if not ckpt.is_file():
            return [], None
        tracker = PnLTracker.from_checkpoint(ckpt)
        positions = [
            Position(
                contract_id=p.contract_id,
                # Filtered to long positions (BUY/YES, qty>0) below; an equity
                # holding is a long, so normalize the side to BUY for the
                # beta-hedge Position (the prior `BUY if ==BUY else side` was a no-op).
                side=Side.BUY,
                quantity=p.quantity,
                avg_entry_cents=p.avg_entry_cents,
                multiplier=1,
                domain="equities",
                asset_class="us_equity",
            )
            for p in tracker.open_positions
            if p.side in (Side.BUY, Side.YES) and p.quantity > 0
        ]
        return positions, tracker.total_equity_cents
    except Exception as exc:  # noqa: BLE001 — missing/corrupt checkpoint is non-fatal
        logger.debug("sleeve checkpoint read failed: %s", exc)
        return [], None


@dataclass(frozen=True)
class SnapshotResult:
    """What the snapshot run computed (for logging / tests / the --once stdout)."""

    status: str  # "written" | "no_equity_book" | "no_index_price"
    n_equity_positions: int
    index_price_cents: int | None
    dollar_beta_cents: int | None
    target_hedge_quantity: int | None
    hedge_root: str
    state_path: str | None
    book_source: str = "live_ledger"
    sleeve_nav_cents: int | None = None
    detail: str = ""


def compute_and_write(
    *,
    ledger: PositionsLedger,
    store: EquityDataStore,
    state_dir: str,
    hedge_root: str = "MES",
    window: int = _DEFAULT_WINDOW,
    as_of: datetime | None = None,
) -> SnapshotResult:
    """Compute the analytical beta-hedge target for the live book and persist it.

    Side effect: writes ``<state_dir>/equity_index_beta_hedge.json`` via the
    hedger's own atomic ``_write_state_snapshot`` (only when there is a positive
    long-equity dollar-beta and a valid index price). Returns a structured result
    either way — never raises on an empty book / missing prices.
    """
    sleeve_positions, sleeve_nav_cents = sleeve_equity_positions()
    if sleeve_positions:
        positions = sleeve_positions
        book_source = "festina_sleeve_checkpoint"
    else:
        positions = live_equity_positions(ledger)
        book_source = "live_ledger"
    idx_cents = index_price_cents(store, as_of=as_of)

    if not positions:
        return SnapshotResult(
            status="no_equity_book",
            n_equity_positions=0,
            index_price_cents=idx_cents,
            dollar_beta_cents=None,
            target_hedge_quantity=None,
            hedge_root=hedge_root,
            state_path=None,
            book_source=book_source,
            sleeve_nav_cents=sleeve_nav_cents,
            detail="no open equity positions to hedge",
        )
    if idx_cents is None:
        return SnapshotResult(
            status="no_index_price",
            n_equity_positions=len(positions),
            index_price_cents=None,
            dollar_beta_cents=None,
            target_hedge_quantity=None,
            hedge_root=hedge_root,
            state_path=None,
            book_source=book_source,
            sleeve_nav_cents=sleeve_nav_cents,
            detail="SPY price history unavailable — cannot size the hedge",
        )

    fetcher = make_beta_fetcher(store, as_of=as_of, window=window)
    hedger = EquityIndexBetaHedge(
        config=EquityIndexBetaHedgeConfig(hedge_root=hedge_root, state_dir=state_dir),
        beta_fetcher=fetcher,
    )
    # Observability-only: the returned Signal is discarded — current_hedge_quantity=0
    # because the beta-overlay sleeve has never traded (TSMOM MES is a different book).
    # The snapshot is written as a side effect inside generate_hedge_signal.
    hedger.generate_hedge_signal(
        positions, current_hedge_quantity=0, latest_index_price_cents=idx_cents
    )

    state_path = Path(state_dir) / "equity_index_beta_hedge.json"
    if not state_path.is_file():
        # dollar_beta <= 0 (e.g. every position filtered) → hedger wrote nothing.
        return SnapshotResult(
            status="no_equity_book",
            n_equity_positions=len(positions),
            index_price_cents=idx_cents,
            dollar_beta_cents=0,
            target_hedge_quantity=None,
            hedge_root=hedge_root,
            state_path=None,
            book_source=book_source,
            sleeve_nav_cents=sleeve_nav_cents,
            detail="no positive long-equity dollar-beta — nothing to hedge",
        )
    blob = json.loads(state_path.read_text())
    return SnapshotResult(
        status="written",
        n_equity_positions=len(positions),
        index_price_cents=idx_cents,
        dollar_beta_cents=blob.get("dollar_beta_cents"),
        target_hedge_quantity=blob.get("target_hedge_quantity"),
        hedge_root=hedge_root,
        state_path=str(state_path),
        book_source=book_source,
        sleeve_nav_cents=sleeve_nav_cents,
        detail=f"front {blob.get('front_month')} · {len(positions)} legs",
    )


def default_as_of() -> datetime:
    """``datetime.now(UTC)`` — isolated so callers/tests can inject a fixed clock."""
    return datetime.now(UTC)


def today_utc() -> date:
    return datetime.now(UTC).date()
