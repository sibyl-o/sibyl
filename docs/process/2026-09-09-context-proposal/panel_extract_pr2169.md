# Extraction — PR #2169 panel round 1 — produced by a read-only agent from `panel_raw_pr2169.md`, 2026-09-10 ~05:45 EDT

Verbatim quotes, attributed, counted. No agent opinion. Adjudication: `panel_adjudication_pr2169.md`.

## A. Verdict per leg

| leg | verdict | single required change |
|---|---|---|
| Gemini | "VERDICT: REQUEST CHANGES." | H3: `res.has_tool_output_region = bool(tool_a)`; H4: add `restart|reload|try-restart` to `_SYSTEMCTL_MUT` |
| OpenAI | "Verdict: REQUEST CHANGES" | remove the H4 registration from `.claude/settings.json` for this PR; land H1/H2/H3/G1, reintroduce H4 behind structured wrappers |
| Grok | "REQUEST CHANGES. Do not merge as-is." … "Verdict: NO." | rewrite `panel_record_covers_head` so `"panel" in body` + SHA (incl. negative quotes) is not a pass |
| DeepSeek | "Do not merge as-is." | make `check_merge` fail closed when `gh` is unavailable |
| GLM | "Verdict: REQUEST CHANGES" | replace the bare `"panel"` substring match with a structured tag or review-state check (~5 lines) |
| Kimi | "Verdict: REQUEST CHANGES — small, same-day." | replace `"panel" in body` + cross-record sha window with the panel bot's verdict template and a same-record, word-boundaried sha match |
| Mistral | "BLOCKED until the following CRITICAL issues are fixed" | `_claude_compact_reinject.sh`: `if [[ -z "$src" || "$src" != "compact" ]]; then exit 0; fi` |

## B. Findings (65), by number of legs

