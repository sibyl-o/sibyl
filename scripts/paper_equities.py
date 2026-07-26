#!/usr/bin/env python3
"""Equities paper trading via Alpaca API.

Scores the universe with the value model, applies quality filtering via
ValuePortfolioBuilder, and submits equal-weight market orders to Alpaca's
paper trading API.  Writes paper_equities_state.json for the dashboard.

The 252-day horizon model is designed for monthly rebalancing, NOT daily.
Run via the sibyl-ingest-equities.timer on the 1st of each month, or
manually with:

    uv run python scripts/paper_equities.py
    uv run python scripts/paper_equities.py --top 20 --model models/equities_v7
    uv run python scripts/paper_equities.py --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

PAPER_URL = "https://paper-api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"

# State file for dashboard integration
PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = PROJECT_ROOT / "data" / "paper_equities_state.json"
TRADE_LOG = PROJECT_ROOT / "data" / "paper_equities_trades.jsonl"


# ---------------------------------------------------------------------------
# Alpaca API helpers
# ---------------------------------------------------------------------------


def get_headers() -> dict[str, str]:
    return {
        "APCA-API-KEY-ID": os.environ["ALPACA_API_KEY"],
        "APCA-API-SECRET-KEY": os.environ["ALPACA_API_SECRET"],
    }


async def _request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_retries: int = 3,
    **kwargs: Any,
) -> httpx.Response:
    """HTTP request with exponential backoff for rate limits and transient errors.

    Retries both HTTP-status transients (429, 5xx) and transport-level
    transients — timeouts and connection resets. ``httpx.TransportError`` is
    the base class covering ``ReadTimeout``/``ConnectError``/etc. Those
    previously propagated uncaught, so a single Alpaca read timeout on the
    ``/v2/orders`` fetch crashed the daily snapshot oneshot (OPS #2363). The
    final attempt is left uncaught so a genuine sustained outage still fails
    loudly rather than being silently swallowed.
    """
    for attempt in range(max_retries):
        try:
            resp = await getattr(client, method)(url, headers=get_headers(), **kwargs)
        except httpx.TransportError as exc:
            wait = 2**attempt
            logger.warning("Transport error (%s), retrying in %ds...", type(exc).__name__, wait)
            await asyncio.sleep(wait)
            continue
        if resp.status_code == 429:
            wait = 2 ** (attempt + 1)
            logger.warning("Rate limited (429), retrying in %ds...", wait)
            await asyncio.sleep(wait)
            continue
        if resp.status_code >= 500:
            wait = 2**attempt
            logger.warning("Server error %d, retrying in %ds...", resp.status_code, wait)
            await asyncio.sleep(wait)
            continue
        resp.raise_for_status()
        return resp
    # Final attempt without catching — a persistent transport error or bad
    # status propagates so the operator sees a real outage.
    resp = await getattr(client, method)(url, headers=get_headers(), **kwargs)
    resp.raise_for_status()
    return resp


async def get_account(client: httpx.AsyncClient) -> dict:
    resp = await _request_with_retry(client, "get", f"{PAPER_URL}/v2/account")
    return resp.json()


async def get_positions(client: httpx.AsyncClient) -> list[dict]:
    resp = await _request_with_retry(client, "get", f"{PAPER_URL}/v2/positions")
    return resp.json()


async def get_orders(client: httpx.AsyncClient, status: str = "all") -> list[dict]:
    resp = await _request_with_retry(
        client, "get", f"{PAPER_URL}/v2/orders", params={"status": status, "limit": 500}
    )
    return resp.json()


async def close_position(client: httpx.AsyncClient, symbol: str) -> dict:
    """Close a position using DELETE /v2/positions/{symbol} (handles fractional shares)."""
    resp = await _request_with_retry(client, "delete", f"{PAPER_URL}/v2/positions/{symbol}")
    return resp.json()


async def submit_order(
    client: httpx.AsyncClient,
    symbol: str,
    notional: float,
    side: str = "buy",
) -> dict:
    """Submit a notional (dollar-amount) market order."""
    body = {
        "symbol": symbol,
        "notional": str(round(notional, 2)),
        "side": side,
        "type": "market",
        "time_in_force": "day",
    }
    resp = await _request_with_retry(client, "post", f"{PAPER_URL}/v2/orders", json=body)
    return resp.json()


def is_market_hours() -> bool:
    """Rough local-clock check: 9:30-16:00 ET, Mon-Fri.

    Does NOT account for holidays or half-days. For authoritative checks,
    use `is_market_open_alpaca()` which queries Alpaca's /v2/clock endpoint.
    """
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo("America/New_York"))
    if now.weekday() >= 5:  # Sat/Sun
        return False
    market_open = now.replace(hour=9, minute=30, second=0, microsecond=0)
    market_close = now.replace(hour=16, minute=0, second=0, microsecond=0)
    return market_open <= now <= market_close


async def is_market_open_alpaca(client: httpx.AsyncClient) -> bool:
    """Authoritative market-open check via Alpaca's /v2/clock.

    Accounts for holidays and half-days which the local-clock heuristic misses.
    Returns True if the exchange is currently open.  Falls back to
    is_market_hours() if the API is unreachable.
    """
    try:
        resp = await client.get(
            f"{PAPER_URL}/v2/clock",
            headers=get_headers(),
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
        return bool(data.get("is_open", False))
    except Exception as exc:
        logger.warning("Alpaca /v2/clock unreachable (%s); falling back to local check", exc)
        return is_market_hours()


# ---------------------------------------------------------------------------
# Scoring — matches rank_impl feature loading pipeline
# ---------------------------------------------------------------------------


def score_universe(
    model_dir: str, top_n: int
) -> tuple[
    dict[str, float],  # scores
    dict[str, dict],  # quality_data
    dict[str, str],  # sector_map
]:
    """Score all tickers using the FULL feature pipeline.

    Matches the feature loading in sibyl rank (equities_cli.py rank_impl).
    Returns scores, quality data, and sector map for ValuePortfolioBuilder.
    """
    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.domains.equities.data.universe import EquityUniverse
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

    model_path = Path(model_dir)
    if not model_path.exists():
        logger.error("Model directory not found: %s", model_dir)
        sys.exit(1)

    # Detect model type from metadata
    meta_path = model_path / "metadata.json"
    model_type = "xgboost"
    if meta_path.exists():
        model_type = json.loads(meta_path.read_text()).get("model_type", "xgboost")

    try:
        if model_type == "lambdarank":
            import lightgbm as lgb

            mdl = lgb.Booster(model_file=str(model_path / "model.json"))
        else:
            import xgboost as xgb

            mdl = xgb.XGBRegressor()
            mdl.load_model(str(model_path / "model.json"))
    except Exception as e:
        logger.error("Failed to load %s model from %s: %s", model_type, model_dir, e)
        sys.exit(1)

    feat_path = model_path / "feature_names.json"
    if not feat_path.exists():
        logger.error("feature_names.json not found in %s", model_dir)
        sys.exit(1)
    with open(feat_path) as f:
        feat_names = json.load(f)

    store = EquityDataStore()
    universe = EquityUniverse()
    extractor = EquitiesFeatureExtractor()
    tickers = universe.get_tickers()

    # SPY series for gkx_* risk features (beta/coskewness/downside_beta).
    # This is the PRODUCTION Festina scorer (festina_bootstrap_v7_artifact
    # → score_universe); it builds feature vectors directly and bypasses
    # model._extract_features, so it needs its own gkx wiring — without it
    # the live equities_v7.json artifact serves all gkx_* (28% of v7
    # importance) as NaN. See compute_gkx_features / the gkx-parity work.
    try:
        _spy_prices = store.load_prices("SPY")
        if _spy_prices.empty:
            _spy_prices = None
    except Exception:
        _spy_prices = None

    logger.info(
        "Scoring %d tickers with %s model (%d features)...",
        len(tickers),
        model_type,
        len(feat_names),
    )

    scores: dict[str, float] = {}
    quality_data: dict[str, dict] = {}
    # Pass-1 staging: (ticker, features, quality) collected before prediction
    # so sr_* sector medians can be computed over the full scored cohort.
    staged: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def _latest_dict(df: pd.DataFrame) -> dict | None:
        if df.empty:
            return None
        if "date" in df.columns:
            return df.sort_values("date").iloc[-1].to_dict()
        return df.iloc[-1].to_dict()

    for ticker in tickers:
        prices = store.load_prices(ticker)
        if prices.empty or len(prices) < 30:
            continue

        # Fundamentals + history (critical for quality/growth features)
        fundamentals = store.load_fundamentals(ticker)
        fund_dict = None
        fund_history = None
        if not fundamentals.empty:
            fund_sorted = fundamentals.sort_values("date")
            fund_dict = fund_sorted.iloc[-1].to_dict()
            if len(fund_sorted) >= 2:
                fund_history = fund_sorted.to_dict("records")

        # All signal sources (each returns None if no data)
        # Cache financial_scores to avoid double load (also used for quality data below)
        fs_df = store.load_financial_scores(ticker)
        # Pass as_of explicitly so extractor's PIT filter engages even in the
        # live-path. Previously omitted — any stale parquet row could leak in.
        as_of_utc = datetime.now(UTC)
        try:
            features = extractor.extract(
                as_of=as_of_utc,
                prices=prices,
                fundamentals=fund_dict,
                fundamentals_history=fund_history,
                # Core signal groups
                estimates_data=_latest_dict(store.load_estimates(ticker)),
                financial_scores=_latest_dict(fs_df),
                grades_signals=_latest_dict(store.load_grades(ticker)),
                growth_signals=_latest_dict(store.load_growth(ticker)),
                options_flow=_latest_dict(store.load_options_flow(ticker)),
                news_signals=_latest_dict(store.load_news(ticker)),
                institutional_signals=_latest_dict(store.load_institutional(ticker)),
                short_interest_signals=_latest_dict(store.load_short_interest(ticker)),
                congressional_signals=_latest_dict(store.load_congressional(ticker)),
                price_target_data=_latest_dict(store.load_price_targets(ticker)),
                # UW signals
                dark_pool_signals=_latest_dict(store.load_dark_pool(ticker)),
                uw_flow_signals=_latest_dict(store.load_uw_flow(ticker)),
                uw_insider_signals=_latest_dict(store.load_uw_insider(ticker)),
                uw_greeks_signals=_latest_dict(store.load_uw_greeks(ticker)),
                uw_volatility_signals=_latest_dict(store.load_uw_volatility(ticker)),
                uw_shorts_signals=_latest_dict(store.load_uw_shorts(ticker)),
                # FMP signals
                fmp_value_signals=_latest_dict(store.load_fmp_value(ticker)),
                # Cash flow
                filings_data=store.load_filing_meta(ticker),
            )
        except Exception as e:
            logger.debug("Feature extraction failed for %s: %s", ticker, e)
            continue

        # gkx_* firm characteristics — production Festina path. Scored live
        # (as_of=now, full-history prices → PIT-consistent). Restores ~28% of
        # v7 importance this scorer served as NaN.
        try:
            from sibyl.domains.equities.firm_characteristics import compute_gkx_features

            features.update(
                compute_gkx_features(
                    prices,
                    fund_dict,
                    ticker,
                    str(as_of_utc.date()),
                    spy_prices=_spy_prices,
                )
            )
        except Exception as e:
            logger.debug("gkx computation failed for %s: %s", ticker, e)

        # Collect quality data for ValuePortfolioBuilder
        qd: dict[str, Any] = {}
        if fund_dict:
            for key in ("pe", "roic", "fcf_yield"):
                v = fund_dict.get(key)
                if v is not None:
                    qd[key] = v

        if not fs_df.empty:
            latest = fs_df.sort_values("date").iloc[-1]
            pf = latest.get("piotroski_f")
            az = latest.get("altman_z")
            if pf is not None:
                qd["piotroski_f"] = pf
            if az is not None:
                qd["altman_z"] = az

        # Stage for the second pass — sr_* features need the whole cohort's
        # base values to compute per-sector medians, so prediction happens
        # after the loop (not here).
        staged.append((ticker, features, qd))

    # ── Pass 2: sector-relative features + batch-style prediction ──────────
    # sr_* (sector-relative, ~11% of v7 importance) = base - median(sector)
    # over the SCORED cohort, group>=5 (mirrors the trainer's per-(date,
    # sector) recipe). Without this the sr_* features served NaN. The cohort
    # is the universe we just scored, so the median basis matches training.
    from sibyl.domains.equities.firm_characteristics import (
        apply_sector_relative,
        compute_sector_medians,
    )

    sector_map = universe.sector_map
    cohort_feats = {tk: feats for tk, feats, _qd in staged}
    sector_medians = compute_sector_medians(cohort_feats, sector_map)

    for ticker, features, qd in staged:
        try:
            features.update(apply_sector_relative(features, ticker, sector_map, sector_medians))
        except Exception as e:
            logger.debug("sr_* computation failed for %s: %s", ticker, e)
        try:
            fv = pd.DataFrame([{fn: features.get(fn, float("nan")) for fn in feat_names}])
            score = float(mdl.predict(fv)[0])
            scores[ticker] = score
        except Exception as e:
            logger.debug("Prediction failed for %s: %s", ticker, e)
            continue
        quality_data[ticker] = qd

    logger.info("Scored %d / %d tickers", len(scores), len(tickers))

    # Persist latest scores for options_data_writer conviction consumer.
    # Without this, all options strategies receive neutral conviction 0.5.
    try:
        scores_path = Path("data") / "equities_scores_latest.json"
        scores_path.parent.mkdir(parents=True, exist_ok=True)
        scores_path.write_text(
            json.dumps(
                {
                    "updated_at": datetime.now(UTC).isoformat(),
                    "model_dir": model_dir,
                    "n_scored": len(scores),
                    "scores": scores,
                },
                indent=2,
            )
        )
    except Exception:
        logger.warning("Failed to write equities_scores_latest.json", exc_info=True)

    return scores, quality_data, universe.sector_map


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------


def load_state() -> dict[str, Any]:
    """Load persisted state from disk."""
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            logger.warning("Corrupt state file, starting fresh")
    return {}


def save_state(state: dict[str, Any]) -> None:
    """Atomically write state to disk for dashboard consumption."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, default=str))
    tmp.rename(STATE_FILE)
    logger.info("State written to %s", STATE_FILE)


def log_trade(trade: dict[str, Any]) -> None:
    """Append trade to persistent JSONL log."""
    TRADE_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(TRADE_LOG, "a") as f:
        f.write(json.dumps(trade, default=str) + "\n")


def _shadow_ledger_realized(symbol: str, realized_pnl_cents: int, order_id: str | None) -> None:
    """Append an equities realized-P&L 'adjustment' to the shadow ledger.

    ADR-013 phase 3: the equities Alpaca book is a non-LiveTrader loop the
    phase-2 fill/settlement producers never see (audit GAP 7). It uses NOTIONAL
    (dollar-amount) orders, so the trade log carries no fill price×qty and there
    is no FIFO to reconstruct — only a per-close ``realized_pnl_cents`` (captured
    from Alpaca's unrealized_pl at the close). So we emit an ``adjustment`` event
    carrying that realized delta directly, rather than a ``fill`` the fold would
    try (and fail) to FIFO-match. The soak compares Σ adjustments against
    ``paper_equities_state.json:realized_pnl_cents`` — realized-to-realized.

    Gated behind ``SIBYL_PAPER_LEDGER_SHADOW=1``, fail-soft — never affects the
    trading path.
    """
    if os.environ.get("SIBYL_PAPER_LEDGER_SHADOW") != "1":
        return
    try:
        from sibyl.learning.paper_ledger import LedgerEvent, append_event, idempotency_key

        occurred = datetime.now(UTC)
        append_event(
            LedgerEvent(
                domain="equities",
                event_type="adjustment",
                contract_id=symbol,
                side="",
                quantity=0,
                price_cents=0,
                realized_pnl_cents=int(realized_pnl_cents),
                occurred_at=occurred,
                idempotency_key=idempotency_key("adjustment", symbol, occurred, order_id or ""),
            )
        )
    except Exception:  # noqa: BLE001 — shadow path must never break trading
        logger.debug("equities shadow-ledger append failed", exc_info=True)


def realized_from_trade_log(trade_log: Path | None = None) -> tuple[int, int, int]:
    """Reconstruct realized P&L + win/loss counts from the trade log.

    Each closing trade (``action`` of ``close`` / ``rebalance_sell``) carries
    a ``realized_pnl_cents`` field — the P&L locked in when that slice of the
    position was sold (captured at the call site from Alpaca's
    ``unrealized_pl``). Buys carry no realized P&L. Returns
    ``(realized_pnl_cents, winning_trades, closing_trades)`` where a winning
    trade is a closing trade with realized P&L > 0.

    This is the authoritative realized figure; ``build_state`` cross-checks it
    against the equity residual and warns on drift (which is expected and equals
    dividends + fees + any pre-fix history without per-trade realized).

    ``trade_log`` defaults to the module-level ``TRADE_LOG`` read at call time
    (not def time) so tests can monkeypatch it.
    """
    if trade_log is None:
        trade_log = TRADE_LOG
    if not trade_log.exists():
        return 0, 0, 0
    total_realized = 0
    winning = 0
    closing = 0
    try:
        for line in trade_log.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            if rec.get("action") not in ("close", "rebalance_sell"):
                continue
            if "realized_pnl_cents" not in rec:
                # Pre-fix close with no captured realized P&L — count it as a
                # closing trade but contribute 0 so the residual CHECK absorbs it.
                closing += 1
                continue
            try:
                pnl = int(rec["realized_pnl_cents"])
            except (TypeError, ValueError):
                continue
            total_realized += pnl
            closing += 1
            if pnl > 0:
                winning += 1
    except OSError:
        return 0, 0, 0
    return total_realized, winning, closing


def build_state(
    account: dict,
    positions: list[dict],
    orders: list[dict],
    initial_equity_cents: int,
    start_time: str,
) -> dict[str, Any]:
    """Build paper_equities_state.json in the format read_paper_states() expects."""
    portfolio_value = float(account["portfolio_value"])
    cash = float(account["cash"])
    equity_cents = int(portfolio_value * 100)
    cash_cents = int(cash * 100)

    # Build positions dict
    pos_dict: dict[str, Any] = {}
    unrealized_pnl_cents = 0
    for p in positions:
        mv = float(p["market_value"])
        upl = float(p["unrealized_pl"])
        unrealized_pnl_cents += int(upl * 100)
        # Canonical position schema = `quantity` (int), matching
        # PnLTracker.save_checkpoint + the Position dataclass + every
        # reconciler reader. Alpaca's API returns `qty` as a STRING
        # (e.g. "15", "1.5" fractional), so coerce via float→int. Before
        # 2026-05-28 this wrote {"qty": "15"} (string) which the daily
        # reconciler (reads `quantity`) saw as 0 → empty internal book →
        # false reconciliation_escalation → equities_alpaca halt.
        try:
            qty_int = int(float(p["qty"]))
        except (TypeError, ValueError, KeyError):
            qty_int = 0
        pos_dict[p["symbol"]] = {
            "quantity": qty_int,
            "avg_entry_price": p["avg_entry_price"],
            "market_value_cents": int(mv * 100),
            "unrealized_pl_cents": int(upl * 100),
            "side": p.get("side", "long"),
        }

    # Count trades from filled orders
    filled = [o for o in orders if o.get("status") == "filled"]

    # Realized P&L + win-count come from the trade log, which records the
    # P&L locked in on each closing trade (CRITICAL-2 fix). winning_trades
    # was previously hardcoded 0 → permanent 0% win-rate; realized was a
    # residual plug (equity − initial − unrealized) that silently absorbed
    # dividends, fees, and any funding-baseline error.
    realized_pnl_cents, winning_trades, closing_trades = realized_from_trade_log()

    # CHECK (not definition): the equity residual should equal realized P&L
    # up to frictions (dividends + fees + pre-fix history). Large drift means
    # the trade log is incomplete or the account was funded off-baseline.
    residual_realized = equity_cents - initial_equity_cents - unrealized_pnl_cents
    drift = residual_realized - realized_pnl_cents
    if abs(drift) > 1_000:  # > $10 unexplained
        logger.warning(
            "realized P&L drift: trade-log=%dc residual=%dc drift=%dc "
            "(dividends/fees/pre-fix history, or off-baseline funding)",
            realized_pnl_cents,
            residual_realized,
            drift,
        )

    # PnL history entry
    pnl_entry = {
        "timestamp": datetime.now(UTC).isoformat(),
        "equity_cents": equity_cents,
        "cash_cents": cash_cents,
        "positions": len(positions),
        "unrealized_pnl_cents": unrealized_pnl_cents,
    }

    # Load existing pnl_history
    existing = load_state()
    pnl_history = existing.get("pnl_history", [])
    pnl_history.append(pnl_entry)
    # Keep last 365 entries (daily snapshots for a year)
    pnl_history = pnl_history[-365:]

    return {
        "initial_equity_cents": initial_equity_cents,
        "cash_cents": cash_cents,
        "equity_cents": equity_cents,
        "realized_pnl_cents": realized_pnl_cents,
        "unrealized_pnl_cents": unrealized_pnl_cents,
        "trade_count": len(filled),
        "closing_trades": closing_trades,
        "winning_trades": winning_trades,
        "positions": pos_dict,
        "pnl_history": pnl_history,
        "start_time": start_time,
        "last_rebalance": datetime.now(UTC).isoformat(),
        "kill_switch": {"triggered": False, "active": False},
    }


# ---------------------------------------------------------------------------
# Rebalance logic
# ---------------------------------------------------------------------------


async def rebalance(
    model_dir: str = "models/equities_v7",
    top_n: int = 20,
    dry_run: bool = False,
    force: bool = False,
) -> None:
    """Score universe, apply quality filters, compute target portfolio, execute trades.

    This function:
    1. Scores all tickers using the full feature pipeline
    2. Applies ValuePortfolioBuilder quality/sector filters
    3. Computes target weights (equal-weight or conviction-weighted)
    4. Closes positions not in target portfolio
    5. Opens new positions to match target allocation
    6. Rebalances held positions if drift > threshold
    7. Writes state for the dashboard
    """
    from sibyl.domains.equities.value_portfolio import (
        ValuePortfolioBuilder,
        ValuePortfolioConfig,
    )

    # Check market hours via Alpaca's authoritative /v2/clock (handles
    # holidays, half-days). Falls back to local heuristic if API down.
    if not force and not dry_run:
        async with httpx.AsyncClient(timeout=30.0) as _clk:
            open_now = await is_market_open_alpaca(_clk)
        if not open_now:
            logger.warning("Market is closed (per Alpaca clock). Use --force to override.")
            return

    # Check if we should rebalance (monthly, unless forced)
    existing_state = load_state()
    last_rebalance = existing_state.get("last_rebalance")
    # FIRST-RUN GUARD: if no state at all, don't auto-rebalance. Require --force.
    # Previously first run (last_rebalance=None) bypassed the cooldown and would
    # execute a full rebalance on any scheduler trigger.
    if not last_rebalance and not force and not dry_run:
        logger.warning(
            "No prior rebalance state found. Refusing to auto-rebalance on "
            "first run — pass --force to confirm this is intentional and the "
            "Alpaca paper account equity is properly reconciled."
        )
        return
    if last_rebalance and not force and not dry_run:
        last_dt = datetime.fromisoformat(last_rebalance)
        days_since = (datetime.now(UTC) - last_dt).days
        if days_since < 25:  # ~monthly
            logger.info(
                "Last rebalance was %d days ago. Skipping (use --force to override).", days_since
            )
            # Still update state snapshot
            async with httpx.AsyncClient(timeout=30.0) as client:
                account = await get_account(client)
                positions = await get_positions(client)
                orders = await get_orders(client)
                state = build_state(
                    account,
                    positions,
                    orders,
                    initial_equity_cents=existing_state.get("initial_equity_cents", 2_500_000),
                    start_time=existing_state.get("start_time", datetime.now(UTC).isoformat()),
                )
                save_state(state)
            return

    # Score universe
    logger.info("Scoring universe with full feature pipeline...")
    scores, quality_data, sector_map = score_universe(model_dir, top_n)

    if not scores:
        logger.error("No tickers scored. Check data ingestion.")
        return

    # Build quality-filtered portfolio
    builder = ValuePortfolioBuilder(
        ValuePortfolioConfig(
            n_positions=top_n,
            min_piotroski_f=5,
            min_altman_z=2.0,
            max_sector_pct=0.25,
        )
    )
    portfolio = builder.build(
        scores=scores,
        quality_data=quality_data,
        sector_map=sector_map,
    )

    target_tickers = set(portfolio.holdings.keys())
    target_weights = portfolio.holdings

    if not target_tickers:
        logger.error("ValuePortfolioBuilder returned 0 holdings — aborting to protect positions.")
        return

    logger.info(
        "Portfolio: %d holdings (%d excluded quality, %d excluded sector)",
        len(target_tickers),
        len(portfolio.excluded_quality),
        len(portfolio.excluded_sector),
    )

    for i, (ticker, weight) in enumerate(
        sorted(target_weights.items(), key=lambda x: portfolio.scores.get(x[0], 0), reverse=True), 1
    ):
        logger.info(
            "  %2d. %s (score=%.3f, weight=%.1f%%)",
            i,
            ticker,
            portfolio.scores.get(ticker, 0),
            weight * 100,
        )

    async with httpx.AsyncClient(timeout=30.0) as client:
        # Get account
        account = await get_account(client)
        portfolio_value = float(account["portfolio_value"])
        cash = float(account["cash"])
        logger.info("Account: portfolio=$%.2f cash=$%.2f", portfolio_value, cash)

        # Get current positions
        positions = await get_positions(client)
        current_tickers = {p["symbol"] for p in positions}
        current_values = {p["symbol"]: float(p["market_value"]) for p in positions}

        logger.info("Current positions: %d tickers", len(positions))
        for p in positions:
            logger.info(
                "  %s: %s shares @ $%s = $%s (P&L: $%s)",
                p["symbol"],
                p["qty"],
                p["avg_entry_price"],
                p["market_value"],
                p["unrealized_pl"],
            )

        # Sells: close positions not in target
        to_close = current_tickers - target_tickers
        # Buys: new positions to open
        to_buy = target_tickers - current_tickers
        # Hold: check for drift
        to_hold = current_tickers & target_tickers

        # Check held positions for drift (rebalance if >15% off target)
        to_rebalance: dict[str, float] = {}  # ticker -> target_value
        rebalance_threshold = 0.15
        for ticker in to_hold:
            target_value = portfolio_value * target_weights.get(ticker, 0)
            current_value = current_values.get(ticker, 0)
            if current_value > 0:
                drift = abs(current_value - target_value) / current_value
                if drift > rebalance_threshold:
                    to_rebalance[ticker] = target_value

        logger.info(
            "Rebalance plan: close %d, buy %d, hold %d, rebalance %d",
            len(to_close),
            len(to_buy),
            len(to_hold) - len(to_rebalance),
            len(to_rebalance),
        )

        if dry_run:
            logger.info("[DRY RUN] Would close: %s", sorted(to_close))
            logger.info("[DRY RUN] Would buy: %s", sorted(to_buy))
            for t in sorted(to_buy):
                target_val = portfolio_value * target_weights.get(t, 0)
                logger.info(
                    "[DRY RUN]   %s: $%.2f (%.1f%%)", t, target_val, target_weights.get(t, 0) * 100
                )
            if to_rebalance:
                logger.info("[DRY RUN] Would rebalance: %s", sorted(to_rebalance.keys()))
            return

        # Build entry-price + unrealized-P&L lookups for trade logging.
        # On a full close the position's entire unrealized P&L is *realized*;
        # we capture it per-trade so win-rate and realized P&L can be
        # reconstructed from the trade log (CRITICAL-2 fix — previously
        # winning_trades was hardcoded 0 and realized was a residual plug).
        entry_prices = {p["symbol"]: p.get("avg_entry_price", "0") for p in positions}
        unrealized_by_symbol: dict[str, float] = {}
        for p in positions:
            try:
                unrealized_by_symbol[p["symbol"]] = float(p.get("unrealized_pl", 0) or 0)
            except (TypeError, ValueError):
                unrealized_by_symbol[p["symbol"]] = 0.0

        # Execute closes first (free up cash) using DELETE endpoint
        for ticker in sorted(to_close):
            try:
                result = await close_position(client, ticker)
                logger.info("CLOSE %s: order %s", ticker, result.get("id", "?"))
                realized_pnl_cents = int(round(unrealized_by_symbol.get(ticker, 0.0) * 100))
                log_trade(
                    {
                        "timestamp": datetime.now(UTC).isoformat(),
                        "action": "close",
                        "symbol": ticker,
                        "order_id": result.get("id"),
                        "market_value": current_values.get(ticker, 0),
                        "avg_entry_price": entry_prices.get(ticker, "0"),
                        "realized_pnl_cents": realized_pnl_cents,
                    }
                )
                _shadow_ledger_realized(ticker, realized_pnl_cents, result.get("id"))
            except Exception as e:
                logger.error("CLOSE %s failed: %s", ticker, e)
            await asyncio.sleep(0.3)

        # Wait for closes to settle, then refresh account to get actual cash
        if to_close:
            logger.info("Waiting 3s for closes to settle...")
            await asyncio.sleep(3.0)
            account = await get_account(client)
            portfolio_value = float(account["portfolio_value"])
            logger.info(
                "Post-close account: portfolio=$%.2f cash=$%.2f",
                portfolio_value,
                float(account["cash"]),
            )

        # Execute buys — size from refreshed portfolio_value
        for ticker in sorted(to_buy):
            target_value = portfolio_value * target_weights.get(ticker, 0)
            if target_value < 1.0:
                logger.warning("Skipping %s: target value $%.2f too small", ticker, target_value)
                continue
            try:
                order = await submit_order(client, ticker, target_value)
                logger.info("BUY %s: $%.2f order %s", ticker, target_value, order.get("id", "?"))
                log_trade(
                    {
                        "timestamp": datetime.now(UTC).isoformat(),
                        "action": "buy",
                        "symbol": ticker,
                        "notional": target_value,
                        "weight": target_weights.get(ticker, 0),
                        "order_id": order.get("id"),
                    }
                )
            except Exception as e:
                logger.error("BUY %s failed: %s", ticker, e)
            await asyncio.sleep(0.3)

        # Rebalance drifted positions
        for ticker, target_value in sorted(to_rebalance.items()):
            current_value = current_values.get(ticker, 0)
            diff = target_value - current_value
            if abs(diff) < 10.0:  # skip tiny adjustments
                continue
            side = "buy" if diff > 0 else "sell"
            amount = abs(diff)
            try:
                if side == "sell":
                    # Previously skipped sells — asymmetric rebalance let
                    # winners compound positive drift indefinitely. Now use
                    # notional sell order (Alpaca supports it for fractional
                    # shares via POST /v2/orders with side=sell + notional).
                    order = await submit_order(client, ticker, amount, side="sell")
                    logger.info(
                        "REBALANCE SELL %s: -$%.2f order %s", ticker, amount, order.get("id", "?")
                    )
                    # A partial sell realizes the unrealized P&L on the
                    # *fraction* of the position being sold (amount / value).
                    pos_value = current_value or amount
                    frac = min(1.0, amount / pos_value) if pos_value > 0 else 0.0
                    realized_pnl_cents = int(
                        round(unrealized_by_symbol.get(ticker, 0.0) * frac * 100)
                    )
                    log_trade(
                        {
                            "timestamp": datetime.now(UTC).isoformat(),
                            "action": "rebalance_sell",
                            "symbol": ticker,
                            "notional": amount,
                            "order_id": order.get("id"),
                            "realized_pnl_cents": realized_pnl_cents,
                        }
                    )
                    _shadow_ledger_realized(ticker, realized_pnl_cents, order.get("id"))
                else:
                    order = await submit_order(client, ticker, amount, side="buy")
                    logger.info(
                        "REBALANCE BUY %s: +$%.2f order %s", ticker, amount, order.get("id", "?")
                    )
                    log_trade(
                        {
                            "timestamp": datetime.now(UTC).isoformat(),
                            "action": "rebalance_buy",
                            "symbol": ticker,
                            "notional": amount,
                            "order_id": order.get("id"),
                        }
                    )
            except Exception as e:
                logger.error("REBALANCE %s failed: %s", ticker, e)
            await asyncio.sleep(0.3)

        # Wait for orders to fill, then snapshot state
        logger.info("Waiting 5s for orders to fill...")
        await asyncio.sleep(5.0)

        # Refresh account and positions after trades
        account = await get_account(client)
        positions = await get_positions(client)
        orders = await get_orders(client)

        # Build and save state for dashboard
        start_time = existing_state.get("start_time", datetime.now(UTC).isoformat())
        initial_equity = existing_state.get("initial_equity_cents", 2_500_000)
        state = build_state(account, positions, orders, initial_equity, start_time)
        save_state(state)

        logger.info(
            "Rebalance complete. Portfolio: $%.2f (%d positions)",
            float(account["portfolio_value"]),
            len(positions),
        )


# ---------------------------------------------------------------------------
# Snapshot-only mode (update dashboard state without rebalancing)
# ---------------------------------------------------------------------------


async def snapshot_only() -> None:
    """Just read Alpaca state and write paper_equities_state.json.

    Useful for daily dashboard updates without triggering a rebalance.
    """
    existing_state = load_state()
    async with httpx.AsyncClient(timeout=30.0) as client:
        account = await get_account(client)
        positions = await get_positions(client)
        orders = await get_orders(client)
        state = build_state(
            account,
            positions,
            orders,
            initial_equity_cents=existing_state.get("initial_equity_cents", 2_500_000),
            start_time=existing_state.get("start_time", datetime.now(UTC).isoformat()),
        )
        save_state(state)
        logger.info(
            "Snapshot: portfolio=$%.2f, %d positions",
            float(account["portfolio_value"]),
            len(positions),
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Equities paper trading via Alpaca")
    parser.add_argument("--model", default="models/equities_v7", help="Model directory")
    parser.add_argument("--top", type=int, default=20, help="Number of stocks")
    parser.add_argument("--dry-run", action="store_true", help="Show trades without executing")
    parser.add_argument(
        "--force", action="store_true", help="Force rebalance (ignore schedule/hours)"
    )
    parser.add_argument(
        "--snapshot", action="store_true", help="Only update dashboard state, no rebalancing"
    )
    args = parser.parse_args()

    for var in ("ALPACA_API_KEY", "ALPACA_API_SECRET"):
        if not os.environ.get(var):
            print(f"{var} not set")
            sys.exit(1)

    if args.snapshot:
        asyncio.run(snapshot_only())
    else:
        asyncio.run(
            rebalance(
                model_dir=args.model,
                top_n=args.top,
                dry_run=args.dry_run,
                force=args.force,
            )
        )


if __name__ == "__main__":
    main()
