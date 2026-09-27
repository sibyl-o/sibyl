# Sports pane — time/date/season-awareness adversarial audit (2026-06-20)

Workflow w9gu2ubuq: 5 grounded investigators + adversarial verification (9 confirmed / 2 partial), checked against code + LIVE gmk DB/snapshot.

All the synthesis inputs are provided in the task. The grounding is thorough and cross-verified by adversarial verdicts. I'll synthesize the final report directly.

## Verdict

- **The pane knows the calendar date but reasons about the season from a bare month lookup — and that is the bug.** `today = datetime.now(UTC).date()` is fed to `_calendar_status("nhl", …)` where June (month 6) maps to PLAYOFFS unconditionally (`calendar.py:30-35,61-62`). Live gmk: snapshot `domains.nhl.status='playoffs'`, `season_label='NHL · Playoffs'` (`/home/sibyl/sibyl/data/sports_snapshot.json`, `last_updated 2026-06-21T00:16Z`).
- **The DB *is* consulted, but it cannot rescue the label — there is no "championship decided / season over" logic anywhere in the package.** `_db_game_window()` returns the real Cup clincher (`last_completed_game=2026-06-14`, VGK 0-CAR 3, `game_type='P'`/`game_state='OFF'`; `next_scheduled_game=None`), but `detect_season_status` then returns the *calendar* phase = PLAYOFFS via the `0<=ago<=7` recency branch (`calendar.py:96-114`). Live repro: `detect_season_status("nhl", 2026-06-20, last=2026-06-14, next=None) → 'playoffs'`. NHL only flips to OFFSEASON on **July 1** — 17 days after the Cup was decided.
- **The 16 priced rows are NOT a decided championship — they are genuinely-open NEXT-season (2026-27) Cup futures, but priced from LAST season's bracket.** Every row is `KXNHL-27-*` / `extras.season=2027`, correctly open on Kalshi (the settled `KXNHL-26` set is excluded by the `status='open'` filter, `nhl.py:197`). The defect is that `NHLFuturesModel` seeds its 10,000-sim bracket from `MAX(season)=2026` standings (`as_of 2026-04-15`, 66 days stale) with no link to the contract's 2027 season — so it emits live edges (CAR 31.7%, +16.7) for a season whose teams don't exist yet. The model even logs "standings are 66 days stale" 39× in 6h but nothing acts on it.
- **The pane has no authoritative per-event game status — complete/in-progress/scheduled is pure clock-arithmetic, and for futures it's always "scheduled".** `_opp_status` (`nhl.py:552-567`) keys solely on `now - starts_at` and its own comment defers the `nhl_games.game_state` join as "future enhancement"; futures carry `starts_at=None` → blank T- for all 16 rows. The blank is technically correct for a multi-team futures contract, but it is indistinguishable from a data-missing game row.
- **The "skip scan if offseason" gate is a decorative comment — it does not exist.** `snapshot.py:100-101` promises a skip; `snapshot.py:103` calls `scanner.scan()` unconditionally. (Immaterial today anyway: NHL reads PLAYOFFS, not OFFSEASON, so even a working offseason gate would not suppress these rows.)

## Root causes

### 1. No end-of-season / championship-decided detection — PLAYOFFS persists 17 days past the Cup (P1, the headline bug)

**Mechanism.** `detect_season_status` (`calendar.py:96-114`) has exactly two overrides, both of which return the *calendar* phase and can never return OFFSEASON: a next-game-within-14d branch (skipped here, `next=None`) and a last-game-within-7d recency branch (`0<=ago<=7`, inclusive at `:107`). The NHL June calendar phase is unconditionally PLAYOFFS (`calendar.py:30-35,61-62`; `playoff_months=(4,5,6)`, `offseason_months=(7,8)`). There is **two independent paths to the wrong label**: today (ago=6) it's the recency branch; from Jun 22 (ago=8, recency inert) the bare June calendar independently yields PLAYOFFS — confirmed live. OFFSEASON is structurally impossible for NHL until July 1.

