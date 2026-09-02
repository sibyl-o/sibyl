"""Short put vertical — the reference arm for a $10,000 sleeve.

WHY THIS STRUCTURE. On a $10k sleeve at the 10% cap (``SIZING_CAP_PCT``) a
single position may risk at most $1,000, and that eliminates almost everything
else: a short single option has undefined risk far beyond the sleeve, and a
long single option is a pure premium-decay bet — which is what ``butterfly``
was accidentally running when it decayed to zero in 8 days. A $5-wide put
vertical risks at most ``500 − credit`` and expresses a real hypothesis (that
short-dated index put premium is systematically rich).

MIN CREDIT IS THE POINT. The verification spread placed on 2026-08-17 collected
34c/share against $466 of risk — ~14:1 against. That was fine for proving a wire
and would be indefensible as a strategy, so anything below the ratio floor
(``MIN_CREDIT_RATIO`` of the width, on EXECUTABLE credit) is declined.

Every parameter below is a PRE-REGISTRATION decision that a §9 amendment must
freeze before this arm accrues. They are module constants on purpose, so the
amendment can cite them and a later change shows up as a visible diff rather
than a tuning knob.

The rule is a callable matching ``session_runner``'s rule port; it returns a
``TradePlan`` or ``None`` (no signal), and raises ``NoUsableQuote`` when the
market cannot be read at all — which the runner records as the distinct coded
decline ``quote_unavailable``. Conflating that with ``no_signal`` would hide a
data outage as a strategy decision.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Protocol

from sibyl.markets.base import Side
from sibyl.trading.sleeves.producer import SIZING_CAP_PCT
from sibyl.trading.sleeves.session_runner import TradePlan

logger = logging.getLogger(__name__)

# --- FROZEN PARAMETERS (pre-registration; cite these in the §9 amendment) ---

# Strike distance between the short and long legs, in dollars. Sets the max
# loss: (width x 100 - credit) x CONTRACT_MULTIPLIER. At 5 the worst case is
# <= $500, comfortably inside a $10k sleeve's $1,000 cap.
SPREAD_WIDTH_DOLLARS = 5

# Minimum acceptable EXECUTABLE credit as a fraction of the width (§9 amendment
# #2, Decision 1, operator 2026-08-18; panel 6/6). The retired absolute floor
# (MIN_CREDIT_CENTS = 60) was a width filter in disguise — 60c is reachable at
# $5 and unreachable at $2, so a width change would have silently disabled the
# arm. The ratio is 1 − (binary-worst-case breakeven): 0.10 pins the worst-case
# required win rate at 90% at ANY width, and at $5 it derives a 50c floor that
# still EXCLUDES the 34c verification trade by construction. Executable means
# ``short_bid − long_ask`` — the same conservative number the rule computes.
MIN_CREDIT_RATIO = 0.10


def min_credit_cents(width_dollars: int | None = None) -> int:
    """The derived per-share floor in cents at a given width (default: the frozen one)."""
    w = SPREAD_WIDTH_DOLLARS if width_dollars is None else width_dollars
    return int(round(MIN_CREDIT_RATIO * w * 100))


# OCC contract multiplier. Premium is QUOTED per share and RISKED per
# contract, and forgetting the conversion is the single easiest way to
# mis-state a spread's economics — it is exactly the error the 2026-08-17
# verification script made: it reported a $499.66 max loss by subtracting a
# PER-SHARE credit from a PER-CONTRACT width. The real worst case was $466
# (conservative, so harmless, but wrong).
CONTRACT_MULTIPLIER = 100

# How far out of the money the short strike sits, as a fraction of spot. 3%
# keeps the short strike meaningfully OTM without pushing the credit under the
# floor on a typical day.
SHORT_STRIKE_OTM_FRACTION = 0.03

# Days to expiry window. Short-dated enough for theta to matter, long enough to
# avoid pin risk into the same week.
DTE_MIN = 25
DTE_MAX = 50


class NoUsableQuote(RuntimeError):
    """The market could not be read. NOT a strategy decision.

    The runner maps this to ``quote_unavailable``, which is a green coded
    decline distinct from ``no_signal`` — a data outage must not be recorded as
    the rule having evaluated and declined.
    """


class _Market(Protocol):
    async def spot_cents(self, underlying: str) -> int: ...

    async def put_chain(self, underlying: str, *, dte_min: int, dte_max: int) -> list[dict]: ...

    async def quotes(self, symbols: list[str]) -> dict[str, Any]: ...


def _strike_of(contract: dict) -> float:
    return float(contract.get("strike_price") or 0.0)


class PutCreditSpreadRule:
    """Callable rule port. Selects a defined-risk short put vertical, or declines."""

    def __init__(self, *, market: _Market, underlying: str = "SPY") -> None:
        self.market = market
        self.underlying = underlying

    async def __call__(
        self, *, arm: str, now: datetime, sleeve_base_cents: int
    ) -> TradePlan | None:
        spot_cents = await self.market.spot_cents(self.underlying)
        if spot_cents <= 0:
            raise NoUsableQuote(f"no spot for {self.underlying}")
        spot = spot_cents / 100.0

        chain = await self.market.put_chain(self.underlying, dte_min=DTE_MIN, dte_max=DTE_MAX)
        if not chain:
            raise NoUsableQuote(f"empty put chain for {self.underlying} in the DTE window")

        # ONE expiry only. Panel finding (3/7, all CRITICAL): keying by strike
        # alone across a 25-50 DTE window can pair a short and a long from
        # DIFFERENT expiries, which is a diagonal rather than a vertical — and
        # `width x 100 - credit` is then simply false as a max loss. The
        # production adapter already restricts to the nearest expiry, but a
        # risk-critical invariant must not depend on an adapter's manners.
        # A missing expiry field is refused rather than assumed to match, since
        # that assumption is precisely the finding.
        expiries = {str(c.get("expiration_date") or "") for c in chain}
        if "" in expiries:
            raise NoUsableQuote(
                "chain rows carry no expiration_date — cannot prove the legs share an expiry"
            )
        nearest = sorted(expiries)[0]
        chain = [c for c in chain if str(c.get("expiration_date")) == nearest]

        by_strike = {_strike_of(c): c for c in chain if _strike_of(c) > 0}
        if not by_strike:
            raise NoUsableQuote("chain carried no usable strikes")

        # Short strike: nearest listed strike to the declared OTM distance, and
        # strictly BELOW spot — a short strike above spot is deep ITM and a
        # different trade entirely.
        target = spot * (1.0 - SHORT_STRIKE_OTM_FRACTION)
        below = [k for k in by_strike if k < spot]
        if not below:
            return None
        short_k = min(below, key=lambda k: abs(k - target))
        long_k = short_k - SPREAD_WIDTH_DOLLARS
        if long_k not in by_strike:
            # A chain whose spacing cannot express the declared width. Decline
            # rather than substitute a different width, which would silently
            # change the position's risk.
            logger.info(
                "%s: no strike %.0f below %.0f — declared width unavailable",
                arm,
                long_k,
                short_k,
            )
            return None

        short_sym = str(by_strike[short_k].get("symbol") or "")
        long_sym = str(by_strike[long_k].get("symbol") or "")
        q = await self.market.quotes([short_sym, long_sym])
        short_q, long_q = q.get(short_sym), q.get(long_sym)
        if not short_q or not long_q:
            raise NoUsableQuote(f"missing NBBO for {short_sym} / {long_sym}")

        # Conservative side of each leg: collect the bid on what we sell, pay
        # the ask on what we buy. Anything better is upside at execution.
        short_bid = float(getattr(short_q, "bid_price", None) or short_q.get("bid_price") or 0)
        long_ask = float(getattr(long_q, "ask_price", None) or long_q.get("ask_price") or 0)
        if short_bid <= 0 or long_ask <= 0:
            raise NoUsableQuote(f"non-positive NBBO for {short_sym} / {long_sym}")

        credit_cents = int(round((short_bid - long_ask) * 100))
        if credit_cents >= SPREAD_WIDTH_DOLLARS * 100:
            # A credit at or above the width means a crossed or garbage book:
            # max loss would be zero or negative, i.e. a free-money claim. It
            # previously still produced a submittable plan.
            logger.warning(
                "%s: credit %dc >= width %dc — crossed/garbage book, declining",
                arm,
                credit_cents,
                SPREAD_WIDTH_DOLLARS * 100,
            )
            return None
        floor_cents = min_credit_cents()
        if credit_cents < floor_cents:
            # Covers the crossed/stale case too: a non-positive credit means
            # the further strike costs more than the nearer one collects, and
            # submitting it would pay a debit for a credit structure.
            logger.info(
                "%s: credit %dc below the ratio floor %dc (%.2f of the %dc width) — declining",
                arm,
                credit_cents,
                floor_cents,
                MIN_CREDIT_RATIO,
                SPREAD_WIDTH_DOLLARS * 100,
            )
            return None

        # Width and credit are both PER SHARE; the multiplier converts the
        # per-share worst case into money for one contract.
        max_loss_cents = (SPREAD_WIDTH_DOLLARS * 100 - credit_cents) * CONTRACT_MULTIPLIER
        cap = int(sleeve_base_cents * SIZING_CAP_PCT)
        if max_loss_cents > cap:
            # Belt and braces with the order-path assertion: the rule should
            # not emit a plan the order path would have to refuse.
            logger.info(
                "%s: max loss %dc exceeds the %dc sleeve cap — declining",
                arm,
                max_loss_cents,
                cap,
            )
            return None

        return TradePlan(
            legs=[
                {"symbol": short_sym, "side": "sell", "ratio_qty": 1},
                {"symbol": long_sym, "side": "buy", "ratio_qty": 1},
            ],
            qty=1,
            # NEGATIVE: a credit is submitted as a negative net package price,
            # settled by the broker's own fill record on 2026-08-17.
            net_price_cents=-credit_cents,
            side=Side.SELL,
            max_loss_cents=max_loss_cents,
            underlying=self.underlying,
            metadata={
                "short_strike": short_k,
                "long_strike": long_k,
                "spot": spot,
                "credit_cents": credit_cents,
            },
        )
