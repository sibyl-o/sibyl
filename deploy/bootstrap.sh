#!/usr/bin/env bash
# First-time setup for the Sibyl production mini PC.
# Run as root on a fresh Arch Linux install.
#
# Usage: sudo ./bootstrap.sh
set -euo pipefail

SIBYL_HOME="/opt/sibyl"
SIBYL_USER="sibyl"

log() { echo "==> $*"; }
warn() { echo "WARNING: $*"; }

if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: Run this script as root (sudo ./bootstrap.sh)"
    exit 1
fi

# -------------------------------------------------------------------
# Step 1: System packages
# -------------------------------------------------------------------
log "Installing system packages..."
pacman -Sy --needed --noconfirm \
    git openssh postgresql r ufw \
    base-devel gcc-fortran \
    python-systemd \
    libxml2 openssl curl

# -------------------------------------------------------------------
# Step 2: Install uv (Python package manager)
# -------------------------------------------------------------------
if ! command -v uv &>/dev/null; then
    log "Installing uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
else
    log "uv already installed"
fi

# -------------------------------------------------------------------
# Step 3: Install R packages
# -------------------------------------------------------------------
log "Installing R packages..."
Rscript -e '
    pkgs <- c("nflreadr", "nflfastR", "dplyr", "DBI", "RPostgres")
    missing <- pkgs[!pkgs %in% installed.packages()[,"Package"]]
    if (length(missing) > 0) {
        install.packages(missing, repos = "https://cloud.r-project.org")
    }
    cat("R packages OK:", paste(pkgs, collapse = ", "), "\n")
'

# -------------------------------------------------------------------
# Step 4: Create sibyl system user
# -------------------------------------------------------------------
if ! id "$SIBYL_USER" &>/dev/null; then
    log "Creating system user: $SIBYL_USER"
    useradd --system --home-dir "$SIBYL_HOME" --create-home \
        --shell /usr/bin/nologin "$SIBYL_USER"
else
    log "User $SIBYL_USER already exists"
fi

# -------------------------------------------------------------------
# Step 5: Directory structure
# -------------------------------------------------------------------
log "Creating directory structure..."
mkdir -p \
    "$SIBYL_HOME/releases" \
    "$SIBYL_HOME/shared/models/game_outcome_v2" \
    "$SIBYL_HOME/shared/logs" \
    "$SIBYL_HOME/shared/state" \
    "$SIBYL_HOME/scripts"

# Copy helper scripts
cp deploy/scripts/ingest-odds-smart.sh "$SIBYL_HOME/scripts/"
cp deploy/rollback.sh "$SIBYL_HOME/"
chmod +x "$SIBYL_HOME/scripts/"* "$SIBYL_HOME/rollback.sh"

chown -R "$SIBYL_USER:$SIBYL_USER" "$SIBYL_HOME"

# -------------------------------------------------------------------
# Step 6: Bare git repo
# -------------------------------------------------------------------
REPO_DIR="$SIBYL_HOME/repo.git"
if [ ! -d "$REPO_DIR" ]; then
    log "Initializing bare git repo at $REPO_DIR"
    sudo -u "$SIBYL_USER" git init --bare "$REPO_DIR"
    cp deploy/post-receive "$REPO_DIR/hooks/post-receive"
    chmod +x "$REPO_DIR/hooks/post-receive"
    chown "$SIBYL_USER:$SIBYL_USER" "$REPO_DIR/hooks/post-receive"
else
    log "Git repo already exists at $REPO_DIR"
    # Update hook anyway
    cp deploy/post-receive "$REPO_DIR/hooks/post-receive"
    chmod +x "$REPO_DIR/hooks/post-receive"
    chown "$SIBYL_USER:$SIBYL_USER" "$REPO_DIR/hooks/post-receive"
fi

# -------------------------------------------------------------------
# Step 7: PostgreSQL setup
# -------------------------------------------------------------------
log "Setting up PostgreSQL..."

# Initialize if needed
if [ ! -d /var/lib/postgres/data/base ]; then
    sudo -u postgres initdb -D /var/lib/postgres/data
fi

systemctl enable --now postgresql

# Create role and database (idempotent)
DB_PASSWORD=${DB_PASSWORD:-$(openssl rand -base64 32)}
sudo -u postgres psql -tc "SELECT 1 FROM pg_roles WHERE rolname='$SIBYL_USER'" | grep -q 1 || \
    sudo -u postgres psql -c "CREATE ROLE $SIBYL_USER WITH LOGIN PASSWORD '${DB_PASSWORD//\'/\'\'}';"
sudo -u postgres psql -tc "SELECT 1 FROM pg_database WHERE datname='sibyl'" | grep -q 1 || \
    sudo -u postgres psql -c "CREATE DATABASE sibyl OWNER $SIBYL_USER;"

log "Generated DB password (save this): $DB_PASSWORD"

# Apply tuning (copy, don't overwrite main config)
if [ -f deploy/postgresql-sibyl.conf ]; then
    cp deploy/postgresql-sibyl.conf /var/lib/postgres/data/conf.d/ 2>/dev/null || {
        mkdir -p /var/lib/postgres/data/conf.d
        cp deploy/postgresql-sibyl.conf /var/lib/postgres/data/conf.d/
        # Ensure include_dir is set
        grep -q "include_dir = 'conf.d'" /var/lib/postgres/data/postgresql.conf || \
            echo "include_dir = 'conf.d'" >> /var/lib/postgres/data/postgresql.conf
    }
    log "PostgreSQL tuning config installed"
