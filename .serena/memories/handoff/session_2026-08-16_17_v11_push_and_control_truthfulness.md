# Session 2026-08-16/17 — the v1.1 push, and five controls that lied

Long session. Two halves worth separating, because the operator's own
mid-session correction ("this all seems like tail chasing… what is required to
knock out v1.1") is the useful lesson.

## THE HEADLINE CORRECTION — there is no "§8 termination path"

`docs/audits/2026-08-01-control1n-rca-and-m2-ruling.md:58` coined "the §8
data-quality termination path", and it propagated into `docs/ROADMAP.md`
("Path R = §8-terminate"), the M2 gate narrative, and a 7-leg panel consult
that ranked "prepare the §8 termination packet" as the week's top priority.
**It does not exist.** Verified against the frozen text:

- the string `terminat` occurs NOWHERE in
  `docs/preregistration/2026-08-19-decision-protocol.md` or its 3 amendments;
- §8 is a *data-quality precondition*: fix-forward, never rewrite, and if a
  defect invalidates the accrued window the **LOOK DATE moves by §9 amendment**;
- §5 defines exactly THREE branches: VALIDATED / FALSIFIED / CONTINUATION.

2026-08-19 therefore reads **CONTINUATION / C-d** (non-evaluable): VALIDATED is
impossible (a non-evaluable sleeve "cannot pass any gate"), FALSIFIED is
explicitly blocked by non-evaluable-and-not-kill-path sleeves, and §5
pre-declares CONTINUATION for this date. The two-look review obligation fires at
the SECOND consecutive non-evaluable look (2026-09-19).

Consequence: the successor campaign never needed to wait for Aug-19. Full
packet with citations: `docs/audits/2026-08-16-aug19-look-packet.md`.

## v1.1 STATE

Only **M2** and **M4** remain (M1 met; M5 SKIP / M6 WARN mechanical).

- **M4 — ACCRUING as of 2026-08-17.** `sibyl-retrain-mlb` had been dying on its
  2h ceiling. Root cause was NOT the ceiling: it consumed 1h46m CPU across the
  2h wall (88% of ONE core) while 12 RSI null shards ran at the SAME Nice=10.
  At equal priority, 1 job vs 12 shards on 12 cores ≈ one core, and XGBoost
  (no `n_jobs`, wants every core) never reached its parallel fits. Fix =
  **priority, not a bigger number**: Nice=0 + 4h seatbelt. First clean run
  produced `models/mlb_20260816`, exit 0.
- **M2 — engineering nearly done.** §9 amendment merged authorizing Wave-3b
  forward-only. PR #1869 carries the settlement-port wiring + the successor
  control. Remaining: Wave-3b's own pre-registration (membership + first look
  date, which the amendment requires BEFORE its first observation) and
  optionally the producer-side sizing fix (#1860).

The successor control is the load-bearing bit: `compute_control_evaluable_per_date`
takes the UNION of dates and averages members present on each, so a dead member
removes only itself. Wave 3's `compute_control_1n` intersection is frozen and
test-guarded. That is why Wave-3b can launch WITHOUT #1860.

## RSI run-3

Attempt 3 COMPLETED 2026-08-17 ~01:13: 12/12 artifacts, unit success, reps
summing to exactly 200 (8×17 + 4×16), **decision_false_promo = 0 on every
shard**, mirror_rej = 0, 31 gate-passes. Binding verdict still requires the
replay (`rsi_pool_verdict.py` refuses without `--verify-against`).

**The replay driver was broken and aborted silently.** `find` on a MISSING
directory exits 1; the pre-existing-pickle scan ran BEFORE `mkdir -p`, so
`2>/dev/null` swallowed the message, `pipefail` propagated the status, and
`set -e` killed it with zero output (systemd showed status=1 with an EMPTY
journal). The script's own header documents this trap family — the `ls`→`find`
switch dodged the empty-GLOB form and the missing-DIRECTORY form survived.
Fixed in #1869.

RSI is NOT in M1-M6 and does not gate v1.1 — a costly thing to have gotten
wrong, since it was being protected at the expense of the MLB retrain.

## The recurring defect class: controls that report a pass they cannot support

Five in two days, four found by RUNNING the control against live production
data rather than trusting green tests:
1. #1799/#1844 — soak exited 1 ("broken") when it had actually DETECTED drift.
2. #1858 regression — a reachable-but-broken DB read `pass` over 5 failed reads
   (liveness made `statuses` never-empty, so errors stopped being consulted).
3. #1861 — the new liveness check called 8 healthy DORMANT arms dead; a
   fleet-wide false alarm gets muted, and then the 2 real deaths stop moving
   the headline.
4. #1864 — `dx-paper-health` reported `ok: +-213 cycles` across a restart AND
   reset its alarm streak, so every deploy granted a free pass.
5. #1865 — `safe-merge` blocked forever on a superseded CANCELLED run, with
   `--force` (which disables ALL gating) as the printed remedy.

Diagnostic question worth keeping: *what would this control say if the thing it
measures were absent, reset, or never started?* If the answer is "pass", it is
not a control.

Panel round 2 on #1866 then found three MORE false-pass paths in the merge gate
(a queued re-run beside a stale SUCCESS exited 0; ts ties degraded to array
order — and `startedAt` is the workflow-RUN start at 1s granularity so ties are
NORMAL; same check name in two workflows masked). Plus: `restarted` was
computed and NOTHING CONSUMED IT — the CLI read UNMEASURABLE as RECOVERY and
cleared the 6h page cooldown (1 page becomes 2).

## Also this session
- #1859: dx risk limits NEVER BOUND — `max_position_pct`/`max_exposure_pct` are
  fractions but 14 OCaml-consumed configs shipped whole percents (800%-7000%).
  Verified end-to-end: parser does a bare `Float.of_string`,
  `position_limits.ml:70` multiplies equity directly, default 0.15. Old cap was
  $978k on a $97.8k account. Fixed + linted (#1863).
- The lint's own carve-outs are consumer-scoped: `0.0` is an "auto" sentinel in
  Python (`schema.py:69`) but a ZERO cap in OCaml.
- #1860 filed: base-vs-sizing design (recommends per-sleeve sub-accounts;
  clamping has a shared-position trap that would freeze the whole fleet).
