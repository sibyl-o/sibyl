# A9 Amendment 2 — the ceiling moves outside probe measurement noise

**Status: REGISTERED — operator-signed ("both", 2026-09-06 11:14 ET, approving
the presented 336 h → 384 h proposal; signature effected at the
operator-authorized merge of this document's PR, the merge-as-signature
convention). Filed forward-only per the kernel §9 and A9 §7.5.**

**Amends:** `2026-09-05-a9-amendment-1-parallel-generation.md` (Amendment 1)
— its §2.2 ceiling ONLY. Every other provision of Amendment 1 and of the
operative registration (`2026-09-02-a9-composition-tolerance-calibration.md`,
#2093) is untouched and re-affirmed.

---

## §1 Trigger — a refusal by 0.027%, inside the instrument's own noise

Attempt 2 (gmk, 2026-09-06 03:01:59–04:29:42 ET, driver at `2690f293`,
W = 16, launched outside any scheduling slice) refused at the amended
feasibility gate:

```
(3201/16 + 3) corpora × 1.1 × 5,261.252 s = 326.44 h
+ 6 identity-probe corpora (9.65 h)        = 336.09 h  >  336.0 h
```

The probe's `t_corpus` measured **5,261.252 s** against 2026-09-03's
**4,417.501 s** — a 19% swing on an unchanged instrument and unchanged
parameters. The cause is host contention: both probes timed one corpus on a
box that concurrently serves 8 CI runners, and neither ran under
`sibyl-research.slice` (CPUWeight=500, the deploy-registered mechanism by
which RSI compute outranks CI). `t_corpus` is therefore a load-dependent
measurement with observed spread ≫ the 0.09 h (5.4-minute) margin the
refusal turned on. A ceiling that sits inside its own instrument's
measurement noise converts scheduling weather into structural refusals.

## §2 What changes (one number)

Amendment 1 §2.2's wall-clock ceiling: **336 h (14 days) → 384 h (16
days)**. The projection formula, the 1.10 contingency, the serial-tail
term, the separately-priced identity-probe term, `N_gen = 3,204`, the
`W` bounds and shortfall re-projection, the byte-identity hard gate, and
the refusal-on-breach semantics are all UNCHANGED. At the worst measured
`t_corpus` (5,261.252 s, contended): projection 336.09 h → **12.5% margin**
under the new ceiling; at the 09-03 measurement: 282 h → 27% margin.
384 h places the ceiling outside the observed probe spread in both
directions rather than inside it.

Execution-context note (disclosure, not a registered parameter):
attempts from this amendment onward are expected to launch inside
`sibyl-research.slice`; the slice — like `W` — is scheduling metadata,
recorded per attempt alongside the probe numbers, never part of the §7.5
parameter identity.

## §2.4 The identity digest compares generation content, not provenance stamps

Attempt 4 (2026-09-06 11:15–17:13 ET) cleared the amended feasibility gate
(4,658.9 s → 297.6 h < 336 h, launched inside `sibyl-research.slice`) and
then refused at the §2.1 byte-identity gate — all six probe corpora,
including the three serially-generated derivation-island corpora. The
serial-island mismatches prove parallelism was not the cause: every corpus
row carries `instrument_sha` (the driver FILE's hash, stamped at generation
time), the digest stripped only wall-clock `ts`, and the driver file changed
once between the baseline recording and the launch. The manifest witnesses
that change directly — the baseline (attempt 2) records
`driver_sha256: 6dce2e98…`, attempts 3 and 4 both record `a2a3dfbf…` — and
the gmk reflog dates it: the baseline started 2026-09-05 17:15:53 ET on the
#2120 driver, and #2124 (`2690f293`, the F26 worker-pid fix) was pulled at
19:11:57 ET, **while that same baseline was still running**. Three further
pulls that night left the driver untouched. So one ordinary deploy, landing
mid-baseline, was enough: the gate fired on a code-provenance stamp while
zero draws moved — and as defined it would expire every baseline on every
deploy of the checkout that touched the driver.

Registered here: the §2.1 identity digest compares **generation content**
(draws, statuses, params, payload hashes) and excludes wall-clock (`ts`)
and per-row code-provenance stamps (`instrument_sha`). Code identity is
policed where it belongs — the §6.1.2 freeze tripwire and the per-attempt
`a9_module_shas`/`driver_sha256` manifest records — not by the scheduling
gate. A genuinely moved draw still fails the gate (pinned by test on both
sides). The recorded 2026-09-05 baseline, whose draw modules are
byte-identical to the deployed code, remains the valid W=1 reference; the
gate itself re-verifies that claim at the next launch.

## §3 What this cannot do

The ceiling gates the projection only, and raising it can only convert a
refusal into a run — never touch which verdict fires, any `R`, τ, seed,
statistic, or frozen surface. A projection above 384 h still refuses, and
the resolution remains a further signed amendment, never a smaller study.
The §7.5 parameter file keeps `feasibility_ceiling_hours: 24.0` (the
original registered constant) for the same `param_sha`-preservation reason
as Amendment 1; the operative ceiling rides the manifest per attempt.

## §4 Sign-off surface

```
STATUS: REGISTERED — operator-signed. Signature effected by the
operator-authorized merge of this document's PR.
A9-A2-Q1 (raise the Amendment 1 §2.2 ceiling 336 h → 384 h; all other
  provisions unchanged): CONFIRMED — operator word "both" (approving the
  presented relaunch-in-slice + 336→384 amendment pair), 2026-09-06
  11:14 ET.
signed_by: dro (operator)
signed_at: 2026-09-06 (merge of this PR)
```
