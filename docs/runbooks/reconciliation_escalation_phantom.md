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

## TL;DR — this is a known benign phantom. Do **not** re-investigate from scratch.

If a dispatch session is handed one of these OPS_TICKETs, it is the same
well-characterized pattern below. The correct outcome is *not* a new code PR —
four downstream mitigations are already in flight (table below), and the one
remaining real fix (source suppression) is an **operator decision reserved for
Rich** because it changes risk-detection semantics that also guard live books.

This ticket has already recurred at least five times (OPS_TICKET #1371, #1388,
#1393, #1404, #1460 — trip ids 440/221/301/461/…). `trip_id` is **not a stable
cross-environment handle**: the same numeric id maps to unrelated `sibyl_events`
rows in dev vs gmk (e.g. dev id 440 is a *settlement* event, not the recon trip).
Key on **reason**, never on `trip_id`.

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

### Open question (the part that needs gmk data + Rich)

Even with the balance skip and the empty-book guard in place, the cluster still
fires on **non-empty** books (e.g. the 2026-06-03 fire: 6 open positions, 6.3%
drawdown from peak — still triaged WATCH/benign). The exact residual trigger on
a non-empty paper book (a position- or fill-category critical discrepancy that is
benign in paper mode) is **not yet root-caused** from gmk reconciliation-report
data. That inspection, and any change to *stop the trip at the source*, is the
operator decision in the last section — it is deliberately **not** auto-fixed
because the same `Reconciler` protects live books, where a position/fill
discrepancy is real drift that *must* halt trading.

## The four mitigation layers (all downstream of the trip)

None of these silences the source trip; they stop the *noise* it generates. As
of 2026-06-11 all four are **OPEN, not merged to `main`** — so on a fresh `main`
checkout the raw flood behavior is still present until they land.

| PR | Branch | Layer | File | What it covers |
|----|--------|-------|------|----------------|
| #854 | dispatch-31 | hermetic + idempotent enqueue | `learning/kill_switch_investigator.py` | `_enqueue_gap_ticket` injects `ResearchQueue` (no phantom test-pollution rows) + dedups open `(origin,reason,domain)` |
| #861 | dispatch-34 | benign classification | `learning/kill_switch_investigator.py` | `BENIGN_NO_FIX_REASONS = {"reconciliation_escalation"}` → skip the gap OPS_TICKET on the no-diff path (a no-fix outcome is *expected* here) |
| #862 | dispatch-35 | converter drains, doesn't route | `scripts/ops_tickets_to_dispatch.py` | `_is_benign_no_route` completes the already-queued ticket with a `benign_skip` outcome instead of burning a dispatch session |
| #863 | dispatch-36 | surfacing / legibility | `risk/kill_switch.py` | `format_trigger_metric(reason, value)` renders counts as `"3"`, not `"300%"`, at repr/trigger-log/lessons-summary |

`#861` is the most direct fix for *this* ticket's symptom (the OPS_TICKET
creation). It and `#854` edit the same no-diff block; `#862`/`#863` are different
files. **Merging `#861` (and `#854`) is the durable resolution for the
ticket-flood half of this issue.**

## Decision tree — handed a `reconciliation_escalation` OPS_TICKET

1. **Is `reason == "reconciliation_escalation"` and `origin ==
   kill_switch_no_playbook`?** → It's this phantom. Do **not** open a new
   `kill_switch_investigator.py` / `ops_tickets_to_dispatch.py` / `kill_switch.py`
   PR — you will conflict with #854/#861/#862/#863. Go to 2.
2. **Are #854 and #861 merged yet?** If not, the highest-value action is to get
   them reviewed/merged (they are the design-appropriate fix), not to write a
   fifth parallel layer.
3. **Does the operator want the trip silenced at the source?** That is the only
   genuinely new work, and it is Rich's call (next section). Without sign-off,
   leave the source trip as-is — the auto-handler loop is doing its job.
4. **Anything that looks different** (a *non*-paper book, a real balance/position
   discrepancy, equity actually falling) → that is *not* this phantom; investigate
   normally.

## The one open decision (needs Rich — do not auto-apply)

Stopping the trip at the source means making the `Reconciler` *not* report
`critical_count > 0` for the benign non-empty-paper-book case (or making
`LiveTrader` not escalate it). Exact loci:

- `src/sibyl/execution/live_trader.py` ~2442–2535 — escalation counter + empty-book
  guard (`positions==0 AND orders==0`). Extending the guard to the non-empty
  benign case is the candidate change.
- `src/sibyl/execution/reconciliation.py` ~519–548 (`_check_balance`) and the
  position/fill checks — where a discrepancy is classified `critical` vs `warning`.

**Why it is gated:** the same `Reconciler` and escalation path run on **live**
books, where a persistent position/fill mismatch is genuine broker drift that
*must* latch the kill switch. Loosening the critical classification or the
escalation guard risks masking real drift on a live book. This is a risk-gate
semantics change, so it requires operator sign-off — it is explicitly out of
scope for the autonomous investigator/flywheel.

If/when Rich approves source suppression, the safest shape is a **paper-mode-only**
relaxation (mirroring the existing `reconcile_balance=not paper` precedent):
suppress the *escalation* for paper traders on a non-empty book when the only
critical discrepancies are paper-ledger artifacts, while leaving real-exchange
escalation untouched and preserving the independent drawdown / daily-loss / CVaR
layers (which already protect against real loss).

A complementary, lower-risk option that does **not** touch any gate: seed a
`PlaybookStore` row (`trigger_kind="kill_switch"`, `signature="reconciliation_escalation"`)
documenting the diagnose→verify→operator-clear procedure. Because the investigator
only enqueues the gap ticket when `not playbooks`
(`kill_switch_investigator.py` ~300), a matching playbook both suppresses the
`kill_switch_no_playbook` ticket *and* gives the LLM consistent context. Caveat:
a no-fix benign playbook never resolves to `succeeded`, so it would auto-deprecate
after `DEPRECATE_MIN_APPLICATIONS` (3) applications — `#861`'s
`BENIGN_NO_FIX_REASONS` is the more design-aligned mechanism for "this reason
legitimately produces no fix."

## See also

- Memory: `project_reconciliation_escalation_noise.md` (full per-PR history).
- `.claude/rules/kalshi-betting.md` — why only critical-escalation reasons warrant
  an investigator turn.
- Prior auto-investigation artifact: `data/kill_switch_investigations/298.response.md`
  (2026-05-26 crypto trip postmortem).
- `docs/runbooks/dispatch-autonomous-dev-loop.md` — how OPS_TICKETs become
  dispatch sessions (the loop this phantom was flooding).
