# MLB successor training + promotion gate (SIGNED 2026-09-02)

**Status: SIGNED — operator, 2026-09-02 (panel-reviewed F17, 7 legs; v2 was the
adjudicated response; v3 records what sign-off diligence then discovered — §0b).
NO successor MLB fit gated by this document is trained before this signature**
— a gate written after the candidate exists is written by someone who has seen
the candidate (the A7/A8 lesson). The former ⚠️ blanks are resolved in place
below (§0b demotion; §2 floor re-base + waiver; §6 freeze record).

## 0. Situation being gated

`mlb_20260712` was REVOKED 2026-08-08 — the system's first completed
pre-registered verdict (ADR-025 look-1 at n=100/100: excess +0.0139 > +0.01 AND
Brier 0.2592 > 0.25; post-mortem #1764). `get_production("mlb")` is None;
production behavior is the market-follower fallback; `/etc/sibyl/paper-mlb.toml`
is pinned (audit #1765 fires on the next promotion). M4 (ADR-026) is
accrual-bound on exactly this promotion. The 2026 MLB regular season ends
**Sunday 2026-09-27** (not "~Oct 1").

## 0b. What sign-off diligence found (2026-09-02) — the hazard had already fired

The draft's premise "`get_production("mlb")` is None" was TRUE when the repo's
records last looked (2026-08-08) and FALSE within a day: the 2026-08-09 weekly
retrain **registered `mlb_20260809` directly as `production`** — `registered_at`
and `updated_at` one second apart (03:45:01/03:45:02 UTC), no gate decision, no
promotion event in any journal scope. The ungated-successor event this document
exists to prevent had already happened, silently, 24 days before sign-off.
Facts as found: the label has ZERO live record (`live_validated=false`, no
sidecar, no paired games); nothing serves it (the paper config remained pinned
to the revoked artifact — the #1765 "severed wire" state, live since 08-09);
and the weekly gate has been treating it as incumbent for Δ-comparisons with
the REVOKED `mlb_20260712` in its floor pool (journal, 2026-08-29: "floor:
mlb_20260712 (dominates every gated metric)" — panel F17's OpenAI finding,
observed live).

**Sign-off action, per this document's own rules:** `mlb_20260809` is DEMOTED
to `experimental` at signature (a label flip; nothing on any serving path reads
it, so zero behavioral change). It was never gate-passed, predates this
signature, and is therefore ineligible as THE candidate (§1) and invalid as an
incumbent (no live record). The registry then again matches this document's
premise; the event is preserved here and in the registry history as the
motivating specimen.

## 1. ONE candidate — the whole document's budget

**This pre-registration covers exactly ONE candidate's full journey.** All seven
panel legs flagged the same hole: weekly retrains against one fixed anchor are
an unregistered sequential-testing channel (each week a fresh draw at
τ(19) ≈ 0.0229). Therefore:

* The candidate is **the first artifact minted by the standard weekly recipe
  after sign-off** (its `trained_at` must postdate the sign-off timestamp;
  the promotion tooling refuses otherwise). It is pinned by
  `(model_id, model_version)` for the life of this document, through the
  off-season.
* Later weekly retrains are **shadow-only** until this candidate reaches a
  forward-gate verdict — no displacement, no swap of an accruing candidate
  before PASS/FAIL (a candidate heading toward a breach at n=35 must be allowed
  to breach).
* **FAIL at any checkpoint = this document is SPENT.** A next successor
  requires a fresh pre-registration that states its own multiplicity accounting
  (attempt number against the same anchor, and either an α-spend or an anchor
  ratchet — the choice is that document's to justify, not this one's).
* The operator affirms at sign-off that **no exploratory successor training or
  evaluation has been run** since the revocation; any that has is listed in an
  appendix and its artifacts are ineligible.

## 2. Offline candidate gate (paper promotion) — the CODE as it is, disclosed

The gate is `sibyl.autopilot.sports_promotion.evaluate_sports_promotion` /
`auto_promote_domain` **exactly as coded and defaulted at the sign-off SHA**,
with the two places the panel found my earlier prose misdescribing the code
corrected here rather than papered over:

* The Brier leg's default allows the candidate to be worse by up to **+0.005**
  (`sports_promotion.py` — "Brier-not-worse" was my wording, not the code's).
* The floor pool the orchestrator compares against can include deprecated
  artifacts; "revoked models are never baselines" is therefore enforced by THIS
  document's freeze, not by the code: ⚠️ **at sign-off, the operator snapshots
  the componentwise floor** — the named artifact id(s) and the exact holdout
  acc/AUC/Brier values the gate will compare against — into this section, plus
  the absolute legs as coded (≥100 validation samples, bootstrap AUC ≥ 0.53,
  fail-closed). A floor that would be satisfied by an artifact with a revoked
  or contaminated live record is re-based to the absolute legs alone, stated
  here at sign-off. No delta is ever computed across two different holdout
  windows — if the frozen floor's metrics come from an older window, the floor
  artifact is RE-SCORED on the candidate's own holdout by the same trainer
  path, and that re-scored value is the floor (GLM/Kimi: a cross-window delta
  is a comparison the code never computes).

Passing flips the registry `production` label for the **PAPER book only**
(#1050 wiring; #1765 un-pins `paper-mlb.toml` — that flip IS the audited
promotion event). It licenses NO live routing (ADR-004 §7 + operator
`/promote_from_shadow`, untouched).

The **min-incumbent-window precondition is vacuous** for this first successor
(no VALID incumbent — the ungated 08-09 label is demoted at signature, §0b) —
stated explicitly as a WAIVER, **signed by the operator 2026-09-02**, with the
F17 caveat on record: §4's 2026-07-16 panel review assumed an incumbent existed.

**Floor snapshot (⚠️ resolved at sign-off, 2026-09-02):** the coded floor pool
is DISQUALIFIED — the live gate's own journal shows the REVOKED `mlb_20260712`
dominating it (§0b), and the only other prior production labels are the
contaminated pre-ADR-025 lineage. Per this section's rule the offline gate is
**re-based to the absolute legs alone, exactly as coded** (≥ 100 validation
samples, bootstrap AUC ≥ 0.53, finite metrics, fail-closed) **plus two
pre-declared bars where the code had none**: offline holdout Brier ≤ 0.25 (the
ADR-025 ceiling, applied offline) and holdout accuracy ≥ 0.53 (matching the
AUC leg's floor). The August weekly experimental cohort's holdout range
(acc ≈ 0.517–0.558, AUC ≈ 0.503–0.577, Brier ≈ 0.246–0.250) is recorded as
CONTEXT, never as a floor.

## 3. Live gate — ADR-025 §4 forward gate, cited not amended

The live evaluation is `sibyl.autopilot.live_secondary.evaluate_forward_gate`
with every §4-frozen parameter unchanged — comparator (same-game market-paired
excess over the first-n genuine pre-game settled games), anchor (**mlb_v1's
−0.0096 over its 19 paired games** — the last VALID production record; the
anchor is a 19-game estimate and is used exactly as §4 froze it, noise
acknowledged, not re-derived), checkpoints **19/50/100** prefix windows,
**τ(n) = 0.01·√(100/n)**, FAIL iff excess > anchor + τ(n) at any reached
checkpoint (earliest breach renders), PASS only at n=100, else ACCUMULATING =
default-stick, Brier ≤ 0.25 ceiling at the final checkpoint only.

**Fail action, stated in §4's own words:** the revoke is
**operator-executed and nondiscretionary** — "auto" means no discretion on the
verdict, not an unattended actuator (ADR-025 §4.3); the three pre-declared
process-failure grounds (data-pipeline failure, venue outage, verifiable gate
bug) are the ONLY review surface. Production falls back to the market-follower
baseline.

Everything in §§1–2 and §§4–6 of THIS document is this document's own addition
around §4, not §4 text — the "verbatim" claim is scoped to this section alone.

## 4. Measurement wiring — an activation PRECONDITION, not an assumption

The deployed ADR-025 watch is the **look-1 wrapper**, hard-coded to
`--baseline market` and `mlb_20260712` — it cannot watch this candidate
(OpenAI, code-grounded). Before the candidate's first live day:

* a forward-watch unit runs `scripts/check_mlb_live_secondary.py --baseline
  forward` with the candidate's exact `(model_id, model_version)` and the §4
  anchor, writing its OWN sidecar (a `watch_*.json` distinct from the look-1
  file);
* one smoke check confirms `accrual_health.m4_reading` picks that sidecar up
  (newest-mtime glob) and that its journal renders ACCUMULATING — never running
  deltas between checkpoints;
* M4's green = the forward gate's first PASS **plus** ADR-026's
  promotion-provenance attestation (the manual half `verify_release_criteria
  --v11` marks MANUAL).

## 5. Calendar honesty

n=19 is plausibly reachable before 2026-09-27; 50/100 carry into the 2027
season under the SAME frozen gate — checkpoints are counts, not dates; the
anchor and τ(n) stay frozen through 2027 (a 2028 continuation would be a new
document). If the season ends before n=19, the gate simply stays ACCUMULATING
— the off-season is `accrual_health`'s expected M4 state, not a stall. No
interim look between checkpoints.

## 6. Freeze record + activation

At sign-off, recorded in this file (sha256, first 16 hex, at signature):
`scripts/retrain_sports_weekly.sh` = `9ce7c9f3ddcf97af`;
`src/sibyl/autopilot/sports_promotion.py` = `4110c10a148bfee6`;
`src/sibyl/autopilot/live_secondary.py` = `78a3a923d1abd727`;
`scripts/check_mlb_live_secondary.py` = `0b51bf15c08c30ad`.
The forward-watch unit does not exist yet (§4 precondition): its sha is added
by a dated note when it is authored with the minted candidate's id. **Sign-off
timestamp: 2026-09-02 (this commit's author date); the candidate's
`trained_at` must postdate it.** The §2 floor is the absolute-legs re-base
above. Then: 1. panel review — DONE 2026-09-02 (v2 was the response);
2. operator sign-off — **DONE 2026-09-02** (§0b demotion; §2 floor re-base +
waiver; this freeze record); 3. the next weekly
retrain mints THE candidate; 4. offline gate, mechanical; 5. forward watch
deployed per §4-precondition; 6. accrual. Deviations = a dated amendment BEFORE
the deviating act; this document governs until the candidate's first
forward-gate verdict, after which a PASS makes it the incumbent and the
min-window precondition re-arms for any later cycle.

---

*Draft v2, 2026-09-02 (VS-11). Sources: ADR-025 §4 (2026-07-16 codification);
post-mortem #1764; `sports_promotion.py`/`live_secondary.py` as deployed; panel
F17 raw legs (7/7 on the baseline and on the sequential channel; OpenAI's two
code-grounded contradictions adopted as §2's disclosures and §4's wiring
precondition).*
