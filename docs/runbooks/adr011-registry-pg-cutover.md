# Runbook: ADR-011 Phase 1 — Registry → PostgreSQL cutover (gmk)

> **✅ EXECUTED on gmk 2026-06-02** (supervised). Outcome: backend flipped to `pg`
> (`/etc/sibyl/env` line 67), PG backfilled 148 models + 405 research, `dl_expert` gate
> verified still **5** under pg, the 7 production/shadow models unchanged, paper-crypto
> reloaded `crypto_v16b` + ran a clean cycle, divergence **0/0**, `registry.json` untracked.
> §2 (branch restore) + §5 (`git reset`) were no-ops — gmk was already on `main` 0/0 via #609.
> Soak (§6) watched over the following flywheel cycle. Kept below as the reusable procedure.

**Owner:** operator (run at the gmk console / supervised SSH — touches the live money box)
**Risk:** medium. The live-**order** path is registry-independent (model selection is
config-`model_dir`-pinned, proven by the cutover-mapping workflow), so this cannot route a
wrong model into trades. The risk is in the registry **write** path, the `dl_expert` gate,
and the gmk branch/divergence — all reversible (`json` registry stays intact throughout).
**Goal:** make PostgreSQL the registry source of truth so the flywheel stops committing
`registry.json` to gmk's own `main` (the prod-`main` divergence), with zero change to which
model trades.

Do **not** run this unattended. Every step has a verify + rollback; stop at the first
verify that fails.

---

## 0. Code that must be MERGED before this pass (do not start until all ✅)

| PR | What | State |
|----|------|-------|
| #601 | migration `031` widens `model_registry.status` CHECK | ✅ merged |
| #602 | `scan_models_dir`/`_auto_register_model` honor `SIBYL_REGISTRY_BACKEND` | ✅ merged |
| #603 | USB borg backup targets the USB (env-precedence fix) | ✅ merged |
| #608 | tags → PG: `model_registry.tags` column (migration `032`) + `_pg_upsert`/`migrate_models` carry tags + `count_dl_experts` reads via the registry + the **`sibyl model tag <id> <tag> [--remove]`** CLI (the going-forward mechanism). | ✅ merged |
| #609 | flywheel scripts + `sibyl-cleanup-models.service` stop committing `registry.json`; `.gitignore` + `git rm --cached`; new **`sibyl model export-json`** regenerates the gitignored file from the backend; against-the-file tests guarded/tolerant of its absence. | ✅ merged |

**Why #608 was a hard blocker (now resolved):** `dl_expert` tags were an operator-managed
`registry.json` field **not** on `ModelEntry`/PG, and nothing in code wrote them, while the
ADR-005 `dl_expert` gate sits **at its 5/5 threshold**. Flipping to PG without persisting
tags would drop `count_dl_experts()` to 0 and silently re-freeze the deep hedger. #608 added
the `tags` column + migrate path (carries the existing 5) and the `sibyl model tag` CLI as
the going-forward mechanism, so the gate stays at 5 across the flip.

---

## 1. Pre-flight (read-only — snapshot the "before" so we can prove "after" is unchanged)

```bash
ssh gmk
cd /home/sibyl/sibyl

# 1a. host healthy + reachable
uptime; systemctl is-active ssh
cat /proc/loadavg            # not spiking (load < ~cores); CI not hammering

# 1b. current git + DB + registry state — RECORD these
git rev-parse --abbrev-ref HEAD                          # expect research-audit/ticket-19-... (drift)
git rev-list --left-right --count origin/main...HEAD     # the divergence
uv run sibyl db status | grep -i revision                # current alembic rev
python3 -c "import json;d=json.load(open('models/registry.json'));e=d.values() if isinstance(d,dict) else d; print('dl_expert:', sum(1 for v in e if isinstance(v,dict) and 'dl_expert' in (v.get('tags') or [])))"   # expect 5

# 1c. RECORD the production + shadow model per domain (the invariant to preserve)
uv run sibyl model list 2>/dev/null | grep -iE 'production|shadow' | tee /tmp/pre-cutover-models.txt

# 1d. fresh, restorable backup exists (whole-box rollback insurance)
sudo systemctl start sibyl-borg-backup.service && journalctl -u sibyl-borg-backup.service -o cat | tail -3
# confirm "borg create complete"
```

