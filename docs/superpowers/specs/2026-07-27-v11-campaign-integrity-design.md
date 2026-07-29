# Spec: v1.1 Campaign Integrity, Continuous M5, and M4 Provenance

**Date:** 2026-07-28
**Status:** Approved design — operator selected the close-and-re-register path
**Release rung:** ADR-026 / v1.1.0
**Authority:** `docs/preregistration/2026-08-19-decision-protocol.md`,
ADR-023, ADR-025, and ADR-026

---

## 1. Decision

The original wave-3 options campaign is a safety-terminated, non-evaluable
campaign. Its Family-A membership remains the exact 11 pre-registered slots and
its six valid `control_1n` rows remain byte-for-byte immutable. The operator
already executed the deterministic safety kills for `ocaml_butterfly` and
`ocaml_gamma_scalp` on 2026-07-17, as recorded contemporaneously in the
append-only campaign log. The implementation reconstructs those historical
executions as first-class machine events; it does not invent a second
execution date.

Raw rows emitted after each reconstructed last-valid-return date are a writer
defect, not campaign evidence. They remain byte-preserved, are explicitly
quarantined in the closure, and are excluded from every statistic. After
cutover, persisted killed states may not emit another return.

A new campaign is defined in a non-accruing `planned` state with the nine
surviving options sleeves, a new control identity, a fresh 30-shared-date
evaluability clock, and frozen Family-A `m = 9`. After the machinery is
reviewed and deployed with both current writers quiesced, a small prospective
activation amendment must name a concrete future NYSE session and change the
checked-in campaign to `accruing` before that session's first writer run.
Because each sleeve is compared with a common EW9 control that contains
itself, the nine test statistics are dependent; the new campaign uses
dependence-robust Benjamini–Yekutieli at `q = 0.10`, separately per direction,
instead of assuming ordinary BH validity.

Opening the data-dependent restart registers nine new non-seed trial attempts
in append-only `strategy_trials`, one per survivor and campaign ID. With the 12
existing seed trials, the global DSR count is therefore at least 21 before the
first new return and is resolved as of the sentinel-derived look cutoff.
Killed trials are never removed from DSR.

The six old EW11 dates are retained for audit and the original campaign's
closure artifact. They are never pooled with the new EW9 comparator. This rules
out the proposed `6 old + 24 new = 30` shortcut and makes 2026-08-19 and
2026-08-31 unavailable as honest v1.1 release dates.

The new campaign has one authoritative look, fixed by sample size rather than
an optimistic calendar estimate:

> The thirtieth valid shared control date is the look's data cutoff and
> `look_date`. As soon as at least 30 rows exist, authorization pins the
> chronologically thirtieth row; later rows cannot move that cutoff. Generate
> its artifact no earlier than the next business day, after preserving that
> fixed cutoff. The buffer-day sweep is not included. The implementation
> records the authorized cutoff before generation and may not run an earlier
> authoritative look.

The campaign closes after that single look. Any later experiment requires a
new forward-only campaign amendment; the original protocol's monthly schedule
does not silently carry across the comparator/family restart.

The previously contemplated 2026-07-28 activation is no longer prospective
and is rejected. The authoritative release date is mechanical: the thirtieth
valid session after the later activation amendment is the cutoff and the next
NYSE session is the earliest buffer/release day. For illustration only, an
activation on 2026-08-03 would put row 30 on 2026-09-14 and the earliest
buffer day on 2026-09-15. There is no backfill to recover a missed activation
date.

## 2. Panel record

The expert-panel MCP was consulted with the locked protocol, current source,
and live gmk evidence.

- Usable legs: Gemini, DeepSeek, Mistral, Grok, GLM, and Kimi.
- OpenAI leg: unavailable because the configured account returned a quota
  error.
- Five of six usable legs required closure plus a new campaign.
- Grok permitted a forward survivor-control regime with `m = 11`, but only
  with a fresh post-cutover 30-date clock and explicit regime identity.
- A focused GLM/Kimi follow-up rejected pooling the six EW11 dates with EW9
  dates because the data-triggered kill changes the comparator, null, and
  bootstrap data-generating process.

The operator selected the majority design: close the original campaign and
open a fixed-nine campaign. Panel suggestions for cryptographic operator
signatures were reduced to evidence hashes plus append-only records; this is a
single-operator private system and public-key signing adds no release-integrity
value here.

## 3. Evidence and incident statement

At the 2026-07-27 audit:

| Series | Raw rows/dates observed | Valid campaign state |
|---|---:|---|
| `control_1n` | 6 dates through 2026-07-16 | six immutable valid EW11 rows |
| `ocaml_butterfly` | 7 dates through 2026-07-24 | killed 2026-07-17; later emissions invalid |
| `ocaml_gamma_scalp` | 12 dates through 2026-07-27 | killed 2026-07-17; later emissions invalid |
| each survivor | 13 dates through 2026-07-27 | accruing, but not reusable as EW9 history |

The campaign log records the July-17 execution evidence: butterfly drawdown
193.4% of base at execution and gamma-scalp drawdown 83.8% at its July-14
trough. The larger July-27 drawdowns are incident symptoms from invalid
post-kill emissions, not evidence used to justify the historical action.

The implementation has seven release-integrity defects:

1. The kill writer emits `verdicts[]` with `strategy` and
   `kill_recommended`; the look loader reads a `strategies{}` map with
   `kill`/`recommend_kill`. It therefore loads no kills.
2. Mutable manifest `status == "active"` is used simultaneously as frozen
   hypothesis membership, runtime accrual eligibility, and control membership.
3. `compute_control_1n` rewrites the entire control file from whatever stems
   are currently active, so executing a kill either freezes the control forever
   or retroactively removes the killed sleeve from historical rows.
4. `look_date` is a label rather than an input cutoff, and no scheduled runner
   exists after the 22:30 UTC final sweep.
5. M1/M2 can pass a minimally present but substantively vacuous artifact.
6. The central OCaml return writer replays saved states without consulting
   manifest/event stop dates, so disabled sleeves continued emitting raw rows.
7. The 22:30 timer may complete after 22:30 because of randomized delay and
   runtime; a literal `22:30:00` cutoff can precede the data it claims to
   include.

M5 and M4 have separate integrity gaps:

- The daily 14:30 UTC reconciler clears aged rows successfully in roughly two
  seconds, but crypto rows cross the 21-day threshold later in the day and M5
  fails again before the decision window.
