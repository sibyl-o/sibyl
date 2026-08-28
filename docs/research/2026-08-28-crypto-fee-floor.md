# Crypto fee-floor arithmetic — the floor does NOT bind; power does

**2026-08-28. Measured on the production ledger. Zero model calls.**

The gate a panel put in front of wiring any order-path consumer: does round-trip
cost at minimum size exceed any plausible per-event edge? If so the path is
negative-EV by construction and no downstream work repairs it — structurally the
same shape as A6's power terminal.

**Answer: no. Fees take 41% of gross and leave a positive residue. But the
residue is one day out of forty-four.**

## The fee model, read from code rather than memory

`learning/alpha_event_ledger.py::kalshi_fee_cents`:

    fee = ceil(7 * C * price_cents * (100 - price_cents) / 10_000)

Taker, one side, no settlement fee — a position held to expiry pays once.

**Three fee models exist in this repo and two are wrong.**
`trade_executor.py`'s `KalshiCostModel.fee_cents` rounds per contract, modelling
EXACTLY ZERO fee below 7c or above 93c. `execution/maker_taker.py` claims "flat
1 cent/side". Only the ledger's is right, and its own docstring says so.

## The structural floor

    price   fee   required edge   fee as % of stake
       2c    1c          1.0pp                50.0%
       5c    1c          1.0pp                20.0%
      10c    1c          1.0pp                10.0%
      50c    2c          2.0pp                 4.0%
      95c    1c          1.0pp                 1.1%

1-2 percentage points of probability edge. The `ceil` puts a one-cent FLOOR on
the fee, which is the cheap-tail inversion: the convexity you would want to buy
is exactly where the tax reaches 20-50% of stake.

## Against the real book

38,219 settled crypto rows carrying both a gross P&L and a valid market price
(of 1,849,121 settled — the rest have no price to cost against):

    gross                 144,239c   $1,442
    implied fee            58,832c   $588      41% of gross
    NET AFTER FEE          85,407c   $854      positive

**So the fee floor does not bind.** That was the question; the answer is no.

## But the residue is not an edge

Clustered by day — the honest unit, since events within a day share an asset and
a regime:

    days                      44
    mean/day             +1,941c
    MEDIAN/day             -598c     <- the typical day LOSES money
    sd                    8,908c     4.6x the mean
    worst / best    -23,789c / +37,281c
    profitable days        13 / 44   (30%)
    single best day = 43.7% of ALL profit
    t by day                1.45     NOT significant

The entire positive result rests on one day. Separating it from zero at 80%
power needs ~164 days against the 44 available — about 5.4 further months at the
same data rate. That is the OPTIMISTIC figure: the normal approximation
understates the requirement for a distribution this skewed.

## What this means

**The binding constraint is power, for the third time.** A6 terminated on it;
the RSI redesign was withdrawn because a two-point design cannot identify its
own variance components; and now the live-money question hits the same wall.

The recommendation a panel gave 7/7 — wire the crypto order path — is therefore
premature rather than wrong. Wiring it today deploys capital on a signal that is
one-day-dependent, negative-median, and indistinguishable from zero.

**The fix costs nothing.** Crypto already generates this data unattended, so the
decision arrives by waiting and re-running this query, not by building. The
build that IS worth doing meanwhile is the one that makes waiting safe: a daily
one-page health digest, because nfl died silently for seven weeks and nobody
noticed.

## Two defects worth fixing regardless

1. **`cost_cents` is NULL throughout the crypto ledger**, so
   `realized_pnl_cents` equals GROSS. Every crypto "realized P&L" this system
   has reported is before fees. The column exists and is never populated.
2. **The two wrong fee models** make cheap-tail trades look free at exactly the
   prices where the fee is worst.
