# Model Artifact Cleanup Policy

**Status:** enforced via `scripts/cleanup_models.py` + the `sibyl-cleanup-models.timer` user unit (daily 04:00 UTC). Numeric thresholds are pinned in code as `EXPERIMENTAL_KEEP_N=5`, `DEPRECATED_ARCHIVE_AFTER_DAYS=90`, `FAILED_DELETE_AFTER_DAYS=30`; this doc is the human-readable contract and `tests/unit/scripts/test_cleanup_models.py::TestPolicyConstants::test_thresholds_match_policy_doc` keeps them in sync. | **Owner:** ML platform | **Last revised:** 2026-05-19 (enforcement landed in PR #214; pre-PR-#214 status was "drafted, not enforced" 2026-05-09 → 2026-05-19)

This policy governs `models/registry.json` entries and the on-disk model
artifact directories under `models/`. It exists because the registry has
grown to 93 entries and 126 MB across 85 directories, with 48 of those
marked `deprecated` and never cleaned up — making model discovery harder
and bloating clones for no benefit.

## Status taxonomy

The registry uses six status values. Their lifecycle and retention
guarantees:

| Status | Meaning | Retention |
|---|---|---|
| `production` | Currently routing live or paper orders | **Permanent** — never archive without ADR |
| `shadow_production` | Running in parallel with prod for soak validation | **Permanent** until promoted or rejected |
| `candidate` | Auto-promoted from experimental on metric gate; awaiting full 6-metric review | Keep until decision (typically <30 days) |
| `experimental` | Active research; metrics may not yet meet promotion gate | **Keep last 5 per domain** by training date; archive older. A pre-registered challenger family's θ rows are outside this rule, never counted toward the 5 (see below) |
| `deprecated` | Superseded by a newer version, kept for reproducibility | **Archive after 90 days** (move directory to `models/_archive/`, retain registry entry) |
| `failed` | Training crashed or metrics catastrophically bad | **Delete after 30 days** (registry entry kept with reason) |

**Pre-registered challenger families are outside every rule above.** A row tagged with a
tag in `scripts/cleanup_models.PROTECTED_FAMILY_TAGS` (today `weather_logit_blend_v1`) is
never trimmed, archived or deleted, whatever its status: the family's rows are its
multiple-testing record, and each path holds a θ's params.json provenance.

## Per-domain inventory (snapshot 2026-05-09)

```
crypto:     1 production · 15 experimental · 18 deprecated  (34 total)
equities:   1 production · 1 shadow · 3 candidate · 12 exp · 26 deprecated  (43 total)
mlb:        1 production · 3 experimental                                    (4 total)
nfl:        1 production · 1 experimental · 1 deprecated                    (3 total)
nhl:        1 production · 2 experimental                                    (3 total)
weather:    1 production · 1 experimental                                    (2 total)
economics:  3 deprecated  (Bayesian v1/v2/v3 — v3 is production but
            stored separately under economics_bayesian_v3)                   (3 total)
sector:     1 experimental                                                   (1 total)
─────────
93 entries · 85 directories on disk · 126 MB
```

**Largest individual artifacts (top 5):** `mlb_bayesian_v1` (12 MB),
`nfl_bayesian_v1` (10 MB), `nhl_bayesian_v1` (6 MB), `crypto_v18_nucbox`
(6 MB), `weather_bayesian_v1` (5 MB). Most non-Bayesian models are
under 5 MB each — the bloat is more about *count* than *size*.

## Cleanup actions

Run once per quarter, or after a model promotion event:

### 1. Identify deprecated artifacts older than 90 days

The daily `sibyl-cleanup-models` unit runs `scripts/cleanup_models.py`. The manual
audit is `scripts/model_cleanup_audit.py`, a dry run unless `--execute`:

```bash
uv run python scripts/model_cleanup_audit.py --rules deprecated            # list
uv run python scripts/model_cleanup_audit.py --rules deprecated --execute  # act
```

Both skip a pre-registered challenger family's rows (`PROTECTED_FAMILY_TAGS`, pinned
equal across the two scripts). The daily one also skips a row whose path is a
`model_dir` a serving book loads (`retrain_freeze.serving_model_dirs`).

