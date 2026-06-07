# Sentry Instrumentation for Sibyl — Design Spec

**Date:** 2026-06-07
**Status:** Approved (design), pending implementation
**Author:** session (parallel-cuddling-dragonfly)

## Context

Sibyl currently sends nothing to Sentry. Observability today is `structlog` +
`AlertManager` + webhooks + the ops dashboard (port 8271) + per-daemon
`journalctl`. The operator created a Sentry project (Python platform, free
Developer tier) and wants centralized exception aggregation across the ~396
systemd units / ~30 long-running daemons — strictly better than grepping
`journalctl` across units.

The Sentry **MCP server** (already connected) only *reads* events; it has nothing
to show until the app *sends* events. This change adds the sending side.

### Decisions (confirmed with operator)

1. **Data privacy:** `send_default_pii=False` **plus a custom `before_send`
   scrubber**. Sibyl is dense with secrets that can surface in stack-frame local
   variables; Sentry's built-in scrubbing won't catch Sibyl-specific names.
2. **Capture scope:** errors **+ light performance tracing**
   (`traces_sample_rate` default `0.1`, env-configurable).

## Architecture

### New module: `src/sibyl/observability.py`

Single purpose: Sentry initialization + event scrubbing. Kept separate from
`log_config.py` so the security-critical scrubber is a pure, isolated,
unit-testable function.

**`init_sentry() -> bool`** — idempotent, DSN-gated, fail-soft:

- Reads `SENTRY_DSN` from env. **Unset/empty → immediate no-op return** (dev, CI,
  and tests stay Sentry-free unless explicitly opted in). The DSN lives in `.env`
  / `/etc/sibyl/env`, never in source.
- **Lazy-imports `sentry_sdk`** inside the function. If the package is absent, log
  a warning and return `False` — a missing observability dependency must never
  crash a trading daemon.
- Module-level `_INITIALIZED` guard: repeated `configure_logging()` calls (or
  multiple entrypoints in one process) do not re-init.
- Config from env with defaults:
  - `SENTRY_ENVIRONMENT` — default derived from `SIBYL_ENV` env or hostname
    (distinguishes `mac-dev` vs `gmk-prod`).
  - `SENTRY_TRACES_SAMPLE_RATE` — default `0.1`.
  - `SENTRY_RELEASE` — default git short SHA if resolvable, else package version.
- `send_default_pii=False`.
- `before_send` and `before_send_transaction` = `_scrub_event`.
- Integrations: default (unhandled exceptions) + `LoggingIntegration(
  level=INFO, event_level=ERROR)` so existing `ERROR` logs across ~145 loggers
  become Sentry events + breadcrumbs; `FastApiIntegration` (auto-activates for the
  dashboard); `AsyncioIntegration` for the async loops.

**`_scrub_event(event, hint) -> event`** — pure function:

- Recursively walks `event` (`extra`, `contexts`, `request`, and exception
  stack-frame `vars`) and redacts any key matching:
  - **Deny-list (exact, case-insensitive):** `KALSHI_PRIVATE_KEY`,
    `KALSHI_KEY_ID`, `PUBLIC_API_SECRET`, `PUBLIC_ACCOUNT_ID`, `OPENAI_API_KEY`,
    `GEMINI_API_KEY`, `FIRECRAWL_API_KEY`, `GREPTILE_API_KEY`, `ANTHROPIC_API_KEY`,
    `POLYMARKET_API_KEY`, `POLYMARKET_API_SECRET`, `POLYMARKET_PASSPHRASE`,
    `KRAKEN_API_KEY`, `KRAKEN_API_SECRET`, `DB_PASSWORD`, `DATABASE_URI`,
    `DATABASE_URL`.
  - **Generic substrings:** `secret`, `token`, `password`, `passwd`, `api_key`,
    `apikey`, `private_key`, `dsn`.
- Replacement value: `"[redacted]"`. Leaves benign keys untouched.

### Wiring: single call site

`init_sentry()` is called at the **end of `configure_logging()`** in
`src/sibyl/log_config.py`. Every daemon already calls `configure_logging()` at
entry (CLI `trading.py`, `training.py`; the dashboard runs in the `trading.py`
process). One idempotent, gated call lights up all of them — no per-entrypoint
edits.

### Dependency

Add `sentry-sdk[fastapi]>=2.20` as a new `observability` optional extra **and**
into the `prod` extra (so gmk installs it). `uv lock` after. The lazy import keeps
it truly optional everywhere else.

### Config files

`.env.example` gains a commented observability block:

```
# --- Observability (Sentry) — optional; unset = disabled ---
# SENTRY_DSN=
# SENTRY_ENVIRONMENT=mac-dev        # defaults to SIBYL_ENV or hostname
# SENTRY_TRACES_SAMPLE_RATE=0.1     # 0 disables performance tracing
# SENTRY_RELEASE=                   # defaults to git short SHA
```

The real DSN goes in the gitignored `.env` (mac) and `/etc/sibyl/env` (gmk).

## Testing

`tests/unit/test_observability.py`:

1. `init_sentry()` no-ops and returns `False` when `SENTRY_DSN` is unset.
2. `_scrub_event` redacts each deny-listed key + a generic-substring key in both
   `extra` and an exception frame's `vars`, while leaving benign fields intact.
3. Idempotency: a second `init_sentry()` call (DSN set, `sentry_sdk` monkeypatched)
   does not call `sentry_sdk.init` twice.

## Verification

- `just pre-push` (ruff + mypy + pytest on the branch diff).
- Optional live smoke: set `SENTRY_DSN`, raise a throwaway exception in a daemon,
  confirm it lands in the Sentry project **with secrets redacted**.

## Non-goals (YAGNI)

- No Seer (paid; Sibyl already has `kill_switch_investigator` AI investigation).
- No custom dashboards / alert rules wiring.
- No manual `capture_message` sprinkling.
- No bespoke per-CLI-command tracing beyond the global sample rate.

## Rollout

1. Land code + tests (PII off, scrubber on, tracing 0.1) — no DSN in repo.
2. Mac: add `SENTRY_DSN` to `.env`, smoke locally.
3. gmk: add `SENTRY_DSN` to `/etc/sibyl/env`, restart daemons (stale-daemon
   gotcha — daemons import once at startup).
