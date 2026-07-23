#!/usr/bin/env bash
# Assert /etc/sibyl/*.env files match their perm/owner invariants AND that
# the bash-sourced /etc/sibyl/env is well-formed (every line a KEY=VALUE
# assignment, a `# comment`, or blank). Two check blocks below: perms/owner,
# then well-formedness.
#
# Postmortem 2026-05-13 §Component 10 root cause: PR #65 changed
# /etc/sibyl/env from 0640 sibyl:sibyl → 0600 root:sibyl during the
# borg-backup hardening. The systemd user manager runs as uid=sibyl;
# 0600 = owner-only-read = every user-scope unit failed with
# `EnvironmentFile: Permission denied` BEFORE ExecStart fired. 71 user
# + 31 system services went down silently for hours before discovery.
#
# tests/integration/ops/test_env_file_readable.py catches this at
# CI time. scripts/check_env_files_readable.sh checks readability at
# boot time. This script adds the THIRD layer: a continuous invariant
# check that fires every 5 minutes via sibyl-env-perms.timer.
#
# Invariants per file (verified against gmk live state 2026-05-21 +
# postmortem 2026-05-13 action #1):
#   /etc/sibyl/env             0640 root:sibyl  (root writes, systemd-user
#                                                reads as group sibyl)
#   /etc/sibyl/borg.env        0640 root:sibyl  (same — dashboard's borg
#                                                status panel reads it)
#   /etc/sibyl/env.backup-only 0600 root:root   (postmortem P1-5 split:
#                                                the borg-archived mirror,
#                                                refreshed sync-on-backup
#                                                by /usr/local/bin/
#                                                sibyl-backup; NO unit
#                                                may EnvironmentFile= it)
#
# Files that don't exist on this host are silently skipped — only
# /etc/sibyl/env is required. Add new files via the CHECKS array below.
#
# Failure mode: emits structured JSON to data/env_perms.json and
# returns non-zero. The systemd unit on non-zero re-fires the
# Telegram webhook (existing alert_manager surface).
#
# Tier-2 audit follow-up (2026-05-21).
#
# Well-formedness (2026-07-23 gmk /etc/sibyl/env line-93 incident): the file
# is bash-`source`d by ~20 `set -euo pipefail` scripts (data_freshness_alert,
# retrain_*, festina_*, …). A line that lost its `KEY=` prefix — a bare secret
# token, from an `echo "$val" | sudo tee -a /etc/sibyl/env` with `$val` missing
# its key — is EXECUTED by `source` and exits 127, silently killing each such
# oneshot (OPS #2350: sibyl-data-freshness-alert.service). #1433 hardened the
# freshness script to survive it, which ALSO made the malformed line invisible
# (a buried journal warning). This block SURFACES it: an operator is paged
# within 5min (existing sibyl-env-perms.timer) instead of discovering it one
# flapped oneshot at a time. Only line NUMBERS + a categorical reason are
# emitted — NEVER the content, since the offending token IS a secret.

set -uo pipefail

# Output goes to <SIBYL_DATA_DIR>/env_perms.json. Defaults to
# <repo>/data on dev boxes, /home/sibyl/sibyl/data on gmk (the systemd
# unit sets WorkingDirectory=/home/sibyl/sibyl so this resolves there).
if [ -n "${SIBYL_DATA_DIR:-}" ]; then
    OUTPUT_DIR="$SIBYL_DATA_DIR"
elif repo_root=$(git rev-parse --show-toplevel 2>/dev/null); then
    OUTPUT_DIR="$repo_root/data"
else
    OUTPUT_DIR="/home/sibyl/sibyl/data"
fi
mkdir -p "$OUTPUT_DIR" 2>/dev/null
OUTPUT="$OUTPUT_DIR/env_perms.json"
NOW=$(date -u +%FT%TZ)

# (path:expected_mode_octal:expected_owner:expected_group)
declare -a CHECKS=(
    "/etc/sibyl/env:640:root:sibyl"
    "/etc/sibyl/borg.env:640:root:sibyl"
    "/etc/sibyl/env.backup-only:600:root:root"
)

violations=()
missing=()

