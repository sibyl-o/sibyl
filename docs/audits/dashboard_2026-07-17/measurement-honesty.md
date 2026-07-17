# Measurement-Honesty Review — Cross-Cutting

I own the bracket-coherence question. I'll answer it, then report what I found underneath it, which is bigger than the alarm.

---

## 0. Three of the controller's premises are wrong. Correct them before planning.

**(a) The `status:"fail"` is NOT driven by `bracket_coherence`.** `bracket_coherence[0].status` is **`"warn"`**, not fail (`evidence/api/measurement-health.json`). The rollup takes the worst of all statuses (`measurement_health.py:1183 overall = _worst(statuses)`), and the only `fail` in the payload is **`weather_v2`'s `stale_open`** check: *"609 open prediction(s) aged past the 2d weather resolution window (oldest 17.0d) and never settled — a settlement-stream drop; these predictions are permanently un-scored."* Coherence can't reach `fail`: `_build_bracket_coherence` sets `fail` only when `frac > 0.5` (`measurement_health.py:516`) and 554/1232 = **0.4497**. The front door's red light is a *weather* light.

**(b) "No page surfaces this FAIL" is false.** `pulse.txt:74` and `pulse.txt:144` both render **`measurement: FAIL`** (hero pill + ops strip), and `paper-soak.txt` renders **`MEASUREMENT HEALTH · FAIL`** as a section header. What is invisible is narrower and worse — see §4.

**(c) "Deduping to latest-row-per-(event,model,contract)" is not a fix; the deployed code already does it.** `_BRACKET_COHERENCE_SELECT` (`measurement_health.py:457-475`) already runs `DISTINCT ON (domain, event_ticker, model_id, model_version, contract_id) … ORDER BY … predicted_at ASC` and `GROUP BY domain, event_ticker, model_id, model_version`. Shipped 2026-07-13 (`e0d26fc4`). The controller's recomputation (593/1232 incoherent, mean 1.4171, *latest*-per-contract) is therefore an **independent replication** of the deployed check (554/1232, mean 1.271, *earliest*-per-contract), not a correction of it. That the two tiebreakers land within 7% of each other is itself the finding: **the residual is not a keying or dedup artifact.**

---

## 1. The alarm: TRUE numbers, WRONG accusation, and it is measuring the wrong object

**Verdict: true-for-the-wrong-reason, and the note libels an innocent component.**

The note says: *"…these are not calibrated YES-forecasts, so the crypto event-RPS is untrustworthy **until the record-path emits a coherent ladder**"*. The record path **does** emit a coherent ladder. Evidence:

- `event_ladder.py:104-171` derives per-bracket probs by telescoping an isotonic-corrected CDF (`p = pa[floor] - pa[cap]`). Over a full ladder this sums to 1 *by construction*, and the code says so at `:156-158`: *"the telescoping decomposition over a monotone (isotonic) ladder is already a valid PMF in [0, 1] that sums to ~1."*
- The controller's own probe: `KXETH-26JUL1614`, **75 legs, Σp = 0.9993**. That is a coherent emission.
- `LadderResult.prob_sum` — *"Σ over all event brackets (≈1 when coherent)"* (`event_ladder.py:73`) — is computed at emission and stamped into metadata as `coherent_prob_sum` (`crypto/model.py:1209`).

**What is incoherent is the reconstruction, not the emission.** Both the coherence check (`measurement_health.py:461`) and the scorer (`scoreboard.py:714-722`) rebuild a "partition" as *one row per `contract_id` ever seen for this event, earliest `predicted_at`* — a **union across ticks**. The ledger's natural key is `UNIQUE (model_id, model_version, contract_id, predicted_at)` (`migrations/versions/039_alpha_event_ledger.py:100-101`), so every tick inserts a fresh row per contract (hence `reemission_ratio` 3.31 for `crypto_v16b`). If the listed strike set churns during the event, the union is a Frankenstein of two ladders — **a partition nobody ever forecast**.

The arithmetic supports this and rules out random noise. With mean Σp = 1.271 over 1232 events and 678 coherent:

```
implied mean Σp of the 554 incoherent events = 1.60   (if coherent mean ≈ 1.0)
                                             = 1.48   (if coherent mean ≈ 1.1)
```

The incoherent set carries **~50-60% excess mass, systematically ABOVE 1** — the signature of a union of overlapping ladders, not of a normalization bug (which would scatter both directions) and not of noise. `worst_sum_p = 6.588` ≈ 6.6 ladders' worth of mass: an event whose strike set churned hard.

So: **(b), the contract-set-changes-across-cycles artifact — with the correction that the reconstruction, not the record path, is the defect.**

