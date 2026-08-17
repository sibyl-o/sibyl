# dx-paper deep dive — why it never worked, and the plan (2026-08-17)

Non-normative. Written under the D10 rule: every claim below cites the command
or file that established it, measured on gmk 2026-08-17.

---

## 0. The finding, in one sentence

**The measurement half was enabled and the production half never was.** For 40
days the system marked, scored, PSR/DSR'd and release-gated an 11-arm family in
which 9 members never had a process, and the 2 that did destroyed their NAV in
8 days with risk limits that never bound.

---

## 1. Evidence

### 1.1 The complete trading history of the system

`data/options_trades.jsonl` — 163 lines, file mtime **2026-07-17**:

| strategy | trades | window | days |
|---|---|---|---|
| `gamma_scalp` | 111 | 2026-07-08 .. 2026-07-16 | 8 |
| `butterfly` | 52 | 2026-07-08 .. 2026-07-17 | 8 |
| **every other arm** | **0** | — | — |

All 163 `status=filled`. **Nothing has traded since 2026-07-17.**

### 1.2 The two arms that traded both blew up

Sleeve NAV histories (`data/sleeves/history_*.jsonl`), base = 1,000,000c:

| arm | rows | lifetime NAV range | min NAV |
|---|---|---|---|
| `butterfly` | 18 | 3,579,250c | **−2,310,750c** |
| `gamma_scalp` | 18 | 6,706,650c | **−2,840,950c** |

