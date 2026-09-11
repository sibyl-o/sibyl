# Plan — Economics Settler + Kill-Switch Auto-Recovery + Smoke-Test Cleanup

## Context

The online-learning flywheel was unblocked this session: NHL paper settlements now flow through `PgEventBus` → `AnomalyToTicketSubscriber` → `research_queue` → `lessons` (verified end-to-end with 13 settlements / 4 tickets / Claude-diagnosed lessons). But three follow-ups remain before the loop is robust:

1. **F2 — Economics paper has 275 positions but no settler** (only crypto + NHL settlers exist). The economics trader is the second-largest source of settlement events the flywheel could consume; without it, the loop is starved during periods when NHL games are scarce (post-season, off-season).
2. **F3 — When any paper trader's `KillSwitch` trips**, it stays latched indefinitely (per design: requires manual `reset()`). That's correct for live trading but wrong for paper-mode flywheel feeders — the loop dies the next time crypto or NHL hits a 5% drawdown. Today crypto, economics, and NHL all spent 7–9 days latched, which is what kicked off this whole investigation.
3. **Cleanup** — the Phase-A smoke test on 2026-05-09 left 2 lesson rows referencing the synthetic `smoke_test` domain (ids 1237, 1238). They're harmless but pollute the `lessons` table.

The intended outcome: economics paper settlements feed the flywheel daily, kill switches auto-recover at UTC midnight, and the test residue is gone.

## Scope

**In scope:**
- Economics settler covering `KXCPI` (MoM threshold) and `KXPAYROLLS` (absolute threshold). These are the two contract types with both (a) data already in `MacroDataProvider`'s parquet store, and (b) immediately-settleable positions today (KXCPI-26MAR, KXPAYROLLS-26APR).
- Kill-switch daily reset script + user-scope systemd timer for the 6 paper traders that have a 1:1 service↔state-file mapping (crypto, economics, nhl, mlb, weather, equities).
- Cleanup of 2 leftover smoke-test lesson rows.

**Out of scope (deferred to a focused session):**
- Economics settlers for `KXFEDDECISION` (H/C/I + bps semantics), `KXGDP` (quarterly + annualized %), `KXRATECUTCOUNT` (count over a horizon), `KXFEDCOMBO` (composite). These need careful per-type design and are not blocking the flywheel.
- Settler for paper traders that don't map 1:1 to a service (`paper_harvester_state`, `paper_mm_economics_state`, `paper_vrp_state`, `paper_weather_fx_state`). Daily reset script will skip them with a warning.
- A proper `DrawdownMonitor.reset()` method (currently absent — script will mutate JSON directly, matching the `clear_shutdown_halt.sh` convention).

---

## F2 — Economics settler

### Files to modify
- `src/sibyl/cli/factory.py`
  - Add `_make_economics_settler()` after `_make_nhl_settler` (~line 2727+)
  - Wire into the composed-settler block at line 1755+ (the same change pattern I shipped for NHL)

### Reuse (don't reinvent)
- **`MacroDataProvider`** at `src/sibyl/domains/shared/macro_provider.py:130`
  - Static methods `latest_value(macro, series_id, as_of)` (line 169) and `change_value(macro, series_id, as_of, lookback)` (line 202)
  - TTL-cached parquet at `data/crypto/macro_*.parquet` (yes, awkwardly under `crypto/` — historical artifact)
  - Series we'll use: `CPIAUCSL` (CPI all-items, monthly), `PAYEMS` (nonfarm payrolls, in thousands, monthly)
- **`EconomicsContractParser`** at `src/sibyl/domains/economics/parser.py:135`
  - Returns `meta.extra` with `indicator`, `year`, `month`, `direction` ("above"/"below"), `threshold` (float)
- **Settler interface** — same signature as `_make_crypto_settler` and `_make_nhl_settler`:
  - `(position_ids: set[str]) -> list[tuple[str, bool]]` returning `(contract_id, favorable_outcome)`

### Algorithm

```
load macro = MacroDataProvider().load() once per call
for each cid in position_ids:
    meta = parser.parse(cid)
    if meta is None or meta.contract_type not in ("cpi", "payrolls"):
        continue   # other types deferred

    release_date = _expected_release_date(meta.contract_type, year, month)
    if datetime.now(UTC).date() < release_date:
        continue   # not yet released

    if contract_type == "payrolls":
        actual_thousands = MacroDataProvider.latest_value(macro, "PAYEMS", release_date)
        if actual_thousands is None: continue   # data not yet in parquet
        outcome_yes = (actual_thousands >= threshold) if direction == "above" else (actual_thousands <= threshold)
    elif contract_type == "cpi":
        # MoM% = (curr - prev) / prev * 100
        curr = MacroDataProvider.latest_value(macro, "CPIAUCSL", release_date)
        prev = MacroDataProvider.latest_value(macro, "CPIAUCSL", release_date - 35d)
        if curr is None or prev is None or prev == 0: continue
        mom_pct = (curr - prev) / prev * 100
        outcome_yes = (mom_pct >= threshold) if direction == "above" else (mom_pct <= threshold)

    settlements.append((cid, outcome_yes))
```

