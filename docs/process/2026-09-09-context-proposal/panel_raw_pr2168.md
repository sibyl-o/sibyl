# Panel raw legs — PR #2168 head e4af8498f — 7/7 answered — 2026-09-10 ~04:50 EDT

Focus: docs-only PR; attack omission, unsourced/not-yet-true assertions in the new CLAUDE.md, footer-declared residuals; merge verdict + smallest change. Payload: new CLAUDE.md in full + provenance headers/footers + small diffs + a 9-item claims manifest (see `scratchpad/panel_payload_2168.md`). reasoning_effort=high.

## Verdict tally

| Leg | Verdict | Blocker |
|---|---|---|
| Gemini | Request changes | `sibyl doctor state` untagged (CRITICAL); `docs/superpowers/plans/` + `CLAUDE.md` missing from doc-sync (HIGH) |
| OpenAI | Request changes | deep-hedger gate demoted (HIGH); `sibyl doctor state` (HIGH); legacy-0.08 prohibition demoted (MED); "verbatim" header false (MED); `~1300`, "eight of twelve" unsourced (LOW) |
| Grok | Do not merge as-is | `sibyl doctor state` row (HIGH) — the only currently-false always-on instruction; `~1300`, `9 exchange clients` (MED); incumbent IC/IR lead the framing (MED) |
| DeepSeek | Do not merge as-is | `sibyl doctor state` (HIGH); `9 exchange clients`, `~1300`, `six DL modules` unsourced (MED) |
| GLM | Block — one-line fix | `sibyl doctor state` (CRITICAL); `~1300` (MED); `9 exchange clients`/`7 domains` provenance (MED) |
| Kimi | Request changes | F1 `sibyl doctor state` (HIGH); F2 `~1300` (MED); F3 `9 exchange clients` (MED); F4 machine-local hook coupling → add a pre-push guard (MED); F5 residuals OK + inline marker; F6 "verbatim" header; F7 name the pinning test; F8 header-only Stats table |
| Mistral | Conditional merge | `sibyl doctor state` (CRITICAL); residuals conditional on #2169; `~1300` vs `~1335` (LOW); `9 exchange clients` (LOW) |

**7/7:** the `sibyl doctor state` row must be tagged AND keep an actionable interim path (OpenAI/Kimi/GLM: "do not merely append [UNVERIFIED] while retaining ONLY oracle"). **7/7:** residuals acceptable as footer-declared. **7/7 (a):** no must-fire rule found dropped — except OpenAI's two (deep-hedger gate sentence; legacy-0.08 prohibition), which no other leg raised.

## Gemini (verbatim)

This is a well-executed structural reduction. Mechanically extracting the byte-identical chunks and using provenance footers to delegate authority is exactly how you safely deflate context bloat without losing constraints. The handling of the legacy `.serena/memories/plans/` move is also correctly mapped across scripts.

However, the new `CLAUDE.md` introduces new text that actively violates the codebase's own strict fact-ownership rules, and it drops two critical file paths needed for operational continuity.

1. Not-Yet-True / Unsourced Assertions (Severity: CRITICAL) — The new file lists `sibyl doctor state` as the "ONLY oracle for gmk-resident facts" (lines 35, 41), and asserts "9 exchange clients" (line 21). As the manifest notes, the `doctor` command does not exist yet (WIP in a sibling PR), and "9 exchange clients" is an exact `= N` integer not output by the stats generator. Neither carries an `[UNVERIFIED]` or WIP tag, directly violating the `Provenance or flag — no third state` rule defined just 20 lines below them. Instructing an agent to rely on a non-existent tool as its *only* oracle will cause immediate `command not found` failures, wasted tokens, and hallucinated live states. Fix: apply the `[UNVERIFIED]` or `(WIP PR)` tags to the `sibyl doctor state` references, and either remove "9 exchange clients" or tag it.

2. Attack Omission: Active Plans Disconnected (Severity: HIGH) — This PR archives the legacy `.serena/memories/plans/` directory. However, the active replacement directory (`docs/superpowers/plans/` according to the hook text) is nowhere in the new `CLAUDE.md`, absent from the `Documentation sync` list. If the old directory is archived and the new one isn't mentioned in the instructions that load every session, the agent is blind to its own active directives. Fix: add `docs/superpowers/plans/` to the `Documentation sync` list.

3. Attack Omission: CLAUDE.md excluded from Doc Sync (Severity: HIGH) — the `CLAUDE.md` bullet rewrite resulted in `CLAUDE.md` itself being dropped from the new `Keep current when code changes` list (line 90). Fix: prepend `CLAUDE.md`.

