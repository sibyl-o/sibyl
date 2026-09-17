"""CLI: ``sibyl equities revalidate`` — Stream 7c.

ADR-002 §5.1 mandates a quarterly equities-v7 revalidation gate that
either confirms the model still earns its keep (PASS), warns about
emerging drift (WARN), or reports decay (HALT). This CLI implements that
gate. The HALT band is currently ADVISORY — it is classified and paged
but does not stop trading; see ``HALT_AUTHORITY``.

Two execution modes:

* **default (retrain)** — wraps ``scripts/retrain_equities_taskflow.sh``
  for a fresh fit, then reads the resulting model's ``metadata.json``.
  Slower but produces a defensible verdict against current data.
* **``--use-existing``** — reads ``models/<model>/metadata.json``
  directly. Used to seed the first verdict on gmk and for ad-hoc
  re-grades against an already-trained model.

Verdict bands (ADR-002 §5.1 — RETIRED BASIS; the 2026-09-02 restatement was
WITHDRAWN 2026-09-05):

    new_ic  >= 0.111            PASS  (exit 0; persist row)
    new_ic in [0.08, 0.111)     WARN  (exit 1; persist row + alert webhook)
    new_ic  <  0.08             HALT  (exit 3 ADVISORY; persist row, NO sentinel)

    instrument failure          BROKEN (exit 10; no verdict — see EXIT_BROKEN)

    THE BANDS ARE RETIRED-BASIS AND KNOWN WRONG. 0.111/0.08 derive from v7's
    pre-ADR-028 0.139116, so every corrected-basis reading — including the
    deployed artifact's own 0.0474 — classifies HALT. A restatement was written
    and WITHDRAWN (it needs TODOS VS-20 and an operator-signed pre-registration
    ID, and was mis-scaled besides); see THRESHOLD_BASIS. Do not read a verdict
    from these numbers: the containment is HALT_AUTHORITY, not the band.

    THE HALT BAND IS DISARMED, DELIBERATELY AND VISIBLY. ``HALT_AUTHORITY`` is
    False — suspended 2026-09-02 by operator decision on panel F20 (7/7) — so a
    HALT is classified, persisted and paged but writes no sentinel and stops
    nothing. The SE the withdrawn restatement used (0.00424 = 0.0563 / 1.88 /
    sqrt(50)) is dispersion WITHIN one training run; the scheduled path
    RETRAINS, and the across-draw scatter of a fresh retrain — computed at import
    from the recorded operational draws — is roughly 9x larger. EVERY recorded
    corrected-basis draw of this recipe classifies HALT; that count is DERIVED
    (``HALT_ACTUATION_BASIS["n_draws_classified_halt"]`` of ``["n_draws"]``),
    never stored, and every operator-facing string that quotes it is formatted
    from the same data. ``HALT_ACTUATION_BASIS`` records those draws and the
    measurement that re-arms the band (TODOS VS-20, due before the 2027-01-02
    quarterly fire).

Operator runbook: while ``HALT_AUTHORITY`` is False there is nothing to clear
after a HALT — no ``/tmp/sibyl-dx/halt.json`` is written and the executor is
untouched. If halt authority is restored, a HALT writes that sentinel (via
``DXBridge.write_halt``), the Festina executor honors it, and the operator must
clear it manually (``rm /tmp/sibyl-dx/halt.json`` or
``deploy/scripts/clear_shutdown_halt.sh``) — the CLI does not auto-clear.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import statistics
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

console = Console()
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Verdict thresholds (ADR-002 §5.1). Module-scope so tests + dashboards can
# import them and keep the bands in lock-step with the gate logic.
# ---------------------------------------------------------------------------
# THE LIVE BANDS ARE RETIRED-BASIS AND ARE DELIBERATELY NOT RESTATED HERE.
#
# 0.111 / 0.08 were derived from v7's then-measured 0.139116 (ADR-002 §5.1),
# which ADR-028 invalidated: the trainer sampled dates positionally inside a
# per-ticker loop, so a cross-sectional ranker was scored on cross-sections
# holding a median ~27 names of 439. On the corrected basis a HEALTHY model
# scores 0.047-0.056 — BELOW the old HALT band. Measured 2026-09-02 with
# `--use-existing` on models/equities_v7: new_ic=0.0474 -> HALT, sentinel
# written. That is a null of this control, and it failed. Which is why
# HALT_AUTHORITY is False and this band actuates nothing.
#
# AN EARLIER REVISION OF THIS BRANCH RESTATED THEM as 0.0478 / 0.0394
# (reference - 2 SE / - 4 SE off 0.0563). That restatement is WITHDRAWN, for
# two independent reasons:
#
#   (1) GOVERNANCE. No numeric band ships before TODOS VS-20; a restatement
#       needs an operator-signed pre-registration ID (the F20 record binds
#       this). Correcting a factual claim about the recorded draws is in
#       scope; moving a threshold is not.
#   (2) IT WAS ALSO WRONG. The SE below is the dispersion of the mean IC
#       across 50 periods WITHIN one fit. This command RETRAINS and reads a
#       fresh model's headline rank_ic — a between-run draw whose recorded
#       scatter is roughly 9x larger (HALT_ACTUATION_BASIS computes the ratio
#       beside the draws). The restated band
#       was mis-SCALED by that factor and mis-CENTRED besides: 0.0563 is the
#       LARGEST draw on record, ~1.8 across-draw sd above the operational
#       mean, so PASS would have meant "matched the best draw we ever saw".
#       Replaying it over every corrected-basis observation that exists gives
#       0 PASS of 9. Restating a band onto a reference measured on the wrong
#       distribution is the same error as the one it was replacing, pointed
#       the other way.
#
# So the bands stay visibly retired rather than plausibly wrong. Every draw
# classifies HALT against them, which is honest: this gate is an alarm, not a
# control, until VS-20 lands. DO NOT read a verdict from these numbers.
PASS_THRESHOLD: float = 0.111  # RETIRED BASIS — see above; not a verdict
HALT_THRESHOLD: float = 0.08  # RETIRED BASIS — see above; ADVISORY only

#: The three inputs the reference measurement consists of, named once so the
#: SE below is COMPUTED from them rather than retyped beside them.
_REFERENCE_RANK_IC: float = 0.0563
_REFERENCE_IR: float = 1.88
_N_PERIODS: int = 50
#: IR is mean/sd of the per-period rank IC — the convention v7's own metadata
#: pins (`models/equities_v7/metadata.json`: 0.139116 / 0.131751 = 1.0559) — so
#: mean/IR is the per-period sd, and that over sqrt(n) is the standard error of
#: the WITHIN-run mean: 0.0563 / 1.88 / sqrt(50) = 0.0042351..., rounded to the
#: five decimals it was first written down with (0.00424). sd/sqrt(n) assumes
#: the n periods are independent; adjacent cross-sections are autocorrelated,
#: so the true within-run SE is WIDER and this is a lower bound. This is the
#: number the withdrawn restatement scaled its bands by; it is NOT the retrain
#: noise floor (see HALT_ACTUATION_BASIS["measured_retrain_dispersion"]).
_SE_MEAN: float = round(_REFERENCE_RANK_IC / _REFERENCE_IR / math.sqrt(_N_PERIODS), 5)

#: The corrected-basis measurement, recorded so VS-20 does not have to re-derive
#: it — and explicitly NOT the basis of the bands above. Keeping the numbers
#: without spending them on a threshold is the whole point of this dict.
THRESHOLD_BASIS: dict[str, Any] = {
    "live_bands_are_derived_from_this": False,
    "live_pass_threshold": PASS_THRESHOLD,
    "live_halt_threshold": HALT_THRESHOLD,
    "live_band_basis": "per_ticker_phase (RETIRED by ADR-028)",
    "reference_rank_ic": _REFERENCE_RANK_IC,
    "reference_source": "v7 recipe retrained on shared_calendar_cross_section (ADR-028)",
    "reference_ir": _REFERENCE_IR,
    "n_periods": _N_PERIODS,
    "se_mean": _SE_MEAN,
    "se_mean_derivation": (
        "reference_rank_ic / reference_ir / sqrt(n_periods) = "
        f"{_REFERENCE_RANK_IC} / {_REFERENCE_IR} / sqrt({_N_PERIODS}) = {_SE_MEAN}. "
        "IR is mean/sd of the per-period rank IC, so this is the standard error of "
        "the 50-period mean WITHIN one training run — assuming the n_periods are "
        "independent; adjacent periods are autocorrelated, so the true within-run "
        "SE is wider and this is a lower bound."
    ),
    "per_period_ic_sd": round(_REFERENCE_RANK_IC / _REFERENCE_IR, 4),
    "se_mean_is": (
        "the within-run SE of the mean — NOT the noise floor of the statistic this "
        "gate reads. A scheduled run retrains and classifies one fresh headline "
        "rank_ic; its dispersion is HALT_ACTUATION_BASIS['across_draw_sd'] (computed "
        "from the recorded operational draws) and the harvested figures in "
        "HALT_ACTUATION_BASIS['measured_retrain_dispersion'], roughly 9x this."
    ),
    #: The reference artifact predates PR #1644, which added `metrics.basis`, so
    #: its corrected-basis status is attested by ADR-028's prose and NOT by the
    #: bytes. A restatement that anchors on it inherits that weakness.
    "reference_basis_attested_by": "prose (ADR-028); the artifact carries no basis stamp",
    "measured_at": "2026-08-04",
    # NOT "null_verified". The 2026-09-02 check scored the deployed ARTIFACT via
    # `--use-existing`; the scheduled path retrains. Naming the mode keeps the
    # limitation attached to the date.
    "null_checked_at": "2026-09-02",
    "null_check_mode": "--use-existing (deployed artifact), NOT a retrain draw",
    "restatement_requires": "TODOS VS-20 + an operator-signed pre-registration ID",
}

# Exit codes — chosen so a systemd timer wrapper can branch on them
# without re-parsing JSON output.
EXIT_PASS: int = 0
EXIT_WARN: int = 1
#: A DECAY VERDICT that actuates: the model scored below the HALT band AND the
#: sentinel was written. Reserved for that and nothing else.
EXIT_HALT: int = 2
#: HALT was CLASSIFIED but deliberately not ACTUATED — see HALT_AUTHORITY.
EXIT_HALT_ADVISORY: int = 3
#: THE INSTRUMENT FAILED — no verdict was reached. Distinct from every band.
#:
#: A DETECTION IS NOT A FAILURE, and this repo's standing rule is that the two
#: must not share a code. Three instrument-failure paths used to raise
#: `typer.Exit(EXIT_HALT)`: a missing `metadata.json`, a malformed one, and a
#: retrain that did not produce a model. Their docstrings argued "a missing file
#: is itself a signal and the safe action is HALT" — but HALT is the code that
#: stops live trading, and a broken instrument is not evidence the model decayed.
#: It is evidence we cannot tell. Those paths now land here.
#:
#: The value 10 is the runner's own BROKEN code
#: (`scripts/equities_revalidate_cycle.sh`), reused deliberately so the CLI and
#: its wrapper speak one vocabulary rather than two that need translating.
#:
#: This was ALSO incoherent while it lasted: with HALT_AUTHORITY False,
#: `classify_verdict` can never return EXIT_HALT, so every exit 2 this CLI
#: emitted was an instrument failure wearing the actuating code. The runner
#: rescued it (exit 2 with no fresh sentinel reads as BROKEN) — but only as a
#: side-effect of the sentinel check, and that rescue evaporates the moment
#: actuation is re-armed.
EXIT_BROKEN: int = 10

#: Does a HALT verdict write the sentinel that stops the Festina executor?
#:
#: FALSE — HALT AUTHORITY SUSPENDED 2026-09-02 (operator decision; panel F20,
#: 7/7, raw legs `.claude/handoff/2026-09-02/vs10s8_vs15_panel_consult_F20.md`;
#: panel F21 on the persisted row). This is the load-bearing decision in this
#: module, and two independent readings arrived at it.
#:
#: (1) THE OLD BAND WAS RETIRED-BASIS. 0.111 / 0.08 were derived from v7's
#: pre-ADR-028 0.139 (the weekly alert sibling's own comment records the
#: construction: "2 sigma below v7's 0.139"). ADR-028 rebaselined v7 to 0.0474
#: and a corrected-basis retrain draw scatters at sd ~ 0.03, so a HEALTHY
#: retrain landed below 0.08 with p ~ 0.85 (Phi((0.08 - 0.0474) / 0.030),
#: centred on the deployed artifact; ~0.72-0.79 centred on the 0.0563
#: reference): the 2026-10-01 quarterly fire was a SCHEDULED false halt of the
#: Festina executor. THRESHOLD_BASIS RECORDS the corrected reference without
#: spending it on a band — the restatement that did was withdrawn — so THAT
#: fault is contained by this flag, not by the band.
#:
#: (2) EVEN A RESTATED BAND WOULD HAVE HAD THE WRONG SCALE — which is why
#: restating was never enough to re-arm, and why the restatement this branch
#: briefly carried was wrong on its own terms before it was withdrawn. It placed
#: the bands at z-distances from the mean IC across 50 periods WITHIN one
#: training run (SE 0.00424 = 0.0563 / 1.88 / sqrt(50); THRESHOLD_BASIS carries
#: the derivation). But this command RETRAINS and reads the fresh model's
#: headline rank_ic: a single draw from a different distribution, already
#: measured. `docs/preregistration/
#: 2026-09-01-equities-use-meta-features-paired-retrain.md` §2 records four
#: weekly retrains of THIS SAME recipe on the corrected basis — -0.0503,
#: -0.0173, +0.0256, +0.0144 — and a fifth (2026-09-05, +0.0425) was harvested
#: from gmk after that doc was filed; the gate bar 0.0563 is the anchor a
#: restated band is measured FROM and is deliberately NOT a sample member.
#: Their sample sd is HALT_ACTUATION_BASIS["across_draw_sd"], computed at
#: import (0.0369 as of 2026-09-05): roughly 9x the SE. EVERY ONE of them
#: classifies HALT — HALT_ACTUATION_BASIS["n_draws_classified_halt"] equals
#: ["n_draws"], both derived — so an armed band would stop live trading on
#: ordinary retrain noise: the fictional-bar failure again, in the direction
#: opposite the one (1) just fixed, and built by the same mistake, a null
#: measured on the wrong distribution. The 2026-09-02 null check missed this
#: because it used `--use-existing`, which scores the stable deployed ARTIFACT;
#: the scheduled path retrains. HALT_ACTUATION_BASIS enumerates the draws and a
#: test replays the rule over every one of them.
#:
#: WHILE FALSE the band still classifies, persists and pages — and exits
#: EXIT_HALT_ADVISORY (3), NOT the WARN code. Demoting a withheld HALT to WARN
#: would recreate, one level up, the defect this module exists to fix: Typer's
#: exit 2 already meant both "HALT" and "no such command", which is how a
#: broken invocation rendered as a trading halt in Slack. One code carrying two
#: meanings leaves neither the operator nor `scripts/equities_revalidate_cycle.sh`
#: able to tell a genuine WARN band from a suspended HALT. The persisted row
#: says so too (panel F21, five legs): a future reader of `model_revalidations`
#: must not be left to infer a sentinel that was never written.
#:
#: AUTHORITY RETURNS ONLY behind a pre-registered noise-aware floor — TODOS
#: VS-20, DUE BEFORE THE 2027-01-02 QUARTERLY FIRE: a K-seed retrain mean against
#: a floor derived from MEASURED dispersion, with a two-consecutive-draws rule
#: for graded drift (the quarterly window refresh may dominate seed scatter, so
#: sqrt(K) shrinkage cannot be assumed). Read
#: `HALT_ACTUATION_BASIS["rearm_requires"]` BEFORE starting: the obvious
#: calibration (K fits on one frozen store) measures SEED SCATTER, which is the
#: wrong denominator for THIS band and would re-arm it too tight. Flipping this
#: to True without that floor filed is the exact theater class that produced the
#: false gate; per VS-20 the flipping commit must cite the pre-registration's
#: doc ID.
HALT_AUTHORITY: bool = False

#: THE EVIDENCE FOR THAT FLAG, recorded beside the decision the way
#: THRESHOLD_BASIS records the reference the bands come from. Prose can be read
#: past; this is enumerable, and a test replays the rule over every draw in it.
#:
#: These are the OPERATIONAL corrected-basis draws of THIS recipe — scoped by
#: `population`, dated by `as_of`, with the excluded observations named. Every
#: one of them lands below HALT_THRESHOLD (`n_draws_classified_halt` of
#: `n_draws`, both derived below the dict, never typed here) — i.e. with
#: actuation on, every ordinary retrain on record would have written the
#: sentinel that stops the Festina executor.
HALT_ACTUATION_BASIS: dict[str, Any] = {
    "actuates": False,
    "gated_quantity": "one fresh retrain's headline rank_ic (this command retrains by default)",
    # LINKED, not retyped. This is the same SE the bands are derived from; a
    # rebaseline that edits THRESHOLD_BASIS must not leave a stale copy here
    # silently disagreeing with the band it is used to argue about.
    "band_se": THRESHOLD_BASIS[
        "se_mean"
    ],  # dispersion of the MEAN across 50 periods WITHIN one fit
    #: OPERATIONAL DRAWS ONLY — the anchor is NOT one of them.
    #:
    #: An earlier revision listed 0.0563 here as `gate_bar` alongside the four
    #: weeklies and reported "4 of 5 below the HALT band". That was circular:
    #: 0.0563 is the reference a restated band would be measured FROM, so it
    #: clears any `reference - k*SE` band by construction, and it is also the
    #: MAXIMUM of the set. Removing it makes the evidence STRONGER, not weaker
    #: — every draw independent of the anchor lands below the band — and stops
    #: a future re-arm from pooling a calibration point with the sample used to
    #: judge it. The anchor now lives in THRESHOLD_BASIS, once.
    "recorded_draws": [-0.0503, -0.0173, 0.0256, 0.0144],
    "draw_labels": ["2026-08-08", "2026-08-15", "2026-08-22", "2026-08-29"],
    #: DRAWS THAT POSTDATE `source`, kept out of `recorded_draws` on purpose.
    #:
    #: `source` claims the cited pre-registration vouches for every entry
    #: above, and a test enforces that each appears there WITH ITS SIGN. That
    #: test caught this draw being added — correctly. A number harvested from
    #: gmk after the doc was filed has different provenance and says so here
    #: rather than quietly inheriting the doc's authority.
    "draws_after_source": [
        {
            "label": "2026-09-05",
            "rank_ic": 0.0425,
            "provenance": "gmk models/equities_v9_20260905/metadata.json (basis-stamped)",
        },
    ],
    #: SCOPED, and dated. The previous wording — "every corrected-basis draw of
    #: THIS recipe that exists" — was false when written and staler by the day:
    #: gmk carries nine basis-stamped artifacts, not five. What belongs HERE is
    #: the operational population this band is gated on; the others are named
    #: below so the omission is a decision on the record rather than a gap.
    "population": "scheduled/weekly corrected-basis retrains (the statistic this gate reads)",
    "as_of": "2026-09-05",
    #: THIS DICT POOLS FEATURE-CODE REGIMES, AND CANNOT STOP DOING SO ON ITS OWN.
    #:
    #: `population` scopes the draws by HOW they were produced (a scheduled
    #: retrain) and `basis` scopes how the metric was SAMPLED. Neither scopes what
    #: the FEATURES were. Every number in `recorded_draws` /
    #: `draws_after_source` / `frozen_store_seed_draws` was hand-carried out of
    #: the cited pre-registration and the gmk artifacts, and the series rows they
    #: correspond to predate `draw_series.CODE_BUILD_FIELD` — so the code regime
    #: behind each is UNATTESTED, exactly as `random_state` is unattested for the
    #: four older weeklies. They are pooled into ONE `across_draw_sd` here.
    #:
    #: That is stated rather than fixed because fixing it means moving a number,
    #: and moving a number is TODOS VS-20 with an operator-signed pre-registration
    #: ID. Recording the limitation is in scope; re-deriving the sd is not.
    #:
    #: WHY IT MATTERS NOW: PR #2115 changes gkx market-relative feature values —
    #: a naive `as_of` carrying a time resolves to an exact-instant cut instead of
    #: being refused, so `beta`, `beta_squared`, `coskewness` and `downside_beta`
    #: gain a populated SPY block. Draws recorded after it lands are a DIFFERENT
    #: regime from every draw above. `rearm_requires` route (B) instructs a future
    #: maintainer to APPEND scheduled draws to `recorded_draws` and re-derive the
    #: band on their sd; doing that across the #2115 boundary without segmenting
    #: mixes two populations in the statistic that sets a trading halt. Read
    #: `code_build_sha` off `data/equities/draw_series.jsonl` (helper:
    #: `sibyl.domains.equities.draw_series.code_regime_of`) and say, per draw,
    #: which side of the boundary it is on before appending.
    "code_regime_of_draws": (
        "UNATTESTED for every draw in this dict — they predate draw_series' "
        "code_build_sha field, so all regimes are pooled into one across_draw_sd. "
        "Segment on code_build_sha before appending post-#2115 draws (VS-20)."
    ),
    "excluded_from_population": {
        "models/equities_v7 (+0.0474)": (
            "a RE-SCORE, not a retrain: its metadata carries "
            "artifact_trained_on_basis='per_ticker_phase' with "
            "artifact_scored_on_basis='shared_calendar_cross_section'. It "
            "contributes no retrain variance and is the wrong kind of statistic."
        ),
        "ab_meta_20260902 baseline_seed{7,42,101} (-0.0425/-0.0075/+0.0124)": (
            "FROZEN-STORE fits. They measure SEED scatter with the data held "
            "fixed; this gate samples seed scatter PLUS store drift, a new data "
            "end-date, Boruta reselection and early stopping. Pooling them here "
            "would understate the operational sd — the precise error "
            "`rearm_requires` route (B) forbids. Recorded separately below."
        ),
        "ab_meta_20260902 treatment_seed42 (-0.0174)": (
            "a different model CONFIGURATION (the VS-10 use_meta_features arm); "
            "a treatment effect, not this recipe's noise."
        ),
    },
    #: A DISTINCT POPULATION, kept so route (A) does not have to re-measure it.
    #: NEVER pool these with `recorded_draws` — see `sd_to_statistic`.
    "frozen_store_seed_draws": [-0.0425, -0.0075, 0.0124],
    "frozen_store_seeds": [7, 42, 101],
    #: ONE ESTIMATOR, STATED. The previous pair (0.030, 0.041) mixed conventions
    #: at each end — 0.030 was the POPULATION sd (ddof=0) of the four weeklies,
    #: 0.041 the SAMPLE sd (ddof=1) of all five INCLUDING the anchor — which is
    #: the widest of the four available combinations and reproducible by nobody.
    #: Sample sd (ddof=1) throughout, computed at import from the lists above.
    "sd_convention": "sample standard deviation (ddof=1), over ALL operational draws",
    "frozen_store_seed_sd": round(statistics.stdev([-0.0425, -0.0075, 0.0124]), 4),
    "source": ("docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md §2"),
    #: NAMED FOR WHAT IT MEASURES. This was `n_draws_below_halt_threshold`, but
    #: it is computed by asking `classify_verdict`, not by comparing against
    #: HALT_THRESHOLD — and if the classifier ever grows a second HALT path the
    #: two stop being the same question. Deriving from the live rule is the
    #: useful choice; the key now says so. (`why_disarmed` is set below the
    #: dict too, because it quotes the ratio this dict computes.)
    # THE RE-ARM CONDITION, written so it CANNOT be satisfied by the measurement
    # that would recreate the bug this flag exists to prevent.
    #
    # The previous text read: "K repeated fits of the recipe on ONE frozen store
    # (separating seed scatter from store drift), recorded here, with the band
    # re-derived on that sd." A future operator executes a string like that
    # verbatim — and a frozen store holds the DATA fixed, so those fits measure
    # seed scatter ALONE. The scheduled gate samples seed scatter PLUS store
    # drift, a new data end-date, Boruta reselection and early stopping. The
    # frozen-store sd is therefore strictly smaller than the operational one, and
    # re-deriving a 4-sigma SINGLE-DRAW band on it re-arms this band too tight:
    # the fictional-bar failure again, one calibration later, in the direction
    # this module just finished fixing.
    #
    # So the condition below names WHICH sd belongs to WHICH statistic, and says
    # out loud that the frozen-store number alone satisfies neither route.
    "rearm_requires": (
        "TWO ADMISSIBLE ROUTES. A frozen-store measurement ALONE satisfies NEITHER: "
        "a frozen store holds the data fixed, so K fits on it measure SEED SCATTER "
        "only, while the scheduled gate samples seed scatter PLUS store drift, a new "
        "data end-date, Boruta reselection and early stopping. Re-deriving THIS "
        "single-draw band on a frozen-store sd re-arms it too tight. "
        "(A) PREFERRED — change the gated statistic to the PAIRED delta "
        "D = IC(fresh retrain) - IC(incumbent artifact), BOTH scored on the SAME "
        "current store inside one run (`--use-existing` already computes the "
        "incumbent term, and the cited pre-registration is itself a paired-retrain "
        "design). A shared store cancels store drift BY CONSTRUCTION, so the residual "
        "dispersion of D is pipeline seed scatter — and K=30 repeated fits of the "
        "recipe on ONE frozen store is then the RIGHT denominator, for that paired "
        "statistic and not for this absolute one. K=30 buys about +/-25% (95%) on the "
        "sd estimate (rel. SE of a sample sd = 1/sqrt(2(K-1)) = 0.131); K=10 is "
        "admissible ONLY if the band is derived from the sd's UPPER 95% bound "
        "(chi-square, df=9: sigma_upper ~ 1.64x the point estimate); K>=8 is a "
        "seed-scatter DIAGNOSTIC and never a band derivation. "
        "(B) FALLBACK, if the absolute single-draw band is kept — derive it on "
        "OPERATIONAL draws, not frozen-store fits: append every scheduled draw to "
        "`recorded_draws` and re-derive the band on THEIR across-draw sd (n=5 today; "
        "~n=9 after a year of quarterly firings, sooner off the weekly retrains in "
        "`source`). Route (A)'s frozen-store number may be used here ONLY to "
        "decompose sigma^2_store = sigma^2_total - sigma^2_seed — never substituted "
        "for the operational sd."
    ),
    #: The numeric K, pinned so the prose above cannot drift back to the letter.
    "rearm_k": 30,
    "rearm_k_basis": (
        "rel. SE of a sample sd is 1/sqrt(2(K-1)); K=30 -> 0.131, i.e. ~+/-25% at 95%. "
        "At a 10-minute fit that is ~5h; at the paired trial's observed ~38-minute "
        "median, ~19h. One overnight job either way."
    ),
    #: Which statistic each dispersion measurement is the denominator FOR. The
    #: whole defect was a denominator attached to the wrong numerator.
    "sd_to_statistic": {
        "within_run_se": (
            "the MEAN IC across 50 periods inside one fit — the bands' current, WRONG scale"
        ),
        "frozen_store_seed_sd": (
            "the PAIRED delta D of route (A) — valid ONLY once the gated statistic is D"
        ),
        "operational_across_draw_sd": (
            "one fresh retrain's absolute headline IC — the statistic gated TODAY"
        ),
    },
    # VS-15 was the DEFECT ticket (the retired-basis band that would have fired
    # on 2026-10-01) and is closed. VS-20 is the open deliverable: the calibrated
    # floor that re-arms authority, due before the 2027-01-02 fire.
    "tracked_as": "TODOS VS-20 (successor to the closed VS-15)",
    "suspended_by": "operator decision 2026-09-02; panel F20 (7/7), row wording panel F21",
    "suspension_legs": ".claude/handoff/2026-09-02/vs10s8_vs15_panel_consult_F20.md",
    "rearm_due_before": "2027-01-02 quarterly fire",
}


def classify_verdict(new_ic: float) -> tuple[str, int]:
    """Map an IC score to (verdict, exit_code).

    Pure function — no I/O, no DB, no IPC. Tests parametrize this
    directly to verify all three bands without setting up the rest of
    the CLI stack.
    """
    if new_ic >= PASS_THRESHOLD:
        return "PASS", EXIT_PASS
    if new_ic >= HALT_THRESHOLD:
        return "WARN", EXIT_WARN
    # Classified HALT either way; only the ACTUATION is gated. Reporting a
    # different verdict when actuation is off would hide the reading.
    return "HALT", (EXIT_HALT if HALT_AUTHORITY else EXIT_HALT_ADVISORY)


#: COMPUTED FROM THE LIVE RULE, never stored as a literal.
#:
#: These two were hardcoded (`n_draws: 5`, `n_draws_below_halt_threshold: 4`)
#: right beside the list they described, so editing the list silently left them
#: lying — and `rearm_requires` route (B) explicitly tells a future maintainer
#: to APPEND to that list. Deriving them through `classify_verdict` also means
#: the count tracks whatever band is live: it is the honest answer for the
#: retired bands today and for VS-20's replacement tomorrow, with no edit.
#: EVERY operational draw, source-vouched or not. `recorded_draws` is only the
#: subset the cited pre-registration vouches for; splitting the 2026-09-05
#: weekly out to preserve that guarantee would ALSO have dropped it from the
#: dispersion and the counts, so the module would have known about a draw its
#: own statistics ignored — and `rearm_requires` tells a future maintainer to
#: keep appending. Derive from the union, and name it once.
HALT_ACTUATION_BASIS["all_operational_draws"] = [
    *HALT_ACTUATION_BASIS["recorded_draws"],
    *(d["rank_ic"] for d in HALT_ACTUATION_BASIS["draws_after_source"]),
]
HALT_ACTUATION_BASIS["across_draw_sd"] = round(
    statistics.stdev(HALT_ACTUATION_BASIS["all_operational_draws"]), 4
)
HALT_ACTUATION_BASIS["n_draws"] = len(HALT_ACTUATION_BASIS["all_operational_draws"])
HALT_ACTUATION_BASIS["n_draws_classified_halt"] = sum(
    classify_verdict(draw)[0] == "HALT" for draw in HALT_ACTUATION_BASIS["all_operational_draws"]
)
#: THE MEASURED RETRAIN DISPERSION, each figure beside its derivation and its
#: source — reconciled against `THRESHOLD_BASIS["se_mean"]`, which is a
#: different quantity (the within-run SE of a 50-period mean) and must not be
#: read as the noise floor of the draw this gate classifies. Nothing here is a
#: threshold; VS-20 derives the floor, and these are its inputs.
#:
#: Two censuses exist and the numbers differ, so both are named: PR #2113
#: measured the four source-vouched weeklies (sd 0.0342) and the three
#: frozen-store seeds (sd 0.0278), quadrature 0.0440; TODOS VS-20 (post-#2113,
#: 2026-09-05) recomputed over five weeklies including the 09-05 draw
#: (sd 0.0369, quadrature 0.0462). The values below are COMPUTED from this
#: module's own lists and should reproduce whichever census they name; the
#: series of record is `data/equities/draw_series.jsonl`
#: (`scripts/harvest_equities_draws.py`, #2113), gitignored and present only
#: where it was harvested, so these lists are the hand-carried copy as of
#: `as_of`.
HALT_ACTUATION_BASIS["measured_retrain_dispersion"] = {
    "operational_weeklies_sd_n5": HALT_ACTUATION_BASIS["across_draw_sd"],
    "operational_weeklies_sd_n5_derivation": (
        "sample sd (ddof=1) of all_operational_draws — five weeklies, seed + store + "
        "end-date + Boruta + early stopping all varying; TODOS VS-20 reports 0.0369"
    ),
    "operational_weeklies_sd_n4": round(
        statistics.stdev(HALT_ACTUATION_BASIS["recorded_draws"]), 4
    ),
    "operational_weeklies_sd_n4_derivation": (
        "sample sd of the four source-vouched weeklies alone (recorded_draws); "
        "PR #2113's body reports 0.0342 — the census before the 2026-09-05 draw"
    ),
    "frozen_store_seed_sd_n3": HALT_ACTUATION_BASIS["frozen_store_seed_sd"],
    "frozen_store_seed_sd_n3_derivation": (
        "sample sd of the three VS-10 baseline seeds (7/42/101) on ONE frozen store — "
        "seed scatter alone; #2113 and TODOS VS-20 both report 0.0278"
    ),
    "quadrature_n5": round(
        math.hypot(
            HALT_ACTUATION_BASIS["across_draw_sd"], HALT_ACTUATION_BASIS["frozen_store_seed_sd"]
        ),
        4,
    ),
    "quadrature_n4": round(
        math.hypot(
            statistics.stdev(HALT_ACTUATION_BASIS["recorded_draws"]),
            HALT_ACTUATION_BASIS["frozen_store_seed_sd"],
        ),
        4,
    ),
    "quadrature_derivation": (
        "sqrt(weeklies_sd^2 + seed_sd^2), combined as #2113 combined them (0.0440 at "
        "n=4; TODOS VS-20 reports 0.0462 at n=5). Whether the weeklies already carry "
        "seed scatter is unattested — the harvester records random_state as null for "
        "the four older weeklies (TODOS VS-20) — so this is the outer bound of the "
        "two censuses, not a third estimator."
    ),
    "within_run_se_mean": THRESHOLD_BASIS["se_mean"],
    "within_run_se_mean_derivation": THRESHOLD_BASIS["se_mean_derivation"],
    "ratio_across_draw_sd_to_se_mean": round(
        HALT_ACTUATION_BASIS["across_draw_sd"] / THRESHOLD_BASIS["se_mean"], 1
    ),
    "series_of_record": (
        "data/equities/draw_series.jsonl (scripts/harvest_equities_draws.py, #2113)"
    ),
}
_SD_RATIO = HALT_ACTUATION_BASIS["measured_retrain_dispersion"]["ratio_across_draw_sd_to_se_mean"]
HALT_ACTUATION_BASIS["why_disarmed"] = (
    "the band's scale is a within-run SE; the gated quantity is a between-run draw "
    f"whose recorded sd is ~{_SD_RATIO}x larger, so the band fires on ordinary noise"
)


def _config_hash_from_metadata(metadata: dict[str, Any]) -> str:
    """Hash the config-relevant subset of metadata for traceability.

    Captures the knobs that affect IC — model_type, target horizon,
    sample frequency, hyperparams, n_features. Hashing lets the
    dashboard show ``cfg=abc12345`` and operators eyeball whether two
    verdicts came from the same training recipe.
    """
    keyset = (
        "model_type",
        "target_horizon_days",
        "sample_frequency_days",
        "n_features",
        "xgb_params",
        "n_estimators",
        "regime_weight_alpha",
    )
    payload = {k: metadata.get(k) for k in keyset if k in metadata}
    blob = json.dumps(payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:12]


def _load_metadata(model_dir: Path) -> dict[str, Any]:
    """Load and return ``metadata.json`` from ``model_dir``.

    Raises ``typer.Exit(EXIT_BROKEN)`` on missing/malformed metadata. It must
    not exit 0 — "we could not read the model's metrics" is not a pass. But it
    must not exit ``EXIT_HALT`` either: that code means the model DECAYED and,
    when actuation is armed, stops live trading. An unreadable file is evidence
    we cannot tell, which is a different claim and gets a different code.
    """
    metadata_path = model_dir / "metadata.json"
    if not metadata_path.exists():
        console.print(
            f"[red]BROKEN: metadata.json not found at {metadata_path} — "
            "no verdict was reached (this is an instrument failure, NOT decay).[/]"
        )
        raise typer.Exit(EXIT_BROKEN)
    try:
        loaded: dict[str, Any] = json.loads(metadata_path.read_text())
        return loaded
    except json.JSONDecodeError as exc:
        console.print(
            f"[red]BROKEN: metadata.json is malformed: {exc} — "
            "no verdict was reached (this is an instrument failure, NOT decay).[/]"
        )
        raise typer.Exit(EXIT_BROKEN) from exc


def _extract_ic(metadata: dict[str, Any]) -> tuple[float, float | None, float | None]:
    """Pull (new_ic, new_ic_ir, new_hit_rate) from a metadata dict.

    Equities v7+ metadata nests metrics under a ``metrics`` key (per
    Stream 7a's ground-truth check of models/equities_v7/metadata.json).
    Earlier formats stored them flat at the top level — this helper
    handles both shapes so the CLI works against any equities model.
    """
    metrics = metadata.get("metrics") or metadata
    # rank_ic is the canonical equities ranking metric (LightGBM
    # LambdaRank). Fallback "ic" supports the legacy XGBoost flat shape.
    ic_value = metrics.get("rank_ic", metrics.get("ic"))
    if ic_value is None:
        raise ValueError("metadata.metrics has neither 'rank_ic' nor 'ic'")
    new_ic = float(ic_value)
    ir_value = metrics.get("rank_ic_ir", metrics.get("ic_ir"))
    new_ic_ir = float(ir_value) if ir_value is not None else None
    hit = metrics.get("hit_rate")
    new_hit_rate = float(hit) if hit is not None else None
    return new_ic, new_ic_ir, new_hit_rate


def _retrain(tag: str, project_root: Path) -> Path:
    """Run scripts/retrain_equities_taskflow.sh and return the trained
    model directory.

    The taskflow script names the new model ``equities_v9_<tag>`` (per
    its ``NEW_MODEL_DIR`` env var). We pass ``RETRAIN_TAG=<tag>`` so
    the operator can collide-test e.g. ``20260510_v7revalidation``.
    """
    script = project_root / "scripts" / "retrain_equities_taskflow.sh"
    if not script.exists():
        console.print(
            f"[red]BROKEN: retrain script not found at {script} — "
            "no verdict was reached (instrument failure, NOT decay).[/]"
        )
        raise typer.Exit(EXIT_BROKEN)
    env = os.environ.copy()
    env["RETRAIN_TAG"] = tag
    console.print(f"[bold]Running retrain pipeline (tag={tag})[/]")
    proc = subprocess.run(  # noqa: S603 — controlled script path
        ["bash", str(script)],
        env=env,
        cwd=str(project_root),
    )
    if proc.returncode != 0:
        console.print(
            f"[red]BROKEN: retrain pipeline exited {proc.returncode}; no model to grade, "
            "so no verdict was reached. A failed retrain says nothing about the model's "
            "skill — it must not be reported as decay.[/]"
        )
        raise typer.Exit(EXIT_BROKEN)
    new_model_dir = project_root / "models" / f"equities_v9_{tag}"
    if not new_model_dir.exists():
        console.print(
            f"[red]BROKEN: retrain finished but {new_model_dir} not found — "
            "no verdict was reached (instrument failure, NOT decay).[/]"
        )
        raise typer.Exit(EXIT_BROKEN)
    return new_model_dir


def _persist_verdict(
    model_id: str,
    verdict: str,
    *,
    new_ic: float,
    new_ic_ir: float | None,
    new_hit_rate: float | None,
    config_hash: str,
    notes: str,
) -> None:
    """Write the verdict to ``model_revalidations``.

    Failure to persist is logged but does not change the exit code —
    the IPC halt sentinel is the load-bearing side-effect for HALT,
    not the DB row. (The dashboard widget will show "no rows" in that
    case, which is itself an obvious signal something went wrong.)
    """
    try:
        from sibyl.models.revalidations import ModelRevalidationsRepository

        repo = ModelRevalidationsRepository()
        repo.insert_verdict(
            model_id,
            verdict,
            new_ic=new_ic,
            new_ic_ir=new_ic_ir,
            new_hit_rate=new_hit_rate,
            config_hash=config_hash,
            notes=notes,
        )
    except Exception as exc:  # noqa: BLE001 — DB failure must not crash the gate
        logger.warning("revalidation row insert failed: %s", exc)
        console.print(f"[yellow]warn: could not persist verdict to PG: {exc}[/]")


def _render_summary(
    *,
    model_id: str,
    verdict: str,
    new_ic: float,
    new_ic_ir: float | None,
    new_hit_rate: float | None,
    config_hash: str,
    exit_code: int,
) -> None:
    """Print a one-line, scriptable summary plus a rich table.

    The single line at the top is what wrapping shell scripts grep on
    (``new_ic=… ir=… hit=… verdict=…``); the table is for human
    operators eyeballing the output.
    """
    color = {"PASS": "green", "WARN": "yellow", "HALT": "red"}[verdict]
    ir_str = f"{new_ic_ir:.4f}" if new_ic_ir is not None else "NA"
    hit_str = f"{new_hit_rate:.4f}" if new_hit_rate is not None else "NA"
    # Plain machine-grep line (no ANSI), then the rich table.
    print(f"new_ic={new_ic:.6f} ir={ir_str} hit={hit_str} verdict={verdict} exit_code={exit_code}")

    t = Table(title=f"Revalidation — {model_id}", show_header=True)
    t.add_column("metric")
    t.add_column("value", justify="right")
    t.add_column("threshold", justify="right")
    t.add_row(
        "new_ic",
        f"{new_ic:.6f}",
        f"PASS≥{PASS_THRESHOLD} HALT<{HALT_THRESHOLD}",
    )
    t.add_row("new_ic_ir", ir_str, "")
    t.add_row("new_hit_rate", hit_str, "")
    t.add_row("verdict", f"[{color}]{verdict}[/]", "")
    t.add_row("config_hash", config_hash, "")
    t.add_row("exit_code", str(exit_code), "")
    console.print(t)


def revalidate_impl(
    *,
    tag: str,
    use_existing: bool,
    model_dir: str,
    project_root: Path | None = None,
) -> int:
    """Implementation. Returns a band code (0/1/2/3) or ``EXIT_BROKEN``.

    Split from the Typer wrapper so tests can drive it without
    spinning up the CLI. Instrument failures either return ``EXIT_BROKEN``
    or raise ``typer.Exit(EXIT_BROKEN)``; none of them returns 0, and none
    of them borrows ``EXIT_HALT``.
    """
    project_root = project_root or Path(__file__).resolve().parents[3]

    # Resolve the model dir to grade.
    if use_existing:
        target_dir = Path(model_dir)
        if not target_dir.is_absolute():
            target_dir = project_root / target_dir
    else:
        target_dir = _retrain(tag, project_root)

    metadata = _load_metadata(target_dir)
    try:
        new_ic, new_ic_ir, new_hit_rate = _extract_ic(metadata)
    except ValueError as exc:
        console.print(
            f"[red]BROKEN: cannot extract IC: {exc} — no verdict was reached "
            "(instrument failure, NOT decay).[/]"
        )
        return EXIT_BROKEN

    verdict, exit_code = classify_verdict(new_ic)
    # The HALT band was reached but authority is withheld. `classify_verdict`
    # has already routed the exit to EXIT_HALT_ADVISORY; this flag drives the
    # side-effects and the row's self-description.
    demoted = verdict == "HALT" and not HALT_AUTHORITY
    config_hash = _config_hash_from_metadata(metadata)
    model_id = target_dir.name
    ran_at = datetime.now(UTC).isoformat()
    notes = f"tag={tag} use_existing={use_existing} ran_at={ran_at}"
    if demoted:
        # The row must SAY the suspension happened (panel F21, five legs):
        # verdict=HALT alone would imply a sentinel that was never written.
        # `exit=advisory` and not `exit=warn` — the advisory HALT has its own
        # code precisely so a reader never has to guess which band it was.
        notes += " halt_authority=suspended(F20-2026-09-02); no_sentinel; exit=advisory"

    # Side-effects per band — all of these are best-effort except the
    # HALT sentinel, which is the load-bearing trigger for the Festina
    # executor.
    _persist_verdict(
        model_id,
        verdict,
        new_ic=new_ic,
        new_ic_ir=new_ic_ir,
        new_hit_rate=new_hit_rate,
        config_hash=config_hash,
        notes=notes,
    )

    if demoted:
        # CLASSIFIED, NOT ACTUATED. See HALT_AUTHORITY for why: this reading is
        # one retrain draw from a distribution whose recorded scatter is roughly
        # 9x the within-run SE the withdrawn restatement used, and EVERY recorded
        # draw of this same recipe lands here (the page below quotes the derived
        # count). Paging on that is right; stopping the book
        # on it is not — and while authority is suspended THE PAGE *IS* THE
        # HALT, so a failed notify is escalated rather than swallowed.
        try:
            from sibyl.monitoring.webhooks import WebhookNotifier

            WebhookNotifier().notify_sync(
                event_type="revalidation.halt_demoted",
                message=(
                    f"{model_id} new_ic={new_ic:.4f} is in the HALT band "
                    f"(<{HALT_THRESHOLD}) but halt authority is SUSPENDED per "
                    "panel F20 2026-09-02. NO sentinel written; the executor is "
                    "untouched and exit is 3 (HALT-ADVISORY, not WARN). A single "
                    "retrain draw does not meet the evidence bar for an automatic "
                    f"trading halt — {HALT_ACTUATION_BASIS['n_draws_classified_halt']} "
                    f"of the {HALT_ACTUATION_BASIS['n_draws']} recorded corrected-basis "
                    f"draws of this recipe (as of {HALT_ACTUATION_BASIS['as_of']}) land "
                    "in this band. Triage manually; the calibrated replacement gate "
                    "is TODOS VS-20."
                ),
                details={
                    "model_id": model_id,
                    "new_ic": new_ic,
                    "halt_threshold": HALT_THRESHOLD,
                    "pass_threshold": PASS_THRESHOLD,
                    "halt_authority": HALT_AUTHORITY,
                    "sentinel_written": False,
                },
            )
            console.print(
                f"[yellow]HALT CLASSIFIED but NOT actuated (new_ic={new_ic:.6f} < "
                f"{HALT_THRESHOLD}) — halt authority SUSPENDED (F20 2026-09-02). "
                "No sentinel written; the executor is untouched. See "
                "HALT_AUTHORITY and TODOS VS-20. Triage manually.[/]"
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("halt-demoted webhook failed: %s", exc)
            console.print(
                "[red]CRITICAL: the halt-demoted page FAILED — while authority is "
                "suspended the page IS the halt; fix webhooks before the next "
                f"quarterly fire ({exc}). The verdict still exits 3 and wrote no "
                "sentinel.[/]"
            )
    elif verdict == "HALT":
        try:
            from sibyl.ipc.bridge import DXBridge

            bridge = DXBridge()
            bridge.write_halt(
                f"equities_v7 revalidation IC<{HALT_THRESHOLD} "
                f"(new_ic={new_ic:.6f}, model={model_id})"
            )
            console.print(
                "[red]HALT sentinel written to /tmp/sibyl-dx/halt.json — "
                "Festina executor will refuse to trade until cleared. "
                "Operator runbook: triage, then `rm /tmp/sibyl-dx/halt.json` "
                "(or `sibyl ipc clear-halt`).[/]"
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("write_halt failed: %s", exc)
            console.print(f"[red]CRITICAL: write_halt failed — {exc}[/]")
    elif verdict == "WARN":
        try:
            from sibyl.monitoring.webhooks import WebhookNotifier

            WebhookNotifier().notify_sync(
                event_type="revalidation.warn",
                message=(
                    f"{model_id} new_ic={new_ic:.4f} below PASS≥{PASS_THRESHOLD} "
                    f"but above HALT<{HALT_THRESHOLD}"
                ),
                details={
                    "model_id": model_id,
                    "new_ic": new_ic,
                    "halt_threshold": HALT_THRESHOLD,
                    "pass_threshold": PASS_THRESHOLD,
                },
            )
        except Exception as exc:  # noqa: BLE001 — webhook is best-effort
            logger.debug("webhook notify failed: %s", exc)

    _render_summary(
        model_id=model_id,
        verdict=verdict,
        new_ic=new_ic,
        new_ic_ir=new_ic_ir,
        new_hit_rate=new_hit_rate,
        config_hash=config_hash,
        exit_code=exit_code,
    )
    return exit_code


# ---------------------------------------------------------------------------
# Typer wiring — ``sibyl equities revalidate`` lives under the equities
# sub-app declared in cli/__init__.py.
# ---------------------------------------------------------------------------
equities_app = typer.Typer(
    help=(
        "Equities-specific operations. Currently exposes the ADR-002 "
        "revalidation gate; future sub-commands (rank/report) may migrate "
        "here from the top-level."
    )
)


@equities_app.command("revalidate")
def revalidate_cmd(
    tag: str = typer.Option(
        ...,
        "--tag",
        help="Identifier for this revalidation (used as RETRAIN_TAG and in notes).",
    ),
    use_existing: bool = typer.Option(
        False,
        "--use-existing",
        help=(
            "Skip retraining; read metadata.json from --model-dir. "
            "Used to seed the first verdict on gmk and for ad-hoc re-grades."
        ),
    ),
    model_dir: str = typer.Option(
        "models/equities_v7",
        "--model-dir",
        help="Model directory (used in --use-existing mode).",
    ),
) -> None:
    """Run the equities-v7 revalidation gate (ADR-002 §5.1).

    Verdict bands:

    \b
        new_ic >= 0.111   PASS  exit 0
        0.08-0.111        WARN  exit 1 + webhook
        new_ic <  0.08    HALT  exit 3 (ADVISORY: classified, NOT actuated)

    These bands are RETIRED-BASIS (v7's pre-ADR-028 0.139) and every
    corrected-basis reading falls below them, so HALT is the routine outcome
    and means "uncalibrated", not "decayed". A restatement is TODOS VS-20.

    HALT does not currently write the sentinel: halt authority is SUSPENDED
    (2026-09-02, panel F20). This command RETRAINS, and a single retrain draw
    has recorded across-draw scatter ~{sd_ratio}x the within-run SE the withdrawn
    restatement used; {n_halt} of {n_draws} recorded draws of this recipe
    (as of {as_of}) classify HALT. Exit 3 is deliberately its own code rather
    than the WARN 1, so the advisory HALT is never mistaken for a genuine WARN
    band. See HALT_AUTHORITY; re-arm is TODOS VS-20.

    Exit 10 is BROKEN: the gate could not run (no metadata, malformed metadata,
    a failed retrain, or an unexpected crash). It is NOT a verdict, and it is
    deliberately not exit 2 — a broken instrument must never emit the code
    reserved for "the model decayed".

    Nothing needs clearing after an advisory HALT — no halt file is written.
    If HALT_AUTHORITY is ever re-armed, a HALT pauses the Festina executor and
    the operator MUST then clear the halt file (rm /tmp/sibyl-dx/halt.json or
    sibyl ipc clear-halt) before trading resumes.
    """
    # AN UNHANDLED EXCEPTION EXITS 1, WHICH THE RUNNER READS AS *WARN*. A
    # crashed instrument would therefore page as ":warning: WARN <tag>" — a
    # band verdict, invented by a traceback. Every unexpected failure lands on
    # BROKEN instead; typer.Exit still carries its own code through untouched.
    try:
        exit_code = revalidate_impl(
            tag=tag,
            use_existing=use_existing,
            model_dir=model_dir,
        )
    except typer.Exit as exc:
        sys.exit(exc.exit_code)
    except Exception as exc:  # noqa: BLE001 — a crash is BROKEN, never a band
        logger.exception("revalidation gate crashed")
        console.print(
            f"[red]BROKEN: the revalidation gate raised {type(exc).__name__}: {exc}. "
            "No verdict was reached; this is NOT a WARN and NOT a decay reading.[/]"
        )
        sys.exit(EXIT_BROKEN)
    sys.exit(exit_code)


# THE COUNT IN `--help` IS DERIVED, like the one in the page. The docstring above
# is what Typer renders, and a docstring cannot be an f-string — so it carries
# placeholders, formatted here from the same data every other surface quotes.
# Typer reads the callback's docstring LAZILY (`inspect.getdoc` inside
# `get_command`, at invocation), and `@app.command` returns the function itself,
# so this assignment is what `sibyl equities revalidate --help` shows. Pinned by
# `test_help_carries_the_derived_halt_count`.
revalidate_cmd.__doc__ = (revalidate_cmd.__doc__ or "").format(
    n_halt=HALT_ACTUATION_BASIS["n_draws_classified_halt"],
    n_draws=HALT_ACTUATION_BASIS["n_draws"],
    as_of=HALT_ACTUATION_BASIS["as_of"],
    sd_ratio=HALT_ACTUATION_BASIS["measured_retrain_dispersion"]["ratio_across_draw_sd_to_se_mean"],
)
