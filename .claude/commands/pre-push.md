Run the local CI mirror before pushing, with optional auto-fix and fail-fast ordering.

Usage: /pre-push [--fix] [--fast]

This is the richer front door to `just pre-push` (the enforced fast-ruff git hook
stays as the backstop — this is not a duplicate gate). Mandated before every push.

## Steps

1. **If `--fix`**: auto-apply the cheap fixes FIRST (this kills the #1 recurring
   CI red — `ruff format --check` failing):
   ```bash
   uv run ruff format src/ tests/
   uv run ruff check --fix src/ tests/
   ```
   Report what was auto-fixed vs what needs manual attention.

2. **Run the full gate** (fail-fast: ruff is seconds, mypy/pytest are minutes):
   ```bash
   just pre-push
   ```
   `just pre-push` already chains: `ruff check` + `ruff format --check` →
   mypy on the branch diff → pytest on the branch diff → config validate →
   OpenAPI/guard drift. (`--fast` = stop reporting at the first ruff failure and
   skip straight to the fix suggestion, so you don't wait on mypy/pytest.)

3. **Interpret the result**: on failure, summarize WHICH layer failed (lint /
   format / mypy / pytest / config / drift) and the minimal fix. On success,
   confirm "green — safe to push" and remind: commit from the worktree as
   `cd <worktree> && git commit` so the pretool guard inspects the right branch.

## Notes

- Do NOT push automatically — `/pre-push` only validates. The user pushes.
- If pytest fails on a flake (R-worker startup / torch load > 30s, runner
  saturation), re-run that module serially before assuming a real failure.
- `just pre-push` lives at justfile:89; the gate script is
  `scripts/_session-prepush-gate.sh`.
