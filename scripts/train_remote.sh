#!/usr/bin/env bash
# train_remote.sh — Crypto v15a/v15b training on AMD ROCm GPU machine
#
# Usage:
#   bash scripts/train_remote.sh                  # Full training
#   bash scripts/train_remote.sh --dry-run        # Validate setup only
#   bash scripts/train_remote.sh --phase 2        # Resume from phase 2
#   bash scripts/train_remote.sh --v15b-only      # Skip v15a, train v15b only
#
# Expected environment:
#   - AMD GPU with ROCm installed
#   - PyTorch with ROCm support (pip install torch --index-url https://download.pytorch.org/whl/rocm6.4)
#   - Sibyl installed: cd ~/sibyl && uv pip install -e ".[all]"
#   - Crypto data in data/crypto/ (parquet files)
#
# Training sequence:
#   Phase 1: XGBoost base models (CPU, ~5min each)
#   Phase 2: DL experts for v15a — outcome mode (GPU, ~30-60min each, sequential)
#   Phase 3: DL experts for v15b — edge_residual mode (GPU, same)
#   Phase 4: Comparison report
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

LOG_DIR="logs"
mkdir -p "$LOG_DIR"
LOGFILE="$LOG_DIR/train_remote_$(date +%Y%m%d_%H%M%S).log"

# Parse args
DRY_RUN=false
START_PHASE=1
V15B_ONLY=false
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=true ;;
        --phase) shift_next=true ;;
        --v15b-only) V15B_ONLY=true; START_PHASE=3 ;;
        *)
            if [[ "${shift_next:-false}" == "true" ]]; then
                START_PHASE="$arg"
                shift_next=false
            fi
            ;;
    esac
done

# Logging helpers
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOGFILE"; }
log_section() { echo "" | tee -a "$LOGFILE"; log "============================================================"; log "$*"; log "============================================================"; }
timer_start() { TIMER_START=$(date +%s); }
timer_end() { local elapsed=$(( $(date +%s) - TIMER_START )); log "  Duration: ${elapsed}s ($(( elapsed / 60 ))m $(( elapsed % 60 ))s)"; }

log_section "Sibyl Remote Training — $(date)"
log "Project dir: $PROJECT_DIR"
log "Log file: $LOGFILE"
log "Dry run: $DRY_RUN"
log "Start phase: $START_PHASE"

# ── Environment validation ──────────────────────────────────────────
log_section "Phase 0: Environment Validation"

# Resolve Python — prefer venv (has ROCm torch), fall back to uv run
VENV_PYTHON="$PROJECT_DIR/.venv/bin/python"
VENV_SIBYL="$PROJECT_DIR/.venv/bin/sibyl"
if [[ -x "$VENV_PYTHON" ]]; then
    PYTHON="$VENV_PYTHON"
    SIBYL="$VENV_SIBYL"
    log "Using venv Python: $PYTHON"
else
    PYTHON="uv run python"
    SIBYL="uv run sibyl"
    log "Using uv run (venv not found)"
fi

# Check PyTorch + ROCm
# ROCm's libdrm prints harmless warnings to stderr — suppress them.
set +e
TORCH_VER=$($PYTHON -c 'import torch; print(torch.__version__)' 2>/dev/null)
torch_rc=$?
set -e
if [[ $torch_rc -ne 0 || -z "$TORCH_VER" ]]; then
    log "ERROR: PyTorch import failed (rc=$torch_rc, ver='$TORCH_VER')"
    log "  Install: uv pip install torch --index-url https://download.pytorch.org/whl/rocm6.4"
    exit 1
fi
log "PyTorch: $TORCH_VER"

set +e
GPU_AVAILABLE=$($PYTHON -c 'import torch; print("yes" if torch.cuda.is_available() else "no")' 2>/dev/null)
set -e
log "GPU available: ${GPU_AVAILABLE:-unknown}"
if [[ "$GPU_AVAILABLE" != "yes" ]]; then
    log "WARNING: No GPU detected. DL experts will fall back to CPU (very slow)."
fi

# Check data directory
CRYPTO_DATA="data/crypto"
N_PARQUET=$(find "$CRYPTO_DATA" -name "*.parquet" 2>/dev/null | wc -l)
log "Crypto data: $N_PARQUET parquet files in $CRYPTO_DATA"
if [[ "$N_PARQUET" -lt 5 ]]; then
    log "ERROR: Insufficient data files. Expected BTC/ETH OHLCV + derivatives."
    exit 1
