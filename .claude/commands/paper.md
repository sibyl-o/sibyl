Start or check paper trading.

Usage: /paper [start|status|stop]

Commands:
- `start`: Start paper trading with config
  ```bash
  uv run sibyl run --config configs/paper_$ARGUMENTS.toml
  ```
- `status`: Check paper trading status
  ```bash
  systemctl --user status sibyl-paper 2>/dev/null || echo "Not running as service"
  uv run sibyl monitor --paper
  ```
- `stop`: Stop paper trading
  ```bash
  systemctl --user stop sibyl-paper 2>/dev/null || pkill -f "sibyl run.*paper"
  ```

After starting, monitor for:
1. Position fills and P&L
2. Risk gate activations
3. Model prediction accuracy vs market outcomes
