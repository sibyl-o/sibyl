Check deployment status of Sibyl services.

Usage: /deploy-check

Run diagnostics:
```bash
echo "=== Systemd Services ==="
systemctl --user list-units 'sibyl-*' --no-pager 2>/dev/null
echo ""
echo "=== Dashboard ==="
systemctl --user status sibyl-dashboard --no-pager 2>/dev/null
echo ""
echo "=== Docker (PostgreSQL) ==="
docker ps --filter name=nfl-analytics-pg --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}" 2>/dev/null
echo ""
echo "=== Model Registry ==="
uv run sibyl model list 2>/dev/null || echo "Model registry unavailable"
```

Report:
1. Service health (running/stopped/failed)
2. Dashboard accessibility (port 8271)
3. Database connectivity
4. Active model versions