fi

# Check sibyl CLI
$SIBYL --help >/dev/null 2>&1 || { log "ERROR: sibyl CLI not available"; exit 1; }
log "sibyl CLI: OK"

if $DRY_RUN; then
    log_section "DRY RUN COMPLETE — environment validated"
    log "To run full training: bash scripts/train_remote.sh"
    exit 0
fi

# ── ROCm environment setup ──────────────────────────────────────────
# Uncomment if your GPU needs GFX version override (e.g., gfx1100 → gfx1030)
# export HSA_OVERRIDE_GFX_VERSION=11.0.0

# Limit GPU memory to leave room for system (optional)
# export PYTORCH_HIP_ALLOC_CONF=max_split_size_mb:512

# Common training flags for both modes
# --pbo: Probability of Backtest Overfit (CPCV)
# --consensus: Multi-model rank-based feature selection
# --nan-filter: Pre-filter sparse features
# --pretrain: MAE self-supervised pretraining
# --sample-uniqueness: De Prado AFML overlap weights
COMMON_DL_FLAGS="--tft --chronos --neural-regime --itransformer --patch-tst --mamba --kan --wavenet --diffusion --transformer-xl --fincast --gnn"
COMMON_QUALITY_FLAGS="--pbo --consensus --nan-filter --pretrain --sample-uniqueness"

# ── Phase 1: XGBoost Base Models ────────────────────────────────────
if [[ "$START_PHASE" -le 1 ]]; then
    log_section "Phase 1: XGBoost Base Models (CPU)"

    if [[ "$V15B_ONLY" == "false" ]]; then
        log "Training crypto v15a (outcome mode)..."
        timer_start
        $SIBYL train crypto \
            --target-mode outcome \
            --output models/crypto_v15a \
            --data-dir "$CRYPTO_DATA" \
            $COMMON_QUALITY_FLAGS \
            2>&1 | tee -a "$LOGFILE" || { log "ERROR: v15a XGBoost training failed"; exit 1; }
        timer_end
        log "v15a XGBoost base complete"
    fi

    log "Training crypto v15b (edge_residual mode)..."
    timer_start
    $SIBYL train crypto \
        --target-mode edge_residual \
        --output models/crypto_v15b \
        --data-dir "$CRYPTO_DATA" \
        $COMMON_QUALITY_FLAGS \
        2>&1 | tee -a "$LOGFILE" || { log "ERROR: v15b XGBoost training failed"; exit 1; }
    timer_end
    log "v15b XGBoost base complete"
fi

# ── Phase 2: DL Experts for v15a (outcome) ──────────────────────────
if [[ "$START_PHASE" -le 2 && "$V15B_ONLY" == "false" ]]; then
    log_section "Phase 2: DL Experts for v15a (outcome mode, GPU)"

    # Train all 12 DL experts — the CLI trains XGBoost + all selected experts in one pass.
    # Since Phase 1 already trained the XGBoost base, we re-run with DL flags.
    # The trainer will detect existing XGBoost artifacts and skip re-training the base.
    log "Training v15a with all 12 DL experts..."
    timer_start
    $SIBYL train crypto \
        --target-mode outcome \
        --output models/crypto_v15a \
        --data-dir "$CRYPTO_DATA" \
        $COMMON_QUALITY_FLAGS \
        $COMMON_DL_FLAGS \
        2>&1 | tee -a "$LOGFILE" || { log "ERROR: v15a DL expert training failed"; exit 1; }
    timer_end
    log "v15a DL experts complete"

    # List trained artifacts
    log "v15a artifacts:"
    ls -la models/crypto_v15a/ 2>/dev/null | tee -a "$LOGFILE"
    for expert_dir in models/crypto_v15a/*/; do
        if [[ -d "$expert_dir" ]]; then
            log "  $(basename "$expert_dir"): $(du -sh "$expert_dir" | cut -f1)"
        fi
    done
fi

# ── Phase 3: DL Experts for v15b (edge_residual) ────────────────────
if [[ "$START_PHASE" -le 3 ]]; then
    log_section "Phase 3: DL Experts for v15b (edge_residual mode, GPU)"

    log "Training v15b with all 12 DL experts..."
    timer_start
    $SIBYL train crypto \
        --target-mode edge_residual \
        --output models/crypto_v15b \
        --data-dir "$CRYPTO_DATA" \
        $COMMON_QUALITY_FLAGS \
        $COMMON_DL_FLAGS \
        2>&1 | tee -a "$LOGFILE" || { log "ERROR: v15b DL expert training failed"; exit 1; }
    timer_end
    log "v15b DL experts complete"

    log "v15b artifacts:"
    ls -la models/crypto_v15b/ 2>/dev/null | tee -a "$LOGFILE"
    for expert_dir in models/crypto_v15b/*/; do
        if [[ -d "$expert_dir" ]]; then
            log "  $(basename "$expert_dir"): $(du -sh "$expert_dir" | cut -f1)"
        fi
    done
