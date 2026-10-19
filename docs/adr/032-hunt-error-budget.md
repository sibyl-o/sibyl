# ADR-032: The hunt's error budget: one α per domain-window, charged before the read

**Status:** Accepted (operator, 2026-10-19)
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

### 1. One α per domain-window, spent on a fixed schedule

Each domain's holdout window has a total false-pass budget **α_w = 0.05**. The *i*-th validate in that window is tested at

  α_i = 0.05 · 6 / (π² i²)

so α₁ = 0.0304, α₂ = 0.0076, α₃ = 0.0034, α₅ = 0.0012, α₁₀ = 0.0003, and Σ α_i ≤ 0.05.

- This is online Bonferroni spending. It is valid under **arbitrary dependence**, which is what we have (every spec reuses the same rows).
- **Split dates per domain:** each domain declares its own TRAIN / holdout split. The budget belongs to the domain's window. A pass in one domain spends nothing in another, and dates are never shared across domains' windows.
- **One validate per fingerprint.** A spec's fingerprint covers its full definition. Any edit makes a new fingerprint, which is charged again at the next *i*.

### 2. The charge is written before the read

The ledger row that charges α_i is written **before** the validator reads a single holdout row. A validate whose charge did not commit does not run. A validate that crashes after the charge still counts. So nobody can try something, peek at the result and then decide whether it counted.

### 3. A window retires after 10 validates or the first PASS

After the 10th validate (remaining budget ≈ 0.0003 per test, which no realistic effect clears), or after the first PASS, the window is closed. A new window means new, later dates that no spec has seen.

### 4. A FAIL reveals the pass bit only

On FAIL the validator returns **only the bit**. No lower bound, no effect estimate, no n and no per-cluster detail go back to the proposer, the agent or the operator's dashboard. These are revealed only on PASS. Otherwise the loop could adaptively re-specify against the holdout and mine it one FAIL at a time.

### 5. The forward look is α / concurrent survivors

A spec that passes validate gets one fixed forward look:

- n is fixed **at freeze**, from the spec's `detectable_effect` table, never from the in-sample effect (a winner-selected effect is biased upward);
- it is tested at α = 0.05 / (the number of forward survivors in the domain at registration);
- a failed forward look is final.

### 6. A spec with no decidable n is refused at freeze

Every spec carries a `detectable_effect` table: for its unit of independence, the measured payoff SD, the α it will be charged and 80% power, the n needed for the effect it claims, and the date that n will be reached at the measured accrual rate. **A spec whose table has no decidable n before its data or season ends is refused at freeze.** It spends no α, and it goes to the graveyard with reason `UNDECIDABLE_AT_FREEZE` and the table attached.

The refusal is mechanical. The test is whether the required n at the spec's α_i arrives before the window or season closes, not whether the idea is plausible. A table that only lists effects says nothing on its own, since a 10¢ effect is decidable on almost any row with live data. So the rule is made concrete as follows:

- **The spec declares a target effect, and the target is capped twice.**
  - *Plausibility:* at most 5¢ per contract by default, or the shrunken in-sample estimate if that is lower. It is never the winner-selected effect.
  - *Feasibility:* at most the contract's maximum net margin, 100 − p − fee − 1 for a buy at p. A rule whose margin cannot carry the target (a 96–99¢ NO cannot carry 5¢) is a near-riskless rule and uses the Clopper–Pearson n instead (§9).
- **n is counted forward from freeze.** Only unseen units that accrue after the freeze date count. Data already seen, by anyone, never counts toward a decidable n.
- **The season clock is per domain and comes from a queried source:** for NFL, the latest scheduled kickoff in `games`; for any other domain, an explicit date set by the operator and recorded with the spec.
- **The cluster floor applies:** a claim needs at least 50 independent units even when the normal-approximation n is smaller.
- The spec is refused if n(target, α_i), where α_i is the domain window's next unspent charge, exceeds the forward units available by the season clock.

