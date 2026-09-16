# Adjudication — PR #2168 round 2 (7/7) — 2026-09-10 ~06:30 EDT

Raw: `panel_raw_pr2168_r2.md`. Source checks run before ruling (quoted in the PR comment): `git show 7f315a455:CLAUDE.md | grep -n '^| \`deploy/\`'` → **114**; `ls src/sibyl/trading/hedging/ | rg hedger_gate` → `hedger_gate.py`; secret scan of `docs/process/…` → only prose mentions, the gmk brief has no `KEY=value` lines; `sync_stats.py --apply` then `git diff --exit-code CLAUDE.md README.md` → **no diff** (the deploy bullet IS generator-owned); on gmk `docker ps` → `sibyl-db-1` exists, `sibyl model list --help` works, `id -nG | grep -c sibyl` → 1; `ls src/sibyl/exchanges/` → 9 venue dirs; `git show origin/main:src/sibyl/cli/doctor_cli.py` → exists.

## ACCEPT

| # | Finding | Legs | Ruling |
|---|---|---|---|
| R1 | `sudo cat /etc/sibyl/env` "(presence, never values)" prints every value into scrollback / transcripts / panel context | OpenAI HIGH, Grok HIGH, GLM, DeepSeek, Kimi, Mistral | **Blocker.** Names-only probe: `ssh gmk grep -oE '^SIBYL_[A-Z0-9_]+=' /etc/sibyl/env`; no `sudo` (operator is in group `sibyl`, measured); "never `cat`". |
| R2 | Interim path is tagged but not executable: `…` is not a command, only `systemctl` is host-qualified, five classes vs four tools with no mapping | OpenAI, Grok, Kimi, GLM | One cell, per class, every command host-qualified and copy-pasteable (units incl. `--user`; registry via the gmk venv with the env sourced; ledger/calendar via `docker exec sibyl-db-1 psql … -c '<read-only>'`). |
| R3 | `sibyl model list` / `sibyl-db-1` "unsourced" | DeepSeek HIGH, Kimi HIGH, GLM, Grok, Mistral | Both were inherited from the old file's byte-identical text (Documentation Sync: "sync against `uv run sibyl model list`"; Database Notes: "Docker container `sibyl-db-1`") — the manifest failed to say so. Now ALSO verified live on gmk (quoted). **Keep both; the fix is the manifest, not the file.** |
| R4 | "No repo file carries these" / "Never a doc" contradicts the committed gmk snapshot | OpenAI, Grok | "No repo file is AUTHORITATIVE for current gmk state; committed snapshots are history." "Never infer CURRENT state from a doc or a memory." |
| R5 | `docs/MODULE_MAP.md`, `gen_module_map.py`, `just module-map-fix` absent at this head | OpenAI, GLM, DeepSeek, Grok | Table cell adds "until then the package list is `docs/MODULE_NOTES.md`"; doc-sync bullet → "`just module-map-fix` once #2169 lands". |
| R6 | Guard message says `git mv` — fails on the UNTRACKED files it exists to catch; symlink-to-archive case mis-prescribed; `find 2>/dev/null` masks permission errors; no bypass for deliberate local use; gmk scope unstated; not in the installed git hook | 6 legs | Rewrite the here-doc: `mv -n` for untracked (+ `git add` only if wanted), symlink → remove the symlink, `rm -rf` when they are duplicates of the archive; `find` errors surface; `SIBYL_SKIP_LEGACY_PLANS_CHECK=1` per-command bypass (repo convention); header states dev-push-only scope; wired into `scripts/_session-prepush-gate.sh` (instant; fail-open on infra like its siblings). |
| R7 | "five deliberate edits" — no footer sums to five (MODULE_NOTES 2, OPERATING_CONTEXT 4); CLAUDE.md table cell says MODULE_NOTES is "verbatim" | OpenAI, DeepSeek HIGH, GLM, Grok, Kimi | Drop the numeral ("footer-declared in each file"); cell → "extracted byte-for-byte with two footer-declared edits". |
| R8 | MODULE_NOTES footer "Old line 115" | OpenAI | **114** (measured). Add the SHA to the footer's range (Kimi). |
| R9 | 0.08 sentence: "normal performance decay" overstates; the trigger is ROLLING IC for two quarters; "is an ADR-028 follow-up" is not-yet-true | OpenAI, Grok, Kimi | Rewrite: bases are incommensurable; a corrected-basis rolling IC held below 0.08 for two quarters would false-trigger; restating OR replacing the trigger would be a follow-up; pointer to the full text. |
| R10 | Hedger: "no production weights" reads as all weights; bypass env "offline only" is a vibe | Grok | "no production HEDGER weights"; path `trading/hedging/hedger_gate.py` (measured); "never set on gmk". |
| R11 | "one client per venue" is a new unsourced cardinality | Grok, DeepSeek, Kimi, Mistral | "exchange clients under `src/sibyl/exchanges/` (one directory per venue)" — the directory-per-venue part is what `ls` shows; the client-count claim is dropped. |
| R12 | `docs/README.md` index lacks `process/` | OpenAI | Add the row. |
| R13 | ADR one-pager for the decisions; records stay as evidence | Gemini, GLM, Kimi, Mistral (4) vs OpenAI, Grok, DeepSeek (process is enough) | ADR one-pager WRITTEN (~40 lines) citing `docs/process/…` as evidence; the records stay where they are. Number chosen after checking the highest on `main` and any open PR that claims one. |
| R14 | Secret-scan the records before they land; raws contain declined claims; scope the precedent | Kimi HIGH gate, Grok | Scan run (clean — only prose mentions). README gains: "this directory records one event and is not a template for committing future panel raws; the raw legs contain claims that were DECLINED in the adjudications — read the adjudication first." The committed gmk brief loses three ssh-wrapper lines (`wt HEAD=`, `PROBE_EXIT=0`, `worktree removed`) that were never part of the probe's output. |