fi

# ── Phase 4: Comparison Report ───────────────────────────────────────
log_section "Phase 4: Comparison Report"

$PYTHON << 'PYEOF'
import json, os, sys

models = {}
for v in ['crypto_v11', 'crypto_v14', 'crypto_v15a', 'crypto_v15b']:
    metrics_path = f'models/{v}/metrics.json'
    if os.path.exists(metrics_path):
        with open(metrics_path) as f:
            models[v] = json.load(f)
    else:
        print(f"  {v}: no metrics.json found (skipped)")

if not models:
    print("No trained models found for comparison.")
    sys.exit(0)

print("\n" + "=" * 70)
print(f"{'Model':<18} {'Accuracy':>10} {'AUC':>8} {'Brier':>8} {'PBO':>8} {'Features':>10}")
print("-" * 70)

for name, m in sorted(models.items()):
    acc = m.get('accuracy', m.get('val_accuracy', 'N/A'))
    auc = m.get('auc', m.get('val_auc', 'N/A'))
    brier = m.get('brier', m.get('val_brier', 'N/A'))
    pbo = m.get('pbo', 'N/A')
    nf = m.get('n_features', m.get('n_features_selected', 'N/A'))

    acc_s = f"{acc:.4f}" if isinstance(acc, (int, float)) else acc
    auc_s = f"{auc:.4f}" if isinstance(auc, (int, float)) else auc
    brier_s = f"{brier:.4f}" if isinstance(brier, (int, float)) else brier
    pbo_s = f"{pbo:.3f}" if isinstance(pbo, (int, float)) else pbo
    nf_s = str(nf)

    print(f"{name:<18} {acc_s:>10} {auc_s:>8} {brier_s:>8} {pbo_s:>8} {nf_s:>10}")

print("=" * 70)

# DL expert artifact check
for v in ['crypto_v15a', 'crypto_v15b']:
    vdir = f'models/{v}'
    if os.path.isdir(vdir):
        experts = [d for d in os.listdir(vdir) if os.path.isdir(os.path.join(vdir, d))]
        print(f"\n{v} DL experts ({len(experts)}): {', '.join(sorted(experts))}")

# Winner recommendation
if 'crypto_v15a' in models and 'crypto_v15b' in models:
    a = models['crypto_v15a']
    b = models['crypto_v15b']
    a_auc = a.get('auc', a.get('val_auc', 0))
    b_auc = b.get('auc', b.get('val_auc', 0))
    winner = 'v15a (outcome)' if a_auc >= b_auc else 'v15b (edge_residual)'
    print(f"\nRecommendation: {winner} has higher AUC ({max(a_auc, b_auc):.4f})")
PYEOF

log_section "Training Complete — $(date)"
log "Results in: models/crypto_v15a/ and models/crypto_v15b/"
log "Full log: $LOGFILE"

# Notify via tmux if running in a tmux session
if [[ -n "${TMUX:-}" ]]; then
    tmux display-message "Sibyl training complete! Check $LOGFILE"
fi

echo ""
echo "Next steps:"
echo "  1. Review metrics: cat $LOGFILE | grep -A5 'Comparison Report'"
echo "  2. Register winner: sibyl model register crypto_v15a  (or v15b)"
echo "  3. Sync back: scp -r models/crypto_v15{a,b}/ local:~/sibyl/models/"
