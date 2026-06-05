# Optim

GEPA-style reflective prompt optimizer built on a reusable, artifact-agnostic **`evolve → constraint-gate → draft-PR`** harness. It mutates the text of prompt constants used elsewhere in Sibyl (the equity analyst, the Fed-statement analyzer, the settlement-loss explainer, the SEC scout), scores each mutation against an externally-supplied reward, runs a hard fail-closed gate stack, and opens a **human-review draft PR** — it never auto-merges. Generalizes three pieces Sibyl already had scattered: the kill-switch investigator's PR-generation flow, the fail-closed `(passed, reason, detail)` gate idiom, and headless `claude` invocation.

## Data Flow

```
ArtifactSpec (rewards/__init__.py)
      │ build_artifact / get_reward
      ▼
StringConstantsArtifact ──read()──▶ {symbol: text}
      │                                  │
      ▼                                  ▼
RewardBundle (score_fn, eval_items, holdout_items, smoke_eval_fn)
      │
      ▼
optimize()  ── GEPA loop ──────────────────────────────────────────┐
  seed (gen 0) → score → ReflectiveMutator.propose() → score → ...  │
  Pareto frontier over (reward↑, diff_size↓), early-stop on stale   │
      │ winner, lineage                                             │
      ▼                                                             │
evaluate_holdout(winner)  → holdout_reward                          │
      │                                                             │
      ▼                                                             │
run_gate_stack  (cheapest-first, short-circuit on first failure):   │
  1. diff_size_gate  2. semantic_preservation_gate                  │
  3. fitness_gate    4. run_tests_gate                              │
      │ GateReport.passed                                           │
      ▼                                                             │
open_optimization_pr → draft_pr_from_diff (branch→apply→commit→     │
      │                  push→ gh pr create --draft → restore HEAD) │
      ▼                                                             │
record_run → data/prompt_optim/<run_id>.json + runs.jsonl ◀─────────┘
```

The GEPA loop (`loop.py`) is pure given an injected mutator + evaluator: it opens no PRs and writes no files, and is deterministic for a fixed `rng_seed` plus a deterministic LLM seam. `run_optimization` (`runner.py`) is the single testable orchestrator behind the CLI; the queue consumer (`queue_consumer.py`) wraps it for the autonomous `PROMPT_OPTIMIZE` cadence.

## Component Table

