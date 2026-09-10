# Panel raw legs — PR #2169 head 38391c8e2 — 2026-09-10 ~05:30 EDT — payload 48 KB trimmed (hook entry points + common + settings), reasoning high

## External Code Reviews  —  **Focus:** Hooks that gate a working session. Attack: false positives that block legitimate actions, false negatives that make a predicate vacuous, fail-open paths, concurrent-session and worktree path resolution, and the citation vocabulary's noise rate. Give a merge verdict with the smallest required change, citing lines.

---

### Gemini

This PR implements a robust set of enforcement hooks that cleanly shift constraints from prompt-based begging to physical state gates. The architectural choice to rely on fail-open wrappers and bounded lookbacks is excellent. The highest-value addition here is the **H4 Action Predicate module**, which physically prevents unreviewed code from merging and enforces operational safety on production mutations.

However, there are a few critical logical flaws in the predicate definitions that make them either vacuous or trivially bypassed, and the citation vocabulary is too loose for production. 

**VERDICT: REQUEST CHANGES.**
I will not approve until the **H3 inline tool output escape** and the **H4 restart slip-through** are fixed.

Here is the actionable feedback, mapped to the attack surfaces you identified:

### 1. H3: The Message-Level "Cited" Rule is Vacuous (CRITICAL)
**Problem:** The `has_tool_output_region` check uses `tool_a or tool_b` (fenced blocks OR inline spans). `_TOOL_OUTPUT_SHAPES` includes `name=value`. 
**Why it matters:** If an agent writes an inline code span like `` `status=done` `` or `` `x=1` `` anywhere in the message, it matches the tool output shape. Because the rule excuses the *entire message* if a tool output is found, this trivial inline span completely defeats the citation linter. (Attack surface: *b*)
**Fix:** Only flag `has_tool_output_region` for fenced code blocks.
**Smallest required change:** In `scripts/citation_lint.py`, change `res.has_tool_output_region = tool_a or tool_b` to `res.has_tool_output_region = bool(tool_a)`.

### 2. H4: Systemctl Predicate Misses Major Mutators (CRITICAL)
**Problem:** `_SYSTEMCTL_MUT` explicitly lists `(stop|disable|start|enable)` but misses `restart`, `reload`, and `try-restart`.
**Why it matters:** An operator or agent running `ssh gmk systemctl restart <unit>` slips through the gate entirely, mutating state without ever reading it first. (Attack surface: *f*)
**Fix:** Expand the regex capture group.
**Smallest required change:** In `scripts/_claude_action_predicates.py`, update `_SYSTEMCTL_MUT` to `(?P<verb>stop|disable|start|enable|restart|reload|try-restart)`.

