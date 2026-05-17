# Plan — JSON↔PG model registry reconciliation

**Status**: proposed (2026-05-17)
**Owner**: operator + next session pick-up
**Audit hook**: closes `models/registry_json_pg_consistency` block_deploy on gmk
**Related**: ADR-005 §autonomous-learning (registry-as-SOT goal), ADR-006 §C7 (registry consistency)

## TL;DR

- The "99 model JSON↔PG mismatch" surfaced by today's gmk audit isn't a `status` disagreement — it's a one-sided gap. PG `model_registry` has **0 rows**; JSON `models/registry.json` has 100. **All 100 audit drifts are `only_in_json`**, including all 6 production models + 1 shadow_production.
- Root cause: `SIBYL_REGISTRY_BACKEND` defaults to `"json"` on gmk; the PG backend implementation exists but was never operationalized. The autopilot's `register_model()` writes JSON only.
- This isn't a "decide which backend wins" problem — JSON IS de facto canonical. The right move is to **promote PG to SOT** per ADR-005's intent, **backfill PG from JSON once**, **flip the env var**, and **deprecate the JSON write path** (keep JSON as a periodic read-only dump for git-committed observability).

## Evidence captured today

`uv run sibyl audit pipeline --surface models/registry_json_pg_consistency` on gmk (with `SIBYL_AUDIT_ENFORCE_PROD=1`) returned:

```
Total drifts: 100
By kind: {'only_in_json': 100}
By domain: {'crypto': 38, 'economics': 3, 'equities': 47, 'mlb': 4, 'nfl': 3, 'nhl': 3, 'weather': 2}
Live (touches production/shadow):
  crypto_v16b         [crypto]    json=production         pg=None
  equities_v7         [equities]  json=production         pg=None
  equities_v8c        [equities]  json=shadow_production  pg=None
  mlb_v1              [mlb]       json=production         pg=None
  nfl_v3              [nfl]       json=production         pg=None
  nhl_v1              [nhl]       json=production         pg=None
  weather_v2          [weather]   json=production         pg=None
```

`psql -c "SELECT count(*) FROM model_registry"` on gmk: **0 rows**.

`/etc/sibyl/env` on gmk: `SIBYL_REGISTRY_BACKEND` is **unset** → defaults to `"json"` at `src/sibyl/models/registry.py:98`.

## Substrate that already exists

- **`scripts/migrate_json_to_pg.py`** — supports `--dry-run`, `--verify`, `--reverse`.
- **`sibyl.models.registry_diff.compare_backends()`** — gives us the diff structure used by the audit. Already in use.
- **`migrations/versions/003_registries_and_state.py`** — created `model_registry` table months ago; just never got written to.
- **`ModelRegistry(backend="pg")`** at `src/sibyl/models/registry.py` — full implementation of PG reads/writes (`SELECT` / `INSERT` / `UPDATE` paths verified at lines 220, 268, 333, 354, 365, 377, 383, 390, 397, 404).

## Decision space

### Option 1 — Promote PG to SOT, JSON becomes read-only snapshot ✅ RECOMMENDED

- Set `SIBYL_REGISTRY_BACKEND=pg` in gmk's `/etc/sibyl/env`.
- Run `scripts/migrate_json_to_pg.py` to backfill all 100 entries.
- Verify with `--verify` + audit re-run (expect block_deploy → info).
- Modify `register_model()` callers so they only write PG when backend=pg. Already what the code does.
- Add a periodic `dump_pg_registry_to_json.py` cron (daily) so `models/registry.json` stays git-committed-fresh for offline observability and Mac-side reads. The JSON becomes a downstream artifact.

**Pros**: matches ADR-005 intent; SQL queries enable Grafana panels; multi-host safe; no dual-write inconsistency risk.

**Cons**: requires the audit to be in `SIBYL_AUDIT_ENFORCE_PROD=1` mode to also assert "PG count > 0" — extending the audit by ~5 lines.

### Option 2 — Accept JSON as SOT, deprecate PG `model_registry`

- Drop migration 003's `model_registry` table.
- Remove `ModelRegistry(backend="pg")` code path.
- Mark the audit check as deprecated; remove the `compare_backends()` machinery.
- Update ADR-005 to say "registry is JSON-only; PG is for events/lessons/positions, not models."

**Pros**: matches operational reality; no migration risk; less code.

**Cons**: forfeits SQL queryability and the dashboard's planned model-registry panel; can't enforce ACID on multi-process writes (autopilot vs operator promote); JSON locking pattern is fragile.

### Option 3 — Dual-write JSON + PG

- Modify `ModelRegistry` to write BOTH backends on every `register_model()`.
- Keep `SIBYL_REGISTRY_BACKEND` for read-time precedence.

**Pros**: belt-and-suspenders.

**Cons**: highest-risk drift mode (any transaction failure silently splits the two backends — exactly what the audit catches today, but recurrent); doubles I/O; harder to reason about which side "won" a race.

