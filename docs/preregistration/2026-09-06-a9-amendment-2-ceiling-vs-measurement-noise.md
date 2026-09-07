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

Attempt 3 (gmk, 2026-09-06 03:01:59–04:29:42 ET, driver file sha256
`a2a3dfbf…` = commit `2690f293`, W = 16, launched outside any scheduling
slice) refused at the amended feasibility gate. Attempt numbering here is
the run manifest's own `attempt` field
(`gmk:data/research/rsi_a9_c4/manifest.json`), which records attempt 1 as
the 2026-09-03 feasibility refusal, attempt 2 as the W=1 identity-baseline
recording (the only attempt carrying `c4_identity_baseline.json`), and
attempts 3 and 4 as the two 2026-09-06 refusals:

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
`sibyl-research.slice`. The slice is scheduling metadata and — like `W` —
is never part of the §7.5 parameter identity. The driver does NOT record
it: `_common_metadata` carries no slice field, so this expectation is an
operator-side launch convention, not a manifest-verifiable fact. (Stated
as the observable: an earlier draft of this sentence claimed the slice was
"recorded per attempt", which nothing in the driver does.)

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
