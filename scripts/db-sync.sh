#!/usr/bin/env bash
# Full Sibyl data sync — PG dump + data/ + models/ → portable tarball
#
# Usage:
#   ./scripts/db-sync.sh export              # Create sibyl-sync-YYYYMMDD.tar.gz
#   ./scripts/db-sync.sh import <tarball>    # Restore from tarball
set -euo pipefail

STAMP=$(date +%Y%m%d_%H%M%S)
SYNC_DIR="sibyl-sync-${STAMP}"

case "${1:-}" in
    export)
        echo "=== Sibyl Data Export ==="

        # 1. PG backup
        mkdir -p backups
        echo "[1/3] Backing up PostgreSQL..."
        docker compose run --rm backup 2>&1 | tail -1

        # 2. Create sync package
        TMPDIR=$(mktemp -d)
        DEST="${TMPDIR}/${SYNC_DIR}"
        mkdir -p "${DEST}"

        echo "[2/3] Packaging data files..."
        cp backups/latest.dump "${DEST}/database.dump"
        # Parquet data (crypto, equities, weather, feature store)
        if [ -d data ]; then
            tar cf "${DEST}/data.tar" \
                --exclude='*.lock' \
                --exclude='__pycache__' \
                data/ 2>/dev/null || true
        fi
        # Model artifacts
        if [ -d models ]; then
            tar cf "${DEST}/models.tar" models/ 2>/dev/null || true
        fi

        echo "[3/3] Compressing..."
        OUTFILE="${SYNC_DIR}.tar.gz"
        tar czf "${OUTFILE}" -C "${TMPDIR}" "${SYNC_DIR}"
        rm -rf "${TMPDIR}"

        SIZE=$(du -h "${OUTFILE}" | cut -f1)
        echo "=== Export complete: ${OUTFILE} (${SIZE}) ==="
        echo "Transfer this file to the target machine and run:"
        echo "  ./scripts/db-sync.sh import ${OUTFILE}"
        ;;

    import)
        TARBALL="${2:-}"
        if [ -z "${TARBALL}" ] || [ ! -f "${TARBALL}" ]; then
            echo "Usage: $0 import <tarball>"
            echo "ERROR: Tarball file not found: ${TARBALL}"
            exit 1
        fi

        echo "=== Sibyl Data Import ==="
        TMPDIR=$(mktemp -d)

        echo "[1/4] Extracting archive..."
        tar xzf "${TARBALL}" -C "${TMPDIR}"
        EXTRACTED=$(ls -d "${TMPDIR}"/sibyl-sync-* | head -1)

        echo "[2/4] Restoring PostgreSQL..."
        mkdir -p backups
        cp "${EXTRACTED}/database.dump" backups/latest.dump
        docker compose run --rm restore 2>&1 | tail -1

        echo "[3/4] Restoring data files..."
        if [ -f "${EXTRACTED}/data.tar" ]; then
            tar xf "${EXTRACTED}/data.tar"
        fi
        if [ -f "${EXTRACTED}/models.tar" ]; then
            tar xf "${EXTRACTED}/models.tar"
        fi

        echo "[4/4] Cleanup..."
        rm -rf "${TMPDIR}"

        echo "=== Import complete ==="
        ;;

    *)
        echo "Usage: $0 {export|import <tarball>}"
        echo ""
        echo "  export  — Package PG dump + data/ + models/ into a portable tarball"
        echo "  import  — Restore from a tarball created by export"
        exit 1
        ;;
esac