**Why it produces the bug.** The most-recent game *is* the Cup clincher (`2026-06-14`, `game_type='P'` final, `next_scheduled_game=None`) — the single strongest "season is over" signal available — yet the code reads it as "a playoff game happened recently → PLAYOFFS." Live: `domains.nhl.season_label='NHL · Playoffs'`.

**Fix.** `calendar.py:detect_season_status` — add a terminal-season guard **before** the calendar fallback (so it catches both the recency and bare-calendar paths): when `next_scheduled_game is None AND last_completed_game is a recent playoff final (game_type='P') in the league's playoff-tail month`, return OFFSEASON. Requires extending `_db_game_window()` (`nhl.py:445-475`) to also return the last game's `game_type`/`game_state` (columns confirmed present). Guard `last_completed_game` to be recent-ish (~within 30d) so a stale/empty DB in deep offseason doesn't force OFFSEASON when a new season is legitimately calendar-active. **Effort: M.**

### 2. Futures priced from the wrong (finished) season's bracket — the source of the confident edges (P2)

**Mechanism.** `NHLFuturesModel.predict_full` (`model.py:102-145`) matches `_CUP_PATTERN`, parses the season group, then **ignores it** — returning `cup_champion.get(team)` keyed only on TEAM. The bracket is seeded from `nhl_standings WHERE season=(SELECT MAX(season))` (`model.py:540-548`), which on gmk is the finished 2026 field (`as_of 2026-04-15`). `extras['season']=2027` (`parser.py:215`) is parsed but never threaded into the simulator (`nhl.py:394` `_predict_futures` passes no season context).

**Why it produces the bug.** A `KXNHL-27` (2026-27) Cup contract is priced by resimulating *last* season's bracket, producing live-looking edges (CAR 31.7% +16.7 — exact screenshot match) with zero relation to a 2026-27 field that doesn't exist yet. Live-reproduced on gmk: `KXNHL-27-CAR`, `KXNHL-26-CAR`, and even fictitious `KXNHL-30-CAR` all return the identical 2026-seeded probability. The "66 days stale" warning (`model.py:566-573`) fires 39×/6h but is `logger.warning`-only.

**Fix.** Thread `meta.extra['season']` into `predict_full` (it already receives `meta`) and compare against the season the simulator was actually seeded from; when `contract_season > standings_season`, suppress the row or set confidence=0 / label "NEXT SEASON — no bracket." Cleanest immediate home: the season-mismatch guard in `nhl.py:394 _predict_futures` (the scanner already queries `nhl_standings`). **Effort: M.**

### 3. No settled/decided/stale-season filter anywhere in the scan path (P2)

