# ADR-030 — `CLAUDE.md` is a pointer file; facts have one owner; a claim quotes its oracle or carries a tag

**Status:** Accepted 2026-09-10 (PR #2168). **Evidence:** `docs/process/2026-09-09-context-proposal/` (proposal, forensic, panel records). ADR-029 is the civil-day basis (PRs #2149/#2163/#2164), so this is 030.

## Context

Development had slowed to "constantly re-learning the architecture." A transcript forensic over twelve wrong claims in one two-day session found the cause was not stale docs (repo citations resolved at 96%) and not missing memory: **eight of twelve wrong claims had the correcting fact already in context**, and **zero of twelve had the relevant lesson loaded** — a compaction had evicted the memory index and the harness kept reporting it current. Three claims were about facts with no repo home at all (gmk's env file, a live gate's floor, a season-start date). `CLAUDE.md` was 332 lines / 75 KB against Anthropic's documented <200-line target. A seven-leg panel attacked the diagnosis and five candidate fixes; four of seven put the context cut first, and all seven rejected action-time hooks and auto-merge as the primary remedy.

## Decision

1. **`CLAUDE.md` holds pointers and the rules that must fire; nothing else.** Under 200 lines. The old content is preserved byte-for-byte on demand: curated per-package notes in `docs/MODULE_NOTES.md` (hand-maintained), everything else in `docs/OPERATING_CONTEXT.md`. The package INDEX is generated (`docs/MODULE_MAP.md`, from PR #2169) and never hand-edited.
2. **Every fact has one owner class:** intended (config + source), observed (a timestamped probe result, quoted), historical (immutable logs, committed snapshots), derived (generated files stamped with generator + SHA). A generated artifact is a view, never an authority. A committed snapshot is history, never current state.
3. **Provenance or flag — no third state.** An assertion of the form "X is merged / enabled / = N / verified" quotes the tool output it rests on in the same message, or carries `[UNVERIFIED]`. A panel majority is a prior, not a source.
4. **gmk-resident facts get an oracle** (`sibyl doctor state`, PR #2171: five sections, ≤8 KB, content-hashed), injected at session start and after compaction, and handed to every panel leg with a per-leg citation contract. Until it merges, `CLAUDE.md` names the exact per-class commands.
5. **Rules that must fire are hooks, not paragraphs** (PR #2169): memory write-gate, compaction re-inject, citation linter, action predicates with a structured `PANEL-VERDICT:` record contract. **Their effect is measured weekly** (PR #2170). **Autonomy stays minimal**: committed inputs, one task in flight, no auto-merge, a daily batch the operator merges from (PR #2173).

## Consequences

- Session-start context drops by roughly 85% from this file alone; the always-loaded text is now small enough to be read.
- Duplicate fact stores are demoted (Serena `plans/` archived under the ignored pattern; a pre-push guard fails loudly if a stale machine-local hook recreates it).
- The cost moved, not vanished: on-demand files must be read when needed, and the oracle must be kept honest (it fails closed to `UNMEASURABLE`, never to an empty table).
- Revisit when the weekly telemetry shows the one-week signals in the proposal (citation-lint flags, oracle probes, panel KB per merged PR, memory-file count, operator minutes) — or when they show nothing moved.
