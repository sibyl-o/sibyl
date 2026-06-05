# Optimization Harness

A reusable `evolve → constraint-gate → draft-PR` harness whose first consumer is a GEPA-style reflective prompt optimizer. It mutates an artifact-agnostic `Artifact` against an externally-supplied reward, runs a fail-closed hard-gate stack, and opens a **human-review draft PR** — never auto-merges. Generalizes the kill-switch investigator's PR flow, the `(passed, reason, detail)` gate idiom, and headless LLM invocation. CLI: `sibyl optimize`.

## Components

| Module | Purpose |
|--------|---------|
| `artifact.py` | `Artifact` / `StringConstantsArtifact` — the optimizable thing. AST-locates module-level string-literal constants, re-renders only changed constants as a git patch (never writes the file), and declares guarding tests. `diff_size()` helper. |
| `candidate.py` | `Candidate` (one mutated value-set), `Trace` (per-eval-item outcome, feeds the mutator), `Lineage` (parent-linked run history). |
| `evaluator.py` | `Evaluator` / `ScoreResult` — thin seam holding frozen `eval_items`/`holdout_items` and calling the reward's `score_fn` to produce a scalar reward + traces. |
| `gates.py` | The hard gate stack (`run_gate_stack`, `GateDecision`/`GateReport`): diff-size → semantic-preservation → fitness (held-out reward + PBO/DSR) → test-pass. Fail-closed; per-gate `SIBYL_OPTIM_BYPASS_<NAME>` and master `SIBYL_OPTIM_BYPASS_ALL_GATES`. |
| `loop.py` | `optimize()` — the in-house GEPA control loop. Reflects off the best candidate, maintains a `pareto_frontier()` over (reward↑, diff_size↓), early-stops on patience/budget. Pure; opens no PRs, writes no files. |
| `mutator.py` | `ReflectiveMutator` — GEPA's reflect-on-failures step. Uses `llm.factory.get_llm_client` (needs `temperature>0`); the LLM call is an injected seam for offline tests. |
| `runner.py` | `run_optimization()` — end-to-end orchestrator: evolve → score winner on holdout → gate → (only if all pass) open draft PR → record run. Single testable entrypoint behind the CLI; takes a `RewardBundle` directly. |
| `pr_writer.py` | `draft_pr_from_diff()` / `PRResult` — generic branch → apply → commit → push → `gh pr create --draft` → restore-HEAD mechanics with an API-key-scrubbed subprocess env. Shared with `kill_switch_investigator`. |
| `pr_step.py` | `open_optimization_pr()` — composes `draft_pr_from_diff` with an optimization-specific branch/commit/PR body (reward table + gate report + lineage + "human review required" banner). |
| `registry.py` | `record_run()` / `OptimizationRun` — persists each run to `data/prompt_optim/<run_id>.json` (atomic) + appends a summary line to `runs.jsonl` for the ops dashboard. |
| `queue_consumer.py` | Consumes `PROMPT_OPTIMIZE` research-queue tickets (claim → `run_optimization` → draft PR → write outcome back) for autonomous-cadence runs. Queue + runner are injected seams. |
| `cli.py` | `sibyl optimize` Typer commands: `list`, `build-panel`, `prompt`. Parses args + prints only; logic lives in `runner.run_optimization`. |
| `rewards/` | Reward layer — the harness↔reward seam. See below. |

## rewards/

The harness is artifact-agnostic; everything artifact-specific lives behind `get_reward()`, which returns a `RewardBundle` (`score_fn`, frozen `eval_items`/`holdout_items`, `smoke_eval_fn`). `ARTIFACT_SPECS` registers the four optimizable prompts; `build_artifact()` / `build_panel()` materialize them.

| Module | Purpose |
|--------|---------|
| `equities_prompt.py` | Reward + eval-panel builder for the Claude equity-analyst prompts; reward = walk-forward Rank IC of `overall_conviction`. |
| `fed_statement_prompt.py` | FOMC Fed-statement analyzer prompt; reward = Spearman of `hawkish_score` vs realized signed outcome (small-N). |
| `explain_prompt.py` | Settlement-loss root-cause prompt (`explain_consumer.PROMPT_TEMPLATE`); reward = LLM-judge rubric (no direct quantitative signal). |
| `explain_downstream.py` | Downstream-signal scoring support for the explain reward. |
| `sec_scout_prompt.py` | SEC-scout materiality prompt; reward = event-study Spearman of signed conviction vs post-filing return. Panel build fetches filing bodies via EDGAR (real network). |

## Notes

- Draft-only by design: the optimizer never auto-merges. Promotion goes through normal review + retrain after a human merges.
- Run lineage is kept out of the domain-model `models/registry.json`, in `data/prompt_optim/`.
