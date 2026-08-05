# Expert-panel OpenAI leg → Codex CLI (subscription) — Design

**Date:** 2026-08-04
**Status:** Approved (operator, 2026-08-04)
**Scope:** `tools/mcp-expert-panel/server.py`, `tools/mcp-expert-panel/test_server.py`,
`tools/mcp-expert-panel/check_frontier_models.py`, repo-root `.env` (untracked, operator file)

## Problem

The panel's OpenAI leg (`ask_openai`, and the `openai` leg of `panel_consult`/`panel_review`)
bills the OpenAI API per token at `gpt-5.5-pro` × `reasoning.effort=xhigh` × 64K-token caps.
Panel-reviewing every PR (standing rule) burns through API credits in days. The operator
already pays for a ChatGPT subscription that includes Codex CLI usage (`codex` 0.146.0,
logged in via ChatGPT, default model `gpt-5.6-sol`, `model_reasoning_effort = "max"` in
`~/.codex/config.toml`). Quota note: the API leg has been quota-exhausted since 2026-07-29,
so today the leg is effectively dead weight.

**Goal:** the OpenAI panel leg runs on the Codex CLI subscription — zero API-credit spend,
with no code path left that *could* bill the API by accident.

## Decision summary

| Decision | Choice |
|---|---|
| Leg semantics | **Pure model call** — codex sees only the inline prompt payload, exactly like the other 6 legs. No repo access. |
| Tool/provider names | Unchanged: `ask_openai`, provider `openai`, `openai_model` args. Callers and docs keep working. |
| Default model | `OPENAI_DEFAULT = OPENAI_CODE_DEFAULT = "gpt-5.6-sol"` |
| API fallback | **None.** Codex missing/broken → loud `[ERROR]` string. Never a silent fall-through to paid API. |
| `OPENAI_API_KEY` | Removed from the server's `.env`-bridge allowlist (`_KEY_NAMES`) and the provider registry. Commented out of repo-root `.env`. OpenAI API probe dropped from `check_frontier_models.py`. |
| Cost label | `panel_status()` reports the leg as `"cost": "subscription"` with auth `codex CLI (ChatGPT login)`; server `instructions` string updated (6 paid legs + 1 subscription leg). |

## Invocation

`_openai_respond` becomes an async subprocess wrapper (never raises; returns text or
`[ERROR] ...` string, same contract as every leg):

```
codex exec \
  -m <model>                      # default gpt-5.6-sol
  -s read-only                    # sandbox: no writes, no network side effects
  --ephemeral                     # no session files persisted
  --skip-git-repo-check \
  -C <fresh empty temp dir>       # nothing to read even in read-only mode
  -c model_reasoning_effort=<mapped> \
  --color never \
  -o <temp last-message file> \
  -                               # prompt read from stdin
```

- **Prompt assembly:** codex has no separate system-prompt channel. The leg prepends the
  `system` string to the prompt as a preamble block (same text the API leg passed as
  `instructions`), e.g. `<system>\n{system}\n</system>\n\n{prompt}` — exact format is an
  implementation detail; tests pin it.
- **Stdin, not argv:** review payloads can exceed ARG_MAX; stdin is unbounded.
- **Output:** read the `-o` last-message file after exit. Non-zero exit, missing/empty
  file → `[ERROR] OpenAI (<model>) ...` including an exit-code + stderr tail (bounded,
  e.g. last 300 chars) so auth failures ("not logged in") surface verbatim.
- **Timeout:** `asyncio.wait_for` at the existing `STREAM_TOTAL_TIMEOUT` (1800 s).
  On timeout: kill the process (process-group kill), return `[ERROR] ... timed out after 1800s`.
- **Temp hygiene:** scratch cwd + last-message file created per call (`tempfile`), removed
  in a `finally`.

## Effort mapping

Panel semantic effort → `-c model_reasoning_effort=...`:

| panel | codex |
|---|---|
| `max` | `max` |
| `xhigh` | `xhigh` |
| `high` | `high` |
| `medium` | `medium` |
| `low` / `minimal` / `off` / unknown | `medium` (sol-tier models reject low efforts — mirrors the existing `_openai_effort` pro-model clamp) |

Default remains `max` (panel default). A pure helper `_codex_effort(effort) -> str` is
unit-tested.

## Availability & registry

- `_PROVIDERS["openai"]` env-var slot becomes `None`; `_available_models()` treats a
  `None` env slot as "available iff `shutil.which('codex')`".
- `panel_status()` for `openai`: `{"cost": "subscription", "default_model": "gpt-5.6-sol",
  "auth": "codex CLI (ChatGPT login)", "binary": <path or MISSING>}`. No key fingerprint.
- `_KEY_NAMES` loses `"OPENAI_API_KEY"` — the server never lifts the key from `.env`
  into its environment. Combined with the registry change, **no line of server.py
  references OPENAI_API_KEY**.

## Key-neutralization (outside server.py)

- Repo-root `.env`: comment out the `OPENAI_API_KEY=` line. Verified 2026-08-04: the only
  local consumers were the panel server (this change), `check_frontier_models.py` (probe
  dropped in this PR), and a redaction *list* in `src/sibyl/observability.py` (not a
  consumer; unchanged).
- `check_frontier_models.py`: remove the OpenAI API probe (the leg's freshness is now
  governed by `~/.codex/config.toml`, not an API listing).

## Error handling

Unchanged panel philosophy — a leg failing must not fail the panel, and errors are
returned as strings:

| Failure | Rendering |
|---|---|
| `codex` not on PATH | leg absent from `_available_models()`; direct `ask_openai` call → `[ERROR] codex CLI not found on PATH` |
| Not logged in / auth expired | non-zero exit → `[ERROR] OpenAI (gpt-5.6-sol) codex exit N: <stderr tail>` |
| Timeout | `[ERROR] OpenAI (gpt-5.6-sol) codex timed out after 1800s` |
| Empty last-message file on exit 0 | `[ERROR] OpenAI (gpt-5.6-sol) empty response (exit 0)` |

## Testing

- **Unit (no subprocess):** `_codex_effort` mapping table; command construction (flags,
  model, effort, stdin sentinel `-`); system+prompt assembly; error rendering (exit code +
  stderr tail bounding); empty-file case.
- **Mocked subprocess:** `_openai_respond` success path (writes last-message file, returns
  its content), failure path (exit 1 + stderr), timeout path (slow proc → killed →
  `[ERROR] ... timed out`).
- **Existing tests:** OpenAI-leg tests that assume HTTP get updated/replaced; the other 6
  legs' tests untouched.
- **Live smoke (post-merge, subscription — free):** `/mcp` reconnect, then
  `ask_openai("ping")` and a `panel_status()` check.

## Rollout

1. PR from `claude/panel-codex-2026-08-04` (this worktree). Panel-review per standing rule
   — the running server still carries the old code until reconnect, so the review itself
   uses the remaining 6 legs if OpenAI API quota is still exhausted.
2. Merge → primary checkout `git pull` (`.mcp.json` runs the server from the primary
   checkout via `uv run --directory .../tools/mcp-expert-panel`).
3. Comment out `OPENAI_API_KEY` in `.env` (operator file, not in the PR).
4. `/mcp` reconnect → live smoke.

## Out of scope

- Renaming the leg/tool (`ask_openai` stays).
- Any change to the other six legs.
- gmk deployment (the panel server is a Mac-side dev tool; nothing on gmk runs it).
- Removing `OPENAI_API_KEY` from `observability.py`'s redaction list (harmless, still
  correct to redact if the var ever appears).