fi

# Kernel params for huge pages
if [ -f deploy/sysctl-postgresql.conf ]; then
    cp deploy/sysctl-postgresql.conf /etc/sysctl.d/90-postgresql.conf
    sysctl --load=/etc/sysctl.d/90-postgresql.conf || warn "sysctl load failed (apply after reboot)"
fi

systemctl restart postgresql

# Initialize database schemas
for schema_file in src/sibyl/domains/mlb/schema.sql src/sibyl/domains/nhl/schema.sql; do
    if [ -f "$schema_file" ]; then
        sudo -u "$SIBYL_USER" psql sibyl < "$schema_file" || true
    fi
done
log "Database schemas initialized"

# -------------------------------------------------------------------
# Step 8: /etc/sibyl/ secrets directory
# -------------------------------------------------------------------
log "Creating /etc/sibyl/..."
mkdir -p /etc/sibyl
chown root:"$SIBYL_USER" /etc/sibyl
chmod 750 /etc/sibyl

if [ ! -f /etc/sibyl/env ]; then
    cat > /etc/sibyl/env <<ENVEOF
# Sibyl secrets — edit these values before starting the trader
DB_HOST=localhost
DB_PORT=5432
DB_NAME=sibyl
DB_USER=sibyl
DB_PASSWORD=${DB_PASSWORD}
ODDS_API_KEY=
KALSHI_KEY_ID=
KALSHI_PRIVATE_KEY=/etc/sibyl/kalshi.pem
POLYMARKET_API_KEY=
POLYMARKET_API_SECRET=
POLYMARKET_PASSPHRASE=
POLYMARKET_ADDRESS=
ANTHROPIC_API_KEY=
FRED_API_KEY=
ENVEOF
    chmod 640 /etc/sibyl/env
    chown root:"$SIBYL_USER" /etc/sibyl/env
    warn "Edit /etc/sibyl/env with real credentials before starting"
fi

if [ ! -f /etc/sibyl/config.toml ]; then
    cp deploy/config.prod.toml /etc/sibyl/config.toml
    chown root:"$SIBYL_USER" /etc/sibyl/config.toml
    chmod 640 /etc/sibyl/config.toml
    log "Production config template installed"
fi

# Paper trading config templates (adjust domains/model_dir per deployment)
#
# paper_mlb is deliberately NOT installed. Its config pins
# `model_dir = "models/mlb_20260712"` — an artifact whose production status was
# REVOKED 2026-08-08 after failing its pre-registered ADR-025 look-1 verdict on
# both legs. The live book keeps that pin on purpose, because `@production`
# resolves to None for MLB and would crash-loop a daemon with ten open positions
# that still has to settle them. A FRESH host has no such book to protect, so
# installing the pin there would hand a new deployment a deprecated model and
# call it a template. Restore this entry when a successor promotes.
for cfg in paper_crypto paper_economics paper_weather; do
    if [ -f "configs/${cfg}.toml" ]; then
        cp "configs/${cfg}.toml" "/etc/sibyl/${cfg}.toml"
        chown "$SIBYL_USER":"$SIBYL_USER" "/etc/sibyl/${cfg}.toml"
        chmod 640 "/etc/sibyl/${cfg}.toml"
    fi
done
log "Paper trading config templates installed"

# -------------------------------------------------------------------
# Step 9: systemd units
# -------------------------------------------------------------------
log "Installing systemd units..."
cp deploy/systemd/sibyl-*.service deploy/systemd/sibyl-*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable sibyl-trader.service
systemctl enable sibyl-ingest-news.timer
systemctl enable sibyl-ingest-odds.timer
systemctl enable sibyl-train.timer
log "systemd units installed and enabled"

# -------------------------------------------------------------------
# Step 10: Firewall
# -------------------------------------------------------------------
log "Configuring firewall..."
ufw default deny incoming
ufw default allow outgoing
ufw allow from 192.168.0.0/16 to any port 22 proto tcp comment "SSH from LAN"
ufw --force enable
log "Firewall enabled (SSH from LAN only)"

# -------------------------------------------------------------------
# Step 11: SSH hardening
# -------------------------------------------------------------------
log "Hardening SSH..."
sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config
sed -i 's/^#\?PermitRootLogin.*/PermitRootLogin no/' /etc/ssh/sshd_config
systemctl restart sshd

# -------------------------------------------------------------------
# Step 12: Sudoers for sibyl user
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
echo "  Sibyl bootstrap complete!"
echo "============================================="
echo ""
echo "Next steps:"
echo "  1. Edit /etc/sibyl/env with real credentials"
echo "  2. Change the PostgreSQL password:"
echo "     sudo -u postgres psql -c \"ALTER ROLE sibyl PASSWORD 'new-password';\""
echo "  3. Set up SSH key for deploy user:"
echo "     sudo -u sibyl mkdir -p $SIBYL_HOME/.ssh"
echo "     # Copy your public key into $SIBYL_HOME/.ssh/authorized_keys"
echo "  4. From your laptop:"
echo "     git remote add prod sibyl@minipc:/opt/sibyl/repo.git"
echo "     git push prod main"
echo ""
