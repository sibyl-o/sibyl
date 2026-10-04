Synchronize all project documentation, memory systems, and file organization with the current codebase state.

Usage: /sync

A thorough audit across **stats → docs → memory/context → file organization**. For each
layer, read the current source of truth, compare against the target, and update anything
stale. Report what changed and what was already current.

**Memory & context is this project's center of gravity, and Serena is the canonical store.**
Layers 3–6 are the heart of `/sync`; treat them as load-bearing, not a formality.

### Parallelization (run order)

The **read-only, independent** layers — 1 (Stats), 7 (KEY_CLASSES), 8 (READMEs), 10 (File
org) — can each be dispatched to a parallel subagent for speed. The **memory-WRITE** layers
— 3 (Serena), 4 (MEMORY.md), 5 (SESSION_LOG), 6 (reconcile) — must run sequentially in the
main session: they share state and concurrent writes corrupt it. Stats (Layer 1) feeds
2/7/8, so run it (or pass its numbers) first.

---

## Layer 1: Codebase Stats

Fresh counts — the source of truth for the doc layers below.

```bash
# Python src files + LOC, OCaml, R, deploy units, alembic migrations — the counters `just stats` checks
uv run python scripts/sync_stats.py --json
# Everything else: ask git, never `find` — a `find` walks into .claude/worktrees/ and the
# other worktrees (1360 R files against a true 85; see `count_r_files` in scripts/sync_stats.py).
echo "=== Python tests ===" && git ls-files 'tests/*.py' | wc -l
echo "=== Integration ===" && git ls-files 'tests/integration/*.py' | wc -l
echo "=== Test count ==="   && uv run pytest --co -q 2>/dev/null | tail -1
echo "=== R scripts ==="    && git ls-files '*.R' ':(exclude)renv/' | wc -l
echo "=== SQL ==="          && git ls-files '*.sql' ':(exclude)docs/' | wc -l
echo "=== Stan ==="         && git ls-files '*.stan' | wc -l
echo "=== Research items ===" && python3 -c "import json; d=json.load(open('research/index.json')); print(sum(len(json.load(open(f'research/categories/{v}'))) for v in d['categories'].values()))"
```

- **Models**: do NOT parse `models/registry.json` — it is gitignored and regenerated under
  the PG backend (ADR-011), so the file is absent locally and on gmk. Use the registry CLI:
  `uv run sibyl model list` (reads the active `SIBYL_REGISTRY_BACKEND`).
- Counts drift fast — treat them as a **snapshot**. Only rewrite a stat in a doc if it moved
  materially; don't churn CLAUDE.md every sync over a ±1 file delta.
- **Generated stat lines** — CLAUDE.md's Stats-section `deploy/` bullet + `~N Python src …` bullet,
  README's Stats-table Python/R/OCaml/migrations/Systemd rows + Deployment prose — are owned
  by `scripts/sync_stats.py`: run `just stats` to detect drift, `just stats-fix` to repair;
  never hand-edit those lines. Test-count lines are NOT generated and are hand-maintained.

---

## Layer 2: CLAUDE.md  (+ keep this command in lockstep)

Read `CLAUDE.md` and compare each section against the codebase:

- **Module map** — CLAUDE.md has none since the 2026-09-09 cut (#2168). The package index
  is `docs/MODULE_MAP.md`, GENERATED: `just module-map` (`scripts/gen_module_map.py --check`)
  reports drift, `just module-map-fix` repairs it, never hand-edit. The hand-maintained
  per-package notes are `docs/MODULE_NOTES.md`: each row's package still exists + the note
  matches; any new `src/sibyl/` package without a row?
- **Enforced orderings and fail-closed gates** (formerly Key ABCs & Hierarchies) — CLAUDE.md
  keeps three non-derivable bullets (RiskManager ladder, PredictionQualityGate chokepoint,
  the ADR-012 deep-hedger deploy gate) since #1560 trimmed the
  per-ABC subclass lists out to `docs/KEY_CLASSES.md` (Layer 7 owns verifying those lists
  against real subclasses now — cross-check there, not here).
- **Exchange auth** — since #1560, CLAUDE.md only points at `.claude/rules/exchanges.md`
  (path-scoped, loads on `src/sibyl/exchanges/**`/`markets/**`) — check env-var names there
  against each exchange's `auth.py`, not in CLAUDE.md itself.
- **Stats** — only the two GENERATED lines (Layer 1's `scripts/sync_stats.py`); CLAUDE.md
  carries no test counts or model versions.
- **Trained models** — CLAUDE.md carries only the equities policy numbers (gate bar 0.0563 /
  IR 1.88 vs v7's 0.0474 / 1.331, ADR-028); per-model facts live in `models/README.md`
  (Layer 8, against `sibyl model list`) and `.serena/project.yml`'s `initial_prompt` (Layer 9).
- **Dependencies** — CLAUDE.md keeps only the facts `pyproject.toml` will not tell you (the
  linux `pytorch-rocm` torch index, the private `_get_device()` copies, XGBoost GPU's silent
  CPU fallback on ROCm): check them against `pyproject.toml` and
  `rg -l 'def _get_device' src/sibyl/`. The full list lives in `docs/OPERATING_CONTEXT.md`
  §Dependencies.
- **`docs/OPERATING_CONTEXT.md`** — everything the 2026-09-09 cut moved out of CLAUDE.md
  (strategic direction, equities version policy, DB notes, dev setup, doc-sync list): check
  it against this sync's merges like CLAUDE.md itself; only fix stale facts.
- **`docs/superpowers/plans/`** — the LIVE implementation plans (Serena's `_archive/plans/`
  is the legacy, Layer 6): spot-check the plans behind this sync's merged PRs for `- [ ]`
  steps whose PR has merged.

**Lockstep check (meta):** CLAUDE.md has a "Documentation Sync" list of targets to keep
current. Diff it against this command's layers — if CLAUDE.md names a target `/sync` doesn't
cover (or vice-versa), reconcile the two so the sync spec stays synced with itself.

Only update lines that are actually stale.

---

## Layer 3: Serena memories  ⭐ canonical memory store

Serena is the primary memory backbone (`.serena/memories/`, topic-organized:
`core/ audit/ domains/ exchanges/ handoff/ plans/ systems/ _archive/`). Use the Serena MCP
tools — `list_memories`, `read_memory`, `write_memory`, `edit_memory`, `rename_memory`.

Check the load-bearing memories for staleness and update via `edit_memory`:
- `core/project_overview` — file/test counts, model versions, exchange + domain list
- `core/domain_symbol_index` — all 8 domains (nfl/crypto/economics/mlb/nhl/weather/equities/futures) indexed?
- `core/task_completion_checklist` — current test/lint/pre-push commands
- `core/suggested_commands` — CLI groups + key scripts current
- `handoff/session_handoff` — refreshed with THIS session's summary

Actions:
- **Archive** stale/cold memories to the `_archive/` topic via `rename_memory` (don't delete
  history — move it). Ensure `project.yml` has `ignored_memory_patterns: ["_archive/.*"]` so
  archived memories don't reload into context.
- **Fill gaps** — a domain missing from the symbol index, a new system without a memory.
- **Write** a new memory for any significant change this session (correct topic folder).

---

## Layer 4: Auto-memory (MEMORY.md) + OFFLOAD protocol

Path: `~/.claude/projects/-Users-dro-rice-sibyl/memory/MEMORY.md` (the cross-session index).

- Verify referenced memories are still accurate (model versions, test counts, status).
- Add a memory + 1-line MEMORY.md pointer for significant changes this session.

**Offload protocol (the established convention — do NOT let MEMORY.md grow unbounded):**
when MEMORY.md or a memory file is over-cap, move the **cold** detail to a read-on-demand
store and leave a **1-line pointer** — never `@import` (it expands into context and saves
zero tokens). Canonical cold store = Serena `handoff/_archive/<name>`; CLAUDE.md cold detail
→ `docs/` + pointer. Pointer line format:
`- [📦 Archived: <topic>](serena:handoff/_archive/<name>) — <one-line hook>`.
Target: MEMORY.md index stays lean (~200 lines / well under cap).

---

## Layer 5: docs/SESSION_LOG.md

The canonical human-readable session changelog (~1600 lines, **detailed prose**, NOT terse
bullets). To append correctly:

1. **Read the last entry first** (`tail -40 docs/SESSION_LOG.md` + the last few `^#` headers)
   to match the live format and to **dedupe** — if an entry for today/this work already
   exists, extend it, don't add a second.
2. **Gather git context** for an accurate entry:
   ```bash
   git log --oneline --merges origin/main~15..origin/main   # merged PRs since last sync
   git log --oneline -15                                     # recent commits
   ```
3. **Append** an entry matching the existing header style
   (`### <Title> — <YYYY-MM-DD> (PR #NNN)` or `## Session <date> — <title>`), with a short
   prose summary + a `New artifacts:` list when files were added. **Record `#PR` numbers**
   (this project tracks by PR), not just commit hashes. Keep it tight but complete.
4. **WORKLOG.md (repo root)**: append/update the CURRENT ISO week's section per its
   format contract (areas/shipped/decisions/incidents/state), and cross-link TODOS.md.
   Find newly checked items via `git diff` of TODOS.md since the last /sync commit; each
   gets `→ WORKLOG <week_start>` there (the ISO Monday, YYYY-MM-DD, of the week the work
   SHIPPED — the PR merge date, not today) and a `(closes TODOS <CODE>)` citation in the
   matching WORKLOG week's `shipped` bullet (`decisions` for obsolete/wontfix closes) —
   backfilling a past week's citation is an allowed additive fix. Never reorganize or
   regenerate past weeks.

---

## Layer 6: Reconcile the OTHER memory systems

Beyond Serena + MEMORY.md + SESSION_LOG, this project scatters context across several stores.
`/sync` must at least check them and flag overlap/redundancy against Serena (the canonical):

| System | Path | Check |
|--------|------|-------|
| `remember` skill buffers | `.remember/` (now/today/recent/archive/core-memories) | stale "now"? roll today→recent→archive? |
| Plan history | `.serena/memories/_archive/plans/` (+ `_index.md`) — legacy pre-SDD archive, moved under the ignored `_archive/` pattern 2026-09-09; live plans are `docs/superpowers/plans/` | nothing new should land in the legacy folder; if it does, the `archive-plan.sh` hook path is stale |
| Session handoffs | `.claude/handoff/<date>/` | any open handoff already landed → archive it? |

For anything duplicated across systems, **consolidate toward Serena** rather than maintaining
a 4th copy — note the redundancy in the report; don't silently fork context.

---

## Layer 7: docs/KEY_CLASSES.md

Verify the class catalog matches the codebase — new/removed/renamed classes, focusing on
modules touched this session. Use `find_symbol`/`grep` to confirm any suspicious class name.

---

## Layer 8: README Files

Check each README against its source of truth; update only if stale.

| README | Source of Truth | Check |
|--------|----------------|-------|
| `README.md` | Architecture + CLI | exchange/domain list, CLI examples |
| `models/README.md` | `sibyl model list` (PG-safe) | model count, versions, prod vs experimental |
| `research/README.md` | `research/categories/*.json` | item/category counts, status |
| `configs/README.md` | `configs/*.toml` | profile list, schema |
| `scripts/README.md` | `scripts/` | script inventory |
| `tests/README.md` | `tests/` + pytest | counts, structure |
| `deploy/README.md` | `deploy/` | service count, unit list |

Directory-level `src/sibyl/*/README.md`: spot-check only directories modified this session.

**Path-scoped `CLAUDE.md` files** (#1560 introduced the pattern — currently just
`src/sibyl/monitoring/CLAUDE.md`, auto-loaded when working under that directory): spot-check
these the same way as directory READMEs whenever the owning directory changed this session.
Also spot-check the `add-domain-plugin` skill (`.claude/skills/add-domain-plugin/SKILL.md`) whenever
domain-plugin structure, `cli/factory.py` registration, or the required-files list changed
this session — it is the third #1560 lazy-loaded CLAUDE.md target.

**`r_strategies/README.md`'s sleeve-roster tables are GENERATED, not hand-checked.** Run `just rstrat-roster` (`scripts/sync_rstrat_roster.py --check`) — it reports drift between `roster.toml`'s `edge`/`pkg` fields and the theme-grouped tables between the `<!-- BEGIN/END GENERATED ROSTER -->` markers. Fix with `just rstrat-roster-fix`. A new sleeve without `edge`/`pkg` set in `roster.toml` renders as `*(undocumented)*` — treat that as a finding, not a style choice.

---

## Layer 9: Serena project.yml

Read `.serena/project.yml` and verify: `language_servers` (the real key name — there is no
`languages` key; python/ocaml/r/bash/toml/yaml present; SQL/Stan have no LSP so can't be
added), `language_backend`, `initial_prompt` (stats/model versions/exchange list match
Layer 1), `ignored_paths`, and `ignored_memory_patterns: ["_archive/.*"]`. Update only
what's stale.

---

## Layer 10: File Organization + .claude tooling drift

### Root clutter / misfiled audits / untracked scatter
```bash
ls *.jsonl *.log 2>/dev/null                      # runtime logs → data/logs/ or logs/
ls data/audit_*.md data/audit_findings_*.md 2>/dev/null  # audits → docs/audits/
git status --short | grep '??' | head -20
```

### Domain convention compliance
```bash
for d in src/sibyl/domains/*/; do
  domain=$(basename "$d"); case "$domain" in shared|_shared|__pycache__|nfl_props) continue;; esac  # nfl_props: record-only observer, deliberately not a plugin (see its README)
  for f in plugin.py model.py parser.py __init__.py; do
    [ ! -f "$d$f" ] && echo "MISSING: $d$f"
  done
done
```

### Gitignore gaps
```bash
for p in "x.pyc" "x/__pycache__/y" ".env" ".DS_Store"; do
  git check-ignore -q "$p" && echo "OK: $p" || echo "MISSING: $p"
done
```

### .claude tooling drift (agents/commands/rules)
The `.claude/{agents,commands,rules}/` artifacts reference scripts + CLI surfaces that get
renamed over time. Flag drift:
```bash
# Scripts referenced by commands/agents that no longer exist
grep -rhoE 'scripts/[A-Za-z0-9_./-]+\.(sh|py)' .claude/commands .claude/agents | sort -u \
  | while read -r s; do [ -f "$s" ] || echo "STALE REF: $s"; done
# Path-scoped rules whose globs match no tracked file (silent = all live)
for r in .claude/rules/*.md; do
  awk 'NR==1 && /^---$/{fm=1; next} fm && /^---$/{exit} fm && /^ *- /{gsub(/^ *- *"?|"? *$/,""); print}' "$r" \
    | while read -r g; do [ -n "$(git ls-files -- ":(glob)${g}" | head -1)" ] || echo "DEAD GLOB: ${r}: ${g}"; done
done
```
Report (do NOT auto-fix file moves — propose them). Auto-fixing stale *script refs* in
`.claude/` docs is fine.

---

## Output Summary

```
## Sync Complete

### Updated
- [docs/memories updated + what changed]

### Already Current
- [targets that needed no changes]

### Memory & Context
- Serena: X memories current, Y archived→_archive, Z updated; gaps filled: [...]
- MEMORY.md: lines [before→after]; offloaded: [...]
- SESSION_LOG: entry appended for [date] (PRs #...) | already current
- Other systems: .remember/ [state], plans/_index [state], handoff/ [state]; redundancies: [...]

### File Org / Tooling
- [issues + suggested fixes]; .claude stale refs: [...]
```
