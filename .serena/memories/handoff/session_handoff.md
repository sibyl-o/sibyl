# Session handoff — 2026-07-23 (mac): expert-panel MCP streaming fix + CryptoCompare quota guard + dispatch-bot secret leak

All paper/tooling; no live-capital change. Four PRs merged + deployed to gmk; full detail in
`docs/SESSION_LOG.md` (## Session 2026-07-23) and auto-memory `MEMORY.md`.

## Shipped this session (merged + gmk-deployed + verified)
- **#1438 expert-panel MCP streaming** — root-caused two operator symptoms: *Mistral 401* was
  a workspace-plan gate (not the key — activate org billing → same key 200s), *Kimi drops* were
  idle-wire timeouts on long thinking. Fix: SSE streaming for the 5 `/chat/completions` legs
  (`tools/mcp-expert-panel/server.py`), repaired the #1431 reasoning-gate regression
  (`_grok_extra`/`_mistral_extra` + `test_default_models_pass_reasoning_gates` tripwire), honest
  error rendering, 47 tests, 2 adversarial panel passes.
- **#1435 defang** — the dispatch bot (task 96) had committed the LIVE `CRYPTOCOMPARE_API_KEY`
  verbatim into a test fixture; CI secret-scan caught it. Branch rewritten to a synthetic token,
  key rotated end-to-end (gmk env + `sibyl-paper-crypto` restart). See
  `mem:project_dispatch_secret_leak_2026-07-23`.
- **#1442 CryptoCompare quota guard** — rate-limit tripwire (Type=99 HTTP-200 body) + per-asset
  news TTL cache (96/day vs 100 cap) in `domains/crypto/data/news_sentiment.py`; gmk-verified by
  the TTL-expiry signature. See `mem:project_crypto_news_quota_tripwire_2026-07-23`.
- **#1440 workflow-lint un-red** — restart-policy exemption on `sibyl-crypto-rv-soak.service`.

## Net state
- Panel 6/7 live (OpenAI quota-dead); all legs on frontier models at ceiling effort
  (`check_frontier_models.py`); Mistral restored + reviewing again.

## OPEN follow-ups (scoped, not started)
- **Dispatch secret-gate** — one shared-hook edit in `scripts/_session-prepush-gate.sh` covers
  the bot too (it installs the same hook via `new-claude-session.sh`); verify gitleaks on gmk +
  make fail-closed there. Scope in `mem:project_dispatch_secret_leak_2026-07-23`.
- **Dependabot relock** — 13 Pillow→12.3.0 + 1 setuptools→83.0.0, transitive/lock-only, one
  operator-branch `uv lock --upgrade-package` fixes all 14; NEVER push to dependabot branches.
  Scope in `mem:backlog_dependabot_pillow_setuptools_2026-07-23`.
- **External (operator):** CryptoCompare account over 100/day quota → contact-us upgrade pending
  (exclude limited-window rows from any LLM-feature training join); OpenAI billing.

## Soaking (unchanged this session)
- Crypto v18 RV overlay soak (≥14d, `sibyl-crypto-rv-soak.service`); ADR-025 mlb/nhl look-1;
  Aug-19 pre-registration frozen. See `mem:project_crypto_v18_decision_2026-07-21` and the
  2026-07-22/23 SESSION_LOG entry.