- M5 treats degraded `status="info"` as PASS, has no historical green-window
  evidence, and the reconciler runner exits zero when its summary contains API
  errors.
- The M4 watcher is not pinned to `mlb_20260712 v0`; a later production
  promotion can change the model being evaluated.
- Sports promotion provenance exists only in logs, and M4's release check
  turns a live-check PASS into M4 PASS while leaving provenance as a non-gating
  manual note.

## 4. Goals and non-goals

### Goals

- Reconstruct and machine-record the already-executed July-17 safety kills
  without shrinking the original Family-A slots or rewriting their history.
- Make campaign identity, frozen membership, runtime producer state, and
  control membership different typed concepts.
- Preserve the original control history exactly and prevent any future writer
  from replacing it.
- Open a statistically coherent nine-survivor campaign without reusing the six
  EW11 observations.
- Make the look cutoff, family, control, kill state, global trial count, and
  input hashes machine-verifiable.
- Run the authoritative look only after the final return sweep and only at its
  pre-registered fixed sample size.
- Prove M5 remained green continuously for 24 hours, rather than sampling it
  once at release time.
- Persist exact M4 auto-promotion provenance and keep `mlb_20260712 v0`
  identifiable through its 100-game signed look.
- Keep all ADR-025 M4 thresholds unchanged.

### Non-goals

- No backfill, forward padding, historical NAV/control recomputation, or cash
  substitution for killed sleeves.
- No attempt to rescue the 2026-08-19 or 2026-08-31 release date.
- No change to option booking, cost, mark, or fill semantics.
- No decrement of `strategy_trials`.
- No use of invalid post-kill rows as recommendation, control, or look
  evidence.
- No force-promotion or M4 threshold amendment.
- No general multi-domain campaign framework beyond the options decision
  campaign required for v1.1.
- No general multi-venue settlement reconciler. The current reconciler remains
  crypto/Kalshi-specific.

## 5. Domain model

### 5.1 Frozen campaign specification

`configs/decision_campaigns.toml` is the version-controlled source of truth for
campaign definitions. It contains two records.

Original campaign:

```toml
[[campaign]]
schema_version = 1
campaign_id = "options-wave3-20260709"
domain = "options"
state = "sealed"
start_date = "2026-07-09"
end_date = "2026-07-17"
family_a_stems = [
  "ocaml_dispersion",
  "ocaml_gamma_scalp",
  "ocaml_butterfly",
  "ocaml_collar",
  "ocaml_protective_put",
  "ocaml_iron_condor",
  "ocaml_earnings_straddle",
  "ocaml_calendar_spread",
  "ocaml_vol_arb",
  "ocaml_vrp_harvest",
  "vrp_harvest_paper",
]
family_a_m = 11
fdr_method = "benjamini_hochberg"
fdr_q = 0.10
fdr_reject_operator = "lt"
family_b_m = 3
family_b_fdr_method = "benjamini_hochberg"
statistics_policy_version = 1
bootstrap_n = 1000
bootstrap_seed = 42
bootstrap_confidence = 0.95
block_length_policy = "max_3_round_cuberoot_n"
control_id = "control-ew11"
control_member_stems = [
  "ocaml_dispersion",
  "ocaml_gamma_scalp",
  "ocaml_butterfly",
  "ocaml_collar",
  "ocaml_protective_put",
  "ocaml_iron_condor",
  "ocaml_earnings_straddle",
  "ocaml_calendar_spread",
  "ocaml_vol_arb",
  "ocaml_vrp_harvest",
  "vrp_harvest_paper",
]
min_shared_observations = 30
look_policy = "sealed_closure_only"
protocol_ref = "2026-08-19-decision-protocol v1 §§1-8"
```

New campaign:

```toml
[[campaign]]
schema_version = 1
campaign_id = "options-wave3b-survivors"
domain = "options"
state = "planned"
activation_policy = "prospective_cutover_amendment"
family_a_stems = [
  "ocaml_dispersion",
  "ocaml_collar",
  "ocaml_protective_put",
  "ocaml_iron_condor",
  "ocaml_earnings_straddle",
  "ocaml_calendar_spread",
  "ocaml_vol_arb",
  "ocaml_vrp_harvest",
  "vrp_harvest_paper",
]
family_a_m = 9
fdr_method = "benjamini_yekutieli"
fdr_q = 0.10
fdr_reject_operator = "le"
family_b_m = 3
family_b_fdr_method = "benjamini_hochberg"
statistics_policy_version = 1
bootstrap_n = 1000
bootstrap_seed = 42
bootstrap_confidence = 0.95
block_length_policy = "max_3_round_cuberoot_n"
control_id = "control-ew9"
control_member_stems = [
  "ocaml_dispersion",
  "ocaml_collar",
  "ocaml_protective_put",
  "ocaml_iron_condor",
  "ocaml_earnings_straddle",
  "ocaml_calendar_spread",
  "ocaml_vol_arb",
  "ocaml_vrp_harvest",
  "vrp_harvest_paper",
]
min_shared_observations = 30
look_policy = "single_fixed_sample"
protocol_ref = "2026-08-19-decision-protocol v2 §9"
```

The activation-only PR changes `state` to `accruing` and adds a concrete
future `start_date`; the snapshot refuses any start date not already present
in the reviewed config/protocol commit. `start_date` is the earliest eligible
date. A date counts only if a contemporaneously produced return exists for all
nine members. Materializing a missing historical control date after
deployment is forbidden.

The loader rejects duplicate IDs/stems,
`family_a_m != len(family_a_stems)`, an unsupported FDR method, an
`fdr_reject_operator` outside `{"lt", "le"}` or absent, a `protocol_ref` naming
a document or section the protocol does not contain, reserved names
inside a family, a control-member set different from the family, invalid dates,
unknown state/policy, a planned campaign with a start date, an accruing
campaign without one, or a sealed campaign without `end_date`.

### 5.2 Runtime producer state

The strategy manifest remains the runtime seed/enable surface. The two rows are
corrected to `status = "excluded"` with reasons that preserve the actual
2026-07-17 execution date. This no longer changes either campaign's frozen
membership because campaign consumers never derive a family from
`get_active()`.

The old campaign still contains both killed slots. The new campaign never
contains them. Global DSR trials still count both and add one new campaign
attempt for each survivor.