| File / Module | Purpose |
|------|---------|
| `artifact.py` | `Artifact` Protocol + `StringConstantsArtifact`: AST-locates module-level string-literal constants, re-renders changed ones as a `git apply`-able patch (with `index <old>..<new>` blob-SHA lines), bumps an optional version constant. Only plain `str`-Constant assigns are touchable — a `.format`/`.replace` RHS is rejected at `read()`. `diff_size()` counts added+removed lines. |
| `candidate.py` | `Candidate` (one mutated value-dict + rewards + diff_size), `Trace` (per-eval-item outcome feeding reflection), `Lineage` (parent-linked run history). `make_candidate_id` is deterministic (position + content SHA) so runs are reproducible/resumable. |
| `mutator.py` | `ReflectiveMutator`: GEPA's "reflect on failures, then mutate" step. Builds a failure digest from the worst traces, asks an LLM for `n` improved JSON value-dicts at `temperature > 0` (diversity). LLM call is an injected `llm_fn` seam; defaults route through `sibyl.llm.factory.get_llm_client`. |
| `evaluator.py` | `Evaluator`: thin seam holding the (train) `eval_items` + (frozen) `holdout_items`, calling the reward's `score_fn` to produce `ScoreResult`. Never mutates the eval set; falls back to train split if no holdout configured. |
| `loop.py` | `optimize()` + `pareto_frontier()` + `OptimizeBudget`: the in-house GEPA control loop. Maintains a Pareto frontier over (reward maximize, diff_size minimize) so a smaller edit dominates at equal reward. Returns `(winner, lineage)`; winner carries no holdout reward yet. |
| `gates.py` | The hard gate stack (`run_gate_stack` + the four gates). Each gate is fail-closed (`passed=False` on any error) with a per-gate env bypass. `GateReport.passed` is the hard precondition for any PR. |
| `pr_writer.py` | `draft_pr_from_diff`: generic branch → `git apply --recount --3way` → commit → push → `gh pr create --draft` → **restore HEAD** mechanics (extracted from the kill-switch investigator). `scrubbed_env()` strips `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN`/`CLAUDE_CODE_API_KEY` from git/gh env. Never raises; reports a step token (`apply`/`commit`/`push`/…) on failure. |
| `pr_step.py` | `open_optimization_pr` / `build_pr_body`: composes the optimization-specific branch (`claude/optimize-<key>-<date>`), commit message, and PR body (reward table + gate report + lineage + provenance + loud "HUMAN REVIEW REQUIRED" banner). Raises if called with a failing gate report or empty diff. |
| `runner.py` | `run_optimization`: evolve → holdout-score → gate → (maybe) draft PR → record. Single testable entrypoint; takes a `RewardBundle` directly so it runs offline with a fake bundle. |
| `registry.py` | `OptimizationRun` / `CandidateRecord` persistence: atomic `.tmp`→rename of `<run_id>.json` + append to `runs.jsonl` under `data/prompt_optim/`. `active_bypass_flags()` records any set `SIBYL_OPTIM_BYPASS_*` into the audit trail. |
| `queue_consumer.py` | `PROMPT_OPTIMIZE` research-queue consumer (autonomous cadence): `enqueue_optimization` / `claim_and_run` / `run_consumer`. Claims a ticket, runs `run_optimization`, writes the outcome back. Never raises — a failure marks the ticket `failed` (no retry). |
| `cli.py` | `sibyl optimize` Typer app: `list`, `build-panel`, `prompt`, `enqueue`, `consume`. Parses args + prints rich tables; all logic delegates to `run_optimization`. |
| `rewards/__init__.py` | The harness↔reward seam. `ARTIFACT_SPECS` registry + `RewardBundle` + `ArtifactSpec`; `build_artifact` / `get_reward` / `build_panel` dispatch to the per-artifact builders. Adding an artifact = register a spec + implement one `build_reward`. |
| `rewards/equities_prompt.py` | Equity-analyst prompt reward: Rank IC of `overall_conviction` vs forward returns over a frozen parquet panel replayed from `data/equities/`. Pure `assemble_panel` + I/O `build_panel` wrapper. |
| `rewards/fed_statement_prompt.py` | FOMC Fed-statement analyzer prompt reward: Spearman of `hawkish_score` vs realized signed outcome (small-N). |
| `rewards/explain_prompt.py` | Settlement-loss root-cause prompt reward: LLM-judge rubric (no direct quantitative signal — the "Hermes mode"). |
| `rewards/explain_downstream.py` | Optional promotion-time quantitative validation of the explain prompt's `proposed_features`: `extract_proposed_features` replays the winning prompt, `downstream_feature_check` materializes them (→ feature store) and tournament-scores each, returning a `DownstreamReport` (n_registered + per-feature IC). Operator-wired at promotion time, **not** an inner-loop gate (slow; needs feature store + tournament + historical data). Both `materialize_fn`/`tournament_fn` are injected (no defaults). |
| `rewards/sec_scout_prompt.py` | SEC-scout materiality prompt reward: event-study Spearman of signed conviction vs post-filing return. Panel build fetches filing bodies via the rate-limited EDGAR fetcher (real network at build time). |

## The Gate Stack

Run cheapest-first and short-circuited on the first failure (so a too-large or low-fitness candidate never pays for a test run):

