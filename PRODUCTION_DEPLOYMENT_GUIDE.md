# SKU Automation — Production Deployment Guide (Apache httpd + Streamlit)

## Table of Contents

1. [Executive Summary](#executive-summary)
2. [Architecture Overview](#architecture-overview)
3. [Why Not Apache Tomcat?](#why-not-apache-tomcat)
4. [Prerequisites](#prerequisites)
5. [Server Preparation](#server-preparation)
6. [Automated Installation](#automated-installation)
7. [Manual Installation (Step-by-Step)](#manual-installation-step-by-step)
8. [Configuration Reference](#configuration-reference)
9. [TLS / HTTPS Setup](#tls--https-setup)
10. [Starting the Application](#starting-the-application)
11. [Validation Checklist](#validation-checklist)
12. [Security Hardening](#security-hardening)
13. [Performance Tuning](#performance-tuning)
14. [Monitoring & Logging](#monitoring--logging)
15. [Backup & Recovery](#backup--recovery)
16. [Troubleshooting](#troubleshooting)
17. [Risks & Bottlenecks](#risks--bottlenecks)
18. [Scaling Guide](#scaling-guide)
19. [Alternative: Docker Deployment](#alternative-docker-deployment)

---

## Executive Summary

**SKU Automation** is a Python/Streamlit web application that automates SKU price
validation, campaign verification, promo code testing, and Auto-Replenishment
detection on Sephora web properties using Selenium + headless Chrome.

This guide covers deploying it on a Linux server behind **Apache httpd** as a
reverse proxy — the production-standard approach for Python web applications on
servers running Apache.

| Property        | Value                                         |
| :-------------- | :-------------------------------------------- |
| Language        | Python 3.10+                                  |
| Framework       | Streamlit (port 8501, WebSocket)              |
| Browser Engine  | Selenium 4 + headless Google Chrome           |
| Reverse Proxy   | Apache httpd (mod_proxy + mod_proxy_wstunnel) |
| Process Manager | systemd                                       |
| RAM Required    | 6 GB minimum (8 GB recommended)               |
| CPU Required    | 4+ cores recommended                          |

---

## Architecture Overview

```
                    ┌─────────────────────────────────────────────────┐
                    │                  Linux Server                   │
                    │                                                 │
  Users ──HTTPS──▶  │  ┌──────────────────┐   ┌───────────────────┐  │
                    │  │  Apache httpd     │   │   Streamlit       │  │
                    │  │  (port 443/80)    │──▶│   (port 8501)     │  │
                    │  │                   │   │                   │  │
                    │  │  • TLS termination│   │  ┌─────────────┐  │  │
                    │  │  • WebSocket proxy│   │  │ Chrome #1   │  │  │
                    │  │  • Security hdrs  │   │  │ (headless)  │  │  │
                    │  │  • Access control │   │  ├─────────────┤  │  │
                    │  └──────────────────┘   │  │ Chrome #2   │  │  │
                    │                         │  │ (headless)  │  │  │
                    │                         │  ├─────────────┤  │  │
  Internal APIs ◀──│──────────────────────────│  │ Chrome #3   │  │  │
  (CMS metadata)   │                         │  │ (headless)  │  │  │
                    │                         │  └─────────────┘  │  │
                    │                         └───────────────────┘  │
                    └─────────────────────────────────────────────────┘
```

**Data Flow:**

1. Users connect via HTTPS to Apache httpd (port 443)
2. Apache terminates TLS and proxies HTTP + WebSocket to Streamlit (port 8501)
3. Streamlit serves the dashboard UI
4. On user action, Streamlit spawns headless Chrome workers via Selenium
5. Chrome workers navigate Sephora pages, extract prices, test ATB/promo codes
6. Results stream back to the UI in real-time via WebSocket

---

## Why Not Apache Tomcat?

**Apache Tomcat is a Java Servlet container.** It executes Java bytecode (`.war`,
`.ear` files) and cannot run Python applications. This application uses:

- **Streamlit**: Python web framework with its own built-in HTTP + WebSocket server
- **Selenium**: Python bindings for browser automation
- **pandas/reportlab**: Python data processing and PDF generation

There is no Java code in this project. Deploying on Tomcat would require wrapping
Python in a JVM-hosted CGI adapter, which:

- Breaks Streamlit's WebSocket requirement (Tomcat's CGI has no WebSocket support)
- Adds 300-500ms overhead per request through JVM→Python bridging
- Creates a fragile architecture that is impossible to debug in production

**The correct approach** is to run Streamlit natively as a systemd service and use
Apache httpd as a reverse proxy (exactly like deploying a Node.js or Go application
behind Apache).

If your server already runs Tomcat for other Java apps, both can coexist on the
same server — Apache httpd on ports 80/443 proxying to Streamlit on 8501, while
Tomcat continues serving Java apps on its own port (typically 8080).

---

## Prerequisites

### Hardware Requirements

| Resource | Minimum      | Recommended  | Notes                             |
| :------- | :----------- | :----------- | :-------------------------------- |
| CPU      | 2 cores      | 4+ cores     | Each Chrome worker is CPU-heavy   |
| RAM      | 6 GB         | 8-12 GB      | 1.5 GB per Chrome × 3 workers     |
| Disk     | 10 GB free   | 20 GB free   | Chrome cache + logs + screenshots |
| Network  | Internal LAN | Internal LAN | Must reach Sephora + CMS APIs     |

### Software Requirements

| Software             | Version                | Purpose                         |
| :------------------- | :--------------------- | :------------------------------ |
| Linux                | RHEL 8+, Ubuntu 20.04+ | Operating system                |
| Python               | 3.10+                  | Application runtime             |
| Google Chrome Stable | Latest                 | Headless browser for Selenium   |
| Apache httpd         | 2.4+                   | Reverse proxy + TLS termination |
| systemd              | 239+                   | Process management              |

### Network Requirements

The server must have outbound HTTPS access to:

| Endpoint                                                     | Purpose                       | Port |
| :----------------------------------------------------------- | :---------------------------- | :--- |
| `www.sephora.com`                                            | Product page scraping         | 443  |
| `catalog-master-service-prod.prod.internal.sephora.com`      | CMS metadata API              | 443  |
| `catalog-master-service-prod-wus1.prod.internal.sephora.com` | CMS fallback API              | 443  |
| `dl.google.com`                                              | Chrome/ChromeDriver downloads | 443  |
| `pypi.org`                                                   | Python package installation   | 443  |

---

## Server Preparation

### 1. OS Security Updates

```bash
# RHEL / CentOS
sudo dnf update -y

# Ubuntu / Debian
sudo apt update && sudo apt upgrade -y
```

### 2. Firewall Configuration

```bash
# Allow HTTP/HTTPS through firewall
sudo firewall-cmd --permanent --add-service=http
sudo firewall-cmd --permanent --add-service=https
sudo firewall-cmd --reload

# Verify
sudo firewall-cmd --list-services
```

### 3. SELinux (RHEL/CentOS only)

```bash
# Allow Apache to make network connections (required for reverse proxy)
sudo setsebool -P httpd_can_network_connect 1

# Verify
getsebool httpd_can_network_connect
```

---

## Automated Installation

The fastest path to deployment:

```bash
# 1. Copy the project to the server
scp -r "RITM-PROMO Automation_06-05-2026 - AR func" user@server:/tmp/sku-automation

# 2. Run the installer
ssh user@server
cd /tmp/sku-automation/deploy
sudo chmod +x install.sh
sudo ./install.sh

# 3. Edit configuration
sudo vi /etc/sku-automation/env

# 4. Edit Apache virtual host (set your ServerName + TLS certs)
sudo vi /etc/httpd/conf.d/sku-automation.conf   # RHEL
# OR
sudo vi /etc/apache2/sites-available/sku-automation.conf  # Ubuntu

# 5. Start services
sudo systemctl start sku-automation
sudo systemctl start httpd   # or apache2

# 6. Verify
curl http://localhost:8501/_stcore/health
```

---

## Manual Installation (Step-by-Step)

### Step 1: Install System Dependencies

```bash
# RHEL 8/9
sudo dnf install -y python3 python3-pip wget gnupg2 ca-certificates \
    liberation-fonts alsa-lib atk cups-libs dbus-libs libdrm mesa-libgbm \
    gtk3 nspr nss libXcomposite libXdamage libXrandr xdg-utils httpd mod_ssl
```

### Step 2: Install Google Chrome

```bash
# Add Chrome repository
cat | sudo tee /etc/yum.repos.d/google-chrome.repo <<EOF
[google-chrome]
name=Google Chrome
baseurl=https://dl.google.com/linux/chrome/rpm/stable/x86_64
enabled=1
gpgcheck=1
gpgkey=https://dl.google.com/linux/linux_signing_key.pub
EOF

sudo dnf install -y google-chrome-stable
google-chrome-stable --version
```

### Step 3: Create Application User

```bash
sudo useradd --system --shell /sbin/nologin --home-dir /opt/sku-automation sku-automation
```

### Step 4: Deploy Application Code

```bash
sudo mkdir -p /opt/sku-automation /etc/sku-automation /opt/sku-automation/logs \
    /opt/sku-automation/promo_screenshots

# Copy application files
sudo cp *.py requirements.txt /opt/sku-automation/
sudo cp cms_pid_cache.json /opt/sku-automation/ 2>/dev/null || true
```

### Step 5: Create Python Virtual Environment

```bash
cd /opt/sku-automation
sudo python3 -m venv venv
sudo /opt/sku-automation/venv/bin/pip install --upgrade pip setuptools wheel
sudo /opt/sku-automation/venv/bin/pip install -r requirements.txt
```

### Step 6: Configure Environment

```bash
sudo cp deploy/env.example /etc/sku-automation/env
sudo chmod 640 /etc/sku-automation/env
sudo chown root:sku-automation /etc/sku-automation/env
sudo vi /etc/sku-automation/env   # Edit with your settings
```

### Step 7: Install systemd Service

```bash
sudo cp deploy/systemd/sku-automation.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable sku-automation
```

### Step 8: Install Apache Configuration

```bash
sudo cp deploy/apache/sku-automation.conf /etc/httpd/conf.d/
sudo vi /etc/httpd/conf.d/sku-automation.conf   # Set ServerName + TLS paths
sudo systemctl enable httpd
```

### Step 9: Set Permissions

```bash
sudo chown -R sku-automation:sku-automation /opt/sku-automation
sudo chmod 755 /opt/sku-automation
```

---

## Configuration Reference

### Environment Variables

All configuration is in `/etc/sku-automation/env`:

| Variable                    | Default                         | Description                          |
| :-------------------------- | :------------------------------ | :----------------------------------- |
| `MAIN_PARALLEL_PROCESSES`   | `3`                             | Number of parallel Chrome workers    |
| `MAX_PROCESSES_HARD_LIMIT`  | `8`                             | Hard cap on workers                  |
| `PAGE_LOAD_TIMEOUT`         | `20`                            | Selenium page load timeout (seconds) |
| `PRICE_WAIT_TIMEOUT`        | `12`                            | Wait for price elements (seconds)    |
| `CMS_BASE_URL`              | _(internal)_                    | CMS East endpoint                    |
| `CMS_FALLBACK_URL`          | _(internal)_                    | CMS West endpoint                    |
| `CMS_BATCH_SIZE`            | `100`                           | SKUs per CMS API batch               |
| `CMS_TIMEOUT_SEC`           | `8`                             | CMS API request timeout              |
| `LOG_LEVEL`                 | `INFO`                          | Python logging level                 |
| `LOG_FILE_PATH`             | `sku_automation.log`            | Log file location                    |
| `CHROME_BIN`                | auto-detect                     | Path to Chrome binary                |
| `CHROMEDRIVER_PATH`         | auto-download                   | Path to ChromeDriver                 |
| `PROACTIVE_GC_THRESHOLD_MB` | `350`                           | V8 heap GC trigger threshold         |
| `BASE_URL_US`               | `https://www.sephora.com`       | US site base URL                     |
| `BASE_URL_CA`               | `https://www.sephora.com/ca/en` | CA site base URL                     |

### Memory Sizing Guide

| Workers | Chrome RAM | App RAM | Total Needed |
| :------ | :--------- | :------ | :----------- |
| 1       | ~1.5 GB    | ~0.5 GB | 2 GB         |
| 2       | ~3.0 GB    | ~0.5 GB | 4 GB         |
| 3       | ~4.5 GB    | ~0.5 GB | 6 GB         |
| 5       | ~7.5 GB    | ~0.5 GB | 9 GB         |
| 8       | ~12 GB     | ~0.5 GB | 14 GB        |

The application auto-scales workers down if insufficient RAM is detected
(see `_get_safe_process_count()` in `sku_engine.py`).

---

## TLS / HTTPS Setup

### Option A: Self-Signed Certificate (DevQA)

```bash
sudo openssl req -x509 -nodes -days 365 -newkey rsa:2048 \
    -keyout /etc/pki/tls/private/sku-automation.key \
    -out /etc/pki/tls/certs/sku-automation.crt \
    -subj "/CN=sku-automation.devqa.yourcompany.com"
```

### Option B: Corporate CA Certificate

Request a certificate from your PKI team for your server hostname. Place:

- Certificate: `/etc/pki/tls/certs/sku-automation.crt`
- Private key: `/etc/pki/tls/private/sku-automation.key`
- CA chain: `/etc/pki/tls/certs/ca-chain.crt`

Update paths in `/etc/httpd/conf.d/sku-automation.conf`.

### Option C: Let's Encrypt (public-facing only)

```bash
sudo dnf install -y certbot python3-certbot-apache
sudo certbot --apache -d sku-automation.yourcompany.com
```

---

## Starting the Application

```bash
# 1. Start the Streamlit application service
sudo systemctl start sku-automation

# 2. Verify Streamlit is running
curl http://localhost:8501/_stcore/health
# Expected: "ok"

# 3. Start Apache httpd
sudo systemctl start httpd

# 4. Verify Apache is proxying correctly
curl -k https://localhost/_stcore/health
# Expected: "ok"

# 5. Check service status
sudo systemctl status sku-automation
sudo systemctl status httpd
```

---

## Validation Checklist

Run these checks after deployment to confirm everything works:

### Infrastructure Checks

- [ ] **Python version**: `python3 --version` → 3.10+
- [ ] **Chrome installed**: `google-chrome-stable --version` → latest stable
- [ ] **ChromeDriver**: auto-downloaded on first run (check logs)
- [ ] **Disk space**: `df -h /opt/sku-automation` → 10+ GB free
- [ ] **RAM available**: `free -h` → 6+ GB available
- [ ] **CPU cores**: `nproc` → 2+ cores

### Service Checks

- [ ] **systemd service active**: `systemctl is-active sku-automation` → `active`
- [ ] **Streamlit health**: `curl http://localhost:8501/_stcore/health` → `ok`
- [ ] **Apache active**: `systemctl is-active httpd` → `active`
- [ ] **Apache proxy**: `curl -k https://localhost/_stcore/health` → `ok`
- [ ] **WebSocket working**: Open browser → Dashboard loads and responds to clicks
- [ ] **No port conflicts**: `ss -tlnp | grep -E '8501|80|443'`

### Functional Checks

- [ ] **SKU page loads**: Upload a test CSV with 1-2 SKUs, run Price + ATB check
- [ ] **CMS API reachable**: Check logs for "CMS metadata fetched" (not "both endpoints unreachable")
- [ ] **Sephora reachable**: Check that product URLs resolve (not blocked by firewall)
- [ ] **Chrome spawns**: Check logs for `[POOL] Started N drivers successfully`
- [ ] **Results download**: Export results to Excel/CSV — file downloads correctly
- [ ] **Campaign page**: Upload a campaign Excel, verify date detection works
- [ ] **Promo page**: Verify promo validator page loads (credentials optional)
- [ ] **AR page**: Upload AR input, verify detection runs

### Security Checks

- [ ] **Streamlit bound to localhost**: `ss -tlnp | grep 8501` shows `127.0.0.1:8501`
- [ ] **TLS configured**: HTTPS works with valid certificate
- [ ] **Security headers**: `curl -I https://your-host/` shows X-Frame-Options, HSTS
- [ ] **Env file permissions**: `stat /etc/sku-automation/env` → `640 root:sku-automation`
- [ ] **Non-root user**: `ps aux | grep streamlit` shows `sku-automation` user
- [ ] **Log rotation**: Verify `RotatingFileHandler` creates `.log.1`, `.log.2` etc.

### Performance Checks

- [ ] **Process count**: `ps aux | grep chrome | wc -l` matches `MAIN_PARALLEL_PROCESSES`
- [ ] **Memory under limit**: `ps aux | grep chrome` shows reasonable RSS per process
- [ ] **No zombies**: `ps aux | grep defunct | grep -v grep` → empty
- [ ] **Log file not growing unbounded**: Check `/opt/sku-automation/logs/` size

---

## Security Hardening

### Already Implemented in the Codebase

1. **Non-root execution**: systemd runs as `sku-automation` user
2. **Atomic file writes**: CMS cache uses `tempfile` + `os.replace()` (no corruption on crash)
3. **HTML escaping**: All user data rendered with `html.escape()` before `unsafe_allow_html`
4. **URL validation**: `_safe_url()` only allows `http://` and `https://` schemes
5. **Input validation**: SKU/price columns validated before processing
6. **Connection pooling**: HTTP session reuse with `requests.Session` (no connection leaks)
7. **Rotating log files**: 10 MB max, 5 backups (prevents disk exhaustion)
8. **Selenium anti-detection**: Chrome `webdriver` property masked

### Recommended Additional Hardening

1. **Network segmentation**: Place the server in a DMZ or internal-only network segment
2. **Apache Basic Auth**: Uncomment the `<Location>` block in `sku-automation.conf`
3. **IP allowlisting**: Restrict access to known internal IP ranges
4. **Log forwarding**: Forward Apache access/error logs to your SIEM
5. **Chrome sandboxing**: In production containers, use `--no-sandbox` only; on bare metal, remove it and ensure user namespaces are enabled

### Credentials Security

The Promo Validator page accepts Sephora login credentials. These are:

- Entered by the user in the browser session (not stored server-side)
- Used only for the duration of the promo validation run
- Never written to logs or disk
- Transmitted over HTTPS (if TLS is configured)

**Recommendation**: If persistent login is needed, use a dedicated test account
with minimal privileges. Never use production customer accounts.

---

## Performance Tuning

### Worker Count

The `MAIN_PARALLEL_PROCESSES` setting controls how many Chrome workers process SKUs
concurrently. More workers = faster, but each needs ~1.5 GB RAM:

```bash
# In /etc/sku-automation/env
MAIN_PARALLEL_PROCESSES=3   # Default: good for 8 GB server
MAIN_PARALLEL_PROCESSES=5   # For 12+ GB server
MAIN_PARALLEL_PROCESSES=8   # For 16+ GB server (MAX_PROCESSES_HARD_LIMIT)
```

### Chrome Memory Tuning

Each Chrome instance uses a 1024 MB V8 heap limit (set in `browser_pool.py`).
The `PROACTIVE_GC_THRESHOLD_MB` triggers garbage collection before page loads:

```bash
PROACTIVE_GC_THRESHOLD_MB=350   # Default — triggers GC at 34% of 1024 MB cap
PROACTIVE_GC_THRESHOLD_MB=500   # Less frequent GC, slightly faster but more RAM
```

### Network Tuning

CMS API calls are batched and parallelized:

```bash
CMS_BATCH_SIZE=100     # SKUs per API call (max)
CMS_TIMEOUT_SEC=8      # Per-request timeout
CMS_RETRY_COUNT=2      # Retries on 5xx / timeout
```

### Shared Memory (Critical)

Chrome requires adequate `/dev/shm`:

```bash
# Check current /dev/shm size
df -h /dev/shm

# Increase if < 1 GB (add to /etc/fstab)
echo "tmpfs /dev/shm tmpfs defaults,size=2g 0 0" | sudo tee -a /etc/fstab
sudo mount -o remount /dev/shm
```

---

## Monitoring & Logging

### Application Logs

| Log             | Location                                      | Content                              |
| :-------------- | :-------------------------------------------- | :----------------------------------- |
| App log         | `/opt/sku-automation/logs/sku_automation.log` | SKU processing, CMS API, Chrome pool |
| systemd journal | `journalctl -u sku-automation`                | Streamlit startup, crashes           |
| Apache access   | `/var/log/httpd/sku-automation-access.log`    | HTTP requests                        |
| Apache error    | `/var/log/httpd/sku-automation-error.log`     | Proxy errors                         |

### Health Check Script

```bash
#!/bin/bash
# health-check.sh — cron-friendly health monitor
STATUS=$(curl -s -o /dev/null -w "%{http_code}" http://localhost:8501/_stcore/health 2>/dev/null)
if [ "$STATUS" != "200" ]; then
    echo "$(date) ALERT: SKU Automation health check failed (HTTP $STATUS)" | \
        mail -s "SKU Automation DOWN" admin@yourcompany.com
    # Optional: auto-restart
    # systemctl restart sku-automation
fi
```

Install as cron job:

```bash
# Check every 5 minutes
*/5 * * * * /opt/sku-automation/health-check.sh >> /var/log/sku-automation-health.log 2>&1
```

---

## Backup & Recovery

### What to Back Up

| Item             | Path                                     | Frequency       |
| :--------------- | :--------------------------------------- | :-------------- |
| Application code | `/opt/sku-automation/*.py`               | On each release |
| Configuration    | `/etc/sku-automation/env`                | On change       |
| CMS cache        | `/opt/sku-automation/cms_pid_cache.json` | Daily           |
| Apache config    | `/etc/httpd/conf.d/sku-automation.conf`  | On change       |
| TLS certificates | `/etc/pki/tls/certs/sku-automation.*`    | On renewal      |

### Recovery Procedure

```bash
# 1. Re-run installer on a fresh server
sudo ./deploy/install.sh

# 2. Restore configuration
sudo cp backup/env /etc/sku-automation/env
sudo cp backup/sku-automation.conf /etc/httpd/conf.d/

# 3. Restore CMS cache (optional — will be rebuilt on first run)
sudo cp backup/cms_pid_cache.json /opt/sku-automation/

# 4. Start services
sudo systemctl start sku-automation httpd
```

---

## Troubleshooting

### "DevToolsActivePort file doesn't exist"

**Cause**: Chrome can't start — usually insufficient `/dev/shm`.

```bash
df -h /dev/shm    # Must be >= 1 GB
# Fix:
sudo mount -o remount,size=2g /dev/shm
```

### "Timed out receiving message from renderer"

**Cause**: Chrome renderer crashed mid-page-load (memory exhaustion).

```bash
# Check available RAM
free -h
# Reduce workers if low
# In /etc/sku-automation/env:
MAIN_PARALLEL_PROCESSES=2
```

### Streamlit Not Accessible Through Apache

```bash
# 1. Is Streamlit running?
curl http://localhost:8501/_stcore/health

# 2. Is Apache running?
systemctl status httpd

# 3. Apache modules loaded?
httpd -M | grep -E 'proxy|rewrite|wstunnel'
# Must show: proxy_module, proxy_http_module, proxy_wstunnel_module, rewrite_module

# 4. SELinux blocking? (RHEL only)
sudo setsebool -P httpd_can_network_connect 1
sudo ausearch -m avc -ts recent | grep httpd
```

### WebSocket Connection Fails (UI loads but doesn't update)

```bash
# Check Apache modules
apachectl -M | grep wstunnel
# If missing:
sudo a2enmod proxy_wstunnel   # Debian/Ubuntu
# RHEL: ensure mod_proxy_wstunnel is installed
```

### Chrome Zombie Processes

```bash
# Find zombie Chrome processes
ps aux | grep -E '(chrome|chromedriver)' | grep -v grep

# Kill orphans
pkill -f chromedriver
pkill -f 'chrome.*headless'

# Restart service
sudo systemctl restart sku-automation
```

---

## Risks & Bottlenecks

### High Risk

| Risk                     | Impact                               | Mitigation                                             |
| :----------------------- | :----------------------------------- | :----------------------------------------------------- |
| Chrome memory exhaustion | Renderer crashes, failed SKUs        | Auto-scaling (`_get_safe_process_count`), proactive GC |
| CMS API outage           | Missing Product IDs → failed lookups | Dual-endpoint failover (East + West), on-disk cache    |
| Sephora site changes     | Price/ATB selectors break            | Multiple extraction strategies with fallback chain     |

### Medium Risk

| Risk                          | Impact                       | Mitigation                                         |
| :---------------------------- | :--------------------------- | :------------------------------------------------- |
| Bot detection by Sephora      | Pages return captchas/blocks | Anti-detection flags in Chrome, natural timing     |
| Disk space exhaustion         | Logs fill disk               | RotatingFileHandler (10 MB × 5 backups)            |
| `/dev/shm` too small          | Chrome crashes on startup    | systemd `ReadWritePaths=/dev/shm`, sizing guide    |
| ChromeDriver version mismatch | Selenium can't start Chrome  | `webdriver-manager` auto-downloads correct version |

### Low Risk

| Risk                      | Impact                  | Mitigation                                    |
| :------------------------ | :---------------------- | :-------------------------------------------- |
| Python version too old    | Import errors           | `requirements.txt` specifies minimum versions |
| Apache config error       | 502 Bad Gateway         | Health check cron job, rollback procedure     |
| Concurrent user conflicts | Session state collision | Streamlit per-session isolation               |

---

## Scaling Guide

### Vertical Scaling (Single Server)

Increase `MAIN_PARALLEL_PROCESSES` in `/etc/sku-automation/env` and add RAM:

```
3 workers → 8 GB RAM → ~50 SKUs/min
5 workers → 12 GB RAM → ~80 SKUs/min
8 workers → 16 GB RAM → ~120 SKUs/min
```

### Horizontal Scaling (Multiple Servers)

For multiple concurrent users, deploy separate instances behind a load balancer:

```
Load Balancer (sticky sessions)
    ├── Server 1: Apache + Streamlit
    ├── Server 2: Apache + Streamlit
    └── Server 3: Apache + Streamlit
```

**Note**: Streamlit requires sticky sessions (session affinity) because it uses
server-side session state. Configure your load balancer with cookie-based affinity.

---

## Alternative: Docker Deployment

If your infrastructure supports containers, the existing `Dockerfile` and `k8s/`
manifests provide a fully containerized deployment:

```bash
# Build
docker build -t sku-automation:1.0.0 .

# Run (standalone)
docker run -d --name sku-auto -p 8501:8501 --shm-size=1g sku-automation:1.0.0

# Kubernetes
kubectl apply -f k8s/
```

See [DEPLOYMENT_GUIDE.md](DEPLOYMENT_GUIDE.md) for the complete Docker/K8s guide.

---

## External Dependencies Summary

| Dependency           | Type              | Required?    | Notes                           |
| :------------------- | :---------------- | :----------- | :------------------------------ |
| Google Chrome Stable | System package    | **Yes**      | Must be installed on the server |
| ChromeDriver         | Auto-downloaded   | **Yes**      | Managed by `webdriver-manager`  |
| CMS metadata API     | Internal REST API | **Yes**      | Product ID resolution           |
| Sephora website      | External HTTPS    | **Yes**      | Target for price/ATB scraping   |
| PyPI                 | External HTTPS    | Install only | Python package downloads        |
| dl.google.com        | External HTTPS    | Install only | Chrome/ChromeDriver downloads   |

**No database is required.** The application uses:

- In-memory pandas DataFrames for processing
- `cms_pid_cache.json` for CMS metadata caching (flat JSON file)
- Streamlit session state for UI state management

---

_Document version: 1.0 | Last updated: 2026-06-15 | Author: Production Deployment Review_