One runtime counter does not follow from that automatically. The sleeve
writer's PSR/DSR deflation, `n_trials = max(1, len(states), family_size or 0)`,
is derived from currently-active manifest rows and live saved states, so the
exclusions would drop it 11 → 9 and make every survivor look more significant
on the scoreboard path. That is the same kill-shrinks-the-family defect as
defect 2, one layer down, and the frozen campaign `m` does not cover it: it is
a different number consumed by `model_performance_series`, not by the look.
A third derived quantity therefore takes the same append-only rule as `m` and
`strategy_trials`: `registered_family_size(specs, domain)` counts every stem
ever pre-registered in a domain across all campaigns — `|EW11 ∪ EW9| = 11` for
options — and floors the writer's `n_trials`. Because
`configs/decision_campaigns.toml` is append-only, that floor is monotone by
construction; a kill can never lower it, and a genuinely new arm still raises
it.

### 5.3 Campaign event ledger

`data/research/decision_campaign_events.jsonl` is append-only and
flock-protected. Each reconstructed execution contains:

- schema/event/campaign IDs and canonical stem;
- `event_type="kill_execution_reconstructed"`;
- `occurred_on="2026-07-17"` and, only when journald proves it, an exact
  `executed_at`;
- `execution_time_precision` (`timestamp` or `date`);
- `recorded_at`, which is necessarily later than the historical action;
- criterion, threshold, observed value, and observation timestamp/date;
- exact `last_valid_return_date`, derived from sweep completion versus unit
  disable time before the event may be appended;
- actor/action plus `reconstructed=true`;
- hashes/URIs for the existing campaign-log bytes, relevant unit-journal
  export, raw-return files, and any contemporaneous recommendation artifact;
- the dates/hashes of every invalid post-kill raw row.

Recommendations and executions are different events. Only an execution event
with complete provenance activates a kill path; the original campaign requires
`kill_execution_reconstructed`, while the survivor campaign requires a
present-time `kill_execution`. A recommendation alone never falsifies a
sleeve.

For a trip after the survivor campaign activates,
`event_type="kill_execution"` records an exact current `executed_at`, the
schema-v2 recommendation hash, operator identity, and hashed evidence that the
strategy unit was stopped. It immediately terminates the whole survivor
campaign through its runtime closure contract.

The current July-27 `verdicts[]` artifact is preserved as incident evidence but
cannot justify a July-17 action because it incorporates later invalid rows. A
legacy recommendation snapshot qualifies only if its own timestamp and hashed
bytes prove it existed no later than execution. Every recommendation written
after cutover uses schema version 2.

The event writer rejects a duplicate `event_id`, a second execution for the
same `(campaign_id, stem)`, a stem outside the campaign, a threshold mismatch
with the manifest, a last-valid date after execution, an observation or
recommendation after execution, `recommended_at > executed_at` when both exact
timestamps exist, incomplete source hashes, or a hash that is not lowercase
SHA-256.

### 5.4 Canonical stem identity

Campaigns and look artifacts use returns-file stems:

- OCaml `strategy="butterfly"` becomes `stem="ocaml_butterfly"`.
- Python `strategy="vrp_harvest_paper"` remains unchanged.

One `sleeve_stem(ManifestRow) -> str` helper is moved into the campaign module
and used by the writer, event recorder, generator, and verifier. No component
performs an ad hoc prefix conversion.

## 6. Campaign data layout and control semantics

Raw sleeve return files remain the operational per-strategy measurement:

```text
data/research/options_sleeve_returns/<stem>.jsonl
```

They are mutable derived views: the current writer may replace a same-date NAV
and rewrite returns. They are therefore not authoritative campaign evidence.
`return_quarantine.json` binds each historical post-kill row by stem/date/line
hash and reason `post_kill_emission`. All campaign readers apply the
reconstructed last-valid boundary before statistics. The runtime writer also
filters saved sleeve states through manifest/event eligibility so no further
post-kill row can be emitted.

For each valid final sweep, the campaign writer exclusive-creates one all-nine
`inputs/<date>/input_set_intent.json` before any member record. The intent
contains every selected raw line byte/hash, parsed value, whole raw-file hash,
campaign snapshot hash, writer Git SHA, and finalization time. Member records
under `inputs/<date>/<stem>.json` are materialized only from that intent. A
partial-set crash therefore recovers from one already-frozen all-nine source
instead of mixing pre-crash and post-crash raw views. Control and look
calculations consume only these immutable finalized inputs and the intent
hash. Once a sweep sentinel exists, a same-date retry short-circuits before
invoking either raw writer.

Both raw-writer entrypoints, present-time kill execution, control finalization,
and look closure share one per-campaign advisory file lock. The closure check
and same-date sentinel check occur after acquiring that lock, and the final
sweep holds it through input finalization, control/monitoring persistence, and
sentinel fsync. This makes “execution before write” versus “write before
execution” an ordered fact instead of a race.

Campaign-derived data is namespaced:

```text
data/research/decision_campaigns/<campaign_id>/
  campaign_snapshot.json
  inputs/<date>/input_set_intent.json
  inputs/<date>/<stem>.json
  control.jsonl
  control_state.json
  return_quarantine.json
  paired_monitoring.json
  closure.json
  authorizations/look_1.json
  looks/decision_look_<date>.json
```

The original six-row control is archived under
`options-wave3-20260709/control.jsonl` and sealed with its SHA-256 in
`campaign_snapshot.json`. The legacy global `control_1n.jsonl` is no longer a
writer target after cutover.

Both campaigns receive exclusive-created snapshots. The new snapshot must
exist before its first eligible sweep and binds:

- canonical campaign-config bytes and hash;
- protocol/amendment path and Git commit;
- exact stems, control identity, both family sizes/FDR methods, q, bootstrap
  count/seed/confidence, block-length policy, and fixed-sample policy;
- activation timestamp and earliest eligible date;
- the nine `strategy_trials` row IDs registered for this restart;
- writer/generator Git SHA.

An existing snapshot may be reused only when its bytes/hash match exactly.

For the new campaign, a control row has the following shape (dates are
illustrative, not activation authority):

```json
{
  "schema_version": 1,
  "campaign_id": "options-wave3b-survivors",
  "control_id": "control-ew9",
  "date": "2026-08-03",
  "return": 0.00123456,
  "member_stems": ["nine exact sorted stems"],
  "member_count": 9,
  "source_input_sha256": {"stem": "64-lowercase-hex"},
  "input_set_intent_sha256": "64-lowercase-hex",
  "campaign_snapshot_sha256": "64-lowercase-hex",
  "semantic_sha256": "64-lowercase-hex",
  "generated_at": "2026-08-03T22:33:00Z",
  "generator_git_sha": "40-lowercase-hex"
}
```

