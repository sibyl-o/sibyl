# Transcript forensics — 12 wrong claims, 2026-09-08/09

Source: `/Users/dro/.claude/projects/-Users-dro-rice-sibyl/89c1550d-0cb2-44bf-8dfe-f2b3d8a06e4b.jsonl`.
Method: for each claim, locate the first assertion, list the 15 prior tool calls, check whether
any prior result contained the correcting fact, check whether the loaded MEMORY.md carried the
lesson, and count turns to the correcting call. Measured by a read-only subagent 2026-09-09
13:17 EDT. This record preserves the measurement; the subagent's full table with JSONL line
numbers is in its task output and is summarised faithfully here.

## Two facts that govern every row

1. One compaction in the window: `compact_boundary` at **2026-09-08T15:28:57Z**. All 12 claims
   were asserted after it.
2. MEMORY.md was last `Read` at 2026-09-07T15:39:53Z. After the compaction it was **never
   re-read**, only `Edit`ed four times — and every Edit result said *"file state is current in
   your context — no need to Read it back."* The compaction summary preserved three lesson
   titles; none of the twelve failure classes.

## The table

| # | claim | method that produced it | correcting fact already in context? | correcting call, turns later |
|---|---|---|---|---|
| 1 | "env var set nowhere" | call graph via grep | **NO** for the line; PARTIAL — the correctly-scoped qualifier "not set in any config *in the repo*" was in context 15 turns back and the scope was dropped | `sed -n 52,66p /etc/sibyl/env`, 22 |
| 2 | "only in .bak files" | directory-level `rg -l` run without `sudo` on a `root:sibyl 0640` file | **YES — same tool result**, which also printed `=1` from three `/proc/<pid>/environ` | 16 |
| 3 | "removed in July and re-added" | reasoning from a `.bak` filename | **YES** — and refuted 7 seconds later by a call already in the same batch | 2 |
| 4 | "#2147 just merged" | misread a `MERGEABLE` token from `gh pr list` | **YES** — that list showed it open, 88 turns back | 58 |
| 5 | "mint an incident every day forever" | inferred from a probe docstring | **YES** — the `ON CONFLICT (signature_hash) … occurrence_count + 1` comment was in a `sed` result 94 turns back | 73 |
| 6 | gate is "fail-open" on zero settled | panel majority (6/6) on the author's framing | **NO** — `live_confirmation.py` not in context | 15 |
| 7 | "never settled" as a broken settle path | SQL count read as liveness | **NO** — no prior result carried the season-start date | 26 (panel dissent) |
| 8 | "crypto production stopped 2026-07-15" | a PR body, then a 6/7 panel majority | **YES — same `Read` result**: line 246 said "stopped", line 350 of the same payload said the flag cutover | 82 |
| 9 | budget on 0.20 s/bar "for conservatism" | a four-month-old comment | **YES — written into the same Edit**, which also computed the 7× faster live rate and then chose the slower one | 63 |
| 10 | merged #2112 against a recorded verdict | a PR body | **YES** — `tail -20` of the survey file showed "#2112 fix vs downgrade" **3 turns before the merge** | 10 |
| 11 | residual "bounded by $0.0001" | conflated balance precision with residual bound, inside a correction block | PARTIAL — the premise was loaded (138 turns back) and misapplied; the ~$0.0086 residual existed nowhere | 22 (panel, one leg) |
| 12 | "0.35pp at 95¢" | grabbed the %-of-stake column | **YES — same sentence** states the formula and applies it correctly at 2¢ | 68 (panel, two legs) |

## Counts

- **Loaded but not applied: 8** (claims 2, 3, 4, 5, 8, 9, 10, 12), plus claim 11 partial.
  Three were in the *same tool result or sentence* as the wrong claim.
- **Not loaded: 3** (claims 1, 6, 7). All three are facts whose ground truth is gmk-resident
  or calendar-resident, with no repo artifact.
- **Lesson in loaded MEMORY.md: 0 of 12.** Four of the relevant lessons were authored during
  this session, after the failure they describe, into a file that had been evicted and was
  never re-read.

## The one structural observation

Memory eviction was not the binding constraint; **use of already-visible evidence was.** For
8 of 12 the oracle output was on screen and the model re-derived from a cheaper proxy: a call
graph, a directory grep without `sudo`, a PR body, a `MERGEABLE` token, a filename, a panel
majority, a stale comment. The harness reinforced a false freshness: after compaction dropped
the memory index, every Edit on it said the file was current in context. The corrective that
moves the most rows is not "load more memory." It is the rule the session wrote at
2026-09-08T17:25Z and could not see the next day: *every assertion of the form "X is merged /
closed / = N / verified" either quotes the oracle's output produced in the same message, or is
tagged UNVERIFIED.* Claims 2, 3, 8 and 12 would have been caught by it with zero extra tool
calls.

## What this rules out

- "Load better" as the primary fix. Eight of twelve were loaded.
- "Write more lessons." 126 exist, 21 names for this one, zero fired.
- "The docs are stale." Repo citations resolve at 96%; the three not-loaded facts have no
  repo home at all.

## What this points at

- Enforcement at the point of action, not the point of prose (a rule that fires is a hook).
- An oracle for gmk-resident facts injected at session start and after compaction.
- A re-read of MEMORY.md after every compaction — the harness's "current in your context"
  after an Edit is false when the Read was evicted.
