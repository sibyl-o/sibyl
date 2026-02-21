#!/usr/bin/env bash
# First-time setup for crypto-only paper trading on mini PC.
# No PostgreSQL, no R, no NFL ingestion services.
# Designed for Debian 12 (bookworm) — set and forget.
#
# Usage: sudo ./bootstrap-crypto-debian.sh
set -euo pipefail

SIBYL_HOME="/opt/sibyl"
SIBYL_USER="sibyl"

log() { echo "==> $*"; }
warn() { echo "WARNING: $*"; }

if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: Run this script as root (sudo ./bootstrap-crypto-debian.sh)"
    exit 1
fi

# -------------------------------------------------------------------
# Step 1: System packages (minimal — no postgresql, r, gcc-fortran)
# -------------------------------------------------------------------
log "Installing system packages..."
apt-get update
apt-get install -y --no-install-recommends \
    git openssh-server ufw \
    build-essential \
    libsystemd-dev \
    libxml2-dev libssl-dev curl ca-certificates

# -------------------------------------------------------------------
# Step 2: Unattended security upgrades (set and forget)
# -------------------------------------------------------------------
log "Configuring unattended upgrades..."
apt-get install -y --no-install-recommends unattended-upgrades apt-listchanges
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'APTEOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
APTEOF
cat > /etc/apt/apt.conf.d/50unattended-upgrades <<'APTEOF'
Unattended-Upgrade::Origins-Pattern {
    "origin=Debian,codename=${distro_codename},label=Debian";
    "origin=Debian,codename=${distro_codename},label=Debian-Security";
    "origin=Debian,codename=${distro_codename}-security,label=Debian-Security";
};
Unattended-Upgrade::AutoFixInterruptedDpkg "true";
Unattended-Upgrade::Remove-Unused-Kernel-Packages "true";
Unattended-Upgrade::Remove-Unused-Dependencies "true";
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "04:00";
APTEOF
log "Unattended upgrades configured (security only, auto-reboot at 04:00)"

# -------------------------------------------------------------------
# Step 3: Install uv (Python package manager)
# -------------------------------------------------------------------
if ! command -v uv &>/dev/null; then
    log "Installing uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    # Make uv available system-wide
    if [ -f /root/.local/bin/uv ]; then
        ln -sf /root/.local/bin/uv /usr/local/bin/uv
        ln -sf /root/.local/bin/uvx /usr/local/bin/uvx
    fi
else
    log "uv already installed"
fi

# -------------------------------------------------------------------
# Step 4: Create sibyl system user
# -------------------------------------------------------------------
if ! id "$SIBYL_USER" &>/dev/null; then
    log "Creating system user: $SIBYL_USER"
    useradd --system --home-dir "$SIBYL_HOME" --create-home \
        --shell /usr/sbin/nologin "$SIBYL_USER"
else
    log "User $SIBYL_USER already exists"
fi

# -------------------------------------------------------------------
# Step 5: Directory structure
# -------------------------------------------------------------------
log "Creating directory structure..."
mkdir -p \
    "$SIBYL_HOME/releases" \
    "$SIBYL_HOME/shared/models/crypto_v6" \
    "$SIBYL_HOME/shared/logs" \
    "$SIBYL_HOME/shared/state" \
    "$SIBYL_HOME/shared/data" \
    "$SIBYL_HOME/scripts"

# Copy helper scripts
cp deploy/rollback.sh "$SIBYL_HOME/"
chmod +x "$SIBYL_HOME/rollback.sh"

chown -R "$SIBYL_USER:$SIBYL_USER" "$SIBYL_HOME"

# -------------------------------------------------------------------
# Step 6: Bare git repo
# -------------------------------------------------------------------
REPO_DIR="$SIBYL_HOME/repo.git"
if [ ! -d "$REPO_DIR" ]; then
    log "Initializing bare git repo at $REPO_DIR"
    sudo -u "$SIBYL_USER" git init --bare "$REPO_DIR"
fi
# Always update hook
cp deploy/post-receive "$REPO_DIR/hooks/post-receive"
chmod +x "$REPO_DIR/hooks/post-receive"
chown "$SIBYL_USER:$SIBYL_USER" "$REPO_DIR/hooks/post-receive"