**The fix is small and it already exists in memory.** `coherent_prob_sum` is computed, stamped on the `Signal`, and then **dropped at the INSERT** — it is not in `_INSERT_COLUMNS` (`alpha_event_ledger.py:279-292`). The system computes the exact number the alarm needs and throws it away, then spends a full-table scan reconstructing a worse approximation of it. Persist it (one nullable column, one `_INSERT_COLUMNS` entry) and the coherence check becomes a read of an emitted fact instead of an inference over a union. Secondarily, the reconstruction axis should be the **tick** — `predicted_at` is the tick identifier (`scoreboard_pairs.py:877` already asserts *"a partition's brackets are all forecast at one tick"*), so grouping on it rebuilds the ladder that was actually emitted. *I could not verify from frozen evidence whether a ladder's legs share an exact `predicted_at` or drift by microseconds* — if they drift, exact-equality grouping shatters every ladder and the persisted-`prob_sum` route is the only correct one. That uncertainty is precisely why persisting the emitted sum is the better fix.

**But this is not the important finding.** Fix the alarm and you have a correct chip on a number that has a much deeper problem:

---

## 2. **P0 — The ruler changed mid-trial. The pre-registered margin is now unreachable, and nothing says so.**

`crypto_v16b` is **frozen** — `models.txt:101`: `crypto_v16b crypto production classifier 53 84.5% 0.934 0.110 **2026-04-11**`. Its measured RPS, recomputed over a fixed 365d window (`ScoreboardConfig.window_days: int = 365`, `scoreboard.py:116`), did this (`evidence/api/rolling-ic.json`, 310 points, all `model_id: crypto_v16b`):

| date | n pts | mean RPS |
|---|---|---|
| 2026-06-29 | 7 | 0.1172 |
| 2026-07-05 | 37 | **0.3228** ← trial registered this day |
| 2026-07-07 | 3 | 0.3922 |
| 2026-07-11 | 14 | 0.3270 |
| *Jul 12-14* | — | *(gap)* |
| 2026-07-15 | 16 | 0.0284 |
| 2026-07-16 | 17 | **0.0087** |

**A frozen model's cumulative-window mean cannot fall 45× in five days from data.** Old events left the sample and the new ones score on a different scale. The gap is the cause:

```
e0d26fc4  2026-07-13 17:08  Σp validity firewall (P0b)          → starts DROPPING events
d0d0cd92  2026-07-14 07:59  P1a — coherent scalar-bracket partition
779ce282  2026-07-14 08:47  register ALL scanned events (P1a wiring)
f0024783  2026-07-14 19:33  lognormal p_above — un-degenerate the ladder
d296a135  2026-07-14 20:15  P1b full-ladder partition recording — Σp≈1
```

Two mechanisms, both live:
1. **RPS is 1/(M−1)-normalized** — `scoreboard_metrics.py:378`: `np.sum((cdf_pred[:-1] - cdf_obs[:-1]) ** 2) / (m - 1)`. Going from a degenerate handful of legs to a 75-leg ladder mechanically divides RPS by ~an order of magnitude. **RPS is not comparable across ladders of different M.**
2. **`crypto_v16b v0`'s forecast function changed on 2026-07-14 without a version bump.** `#1352` ("lognormal p_above … un-degenerate the ladder") altered how `crypto_v16b`'s ladder probabilities are computed. The model *file* is frozen; the *forecaster* is not. The `(model_id, model_version)` tuple — the key ADR-021 built the entire ledger to make load-bearing — did not move. **The series pools two different forecasters under one identity, and the pre-registered trial's frozen incumbent was silently swapped mid-trial.**

Now read the gate (`evidence/api/promotion-gates.json`, trial_id 1, `registered_at: 2026-07-05T21:53:53Z`):

```
"margin": 0.005,  "superiority_n": 26,  "min_n": 12
"delta": 2.3655621813947044e-06
"reason": "FAIL (superiority): delta_ci_low=+0.0000 <= margin +0.0050 (n=67 >= superiority_n=26)"
```

On 2026-07-05 the metric's scale was ~0.32 and a 0.005 margin was ~1.5% of it — a sane bar. Today the metric's scale is 0.0073 and **the frozen margin is 68% of the incumbent's entire score**. The trial cannot pass. Ever. It is not "the challenger isn't good enough" — **the yardstick was redefined nine days after the thresholds were frozen, and the pre-registration froze a number whose meaning silently changed underneath it.** That is a pre-registration integrity break in substance even though no one touched the number.