Control writing is append-only:

- Existing rows are never recomputed or replaced.
- A same-date recovery rerun recomputes and verifies the stable semantic
  fields (campaign/control/date, return, members, snapshot, and finalized-input
  hashes), then
  reuses the stored row even though volatile generation metadata would differ.
  A semantic mismatch fails loud.
- A date is appended only when every campaign control member has exactly one
  finite raw return for that date.
- The date must equal the current successful final sweep's `as_of`, be at or
  after campaign activation, and be strictly later than the last stored date.
  An arbitrary historical invocation is rejected, so the writer cannot
  backfill after observing later data.
- Missing members withhold the date. They never shrink `member_count`.
- `member_stems` must equal the campaign's exact sorted control membership.

The paired-monitoring writer accepts explicit challenger/control paths,
outputs `paired_monitoring.json` inside the campaign directory, fails loud on
the verdict-bearing Family-A inputs, and contributes its hash to the sweep
sentinel. It remains monitoring-only.

## 7. Decision-look artifact

The generator consumes an explicit `campaign_id` and an explicit look cutoff.
It never derives a campaign from mutable manifest state. The default database
connection uses `get_db()`, not a bare `SibylDatabase()`.

`strategy_trials` gains `current_n_trials_as_of(db, cutoff)` using
`registered_at <= cutoff`. The look records the count, cutoff, table name, and
query-policy version so rerunning an older look after a later registration does
not change its DSR penalty.

Each look artifact includes (the dates below illustrate the non-authoritative
2026-08-03 activation example):

```json
{
  "schema_version": 2,
  "campaign_id": "options-wave3b-survivors",
  "campaign_snapshot_sha256": "64-lowercase-hex",
  "protocol_path": "docs/preregistration/2026-08-19-decision-protocol.md",
  "protocol_sha256": "64-lowercase-hex",
  "protocol_git_sha": "40-lowercase-hex",
  "look_authorization_sha256": "64-lowercase-hex",
  "look_date": "2026-09-14",
  "cutoff_at": "2026-09-14T22:32:11Z",
  "cutoff_sweep_sentinel_sha256": "64-lowercase-hex",
  "generated_at": "2026-09-15T22:45:00Z",
  "generator_git_sha": "40-lowercase-hex",
  "n_trials": 21,
  "n_trials_as_of": "2026-09-14T22:32:11Z",
  "m_family_a": 9,
  "fdr_method_family_a": "benjamini_yekutieli",
  "m_family_b": 3,
  "fdr_method_family_b": "benjamini_hochberg",
  "fdr_q": 0.10,
  "statistics_policy": {
    "version": 1,
    "bootstrap_n": 1000,
    "bootstrap_seed": 42,
    "confidence": 0.95,
    "block_length_policy": "max_3_round_cuberoot_n"
  },
  "family_a_stems": ["nine exact stems"],
  "control": {
    "control_id": "control-ew9",
    "n_unique_dates": 30,
    "first_date": "2026-08-03",
    "last_date": "2026-09-14",
    "dates_sha256": "64-lowercase-hex",
    "return_variance": 0.0001,
    "member_count": 9,
    "member_stems": ["nine exact stems"]
  },
  "kill_execution_refs": [],
  "family_a": ["complete per-sleeve records"],
  "family_b": ["complete informational records"],
  "verdict": "CONTINUATION",
  "verdict_reason": "pre-declared branch text"
}
```

Each Family-A sleeve record contains:

- `stem`, `n_obs`, `paired_dates_sha256`, and `evaluable`;
- `non_evaluable_reasons`;
- mean delta;
- raw and BY-adjusted p-values for both directions;
- DSR and PSR diagnostic;
- `killed` and `kill_execution_event_id`;
- both gate booleans, falsification state, and §5 branch.

For a non-evaluable sleeve, both BY inputs are `1.0`, DSR and PSR are JSON
`null`, every gate is false, and the reasons name the failed conditions.

For sorted Family-A inputs `p_(1) <= ... <= p_(m)`, BY adjusted values are
`min(1, min_{j>=i}(m * H_m * p_(j) / j))`, mapped back to their original
slots, where `H_m = sum(1/k, k=1..m)`. Rejection is
`adjusted_p <= fdr_q`, i.e. **non-strict**, per the registered
`fdr_reject_operator = "le"`.
This monotone adjusted-value definition, including ties and `p=1`, is
golden-tested; merely passing `q/H_m` to the BH helper is insufficient because
that would still report BH-adjusted values.

**Rejection operator — deliberate amendment, not drift.** The original
protocol §§4–5 and `generate_decision_look` gate on a strict `q < 0.10`, while
the shared `backtest_gate.benjamini_hochberg` helper marks its own significant
set with a non-strict `qv <= q` and the look then discards that set and
re-thresholds strictly. The shipped code therefore already disagrees with
itself, so "match the code" cannot settle the question. The new campaign adopts
the textbook BH/BY convention (`<=`) prospectively, and the disagreement is
resolved structurally rather than by fiat: `fdr_reject_operator` becomes a
frozen per-campaign field, the sealed campaign keeps `"lt"` so its closure is
computed exactly as registered, and the look calculator and verifier read the
operator **from the campaign spec**, never from a module-level `BH_Q`
constant. A registered value that the code does not read is the same defect
class as the mutable-manifest family; this closes it for the threshold too.

The boundary is reachable, so it is asserted rather than assumed. Bootstrap
p-values are count proportions over `bootstrap_n = 1000` resamples, so they lie
on a `k/1000` lattice and attainability is decidable:

| Family | Method | Boundary equation at `q = 0.10` | Exactly `0.10` attainable? |
|---|---|---|---|
| A, new campaign | BY, `m=9` | `7129k = 28000j`, needs `7129 \| j` for `j <= 9` | No — `9 * H_9 = 7129/280` and 7129 is prime |
| B, new campaign | BH, `m=3` | `3k = 100j` | Yes: `j=3, k=100`, `p_(3) = 0.100` |
| A, sealed campaign | BH, `m=11` | `11k = 100j` | Yes: `j=11, k=100`, `p_(11) = 0.100` |

Family A's immunity is an accident of `m = 9` and `bootstrap_n = 1000`, not a
design property — change either and it evaporates. Family B and the sealed
closure land exactly on the boundary, so the operator is load-bearing there.
Golden tests pin all three rows.

