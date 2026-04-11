# Sibyl Trading System — Operational Runbook

**Last Updated:** 2026-04-11 | **System:** Sibyl Prediction Market Trader

---

## Quick Reference

| Service | Command | Port |
|---------|---------|------|
| Crypto paper trader | `systemctl --user status sibyl-paper-crypto` | — |
| Crypto live trader | `systemctl --user status sibyl-live-crypto` | — |
| Ops dashboard | `systemctl --user status sibyl-dashboard` | 8271 |
| PostgreSQL | `sudo systemctl status docker` → `nfl-analytics-pg-1` | 5544 |

---

## Alert Response Procedures

### ALERT: System Unresponsive (Dead Man's Switch)

**Priority:** P1 — System may be down, positions unmanaged
**Detection:** No heartbeat for > 2 poll intervals (~60s)

**Steps:**
1. SSH to host: `ssh sibyl@192.168.1.5`
2. Check service status:
   ```bash
   systemctl --user status sibyl-paper-crypto
   journalctl --user -u sibyl-paper-crypto -n 50
   ```
3. Check if process is running:
   ```bash
   pgrep -f "sibyl run"
   ```
4. If crashed — check logs for root cause:
   ```bash
   journalctl --user -u sibyl-paper-crypto --since "10 minutes ago" | grep -i "error\|exception\|kill"
   ```
5. Restart if safe:
   ```bash
   systemctl --user restart sibyl-paper-crypto
   ```
6. If keeps crashing — engage kill switch and investigate:
   ```bash
   uv run sibyl monitor reset --kill-switch
   ```

### ALERT: Kill Switch Triggered

**Priority:** P1 — Trading halted, existing positions at risk
**Detection:** `kill_switch_status == 1` in dashboard

**Steps:**
1. Check what triggered it:
   ```bash
   # Check dashboard
   curl http://localhost:8271/api/risk | jq .kill_switch
   
   # Check logs
   journalctl --user -u sibyl-paper-crypto | grep -i "kill_switch\|triggered"
   ```
2. Assess damage:
   ```bash
   curl http://localhost:8271/api/equity | jq .
   curl http://localhost:8271/api/positions | jq .
   ```
3. Determine cause:
   - **Daily loss**: Check `realized_pnl_cents` in dashboard. If legitimate market loss, wait for next day.
   - **Drawdown**: Check `peak_equity_cents` vs `current_equity_cents`. If >20% drop, investigate model performance.
   - **API errors**: Check exchange connectivity. Kalshi may be down.
   - **Manual trigger**: Someone triggered it intentionally. Check with team.
4. To re-arm (only after investigation):
   ```bash
   uv run sibyl monitor reset --kill-switch
   ```

### ALERT: Exchange Connection Lost

**Priority:** P2 — Cannot trade, but positions are safe (exchange holds them)
**Detection:** Consecutive API errors in logs

**Steps:**
1. Check exchange status:
   - Kalshi: https://kalshi.com/status
   - Check `curl https://api.elections.kalshi.com/trade-api/v2/portfolio/balance` (with auth)
2. Check network:
   ```bash
   ping api.elections.kalshi.com
   curl -I https://api.elections.kalshi.com
   ```
3. If exchange is down — wait. Kill switch will fire after 5 consecutive errors.
4. If network issue — check DNS, firewall, VPN.

### ALERT: Model Prediction Anomaly

**Priority:** P3 — Model may be degraded, but risk controls protect
**Detection:** Quality gate blocking >50% of predictions

**Steps:**
1. Check quality gate stats:
   ```bash
   journalctl --user -u sibyl-paper-crypto | grep "Quality gate"
   ```
2. Check data freshness:
   ```bash
   uv run sibyl freshness
   ```
3. If data is stale — check data pipeline (fetchers, FRED, exchange APIs).
4. If model is degraded — consider switching to shadow mode.

---

## Routine Operations

### Daily Check (Morning)

