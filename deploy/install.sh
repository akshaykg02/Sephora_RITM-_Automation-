#!/usr/bin/env bash
# =============================================================================
# install.sh — Production Installation Script for SKU Automation
# =============================================================================
# Target: RHEL 8/9 / CentOS Stream / Amazon Linux 2023  (adapt for Debian/Ubuntu)
# Assumes: root or sudo access, internet connectivity for package downloads
#
# Usage:
#   chmod +x install.sh
#   sudo ./install.sh
# =============================================================================

set -euo pipefail

APP_USER="sku-automation"
APP_DIR="/opt/sku-automation"
CONF_DIR="/etc/sku-automation"
LOG_DIR="/opt/sku-automation/logs"
VENV_DIR="${APP_DIR}/venv"
PYTHON_MIN="3.10"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

log()   { echo -e "${GREEN}[INFO]${NC} $*"; }
warn()  { echo -e "${YELLOW}[WARN]${NC} $*"; }
error() { echo -e "${RED}[ERROR]${NC} $*" >&2; }

# ── Pre-flight checks ───────────────────────────────────────────────────────
if [[ $EUID -ne 0 ]]; then
    error "This script must be run as root (or with sudo)."
    exit 1
fi

# ── Step 1: System packages ─────────────────────────────────────────────────
log "Installing system dependencies..."

if command -v dnf &>/dev/null; then
    PKG_MGR="dnf"
elif command -v yum &>/dev/null; then
    PKG_MGR="yum"
elif command -v apt-get &>/dev/null; then
    PKG_MGR="apt-get"
else
    error "No supported package manager found (dnf/yum/apt-get)."
    exit 1
fi

if [[ "$PKG_MGR" == "apt-get" ]]; then
    apt-get update -y
    apt-get install -y python3 python3-venv python3-pip \
        wget gnupg2 ca-certificates curl \
        fonts-liberation libasound2 libatk-bridge2.0-0 libatk1.0-0 \
        libcups2 libdbus-1-3 libdrm2 libgbm1 libgtk-3-0 \
        libnspr4 libnss3 libxcomposite1 libxdamage1 libxrandr2 xdg-utils \
        httpd mod_ssl
else
    $PKG_MGR install -y python3 python3-pip \
        wget gnupg2 ca-certificates curl \
        liberation-fonts alsa-lib atk cups-libs dbus-libs \
        libdrm mesa-libgbm gtk3 nspr nss libXcomposite libXdamage libXrandr \
        xdg-utils \
        httpd mod_ssl
fi

# ── Step 2: Install Google Chrome ────────────────────────────────────────────
if ! command -v google-chrome-stable &>/dev/null; then
    log "Installing Google Chrome Stable..."
    if [[ "$PKG_MGR" == "apt-get" ]]; then
        wget -q -O - https://dl.google.com/linux/linux_signing_key.pub | gpg --dearmor -o /usr/share/keyrings/google-chrome.gpg
        echo "deb [arch=amd64 signed-by=/usr/share/keyrings/google-chrome.gpg] http://dl.google.com/linux/chrome/deb/ stable main" \
            > /etc/apt/sources.list.d/google-chrome.list
        apt-get update -y
        apt-get install -y google-chrome-stable
    else
        cat > /etc/yum.repos.d/google-chrome.repo <<'EOF'
[google-chrome]
name=Google Chrome
baseurl=https://dl.google.com/linux/chrome/rpm/stable/x86_64
enabled=1
gpgcheck=1
gpgkey=https://dl.google.com/linux/linux_signing_key.pub
EOF
        $PKG_MGR install -y google-chrome-stable
    fi
else
    log "Google Chrome already installed: $(google-chrome-stable --version)"
fi

# ── Step 3: Create application user ──────────────────────────────────────────
if ! id "$APP_USER" &>/dev/null; then
    log "Creating application user: $APP_USER"
    useradd --system --shell /sbin/nologin --home-dir "$APP_DIR" "$APP_USER"
else
    log "User $APP_USER already exists."
fi

# ── Step 4: Create directories ───────────────────────────────────────────────
log "Creating application directories..."
mkdir -p "$APP_DIR" "$CONF_DIR" "$LOG_DIR" "${APP_DIR}/promo_screenshots"

