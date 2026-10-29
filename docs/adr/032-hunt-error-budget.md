# ADR-032: The hunt's error budget: one α per domain-window, charged before the read

**Status:** Accepted (operator, 2026-10-19). Panel repairs from review rounds 1–3 are marked as such (Notes on provenance). Amended 2026-10-24 (operator): forward P&L is stored, hidden from the generator (see the Amendment section). Amended 2026-10-29 (tau, #2748): a crypto validate row's `holdout_read`, and a charge committed before a window's first PASS keeps its look (see Amendment 2026-10-29). Amended 2026-10-29 (tau): the crypto rule regime, a date boundary plus a per-market rules-text check (see Amendment 2026-10-29 (b)). Amended 2026-10-29 (operator): the crypto holdout's exposure is kept, disclosed, and confirmed forward; the generator is barred from naming it (see Amendment 2026-10-29 (c)).
**Date:** 2026-10-19
**Supersedes:** nothing. **Related:** ADR-021 (measurement-first), ADR-023 (falsification bar), ADR-026 (v1.1 readiness; the v1.2 amendment in #2600 defines the promotion bar this budget feeds), ADR-031 (assert against reality)

> Operator decision, verbatim: "yes to NFL props ammendment, yes to error budget ADR"
> (2026-10-19 11:42 EDT, in the PM session's transcript `38033ae2-1f0c-44a9-b2a9-790a205c7faf`; recorded in PLAN §12 as the answer to §10.3.)

## Context

The 2026-10-19 alpha-hunt plan (`.claude/handoff/2026-10-19/rsi_hunt/PLAN.md`) turns idea generation into a loop. Many agents propose hypothesis specs (`hunt-spec-1`), SQL screens kill most of them, and the survivors are validated on a holdout window and then given one forward look. A loop like that is a multiple-testing machine. Every spec reads the **same** holdout rows, specs are edited and resubmitted, and an agent that is told *why* a spec failed can tune the next one to the holdout. Without a budget, the loop will eventually report a PASS whatever the truth, and nobody will be able to say how many tries it took.

Two facts make this concrete:

- **The tests are dependent.** Specs in one domain share the same clusters (a weather date, an NFL game). Any correction that assumes independence understates the error rate.
- **The data is small.** An 80% lower bound at 20 clusters is a coin flip at the payoff SDs we see (22–50¢ per contract). The power table (the Power section below) shows that most statistical cells cannot detect a 3¢ edge this season at all. A budget that ignores power just spends α on tests that cannot pass.

## Decision

### 1. What is guaranteed, and the two schedules that guarantee it

**The claim.** In each domain-season, P(any false promotion) ≤ 0.05, family-wise and under arbitrary dependence, provided each charged test's true size is within its §9(c) check tolerance (§9(c) states this assumption). The guarantee is **per domain-season**: across domains the nominal bound is (number of active domains) × 0.05.

**Forward schedule: the claim.** A promotion needs a passing forward look, and a forward look reads only data that did not exist at its charge. The *j*-th forward charge to commit in a (domain, season) is tested at

  β_j = 0.05 · 6 / (π² j²)

so β₁ = 0.0304, β₂ = 0.0076, β₃ = 0.0034, and Σ₁..₁₀ β_j = 0.0471. **A domain-season's forward family retires after its 10th forward charge.** The tail of 0.0029 is forfeited, as for a window. This alone carries the season guarantee, however many holdout windows are opened. It is valid under **arbitrary dependence** (online Bonferroni), because every spec reuses the same rows. *(Panel repair to PLAN §5; see Notes on provenance.)*

**Season identity.**
- `season` is an **operator-recorded identifier** per domain, recorded together with that domain's season clock. It is never derived from a window id, and never equal to one.
- At most one season per domain is open at a time.
- A new season opens only by operator record, and only after the previous season's clock has passed.
- For NFL, the season is the `games` season.
- A forward charge whose `season` is not the domain's open season does not commit (fail-closed). A fresh season string therefore cannot restart j at β₁.
- The operator may record a domain's season and clock without opening a window.

**Validate schedule: selection.** Each domain's holdout window has a total false-pass budget **α_w = 0.05**. The *i*-th validate in that window is tested at

  α_i = 0.05 · 6 / (π² i²)

so α₁ = 0.0304, α₂ = 0.0076, α₃ = 0.0034, α₅ = 0.0012 and α₁₀ = 0.0003. A validate PASS is a **selection result, never a claim**: it decides which spec earns a forward look. The window's validates are family-wise bounded by Bonferroni (§9(c) states the arithmetic).

**The live test.** It is a cluster bootstrap-t (not percentile) with B ≥ 10,000/α resamples at the charged level α. It is one-sided, with H₀: mean net payoff per cluster ≤ 0 in the spec's declared direction. For a near-riskless rule (§6) it is instead a one-sided Clopper–Pearson bound on the wrong-direction rate. The cluster is the game (NFL) or series × target date (weather), and rows inside a cluster are summed. A weather event's cells are one exposure unit (`.claude/rules/kalshi-betting.md` rule 4). The payoff is `100·outcome − ask − kalshi_fee_cents(ask, size)/size − 1¢` at the spec's declared size, with the fill at the **next** snapshot's ask.

**Domains and dates.**
- **The domain set is closed.** It is exactly these eight `research_verdicts.domain` strings: `crypto`, `economics`, `equities`, `futures`, `mlb`, `nfl`, `nhl`, `weather`. The source is `VALID_DOMAINS` in `src/sibyl/cli/__init__.py:99` and `DOMAINS` in `src/sibyl/doctor/probes/state.py:66` at `fc9e0a1e8`; the two lists are identical.
  - The column itself is unconstrained TEXT. The live table also holds `rstrat`, 117 of 315 rows on gmk at 2026-10-19 17:32:44Z (`SELECT domain, count(*) FROM research_verdicts GROUP BY domain`), all R-strategy verdicts, and that is **not** a hunt domain.
  - The hunt writer refuses any other string. Adding a domain is an amendment to this ADR, so nobody can mint α by inventing a domain.
- **Split dates per domain.** Each domain's TRAIN / holdout split is declared in the window's opening record (§3), not per spec. A pass in one domain spends nothing in another, and dates are never shared across domains' windows.

**One validate per fingerprint.** The fingerprint is the canonical serialization (sorted-key JSON, formatting excluded) of every field that can change a trade: signal, side, size, fee model, filters, cluster key and window id. Any edit to one of those fields makes a new fingerprint, which is charged again. A formatting-only edit does not.

### 2. The charge is written at freeze, before any read, and cannot be lost

**When.** The ledger row that charges α_i is written **at freeze**, and the row that charges β_j at registration for the forward look. n is computed at the α the committed row records. Every forward unit accrues after the charge, so "before the read" holds by construction for forward looks. A validate whose charge did not commit does not run. A validate that crashes after its charge still counts. An unread charge is never released.

**Atomic slots.** The slot identity is the row's `idempotency_key`:
- `hunt-charge:{domain}:{window}:{i}` for validates;
- `hunt-fwd:{domain}:{season}:{j}` for forward looks.

These rely on the existing `UNIQUE (idempotency_key)` constraint. A duplicate insert returns `None` from `insert_verdict_on`, meaning the slot is taken and the writer returns to step 1 of the freeze order below with the next slot. The test's α is read from the committed row, never from the writer's own count. The fingerprint-once rule and the 10-slot retirement are checked in the same transaction, which is SERIALIZABLE or holds an advisory lock: on (domain, window) for validates, and on (domain, season) for forward looks.

**The freeze order (normative).**
1. Under the lock, take the candidate slot: the next *i*, or the next *j*.
2. Compute n and run §6 and §9(d) at that slot's level. A pre-computed result may be reused only if it was computed for that same level.
3. If the spec is refused, no charge row is written and the slot is not consumed.
4. If the spec is admitted, the charge commits in the same transaction.
5. If the slot collides, go back to step 1 with the next slot.

For any forward look, "freeze" means its registration, and the level is β_j. A spec that passed validate is **re-sized at β_j and re-checked against §6 at registration**. If it is undecidable at that level, it is refused and no charge is written.

**Strict writes, fail-closed reads.** The existing `research_verdicts` paths are fail-soft by design:
- `write_verdict` logs and returns `None` on a ledger error (`src/sibyl/research/verdicts.py` module docstring);
- `recent_failures` returns `[]` when the archive is unreachable (`verdicts.py:434-442`).

A budget computed through either path would read "0 spent" on a database error and re-issue α₁. That is a full budget reset caused by a hiccup. So:
- charges are written only through the strict `insert_verdict_on` (`verdicts.py:209`, "NOT fail-soft: any error raises");
- the budget read is **fail-closed**: an unreadable ledger means no validate and no forward look, never "0 spent".

**The holdout firewall.**
- The operator declares a window's holdout date range when opening it.
- Any read of rows in that range outside a charged validate is a violation. It retires the window as ABANDONED with `reason_code = 'HOLDOUT_EXPOSED'`, and the window's α is not refunded.
- At window open, the holdout range must be disjoint from every date already read by a committed charge. While a window is open, no forward look reads a row in its holdout range. This is checked at window open and again at charge time.
- Screens and the harness apply a TRAIN-only date predicate.
- Enforcing this with a database role, for humans and agents with psql access, is a deferred infrastructure follow-up.

### 3. Windows: opened by the operator, retired after 10 validates or the first PASS

**Opening.** The operator opens each window and records:
- its holdout date range, which is the TRAIN/holdout split (`bar.window = {start, end}` on every validate charge row);
- the domain's season and season clock (§1). These are recorded once per domain-season: by the operator's season record (§1), or by the first window of the season if none exists yet. Later windows reuse them.

A window's range must be disjoint from, and later than, every prior window in the domain. This is checked at charge time.

**Retirement.** A window closes after its 10th validate or its first PASS. Σ₁..₁₀ α_i = 0.0471, and the unspent tail of 0.0029 is forfeited at retirement. A new window means new, later dates that no spec has seen.

### 4. Every non-PASS reveals one bit

**One value.** Every non-PASS hunt result is written and shown as **one indistinguishable value**: `outcome = 'FAIL'` with the one fixed `reason_code = 'HUNT_NON_PASS'`. This covers a FAIL, an INSUFFICIENT, a crash and a forward shortfall alike. Choosing `FAIL` keeps the rows visible to `recent_failures`, which reads `outcome IN ('FAIL', 'ABANDONED')` (`verdicts.py:415`); it sees the one value and nothing else.
- The cause is not stored on the row.
- The cause is not shown to any hunt-facing reader (the proposer, the agents, the dashboard, `recent_failures`) before the window retires (for a validate) or the domain-season's clock passes (for a forward look). A post-retirement audit recomputes it from the frozen spec.
- No lower bound, effect estimate, n or per-cluster detail is stored on a non-PASS row, in any column. Runtime and B are not reported either. These details are revealed only on PASS.

The cost is debugging. A crash looks like a FAIL until the window retires (for a validate) or the domain-season's clock passes (for a forward look). The deliberate price is that an INSUFFICIENT, or a crash on an empty filter, can depend on the holdout rows, so a distinct code would be a second data-dependent bit.

**Where the bit flows.** It applies everywhere a result flows: the proposer, the agents, the operator's dashboard, and **the archive itself**. `recent_failures` (`verdicts.py:390-404`) hands `outcome`, `reason_code` and `stage` per failed fingerprint to the weekly synthesis, which proposes ideas, so that reader sees only the one value. Audit after retirement recomputes from the frozen spec.

**Why one bit makes the union bound exact.** A window retires at its first PASS, so the only history in which the proposer chooses the *i*-th spec is the one in which all *i* − 1 earlier outcomes were the single non-PASS value. The *i*-th spec is therefore a function of the proposer's strategy, not of the holdout data. Adaptive re-specification cannot raise the error rate, *provided* nothing but the bit leaks. That proviso is why this section is normative.

### 5. The forward look: one fixed look at β_j

A spec that passes validate, or a forward-only spec (one whose data has already been seen, so it skips validate), gets one fixed forward look:

- it is charged β_j at registration, which is its freeze (§2);
- n is fixed **at freeze**, from the spec's `detectable_effect` table at the forward charge's β_j, never from the in-sample effect, because a winner-selected effect is biased upward. A spec that passed validate is re-sized at β_j and re-checked against §6, not carried over at its α_i;
- a forward-only spec's **single** test is this look at β_j;
- a failed forward look is final. There is one forward look per fingerprint per (domain, season), and the forward fingerprint excludes the window id. A re-registration with a changed fingerprint is a new, charged look;
- if n has not accrued by the domain's season clock, the look records the single non-PASS value (§4). The β_j is spent and the look is never rerun;
- any spec, validate-PASS or forward-only, whose domain-season forward family has retired (§1) gets no forward look and no charge. It is recorded as `ABANDONED`, `reason_code = 'FORWARD_FAMILY_RETIRED'`.

### 6. A spec with no decidable n is refused at freeze

Every spec carries a `detectable_effect` table. For its unit of independence it records the measured payoff SD, the candidate slot's level (§2; it becomes the committed α only if the spec is admitted) and 80% power, the n needed for its target, and the date that n will be reached at the measured accrual rate. **A spec whose table has no decidable n before its data or season ends is refused at freeze.** It spends no α, and it goes to the graveyard with reason `UNDECIDABLE_AT_FREEZE` and the table attached.

The refusal is mechanical, and the freeze check is **the only door**. A table that only lists effects says nothing on its own, since a 10¢ effect is decidable on almost any row with live data. So the rule is made concrete as follows:

- **The spec declares a target effect, and the target is capped twice.**
  - *Plausibility:* target ≤ min(5¢ per contract, 0.5 × the TRAIN estimate). The estimate is computed on TRAIN only, and the target is never the winner-selected effect.
  - *Feasibility:* target ≤ the contract's maximum net margin, 100 − p − fee − 1 for a buy at p. A rule whose margin cannot carry the target (a 96–99¢ NO cannot carry 5¢) is a near-riskless rule and uses the Clopper–Pearson n instead.
- **n counts only unseen units.**
  - For a validate, n counts the unseen units inside the window's holdout range. Those rows exist at freeze and are unseen because of the firewall (§2).
  - For a forward look, n counts the units that accrue after its charge, up to the season clock.
  - Data already seen, by anyone, never counts toward a decidable n.
- **The season clock is per domain and comes from a recorded source.** For NFL it is the latest scheduled kickoff in `games`. For any other domain it is the clock in the domain's season record (§1).
- **The cluster floor applies:** a claim needs at least 50 independent units, even when the normal-approximation n is smaller.
- The spec is refused if n(target, the candidate slot's level) exceeds the unseen units available to it: the window's holdout units for a validate, and the units that accrue by the season clock for a forward look.

**Clopper–Pearson rules are perfect-rule admissions.**
- A near-riskless rule is admitted at its 0-failure n only if its TRAIN wrong-direction count is 0.
- Its table records the admission as a **perfect-rule admission**, with its power at a declared alternative failure rate p_alt. For example, at 90¢ with n = 42 and p_alt = 4%, the power is 18%.
- The 0-failure n is the n at which a perfect rule can pass, not an 80%-power n. Requiring 80% at p_alt > 0 (about 269 at 90¢) would refuse every such rule, so this ADR discloses the power and does not gate on it.

### 7. K counts charged specs

Wherever a tournament deflates for multiple trials, **K is the number of specs in the family with a committed charge row** (§2). Freeze refusals and screen kills are excluded; they appear in the "k of n screened" graveyard reports instead. This keeps K tied to α actually spent, so dummy specs cannot inflate it.

The precedent is `WeatherTournament._effective_n_trials` (`src/sibyl/research/tournament.py:3475`), which counts what the family has registered rather than what is concurrently active. The base method at `tournament.py:1172` counts concurrent specs and is clamped, so it is not used for hunt families. `DSR_TRIALS_CAP` (`tournament.py:145`, 500) bounds what reaches the deflation, as in the precedent. The ledger's own count of K stays uncapped.

### 8. The ledger is computed, never kept by hand

The budget ledger is **computed** from `research_verdicts` rows with `subject_kind = 'hunt_spec'`, grouped by (domain, window) for validates and (domain, season) for forward looks. The table is append-only, with row-level UPDATE/DELETE and statement-level TRUNCATE triggers (`migrations/versions/063_research_verdicts.py`), and `idempotency_key` is UNIQUE. So nobody can reset the spent α, and a replay cannot double-charge.

Implementation note (the schema was checked at origin/main `fc9e0a1e8`):

- `subject_kind` and `stage` are both `TEXT NOT NULL` with no CHECK (063 lines 53 and 61). The only later migration that mentions the table is 072, and only in prose. So `'hunt_spec'` and the charge stages need no migration.
- There is one writer constant, `subject_kind = 'hunt_spec'`, and the ledger filters on that literal exactly. A test asserts that no other hunt-like `subject_kind` exists (`ILIKE '%hunt%'`).
- `outcome` **is** constrained to `PASS | FAIL | INSUFFICIENT | ABANDONED`, and a charge has no outcome yet.
  - **Default encoding:** the charge is its own row, with `stage IN ('validate_charge', 'forward_charge')`, `outcome = 'INSUFFICIENT'` and `reason_code = 'BUDGET_CHARGED_PRE_READ'`. Its `bar` holds `{alpha, slot, window}` on a validate charge and `{alpha, slot, season}` on a forward charge.
  - The result is a second row (`stage = 'validate'` or `'forward'`) whose `reason_detail.charge_verdict_id` points at the charge.
  - A migration that adds `'CHARGED'` to the CHECK is an implementation choice.
- These invariants hold under either encoding:
  - the ledger counts rows by `stage IN ('validate_charge', 'forward_charge')`;
  - every other outcome count and reader excludes the charge stages. Today `recent_failures` / `_SELECT_FAILURES` (`verdicts.py:390`) read by outcome;
  - a charge row is never retryable;
  - **a PASS binds to its charge.** A result row promotes only if `reason_detail.charge_verdict_id` names a committed charge row of the same fingerprint, and the test used that row's `bar.alpha`. Otherwise the row is a protocol violation, never a promotion.

### 9. The machinery is calibrated before any result counts

No hunt result counts until these controls pass on the current code:

- **(a) Venue identity:** a spec whose signal is the market mid makes 0 trades and FAILs.
- **(b) Oracle:** a spec that reads the settlement verdict PASSes.
- **(c) Per-test size check.**
  - Null outcomes are *boundary nulls*: Bernoulli(p\*), with p\* set so the net EV is exactly 0, plus a shared game- or date-level latent factor. Shuffled verdicts and permuted signals are not used, because both manufacture or suppress fake edges in the tails.
  - At every level α that a window or forward family charges, the check runs **reps = max(2000, ⌈2000/α⌉)** boundary-null replications at the spec's declared n, using the live validator's own B.
  - It passes if the observed size is ≤ **α · (1 + 2/√2000)**, i.e. α plus two standard errors at that rep count.
  - A result charged at α_i or β_j counts only after the check has passed at that level **and at the spec's declared n**, using the same test statistic, B, cluster key and payoff. The cache key is therefore (α, n, B, cluster definition, payoff), never α alone. A pass at one (α, n) does not certify another, unless PR1 argues why it does under the cheaper-check clause below. The check may be computed lazily.
  - The check at 0.05 is a smoke test, not a certificate. 0.05 is never a charged level, and bootstrap-t distortion grows in the tail, so a pass at α₁ does not certify α₃.
  - The window is bounded family-wise by Bonferroni: Σ₁..₁₀ α_i · (1 + 2/√2000) = 0.0471 × 1.0447 = **0.0492 ≤ 0.05**.
  - The forward family, capped at 10 charges (§1), is bounded the same way: Σ₁..₁₀ β_j · (1 + 2/√2000) = **0.0492 ≤ 0.05**. Without the cap it would be 0.05 × 1.0447 = 0.0522.
  - Both bounds treat a passing check's tolerance as the test's size. The check is a Monte Carlo acceptance rule, not a proof of the true size.
  - This ratifies the PR1 harness design, which **replaces** PLAN §5(c)'s replicated-window simulation. That simulation cannot certify 0.05 in either direction: with 200 window replications, a procedure whose true FWER is 0.05 fails it about 44% of the time.
  - A cheaper sufficient check for the tail levels is allowed if PR1 argues why it suffices: for example, null p-value uniformity on [0, α₁] at the declared n. At α₃ the plain rule is 592,177 reps, each containing a bootstrap.
- **(d) Planted edge, the simulation twin of §6.** The spec's own capped target effect, planted at its declared n, is recovered in ≥ 80% of replications at the candidate slot's level. If it is not, the spec is refused at freeze, with no charge written (§2).
  - §9(d) uses the live test of §1: the same statistic, B, cluster key and payoff.
  - For a **perfect-rule (Clopper–Pearson) admission**, §9(d) instead plants a 0-failure rule at the declared n and requires it to pass. Its power at p_alt is disclosed (§6), not gated. §9(d) therefore never refuses what §6 admits.
  - A separate machinery-wide planted check, at a calibration n that the harness chooses, may also run. It blocks all results, not one spec.

## Power: what the budget can and cannot decide (snapshot, 2026-10-19)

A power analysis was run on 2026-10-19 against gmk with read-only SELECTs and verified by an independent re-computation. The full tables, queries and scripts are in the handoff folder `.claude/handoff/2026-10-19/power/` (`POWER.md`), outside the repo.

**This is a dated snapshot, not a rule.** The freeze check (§6), evaluated at freeze against `games` or the recorded clock, is the only door. For example, the "knife-edge" verdict in the H3 ≥ 3-ladders row means admission only if the clock starts by about 10-21, and the freeze check decides it, not this table.

Key results, at α₁ = β₁ = 0.0304 and 80% power, counting forward units only. A row's verdict holds as the first charge in its family. At the second slot (0.0076) the required n grows by about half: 125 → 180 for H4 one-cell, a ratio of ≈ 1.44. The normal-approximation ratio is (2.43 + 0.84)² / (1.875 + 0.84)² ≈ 1.45, and Clopper–Pearson gives ln 0.0076 / ln 0.0304 ≈ 1.40.

| Row (PLAN §7) | Unit | Needed for its target | Available by season end | Under §6 |
|---|---|---|---|---|
| H5 weather partition coherence | complete partition pass | count kill, no α | 0 of 776 passes are net arbitrage | exempt (already dead) |
| H4 NFL cheap-tail YES, every cell | game | 50 (the cluster floor; normal approx. 6) | ≤ 179 games | admit (about 3.3 weeks) |
| H4, one cell per game | game | 125 | ≤ 179 | admit as slot 1 only (slot 2 needs 180) |
| H1 dead-cell NO, 96¢ or size 10 | series × date | 128–204 (Clopper–Pearson, 0 failures) | 315 (5 series) | perfect-rule admission; the margin is ≤ 2.7¢ |
| H1 dead-cell NO, 97¢ size 1 | series × date | 348 | 315 | refuse |
| H1 certain-YES, 90¢ | series × date | 42 (Clopper–Pearson) | 26 on 5 series | refuse on 5 series |
| H3 NFL thin rung, 1 ladder per game | game | 494 | ≤ 179 | refuse |
| H3, ≥ 3 independent ladders | game | 173 | ≤ 179 | knife-edge; decided by the freeze check |
| H2 weather terms mismatch | boundary day | 598 | 16–137 | refuse (even 10¢ needs 150) |
| Weather generic, mid bands | series × date | 271–600 | about 246 per band | refuse |
| Weather generic, tail bands | series × date | 50–164 | 208–376 | admit |
| Economics, crypto (as is), equities | release / hour / day | 473 / — / 2,062 days | 9 / 0 / 58 | refuse |

Since the snapshot was taken, H1 has been killed on its own evidence: 0 of 50 latency triggers were tradeable, because the market reprices before the METAR observation (`.claude/handoff/2026-10-19/hunt_h1/H1_RESULT.md`). The rows stay as a record of what the rule would have done.

## Consequences

- **Most statistical cells will be refused at freeze this season.** That is the intended effect: the budget is spent only where a PASS is possible. The ideas still go to the graveyard, with their detectable-effect table as the reason.
- **Slot order matters.** α₁ and β₁ are each 61% of their budget, and slots are first-come at freeze. Which specs are admissible therefore depends on the order in which they are frozen, and a second NFL forward look in a season runs at 0.0076, so it will usually be refused.
- **Each domain-season gets at most 10 forward looks.** The forward family retires at its 10th charge, and the 0.0029 tail is forfeited. A spec that arrives after that is recorded as `FORWARD_FAMILY_RETIRED`, with no charge. In practice the cap never binds before α runs out: at β₁₁ ≈ 0.00025, no row in the power table is decidable.
- **The cheap path is structural.** Zero-α SQL kills (crossed rungs, partition sums) and perfect-rule Clopper–Pearson admissions are what this budget can afford, and the hunt should rank them first.
- **A non-PASS teaches the proposer almost nothing,** by design. Ideas have to come from mechanism and data packets, not from holdout feedback.
- **Windows are a scarce, dated resource,** opened by the operator. Running out of α is a real outcome recorded in the ledger, not something to work around.
- **The budget is auditable from one table.** "How many tries did this PASS take?" is a `SELECT` on `research_verdicts`.

## Amendment 2026-10-24: forward P&L is stored, hidden from the generator

> Operator decision, verbatim: "Store it, hide from generator" (dro, 2026-10-24, relayed by the PM session).

**What it changes.** §4 says, for every non-PASS row: "The cause is not stored on the row." (line 102), and "No lower bound, effect estimate, n or per-cluster detail is stored on a non-PASS row, in any column." (line 104). §4's "Where the bit flows" (line 108) puts "the archive itself" inside the one-bit rule. The code carries the same rule as A13 (`hunt.py`'s `NOT_PASSED` and `_not_passed_row`; `hunt_packets.py`'s graveyard digest). For a **forward look only**, that rule becomes **stored, but excluded from generator-facing reads until the clock**:

- **Stored.** Every forward verdict row whose look completed its computation (a PASS, a FAIL or a shortfall) records the look's own accounting in `reason_detail`: `gross_cents`, `fee_cents`, `slippage_cents`, `net_cents` (exact integer cents, with `gross − fee − slippage = net`), `n_trades`, `n_clusters`, `n_contracts`, `mean_net_per_contract` (an exact fraction, as a string) and `extract_sha256` (the v4 extract's sha256, which makes the number reproducible; null for a non-v4 source). It also records `pnl_computed: true`. The fee is the one `kalshi_fee_cents(ask, size)` that the look's fills already carry; it is never recomputed. A crash, meaning any path where the look did not complete, records `pnl_computed: false` and no P&L field. That keeps a crash distinguishable from a computed FAIL **in the archive**. No lower bound, effect estimate or per-cluster detail is stored on a non-PASS row: the stored figures are totals.
- **Hidden.** Every generator-facing reader projects an allowlist (`verdicts.GENERATOR_REASON_DETAIL_FIELDS`: `generator_fingerprint`, `window`, `holdout`). These are properties of the spec or of an operator record, the same whatever a look did, and the readers never pass `reason_detail` whole. The P&L fields and `pnl_computed` reach a generator-facing reader only for a **released** row. A generator-facing reader is the proposer, any agent prompt, `recent_failures` and its weekly synthesis, the packet's graveyard, and the hunt cycle's prompts. The operator's own reads may see the fields **immediately**: ledger SQL, the hunt's ledger readers and **dashboards**. Operator decision, verbatim: "you and the dashboards see it immediately" (dro, 2026-10-24, relayed by the PM session). For a forward look's P&L this **supersedes** §4's listing of the operator's dashboard as hunt-facing (line 103) and inside the one-bit flow (line 108): a dashboard is operator-facing and may show the P&L before the clock. Only generator-facing paths are restricted. No dashboard reads hunt rows at this commit. Whatever renders a dashboard's content into a generator-facing input is generator-facing and projects the allowlist.
- **The clock.** A row is released only when its season's `season_open` record has a `clock_end` **strictly before** today in America/New_York (`hunt.pnl_released`; the hunt's day basis `KALSHI_ET`). A season is open through its clock day (`open_season_of` keeps `clock >= today`), so the clock day itself is not released. A row is **never** released for a forward-only season (`forward_only: true`, `clock_end` null): that season's clock never passes. The rule fails closed: a missing or unreadable season record, a season the charge does not name exactly once, or a malformed clock means not released. A reader finds the season through the verdict's `charge_verdict_id` (§8), then that charge's `season`, then the domain's `season_open` record.

**What it keeps (§4's intent, A13).** The generator gets no adaptive peek: before the clock, every non-PASS is still one bit **to the generator**, `outcome = 'FAIL'` with `reason_code = 'HUNT_NON_PASS'`. No generator-facing reader, log line or stdout line (`run_spec.py --forward-look` prints `Verdict.public()`) tells a crash from a FAIL or shows a number. A forward look's season is over once its clock has passed. By then, no forward look of that season can still be chosen with the P&L in view, and §4 already reveals the cause to hunt-facing readers at that point (line 103). Validate rows are unchanged: they store no P&L, and their blackout runs until the window retires.

**Scope.** This amendment changes the content of a ledger row only (`reason_detail` is JSON). No column, constraint or migration changes.

## Amendment 2026-10-29: a crypto validate row's read record; charges committed before the first PASS

> tau rulings on #2748 (crypto plan step 1b), 2026-10-29.

**1. `holdout_read`.** On a crypto validate row, `reason_detail.holdout_read` is `null` when the holdout read crashed, and holds the read record `{manifest_sha256, n_files, window_id, charge_verdict_id}` when the look completed its read (`hunt_crypto.load_holdout`, stored by `hunt.validate(..., read_source=)`). A crash is therefore distinguishable from a looked-and-failed FAIL **in the operator archive**, as `pnl_computed` is for a forward look (Amendment 2026-10-24). The field is **not** in `verdicts.GENERATOR_REASON_DETAIL_FIELDS`, so no generator-facing reader sees it: to the generator every non-PASS validate is still the one value `FAIL` / `HUNT_NON_PASS`, and A13's intent is unchanged. The record holds counts and shas only, never an outcome, bound or n. Because `holdout_read` is outside `verdicts.GENERATOR_REASON_DETAIL_FIELDS` (the generator's allowlist, pinned exactly by `test_the_generator_allowlist_is_exact_and_holds_no_pnl`), §4's one-bit archive to the generator is unchanged. A crypto validate reads its holdout only through that reader: without it (`run_spec --validate` on the `--holdout-*` files, or `hunt.validate` with no `read_source`) it refuses `HOLDOUT_SOURCE_REQUIRED` before the look, and in `run_spec` before freeze.

**2. The first PASS closes a window to NEW charges only.** §3 says "A window closes after its 10th validate or its first PASS." (line 97). §4 says "A window retires at its first PASS, so the only history in which the proposer chooses the *i*-th spec is the one in which all *i* − 1 earlier outcomes were the single non-PASS value." (line 110). Neither says that a charge **already committed** before the PASS loses its look. Its spec was frozen before the PASS bit existed, and its α is already in the union bound, so its look is honest. The rule:
- After a window's first PASS, **no new validate charge** may be committed in that window: freeze refuses `WINDOW_CLOSED_BY_PASS` (`hunt._next_slot`), before any charge and before any holdout read.
- A charge committed **before** that PASS still gets its single read. "Before" is ordered by the ledger: the charge row's `verdict_id` is below the first PASS validate row's `verdict_id` (`research_verdicts`' BIGSERIAL; every charge and every verdict is inserted under the domain's advisory lock, so id order is commit order). A charge at or after it, or a PASS or charge whose id is not an integer, reads nothing (`hunt_crypto.load_holdout`: `HOLDOUT_CHARGED_AFTER_PASS`).
- A `HOLDOUT_EXPOSED` row, or any other `window_retired` row, still blocks **every** read of the window, a pre-PASS charge's included (`HOLDOUT_WINDOW_RETIRED`).
- One look per charge (§8) is unchanged: a charge with a validate result bound to it reads nothing.

**Scope.** Ledger row content and the order of checks only. No column, constraint or migration changes.

## Amendment 2026-10-29 (b): the crypto rule regime

> tau rulings, 2026-10-29, pre-registered before any crypto TRAIN look.

**The filings.** Kalshi's KXBTC / KXETH contracts settled under three rules, each in a CFTC filing (local copies read 2026-10-29; the verbatim quotes, URLs and pages are on `hunt_crypto.CRYPTO_RULE_REGIME_START`):
- **Certification, 2024-03-14** (BTC and ETH), Appendix A, page 7: the average of the index "for the five minutes (300 seconds) prior to <time>, excluding the highest and lowest 20% of values."
- **Amendment 1, 2024-11-12** (BTC; effective November 27th per its letter), Appendix A, page 7: "for the minute (60 seconds) prior to <time>, excluding the highest and lowest 20% of values."
- **Amendment 2, letter 2025-04-23, posted 2025-04-28, no effective date stated** (BTC; ETH identical), page 1: "the 60 seconds of prices prior to <time>, rather than the 60 seconds excluding the top and bottom 20% of values." This is the plain 60-second simple average of the current contract terms, which also say "If no data is available on the Expiration Date at the Expiration Time, then the market resolves to No."

**1. The date boundary is the pre-registered scope.** `hunt_crypto.CRYPTO_RULE_REGIME_START` is 2025-05-09 00:00 America/New_York (04:00Z, EDT; tau ruling 2026-10-29, fold 2, replacing Amendment 2's posting day 2025-04-28). Amendment 2 states no effective date; Amendment 1, the same filing type, says "These changes will take effect 10 business days after certification, November 27th.", and November 27th is the 11th weekday after its 2024-11-12 letter. The same count from Amendment 2's 2025-04-23 letter gives 2025-05-08 (no federal holiday in either range), at an unknown time of day, so the boundary is the first full day after it. `hunt_crypto.build_view` drops an event whose venue `close_time` is before it, counted `dropped_event:rule_regime_pre_2025_05_09`, as its first per-event check, before the selection stamp. The bound is pinned at the instant: a close at 2025-05-09T03:59:59Z is dropped and one at 04:00:00Z is kept. A prior used only as an anchor is not filtered, because only its settled YES rung's value is read. `configs/hunt/crypto_split.toml` is unchanged (byte-frozen). The effective TRAIN of a crypto spec therefore starts at this instant, not at `train_start` (2024-10-25). By the calendar alone, the boundary removes 196 of TRAIN's 605 ET days (2024-10-25..2025-05-08) and keeps 409 (2025-05-09..2026-06-21).

**2. The rules-text check is the reality contact.** The date is our reading of the filings. Each market's own `rules_primary` / `rules_secondary` is the venue's record of the rule it settles under. With `build_view(check_rules_text=True)`, every market of an event that survives (1) is classified:
- **PLAIN**: its `hunt_crypto_terms.template_sha256` is pinned in `RULES_TEMPLATE_SHA256` for its (series, strike type). These are the existing pins, unchanged.
- **OLD**: not PLAIN, and its whitespace-normalized, case-folded text contains one of the frozen filing phrases in `hunt_crypto.OLD_REGIME_MARKERS`: "excluding the highest and lowest 20%", "excluding the top and bottom 20%", "five minutes (300 seconds)" or "300 seconds". Each is matched word-anchored (fold 2): no word character directly before or after it, so "1300 seconds" does not match "300 seconds". No marker matches the current plain text (pinned by a test over every plain shape).
- **UNRECOGNISED**: anything else.

**3. The three outcomes, per event.**
- If every market is PLAIN, the event is kept.
- If any market is UNRECOGNISED, the build refuses (`hunt.SpecRefused`, `RULE_TEXT_UNRECOGNISED`, naming the ticker and the template sha prefix). This fails closed, because it is a true data finding.
- Otherwise (PLAIN or OLD, at least one OLD), the event is dropped, counted `dropped_event:rule_text_old_regime`.

**Callers (tau ruling (B)).** `check_rules_text` is a required keyword with no default, as `require_settlement_ts` is:
- TRAIN and the holdout path (`hunt_crypto.load_holdout`) pass True.
- The forward look (`scripts/hunt/look_reader.py` `look_view`) passes False, because forward rows carry no rules text. Forward rules-text drift is follow-up #2755.

The date check runs either way.

**The count.** `scripts/hunt/crypto_rule_regime_count.py` is an outcome-blind counter that reads only the market files. Its columns and `raw_json` keys come from allowlists, and it refuses holdout and post-`train_end` paths and rows. It reports, per series, how many events on or after the start still carry old-regime text, as X of N. tau runs it on the TRAIN root and posts the result.

**Scope.** View construction only: no ledger, column, constraint or migration change, and no change to the statistic, the weather path or the split.

## Amendment 2026-10-29 (c): crypto holdout exposure — keep, disclose, require forward

> Operator decision, verbatim: "Keep it, disclose, require forward" (dro, 2026-10-29, relayed by the PM session).

**What was exposed.** The crypto holdout runs 2026-06-22..2026-10-19 America/New_York (`configs/hunt/crypto_split.toml`, unchanged and byte-frozen; 2026-07-15 is excluded from the store). Before the hunt, two places had already seen part of it:
- **gmk's `alpha_event_ledger`** holds crypto predictions and settlements through 2026-08-29, because the live crypto paper loop ran until then.
- **The repo** carries holdout-dated KXBTC/KXETH tickers, and fixtures with outcome-bearing keys among them: for example `tests/unit/reality/fixtures/kxbtc_26aug2909.json`.

The audit is `docs/process/2026-10-29-crypto-holdout-exposure.md`. It is outcome-blind: per-file and per-day counts and key names on the repo side (`scripts/hunt/crypto_holdout_exposure_scan.py`), and on the DB side the read-only count queries the operator runs, with their sha256s, pending that run.

**The consequence.**
- **What the holdout certifies.** For crypto, the holdout certifies **generator non-adaptivity only**: no generator-facing text names it, so no spec was chosen with it in view. It does **not** certify that no human or system saw 2026-06-22..2026-08-29 in aggregate.
- **What a PASS means.** A crypto validate PASS is therefore **a validate step only**. It must be confirmed by that spec's forward look (§5) before any claim or promotion.
- **Why no new guard.** In the code, a validate PASS's only consumer is the forward charge (`hunt._promoted`, read at freeze). No registry, shadow or promotion path reads a hunt verdict, so the forward look is already the only road from a crypto PASS, and no guard was added. Any future consumer of a crypto validate PASS must require that spec's forward PASS.

**The steering ban.** This is non-adaptivity made a refusal rather than a convention. `sibyl.research.hunt_crypto_steering.check_generator_text` refuses `CRYPTO_HOLDOUT_STEERING` when crypto generator-facing text names the holdout, in any of these forms:
- a holdout-dated KXBTC/KXETH ticker or `YYMONDD` event token;
- a calendar date in the holdout (ISO, compact, US, D/M or month-name form, or an epoch second);
- an ISO range overlapping the holdout;
- a month wholly inside it.

**Its window.** The window is read from the split, and both edges are pinned on both sides: 06-21 and 10-20 pass, 06-22 and 10-19 refuse.

**Where it runs.** It is wired at the two chokepoints where generator-visible text is emitted, and a static test pins that set:
- `hunt_cycle.generator_request`: the system prompt, the rendered prompt, every packet card and the graveyard digest, before the request is recorded;
- `hunt_packets.write_packet`: every card and `packet.json`, before the directory exists.

It reads crypto text only. Weather and NFL packets name their own days inside these dates under their own splits, and a non-crypto generator proposes no crypto spec.

**The committed generator prompt.** Its worked format example (a weather spec) declared `inspired_by_data_seen` 2026-09-07..2026-10-11, which falls inside the crypto holdout, so it failed the ban. Per tau's ruling of 2026-10-29, those dates moved to 2026-10-20..2026-10-26 (forward) and nothing else in the prompt changed. Nothing ties a charge to the prompt text: `generator_fingerprint` does not cover it, and the PLAN-body sha pin covers only §3. The weather path is therefore changed only cosmetically. `test_the_committed_generator_prompt_passes_the_checker` pins that the committed prompt passes.

**Scope.** This amendment adds a text check and a disclosure only. It changes no ledger row, column, constraint or migration, and does not change the statistic, the split or the weather path.

## Notes on provenance

- **The operator's acceptance.** It is quoted at the top, from the operator's message at 2026-10-19 11:42 EDT in the PM session (transcript `38033ae2-1f0c-44a9-b2a9-790a205c7faf`). The PM session recorded it verbatim in `.claude/handoff/2026-10-19/rsi_hunt/PLAN.md` §12 ("§10.3 Budget ADR: 'yes to error budget ADR'"). It covered α_w = 0.05 per domain-window on the 6/(π²i²) schedule, retirement after 10 validates or the first PASS, FAIL revealing the pass bit only, and split dates per domain (PLAN §10.3). The same message accepted the NFL props amendment (§10.1), which ADR-032 does not cover.
- **Repairs from PR #2610's review round 1** (adjudication: `.claude/handoff/2026-10-19/adr032/ADJUDICATION_r1.md`) are panel repairs to PLAN §5. They are not part of the operator's verbatim decision:
  - **β_j replaces the forward rule.** PLAN §5 tested the forward look at 0.05 / survivors, which does not sum to a bounded family under any reading (e.g. 0.05·H_J cumulatively).
  - **The per-test size check (§9(c)) replaces the replicated-window simulation.** It matches the PR1 harness rules.
  - **The other repairs:** charge at freeze with atomic slots, strict writes and fail-closed reads, the holdout firewall, one value for every non-PASS, the closed domain set and operator-opened windows, the canonical fingerprint, K = charged specs, and the 0.5 × TRAIN shrinkage.
- **Repairs from round 2** (`.claude/handoff/2026-10-19/adr032/ADJUDICATION_r2.md`) are also panel repairs, not operator decisions:
  - the forward family is capped at 10 charges per (domain, season), because Σ_{j≥1} β_j × 1.0447 = 0.0522 > 0.05 uncapped;
  - season identity is operator-recorded and fail-closed;
  - every non-PASS collapses to one value;
  - §9(d) twins the live test, and perfect-rule specs plant a 0-failure rule;
  - the freeze order runs §6 and §9(d) before the charge, and re-sizes at β_j;
  - the size-check key is (α, n, B, cluster, payoff);
  - holdout ranges are disjoint from forward spans;
  - n counts validate units separately from forward units;
  - the null hypothesis is stated;
  - forward finality is per (domain, season);
  - a PASS binds to its charge;
  - the eight domain strings are listed;
  - and four wording corrections: the H3 pointer, the slot-2 ratio, the opening record naming the split, and the Monte Carlo caveat.
- **Repairs from round 3** (`.claude/handoff/2026-10-19/adr032/ADJUDICATION_r3.md`), sentence-level, with no bound, schedule or charge rule changed: §6's refusal tests the units available to the charge type (holdout units for a validate, accrual by the season clock for a forward look); the §1 claim states its size-tolerance assumption; the cause blackout covers forward looks; the operator may record a season without a window; the single non-PASS value is named (`FAIL` / `HUNT_NON_PASS`); slot collision returns to the freeze order; `FORWARD_FAMILY_RETIRED` covers forward-only specs; `bar.window` is on validate charges only; the provenance list is completed; and the domain count is timestamped.
- **The statistician repairs** ("FAIL reveals the pass bit only", boundary nulls instead of shuffles) come from the 2026-10-19 panel consultation recorded beside PLAN.md.
- **Code citations** were checked at origin/main `fc9e0a1e8`.