The prereg's own §9 amendment (2026-07-13, `docs/preregistration/2026-08-19-decision-protocol.md:274-320`) is *excellent* work — it pre-declared the coverage consequence honestly (*"of 720 settled scoreable partitions only ~11 pass the ε=0.01 firewall"*; today it's 67). But it declared an **N** problem and did not anticipate a **scale** problem. It says the family will be *"under-powered or empty"*; it is in fact **mis-calibrated**, which is worse, because an under-powered trial reports INSUFFICIENT and a mis-calibrated one reports **FAIL** — a verdict that looks like evidence against the challenger.

And the operator sees exactly that. `promotion.txt`:

```
crypto_20260704_1900 v? · crypto        BLOCK      OVERRIDE IF PROMOTED
live evidence blocks: FAIL (superiority): delta_ci_low=+0.0000 <= margin +0.0050 (n=67 >= superiority_n=26)
PAIRED Δ [CI]   0.0000 [0.0000, 0.0000]
FROZEN INCUMBENT   crypto_v16b v0
```

Reads as "the challenger lost." Truth: "the trial is un-interpretable."

**Fix:** (i) mint a new `model_version` whenever the forecast function changes — `#1352` should have produced `crypto_v16b v1`; without that rule the ledger's central promise is void. (ii) **Void and re-register trial_id 1** — `pre_register_trial` is `ON CONFLICT … DO NOTHING` (`live_confirmation.py:313`) specifically so goalposts can't move, which means a trial whose *metric definition* moved must be **retired, not amended**, and re-registered against the post-#1353 ruler. (iii) Add a `metric_definition_hash` to `promotion_trial_registry` and fail the gate CLOSED to `INSUFFICIENT: metric definition changed since registration` when it doesn't match — a scale change must invalidate a trial automatically, not silently reinterpret it.

---

## 3. **P0 — The crypto trial froze the thresholds the code says must never be used for crypto**

`live_confirmation.py:162-164`, verbatim:

> *"Crypto's unit is a settled CONTRACT (dozens/day, not weekly rebalances) and its epsilon/margin are in Brier units — its knobs come from `configs/autopilot.toml` `[domains.crypto]`, **never these equities-calibrated defaults**."*

| knob | `[domains.crypto]` (in repo since `ec298990`, **2026-07-01**) | trial_id 1 froze (2026-07-05) | `AutopilotConfig` dataclass default (`retrain_loop.py:301-306`) |
|---|---|---|---|
| `min_n` | **50** | 12 | 12 |
| `superiority_n` | **150** | 26 | 26 |
| `epsilon_degradation` | **0.02** | 0.01 | 0.01 |
| `margin` | **0.01** | 0.005 | 0.005 |
| `max_mismatch_frac` | 0.5 | 0.5 | 0.5 |

**Five-for-five with the dataclass defaults; four-of-five wrong against the crypto block that predated registration by four days.** The crypto registration path is `tournament.py:987`, which loads `AutopilotConfig.load("configs/autopilot.toml")` — **a relative path** — and `load()` fails soft: *"Missing file → returns the all-defaults config"* with only a `logger.warning` (`retrain_loop.py:311-322`). A daemon whose cwd isn't the repo root gets the defaults, silently.

I cannot prove the cwd from frozen evidence (the `[defaults]` TOML block also carries 12/26/0.01/0.005, so "file loaded but override not applied" fits the fingerprint equally). **Either way the conclusion is identical and load-bearing:** crypto is being gated at `superiority_n=26` when its configured bar is 150. That is why the gate reached the superiority stage at all — under the intended knobs, n=67 is still in non-inferiority. A silent config fallback is deciding how much evidence a promotion needs.

**Also worth flagging as a doc/reality divergence:** `configs/autopilot.toml:138` sets `[domains.crypto] live_gate_mode = "advisory"`, and per-domain overrides win (`retrain_loop.py:378`). CLAUDE.md and this review's brief both assert *"`live_gate_mode` is BOUND `mandatory`"*. In the pinned tree, **crypto's live gate is advisory.** (`[defaults]` and `[domains.equities]` are `mandatory`.) I cannot read `/etc/sibyl/` to rule out a deployed override — but the repo, which CI validates, says advisory.

**Fix:** make `load()` fail CLOSED on a missing path (or resolve it against the package root), and add a startup assertion that a trial's frozen thresholds match the domain's configured knobs at registration.

---

## 4. What is actually invisible — and it's the one verdict that matters

`bracket_coherence` **has zero frontend consumers.** A grep of the entire portal static tree returns exactly one hit, and it is a **comment**:

