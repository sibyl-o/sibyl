#!/usr/bin/env bash
# T2.2 — Remote dev env setup for GMK NucBox.
#
# Installs:
#   1. Tailscale (requires sudo; WireGuard mesh VPN — replaces exposing SSH)
#   2. Default tmux session 'sibyl' (systemd user unit auto-starts on boot)
#   3. code-server (optional — VS Code in browser; systemd user unit)
#
# Idempotent — safe to re-run. Each phase gates on existing install.
#
# Run from the sibyl user on GMK:
#   bash scripts/gmk_remote_dev_setup.sh [--skip-tailscale] [--skip-codeserver]
#
# Manual step after: run `sudo tailscale up --ssh` (first time only) and
# complete the auth flow in your browser. After that, `ssh sibyl@gmk` works
# from any Tailscale node — no port-forward, no exposed SSH.

set -euo pipefail

SKIP_TAILSCALE=0
SKIP_CODESERVER=0
for arg in "$@"; do
    case "$arg" in
        --skip-tailscale) SKIP_TAILSCALE=1 ;;
        --skip-codeserver) SKIP_CODESERVER=1 ;;
        *) echo "unknown arg: $arg" >&2 ; exit 2 ;;
    esac
done

log() { printf '[%s] %s\n' "$(date -Iseconds)" "$*"; }

# ---------------------------------------------------------------------------
# Phase 1: Tailscale
# ---------------------------------------------------------------------------
install_tailscale() {
    if command -v tailscale >/dev/null 2>&1; then
        log "tailscale already installed ($(tailscale version | head -1))"
        return 0
    fi
    log "installing tailscale via official script (requires sudo)"
    curl -fsSL https://tailscale.com/install.sh | sudo sh
    log "tailscale installed. Next: run 'sudo tailscale up --ssh' and complete browser auth."
}

# ---------------------------------------------------------------------------
# Phase 2: tmux default session
# ---------------------------------------------------------------------------
install_tmux_session() {
    if ! command -v tmux >/dev/null 2>&1; then
        log "installing tmux"
        sudo apt-get update -qq && sudo apt-get install -y -qq tmux
    fi
    log "tmux ready"

    local unit_dir="${HOME}/.config/systemd/user"
    local unit_file="${unit_dir}/sibyl-tmux.service"
    mkdir -p "${unit_dir}"

    # Link from the repo-managed systemd unit (idempotent)
    if [[ ! -L "${unit_file}" ]]; then
        ln -sf "${HOME}/sibyl/deploy/systemd/sibyl-tmux.service" "${unit_file}"
        log "linked sibyl-tmux.service"
    fi

    systemctl --user daemon-reload
    systemctl --user enable --now sibyl-tmux.service
    log "sibyl-tmux.service enabled. Attach with: tmux attach -t sibyl"
}

# ---------------------------------------------------------------------------
# Phase 3: code-server (optional; VS Code in browser)
# ---------------------------------------------------------------------------
install_code_server() {
    if command -v code-server >/dev/null 2>&1; then
        log "code-server already installed"
    else
        log "installing code-server"
        curl -fsSL https://code-server.dev/install.sh | sh
    fi

    local unit_dir="${HOME}/.config/systemd/user"
    local unit_file="${unit_dir}/sibyl-codeserver.service"
    mkdir -p "${unit_dir}"

    if [[ ! -L "${unit_file}" ]]; then
        ln -sf "${HOME}/sibyl/deploy/systemd/sibyl-codeserver.service" "${unit_file}"
        log "linked sibyl-codeserver.service"
    fi

    # Seed auth password if config missing
    local cfg="${HOME}/.config/code-server/config.yaml"
    if [[ ! -f "${cfg}" ]]; then
        mkdir -p "$(dirname "${cfg}")"
        local pw
        pw="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
        cat > "${cfg}" <<EOF
bind-addr: 127.0.0.1:8443
auth: password
password: ${pw}
cert: false
EOF
        chmod 0600 "${cfg}"
        log "code-server config written: ${cfg}"
        log "initial password: ${pw}  (stored in ${cfg})"
    fi

    systemctl --user daemon-reload
    systemctl --user enable --now sibyl-codeserver.service
    log "code-server running at http://127.0.0.1:8443 (expose via Tailscale: https://gmk:8443)"
}

# ---------------------------------------------------------------------------
main() {
    log "=== GMK remote dev setup (T2.2) ==="
    [[ ${SKIP_TAILSCALE} -eq 0 ]] && install_tailscale || log "skipping tailscale"
    install_tmux_session
    [[ ${SKIP_CODESERVER} -eq 0 ]] && install_code_server || log "skipping code-server"
    log "=== done ==="
    log ""
    log "Next:"
    log "  1. sudo tailscale up --ssh  (one-time browser auth)"
    log "  2. From any Tailscale node: ssh sibyl@gmk"
    log "  3. Attach dev session: tmux attach -t sibyl"
    if [[ ${SKIP_CODESERVER} -eq 0 ]]; then
        log "  4. Browser IDE: https://gmk:8443 (tailscale magic DNS)"
    fi
}

main "$@"