### `_expected_release_date()` helper

Hardcoded mapping (no existing helper exists per agent's report):
- `cpi`: 13th of month-after the data month (CPI is published 10th–15th of following month; 13th is the conservative "definitely-released-by" date)
- `payrolls`: first Friday of month-after the data month

Both helpers take `(year, month)` of the data, return `date` of expected release. Both use `datetime.date` from stdlib; no external dependencies.

### Wiring

In `create_live_trader` at `factory.py:1755+`, the composed-settler block:

```python
if paper and "economics" in domain_names:
    settlers.append(_make_economics_settler())
```

(Mirrors the NHL line I added in commit `c3980a03`.)

---

## F3 — Kill-switch daily auto-recovery

### Files to create

- **`scripts/paper_killswitch_daily_reset.sh`** — bash, matches `clear_shutdown_halt.sh` convention (set +e, stderr logging, idempotent, exit 0 always)
- **`deploy/systemd-user/sibyl-paper-killswitch-reset.service`** — Type=oneshot
- **`deploy/systemd-user/sibyl-paper-killswitch-reset.timer`** — daily at 00:05 UTC, Persistent=true, RandomizedDelaySec=120

Note: `deploy/systemd-user/` does NOT currently exist (verified). Creating it as the new convention for user-scope units (the running paper traders are already user-scope per `~/.config/systemd/user/` on gmk).

### Script behavior

For each `data/paper_{domain}_state.json` where domain ∈ {crypto, economics, nhl, mlb, weather, equities}:

```
today_utc = $(date -u +%Y-%m-%d)
ks_triggered = jq '.kill_switch.triggered // false' state.json
ks_day       = jq '.kill_switch.current_day // ""' state.json

if ks_triggered == true AND ks_day < today_utc:
    1. systemctl --user stop sibyl-paper-{domain}.service     # critical: prevent in-memory clobber
    2. wait 2s
    3. jq edit (atomic via tmp + mv):
         .kill_switch.triggered            = false
         .kill_switch.peak_equity_cents    = .kill_switch.current_equity_cents
         .kill_switch.day_start_equity_cents = .kill_switch.current_equity_cents
         .kill_switch.current_day          = today_utc
         .kill_switch.consecutive_errors   = 0
         .drawdown.peak_equity_cents       = .drawdown.current_equity_cents
         .drawdown.max_drawdown_pct        = 0.0
         .drawdown.last_day_equity         = .drawdown.current_equity_cents
    4. systemctl --user start sibyl-paper-{domain}.service
    5. log to stderr: "reset {domain}: was tripped on {old_day}, equity=${val}"
```

Skip silently if:
- State file missing (some traders haven't run yet)
- `kill_switch` key absent (old-style state files)
- Already untripped
- Already on today's day

### Why bash (not Python)
- Matches `clear_shutdown_halt.sh` convention
- No project venv required → script works even if Python env breaks
- jq is already a hard dependency (used everywhere)
- ~50 lines vs ~150 in Python with proper error handling

### systemd timer

```ini
# sibyl-paper-killswitch-reset.timer (user scope)
[Unit]
Description=Daily reset of paper-trader kill switches at UTC day boundary

[Timer]
OnCalendar=*-*-* 00:05:00 UTC
Persistent=true
RandomizedDelaySec=120

[Install]
WantedBy=timers.target
```

```ini
# sibyl-paper-killswitch-reset.service (user scope)
[Unit]
Description=Reset latched paper-trader kill switches at UTC day boundary
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=/home/sibyl/sibyl
ExecStart=/home/sibyl/sibyl/scripts/paper_killswitch_daily_reset.sh
TimeoutStartSec=180
```

### Deploy steps (after commit + push + gmk pull)

```
ssh gmk "
  mkdir -p ~/.config/systemd/user
  cp /home/sibyl/sibyl/deploy/systemd-user/sibyl-paper-killswitch-reset.* ~/.config/systemd/user/
  systemctl --user daemon-reload
  systemctl --user enable --now sibyl-paper-killswitch-reset.timer
"
```

(Future: script the user-unit install in the post-receive hook.)

---

## Smoke-test cleanup

Two lesson rows to delete:
```sql
DELETE FROM lessons WHERE id IN (1237, 1238);
```

Both rows have `summary` referencing the deleted EXPLAIN ticket #329 / #330 (smoke_test domain). The `superseded_by` self-FK doesn't reference them (verified: only newer lessons reference older ones, never the reverse).

This requires the same hook auth I got with "a b c" earlier. One-shot delete.

---

## Verification plan

### F2 (economics settler)

1. **Unit-test the helper locally:**
   ```python
   uv run python -c "
   from sibyl.cli.factory import _make_economics_settler
   settler = _make_economics_settler()
   # KXCPI-26MAR-T0.3 = 'March 2026 CPI MoM ≥ 0.3%?'
   # KXPAYROLLS-26APR-T200 = 'April 2026 payrolls ≥ 200K?'
   print(settler({'KXCPI-26MAR-T0.3', 'KXPAYROLLS-26APR-T200', 'KXFEDDECISION-26MAY-H0'}))
   "
   ```
   Expected: list with up to 2 tuples (CPI + payrolls). FOMC is filtered out (out of scope).

2. **Deploy + restart economics trader on gmk**
3. **Watch `sibyl_events` for new economics-domain rows** within 60s of restart:
   ```sql
   SELECT id, channel, event_type, domain, producer_id, payload->>'contract_id'
   FROM sibyl_events
   WHERE domain = 'economics' AND created_at > now() - interval '5 minutes'
   ORDER BY id DESC;
   ```
   Pass condition: ≥1 row.

4. **Watch `research_queue` for economics tickets:**
   ```sql
   SELECT ticket_id, kind, status, payload->>'contract_id'
   FROM research_queue
   WHERE created_at > now() - interval '5 minutes'
     AND payload->>'contract_id' LIKE 'KXCPI-%' OR payload->>'contract_id' LIKE 'KXPAYROLLS-%';
   ```
   Pass condition: ≥1 row (depends on settlement loss size — needs realized_pnl_cents <= -$10).

### F3 (kill-switch reset)

1. **Test the script locally with a synthetic stuck state file:**
   ```bash
   # Create a fake stuck state in /tmp
   cat > /tmp/paper_test_state.json <<EOF
   {"kill_switch":{"triggered":true,"current_day":"2026-05-01","current_equity_cents":900000,"peak_equity_cents":1000000,"day_start_equity_cents":900000,"consecutive_errors":0},
    "drawdown":{"triggered":true,"current_equity_cents":900000,"peak_equity_cents":1000000,"max_drawdown_pct":0.10,"last_day_equity":900000}}
   EOF
   # Run script with TEST_MODE override
   ```

2. **Manually trigger the timer on gmk and watch for state changes:**
   ```bash
   ssh gmk "systemctl --user start sibyl-paper-killswitch-reset.service && journalctl --user -u sibyl-paper-killswitch-reset -n 20"
   ```
   Pass condition: any latched paper trader gets reset; logs show "reset {domain}".

3. **Verify timer is enabled and scheduled:**
   ```bash
   ssh gmk "systemctl --user list-timers sibyl-paper-killswitch-reset.timer"
   ```
   Pass: NEXT shows tomorrow ~00:05 UTC, LAST shows today's manual run.

### Smoke-test cleanup

1. **Verify rows gone:**
   ```sql
   SELECT count(*) FROM lessons WHERE id IN (1237, 1238);
   ```
   Pass: 0.

---

## Risks & follow-ups

- **F2 data lag**: FRED parquet files are refreshed by `sibyl-ingest-crypto-daily.timer` (07:04 UTC). If a release happened today and parquet hasn't refreshed, settlement is delayed by ≤24h. Acceptable for the flywheel.
- **F2 strike interpretation**: PAYROLLS contracts can have threshold in different units depending on Kalshi listing (raw thousands like 200 vs hundreds-of-thousands). The plan assumes "thousands" per the parser docstring. Will sanity-check against actual position values during verification.
- **F3 race**: The stop→edit→start sequence has a ~3 second window. If a state-checkpoint write is in flight, mv-rename atomicity in jq protects us, but the script must NOT just edit-and-restart (would clobber). The plan stops first.
- **F3 user vs system scope**: The reset timer must be user-scope so it can `systemctl --user stop/start`. This deviates from the `deploy/systemd/` convention but matches reality: the running paper traders are already user-scope on gmk.
- **Future**: Wire `KXFEDDECISION` settler in the next session — needs `DFF` Fed funds rate change semantics + parsing the H/C/I + basis_points encoding. Same template as CPI/payrolls.
- **Future**: A `DrawdownMonitor.reset()` method would let F3's script use Python instead of jq. Not blocking.

---

## Critical paths summary

| Change | File |
|---|---|
| Economics settler | `src/sibyl/cli/factory.py` (new function ~line 2727+, wire at line 1755+) |
| Reset script | `scripts/paper_killswitch_daily_reset.sh` (new) |
| systemd timer | `deploy/systemd-user/sibyl-paper-killswitch-reset.timer` (new) |
| systemd service | `deploy/systemd-user/sibyl-paper-killswitch-reset.service` (new) |
| Smoke cleanup | one-shot SQL DELETE (no file change) |

3 commits planned: F2 settler, F3 script+timer, (cleanup is just SQL).