Kill-executed by the operator 2026-07-17 under the campaign's own criteria.
Root causes established separately: the engine sized against the shared ~$97.8k
broker equity rather than the $10k sleeve base, and the risk limits never bound
at all — `max_position_pct = 8.0` parsed as a FRACTION meaning 800% of equity
(#1859, fixed by #1863). Effective per-position ceiling: **$978k on a $97.8k
account**.

### 1.3 Nine arms never had an engine

8 arms: **29 rows each, lifetime NAV range exactly 0**, pinned at 1,000,000c.
They accrue a flat row every business day and have never moved.
`vrp_harvest_paper`: 29 rows, range 129c.

### 1.3b The structures were unsubmittable (found 2026-08-17, after the panel)

The deepest finding, and it arrived while building the producer: **the system
could not place a multi-leg options order at all.** `order_class` was hardcoded
to `"simple"` in `exchanges/alpaca/client.py`, and the string `mleg` appeared
nowhere in ~1270 source modules.

Every one of the 163 orders in the campaign's life was single-leg:

```
legs-per-order : {1: 163}
orders per arm : {gamma_scalp: 111, butterfly: 52}
```

Nine of the eleven arms name multi-leg structures — butterfly, iron_condor,
straddle, strangle, calendar, ratio_spread, collar, risk_reversal, dispersion.
They were **unsubmittable by construction.** This is strictly deeper than §1.4:
a fleet that had started perfectly, on time, with every instance healthy, would
still have produced nothing from those nine.

The tenth is worse than nothing. `butterfly`'s 52 orders were 51 buys to 1
sell, all single-leg, no two sharing a timestamp, repeatedly re-buying the SAME
contract hours apart:

```
2026-07-08T14:47:52  ABBV260731P00250000  buy  filled
2026-07-08T23:00:19  ABBV260731P00250000  buy  filled
2026-07-08T23:41:49  ABBV260731P00250000  buy  filled
```

It was never trading a butterfly. A butterfly's risk is defined and its cost is
a small net debit; what this actually accumulated was **naked long premium**,
which is a sufficient explanation for a NAV that decayed to zero in 8 days and
got the arm killed. The kill criteria fired correctly on a position the
strategy never intended to hold.

This also sits directly on the path to registering ANY Wave-3b member. On a
$10k sleeve at the 10% cap the max risk per position is $1,000. A defined-risk
vertical spread fits comfortably (width × 100 − credit; a $5-wide spread risks
≤ $500). The single-leg alternatives do not: a short option has undefined risk
far beyond the sleeve, and a long option is a pure premium-decay bet — exactly
what `butterfly` was doing by accident. **The only structures that both fit the
sleeve and express a credible hypothesis are multi-leg.**

Fixed 2026-08-17: `place_multileg_options_order` (Alpaca `mleg`, 2–4 legs,
ratio-preserving, no top-level symbol, net package limit price), with local
refusals for leg-count, non-positive ratio/qty, and duplicate symbols. 12 tests,
8 mutations each verified to redden the test that names it.

**E2E VERIFIED the same day, against the live Alpaca paper account.** The first
defined-risk multi-leg position in the system's history, opened and closed:

```
account equity 9430621c ($94,306.21)   SPY spot $775.23
SELL SPY260911P00752000 (752) / BUY SPY260911P00747000 (747)   expiry 2026-09-11
  short bid/ask 3.10/3.19   long bid/ask 2.65/2.67
net credit 34c/share, max loss 46600c  ->  assertion PASSED (< 100000c cap)
  [the run PRINTED 49966c: it subtracted a PER-SHARE credit from a
   PER-CONTRACT width. Conservative, so the gate's verdict stands, but the
   figure was wrong -- corrected here and in rules/put_credit_spread.py]
SUBMITTED exchange=47c1cee1-afe8-4e3f-b0ea-384cb1cbe4ec   poll 0: FILLED
CLOSE    exchange=1b4b7aa1-4062-482b-99ee-c7fff6342e1f   poll 0: FILLED
remaining legs: NONE — account flat.  Round-trip cost $5.10.
```

Both directions, because a package that can be opened but not closed is a trap
rather than a capability. The 34c credit on a $5-wide spread is deliberately
not a strategy claim — the limit was shaded to 80% of a thin quoted credit to
make the fill certain. This verified the WIRE CONTRACT, not an edge.

Two things this surfaced, neither yet done:

1. **Credential drift, caught by hand.** The repo `.env` Alpaca key (`PKA4…`)
   returns 401 on BOTH `paper-api` and `api` hosts; gmk's `/etc/sibyl/env` key
   (`PKLF…`) authenticates to `PA3TIBMB1YCT`. The run used gmk's. This is
   precisely the drift class `monitoring/account_binding.py` exists to detect —
   it currently audits systemd units, so a stale developer `.env` is outside
   its discovery set.
2. **The sleeve ledger books multi-leg entries from PER-LEG
   `limit_price_cents`** (`options_sleeve.py`, the `else: price_cents =
   int(leg.get("limit_price_cents") or 0)` branch), while an mleg order carries
   a NET package price. The producer's trade-log writer must therefore emit a
   per-leg price allocation, or every multi-leg entry books at 0 and is skipped
   as invalid. Sign handling itself is already correct (`signed_qty = book_qty
   if side == "buy" else -book_qty`), but it has only ever been exercised on
   long legs — 51 of butterfly's 52 orders were buys — so a credit spread is
   the first real test of that path.

### 1.4 The orchestration was never started

ADR-023 Phase-4's design is one systemd instance per arm. Measured:

```
sibyl-strat@.service          disabled   <- ZERO instances ever started
                                            (0 loaded units; 0 journal mentions across July)
sibyl-strat-returns.timer     enabled    <- running
sibyl-options-sleeves.timer   enabled    <- running
```

### 1.5 The one engine that runs is latched

`sibyl-dx-paper.service` is active, reads `configs/paper_alpaca_delta_hedge.toml`:

```
killed:       true
reason:       "pre-flight: 2 unaccounted startup positions"
total_orders: 0
cycle_count:  390
```

Open as #1848. Note the reason is **unresolvable by design** on a shared
account: every arm's positions are "unaccounted" to every other arm.

### 1.6 Prior art — the same shape, twice

The Phase-4 runbook records that the predecessor units
(`sibyl-dx-paper-{iron-condor,vol-arb,earnings-straddle}`) were "previously
NEUTERED by a multi-line instruments parse bug (traded a bogus `[`
instrument)". They were disabled during the seed wave and replaced by a
template that was then never started. **Replacing units with more units did not
produce a trade.**

---

## 2. Panel verdict (7 legs, high effort, 2026-08-17)

**Unanimous on the root cause:** this is a DESIGN failure, not a language or
engine failure. There is no point in the system where reality is compared to
intent. Every seam — config→engine, engine→broker, broker→accounting,
orchestration→measurement — trusts its input. Four ordinary bugs each passed
silently through an unvalidated boundary.

Kimi put it best: *"you don't have a code-quality problem; you have a silence
problem. The parts that failed loudly were handled in 8 days — the kill
criteria work. The parts that failed silently ran for a month."*

**On the architecture — 6 of 7 say the per-arm/shared-account split IS the
problem.** One broker account cannot host N independently-sizing processes:
there is one equity number, so "sleeve independence" is a fiction unless it is
a ledger inside the producer. It generated BOTH catastrophic modes — the sizing
blowup and the unresolvable reconciliation latch. Also: measurement had
*concrete* units (someone ran `enable`) while production had a *template*
requiring an instantiation step nobody ran. A single concrete unit cannot be
"mostly enabled".

**On rewrite — 5 of 7 say replace the producer** (Python, where the measurement
layer already lives). Kimi dissents usefully: build the verification spine
FIRST, because *"a rewrite without it just produces a new,
differently-unverified system"*. Mistral alone says just start the 11 services —
rejected: that is precisely what blew up two sleeves in 8 days.

**Unanimous: do NOT pre-register Wave-3b now.**

---

## 3. The plan

Sequenced so that each step is verifiable before the next. Kimi and the rewrite
camp agree on the ORDER; they differ only on whether the OCaml engine is
retired afterwards, which this plan defers until evidence decides it.

### Step 0 — void the current campaign, in writing
The 40 accrued days are dead for gating. Record it as an ADR-023 addendum. Do
not pre-register Wave-3b membership. *(Nothing to build.)*

### Step 1 — the verification spine (required under EVERY scenario)
- **Smoke trade at startup.** A producer's first action is one minimal paper
  order, polled to fill, confirmed present in BOTH the broker's order history
  and `options_trades.jsonl`. Any step fails ⇒ exit non-zero, sleeve NOT marked
  healthy. This alone would have caught every failure above on day one: the
  never-started arms (no smoke trade), the percent bug (an 800%-sized order),
  the `[` parse bug (unresolvable instrument), the latch (non-zero exit).
- **Attested rows.** The returns writer refuses to write a NAV row without a
  fresh producer heartbeat. A flat NAV with a live producer attesting "no
  position, no orders" is valid; **pinned-at-seed with no producer is rejected
  at write time**. The phantom rows looked real because there was no provenance
  field to be absent — add one.
- **Roster↔liveness join.** Campaign membership must equal running producers.
  Nearly free, and it flags 9 of 11 arms instantly.
- **Promote the two existing monitors from dashboards to GATES.** The
  producer-liveness and degenerate-output checks built 2026-08-15/17 already
  diagnose this correctly. Zero mark-delta AND zero orders over the window must
  make an arm **ineligible**, not merely flagged.

### Step 2 — one producer, one arm, one fill
One process, one systemd unit, one config, ONE arm. Sleeve capital hard-coded
at $10,000; **broker equity may only reduce permissible size, never increase
it**. A defined-risk structure with a computable max loss, asserted against the
sleeve base *in the order path* before submit — because config parsing will be
wrong again someday. Success is not "the service is active": success is **a
fill in `options_trades.jsonl` and a NAV ≠ 1,000,000c in the same session**.

### Step 3 — five green sessions, then ONE member
The arm must produce a fill or an explicit coded `no_trade` reason on 5
consecutive sessions with the spine green. **First trade becomes a
prerequisite for campaign registration** — never again commit a 30-day window
to an arm that has not traded. Then register Wave-3b with that single member
and start its clock.

#### Step 3 status, 2026-08-17: the spine works; the FLOOR may be unreachable

The producer ran unattended on gmk, end to end, and recorded a correct session:

```
spy_put_credit_spread: credit 59c below the 60c floor — declining
session spy_put_credit_spread 2026-08-17: GREEN (no_trade/no_signal)
exit 0
{"session_date":"2026-08-17","arm":"spy_put_credit_spread","status":"no_trade",
 "reason":"no_signal","filled_qty":0,"max_loss_cents":0,"green":true}
```

**But look at the number.** Three live evaluations, one afternoon:

| time (ET) | credit offered | floor | result |
|---|---|---|---|
| ~13:20 | 43c | 60c | declined |
| ~15:03 | 48c | 60c | declined |
| ~16:15 | **59c** | 60c | declined by ONE CENT |

Registration requires **≥1 verified fill**. If the market keeps offering 55–59c
on a $5-wide SPY put vertical at 3% OTM / 25–50 DTE, the arm accrues five green
`no_signal` sessions and **still cannot register** — a perfect liveness streak
with no trading record, which is precisely the state `evaluate_registration`
exists to refuse. The gate would be working correctly and the campaign would
still be stuck.

The 2026-08-17 panel anticipated the mechanism. Asked whether the rule starves
the campaign of fills, three legs blamed strike selection; kimi disagreed and
named the real lever:

> *"the real starvation lever is `MIN_CREDIT_CENTS`/OTM fraction, not strike
> selection."*

Today's data supports kimi.

**NOT CHANGED, and that is deliberate.** `MIN_CREDIT_CENTS = 60` is a
pre-registration parameter. Lowering it because it was just watched to miss by a
cent is exactly the p-hacking the frozen-protocol discipline exists to prevent —
the same move as lowering it to manufacture a session-zero fill, which was
declined earlier for the same reason. Three observations from one afternoon is
also thin: 60c may clear on a higher-vol day, and ~7.3:1 risk/reward at the
floor is already generous rather than tight.

It is an OPERATOR decision for §9 amendment #2, which must be written before
registration regardless. Deciding it there — citing these three observations,
before more data exists to fit to — is honest. Deciding it in three days after
watching five near-misses would not be.

### Step 4 — add arms in-process, one at a time
Each new arm is a module inside the same process with its own ledger, not a new
systemd instance. Each passes the spine before it accrues.

### Step 5 — decide the engine's fate on evidence
If making the OCaml engine multi-arm + heartbeat-emitting is a bigger lift than
writing the arm in Python, retire it. That decision is cheap once the spine
exists, and expensive to guess at now.

---

## 4. A gate-definition problem this exposed

**M2 as written is weak.** ADR-026 requires "≥30 daily net-of-cost return
rows". A dormant arm accrues 30 flat rows perfectly well — the criterion is
satisfiable by an arm that has never traded, which is exactly the state 8 arms
are in today. The protocol's §4 evaluability separately requires nonzero
variance, so such a campaign would satisfy the release gate and still be
non-evaluable at the look.

Proposed (panel-endorsed) redefinition: **≥30 ATTESTED rows AND ≥1 verified
order in the window, per arm.** Changing a gate deserves scrutiny — this is a
tightening that closes a hole, made BEFORE the evidence it would judge exists,
which is the honest time to do it.

---

## 5. What this means for 8/19

Nothing, and that is the point. M1 (the decision-look artifact) is on track and
unaffected. **M2 was never going to be met by 8/19** — it needs 30 observation
days from a producer that has placed zero orders in a month. The look date is
not an accrual date.


---

## 6. The same disease in M4 (found while writing this, 2026-08-17)

M4 was believed to be "accruing toward n=100, ~2-3 weeks away". **It is at
zero and cannot accrue.** Measured:

```
$ scripts/check_mlb_live_secondary.py --baseline market --n-target 100 ...
  candidate: mlb_20260809 v0 — 0 pre-game forecast GAMES (from 0 settled rows)
  paired window: first 0/100 games with a usable market quote
  VERDICT: INSUFFICIENT_N — only 0 paired settled events
```

The alpha ledger shows MLB's last row on **2026-08-08** — the exact day
`mlb_20260712` was revoked after failing its look-1 verdict:

| domain | rows | settled | last row |
|---|---|---|---|
| crypto | 1,608,751 | 1,600,390 | 2026-08-17 |
| equities | 6,662 | **0** | 2026-08-11 |
| nfl | 6,265 | **0** | 2026-07-08 |
| economics | 4,259 | 820 | 2026-08-17 |
| weather | 3,763 | 3,695 | 2026-08-17 |
| **mlb** | 1,283 | 1,283 | **2026-08-08** |

The mechanism, from `sibyl-paper-mlb`'s own journal (active, cycle 583,
scanning real contracts):

