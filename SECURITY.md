# Security Policy

Sibyl is a private, single-operator prediction-market trading system. It holds
live brokerage and market-data credentials and is edited both by the operator
and by an autonomous "dispatch bot" that opens and merges its own pull requests.
This document is the operator's secret-handling contract, not a community
boilerplate file.

## Reporting a vulnerability

Private repo, solo maintainer: use GitHub's **private vulnerability reporting**
(repo → *Security* → *Report a vulnerability*), or contact the operator directly.
Do not open a public issue for anything security-sensitive.

## Secret-handling rules

1. **No real credentials live in the repository — ever.** Live secrets are read
   from the environment only:
   - `/etc/sibyl/env` on the production host (`root:sibyl`, mode `0640`), sourced
     by the systemd units.
   - the operator's age-encrypted shell secrets on the workstation.

   The full credential inventory and rotation cadence live in
   [`docs/SECRETS.md`](docs/SECRETS.md). This file stays deliberately coarse so it
   does not itself become a map of what to steal.

2. **Fixtures and tests use fake placeholders only.** A secret-named field
   (`api_key`, `token`, `password`, `passphrase`, `private_key`, …) in a fixture
   must use a recognizable placeholder — `TESTONLY_…`, `your_…`, `${VAR}`,
   `example-…`. This is enforced by the fixture-lint in
   `tests/unit/security/` and must never be worked around by loosening the lint.

3. **When a credential is ever committed, ROTATE it — do not just delete it.**
   Anything pushed to git (even if force-removed later) must be treated as
   compromised. Rotate the key at the provider first, then scrub history. See the
   2026-07-23 CryptoCompare incident (`#1435`) for the reference response:
   the live key was rotated *before* the fixture was cleaned.

## Defense in depth (the secret gates)

| Layer | Where | Catches |
|---|---|---|
| **gitleaks** | `.pre-commit-config.yaml` (local, opt-in) + CI `secret-scan` job (full history) | known-pattern secrets + a custom `sibyl-cryptocompare-api-key` rule for the opaque #1435 class |
| **fixture-lint** | `tests/unit/security/test_fixture_lint*.py` (runs in the PR test suite) | a real credential hardcoded on a secret-named field in a data fixture |
| **secret-value canary** | `scripts/secret_value_canary.py`, the **Secret Canary** workflow (default-branch push + daily schedule) | any live secret *value* from `/etc/sibyl/env` appearing verbatim in the tree — provider-agnostic, no pattern needed |
| **push protection** | GitHub native (enable in repo settings) | recognized secrets blocked server-side at `git push`, for every pusher including the bot |

The canary is a **post-merge / scheduled DETECTION tripwire, not a pre-merge
gate** — by the time it reds `main`, the value is already in git history, so the
response is *rotate the key*. It runs **only against the trusted default branch**
(never a pull-request head, whose untrusted code must never see live values), and
reads `/etc/sibyl/env` by **parsing it in Python**, so live values touch only that
one process. Known residuals (accepted; gitleaks + rotation are the backstop): it
scans HEAD not history; a value split across lines or stored encoded/base64 is not
matched; and — because the canary's own code is repo content — a *merged* PR could
alter it. The preventive control for that last one is account-side: scope the
dispatch bot to a non-admin GitHub App and require review (CODEOWNERS) on
`scripts/secret_value_canary.py`, `src/sibyl/security/**`, and the workflows.

## Automation / bot credentials

The dispatch bot must authenticate with a **scoped credential** (a GitHub App
installation, or a fine-grained PAT limited to this repository) that is **not an
admin** and is **not on any branch-protection bypass list** — so it cannot merge
past the required status checks. Broad, long-lived classic PATs are prohibited.

## Recommended repository settings

- Enable **Dependabot security updates**, **secret scanning push protection**,
  and organization **two-factor-authentication enforcement** (enforce 2FA only
  *after* the bot is on a GitHub App, which is exempt — enforcing it against a
  machine-user token would break the pipeline).