The Power section below records what this rule refuses today.

### 7. K counts every spec ever registered

Wherever a tournament deflates for multiple trials, K is the number of specs **ever** registered to the family, not the number concurrently active. This follows the weather precedent `WeatherTournament._effective_n_trials` (`src/sibyl/research/tournament.py:3475`), which raises the count to the family's registered total. The base method at `tournament.py:1172` counts concurrent specs and is clamped, so it is not used for hunt families.

### 8. The ledger is computed, never kept by hand

The budget ledger is **computed** from `research_verdicts` rows with `subject_kind = 'hunt_spec'`, grouped by `(domain, window)`. The table is append-only: row-level UPDATE/DELETE and statement-level TRUNCATE triggers (`migrations/versions/063_research_verdicts.py`). `idempotency_key` is UNIQUE. So nobody can reset the spent α, and a replay cannot double-charge.

Implementation note (the schema at origin/main `fc9e0a1e8` was checked):

- `subject_kind` is `TEXT NOT NULL` with no CHECK, and no later migration constrains it, so `'hunt_spec'` needs no migration.
- `outcome` **is** constrained to `PASS | FAIL | INSUFFICIENT | ABANDONED`. A charge written before the read (§2) has no outcome yet.
  - Default encoding: the charge is its own row, with `stage = 'validate_charge'`, `outcome = 'INSUFFICIENT'`, `reason_code = 'BUDGET_CHARGED_PRE_READ'`, and `bar` holding `{alpha_i, i, window}`. The result is a second row (`stage = 'validate'`) whose `reason_detail.charge_verdict_id` points at the charge.
  - The ledger counts charge rows; result rows only report.
  - If the implementing PR prefers a migration that adds `'CHARGED'` to the CHECK, that is an implementation choice. The rule that the charge commits before the read is not.

### 9. The machinery is calibrated before any result counts

No hunt result counts until all four controls pass on the current code:

- **(a) Venue identity:** a spec whose signal is the market mid makes 0 trades and FAILs.
- **(b) Oracle:** a spec that reads the settlement verdict PASSes.
- **(c) Boundary nulls:** outcomes drawn Bernoulli(p\*), with p\* set so the net EV is exactly 0, plus a shared game- or date-level latent factor. Up to K ≤ 10 nulls are run per window, and the window is replicated ≥ 200 times. The criterion is **P(≥ 1 pass) ≤ 0.05 per window**, not an average false-pass rate. Shuffled verdicts and permuted signals are not used, because both manufacture or suppress fake edges in the tails.
- **(d) Planted edge:** a +3¢ edge planted at the spec's declared n is recovered in ≥ 80% of replications. Where the declared n cannot support 80%, the spec is refused at freeze (§6). This is expected to bite on most statistical cells.

**Near-riskless rules** (a certain cell, a structural arbitrage) are tested with a one-sided Clopper–Pearson bound on the wrong-direction rate, not a bootstrap: a bootstrap cannot resample a blow-up it never saw. With 0 failures in n, the upper bound at level α is 1 − α^(1/n) ≈ −ln(α)/n, which is ≈ 3/n at α = 0.05.

## Power: what the budget can and cannot decide (2026-10-19)

A power analysis was run on 2026-10-19 against gmk using read-only SELECTs, and an independent re-computation verified it. The full tables, queries and scripts are in the handoff folder `.claude/handoff/2026-10-19/power/` (`POWER.md`), outside the repo. Key results, at α₁ = 0.0304 and 80% power, counting forward units only:

| Row (PLAN §7) | Unit | Needed for its target | Available by season end | Under §6 |
|---|---|---|---|---|
| H5 weather partition coherence | complete partition pass | count kill, no α | 0 of 776 passes are net arbitrage | exempt (already dead) |
| H4 NFL cheap-tail YES, every cell | game | 50 (the cluster floor; normal approx. 6) | ≤ 179 games | admit (≈ 3.3 weeks) |
| H4, one cell per game | game | 125 | ≤ 179 | admit at α₁ only (α₂ needs 180) |
| H1 dead-cell NO, 96¢ or size 10 | series × date | 128–204 (Clopper–Pearson, 0 failures) | 315 (5 series) | admit. The margin is ≤ 2.7¢, so the capacity is negligible. |
| H1 dead-cell NO, 97¢ size 1 | series × date | 348 | 315 | refuse |
| H1 certain-YES, 90¢ | series × date | 42 (Clopper–Pearson) | 26 on 5 series; about 105 if verdicts are captured for all 20 recorder series | refuse on 5 series. A data change, not a statistics change, would admit it. |
| H3 NFL thin rung, 1 ladder per game | game | 494 | ≤ 179 | refuse |
| H3, ≥ 3 independent ladders | game | 173 | ≤ 179 | knife-edge: admit only if the clock starts by about 10-21 |
| H2 weather terms mismatch | boundary day | 598 | 16–137 | refuse (even 10¢ needs 150) |
| Weather generic, mid bands | series × date | 271–600 | about 246 per band | refuse |
| Weather generic, tail bands | series × date | 50–164 | 208–376 | admit |
| Economics, crypto (as is), equities | release / hour / day | 473 / — / 2,062 days | 9 / 0 / 58 | refuse |

Two facts from the same analysis shape this ADR:

- **The 0-failure Clopper–Pearson n is the n at which a *perfect* rule can pass, not an 80%-power n.** A near-riskless rule with a true failure rate of 4% at 90¢ (still 4¢ net) passes at n = 42 with only 18% probability, and needs about 269 for 80%. Rows admitted on Clopper–Pearson grounds therefore depend on the measured wrong-direction rate being essentially zero.
- **The ADR-026 v1.2 range bound** (empirical-Bernstein, R = 200¢, K = 12) is arithmetically right: 214 dates for 20¢ at σ_event = 60 is the point where the expected lower bound is 0, i.e. about 50% power. At 80% power it is 190–235 dates (223 with measured σ). It binds about 5–6× harder than the variance leg (18–34 dates, so the 40-date floor binds that leg). The season supplies about 84 dates. The two documents should state power the same way. The amendment (#2600) owns its own figures.

## Consequences

- **Most statistical cells will be refused at freeze this season.** That is the intended effect: the budget is spent only where a PASS is possible. The ideas still go to the graveyard, with their detectable-effect table as the reason.
- **The cheap path is structural.** Zero-α SQL kills (crossed rungs, partition sums) and near-riskless rules with Clopper–Pearson bounds are what this budget can afford. The hunt should rank them first.
- **A FAIL teaches the proposer almost nothing,** by design. Ideas have to come from mechanism and data packets, not from holdout feedback.
- **Windows are a scarce, dated resource.** Retiring a window after 10 validates means each domain gets at most about 10 holdout tests per window of fresh dates. Running out of α is a real outcome, recorded in the ledger. It is not something to work around.
- **The budget is auditable from one table.** "How many tries did this PASS take?" is a `SELECT` on `research_verdicts`.

## Notes on provenance

- The rules restate PLAN §5 (statistical discipline) and §10.3 (the budget decision). The statistician repairs ("FAIL reveals the pass bit only", boundary nulls instead of shuffles) come from the 2026-10-19 panel consultation recorded beside PLAN.md.
- The operator's acceptance is quoted at the top from the operator's message at 2026-10-19 11:42 EDT in the PM session (transcript `38033ae2-1f0c-44a9-b2a9-790a205c7faf`). The PM session recorded it verbatim in `.claude/handoff/2026-10-19/rsi_hunt/PLAN.md` §12 ("§10.3 Budget ADR: 'yes to error budget ADR'"). The same message accepted the NFL props amendment (§10.1), which ADR-032 does not cover. The operator also asked for this PR to be opened and reviewed by the PM, and the PM runs its panel.
- Code citations were checked at origin/main `fc9e0a1e8`.
