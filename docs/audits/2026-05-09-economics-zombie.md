# Economics 275-Zombie Root-Cause Investigation — 2026-05-09

**Audience:** operator (CTO/founder)
**Investigator:** read-only diagnostic agent (M3 from `2026-05-09-strategic-synthesis.md`)
**Scope:** `data/paper_economics_state.json` shows 275 open / 0 realized / −$875.50 unrealized over weeks. Why?

---

## ⚠️ UPDATE — 2026-05-09 20:30 EDT (gmk verification)

**The Mac diagnosis below was largely a stale-snapshot artifact.** Operator ran the three verification commands against gmk immediately after this doc shipped. Production reality is materially different and *better*:

| Metric | Mac (snapshot 2026-03-22) | **gmk (live, 2026-05-09 20:21 EDT)** |
|---|---|---|
| Positions open | 275 | **233** |
| Realized P&L | $0 | **+$516.76** |
| Unrealized P&L | −$875.50 | **+$56.89** |
| Cash | $9,934 | **$11,334** (grew $1.3k) |
| pnl_history | 730 | 10,000 (capped) |
| FRED `CPIAUCSL.parquet` mtime | 2026-03-22 (10 wks stale) | **2026-05-09 16:40** (today) |
| Ingest service last run | n/a | **2026-05-09 14:04** (success, all 19 FRED series) |

**Production economics paper trader is net +$573 with cash growing.** Settlement is working for the prefixes that have settlers. The "275-zombie silent bleed" headline applied to the Mac snapshot only.

### What's actually true on gmk

Open-position breakdown (top prefixes from the 233 live positions):

| Prefix | Open | Settler | Status |
|---|---|---|---|
| KXPAYROLLS | 93 | ✓ | turning over normally |
| KXCPI | 55 | ✓ | turning over normally |
| KXFEDDECISION | 51 | ✓ | turning over normally |
| KXRATECUTCOUNT | 21 | ✗ | real zombie (no settler) |
| KXGDP | 6 | ✗ | real zombie (no settler) |
| KXFEDCOMBO | 4 | ✗ | real zombie (no settler) |
| KXLCPIMAXYOY | 3 | ✗ | real zombie (no settler) |

**199 of 233 (85%)** are healthy and producing the +$516 realized. **34 of 233 (15%)** sit on the 4 prefixes with no settler — those *are* real zombies, but at much smaller scale than the headline suggested.

### What of the original audit still applies

- **§5 Fix B (build settlers for the 4 missing prefixes)** — still valid, just less urgent. Priority order is now driven by which of the 34 stuck contracts is closest to expiry and bleeding the fastest, not by the audit's blanket "halt the trader" framing.
- **§3 Amplifier (5-way KXFEDDECISION partition emission)** — still worth investigating; 51 KXFEDDECISION contracts open is a lot of correlated exposure.
- **§4 (last_scan_time None)** — gmk shows `last_scan_time: None` despite the trader actively writing state every few minutes. Could be deprecated field; worth a glance.

### What of the original audit no longer applies

- **§1 (FRED data staleness)** — does not exist on gmk. Service runs daily, fetched today at 14:04 UTC, all 19 FRED series populated normally.
- **§5 Fix A (refresh FRED ingest)** — already running automatically.
- **§5 operator action ("manually close 34 stuck positions")** — still optional, but the trader is profitable; closing healthy unrealized losers selectively (rather than wholesale) is the better posture.

### Lesson for future audits

Agent 3's caveat "**verify gmk before declaring scope**" was the most operationally valuable sentence in this audit. A read-only diagnosis run against a stale local snapshot will reach a confidently-wrong conclusion. The pattern to keep: every Mac-derived diagnosis must include a "verify against gmk" command list before any code or operational action is taken.

---

## TL;DR (original — superseded by UPDATE above for gmk; retained as record of Mac-only state)

The economics paper trader is a zombie for **two compounding reasons**, both of which need fixing:

1. **FRED parquet data is stuck at 2026-01-01** for `CPIAUCSL` and `PAYEMS` (`DFF` to 2026-03-05). The `_make_economics_settler` in `src/sibyl/cli/factory.py:2849` has a *correct* freshness guard (`_series_has_data_for_month`) that refuses to settle against stale data. So even contracts whose release dates have passed (KXCPI-26FEB through KXCPI-26MAY, KXPAYROLLS-26FEB through KXPAYROLLS-26MAY, KXFEDDECISION-26MAR + 26APR) all skip on every settler pass. Settler is doing its job; the data feed below it is broken.
2. **4 of 7 economics contract prefixes have NO settler at all** (KXGDP, KXRATECUTCOUNT, KXFEDCOMBO, KXLCPIMAXYOY — explicitly deferred per commit `4d3c2cfd`). 34 of the 275 positions (12%) sit on contracts that **cannot ever** settle by the current pipeline regardless of data freshness.

A third item, while not "the bug" itself, *amplifies* both: the **economics market scanner emits all 5 sides of every KXFEDDECISION 5-way partition simultaneously**, multiplying open-position count and locking up Kelly capacity even though net economic exposure per event is small.

A fourth, separate finding emerged during investigation and **changes the operational story for this specific Mac workspace**: `data/paper_economics_state.json` mtime is **2026-03-22 06:20**, and `last_scan_time` inside the file is **2026-03-11T17:20**. *On this machine* the trader hasn't run in 7 weeks. The 275 zombie positions are a frozen snapshot. The actual production trader runs on gmk (NucBox 192.168.1.5); the same file there should be inspected to confirm whether the production state matches or has continued bleeding.

---

## 1. Hypothesis Ranking

| # | Hypothesis | Confidence | Evidence |
|---|------------|-----------|----------|
| **H1** | **Settler is correctly skipping due to stale FRED parquets** | **95%** | CPIAUCSL latest=2026-01-01, PAYEMS latest=2026-01-01, DFF latest=2026-03-05; `_series_has_data_for_month` requires `latest_ts >= data_month` → all 26FEB+ contracts skip. All settler logic is reachable and correct. |
| H2 | Settlers don't exist for 4 of 7 prefixes (KXGDP, KXRATECUTCOUNT, KXFEDCOMBO, KXLCPIMAXYOY) | 100% | Verified in `_make_economics_settler` source: `if ctype not in ("cpi", "payrolls"):` skips them; commit `4d3c2cfd` body says explicitly deferred. 34 positions affected. |
| H3 | sibyl_events shows 0 economics settlement events ever; 4 crypto only | 100% (Mac DB) | `SELECT domain, count(*) FROM sibyl_events WHERE channel='settlement' GROUP BY 1` → only 4 rows, all crypto. Production gmk DB needs separate verification. |
| H4 | Trader hasn't been alive on this machine since 2026-03-11 | 100% (Mac only) | `last_scan_time=2026-03-11T17:20`, `scan_count=2`, `trade_count=272`, file mtime=2026-03-22 06:20. The 275 positions are a frozen snapshot. **Does not mean the gmk trader is dead** — only that this Mac workspace's view of state is stale. The diagnosis below still applies because production gmk is reading the same settler code with the same FRED data freshness gate. |
| H5 | Market scanner emits whole 5-way Fed partition (correlated-bet trap variant) | 100% | Verified: 26APR has all 5 outcomes (H0/H25/H26/C25/C26) in the position book. 26MAR identical. Per CLAUDE.md `kalshi-betting.md`, this multiplies position count without diversifying risk. |

H1 is the **load-bearing** root cause. Fix the FRED ingest (or detune the freshness guard) and ~241 of 275 positions become settleable. H2 is real but smaller (34 positions). H5 amplifies both but is a scanner concern, not a settlement concern.

---

## 2. Per-Prefix Breakdown

275 open positions, grouped by contract prefix and settler status (today = 2026-05-09):

