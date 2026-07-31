#!/usr/bin/env bash
# Sync deploy/systemd-user/* into ~/.config/systemd/user/ and daemon-reload.
# Idempotent — safe to run on every git pull.
#
# Usage (on gmk after a git pull):
#   cd /home/sibyl/sibyl && bash scripts/sync_user_units.sh
#
# Why this exists: deploy/systemd/* are system-scope and installed via
# bootstrap or post-receive. deploy/systemd-user/* are user-scope (the
# paper-trader daily reset, future companion units) and need to live
# under ~/.config/systemd/user/. Without this script, every new
# user-scope unit needs a manual `cp` + `daemon-reload`, which is easy
# to forget after `git pull`.
#
# Behavior:
#   - copies any source .service/.timer/.slice file that differs from the
#     installed copy (.slice support added 2026-05-21 after the Tier-1
#     audit's `sibyl-ci.slice` shipped but didn't deploy — the previous
#     glob was *.service/*.timer only, silently skipping cgroup slices)
#   - copies drop-in .conf files from `deploy/systemd-user/<unit>.d/` into
#     `~/.config/systemd/user/<unit>.d/` (used to amend npm-installed units like
#     openclaw-gateway without owning the whole unit)
#   - runs `systemctl --user daemon-reload` once if anything changed
#   - prints a hint for newly-installed timers (operator must explicitly
#     `systemctl --user enable --now <name>.timer` once)
#   - auto-enables newly-installed services with `WantedBy=default.target`
#     so they fire on next boot. (2026-05-25: prior to this, the 4
#     IPC producers had to be hand-enabled after sync, and the tmpfs
#     reboot then wiped /tmp/sibyl-dx until the next timer fire because
#     producers weren't yet boot-enabled. The auto-enable closes that
#     gap. Only fires for NEW files — operator can later
#     `systemctl --user disable <svc>` and the next sync won't
#     resurrect.)
#
# Exits 0 unconditionally when run standalone — never block a hand-run on a
# per-file error.
#
# `--strict` INVERTS that, and deploy-local.sh uses it. Standalone this script
# is advisory: an operator watching the output can see a failed copy and react.
# Inside a deploy it is a TRANSACTION STEP, and a swallowed copy failure is
# invisible staleness of the worst kind — `daemon-reload` then re-reads the OLD
# installed file, systemd's loaded definition never gains the new
# `EnvironmentFile=`, and every downstream check correctly reports "not wired"
# while the actual cause was three steps earlier. Same script, two callers with
# genuinely different safe defaults.

set +e

STRICT=0
for arg in "$@"; do
    case "$arg" in
        --strict) STRICT=1 ;;
        *) echo "sync_user_units: unknown arg: $arg" >&2; exit 64 ;;
    esac
done

SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)/deploy/systemd-user"
DST_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

failures=0
# Copy, and REMEMBER whether it worked. The bare `cp` this replaces reported
# success in the log line regardless of what cp actually did.
install_file() {
    if cp "$1" "$2"; then
        return 0
    fi
    failures=$((failures + 1))
    echo "sync_user_units: FAILED to install $(basename "$2")" >&2
    return 1
}

if [ ! -d "$SRC_DIR" ]; then
    echo "sync_user_units: no source dir $SRC_DIR — nothing to do" >&2
    exit 0
fi

mkdir -p "$DST_DIR"

changed=0
new_timers=()
new_services_to_enable=()

for src in "$SRC_DIR"/*.service "$SRC_DIR"/*.timer "$SRC_DIR"/*.slice; do
    [ -e "$src" ] || continue
    name=$(basename "$src")
    dst="$DST_DIR/$name"

    if [ ! -e "$dst" ]; then
        install_file "$src" "$dst" || continue
        changed=$((changed + 1))
        echo "sync_user_units: installed $name (NEW)" >&2
        case "$name" in
            *.timer)
                new_timers+=("$name")
                ;;
            *.service)
                # Auto-enable services that explicitly opt into boot-time
                # firing via WantedBy=default.target. Grep the source
                # file (not the destination) since they're identical at
                # this point and src is the canonical form.
                if grep -qE "^WantedBy=.*default\.target" "$src"; then
                    new_services_to_enable+=("$name")
                fi
                ;;
        esac
    elif ! cmp -s "$src" "$dst"; then
        install_file "$src" "$dst" || continue
        changed=$((changed + 1))
        echo "sync_user_units: updated $name" >&2
    fi
done

# Drop-in .conf files: deploy/systemd-user/<unit>.d/<file>.conf →
# ~/.config/systemd/user/<unit>.d/<file>.conf
for dropin_dir in "$SRC_DIR"/*.d; do
    [ -d "$dropin_dir" ] || continue
    unit=$(basename "$dropin_dir")
    mkdir -p "$DST_DIR/$unit"
    for src in "$dropin_dir"/*.conf; do
        [ -e "$src" ] || continue
        cname=$(basename "$src")
        dst="$DST_DIR/$unit/$cname"
        if [ ! -e "$dst" ] || ! cmp -s "$src" "$dst"; then
            install_file "$src" "$dst" || continue
            changed=$((changed + 1))
            echo "sync_user_units: installed drop-in $unit/$cname" >&2
        fi
    done
done

if [ "$changed" -gt 0 ]; then
    if systemctl --user daemon-reload 2>/dev/null; then
        echo "sync_user_units: daemon-reload done ($changed file(s) changed)" >&2
    else
        failures=$((failures + 1))
        echo "sync_user_units: FAILED daemon-reload after $changed change(s) — systemd is still serving the OLD definitions" >&2
    fi
fi

if [ "${#new_timers[@]}" -gt 0 ]; then
    echo "sync_user_units: NEW timers — enable each with:" >&2
    for t in "${new_timers[@]}"; do
        echo "  systemctl --user enable --now $t" >&2
    done
fi

# Auto-enable new services with WantedBy=default.target so they fire
# on next boot without operator intervention. Do NOT --now them; the
# next reboot will trigger them at the right moment in the boot graph.
# If a service should also fire RIGHT NOW (rare for boot-time IPC
# producers), operator can `systemctl --user start <svc>` after sync.
if [ "${#new_services_to_enable[@]}" -gt 0 ]; then
    for s in "${new_services_to_enable[@]}"; do
        if systemctl --user enable "$s" 2>/dev/null; then
            echo "sync_user_units: auto-enabled $s (WantedBy=default.target)" >&2
        else
            echo "sync_user_units: WARN failed to enable $s — try: systemctl --user enable $s" >&2
        fi
    done
fi

# Standalone: advisory, exit 0. In a deploy transaction: the caller must be able
# to tell "installed everything" from "could not". An install step that cannot
# report failure is not a step, it is a hope.
if [ "$STRICT" = "1" ] && [ "$failures" -gt 0 ]; then
    echo "sync_user_units: $failures file(s) did not install (--strict)" >&2
    exit 1
fi
exit 0
