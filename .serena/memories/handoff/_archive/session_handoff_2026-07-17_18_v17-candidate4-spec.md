# Session handoff — 2026-07-17/18 — v17 → candidate_4 + distributional-forecaster spec

## What this session did

**v17 cohort triage (#1396, merged).** Built `scripts/triage_v17_cohort.py` — a read-only Phase-1 diagnostic (SDD, 13 tasks, opus whole-branch review) that scores each of the 5 v17 crypto DL models on whether its `P(price>K)` ranks strike monotonically (clean vs interleaved construction, in-dist vs serving-OOD; BS-digital reference-normalized dense grid; majority-of-informative aggregation; input-guarded dead-head; per-asset aggregation; panel-converged recommendation rule). One JSON out, never touches a model/registry/ledger.

**Serve-faithfulness correction (#1402, merged) — the load-bearing result.** The first live run said `mixed` (kan "salvageable"). This was a HARNESS artifact: the triage under-provisioned the extractor (bare OHLCV frame, no supplementary `context`, too few bars) vs the production serve path (`cohort_shadow_daemon` passes `load_supplementary_context` — 9 sources — + `max_lookback + max(price_lookback_bars, 200)` bars). It is NOT the CEX `lob_cex_*` pipeline (models don't use it — 106 feature_cols, zero lob_cex). Fixed the triage to be serve-faithful (+ NaN-robust common-mask dead-head L2). Re-run verdict: **`candidate_4`** — 0 retrain-viable, 3 structurally_flat, mamba a provable dead head. kan's `construction_flat` collapsed (interleaved best_rel 0.60→0.22) once real macro features were supplied — a NaN-frame artifact the panel predicted. Supersedes `mem:systems/v17_cohort_no_skill_finding` and `mem:audit/crypto_p1a_degenerate_partition_2026-07-14`. Phase-2 causal retrain is MOOT (0 salvageable).

**candidate_4 design spec (committed, branch `claude/crypto-distributional-spec-2026-07-18`, NOT pushed/PR'd).** `docs/superpowers/specs/2026-07-18-crypto-distributional-forecaster-design.md`. Event-level distributional forecaster: predict the forward-return distribution once per event, derive all bracket probs coherently via the EXISTING `event_ladder.band_probabilities`. Panel-hardened (6 legs): **vol-scaled Student-t head** (not Gaussian MDN — Gaussian tails too thin for 13–45% far-tail brackets; MDN collapse risk); **Phase-0 de-risk gate FIRST** (unconditional vol-scaled Student-t baseline + tail-stratified calibration → if a conditional model can't beat it in the tails, the problem is information-theoretic not architectural → STOP before the neural build); tail-stratified validation vs BOTH v17 and the baseline; purged validation; asset-as-feature (n=2, no embedding). Reuses `bracket_sequences.build_training_sequences`/`generate_sample_points` + the triage tool for validation. New = distributional target (realized fwd log-return) + encoder + Student-t head.

## State / next steps

- User APPROVED the design, asked for the spec written, then STOP. Spec is written + committed. **Do NOT invoke writing-plans or start development until the user reviews the spec and says go.**
- When resuming: user reviews spec → writing-plans → SDD build, **Phase-0 gate first** (cheap; may STOP the whole thing if no conditional tail signal).
- The candidate_4 spec branch is unpushed — push + PR when the user is ready.

## Process lessons (this session)
- Ground-truth the serve path (what context/bars production passes) before trusting a "models are served NaN" claim — the whole `mixed`→`candidate_4` flip hinged on it.
- Panel "CRITICAL"s were verified against real code before acting — several were condensation artifacts (panel reviewed a condensed diff) or misattributions. Verify empirically (recurring lesson).
- `just stats` / `sync_stats.py --apply` regenerate the doc stat lines; `uv run` churns uv.lock as a side effect — revert it.

## Stale (flagged, not fully rewritten this /sync)
- `mem:core/project_overview` + `.serena/project.yml` initial_prompt stats: says ~1185 src / 51 migrations / 434 deploy (as of 2026-07-08); ACTUAL 1197 src / 1618 test .py / ~403K LOC / 55 migrations / 466 deploy units. Worth a stats refresh next /sync.
