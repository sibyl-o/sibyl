#!/usr/bin/env bash
# Install the Sibyl GDM session pin: ensure Sway is the default and
# survives GDM/Wayland package upgrades.
#
# Three layers (all idempotent — re-running just re-applies):
#
#   1. /etc/gdm3/custom.conf gets `[daemon] DefaultSession=sway.desktop`
#      so GDM picks Sway regardless of the AccountsService preference.
#   2. /var/lib/AccountsService/users/<USER> gets BOTH `Session=sway`
#      AND `XSession=sway` so any fallback path (X11 vs Wayland)
#      still lands on Sway.
#   3. Validation: /usr/share/wayland-sessions/sway.desktop must
#      exist — otherwise GDM's DefaultSession is a dead link and the
#      operator gets a generic Gnome session. Script aborts loudly
#      if missing.
#
# Why this exists: 2026-05-23 unattended-upgrades round pulled gdm3 +
# libwayland updates that reset the operator's session preference,
# dropping them into Gnome on X11. The apt blacklist (PR #410) prevents
# the upgrade from auto-firing, but the GDM custom.conf provides the
# second safety net in case an operator runs `apt upgrade gdm3`
# explicitly.
#
# Run on gmk as the sibyl user:
#   cd /home/sibyl/sibyl && sudo bash scripts/install_gdm_session_pin.sh
#
# Optional: pass a target username (default: sibyl).
#   sudo bash scripts/install_gdm_session_pin.sh raold

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_USER="${1:-sibyl}"

GDM_CONF_SRC="$REPO_ROOT/deploy/etc/gdm3/custom.conf"
GDM_CONF_DST=/etc/gdm3/custom.conf
ACCOUNTS_FILE="/var/lib/AccountsService/users/$TARGET_USER"
SWAY_SESSION_FILE=/usr/share/wayland-sessions/sway.desktop

log() { printf '[%s] %s\n' "$(date -u +%FT%TZ)" "$*"; }
abort() { log "ABORT: $*"; exit 1; }

if [[ $EUID -ne 0 ]]; then
    abort "must run as root (sudo bash $0)"
fi

# ── 1. Sanity: Sway is actually installed ──────────────────────────
if [[ ! -f "$SWAY_SESSION_FILE" ]]; then
    abort "Sway session file missing at $SWAY_SESSION_FILE — run 'apt install sway' first"
fi
log "sway.desktop present at $SWAY_SESSION_FILE"

# ── 2. Install GDM custom.conf ─────────────────────────────────────
if [[ ! -f "$GDM_CONF_SRC" ]]; then
    abort "missing source file: $GDM_CONF_SRC"
fi
install -d -m 0755 /etc/gdm3
# Back up an existing custom.conf if it's not ours.
if [[ -f "$GDM_CONF_DST" ]] && ! cmp -s "$GDM_CONF_SRC" "$GDM_CONF_DST"; then
    BACKUP="$GDM_CONF_DST.bak.$(date -u +%Y%m%d-%H%M%S)"
    cp "$GDM_CONF_DST" "$BACKUP"
    log "backed up existing $GDM_CONF_DST → $BACKUP"
fi
install -m 0644 "$GDM_CONF_SRC" "$GDM_CONF_DST"
log "installed $GDM_CONF_DST"

# ── 3. AccountsService user pref ───────────────────────────────────
if [[ ! -f "$ACCOUNTS_FILE" ]]; then
    log "WARN: $ACCOUNTS_FILE missing — creating fresh"
    install -d -m 0755 "$(dirname "$ACCOUNTS_FILE")"
    cat > "$ACCOUNTS_FILE" <<EOF
[User]
Session=sway
XSession=sway
SystemAccount=false
EOF
else
    # Patch in-place. The file is read by accounts-daemon; we want
    # Session=sway AND XSession=sway both set. Replace any existing
    # values; append if missing.
    declare -a KEYS=(Session XSession)
    for KEY in "${KEYS[@]}"; do
        if grep -qE "^${KEY}=" "$ACCOUNTS_FILE"; then
            sed -i "s|^${KEY}=.*|${KEY}=sway|" "$ACCOUNTS_FILE"
        else
            # Insert under [User] block — append at end is fine; the
            # [User] section is the only one in this file.
            echo "${KEY}=sway" >> "$ACCOUNTS_FILE"
        fi
    done
fi
log "patched $ACCOUNTS_FILE (Session=sway + XSession=sway)"

# ── 4. Verify accounts-daemon picks it up ──────────────────────────
# Restart accounts-daemon so it re-reads the file. GDM queries it
# at login time, so a restart isn't strictly required, but doing it
# eliminates the "stale cache" failure mode.
systemctl restart accounts-daemon 2>/dev/null || log "WARN: accounts-daemon restart failed (non-fatal)"

# ── 5. Final sanity prints ─────────────────────────────────────────
log ""
log "Effective state:"
log "  GDM custom.conf DefaultSession:"
grep -E "^DefaultSession" "$GDM_CONF_DST" | sed 's/^/    /'
log "  AccountsService for $TARGET_USER:"
grep -E "^(Session|XSession)=" "$ACCOUNTS_FILE" | sed 's/^/    /'
log ""
log "Done. At next GDM login, $TARGET_USER will default to Sway."
log "If session picker still shows wrong default:"
log "  1. Log out cleanly first."
log "  2. At GDM screen, click gear icon to pick Sway manually."
log "  3. After one successful Sway login, GDM remembers."
