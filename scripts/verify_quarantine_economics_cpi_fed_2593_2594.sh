#!/usr/bin/env bash
# READ-ONLY verify for scripts/quarantine_economics_cpi_fed_2593_2594.py (#2593/#2594).
# From the Mac: ssh gmk bash -s < scripts/verify_quarantine_economics_cpi_fed_2593_2594.sh
# Run after --apply (and its rerun), and again after --restore --apply. Writes nothing.
# Exits non-zero when any query fails or any "expect 0" count is not 0.
set -euo pipefail
date -u +%FT%TZ
Q(){ docker exec sibyl-db-1 psql -v ON_ERROR_STOP=1 -U sibyl -d sibyl -Atc "$1"; }
Z(){ n=$(Q "$1"); echo "$n"; [ "$n" = 0 ] || { echo "MISMATCH: expected 0, got $n"; exit 1; }; }
echo "in scope: series|rows|quarantined|by_this_script"
Q "SELECT substring(contract_id from '^[A-Z]+'), count(*), count(*) FILTER (WHERE quarantined), count(*) FILTER (WHERE quarantine_reason LIKE 'economics #2593/#2594: %') FROM alpha_event_ledger WHERE domain='economics' AND NOT COALESCE(is_backtest,false) AND (contract_id ~ '^KXCPI-[^-]+-T' OR contract_id ~ '^KXFEDDECISION-') GROUP BY 1 ORDER BY 1"
echo "rows OUTSIDE scope carrying this script's reason (expect 0):"
Z "SELECT count(*) FROM alpha_event_ledger WHERE quarantine_reason LIKE 'economics #2593/#2594: %' AND NOT (domain='economics' AND NOT COALESCE(is_backtest,false) AND (contract_id ~ '^KXCPI-[^-]+-T' OR contract_id ~ '^KXFEDDECISION-'))"
echo "economics quarantined total:"
Q "SELECT count(*) FILTER (WHERE quarantined), count(*) FROM alpha_event_ledger WHERE domain='economics'"
echo "rows carrying this script's reason but NOT quarantined (expect 0):"
Z "SELECT count(*) FROM alpha_event_ledger WHERE quarantine_reason LIKE 'economics #2593/#2594: %' AND NOT COALESCE(quarantined,false)"