```bash
# 1. Is the system running?
systemctl --user status sibyl-paper-crypto

# 2. Any kills overnight?
journalctl --user -u sibyl-paper-crypto --since yesterday | grep -c "kill_switch"

# 3. P&L summary
curl -s http://localhost:8271/api/equity | jq '{equity: .total_equity_cents, realized: .realized_pnl_cents, trades: .trade_count}'

# 4. Database health
curl -s http://localhost:8271/api/db-health | jq '._total'
```

### Weekly Check

```bash
# 1. Model calibration
uv run sibyl calibrate crypto --recent 7d

# 2. Feature drift
journalctl --user -u sibyl-paper-crypto --since "7 days ago" | grep -c "drift\|stale\|degraded"

# 3. Reconciliation discrepancies
journalctl --user -u sibyl-paper-crypto --since "7 days ago" | grep -c "reconciliation.*ISSUES"

# 4. Disk space
df -h /Users/dro/rice/sibyl/data/
```

### Deploying a New Version

```bash
# 1. Stop trading
systemctl --user stop sibyl-paper-crypto

# 2. Pull changes
cd ~/rice/sibyl && git pull

# 3. Run tests
uv run pytest tests/ -q

# 4. Verify CI green on GitHub
gh run list --limit 1

# 5. Restart
systemctl --user start sibyl-paper-crypto

# 6. Verify running
sleep 10 && journalctl --user -u sibyl-paper-crypto -n 5
```

### Model Update

```bash
# 1. Train new model
uv run sibyl train crypto --target outcome

# 2. Check metrics (must be >= v16b baseline)
uv run sibyl model info crypto_v17

# 3. Promote
uv run sibyl model promote crypto_v17

# 4. Update config
# Edit configs/paper_crypto.toml: model_dir = "models/crypto_v17"

# 5. Restart trader
systemctl --user restart sibyl-paper-crypto
```

---

## Emergency Procedures

### Total System Failure

If the system is completely unresponsive and you can't diagnose:

1. **Stop everything:**
   ```bash
   systemctl --user stop sibyl-paper-crypto
   systemctl --user stop sibyl-dashboard
   ```

2. **Check positions on exchange directly:**
   ```bash
   uv run python3 -c "
   import asyncio
   from sibyl.exchanges.kalshi.auth import KalshiAuth
   from sibyl.exchanges.kalshi.client import KalshiClient
   async def check():
       auth = KalshiAuth.from_env()
       client = KalshiClient(auth=auth)
       balance = await client.get_balance_cents()
       positions = await client.get_positions()
       print(f'Balance: \${balance/100:.2f}')
       for p in positions:
           print(f'  {p.contract_id}: {p.quantity}x @{p.avg_entry_cents}c')
       await client.close()
   asyncio.run(check())
   "
   ```

3. **If positions need closing manually:**
   ```bash
   # Use Kalshi web interface at https://kalshi.com/portfolio
   # Or close via API
   ```

4. **Investigate root cause** before restarting.

### Data Corruption

If PnL tracking or position state seems wrong:

1. **Stop trading immediately.**
2. **Compare internal state vs exchange:**
   ```bash
   curl -s http://localhost:8271/api/positions | jq .
   # vs
   # Exchange positions from step above
   ```
3. **If mismatch — trust the exchange.** Reset internal state:
   ```bash
   # Delete checkpoint to force fresh start
   rm -f data/checkpoints/pnl_state.json
   ```
4. **Restart and verify positions reconcile.**

---

## Configuration Reference

### Kill Switch Thresholds

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `max_daily_loss_pct` | 0.10 | Halt at 10% daily loss |
| `max_drawdown_pct` | 0.20 | Halt at 20% peak-to-trough |
| `max_consecutive_errors` | 5 | Halt after 5 API failures |

### Position Limits

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `max_position_pct` | 0.50 | Max 50% of bankroll per position |
| `max_exposure_pct` | 0.80 | Max 80% total exposure |
| `max_per_contract_pct` | 0.20 | Max 20% per contract |

### Contact

- **System owner:** [your name]
- **Code repository:** https://github.com/raold/sibyl
- **Exchange support:** support@kalshi.com
