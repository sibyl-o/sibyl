# Exhaustive Code Audit Implementation Plan

> **For agentic workers:** REQUIRED: Use superpowers:subagent-driven-development (if subagents available) or superpowers:executing-plans to implement this plan. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Perform a full-codebase audit of every source file in Sibyl, document all findings in `docs/audits/2026-03-15-audit-findings.md`, and fix any issues discovered.

**Architecture:** 12 parallel review agents (each covering a non-overlapping partition of the codebase), each writing findings to a temporary file. A consolidation phase merges all findings into a single persistent document. A fix phase addresses confirmed issues. Finally, tests verify no regressions.

**Tech Stack:** Python 3.13, OCaml (dune), R, Stan, TOML configs, systemd units, shell scripts

**Audit scope:** 864 source files (619 Python src + 89 OCaml lib + 39 R + 5 Stan + 34 TOML + 27 systemd + 9 shell + deploy scripts)

---

## Phase 1: Parallel Audit (12 agents)

The codebase is partitioned into 12 non-overlapping slices, balanced by file count and complexity. Each agent receives a specific file list and produces a structured findings report.

### Agent Partitioning

| Agent | Scope | Files | Type |
|-------|-------|-------|------|
| A1 | `risk/` + `execution/` (first half: trade_executor → smart_order_router) | ~28 | `feature-dev:code-reviewer` |
| A2 | `execution/` (second half: algo_execution → reconciliation + microprice) | ~25 | `feature-dev:code-reviewer` |
| A3 | `exchanges/kalshi/` + `exchanges/polymarket/` + `exchanges/kraken/` | ~15 | `feature-dev:code-reviewer` |
| A4 | `exchanges/alpaca/` + `exchanges/ibkr/` + `markets/` | ~12 | `feature-dev:code-reviewer` |
| A5 | `learning/` (first half: A-L alphabetically) | ~34 | `feature-dev:code-reviewer` |
| A6 | `learning/` (second half: M-Z) | ~34 | `feature-dev:code-reviewer` |
| A7 | `trading/` + `backtesting/` | ~49 | `feature-dev:code-reviewer` |
| A8 | `domains/crypto/` | ~80 | `feature-dev:code-reviewer` |
| A9 | `domains/economics/` + `domains/weather/` + `domains/shared/` | ~82 | `feature-dev:code-reviewer` |
| A10 | `domains/nfl/` + `domains/mlb/` + `domains/nhl/` + `domains/equities/` | ~167 | `feature-dev:code-reviewer` |
| A11 | `monitoring/` + `supervisor/` + `config/` + `serving/` + `cli/` + `agents/` + `ipc/` + `research/` | ~66 | `feature-dev:code-reviewer` |
| A12 | OCaml `ocaml/lib/` (all 89 files) + R scripts + Stan + deploy + configs + shell | ~203 | `feature-dev:code-reviewer` |

### Agent Prompt Template

Each agent receives:
1. The exact list of files to audit (by glob pattern)
2. The list of already-fixed issues (from commits `569dd9d` through `bfeffc5`) so they don't re-report
3. Instructions to produce structured output in this format:

```markdown
## [Agent ID] Findings

### Issue N — [Title]
- **File:** `exact/path:line`
- **Severity:** Critical | High | Medium | Low
- **Category:** Bug | Logic Error | Security | Race Condition | Memory Leak | Data Leak | Performance | Config Error | Numerical
- **Confidence:** 80-100 (only report ≥80)
- **Description:** What's wrong and why it matters
- **Fix:** Concrete code change
```

### Task 1: Dispatch all 12 review agents

- [ ] **Step 1:** Dispatch agents A1-A12 in parallel using `Agent` tool with `subagent_type="feature-dev:code-reviewer"` and `run_in_background=true`
- [ ] **Step 2:** Wait for all 12 agents to complete
- [ ] **Step 3:** Collect results from each agent

---

## Phase 2: Consolidation

### Task 2: Create the audit findings document

- [ ] **Step 1:** Merge all 12 agent reports into `docs/audits/2026-03-15-audit-findings.md`
- [ ] **Step 2:** Deduplicate findings reported by multiple agents
- [ ] **Step 3:** Sort by severity (Critical → High → Medium → Low)
- [ ] **Step 4:** Add metadata header with date, commit hash, file counts
- [ ] **Step 5:** Cross-reference against prior fix commits to confirm nothing was lost
- [ ] **Step 6:** Commit the document

Format for `docs/audits/2026-03-15-audit-findings.md`:

```markdown
# Sibyl Code Audit Findings

**Date:** 2026-03-15
**Commit:** bfeffc5 (post-fix baseline)
**Scope:** 864 source files across Python, OCaml, R, Stan, TOML, systemd, shell
**Agents:** 12 parallel code-reviewer agents
**Prior fixes verified:** Batch 1 (#1-#98), Batch 2 (Groups 1-10), Fresh audit (32 issues)

## Summary
| Severity | Count | Fixed | Remaining |
|----------|-------|-------|-----------|
| Critical | N | N | 0 |
| High | N | N | 0 |
| Medium | N | N | 0 |
| Low | N | N | 0 |

## Prior Fix Verification
[List of all previously-fixed issues with confirmation they are still in place]

## New Findings
[Any new issues discovered]

## Appendix: Agent Reports
[Raw output from each of the 12 agents]
```

---

## Phase 3: Fix (if needed)

### Task 3: Fix any new issues found

- [ ] **Step 1:** For each Critical/High finding, read the file and verify
- [ ] **Step 2:** Apply fixes
- [ ] **Step 3:** Run `dune build && dune test` for OCaml changes
- [ ] **Step 4:** Run `uv run ruff check` on changed Python files
- [ ] **Step 5:** Run `uv run pytest tests/ -q --timeout=60 --ignore=tests/unit/architect/`
- [ ] **Step 6:** Commit fixes

---

## Phase 4: Cleanup & Verify

### Task 4: Final verification and cleanup

- [ ] **Step 1:** Run full test suite — confirm only pre-existing failures
- [ ] **Step 2:** `git worktree prune && rm -rf .worktrees/`
- [ ] **Step 3:** Delete any remote worktree branches
- [ ] **Step 4:** Delete any local worktree branches
- [ ] **Step 5:** Push to main
- [ ] **Step 6:** Final `git status` — clean working tree

---

## Known Pre-Existing Test Failures (not audit issues)

These 7 tests fail on clean HEAD and are NOT audit findings:
1. `tests/unit/domains/nhl/test_xgoals.py` (6 tests) — missing `home_score` column
2. `tests/unit/domains/crypto/test_diffusion_trainer.py::test_config_defaults` (1 test) — config mismatch