1. **H3 message-level "cited" rule** — 7 legs (CRITICAL Gemini/DeepSeek/Mistral; HIGH Grok/GLM; MED OpenAI/Kimi). DeepSeek: "a single inline code span containing `$`, `=`, or a `file:line` reference anywhere in the assistant message excuses **all** assertions in that message." Fix (Kimi): "cited iff a tool-output region *span* overlaps the window around the hit."
2. **`transcript_path()` newest-by-mtime fallback; `session_id` never used** — 7 legs. GLM: "the newest `.jsonl` belongs to the **other** session. The manifest says the payload carries `session_id` — but the code never uses it." Fix (Kimi): "try `d / f\"{payload['session_id']}.jsonl\"` … Two lines."
3. **Vocab false-positive lines** — 7 legs. Kimi: "The four lines above are the difference between a 5% and a 40% flag rate." OpenAI's benign sentences per line: "The modal is closed after submit." / "The active branch of this function returns early." / "Keep this helper at module scope." / "Use 12,345 to demonstrate number formatting." / "The mural was defaced overnight." / "I'll review #2169 next." Fix (OpenAI): "delete V:L8, `#\d{3,5}\b`"; (Grok): "Delete the `enabled|disabled|active|inactive` line and delete `scope|`."
4. **H1 bare `"provenance"` class phrase** — 7 legs. GLM: a "data provenance in the ledger" lesson "would be blocked from writing to its own file and misrouted." Fix (Grok): "Drop `\"provenance\"` or require `\"provenance or flag\"` / `\"no third state\"`."
5. **`panel_record_covers_head` — "panel" substring + sha anywhere later** — 6 legs (CRITICAL Grok/GLM; HIGH Gemini/OpenAI/DeepSeek/Kimi). Grok: "A reject that quotes the head is a green light." OpenAI: "It checks neither verdict, record type, nor trusted author." Grok on (e): "this bot's 'Panel round 1 folded — measured on `<sha>`' passes. A negative verdict that quotes the head also passes." Kimi: "`short in body` has no `\b`" so a CI hex blob passes. Fix (OpenAI): "require one trusted record containing an exact structured positive verdict and the full head SHA … Do not accept a SHA from a later record, a seven-character substring, or a negative/pending verdict."
6. **`_TOOL_OUTPUT_SHAPES` `name=value`** — 6 legs. GLM: "Include `` `config_path=/etc/sibyl` `` anywhere → `has_tool_output_region = True`." Fix: drop the shape (GLM), or fenced-only (Gemini).
7. **H2 newest handoff by mtime** — 6 legs. Grok: "A 70 KB raw panel dump is exactly what wins after a panel round." Fix (Grok): "Prefer a stable name (`RECORD.md`, `HANDOFF.md`…), not `ls -t`."
8. **H2 jq-gated source check** — 6 legs; GLM MED, others benign ("the matcher already scopes it" — Kimi). Fix (GLM): grep fallback.
9. **`_SYSTEMCTL_MUT` unit class excludes quotes/globs** — 5 legs. GLM: "`systemctl stop 'sibyl-crypto.service'` … mutation not detected → **false negative**."
10. **H1 top-12 signature collisions** — 5 legs. OpenAI: "'Cache allows reads; database denies writes.' / 'Cache denies reads; database allows writes.'" Kimi dissent: "measured at 1/377 — acceptable."
11. **Lazy 377-file index vs 10 s timeout** — 5 legs. Grok: "A **timeout kill is not** `run_fail_open` — Claude may fail-**closed** the Write. Two concurrent first Writes can clobber `.signatures.json`." Kimi dissent: non-issue within 10 s.
12. **`_pr_number_from` → None** — 4 legs. OpenAI: "`gh pr merge other-feature` checks the PR for the current branch, but merges `other-feature`." Gemini dissent: no-arg form "is perfectly safe."
13. **`_SYSTEMCTL_MUT` verbs miss `restart|reload|mask`** — 4 legs. Kimi: "`restart` is *the* mutation after a config deploy."
14. **`_SSH_GMK` misses `ssh -i key gmk`, `-p`, `-o`** — 3 legs. Kimi: "`(?:-\S+\s+)*` consumes `-i ` but not the separate-arg value … This is the most common real-world ssh form."
15. **Python startup on every Bash call** — 3 legs (LOW/MED). Fix (GLM): shell pre-filter.
16. **Same-string evidence has not executed at PreToolUse time** — OpenAI, Grok. OpenAI: "`gh issue list -S duplicate; gh issue create …` … Both mutations proceed even if the preceding command fails."
17. **Read evidence not bound to gmk host / exact unit** — OpenAI, Kimi. Kimi: "`systemctl status sibyl-crypto.service` run **on the laptop** satisfies `ssh gmk systemctl stop sibyl-crypto.service`."
18. **`.search` once → chained merges** — OpenAI, Grok. OpenAI: "`gh pr merge REVIEWED; gh pr merge UNREVIEWED` validates only the first merge."
19. **`check_merge` fail-open on gh error** — DeepSeek (CRITICAL), Grok. DeepSeek: "This is the exact scenario where the gate is needed."
20. **Empty parse → fail CLOSED for issue/systemctl** — Grok (HIGH), Kimi. Grok: "lookback is `[]` → **block every** `gh issue create` … Empty parse must be treated as internal error (fail open + stderr), not as 'no search found.'"
21. **Matchers fire inside quoted strings** — OpenAI, Kimi. Kimi: "`grep -rn \"gh pr merge\" scripts/` … the **grep is blocked**."
22. **`state_file()` may write to the other checkout's slug** — Grok, DeepSeek.
23. **Index staleness after Edit** — DeepSeek, Mistral.
24. **Stop wiring `| head -30 || true`** — Grok, GLM. Grok: "Stop runs **after** the assertion. That is a reminder, not the linter-before-panel the proposal asked for."
25. **`file.ext:N` and table shapes as oracles** — Grok, Kimi. Grok: "Do not treat tables as oracles."
26. `sudo`/`--user`/`bash -c` not matched — DeepSeek; **disputed by OpenAI**: "literal `sudo`, `--user`, `systemctl --now enable`, `enable --now`, and `sibyl-strat@foo` are recognized by the shown regex."
27. `systemctl -H gmk` / `--host=gmk` never engages — Kimi (unique, HIGH).
28. `git push && gh pr merge` validates pre-push head; `--auto` — OpenAI (unique, HIGH). Fix: "`gh pr merge --match-head-commit <validated-full-sha>`. Reject `--auto`."
29. `file_path.name not in CANONICAL_FILES` should be `!= canonical` — OpenAI (unique).
30. Hook stdout capped at 10,000 chars → 25 KB MEMORY injection "does not arrive intact" — OpenAI (unique).
31. `project_dir()` prefers `CLAUDE_PROJECT_DIR` over payload `cwd` — OpenAI (unique).
32. ±200-char UNVERIFIED window excuses a neighbouring sentence — OpenAI (unique).
33. Hooks run in parallel, not in settings order — OpenAI (unique; contradicts Mistral #53).
34. Empty Write then Edit bypasses H1 — Grok (unique, HIGH).
35. "`main_checkout=\"\"` never assigned; `now_iso`/`hsize` under `set -u`" — Grok (unique, HIGH) — payload elision, see adjudication D1.
36. Concurrent first Writes clobber `.signatures.json` — Grok.
37. `\[?UNVERIFIED\]?` matches `FOOUNVERIFIEDBAR` — Grok.
38. 40-call lookback too short — DeepSeek.
39. Stop payload field name unverified → silent vacuity — GLM.
40. `_MEMORY_PATH` hardcodes `/.claude/projects/` — Kimi.
41. Exec bit / shebang loss = silent vacuity forever — Kimi (unique). Fix: "a CI smoke that pipes `{}` into each entry point and asserts exit 0 (plus `git ls-files -s` exec-bit check)."
42. `recent_tool_uses(n)` counts all tools not Bash — Kimi.
43. `_read_pattern` no trailing `\b` — Kimi.
44. `PR #None` message — Kimi.
45. `records.sort` on null timestamp → TypeError → fail open — Kimi.
46. `--json comments` returns last ~100 — Kimi.
47. Merge fail-open events only on stderr — Kimi.
48. Vocab `#` comment syntax fragile — Kimi.
49. `project_state_dirs` eager git subprocess — Kimi.
50. Class rule covers only `feedback_*` — Kimi (by design; note).
51. `head -c 25600` shows OLDEST lessons; `ls -t` breaks on newlines — Kimi. (Adjudication: this project's MEMORY.md is newest-first at the top, so head is right.)
52. Flag VALUES parsed as PR numbers (`--match-head-commit 1234567`) — Kimi (unique, HIGH).
53. Hook ORDER CRITICAL — Mistral (unique; contradicted by OpenAI #33, DeepSeek).
54. Linter prints to stdout not stderr — Mistral.
55. `main_checkout_of()` in a non-git worktree — Mistral.
56. `tail_lines()` reads whole tail into memory — Mistral.
57. jq guard "inverted" → runs on every SessionStart — Mistral (unique; contradicted by four legs).
58. Duplicated slug logic bash vs python — Mistral.
59. Sentence split on abbreviations — Mistral.
60. `"panel"` match case-SENSITIVE → false blocks (CRITICAL) — Mistral (unique; contradicted by six legs; code lower-cases).
61. `_read_pattern` templated units need glob — Mistral.
62. `_SSH_GMK` false positives on `user@gmk` — Mistral.
63. `gen_module_map.py` nondeterminism — Mistral.
64. `GH_TIMEOUT_S=20` inside 30 s hook — Grok, Mistral.
65. `SIBYL_[A-Z0-9_]+=` matches legitimate env vars — Mistral (Kimi: "Keep — this was the actual forensic case.").

## C–E (condensed; full text in the agent's report)

(a) all 7 legs answered with concrete benign sentences (above). (b) Grok: "`` `x=1` ``, `` `foo.py:12` ``, or a markdown table"; DeepSeek's full self-excusing message: "The fix is merged. Run `echo $PATH`." (c) Kimi: the env-var payload fallback carries no `transcript_path`/`session_id` — exactly when the glob runs; OpenAI: "an error-path defect rather than the normal production path." (d) split Gemini vs OpenAI/Grok/Kimi. (e) Grok/Kimi/OpenAI: negative verdicts and this bot's own comments pass; Mistral alone predicts false BLOCKS. (f) Kimi's `-i key`, `-H gmk`; OpenAI narrows what actually evades. (g) OpenAI collision pair; Grok on timeout≠fail-open; Kimi 1/377. (h) GLM's ledger-provenance example. (i) Kimi: ~30 KB/compaction; OpenAI: 10,000-char cap. (j) OpenAI: parallel hooks; Kimi ~100–150 ms per Bash. (k) H2 named highest-value by OpenAI/Grok/DeepSeek/Kimi/Mistral; H4 by Gemini; H1 by GLM.

Dissents (single-leg catches) that survived adjudication: OpenAI #28 (`--auto`/push-then-merge), #29, #30 (tagged UNVERIFIED), #31, #32, #33; Grok #34, #36, #37; Kimi #27, #40, #41, #42, #43, #44, #45, #46, #47, #48, #52; GLM #39. Declined single-leg claims: Grok #35, Mistral #53/#54/#57/#59/#60/#63, DeepSeek #26/#38.

Manifest: no numbered line disproven. OpenAI: "Two implementation assumptions were missing from it: matching hooks execute in parallel, and hook stdout is capped at 10,000 characters." GLM: "`session_id` is available but unused — this is the root cause of the concurrency bug."