Family B remains informational and uses the original protocol's
Benjamini–Hochberg correction at frozen `m=3`, separately per direction. The
futures comparator is required for this new campaign look; the old
2026-08-19-only `m=2` fallback does not carry forward.

No input row after `look_date` enters a look. The artifact records the maximum
source date for every input. The cutoff is the successful row-30 sweep
sentinel's actual `completed_at`, not the nominal timer minute; the same
timestamp governs `strategy_trials`. A missing/stale sentinel, unauthorized
look, invocation before the authorized buffer date, or insufficient
sample-size trigger exits nonzero without writing an authoritative artifact.

The sealed original campaign receives `closure.json`, not a normal release
look. It records `m=11`, the exact six control dates, both kill execution
references, `state="terminated_non_evaluable"`, and no VALIDATED/FALSIFIED
campaign verdict. This avoids pretending that a six-date termination is an
authorized statistical look.

Closure persistence is fail-closed across crashes. A kill event without its
deterministic safety closure, or an authoritative look artifact without its
deterministic completed-look closure, is `closure_pending`, never an open
campaign. Producers stop. Only the matching recorder/dispatcher may recover by
verifying the already-fsynced event/artifact and exclusive-creating the exact
closure. Release verification requires the completed closure hash and its
backlink to the authoritative look hash.

## 8. Scheduled runner

A daily Mon–Fri timer invokes a scheduled-look dispatcher at 22:45 UTC. The
dispatcher:

1. loads the accruing campaign;
2. verifies the 22:30 Python return sweep's same-date success sentinel;
3. verifies the pre-sample settlement reconciler pass;
4. counts valid shared control dates;
5. once the count is at least 30, records the chronologically thirtieth shared
   date as the authorized `look_date`; authorization binds the corresponding
   sweep `completed_at`, sentinel hash, first-30 control hash, snapshot hash,
   and buffer date;
6. generates one idempotent authoritative artifact no earlier than the next
   business day, still filtering inputs at the recorded cutoff;
7. refuses a second artifact for the same look.

The timer is only a liveness mechanism. The dispatcher enforces sample size,
cutoff, freshness, and idempotence itself, so a manual or persistent catch-up
run cannot bypass the protocol.

After the one artifact is written, the dispatcher seals the campaign against a
second look. A later campaign requires another prospective §9 amendment.

The runtime seal is an exclusive-created `closure.json`, independent of the
checked-in config state. It records campaign/snapshot hashes, closure type
(`completed_after_look` or `terminated_safety`), closing look/event hash,
last eligible date, `closed_at`, and writer Git SHA. Every raw-to-finalized
input path, control writer, authorization, and dispatcher checks for this
closure before work and refuses a closed campaign.

An already-fsynced kill event or authoritative look without its deterministic
closure is treated as `closure_pending`, not open. Producers stop, and only
the matching recorder/dispatcher may verify the persisted bytes and finish
that closure.

A new survivor safety trip uses a present-time `kill_execution` event, not the
historical reconstruction type. The operator recorder consumes a schema-v2
recommendation plus hashed unit-stop evidence, appends the execution, and
exclusive-creates `closure.json` with `terminated_safety`. It never removes
the slot, substitutes a return, or permits a later look for that campaign.

## 9. M1/M2 fail-closed verification

The substantive verifier is Python; `verify_release_criteria.sh` only invokes
it and maps its structured result to M1/M2.

M1 PASS requires:

- schema version 2 and an authorized campaign/look;
- exact campaign snapshot hash, stems, and `m`;
- generation after the cutoff and fresh final-sweep evidence;
- a recognized §5 verdict;
- every required per-sleeve field with correct nullability;
- correct raw/BY directionality and non-evaluable `p=1`;
- `n_trials` equal to the as-of database provenance;
- exact snapshot/protocol/authorization/sentinel hashes;
- a `completed_after_look` closure whose hash is verified and whose closing
  look hash matches the authoritative artifact;
- exact campaign-restart trial IDs;
- no quarantined return entering any input;
- a byte-for-byte match between every derived statistic and a fresh invocation
  of the shared pure look calculator (p-values, adjusted values, DSR/PSR,
  gates, branches, and final verdict).

M2 PASS requires, for the same `campaign_id` and look:

- exactly 30 parseable, finite, distinct, ascending control dates at or before
  the authorized cutoff (later append-only rows are ignored);
- exact control membership on every row;
- every control value re-derived from the hashed finalized campaign inputs;
- every finalized-input hash re-derived from its exact preserved intent bytes,
  with each all-nine intent hash and raw-source hash verified;
- at least one Family-A sleeve with 30 paired dates;
- nonzero paired-excess variance for at least one sleeve;
- date hashes and counts equal to the look artifact;
- no date outside the campaign or look cutoff.

Corrupt, duplicate, disjoint, stale, one-member, or fabricated files fail.
M1 and M2 may not pass from different campaigns.

## 10. M5 continuous-green evidence

The initial six-hour proposal cannot guarantee a green hourly sample because
crypto predictions are recorded throughout the day and cross the exact 21-day
age boundary between fixed six-hour slots. Given the reconciler takes roughly
two seconds, it runs hourly at `HH:35`; the read-only sampler follows at
`HH:45`. This spends under a minute of reconciler runtime per day and aligns
repair with the evidence clock.

An hourly read-only sampler runs at `HH:45` and appends:

```json
{
  "schema_version": 1,
  "sampled_at": "2026-09-09T21:45:00Z",
  "report_generated_at": "2026-09-09T21:44:59Z",
  "status": "pass",
  "degraded": false,
  "errors": [],
  "failing_checks": [],
  "warning_checks": [],
  "n_status_checks": 37,
  "host": "gmk",
  "git_sha": "40-lowercase-hex",
  "rule_version": 1
}
```

M5 green-window PASS requires:

- an observed span of at least 24 hours;
- at least 25 hourly samples;
- no adjacent gap greater than 90 minutes;
- every sample has `status` in `{pass, info}`;
- every sample has `degraded == false`, no singular `error`, and empty
  `errors`;
- no sample contains a failing check;
- every sample evaluates at least one real status check;
- report age at sampling is at most five minutes;
- timestamps are not in the future and report age is never negative;
- at least 24 successful reconciler receipts occupy 24 distinct expected
  hourly slots inside the same window;