# -------------------------------------------------------------------
# Step 7: /etc/sibyl/ secrets directory
# -------------------------------------------------------------------
log "Creating /etc/sibyl/..."
mkdir -p /etc/sibyl
chown root:"$SIBYL_USER" /etc/sibyl
chmod 750 /etc/sibyl

if [ ! -f /etc/sibyl/env ]; then
    cat > /etc/sibyl/env <<'ENVEOF'
# Sibyl secrets — edit these values before starting the trader
KALSHI_KEY_ID=
KALSHI_PRIVATE_KEY_PATH=/etc/sibyl/kalshi.pem
POLYMARKET_API_KEY=
POLYMARKET_API_SECRET=
POLYMARKET_PASSPHRASE=
POLYMARKET_ADDRESS=
FRED_API_KEY=
ENVEOF
    chmod 640 /etc/sibyl/env
    chown root:"$SIBYL_USER" /etc/sibyl/env
    warn "Edit /etc/sibyl/env with real credentials before starting"
fi

if [ ! -f /etc/sibyl/config.toml ]; then
    cp deploy/config.paper-crypto.toml /etc/sibyl/config.toml
    chown root:"$SIBYL_USER" /etc/sibyl/config.toml
    chmod 640 /etc/sibyl/config.toml
    log "Crypto paper trading config installed"
fi

# -------------------------------------------------------------------
# Step 8: systemd units (trader only — no ingestion timers)
# -------------------------------------------------------------------
log "Installing systemd units..."
cp deploy/systemd/sibyl-trader-debian.service /etc/systemd/system/sibyl-trader.service
systemctl daemon-reload
systemctl enable sibyl-trader.service
log "sibyl-trader.service installed and enabled"

# -------------------------------------------------------------------
# Step 9: Firewall
# -------------------------------------------------------------------
log "Configuring firewall..."
ufw default deny incoming
ufw default allow outgoing
ufw allow from 192.168.0.0/16 to any port 22 proto tcp comment "SSH from LAN"
ufw --force enable
log "Firewall enabled (SSH from LAN only)"

# -------------------------------------------------------------------
# Step 10: SSH hardening
# -------------------------------------------------------------------
log "Hardening SSH..."
sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config
sed -i 's/^#\?PermitRootLogin.*/PermitRootLogin no/' /etc/ssh/sshd_config
systemctl restart sshd

# -------------------------------------------------------------------
# Step 11: Sudoers for sibyl user
# -------------------------------------------------------------------
log "Installing sudoers rules..."
cp deploy/sudoers-sibyl /etc/sudoers.d/sibyl
chmod 440 /etc/sudoers.d/sibyl
visudo --check --file=/etc/sudoers.d/sibyl || {
    rm /etc/sudoers.d/sibyl
    warn "Sudoers file failed validation — removed"
}

# -------------------------------------------------------------------
# Done
# -------------------------------------------------------------------
echo ""
echo "============================================="
echo "  Sibyl crypto paper trading bootstrap complete!"
echo "  Debian 12 — set and forget"
echo "============================================="
echo ""
echo "What's configured:"
echo "  - Unattended security upgrades (auto-reboot at 04:00)"
echo "  - Firewall: SSH from LAN only"
echo "  - SSH: key-only auth, no root login"
echo "  - systemd: sibyl-trader enabled (starts on boot)"
echo ""
echo "Next steps:"
echo "  1. Edit /etc/sibyl/env with FRED_API_KEY"
echo "     (Kalshi creds optional for paper trading)"
echo "  2. Set up SSH key for deploy:"
echo "     sudo -u sibyl mkdir -p $SIBYL_HOME/.ssh"
echo "     echo 'your-public-key' | sudo tee $SIBYL_HOME/.ssh/authorized_keys"
echo "     sudo chown -R sibyl:sibyl $SIBYL_HOME/.ssh"
echo "     sudo chmod 700 $SIBYL_HOME/.ssh"
echo "     sudo chmod 600 $SIBYL_HOME/.ssh/authorized_keys"
echo "  3. From your laptop:"
echo "     git remote add prod sibyl@minipc:/opt/sibyl/repo.git"
echo "     git push prod main"
echo ""
