---
paths:
  - "tests/**"
  - "**/conftest.py"
  - "pyproject.toml"
  - "uv.lock"
---

# Worktree & venv discipline

One session = one git worktree is the standing operating model (see CLAUDE.md
§Parallel Claude Code Sessions). The pretool git guard + CLAUDE.md cover the
*git* side; the one footgun neither catches is the **venv leak** — so it lives
here, surfaced whenever you touch tests or dependency files.

## The VIRTUAL_ENV leak (silent wrong-tree test runs)

- In a sibling worktree, a leaked `$VIRTUAL_ENV`/`$PATH` makes `uv run pytest`
  import from the **parent** worktree's `src/` — you test the wrong tree and
  don't notice. Always run tests in a worktree as one chain:

  ```bash
  unset VIRTUAL_ENV && uv sync --extra dev && .venv/bin/python -m pytest tests/ -q
  ```

## Committing from a worktree

- After a session resume the pretool guard can read its own cwd as `main` and
  false-block a worktree commit. Commit as a **single compound command** so the
  guard inspects the worktree's branch:

  ```bash
  cd <worktree> && git commit -m "..."
  ```

  Use `git -C <worktree> commit` if you're not already in it. Do **not** reach
  for `SIBYL_ALLOW_MAIN_GIT=1` — that classifier blocks the worktree case and
  it's the wrong escape hatch here.

## Before pushing

- Run `just pre-push` (or `/pre-push`) — the full local CI mirror. CI runs both
  `ruff check` **and** `ruff format --check`; passing only the first is the #1
  recurring CI red.