- every counted receipt is `domain=crypto`, `dry_run=false`, `use_api=true`,
  `trigger=systemd`, and names the exact reconciler service unit;
- every counted receipt starts 0–300 seconds after its exact `HH:35` slot;
- the expected slots are the 24 `HH:35` timestamps in the trailing 24 hours,
  so older successes cannot mask a missed recent hour;
- each counted receipt completed no later than the `report_generated_at` of
  its immediately following `HH:45` health sample; a later reconciliation
  cannot retroactively make an earlier sample green;
- every sample/receipt in the qualifying suffix comes from one host and Git
  SHA matching the verifier's deployed HEAD. A deploy-identity change resets
  the clock; older history before that break remains valid audit history.

The binding is to the **deployed checkout's** HEAD, not to `origin/main`.
Merging does not reset the clock; *pulling on the production host* does. The
operational requirement is therefore a 24-hour **deploy hold on gmk**, not a
repository code freeze — main may keep merging throughout, and the hold is one
paused post-merge hook. §12 step 14 makes this explicit; the M5 verifier names
it in its failure text so the requirement is discovered from tooling rather
than from re-reading this spec during a release.

What the binding defends is the identity of the *measuring apparatus* across
the window. Sample status already captures the measured system's behaviour; a
broken strategy shows up as failed samples whatever the SHA. Only the SHA
catches the measurer changing mid-window — a health-module or reconciler edit
that redefines "green" while the window accrues, or a verifier that differs
from the code which emitted the evidence. That is the ADR-021 incident class at
the monitoring layer, so dropping the binding is not an option.

Two cheaper alternatives were considered and rejected. Binding to an
operator-declared freeze SHA chosen after the window is selection on the
outcome — pick whichever SHA happens to own a clean 24 hours — reintroducing
exactly the discretion the gate removes; declared *before* the window it is
merely §12 step 14 with extra bookkeeping. Hashing only "measurement-relevant"
paths makes the relevance boundary itself the drift vector: a shared util,
config, or dependency outside the manifest silently weakens the binding, which
is the implicit-scope judgment that caused the original incident. Revisit
path-scoped hashing only if M5 becomes a recurring gate rather than a
once-per-release one.

`n_status_checks` counts nested invariant/check statuses and explicitly
excludes the report's top-level summary status. A vacuous top-level PASS with
no real checks is not green.

`warn` remains non-blocking for the portal but is not green for this 24-hour
release window. A warning, malformed/degraded sample, or failed reconciler
receipt resets the window.

The reconciler runner exits nonzero when `errors` is non-empty or
`n_api_errors > 0`; legitimate unresolved markets and bounded backlog remain
reported but nonfatal. The portal does not cache a degraded or errored report.

## 11. M4 identity and promotion provenance

The existing signed thresholds remain:

- candidate: `mlb_20260712`;
- candidate version: `0`;
- baseline: market;
- `n_target = 100`;
- tolerance: `+0.01`;
- absolute Brier ceiling: `0.25`.

The watcher, checker, and release verifier pin all six values. An explicitly
requested model missing from the registry or carrying another version fails
closed; it never falls back to version 0.

The look query resolves the qualifying promotion event first and selects the
first 100 usable forecasts at or after its exact `occurred_at`. It carries
prediction and settlement identities through pre-game deduplication; no
shadow-era or pre-promotion row may advance coverage.

An evidence lock prevents a later weekly sports promotion from displacing
`mlb_20260712 v0` while its verdict is `INSUFFICIENT_N` and `n_used < 100`.
Training, candidate registration, and merit evaluation continue normally.
Only the status flip is held. This prepares the contingency candidate without
forcing it or changing its merit thresholds. Production callers default to a
fail-closed PG evaluation of the signed rule; dependency injection is only a
test seam.

One new Alembic migration adds append-only `model_promotion_events`. Its
revision number is allocated against the then-current head at implementation
time and is deliberately not pinned here: `058` is already taken by the
in-flight incident-escalation migration, and a plan that pins a number races
every other branch for it. A future PG promotion
and its event insert occur in the same transaction. The event records:

- event ID, source, applied state, and timestamp;
- domain;
- candidate/incumbent IDs and versions;
- before/after statuses;
- validation sample count;
- metric values, deltas, and effective gate thresholds;
- incumbent live-game count and evidence-lock result;
- optional canonical forward-M4 rule and SHA-256, bound to a preallocated event
  ID when the contingency path is armed;
- dry-run flag and git SHA;
- whether the event is transactional or retroactive;
- provenance completeness plus explicitly unknown/inferred fields;
- an evidence URI/hash when provenance is reconstructed.

The JSON registry backend mirrors events to a JSONL audit file for local tests;
production M4 relies on the PG transaction.

The `mlb_20260712 v0` promotion predates that migration, so it cannot honestly
be made transactional after the fact. One exact legacy import is permitted
only when a retained structured July-12 journal export contains matching
`sports_promotion.decision` (`promote=true`, `dry_run=false`) and
`sports_promotion.promoted` records for that identity under one systemd
invocation ID. The importer derives occurrence time from journald, marks
unavailable historical fields unknown rather than manufacturing values,
persists the exact source bytes outside `/tmp`, hashes them, never changes
registry state, and stamps the event
`source="sports_promotion_legacy_import"`, `retroactive=true`, and
`transactional=false`. The current registry row is corroboration only and
cannot fill missing historical statuses, metrics, timestamp, or Git SHA. If
that source evidence is unavailable, M4 must wait for a future ordinary merit
promotion; re-promoting the current model solely to manufacture provenance is
prohibited.

Task-0 captures and hashes a preliminary source assessment but does not start
an unlock clock. After the signed rule/status code is deployed under the
operational promotion hold, one finalizer derives and exclusive-creates
`legacy_provenance_status.json` with `status="available"` or
`status="unavailable"`. Its invocation time is the prospective `recorded_at`.
A typed, versioned loader requires the final sorted manifest to contain the
exact status bytes and every inspected source it names. It rejects tampering,
a missing hash, wrong identity/rule/deployed-code hash, a non-durable
production path, or a future/naive boundary. The status artifact also binds
the exact incumbent identity, market baseline, `n_target=100`, tolerance
`0.01`, absolute ceiling `0.25`, and the ADR/code rule hashes before any
unlock outcomes accrue. An unavailable status permanently disqualifies the
incumbent's exact M4 path, but it does not hold every later promotion forever.
Its immutable `recorded_at` becomes the boundary for that separately typed
100-game market-comparison unlock, and every selected row must be at or after
it. At 99 usable post-boundary games the evidence lock still holds; a rendered
PASS or FAIL at 100 releases the lock only with
`release_path="forward_only"` and `qualifies_m4=false`. That unlock never
synthesizes a promotion event and never qualifies `mlb_20260712 v0` itself for
M4.