### 2. Move to `models/_archive/<original_name>/`

Archived artifacts:
- Move the directory under `models/` → `models/_archive/`
- If the dir was git-tracked, `_archive_one` `git update-index --skip-worktree`s
  its files *before* the move so the prod checkout doesn't show a `D` and fight
  `git pull` (ADR-011 addendum; the bytes live in `_archive/` + borg)
- Update registry entry: keep status=`deprecated`, set
  `archived_at=<ISO date>`, `archived_path=models/_archive/<name>/`
- Do NOT remove the registry entry — historical lookups
  (`sibyl model show crypto_v9`) should still work

### 3. Trim experimental backlog

For each domain, keep the **5 most recent** experimental entries
(by `training_date`). Move older experimentals to `_archive/`.
Exception: any experimental that's referenced by a current
research-registry item or a paper config in `configs/` is exempt.

### 4. Delete `failed` artifacts after 30 days

`failed` status implies the artifact has no value. After 30 days,
delete the directory entirely; keep the registry entry as a record
of the failure reason.

## What stays forever

These are NEVER archived without an ADR:

- All `production` artifacts (currently 7, one per domain: Crypto v16b,
  Equities v7, NFL v3, MLB v2, NHL v1, Weather v2, Economics Bayesian v3)
- All `shadow_production` artifacts (currently 0 on disk: the
  `equities_v8_use_meta_features_2026-05-31` label is label VOID (2026-09-01; artifact lost, retired-basis metrics — see `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md`)
  — its artifact was LOST, the failure mode this policy exists to prevent; the
  earlier v8c variant was demoted 2026-05-31)
- Bayesian models with R/Stan dependencies (5 directories: nfl_bayesian_v1,
  nhl_bayesian_v1, mlb_bayesian_v1, weather_bayesian_v1, equities_bayesian_v1)
  — these encode irreproducible Stan posterior draws and are part of the
  learning history per ADR-002

## Archive structure

```
models/
  _archive/                       <- gitignored cold storage (RESOLVED below)
    crypto_v1/
    crypto_v2/
    ...
    equities_v3/
  registry.json                   <- gitignored (ADR-011: PG is registry SoT)
  README.md
  <active_model_dirs>/
```

**RESOLVED (2026-06-04): `models/_archive/` is gitignored.** It is per-box cold
storage of retired-but-regenerable artifacts (backed by borg, indexed in PG),
not source. Tracking it (PR #738 did, via `git mv`) made every box's local
`cleanup_models` archives — also `shutil.move()`'d into `models/_archive/`,
untracked — shadow the tracked paths and **abort every `git pull`** (a recurring
deploy collision). Nothing in `src/` reads `_archive`, the live trader loads
config-pinned `model_dir`s (never `_archive`), and `deploy-local.sh` never pulls
models from git — so gitignoring is zero-blast-radius. The 132 previously-tracked
files were untracked via `git rm --cached` (kept on disk). git history retains
the blobs, so `git show` recovery remains possible if ever needed.

## Trigger conditions

This policy gets executed when ANY of:

- Total registry entries exceed 100 (currently 93 — close)
- A `production` model is promoted (then prune the deprecated version
  it superseded after 90 days)
- Annual review (Q1 of each year)
- `models/` disk usage exceeds 500 MB

## Pre-policy: what NOT to clean

- Anything actively referenced in a paper config under `configs/`
  (even if the paper config is itself old; check first whether a
  human or service is still running it)
- Anything with `version` matching a `Production deploy on gmk`
  systemd unit's ExecStart (grep before pruning)
- Anything that's the comparison baseline for an active candidate
  (e.g., v7 stays while any equities challenger is in shadow)

## Why we keep deprecated entries (not just delete them)

The registry is the audit trail. When a Polymarket dispute or an SEC
inquiry asks "what model produced trade X on date Y?", the answer must
be traceable to the model's metadata even if the binary artifact is
long gone. Registry entries are tiny (JSON); we can keep them forever.
The artifact directories are what bloats — those are what we archive.