for entry in "${CHECKS[@]}"; do
    IFS=':' read -r path exp_mode exp_owner exp_group <<< "$entry"
    if [ ! -e "$path" ]; then
        # Optional files are absent on dev boxes — that's fine, just
        # record it. Only /etc/sibyl/env is required.
        if [ "$path" = "/etc/sibyl/env" ]; then
            missing+=("$path")
        fi
        continue
    fi
    # stat -c on Linux, stat -f on macOS — use a portable shim.
    if stat -c '%a %U %G' "$path" >/dev/null 2>&1; then
        info=$(stat -c '%a %U %G' "$path")
    else
        info=$(stat -f '%Mp%Lp %Su %Sg' "$path" 2>/dev/null)
    fi
    read -r got_mode got_owner got_group <<< "$info"
    # Strip leading zeros from mode (stat -c outputs e.g. 0640; we compare against 640)
    got_mode="${got_mode#0}"
    if [ "$got_mode" != "$exp_mode" ] || [ "$got_owner" != "$exp_owner" ] || [ "$got_group" != "$exp_group" ]; then
        violations+=("$(printf '{"path":"%s","expected":"%s %s:%s","actual":"%s %s:%s"}' \
            "$path" "$exp_mode" "$exp_owner" "$exp_group" \
            "$got_mode" "$got_owner" "$got_group")")
    fi
done

# ---- well-formedness of the bash-sourced env file -------------------------
# SIBYL_ENV_FILE overrides the target (the hermetic test points it at a temp
# file); prod default is the runtime copy every oneshot sources. Skip if
# unreadable — the perms block above already flags an unreadable required file,
# and we must not double-report or crash on it.
ENV_FILE_TO_LINT="${SIBYL_ENV_FILE:-/etc/sibyl/env}"
malformed=()
if [ -r "$ENV_FILE_TO_LINT" ]; then
    lineno=0
    # `|| [ -n "$line" ]` so a final line with no trailing newline is still read.
    while IFS= read -r line || [ -n "$line" ]; do
        lineno=$((lineno + 1))
        # Strip leading whitespace (bash `source` does before deciding what to run).
        trimmed="${line#"${line%%[![:space:]]*}"}"
        [ -z "$trimmed" ] && continue                 # blank
        case "$trimmed" in \#*) continue ;; esac      # comment
        # KEY=VALUE or `export KEY=VALUE` (empty + path + `a=b` values all OK).
        if [[ "$trimmed" =~ ^(export[[:space:]]+)?[A-Za-z_][A-Za-z0-9_]*= ]]; then
            continue
        fi
        # Anything else is a line `source` would try to EXECUTE. Record the line
        # NUMBER + a reason only — never the content (it's a secret token).
        malformed+=("$(printf '{"line":%d,"reason":"not a KEY=VALUE assignment"}' "$lineno")")
    done < "$ENV_FILE_TO_LINT"
fi
malformed_count="${#malformed[@]}"
malformed_json="[$(IFS=,; echo "${malformed[*]:-}")]"

violation_count="${#violations[@]}"
missing_count="${#missing[@]}"
viol_json="[$(IFS=,; echo "${violations[*]:-}")]"
missing_json=$(printf '%s\n' "${missing[@]:-}" | jq -R . | jq -cs '[.[] | select(. != "")]' 2>/dev/null || echo "[]")

cat > "$OUTPUT" <<EOF
{
  "ts": "$NOW",
  "violation_count": $violation_count,
  "missing_count": $missing_count,
  "malformed_line_count": $malformed_count,
  "violations": $viol_json,
  "missing": $missing_json,
  "malformed_lines": $malformed_json
}
EOF

if [ "$violation_count" -gt 0 ] || [ "$missing_count" -gt 0 ] || [ "$malformed_count" -gt 0 ]; then
    {
        echo "env-perms: $violation_count violation(s), $missing_count missing required file(s), $malformed_count malformed env line(s)"
        for v in "${violations[@]:-}"; do [ -n "$v" ] && echo "  $v"; done
        for m in "${missing[@]:-}"; do [ -n "$m" ] && echo "  missing: $m"; done
        for l in "${malformed[@]:-}"; do [ -n "$l" ] && echo "  malformed $ENV_FILE_TO_LINT $l"; done
    } >&2
    exit 1
fi

echo "env-perms: all $((${#CHECKS[@]})) file(s) match perm invariants + env well-formed ✓" >&2
exit 0