4. Footer-Declared Residuals (Severity: LOW / Acceptable) — acceptable as-is. By explicitly wrapping these numbers in provenance blocks that label them "frozen at extraction time," "second hand," and "interim," and deferring authority to `CLAUDE.md` or PR #2169, you completely disarm them.

Merge Verdict: Request Changes. Smallest change: tag `sibyl doctor state` (both occurrences) and `9 exchange clients` `[UNVERIFIED]`; prepend `CLAUDE.md` and add `docs/superpowers/plans/` to the doc-sync list.

## OpenAI (verbatim)

Verdict: REQUEST CHANGES. The context reduction is sound, but I would not merge `e4af8498f` as-is. Two safety rules were demoted to on-demand context, and the new auto-loaded file presents a nonexistent command as the sole operational oracle.

1. HIGH — The deep-hedger production gate no longer loads every session. The old rule says: "No production weights ship until the gate passes." It now exists only in OPERATING_CONTEXT.md:32. The new file merely points to the OCaml documentation at CLAUDE.md:26. This is a fail-closed production constraint, not background architecture. "No domain is live-routed" does not cover a cross-domain hedge component or prevent weights from being packaged/deployed. Fix: restore one sentence: **Deep hedger: no production weights ship until its fail-closed deploy gate passes; the bypass is offline-only.**

2. HIGH — `sibyl doctor state` is presented as available, but does not exist at this head. CLAUDE.md:28 calls it "the ONLY oracle." A fresh operator is directed away from every available source and toward a command that fails. It also contradicts the provenance rule introduced eleven lines later. Fix: "Planned gmk-state oracle: `sibyl doctor state` **[UNVERIFIED — not yet merged]**. Until it lands, use timestamped existing `sibyl doctor …` and `systemctl show` output." Do not merely append `[UNVERIFIED]` while retaining "ONLY oracle"; the operational instruction would remain unusable.

3. MEDIUM — The legacy `0.08` prohibition was also demoted to on-demand context. The new equities rule says pre-ADR-028 metrics are invalid, but it does not say that the old `0.08` revisit threshold itself must not be evaluated. That explicit prohibition now appears only at OPERATING_CONTEXT.md:34. Applying `0.08` to the corrected `0.0474` basis would classify normal performance as decay — the exact error the old instruction prevents. Fix at CLAUDE.md:57: **Do not evaluate the legacy 0.08 rolling-IC revisit trigger on the ADR-028 basis; it remains pending restatement.**

4. MEDIUM — "Everything removed lives verbatim" is literally false. CLAUDE.md:3-5 makes an unqualified verbatim-preservation claim. The manifest and both footers document five deliberate edits. Fix: "Removed material lives in …, byte-identical except for the deliberate edits listed in those files' footers."

5. LOW — New numeric claims are not consistently sourced. `~1300 source files` at CLAUDE.md:10 is a rounded second-hand copy of the generated count below. "Eight of twelve wrong claims" at CLAUDE.md:39 is not sourced in the manifest; a memory-name pointer is the third state that the section says does not exist. "9 exchange clients" at line 14 is acceptable: the old module map enumerated nine venues. Fix: replace `~1300` with "the source tree"; either remove the `eight of twelve` ratio or mark it `[UNVERIFIED]`.

Footer-declared residuals: the frozen Stats copies in OPERATING_CONTEXT.md are acceptable (snapshot near line 184, redirected at 288). The `498` in MODULE_MAP.md:75 is weaker: its warning is only in the distant footer at line 82, and correctness depends on a sibling PR. Not independently merge-blocking, but the robust small fix is to remove the number now and point to `CLAUDE.md`'s generated Stats line.

Smallest mergeable change — four surgical changes in `CLAUDE.md`: restore the deep-hedger production-gate sentence; restore the legacy-0.08 prohibition; mark `sibyl doctor state` as not yet merged and provide the current fallback; qualify the "verbatim" claim. Removing the two unsourced counts and the duplicated Module Map count is also advisable.

Insight: The preservation check proves information was retained, but the review's important invariant is whether safety constraints remain available before an agent knows it should look for them. Snapshot provenance can make stale numbers honest; it cannot make a nonexistent operational interface usable.

## Grok (verbatim)

Verdict: do not merge as-is. The cut is the right shape. Always-on spine is still there (Serena activate, units, ladder + PQG order, Kalshi trap, gate-bar vs incumbent, provenance, worktrees, stale daemons, generated Stats anchors). Mechanical extract + second-pass `sed` rebuild after the stale in-context transcription is real process, not a story. Footer residuals in the on-demand files are acceptable. The always-on file then violates the rule it just promoted.

