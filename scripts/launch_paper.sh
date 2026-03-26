#!/usr/bin/env bash
# launch_paper.sh — Start all Sibyl paper traders in a tmux session.
#
# Creates/reuses the `sibyl` tmux session with named windows for each trader.
# Each trader is wrapped in a restart loop (5s backoff on crash).
# PID files written to data/ for dashboard process detection.
#
# Usage:
#   ./scripts/launch_paper.sh          # Start all traders
#   ./scripts/launch_paper.sh stop     # Stop all traders (kill session)
#   ./scripts/launch_paper.sh status   # Show running windows
#   ./scripts/launch_paper.sh restart  # Stop then start

set -euo pipefail

# shellcheck source=lib/platform.sh
source "$(dirname "$0")/lib/platform.sh"

SESSION="sibyl"
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DATA_DIR="$PROJECT_DIR/data"
LOG_DIR="$PROJECT_DIR/logs/paper"

mkdir -p "$DATA_DIR" "$LOG_DIR"

# ─── Trader definitions ─────────────────────────────────────────────────
# Format: window_name|domain|command
# The domain is used for PID file naming: data/paper_{domain}_pid
TRADERS=(
    "crypto-v11|crypto|uv run sibyl run --paper --config configs/paper_crypto_v11.toml --domain crypto --yes"
    "economics|economics|uv run python scripts/paper_economics_live.py --config configs/paper_economics.toml"
    "vrp|vrp|uv run python scripts/paper_vrp.py --config configs/paper_vrp.toml"
    "edge-harvest|harvester|uv run python scripts/paper_edge_harvester.py --config configs/paper_harvester.toml"
    "edge-scanner|scanner|uv run python scripts/edge_scanner_service.py --arb"
    "dx-edge|dx|cd $PROJECT_DIR/ocaml && eval \$(opam env) && dune exec sibyl-dx -- paper -config configs/paper_edge_harvest.toml"
)

# ─── Helper: wrap command with PID tracking + restart loop ───────────────
make_runner() {
    local domain="$1"
    local cmd="$2"
    local pid_file="$DATA_DIR/paper_${domain}_pid"
    local log_file="$LOG_DIR/${domain}.log"

    cat <<RUNNER
cd $PROJECT_DIR
# Source .env for API credentials (Kalshi, FRED, Polygon, etc.)
if [ -f .env ]; then set -a; source .env; set +a; fi
while true; do
    echo "\$(date '+%Y-%m-%d %H:%M:%S') Starting $domain paper trader..." | tee -a $log_file
    echo \$\$ > $pid_file
    $cmd 2>&1 | tee -a $log_file
    EXIT_CODE=\$?
    echo "\$(date '+%Y-%m-%d %H:%M:%S') $domain exited with code \$EXIT_CODE, restarting in 5s..." | tee -a $log_file
    rm -f $pid_file
    sleep 5
done
RUNNER
}

# ─── Commands ────────────────────────────────────────────────────────────

stop_session() {
    # Clean up PID files
    for entry in "${TRADERS[@]}"; do
        IFS='|' read -r _name domain _cmd <<< "$entry"
        rm -f "$DATA_DIR/paper_${domain}_pid"
    done

    if tmux has-session -t "$SESSION" 2>/dev/null; then
        tmux kill-session -t "$SESSION"
        echo "Stopped tmux session '$SESSION'"
    else
        echo "No '$SESSION' session running"
    fi
}

show_status() {
    if ! tmux has-session -t "$SESSION" 2>/dev/null; then
        echo "No '$SESSION' session running"
        return 1
    fi

    echo "=== Sibyl Paper Trading ==="
    echo ""
    tmux list-windows -t "$SESSION" -F '  #{window_index}: #{window_name} (#{pane_current_command})'
    echo ""

    echo "=== Process Health ==="
    for entry in "${TRADERS[@]}"; do
        IFS='|' read -r name domain _cmd <<< "$entry"
        local pid_file="$DATA_DIR/paper_${domain}_pid"
        if [ -f "$pid_file" ]; then
            local pid
            pid=$(cat "$pid_file")
            if kill -0 "$pid" 2>/dev/null; then
                echo "  ✓ $name (PID $pid) — running"
            else
                echo "  ✗ $name (PID $pid) — dead (stale PID file)"
            fi
        else
            echo "  ? $name — no PID file"
        fi
    done
    echo ""

    echo "=== Checkpoint Ages ==="
    for f in "$DATA_DIR"/paper_*_state.json "$DATA_DIR"/paper_state_v*.json; do
        [ -f "$f" ] || continue
        local age_s
        age_s=$(( $(date +%s) - $(file_mtime "$f") ))
        local name
        name=$(basename "$f" .json)
        if [ "$age_s" -lt 120 ]; then
            echo "  ✓ $name — ${age_s}s ago"
        elif [ "$age_s" -lt 600 ]; then
            echo "  ~ $name — $(( age_s / 60 ))m ago"
        else
            echo "  ✗ $name — $(( age_s / 3600 ))h ago (STALE)"
        fi
    done
}

start_session() {
    # Kill existing session if any
    if tmux has-session -t "$SESSION" 2>/dev/null; then
        echo "Session '$SESSION' already exists. Use 'stop' first or 'restart'."
        exit 1
    fi

    echo "Starting Sibyl paper trading session..."

    # Create session with first trader
    local first=true
    for entry in "${TRADERS[@]}"; do
        IFS='|' read -r name domain cmd <<< "$entry"
        local runner
        runner=$(make_runner "$domain" "$cmd")

        if $first; then
            tmux new-session -d -s "$SESSION" -n "$name" -x 200 -y 50
            tmux send-keys -t "$SESSION:$name" "$runner" Enter
            first=false
        else
            tmux new-window -t "$SESSION" -n "$name"
            tmux send-keys -t "$SESSION:$name" "$runner" Enter
        fi
        echo "  Started: $name"
    done

    # Add a monitor window
    tmux new-window -t "$SESSION" -n "monitor"
    tmux send-keys -t "$SESSION:monitor" "cd $PROJECT_DIR && watch -n 30 'uv run python scripts/paper_health_check.py 2>/dev/null || echo \"Health check not yet available\"'" Enter

    echo ""
    echo "All traders started in tmux session '$SESSION'"
    echo "  Attach: tmux attach -t $SESSION"
    echo "  Status: $0 status"
    echo "  Stop:   $0 stop"
}

# ─── Main ────────────────────────────────────────────────────────────────

case "${1:-start}" in
    start)   start_session ;;
    stop)    stop_session ;;
    status)  show_status ;;
    restart) stop_session; sleep 1; start_session ;;
    *)
        echo "Usage: $0 {start|stop|status|restart}"
        exit 1
        ;;
esac
