#!/usr/bin/env bash
# Sync deploy/systemd/* into /etc/systemd/system/ and daemon-reload.
# Idempotent — safe to run on every git pull.
#
# Usage (on gmk after a git pull):
#   cd /home/sibyl/sibyl && sudo bash scripts/sync_system_units.sh
#
# Why this exists: deploy/systemd/* are system-scope production units
# (215+ in repo) but no automated sync existed — operator had to
# `sudo cp` each new unit file manually after every pull. As of
# 2026-05-20 audit, 51 system-scope units were in the repo but NOT
# installed on gmk, including load-bearing infrastructure
# (sibyl-festina-uw-scoring, sibyl-tournament-*, sibyl-alpha-decay-
# watcher, sibyl-daily-reconciler). This mirrors the user-scope
# scripts/sync_user_units.sh shape with sudo for /etc/systemd/system/.
#
# Behavior:
#   - copies any source .service/.timer file that differs from the installed copy
#   - copies drop-in .conf files from `deploy/systemd/<unit>.d/` into
#     `/etc/systemd/system/<unit>.d/` (used to amend system units without owning them)
#   - runs `sudo systemctl daemon-reload` once if anything changed
#   - prints a hint for newly-installed timers (operator must explicitly
#     `sudo systemctl enable --now <name>.timer` to schedule)
#   - prints a hint for newly-installed *daemonized* services (those with
#     their own [Install] section and no sibling .timer) so the operator
#     enables+starts them; without this they install silently and the
#     operator forgets to start them, so they self-ticket as
#     enabled-but-never-started (OPS #1713 / #1735 / #1754)
#
# NEVER enables units automatically. Many units in deploy/systemd/ are
# situational (kraken paper trader, Loki-backed promtail, dev IDE
# code-server) and shouldn't run on every host. Operator decides which
# to enable by reviewing the printed list against deploy/README.md or
# the project's runbook.
#
# Exits 0 unconditionally — never block a deploy on per-file errors.

set +e

# SRC_DIR/DST_DIR are overridable purely so the behaviour can be exercised
# hermetically in a unit test (see tests/unit/scripts/test_sync_system_units.py).
# In production both keep their defaults; the root requirement and the real
# `daemon-reload` below are gated on the default DST so a test never needs root
# and never touches the host's systemd.
SRC_DIR="${SYNC_SYSTEM_UNITS_SRC:-$(cd "$(dirname "$0")/.." && pwd)/deploy/systemd}"
DST_DIR="${SYNC_SYSTEM_UNITS_DST:-/etc/systemd/system}"

if [ ! -d "$SRC_DIR" ]; then
    echo "sync_system_units: no source dir $SRC_DIR — nothing to do" >&2
    exit 0
fi

# Require root — /etc/systemd/system writes need it. Provide a friendly
# message rather than silently failing per-file with "Permission denied".
# Only enforced for the real system path so a test can target a temp DST.
if [ "$DST_DIR" = "/etc/systemd/system" ] && [ "$(id -u)" -ne 0 ]; then
    echo "sync_system_units: must run as root (sudo bash scripts/sync_system_units.sh)" >&2
    exit 1
fi

changed=0
new_timers=()
new_services=()

for src in "$SRC_DIR"/sibyl-*.service "$SRC_DIR"/sibyl-*.timer; do
    [ -e "$src" ] || continue
    name=$(basename "$src")
    dst="$DST_DIR/$name"

    if [ ! -e "$dst" ]; then
        cp "$src" "$dst"
        changed=$((changed + 1))
        echo "sync_system_units: installed $name (NEW)" >&2
        case "$name" in
            *.timer) new_timers+=("$name") ;;
            *.service)
                # Track a newly-installed service for an enable hint only when
                # it is meant to be enabled directly: it carries its own
                # [Install] section AND has no sibling .timer. A timer-driven
                # oneshot is entered via its timer (hinted above), and a static
                # manual oneshot has no [Install] and must never be "enabled" —
                # both are correctly excluded. This is what stops daemonized
                # services (e.g. sibyl-dx-paper-*) from installing silently and
                # self-ticketing as enabled-but-never-started (OPS #1735/#1754).
                base="${name%.service}"
                if [ ! -e "$SRC_DIR/${base}.timer" ] && grep -q '^\[Install\]' "$src"; then
                    new_services+=("$name")
                fi
                ;;
        esac
    elif ! cmp -s "$src" "$dst"; then
        cp "$src" "$dst"
        changed=$((changed + 1))
        echo "sync_system_units: updated $name" >&2
    fi
done

# Drop-in .conf files: deploy/systemd/<unit>.d/<file>.conf →
# /etc/systemd/system/<unit>.d/<file>.conf
for dropin_dir in "$SRC_DIR"/*.d; do
    [ -d "$dropin_dir" ] || continue
    unit=$(basename "$dropin_dir")
    mkdir -p "$DST_DIR/$unit"
    for src in "$dropin_dir"/*.conf; do
        [ -e "$src" ] || continue
        cname=$(basename "$src")
        dst="$DST_DIR/$unit/$cname"
        if [ ! -e "$dst" ] || ! cmp -s "$src" "$dst"; then
            cp "$src" "$dst"
            changed=$((changed + 1))
            echo "sync_system_units: installed drop-in $unit/$cname" >&2
        fi
    done
done

if [ "$changed" -gt 0 ]; then
    # Skip the real reload when a test points DST elsewhere — never touch the
    # host's systemd from a unit test.
    [ "$DST_DIR" = "/etc/systemd/system" ] && systemctl daemon-reload 2>/dev/null
    echo "sync_system_units: daemon-reload done ($changed file(s) changed)" >&2
fi

if [ "${#new_timers[@]}" -gt 0 ]; then
    echo "sync_system_units: NEW timers installed but NOT enabled. Review then enable each:" >&2
    for t in "${new_timers[@]}"; do
        echo "  sudo systemctl enable --now $t" >&2
    done
fi

if [ "${#new_services[@]}" -gt 0 ]; then
    echo "sync_system_units: NEW services installed but NOT enabled. Review then enable each:" >&2
    for s in "${new_services[@]}"; do
        if grep -q '^Type=oneshot' "$SRC_DIR/$s"; then
            # Oneshot: enable so it fires at boot/trigger — do NOT auto-run with --now.
            echo "  sudo systemctl enable $s" >&2
        else
            # Long-running daemon: enable for boot AND start now (the missing
            # --now is what leaves these inactive and self-ticketing).
            echo "  sudo systemctl enable --now $s" >&2
        fi
    done
fi

exit 0
