# Sibyl Logging & Traceability Audit — 2026-05-13

Triggered by the 2026-05-13 multi-domain outage (commit `376f3ce5`) plus dashboard error reports.
**Method:** three-way reconciliation — doc claims ↔ code reality ↔ live production state on gmk.

## Documents

- [`00-logging-traceability-audit.md`](./00-logging-traceability-audit.md) — top-level audit with TL;DR, methodology, substrate inventory, doc-claim gap matrix, trace-ID chain analysis, 2026-05-13 failure-mode coverage, soft-fail sweep, cross-process traceability, and P0/P1/P2 recommendations.

### Per-section sub-docs (one per dashboard surface)

- [`live.md`](./live.md) — Operator command center (`#live`). Risk gates, halts, broker, heartbeats. The page that rendered the 2026-05-13 cascade correctly but with empty audit context.
- [`strategies.md`](./strategies.md) — Strategy attribution + halt/resume (`#strategies`). Auto-halts vs operator-halts indistinguishable today.
- [`risk.md`](./risk.md) — Portfolio risk view (`#risk`). VaR/CVaR breaches not persisted; stress scenarios static.
- [`models.md`](./models.md) — Model registry (`#models`). Registry JSON-file backed; no change-log surface.
- [`markets.md`](./markets.md) — Data freshness + IPC + ingestion + options proxy (`#markets`). Front line of the heartbeat substrate; alert SPOF confirmed.
- [`audit.md`](./audit.md) — Audit-trail browser (`#audit`). Ironically fed by an audit trail using 1 of 9 defined event types.
- [`chatops.md`](./chatops.md) — Approval queue + intake + scrapers + digests + lessons (`#chatops`). Empty digests panel = upstream synthesizer broken.
- [`festina.md`](./festina.md) — Festina operating mode (`#festina`). The most thoughtful logging story in the codebase; only producer (other than settlements) writing to `sibyl_events`.
- [`sports.md`](./sports.md) — NHL/MLB/NFL Kalshi opportunities (`#sports`). Dedup correctness invisible.
- [`alpha-health.md`](./alpha-health.md) — Discovery funnel + stagnation scorecard (`#alpha-health`). Black-box score; no funnel-stall alert.
- [`synthesis.md`](./synthesis.md) — Architect / synthesizer state (`#architect`). Both halves of the autonomous learning loop are silently broken today.

## TL;DR (from top-level audit)

1. **Kill-switch trips never reach `sibyl_events` (PG).** 10 events in `trades.jsonl`, 0 in PG. Risk-gates panel is a structural false negative until postmortem P1 §7 ships.
2. **9-event audit trail is a 1-event store.** 3,192 OPERATOR_OVERRIDE rows on gmk; 0 of the other 8 event types ever written. `CLAUDE.md` says "8" — doc/code drift.
3. **Trace-ID propagation is 4/6 hops.** Within Python: end-to-end works (2,583/18,844 prod lines tagged). Across PG event bus and OCaml IPC: trace_id is dropped.
4. **6 of 28 data sources stale right now**, including Supervisor at 29h vs a 10-min threshold. Freshness alert in cooldown; operator not paged.
5. **3 systemd units currently failing** with no dashboard surface (supervisor-watch, ingest-crypto-intraday, lessons-daily-synth).

## Top recommendations

- **P0 — R-P0-1:** Wire `KillSwitch._trigger()` to `PgEventBus.publish()` (postmortem Action P1 §7).
- **P1 — R-P1-1:** Add `trace_id` to `SettlementEvent` + `_serialize_settlement()`.
- **P1 — R-P1-2:** Add `correlation_id` to the 6 Python↔OCaml IPC message types.
- **P1 — R-P1-3:** Either wire or remove the 8 unused audit event types.
- **P2:** Several drift fixes (CLAUDE.md "8" → "9", `localhost:5433` → `5432`); panel additions for failed units, handler error rate, three-state staleness.

## Out-of-scope discoveries (filed as TODOs)

See top-level audit §10 for the table. As of audit time: 10 TODOs (#12–#21) covering supervisor TypeError, stale CLI flags, broken synthesizer fallback, doc drift, unused audit types, ownership anomalies, missing files, long-failing units, noisy risk gates, and the empirically-confirmed kill-switch persistence gap.

## Evidence

All findings cite either:
- A file:line in the Sibyl codebase, or
- A specific endpoint response from `https://sibyl.oldham.io` (captured 2026-05-13 ~16:00 UTC), or
- A specific output from read-only SSH commands on gmk (also 2026-05-13 ~16:00 UTC).

Reproducible verification commands are in the top-level audit appendix §12.F.