```
src/sibyl/monitoring/static/portal/pages/live.html:426
  // / stale-open / bracket-coherence invariants). Fetched separately (not via the
```

It is also absent from `docs/api/portal_openapi.yaml`. `paper-soak.txt`'s series table renders `MODEL / DOMAIN / METRIC / CI / N / RE-EMIT / DISTINCT / INCOMPLETE / AGED-OPEN / STALE / STATUS / INVARIANTS` — **no coherence column, no coherence row.** So the single sentence in the whole system that says *"the crypto event-RPS is untrustworthy"* — impugning the number wired into `live_confirmation` — is computed, serialized, shipped over the wire, and dropped on the floor by every page. The `measurement: FAIL` pill an operator does see is telling them about **weather**.

**`n_uncalibrated_events` is in the same condition, and worse.** `scoreboard.py:811` computes it; its own comment at `:809` says *"**Surfaced** so the un-calibrated rate drives the model-side normalization fix."* It is surfaced **nowhere** — grep finds it in `scoreboard.py` and a log line at `:2068`, and in no route, no OpenAPI entry, no page. The prereg §9 amendment *relies on it* as the audit anchor (*"the drop is tallied in `health['n_uncalibrated_events']`"*). It dies in a log.

**The cardinality check cannot catch this and reads PASS forever.** For `crypto_v16b`: *"cardinality PASS — series n=67 <= 721 distinct settled events (one obs per prediction; dedup intact)."* It is an **inequality**. n=67 and n=721 both pass. It cannot distinguish "dedup intact" from **"90.7% of events were silently dropped by the Σp firewall."** The invariant that would have caught the biggest measurement defect in the system is structurally incapable of firing.

**Minimum honest surface** (no prereg conflict — this is measurement plumbing, not sleeve stats, and publishes no interim estimate):
1. Add a **coverage denominator** to the paper-soak series row and the pulse crypto tile: **`scored 67 / 721 events (9.3%)`**, with the drop split (incomplete / uncalibrated). Persist `n_uncalibrated_events` to `model_performance_series` and expose it — the prereg already names it as the anchor.
2. Render `bracket_coherence` as a row on paper-soak, and add it to `portal_openapi.yaml`.
3. Make `cardinality` a **two-sided** check: warn when `n / distinct_events` falls below a floor. A 9.3% scoring rate is not "dedup intact."
4. On the promotion page, when a trial's metric-definition hash ≠ registration, replace `BLOCK` with **`VOID — metric redefined mid-trial; re-register`**.

---

## 5. Cross-cutting honesty sweep — the rest, briefly

**The selection bias is real and quantified from the payload.** `paper-soak.txt` renders these as adjacent rows in one column with nothing marking them incomparable:

```
crypto_20260704_1900 v0  crypto  rps: 0.0361  [0.0236, 0.0511]  98
crypto_v16b v0           crypto  rps: 0.0073  [0.0030, 0.0150]  67
```

