"""Historical simulation of the Track B SPY/SPX put-write strategy.

Answers the operator's single most important question before funding a
Roth IRA: *"would this strategy have actually made money over the last
5 years, using the same gates that the live orchestrator uses?"*

Data contract
-------------
The simulation is data-oriented so the caller can inject any history:

- ``prices``: DataFrame with ``date`` + ``close`` + ``iv_30d``. Daily bars.
- ``vix``: DataFrame with ``date`` + ``close`` (VIX level).
- ``vvix``: optional DataFrame with ``date`` + ``close`` (if missing,
  vvix_trend_up_days always 0 — more permissive).

Gates (mirror the live orchestrator + OCaml pure planner)
---------------------------------------------------------
- Entry on Mondays only.
- VIX < ``vix_max`` (default 30).
- VVIX not rising 3 consecutive days (if VVIX data present).
- Realized drawdown < ``max_drawdown_pct`` (12%).

Selection
---------
- Expiry = third Friday of next month (matches OCaml).
- Strike: 10-delta put. Solved from Black-Scholes:
  put_delta = Φ(d1) − 1 = -0.10  ⟹  d1 = Φ⁻¹(0.90) ≈ 1.2816.
  K = S · exp((r + σ²/2)·T − d1·σ·√T).
- Premium at entry: Black-Scholes put price with σ = current VIX / 100
  (or ``iv_30d`` from the prices frame if present).

Settlement
----------
- At expiry:
  * if ``close_at_expiry >= strike``: put expires worthless, keep full
    premium (a win).
  * if ``close_at_expiry < strike``: assignment. Loss per contract =
    (strike − close_at_expiry) × 100 − premium.
- Mark-to-market between entry and expiry not simulated — the strategy
  holds to expiry. Realistic for a disciplined weekly put-write.

Caveats
-------
- We DO NOT simulate the tail-hedge 1×2 spread. It's a cost drag in
  quiet regimes (negligible) and a lifesaver in crashes (material).
  Results here are therefore the *un-hedged* baseline — actual live
  Sharpe is likely modestly better AND has a lower left tail.
- Commissions: $0.65/contract Fidelity, subtracted round-trip.
- Bid-ask slippage: 1.5% mid spread subtracted on entry.
- Capacity: always fits 1 contract per $60k SPY notional; caller sizes
  by bankroll.

Public surface
--------------
- ``simulate(prices, vix, vvix=None, *, config) -> BacktestResult``
- ``BacktestResult`` exposes per-trade rows + aggregate metrics.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class BacktestConfig:
    """Mirrors PutWriteConfig fields relevant to simulation.

    ``dd_reset_days`` controls how the drawdown kill behaves across a
    long history. The live orchestrator has the operator reset manually;
    in a backtest we approximate with a rolling window. Default 90d —
    meaning the DD kill triggers on drawdown within the last 90 days,
    not cumulative. Set to 0 to disable entirely (pure strategy view).

    ``monthly_dca_usd`` mirrors the operator's actual life: ongoing DCA
    contributions top up the sleeve after losses. Default 0 (pure
    strategy); set to, e.g., 1000 to model "$1k/mo of the $4k DCA
    flows into the Roth sleeve".
    """

    target_delta: float = 0.10
    dte_target_days: int = 30
    vix_max: float = 30.0
    vvix_trend_max_up_days: int = 3
    vix_tail_hedge_max: float = 18.0
    max_drawdown_pct: float = 0.12
    dd_reset_days: int = 90
    bankroll_usd: float = 100_000.0
    max_bankroll_pct: float = 0.70
    risk_free_rate: float = 0.04  # approx 3-mo T-bill avg 2020-2025
    contract_multiplier: int = 100
    commission_per_contract: float = 0.65
    slippage_pct: float = 0.015  # 1.5% mid-spread on option entry
    monthly_dca_usd: float = 0.0


@dataclass
class Trade:
    """One Monday put-write entry + its expiration outcome."""

    entry_date: date
    expiry_date: date
    spot_at_entry: float
    iv_at_entry: float
    strike: float
    dte: int
    n_contracts: int
    premium_received: float  # total $ received (net of slippage + commissions)
    spot_at_expiry: float
    realized_pnl: float  # total $ realized
    assigned: bool


@dataclass
class BacktestResult:
    """Aggregate metrics + per-trade series.

    ``dropped_unsettled`` counts tail entries the data could not settle —
    dropped from ``trades`` (nothing honest to contribute to a realized-step
    series) but never silently (a sweep comparing DTE configs would otherwise
    read DTE-dependent truncation as strategy difference).
    """

    trades: list[Trade] = field(default_factory=list)
    dropped_unsettled: int = 0

    @property
    def n_trades(self) -> int:
        return len(self.trades)

    @property
    def n_wins(self) -> int:
        return sum(1 for t in self.trades if t.realized_pnl > 0)

    @property
    def hit_rate(self) -> float:
        return self.n_wins / max(1, self.n_trades)

    @property
    def total_pnl(self) -> float:
        return sum(t.realized_pnl for t in self.trades)

    @property
    def total_premium(self) -> float:
        return sum(t.premium_received for t in self.trades)

    @property
    def assignment_rate(self) -> float:
        return sum(1 for t in self.trades if t.assigned) / max(1, self.n_trades)

    @property
    def annualized_return(self) -> float:
        """Assumes bankroll was the denominator and years = trades / ~50/yr."""
        if self.n_trades == 0:
            return 0.0
        years = self.n_trades / 52.0
        if years <= 0:
            return 0.0
        first_bank = self.trades[0].premium_received  # noqa: F841 (reserved)
        # Simpler: total_pnl / avg-bankroll / years. Caller provided bankroll.
        bankroll = 100_000.0  # referenced; total_pnl uses absolute $
        return (self.total_pnl / bankroll) / years

    def weekly_pnl_series(self) -> pd.Series:
        """Time-indexed realized-PnL series keyed by expiry date."""
        if not self.trades:
            return pd.Series(dtype=float)
        return pd.Series(
            [t.realized_pnl for t in self.trades],
            index=pd.DatetimeIndex([t.expiry_date for t in self.trades]),
        )

    def annualized_sharpe(self, bankroll_usd: float = 100_000.0) -> float:
        """Sharpe = mean(weekly return) / std(weekly return) × √52."""
        if self.n_trades < 2:
            return 0.0
        wr = np.array([t.realized_pnl for t in self.trades]) / bankroll_usd
        if wr.std(ddof=1) == 0:
            return 0.0
        return float(wr.mean() / wr.std(ddof=1) * math.sqrt(52.0))

    def max_drawdown_pct(self, bankroll_usd: float = 100_000.0) -> float:
        """Max peak-to-trough drawdown on cumulative P&L."""
        if self.n_trades == 0:
            return 0.0
        cum = np.cumsum([t.realized_pnl for t in self.trades]) + bankroll_usd
        running_max = np.maximum.accumulate(cum)
        dd = (running_max - cum) / running_max
        return float(dd.max())

    def summary(self, bankroll_usd: float = 100_000.0) -> dict[str, float]:
        return {
            "n_trades": float(self.n_trades),
            "hit_rate": self.hit_rate,
            "assignment_rate": self.assignment_rate,
            "total_pnl_usd": self.total_pnl,
            "total_premium_usd": self.total_premium,
            "sharpe_annualized": self.annualized_sharpe(bankroll_usd),
            "max_drawdown_pct": self.max_drawdown_pct(bankroll_usd),
            "avg_pnl_per_trade": self.total_pnl / max(1, self.n_trades),
        }


# ── Black-Scholes + strike solver ───────────────────────────────────


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Approximate Φ⁻¹ via Beasley-Springer-Moro. Good to 1e-7."""
    if p <= 0.0 or p >= 1.0:
        raise ValueError("p must be in (0, 1)")
    a = [
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    ]
    b = [
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    ]
    c = [
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    ]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00, 3.754408661907416e00]
    p_low, p_high = 0.02425, 1 - 0.02425
    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1
        )
    if p <= p_high:
        q = p - 0.5
        r = q * q
        return (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5])
            * q
            / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)
        )
    q = math.sqrt(-2.0 * math.log(1 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
        (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1
    )


def bs_put_price(S: float, K: float, T: float, r: float, sigma: float) -> float:
    """Black-Scholes European put price."""
    if T <= 0 or sigma <= 0:
        return max(0.0, K - S)
    sqrt_t = math.sqrt(T)
    d1 = (math.log(S / K) + (r + sigma * sigma / 2.0) * T) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    return K * math.exp(-r * T) * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def strike_for_target_put_delta(
    S: float, T: float, r: float, sigma: float, target_abs_delta: float
) -> float:
    """Solve for K such that put_delta = -target_abs_delta.

    put_delta = Φ(d1) − 1.  Set d1 = Φ⁻¹(1 − target_abs_delta).
    Then K = S · exp((r + σ²/2)·T − d1·σ·√T).
    """
    if T <= 0 or sigma <= 0:
        return S
    d1 = _norm_ppf(1.0 - target_abs_delta)
    return S * math.exp((r + sigma * sigma / 2.0) * T - d1 * sigma * math.sqrt(T))


# ── Calendar helpers ────────────────────────────────────────────────


def third_friday_next_month(d: date) -> date:
    """Third Friday of the month AFTER ``d``."""
    year, month = d.year, d.month
    nm_year, nm_month = (year, month + 1) if month < 12 else (year + 1, 1)
    first = date(nm_year, nm_month, 1)
    offset = (4 - first.weekday()) % 7  # Friday = 4
    return first + timedelta(days=offset + 14)


def _is_monday(d: date) -> bool:
    return d.weekday() == 0


# ── Simulation ──────────────────────────────────────────────────────


# The bound the old engine's settlement scan enforced, kept as a REFUSAL:
# a settlement price more than this many days after nominal expiry is a
# data-integrity failure, never a quiet stale mark.
_MAX_SETTLEMENT_GAP_DAYS = 10


def simulate(
    prices: pd.DataFrame,
    vix: pd.DataFrame,
    vvix: pd.DataFrame | None = None,
    *,
    config: BacktestConfig | None = None,
) -> BacktestResult:
    """Run the put-write simulation over the provided history.

    ``prices`` must contain at minimum ``date`` + ``close``. If
    ``iv_30d`` is present it overrides VIX as the IV input (more
    accurate). ``vix`` is required (used for gate + fallback IV).
    ``vvix`` is optional; absent → vvix_trend is always 0 (permissive).
    """
    cfg = config or BacktestConfig()

    prices = prices.copy()
    prices["date"] = pd.to_datetime(prices["date"]).dt.tz_localize(None)
    prices = prices.sort_values("date").reset_index(drop=True)
    iv_by_date = (
        dict(zip(prices["date"].dt.date, prices["iv_30d"])) if "iv_30d" in prices.columns else {}
    )

    vix = vix.copy()
    vix["date"] = pd.to_datetime(vix["date"]).dt.tz_localize(None)
    vix = vix.sort_values("date").reset_index(drop=True)
    vix_by_date = dict(zip(vix["date"].dt.date, vix["close"]))

    vvix_up_streak_by_date: dict[date, int] = {}
    if vvix is not None and not vvix.empty:
        vvix = vvix.copy()
        vvix["date"] = pd.to_datetime(vvix["date"]).dt.tz_localize(None)
        vvix = vvix.sort_values("date").reset_index(drop=True)
        run = 0
        prev = None
        for _, row in vvix.iterrows():
            d = row["date"].date()
            c = float(row["close"])
            if prev is not None and c > prev:
                run += 1
            else:
                run = 0
            vvix_up_streak_by_date[d] = run
            prev = c

    trades: list[Trade] = []
    running_pnl = 0.0
    bankroll = cfg.bankroll_usd
    # Track the rolling-window high-water mark for the DD kill: realized
    # cumulative-PnL peak within the last ``dd_reset_days``. When the
    # operator would reset manually, the window rolls forward.
    recent_pnl_events: list[tuple[date, float]] = []  # (settle_date, pnl)
    # DCA accrual: add monthly_dca_usd to bankroll at the start of each
    # new calendar month.
    dca_last_month: int | None = None

    # EVENT-DRIVEN: trades OPEN at entry (reserving collateral) and REALIZE at
    # expiry. The engine's first version computed a trade's expiry P&L inside
    # the entry iteration and credited it to the bankroll immediately, sized
    # every Monday against the full bankroll with no memory of open trades'
    # collateral, and stamped the DD window with future-dated losses at entry
    # (panel audit, 2026-08-19, confirmed against source — three distinct ways
    # for knowledge of the future to change a present decision). Every row the
    # benchmark series published rode a capital path that could not have
    # existed. Open state:
    open_trades: list[dict] = []  # entry fields awaiting settlement
    reserved = 0.0  # collateral committed to open trades, in dollars

    # Iterate day-by-day through the prices history. Entry only on Mondays
    # that pass the regime gate; settlement on the first bar at/after expiry.
    for idx, row in prices.iterrows():
        d = row["date"].date()

        # --- settle FIRST: expiries at/before today become real ------------
        still_open: list[dict] = []
        for ot in open_trades:
            if d < ot["expiry"]:
                still_open.append(ot)
                continue
            if (d - ot["expiry"]).days > _MAX_SETTLEMENT_GAP_DAYS:
                # The old engine's 10-day scan bounded how stale a settlement
                # price could be; settling silently at ANY later bar would let
                # a vendor data hole mark an expired option weeks late inside
                # a frozen comparator (panel round 2). REFUSE loudly instead.
                raise ValueError(
                    f"settlement gap: no bar within {_MAX_SETTLEMENT_GAP_DAYS} days "
                    f"after expiry {ot['expiry']} (first bar {d}) — data integrity, "
                    "not a quiet stale mark"
                )
            spot_at_expiry = float(row["close"])  # first bar at/after expiry
            if spot_at_expiry != spot_at_expiry:  # NaN
                raise ValueError(f"settlement price is NaN on {d} for expiry {ot['expiry']}")
            n = ot["n"]
            if spot_at_expiry >= ot["strike"]:
                realized = ot["premium_total"]
                assigned = False
            else:
                loss = (ot["strike"] - spot_at_expiry) * cfg.contract_multiplier * n
                realized = ot["premium_total"] - loss
                assigned = True
            trades.append(
                Trade(
                    entry_date=ot["entry"],
                    expiry_date=ot["expiry"],
                    spot_at_entry=ot["spot"],
                    iv_at_entry=ot["sigma"],
                    strike=ot["strike"],
                    dte=ot["dte"],
                    n_contracts=n,
                    premium_received=ot["premium_total"],
                    spot_at_expiry=spot_at_expiry,
                    realized_pnl=realized,
                    assigned=assigned,
                )
            )
            running_pnl += realized
            bankroll += realized  # NOW the money exists
            reserved -= ot["collateral"]
            # Dated at the settlement BAR: the day the number became
            # knowable. Nominal-expiry dating let a weekend-gap loss enter the
            # DD window already aged and fall out early (panel round 2, 5/7).
            recent_pnl_events.append((d, realized))
        open_trades = still_open

        # Monthly DCA top-up.
        if cfg.monthly_dca_usd > 0 and dca_last_month != d.month:
            if dca_last_month is not None:  # skip the first bar
                bankroll += cfg.monthly_dca_usd
            dca_last_month = d.month
        if not _is_monday(d):
            continue
        vix_level = vix_by_date.get(d)
        if vix_level is None or vix_level != vix_level:  # NaN
            continue
        if vix_level > cfg.vix_max:
            continue
        vvix_streak = vvix_up_streak_by_date.get(d, 0)
        if vvix_streak >= cfg.vvix_trend_max_up_days:
            continue
        # Rolling-window DD kill: compute DD over recent_pnl_events
        # trimmed to the last dd_reset_days. The live orchestrator has a
        # manual reset; backtest uses an automatic rolling window.
        if cfg.dd_reset_days > 0:
            cutoff = d - timedelta(days=cfg.dd_reset_days)
            recent_pnl_events[:] = [(dt, p) for dt, p in recent_pnl_events if dt >= cutoff]
            if recent_pnl_events:
                cum = 0.0
                peak = 0.0
                worst_dd = 0.0
                for _, p in recent_pnl_events:
                    cum += p
                    peak = max(peak, cum)
                    dd = (peak - cum) / cfg.bankroll_usd
                    worst_dd = max(worst_dd, dd)
                if worst_dd > cfg.max_drawdown_pct:
                    continue
        spot = float(row["close"])
        # Coerce IV → float; the dict may carry NaN sentinels and Nones.
        iv_raw = iv_by_date.get(d)
        sigma: float = (
            float(iv_raw)
            if iv_raw is not None and iv_raw == iv_raw  # NaN check
            else float(vix_level) / 100.0
        )
        expiry = third_friday_next_month(d)
        dte = (expiry - d).days
        T = dte / 365.0

        strike = strike_for_target_put_delta(spot, T, cfg.risk_free_rate, sigma, cfg.target_delta)
        premium_mid = bs_put_price(spot, strike, T, cfg.risk_free_rate, sigma)
        # Apply slippage + commissions at entry.
        premium_net = premium_mid * (1.0 - cfg.slippage_pct) - (
            cfg.commission_per_contract / cfg.contract_multiplier
        )
        if premium_net <= 0:
            continue
        # Size from HEADROOM: max_bankroll_pct is the AGGREGATE cap on
        # committed collateral, and open trades' collateral is already spoken
        # for. The bankroll here contains only settled P&L — a trade opened
        # last Monday has contributed nothing yet, because its P&L does not
        # exist yet.
        headroom = bankroll * cfg.max_bankroll_pct - reserved
        per_contract = strike * cfg.contract_multiplier
        n = max(0, int(headroom // per_contract))
        if n <= 0:
            continue

        premium_total = premium_net * cfg.contract_multiplier * n
        # FULL-strike reservation (CBOE PUT convention), premium NOT netted —
        # deliberately COUPLED with premium-at-settlement crediting above: the
        # premium is implicitly in escrow. Crediting premium at entry without
        # re-deciding this reservation (or vice versa) frees the same dollars
        # twice / locks them twice. Change both or neither (panel round 2).
        collateral = per_contract * n
        reserved += collateral
        open_trades.append(
            {
                "entry": d,
                "expiry": expiry,
                "spot": spot,
                "sigma": sigma,
                "strike": strike,
                "dte": dte,
                "n": n,
                "premium_total": premium_total,
                "collateral": collateral,
            }
        )

    # Trades still open when the data ends are DROPPED from `trades` — the
    # realized-step series can only step on settlements — but COUNTED, because
    # silent truncation reads as coverage. With this product's monotone expiry
    # rule (third Friday next month) the doomed entries are a strict SUFFIX,
    # so the settled set matches the first engine's `break` semantics exactly;
    # that equivalence is a property of THIS expiry rule, not of the engine.
    if reserved < -1e-6:
        raise RuntimeError(f"collateral accounting went negative ({reserved}) — double release")
    return BacktestResult(trades=trades, dropped_unsettled=len(open_trades))


def load_yfinance_data(
    start: str = "2020-01-01",
    end: str | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Fetch SPY + ^VIX from yfinance. Returns (prices, vix) DataFrames.

    Caller handles the (tiny) chance yfinance is rate-limited; retry once
    after a short pause. If yfinance is unreachable, raises — the backtest
    is meaningless without this data.
    """
    import yfinance as yf

    spy = yf.download("SPY", start=start, end=end, progress=False, auto_adjust=False)
    vix = yf.download("^VIX", start=start, end=end, progress=False, auto_adjust=False)

    def _flatten(df: pd.DataFrame) -> pd.DataFrame:
        if df.empty:
            raise RuntimeError("yfinance returned empty — retry or check ticker")
        # yfinance returns MultiIndex columns sometimes (when > 1 ticker).
        if isinstance(df.columns, pd.MultiIndex):
            df = df.droplevel(1, axis=1)
        out = pd.DataFrame(
            {
                "date": df.index,
                "close": df["Close"],
            }
        ).reset_index(drop=True)
        return out

    return _flatten(spy), _flatten(vix)
