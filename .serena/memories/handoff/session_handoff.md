# Session Handoff — 2026-04-19 (GMK deploy + Festina automation + dx-paper diagnosis)

## What shipped this session (4 commits, dashboard live)

### Commits on main
- `c00f34cc` Dashboard: `/api/options/status` reflects actual proxy_mode (was hardcoded "dry-run", now inspects systemctl ExecStart for `--no-dry-run`; also exposes `service_active`)
- `077bee2c` Dashboard HTML: surface `service_active` + color-code proxy_mode (green=live, yellow=dry-run, dim=unknown)
- `c39327a0` Sync: Festina loop closure docs + Serena memories + paper VRP state
- `3402d7e1` Artifacts: equities v5/v8 training experiments + festina v7 bootstrap

### Deployed live
- Dashboard (https://sibyl.oldham.io) restarted on GMK with new HTML — verified `service_active`, color-coded mode block render in browser-served markup. Bypassed git pull (GMK has accumulated untracked state) by `scp`'ing `ops_dashboard.py` + `dashboard.html` directly, then `systemctl --user restart sibyl-dashboard`.

## Diagnosis findings (no code changes, but high signal)

### Why dx-paper shows 0 Alpaca orders (root cause)
**`/tmp/sibyl-dx/halt.json` is stuck `"halted": true`** from a prior `"shutdown: user shutdown"` set 2026-04-19T15:42:40Z. Each new dx-paper process inherits the halt across restart and aborts every cycle — heartbeat is fresh but `total_cycles=0`, `total_orders=0`. Operator-only fix (permission system blocked Claude from clearing kill-switch state autonomously, correctly):
```bash
ssh gmk
cat > /tmp/sibyl-dx/halt.json << 'EOF'
{"halted": false, "reason": "", "source": "", "halted_at": null}
EOF
systemctl --user restart sibyl-dx-paper
```

### Initial misdiagnoses I had to walk back
1. Thought dx-paper config wasn't promoted to mega-cap on GMK — actually it IS (verified by reading file on GMK)
2. Thought Python writer's `"type"` JSON key didn't match OCaml's `c.contract_type` — actually `message.ml:159` has `[@key "type"]` annotation that maps it correctly
3. Thought IV-rank gate was filtering everything — actually 5 tickers (AXON, BRO, CHD, FOXA, VRSK) pass the gate with 44 candidate puts in delta range. Plenty of opportunities once halt is cleared.

### Other quirks (not blockers)
- OCaml dx-paper logs `"instruments": ["SPY-PERP","QQQ-PERP",...]` — appends `-PERP` suffix to equity tickers, leftover from crypto perp futures origin code. Doesn't affect filter logic since CSP strategy iterates IPC `market_data` not config.
- `options_data_service.py` reads tickers from `paper_equities_state.json` (current value-portfolio holdings — AXON/BR/BRO/etc.) rather than dx-paper config. Universe drift by design — not a bug.
- `conviction_min = 0.60` config field in `csp_strategy.ml:31` exists but isn't checked in the filter loop — misleading comment in config.

## Persistent operational debt (carried from prior session)

- GMK `git pull` is blocked: many accumulated local files conflict with incoming commits (model artifacts in `models/{nhl_v2,mlb_v3,crypto_v15,equities_v11,...}/`, modified configs, scripts). Need a deliberate consolidation pass — either commit GMK state back, or audit + delete duplicates. Currently `scp` is the only safe deploy path for individual files.
- `paper_alpaca_delta_hedge.toml` (M) and `paper_equities.toml` (M) on GMK have local changes from operator that aren't on main. Both stashed and restored during this session's deploy.
- 12 GitHub Dependabot vulnerabilities (3 high, 6 moderate, 3 low) — never addressed.

## Open structural risks (carried from 2026-04-18 handoff, still NOT fixed)

1. Operator override mutation safety failure (Gemini-flagged)
2. UTC-midnight `observed_at` snap may leak intra-day info (OpenAI-flagged)
3. Risk safeguards beyond per-name max_position (FestinaRiskGate planned but not landed)
4. `--live` confirm-prompt path never exercised against real Public.com
5. No E2E smoke in CI

## Highest-leverage next move

1. **Operator clears `halt.json` on GMK** — single command, unblocks the entire dx-paper experiment that's been the goal of last 3 sessions
2. **Halt-clear-on-shutdown-source heuristic** — if the halt reason starts with `"shutdown: "`, treat it as expired and clear on next start. Prevents this exact deadlock pattern. ~5 LOC change in OCaml startup.
3. **GMK state consolidation** — survey untracked files, decide commit-vs-delete per group, restore clean `git pull` flow

## Tests

- No new unit tests added this session
- All 5 commits in 2026-04-18 batch still green
- Test count: ~16,233 collected, 299 deselected (integration), 7 pre-existing baseline failures
