# A9 Amendment 1 — parallel corpus generation and a measured compute budget

**Status: DRAFT — awaiting operator signature (merge-as-signature, the
PR #2085 convention). Filed forward-only per the kernel §9 and A9 §7.5
("any parameter change requires a new signed amendment"). No C4 corpus has
been generated under this amendment; the §6.1.6 probe's sacrificial and
timing corpora predate it and are refusal evidence, not data.**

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

Corpus generation MAY be distributed across `W` worker processes (one
corpus per task). Identity argument, verified in the profiling study:

- Every random draw on the generation path is derived from per-corpus
  keys (`random.Random(<derived key>)` or BLAKE2b; grep-verified across
  all seven modules — no unseeded or global-stream RNG), so corpus bytes
  are **invariant to scheduling and interleaving**. A corpus generated at
  seed `r` under `W = 16` is byte-identical to the same corpus under
  `W = 1` (the byte-identity harness from the profiling study is the
  acceptance test, run per deploy).
- Each corpus uses its own `mkdtemp` ledger; no shared mutable state;
  `geom`/batches are never mutated; `OMP_NUM_THREADS=1` per worker.
- Two serial islands are preserved verbatim: the derivation corpus's
  three nuisance cells remain sequential on the single registered
  bootstrap stream (§4.3, one seed, cells in registered grid order), and
  family records are reassembled in index order before any paired
  statistic (the discordant-pair zip is positional).

`W` is an **execution property, not a statistical parameter**: it cannot
appear in the §7.5 parameter set (corpus bytes do not depend on it) and
is instead recorded per attempt in `manifest.json` metadata as an
artifact of record.

### 2.2 The ceiling and its projection become worker-aware

- Ceiling: **336 h (14 days) wall-clock**, replacing 24 h.
- Probe projection: the probe still times ONE corpus generation serially
  (`t_corpus`), then projects `wall = (N_gen × 1.10 × t_corpus) / W`,
  with `W` declared at launch and echoed in the manifest. Projection
  above 336 h ⇒ the same STRUCTURAL_REFUSAL as before.
- The `1.10` contingency multiplier is registered here: the profiling
  study measured H₁'s eligible-forcing redraws adding ≲10% on the ~31%
  of the budget that carries drift; a flat 1.10 on the whole projection
  over-counts (refuses earlier — the conservative direction).

### 2.3 The worst-case count is corrected

`N_gen = len(NUISANCE_CELLS) + 1 + 2·R₀ + R₁ + R₁′ = 3 + 1 + 2000 + 1000
+ 200 = 3,204`, superseding the operative document's `3,202` (its formula
priced the derivation as one corpus while §3.1 doses it at three cells —
an arithmetic error in the registered text, already disclosed beside the
gate in #2097's artifacts). At gmk's measured `t_corpus = 4,417.5 s` and
`W = 16`: `(3,204 × 1.10 × 4,417.5 s)/16 ≈ 270 h ≈ 11.3 days` — inside
the new ceiling with margin for the probe's own run-to-run variance.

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
the study runs at all. Parallelism is verdict-neutral by byte-identity;
the ceiling raise can only convert a refusal into a run; the 1.10 factor
and the 3,204 correction only make refusal more likely, never less. The
operator has seen no C4 corpus (none exists); the A8 winning-lever
constraint is untouched.

## §5 Sign-off surface

```
STATUS: DRAFT — unsigned. Signature is effected by the operator-authorized
merge of this document's PR.
Operator question A9-A1-Q1: confirm the 336 h (14 day) ceiling at W = 16
  (projection ≈ 11.3 days on gmk's measured t_corpus).
signed_by: (pending)
signed_at: (pending)
```
