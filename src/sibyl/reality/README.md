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
| `kalshi_determination.py` | The DECODE PATH. Reads Kalshi's public market endpoint and transcribes `ticker`, `result` and `status` verbatim into a `VenueDetermination`. Imports nothing from `sibyl` — stdlib and `httpx` only. |
| `determination_store.py` | The WRITER. INSERTs a `VenueDetermination` into `venue_determination` (migration 069) and nothing else. No upsert, no update, no ledger. |

Read alongside them: `scripts/check_determination_agreement.py` (the reader, ADR-031
§1.1) and `migrations/versions/069_venue_determination.py` (the table, its
append-only trigger, and why the revision is numbered 069).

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

## The observation gap — an open limit, deliberately not papered over

ADR-031 asks the independent realize leg for **three** things: the final YES/NO
**determination**, the supporting **official observation**, and the applicable
**vintage**.

Kalshi supplies the first. It does not supply the other two:

* the **observation** behind a weather settlement comes from The Weather Company, at
  the station the venue names in `rules_primary` (e.g. `CLIMDW`, Chicago Midway — note
  that our own settler reads `KORD`, O'Hare). We do not hold that feed.
* weather has no release **vintage**, so there is nothing to record.

There is therefore **no observation column in `venue_determination`**, and that absence
is the point: a column named "observation" holding an NWS value we fetched ourselves
would be our own number wearing the venue's label, which is exactly the substitution
ADR-031 §1.0 exists to forbid. An honest gap beats a dishonest column.

Two consequences, both live:

1. **CRPS cannot be validated by outcome agreement.** CRPS scores a distribution
   against a realized scalar. This instrument sees only a binary verdict, so it can go
   green while the scalar the CRPS ledger scored against is a different number from a
   different station. Outcome agreement is necessary and nowhere near sufficient for
   the weather CRPS scoreboard.
2. **The near-boundary hypotheses stay unsampled.** Whether a settlement fell close
   enough to the strike for a wrong station or an off-by-one geometry to flip it is a
   question about the observed value. Without it, the size of that disagreement region
   is not merely small — it is not computable, and
   `check_determination_agreement.py` reports it as `UNSAMPLED` rather than as zero.

**What would close it:** an assertion against the settlement source itself — The
Weather Company's own observation for the station the venue names — compared against
the scalar we scored. That is a different anchor from anything ADR-031 currently
specifies, it needs a feed we do not have, and it is not designed.

## Verdict agreement is not event agreement — the residual, stated plainly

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
* **History older than the venue's API window** cannot be re-identified at all. Settled
  Kalshi markets rotate out after ~2–3 months, which is why capture happens at
  settlement time and the check replays the record rather than re-fetching.
* **Payoff defects are invisible.** A dropped contract multiplier gets the event right,
  the outcome right, and only the money wrong. That needs the account reconciliation
  form (ADR-031 §1.2), not this one.
* **A contract our parser refuses is not in the denominator, and the backfill cannot
  reach it either.** A ticker `WeatherContractParser.parse` returns `None` for, a city
  outside `CITY_STATIONS`, a wind contract (skipped by construction), or a contract
  the settler dead-lettered after three consecutive misses never gets a settled ledger
  row — so it is never compared, and `uncaptured_settled_tickers` (which keys on
  settled rows) never offers it to the venue either. Contracts held as POSITIONS are
  a different case and ARE covered: they settle through `_settle_expired` onto the
  main channel, which reaches the ledger, so a settled row exists for the backfill. The check reports `venue_settled_ledger_open` — venue-settled
  markets with no settled row — but that count is **informational, not a verdict
  state**, because in-flight settlements land there legitimately and a blanket fail
  would make the gate permanently red. Promoting it (with an expected-skip allowlist
  for families such as `KXWIND`) is an open operator decision.
* **Nothing runs this on a schedule yet.** No systemd unit, no CI job, no
  `sibyl doctor` column. Until one exists, every verdict above is a verdict that
  something must be asked for. That is ADR-031 §1.6 and it is not in this change.
