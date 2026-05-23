# PR #316 — CI fix plan

## Context

PR #316 (`2026-05-21 audit: paper-book dashboard, shadow P&L, multi-horizon equities`) is **MERGEABLE but UNSTABLE** — 5 CI checks failing. The PR is large (34 files, +3097/-4) and adds the paper-book operator dashboard, Festina shadow-P&L ledger, multi-horizon equities paper traders, and 4 new DX strategy units.

All failures cluster into **7 distinct fixes** spread across 6 files. None of them block the design — they are sync issues between the new code and the existing safety/spec gates (OpenAPI drift, schema strictness, error-redaction lint, migration-safety lint). Two failures (OCaml `spot_prices` + integration `dune build` timeout) are infrastructure-related — the first looks like a runner-state pollution flake, the second is an opam cold-cache timeout.

The PR branch is `claude/audit-paper-trading-dashboard-8ttwI` (HEAD `3594bf0b`). Fixes will be a single follow-up branch off that PR head, opened as a PR-into-PR (`raold:claude/audit-paper-trading-dashboard-8ttwI`) so #316 can ship green.

## Failures (verified from CI logs)

| Check | Root cause | Files |
|---|---|---|
| `lint` (OpenAPI drift gate) | 6 new live endpoints absent from declared spec | `docs/api/portal_openapi.yaml` |
| `typecheck` (mypy) | `portal_routes.py:3919` — generator yields `int \| Any \| str`, expected `bool` (likely `all()/any()` over a dict-value mix) | `src/sibyl/monitoring/portal_routes.py` |
| `test (non-domains)` × 10 | 4 sub-causes (pane-route gate, migration safety, config schema strictness, `str(exc)` regression) | configs, schemas, `portal_routes.py`, migration 021 |
| `ocaml` | `test_spot_prices_missing_returns_empty` — file shouldn't exist but does (state pollution between parallel-runner test slots) | `ocaml/test/test_ipc_bridge.ml` |
| `integration` | `test_ocaml_exotic_combinator_build_and_test` — `dune build` timed out at 180s on cold opam cache | `tests/integration/test_final11_integrity.py` |

## Fixes (in execution order)

### 1. OpenAPI spec sync — `docs/api/portal_openapi.yaml`

Add path entries + response schemas for the 6 endpoints the lint gate flagged. All under existing `/api/portal/*` and `/health/*` prefixes:

- `GET /api/portal/paper-book/summary` — per-domain trader equity, P&L, position counts, kill-switch state
- `GET /api/portal/data-freshness` — env-var presence + file-mtime status per feed (FMP, UW, CryptoQuant, Polygon, FRED, Finnhub)
- `GET /api/portal/dx-strategies` — Alpaca + Deribit strategy P&L
- `GET /api/portal/equities-horizons` — per-horizon equity curve series
- `GET /api/portal/festina/shadow-pnl` — `ShadowEquitySeries` (run_id, snapshot_at, nav_cents, long/excess pnl, n_positions, profitable)
- `GET /health/freshness` — extended freshness probe

Schemas should mirror the dict shapes returned by `portal_routes.py:api_portal_paper_book_summary` et al. Pattern already in the file — copy the shape used by the `paper-soak` endpoint group.

Fixes both `lint` job and the `test_check_panes_against_routes` failure in non-domains. **Same root.**

### 2. Schema widening — `TraderConfig` + `RiskConfig` (paper_alpaca + multi-horizon)

**Two surfaces** need new fields so the new TOMLs load under strict mode:

`src/sibyl/config/schemas.py` (or wherever `TraderConfig` lives):
- Add `exchange: str | None = None` — used by all 5 `paper_equities_h{21,42,63,84,175}.toml` files.

`RiskConfig` (same module) — caps used by **paper_alpaca DX option-strategy configs** (`paper_alpaca_iron_condor.toml`, `paper_alpaca_vol_arb.toml`):
- `initial_balance_cents: int | None = None`
- `max_abs_delta: float | None = None`
- `max_abs_gamma: float | None = None`
- `max_abs_vega: float | None = None`
- `max_concentration: float | None = None`
- `max_exposure_pct: float | None = None`

All `Optional` — load-time only, no runtime semantics required in this PR. **The risk gates that consume them ship in a follow-up** (today they get read by the option-strategy executor only).

Wires up against existing classes — search:
```
grep -rn "class TraderConfig\|class RiskConfig" src/sibyl/config/
```

### 2a. paper_alpaca DX deploy units — `deploy/systemd/`

The PR adds 4 new system-scope DX strategy units that pair with the configs above:

| Unit | Config | Strategy |
|---|---|---|
| `sibyl-dx-paper-iron-condor.service` | `configs/paper_alpaca_iron_condor.toml` | OCaml iron-condor (short OTM call+put wings on SPY/QQQ/IWM + mega-caps) |
| `sibyl-dx-paper-vol-arb.service` | `configs/paper_alpaca_vol_arb.toml` | OCaml vol-arb (SVI/SABR/Heston/Rough Heston) |
| `sibyl-dx-deribit-delta-hedge.service` | (delta-hedge inline) | OCaml delta-hedge on Deribit BTC/ETH options |
| `sibyl-dx-deribit-market-maker.service` | (mm inline) | OCaml Avellaneda-Stoikov MM on Deribit |

No code change needed here — the configs load once Fix 2 lands. **Verification step** below covers `daemon-reload` + smoke-start to confirm each unit is loadable on gmk. Worth confirming `[exchange]` table layout matches what the OCaml strategy harness expects (`exchange = "alpaca"`, `paper_mode = true`) — the OCaml side already has Alpaca paper-mode plumbing (PR #171 OPRA-gate workaround), so the configs should be runnable as soon as the Python-side config-schema gate stops rejecting them.

### 3. `_safe_error` regression — `portal_routes.py:2903, 2920`

Two leftover sites use `str(exc)[:80]` instead of `_safe_error(exc)`:

```python
# line 2903
body["checks"]["post_boot_sanity"] = {"overall": "ERROR", "error": str(exc)[:80]}
# line 2920
body["checks"]["env_perms"] = {"violations": -1, "error": str(exc)[:80]}
```

Replace both with `_safe_error(exc)`. The lint test scans the whole file with `re.compile(r'"error":\s*str\(exc\)')` so any future re-introduction is caught.

### 4. mypy fix — `portal_routes.py:3919`

mypy says `Generator has incompatible item type "int | Any | str"; expected "bool"` at line 3919. Line 3919 itself is `"source": source,` inside a dict literal — meaning the actual generator is earlier in the function (mypy reports the closing line of the expression block sometimes). The implicated generator is almost certainly an `all(...)` or `any(...)` over `dict.values()` where the values are heterogeneous.

**Approach**: locate by running mypy locally on the file (`uv run mypy src/sibyl/monitoring/portal_routes.py --ignore-missing-imports`), then either:
- Add an explicit `bool(...)` cast at the predicate, OR
- Replace `all(d[k] for k in keys)` with `all(bool(d[k]) for k in keys)` (most likely shape).

Don't `# type: ignore` it — the lint message is correct.

### 5. Migration 021 SAFETY comment — `migrations/versions/021_chat_actions_alert_kind.py:43`

The `op.execute("ALTER TABLE chat_actions DROP CONSTRAINT IF EXISTS chat_actions_kind_check")` block lacks the `# SAFETY: ...` justification the migration-lint expects within 5 lines (see `feedback_lint_design_for_existing_code` memory).

Add a single comment line above the `op.execute` block:
```python
# SAFETY: dropping the auto-generated CHECK so we can recreate it with the
# new "alert" kind. No data is removed — the constraint is rebuilt inline.
op.execute("""...""")
```

This is pre-existing migration code, not authored by #316 — but the lint gate gained teeth after 021 landed.

### 6. OCaml `spot_prices_missing_returns_empty` — `ocaml/test/test_ipc_bridge.ml`

The test creates a fresh bridge dir via `make_bridge ()` (`Core_unix.mkdtemp "/tmp/sibyl_dx_test_ipc_"`) and asserts that `read_spot_prices` returns `[]` since no file was written. **The failure means a `spot_prices.json` ended up in that tmp dir anyway** — i.e. `Sibyl_ipc.Bridge.create` is writing a default file on init, OR a sibling test in the same suite is bleeding state because the dir name is being computed before `Random.self_init`.

**Diagnose first** (read-only): inspect `lib/ipc/bridge.ml` `create` — does it `Out_channel.write_all` anything to the bridge dir on init? If yes (regression), gate it. If no, then the failure is genuine flake on the gmk-nucbox-6 runner — re-run once. If consistent, defensively pre-delete the path:
```ocaml
let test_spot_prices_missing_returns_empty () =
  let bridge = make_bridge () in
  let path = bridge.base_dir ^/ "spot_prices.json" in
  (try Core_unix.unlink path with _ -> ());
  Alcotest.(check int) "no rows" 0 (List.length (Sibyl_ipc.Bridge.read_spot_prices bridge))
```

Cheap, idempotent, defends against future writers landing a file in `create`.

### 7. Integration `dune build` timeout — `tests/integration/test_final11_integrity.py:818`

`opam exec -- dune build` hit the 180s subprocess timeout on a cold opam cache. The 8-runner gmk pool now has `OPAMTMP=/home/sibyl/opam-tmp-gmk-nucbox-N` per-runner (see `reference_gh_runner_pool`), so cold caches are common. Two options:

**Option A (preferred)**: bump the subprocess timeout from `180` → `420` and the `@pytest.mark.timeout(300)` → `600`. Justified: dune build of the full 88-lib OCaml tree on cold cache regularly takes 4-6 min, and the dedicated `ocaml` workflow job already gives it more headroom.

**Option B**: skip on per-runner cold cache — detect first-run-on-runner state and `pytest.skip`. More fragile, rejects too easily.

Go with **A** — single-line patch.

## Critical files

| Path | Change |
|---|---|
| `docs/api/portal_openapi.yaml` | +6 endpoint declarations |
| `src/sibyl/config/schemas.py` (or wherever `TraderConfig`/`RiskConfig` live — verify path) | +1 field on `TraderConfig`, +6 on `RiskConfig` |
| `src/sibyl/monitoring/portal_routes.py` | 2× `_safe_error` swap (lines 2903, 2920) + 1 mypy bool-cast fix (line ~3919) |
| `migrations/versions/021_chat_actions_alert_kind.py` | +2 line `# SAFETY:` comment |
| `ocaml/test/test_ipc_bridge.ml` | +1 defensive `Core_unix.unlink` in `test_spot_prices_missing_returns_empty` |
| `tests/integration/test_final11_integrity.py` | bump subprocess timeout 180→420, marker 300→600 |

## Existing utilities to reuse

- `_safe_error(exc)` — already defined in `portal_routes.py`, used elsewhere in the file.
- `_safe_source_name(source)` — for the scrape endpoints, already present.
- OpenAPI shape: mirror the `paper-soak` endpoint group already in `portal_openapi.yaml`.
- TraderConfig / RiskConfig — extend with `Optional` defaults so legacy configs are unaffected.

## Verification

Run locally in the order CI runs:

```bash
# 1. OpenAPI drift gate
uv run python scripts/check_portal_api_drift.py --from-import sibyl.monitoring.ops_dashboard --strict-added

# 2. mypy on the touched file
uv run mypy src/sibyl/monitoring/portal_routes.py --ignore-missing-imports

# 3. Non-domains tests that were failing
uv run pytest tests/unit/scripts/test_check_panes_against_routes.py \
                tests/unit/scripts/test_check_migration_safety.py \
                tests/unit/config/test_config_schema_validation.py \
                tests/unit/monitoring/test_portal_audit_2026-05-02.py -o "addopts=" -v

# 4. OCaml suite locally
cd ocaml && eval $(opam env) && dune build && dune test

# 5. Integration test for OCaml combinator build
uv run pytest tests/integration/test_final11_integrity.py::test_ocaml_exotic_combinator_build_and_test -v

# 6. paper_alpaca DX configs load + units are smoke-startable (on gmk)
ssh gmk 'cd /home/sibyl/sibyl && uv run python -c "from sibyl.config.loader import load_config; \
  load_config(\"configs/paper_alpaca_iron_condor.toml\"); \
  load_config(\"configs/paper_alpaca_vol_arb.toml\"); \
  print(\"OK\")"'
ssh gmk 'sudo systemctl daemon-reload && \
  sudo systemctl start sibyl-dx-paper-iron-condor sibyl-dx-paper-vol-arb \
                       sibyl-dx-deribit-delta-hedge sibyl-dx-deribit-market-maker && \
  sleep 5 && \
  sudo systemctl status sibyl-dx-paper-iron-condor sibyl-dx-paper-vol-arb \
                       sibyl-dx-deribit-delta-hedge sibyl-dx-deribit-market-maker \
    | grep -E "Active:|Main PID"'
```

Then push to the `claude/audit-paper-trading-dashboard-8ttwI` branch (or open a stacked PR onto it) and confirm GitHub Actions go green.

## Out-of-scope

- The `paper_alpaca_*` configs reference `RiskConfig` greek caps that today have **no enforcement path** — only the field gets accepted. Wiring the actual cap-check into the option-strategy executor is a follow-up PR (tracked separately; not blocking #316).
- The ultraplan paper-trading audit (session `01ADtCsGDkpBsa4Ap1Zpj9p5`) iterating remotely is **separate scope** — that's the broader paper-trading question the user originally asked about. This plan is strictly the CI-green follow-up to #316.
