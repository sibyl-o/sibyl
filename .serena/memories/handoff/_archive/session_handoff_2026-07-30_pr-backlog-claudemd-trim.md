# Session handoff — 2026-07-30 (PR backlog reconciled; 2 ops fixes deployed; CLAUDE.md trimmed; /doctor cleanup)

Prior handoff archived: `mem:handoff/_archive/session_handoff_2026-07-29_30_p1c1-dxpaper`
— **its dx-paper #1545 threads are still live**, see "Carried forward" below.

Backlog went **9 open PRs → 7**, of which 3 are new Dependabot arrivals; the real
reconciliation queue is down to 4.

## Merged + deployed + live-verified

- **PR #1546 — borg per-repo retention** (OPS #2485). `BORG_KEEP_DAILY=3 /
  WEEKLY=1 / MONTHLY=1` on the offsite unit only; `BORG_KEEP_*` env-tunables in
  `borg_backup.sh` (defaults stay 7/4/6 for TrueNAS + USB). Deployed via
  `sudo cp` + `daemon-reload`; asserted live with `systemctl show -p Environment`.
- **PR #1547 — retrain `OOMPolicy=continue`** (OPS #2486). Asserted live:
  `OOMPolicy=continue`, `MemoryMax=25769803776`, `MemorySwapMax=8589934592`,
  `OOMScoreAdjust=500`. **gmk runs systemd 257**, well past the ≥243 that
  `OOMPolicy` needs — the silent-no-op risk a panel raised does not apply here.
- **PR #1560 — CLAUDE.md trim.** 58,539 → 49,627 chars (~2.2k est. tokens saved
  every session). Cut `## Architecture`, `## Key ABCs`, `## Dependencies` as
  derivable; moved `## Exchange Auth` → `.claude/rules/exchanges.md`,
  `## Dashboard hardening` → new `src/sibyl/monitoring/CLAUDE.md`,
  `## Domain Plugin Development` → new `.claude/skills/add-domain-plugin/`.
- **PRs #1517, #1525 — closed as duplicates** of #1546/#1547, with the
  superseded PR's root-cause evidence ported into the survivor's body first.

## The one thing you must NOT delete from CLAUDE.md

`scripts/sync_stats.py` anchors on **the Stats bullet** AND **the Module Map
`deploy/` row**, and a rule matching zero times is a hard FAILURE in `--check`.
`just stats` runs inside `just pre-push`, so deleting either reds the gate for
every consumer. I nearly cut `## Stats` as "obviously generated" before checking.
Verified green after the trim. Test counts are explicitly NOT tracked
(`sync_stats.py:29`) — only Python-src, R, OCaml, systemd-unit and migration
counts are.

## Dispatch bot files duplicates — root cause found

Full writeup: `mem:systems/dispatch_duplicate_ops_ticket_routing_2026-07-30`.
Short version: the OPS→dispatch dedup only suppresses a signature that has a
**still-live** dispatch task. The task completes as soon as it files its PR, so
the next ticket with the identical signature routes cleanly and mints a
duplicate PR. Verified in PG: 2441/2485 and 2442/2486 carry identical
signatures.

**Gen-3 was already queued** — ticket **2504** (2026-07-30, same retrain
oom-kill symptom) sat `queued` and only failed to route because the router was
paused.

## ⚠️ Dispatch bot is PAUSED — three units, two scopes

```
systemctl --user stop sibyl-dispatch-listener.service      # done
sudo systemctl stop sibyl-ops-tickets-to-dispatch.timer    # done — SYSTEM scope, every 6h
systemctl --user stop sibyl-dispatch-draft-sweep.timer     # done
```

All three are `stop`ped but still **enabled** — a gmk reboot rearms them.
**Un-pause only after** the retrain fix is confirmed by a real nightly, then
cancel ticket 2504 (it is stale by construction once the fix works).

## Open, in execution order

1. **Verify tomorrow's 05:31 nightly via journal — NEVER the digest.** The
   digest is known to certify a failed run as successful (that is the whole of
   issue **#1564**, filed this session from #1517's evidence). Borg dry-run
   showed 8 archives → keep 4 (07-30, 07-29, 07-25, and 07-20 kept as
   `weekly[oldest]`); no live prune was triggered.
2. **PR #1555** — rebased onto post-#1560 main (clean, no conflicts), its
   14-module `incident_*.py` Module Map row **relocated** from root CLAUDE.md
   into `src/sibyl/monitoring/CLAUDE.md`, force-pushed. Migration **059** still
   uncontended (main head is 058). Awaiting CI, then flip ready + merge.
3. **PR #1403 → prereg §9.** Its CI never ran (12-day draft, only GitGuardian
   reported) — unblock is rebase + flip ready, not a code fix.
   **Diagnosis corrected 2026-07-30 (other session):** the cause was NOT the
   draft status. #1403 touches ONLY `docs/**` (`adr/027…md`,
   `preregistration/2026-08-19-decision-protocol.md`) and reads `MERGEABLE` +
   `BLOCKED` — the signature of the `paths-ignore` × required-checks deadlock
   fixed in **#1554** (`mem:systems/ci_required_checks_deadlock_2026-07-29`).
   Pre-#1554 the workflows were filtered off `pull_request` for docs-only PRs,
   so the required contexts were never created and flipping ready alone would
   NOT have unblocked it. Post-#1554 the **rebase is the load-bearing step** —
   it puts the fixed triggers on #1403's branch, and CI then fires for real.
   Do the rebase before flipping ready, not after. **Read the actual
   §§1-8 diff before merging**; "modifies nothing in §§1-8" is a PR claim, not a
   verified one.
