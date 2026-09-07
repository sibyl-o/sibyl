# Verdict Shepherd M1 — the agent layer's first loop (LIVE since 2026-09-01)

**What it is:** a 15-min systemd tick (`sibyl-verdict-shepherd.{service,timer}`, `sibyl-research.slice`) that watches the RSI verdict ledger (`data/verdict_ledger/verdicts.log`) and shepherds each terminal/HALT/VOID verdict into an operator decision: deterministic context pack (`shepherd_pack.py`: 256KiB budget, 8-marker trading tripwire) → bare-mode claude drafts an adjudication memo (`shepherd_memo.py`: 6 sections, 2-4 options, fenced identity-bearing decision block) → draft PR touching only `docs/adjudications/<campaign>/<id>.md` (body EMPTY by construction) → one Telegram page (parse_mode=None, ≤2/identity, cap durable in store) → operator fills the block in the FILE and merges → poll reads the merged file at mergeCommit.oid and appends `adjudications.log`. **Zero authority**: draft/stage/page/refresh only; operator merges, always.

**Exit contract:** 0 clean · 42 detection (PR staged / confirmed page / parse-error row; `SuccessExitStatus=42` blesses it — the inverse of the #2010 hide) · 1 broken (errors beat detection; OnFailure=sibyl-alert@%N pages).

**Proven end-to-end 2026-09-01:** first live tick history = binary-not-on-PATH (drop-in fix), READ-ONLY gmk deploy key (→ `_push_branch` HTTPS-first via gh credential helper, #2064), then exit-42 full loop (PR #2067, 345 MiB peak → MemoryMax 768M #2068). First operator adjudication recorded same morning: A7 adopt/option-1.

**Traps for future sessions:**
- **A8 campaign has NO verdict-ledger row** (`PILOT_IDENTITIES["a8"]` = four-"UNVERIFIED" unmatchable placeholder). NEVER seed a synthetic row — falsifies collector provenance. A8 activates by pinning its real tuple when a real artifact is collected. §6 falsifier runs at n=1 until then.
- **gh `--state closed` INCLUDES merged PRs** (panel catch CN-1) — `_poll_withdrawn` skips mergeCommit-bearing rows; any fake list_prs must model closed ⊇ merged.
- The host drop-in `~/.config/systemd/user/sibyl-verdict-shepherd.service.d/override.conf` carries `SIBYL_CLAUDE_CLI_BIN` — survives `sync_user_units.sh`; a fresh gmk rebuild must recreate it.
- `eligible()` NEVER consults acks.log (A7 was acked-and-unadjudicated); parse_error re-enters; `conflict_ignored` is a NON-terminal ledger decision value (dedup carrier for first-wins).
- Parked follow-ups: CN-10/11/18 + minors (`.claude/handoff/2026-08-31/fleet_panel_F8_adjudication.md`), hard-kill worktree leak runbook line (`git worktree remove --force && git worktree prune`), stray PR under docs/adjudications/ reds the poll (intended fail-loud).

**Records:** spec `docs/superpowers/specs/2026-08-31-verdict-shepherd-design.md` · SDD ledger + 25 rulings in the (gitignored) `sibyl-shepherd` worktree `.superpowers/sdd/2026-08-31-verdict-shepherd-m1/progress.md` · SESSION_LOG M1 entry has the gmk deploy checklist + runbook lines.