HIGH — `sibyl doctor state` is named as the only live-state oracle; that command does not exist. New `CLAUDE.md` line 28. Manifest does not source this. Not in the old file. Line 33 compounds it by leading **Observed** state with `sibyl doctor …`. This file loads every session. The model will call a missing binary, then fall back to the cheaper proxy (grep a repo file, reuse a previous turn, trust a panel). That is the 2026-09-08 failure mode this PR exists to stop. "ONLY oracle" is stronger than a stale count — it is a false routing rule. Fix: delete row 28 (line 33 already has `systemctl show -p …`) or replace the right-hand cell with a tagged pointer: `[UNVERIFIED]` sibling PR; until it lands: `systemctl show -p ExecStart`, `sibyl model list`. No repo file. Naming a not-yet-existing command in always-on `CLAUDE.md` is **not** acceptable untagged.

MEDIUM — unsourced `= N` facts in the always-on file: line 10 `~1300 source files` (Stats anchor on line 91 is `~1335 Python src`); line 14 `9 exchange clients`. Same class as the first-pass "33.7K / 819" miss this PR already had to rebuild. Line 10 is a rounded second-hand copy of a generated number, sitting *above* the generated copy, with no footer. Fix: drop both. Navigation rule does not need a census. Honest-framing sentence does not need a client count.

MEDIUM — incumbent metrics lead the always-on framing, then the next policy forbids using them. Line 14 puts Rank IC 0.0474 / IR 1.331 in the first paragraph the model sees. Line 57 says challengers are compared against GATE BAR 0.0563 / IR 1.88, *never* against those numbers. First number in the session file is the one that gets reused. This is how "v7 is the bar" comes back. Fix: line 14 drop the reported IC/IR. Leave 0.0474 only in line 57 as the number you must not use.

LOW — footer-declared generated-number copies (acceptable). Do not delete them "to be safe" in this PR; that fights the verbatim-extract check.

LOW — local writer hook is outside the PR. One sentence in the PR body is enough.

(a) No must-fire rule demoted. (b) Yes: line 28 (false), line 10, line 14. (c) Acceptable; line 10 is the undeclared twin and is not. (d) No. Smallest change: edit or delete `CLAUDE.md` line 28. Do not touch the two Stats anchors.

## DeepSeek (verbatim)

Verdict: do not merge as-is. One HIGH false-command assertion and several MEDIUM unsourced empirical claims violate the PR's own `Provenance or flag` rule. The extraction itself is clean.

(a) No mandatory rule was omitted — money units, `*_pct` fractions, the fixed six-layer ladder + PQG ordering, Kalshi dedupe, equities gate-bar vs reported, one-worktree/`git -C`, no-AI-attribution, post-push verification, deploy gotchas, generated Stats anchors all present.

Issue 1 — `sibyl doctor state` is a non-existent command — HIGH. Also in Fact ownership → Observed state. A session following this instruction will invoke a missing CLI. Direct violation of the file's own section. Fix: delete that row and the Observed-state clause, or tag it `[PLANNED — not yet built, see PR #NNNN]` and replace "the ONLY oracle" with "will be the oracle once it lands".

Issue 2 — New empirical numbers without source or `[UNVERIFIED]` — MEDIUM: `9 exchange clients`; `~1300 source files`; `six DL modules still carry a private _get_device()`. Fix: add `[UNVERIFIED]`, remove, or run the measurement (`rg -l 'def _get_device' src/`, `find src -name '*.py' | wc -l`) and record the output in the PR.

(c) Residuals acceptable for now; if PR #2169 is not merged by the next release, delete the deploy row (the footer already says that).

(d) Not mergeable as-is. Smallest change: delete the `sibyl doctor state` row + the Observed-state phrase; `[UNVERIFIED]` the three counts.

Minor: the machine-local hook is outside the PR; a collaborator who has not updated their local hook will recreate `.serena/memories/plans/`. Add a one-line note.

## GLM (verbatim)

Overall: the three-file split preserves all old content, the generated stats anchors pass `--check` (exit 0), no always-must-fire rule was orphaned. The plans/ move is clean. The `draw_series.py` docs fix is legitimate. The footers are honest.

CRITICAL — `sibyl doctor state` references a non-existent command in an always-loaded file (table row + Fact-ownership Observed line). The table row declares it "the ONLY oracle" — the model is told the *only* way to get these facts is a tool it cannot run. It will either fail or hallucinate the output and present it as observed state, which is exactly the failure mode the rule exists to prevent. Fix: `| Live gmk state … | \`sibyl doctor state\` [WIP — sibling PR #NNNN]; until it lands, \`systemctl show -p …\` + \`psql\` against \`sibyl-db-1\` |`. In Fact ownership, keep `systemctl show -p …` as co-equal, not subordinate.