The M4 watch writes immutable timestamped artifacts plus an atomic latest
pointer. Each verdict contains `generated_at`, schema/rule versions, candidate
identity, signed thresholds, coverage, both Brier scores, both headrooms,
verdict, git SHA, and the qualifying promotion-event ID.

M4 PASS requires an exact `mlb_20260712 v0` PASS at `n_used >= 100` joined to
either:

- an `applied=true`, transactional, non-retroactive
  `source="sports_promotion"` event for the same identity; or
- the one exact hash-backed legacy import described above.

A manual registry flip, JSON-backend event, dry run, un-hashed legacy record,
or identity mismatch never qualifies.

If look 1 FAILS, the existing ADR-025 revoke action stands. The next ordinary
merit-gated candidate then follows the signed forward gate. The same typed
artifact/verifier schema supports `mode="forward"` with an explicit
candidate/version, qualifying transactional promotion event, anchor,
checkpoints, tolerance, ceiling, and recomputed window hash. No threshold is
amended in response to the current 0.001383 absolute-ceiling headroom.

Forward mode is eligible only after either look 1 has rendered PASS or FAIL or
the signed unavailable-provenance unlock has rendered its 100-game PASS or
FAIL; neither accumulating path is sufficient. Before the next ordinary
merit-gated promotion, its rule is built around a preallocated event UUID and
passed with the promotion provenance. The PG transaction makes the registry
flip, event, and canonical rule/hash visible atomically, so there is no
post-promotion/pre-rule prediction interval. The rule pins the existing
ADR-025/code contract: anchor excess `-0.0096`, checkpoints `(19, 50, 100)`,
tolerance `0.01 * sqrt(100 / n)`, and absolute Brier ceiling `0.25` only at
the final 100-game checkpoint. Its final PASS requires 100 genuine
post-promotion forecasts and every predeclared checkpoint; a breached
checkpoint remains a permanent FAIL.

Both look-1 and forward M4 verification require the promotion to precede the
first selected live forecast, every selected row to be post-promotion, artifact
generation after the completed evidence window, production as the candidate's
post-status, coherent incumbent status transitions when known, and future
transactional gate metrics/deltas consistent with their recorded thresholds.

## 12. Rollout and PR boundaries

This design is implemented as three plans plus one
small activation-only amendment:

1. `2026-07-27-v11-campaign-look-integrity.md`
   - §9 amendment, campaign model/events, kill execution record, immutable
     control, look generator/scheduler, M1/M2 verifier, **and the shared
     release-verifier harness (Task 7)** that plans 2 and 3 build on.
2. `2026-07-27-v11-m5-continuous-health.md`
   - reconciler cadence/error semantics, hourly evidence, 24-hour verifier.
3. `2026-07-27-v11-m4-promotion-provenance.md`
   - pinned candidate, evidence lock, transactional promotion events, M4
     artifacts/verifier.
4. activation-only PR after the machinery is deployed and reviewed
   - concrete future start session in config and §9, no code or threshold
     changes.

Merge order 1 → 2 → 3 is a **hard dependency, not conflict avoidance.** Plan 1
Task 7 lands the shared harness — the `src/sibyl/release/` package (including
the SSH-invocation and JSON-result helpers all three gates need, which would
otherwise be written three times), the per-gate dispatch convention in
`verify_release_criteria.sh`, a shared `conftest.py`, and ADR-026 pre-sectioned
with headed placeholders for M4/M5. Plans 2 and 3 may be *drafted* in parallel
once this umbrella spec merges, but neither can be *implemented* until Task 7
exists: each begins by consuming a package and a dispatch contract that Task 7
creates.

The earlier claim that M5 and M4 "may be developed independently" was
contradicted by the plans' own file lists, which named a test module as
"Modify (created by campaign plan Task 7)" — you cannot modify a file that does
not exist. That is the same registered-statement-versus-reality defect the rest
of this design exists to remove, so it is corrected here rather than papered
over with a rebase note.

The coupling surface is deliberately shrunk instead of being extracted into a
fourth plan. Task 7 ships **per-gate test modules**
(`test_verify_release_criteria_m1_m2.py`, `_m5.py`, `_m4.py`) plus one shared
`conftest.py`, so plans 2 and 3 *create* their own files rather than all three
editing one. With that split the only genuinely shared edits left are
`verify_release_criteria.sh` (one function per gate, fixed order) and ADR-026
(pre-sectioned), both of which rebase mechanically. A standalone "plan 0" was
considered and rejected: the shared surface is one package, one dispatcher and
one conftest, merge order is already serial, and a fourth planning document for
something with no standalone behaviour is process overhead with no concurrency
to win for a single operator.

Each plan carries a `Depends on:` header stating this explicitly.

Production cutover:

1. disable both existing return-writer timers and verify their services are
   inactive;
2. from that quiesced state, export/hash the July-17 kill journals, July-12
   MLB promotion journals, campaign-log bytes, current raw return files, and
   exact registry row; preserve them durably;
3. operationally hold MLB production flips until the evidence-lock code is
   deployed, while continuing training/evaluation;
4. verify the already-disabled butterfly/gamma units remain inactive;
5. deploy the code/config in `planned` state with new timers disabled;
6. under the MLB hold, finalize the typed legacy-provenance status against the
   deployed code, then conditionally import only an available legacy event and
   deploy/test the signed lock before re-enabling weekly promotions;
7. append both reconstructed July-17 kill events and quarantine their later
   raw rows;
8. archive/hash the six original control rows;
9. register nine restart trial attempts;
10. merge/deploy the activation-only PR naming a future session, then
   exclusive-create the activation snapshot;
11. enable the two return writers, hourly M5 timers, and scheduled-look
    dispatcher for that session;
12. verify the first all-nine finalized inputs, control row, and sentinel
    contemporaneously;
13. start the fixed 30-date clock from that first valid row;
14. place the gmk deploy hold, confirm it in the deploy log, then collect a
    24-hour M5 green window before the authoritative look. The hold pauses the
    production host's pull/restart loop only; `main` may keep merging. Record
    the held SHA in the release evidence. Any pull inside the window restarts
    the 24 hours;
