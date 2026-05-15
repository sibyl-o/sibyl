#!/usr/bin/env bash
# Bundle a 30-second incident snapshot into /tmp/outage-<UTC>.tgz.
#
# Postmortem 2026-05-13 §12. During an outage operators manually run
# ps/journalctl/systemctl/curl in 8 different shells, then try to
# correlate. This script captures all of that into a single timestamped
# tarball that can be scp'd to a workstation, attached to a postmortem,
# or unpacked into a new directory for git-tracked forensics.
#
# Read-only against the system. Safe to run any time. Captures:
#
#   1. ps -ef + sibyl-process inventory
#   2. systemctl list-units --failed (system + user scope)
#   3. journalctl --user -n 1000 + journalctl -n 500 (system)
#   4. /tmp/sibyl-dx/ listing + key IPC files
#   5. data/kill_switches/ contents
#   6. paper_*_state.json snapshots
#   7. PG sibyl_events tail (last 50 rows)
#   8. /api/portal/halts/active live response (if dashboard reachable)
#
# Usage: bash scripts/outage_snapshot.sh [output-dir]
# Default output-dir is /tmp.

set -uo pipefail

OUT_DIR="${1:-/tmp}"
TS=$(date -u +%Y%m%dT%H%M%SZ)
WORK="$OUT_DIR/outage-${TS}"
TARBALL="$OUT_DIR/outage-${TS}.tgz"
mkdir -p "$WORK"

echo "=== Sibyl outage snapshot — ${TS} UTC ==="
echo "Working dir: $WORK"
echo

# 1. Process inventory
echo "[1/8] ps + sibyl process inventory..."
ps -ef > "$WORK/ps-ef.txt" 2>&1
pgrep -af "sibyl run" > "$WORK/sibyl-traders.txt" 2>&1 || echo "(no sibyl run procs)" > "$WORK/sibyl-traders.txt"
pgrep -af "uvicorn|sibyl-architect|sibyl-dx" > "$WORK/sibyl-services.txt" 2>&1 || true

# 2. Failed units
echo "[2/8] systemctl --failed (system + user)..."
systemctl list-units --failed --no-pager --no-legend > "$WORK/failed-system.txt" 2>&1 || true
systemctl --user list-units --failed --no-pager --no-legend > "$WORK/failed-user.txt" 2>&1 || true

# 3. Journals — bounded
echo "[3/8] journalctl tails..."
journalctl --user -n 1000 --no-pager > "$WORK/journal-user-1000.log" 2>&1 || true
journalctl -n 500 --no-pager > "$WORK/journal-system-500.log" 2>&1 || true

# 4. IPC dir + key files
echo "[4/8] /tmp/sibyl-dx/..."
ls -la /tmp/sibyl-dx/ > "$WORK/sibyl-dx-listing.txt" 2>&1 || true
for f in /tmp/sibyl-dx/heartbeat.json /tmp/sibyl-dx/halt.json \
         /tmp/sibyl-dx/portfolio_greeks.json /tmp/sibyl-dx/contract_edges.json \
         /tmp/sibyl-ibkr-connectivity.json; do
    [ -f "$f" ] && cp "$f" "$WORK/" 2>/dev/null || true
done

# 5. Halt files
echo "[5/8] data/kill_switches/..."
KS_DIR="${SIBYL_HOME:-/home/sibyl/sibyl}/data/kill_switches"
if [ -d "$KS_DIR" ]; then
    ls -la "$KS_DIR/" > "$WORK/kill-switches-listing.txt" 2>&1 || true
    cp -r "$KS_DIR" "$WORK/kill_switches" 2>/dev/null || true
fi

# 6. Paper trader state
echo "[6/8] paper_*_state.json..."
PAPER_GLOB="${SIBYL_HOME:-/home/sibyl/sibyl}/data/paper_*_state.json"
ls -la $PAPER_GLOB > "$WORK/paper-states-listing.txt" 2>&1 || true
mkdir -p "$WORK/paper_states"
cp $PAPER_GLOB "$WORK/paper_states/" 2>/dev/null || true

# 7. PG sibyl_events tail
echo "[7/8] PG sibyl_events tail..."
if [ -r /etc/sibyl/env ]; then
    set -a
    # shellcheck disable=SC1091
    source /etc/sibyl/env 2>/dev/null
    set +a
    if [ -n "${DB_PASSWORD:-}" ]; then
        PGPASSWORD="$DB_PASSWORD" psql \
            -h "${DB_HOST:-127.0.0.1}" \
            -p "${DB_PORT:-5432}" \
            -U "${DB_USER:-sibyl}" \
            -d "${DB_NAME:-sibyl}" \
            -c "SELECT id, channel, event_type, domain, payload, created_at \
                FROM sibyl_events \
                ORDER BY created_at DESC LIMIT 50" \
            > "$WORK/sibyl-events-tail.txt" 2>&1 || echo "(psql failed)" >> "$WORK/sibyl-events-tail.txt"
    else
        echo "(DB_PASSWORD not in /etc/sibyl/env — skipped)" > "$WORK/sibyl-events-tail.txt"
    fi
else
    echo "(/etc/sibyl/env not readable — skipped)" > "$WORK/sibyl-events-tail.txt"
fi

# 8. Dashboard halt panel
echo "[8/8] /api/portal/halts/active..."
TOKEN="${SIBYL_DASHBOARD_TOKEN:-}"
if [ -n "$TOKEN" ]; then
    curl -sS -m 10 \
        -H "X-API-Key: $TOKEN" \
        -H "Authorization: Bearer $TOKEN" \
        http://127.0.0.1:8271/api/portal/halts/active \
        > "$WORK/halts-active.json" 2>&1 || true
    curl -sS -m 10 \
        -H "X-API-Key: $TOKEN" \
        -H "Authorization: Bearer $TOKEN" \
        http://127.0.0.1:8271/api/data-freshness \
        > "$WORK/data-freshness.json" 2>&1 || true
else
    echo "(SIBYL_DASHBOARD_TOKEN not set — skipped)" > "$WORK/halts-active.json"
fi

# Tar it up
echo
echo "Bundling..."
tar czf "$TARBALL" -C "$OUT_DIR" "$(basename "$WORK")" 2>&1
SIZE=$(du -h "$TARBALL" | cut -f1)
rm -rf "$WORK"

echo
echo "✓ Snapshot ready: $TARBALL ($SIZE)"
echo
echo "Retrieve from operator workstation:"
echo "  scp gmk:$TARBALL ~/incident-bundles/"
echo
echo "Unpack:"
echo "  tar xzf $(basename "$TARBALL")"
