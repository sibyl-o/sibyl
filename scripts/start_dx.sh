#!/usr/bin/env bash
# Orchestrate OCaml Sibyl-DX + Python Sibyl paper trading with IPC bridge.
#
# Usage:
#   scripts/start_dx.sh                          # paper mode (default)
#   scripts/start_dx.sh --ocaml-config configs/paper_vol_arb.toml
#   scripts/start_dx.sh --python-config configs/paper_crypto_dx.toml
#
# Prerequisites:
#   - OCaml: cd ocaml && eval $(opam env) && dune build
#   - Python: uv sync
#
# Note: Deribit credentials are NOT required for paper mode.
# Without creds, OCaml runs in paper-only mode (no live market data).
# The IPC bridge between Python and OCaml works regardless.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
OCAML_DIR="$PROJECT_DIR/ocaml"
IPC_DIR="/tmp/sibyl-dx"

# Defaults
OCAML_CONFIG="configs/paper_delta_hedge.toml"
PYTHON_CONFIG="configs/paper_crypto_dx.toml"

# Parse args
while [[ $# -gt 0 ]]; do
    case "$1" in
        --ocaml-config)  OCAML_CONFIG="$2"; shift 2 ;;
        --python-config) PYTHON_CONFIG="$2"; shift 2 ;;
        -h|--help)
            echo "Usage: $0 [--ocaml-config FILE] [--python-config FILE]"
            exit 0
            ;;
        *) echo "Unknown arg: $1"; exit 1 ;;
    esac
done

# PIDs for cleanup
OCAML_PID=""
PYTHON_PID=""

cleanup() {
    echo "[start_dx] Shutting down..."
    # Send SIGTERM to both processes
    [[ -n "$PYTHON_PID" ]] && kill "$PYTHON_PID" 2>/dev/null && echo "[start_dx] Sent SIGTERM to Python ($PYTHON_PID)"
    [[ -n "$OCAML_PID" ]]  && kill "$OCAML_PID"  2>/dev/null && echo "[start_dx] Sent SIGTERM to OCaml ($OCAML_PID)"
    # Wait for graceful exit (5s timeout)
    for pid in $PYTHON_PID $OCAML_PID; do
        [[ -n "$pid" ]] && timeout 5 tail --pid="$pid" -f /dev/null 2>/dev/null || true
    done
    echo "[start_dx] Stopped."
}
trap cleanup EXIT INT TERM

# ── Setup ────────────────────────────────────────────
echo "[start_dx] Creating IPC directory: $IPC_DIR"
mkdir -p "$IPC_DIR"
mkdir -p "$OCAML_DIR/data" "$OCAML_DIR/models/deep_hedge"

# ── Build OCaml (if needed) ──────────────────────────
echo "[start_dx] Building OCaml sibyl-dx..."
cd "$OCAML_DIR"
eval "$(opam env)" 2>/dev/null || true
dune build 2>&1 | tail -3
cd "$PROJECT_DIR"

# ── Start OCaml DX ───────────────────────────────────
echo "[start_dx] Starting OCaml: dune exec bin/main.exe -- paper -config $OCAML_CONFIG"
cd "$OCAML_DIR"
dune exec bin/main.exe -- paper -config "$OCAML_CONFIG" &
OCAML_PID=$!
cd "$PROJECT_DIR"
echo "[start_dx] OCaml PID: $OCAML_PID"

# Give OCaml a moment to create IPC files
sleep 2

# ── Start Python Sibyl ───────────────────────────────
echo "[start_dx] Starting Python: sibyl run --paper --config $PYTHON_CONFIG --domain crypto"
uv run sibyl run --paper --config "$PYTHON_CONFIG" --domain crypto --yes &
PYTHON_PID=$!
echo "[start_dx] Python PID: $PYTHON_PID"

# ── Monitor both processes ───────────────────────────
echo "[start_dx] Both processes running. IPC dir: $IPC_DIR"
echo "[start_dx] Press Ctrl+C to stop both."

# Wait for either to exit
while true; do
    if ! kill -0 "$OCAML_PID" 2>/dev/null; then
        wait "$OCAML_PID" 2>/dev/null
        rc=$?
        echo "[start_dx] OCaml exited (rc=$rc)"
        break
    fi
    if ! kill -0 "$PYTHON_PID" 2>/dev/null; then
        wait "$PYTHON_PID" 2>/dev/null
        rc=$?
        echo "[start_dx] Python exited (rc=$rc)"
        break
    fi
    sleep 5
    # Print IPC status
    if [[ -f "$IPC_DIR/heartbeat.json" ]]; then
        echo "[start_dx] $(date +%H:%M:%S) IPC: $(ls "$IPC_DIR"/*.json 2>/dev/null | wc -l) files"
    fi
done
