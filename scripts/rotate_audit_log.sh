#!/bin/bash
# Rotate and compress the audit log nightly (run via cron).
#
# Usage:
#   crontab -e
#   0 0 * * * /path/to/sibyl/scripts/rotate_audit_log.sh
#
# The script compresses the current log into a dated archive and
# truncates (not deletes) the active file so that writers holding
# the inode continue appending to the same file.

set -euo pipefail

DATE=$(date -u +%Y-%m-%d)
AUDIT_DIR="${SIBYL_AUDIT_DIR:-data/audit}"
LOG="$AUDIT_DIR/trading_audit.jsonl"
ARCHIVE="$AUDIT_DIR/archive/${DATE}.jsonl.gz"

if [ -f "$LOG" ]; then
    # Only rotate if the file has content
    if [ -s "$LOG" ]; then
        mkdir -p "$AUDIT_DIR/archive"
        gzip -c "$LOG" > "$ARCHIVE"
        > "$LOG"  # Truncate (not delete -- keeps inode for writers)
        echo "Rotated audit log to $ARCHIVE ($(du -h "$ARCHIVE" | cut -f1))"
    else
        echo "Audit log is empty, skipping rotation"
    fi
else
    echo "No audit log found at $LOG"
fi
