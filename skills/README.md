# OpenClaw operator skills

Telegram-facing operator commands for the Sibyl OpenClaw bot (`@sibyl_gmk_bot`).
OpenClaw **auto-discovers** every `skills/<name>/SKILL.md` under its workspace
(`/home/sibyl/sibyl`, `nativeSkills: "auto"` in `~/.openclaw/openclaw.json`) — so
**adding a skill needs no config change**, just a new directory here. A `/<name>`
typed in Telegram runs the matching skill.

These are NOT Claude Code slash-commands (those live in `.claude/commands/`) and
NOT the playbook SKILL.md exports (`playbook_store` → agentskills.io). This dir
is exclusively the OpenClaw operator-digest family.

## Conventions

- **Read-only.** Every skill calls `mcp__sibyl__*` *read* tools only. Write
  actions (halt / promote / deprecate / clear-killswitch / approve) go through
  the ChatOps approval flow, never an ad-hoc skill.
- **Telegram-friendly output.** No markdown bold/italic, no code fences. Short
  lines (≤ ~80 chars), one emoji-led line per fact. Optimize for a phone glance.
- **Verbatim, never hallucinate.** Pull every number straight from the tool
  response; if a field is missing, say `n/a`/`unavailable` — don't invent one.
  Prices are in cents.
- **Fail-soft.** If a domain/section has no data, skip it or print the green
  "nothing to report" line rather than erroring.
- **`allowed-tools`** in the frontmatter must list exactly the `mcp__sibyl__*`
  tools the skill uses (the MCP server is `src/sibyl/mcp/server.py`). A tool not
  listed there can't be called — and a listed tool that no longer exists in the
  server silently breaks the skill, so keep them in sync.

## Current skills

| Skill | Purpose | Tools |
|-------|---------|-------|
| `whatsup` | Full 5-line ops digest (NAV, gates, lessons, actions, freshness) | status, risk_gates, recent_lessons, chatops_actions, data_freshness |
| `pnl` | Quick 3-line P&L snapshot | status |
| `perf` | Per-domain model/strategy performance (IC, P&L%, kill-switch) | equities_performance, crypto_performance |
| `recs` | Pending trade recommendations + recent fills | recommendations, recent_trades |
| `models` | Registry: production vs canary/shadow per domain + headline metric | models |
| `research` | Research registry coverage (implemented/proposed by category) | research_queue |
| `greeks` | Options-book net greeks + assignment/roll flags | portfolio_greeks |
| `freshness` | Data-pipeline staleness | data_freshness, ipc |
| `halts` | Active halts + recovery checklist | risk_gates, get |
| `lessons-today` | 24h lesson digest grouped by kind | recent_lessons, lessons_search |

## Adding a skill

1. `mkdir skills/<name>` and write `SKILL.md` with frontmatter `name` /
   `description` / `allowed-tools` (see any existing skill).
2. Reference only tools that exist in `src/sibyl/mcp/server.py`.
3. Keep the output Telegram-shaped per the conventions above.
4. Deploy OpenClaw (it re-discovers on restart) — no registration needed.
