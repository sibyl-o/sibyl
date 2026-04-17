#!/bin/bash
# Sync configs and systemd units to /etc/sibyl and ~/.config/systemd/user/
# Run on NucBox after git pull to keep deployment configs current.

set -e

SIBYL_DIR="/home/sibyl/sibyl"
ETC_DIR="/etc/sibyl"
SYSTEMD_DIR="$HOME/.config/systemd/user"

echo "=== Syncing TOML configs → $ETC_DIR ==="
for f in "$SIBYL_DIR"/configs/paper_*.toml "$SIBYL_DIR"/configs/live_*.toml; do
    [ -f "$f" ] || continue
    name=$(basename "$f")
    if ! diff -q "$f" "$ETC_DIR/$name" > /dev/null 2>&1; then
        sudo cp "$f" "$ETC_DIR/$name"
        echo "  Updated: $name"
    fi
done

echo "=== Syncing systemd units → $SYSTEMD_DIR ==="
for f in "$SIBYL_DIR"/deploy/systemd/sibyl-*.service "$SIBYL_DIR"/deploy/systemd/sibyl-*.timer; do
    [ -f "$f" ] || continue
    name=$(basename "$f")
    if ! diff -q "$f" "$SYSTEMD_DIR/$name" > /dev/null 2>&1; then
        cp "$f" "$SYSTEMD_DIR/$name"
        echo "  Updated: $name"
    fi
done

systemctl --user daemon-reload
echo "=== Done. Run 'systemctl --user restart sibyl-*' to apply. ==="
