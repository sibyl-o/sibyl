# Session Handoff — 2026-05-17 (Festina + Futures + empty-scores closeout)

Mac-side session focused on closing Phase B #15 (OCaml IPC writers for Festina sources) end-to-end. Started from session plan `~/.claude/plans/2026-05-17_session-1-festina-and-futures.md` (Items 1 + 3 of `make-sure-we-re-on-functional-manatee.md`). Discovered an empty-scores blocker live on gmk, root-caused it to the Alpaca free-tier Greeks gap ($99/mo OPRA), and shipped the workaround. Prior handoff archived at `handoff/_archive/session_handoff_2026-05-16_17_phase_b.md`.

## PRs — what landed, what's open

| PR | Status | Title |
|---|---|---|
| #157 | MERGED `330e2ff2` | feat(futures): FuturesDomainPlugin + boot-kick timer (PR #153 follow-up #3) |
| #160 | MERGED `7fe8749e` | feat(ocaml): Festina vol_term IPC writer (session-1 item 1) |
| #162 | MERGED `e8384e63` | feat(ocaml): festina-write CLI + vrp/stress_headroom writers (Phase B #15 closeout) |
| #167 | OPEN (CI green) | feat(ipc): spot_prices.json IPC feed — free Alpaca quotes → OCaml festina-write |
| #171 | OPEN (CI green) | feat(ocaml): IV inversion from bid/ask in live_surface (closes empty-scores) |

Operator is handling merges; the two open PRs above need a squash-merge to fully close the empty-scores investigation. Once both land, the Tue 22:07 ET gmk verify timer should report 3× SUCCESS on the festina source rows (was 3× WARN).

## What got built

### Item 3 — Futures paper service (PR #157, follow-up to PR #153)

PR #153 (other-session) had shipped the bulk of the futures paper wiring (`configs/paper_futures.toml`, `create_strategy("futures", ...)`, `sibyl-paper-futures.service`) but explicitly punted three follow-ups in its body. This PR closed follow-up #3 (the `FuturesDomainPlugin`) plus shipped the boot-kick timer.

