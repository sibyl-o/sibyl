# `data/` — Runtime data store

State, ingest outputs, and persistent JSONL logs that runtime code reads/writes. The repo carries only the directory structure + a few seed files; per-environment populated data is gitignored.

## Audit-trail files (disambiguation)

Two JSONL files have similar names but **DIFFERENT schemas and writers**. Distinguishing them mid-debug has bitten audits more than once (`docs/audits/2026-05-21/00-summary.md §5`).

| Path | Schema | Writer | Purpose |
|---|---|---|---|
| `data/audit/trading_audit.jsonl` | `{timestamp, event_type, contract_id, ...}` — 9 event types per ADR-006 §C2 | `sibyl.monitoring.audit_trail.AuditTrail.append` | Per-trade compliance log. Read by `/audit` portal page + `/api/portal/audit/events`. Daily-rotated. |
| `data/audit_trail.jsonl` | `{ts, event, domain, decision, ...}` — autopilot retrain decisions | `sibyl.autopilot.retrain_loop` (`autopilot_canary` event) | Autopilot decision log (whether to promote candidates, retrain triggers). Different schema, **no `event_type` field**. |

If you `tail data/audit_trail.jsonl` expecting trading events, you get autopilot canary rows. The schemas don't overlap; mixing them confuses any consumer that expects `event_type`.

**When auditing event distribution**, always use `data/audit/trading_audit.jsonl` (subdirectory). Example:
```bash
tail -500 data/audit/trading_audit.jsonl | python3 -c "
import sys, json, collections
c = collections.Counter()
for line in sys.stdin:
    if line.strip():
        c[json.loads(line).get('event_type', 'NONE')] += 1
print(dict(c))
"
```

## Other runtime files (representative; not exhaustive)

| Path | Writer | Reader |
|---|---|---|
| `data/festina/<source>.json` | per-source CLI/timer (e.g. `sibyl-festina-uw-scoring.service`, OCaml `sibyl-dx festina-write`) | `FileBackedSource` → Festina composite |
| `data/futures/<ROOT>_continuous.parquet` | `sibyl-futures-continuous.timer` (daily 22:00 UTC) | `parquet_series_fetcher` → TSMOM strategy |
| `data/dashboard-audit/<ts>/audit.{txt,html,png,detail.json}` | dashboard self-audit timer | manual ops review |
| `data/equities/<table>/*.parquet` | per-source ingest jobs (UW, FMP, SEC, Finnhub) | equities feature extractor |
| `data/paper_<domain>_state.json` | live trader checkpoint | trader restart restore |

For domain-specific data conventions see the domain READMEs under `src/sibyl/domains/<domain>/README.md`.