**Mechanism.** The only gates on a futures row are `status='open'` (`nhl.py:197`), `yes_ask` bounds (`nhl.py:270`), and `model_prob` bounds (`nhl.py:288`). `snapshot._scan_one` applies only `dedupe_event_opportunities` (`base.py:183`). Grep for `settled|expired|resolved|decided|event_resolved` returns zero contract-level gates. So the `status='open'` filter happens to exclude the settled 2026 Cup, but nothing stops wrong-season pricing (RC #2) or a not-yet-delisted resolved future.

**Fix.** Add a resolution gate in `_score_one` (the SF-2 season-mismatch guard for the model side) plus a generic `event_resolved` concept in `base.py` so MLB/NFL futures get parity. Surface the existing stale-standings warning to the dashboard instead of only logging it. **Effort: M.**

### 4. No authoritative game-status; blank T- is a symptom, not the disease (P2)

**Mechanism.** `_opp_status` (`nhl.py:552-567`) is clock-arithmetic on `now - starts_at`; its comment defers the `nhl_games.game_state` join as "a database join we can skip in v1." `game_state` is read only by `_load_supporting` (model features, `nhl.py:421`) and `_db_game_window` (season detect, `nhl.py:467`), never to set a row's status. Futures carry `starts_at=None` (`nhl.py:323`) → `_opp_status` returns "scheduled" → client renders "—". Live cross-validation: MLB's 46 game rows DO exercise the clock path (39 scheduled / 5 in_progress / 2 completed — all clock *guesses*), while its 22 world_series futures and all 16 NHL futures are `starts_at=None`→scheduled.

**Why it produces the observed blank.** A blank T- on a futures row is correct (no single game) but indistinguishable from a data-missing game row, and the one field that *would* signal "far-future event" — Kalshi `expiration_time` — is fetched (`nhl.py:234`) then discarded (`closes_at=None`, `nhl.py:334`).

**Fix (two parts).** (a) For game rows: join `nhl_games.game_state` in `_score_one`, mapping FUT/PRE→scheduled, LIVE/CRIT→in_progress, OFF/FINAL→completed — authoritative instead of a 4h clock window (M). (b) For futures rows: surface an event-horizon. Thread `res.expiry` into `closes_at` (S) — this populates the detail-panel "Closes at" (`sports.html:1188`) but, **corrected**, does NOT un-blank the headline T-: `statusFromMs` short-circuits to "unknown"/"—" when `startMs==null` *before* consulting `closesMs` (`sports.html:1040`). The right T- fix is a horizon tag from the payload's `extras.season=2027` rendered in `buildMatchupCell`'s `else-if(op.title)` branch (`sports.html:1000-1001`) — e.g. "FUTURES · 26-27" — not the `home&&away` ctype-tag at `:998` (false for futures). Note the live `expiration_time` is a far-future backstop (2029-06-30), so "closes 2029" would *mislead*; prefer the season tag. **Effort: S (closes_at wire) + M (game_state join / client tag).**

### 5. UTC date instead of ET — off-by-one (P3, latent)

**Mechanism.** `today = datetime.now(UTC).date()` (`nhl.py:130,493,503`). At 19:55 ET Jun 20 the scanner already believes it's Jun 21 (UTC). Immaterial today (both are month 6 → PLAYOFFS), but the day-of-month edge rules (NHL Apr-15 at `calendar.py:58`, NFL Jan-7) are evaluated against the UTC day, so any late-ET boundary evening reads as the next day (e.g. Jun 30 evening ET → premature OFFSEASON flip).

**Fix.** Use `datetime.now(ZoneInfo('America/New_York')).date()` in `nhl.py status()/_current_seasons()/_is_playoff_window()` and pass that ET date into `detect_season_status`. Sports calendars are ET-anchored. **Effort: S.**

### 6. "Skip scan if offseason" gate is a no-op comment (P3)

**Mechanism.** `snapshot.py:100-101` comment promises an offseason skip; `snapshot.py:103` runs `scanner.scan()` unconditionally — status (`:89`) and scan (`:103`) are fully decoupled. **Corrected**: this would NOT fix the screenshot — NHL reads PLAYOFFS, so an offseason-keyed gate fires nothing here. The NFL "offseason / 0 opps" appearance is incidental (Kalshi has no open `KXNFL` series markets), not a working gate.

**Fix.** Implement the promised gate keyed off the *corrected* season signal (RC #1) AND a futures-specific "is this championship decided / wrong-season" suppression — not merely OFFSEASON. **Effort: S** (after RC #1 lands).

## What's already correct

- **NFL offseason label is right** — live `nfl.status=offseason`, `next_milestone "Regular season · ~Sept 4 (75d)"`. (But it masks a separate parser bug — see below.)
- **MLB regular-season + per-game clock status works** — 46 MLB game rows carry real `starts_at`, statuses split 39/5/2; the clock path is exercised correctly for rows that have a game time.
- **The `status='open'` Kalshi filter correctly excludes the settled 2026 Cup** (`nhl.py:197`) — the 25 settled `KXNHL-26` markets never reach the pane. This is *not* a decided-championship-pricing bug at the contract level.
- **Audit finding #7 (T- "LIVE forever") is fixed and deployed** — `deriveStatus`/`statusFromMs`/`paintTimeCell` (`sports.html:1039-1089`) re-derive status every render + every 30s tick and dim/section DONE rows. The current blank T- is the `starts_at=None`→"—" branch, not this bug. **Do not regress this.**
- **Audit finding #5 ("refresh only at boot") is resolved** — `_run_opportunities_refresh_loop` re-runs `cache.refresh()` every 600s and is wired into the dashboard lifespan (`ops_dashboard.py:1982-2023,2450-2455`). The live rows are genuinely fresh (boot warm-up scan, 20:07:37 EDT); "updated 5m ago" is honest data-age (`now − last_updated`), not render-age. The freshness machinery is correct — fixing the season label, not the refresh, is the remedy.
- **The calendar/DB machinery exists and is mostly sound** — `_db_game_window` queries real games, `detect_season_status` has a sensible override structure. The gap is one missing terminal-season rule, not a rewrite.
- **MLB nulls confidence for untrained futures** (`mlb.py:238-241`, live `world_series` rows show `mdl=None`) — a "no-model" guard worth preserving as a pattern, though it is not a resolution gate.

## Recommended fixes (prioritized)

1. **[M, highest leverage — `calendar.py` + `nhl.py:445-475`] End-of-season detection.** Add a terminal-playoff guard to `detect_season_status` (before the calendar fallback): `next_scheduled_game is None AND last_completed_game is a recent playoff final (game_type='P') in the playoff-tail month → OFFSEASON`. Extend `_db_game_window` to return the last game's `game_type`/`game_state`. This directly fixes the "NHL · PLAYOFFS on Jun 20" badge and (paired with #2/#6) drops the misleading rows. *Single highest-leverage correctness fix.*
2. **[M — `nhl.py:394` / `model.py`] Season-aware futures guard.** Compare `meta.extra['season']` against the bracket's actual seeded season (`MAX(season)` standings); suppress or zero-confidence when `contract_season > standings_season`. Stops the confident edges on a season whose field doesn't exist. Add a generic `event_resolved`/season-mismatch concept in `base.py` for MLB/NFL parity.
3. **[S — `nhl.py:130` et al.] ET date.** Replace `datetime.now(UTC).date()` with `America/New_York`. Quick, removes the latent month-boundary off-by-one.
4. **[S — `nhl.py:334`, also `mlb.py:285`/`nfl.py:256`] Thread `closes_at`.** Parse `res.expiry` → aware datetime → `closes_at`. Populates the detail-panel "Closes at". (Note: needs the `expiration_time` *fetch* added to mlb/nfl, which currently don't fetch it.)
5. **[M — `sports.html:1000-1001`] Futures horizon tag + client T-.** Render a "FUTURES · 26-27" tag from `extras.season` in the `else-if(op.title)` branch, and teach `statusFromMs`/`paintTimeCell` to show a horizon (not "—") when `startMs==null`. Visually section futures separately so multi-month-out bets aren't read as imminent.
6. **[S — `snapshot.py:103`] Implement the promised gate.** Suppress futures-type opps when the corrected season signal is OFFSEASON or the championship is decided — make the `:100-101` comment real.
7. **[M — `nfl.py:191-193` parser] Out-of-slice but caught: NFL `KXNFLGAME-*` parser gap.** All 32 currently-open NFL game markets are silently dropped (`parse()` returns None — format documented at `exchanges/kalshi/dedup.py:50-51`), masked by the clean "Offseason / 0 opps / no error" badge. Add a `KXNFLGAME-{DATE}{TEAMS}-{TEAM}` pattern + a regression test with a real ticker (the existing `test_unrecognized_nfl_pattern` only asserts None on synthetic input).
