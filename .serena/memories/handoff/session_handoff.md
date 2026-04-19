# Session Handoff — 2026-04-18 (Festina loop closure)

## What shipped this session (5 commits, ~3500 LOC, ~135 new tests)

The Festina operating mode (ADR-002) is now closed signals→composite→gate→allocator→broker on paper:

| Commit   | Title                                              | Key files |
|----------|----------------------------------------------------|-----------|
| 8145e2fa | Festina: autofit backfill                          | `trading/festina/{backfill,forward_returns}.py`, migration via JSONB schemaless |
| af25fc4f | Festina: composite-level IC backtest harness       | `backtesting/festina_ic_backtest.py`, `trading/festina/_stats.py`, migration 006 |
| 0fa844b4 | Festina: ConvictionAllocator                       | `trading/festina/allocator.py` (scipy SLSQP, sector-cap-aware feasible x0) |
| 8a83e909 | Festina: paper executor                            | `trading/festina/executor.py`, `cli/festina_cli.py` (`execute` async command) |
| 0d99fa89 | Festina: source_stats persistence + weekly cadence | migration 007, `repo.upsert_source_stats`, `weights --persist-stats`, `deploy/systemd/sibyl-festina-backfill.{service,timer}` |

## Architectural patterns reinforced

- **Pure planner / impure CLI split** is the single most-effective pattern across all 5 commits. Pure: `excess_forward_return`, `composite_rank_ic`, `ConvictionAllocator.allocate`, `plan_orders`. Impure: every CLI command. See memory `feedback_pure_planner_pattern.md` for details.
- **Idempotent JSONL ledger** (`OrderLedger` reused) keyed on `f"festina:run={run_id}:{ticker}:{side}"`. Failed orders NOT recorded so retries actually retry; only successful placements record.
- **Verdict-aware overrides**: EXIT closes regardless of allocator, TRIM actively reduces by 25% (`trim_reduction_factor=0.25`), HOLD/WATCH respects allocator. Reduce-only on sells.
- **Inequality not equality** on gross_exposure constraint — when sector caps make gross unreachable, SLSQP returns success and produces an under-invested feasible plan instead of misleading success=False.

## Code-review catch rate

Code reviewer found Critical or Important bugs in **every commit**. Notable:
- Backfill: frozen dataclass + `object.__setattr__` hack (real type confusion); `_hit_rate` docstring contradicted code
- Backtest: `run_at` not in upsert SET clause → stale denormalized timestamps survive reruns
- Allocator: equality on gross made problem structurally infeasible; reviewer also dismissed his own Critical wrongly (mock-target finding) but the fix-critical/dismiss-noise ratio was high
- Executor: `client.close()` not in try/finally → HTTP pool leak; failed orders to ledger → permanent silent skip

## Loop-test findings (env, not code)

Ran all 4 new commands against the dev DB — all failed identically with "relation festina_runs does not exist". Migrations 004-007 not applied locally. Also: `.env` says port 5433, CLAUDE.md says 5544 (doc drift). New code's CLI error-handling path (red message + exit 1, no traceback) held up cleanly.

## Open structural risks (panel-flagged, NOT YET FIXED)

1. **Operator override mutation is a safety failure** (Gemini-flagged). Per-key idempotency can't catch override changes after partial execute → silently skipped EXIT/TRIM. Warning printed on resume; structural fix (versioned overrides) deferred.
2. **UTC-midnight `observed_at` snap may leak intra-day info** (OpenAI-flagged sleeper risk). Should anchor to market session boundary (16:00 ET close or run timestamp) consistently across backfill + forward-return computation.
3. **No risk safeguards beyond per-name max_position**. No max-orders/day, no drawdown circuit breaker, no cash-awareness recheck against actual broker P&L.
4. **`--live` confirm-prompt path never exercised** against real Public.com. Only one test exists (rejecting the prompt).
5. **No E2E smoke** in CI — first dry-run against real infra surfaced systemic failure (missing migrations) that should have been caught pre-merge.

## Highest-leverage next move (panel split)

- **OpenAI**: ship E2E smoke + auto-migrate in CI. Bootstrap codified. Can't safety-test without runnable loop.
- **Gemini**: fix override mutation first. Safety integrity > infra polish.
- **Synthesis**: do OpenAI's first (1-2 commits — bootstrap + E2E smoke), then immediately fix override gap with the new test infra in place to verify it.

## Other deferred (lower priority)

- v8c diagnostic — currently underperforms v7 (IC 0.111 vs 0.139). Pure research task.
- `_SECTOR_MAP` is private (`_` prefix) but read by Festina CLI/allocator. Should promote to public name.
- Migration runner / seed CLI — needed before E2E smoke can be deterministic.

## Tests

- All 5 commits clean (combined 24 new tests just for executor, +3 for persistence, etc.)
- Same 7 pre-existing unit-test failures unrelated to Festina (equities ingestion env-dependent, HAR model numerical, polymarket wallet) — accumulated baseline, not regressions.
- `uv run pytest tests/unit/cli/test_festina_cli.py tests/unit/trading/festina/ -q` → 107 passed
- Full suite: ~16,170 passed, 7 pre-existing failed.