## Recommended sequence (if Option 1)

```
                  ┌────────────────────────────────────────┐
                  │ Step 1 — backfill (one-shot, ~5 min)   │
                  │                                        │
                  │ ssh gmk:                               │
                  │   ./.venv/bin/python                   │
                  │     scripts/migrate_json_to_pg.py      │
                  │     --dry-run    # preview             │
                  │     scripts/migrate_json_to_pg.py      │
                  │                  # apply               │
                  │     scripts/migrate_json_to_pg.py      │
                  │     --verify     # round-trip check    │
                  └────────────────┬───────────────────────┘
                                   │
                  ┌────────────────▼───────────────────────┐
                  │ Step 2 — flip backend env (atomic)     │
                  │                                        │
                  │ sudo edit /etc/sibyl/env:              │
                  │   SIBYL_REGISTRY_BACKEND=pg            │
                  │                                        │
                  │ Then daemon-reload for any service     │
                  │ whose ExecStart re-reads /etc/sibyl/env│
                  │ (paper-traders + autopilot + tasks).   │
                  │ Most pick it up on next ExecStart      │
                  │ since EnvironmentFile= directive       │
                  │ re-reads per-invocation.               │
                  └────────────────┬───────────────────────┘
                                   │
                  ┌────────────────▼───────────────────────┐
                  │ Step 3 — verify audit flips green      │
                  │                                        │
                  │ SIBYL_AUDIT_ENFORCE_PROD=1 \           │
                  │   ./.venv/bin/sibyl audit pipeline     │
                  │   --surface models/                    │
                  │                                        │
                  │ Expect: 0 drifts, status=info.         │
                  └────────────────┬───────────────────────┘
                                   │
                  ┌────────────────▼───────────────────────┐
                  │ Step 4 — periodic JSON snapshot timer  │
                  │                                        │
                  │ New unit:                              │
                  │   sibyl-registry-json-snapshot.service │
                  │   sibyl-registry-json-snapshot.timer   │
                  │ Daily 03:00 UTC. Runs:                 │
                  │   sibyl model dump-registry            │
                  │     --output /home/sibyl/sibyl/models  │
                  │             /registry.json             │
                  │ Commits + pushes via deploy hook OR    │
                  │ leaves uncommitted (git-ignored).      │
                  │                                        │
                  │ CLI subcommand `sibyl model            │
                  │   dump-registry` needs to be added —   │
                  │ ~20 LOC reading via ModelRegistry      │
                  │ (backend=pg) and writing JSON in       │
                  │ existing schema shape.                 │
                  └────────────────┬───────────────────────┘
                                   │
                  ┌────────────────▼───────────────────────┐
                  │ Step 5 — extend audit to gate on       │
                  │          "PG has rows" in prod mode    │
                  │                                        │
                  │ src/sibyl/auditing/checks/models.py:   │
                  │ when SIBYL_AUDIT_ENFORCE_PROD=1 and    │
                  │ pg_count == 0, raise block_deploy.     │
                  │ Catches the inverse failure mode       │
                  │ (autopilot writing JSON instead of PG  │
                  │ if backend env var ever unsets).       │
                  └────────────────────────────────────────┘
```

## Per-status migration policy

All 100 entries are `only_in_json`. None require complex reconciliation (no status mismatches to resolve). The migration is mechanical.

| Status bucket | Count | Migration concern |
|---|---|---|
| production | 6 | Critical — verify each is reachable via `ModelRegistry.get_production(domain)` post-migration. |
| shadow_production | 1 | `equities_v8c` — verify via `get_shadow_production("equities")`. |
| candidate | (varies) | Low-risk — autopilot's promotion logic uses `get_by_id` which works for any status. |
| deprecated | (largest bucket — ~50 per `CLEANUP_POLICY.md`) | Bookkeeping. Migrate as-is; future cleanup runs on PG-side after migration. |
| experimental | (~30) | Bookkeeping. Same as deprecated. |

