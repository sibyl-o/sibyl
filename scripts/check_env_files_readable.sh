#!/usr/bin/env bash
# Boot-time runtime check: every sibyl-*.service `EnvironmentFile=` path
# must be readable by the unit's runtime user.
#
# Postmortem 2026-05-13 §10. PR #65 tightened /etc/sibyl/env to 0600
# root:sibyl during the borg-backup hardening. The systemd user manager
# runs as uid=sibyl; 0600 = owner-only-read = every user-scope unit
# loaded the env file via root only. Result: 71 user + 31 system units
# failed with `EnvironmentFile: Permission denied` BEFORE ExecStart
# fired — invisible to any application-layer logging, only visible in
# journald via systemctl status. The test
# `tests/integration/ops/test_env_file_readable.py` catches this at
# build time; this script catches it at boot time after a
# perms-regressing chmod that bypassed the test.
#
# Failure mode: non-zero exit → systemd marks unit failed → visible
# via `systemctl --user list-units --failed` and (post R-P2-3) the
# Failed Units dashboard panel.
#
# Read-only against the filesystem; safe to run any time.

set -uo pipefail

SCAN_DIRS=(
    "/etc/systemd/system"
    "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
)

CHECKED=0
FAILED=()

for dir in "${SCAN_DIRS[@]}"; do
    [ -d "$dir" ] || continue
    while IFS= read -r unit_file; do
        # Each unit can have multiple EnvironmentFile= lines. Match both
        # required form (`EnvironmentFile=/path`) and optional form
        # (`EnvironmentFile=-/path` — leading dash means systemd tolerates
        # missing files; we still flag if present-but-unreadable).
        while IFS= read -r raw_path; do
            opt=""
            path="$raw_path"
            if [[ "$path" == -* ]]; then
                opt="optional"
                path="${path#-}"
            fi
            CHECKED=$((CHECKED + 1))
            if [ ! -e "$path" ]; then
                if [ "$opt" = "optional" ]; then
                    continue
                fi
                FAILED+=("$(basename "$unit_file"): MISSING $path")
                continue
            fi
            if [ ! -r "$path" ]; then
                FAILED+=("$(basename "$unit_file"): UNREADABLE $path (perms=$(stat -c %a "$path" 2>/dev/null || echo ?))")
            fi
        done < <(grep -hE "^EnvironmentFile=" "$unit_file" 2>/dev/null | sed 's/^EnvironmentFile=//')
    done < <(find "$dir" -maxdepth 1 -name "sibyl-*.service" 2>/dev/null)
done

echo "Env-file check: scanned $CHECKED EnvironmentFile= refs across all sibyl-*.service units"

if [ "${#FAILED[@]}" -gt 0 ]; then
    echo "" >&2
    echo "FAILED (${#FAILED[@]}):" >&2
    printf '  %s\n' "${FAILED[@]}" >&2
    echo "" >&2
    echo "Recovery: \`sudo chmod 0640 <file>\` and \`sudo chown root:sibyl <file>\`" >&2
    echo "          to restore the runtime perms PR #65 broke." >&2
    exit 1
fi

echo "All EnvironmentFile= refs readable ✓"
exit 0
