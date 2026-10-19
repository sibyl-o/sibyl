# `sibyl/reality` — assertions whose truth depends on the venue

**Spec:** [`docs/adr/031-assert-against-reality.md`](../../../docs/adr/031-assert-against-reality.md) ·
**Plan:** [`docs/superpowers/plans/2026-09-17-reality-contact-gates.md`](../../../docs/superpowers/plans/2026-09-17-reality-contact-gates.md)

On 2026-09-17 a whole-pipeline audit found seven subsystems predicting and scoring a
*different event* than the venue actually settles. None of it was reachable from
inside: ~500 systemd units, dozens of CI ratchets and 34,000 tests, every one of them
comparing our code to our own code. The only surface on which a wrong event is visible
is the venue's own record, and nothing consulted it.

This package is where that record lands.

| module | what it does |
|---|---|
| `kalshi_determination.py` | The DECODE PATH. Reads Kalshi's public market endpoint and transcribes `ticker`, `result`, `status`, `expiration_value`, `settlement_value_dollars` (what the venue paid a YES contract; `venue_settlement_value`, migration 073, #2393) and `rules_primary` (the station and source the market names; `venue_rules_primary`, migration 074, #2397) verbatim into a `VenueDetermination`. Imports nothing from `sibyl` — stdlib and `httpx` only. |
| `determination_store.py` | The WRITER and the verdict READER. It INSERTs a `VenueDetermination` into `venue_determination` (migration 069; `venue_expiration_value` added by 070, `venue_settlement_value` by 073, `venue_rules_primary` by 074). It never upserts, updates or writes the ledger. `uncaptured_settled_tickers` re-offers a contract until a clean **finalized** capture exists (#2325/#2326). `venue_verdicts` → `VenueVerdicts` reads verdicts back: where any capture is `finalized`, only finalized captures count. A capture at a REVIEW status (`disputed`/`amended`: the venue's Rule 7.1 outcome review) with no LATER finalized capture puts the ticker in `under_review` (#2394): a named block, never decided, never on the 24h fallback; the settler pends it within `VENUE_SETTLEMENT_BOUND` and the scorer excludes its event (`event_under_review`). Released is not scoreable: after a later finalized capture the ticker is classified from all its usable finalized captures, so finalized YES → review → finalized NO is `contradictory`, a release by a finalized `''` is `unreadable`, and a release by a finalized `scalar` at a price is `fractional` (#2393). An outstanding review is asked again once its last capture is 24h old (Rule 7.1(b)) by `review_due_for_reask` (the live trader's backfill), while its first outstanding review capture is within `VENUE_SETTLEMENT_BOUND`; past the bound the re-ask arm (`finalized_due_for_reask`) owns a finalized one again, on its 7-day / 45-day rule, and the uncaptured arm never holds an outstanding review (#2394 round 3: one owner per arm, stated above `_UNCAPTURED_SETTLED`); `scripts/remediate_weather_from_venue.py` neither corrects nor releases a ticker under review. `as_of=` (tz-aware) reads only captures fetched at or before it (`_VERDICTS_FOR_TICKERS_AS_OF`: the same statement plus `AND d.fetched_at <= %s`), what the venue had said BY that instant; only the weather live gate passes it (look-1 read as of the look). `as_of=None`, every other caller, issues `_VERDICTS_FOR_TICKERS`; its sha256 is pinned, so each change to the statement every caller sends is a deliberate one (#2393's `final_scalar_values`, #2394's review columns). `VenueVerdicts.fractional` holds a market the venue FINALIZED at a price (`result='scalar'`, a "last fair price"), in whole cents, when the finalized scalar captures' recorded `venue_settlement_value`s all parse EXACTLY to one price (`settlement_value_cents`: integers only, never a float; `'0.99'` and `'0.9900'` are one price). A pre-073 NULL beside a value is not recorded and the value stands; NULLs only, two distinct parsed prices, or a value that does not parse stay `unreadable`. `settleable(verdicts, ticker, now=)` is the one place the finality policy lives (the weather settler in `cli/factory.py` and `research/weather_fitness.py` both call it): a finalized verdict settles at once as `venue_determination`, and a `determined`-only one settles after `UNFINALIZED_MAX_WAIT` = 24h as `venue_determined_unfinalized`. `VENUE_SETTLEMENT_BOUND` = 10 days past the target day's UTC end is how long the weather settler holds a row with no verdict PENDING before the dead-letter takes it (#2395; the longest archived KX daily-high settlement lag is 211.11h). `past_venue_settlement_bound(day_end, at)` is the one comparison against it, shared by the settler and `scripts/check_r3.py`; the day end comes from `domains/weather/parser.target_day_end`, because this package may not import the ticker parser. |

Read alongside them: `scripts/check_determination_agreement.py` (the reader, ADR-031
§1.1), `migrations/versions/069_venue_determination.py` (the table, its append-only
trigger, and why the revision is numbered 069) and
`migrations/versions/070_venue_determination_expiration_value.py`.

## The one rule

> If our parser is wrong about what this contract settles, does this column still hold
> the right answer?

If the answer is no, the column is not a second record — it is the first record with a
second name, and every check built on it compares us to us.

Concretely, nothing in this package may import our contract model, the ticker parser,
the strike geometry, the side convention, the ticker→event resolution table, the
contract→vendor/series/vintage mapping, the terminal book, the ledger, or the settled
outcome. `tests/unit/reality/test_independence.py` asserts this mechanically, by
importing each module into a fresh interpreter and requiring that none of those
modules came along — and, with an AST walk, that no function-level import sneaks one
in at call time.

## Attachment is part of the claim

Sourcing every field from the venue still answers the wrong question if our ticker
mapping is wrong: we capture the venue's genuine, immaculate record for a *different
market*, and it agrees with our wrong scoring because both were keyed off the same
wrong mapping. So the venue's own `ticker` is stored beside the key we asked with, and
a determination whose echo is not byte-identical to the request is `unverifiable` —
never counted as evidence.

## The observation gap — narrowed 2026-09-20, not closed

ADR-031 asks the independent realize leg for **three** things: the final YES/NO
**determination**, the supporting **official observation**, and the applicable
**vintage**.

Until 2026-09-20 this file said Kalshi supplied only the first, and that there was
therefore **no observation column** in `venue_determination`. The first half of that
was wrong, and it was wrong in the way this package is named for: it was a claim about
the venue that nobody had asked the venue about. Kalshi serves `expiration_value` on a
finalized market — the scalar it settled on — and `exchanges/kalshi/schemas.py` has
been reading the field into our own contract dicts since `abd424d55` (2026-08-30),
three weeks before this file asserted the venue did not supply it.

Live probes, 2026-09-20, unauthenticated GET of `/trade-api/v2/markets/{ticker}`:

| ticker | `status` | `result` | `expiration_value` |
|---|---|---|---|
| `KXBTC-26AUG2909-B69750` | `finalized` | `no` | `'77583.15'` |
| `KXHIGHCHI-26SEP16-T78` | `finalized` | `no` | `'75.00'` |
| three `status='active'` markets | `active` | `''` | `''` |

All 188 brackets of `KXBTC-26AUG2909` reported the same `'77583.15'` in that live probe,
and the one bracket whose range contains it — `B77550`, `[77500, 77599.99]` — is the one
that settled `yes`. **The committed fixture holds four of those brackets, not 188** — the
two tails, the YES bracket and its lower neighbour — so the suite can fail on those four
and the 188 is a probe narrative, not an assertion any test enforces. In this sample the
venue published the event's settlement value once and the partition agreed with it.

Migration 070 adds `venue_expiration_value TEXT`, transcribed like every other
venue-sourced column: the string as sent, no `float()`. **Nothing reads it yet.**

Migration 074 (PR #2471, issue #2397, R4 B9) adds `venue_rules_primary TEXT` the same way: the market's
own `rules_primary`, which names the station and the source it settles on ("recorded at
Chicago (CLIMDW) ... according to The Weather Company"). NULL means the key was absent,
the fetch failed or the value arrived non-string, and every row captured before 074 is
NULL for good. Its reader is the `venue_rules_captured` doctor probe
(`doctor/probes/venue_rules.py`): one market captured with two texts, or a market settling
after the station table's snapshot naming another station or source, is CRITICAL. It is
not a settle or gate input: the label is the venue's verdict, copied.

### What this does and does not change

It does **not** make the column an "observation" in ADR-031's sense, and the old text's
underlying caution still stands for one of the two gaps:

* the **vintage** is still absent, and weather has no release vintage anyway.
* the **observation** is now present as *the venue's own settlement scalar*, which is a
  different and in one respect better thing than the raw feed: it is the number the
  venue actually settled on, not a number we fetched from The Weather Company and
  labelled as the venue's. The substitution ADR-031 §1.0 forbids is still forbidden —
  an NWS value in this column would still be our own number wearing the venue's label.
* what it is **not** is the underlying feed. If Kalshi mis-transcribes The Weather
  Company, `expiration_value` carries the venue's mistake faithfully. This column is
  evidence about what the venue did, which is the only thing this package ever claims.

Two consequences of the old gap, restated against what is actually true now:

1. **CRPS still cannot be validated by outcome agreement**, because
   `check_determination_agreement.py` still compares two booleans and does not read this
   column. The scalar needed to change that is now stored; wiring it is a separate,
   separately reviewed step.
2. **The near-boundary hypotheses are now samplable in principle** — the distance from
   a settlement to its strike is computable from this column — but they are **not
   sampled today**, for the same reason: no reader. `check_determination_agreement.py`
   continues to report `UNSAMPLED`, and that report is still honest.

### A pre-070 row keeps its NULL forever; its contract might not

No ROW can be backfilled through this table — the append-only trigger refuses UPDATE.
The stronger claim, that such a *contract* can never acquire a scalar, is false: a pre-070
capture whose `venue_result` was empty, or that carried a `fetch_error`, or whose
attachment was `unverifiable`, or whose status was not yet `finalized` (#2326), does not
satisfy `_UNCAPTURED_SETTLED`'s `NOT EXISTS` (which requires `fetch_error IS NULL AND
attachment = 'confirmed' AND venue_result <> ''` and, since #2326, `lower(venue_status) = 'finalized'`).
Such a contract **remains eligible** for a fresh capture, and a new INSERT — not blocked by
the trigger — **can** carry a scalar. It is not guaranteed to: a recapture of a market that
is still unsettled stores NULL again.

So the row keeps its NULL forever; the contract may or may not acquire one. Permanently
without a scalar: any contract already holding a clean, confirmed, non-empty, finalized verdict —
**including one whose scalar arrived non-string and was refused**, since that capture is
clean by every clause above. Full reasoning in migration 070's docstring; this is the
short form.

### What a reader of this column may NOT claim

Agreement between `venue_expiration_value` and `venue_result` — or between the scalar and
the published bracket geometry — is **Kalshi against Kalshi**. It goes green whenever the
venue is internally consistent, and it cannot see the venue mis-transcribing CF Benchmarks
or The Weather Company. It supplies the VENUE-SIDE HALF of an identity check — what event the venue settled, which is
what the 2026-09-17 failures got wrong — and identity itself is still two-sided: it needs our
settler's output compared against these fields. Venue-internal agreement alone establishes
neither identity nor VALIDATION (did the venue settle correctly?). A future reader that presents the former as the latter is the circularity
ADR-031 §1.0 was written against, rebuilt one layer out.

A NULL here means the venue omitted `expiration_value` **or** sent it as a non-string that the
decode path refused to coerce. The table cannot tell you which — that lives on
`VenueDetermination.scalar_anomaly` in memory and in a WARNING log, deliberately unpersisted
because nothing in SQL consumes it. Do not read NULL as "the venue published no scalar".

The venue RESTATING a settlement after it FINALIZES (inherited from 069, made load-bearing by
this column). Since #2326 `_UNCAPTURED_SETTLED` re-asks a contract whose only clean verdict is
`determined`, until a `finalized` capture lands; `venue_verdicts` lets the finalized capture
win. Since #2396 (R4 B8) a FINALIZED contract is asked AGAIN as well: the venue's Rule
5.17(g)(3) provides for a post-settlement "expiration value adjustment" and names no time
limit. A finalized ticker is re-asked once per `_FINALIZED_REASK_S` (7 days) for
`_DETERMINATION_BACKFILL_DAYS` (45) after its FIRST usable finalized capture in this table: one
durable anchor, read by `first_finalized_at` for the in-process check and by
`_FIRST_FINALIZED_SQL` for the backfill's re-ask arm (`finalized_due_for_reask`: a settled row
whose anchor is in the window, last asked over 7 days ago), so a restart never resets it and a
row settled on a `determined` verdict long before it finalized is still covered. Each backfill
arm is fetched with its own full limit, and the sweep's budget is cut after eligibility, in arm
order: the open contracts, the uncaptured backfill, the outstanding reviews, then the re-asks
(#2394 round 2); an attempt is stamped as its fetch is consumed, so what a budget cuts off stays
eligible (#2447). A later finalized answer that DIFFERS is two disagreeing finalized captures:
`venue_verdicts` reports the ticker `contradictory` and the agreement check
`captures_contradict`. That is visible, never resolved by recency, and no settled ledger row is
edited (a paper book's correction is the operator's #2358 restatement, an append-only
`adjustment` event). Each re-ask appends a row, so the newest scalar is in the table too. Past
the window the contract is no longer asked, and a restatement after that is still invisible.

## Verdict agreement is not event agreement — the residual, stated plainly

**Read this section as applying to the DERIVED population only.** The weather settler
no longer derives a weather outcome — it takes the venue's verdict from this table
(`cli/factory.py::_make_weather_settler`) — so for those rows there is no parser to be
wrong and nothing for the agreement check to compare. Such rows are classified
`INHERITED` and excluded. What follows still governs every row that DID derive its own
outcome, and it is also the record of what the second bullet below actually cost: it
was not a hypothetical. Our settler read `B75.5` as "below 75.5" against a venue whose
`B75.5` is the interval [75, 76], and on 2026-09-22 that reading disagreed with Kalshi
on 360 of 7,369 settled contracts and produced more than one YES on 260 of 335 events.

An external review round asked the question this package is named for: *what would
make this column agree with a wrong parser?* The answer is not "nothing", and the
honest version is worth having in front of anyone reading a green run.

The check compares two **booleans**. Two different event definitions — ours and the
venue's — evaluated at the same realized weather produce the same boolean whenever
the observation falls outside the region where they diverge:

* **Wrong station.** We read `KORD` (O'Hare); the venue settles `CLIMDW` (Midway).
  On any day the two readings sit on the same side of the strike, the verdicts agree
  and the check says `agree`, while we scored a different event.
* **Interval read as a bound.** The venue's `B75.5` is `[75, 76]`; we read
  "below 75.5". They disagree only for a high in `[75.5, 76)` — a half-degree
  window. Most days, this bug is invisible.
* **The one it always catches:** the `T` letter-direction inversion. The venue's
  `T71` is "less than 71" and we read "at or above 71", which is the exact
  complement — so it disagrees on *every* settlement with a verdict on both sides.

That is why the check reports the disagreement-region sample sizes rather than only
`mismatches: 0`, and why the boundary-shaped hypotheses report `UNSAMPLED`. Volume
plus the both-arms gate is the protection; no single green row is evidence.

**Attachment has a residual too.** The echo proves the venue answered about the
identifier *we asked with*. It cannot prove that identifier names the position we
actually hold: if the `contract_id` written into the ledger at prediction time is
itself wrong, the capture faithfully records the wrong market's genuine verdict, our
settler scores the same wrong market, attachment reads `confirmed`, and everything
agrees. Closing that needs an anchor on the position side (the venue's own
fills/positions record), not the market endpoint.

## What else this cannot do

* **Contracts our parser misparsed into invisibility** never enter the ledger, so they
  never enter the check's denominator either. The watchdog's notion of which records
  *should* exist still derives from our own contract table. ADR-031 records this as an
  open limit; it is not solved here.
* **History older than the venue's LIVE window** is not re-fetched on its own. Settled
  Kalshi markets leave `/trade-api/v2/markets` after ~2–3 months, but the venue keeps them
  at `/trade-api/v2/historical/markets` (corrected 2026-09-30; ADR-026 Erratum 2026-09-30).
  A capture that asks for such a market now gets the archive's answer:
  `fetch_determination` asks the live endpoint (`PUBLIC_MARKET_URL`) and, on a live 404
  only, the archive (`ARCHIVE_MARKET_URL`), decoding it with the same transcription. The
  row records which one answered (`source_url`; `VenueDetermination.source`), and a 404
  from both is still a recorded failure. Nothing BACKFILLS history: that policy is the
  operator's (ADR-031 Erratum 2026-09-30).
* **Payoff defects are invisible.** A dropped contract multiplier gets the event right,
  the outcome right, and only the money wrong. That needs the account reconciliation
  form (ADR-031 §1.2), not this one.
* **A contract our parser refuses is not in the denominator, and the backfill cannot
  reach it either.** A ticker `WeatherContractParser.parse` returns `None` for, a city
  outside `CITY_STATIONS`, a wind contract (skipped by construction), or a contract
  the settler dead-lettered after three consecutive misses never gets a settled ledger
  row — so it is never compared, and `uncaptured_settled_tickers` (which keys on
  settled rows) never offers it to the venue either. Contracts held as POSITIONS are
  a different case and ARE covered, but not by the backfill: since #2313 a held weather
  position settles only on a captured verdict, so until one is captured it has no
  settled row to find. The sweep offers the held contracts that have open rows in its
  domain to the capture directly (#2345). A held contract with NO row in that domain's
  ledger at all is asked by neither leg. The check reports `venue_settled_ledger_open` — venue-settled
  markets our ledger holds (a non-backtest row) with no settled row — but that count is **informational, not a verdict
  state**, because in-flight settlements land there legitimately and a blanket fail
  would make the gate permanently red. Promoting it (with an expected-skip allowlist
  for families such as `KXWIND`) is an open operator decision.
* **Nothing runs this on a schedule yet.** No systemd unit, no CI job, no
  `sibyl doctor` column. Until one exists, every verdict above is a verdict that
  something must be asked for. That is ADR-031 §1.6 and it is not in this change.
* **Economics is captured since 2026-10-12** (`_DETERMINATION_CAPTURE_DOMAINS` = weather + economics). Economics is in `_RESULT_RESOLVABLE_DOMAINS`, so its sweep reaches the capture; since 2026-10-14 its settler settles on the captured verdict through `settleable` (`cli/factory._make_economics_settler`); FRED (`_make_economics_fred_reader`) is only the realized scalar and the agreement check. The backfill's 45-day window does not reach a contract settled before it (e.g. `KXGDP-26JUL30-T1.5`, settled 2026-07-31).
* **Economics also asks about its CONFIGURED contracts** (`_CONFIGURED_CAPTURE_DOMAINS`, 2026-10-18), not only its ledger contracts: a contract the book models and always SKIPs has no ledger row, so before this no arm asked about it (KXCPI-26SEP-T0.1/0.2/0.3 on gmk). That arm is last in priority and never settles or writes the ledger, and it is not in the agreement check's denominator (settled ledger rows). It DOES affect the check, by intent: a usable configured-only capture refreshes the domain-wide capture freshness (`_FRESHNESS_SQL` has no ledger join), and with it R1's stale/PASS read, because the venue's verdict on a market we model is a real reality contact. A restart does not re-ask a finalized one before its weekly re-ask (the arm reads `finalized_capture_timing`), so that refresh tracks the venue's answers, not deploys. It is NOT counted in `venue_settled_ledger_open`: since 2026-10-18 that query reads only tickers with a non-backtest ledger row, so the CAVEAT never names a market we never traded.
* **No crypto determination is captured today, so no crypto scalar is stored today.**
  The column exists and the writer fills it, but the only caller of
  `LiveTrader._capture_venue_determinations` is `_sweep_forecast_domain`, which runs
  only for domains in `_RESULT_RESOLVABLE_DOMAINS` — and crypto is not in that set,
  because crypto settles through its own per-event path (`_settle_crypto_brackets`).
  Adding crypto to `_DETERMINATION_CAPTURE_DOMAINS` alone would therefore change
  nothing: the producer is not wired. Reaching crypto means calling the capture from
  `_settle_crypto_brackets`, which is a change to the crypto settle path and is
  deliberately not made here.