The migrate script handles the mapping. The verification step (Step 1's `--verify`) re-reads both and asserts row-by-row identity.

## Per-status verification matrix

```sql
-- After Step 2 (flip backend), each of these MUST return a row:
SELECT 'equities prod' AS check, model_id, status
  FROM model_registry WHERE domain = 'equities' AND status = 'production';
SELECT 'equities shadow' AS check, model_id, status
  FROM model_registry WHERE domain = 'equities' AND status = 'shadow_production';
SELECT 'crypto prod' AS check, model_id, status
  FROM model_registry WHERE domain = 'crypto' AND status = 'production';
SELECT 'nfl prod' AS check, model_id, status
  FROM model_registry WHERE domain = 'nfl' AND status = 'production';
SELECT 'nhl prod' AS check, model_id, status
  FROM model_registry WHERE domain = 'nhl' AND status = 'production';
SELECT 'mlb prod' AS check, model_id, status
  FROM model_registry WHERE domain = 'mlb' AND status = 'production';
SELECT 'weather prod' AS check, model_id, status
  FROM model_registry WHERE domain = 'weather' AND status = 'production';
```

Expected: 7 rows. If any are missing, the migration didn't catch them — re-run `--verify` against JSON.

## Ongoing prevention

After Step 5, **three** mechanisms prevent recurrence:

1. **Single SOT** — PG is the only place `register_model()` writes. No dual-write race.
2. **Audit gate in prod** — `SIBYL_AUDIT_ENFORCE_PROD=1` audit run blocks deploy if PG has 0 rows OR if JSON snapshot is stale (added to the same check).
3. **Snapshot timer** — daily `dump-registry` keeps JSON read-only-fresh; staleness becomes a `data/freshness` warn signal feeding the existing dashboard.

## Risk register

| Risk | Mitigation |
|---|---|
| Autopilot processes hold the old env var in memory and keep writing JSON | Each `register_model()` call constructs a fresh `ModelRegistry` reading `os.getenv()` at instantiation. Restart the autopilot service after Step 2 to force re-read. |
| `migrate_json_to_pg.py` fails on a malformed JSON entry | Script's `--dry-run` surfaces this before Step 1's real run. Per-row failures emit `console.print()` so issues are visible. |
| Race during Step 1 (autopilot trains a model mid-migration) | Window is ~5 min. Either (a) `systemctl --user stop sibyl-feature-autopilot.timer sibyl-retrain-equities.timer` for the duration, or (b) accept that a mid-migration write goes to JSON and is picked up on the next audit. |
| Mac-side dev environment reads `models/registry.json` directly | Step 4's snapshot timer keeps it fresh-enough (24h lag). For sub-day freshness, point Mac at gmk's PG via `DB_HOST=192.168.1.5`. |
| ADR-006 §C7 (release-gate registry consistency) currently checks JSON only | After Step 4, `scripts/release.sh` reads the same `models/registry.json` snapshot, so the gate still works — but it now lags by ≤24h. Acceptable. |

## Not in scope

- **Research registry** (`research/registry.json` ↔ PG `research_registry`): same pattern likely exists. Audit doesn't currently flag it. Defer to a separate plan once `model_registry` is reconciled.
- **`paper_trading_state` / `allocation_state` PG tables**: PG-only today; no JSON twin. Not part of this reconciliation.
- **Migrating Mac local development** to PG-backed registry: Mac runs entirely off JSON for offline dev; setting `SIBYL_REGISTRY_BACKEND=pg` on Mac would require a local PG with the data. Out of scope.

## Sizing

| Step | Effort | Blocker risk |
|---|---|---|
| 1 — backfill | XS (5 min, scripted) | LOW |
| 2 — flip env | XS (1 line edit + service restart) | LOW |
| 3 — verify | XS (audit re-run) | LOW |
| 4 — snapshot timer | S (~30 LOC for `sibyl model dump-registry` CLI + 2 unit files) | LOW |
| 5 — extend audit | XS (~5 LOC in `auditing/checks/models.py`) | LOW |
| **Total** | **S/half-day** | **LOW** |

The plan is small in code-size; the only judgement call is the Option 1/2/3 decision above. Recommend Option 1.

## TODO breakdown for the next session

- [ ] **A1** — Decide Option 1 vs Option 2 (Option 3 dismissed as worst-of-both). Default to Option 1.
- [ ] **A2** — On gmk: `scripts/migrate_json_to_pg.py --dry-run` → review console output → `--apply` → `--verify`. Expect exit 0.
- [ ] **A3** — On gmk: `sudo` edit `/etc/sibyl/env` to add `SIBYL_REGISTRY_BACKEND=pg`. Restart `sibyl-feature-autopilot.service` and the 7 paper-trader services so they pick up the new env on next fire.
- [ ] **A4** — On Mac: re-run `sibyl audit pipeline --surface models/` with `SIBYL_AUDIT_ENFORCE_PROD=1` against gmk's PG (via SSH or by pointing local DB env to gmk). Expect 0 drifts.
- [ ] **A5** — Add `sibyl model dump-registry` CLI subcommand (~20 LOC reading via `ModelRegistry(backend="pg")` and writing JSON).
- [ ] **A6** — Create `deploy/systemd-user/sibyl-registry-json-snapshot.{service,timer}` — daily 03:00 UTC. Wire via `sync_user_units.sh`.
- [ ] **A7** — Extend `check_registry_json_pg_consistency` so that under `SIBYL_AUDIT_ENFORCE_PROD=1`, an empty PG `model_registry` is itself a block_deploy (catches the inverse failure mode).
- [ ] **A8** — Add note to `docs/adr/005-autonomous-multi-domain-learning.md`: registry SOT decision recorded; PG is canonical; JSON is a daily snapshot.