| Prefix | Count | Past data month | Future data month | Settler exists? | Settler status today |
|--------|-------|----------------:|------------------:|-----------------|----------------------|
| **KXPAYROLLS** | 118 | 40 | 78 | YES (PAYEMS) | **Skipping all** — PAYEMS parquet ends 2026-01-01; freshness guard rejects 26FEB+ |
| **KXCPI** | 62 | 21 | 41 | YES (CPIAUCSL) | **Skipping all** — CPIAUCSL parquet ends 2026-01-01; freshness guard rejects 26FEB+ |
| **KXFEDDECISION** | 61 | 10 | 51 | YES (DFF) | **Skipping past contracts** — DFF parquet ends 2026-03-05; rejects 26APR (FOMC was 4/29) and any 26APR+ that sit at meeting+2d window. 26MAR (meeting 3/18) **could settle** if past meeting+2d and DFF data extends past 3/20 → DFF latest 3/5 fails this. |
| KXRATECUTCOUNT | 21 | 0 | 21 | NO | Parser+model exist; no settler. |
| KXGDP | 6 | 6 | 0 | NO | All past expiry (26APR30-T*); cannot settle. |
| KXFEDCOMBO | 4 | 4 | 0 | NO | All past expiry; cannot settle. |
| KXLCPIMAXYOY | 3 | 0 | 3 | NO | Future (year=27 settlements). |
| **TOTAL** | **275** | **81** | **194** | — | — |

### Coverage matrix vs. CLAUDE.md "10 contract prefixes for economics"

CLAUDE.md says: *"7 original + KXFEDDECISION/KXFEDCOMBO/KXLCPIMAXYOY"*. Position-book prefixes show 7 distinct prefixes in active use. Settler covers 3 (CPI, PAYROLLS, FEDDECISION). Coverage = **3/7 = 43%** of in-use prefixes; missing settlers for KXRATECUTCOUNT, KXGDP, KXFEDCOMBO, KXLCPIMAXYOY (commit `4d3c2cfd` deferred them with the comment "warrant a focused session").

---

## 3. Expiry Analysis

**81 of 275 positions (29%)** are past their data-month start date. These are the contracts that *should* have settled already and are bleeding silently:

- **KXPAYROLLS-26MAR** (~13 strikes), **26APR** (~13 strikes) — CPI/PAYEMS data months elapsed; release dates in early April / early May; settler skips because PAYEMS parquet ends 2026-01-01.
- **KXCPI-26MAR**, **26APR**, **26MAY** — same story; CPIAUCSL parquet ends 2026-01-01.
- **KXFEDDECISION-26MAR** (5-way partition × 1 event), **26APR** (5-way × 1 event) — DFF parquet ends 2026-03-05; even the March meeting (3/18) needs DFF data through 3/20, parquet only goes to 3/5. So even "March is over" cannot settle.
- **KXGDP-26APR30** (6 strikes for the same Q1 GDP release) — no settler; contracts will never auto-resolve.
- **KXFEDCOMBO-26MAR** (4 composite strikes) — no settler.

The remaining **194 positions (71%)** are on future contract months and are correctly held open.

---

## 4. Settlement Event Stream Evidence

Local Mac PostgreSQL (`docker exec sibyl-db-1`):

```sql
SELECT channel, count(*), max(created_at) FROM sibyl_events GROUP BY 1;
```
| channel | count | max |
|---------|-------|-----|
| settlement | 4 | 2026-05-02 18:50 UTC |

```sql
SELECT domain, count(*), max(created_at)
FROM sibyl_events
WHERE channel='settlement' AND created_at > now() - interval '30 days'
GROUP BY 1 ORDER BY 2 DESC;
```
| domain | count | max |
|--------|-------|-----|
| crypto | 4 | 2026-05-02 18:50 UTC |

**Zero economics settlement events ever** in this database. Zero NHL, zero MLB, zero weather. This is the Mac dev mirror; production gmk PG state may differ — operator should run the same query against the gmk DB to confirm whether economics has emitted *any* settlement events in production.

If gmk also shows 0 economics settlements: the chain has been silent end-to-end since the settler shipped (2026-05-09 commits `4d3c2cfd`, `c3124752`).

---

## 5. Recommended Fix (specification, do not implement yet)

The fix is **two independent commits** (in order); do not bundle.

### Fix A — Unstick the FRED ingest (highest leverage, smallest code change)

**Symptom:** `data/crypto/macro_CPIAUCSL.parquet` and `macro_PAYEMS.parquet` end 2026-01-01; `macro_DFF.parquet` ends 2026-03-05. File mtime on all = `2026-03-22 06:20`. The systemd timer at `deploy/systemd/sibyl-ingest-crypto-daily.timer` runs `OnCalendar=*-*-* 07:00:00` daily and calls `sibyl fetch-data --all`. Either:

