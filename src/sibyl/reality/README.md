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