| # | Gate | Rejects when | Default knob |
|---|------|--------------|--------------|
| 1 | `diff_size_gate` | empty diff, added lines > limit, or chars > limit | `DEFAULT_MAX_ADDED_LINES = 80`, `DEFAULT_MAX_TOTAL_CHARS = 6000` |
| 2 | `semantic_preservation_gate` | smoke-set schema-pass fraction below floor (or `smoke_eval_fn` raises) | `DEFAULT_MIN_SEMANTIC_PASS = 1.0` (every smoke item must stay schema-valid) |
| 3 | `fitness_gate` | relative holdout improvement < threshold, or the optional overfitting guard fails | `DEFAULT_MIN_IMPROVEMENT = 0.02` (+2% relative); optional PBO < 0.5 / DSR ≥ 0.5 via `autopilot.overfitting_gate` |
| 4 | `run_tests_gate` | the artifact's declared `test_paths` don't pass 100% (materializes mutated file, always restores it in `finally`) | `DEFAULT_TESTS_TIMEOUT_S = 900` |

## Knobs, Env Vars & Gotchas

- **Fail-closed by design.** Every gate returns `passed=False` on any internal error. `run_tests_gate` returns `no_test_paths_declared` (fail) if the artifact declares no tests.
- **Per-gate bypass env flags** (offline experiments only): `SIBYL_OPTIM_BYPASS_<NAME>` where `<NAME>` is the gate name upper-cased — `SIBYL_OPTIM_BYPASS_DIFF_SIZE`, `SIBYL_OPTIM_BYPASS_SEMANTIC_PRESERVATION`, `SIBYL_OPTIM_BYPASS_FITNESS`, `SIBYL_OPTIM_BYPASS_TESTS_PASS`. Master kill-switch: `SIBYL_OPTIM_BYPASS_ALL_GATES`. A flag is "set" when its value is `1`/`true`/`yes` (case-insensitive). Any active flag is recorded into the run's `bypass_flags` audit field via `active_bypass_flags()`.
- **`SIBYL_OPTIM_MUTATOR_MODEL`** overrides the reflective-mutator model (default `claude-haiku-4-5-20251001`); mutator runs at `temperature = 0.8`, `max_tokens = 4096`.
- **Never auto-merges.** A passing gate stack opens a **draft** PR carrying a loud "HUMAN REVIEW REQUIRED" banner; promotion to production happens through the normal review + retrain path after a human merges. `open_optimization_pr` raises if handed a failing gate report or an empty diff.
- **API-key scrubbing.** `git` and `gh` (not just `claude`) run under `scrubbed_env()` so a stray `ANTHROPIC_API_KEY` can't leak into commit metadata or a PR body.
- **HEAD is always restored.** `draft_pr_from_diff` returns the working tree to its starting commit on success and every failure path; the remote branch is preserved when already pushed (it is the PR head). `git apply --recount` forgives wrong `@@` hunk line-counts (a common LLM-diff corruption).
- **Reward fidelity is staged.** The in-loop reward (e.g. standalone conviction Rank IC) ranks mutations cheaply; the full 6-metric tournament gate remains the promotion check after a human merges, not part of this harness.
- **Artifact constraint.** Only plain module-level string-literal constants are optimizable — a constant whose RHS is a `.format`/`.replace` call must have its literal hoisted first, or `Artifact.read()` raises.
- **Persistence.** Every run (gate pass or fail, PR or not) lands in `data/prompt_optim/` — full lineage in `<run_id>.json`, one-line summary appended to `runs.jsonl` for the ops dashboard.

## CLI

```bash
sibyl optimize list                                          # registered artifacts + reward status
sibyl optimize build-panel equities_analysis_prompts         # assemble + freeze the eval panel
sibyl optimize prompt equities_analysis_prompts --no-open-pr # evolve → gate → (draft PR)
sibyl optimize enqueue equities_analysis_prompts             # queue a PROMPT_OPTIMIZE ticket
sibyl optimize consume --max 1                               # drain queued tickets (autonomous path)
```

`prompt` exits non-zero (`2`) when the gate stack fails.

## See also

- `CLAUDE.md` Module Map → `src/sibyl/optim/` row.
- `docs/KEY_CLASSES.md` for the full per-class catalog (`StringConstantsArtifact`, `ReflectiveMutator`, `optimize()`, the gate stack, `pr_writer.draft_pr_from_diff` shared with `kill_switch_investigator`).
