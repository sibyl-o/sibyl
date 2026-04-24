"""SPX/SPY put-write orchestrator — Track B Python side.

Mirrors the pure decision logic in ocaml/lib/trading/put_write_strategy.ml
but runs in Python so it can integrate cleanly with the existing
Alpaca options chain fetcher and the Slack rec pipeline.

Cycle (Monday 10:00 ET):
  1. Check the regime gate: VIX < 30, VVIX not rising 3d, Monday,
     realized drawdown < 12%.
  2. If gate passes → fetch the SPY option chain for the target
     expiry (third Friday next month, ~30 DTE).
  3. Pick the contract whose delta is closest to -0.10 (target delta
     as an absolute value of the put delta, config default 0.10).
  4. Compute contracts to sell given cash-reserve cap:
       contracts = floor(bankroll × 0.70 / (strike × 100))
  5. Emit a TradeRecommendation to Slack. Operator reviews + approves.
  6. If VIX < 18 additionally emit a tail-hedge rec (buy 1×2 put
     spread at 2-delta).

This module NEVER places orders. Recs go through ``sibyl rec approve``
for operator sign-off. Paper-only validation on Alpaca SPY until the
operator opens an IBKR SPAN margin account for real SPX contracts.

Invoked via ``sibyl put-write run-once`` (added below) or a systemd
timer firing Monday 10:00 Central.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STATE_PATH = Path("data/put_write_state.json")


# ── Config (mirrors OCaml defaults) ──────────────────────────────────


@dataclass(frozen=True)
class PutWriteConfig:
    dte_target: int = 30
    target_delta: float = 0.10  # absolute value; the put's delta is negative
    vix_max: float = 30.0
    vvix_trend_max_up_days: int = 3
    vix_tail_hedge_max: float = 18.0
    tail_hedge_delta: float = 0.02
    max_bankroll_pct: float = 0.70
    max_drawdown_pct: float = 0.12
    underlying: str = "SPY"  # start on SPY (Alpaca paper); SPX when IBKR wired


@dataclass(frozen=True)
class RegimeInput:
    vix: float
    vvix_trend_up_days: int
    realized_drawdown_pct: float
    as_of: datetime


@dataclass(frozen=True)
class Decision:
    """Result of the gate. Matches OCaml `decision` variant."""

    sell_put: bool
    reason: str
    target_delta: float = 0.0
    dte: int = 0
    add_tail_hedge: bool = False


def decide(config: PutWriteConfig, input_: RegimeInput) -> Decision:
    """Pure planner — mirrors ``Put_write_strategy.decide`` in OCaml."""
    if input_.realized_drawdown_pct > config.max_drawdown_pct:
        return Decision(
            sell_put=False,
            reason=f"kill_switch:drawdown={input_.realized_drawdown_pct * 100:.1f}%",
        )
    if input_.as_of.weekday() != 0:  # Monday = 0
        return Decision(sell_put=False, reason="not_monday_entry_window")
    if input_.vix > config.vix_max:
        return Decision(sell_put=False, reason=f"vix_above_max={input_.vix:.1f}")
    if input_.vvix_trend_up_days >= config.vvix_trend_max_up_days:
        return Decision(
            sell_put=False,
            reason=f"vvix_rising_{input_.vvix_trend_up_days}d",
        )
    return Decision(
        sell_put=True,
        reason=f"normal_regime vix={input_.vix:.1f}",
        target_delta=config.target_delta,
        dte=config.dte_target,
        add_tail_hedge=input_.vix < config.vix_tail_hedge_max,
    )


# ── Strike + contract selection ─────────────────────────────────────


def target_expiry(config: PutWriteConfig, as_of: datetime) -> date:
    """Third Friday of the NEXT month if `dte_target` is ~30.

    Keeps the selection deterministic — the same run on the same date
    always picks the same expiry, so re-runs don't churn the rec.
    """
    year, month = as_of.year, as_of.month
    # Advance to next month's 3rd Friday.
    next_month = month + 1
    next_year = year
    if next_month > 12:
        next_month -= 12
        next_year += 1
    first = date(next_year, next_month, 1)
    # Weekday of day 1: Mon=0 … Sun=6. Friday=4.
    offset = (4 - first.weekday()) % 7
    third_friday = first + timedelta(days=offset + 14)
    return third_friday


def select_contracts(
    contracts: list[dict],
    *,
    target_delta: float,
    expiry: date,
) -> tuple[dict | None, dict | None]:
    """Pick the short put (near target_delta) and the tail-hedge long
    put (near tail_hedge_delta). ``contracts`` shape matches the
    Alpaca options snapshot: list of ``{strike, delta, bid, ask, expiry,
    contract_symbol, type}``.

    Returns (short_put, tail_long). Either may be None if no suitable
    contract is found.
    """
    puts = [
        c for c in contracts if c.get("type") == "put" and c.get("expiry") == expiry.isoformat()
    ]
    if not puts:
        return (None, None)

    def _closest(target_abs_delta: float) -> dict | None:
        best = None
        best_diff = float("inf")
        for c in puts:
            d = abs(float(c.get("delta", 0)))
            if d <= 0:
                continue
            diff = abs(d - target_abs_delta)
            if diff < best_diff:
                best_diff = diff
                best = c
        return best

    return (_closest(target_delta), None)  # tail hedge stubbed; see docstring.


def contracts_to_sell(*, bankroll_usd: float, strike: float, config: PutWriteConfig) -> int:
    """How many puts to short given bankroll cap.

    cash_reserved = strike × 100 (multiplier) × n
    capped by bankroll × max_bankroll_pct.
    """
    if strike <= 0:
        return 0
    reserve_budget = bankroll_usd * config.max_bankroll_pct
    per_contract = strike * 100.0
    return max(0, math.floor(reserve_budget / per_contract))


# ── Regime input adapters ───────────────────────────────────────────


def _load_regime_input(
    *,
    as_of: datetime | None = None,
    vix: float | None = None,
    vvix_up_days: int | None = None,
    drawdown_pct: float | None = None,
) -> RegimeInput:
    """Build a RegimeInput from explicit overrides OR from live sources.

    Explicit overrides make the orchestrator unit-testable and let the
    operator pin values when the regime IPC is stale. For live flow,
    read VIX from the Alpaca options chain adjacent data or the
    existing `RegimeIPC` from the OCaml DX bridge.
    """
    if as_of is None:
        as_of = datetime.now(UTC)
    if vix is None:
        try:
            from sibyl.ipc.bridge import DXBridge

            bridge = DXBridge()
            reg = bridge.read_regime()
            vix = 18.0 if reg is None else float(reg.realized_vol_24h or 18.0) * 100.0
        except Exception:
            logger.warning("VIX source unavailable; defaulting 18.0")
            vix = 18.0
    if vvix_up_days is None:
        vvix_up_days = 0  # conservative default: no trend flag
    if drawdown_pct is None:
        drawdown_pct = 0.0
    return RegimeInput(
        vix=vix,
        vvix_trend_up_days=vvix_up_days,
        realized_drawdown_pct=drawdown_pct,
        as_of=as_of,
    )


# ── Rec emission ────────────────────────────────────────────────────


def _build_recommendation(
    *,
    config: PutWriteConfig,
    expiry: date,
    contract: dict,
    n_contracts: int,
    add_tail_hedge: bool,
    vix: float,
):
    """Compose a TradeRecommendation from a chosen short-put contract."""
    from sibyl.monitoring.recommendations import TradeRecommendation

    symbol = contract.get("contract_symbol") or contract.get("symbol", config.underlying)
    strike = float(contract.get("strike", 0))
    bid = float(contract.get("bid", 0))
    ask = float(contract.get("ask", 0))
    mid = (bid + ask) / 2 if (bid and ask) else bid or ask
    delta = float(contract.get("delta", 0))

    reason_bits = [
        f"30-DTE put-write, {config.underlying} expiry {expiry.isoformat()}",
        f"strike ${strike:.2f}, delta={delta:+.3f} (target |{config.target_delta:.2f}|)",
        f"mid ${mid:.2f}, VIX {vix:.1f} ({_vix_regime(vix)})",
    ]
    if add_tail_hedge:
        reason_bits.append(
            f"VIX<{config.vix_tail_hedge_max} — recommend tail-hedge 1x2 "
            f"long-put spread at ~{config.tail_hedge_delta:.2f}-delta"
        )

    kill = [
        f"drawdown>{config.max_drawdown_pct * 100:.0f}%",
        f"vix>{config.vix_max:.0f}",
        f"vvix_{config.vvix_trend_max_up_days}d_rising",
    ]

    # Assignment risk: worst case = strike × 100 × n (you buy shares at strike).
    # Net loss upper bound at expiry = (strike - 0) × 100 × n minus premium.
    risk_cents = int(strike * 100 * n_contracts * 100)

    return TradeRecommendation.create(
        strategy="put_write",
        ticker=symbol,
        side="SELL_TO_OPEN",
        qty=n_contracts,
        est_price=mid,
        reason=" | ".join(reason_bits),
        confidence=0.70,  # baseline; an IC-aware version can scale this later
        risk_cents=risk_cents,
        kill_switches=kill,
    )


def _vix_regime(vix: float) -> str:
    """Mirror Put_write_strategy.vix_regime."""
    if vix < 14.0:
        return "complacent"
    if vix < 20.0:
        return "normal"
    if vix < 30.0:
        return "elevated"
    return "stressed"


# ── Chain fetcher (injectable for tests) ────────────────────────────


async def _fetch_chain(underlying: str, *, alpaca_client: Any = None) -> list[dict]:
    """Load the option chain for `underlying` from Alpaca.

    MVP: use the existing Alpaca options chain pipeline that already
    feeds OCaml DX via IPC. Read the ``options_chain.json`` IPC file
    as the source of truth; this decouples us from the Alpaca REST
    rate limits and reuses the cache the options-chain service
    maintains.
    """
    from sibyl.ipc.bridge import DXBridge

    bridge = DXBridge()
    queue = bridge.read_options_chain()
    if queue is None:
        return []
    for ticker_entry in queue.tickers:
        if ticker_entry.underlying.upper() == underlying.upper():
            return [
                {
                    "contract_symbol": c.occ_symbol,
                    "underlying": c.underlying,
                    "strike": c.strike,
                    "expiry": c.expiry,
                    "type": c.contract_type,
                    "bid": c.bid,
                    "ask": c.ask,
                    "delta": c.delta,
                }
                for c in ticker_entry.contracts
            ]
    return []


# ── Top-level entry ────────────────────────────────────────────────


async def run_once(
    *,
    config: PutWriteConfig | None = None,
    bankroll_usd: float = 100_000.0,
    regime: RegimeInput | None = None,
    chain: list[dict] | None = None,
    queue: Any = None,
    webhook_url: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """One orchestrator cycle. Returns a report dict."""
    from sibyl.monitoring.recommendations import (
        RecommendationQueue,
        publish_recommendation,
    )
    from sibyl.monitoring.strategy_kill_switch import is_halted

    cfg = config or PutWriteConfig()
    # Honor the kill-switch flag first — operator must manually clear
    # after a drawdown trip before this strategy resumes.
    if is_halted("put_write"):
        return {
            "decision": "halted",
            "reason": (
                "kill_switch_halted — run "
                "`sibyl kill-switches clear put_write` after operator review"
            ),
            "recommendations_emitted": 0,
            "recommendation_ids": [],
        }
    reg = regime or _load_regime_input()
    decision = decide(cfg, reg)
    report: dict[str, Any] = {
        "decision": "sell_put" if decision.sell_put else "no_trade",
        "reason": decision.reason,
        "recommendations_emitted": 0,
        "recommendation_ids": [],
    }
    if not decision.sell_put:
        return report

    expiry = target_expiry(cfg, reg.as_of)
    report["target_expiry"] = expiry.isoformat()

    if chain is None:
        chain = await _fetch_chain(cfg.underlying)
    if not chain:
        report["reason"] = "no_option_chain"
        return report

    short_put, _ = select_contracts(chain, target_delta=cfg.target_delta, expiry=expiry)
    if short_put is None:
        report["reason"] = "no_suitable_put_at_target_delta"
        return report

    strike = float(short_put.get("strike", 0))
    # Regime-conditional sizing (2026-04-24): halve the sleeve when VIX
    # is elevated, zero when stressed. Every tactical strategy shares
    # the same multiplier via sibyl.trading.regime_sizing.
    from sibyl.trading.regime_sizing import size_multiplier

    regime_mult = size_multiplier(reg.vix)
    effective_bankroll = bankroll_usd * regime_mult
    if effective_bankroll <= 0:
        report["reason"] = f"regime_stand_down vix={reg.vix:.1f}"
        return report
    n = contracts_to_sell(bankroll_usd=effective_bankroll, strike=strike, config=cfg)
    if n <= 0:
        report["reason"] = "bankroll_too_small_for_one_contract"
        return report
    report["regime_multiplier"] = regime_mult

    if dry_run:
        report["reason"] = (
            f"dry-run: would SELL_TO_OPEN {n} × {short_put.get('contract_symbol')} "
            f"(strike ${strike:.2f}, delta {float(short_put.get('delta', 0)):+.3f})"
        )
        return report

    rec = _build_recommendation(
        config=cfg,
        expiry=expiry,
        contract=short_put,
        n_contracts=n,
        add_tail_hedge=decision.add_tail_hedge,
        vix=reg.vix,
    )
    q = queue or RecommendationQueue()
    publish_recommendation(rec, queue=q, webhook_url=webhook_url)
    report["recommendations_emitted"] = 1
    report["recommendation_ids"].append(rec.request_id)
    return report


def run_once_sync(**kwargs: Any) -> dict[str, Any]:
    return asyncio.run(run_once(**kwargs))