MEDIUM — "~1300 source files" is unsourced, ambiguous, and likely wrong: the anchor says `~1335 Python src + 85 R + 7 SQL + 6 Stan + 249 OCaml` — total ≈ 1682. Either way an `= N` assertion with no quoted tool output. Fix: source it or tag it; if Python-only, say so.

MEDIUM — "9 exchange clients" and "7 domains" cannot be confirmed as inherited: the second pass verifies preservation, not novelty. Fix: `ls src/sibyl/exchanges/`, `ls src/sibyl/domains/`, paste counts, or tag.

LOW — residuals acceptable; conditional on #2169 landing; consider a tracking issue or dated TODO.

(a) clean. Verdict: BLOCK — one-line fix (tag the command + interim path).

## Kimi (verbatim)

F1 — HIGH (blocker): `sibyl doctor state` names a command that does not exist, untagged, in the file every session loads. Three distinct defects: a false-today existence assertion; a non-actionable directive (an agent that obeys runs it, gets "no such subcommand," and the *same sentence* forbids its only fallback — "no repo file carries them"); it violates this file's own headline rule. Fix (also the smallest mergeable delta): `… no repo file carries them. **[UNVERIFIED — subcommand lands in the sibling doctor-state PR; until it merges the oracle is \`systemctl show -p …\` / existing \`sibyl doctor …\` subcommands]**`.

F2 — MEDIUM: `~1300 source files` is an unflagged hand copy of a generated number that lives in the same file; scope-drifted ("source files" ≠ "Python src"). Exactly the cheaper-proxy failure claim 4 documents biting this very PR. Fix: "…to navigate the tree instead of grepping whole files."

F3 — MEDIUM: `9 exchange clients` is unsourced and will rot silently. The grep -F pass ran old→new (proving nothing was *lost*), which says nothing about whether text *introduced* in the rewrite is *true*. Fix: "multiple exchange venues" — or verify with `ls src/sibyl/exchanges/` and cite.

F4 — MEDIUM: the `_archive` move's durability depends on an unversioned machine-local file. Any machine without the home-dir edit recreates `.serena/memories/plans/` on the next `ExitPlanMode` — un-ignored — and the regression is silent and per-machine. Fix, smallest first: a 3-line guard in `just pre-push` that fails if `.serena/memories/plans/` exists. The real fix: version the hook lib under `.claude/hooks/`.

F5 — LOW: residuals acceptable; harden: inline marker on the MODULE_MAP deploy row ("frozen hand copy — see footer"); move the kill condition to TODOS.md.

F6 — LOW: header overclaim "Everything removed lives verbatim" — strictly false (5 deliberate edits; the old "max 5" pool text now exists nowhere — correctly). Fix: "…as byte-identical extracts; the five deliberate post-extraction edits are footer-declared in those files."

F7 — LOW: the `draw_series.py` README row makes verified-form claims ("pinned by test not import") which under the PR's own rule should name the test.

F8 — LOW (cosmetic): Stats anchor block renders as a header-only table. `--check` exits 0 so the regex is intact — do not hand-edit a generator-owned line.

(a) no must-fire rule found dropped — the two generated Stats anchors stayed, the single most load-bearing retention. (b) yes: F1, F2, F3, F6. Cleared the equities numbers (ADR-tagged policy constants). (c) acceptable. (d) REQUEST CHANGES; smallest change: F1's one-line tagged rewrite; fold F2/F3.

What the PR gets right: rebuilding both files by mechanical extraction after catching the transcription drift; "count is the generated Stats line below" is the correct pattern; the equities README relative link depth is right; the pre-push red-hunt is honest.

## Mistral (verbatim)

Overall: well-executed docs-only PR; extraction byte-identical; path changes consistent; no runtime risk. Merge verdict: CONDITIONAL MERGE — smallest fix: remove the unsourced `sibyl doctor state` claim or tag it `[UNVERIFIED]`.

(1) `sibyl doctor state` — CRITICAL — violates the PR's own rule; manifest states the command does not exist. Options: delete; tag + cite the PR; replace with a verified alternative (`systemctl show -p ExecStart`).

(2) Residuals — MEDIUM — acceptable only if #2169 lands; otherwise remove.

(3) Omission — NONE — Serena activation, navigation rule, provenance rule, ordering contracts, Kalshi dedup, equities policy all preserved.

(4) "~1300 source files" vs "~1335" — LOW — inconsistency.

(5) plans/ path edits — acceptable, low-risk.

(6) "9 exchange clients" — LOW — unsourced.

Merge blockers: only the `sibyl doctor state` claim.