## DECLINE

| # | Finding | Leg | Deciding fact |
|---|---|---|---|
| X1 | The `deploy/` Stats bullet is a hand copy; strip its numbers | Gemini MED | `sync_stats.py --apply` followed by `git diff --exit-code CLAUDE.md` → no diff. The regex `\d+ systemd units \(\d+ system \+ \d+ user\)` regenerates it in place. Stripping the numbers would make `--check` FAIL ("anchor missing", `sync_stats.py:171`). |
| X2 | Drop the raw panel dumps / move to S3 / LFS | Gemini HIGH, Mistral | OpenAI: ~74 KB as packed objects; Kimi: keep, with a scoping line; the PR's ethos is citable provenance. Kept, scoped (R14). The operator may still drop them at merge — flagged as the one operator call in the PR body. |
| X3 | Records belong in `docs/adr/`, not `docs/process/` | Mistral HIGH, Gemini | OpenAI/Grok/DeepSeek/Kimi: evidence is not a decision. R13 gives the decision its ADR and leaves the evidence where it is. |
| X4 | "existing `sibyl doctor …` probe result" implies it exists on main | DeepSeek MED | `src/sibyl/cli/doctor_cli.py` is on `main` (#1609, three probes). "Existing" is correct; Kimi called it "exactly the right qualifier." |
| X5 | "several DL modules" → "6" | Mistral | The producing command is the source; a count rots (round 1, DeepSeek's own finding). |
| X6 | Cite "ADR-028 §3.1" / "§4.2" for the 0.08 sentence | Mistral HIGH | Section numbers invented by the leg; the full text is byte-identical in `docs/OPERATING_CONTEXT.md` §Strategic Direction and is pointed at (R9). |
| X7 | `hedger_gate` path may be wrong | Mistral HIGH | `ls src/sibyl/trading/hedging/` → `hedger_gate.py`. |
| X8 | MODULE_NOTES header "byte-for-byte" is the round-1 overclaim | Mistral HIGH | Contradicted by Gemini ("mathematically verifiable audit trail"), Kimi, GLM, DeepSeek, Grok: a past-tense extraction claim with an in-paragraph pointer to the exceptions. The overclaim was the CLAUDE.md table cell (R7), which is fixed. |
| X9 | Guard should check only tracked files | DeepSeek | The harm is machine-local: untracked plan files under that path load into every session on that machine. The working tree is the right surface; the header now says so. |

## Manifest correction
§6 listed the new assertions with sources but omitted `sibyl model list` and `sibyl-db-1` (both inherited verbatim from the old file, both now live-verified). Three legs escalated that omission to HIGH. The manifest's own discipline — every concrete name in the always-loaded file gets a source line — must cover inherited names too.
