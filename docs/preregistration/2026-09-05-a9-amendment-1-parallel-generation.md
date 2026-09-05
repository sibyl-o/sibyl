# A9 Amendment 1 — parallel corpus generation and a measured compute budget

**Status: REGISTERED — operator-signed ("sign it", 2026-09-05 14:52 ET;
signature effected at the operator-authorized merge of PR #2114, the
PR #2085 merge-as-signature convention). Filed forward-only per the
kernel §9 and A9 §7.5 ("any parameter change requires a new signed
amendment"). No C4 corpus has been generated under this amendment; the
§6.1.6 probe's sacrificial and timing corpora predate it and are refusal
evidence, not data.**

**Amends:** `2026-09-02-a9-composition-tolerance-calibration.md` (#2093,
the operative A9 registration) — §6.1.6 only. Every other section of the
operative document is untouched and re-affirmed.

---

## §1 Trigger — the registered gate fired, and the profile says why

The first launch attempt (2026-09-03, gmk, driver #2097 at `7a0e6ac6`)
ended in `STRUCTURAL_REFUSAL [feasibility_probe]`:

```
3202 corpora x 4417.501s = 3929.12 h  >  24.0 h  (§6.1.6 / A9-Q3)
```

A full profiling study (2026-09-05, worktree `sibyl-a9perf`,
`A9_PERF_REPORT.md`; M4:gmk clock ratio 2.86× cross-checked against the
probe) attributed the per-corpus cost:

| Where | Share | Ownership |
|---|---:|---|
| `_t_family_ladder` (frozen generator build + the §2.2-mandated identity rebuild) | 57.3% | frozen + registered check |
| `gate.score` (26 τ*-minimizations/slot) | 35.5% | frozen |
| everything A9-addressable | **0.6%** | a leaner variant measured 2% *slower* |

The A9-side cannot close the gap: 28.8 of its 29.4 points *are* the §2.2
identity rebuild the registration mandates per proposal. The cost is a
property of the frozen instrument, and §6.1.6's own registered remedy
applies: *"an amendment raising the compute budget — never a silent
reduction of `R₀`/`R₁`/`R₁′`."* This is that amendment.

## §2 What changes (three §6.1.6 provisions; nothing else)

### 2.1 Parallel corpus generation is registered

Corpus generation MAY be distributed across `W` worker processes, one
corpus per task — **except the two serial islands below, which are
indivisible**. Identity argument, verified in the profiling study:

- Every random draw on the generation path is derived from per-corpus
  keys (`random.Random(<derived key>)` or BLAKE2b; grep-verified across
  all seven modules — no process-wide or unseeded RNG; the only shared
  stream is the registered derivation bootstrap stream named in island
  №1), so corpus bytes are **invariant to scheduling and interleaving**,
  and MUST NOT depend on tmp path, PID, or wall time.
- Each corpus uses its own `mkdtemp` ledger; no shared mutable state;
  `geom`/batches are never mutated; `OMP_NUM_THREADS=1` per worker.
- **Serial island №1 (MUST; violating it invalidates the run):** the
  derivation corpus's three nuisance cells are ONE non-preemptible
  serial task — one seed, the single registered bootstrap stream (§4.3),
  cells in registered grid order; they MUST NOT be distributed,
  independently seeded, retried per cell, or reordered. The pool
  receives only the other `N_gen − 3` corpora (the sacrificial corpus
  and the probe's timing corpus also run serially in the main process,
  as §6.1 already requires). Task accounting: `N_gen` counts
  generation-equivalents (3,204); the scheduler holds `N_gen − 3` pool
  tasks plus the one island.
- **Serial island №2 (MUST; same invalidation rule):** no paired
  statistic or order-sensitive reduction may run until family records
  are reassembled in registered index order (the H₀ discordant-pair zip
  is positional); completion order is never an ordering.

**The byte-identity harness is a HARD GATE, not an operational nicety.**
Before any C4 generation at `W > 1`, the deployed driver must verify —
against pre-recorded `W = 1` digests on pinned seeds that include the
complete three-cell derivation island — that `W > 1` output is
byte-identical; any mismatch ⇒ `STRUCTURAL_REFUSAL`, no corpus, no
verdict. The harness identity (its inputs' digests, coverage, and pass
result) is recorded in `manifest.json` for the attempt.

`W` is an **execution property, not a statistical parameter**: it cannot
appear in the §7.5 parameter set (corpus bytes do not depend on it — the
hard gate above is what keeps that true) and is instead recorded per
attempt in `manifest.json` metadata as an artifact of record. `W` is the
positive integer worker-process concurrency **actually provisioned** for
the attempt, fixed before the probe: `1 ≤ W ≤ N_gen − 3`; declared and
realized peak concurrency are both recorded, and a provisioning
shortfall re-projects at the effective `W` (refusing if the re-projection
breaches the ceiling). Changing `W` between attempts is execution
metadata only and never regenerates a corpus under different keys.

### 2.2 The ceiling and its projection become worker-aware

- Ceiling: **336 h (14 days) wall-clock**, replacing 24 h. The ceiling
  gates the PROJECTION (a refusal decision made before generation);
  realized wall time is additionally recorded in the manifest after the
  run, but does not retroactively kill a running study.
- Probe projection: the probe still times ONE corpus generation serially
  (`t_corpus`), then projects, carrying serial island №1 as an explicit
  serial tail (`S = 3`):
  `wall = ((N_gen − S)/W + S) × 1.10 × t_corpus`,
  with `W` declared at launch per §2.1 and echoed in the manifest. The
  formula's floor at `S × 1.10 × t_corpus` makes an absurd `W`
  physically honest. Projection above 336 h ⇒ the same
  STRUCTURAL_REFUSAL as before.
- The `1.10` contingency multiplier is registered here: the profiling
  study measured H₁'s eligible-forcing redraws adding ≲10% on the ~31%
  of the budget that carries drift; a flat 1.10 on the whole projection
  over-counts (refuses earlier — the conservative direction). Parallel
  I/O or memory contention is NOT separately modeled: the ≈2.7-day
  margin between the §2.3 projection and the ceiling is the registered
  allowance for it, and the recorded realized wall time is the check.

### 2.3 The worst-case count is corrected

`N_gen = len(NUISANCE_CELLS) + 1 + 2·R₀ + R₁ + R₁′ = 3 + 1 + 2000 + 1000
+ 200 = 3,204`, superseding the operative document's `3,202` (its formula
priced the derivation as one corpus while §3.1 doses it at three cells —
an arithmetic error in the registered text, already disclosed beside the
gate in #2097's artifacts). **Fence, stated so it cannot be misquoted:
3,204 is the probe's `N_gen` only; the +2 are the §3.1 derivation cells
already in the operative design; `R₀`, `R₁`, `R₁′` and every
confirmation/calibration count are unchanged.** (The operative
document's `3,202` appears only in its §6.1.6 arithmetic and the §9 Q3
answer that quotes it; both are superseded together by this section.)
At gmk's measured `t_corpus = 4,417.5 s` and `W = 16`:
`((3,204 − 3)/16 + 3) × 1.10 × 4,417.5 s ≈ 275 h ≈ 11.5 days` — inside
the new ceiling with ≈2.5 days of margin for probe run-to-run variance
and parallel contention.

## §3 What does NOT change

Every §4.1 table value (B, R₀/R₁/R₁′, nuisance centres and grid, τ_max,
validity band, FF interval, POW floor, Δ_detect, seeds, index allocation,
rounding); every statistic and its pinned convention; the verdict
predicate; the exit contract; every frozen surface **byte-untouched** —
the L1 `generators.py` batch-cdf optimization identified by the profiling
study (2.03× overall, provably bit-identical) is deliberately NOT taken
here; if wanted later it is its own amendment with its own proof. §7.5
parameter identity is unaffected (the parameter set gains no key; a
pre-amendment attempt and a post-amendment attempt share the same
`param_sha`, and the manifest's per-attempt metadata — ceiling, W,
`prereg_sha256` — records which regime each ran under).

## §4 Identification

Nothing registered here can influence WHICH verdict fires — only whether
the study runs at all. Parallelism is verdict-neutral by byte-identity
(enforced by the §2.1 hard gate, not assumed); the 1.10 factor, the
serial-tail term, and the 3,204 correction each, in isolation, only make
refusal more likely. The amendment's only anti-refusal provisions are
the ceiling raise and registered parallelism themselves — and neither is
a license to lower any `R`, retune τ, or alter a statistic if 336 h
still cannot be met; that failure routes back to a further signed
amendment or the memo's option-3, never to a quieter study. This is the
§6.1.6 compute-budget amendment, not a §7.5 parameter amendment: any
future change to `R`/τ/seeds/statistics needs its own signed amendment
and a new `param_sha`. The operator has seen no C4 corpus (none
exists); the A8 winning-lever constraint is untouched.

## §5 Sign-off surface

```
STATUS: REGISTERED — operator-signed. Signature effected by the
operator-authorized merge of PR #2114.
A9-A1-Q1 (336 h ceiling at W = 16; projection ~11.5 days on gmk's
  measured t_corpus): CONFIRMED — operator word "sign it",
  2026-09-05 14:52 ET, following the presented projection.
signed_by: dro (operator)
signed_at: 2026-09-05 (merge of PR #2114)
```
