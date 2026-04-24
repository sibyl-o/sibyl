"""FundingHarvest orchestrator — Track A wiring (Slack-rec based).

Flow on each cycle (8h, aligned with funding settlement):

  1. Fetch Bybit linear-perp tickers for each eligible symbol:
     mark price, funding rate, next funding time.
  2. Fetch Kraken spot snapshot for the same assets (for basis check
     and spot-qty reference).
  3. Load any OPEN funding positions from disk state.
  4. Call the pure planner ``plan_funding_orders``.
  5. For each OPEN / CLOSE decision → emit a ``TradeRecommendation``
     to the Slack pipeline. Operator approves with ``sibyl rec approve``.
  6. HOLD decisions are not posted (noise).

**No broker calls happen directly.** The orchestrator NEVER places
orders. It only emits recommendations. The operator reviews in Slack
and approves; the approval CLI routes to the actual broker clients
(Kraken spot + Bybit perp) — wiring that routing is a follow-up
session. Paper-only until validated.

State persistence: ``data/funding_harvest_state.json`` holds the open
position set keyed by symbol. Updated only after an OPEN recommendation
is APPROVED and FILLED (via ``sibyl rec approve``).

Usage (systemd timer):

  ExecStart=/home/sibyl/sibyl/.venv/bin/sibyl funding-harvest run-once
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.trading.funding_harvest import (
    FundingAction,
    FundingHarvestConfig,
    FundingOpportunity,
    FundingOrder,
    FundingPosition,
    plan_funding_orders,
)

logger = logging.getLogger(__name__)

STATE_PATH = Path("data/funding_harvest_state.json")


# ── State persistence ────────────────────────────────────────────────

def _load_positions(path: Path = STATE_PATH) -> dict[str, FundingPosition]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
        return {
            symbol: FundingPosition(**p)
            for symbol, p in data.get("positions", {}).items()
        }
    except (json.JSONDecodeError, TypeError) as exc:
        logger.warning("funding state parse failed: %s", exc)
        return {}


def _save_positions(positions: dict[str, FundingPosition], path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "positions": {symbol: asdict(p) for symbol, p in positions.items()},
    }
    path.write_text(json.dumps(data, indent=2))


# ── Data-gathering shim ──────────────────────────────────────────────

async def _fetch_opportunities(
    config: FundingHarvestConfig,
    *,
    bybit_client: Any = None,
    kraken_spot_prices: dict[str, float] | None = None,
) -> list[FundingOpportunity]:
    """Assemble per-symbol opportunity snapshots.

    Args:
        config: which symbols are eligible.
        bybit_client: injectable for tests; defaults to None → one is
            constructed from env.
        kraken_spot_prices: {symbol: spot_price}. If None, the Kraken
            pair is mapped per-symbol and fetched. For MVP, callers
            pass explicit prices (we'd wire KrakenClient here later).
    """
    if bybit_client is None:
        # Lazy import to avoid circular dep at module load.
        from sibyl.exchanges.bybit.client import BybitClient

        bybit_client = BybitClient()

    out: list[FundingOpportunity] = []
    for symbol in config.eligible_symbols:
        try:
            ticker = await bybit_client.get_ticker(symbol)
        except Exception as exc:  # noqa: BLE001 — one bad symbol ≠ kill cycle
            logger.warning("bybit ticker %s failed: %s", symbol, exc)
            continue
        spot = (
            kraken_spot_prices.get(symbol, ticker.index_price)
            if kraken_spot_prices
            else ticker.index_price or ticker.mark_price
        )
        if spot <= 0:
            logger.warning("no spot for %s", symbol)
            continue
        basis_pct = (ticker.mark_price - spot) / spot if spot else 0.0
        out.append(FundingOpportunity(
            symbol=symbol,
            funding_rate_8h=ticker.funding_rate,
            spot_price=spot,
            perp_mark_price=ticker.mark_price,
            basis_pct=basis_pct,
        ))
    return out


# ── Rec emission ─────────────────────────────────────────────────────

def _order_to_recommendation(
    order: FundingOrder,
    opp: FundingOpportunity | None,
) -> Any:
    """Convert a FundingOrder into a TradeRecommendation for the Slack pipeline."""
    from sibyl.monitoring.recommendations import TradeRecommendation

    # Compose a single-rec flavor: both legs described in `reason`
    # so the operator sees a whole pair before approving.
    side_map = {
        FundingAction.OPEN: "OPEN_PAIR",
        FundingAction.CLOSE: "CLOSE_PAIR",
    }
    readable_side = side_map.get(order.action, order.action.value.upper())
    qty = order.spot_qty or order.perp_qty
    est_price = opp.spot_price if opp else 0.0
    apy = opp.apy_equivalent if opp else 0.0

    reason_bits = [order.reason]
    if opp is not None and order.action == FundingAction.OPEN:
        reason_bits.append(
            f"funding_rate_8h={opp.funding_rate_8h:+.5f} "
            f"(~{apy*100:.1f}% APY); basis={opp.basis_pct*100:+.2f}%"
        )
    if order.spot_side and order.perp_side:
        reason_bits.append(
            f"legs: {order.spot_side} {qty:g} spot (Kraken) + "
            f"{order.perp_side} {qty:g} perp (Bybit)"
        )

    confidence = (
        min(0.95, max(0.30, (opp.funding_rate_8h / 0.0003) * 0.75))
        if opp and opp.funding_rate_8h > 0
        else 0.50
    )

    kill = [
        "consecutive_negative_funding_3x",
        "basis_dislocation>2%",
        "drawdown_per_leg>3%",
    ]

    return TradeRecommendation.create(
        strategy="funding_harvest",
        ticker=order.symbol,
        side=readable_side,
        qty=qty,
        est_price=est_price,
        reason=" | ".join(reason_bits),
        confidence=confidence,
        risk_cents=int(qty * est_price * 100 * 0.05),  # 5% notional risk cap
        kill_switches=kill,
    )


# ── Top-level entry ──────────────────────────────────────────────────

async def run_once(
    *,
    config: FundingHarvestConfig | None = None,
    account_equity_usd: float = 100_000.0,
    bybit_client: Any = None,
    kraken_spot_prices: dict[str, float] | None = None,
    queue: Any = None,
    webhook_url: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """One orchestrator cycle. Returns a report for the CLI + test harness.

    Cycle:
      1. Load current positions from disk state.
      2. Fetch opportunities (Bybit + Kraken snapshot).
      3. Plan orders.
      4. For OPEN/CLOSE: publish TradeRecommendation to Slack pipeline.
      5. Persist unchanged state (OPEN/CLOSE fills update state only
         after approve → fill, via a separate path).
    """
    from sibyl.monitoring.recommendations import (
        RecommendationQueue,
        publish_recommendation,
    )

    from sibyl.monitoring.strategy_kill_switch import is_halted

    cfg = config or FundingHarvestConfig()
    if is_halted("funding_harvest"):
        logger.warning("funding_harvest halted by kill-switch; skipping cycle")
        return {
            "opportunities_evaluated": 0,
            "orders_planned": 0,
            "recommendations_emitted": 0,
            "recommendation_ids": [],
            "actions": [],
            "halted": True,
        }
    positions = _load_positions()
    opps = await _fetch_opportunities(
        cfg,
        bybit_client=bybit_client,
        kraken_spot_prices=kraken_spot_prices,
    )
    # Regime-conditional sleeve sizing: scale effective equity by the
    # shared multiplier. At BTC/ETH/SOL perp level the funding rate
    # spikes in high-vol regimes for a reason (retail long-leverage
    # getting squeezed) — same tail-risk concern as SPX vol selling.
    from sibyl.trading.regime_sizing import size_multiplier

    # Best VIX proxy we have on the crypto side is BTC 30d HV; absent
    # that feed, reuse equity VIX from the DXBridge regime IPC.
    try:
        from sibyl.ipc.bridge import DXBridge

        reg = DXBridge().read_regime()
        vix = 18.0 if reg is None else float(reg.realized_vol_24h or 18.0) * 100.0
    except Exception:
        vix = 18.0
    regime_mult = size_multiplier(vix)
    effective_equity = account_equity_usd * regime_mult
    if effective_equity <= 0:
        logger.info("funding_harvest: regime stand-down (vix=%.1f)", vix)
        return {
            "opportunities_evaluated": len(opps),
            "orders_planned": 0,
            "recommendations_emitted": 0,
            "recommendation_ids": [],
            "actions": [],
            "regime_stand_down": True,
            "vix": vix,
        }
    orders = plan_funding_orders(
        opps,
        positions,
        cfg,
        account_equity_usd=effective_equity,
    )

    q = queue or RecommendationQueue()
    emitted: list[str] = []
    opps_by_symbol = {o.symbol: o for o in opps}

    for order in orders:
        if order.action not in (FundingAction.OPEN, FundingAction.CLOSE):
            continue
        if dry_run:
            logger.info(
                "[dry-run] would emit rec: %s %s", order.action.value, order.symbol
            )
            continue
        rec = _order_to_recommendation(order, opps_by_symbol.get(order.symbol))
        publish_recommendation(rec, queue=q, webhook_url=webhook_url)
        emitted.append(rec.request_id)

    return {
        "opportunities_evaluated": len(opps),
        "orders_planned": len(orders),
        "recommendations_emitted": len(emitted),
        "recommendation_ids": emitted,
        "actions": [o.action.value for o in orders],
    }


def run_once_sync(**kwargs: Any) -> dict[str, Any]:
    """Synchronous wrapper for Typer CLI entry."""
    return asyncio.run(run_once(**kwargs))