### 3. Shared: Concurrent Transcripts Bleed Across Sessions (HIGH)
**Problem:** `transcript_path()` falls back to `mtime` resolution (the newest `*.jsonl` in the shared project-state dir). 
**Why it matters:** If session A is running a hook and lacks a `transcript_path` in its payload (e.g., `Stop` hooks reconstruct without it), and concurrent session B just wrote a turn, session A reads session B's transcript. This leads to false negatives (A inherits B's duplicate search and is allowed to create an issue) or false positives (A is blocked because it doesn't see its own history). (Attack surface: *c*)
**Fix:** The hook payloads (`PreToolUse`) include `session_id`. The fallback must incorporate this.
**Smallest required change:** Extract `session_id` from the payload or environment, and have `transcript_path()` glob for `*{session_id}*.jsonl` before falling back to raw mtime.

### 4. H3: Vocabulary False Positive Rate (HIGH)
**Problem:** Several regexes in `citation_lint_vocab.txt` match benign prose:
* `\b[0-9a-f]{7,40}\b` matches valid English words made of hex characters (e.g., "defaced", "facade", "acceded", "effaced").
* `\b(merged|closed|reverted)\b` flags standard conversational updates ("I just merged it", "The window is closed").
**Why it matters:** The proposal dictates an override rate under ~20%. These regexes will flag nearly all ordinary PR discussion, burying the user in false positives. (Attack surface: *a*)
**Fix:** Require at least one digit in the hex regex, and heavily anchor or remove the broad status words.
**Smallest required change:** In `scripts/citation_lint_vocab.txt`:
1. Change hex to: `\b(?=[a-f]*[0-9])[0-9a-f]{7,40}\b`
2. Remove `\b(merged|closed|reverted)\b` and the bare `#\d{3,5}\b` entirely, or anchor them (e.g., `PR #\d+`).

### 5. H4: Panel Record Accepts Negative Verdicts (HIGH)
**Problem:** `panel_record_covers_head` returns True if *any* comment contains the word "panel", and that comment or a later one quotes the head SHA.
**Why it matters:** If a human reviewer comments *"Do not merge `<sha>`, the panel rejected it"*, this satisfies the predicate and physically unblocks the merge. (Attack surface: *e*)
**Fix:** Do not trigger on the bare substring "panel". 
**Smallest required change:** In `scripts/_claude_action_predicates.py`, require a positive disposition phrase, e.g., `contains "panel approved"` or `"panel folded"`.

### 6. H1: Class Rule Misroutes Valid Lessons (MEDIUM)
**Problem:** `CLASS_PHRASES` flags the bare word `"provenance"`, forcing the lesson into `feedback_provenance_or_flag_no_third_state.md`.
**Why it matters:** If the agent discovers a detail about "ledger data provenance" or "artifact provenance stamps", the write is blocked and misrouted to an unrelated file about checking claims before asserting them. (Attack surface: *h*)
**Fix:** Tighten the trigger phrase.
**Smallest required change:** In `scripts/_claude_memory_write_gate.py`, change `"provenance"` in `CLASS_PHRASES` to `"claim provenance"`.

---

### Additional Attack Surface Answers (For Your Awareness)

*   **(d) `gh pr merge` without args:** `_pr_number_from` returns None. `_gh_pr_view` calls `gh pr view` with no PR number. GitHub CLI inherently resolves this to the current worktree's checked-out branch. This is perfectly safe; it asserts on the correct PR.
*   **(g) H1 Signature Collision / Timouts:** Collisions happen if two lessons share top-12 content words (e.g., differing only by stripped verbs/adjectives). A lazy index build on 377 files taking >10s will timeout and fail OPEN. This is acceptable degradation.
*   **(i) H2 Injection limits:** The script strictly bounds output (`head -c 25600` and `head -c 4096`). Maximum injected size is ~30 KB. If `jq` is absent, the `source == compact` check fails open, injecting this payload on *every* `SessionStart`—annoying, but bounded.
*   **(j) Hook Overhead:** The 30s timeout is a cap; the actual per-Bash-call overhead is just Python interpreter startup (~50ms). If `gh` hangs at 20s inside `_gh_pr_view`, the internal 20s timeout fires, returns `None`, and fails open correctly before hitting the 30s ceiling. Cleanly handled.

---

### OpenAI

## Verdict: REQUEST CHANGES

The strongest idea is H2’s compaction reinjection: it directly addresses the demonstrated failure mode where the lesson disappeared after compaction.

The smallest change I require before merge is to remove the new H4 registration from `.claude/settings.json` for this PR—the line invoking `_claude_action_predicates.py`. H4 currently presents several independent false-authorization paths; repairing one regex would not make it trustworthy. Land H1/H2/H3/G1, then reintroduce H4 behind structured wrappers.

Because the workspace does not contain the PR files, citations below are relative to the supplied excerpts, counting the first visible code line as L1.

## Findings

1. HIGH — The merge predicate does not prove panel approval

Problem: `panel_record_covers_head()` accepts the first record containing the substring `panel`, then accepts the SHA in that record or any later record (`_claude_action_predicates.py` A:L23-L30). Therefore all of these pass:

- `Panel result: DO NOT MERGE 38391c8e2`
- `Panel round 1 folded — measured on 38391c8e2`
- An old comment mentioning “panel,” followed by a CI comment containing the SHA

It checks neither verdict, record type, nor trusted author.

Why it matters: this is the central merge authorization predicate, but a negative or unrelated comment authorizes the merge.

Fix: require one trusted record containing an exact structured positive verdict and the full head SHA, for example:

```text
PANEL_VERDICT: APPROVE
HEAD: 38391c8e2...
```

Do not accept a SHA from a later record, a seven-character substring, or a negative/pending verdict.

2. HIGH — The merge checker can inspect a different PR from the one being merged

Problem: `_pr_number_from()` returns `None` for a branch target, and `_gh_pr_view(None, cwd)` runs `gh pr view` without that branch (`A:L21-L22, L31-L39`). Thus:

```bash
gh pr merge other-feature
```

checks the PR for the current branch, but merges `other-feature`. Likewise, `--repo`, `GH_REPO`, or an earlier `cd` can change the command’s target without changing the lookup target. GitHub documents that both commands accept a number, URL, or branch, while no argument selects the current branch: [gh pr merge](https://cli.github.com/manual/gh_pr_merge), [gh pr view](https://cli.github.com/manual/gh_pr_view).

A truly argument-less `gh pr merge` inside a worktree is fine if `_gh_pr_view` uses payload `cwd`; it resolves that worktree’s current branch. The explicit branch form is wrong.

Fix: preserve and pass the exact positional target plus effective repository. Reject ambiguous forms rather than converting them to `None`.

There are two additional bypasses in `check_merge()`:

- It calls `.search()` once, so `gh pr merge REVIEWED; gh pr merge UNREVIEWED` validates only the first merge.

- `git push ... && gh pr merge 42` validates the old remote head before the push; `--auto` can merge a future head without rerunning the hook.

A sound wrapper should validate immediately before merging and invoke `gh pr merge --match-head-commit <validated-full-sha>`. Reject `--auto` unless a server-side required check enforces the same invariant.

3. HIGH — H4 checks attempted commands, not facts about the world

Problem: the issue and systemd predicates accept a search/read earlier in the same Bash payload (`A:L40-L56`). At PreToolUse time those commands have not executed:

```bash
gh issue list -S duplicate; gh issue create ...
ssh gmk 'systemctl status foo; systemctl stop foo'
```

Both mutations proceed even if the preceding command fails. Transcript evidence is also extracted only from `tool_use` blocks, not successful `tool_result` blocks (`_claude_hook_common.py` C:L97 onward).

For systemd, the prior read is not tied to the same host, exact unit, or relevant state dimension. A local or failed `systemctl status foo` can authorize a mutation on gmk; `cat` does not establish whether a unit is active; and only the first unit is captured.

Why it matters: these are “did text resembling a read appear?” checks—the exact action-history pattern the proposal rejects—not predicates establishing current state.

Fix: use narrow wrappers that:

- Execute and verify a successful search/status.
- Bind evidence to `{session, repository}` or `{host, exact unit}`.
- Use verb-appropriate state: active state for start/stop, enabled state for enable/disable.
- Check every target.
- Perform the mutation only after successful evidence, preferably in the same wrapper.

4. HIGH — H4’s shell regexes have both blocking noise and straightforward bypasses

Problem: `_SSH_GMK` and `_SYSTEMCTL_MUT` scan raw shell text (`A:L12-L16`).

A harmless command can be blocked:

```bash
printf '%s\n' 'ssh gmk systemctl stop sibyl.service'
```

Mutations can evade detection with:

```bash
ssh -p 22 gmk systemctl stop sibyl.service   # SSH option has separate operand
ssh gmk systemctl stop 'sibyl.service'       # quoted unit
ssh gmk systemctl restart sibyl.service      # omitted mutating verb
ssh gmk systemctl stop "$unit"                # dynamic unit
```

Nuance: literal `sudo`, `--user`, `systemctl --now enable`, `enable --now`, and `sibyl-strat@foo` are recognized by the shown regex. Literal heredocs and literal `bash -c 'systemctl …'` are generally detected textually; variable/encoded wrappers evade them. Globs are partially captured or missed when quoted.

Fix: do not use raw regexes as the authorization boundary for arbitrary shell. Require a canonical wrapper, or reject shell constructs whose executed command cannot be statically resolved.

5. MEDIUM — One unrelated inline assignment defeats H3 for the entire message

Problem: `res.has_tool_output_region` is message-global (`citation_lint.py` L:L16-L21). The cheapest accidental defeat is including this anywhere:

```text
`x=1`
```

It matches the `name=value` shape at L:L11 and therefore “cites” every assertion in the response. Other authored, non-tool examples include `mode=fast` and `result=unknown`.

The ±200-character `UNVERIFIED` rule has the same association problem: one tag can excuse a neighboring, unrelated sentence.

Why it matters: technical responses commonly contain assignments, tables, and file references, so the linter will often become vacuous precisely on the messages it should inspect.

Fix: remove the message-wide Boolean. Evidence must be attached to the same assertion or paragraph. At minimum, delete the `name=value` tool-output shape and require exact `[UNVERIFIED]` in the same sentence.

6. MEDIUM — The citation vocabulary’s ordinary-prose noise rate is too high

| Vocab line | Benign sentence that it flags |
|---|---|
| V:L1 `SIBYL_...=` | “The template should include SIBYL_SAMPLE=.” |
| V:L2 service/timer | “The tutorial uses sibyl-demo.service as a fictional example.” |
| V:L3 merged/closed/reverted | “The modal is closed after submit.” |
| V:L4 enabled/active/etc. | “The active branch of this function returns early.” |
| V:L5 scope/count fields | “Keep this helper at module scope.” |
| V:L6 comma-number | “Use 12,345 to demonstrate number formatting.” |
| V:L7 hex | “The mural was defaced overnight.” (`defaced` is seven hex characters.) |
| V:L8 issue number | “I’ll review #2169 next.” |

In ordinary PR discussion, V:L8 plus the generic words in V:L3-L5 are the likely week-one noise leaders.

The best immediate one-line fix is to delete V:L8, `#\d{3,5}\b`. A claim such as “#2112 merged” remains caught by `merged`, while mere issue references stop generating warnings. Then scope the generic state words to operational subjects before treating the warning rate as meaningful.

7. MEDIUM — H1 has both a class false-allow and broad false-block

Problem: the class condition asks whether the target is any canonical filename:

```python
file_path.name not in CANONICAL_FILES
```

(`_claude_memory_write_gate.py` M:L47-L52)

A provenance lesson written under the other canonical filename passes. It should compare with the canonical file mapped from the matched phrase:

```python
file_path.name != canonical
```

Separately, bare `"provenance"` at M:L6-L12 misroutes unrelated lessons such as “Preserve data provenance in ledger exports” or “Include a provenance stamp in generated artifacts.”

Fix: make the filename comparison phrase-specific and delete the bare `"provenance"` classifier in favor of distinctive phrases or explicit class metadata.

The signature is also too lossy for a hard block. These different lessons can have the same sorted word bag:

- “Cache allows reads; database denies writes.”
- “Cache denies reads; database allows writes.”

Meanwhile “Verify the file before asserting its state” can evade “Re-open artifacts before claiming freshness.” Use the signature to retrieve candidates, but hard-block only exact, full normalized-content duplicates; warn on fuzzy candidates.

The cold-index question cannot be settled without the omitted `memory_signature_index.py` and a timing test. If building 377 entries exceeds ten seconds, Claude Code cancels the PreToolUse command and permits the Write, potentially repeating on every cold start. Command-hook timeouts do not block PreToolUse calls: [Claude Hooks timeout contract](https://code.claude.com/docs/en/hooks).

8. MEDIUM — H2 selects arbitrary handoff content and exceeds Claude’s context-output limit

Problem: `ls -t "$handoff_dir"/*.md | head -1` selects by mtime alone (`_claude_compact_reinject.sh` R:L27-L30). If a 70 KB raw panel dump is newest, its first 4,096 bytes are injected instead of the curated handoff.

The script emits at most 25,600 + 4,096 = 29,696 file-content bytes, plus two forced newlines and variable wrappers. That is not a bound on total output. More importantly, Claude Code currently caps plain hook stdout at 10,000 characters; larger output is moved to a file and replaced with a preview/path. Therefore the claimed 25 KB MEMORY injection does not arrive intact: [Claude Hooks output limits](https://code.claude.com/docs/en/hooks).

Fix: select an explicit curated filename, and keep the entire output comfortably below 10,000 characters—for example, about 8 KB of bounded content plus wrappers.

If `jq` is absent, the script’s defensive `.source` validation is skipped. Under the shown exact `SessionStart: compact` matcher, there is no normal event on which that causes a false fire. It matters only for direct invocation, malformed test payloads, or future broader wiring.

9. MEDIUM — Transcript fallback can borrow evidence from another session

Problem: when the payload path is absent or invalid, `transcript_path()` selects the newest transcript from the first state directory containing any JSONL (`_claude_hook_common.py` C:L79-L92). In concurrent sessions:

- Another session’s search/status can falsely authorize the current action.
- A transcript lacking the current session’s valid evidence can falsely block it.
- A stale worktree transcript wins before the main state directory is even considered.

Current Claude Code documents `transcript_path` as a common hook field, including PreToolUse, and Stop supplies `last_assistant_message`; no standard current event lacks it: [common hook fields](https://code.claude.com/docs/en/hooks), [Stop input](https://code.claude.com/docs/en/hooks). Thus this is an error-path defect rather than the normal production path.

Fix: for gates, never guess “newest.” Use only the payload path, optionally verifying it against `session_id`; treat missing evidence as unavailable.

Also, `project_dir()` prefers `CLAUDE_PROJECT_DIR` over payload `cwd` (`C:L41-L45`). Claude documents that the environment variable stays at the session’s starting root while payload `cwd` follows entry into a worktree. Therefore the shared module’s “worktree slug first” claim is only true when the session itself started there, not when it later entered one: [worktree hook paths](https://code.claude.com/docs/en/hooks).

10. LOW — The stated Bash-hook ordering and 35-second cost are incorrect

All matching hooks run in parallel, not sequentially, regardless of settings order: [Claude Hooks execution model](https://code.claude.com/docs/en/hooks).

For a nonmatching Bash command, H4 pays Python startup/import, JSON parsing, and several regex scans; the excerpt provides no benchmark from which to state an exact cost. It does not perform transcript or GitHub I/O.

When `gh` hangs:

- `_gh_pr_view` waits approximately 20 seconds.
- It returns `None`.
- `check_merge()` allows the merge.
- The outer 30-second timeout is not normally reached.

If the outer timeout is reached, PreToolUse command-hook timeouts also proceed without a decision.

## G1 and manifest assessment

The shown module-map wiring is reasonable: `--check` in CI/pre-push and a separate `--apply` command is the correct generated-artifact pattern. I cannot review generator correctness, stamp/body comparison, or its drift tests because those files were explicitly omitted.

I did not re-derive the manifest’s forensic or test counts. The documented contract supports manifest item 2’s payload fields, `compact` matcher, Stop message, and exit-2 behavior. No numbered manifest claim is disproven by the supplied material. Two implementation assumptions were missing from it: matching hooks execute in parallel, and hook stdout is capped at 10,000 characters.

---

### Grok

**REQUEST CHANGES.** Do not merge as-is. Highest-value piece is H2 (re-inject MEMORY.md on `compact` — that is the forensic failure mode). Smallest required change: `panel_record_covers_head` (H4 merge). As written it is not a world predicate; it is a substring ritual that this PR’s own bot comments already satisfy.

---

## CRITICAL

### 1. Merge gate is vacuous in the allow direction
**Problem.** `panel_record_covers_head` does: first comment/review whose body contains `"panel"` (case-insensitive substring), then **any** later body that contains the full head SHA or its 7-char prefix → pass.

**Why it matters.** Merge is the only irreversible predicate. All of these pass:
- This bot: `Panel round 1 folded — measured on \`38391c8e2\``
- CI: `panel checks @ abcdef1`
- Negative: `panel: do not merge abcdef1`
- `"panel"` inside `spanel`, “instrument panel”, “panel of tests”

The SHA check is `short in body` (7 hex chars). A reject that quotes the head is a green light.

**Fix.** Match the **actual** panel-record shape the panel writes (stable marker + verdict + full `headRefOid`), require a **positive** verdict, and require the SHA on **that same record**, not “any later comment.” Reject `do not merge` / `folded` / `REJECT`. Stop using 7-char `in`.

This is the one change I would require before merge. It is one function.

### 2. `_pr_number_from` → None then `gh pr view` with no number
**Problem.** `check_merge` always calls `_gh_pr_view(number, cwd)`. `None` becomes `gh pr view --json …` (current-branch PR). `gh pr merge <branch>` / `gh pr merge` with no digits, or `just safe-merge` without `N`, checks **this branch’s** PR while merging **something else**. Any `gh` failure (auth, timeout 20s, no PR) returns `None` → **allow** (`if data is None: return 0`).

**Why it matters.** Fail-open on transport error is stated; fail-open because the predicate inspected the **wrong PR** is a false allow. Worktree + `gh pr merge other-branch` is the concrete case.

**Fix.** If `_pr_number_from` is `None`, **block** (or refuse to assert) unless the rest is empty **and** `gh pr view` / `gh pr merge` resolve to the same `number`. Do not treat `gh` failure as “panel covered.”

---

## HIGH

### 3. H4 issue + systemctl are “did you Read”, and they fail the wrong way
**Problem.** Manifest (1) is explicit: action hooks must be **facts about the world**, never “did you Read file X.” `check_issue` / `check_systemctl` are “did a similar argv appear in this command or the last N Bash calls.”

On missing transcript (`transcript_path` None, or payload omits it — Stop/older clients/tests): `_recent_bash_commands` returns `None` → **allow**. On a **present** transcript whose jsonl shape does not match `type==assistant` + `content[].type==tool_use`: lookback is `[]` → **block every** `gh issue create` and every gmk `systemctl` mut. That is fail-**closed**, not an exception, so `run_fail_open` never runs.

**Why it matters.** Predicates are either theater (no transcript) or a 100% override-rate bomb (schema drift). Neither is a world fact.

**Fix.** Drop these two as blockers (H3 already lints unit/issue claims), **or** query world state (`gh issue list` / `systemctl is-active` **now**) with an explicit timeout and a non-silent outcome. Empty parse must be treated as internal error (fail open + stderr), not as “no search found.”

### 4. `transcript_path()` fallback + concurrent sessions / worktrees
**Problem.** If `payload.transcript_path` is missing or not a file, the hook takes the **newest `*.jsonl`** under the worktree slug dir, else the main checkout’s, and **stops at the first dir that has any jsonl**. Concurrent sessions share that dir. Worktree with no local jsonl yet reads **main’s latest session**.

**Why it matters.** Direction is allow: session B’s `gh issue list --search` / `systemctl status` licenses session A’s create/stop. Merge is unaffected (uses `gh`). `state_file()` can also write `.signatures.json` / `hook_blocks.log` into the **other** checkout’s slug.

When payload lacks `transcript_path`: any PreToolUse where the field is absent, the path was rotated, or tests omit it. Contract says PreToolUse has it; the fallback still runs when `is_file()` is false.

**Fix.** No transcript in **this** payload → fail open **with a visible note** and **do not** glob another session’s jsonl. Never cross to `main_checkout_of` for transcripts (memory-dir fallback can stay).

### 5. H3: one “tool-looking” region cites the entire message
**Problem.** `res.has_tool_output_region` is message-level. `_TOOL_OUTPUT_SHAPES` includes `\b[A-Za-z_][A-Za-z0-9_.-]*\s?=\s?\S`, `file.ext:N`, and `| table |`.

**Why it matters.** Cheapest accidental defeat: one of
- `` `timeout=30` `` / `` `n=1` `` / `` `foo.py:12` ``
- any markdown table
- any fenced env/yaml/settings snippet

Those are not tool output. After that, `#2112 just merged` and `1,234 settled` are both “cited.” Self-test `"decoration span does not count"` only passes because `` `scoreboard` `` matches none of the shapes; `` `scoreboard=1` `` would zero the whole message.

**Fix.** Cite **per assertion** (nearest region within N chars), and drop `name=value` **or** require a `$ `-prefixed command / `tool_result` shape. Do not treat tables as oracles.

### 6. Vocab noise vs “override ≲ 20%”
H3 is warn-only (`exit 0`, plus `|| true` on Stop), so this will not block tools — it will train everyone to ignore Stop text in week one.

| Line | Benign sentence it flags |
|---|---|
| `\b(enabled\|disabled\|active\|inactive)\b` | “hooks are enabled”, “inactive worktree” |
| `\b(scope\|settled\|…)\b` | “out of **scope**”, “settled on option A” |
| `\b(merged\|closed\|reverted)\b` | “once this is merged”, “closed the loop” |
| `#\d{3,5}\b` | every “see #2169” |
| `\b[0-9a-f]{7,40}\b` | `defaced` / `acceded` / any short SHA in review prose |

**One-line fix.** Delete the `enabled|disabled|active|inactive` line and delete `scope|` from the next. Keep `SIBYL_…=`, unit names, comma-integers. If `#N` / `merged` stay, they **must not** be excused by a random `x=1` (issue 5).

Self-test “bare env + unit + count” expecting 3 flags is why those English words are there; they will dominate PR-discussion prose.

### 7. H1 class rule: `"provenance"` as a bare substring
**Problem.** `if phrase in desc` with `phrase == "provenance"` routes **any** new `feedback_*.md` whose description mentions provenance to `feedback_provenance_or_flag_no_third_state.md`.

**Why it matters.** A lesson about a provenance **stamp** on an artifact, or ledger data provenance, is blocked. Manifest (5) already says the 21-name family does **not** cluster by signature — class is the only net. A 4-letter stem is the wrong net.

**Fix.** Drop `"provenance"` or require `"provenance or flag"` / `"no third state"`. Keep `"verify before"` if you want a phrase, not a domain noun.

### 8. H1 bypass: Write empty, then Edit
**Problem.** `if not content.strip(): return 0`. Class rule only if `not file_path.exists()`. Edit is intentionally ungated.

**Why it matters.** Write `"\n"` (allow, file now exists, signature not recorded usefully) → Edit in the real lesson. Both rules skipped. Matches “Edit is the sanctioned path” for **updates**, not for **creates**.

**Fix.** Gate `Write` **and** `Edit` when the path is a new `feedback_*.md`, or treat empty Write as block inside memory dirs.

### 9. `_SYSTEMCTL_MUT` / `_SSH_GMK` slip-through and false blocks
**Slips (false allow):**
- `systemctl restart|reload|mask|kill` (not in the verb list)
- quoted unit: `systemctl stop 'sibyl-x.service'` / `bash -c "systemctl stop 'foo'"`
- glob/template: `sibyl-strat@*` (`*` not in `[A-Za-z0-9@._:+-]+`)
- `ssh -J bastion gmk …` / `ssh -o ProxyJump=… gmk` (`_SSH_GMK` only allows `-\S+` flags then a host token containing `gmk`)
- chained `gh pr merge 1 && gh pr merge 2` (`.search`, not `finditer`)

**False block:** a normal `ssh gmk sudo systemctl disable --now sibyl-foo` with status in a **prior session**, or status via `is-active` more than 10 Bash calls ago.

**Fix.** If you keep this predicate, parse `systemctl` after quote-stripping, include `restart|reload|mask`, and detect `gmk` anywhere in the ssh argv. Better: drop it (see 3).

### 10. H2 injects the wrong handoff file; worst case ~30 KB
**Problem.** `ls -t "$handoff_dir"/*.md | head -n 1` — newest mtime wins. A 70 KB raw panel dump is exactly what wins after a panel round. Caps: 25 600 + 4 096 + headers ≈ **30 KB** per compact.

**Why it matters.** Manifest (1): “a full live-state dump is worse than nothing.” 4 KB of panel dump crowds out the day’s record and is not MEMORY.md.

**Fix.** Prefer a stable name (`RECORD.md`, `HANDOFF.md`, or `*.record.md`), not `ls -t`. 4 KB is fine for a record; it is the wrong 4 KB that hurts.

**`jq` absent:** the `.source != compact` guard is skipped. With the settings matcher `"compact"` this is OK; if someone later copies the hook to generic `SessionStart`, every start dumps 30 KB. Keep the matcher, or parse `source` in shell without `jq`.

**As pasted:** `main_checkout=""` is never assigned; `now_iso` / `hsize` used under `set -u`. If that is not paste elision, worktree compact **never** sees main’s MEMORY.md (H2’s whole point) and the echo line errors. Confirm the file actually runs `git rev-parse --git-common-dir`.

---

## MEDIUM

### 11. H1 signature collisions / first-Write timeout
Without `memory_signature_index.py`: top-12 content words **will** collide on two short systemd/gmk lessons (false block) and **will** miss a synonym rewrite (false allow). Manifest (5) already measured the second: the 21-name family does not cluster. Class rule is the real gate — and it is currently the `"provenance"` hammer (issue 7).

377 small files should fit in 10 s on a local SSD; NFS/`$HOME` on a network volume + cold start may not. A **timeout kill is not** `run_fail_open` — Claude may fail-**closed** the Write. Two concurrent first Writes can clobber `.signatures.json`.

**Fix.** Build the index offline (or on SessionStart), cap files/bytes, write the index atomically. Do not do 377 files inside the 10 s PreToolUse.

### 12. Bash hook cost and `gh` hang
Every Bash: `_claude_git_pretool.sh` (5 s) then `_claude_action_predicates.py` (30 s). No-match path is one Python start + a few regexes (tens–low hundreds of ms). Merge path: `gh` `timeout=20` inside hook `timeout=30` → on hang you wait ~20 s then **allow** (issue 2). If `subprocess` timeout fails to kill `gh`, the **hook** is killed at 30 s — fail-closed, contrary to the banner.

**Fix.** Cut merge `gh` timeout to ~5–8 s; on timeout print and allow **only** if you still believe fail-open is right for merge (I do not). Do not pay 30 s budget on non-matching argv (cheap matcher in the shell wrapper, then exec Python).

### 13. Stop wiring
`citation_lint.py 2>&1 | head -30 || true` — always green; SIGPIPE on the linter; stderr tracebacks can become Stop context. Fine for warn-only; do not pretend this “enforces at the CLAIM.” Stop runs **after** the assertion. That is a reminder, not the linter-before-panel the proposal asked for.

---

## LOW

- `run_fail_open` + env bypasses (`SIBYL_*_DISABLE`) are the right shape.
- Signature re-verify-on-disk before block is the right stale-index handling.
- Vocab loader fix (`[A-Z0-9_]`, `#\d{3,5}\b` not treated as a comment) is real.
- G1 `just module-map` / `--check` is unrelated to session safety; fine. Manifest (3) pre-existing `audit_docs_coverage` red is not this branch.
- `_UNVERIFIED = \[?UNVERIFIED\]?` matches `FOOUNVERIFIEDBAR`; add `\b` or require brackets.
- `_MERGE_GH.search` only sees the first merge in a `;&|` chain.

---

## Manifest / tests

I am not re-deriving 8/12, 126 files, or 56 tests. Nothing in the pasted code contradicts those counts. Manifest (7) is **true as code** (`run_fail_open`, `data is None → 0`, missing transcript → 0) and **does** make issue/systemctl vacuous in practice whenever `transcript_path` is missing; merge is vacuous whenever `gh` fails **or** a “panel” + SHA comment exists. That is the judgment you asked for, not a number dispute.

H3 self-test (0,0,1,3,1) matches the five `SELF_TEST_CASES` in the paste.

---

## (a)–(k) short answers

**(a)** Week-one noise: `enabled|disabled|active|inactive` and `scope`. One-line fix: delete those two. `#N` + `merged` will also fire constantly in this repo; they are only tolerable if (b) is fixed.

**(b)** Accidental defeat: `` `x=1` ``, `` `foo.py:12` ``, or a markdown table. `name=value` matches settings/env/yaml, not tool output.

**(c)** Fallback = newest `*.jsonl` in worktree slug, else main. Wrong toward **allow** for issue/systemctl. Payload lacks `transcript_path` when the field is omitted, the path is gone, or the event is not PreToolUse.

**(d)** `gh pr view` with no number = current-branch PR. Predicate then asserts **that** PR’s comments, not necessarily the PR being merged.

**(e)** Yes: this bot’s “Panel round 1 folded — measured on `<sha>`” passes. A negative verdict that quotes the head also passes.

**(f)** Blocked: ordinary `ssh gmk systemctl disable --now UNIT` without a recent status. Slips: quotes, `restart`, globs, `ssh -J`, `bash -c` with quoted unit.

**(g)** Collision: two short lessons sharing ~12 domain words. Evade: paraphrase (already measured). First Write: lazy 377-file index vs 10 s timeout → possible fail-closed.

**(h)** Any “data provenance” / “provenance stamp” lesson misroutes to the verify-before-asserting file.

**(i)** Newest mtime `.md` (panel dump) → first 4 KB injected. Worst case ~30 KB/compact. No `jq`: skip source guard; OK only while matcher stays `compact`.

**(j)** No-match cost = Python startup. `gh` 20 s hang → wait then allow; hook kill at 30 s may fail closed.

**(k)** **Highest value:** H2 MEMORY.md re-inject after compact. **Required before merge:** rewrite `panel_record_covers_head` so `"panel" in body` + SHA (including **negative** SHA quotes, including **this bot’s** comments) is not a pass. That is the smallest change that makes the highest-stakes hook a predicate rather than a substring.

---

**Verdict: NO.** Land H2/H1/G1 after the merge predicate is a real record check (issue 1). Do not ship H4 merge/issue/systemctl as they stand — they will either never block a merge that matters or block everything until someone sets `SIBYL_ACTION_PREDICATES_DISABLE=1`.

---

### DeepSeek

## Code Review: PR #2169 — Enforcement Hooks

The PR introduces four hooks (H1–H4) plus a generated module map. The hooks are well-structured, fail-open by design, and the manifest is clear about intent. However, several predicates are either trivially bypassable or produce false positives that will erode trust. The most severe issues are a vacuous citation linter and a merge gate that fails open on infrastructure errors, undermining the primary enforcement goal.

---

### Overall Assessment

**Good things:**

- The hooks are written defensively: they parse payloads carefully, fail open on internal errors, and provide bypass environment variables.
- The shared `hooks_common.py` is clean and handles path resolution (worktree/main checkout) explicitly.
- The compaction reinject (H2) directly addresses the root cause identified by the forensic record (false “file state is current” after eviction).

**Concerning things:**

- The H3 citation linter has a message-level “tool output” exemption that makes any assertion in the same message trivially cited.
- The H4 merge predicate fails open when `gh` cannot be reached, allowing unvetted merges exactly when enforcement is most needed.
- Several vocabulary entries in H3 are too broad and will cause a high override rate.
- H1’s signature rule and class phrase “provenance” will block legitimate lessons.

---

## Detailed Findings

### H3 – Citation Linter (`scripts/citation_lint.py`, `scripts/citation_lint_vocab.txt`)

#### CRITICAL: Message-level “cited” rule is vacuous

Location: In `lint_message`, the logic sets `res.has_tool_output_region` if any fenced or inline code block matches `_TOOL_OUTPUT_SHAPES`. Then, in the per-sentence loop, **any** assertion is considered cited if `res.has_tool_output_region` is true.

```python
cited = ... or res.has_tool_output_region
```

This means a single inline code span containing `$`, `=`, or a `file:line` reference anywhere in the assistant message excuses **all** assertions in that message. The assistant frequently includes code snippets, command outputs, or literal strings that match these shapes. For example:

```
The fix is merged. You can verify with `grep -n "foo" bar.py`.
```

The assertion “The fix is merged” is italicized as cited because of the `` `grep -n` `` span. In practice, this makes the linter ineffective – nearly every assistant message will contain something that triggers the message-level exemption.

**Fix:** Remove the message-level exemption. Instead, require proximity: the assertion sentence itself must contain an `UNVERIFIED` tag or be adjacent (within the same paragraph) to a tool-output-looking region that is clearly a command result. A simpler fix is to only use `UNVERIFIED` tagging as the citation mechanism; the tool-output heuristic adds little and creates false negatives.

#### HIGH: Overly broad vocabulary causes high false-positive rate

Entries like `\b(enabled|disabled|active|inactive)\b`, `\b(merged|closed|reverted)\b`, and `\b\d{1,3}(,\d{3})+\b` will flag many benign sentences in PR discussions:

- “The feature is enabled.” → flags.
- “The CI is active.” → flags.
- “The PR was merged yesterday.” → flags.
- “There were 1,234 commits.” → flags.

The proposal’s success metric is override rate under ~20%. These generic patterns will push it far above that in the first week, causing users to disable the hook or ignore its warnings.

**Fix:** Narrow the vocabulary to domain-specific patterns. For example, instead of `enabled`, match `sibyl-[a-z0-9@.-]+\.(service|timer)\b.*\b(enabled|active|inactive)`. Similarly, `merged` should only match when preceded by `PR #` or similar. The current self-test cases (e.g., `SIBYL_CRYPTO_V18_DENSITY=1`, `sibyl-crypto-rv-soak.service is active`) are good examples of specific claims; the vocab should reflect that specificity.

#### MEDIUM: “name=value” tool output shape matches prose

The `_TOOL_OUTPUT_SHAPES` regex `\b[A-Za-z_][A-Za-z0-9_.-]*\s?=\s?\S` will match ordinary sentences like “the answer is 42” or “we set flag=true”. Combined with the message-level exemption, this further reduces the linter’s effectiveness.

**Suggestion:** Remove the `name=value` shape or require it to be on a line by itself with no surrounding prose.

---

### H4 – Action Predicates (`scripts/_claude_action_predicates.py`)

#### CRITICAL: Merge predicate fails open on `gh` failure

Location: In `check_merge`:

```python
data = _gh_pr_view(number, payload cwd)
if data is None: return 0   # fail open
```

When `gh` is unreachable, times out, or returns an error, the function returns `0` (allow), meaning a merge can proceed without any panel verification. This is the exact scenario where the gate is needed – network outages, GitHub API problems, or `gh` not installed. The manifest says all hooks fail open, but for an irreversible action like merge, failing open makes the predicate vacuous in production.

**Fix (smallest required change):** Replace `return 0` with a block:

```python
if data is None:
    _log_block("merge:gh_unavailable", command)
    return common.block("merge predicate failed: could not verify panel record (gh unavailable). Retry when network is restored.", [...])
```

This makes the hook fail **closed** for the merge action, which is acceptable because the user can still manually override with the bypass environment variable.

#### HIGH: `panel_record_covers_head` accepts any comment containing “panel” and the SHA

Location:

```python
panel_idx = first index whose body contains "panel" (lower)
...
for _, body in records[panel_idx:]:
    if head in body or (short and short in body):
        return True
```

A comment like “Panel round 1 folded — measured on 38391c8e2” passes. A negative comment “do not merge 38391c8e2” also passes. The predicate does not check whether the comment is actually a panel approval.

**Fix:** Require the comment body (the one containing the SHA) to also contain an approval indicator (e.g., `approved`, `LGTM`, `:white_check_mark:`) and not contain negation words (`do not`, `reject`, `fail`). Alternatively, use GitHub review states from the `reviews` array, where an `APPROVED` state is unambiguous.

#### MEDIUM: `check_merge` with no PR number resolves ambiguously

When `_pr_number_from` returns `None` (merge by branch name or inside a worktree without argument), the shell command `gh pr view` (without number) will resolve to the PR associated with the current branch. If no PR exists, it may fail or return something unrelated. The predicate may then either block wrongly or allow wrongly.

**Fix:** If `number is None`, block with a clear message asking the user to specify the PR number explicitly, or exit 0 with a warning. Do not rely on implicit resolution.

#### MEDIUM: `check_systemctl` has bypasses

The mutation regex `_SYSTEMCTL_MUT` does not match:

- `sudo systemctl stop ...`
- `systemctl --user stop ...`
- `bash -c 'systemctl stop ...'`
- `systemctl stop 'sibyl-strat@*'` (template unit) – the unit name regex `[A-Za-z0-9@._:+-]+` includes `*`? Actually `*` is not allowed, so it won't match, and the mutation would not be detected at all.
- `systemctl --now enable ...` is matched, but `systemctl start --now` is not valid.

Additionally, the read pattern `_read_pattern` only matches `systemctl` with read verbs, but not `systemctl show -p ActiveState` (which is a read). It does match `show`, but not `is-failed`? That's included.

**Fix:** Expand the mutation regex to allow `sudo`, `--user`, and possibly `bash -c`. Alternatively, use a more robust parsing by looking for the `systemctl` command and extracting the verb and unit from the command string, ignoring shell wrappers.

#### LOW: `check_issue` may block legitimate issues created after long investigation

The lookback of 40 tool calls may not include the duplicate search if the user did it a while ago or in a different session. This could lead to false blocks. The override rate may be high for users who diligently search but not within the last 40 Bash commands.

**Fix:** Increase lookback or allow user to explicitly confirm they searched (e.g., by including `--search-done` flag). Or make the block advisory (exit 0 but print warning) instead of hard block.

---

### H1 – Memory Write Gate (`scripts/_claude_memory_write_gate.py`)

#### HIGH: Class phrase “provenance” is too broad

Location:

```python
"provenance": "feedback_provenance_or_flag_no_third_state.md",
```

Any new lesson whose description contains the word “provenance” (e.g., “data provenance in the ledger”, “artifact provenance stamp”) will be blocked unless it writes to the canonical file. This will cause false positives and force users to misuse the canonical file.

**Fix:** Replace with a more specific phrase, e.g., `"provenance or flag no third state"` or a combination of other existing phrases.

#### MEDIUM: Signature rule can collide and evade

The signature is based on top 12 content words after stopwords, sorted, hashed. Two genuinely different lessons can share the same top-12 words (especially if they are about similar topics with similar vocabulary). Conversely, a paraphrase with synonyms will evade it. Also, on the first gated write when the index is built lazily (377 files), building the index might exceed the 10-second hook timeout, causing a fail-open (allow) and silently skipping the check. The code does not handle timeout gracefully; if `load_or_build_index` times out, it raises an exception and the hook fails open (due to `run_fail_open`), meaning the gate is bypassed on first use.

**Fix:** Pre-build the index outside the hook, or increase the timeout to 30s, and ensure that a timeout on index build does not allow the write but instead blocks with an instruction to run the index builder manually.

#### LOW: Index staleness due to Edits bypass

Edits bypass the hook, so the index can become stale. The code re-verifies against disk, which is good. However, if the file was edited to have a different signature, the old signature entry remains in the index (because the new signature is not added by the Edit hook). The next time a new file with the old signature is written, it will still be blocked because the old entry still maps to the same filename and the disk check passes (the file exists with that signature). This could cause a false block if a user reuses an old signature after editing away from it. Not critical, but worth noting.

**Fix:** Include an Edit hook to update the index, or periodically rebuild.

---

### H2 – Compaction Reinject (`scripts/_claude_compact_reinject.sh`)

#### MEDIUM: Handoff file selection by mtime can inject the wrong content

The script picks the newest `.md` in the handoff dir by mtime. If a raw panel dump (70 KB) is placed there later than the day’s record, it will be injected (truncated to 4 KB). That may add noise but is not dangerous. However, if multiple files are written in quick succession, mtime granularity may cause arbitrary selection. Better to use a consistent naming convention (e.g., `record.md`) and only inject that.

**Fix:** Hardcode the expected file name (e.g., `day-record.md`) or sort by name with date prefix.

#### LOW: If `jq` is absent, the source check is skipped

The script only checks `source == "compact"` if `jq` exists. Without `jq`, the hook will inject on every SessionStart with matcher `compact`. Since the matcher is only `compact`, this is fine. No issue.

#### LOW: Total injected bytes ~29 KB is reasonable

25 KB of MEMORY.md + 4 KB of handoff + boilerplate is within context limits and useful after compaction.

---

### Shared Plumbing (`scripts/_claude_hook_common.py`)

#### MEDIUM: `transcript_path()` fallback is unreliable in concurrent sessions

When the payload does not carry `transcript_path` (possible in PreToolUse depending on contract version), the fallback selects the newest `*.jsonl` in the project-state dirs. With concurrent sessions writing to the same directory (if worktrees share a state dir), mtime may point to a transcript from a different session, leading to wrong predicates (e.g., H4 issue/systemctl lookback reads commands from another session). The docstring acknowledges the worktree slug first, but if both sessions are in the same checkout, they share the same slug and directory; the newest file may belong to the other session.

**Fix:** Use `session_id` from the payload to locate the correct transcript file if available, or pass `transcript_path` explicitly in the hook payload. If neither is available and concurrency is possible, consider using a per-session lock or directory.

#### LOW: `state_file` chooses first existing project-state dir

If a worktree has its own state dir (with memory), the index and telemetry logs will be separate from the main checkout’s. This could lead to inconsistent H1 behavior across worktrees. It may be intentional to keep worktrees isolated, but if the memory directory itself is shared (via symlink or config), then the index should also be shared. The current code does not guarantee that.

---

### Settings.json and Justfile

The hook ordering (`_claude_git_pretool.sh` then `_claude_action_predicates.py`) is fine; the Python hook has a 30s timeout, which is acceptable given it may call `gh` (20s max) or read transcript (local, fast). For commands that match no predicate, the overhead is negligible (just regex matching). The justfile integration for generated module map is correct, with `--check` ignoring the timestamp stamp.

---

## Answers to Specific Attack Surface Questions (a)–(k)

**(a) Benign sentences flagged by each vocab line:**

- `SIBYL_[A-Z0-9_]+=` → “Set `SIBYL_FOO=bar` in the config.” (benign if it’s a recommendation, not a claim about the actual environment)
- `sibyl-[a-z0-9@.-]+\.(service|timer)` → “The `sibyl-foo.service` is defined in the repo.” (not a claim about runtime state)
- `\b(merged|closed|reverted)\b` → “The issue was closed due to inactivity.”
- `\b(enabled|disabled|active|inactive)\b` → “The dark mode is enabled by default.”
- `\b(scope|settled|unsettled|min_n|count_dl_experts|occurrence_count)\b` → “The scope of this PR is limited.” (benign)
- `\b\d{1,3}(,\d{3})+\b` → “There are 1,234 contributors.”
- `\b[0-9a-f]{7,40}\b` → “The commit `abc1234` fixed the bug.” (benign)
- `#\d{3,5}\b` → “See issue #1234.”

Lines that will push override past 20% in week one: `enabled|disabled|active|inactive`, `merged|closed|reverted`, and `\d{1,3}(,\d{3})+`. One-line fix: remove the generic state words and require them to be immediately preceded by a systemd unit or environment variable pattern (e.g., `\bSIBYL_[A-Z0-9_]+\s*=\s*\S+\s+(is |are )?(enabled|active|disabled|inactive)\b`). That reduces noise while preserving domain-specific detection.

**(b) Cheapest way to defeat message-level cited rule accidentally:** Include any inline code span with `$` or `=` in the same message. For example: “The fix is merged. Run `echo $PATH`.” The `$PATH` triggers `_TOOL_OUTPUT_SHAPES`, setting `has_tool_output_region = True`, and all assertions in that message become cited. This happens constantly. Fix: require the tool-output-looking region to be **within the same sentence** as the assertion, not the whole message.

**(c) Concurrent sessions / transcript_path fallback:** When `transcript_path` is absent, `transcript_path()` picks the newest `.jsonl` in the project state directory. If two sessions are active in the same checkout, the newest file may belong to the other session, causing H4’s lookback functions to read commands from the wrong session. This can lead to false blocks (if the other session didn’t search) or false allows (if the other session did search). The payload likely always carries `transcript_path` for PreToolUse, but if not, this is a real problem. Fix: use `session_id` from payload to find the correct transcript file (Claude Code stores transcripts by session ID? Need to verify contract). If not available, consider failing closed or using a per-session directory.

**(d) `check_merge` with `_pr_number_from` returning None:** `gh pr view` without number resolves to the PR for the current branch. If no PR, it returns an error. The hook then calls `_gh_pr_view(None, cwd)` which may fail and return `None`, causing a fail-open (allow). So a merge without a PR number (e.g., `gh pr merge` inside a branch with no PR) will be allowed without panel check. That is dangerous. Fix: if `number is None`, block with a message requiring explicit PR number or abort.

**(e) Non-panel comment containing “panel” and head sha:** Any comment with the word “panel” and the SHA passes. Example: “Panel discussion notes — the head at 38391c8e2 fails CI.” This is a negative verdict but passes. Fix: require the comment to be an approval (e.g., body contains “approved” or “LGTM” and does not contain “fail”, “reject”, “do not merge”). Alternatively, use GitHub review state `APPROVED` from the `reviews` array, which is authoritative.

**(f) systemctl bypasses:** Blocked command: `sudo systemctl stop sibyl-strat.service` (not matched). Bypass: `systemctl stop sibyl-strat@*` (unit regex doesn’t match `*`), `bash -c 'systemctl stop ...'`, `systemctl stop $(...)`, `systemctl --user stop ...`. Many ways to evade. Fix: expand regex to allow `sudo` and `--user`, and handle template units by matching `sibyl-strat@` prefix. A robust solution would parse the command with a grammar, but that’s overkill. At minimum, block any `systemctl` command with a mutating verb regardless of wrapper.

**(g) H1 signature collisions and first-run timeout:** Two different lessons on similar topics may share top-12 content words, causing false blocks. Paraphrases evade. On first gated write, building the index of 377 files may take several seconds; if it exceeds 10s, the hook fails open and the gate is bypassed. Fix: pre-build index outside hook, increase timeout, or block if index build times out rather than allow.

**(h) H1 class rule “provenance”:** A lesson about “data provenance in the ledger” or “artifact provenance stamp” would be blocked. This is too broad. Fix: replace with a more specific phrase from the forensic record, like `"verify before asserting"` or `"check before asserting"`.

**(i) H2 injection when newest handoff file is a raw panel dump:** The script picks newest `.md` by mtime, which could be a 70 KB dump. It truncates to first 4 KB, so it’s not huge but may inject irrelevant content, wasting context. Total injected bytes: 25 KB + 4 KB = 29 KB, acceptable. If `jq` is absent, the hook fires only on compact event (matcher), so no problem.

**(j) Per-call overhead for no-match commands:** The Python script loads regexes and checks the command string; it does not touch disk or network unless a match is found. Overhead is sub-millisecond. If `gh` hangs at 20s inside the 30s timeout, the subprocess is killed and the hook fails open (except in our required fix for merge). For merge, it will block after timeout if we implement the fix. That’s acceptable but may delay the Bash command by up to 20s.

**(k) Single highest-value thing and required change:** Highest-value is the compaction reinject (H2) because it directly mitigates the root cause of false “file state is current” claims. The single required change before merge: **make `check_merge` fail closed when `gh` is unavailable** (line `if data is None: return 0` in `_claude_action_predicates.py`). Without this, the panel enforcement is ineffective in real-world conditions.

---

## Merge Verdict

**Do not merge as-is.** The H4 merge predicate’s fail-open on infrastructure errors makes the core enforcement vacuous, and H3’s message-level citation exemption makes the linter almost useless. These are critical defects that undermine the PR’s purpose.

### Smallest Required Change

In `scripts/_claude_action_predicates.py`, in the `check_merge` function, change:

```python
if data is None: return 0   # fail open
```

to:

```python
if data is None:
    _log_block("merge:gh_unavailable", command)
    return common.block("merge predicate failed: could not verify panel record (gh unavailable). Retry when network is restored.", ["..."])
```

Additionally, adjust `panel_record_covers_head` to require approval language (e.g., body contains `approved` or `LGTM`) and not contain negation. This ensures the merge gate is effective.

After that, address the H3 message-level exemption and vocabulary noise as high-priority follow-ups.

---

### GLM

# Code Review: PR #2169 — Enforcement Hooks

## Summary

The PR's architecture is sound: fail-open plumbing, predicate-not-action design, and the H1 signature gate directly attacks the forensic's root cause (21 names for one lesson). But several predicates are **vacuous under cheap defeat**, and one blocking gate is **trivially bypassable**. Below, ordered by severity.

---

## CRITICAL

### C1. `panel_record_covers_head` — the merge gate is self-satisfiable by the developer

**File:** `scripts/_claude_action_predicates.py`, `panel_record_covers_head`

**Problem:** The predicate passes when *any* comment or review body contains the bare substring `"panel"` (case-insensitive) AND the head SHA appears in that comment or any later one. There is no check on **who** wrote the comment, whether the verdict was **positive**, or whether "panel" was used in a relevant context.

A developer can post a comment: `"Re-running panel tests for abc1234"` — contains "panel" and the SHA. The predicate passes. A CI bot that posts `"panel-test suite completed (abc1234)"` also passes. A negative verdict like `"Do NOT merge abc1234 — panel rejected"` also passes because the function never checks polarity.

This makes the merge predicate **vacuous** — it gates on a signal the gated party can produce themselves.

**Why it matters:** This is the single blocking gate that prevents unreviewed merges. If it's self-satisfiable, it provides no enforcement, only theater.

**Fix:** Require a structured tag from a specific author/review-state, e.g.:
```python
# Require the panel record to be a REVIEW (not a comment) with state APPROVED,
# OR a comment matching a strict pattern like "PANEL-APPROVED: <sha>" from a known bot.
PANEL_TAG = re.compile(r"\bPANEL[- ]?APPROVED\b.*\b[0-9a-f]{7,40}\b", re.I)
```
At minimum, restrict to reviews with `state == "APPROVED"` rather than any comment body.

---

## HIGH

### H1. Citation linter's message-level "cited" rule is trivially defeated by any `` `x=y` `` span

**File:** `scripts/citation_lint.py`, `lint_message`

**Problem:** An assertion is "cited" if `res.has_tool_output_region` is True — which is set when ANY fenced block or inline code span in the message matches a tool-output shape. The `name=value` shape `\b[A-Za-z_][A-Za-z0-9_.-]*\s?=\s?\S` matches any inline span containing `=`.

Include `` `config_path=/etc/sibyl` `` anywhere in the message → `has_tool_output_region = True` → **every assertion in the message** is excused, regardless of proximity.

**Why it matters:** The linter is warn-only, so this doesn't block. But it makes the linter vacuous in practice — any message that happens to contain an inline code span with an `=` sign gets a free pass on all claims. The noise budget is spent on false negatives, not signal.

**Fix:** Drop the `name=value` shape from `_TOOL_OUTPUT_SHAPES` (it is the least specific and most common in non-tool-output contexts), and change the message-level excuse to a proximity-based one: an assertion is "cited" only if a tool-output region appears within ±200 chars of it (same as the `UNVERIFIED` rule). This is a ~10-line change in `lint_message`.

### H2. `transcript_path()` fallback ignores `session_id` — concurrent sessions cross-read

**File:** `scripts/_claude_hook_common.py`, `transcript_path`

**Problem:** When the payload doesn't carry `transcript_path` (or the path is stale/non-existent), the fallback globs `*.jsonl` in the project-state dir and picks the newest by mtime. In a concurrent-session scenario, the newest `.jsonl` belongs to the **other** session. The manifest says the payload carries `session_id` — but the code never uses it.

This affects `_recent_bash_commands` in `_claude_action_predicates.py`: if session A reads a systemctl unit and session B (newer transcript) tries to mutate it, the fallback reads session A's transcript, sees the read, and **allows** the mutation. Conversely, if session A did the read and session B's transcript is the one that's newest but session B didn't read, the fallback reads session B's transcript, doesn't find the read, and **blocks** a legitimate mutation in session A.

**Why it matters:** The systemctl and issue predicates depend on transcript history. Cross-session contamination makes them wrong in both directions.

**Fix:** Use `session_id` from the payload to filter the glob:
```python
sid = payload.get("session_id", "")
if sid:
    for cand in d.glob(f"*{sid}*.jsonl"):
        ...
```
If `session_id` is absent, return `None` (fail open) rather than guessing.

### H3. H1 class rule — bare substring "provenance" misroutes unrelated lessons

**File:** `scripts/_claude_memory_write_gate.py`, `CLASS_PHRASES`

**Problem:** The phrase `"provenance"` is checked as a bare substring of the description line. A new lesson about **data provenance in the ledger** (e.g., description: `"Ledger provenance: every row carries a source hash"`) would be blocked from writing to its own file and misrouted to `feedback_provenance_or_flag_no_third_state.md`, which is about verifying claims, not about data lineage.

Similarly, `"verify before"` as a substring would match `"Verify before deploying"` (CI hygiene), `"Verify before committing"` (git), etc.

**Why it matters:** False positives on memory writes are blocking — the agent can't create a legitimately new lesson without a bypass env var. This directly undermines the gate's adoption.

**Fix:** Replace bare-substring matching with word-boundary + context:
```python
CLASS_PHRASES = {
    "verify before assert": "feedback_provenance_or_flag_no_third_state.md",
    "check before assert": "feedback_provenance_or_flag_no_third_state.md",
    "a claim is not": "feedback_provenance_or_flag_no_third_state.md",
    r"\bprovenance\b.*\b(flag|unverified)\b": "feedback_provenance_or_flag_no_third_state.md",
    r"\bnot the system of record\b": "feedback_config_file_is_the_sot_not_the_doc.md",
}
```
This requires `CLASS_PHRASES` values to be regexes (one-line change to the lookup), but eliminates the misroute.

---

## MEDIUM

### M1. Citation vocab — three lines will push noise far past 20% in week one

**File:** `scripts/citation_lint_vocab.txt`

Three vocab lines match ordinary engineering prose:

| Line | Benign sentences flagged |
|---|---|
| `\b(merged\|closed\|reverted)\b` | "I merged the two lists" / "This issue was closed by the previous PR" |
| `\b(enabled\|disabled\|active\|inactive)\b` | "The feature was enabled in the last release" / "The user was inactive" |
| `\b(scope\|settled\|...)\b` | "The scope of this PR" / "Out of scope" / "Scope creep" |

Since the linter is warn-only, these don't block. But the proposal's success metric is "override rate under ~20%." If every PR discussion message containing "scope" or "merged" generates a citation lint warning, the signal-to-noise ratio makes the linter ignorable within a week.

**Fix:** For lines 3-4, require a tool-output context (e.g., `\b\w+\.service\b[^.]*\b(enabled\|active)\b` or drop the bare words and rely on the more specific `sibyl-*.service` line). For line 5, remove `\bscope\b` or require `\bscope:\s*\w` (config shape). Each is a one-line edit to the vocab file.

### M2. H1 lazy index build on first Write risks the 10s hook timeout

**File:** `scripts/_claude_memory_write_gate.py`, `decide` → `msi.load_or_build_index`

With 377 files, the first-ever Write to the memory dir triggers `load_or_build_index`, which reads every `.md` file, strips markdown, extracts descriptions, tokenizes, and hashes. On a cold cache with slow disk, this could approach or exceed the 10s hook timeout. A timeout kills the hook → fail open → the write proceeds ungated, and the index is never persisted.

**Fix:** Ship a pre-built `.signatures.json` in the repo, or trigger a build at SessionStart (not PreToolUse). A justfile target `just memory-index` that builds/updates the index is the cleanest fix.

### M3. H4 systemctl unit regex misses quoted units and globs

**File:** `scripts/_claude_action_predicates.py`, `_SYSTEMCTL_MUT`

The unit capture group `[A-Za-z0-9@._:+-]+` excludes `"`, `'`, and `*`. Commands like:
- `systemctl stop 'sibyl-crypto.service'` — the `'` after whitespace prevents the unit from matching → mutation not detected → **false negative**.
- `systemctl stop sibyl-strat@*.service` — `*` breaks the match → false negative.

**Fix:** Allow optional quotes and globs:
```python
_UNIT = r"""["']?(?P<unit>[A-Za-z0-9@._:+*-]+)["']?"""
_SYSTEMCTL_MUT = re.compile(rf"\bsystemctl\b...(?P<verb>stop|disable|start|enable)\s+(?:--now\s+)?{_UNIT}")
```

### M4. H2 `jq` dependency for source validation — absent jq means the reinject fires on every SessionStart

**File:** `scripts/_claude_compact_reinject.sh`

If `jq` is absent, the source check is skipped entirely (`if ... command -v jq`). The script then unconditionally emits its payload on every SessionStart event that matches the `"compact"` matcher. This is fine *if* the Claude Code `"compact"` matcher is precise. But if the matcher ever fires on non-compact events (e.g., a startup that includes compact in a broader category), the reinject fires spuriously, injecting 30 KB into an already-strained context.

**Fix:** Replace the jq check with a python one-liner (`python3 -c "import json,sys; ..."`), since Python is already a dependency for the other hooks. Or use `grep -o '"source":"[^"]*"'` as a portable fallback.

### M5. Stop hook may lack both `last_assistant_message` and `transcript_path`

**File:** `scripts/citation_lint.py`, `message_from_payload`

The manifest says "Stop payload carries `last_assistant_message`" but marks the contract as `VERIFIED-BY-DELEGATE`. If the actual field name differs (e.g., `lastAssistantMessage`), `message_from_payload` returns empty. The fallback is `transcript_path` — but the manifest only confirms PreToolUse carries `transcript_path`, not Stop. If the Stop payload lacks both, the linter has no message and silently does nothing — **vacuous**.

**Fix:** Verify the field name against the actual hooks documentation (the manifest explicitly asks me to check this). If the field name is wrong, the linter never fires. Add a stderr note when the message is empty so the failure is observable.

---

## LOW

### L1. H2 handoff injection picks newest `.md` by mtime — may inject a raw dump

**File:** `scripts/_claude_compact_reinject.sh`

`ls -t "$handoff_dir"/*.md | head -n 1` picks the newest `.md` regardless of content. A 70 KB raw panel transcript dropped into the handoff dir would be selected over the day's structured record. The 4 KB cap limits damage, but the wrong content is injected.

**Fix:** Prefer files matching `*record*.md` or `*summary*.md` before falling back to newest-by-mtime. One-line change to the `ls` pattern.

### L2. Per-call Python startup cost on every Bash invocation

**File:** `.claude/settings.json`, PreToolUse(Bash) second hook

The action predicate hook is Python and runs on every `Bash` PreToolUse. Python startup is ~50-100ms cold. For a developer running many quick commands, this adds up. The hook does early-exit on `tool_name != "Bash"` and no-regex-match, so the cost is only the startup + three regex searches.

**Fix (optional):** Add a shell-level pre-filter that only invokes Python when the command contains `gh pr merge`, `safe-merge`, `gh issue create`, or `systemctl` + `gmk`:
```bash
case "$cmd" in
  *gh\ pr\ merge*|*safe-merge*|*gh\ issue\ create*|*systemctl*gmk*) python3 ... ;;
  *) exit 0 ;;
esac
```

### L3. `head -30` on citation_lint.py may truncate multi-flag output

**File:** `.claude/settings.json`, Stop hook

`citation_lint.py 2>&1 | head -30` truncates to 30 lines. If the linter flags many assertions, the summary is cut. Since it's warn-only, this is cosmetic, but the `2>&1` mixes tracebacks into the limited output.

**Fix:** Increase to `head -50` or write to the log file and print only a one-line summary (which is what the code already does — `print(summary_line(res))`).

---

## Manifest Verification

- **Manifest line 2** (hook contract): The code uses `tool_name`, `tool_input`, `cwd`, `transcript_path` — consistent with the manifest. But `session_id` is listed as carried by PreToolUse and **never used** in the code (see H2). The Stop hook's `last_assistant_message` field is unverified (see M5). **Flag: `session_id` is available but unused — this is the root cause of the concurrency bug.**
- **Manifest line 4** (H3 self-test fixes): Verified in the vocab file — `SIBYL_[A-Z0-9_]+=` (widened) and `#\d{3,5}\b` (loaded, not dropped as a comment). Both fixes are present.
- **Manifest line 7** (fail open): Verified — `run_fail_open` catches all exceptions and returns 0; the shell hook always `exit 0`; the citation linter always returns 0.

---

## Verdict: **REQUEST CHANGES**

**Highest-value thing this PR does:** H1's signature + class gate (memory write-gate) directly eliminates the "21 names for one lesson" failure mode identified in the forensic. This is the structural fix that matters most.

**Smallest required change before merge:** Fix C1 — replace the bare `"panel"` substring match in `panel_record_covers_head` with a structured tag or review-state check. Without this, the merge gate is self-satisfiable and provides no real enforcement. The change is ~5 lines in `panel_record_covers_head`.

**Recommended second change (same PR or fast-follow):** Fix H1 — change the citation linter's message-level "cited" excuse to proximity-based, and drop the `name=value` shape from `_TOOL_OUTPUT_SHAPES`. Without this, the linter is trivially defeated by any inline code span with `=`.

**Everything else** (M1-M5, L1-L3) can be fast-followed, but M2 (lazy index timeout) and H2 (session_id filtering) should be tracked before the hooks see heavy concurrent use.

---

### Kimi

# Code Review: PR #2169 — enforcement hooks

**Verdict: REQUEST CHANGES — small, same-day.** The architecture is right (predicates as facts, fail-open everywhere, warn-only linter as measurement, re-verify-before-block in H1). But the merge predicate's core check passes on *negative* evidence, and the command matchers fire inside quoted strings — both are one-to-three-line fixes. Details below, organized by severity; attack-surface letters noted inline.

---

## What's good (say it plainly)

- **H2 is the highest-value thing in this PR (k).** It directly remediates the forensic's measured failure (8/12 wrong claims with the oracle in context because MEMORY.md was evicted), costs nothing when it misfires, and the `RE-INJECTED` line teaches the correct rule ("file state is current" is false post-compaction).
- H1's **re-verify against disk before blocking** (`existing_path.is_file() and msi.signature_of_file(existing_path) == sig`, stale → drop, never enforce) is exactly the right stale-index discipline.
- Fail-open via `run_fail_open` + per-block telemetry (`hook_blocks.log`) is the right availability posture.
- H3 being warn-only with a logged flag rate matches the panel's own success metric (override rate < 20%) — it ships a measurement instrument, not a gate.
- The `--check` stamp exclusion in G1 avoids perpetual drift. The `#\d{3,5}` loader bug being caught by self-test is a good sign the tests are real.

---

## HIGH

### H-1. `panel_record_covers_head` passes on negative and anticipating evidence (e)
**Lines:** `panel_idx = first index whose body contains "panel" (lower)` and `for _, body in records[panel_idx:]: if head in body or (short and short in body): return True`.

**Problem:** The predicate checks *co-occurrence*, not *verdict*. All of these PASS the gate:
- `"do not merge <sha> — panel findings unresolved"` (contains "panel" + head sha),
- `"the panel hasn't run on <sha> yet"`,
- a CHANGES_REQUESTED review saying `"needs panel sign-off for <sha>"`,
- any early comment containing the word "panel" followed by a *later* comment where the 7-char sha appears as an unanchored substring of a CI hex blob (`short in body` has no `\b`).

The predicate's entire purpose is "a panel record covers this head." As written it asserts "the words panel and a sha-ish string both appear in the comment stream." That is a false-negative against purpose — the worst direction for a merge gate.

**Fix (one logical change, required for merge):** match the panel bot's known verdict template, and require the sha in the *same* record:
```python
PANEL_VERDICT = re.compile(r"\bpanel\b[^\n]*\bmeasured on\b", re.I)  # the bot's posted format
...
for _, body in records:
    if PANEL_VERDICT.search(body) and (head in body or re.search(rf"\b{re.escape(short)}\b", body)):
        return True, short, "ok"
return False, short, "no panel verdict quotes head"
```
Drop the cross-record `records[panel_idx:]` window — it's the mechanism that lets "panel?" at t1 launder a sha at t2. If the bot's format isn't stable enough to regex, *that* is the finding: give the panel a structured verdict line and match it.

### H-2. Matchers fire inside quoted strings; `gh pr merge` in a grep gets gated (d, partial f)
**Lines:** `_MERGE_GH = re.compile(r"\bgh\s+pr\s+merge\b(?P<rest>...)")`, same shape in `_ISSUE_CREATE`, `_SSH_GMK`.

**Problem:** The regexes scan the raw command string with no command-position anchoring and no quote-stripping. `grep -rn "gh pr merge" scripts/` matches; `rest` yields no number → `_pr_number_from` returns None → `gh pr view` (no arg) resolves the *current branch's* PR → if that PR has no panel record for head yet (i.e., the entire early life of every PR, **including this one**), the **grep is blocked**. Same for `sed` edits of this very file, `git log --grep=`, doc heredocs. `echo "gh issue create ..."` is blocked unless a search appears in the transcript. This will burn the override budget in week one and teach bypass-by-env.

Related in `_pr_number_from`: flag *values* aren't skipped, only flag tokens — `gh pr merge --match-head-commit 1234567` (all-digit shas exist) resolves PR #1234567, `gh` errors, **fail open**.

**Fix:** anchor to command position — `(?:^|[;&|`(]\s*)gh\s+pr\s+merge\b` (and same for `gh issue create`, `ssh`); skip flag values in `_pr_number_from` or require the number to precede any flag. One regex change per matcher.

### H-3. `_SSH_GMK` is evaded by ordinary ssh syntax; `_SYSTEMCTL_MUT` has four holes (f)
**Lines:** `_SSH_GMK = re.compile(r"\bssh\s+(?:-\S+\s+)*(?:\S+@)?\S*gmk\S*")`, `_SYSTEMCTL_MUT` verb list and unit class.

**Problems, each independently sufficient:**
1. `ssh -i ~/.ssh/key gmk …` — `(?:-\S+\s+)*` consumes `-i ` but not the separate-arg value; `\S*gmk\S*` then must match at `~/.ssh/key` and fails. No match → **all systemctl checks skipped**. Same for `-p 2222`, `-o StrictHostKeyChecking=no`. This is the most common real-world ssh form.
2. `systemctl -H gmk stop x.service` / `systemctl --host=gmk …` — systemctl's *native* remote execution; no `ssh` literal → predicate never engages.
3. `systemctl stop "sibyl-x.service"` — `"` is outside the unit char class → no match → evaded.
4. `restart`, `reload`, `mask` are not verbs. `restart` is *the* mutation after a config deploy; the gate covers stop/disable/start/enable and misses the most frequent one.

**Fix:** `_SSH_GMK` → `\bssh\b[^;&|\n]*\b\S*gmk\S*` (or treat `-H|--host` with a gmk arg as gmk-context); add `restart|reload|mask` to the verb group; allow optional quotes around the unit (`"?(?P<unit>[…]+)"?`). Each is a one-line edit.

### H-4. The "read before mutate" fact isn't required to be on gmk
**Lines:** `if read_pat.search(command[: mut.start()]): continue` and `if any(read_pat.search(c) for c in recent): continue`.

**Problem:** `systemctl status sibyl-crypto.service` run **on the laptop** satisfies `ssh gmk systemctl stop sibyl-crypto.service`. The predicate asserts "unit state was read" when the fact that matters — "unit state was read *on gmk*" — is false. This is the vacuous-predicate failure the panel explicitly warned about: it will certify exactly the wrong lesson ("I checked status") while the unchecked remote mutation proceeds.

**Fix (one line each):** conjoin the host check — `read_pat.search(prefix) and _SSH_GMK.search(prefix)`, and `any(read_pat.search(c) and _SSH_GMK.search(c) for c in recent)`.

---

## MEDIUM

### M-1. Vocabulary noise lines will blow the 20% budget in week one (a)
Per-line benign sentences that get flagged:
- `SIBYL_[A-Z0-9_]+=` — "The fix is to export `SIBYL_HANDOFF_ROOT=/tmp` first." (Keep — this was the actual forensic case.)
- `sibyl-…\.(service|timer)` — "Restart sibyl-crypto-rv-soak.service after deploy." Constant in a systemd-heavy repo; keep, it's the domain.
- `\b(merged|closed|reverted)\b` — "After this merges, rebase yours." Future/conditional tense is not a verifiable claim. Fix: `\b(just|already|was)\s+(merged|closed|reverted)\b`.
- `\b(enabled|disabled|active|inactive)\b` — "Active development," "the retry loop is active in soak mode." Fix: `\b(is|was|still|currently)\s+(enabled|disabled|active|inactive)\b`.
- `\b(scope|settled|…)\b` — **"Out of scope for this PR"** is flagged. `scope` is ordinary prose. Fix: drop `scope` or require `scope=`.
- `#\d{3,5}\b` — "As discussed in #2168…" Every PR mention is flagged; the risky claim is PR-ref + status-verb, already covered by the `merged|closed|reverted` line. Fix: delete this line.
- `\b\d{1,3}(,\d{3})+\b`, `\b[0-9a-f]{7,40}\b` — fine (rarely in benign prose; `acceded`/`defaced` are acceptable casualties).

The four lines above are the difference between a 5% and a 40% flag rate on ordinary status chatter. All fixes are one-line.

### M-2. Message-level "cited" rule is accidentally defeatable (b)
**Line:** step 4 — `cited if … or res.has_tool_output_region (message-level)`.

**Problem:** one tool-output-*looking* region anywhere excuses every assertion in the message. Cheapest accidental defeats: an inline `` `foo.py:42` `` reference (file:line shape), any inline `` `limit=50` `` (name=value shape), or a markdown table. Agents cite `file:line` constantly — so a large fraction of messages self-excuse, and the flag log measures message *composition*, not claim provenance.

**Fix:** reuse the existing ±200-char window — cited iff a tool-output region *span* overlaps the window around the hit, instead of message-level OR. The "quote the oracle" pattern (claim adjacent to pasted output) survives; distant bare claims don't.

### M-3. H1 `_MEMORY_PATH` ignores `CLAUDE_CONFIG_DIR`; class phrases are polarity-blind (h)
**Lines:** `_MEMORY_PATH = re.compile(r"/\.claude/projects/[^/]+/memory/[^/]+\.md\Z")`; `CLASS_PHRASES` entries `"provenance"`, `"verify before"`.

**Problems:**
1. The common module honors `CLAUDE_CONFIG_DIR`; the reinject script honors it; the **gate** hardcodes `/.claude/projects/`. Anyone on a non-default config dir gets a gate that never fires — silent false negative, and inconsistent with its sibling hooks. Fix: build the prefix from `os.environ.get("CLAUDE_CONFIG_DIR", ~/.claude)` like `project_state_dirs` does.
2. A new lesson whose description says "data provenance for ledger rows" or "does not verify before asserting X" substring-matches and is blocked/misrouted to `feedback_provenance_or_flag_no_third_state.md` — a false block that teaches vocabulary-gaming. Fix: drop bare `"provenance"` (or require co-occurrence with `claim|assert`); anchor `"verify before"` → `"verify before assert"`.

On (g): the lazy 377-file index build is a non-issue within 10 s (small local files; verify `load_or_build_index` doesn't shell to git). Signature collisions on real data measured at 1/377 — acceptable; the re-verify-before-block caps the cost of the rest.

### M-4. `transcript_path()` fallback picks the newest transcript across concurrent sessions (c)
**Lines:** the `for d in project_state_dirs(payload)` glob loop with `if newest is not None: break`.

**When the payload lacks `transcript_path`:** the `CLAUDE_TOOL_INPUT` env fallback in `read_payload()` carries only `tool_input` — no `transcript_path`, `session_id`, or `cwd`. That is exactly when the glob path runs. Two sessions in one checkout share one slug dir; newest-mtime wins, which may be the *other* session's file. `check_issue`: their search excuses my `gh issue create` (false allow) or my search is invisible (false block). `check_systemctl`: both directions. `check_merge` is immune (uses `gh`, not transcript).

**Fix:** before globbing, try `d / f"{payload['session_id']}.jsonl"` — the payload always carries `session_id`, and it's exact. Two lines.

### M-5. H2 picks the newest `.md` by mtime; truncation shows the stale head (i)
**Lines:** `newest=$(ls -t "$handoff_dir"/*.md … | head -n 1)`; `head -c "$MEMORY_CAP"`.

A 70 KB raw panel dump touched after the day's record gets injected (first 4 KB of panel noise). Prefer a canonical name (`RECORD.md`/`<today>.md`) and fall back to mtime. Worst-case injection is 25,600 + 4,096 + banners ≈ **30 KB (~7–8k tokens) per compaction** — defensible spend for reseeding the lesson index, but `head -c 25600` of an append-chronological MEMORY.md shows the *oldest* lessons; make truncation tail-aware (`head` + `tail`, or a priority section). Also `ls -t` breaks on newline filenames — use `find … -print0 | sort -z`. (The `jq`-absent branch is moot today — the settings matcher already scopes to `compact` — but it's a footgun if the matcher is ever widened; LOW.)

### M-6. Silent vacuity: exec bits, shebangs, and `|| true`
**Line:** settings.json — `"command": "$CLAUDE_PROJECT_DIR/scripts/citation_lint.py 2>&1 | head -30 || true"` (and all four entry points invoked directly).

If any script loses its exec bit or shebang, the shell exits 126 — harness treats non-2 as allow, `|| true` masks even that — and **every predicate is silently vacuous forever**. The only symptom is absent logs. Fix: a CI smoke that pipes `{}` into each entry point and asserts exit 0 (plus `git ls-files -s` exec-bit check). ~10 lines in `test-session-guards.sh`.

---

## LOW (fix opportunistically)

- `recent_tool_uses(n)` counts **tool calls**, not Bash calls — with interleaved Read/Edit, `SYSTEMCTL_LOOKBACK=10` may cover 2–3 Bash calls. Filter to `name=="Bash"` first, then take last n.
- If the 4 MB `tail_lines` window contains **zero** tool_use blocks (one giant tool_result — this repo pastes 70 KB+ outputs), `recent == []` → `any()` is False → **false block** on `gh issue create`. Treat "window yielded nothing" as inconclusive → allow-with-note, consistent with missing-transcript behavior.
- `_read_pattern(stem)` has no trailing boundary: `status sibyl-foobar` satisfies `stop sibyl-foo`. Append `\b`.
- `check_merge` block message prints `PR #None` on the no-arg path — use `number or data.get("number")`. (Otherwise the no-arg path is semantically fine: `gh pr view` resolves the current branch's PR, which *is* the no-arg merge target; on main/detached it errors → fail open.)
- `records.sort` on `submittedAt`/`createdAt` will raise `TypeError` if any record carries a null timestamp → fail open. Coerce to `""`.
- `gh pr view --json comments` returns the last ~100 comments; a panel record older than that on a busy PR → false block. Panel comments are normally recent; note it in the docstring.
- Fail-open events for the **merge** predicate (unreachable/unauthed `gh`) go only to stderr. They're the events you most want counted — append them to `hook_blocks.log` as `predicate=merge:fail_open`.
- (j) Per-Bash-call cost for a non-matching command is one Python startup (~100–150 ms) + three regexes; no git/gh subprocess (those only run on match or block). `gh` hang is bounded by `GH_TIMEOUT_S=20` inside the 30 s hook timeout → fail open with note. Acceptable. Optional: byte-scan fast-path `sys.exit(0)` before heavy imports.
- Vocab loader comment syntax (`#`, `# `, `##` are comments; `#\d…` is a regex) is clever and fragile — a future `# TODO` without a space becomes a regex matching literal text. Document at the top of the file or switch to `##`-only comments.
- `project_state_dirs` evaluates `main_checkout_of(proj)` (a git subprocess) eagerly even when the first slug dir exists — make it lazy.
- H1 class rule only covers `feedback_*`; a `project_*` or `reference_*` file can still carry a paraphrased duplicate (signature rule evaded by synonyms). By design; note it.

---

## Merge verdict

**Highest-value (k):** H2 — it targets the measured failure mode with zero false-positive surface.

**Smallest required change (k):** fix `panel_record_covers_head` (H-1) — replace the bare `"panel" in body` + cross-record sha window with the panel bot's verdict template and a same-record, word-boundaried sha match, at the two cited lines. A merge gate that passes on "do not merge `<sha>`" is worse than no gate, because it certifies the absence it was built to detect.

**Strongly recommended in the same PR (each ≤ 3 lines):** H-2 anchoring, H-3 ssh/verb/unit fixes, H-4 ssh-scoped read, M-6 smoke test. **Fine as follow-ups:** M-1 vocab tuning (H3 is warn-only — measure first, tune on data), M-2 proximity window, M-3, M-4, M-5.

Manifest cross-check: claims 2 (payload field names `tool_name`/`tool_input`/`cwd`/`transcript_path`/`session_id`, SessionStart `compact` matcher, Stop `last_assistant_message`) match the documented hook contract as I know it, including the defensive fallback for older versions lacking `last_assistant_message` — good. I found no manifest numbers that contradict the code as shown.

---

### Mistral

Here’s my senior code review with **actionable, specific feedback** per file, severity-rated, with a **merge verdict** at the end.

---

---

### **1. `.claude/settings.json` (Hook Wiring)**
**CRITICAL: Ordering & Timeout Risk**
- **Problem**: `_claude_git_pretool.sh` (5s) runs **before** `_claude_action_predicates.py` (30s) on **every Bash call**. If `gh` hangs (e.g., `gh pr view` at 20s), the 30s hook may timeout **after** the 5s hook, but the **session is already blocked** by the first hook’s timeout.
  **Why it matters**: A `gh` hang in `check_merge` (which calls `gh pr view`) could wedge the session for 20s, then the 30s hook times out, but the **5s hook already passed** (since it’s a separate process). This violates the "fail-open" contract because the **user perceives a hang**, not a clean fail-open.
  **Fix**: Move `_claude_action_predicates.py` to **run first** (swap order in `PreToolUse` for Bash). This ensures the 30s hook (which does the heavy lifting) runs first, and if it fails open, the 5s hook is irrelevant.
  **Severity**: **CRITICAL** (session wedge risk).

**MEDIUM: Stop Hook Noise**
- **Problem**: `citation_lint.py` is **warn-only** (always exits 0) but prints to **stdout** (not stderr). This pollutes the user’s context with lint warnings.
  **Fix**: Redirect stdout to stderr (`2>&1` is already there, but the **summary line** should go to stderr).
  **Severity**: **MEDIUM** (UX noise).

---

---

### **2. `scripts/_claude_hook_common.py`**
**HIGH: `transcript_path()` Fallback is Dangerous**
- **Problem**: If `payload["transcript_path"]` is missing, it falls back to the **newest `*.jsonl`** in the project-state dirs. In concurrent sessions, this could pick up **another session’s transcript**.
  **Why it matters**: `recent_tool_uses()` and `last_assistant_text()` would then **read the wrong session’s history**, causing **false positives/negatives** in predicates (e.g., `check_systemctl` might see a `systemctl status` from another session and allow a mutation).
  **Fix**: **Remove the fallback**. If `transcript_path` is missing, return `None` and let callers fail open (as they already do).
  **Severity**: **HIGH** (cross-session contamination).

**MEDIUM: `project_state_dirs()` Worktree Logic**
- **Problem**: `main_checkout_of()` uses `git rev-parse --git-common-dir`, but if the worktree is **not a git repo** (e.g., a symlink), this fails silently, and the fallback to `Path.cwd()` may not match the main checkout.
  **Fix**: Add a **fallback to `$GIT_DIR`** (if set) or `$GIT_WORK_TREE`.
  **Severity**: **MEDIUM** (path resolution fragility).

**LOW: `tail_lines()` Inefficiency**
- **Problem**: Reads the **entire file** (up to `max_bytes`) into memory, even if only the last few lines are needed.
  **Fix**: Use `seek()` to the end and read backwards until `max_bytes` are collected.
  **Severity**: **LOW** (performance, not correctness).

---

---

### **3. `scripts/_claude_memory_write_gate.py` (H1)**
**CRITICAL: Signature Rule False Positives**
- **Problem**: The signature recipe (from `memory_signature_index.py`) uses **top ~12 content words after stopwords**. Two **different lessons** could collide if they share the same 12 words (e.g., "verify before asserting claims" vs. "asserting claims must be verified").
  **Why it matters**: **Blocks legitimate writes** (false positive). The manifest (item 5) says the 21-name "verify before asserting" family **does NOT cluster by signature**, meaning this **will happen in practice**.
  **Fix**: **Increase the signature to top 20 words** (or use a **fuzzy hash** like `ssdeep`). Alternatively, **only block if the filenames are different AND the content is not an Edit** (but Edits bypass this hook, so this is already handled).
  **Severity**: **CRITICAL** (will block real work).

**HIGH: Class Rule False Positives**
- **Problem**: `"provenance"` as a **bare substring** in the description will match **any lesson mentioning provenance** (e.g., a lesson about "data provenance in the ledger" would be blocked unless it’s the canonical file).
  **Why it matters**: **Overly broad**—will block unrelated lessons.
  **Fix**: **Require word boundaries** (`\bprovenance\b`) and **case-insensitive matching** (to catch "Provenance").
  **Severity**: **HIGH** (false blocks).

**MEDIUM: Index Staleness**
- **Problem**: The index is **built lazily** on first run, but if a file is **deleted outside the hook**, the index retains a stale entry. The code **drops stale entries** when the file no longer exists, but **not when the signature changes**.
  **Fix**: **Recompute the signature** for existing files when the index is loaded (or **ignore the index** and scan the directory on every write).
  **Severity**: **MEDIUM** (stale data risk).

---

---

### **4. `scripts/_claude_compact_reinject.sh` (H2)**
**CRITICAL: Payload Source Check is Wrong**
- **Problem**: The script checks `jq -r '.source // empty'` and exits if `source != "compact"`. However, the **SessionStart matcher is `compact`**, but the **payload’s `source` field may not exist** (or may be `null`). The **fallback logic is inverted**: if `jq` fails (no `source` field), it **exits 0**, meaning it **runs on non-compact events**.
  **Why it matters**: **False injections**—this hook will run on **every SessionStart**, not just compaction.
  **Fix**: **Flip the logic**:
  ```bash
  src=$(printf '%s' "$payload" | jq -r '.source // empty' 2>/dev/null || true)
  if [[ -n "$src" && "$src" != "compact" ]]; then exit 0; fi
  if [[ -z "$src" ]]; then exit 0; fi  # No source field → not compact
  ```
  **Severity**: **CRITICAL** (wrong event filtering).

**HIGH: Handoff Dir Injection Risk**
- **Problem**: If the newest `.md` in the handoff dir is a **70 KB panel dump**, it injects **4 KB of it** into the context. But **4 KB of a panel dump is still noise** (the proposal says "a full live-state dump is worse than nothing").
  **Why it matters**: **Violates the proposal’s core principle** (no live-state dumps).
  **Fix**: **Skip files > 10 KB** in the handoff dir (or **only inject if the file is < 1 KB**).
  **Severity**: **HIGH** (noise injection).

**MEDIUM: `memory_file` Resolution**
- **Problem**: If `SIBYL_MEMORY_DIR` is set but the file doesn’t exist, it **falls back to the slug-based path**, but the **slug logic is duplicated** from Python and may diverge.
  **Fix**: **Reuse the Python `project_state_dirs()`** (or at least **match its logic**).
  **Severity**: **MEDIUM** (inconsistency risk).

---

---

### **5. `scripts/citation_lint.py` (H3)**
**CRITICAL: Message-Level Citation Rule is Too Permissive**
- **Problem**: If **any** code region in the message "looks like tool output," **all assertions in the message are excused**. This means a **single `$ gh pr view`** in a fenced block **excuses every claim** in the message, even if they’re unrelated.
  **Why it matters**: **Vacuous predicate**—the rule becomes meaningless if the user includes **any** tool output in the message.
  **Fix**: **Require that the assertion is near the tool output** (e.g., within 200 chars, like the `UNVERIFIED` rule).
  **Severity**: **CRITICAL** (predicate is effectively disabled).

**HIGH: Vocabulary False Positives**
- **Problem**: The vocab includes:
  - `SIBYL_[A-Z0-9_]+=` → Matches **legitimate env vars** (e.g., `SIBYL_DEBUG=1` in a debug session).
  - `\b\d{1,3}(,\d{3})+\b` → Matches **any large number** (e.g., "There are 1,234 users").
  - `\b[0-9a-f]{7,40}\b` → Matches **any long hex string** (e.g., commit SHAs, but also random IDs).
  **Why it matters**: **Will flag benign prose** (e.g., "The build took 1,234 ms"). The proposal’s success metric is **<20% override rate**—this will **exceed it immediately**.
  **Fix**:
  - **Narrow `SIBYL_` to known prefixes** (e.g., `SIBYL_CRYPTO_`, `SIBYL_STRAT_`).
  - **Exclude numbers in non-assertion contexts** (e.g., require a **claim verb** like "is", "are", "was" nearby).
  - **Exclude hex strings that are clearly not SHAs** (e.g., require length 7-40 **and** no alphanumeric neighbors).
  **Severity**: **HIGH** (false positives will annoy users).

**MEDIUM: Sentence Splitting is Naive**
- **Problem**: Splits on `[.!?]` + whitespace, but **abbreviations** (e.g., "e.g.", "i.e.") will cause **false splits**.
  **Fix**: Use a **proper sentence tokenizer** (e.g., `nltk` or a regex that excludes abbreviations).
  **Severity**: **MEDIUM** (edge case, but will happen).

---

---

### **6. `scripts/_claude_action_predicates.py` (H4)**
**CRITICAL: `panel_record_covers_head` False Negatives**
- **Problem**: The check looks for **"panel"** (case-sensitive) in comments/reviews, but **real panel records** might use **"Panel"** (capitalized) or **"PANEL"**.
  **Why it matters**: **Will miss valid panel records**, causing **false blocks** on merges.
  **Fix**: **Case-insensitive matching** (`lower()` the body).
  **Severity**: **CRITICAL** (blocks legitimate merges).

**HIGH: `gh pr view` Timeout is Too Long**
- **Problem**: `GH_TIMEOUT_S = 20`, but the **hook timeout is 30s**. If `gh` hangs for 20s, the hook **fails open**, but the **user waits 20s** for a no-op.
  **Why it matters**: **Bad UX**—users will perceive slowness.
  **Fix**: **Reduce to 5s** (if `gh` can’t respond in 5s, fail open immediately).
  **Severity**: **HIGH** (performance).

**HIGH: `_pr_number_from` False Negatives**
- **Problem**: If the merge command is `gh pr merge` (no args), `_pr_number_from` returns `None`, and the check **fails open**. But **`gh pr merge` without args merges the current branch’s PR**, which **should still require a panel record**.
  **Why it matters**: **Security hole**—merges can bypass the check.
  **Fix**: If no PR number is found, **use `gh pr view --json number`** to get the current PR.
  **Severity**: **HIGH** (false negatives).

**MEDIUM: `systemctl` Unit Matching is Too Strict**
- **Problem**: `_read_pattern` requires **exact unit stem matching**, but `systemctl status sibyl-strat@foo` won’t match a later `systemctl stop sibyl-strat@bar`.
  **Why it matters**: **False blocks** on templated units.
  **Fix**: **Allow glob matching** (e.g., `sibyl-strat@*`).
  **Severity**: **MEDIUM** (edge case, but will happen).

**LOW: `_SSH_GMK` False Positives**
- **Problem**: Matches `ssh user@gmk-server`, but also `ssh user@gmk` (if `gmk` is a hostname). This could **block legitimate SSH commands**.
  **Fix**: **Require `@gmk` or `@gmk-`** (to avoid hostnames like `gmk`).
  **Severity**: **LOW** (unlikely, but possible).

---

---

### **7. `scripts/citation_lint_vocab.txt`**
**HIGH: Noise Rate is Too High**
- **Problem**: As noted in **H3**, the current vocab will **flag too many benign sentences**. For example:
  - `SIBYL_[A-Z0-9_]+=` → `"SIBYL_DEBUG=1"` (debug env var).
  - `\b\d{1,3}(,\d{3})+\b` → `"1,234 users"`.
  - `\b[0-9a-f]{7,40}\b` → `"a1b2c3d4"` (random ID).
  **Fix**: **Narrow each regex**:
  ```diff
  - SIBYL_[A-Z0-9_]+=
  + SIBYL_(CRYPTO|STRAT|CORE)_[A-Z0-9_]+=
  - \b\d{1,3}(,\d{3})+\b
  + \b\d{1,3}(,\d{3})+\b(?=\s+(rows|count|total)\b)
  - \b[0-9a-f]{7,40}\b
  + \b[0-9a-f]{40}\b  # Only full SHAs
  ```
  **Severity**: **HIGH** (will cause user frustration).

---

---

### **8. `justfile` / CI (G1)**
**LOW: `module-map` Drift Test is Fragile**
- **Problem**: `just pre-push` runs `module-map` (which calls `gen_module_map.py --check`), but if the **generated `MODULE_MAP.md` differs**, it fails. However, **`gen_module_map.py` may have non-deterministic output** (e.g., due to filesystem order).
  **Fix**: **Sort the output** (e.g., by package path) before comparing.
  **Severity**: **LOW** (CI flakiness).

---

---

## **Merge Verdict**
**BLOCKED** until the following **CRITICAL** issues are fixed:
1. **`_claude_compact_reinject.sh`**: Fix the `source` check to **only run on `compact`** (line 12-14).
2. **`citation_lint.py`**: Restrict the **message-level tool output rule** to **per-assertion proximity** (line ~120).
3. **`_claude_action_predicates.py`**: Make `panel_record_covers_head` **case-insensitive** (line ~80).
4. **`_claude_memory_write_gate.py`**: **Increase signature to 20 words** (or use fuzzy hashing) to reduce false positives (line ~50).

**HIGH-severity issues** that should be addressed before merge:
- Narrow the citation vocab (H3).
- Fix `gh pr merge` without args (H4).
- Remove `transcript_path()` fallback (common.py).

**Smallest required change**:
The **single highest-value fix** is **#1 (compact reinject)** because it **prevents false injections on every session start**. The **one-line fix** is in `_claude_compact_reinject.sh`:
```bash
# Change line 14 from:
if [[ -n "$src" && "$src" != "compact" ]]; then exit 0; fi
# To:
if [[ -z "$src" || "$src" != "compact" ]]; then exit 0; fi
```
This ensures the hook **only runs on `compact` events**.

**Final call**: **Do not merge until CRITICAL issues are resolved.** The rest can be addressed in follow-ups.

---


---
*Claude Code reviews natively — reconcile these with your own analysis.*
