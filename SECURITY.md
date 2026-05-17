# Security Policy

Sibyl is a prediction-market trading system that handles real-money credentials
(Kalshi RSA-PSS key, IBKR session, Public.com bearer token, Kraken HMAC,
Polymarket HMAC, Alpaca API key) and real-money positions. Security issues
that risk credential disclosure, unauthorized order placement, or kill-switch
bypass are treated as P0.

The repository is currently private. This policy still matters: it documents
the surface, the response posture, and what to do if a future collaborator,
auditor, or red-teamer finds something.

## Reporting a Vulnerability

**Preferred channel: GitHub private security advisory.**
Open one at <https://github.com/raold/sibyl/security/advisories/new>. The repo
maintainer (`@raold`) is notified directly; the advisory is encrypted-in-transit
and not visible to anyone else until it's published.

**Email fallback:** `doldham@gmail.com`. For sensitive details, encrypt with the
maintainer's GPG key — fingerprint `DD2B675E62132F23`, available on
[keys.openpgp.org](https://keys.openpgp.org/search?q=DD2B675E62132F23).

**Do not** open a public issue, submit a PR with the exploit, or post details
in any chat. If you accidentally do, email immediately so the repo can be
rewritten before the leak is indexed.

When reporting, please include:

1. **Affected component** (path, function, endpoint, exchange client, etc.)
2. **Impact** — what an attacker gains: credentials, fund movement, model
   poisoning, kill-switch evasion, position disclosure, dashboard takeover, etc.
3. **Reproduction** — minimal steps or proof of concept. Trace IDs, log snippets,
   and commit hashes help.
4. **Suggested mitigation** if you have one (optional).

## Response Expectations

This is a single-maintainer project. The honest timeline:

| Stage | Target |
|---|---|
| Acknowledgement | **within 72 hours** of report |
| Initial assessment + severity | **within 7 days** |
| Fix or written status update | **every 14 days** until resolved |
| Public disclosure (if/when repo goes public) | coordinated; default 90 days post-fix |

If you don't hear back in 72 hours, please re-send — assume the first message
was lost rather than ignored.

## Scope

In-scope targets:

- All code in this repository (`src/sibyl/`, `ocaml/`, `scripts/`, `deploy/`).
- The deployed ops dashboard at <https://sibyl.oldham.io> (Cloudflare Tunnel
  to gmk:8271).
- The GitHub Actions self-hosted runner pool on gmk (`gh-runner-{1..8}`).
- Stored credentials, signing keys, and IPC bridges (`/tmp/sibyl-dx/`,
  `sibyl_events`, `chat_actions`).

Highest-priority areas (please look here first):

- **Authentication & secrets**: `KalshiAuth`, `KrakenAuth`, `PublicAuth`,
  `POLYMARKET_API_*` handling, `/etc/sibyl/env` permissions, RBAC on the
  dashboard, the two-layer Bearer + X-API-Key check.
- **Order pathways**: `LiveTrader`, `TradeExecutor`, the BUY-only conversion
  on IBKR ForecastEx, the Festina executor, OCaml `arb_executor`.
- **Kill-switch & halt state**: `KillSwitch`, `HaltContext`, `clear_shutdown_halt.sh`,
  the `--no-trade` and `SIBYL_SESSION_GUARD_DISABLE` flags. Bypassing any of
  these without operator approval is a P0.
- **IPC bridges**: anything in `/tmp/sibyl-dx/`, `sibyl_events` LISTEN/NOTIFY,
  `chat_actions`. File-based IPC is permissive by design — please look for
  privilege escalation paths.
- **LLM input handling**: prompt injection in Claude/Gemini/OpenAI calls that
  could exfiltrate secrets or influence trading decisions.
- **Supply chain**: `pyproject.toml`, `uv.lock`, `deploy.conf`, `.github/workflows/`
  action pinning.

Out of scope:

- **Third-party services we depend on** — vulnerabilities in Kalshi, IBKR,
  Public.com, Polymarket, Kraken, Alpaca, Polygon, FMP, UW, Anthropic,
  OpenAI, Cloudflare, GitHub themselves. Report those to the vendor; if it
  affects our usage pattern, *also* let us know so we can mitigate.
- **Social engineering** of the maintainer or any contributor.
- **Denial of service** via traffic floods or resource exhaustion against
  the public dashboard. The dashboard is a single-tenant tool; rate limits
  are intentionally loose.
- **Automated scanner output** without manual triage (please confirm the
  finding is real before reporting).
- **Physical access** to the gmk box or the maintainer's Yubikey.
- **Best-practice nits** without a concrete attack path (e.g. "you should
  use library X instead of Y"). Open a regular issue or PR for those.

## Supported Versions

Sibyl deploys continuously from `main` to gmk via the `post-receive` hook in
`/opt/sibyl/repo.git` (with a CI-green gate, smoke-test fence, and atomic
symlink swap — see `deploy/post-receive`). Only `main` is supported.

| Branch | Supported |
| --- | --- |
| `main` | ✅ (running on gmk; receives fixes) |
| `claude/*` (feature branches) | ❌ (in-flight; not deployed) |
| Any tagged release | ❌ (no formal releases yet; see ADRs for milestones) |

If you found a vulnerability in a commit older than `main@HEAD`, please test
against `main` first — the fix may already be in-flight or shipped.

## Disclosure Policy

Coordinated disclosure. Default flow:

1. You report (advisory or email).
2. We acknowledge and triage.
3. We work on a fix; you may be asked to verify the patch.
4. We deploy the fix to gmk.
5. *If* the repo becomes public, we publish an advisory crediting you (unless
   you ask to remain anonymous) once the fix is on `main` and deployed.
6. While the repo is private, "disclosure" is internal-only: a postmortem
   under `docs/postmortems/` and a memory entry under
   `~/.claude/projects/-Users-dro-rice-sibyl/memory/`.

We do not currently run a bug bounty. If a report leads to a security-positive
change, we'll add the reporter (with permission) to the acknowledgments section
below.

## Related Hardening

For context on the security posture this policy backstops:

- **Postmortems**: `docs/postmortems/2026-05-13-multi-domain-outage.md`.
- **Parallel-session safety**: `docs/parallel-sessions.md` documents the
  2026-05-14 cross-session commit-clobber incident and the worktree-based
  fix.
- **Audit findings (Apr 2026)**: `data/audit_findings_*.md` — 410 bugs
  triaged and fixed across 46 commits.
- **Dashboard XSS sweep**: in progress (P0-C in `TODOS.md`).
- **Secret-scanning**: `gitleaks` runs as a `pre-commit` hook (GHAS push
  protection is not enabled — Free tier; see
  `feedback_github_security_tier_gating.md`).
- **Auth tier on the dashboard**: Bearer token + X-API-Key (RBAC fail-closed);
  config at `/etc/sibyl/env`, mode `0640` (see PR #69).
- **Kill-switch persistence**: vol-scaled trigger + velocity gate + audit
  log to `sibyl_events` (R-P0-1, PR #71).

## Acknowledgments

_None yet._

When the first valid report lands, this section gets populated as:

> - `@username` — <description of finding>, <date>
