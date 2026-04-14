#!/usr/bin/env bash
# Soak test status dashboard — run from Mac to check nucbox
# Usage: ./scripts/soak_status.sh

NUCBOX="sibyl@192.168.1.5"
echo "╔══════════════════════════════════════════════════╗"
echo "║         SIBYL 30-DAY SOAK TEST STATUS            ║"
echo "╚══════════════════════════════════════════════════╝"
echo

# Services
echo "═══ SERVICES ═══"
ssh $NUCBOX 'systemctl --user list-units "sibyl-*" --no-pager 2>&1 | grep -E "UNIT|loaded|●"'
echo

# Equities P&L
echo "═══ EQUITIES PAPER ═══"
ssh $NUCBOX 'journalctl --user -u sibyl-equities-paper --no-pager 2>&1 | grep "equity=" | tail -3'
echo

# Equities v8c (A/B test)
echo "═══ EQUITIES v8c PAPER (residualized alpha) ═══"
ssh $NUCBOX 'journalctl --user -u sibyl-equities-v8c --no-pager 2>&1 | grep "equity=" | tail -3'
echo

# Crypto P&L
echo "═══ CRYPTO PAPER ═══"
ssh $NUCBOX 'journalctl --user -u sibyl-paper-crypto --no-pager 2>&1 | grep "equity=" | tail -3'
echo

# VRP Harvest
echo "═══ VRP HARVEST PAPER ═══"
ssh $NUCBOX 'journalctl --user -u sibyl-paper-vrp --no-pager 2>&1 | grep -E "equity=|VRP=" | tail -3'
echo

# Last ingestion
echo "═══ LAST INGESTION ═══"
ssh $NUCBOX 'systemctl --user status sibyl-ingest-equities.timer --no-pager 2>&1 | grep -E "Trigger:|Active:"'
echo

# Data freshness
echo "═══ DATA FRESHNESS ═══"
ssh $NUCBOX 'for d in prices fundamentals uw_volatility uw_greeks fmp_value; do
  dir="/home/sibyl/sibyl/data/equities/$d"
  if [ -d "$dir" ]; then
    newest=$(find "$dir" -name "*.parquet" -printf "%T@ %p\n" 2>/dev/null | sort -rn | head -1 | cut -d" " -f2)
    if [ -n "$newest" ]; then
      age=$(stat -c "%Y" "$newest" 2>/dev/null)
      now=$(date +%s)
      hours=$(( (now - age) / 3600 ))
      echo "  $d: ${hours}h old ($(basename $newest))"
    fi
  else
    echo "  $d: NOT INGESTED"
  fi
done'
echo

# Disk usage
echo "═══ DISK ═══"
ssh $NUCBOX 'du -sh /home/sibyl/sibyl/data/ 2>/dev/null && df -h /home | tail -1'
echo

# Dashboard
echo "═══ DASHBOARD ═══"
curl -sf http://192.168.1.5:8271/ > /dev/null && echo "  http://192.168.1.5:8271/ — OK" || echo "  Dashboard DOWN"
echo

echo "Done. Dashboard: http://192.168.1.5:8271/"
