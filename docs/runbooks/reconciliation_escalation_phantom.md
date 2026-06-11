# Runbook: `reconciliation_escalation` kill-switch phantom

## Symptom

The autonomous flywheel keeps opening OPS_TICKETs of this exact shape:

```
origin = kill_switch_no_playbook
reason = reconciliation_escalation
domain = crypto | nhl | mlb | weather | futures   (equity-invariant)
payload = {"trip_id": <N>}
note   = "kill-switch trip had no prior playbook and produced no fix"
```

Anomaly-triage / the dashboard render the trip as **`value=300.00% / threshold=300.00%`**.
The cluster has fired and auto-handled continuously since 2026-05-14 (20+
instances), spanning a wide equity range ($977–$10,655). It triages as
`DISMISS`/`WATCH` and has **never** corresponded to real broker drift or a real
loss.

## TL;DR — RESOLVED (2026-06-11). Known benign phantom; do **not** re-investigate or add a code layer.

If a dispatch session is handed one of these OPS_TICKETs, it is the same
well-characterized pattern below, and **the full fix stack is now merged to
`main`** (table below). The correct outcome is *not* a new code PR — every locus
is already sealed, so a new layer only adds merge friction. Confirm the
trip-id↔test mapping, then the action is **operator housekeeping: close the
OPS_TICKET.** A ticket reaching a dispatch session *at all* now is residue that
was **queued before #862's converter-drain merged**; #862 drains future ones
before they ever spawn a session.

Both source vectors are sealed in `main`: **#868** (`4fda2135`, test-pollution —
an autouse `tests/unit/learning/conftest.py` fixture no-ops
`ResearchQueue.enqueue` so no-diff unit tests can't write phantom rows) and
**#886** (`da364399`, the real gmk paper-mode trip — `live_trader.py` no longer
escalates a persistent recon-critical in paper mode).

This phantom recurred ~10 times before resolution (OPS_TICKET #1371 / #1381 /
#1388 / #1393 / #1404 / #1460 / #1674 / #1691 / #1694 / #1701 — trip ids
210/221/301/320/440/461/…). `trip_id` is **not a stable cross-environment
handle**: the same numeric id maps to unrelated `sibyl_events` rows in dev vs gmk
(e.g. dev id 440 is a *settlement* event, not the recon trip). Key on **reason**,
never on `trip_id`.

## Why it is benign — the `300%/300%` is a structural identity, not a 3× breach

There are two *different* "300%" numbers in this story; don't conflate them.

1. **The trip's `value`/`threshold`.** When reconciliation reports
   `critical_count > 0` for `reconciliation_escalation_threshold` (default **3**)
   consecutive cycles, `LiveTrader` fires the kill switch with
   `value = consecutive_recon_critical` and `threshold = threshold` — **both
   equal to 3** the first time `consecutive >= threshold`
   (`src/sibyl/execution/live_trader.py` ~2499). They are *always equal at the
   trip* (a structural identity), so the blanket `:.2%` formatter renders them as
   `300.00% / 300.00%`. That reads like a 3× breach but means "3 consecutive
   critical rounds == the 3-round threshold." PR #863 makes this render legible
   (count → `"3"`, not `"300%"`).

2. **The reconciliation *ratio* on a truly-empty book.** A separate coincidental
   "300%" in the empty-book arithmetic — already neutralized by the empty-book
   guard (`live_trader.py` ~2459: `positions==0 AND orders==0` resets the counter
   and never escalates).

The dominant *original* root cause — paper-mode **balance** drift — is also
already fixed: paper traders are wired `reconcile_balance=not paper`
(`src/sibyl/cli/factory.py` ~2914) so the in-process paper "exchange" balance is
never reconciled against the `PnLTracker` cash ledger (the two are different
representations of the same paper money and never move in lockstep; see
`src/sibyl/execution/reconciliation.py` ~160–171).

### The non-empty-book residual — root-caused and fixed for paper (#886)

Even with the balance skip and the empty-book guard in place, the cluster also
fired on **non-empty** books (e.g. the 2026-06-03 fire: 6 open positions, 6.3%
drawdown from peak — still triaged WATCH/benign; and gmk trip 706 on 2026-06-11
with positions_open=9). That residual trigger — a position/fill critical
discrepancy that is benign in *paper* mode (the `PnLTracker` view vs the
`PaperMarketClient` view, two representations of the same paper money never kept
in lockstep) — is now fixed by **#886** for paper mode (see the source-suppression
section below). The same `Reconciler` still protects **live** books, where a
position/fill discrepancy is real drift that *must* halt trading — so the live
escalation path is deliberately unchanged.

## The mitigation layers — all merged to `main` (2026-06-11)

Two layers seal the *source* (no more phantom rows are ever written); the rest
stop residual *noise* and make the trip legible. All have landed on `main`:

| PR | Commit | Layer | File | What it covers |
|----|--------|-------|------|----------------|
| #861 | `5c914db4` | benign classification | `learning/kill_switch_investigator.py` | `BENIGN_NO_FIX_REASONS = {"reconciliation_escalation"}` → skip the gap OPS_TICKET on the no-diff path (a no-fix outcome is *expected* here) |
| #862 | `cb36c0b2` | converter drains, doesn't route | `scripts/ops_tickets_to_dispatch.py` | `_is_benign_no_route` completes an already-queued ticket with a `benign_skip` outcome instead of burning a dispatch session |
| #863 | `506a5a19` | surfacing / legibility | `risk/kill_switch.py` | `format_trigger_metric(reason, value)` renders counts as `"3"`, not `"300%"`, at repr/trigger-log/lessons-summary |
| #867 | `0d550817` | this runbook | `docs/runbooks/…` | the triage doc you are reading |
| **#868** | `4fda2135` | **test-pollution source seal** | `tests/unit/learning/conftest.py` | autouse fixture no-ops `ResearchQueue.enqueue` so no-diff unit tests can't write phantom rows |
| **#886** | `da364399` | **real paper-trip source seal** | `execution/live_trader.py` | persistent recon-critical in paper mode no longer trips the kill switch |
| #888 | `51f22e5a` | red-`main` fix | `tests/unit/learning/test_gap_ticket_isolation.py` | repoints #868's seal-characterization test off the now-benign recon path (resolves the #861↔#868 test conflict) |

PR **#854** (a hermetic/idempotent `_enqueue_gap_ticket` rewrite) was the
original prod-source candidate but became **redundant** once #868 sealed the
test source and #886 sealed the real source — it is stale/closeable. The
investigator already 24h-dedups at the artifact layer, so the only unmerged-and-
marginal bit (`ResearchQueue.find_open_by_payload`) is not needed.

## Decision tree — handed a `reconciliation_escalation` OPS_TICKET

1. **Is `reason == "reconciliation_escalation"` and `origin ==
   kill_switch_no_playbook`?** → It's this phantom, and it is **already fixed in
   `main`** (table above). Do **not** open a new
   `kill_switch_investigator.py` / `ops_tickets_to_dispatch.py` / `kill_switch.py`
   / `live_trader.py` PR — every locus is sealed; a new layer only adds merge
   friction. Go to 2.
2. **Confirm the trip-id↔test mapping** (sanity check): the no-diff
   `handle(trip_id=<N>, …)` unit cases in
   `tests/unit/learning/test_kill_switch_investigator.py` are the phantom source
   (e.g. trip **221/nhl** = `test_different_domain_not_deduped`, **320/crypto** =
   `test_packet_response_and_prompt_files_written`, **210/crypto** =
   `TestDedup::test_force_bypasses_dedup`). If it maps, it's residue queued
   **before #862's drain merged**. The action is **operator housekeeping: close
   the OPS_TICKET** — no code. #862 drains future ones automatically.
3. **Anything that looks different** (a *non*-paper book, a real balance/position
   discrepancy, equity actually falling) → that is *not* this phantom; investigate
   normally.

## Source suppression — landed for paper (#886), still gated for live

Stopping the trip at the source means not *escalating* the benign
non-empty-paper-book case. **#886 (`da364399`) did exactly this** — the
paper-mode-only relaxation this runbook previously recommended as the safe shape,
mirroring the `reconcile_balance=not paper` precedent. Loci:

- `src/sibyl/execution/live_trader.py` ~2475–2505 — the escalation counter now
  branches on `paper_mode = self._config.mode == "paper"`: in paper mode a
  persistent recon-critical is **warn-only** (logged, surfaced to the operator,
  no trip); the `elif … >= threshold` **live** branch still latches the kill
  switch. The empty-book guard (`positions==0 AND orders==0`) above is unchanged.
- `src/sibyl/execution/reconciliation.py` ~519–548 (`_check_balance`) and the
  position/fill `critical`-vs-`warning` classification — **unchanged** (untouched
  by #886).

**Still correctly gated (live books):** on a *live* book a persistent
position/fill mismatch is genuine broker drift that *must* latch the kill switch,
so the live `elif` branch is deliberately untouched. Real-loss protection in
paper mode still comes from the independent drawdown / daily-loss / CVaR layers;
the counter + alert path still runs so the divergence stays visible. Any change
to the *live* critical classification or escalation would be a risk-gate
semantics change — operator sign-off, explicitly out of scope for the autonomous
investigator/flywheel.

## See also

- Memory: `project_reconciliation_escalation_noise.md` (full per-PR history).
- `.claude/rules/kalshi-betting.md` — why only critical-escalation reasons warrant
  an investigator turn.
- Prior auto-investigation artifact: `data/kill_switch_investigations/298.response.md`
  (2026-05-26 crypto trip postmortem).
- `docs/runbooks/dispatch-autonomous-dev-loop.md` — how OPS_TICKETs become
  dispatch sessions (the loop this phantom was flooding).