**Gate:** host healthy, you have the dl_expert count (5) + the per-domain production/shadow
list saved, and a fresh borg archive exists. If not → stop.

---

## 2. Restore gmk to `main` + pull the merged code  ⚠️ highest-risk step

gmk's deploy checkout is on `research-audit/ticket-19-…` (an autonomous routine left it
there). Moving to `main` changes the deployed working-tree code; **restart services after**
so they run the intended code.

```bash
# inspect what the research branch + dirty tree actually contain first
git status --short | head -40
git log --oneline origin/main..HEAD | head        # the local-only commits

# preserve anything real, then move to main
git stash push -u -m "pre-adr011-cutover $(date -u +%FT%TZ)"   # dirty files (models/registry churn)
git checkout main
git pull --ff-only origin main || git pull --rebase --autostash origin main
git rev-parse --short HEAD                          # must == origin/main
ls migrations/versions/031_model_registry_status_check.py   # #601 present
git grep -n 'honors SIBYL_REGISTRY_BACKEND' src/sibyl/models/registry.py   # #602 present
```

- **Verify:** `HEAD == origin/main`; `031`/#602/#603 present; `git status` clean (modulo the
  stash).
- **Rollback:** `git checkout research-audit/ticket-19-20260602 && git stash pop` (back to
  the prior deploy state), then restart services.
- **Note:** if the stash holds only `registry.json` churn + gitignored model dirs (expected),
  it can be dropped after the cutover. Inspect before dropping.

Restart the registry-touching services so they run the pulled code:
```bash
systemctl --user restart sibyl-dashboard.service        # + any user-scope readers
# (do NOT restart the live paper traders yet — that happens at the flip, §4)
```

---

## 3. Apply migration `031` + backfill PG (additive — PG not live yet)

```bash
uv run sibyl db status | grep -i revision      # before
uv run sibyl db migrate                         # applies 029,030,031 to head
uv run sibyl db status | grep -i revision      # expect 031

# backfill model_registry from the current registry.json (idempotent upsert)
uv run python scripts/migrate_json_to_pg.py     # migrate_models()
# (TAGS-PR must have taught migrate_models to carry tags; else backfill the 5 by SQL)

# parity check: PG vs json must agree, incl. v8c shadow + the 5 dl_expert tags
uv run python -m sibyl.models.registry_diff 2>/dev/null | tail -20
```

- **Verify:** `db status` == `031`; `registry_diff` shows **0 discrepancies** (esp. the
  shadow_production entry + 5 dl_expert tags present in PG).
- **Rollback:** PG is not read live yet (backend still `json`). `TRUNCATE model_registry;`
  and/or `uv run sibyl db downgrade` are both safe here.
- **Risk:** low — schema is additive, PG is populated but not yet authoritative.

---

## 4. The flip — `SIBYL_REGISTRY_BACKEND=pg`  ⚠️ the cutover

```bash
# add the var to the env file every service reads
grep -q '^SIBYL_REGISTRY_BACKEND' /etc/sibyl/env \
  && sudo sed -i 's/^SIBYL_REGISTRY_BACKEND=.*/SIBYL_REGISTRY_BACKEND=pg/' /etc/sibyl/env \
  || echo 'SIBYL_REGISTRY_BACKEND=pg' | sudo tee -a /etc/sibyl/env    # (or edit by hand)

# restart the registry readers/writers (system + user scope)
sudo systemctl restart sibyl-paper-crypto.service        # + the other paper traders
systemctl --user restart sibyl-dashboard.service
# (autopilot / supervisor / cleanup pick it up on their next timer fire)
```

