# Crypto fee-floor arithmetic — the floor does NOT bind; power does

> # ⚠ OVERTURNED 2026-08-29 — THE FEE FLOOR BINDS, BY ~2x
>
> Everything below analysed `alpha_event_ledger` P&L on 38,219 rows carrying a
> market price — 2% of the population. **The actual paper book was sitting on
> disk the whole time** at `data/paper_crypto_state.json`, and it says the
> opposite:
>
>     initial            $10,000.00
>     realized P&L       -$5,032.53      (-50.3% of capital)
>     cumulative fees     $10,454.80
>     ------------------------------------------------
>     GROSS before fees  +$5,422.27      (realized + fees)
>     fees / gross          1.93x
>     per trade: gross +36.54c   fee -70.45c
>     14,841 trades, 2,867 winners (19.3%)
>
> Identity check passes exactly: `initial + realized = cash` (496,747c).
>
> **C1 is WRONG. The fee floor binds by roughly 2x.** Fees are 1.93x gross
> profit and have consumed more than the entire starting capital.
>
> **But the edge is REAL.** Gross is +$5,422 over 14,841 trades — +36.5c per
> trade of genuine pre-cost alpha. The strategy is not wrong about direction; it
> is wrong about which opportunities are worth paying for.
>
> **Why the earlier analysis missed it.** Two population errors compounding:
> the ledger subset was 2% of rows and unrepresentative, and I computed a
> SINGLE-CONTRACT fee per row (1.54c) when the book trades ~35 contracts per
> position (70.45c/trade). Fees and gross both scale with size, so size is not
> the lever — but my per-row fee understated the real cost by ~45x.
>
> **What this implies, and it is specific:** at 36.5c gross against 70.5c of fee,
> most of those 14,841 trades were negative-EV before they were placed. The
> structural floor derived below — 1-2 percentage points of probability edge —
> is right; the system simply is not applying it as an entry filter. That is a
> threshold problem, fixable in config, not a model problem.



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


---

# RECONCILIATION — the 44-day series was wrong, and the real book stopped six weeks ago

**2026-08-28, after the workflow adjudicator could not reproduce the series from
any ledger on gmk.** It was right to fail: the series does not exist.

## The filter bug

`record_only` rows carry `gross_pnl_cents = 0`, not NULL, so they passed the
`gross_pnl_cents IS NOT NULL` filter. Fees were then charged against 14,732
trades that never happened:

    record_only=FALSE   23,601 rows   17 days   gross 144,239c  fee 39,698c  net +104,541c
    record_only=TRUE    14,732 rows   27 days   gross      0c   fee 19,304c  net  -19,304c

The shadow rows contributed a fabricated -19,304c drag and 27 phantom days.

## The corrected series inverts the conclusion

                        PUBLISHED (wrong)      CORRECTED
    days                       44                 17
    total net              85,407c            104,541c
    mean/day                1,941c              6,149c
    MEDIAN/day               -598c             +5,149c    <- SIGN FLIP
    profitable days         13/44 (30%)        13/17 (76%)
    t by day                  1.45               1.88
    best day share            43.7%              35.7%

**The typical day WINS, not loses.** Section 2's central claim — "the residue is
not an edge, the median day loses" — was an artifact of charging fees to shadow
rows. It is withdrawn.

What does NOT change: n = 17 and t = 1.88 is still not significant, and one day
is still a third of the total. The corrected series is a better-looking book
with LESS data behind it.

## And the reason there is less data: the real book stopped

    domain      last REAL prediction   last any     real rows   total rows
    economics       2026-08-28        2026-08-28       4,314        4,314
    weather         2026-08-28        2026-08-28       4,596        4,596
    mlb             2026-08-08        2026-08-08       1,283        1,283   (revoked, expected)
    crypto          2026-07-15        2026-08-28      29,260    1,858,959
    nfl             2026-07-08        2026-07-08       6,265        6,265
    equities            never         2026-08-25           0        1,210   (record_only by design)

**Crypto's real production stopped on 2026-07-15 and the shadow forecaster kept
running.** Row counts, settlement freshness and the 1,590 "healthy" scoreboard
series all stayed green on shadow output alone. nfl died loudly — zero rows.
Crypto died invisibly, masked by its own shadow.

## Three consequences

1. **Section 3's "wait ~5.4 months at the current data rate" is void.** The real
   book has generated nothing for six weeks. Waiting accrues shadow rows only.

2. **"Wire the crypto order path" targets a dead producer.** The change a 7/7
   panel called the highest-value month of work points at a path whose real
   half stopped in July. Restarting it is the prior question.

3. **The doctor probe has a gap this exposes.** `LedgerProbe` measures
   settlement freshness, and crypto reads 0.0 days stale — on shadow rows. A
   domain can be fresh on shadow alone. The probe should split
   `record_only` from real, because "the shadow is alive" and "the book is
   alive" are different claims and only one of them matters.

## Note on how this was found

The workflow adjudicator reported it could not reproduce the 44-day series from
any ledger it searched, and that the closest real series was its mirror image.
That was treated as a finding rather than as agent error, and it was correct.
