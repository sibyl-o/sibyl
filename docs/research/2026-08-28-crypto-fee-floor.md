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

---

# PANEL ADJUDICATION (7 legs) — C1 survives, C3 is WRONG

## Six legs said "you omitted the spread". One read the code. The one is right.

Gemini, Grok, DeepSeek, GLM, Kimi and Mistral all said omitting the bid-ask
spread invalidates C1, since a 1-2c half-spread would eat most of the 2.23c/row
residue. OpenAI read `execution/crypto_bracket_fields.py::traded_side_quote`
instead and found:

> "the recorded price is the cost of the side actually taken... a YES entry pays
> the ask, a NO entry costs `100 - bid`"

**`market_price_cents` IS the executable touch, not the mid.** The entry spread
is already embedded in the gross figure. Subtracting it again, as six legs
advised, would double-count. **C1 stands** — though what remains unmodelled is
real: quote age, latency, depth, partial fills, adverse selection. Those are
execution effects, not spread.

## My 41% metric had the sign backwards — a PESSIMISTIC error

I wrote that a winners-only denominator would be "possibly much worse". It is
strictly better. With W = winning P&L and L = losses, gross = W - L, so W >
gross and therefore fee/W < fee/gross. Four legs caught it. 40.8% is the
HARSHER framing, not the kinder one.

## The 164 days is wrong three ways

* it is **120 ADDITIONAL** days, not 164 — 44 are already banked;
* **leave-one-out doubles it.** Drop the best day and t falls 1.45 -> ~1.03,
  giving ~318 total days. One observation moves the timeline by 2x;
* **SE(d) ~ 0.151 against d = 0.218**, so within one standard error the
  requirement spans **[~60, ~1,750] days**. "164" carries an order of magnitude.

A sign test is also worth recording, since it points the other way: 13 of 44
days positive gives P(&lt;=13 | fair coin) ~ 0.0025. The MEDIAN is significantly
negative even though the mean is not significantly positive.

## C3 IS WRONG, and this is the finding

Waiting does not buy the answer. Kimi:

> "164 more days of shadow rows buys precision on a BIASED estimand. Shadow data
> cannot measure spread, fill, or adverse selection — the quantities that decide
> C1. You would be powering a test of a number that cannot answer the question."

98.4% of these rows are `record_only`. More of them produce more hypothetical
outcomes, never a fill. The decisive unknowns — does the quote survive latency,
does the order fill, what is the adverse selection on an 11-minute bracket —
are unobservable in shadow data at any n.

And the corollary reframes C4:

> "at a $100 cap, a min-size live probe is a MEASUREMENT INSTRUMENT, not a P&L
> bet, and it answers those questions cheaper and faster than 164 days of shadow
> rows. C4 conflates 'size in' with 'instrument the market'."

**Revised conclusion.** C1 stands (spread embedded). C2 stands (one day is 43.7%
of profit; median day negative). **C3 is withdrawn** — waiting is not free and
does not resolve the question. C4's "do not size in" stands, but the alternative
is not waiting: it is a hard-capped minimum-size live probe run as an
instrument, whose purpose is to measure fill and adverse selection rather than
to make money.
