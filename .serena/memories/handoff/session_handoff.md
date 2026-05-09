# Session Handoff — 2026-05-09 (flywheel completion + ingest hardening)

## Context

Single-day push that closed the online-learning flywheel for paper-mode prediction-market domains and silenced months of accumulated data-ingest noise. Anchoring goal was "verify the online-learning flywheel is actually moving" — found it dead for 9 days and traced through a chain of starvation: kill switches latched → no fills → no settlements → no events → no tickets → no lessons.

14 commits on origin/main from this session. 1 zombie process killed on gmk (was racing systemd-managed crypto trader's checkpoint writes).

## What shipped — by workstream

### Online-learning flywheel completion
- **`c3980a03`** + **`e036919c`** — `_make_nhl_settler` resolves moneyline contracts vs `nhl_games` final scores. Composes alongside crypto via list-of-callables. (Initial commit used `database.cursor()` which doesn't exist on `SibylDatabase`; fix uses `fetch_one`.)
- **`4d3c2cfd`** — `_make_economics_settler` for KXCPI (MoM via CPIAUCSL change_value) + KXPAYROLLS (absolute via PAYEMS change_value). Hardcoded release-date helpers (CPI: 13th of month-after, payrolls: first Friday of month-after). Freshness guard: only settle if FRED parquet has data dated ≥ contract month — prevents settling against stale data.
- **`c3124752`** — `_make_economics_settler` extension for KXFEDDECISION 5-way partition. Decoded ticker semantics from live Kalshi titles: H0=hold, H25=+25 exact, H26=+>25, C25=-25 exact, C26=<-25. Parser docstring at `parser.py:109` was wrong ("digit × 25 = bps"). Settler bypasses `parser.basis_points` by re-parsing contract_id directly. Hardcoded 2026/2027 FOMC calendar; uses DFF before/after meeting rounded to nearest 25bps.
- **`84786f9f`** — SettlementEvent.domain fallback. Was: 44/81 historical settlement events had empty domain (orphaned positions, no `_signal_registry` entry) → AnomalyToTicketSubscriber silently dropped them. Fix: LiveTrader gains `_domain_registry` set by `factory._wire_optional_modules`; `_settle_expired` falls back to `registry.get_plugin(contract_id).name`.

### Daily kill-switch auto-recovery
- **`ff4d2329`** — first-pass: bash script + user-scope systemd timer. Then **`3817e6cd`** rewrote in Python using canonical APIs.
- Added **`DrawdownMonitor.reset()`** mirroring `KillSwitch.reset()` semantics: closes active drawdown event (marks recovered=True with timestamp), re-baselines peak/trough/last_day at current equity, zeroes max_drawdown_pct, preserves event history.
- Critical detail: `KillSwitch.reset()` preserves peak per M5 hedge-fund convention. For paper mode this is wrong — without rebaselining peak + current_day, the next equity update re-trips on the same drawdown we just cleared. Script overrides peak + current_day in the snapshot dict before save.
- **`e8c24af6`** — `scripts/sync_user_units.sh` for idempotent install of `deploy/systemd-user/*` after `git pull` (the deploy convention is just `git pull`; no post-receive hook for user-scope units).

### Ingest hardening
- **`dc8f91d7`** — FRED `MACRO_SERIES` was missing 11 release indicators. Daily ingest had refreshed parquet mtimes for months but the data inside CPIAUCSL/PAYEMS/GDPC1/UNRATE/PCE/ICSA/CCSA/MANEMP/IPMAN/T10YIE/T5YIFR was stuck at 2026-01-01. Trivial list-extension fix.
- **`8acc1c95`** — CoinMetrics: 3 of 5 metrics moved to paid tier (NVTAdj 403, SplyActPct 400, CapRealUSD 403). Trimmed `MACRO_SERIES` to the 4 verified-free metrics; added PriceUSD + TxCnt as bonus sanity checks.
- **`07ad5fe4`** — CryptoQuant per-instance `_tier_locked`: first 403 short-circuits all subsequent metrics in the same `fetch_all` run. Free-tier key only accesses `btc/market-data/price-ohlcv` (which we get free from Binance), so the tier_locked path fires on every run with this key.
- **`9023bf1b`** — FMP `/api/v3` deprecated for new subscribers post 2025-08-31. Migrated `earnings_transcripts.py` to `/stable/earning-call-transcript` with query-string params. The endpoint requires a paid plan (HTTP 402); added per-fetcher `_fmp_tier_locked` (5983ce45) so first 402 stops all 460 watchlist tickers.
- **`5aabcbd2`** — transcripts script had double `asyncio.run()`: each call destroys its event loop, but the httpx client from the first loop tried to close in the second → `RuntimeError: Event loop is closed`. Combined fetch+close into one coroutine. Service had been failing for 11+ hours; now exits 0/SUCCESS.

### Domain ingest gaps closed
- **`feab8a4f`** — MLB ingest timer (was missing entirely; `mlb_games` table stuck at 2025-09-28 mid-2026 season). Daily 07:30 UTC. First run pulled 2438 games for 2026 season.
- **`297f625f`** — ETF OHLCV ingest. `scripts/ingest_alpaca_etfs.py` existed but had hardcoded `END_DATE='2026-03-02'`, wrong env var names, no timer. Modernized: `--start`/`--end` CLI args defaulting to today UTC; reads both `ALPACA_API_KEY` and `APCA_API_KEY_ID`; new daily timer at 06:30 UTC. 16 ETFs × 1454 daily bars = 23,264 rows in 6.4s. Tickers: SPY, QQQ, GLD, TLT, AGG + 11 GICS sector ETFs.
- **`f96348ba`** — dropped 6 delisted tickers (SIVB/FRC/PEAK/WBA/WRK/ANSS) from `festina_universe.txt` and `equities_universe_liquid_v2.txt`. Stale parquets removed from gmk.

## Verification end-to-end

| Check | Result |
|---|---|
| NHL settlements firing | ✅ 13 settlements in one cycle; sibyl_events ids 32-44; 4 EXPLAIN tickets (332-335); 4 anomaly lessons (1227-1230) |
| Economics settlements firing | ✅ 10 settlements (KXCPI-26MAR, KXPAYROLLS-26APR); 4 EXPLAIN tickets (336-339) |
| KXFEDDECISION settling | ✅ KXFEDDECISION-26MAR-H0 → outcome=true (Fed held both Mar+Apr meetings; H0 wins) |
| Domain attribution | ✅ End-to-end harness with PgEventBus: 3 orphaned settlements published, all attributed to economics/nhl via registry fallback |
| Tickets consumed by explain-consumer | ✅ Tickets 332-339 transitioned queued → completed; AI lessons written (1239-1252) |

## Operational gotchas surfaced

1. **Zombie crypto trader**: PID 359666 had been running 5+ days from `/opt/sibyl/current/.venv/`, parallel to systemd-managed `1391523` from `/home/sibyl/sibyl/.venv/`. Both wrote the same `paper_crypto_state.json`, so manual JSON edits were silently overwritten. SIGKILL fixed it. *Lesson: when a state file appears to revert mysteriously, `pgrep -af` for parallel processes before assuming the loader code is buggy.*
2. **CryptoQuant free tier covers only OHLCV** — useless for our purposes since Binance gives equivalent OHLCV free. The user-provided key works (Bearer auth); the account just has no useful endpoints. Documented in `project_flywheel_ingest_2026-05-09.md` auto-memory.
3. **Sensitive in journals**: FMP/Polygon/FRED API keys appear in raw URL form in `journalctl` (httpx logs full URL incl. query string). Already exposed pre-session; mention to user that they're recoverable from journal.
4. **gmk uses `git pull`, not push-to-bare** — `deploy/post-receive` only runs on the system-scope deploy at `/opt/sibyl/repo.git`. User-scope units (paper-trader-*, anything in `deploy/systemd-user/`) need `scripts/sync_user_units.sh` to install + daemon-reload.

## Open issues for next session

1. **CryptoQuant key plan upgrade** would unlock exchange-flow signals (currently account has only OHLCV which Binance gives free). User has the key; just needs paid tier.
2. **FMP paid endpoints**: earning-call-transcript, analyst-estimates return 402. Existing `_fmp_tier_locked` short-circuits cleanly.
3. **NFL ingest** has no schedule. Off-season is fine; needs a weekly Tuesday timer when season starts (~Aug).
4. **SEC EDGAR rate-limit (429)**: 227 errors in last equities ingest run. Has retry; non-fatal but noisy. Could add jitter or User-Agent rotation.
5. **Parser docstring at `parser.py:109`** ("digit × 25 = bps") is empirically wrong vs Kalshi's actual H/C semantics. Bypassed in settler; consider updating docstring + checking other consumers of `meta.extra["basis_points"]`.

## Stats (post-session)

- 897 src files (+25), ~285K LOC src, ~287K LOC tests
- 18,820 unit + 391 integration = 19,211 tests collected (+598 vs prior session)
- 93 registered models (6 production / 1 shadow_production / 35 experimental / 48 deprecated / 3 candidate)
- 215 deploy units (123 services + 86 timers system-scope, 3 services + 3 timers user-scope)
- 15 alembic migrations
- 0 failed user systemd units on NucBox after this session

## Key files changed this session

| File | Change |
|---|---|
| `src/sibyl/cli/factory.py` | `_make_nhl_settler`, `_make_economics_settler` (+KXFEDDECISION), `_FOMC_MEETINGS`, registry wiring in `_wire_optional_modules` |
| `src/sibyl/execution/live_trader.py` | `_domain_registry` attribute + domain fallback in `_settle_expired` |
| `src/sibyl/risk/drawdown_monitor.py` | `.reset()` method |
| `src/sibyl/domains/crypto/data/macro_fetcher.py` | MACRO_SERIES extended with 11 release indicators |
| `src/sibyl/domains/crypto/data/coinmetrics_fetcher.py` | trimmed to 4 free metrics |
| `src/sibyl/domains/crypto/data/cryptoquant_fetcher.py` | per-instance tier_locked, 401/403 handling |
| `src/sibyl/domains/equities/earnings_transcripts.py` | FMP /stable URL + per-fetcher _fmp_tier_locked |
| `scripts/paper_killswitch_daily_reset.py` | NEW — Python rewrite using canonical APIs |
| `scripts/sync_user_units.sh` | NEW — idempotent user-scope unit install |
| `scripts/ingest_alpaca_etfs.py` | modernized: CLI args, dual env-var lookup |
| `scripts/earnings_transcript_features.py` | single-loop asyncio.run for fetch+close |
| `deploy/systemd-user/*` | NEW: paper-killswitch-reset.{service,timer}, ingest-mlb.{service,timer}, ingest-etfs.{service,timer} |
| `configs/festina_universe.txt`, `configs/equities_universe_liquid_v2.txt` | -3 delisted tickers each |

## Plan files

`~/.claude/plans/recursive-rolling-nygaard.md` — 3-task plan for economics settler + kill-switch reset + smoke-test cleanup. Approved + implemented.