The shadow scores **98 of 518** events (18.9%); production **67 of 721** (9.3%). If the ~67 shared events are the ones both can score, the shadow's 31 extra events must average `(98×0.03611 − 67×0.00727)/31 ≈ 0.099` — **13× worse than the paired ones.** The events the incumbent cannot score are the *hard* ones. `crypto_v16b`'s headline **0.0073 is measured on a non-random easy 9.3%** — and it is the number Pulse's crypto skill tile shows as crypto's live skill. *(Caveat: the series window (365d, no `since`) differs from the gate's (`since=2026-07-05`), so the 67/67 coincidence may not be exact. The direction is robust; the coefficient is illustrative.)*

**Two gates, two pages, opposite verdicts on the same domain.** `paper_soak.json` → crypto `"gate_verdict": "READY_FOR_APPROVAL"`, `"settlement_events": 919`, `"events_target": 100`, blockers reduced to *"approval: pending operator /promote_from_shadow"*. The ADR-004 board tells the operator crypto has **9× the required evidence and is one signature from promotion**. The live gate on the *next page over* says **BLOCK**, on 67 scoreable events. The 919 counts settlement rows; ~93% of them cannot be scored. An operator reading `paper-soak` and signing `/promote_from_shadow` would be acting on a 919 that is ~93% un-scoreable.

**`crypto-flywheel`'s "ic" is `1 − Brier`.** `tournament.py:1943-1945`: *"Compute Brier score = mean((yes_prob - outcome)²). Return `ic = 1 - brier`."* Hence `evidence/api/crypto-flywheel.json`: five v17 challengers at `ic` = 0.8057, 0.8047, 0.8056, 0.8055, 0.8055 — all within 0.001. The code knows exactly why (`tournament.py:2029-2032`): *"a hollow/saturated expert pins its predictions near a constant, which Brier IC **rewards** (~0.75 at p=0.5)."* All five sit **above** that hollow-expert baseline. The D2-guard built to catch this (`pred_std`, `pred_distinct_frac`) is computed in `RoundResult` and then **dropped twice** — `score_cohort` copies only `ic/n_observations/n_tickers/notes` (`bracket_validation.py:68-74`), and `ChallengerFunnel` keeps only `ic/n_scored` (`flywheel_status.py:136-137`).

Two honest de-escalations here, which I want on the record: **(i)** the IC number never reaches a screen — Pulse is its only consumer and reads only `.length`/`.total_decisions`/`.pending_settlement`, rendering the genuinely honest *"the loop is flowing (throughput, not alpha)"* (`pulse.html:155`). **(ii)** `decide_promotion` gates on it (`min_ic_floor=0.0` — vacuous, since Brier ≤ 1 always means `1−Brier ≥ 0` for *any* forecast), but its only caller is `scripts/retrain_crypto_v17_bracket.py`, which no deploy unit references and which only logs. **So this is a payload-honesty and latent-gate defect, not a live dashboard lie.** Rename the field `neg_brier`, forward `pred_std`, and make the floor non-vacuous.

**The dead caveat is also the wrong caveat.** `pulse.html:151` tests `Math.max - Math.min < 1e-9`; the real spread is 1.0167e-3 — **10⁶× the tolerance**, so it never fires (confirms `sur1`). But even firing it would say *"band-scoring not yet per-model"*, and the scoring **is** per-model (`model_id_filter=model_id`, `bracket_validation.py:66`). It diagnoses a bug that was already fixed and misses the live one. The `else` branch — *"the loop is flowing (throughput, not alpha)"* — is the honest line and should be the only line.

**Registry-`production` still asserts live routing.** `models.txt:75-77` — `PRODUCTION / 7 / **live in trader**` (`models.html:113`), on a surface where `pulse.txt:139` says `$0 live-confirmed alpha`. And `models.txt:101` renders `crypto_v16b … 84.5% 0.934 0.110` — training-holdout numbers, unlabelled, on the same row as `production`, while that model's actual live-measured skill sits on a different page computed on 9.3% of its events. (Covered by `sur67`/`sur68`; I confirm both and note the aggravating factor: the two numbers for one model live on two pages and never meet.)

---

## 6. What I could not determine

- **Whether a ladder's legs share an exact `predicted_at`.** This decides whether tick-grouping is viable as the coherence fix. It is why I recommend persisting `coherent_prob_sum` instead — that route doesn't depend on the answer.
- **Whether the 554 incoherent events are strike-churn unions or something else on *some* events.** The arithmetic (mean Σp of the incoherent set ≈ 1.48-1.60, systematically >1) and `KXETH-26JUL1614` (75 legs, Σp=0.9993) strongly support union-inflation over an emission defect, but I cannot query the ledger to confirm per-event strike-set growth. **A residual genuine record-path defect on a minority of events is not excluded.**
- **Whether trial_id 1's defaults came from a missing config file or a failed override lookup.** The fingerprint fits both. The remediation is the same.
- **gmk's deployed `/etc/sibyl/` config.** `configs/autopilot.toml` says crypto is `advisory`; CLAUDE.md says `mandatory`. One of them is wrong and I can't tell which from frozen evidence. **Resolve this before anything else** — it determines whether the crypto gate is a hard AND or an annotation.
- **`sur18` (live's empty measurement pill) is unsafe.** `live.detail.json` shows `"live composite fetch failed, falling back to individual loads: TypeError: Failed to fetch"` during capture, so the empty `<span id="live-measurement-pill">` is plausibly a capture artifact of the same unreliable oracle the controller already impeached. It should be re-verified against a live page, not the frozen DOM. Note that even if it renders correctly it would read `measurement: FAIL` — i.e. it would tell the operator about weather.

---

## 7. If you fix one thing

Not the coherence chip. **Mint a new `model_version` when the forecast function changes, and void trials whose metric definition moved.** `#1352` changed what `crypto_v16b v0` predicts without changing what it is called, five days into a pre-registered trial whose margin was frozen against the old scale. Every measurement-honesty artifact in this report is downstream of that: the 45× RPS collapse, the unreachable margin, the `BLOCK` that reads as evidence, the two pages disagreeing about whether crypto is one signature from promotion. ADR-021's entire architecture rests on `(model_id, model_version)` identifying a forecaster. Right now it doesn't — and the dashboard, faithfully, shows you the consequences without being able to name the cause.