1. The timer hasn't fired since 2026-03-22, or
2. It fired but `MacroFetcher.fetch()` failed silently / was skipped.

**Investigation (operator runs on gmk):**
```bash
ssh gmk
systemctl --user status sibyl-ingest-crypto-daily.timer
journalctl --user -u sibyl-ingest-crypto-daily.service --since "2 weeks ago" | tail -200
ls -la /home/sibyl/sibyl/data/crypto/macro_CPIAUCSL.parquet
```

**Edit:**
- If the timer is dead/disabled: `systemctl --user enable --now sibyl-ingest-crypto-daily.timer` and verify it ran. No code change.
- If the fetcher errored: read `src/sibyl/domains/crypto/data/macro_fetcher.py`; FRED key (`FRED_API_KEY` env or `~/.fred_key`) is the most common cause. Fix in env config, not code.
- Once parquets refresh through 2026-04-30+, the existing settler will resolve ~241 positions on its next pass.

**Code touch points if needed (none expected for the data-only fix):**
- `src/sibyl/domains/shared/macro_provider.py:90` (`load()`) — already has fallback handling; no edit.
- `src/sibyl/cli/factory.py:2888` (`_series_has_data_for_month`) — guard is correct; do **not** loosen it (loosening would silently settle against the wrong month's value).

### Fix B — Add settlers for the 4 deferred prefixes

**Files:** `src/sibyl/cli/factory.py` (extend `_make_economics_settler`).

| Prefix | Required logic | Data source | Effort |
|--------|----------------|-------------|--------|
| **KXGDP** | Quarterly annualized %; resolve at official BEA advance estimate release date (~30d after quarter end). Compare strike to GDPC1 quarterly change. | FRED `GDPC1`, already in parquet (`data/crypto/macro_GDPC1.parquet`) | ~30 LoC |
| **KXRATECUTCOUNT** | Count of cut events within a horizon (e.g. `KXRATECUTCOUNT-26DEC31-T8`). Iterate FOMC meetings in `_FOMC_MEETINGS[year]`, count meetings where DFF dropped >= 25 bps. | FRED `DFF` + `_FOMC_MEETINGS` (already declared) | ~40 LoC |
| **KXFEDCOMBO** | Composite of (rate change × statement tone). Rate change resolvable via DFF same as KXFEDDECISION. Tone requires FOMC statement NLP. **Tone half is non-trivial**; recommend resolving the rate half only and marking tone-pending positions as 'unresolvable'. | FRED `DFF` + (deferred: FOMCRoBERTaAnalyzer for tone) | ~50 LoC for rate-only; +days for tone |
| **KXLCPIMAXYOY** | Annual max year-over-year CPI; resolves at year end. | FRED `CPIAUCSL` rolling 12-mo max | ~25 LoC |

**Order of deployment:** A first (immediate, unsticks 87% of zombies). B can be staged: KXGDP and KXLCPIMAXYOY are easy and resolve all 9 KXGDP+KXLCPIMAXYOY positions; KXRATECUTCOUNT and KXFEDCOMBO need more thought.

### Fix C (orthogonal, scanner-side — for the strategic record)

The KXFEDDECISION 5-way partition triggers a scanner-side correlated-bet trap (CLAUDE.md `kalshi-betting.md`). The scanner emits all 5 outcomes per FOMC event because each individual contract looks edge-positive. After Fix A unsticks settlement, run a per-event PnL attribution to confirm whether the partition trades net to ~0 or whether the model has structural mispricing on certain outcomes (H0 specifically, since `H0=Hold` is the modal Fed action and is being bought at high prices).

**Action:** add a deduper to `src/sibyl/domains/economics/market_scanner.py` that, for any (year, month) FOMC event, picks at most the single highest-edge side. This is consistent with the `dedupe_binary_bets` pattern in CLAUDE.md `kalshi-betting.md` extended to multi-outcome partitions.

---

## 6. Operator Decision Needed (TODAY)

In rough order of urgency:

1. **Verify whether gmk has the same problem.** SSH to gmk, run:
   ```bash
   stat /home/sibyl/sibyl/data/paper_economics_state.json
   stat /home/sibyl/sibyl/data/crypto/macro_CPIAUCSL.parquet
   sudo -u sibyl psql -h localhost -p 5433 -U sibyl -d sibyl -c \
     "SELECT domain, count(*), max(created_at) FROM sibyl_events WHERE channel='settlement' GROUP BY 1;"
   ```
   - If state file mtime is recent and parquets are fresh: production is healthy and this Mac's snapshot is just stale. Document and move on.
   - If state file mtime is stale on gmk too: the trader is dead in production. Investigate `systemctl --user status sibyl-paper-economics.service`.
   - If state file is recent but parquets stale: this audit's diagnosis applies in production. Proceed to step 2.

2. **Unblock FRED ingest on gmk.** Run `systemctl --user start sibyl-ingest-crypto-daily.service` and tail journal. If it errors, fix the FRED key or rate limit, then re-run. Refreshes parquet through 2026-04-30 and unsticks 241 of 275 positions on the next settler pass.

3. **Manually settle the 34 unsettleable positions** (KXRATECUTCOUNT/KXGDP/KXFEDCOMBO/KXLCPIMAXYOY past expiry). Either (a) build settlers per Fix B and let them auto-resolve, or (b) write a one-shot script that closes them at last-known mid and writes the realized loss to `realized_pnl_cents`. Option (b) is the right "today" move; (a) is the right "this week" move.

4. **Disable economics paper trader new-position writes** until both Fix A and at least KXGDP+KXLCPIMAXYOY of Fix B are deployed. Otherwise the bleed continues every time the FOMC scanner emits a new 5-way set. A simple gate: in `src/sibyl/cli/factory.py` paper-mode trader creation, refuse to start economics trader if `MacroDataProvider.load()['CPIAUCSL']` latest timestamp < today − 35 days.

5. **Add a `routine_outcome` lesson** documenting what was discovered and what the fix was, so the lesson conditioner picks up the pattern: *"silent skip-because-stale data is invisible — paper traders need a 'settler attempted N positions, settled M' counter."*

6. **Followup audit deferred:** once Fix A lands and ~241 positions resolve, compare actual realized P&L against the `−$875.50` unrealized estimate. If realized ≪ unrealized (more loss), the per-strike pricing model has a real problem; if realized ≈ unrealized, the model was right and the bleed was purely a settlement-pipeline failure.

---

## 7. Why The Dashboard Didn't Catch This

`src/sibyl/monitoring/ops_dashboard.py:57` registers `paper_economics_state.json → ("economics", "Economics")` and the parser at line 265 reads both `realized_pnl_cents` and `unrealized_pnl_cents`. So the data is *available* in the dashboard — but no panel surfaces "open count growing while realized stays at 0" as an anomaly. The strategic synthesis correctly identified this in §1: the M2 routine `19-zombie-trader-sweep` (daily 12:30 UTC, claude-driven, alerts on realized=0 over 7d with open>0) is the right structural fix and is scoped for this week.

---

## 8. Files Referenced

- `data/paper_economics_state.json` — frozen snapshot, 275 positions, last scan 2026-03-11
- `src/sibyl/cli/factory.py:1768-1786` — settler composition pipeline
- `src/sibyl/cli/factory.py:2741-2765` — `_expected_economics_release_date`
- `src/sibyl/cli/factory.py:2774-2846` — `_FOMC_MEETINGS` table + `_fomc_meeting_for`
- `src/sibyl/cli/factory.py:2849-3026` — `_make_economics_settler` (the actual settler code)
- `src/sibyl/domains/shared/macro_provider.py:90-200` — `MacroDataProvider.load/latest_value/change_value`
- `src/sibyl/domains/economics/parser.py` — contract-id parser (basis_points docstring is wrong per `c3124752`)
- `src/sibyl/domains/economics/market_scanner.py` — Fed 5-way partition emitter (no per-event dedupe)
- `data/crypto/macro_{CPIAUCSL,PAYEMS,DFF,GDPC1}.parquet` — stale FRED store
- `deploy/systemd/sibyl-ingest-crypto-daily.{service,timer}` — daily refresh job
- `data/freshness_alert/last_check.json` — `{stale_count: 3, total: 28}` — alert is working but doesn't enumerate which sources

---

*End of report. Read-only investigation; no source code modified.*
