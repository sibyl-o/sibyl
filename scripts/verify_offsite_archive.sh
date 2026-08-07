#!/usr/bin/env bash
# Assert that the newest OFFSITE borg archive actually contains the crown jewels.
#
# WHY THIS EXISTS (2026-08-06). The offsite leg is deliberately scoped down to what a
# house-level event would otherwise destroy, which means a misplaced entry in
# SIBYL_BORG_EXCLUDES can silently drop something irreplaceable while the unit still
# reports Result=success. `systemctl` cannot tell you that; only listing the archive can.
#
# It ASSERTS rather than reports. An earlier draft of the runbook snippet printed counts
# and exited 0 regardless — a verifier that prints "0" and succeeds is itself a silent
# failure, which is the exact class of bug this whole runbook is about. In a real
# recovery a stressed operator will skim past a zero; they will not skim past FAIL.
#
# Usage:  sudo bash scripts/verify_offsite_archive.sh [archive-name]
# Exit:   0 = every required component present
#         1 = a required component is MISSING (or the archive could not be listed)
#         2 = usage/environment problem (env files unreadable, borg absent)
set -uo pipefail

die() { echo "  FAIL: $*" >&2; exit "${2:-1}"; }

command -v borg >/dev/null 2>&1 || die "borg not on PATH" 2
[ -r /etc/sibyl/borg.env ] || die "cannot read /etc/sibyl/borg.env (run with sudo?)" 2
[ -r /etc/sibyl/borg-offsite.env ] || die "cannot read /etc/sibyl/borg-offsite.env" 2

set -a
. /etc/sibyl/borg.env
. /etc/sibyl/borg-offsite.env
set +a
export BORG_CONFIG_DIR=/home/sibyl/backups/borg-offsite-config
export BORG_CACHE_DIR=/home/sibyl/backups/borg-offsite-cache
[ -n "${BORG_REPO:-}" ] || die "BORG_REPO unset after sourcing the env files" 2

ARCHIVE="${1:-}"
if [ -z "$ARCHIVE" ]; then
    ARCHIVE=$(borg list "$BORG_REPO" --short 2>/dev/null | tail -1)
fi
[ -n "$ARCHIVE" ] || die "no archives in $BORG_REPO"
echo "  archive: $ARCHIVE"

TMP=$(mktemp) || die "mktemp failed" 2
trap 'rm -f "$TMP"' EXIT HUP INT TERM

# {NL} is the canonical newline placeholder. (borg 1.4.0 also accepts {NEWLINE};
# {NL} is used here because it is the documented short form.)
borg list "$BORG_REPO::$ARCHIVE" --format '{path}{NL}' >"$TMP" 2>/dev/null \
    || die "could not list $ARCHIVE"
total=$(wc -l <"$TMP")
[ "$total" -gt 0 ] || die "archive listed zero paths"
echo "  paths: $total"

# name -> ERE. Deliberately anchored/specific: a bare 'dump' would match any path
# containing the substring and let a MISSING pg_dump pass on a false hit.
check() {
    local label="$1" pattern="$2" n
    n=$(grep -cE "$pattern" "$TMP" || true)
    printf '  %-26s %6s  ' "$label" "$n"
    if [ "${n:-0}" -ge 1 ]; then echo "OK"; else echo "MISSING"; MISSING=$((MISSING + 1)); fi
}

MISSING=0
check "pg_dump"        '(^|/)sibyl_[0-9]{4}-[0-9]{2}-[0-9]{2}\.dump(\.age)?$|(^|/)[^/]*\.dump$'
check "models/ (live)" '(^|/)sibyl/models/[^_][^/]*/'
check "configs/"       '(^|/)sibyl/configs/'
check "data/lob"       '(^|/)sibyl/data/lob(/|$)'
check ".config/sibyl"  '\.config/sibyl'
check "env.backup-only" 'etc/sibyl/env\.backup-only'

# Things that MUST NOT be there — a regression in the exclude list is as bad as a gap,
# because it is what refills the 10 GB quota and wedges the leg again.
BLOAT=0
for d in dashboard-audit research lessons_vector.lance llm_reports rag_index; do
    n=$(grep -cE "(^|/)sibyl/data/${d}(/|$)" "$TMP" || true)
    [ "${n:-0}" -eq 0 ] || { echo "  BLOAT: data/$d present ($n paths) — exclude list regressed"; BLOAT=$((BLOAT + 1)); }
done
n=$(grep -cE '(^|/)sibyl/models/_archive(/|$)' "$TMP" || true)
[ "${n:-0}" -eq 0 ] || { echo "  BLOAT: models/_archive present ($n paths)"; BLOAT=$((BLOAT + 1)); }

echo
if [ "$MISSING" -gt 0 ]; then
    die "$MISSING required component(s) missing from the offsite archive"
fi
if [ "$BLOAT" -gt 0 ]; then
    die "$BLOAT excluded path(s) reappeared — the offsite leg will refill its quota"
fi
echo "  PASS: all crown jewels present, no excluded bulk"