**Verify (all must hold):**
```bash
# a) dl_expert gate unchanged — STILL 5 (tags survived the migration)
cd /home/sibyl/sibyl && SIBYL_REGISTRY_BACKEND=pg uv run python -c "from sibyl.learning.adr005_gate import count_dl_experts; print(count_dl_experts())"   # expect 5

# b) production/shadow per domain matches the §1c snapshot
SIBYL_REGISTRY_BACKEND=pg uv run sibyl model list | grep -iE 'production|shadow' > /tmp/post-cutover-models.txt
diff /tmp/pre-cutover-models.txt /tmp/post-cutover-models.txt && echo "MODELS UNCHANGED ✓"

# c) live paper trader still loads its config-pinned model (the money path)
journalctl --user -u sibyl-paper-crypto.service --since '-5 min' -o cat | grep -iE 'model|loaded|error' | tail
```

- **Rollback (fast):** `sudo sed -i 's/^SIBYL_REGISTRY_BACKEND=pg/SIBYL_REGISTRY_BACKEND=json/'
  /etc/sibyl/env` (or remove the line) + restart the same services. `registry.json` is
  untouched and authoritative again. **This is the abort lever for §4.**
- **Risk:** medium. Live-order path is registry-independent (proven), so the worst realistic
  failure is a reporting/gate read — caught by (a)/(b) — and is one `sed` + restart from
  revert.

---

## 5. Stop the flywheel committing + gitignore `registry.json` (needs FLYWHEEL-PR merged + pulled)

```bash
git pull --ff-only origin main          # pull FLYWHEEL-PR
git ls-files models/registry.json       # expect EMPTY (now gitignored + rm --cached)
```

Reconcile the pre-existing divergence (the 8 bot commits were pure `registry.json` churn):
```bash
git log --oneline origin/main..HEAD     # confirm they are ONLY Auto-retrained/cleanup_models
# if so, the registry content now lives in PG — drop the local-only commits:
git reset --hard origin/main            # ⚠️ confirm the line above shows nothing else first
```

- **Verify:** after one flywheel cycle (§6), `git status` shows **no `registry.json`** change
  and **no new auto-retrain commit**; `git rev-list --count origin/main..HEAD` == 0.
- **Rollback:** the commits are recoverable via `git reflog` if the reset was premature.
- **Risk:** medium — `git reset --hard` on prod. Only after confirming the divergent commits
  are pure registry churn.

---

## 6. Soak + final verification (≥1 full flywheel cycle)

Wait for a `retrain_crypto_on_freshness` + `cleanup_models` run, then:
```bash
git -C /home/sibyl/sibyl status --short            # CLEAN — no registry.json, no model churn
git rev-list --left-right --count origin/main...HEAD   # 0  0  (no divergence)
SIBYL_REGISTRY_BACKEND=pg uv run sibyl model list | grep -i experimental | tail   # new candidate in PG
journalctl --user -u sibyl-paper-crypto.service --since '-1h' -o cat | grep -i error   # quiet
# USB second copy repopulating (after #603):
sudo journalctl -u sibyl-borg-backup-external.service --since '-1d' -o cat | grep 'repo='   # repo=/mnt/sibyl-external/...
```

**Done when:** `git status` on gmk stays clean across a cycle, PG reflects new candidates,
the dl_expert gate is stable at its real count, paper traders are quiet, and the external
borg run writes to `/mnt/sibyl-external` (not TrueNAS).

---

## Abort criteria (any → stop + rollback that step)
- §1 backup didn't complete → do not proceed (no rollback insurance).
- §2 `HEAD != origin/main` or services error on restart → revert branch + stash pop.
- §3 `registry_diff` shows discrepancies (esp. missing dl_expert tags / shadow entry) → fix
  TAGS-PR, re-backfill; do not flip.
- §4 dl_expert count ≠ 5, or per-domain production/shadow changed, or a paper trader fails to
  load its model → `sed` env back to `json` + restart. **Single-lever abort.**
- §5 divergent commits contain anything other than registry churn → do **not** `git reset`;
  investigate.

## Post-cutover
- Update `CLAUDE.md` (registry is PG-backed on gmk; `SIBYL_REGISTRY_BACKEND=pg`).
- Watch 2–3 flywheel cycles + a nightly before declaring done.
- The deferred design item (how `tags` are set going forward) lands with/after TAGS-PR.