4. **PR #1541** — amend Task 3 Step 7 from "append a §9" to "append the next
   free section number, read from the live protocol at implementation time"
   (same fix already applied to its alembic `<NNN>`), and make its disposition
   table dispose of §9's quarantine clauses explicitly. **Ship a duplicate-`§N`
   CI lint first** — an append-only record cannot renumber a duplicate §10 after
   the fact.
5. **PR #1557** — split. Merge only corrections grounded in *absence checks*
   ("no PIT verifier exists under `src/`", reproducible by anyone), RSTRAT IDs
   stripped, **status-downgrade only**. Do NOT weaken CONTRACT *requirements* —
   deleting "promotion requires PSR/DSR evidence" because none exists would
   normalize the gap and let an agent promote legitimately. Findings half holds.
6. **Dependabot #1561/#1562/#1563** — deliberately out of scope; triage after 5.

## Method notes worth keeping

- **Panel-as-prior, source-as-proof paid off repeatedly.** Across two 6-leg
  panels I refuted five claims against source: #1555↔#1560 CLAUDE.md conflict
  (trial-merged clean), test-count stats drift (`sync_stats.py:29`),
  #1546↔#1547 same-file conflict (disjoint — five legs got this wrong),
  #1546 moving the systemd-unit anchor (it modifies, adds nothing), and
  `OOMPolicy=continue` making failures silent (the driver already aggregates
  per-arch codes, sets `RC=1`, fires Slack, `exit $RC` — the change makes
  failures **louder**).
- **Deploy asymmetry bites every time.** `deploy/systemd/*` is SYSTEM scope;
  `git pull` does not apply it. Always `sudo cp` + `daemon-reload`, then assert
  with `systemctl show`, and assert gmk `HEAD` == the expected merge SHA first
  (an aborted pull still prints "Updating a..b").
- **`rg -oh` prints ripgrep's help** — `-h` is `--help`, `-I` is `--no-filename`.
  Cost a wasted scan round.
- **`xargs -a` does not exist on macOS BSD xargs**; use
  `tr '\n' '\0' | xargs -0`.
- Counting `mcp__<server>__` mentions in transcripts measures the **deferred
  tool listing**, not invocations. Count `"name":"mcp__…"` (tool_use blocks) —
  the raw form over-counts by 10-80k per server.

## /doctor findings applied this session

Install clean (native 2.1.220 = latest), all configs parse, 33 agent defs valid,
no slow hooks (slowest median 128 ms, zero timeouts across 2,656 transcripts),
auto mode already default. Applied: **727 MB freed** (removed superseded
`~/.local/share/claude/versions/2.1.{217,218,219}`); disabled MCP servers
`finnhub` + `gemini` (0 invocations across all transcripts) and plugins
`cloudflare` + `frontend-design`. Backups at `~/.claude.json.doctor-bak`,
`~/.claude/settings.json.doctor-bak`.
**Correction worth remembering:** I first estimated the skill listing at ~11.8k
est. tokens; the real figure is **~1.7k**. The 145 `SKILL.md` on disk include
cached duplicate plugin versions, vendored `node_modules` skills, and the full
marketplace clones — only `<plugin>/<newest-version>/skills/*` is listed.
Validate disk scans against the live listing.

## Carried forward — still live from the prior handoff

`mem:handoff/_archive/session_handoff_2026-07-29_30_p1c1-dxpaper` holds the
dx-paper **#1545** work, all still open: (1) error surfacing (six `Error → []`
coercions still let a failed flatten certify a clean one), (2) cross-engine
flatten ownership across the 9 instances, (3) the assigned-shares hole. Also
still open there: the **Alpaca drop-ins exist only on gmk**, not in the repo;
two buy-to-close orders on SHORT puts in Festina's old account to verify;
`data/festina_live_hwm.json` stale since 2026-06-26; and the
`test_ttl_serves_cached` 100 ms CI flake.
