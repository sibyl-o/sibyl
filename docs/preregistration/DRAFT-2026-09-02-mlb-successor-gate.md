# MLB successor training + promotion gate (DRAFT v2 — file BEFORE any training)

**Status: DRAFT pending operator sign-off. NO successor MLB fit is trained until
this gate is signed** — a gate written after the candidate exists is written by
someone who has seen the candidate (the A7/A8 lesson). v2 incorporates the
7-leg panel review of 2026-09-02 (raw legs
`.claude/handoff/2026-09-02/vs4_vs11_panel_F17_raw.md`); the sign-off blanks it
surfaced are marked ⚠️.

## 0. Situation being gated

`mlb_20260712` was REVOKED 2026-08-08 — the system's first completed
pre-registered verdict (ADR-025 look-1 at n=100/100: excess +0.0139 > +0.01 AND
Brier 0.2592 > 0.25; post-mortem #1764). `get_production("mlb")` is None;
production behavior is the market-follower fallback; `/etc/sibyl/paper-mlb.toml`
is pinned (audit #1765 fires on the next promotion). M4 (ADR-026) is
accrual-bound on exactly this promotion. The 2026 MLB regular season ends
**Sunday 2026-09-27** (not "~Oct 1").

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
(no incumbent) — stated explicitly as a WAIVER this document asks the operator
to sign, because §4's 2026-07-16 panel review assumed an incumbent existed
(GLM: an unreviewed regime must be signed as such, not slid past).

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

At sign-off, recorded in this file: sha256 of `retrain_sports_weekly.sh` (and
the MLB trainer entry it invokes), `sports_promotion.py`, `live_secondary.py`,
`check_mlb_live_secondary.py`, the forward-watch unit file; the §2 floor
snapshot (ids + values); the sign-off timestamp the candidate's `trained_at`
must postdate. Then: 1. panel review — DONE 2026-09-02 (this v2 is the
response); 2. operator sign-off filling the ⚠️ blanks; 3. the next weekly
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