# ── Step 5: Copy application files ──────────────────────────────────────────
log "Copying application files to $APP_DIR..."
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Go up one level from deploy/ to the project root
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

# Copy all Python files and data files
cp -f "$PROJECT_ROOT"/*.py "$APP_DIR/" 2>/dev/null || true
cp -f "$PROJECT_ROOT"/requirements.txt "$APP_DIR/"
cp -f "$PROJECT_ROOT"/cms_pid_cache.json "$APP_DIR/" 2>/dev/null || true

# ── Step 6: Create Python virtual environment ───────────────────────────────
log "Creating Python virtual environment..."
python3 -m venv "$VENV_DIR"
"$VENV_DIR/bin/pip" install --upgrade pip setuptools wheel
"$VENV_DIR/bin/pip" install -r "$APP_DIR/requirements.txt"

# ── Step 7: Install configuration files ──────────────────────────────────────
log "Installing configuration files..."
if [[ ! -f "$CONF_DIR/env" ]]; then
    cp "$SCRIPT_DIR/env.example" "$CONF_DIR/env"
    warn "Created $CONF_DIR/env from template — EDIT THIS FILE before starting!"
else
    log "$CONF_DIR/env already exists — not overwriting."
fi

# ── Step 8: Install systemd service ──────────────────────────────────────────
log "Installing systemd service..."
cp "$SCRIPT_DIR/systemd/sku-automation.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable sku-automation

# ── Step 9: Install Apache configuration ─────────────────────────────────────
log "Installing Apache virtual host..."
if [[ "$PKG_MGR" == "apt-get" ]]; then
    cp "$SCRIPT_DIR/apache/sku-automation.conf" /etc/apache2/sites-available/
    a2enmod proxy proxy_http proxy_wstunnel rewrite headers ssl 2>/dev/null || true
    a2ensite sku-automation 2>/dev/null || true
    warn "Apache config installed. Edit ServerName in /etc/apache2/sites-available/sku-automation.conf"
else
    cp "$SCRIPT_DIR/apache/sku-automation.conf" /etc/httpd/conf.d/
    warn "Apache config installed. Edit ServerName in /etc/httpd/conf.d/sku-automation.conf"
fi

# ── Step 10: Set permissions ─────────────────────────────────────────────────
log "Setting file permissions..."
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chown root:"$APP_USER" "$CONF_DIR/env"
chmod 640 "$CONF_DIR/env"
chmod 755 "$APP_DIR"

# ── Step 11: Verify installation ─────────────────────────────────────────────
log "Verifying installation..."

echo ""
echo "╔═══════════════════════════════════════════════════════════════════╗"
echo "║               SKU Automation — Installation Complete            ║"
echo "╠═══════════════════════════════════════════════════════════════════╣"
echo "║                                                                 ║"
echo "║  Application:  $APP_DIR                                ║"
echo "║  Config:       $CONF_DIR/env                           ║"
echo "║  Logs:         $LOG_DIR                       ║"
echo "║  Service:      sku-automation.service                           ║"
echo "║                                                                 ║"
echo "║  NEXT STEPS:                                                    ║"
echo "║  1. Edit /etc/sku-automation/env with your settings             ║"
echo "║  2. Edit Apache config with your ServerName + TLS certs         ║"
echo "║  3. systemctl start sku-automation                              ║"
echo "║  4. systemctl start httpd  (or apache2)                         ║"
echo "║  5. Verify: curl http://localhost:8501/_stcore/health           ║"
echo "║                                                                 ║"
echo "╚═══════════════════════════════════════════════════════════════════╝"
echo ""

# Quick verification
echo "Component check:"
echo "  Python:       $(python3 --version 2>&1)"
echo "  Chrome:       $(google-chrome-stable --version 2>&1 || echo 'NOT FOUND')"
echo "  Streamlit:    $($VENV_DIR/bin/streamlit version 2>&1 || echo 'NOT FOUND')"
echo "  Apache:       $(httpd -v 2>&1 | head -1 || apache2 -v 2>&1 | head -1 || echo 'NOT FOUND')"
echo ""