15. run `just release-check-v11` **before lifting the hold**, and only after
    the new campaign's look and M4 evidence both exist. Lifting the hold first
    invalidates the window it was protecting.

If any historical hash changes, a killed persisted state emits another row,
the new control misses a member, or campaign identities disagree, the cutover
stops fail-closed and the sample clock does not start.

## 13. Required test classes

- Frozen campaign loader rejects every membership/config drift.
- Recommendation and reconstructed-execution schemas round-trip independently.
- Both July-17 kills remain slots in the original `m=11` closure.
- Neither killed sleeve appears in the new `m=9` campaign.
- Every historical post-kill row is quarantined and no new one can emit.
- Original control archive matches its golden SHA-256 after every rerun.
- Both campaign snapshots are exclusive-created and hash-stable.
- A planned campaign cannot accrue; activation requires a reviewed concrete
  future date and quiesced-writer evidence.
- New control with one missing member withholds; it never writes `m=8`.
- Finalized campaign inputs remain byte-stable even if the mutable raw
  same-date series is later rewritten.
- A partial member-write crash recovers every missing member from the
  pre-existing all-nine intent; it never mixes later raw views.
- Same-date semantic recovery succeeds after a sentinel-write crash; a
  semantic mismatch or historical backfill attempt fails.
- Six old dates never contribute to the new campaign's observation count.
- Bounded statistical primitives prove post-look rows cannot affect p-values,
  adjusted values, DSR/PSR, gates, or verdict.
- Non-evaluable rows persist null DSR/PSR and BY p/q of 1.
- BY adjusted values are monotone and golden-tested for ties and `p=1`; Family
  B remains BH at exact `m=3`.
- Rejection uses the campaign's registered `fdr_reject_operator`, never a
  module constant. The Family-B `p_(3) = 0.100` boundary case is rejected under
  `"le"` and not rejected under `"lt"`; Family A's verdict is identical under
  both. A look artifact whose recorded operator differs from its campaign's
  fails M1.
- Nine campaign-restart trials register once; `n_trials >= 21` is resolved as
  of the sentinel completion cutoff.
- The two exclusions shrink `family_size` to 9 but leave
  `registered_family_size` and the writer's PSR/DSR `n_trials` at 11; a
  withheld or killed sleeve is still a trial. A genuinely added arm raises the
  floor, so it is monotone rather than hardcoded.
- Pre-cutoff, unscheduled, stale-sweep, and duplicate looks fail without an
  artifact.
- M1/M2 reject fabricated, corrupt, duplicate, disjoint, zero-variance, or
  wrong-campaign evidence plus mutations to p/q, DSR/PSR, gates, branches,
  verdict, source hashes, snapshot hash, authorization hash, or sentinel hash.
- M5 window rejects gaps, warnings, degraded-info, errors, stale reports, and
  fewer than 24 distinct eligible hourly reconcile slots.
- M5 rejects dry-run/no-API/wrong-domain/manual/clustered receipts, mixed
  host/SHA evidence, future timestamps, and a verifier HEAD mismatch.
- M5 rejects a 301-second late catch-up and a missing recent slot even when an
  older 24th receipt exists; a 300-second delay is the inclusive boundary.
- M5 rejects a receipt that completes after its paired health report was
  generated; equality at the boundary is accepted.
- Old-SHA history followed by a complete new-HEAD suffix passes, while an
  identity change inside the trailing window resets it.
- A top-level PASS with zero nested status checks fails as vacuous.
- Reconciler exits nonzero on API/summary errors.
- M4 rejects wrong candidate/version, missing promotion event, manual
  promotion, wrong thresholds, insufficient coverage, stale artifacts, and
  any legacy event that is not the exact hash-backed July-12 reconstruction.
- M4 rejects promotion after the first forecast, pre-promotion look rows,
  incoherent status transitions, dry runs, and future gate metrics that do not
  satisfy their recorded thresholds.
- M4 forward mode rejects an accumulating look 1, non-transactional/operator
  promotion, retrospective rule activation, missing/breached checkpoints, or
  fewer than 100 post-promotion forecasts.
- M4 forward mode rejects a promotion event that does not atomically contain
  the exact canonical forward rule/event ID/hash visible with the status flip.
- M4's unavailable-provenance unlock holds at 99, releases only
  `forward_only` at a rendered 100-game result, and can never qualify the
  incumbent for M4.
- M4 forward mode rejects any anchor other than `-0.0096`, any checkpoint
  sequence other than `(19, 50, 100)`, a tolerance other than
  `0.01 * sqrt(100 / n)`, or application of the absolute ceiling before
  `n=100`.
- Subprocess-level release tests map remote nonzero, empty, malformed, or
  contradictory output to FAIL.
- Present-time survivor kill execution writes a safety closure; every writer
  and dispatcher refuses both safety-closed and look-completed campaigns.
- A crash between kill/look persistence and closure creation is
  `closure_pending`; producers remain stopped until exact deterministic
  recovery, and M1 verifies the completed closure backlink/hash.
- Evidence lock holds status flips only; training and merit evaluation still
  run.

## 14. Consequences

### Positive

- Safety actions no longer rewrite the experiment they terminate.
- M1/M2 prove the same campaign and the same inputs.
- The release no longer depends on a mutable `active` roster or a one-time
  health probe.
- The original failure remains auditable rather than being hidden by a
  survivor rewrite.
- A future reader can distinguish model-selection multiplicity (`m`) from
  cumulative research multiplicity (`strategy_trials`).

### Negative

- v1.1 moves from the August window to at least 30 valid sessions after the
  future activation amendment.
- Three implementation PRs, one activation-only PR, and one migration are
  required before the release clock is trustworthy.
- The campaign machinery becomes more explicit than the original lightweight
  JSONL workflow.
- The nine-survivor campaign answers a new question; it cannot rehabilitate
  claims about the terminated 11-sleeve family.

### Revisit triggers

- Another survivor hits a deterministic kill: close the nine-member campaign;
  do not invent a third comparator regime inside it.
- The activation-only PR misses its named future session: choose another
  prospectively reviewed session; never recover it by backfill.
- M4 look 1 FAILS: execute ADR-025's revoke and advance only the next ordinary
  merit-gated candidate.
- M5 cannot hold 24 hours green after hourly pre-sample reconciliation:
  investigate the
  primary settlement poller; do not further raise stale thresholds merely to
  green the release.