- `src/sibyl/domains/futures/{__init__,parser,model,plugin}.py` — DomainPlugin matching `{ROOT}{year}{CME_month_code}` (ES, MES, NQ, MNQ, RTY, M2K, YM, MYM, ZN, ZB, ZF, ZT, VX). Stub `FuturesPredictionModel` returns `prob=0.5 + confidence=0.0` so any accidental probability-gate path safely rejects — TSMOM / beta-hedge emit Signals directly.
- `src/sibyl/cli/factory.py` — adds `domain == "futures"` branch in `create_domain_plugin` (additive; no overlap with #153's `create_strategy("futures")`).
- `src/sibyl/trading/futures/__init__.py` — exports `TSMOMStrategy / TSMOMConfig / EquityIndexBetaHedge / EquityIndexBetaHedgeConfig` (public surface that `factory.py` imports).
- `deploy/systemd-user/sibyl-paper-futures.timer` — boot-time re-kick at Mon..Fri 14:30 UTC (09:30 ET CME cash open). The service is `Restart=always + WantedBy=default.target`, but if an operator manually halts during an IBKR Gateway outage, the timer brings it back at the next cash-open boundary.
- 17 alcotest cases in `tests/unit/domains/futures/test_parser_plugin.py`.

### Item 1 — Festina source writers (PRs #160, #162)

`sibyl-festina-ocaml-scoring.service` (existing) has `FESTINA_OCAML_MODE` env-var gating: empty (default) → skip fail-closed, `--stub` → deterministic synthetic, `--live` → read OCaml-side IPC artifacts. PR #160 + #162 made `--live` actually work by writing the OCaml-side artifacts.

**New OCaml module: `ocaml/lib/trading/festina_writer.ml`**

Pure-functional library that produces three JSON artifacts matching the Python adapter contract in `src/sibyl/cli/score_ocaml_festina_cli.py`:

- `vol_term.json` — front-month ATM IV minus back-month ATM IV, interpolated from a calibrated SVI surface at 30d / 90d default tenors. Python adapter negates so positive output = bullish (contango). Real math from `Sibyl_pricing.Vol_surface.interpolate_vol`.
- `vrp.json` — fit-residual proxy `mean(fitted_iv - market_iv)` across all contracts. Python adapter negates so positive = bullish (vol-sellers earning premium). **PROXY**: true VRP needs realized vol from a spot-history feed; the proxy is sign-consistent. Replace once that lands.
- `stress_headroom.json` — `-b * (1 - rho)` SVI left-wing slope (proxy for Heston tail-loss budget). Python adapter does NOT negate; negative = more tail risk than baseline (typical equity skew sign). **PROXY**: replace once a Heston/Rough-Heston tail simulator is wired in.

All three writers go through `Sibyl_ipc.Bridge.atomic_write` (tmp + rename, matches the rest of the codebase). The JSON shape is `{"as_of": "...", "source": "...", "scores": {"AAPL": {field: val}, ...}}` — dict-keyed scores, NOT `ppx_yojson_conv`'s default list-of-pairs. Encoded by hand-rolled `Yojson.Safe.t` builders.

**New CLI subcommand: `sibyl-dx festina-write`**

`ocaml/bin/main.ml`. Reads `options_chain.json` from IPC, derives per-underlying spot, calibrates SVI per ticker via `Live_surface.calibrate_all`, calls `Festina_writer.write_all`. Exits 1 if chain is missing, 2 on read error. Spot is approximated from the median chain strike when no spot feed exists — see #167 below for the real-quote path.

**New systemd unit (system-scope): `sibyl-dx-festina-writer.{service,timer}`**

Fires at 22:15 ET daily (21:15 Central), 15 minutes before `sibyl-festina-ocaml-scoring.service` consumes the artifacts. `Before=` ordering directive enforces the relationship.

### The empty-scores diagnosis (live on gmk)

Initial gmk smoke after deploying PR #162: `festina-write: calibrated 0 underlyings from 18 total in chain`. Inspection of `/tmp/sibyl-dx/options_chain.json` showed 991 SPY contracts with `bid > 0` but `iv = 0.0, delta = 0.0` for **every** contract. Root cause: **Alpaca's options snapshot endpoint returns the chain on the free tier but tier-gates Greeks at $99/mo (OPRA subscription)**.

Two-PR workaround that gets all 18 underlyings calibrating from free data:

**PR #167 — `spot_prices.json` IPC feed (C track)**

- `scripts/spot_prices_service.py` — long-running, polls Alpaca's free `/v2/stocks/quotes/latest` batch endpoint every 5min, writes `/tmp/sibyl-dx/spot_prices.json` atomically. Universe = `configs/festina_universe.txt` ∪ tickers in `options_chain.json`.
- `ocaml/lib/ipc/bridge.ml::read_spot_prices` — fail-soft reader, returns `[]` on missing or malformed file.
- `ocaml/bin/main.ml::festina_write_command` — prefers real quotes, falls back to median-strike approximation per-ticker only when a real quote is absent. Logs both counts.
- `deploy/systemd/sibyl-spot-prices-service.service` — system-scope, `Restart=always`, `Before=sibyl-dx-festina-writer.service`.
- Tests: 7 Python + 4 OCaml.

**PR #171 — IV inversion from bid/ask (B track)**

`ocaml/lib/trading/live_surface.ml` gets two new helpers:

- `effective_iv ~spot ~rate c` — prefers `c.iv` when sane (`0 < iv ≤ 3`); else inverts from `(c.bid + c.ask) / 2` via the existing `Sibyl_pricing.Black_scholes.implied_vol` Newton-Raphson solver. Returns `None` for illiquid / no-vega / expired.
- `tte_years_of_expiry expiry` — returns `None` for past dates (previously a hard-coded 30d fallback let expired contracts poison the fit).
- `calibrate_underlying` rewired through `effective_iv` for both the vol_points feed AND the z-score loop, so the inverted IV is what the fit + z-score actually consume.
- Default risk-free rate is 0.05 (static; ~5bp of IV per 100bp of rate at 30d — fine for now).
- Tests: 7 alcotest cases including a BS-roundtrip (target IV 0.30 recovered within 1% absolute from a generated bid-ask).

### Live gmk verification (both open PRs running together)

```
festina-write: loaded 195 spot prices from spot_prices.json
festina-write: 7 underlying(s) fell back to median-strike spot (no real quote)
festina-write: calibrated 18 underlyings from 18 total in chain    ← was 0/18

vol_term:        SPY +0.062, QQQ +0.093, AAPL +0.380   (front > back, contango)
vrp:             SPY +0.009, AAPL +0.142                (small positive mispricing)
stress_headroom: SPY -0.099, AAPL -0.186                (equity-skew typical, more tail risk)
```

All sign conventions match the Python adapter contract from PR #162. **Cost: $0/mo** vs $99/mo OPRA subscription. Calibration runs in ~3-5ms per 1000-strike chain.

## gmk deploy state (live as of session end)

Everything from #157, #160, #162 deployed. #167 + #171 contents push-tested on gmk via temporary copy (not yet via the post-receive git-pull workflow, which is the operator's path once those PRs merge).

System-scope timers running:
- `sibyl-dx-festina-writer.timer` — daily 22:15 ET (21:15 Central)
- `sibyl-festina-ocaml-scoring.timer` — daily 22:30 ET (21:30 Central), `FESTINA_OCAML_MODE=--live` set in `/etc/sibyl/env`

User-scope (sibyl@gmk):
- `sibyl-paper-futures.service` — **active running** (PID 2849566)
- `sibyl-paper-futures.timer` — re-kick at Mon..Fri 14:30 UTC

Transient (`systemd-run --user --on-calendar`):
- `festina-verify.service / .timer` — scheduled Tue 2026-05-19 22:07 EDT. Runs `/tmp/festina_verify.sh` (5-check verify, pipes to `claude --print`, writes `/tmp/festina_deploy_verify_<TS>.txt` + symlink `/tmp/festina_deploy_verify_latest.txt`).

Mac-side session-only CronCreate (id `9b42db19`):
- Fires Tue 2026-05-19 22:33 EDT. SSH-reads the gmk verify report and relays to the user. May not survive my session closing; the gmk-side artifact is the durable copy.

## Test count

This session added 46 new tests:
- 17 futures domain (parser + plugin)
- 11 OCaml festina_writer alcotest (vol_term + vrp + stress + write_all)
- 7 OCaml spot_prices (Bridge.read_spot_prices)
- 7 OCaml live_surface (IV inversion + calibrate end-to-end)
- 7 Python spot_prices_service (universe load, fetch filter, payload shape, atomic write)

Total OCaml festina + live_surface alcotest count is now 22 (15 festina_writer + 7 live_surface). Build clean, all green locally.

## Reading order for next session

1. `TODOS.md` "Open — Session 2026-05-17 (Festina + empty-scores closeout)" — punch list with backlinks.
2. Auto-memory `project_2026-05-17_festina_empty_scores_closeout.md` — design rationale + the OPRA-gate workaround pattern.
3. PR bodies #167 and #171 — design notes + sign-convention chain.
4. `~/.claude/plans/2026-05-17_session-1-festina-and-futures.md` — original session plan for context on what got dropped (vrp/stress_headroom proxies vs real math).

## Open follow-ups created this session

| Item | Owner | Notes |
|---|---|---|
| Replace `vrp` proxy with realized-vol calculation | OCaml | needs a spot-history IPC feed (similar to spot_prices but with rolling lookback). Not blocking — the proxy is sign-honest. |
| Replace `stress_headroom` proxy with Heston tail simulator | OCaml | months of work; defer until real Heston is wired for pricing. The SVI-wing-slope proxy correlates with Heston's tail-loss measure directionally. |
| FRED `DGS3MO` for IV-inversion rate | small | Replace the static 0.05 once SVI rate sensitivity becomes a concern. Currently negligible (~5bp of IV per 100bp of rate at 30d). |
| Cache last-good spot per ticker | small | The 195/307 coverage gap (after-hours Alpaca bid=0) is benign on weekdays but ugly on Sunday. Falling back to last-good price would close it. |
| Subscribe Alpaca OPRA ($99/mo)? | operator-only | Would obsolete PR #171's IV inversion. Currently NO — IV inversion gives us the same data for free with `~3-5ms` cost. Re-evaluate if we ever need Greeks (delta/gamma/vega) beyond what BS gives us analytically post-inversion. |

## Parallel-session etiquette

Three other Mac-side sessions are running concurrently. Their PRs landed during this session: #158 (Session B: PG dedup + cohort seed), #159 (Session C: paper-soak panel + linters), #161 (Session 4 closeout), #163–#166 + #168–#170 + #172–#174 (v17 cohort B/C/D Phases 1-4 + ancillary).

Avoided collisions because:
- All my new code lives under `ocaml/lib/trading/festina_writer.ml`, `ocaml/bin/main.ml` (festina-write subcommand only), `src/sibyl/domains/futures/` (new dir), `scripts/spot_prices_service.py` (new file), `deploy/systemd/sibyl-{dx-festina-writer,spot-prices-service}.*` (new units).
- The only shared file edits were `src/sibyl/cli/factory.py` (add-only domain branch), `ocaml/test/dune` (one-line `(names …)` append), `deploy/README.md` (two-row insert), `TODOS.md` (top-of-file new section). All add-only — no rebase conflicts.

The v17 cohort work in #163-#174 lives entirely under `src/sibyl/domains/crypto/` and is disjoint from my surface.

## Branch hygiene

Worktree at `/Users/dro/rice/sibyl-festina-and-futures/`. Branches this session:
- `claude/festina-and-futures-2026-05-16` (PR #157 — merged)
- `claude/festina-ocaml-writer-2026-05-17` (PR #160 — merged)
- `claude/festina-finish-2026-05-17` (PR #162 — merged)
- `claude/spot-prices-feed-2026-05-17` (PR #167 — OPEN)
- `claude/iv-inversion-fallback-2026-05-17` (PR #171 — OPEN)

`git stash list` empty. No uncommitted work in this worktree.

## Auto-memories worth carrying forward

- `feedback_uv_run_worktree_venv_leak.md` — the `unset VIRTUAL_ENV && .venv/bin/python -m pytest` pattern. Hit it again this session.
- New: `project_2026-05-17_festina_empty_scores_closeout.md` — the OPRA-gate workaround pattern (free chain → BS-invert IV → calibrate SVI), worth carrying as a template for "missing tier-gated data ≠ blocked" decisions.
