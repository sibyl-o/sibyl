# Session Handoff — 2026-05-16/17 (Phase B §E closeout)

Tail end of the §E PR-bucket cycle from the post-audit Phase B work. Two new PRs opened (#150 PR-E5, #153 PR-E6), one lint fix pushed. The §E bucket (PR-E1 through PR-E6) is now fully shipped.

Prior handoff (2026-05-13 → 2026-05-15 Mac sprint, multi-domain outage RCA + freshness chain + parallel-sessions guard) is archived at `handoff/session_handoff_2026-05-13_to_15.md`.

## What landed / is open

| PR | Status | Title |
|---|---|---|
| #150 | OPEN (CI pending, lint-fix pushed) | feat(models): feature_schema.json substrate (Phase B #22, audit F3) |
| #153 | OPEN (CI pending at handoff) | feat(futures): paper service wired (Phase B #16, ADR-003 Phase 1) |

Both PRs follow the substrate-first pattern that worked for the rest of the bucket — ship the contract + glue, defer per-domain/per-fetcher work to follow-ups. Detailed scope is in each PR body and at auto-memory `~/.claude/projects/-Users-dro-rice-sibyl/memory/project_2026-05-16_phase_b_e5_e6.md`.

## Architecture additions

### `sibyl.models.feature_schema` (#150)

Module describing the input contract for any `PredictionModel.predict()` call:

- `FeatureSpec(name, dtype, nullable)` — single-feature contract
- `FeatureSchema(model_id, model_version, features, schema_version, written_at)` — full contract with `validate(inputs: dict)` raising `FeatureSchemaError` on missing/unknown/None-for-non-nullable/NaN-for-non-nullable
- `write_feature_schema(model_dir, schema)` — atomic via `.tmp` + `Path.replace()`
- `read_feature_schema(model_dir) -> FeatureSchema | None` — None when absent (graceful for pre-PR models); raises only when JSON is malformed

Dtype is intentionally NOT validated at `predict()` time — pandas/numpy boundary handles dtype coercion better than per-key isinstance checks. The dtype field exists so a static CI check can compare trainer-emitted vs predictor-expected schemas without touching runtime.

Catches the silent schema-drift class that hit crypto pre-PR `ee5187de` (4 plugin-context keys missing → 8 features silently NaN'd → degraded model with no escalation). Today's only defense is `PredictionQualityGate` which fires AFTER the bad prediction; this gives a fail-closed boundary check.

### Futures strategy wiring (#153)

`FuturesStrategyConfig` in `sibyl.config.schema` + loader.py wiring + `create_strategy("futures", ...)` in `sibyl.cli.factory` returning a `TSMOMStrategy` from the TOML `[strategy.futures]` block.

- Config knobs: `enabled_roots`, `lookback_observations` (252 = MoP 2012), `target_vol_annualized` (10%), `max_leverage_per_family`, `max_contracts_per_family`, `base_capital_cents`, `min_signal_magnitude`, `rebalance_cooldown_seconds`, `series_source` ("none" | "parquet"), `beta_hedge_enabled` (no-op today), `beta_hedge_underlying`, `beta_hedge_target_beta`.
- `series_source = "none"` (default) is **boot-smoke mode**: TSMOM has no fetcher → emits no signals → systemd unit deploys "alive but inert" before the parquet pipeline lands. Pattern worth re-using for any future strategy whose data dependency hasn't shipped yet.
- `parquet_series_fetcher.build_parquet_series_fetcher(base_dir)` reads `<ROOT>_continuous.parquet`, returns None when missing, sorts date-ascending.
- `configs/paper_futures.toml` + `deploy/systemd-user/sibyl-paper-futures.service` (mirrors `sibyl-paper-equities.service`).

## Lint gotcha worth carrying forward

PR #150's first push failed CI lint (ruff I001 import sort) on `tests/unit/models/test_feature_schema.py` even though local `ruff check` passed pre-commit. Root cause: the file was lost during a harness branch-flip mid-session and recreated by hand from conversation context — losing the import block's exact ruff-normalized form.

**Lesson**: regenerated files need a full re-lint, not a trust-the-context lint. Always run BOTH `uv run ruff check src/ tests/` and `uv run ruff format --check src/ tests/` against the actual branch's working tree before push, especially after any harness recovery. The fix was a 1-line commit; the cost was one CI cycle.

## Open follow-ups created by this session

| Item | Notes |
|---|---|
| Per-trainer `feature_schema.json` emission | 7 follow-up PRs. Each domain's trainer writes the schema alongside `metadata.json`; each predictor reads + validates at `predict()` startup. Start with crypto — was the original audit F3 trigger. |
| Parquet continuous-series builder | `scripts/build_continuous_series.py` walks IBKR historical-bar parquet → `data/futures/<ROOT>_continuous.parquet`. Flip `series_source = "parquet"` in config when this lands. |
| `EquityIndexBetaHedge` ensemble wiring | Config knob `beta_hedge_enabled` exists but no-ops. Needs ensemble composition: TSMOM emits long/short notional → BetaHedge subtracts SPY beta. |
| `futures` domain plugin | `create_domain_plugin("futures", ...)` routing futures contract IDs to a `FuturesPredictionModel`. Not required for TSMOM (signal-only). |
| Phase B #13/#15/#26 | Deferred strategic items. See auto-memory `project_phase_b_deferred_strategic.md`. |
| Phase B #27-#30 | Operator-only / strategic stance. Skip on planning rounds. See auto-memory `project_phase_b_operator_only_items.md`. |

## Parallel-session open PRs (not from this session)

| PR | Title |
|---|---|
| #149 | ci: integration tests in CI (PR 4 of CI hardening sprint) |
| #151 | chore(domains): migrate NFL/NHL R-ingestion defaults 5544/devdb01 → 5433/sibyl |
| #152 | ci+deploy: nightly + operational hygiene (PR 5 of CI hardening sprint) |

These are from a parallel session (cloud ultraplan / ChatOps lane). Don't touch — let that session merge them on its own cadence.

## Branch hygiene

Local feature branches from prior PR cycles still present. Mine: `feat/feature-schema-json` (#150), `feat/futures-paper-service` (#153). Other ~15 branches are from merged §A-§E PRs and other sessions — safe to delete once upstreams are gone, but no destructive cleanup attempted this session per project rules.

`git stash list` empty. No uncommitted work. Currently on `main` at origin/main.

## Reading order for next session

1. `TODOS.md` "Open — Session 2026-05-16/17 (Phase B §E closeout — PR-E5 + PR-E6)" — punch list with backlinks.
2. Auto-memory `project_2026-05-16_phase_b_e5_e6.md` — design rationale + lint-gotcha.
3. Auto-memory `project_phase_b_deferred_strategic.md` + `project_phase_b_operator_only_items.md` — what's left + what to skip.
4. PR bodies #150 and #153 — full design notes + per-PR follow-up roadmap.

## Next planning round

§E is closed. The natural next sessions:

- **Per-trainer `feature_schema.json` emission** — crypto first (original F3 trigger). Each trainer is small (one extra `write_feature_schema()` call + a predictor-side read at startup). Bundle 2-3 domains per PR.
- **Phase B #15 OCaml IPC writers** — check `gh pr list` first for any in-flight OCaml work from the parallel session before scoping.
- **Phase B #26 per-domain tournament runners** — 4-week project, needs its own scope round.

Phase B punch list is past the substrate-batchable phase. Remaining items are domain-specific or strategic; bundling stops paying.