```
Quality gate BLOCKED: confidence=0.0 not > floor 1e-06
  (uninformed / starved / malformed prediction) (score=0.50)
```

`score=0.50, confidence=0.0` is the starved stub. The model was revoked, so
`get_production("mlb")` returns None, the predictor emits the stub, the quality
gate correctly blocks every contract, and nothing reaches the ledger. **The
daemon is active and produces nothing measurable** — the same shape as
dx-paper, in a different subsystem.

And the promotion path that would restore a production model is not stuck; it
is correctly refusing:

```
$ sibyl model auto-promote mlb --dry-run
  candidate=mlb_20260817_080000  incumbent=mlb_20260809
  Δacc -0.0327 (bar +0.0100)   ΔAUC -0.0198 (bar +0.0150)
  promote=False  reason='held'
```

So **M4 is blocked on MODEL QUALITY, not on plumbing or calendar.** Today's
candidate is materially worse than the incumbent on both gate metrics. This
revises M4's estimate from "early-to-mid September" to **unknown** — it needs
an MLB model that clears +0.01 accuracy and +0.015 AUC, and daily retrains are
currently producing worse ones.

Note what is working correctly here and should not be "fixed": the quality gate
blocking a starved prediction, and the promotion gate holding a worse
candidate. Both are doing exactly their job. The failure is upstream of them.

**Consequence for v1.1:** M2 is blocked on a producer that has never traded,
and M4 is blocked on a model that does not yet beat its incumbent. Neither is
calendar-bound in the way the roadmap assumed, so neither has a defensible date
until its blocker moves.
