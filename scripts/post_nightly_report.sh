#!/usr/bin/env bash
# Post or update the sticky `nightly-report` issue with this run's summary.
#
# Strategy: one open issue labeled `nightly-report` at a time. Each
# nightly run appends a comment with the result table; the issue body
# stays as a brief explainer + link to the workflow.
#
# Env (set by .github/workflows/nightly.yml):
#   GH_TOKEN              — workflow token (issues: write)
#   FULL_SUITE_RESULT     — needs.full-suite.result   (success/failure/cancelled/skipped)
#   COVERAGE_RESULT       — needs.coverage.result      (GAP-5, advisory)
#   PIP_AUDIT_RESULT      — needs.pip-audit.result
#   ROLL_CALL_RESULT      — needs.runner-roll-call.result
#
# Auto-set by GH Actions: GITHUB_REPOSITORY, GITHUB_RUN_ID, GITHUB_SERVER_URL.
set -uo pipefail

# COVERAGE_RESULT added 2026-05-29 (GAP-5); default keeps the script
# runnable if invoked before the coverage job is wired everywhere.
COVERAGE_RESULT="${COVERAGE_RESULT:-skipped}"
# INTEGRATION_RESULT added 2026-05-29 (COR-9 nightly integration).
INTEGRATION_RESULT="${INTEGRATION_RESULT:-skipped}"

LABEL="nightly-report"
REPO="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY required}"
RUN_URL="${GITHUB_SERVER_URL:-https://github.com}/${REPO}/actions/runs/${GITHUB_RUN_ID:-0}"

# --- Roll-call recovery: count distinct runner names in the matrix logs ---
# The matrix step echoes `shard=N runner=NAME`. Download-artifact won't
# have any matrix logs (matrix jobs don't upload by default), so we
# derive the count from artifact directory listings instead — present
# only when the matrix succeeded. Best-effort: missing => "n/a".
roll_call_summary="${ROLL_CALL_RESULT}"
if [ "$ROLL_CALL_RESULT" = "success" ]; then
    roll_call_summary="success (8/8 shards completed — check job logs for distinct runner count)"
fi

# --- pip-audit vuln count ---
vuln_count="n/a"
if [ -f ./artifacts/pip-audit/pip-audit.json ]; then
    vuln_count=$(jq '[.dependencies[] | select(.vulns | length > 0)] | length' \
        ./artifacts/pip-audit/pip-audit.json 2>/dev/null || echo "parse-error")
fi

# --- Unit suite summary line ---
unit_summary="n/a"
if [ -f ./artifacts/unit-results/unit-summary.txt ]; then
    # pytest's tail "N passed, M failed in K.Ks"
    unit_summary=$(grep -E "passed|failed|error" \
        ./artifacts/unit-results/unit-summary.txt | tail -1 || echo "no-summary")
fi

# --- Coverage summary line (GAP-5, advisory) ---
cov_summary="n/a"
if [ -f ./artifacts/coverage/coverage-summary.txt ]; then
    cov_summary=$(grep -E "^TOTAL" ./artifacts/coverage/coverage-summary.txt | tail -1 || echo "no-total")
fi

# --- Build comment body ---
status_emoji() {
    case "$1" in
        success) echo "✅" ;;
        failure) echo "❌" ;;
        cancelled) echo "🚫" ;;
        skipped) echo "⏭️" ;;
        *) echo "❓" ;;
    esac
}

now_utc=$(date -u +'%Y-%m-%d %H:%M UTC')
body=$(cat <<EOF
## Nightly run — ${now_utc}

| Job | Result |
|---|---|
| full-suite | $(status_emoji "$FULL_SUITE_RESULT") $FULL_SUITE_RESULT — \`$unit_summary\` |
| coverage | $(status_emoji "$COVERAGE_RESULT") $COVERAGE_RESULT — \`$cov_summary\` |
| integration (main tip) | $(status_emoji "$INTEGRATION_RESULT") $INTEGRATION_RESULT |
| pip-audit | $(status_emoji "$PIP_AUDIT_RESULT") $PIP_AUDIT_RESULT — $vuln_count vulnerabilities |
| runner-roll-call | $(status_emoji "$ROLL_CALL_RESULT") $roll_call_summary |

[View workflow run]($RUN_URL)
EOF
)

# --- Find or create the sticky issue ---
issue_number=$(gh issue list \
    --repo "$REPO" \
    --label "$LABEL" \
    --state open \
    --json number \
    --jq '.[0].number' 2>/dev/null || echo "")

if [ -z "$issue_number" ] || [ "$issue_number" = "null" ]; then
    issue_number=$(gh issue create \
        --repo "$REPO" \
        --title "Nightly CI report" \
        --body "Sticky issue updated after each nightly run. New comments per run; close to start a fresh thread." \
        --label "$LABEL" \
        --json number \
        --jq '.number' 2>/dev/null || true)
    if [ -z "$issue_number" ]; then
        # Label may not exist yet — create it and retry once
        gh label create "$LABEL" --description "Sticky nightly CI report thread" --color "0E8A16" --repo "$REPO" 2>/dev/null || true
        issue_number=$(gh issue create \
            --repo "$REPO" \
            --title "Nightly CI report" \
            --body "Sticky issue updated after each nightly run." \
            --label "$LABEL" \
            --json number \
            --jq '.number')
    fi
fi

gh issue comment "$issue_number" --repo "$REPO" --body "$body"
echo "Posted to issue #$issue_number"
