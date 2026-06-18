# SKU Automation — Deployment Guide (DevQA K8s)

## Table of Contents

1. [Overview](#overview)
2. [Architecture](#architecture)
3. [Prerequisites](#prerequisites)
4. [Project Structure](#project-structure)
5. [Docker — Build & Test Locally](#docker--build--test-locally)
6. [Container Registry — Push Image](#container-registry--push-image)
7. [Kubernetes — Deploy to DevQA](#kubernetes--deploy-to-devqa)
8. [Configuration & Environment Variables](#configuration--environment-variables)
9. [Post-Deployment Verification](#post-deployment-verification)
10. [Troubleshooting](#troubleshooting)
11. [Scaling & Resource Tuning](#scaling--resource-tuning)
12. [Maintenance & Updates](#maintenance--updates)

---

## Overview

**SKU Automation** is a Streamlit-based web application that automates SKU price validation, campaign verification, promo code testing, and AR (Allocation Review) workflows. It uses **Selenium + headless Chrome** for browser automation against internal web properties.

| Property       | Value                        |
| -------------- | ---------------------------- |
| Language       | Python 3.11                  |
| Framework      | Streamlit (port 8501)        |
| Browser Engine | Selenium 4 + headless Chrome |
| Namespace      | `sku-automation`             |
| Target Cluster | DevQA Kubernetes             |

---

## Architecture

```
┌─────────────────────────────────────────────────────┐
│                   DevQA K8s Cluster                 │
│                                                     │
│  ┌─────────┐    ┌──────────┐    ┌────────────────┐  │
│  │ Ingress │───▶│ Service  │───▶│   Pod          │  │
│  │ (nginx) │    │ :80→8501 │    │ ┌────────────┐ │  │
│  └─────────┘    └──────────┘    │ │ Streamlit  │ │  │
│       │                         │ │  app.py    │ │  │
│       │                         │ │     +      │ │  │
│  WebSocket                      │ │  Chrome    │ │  │
│  upgrade                        │ │ (headless) │ │  │
│                                 │ └────────────┘ │  │
│                                 │                │  │
│                                 │  /dev/shm 1Gi  │  │
│                                 │  (tmpfs)       │  │
│                                 └────────────────┘  │
└─────────────────────────────────────────────────────┘
```

---

## Prerequisites

Before starting, ensure you have:

| Tool               | Min Version | Check Command              |
| ------------------ | ----------- | -------------------------- |
| Docker             | 20.10+      | `docker --version`         |
| kubectl            | 1.25+       | `kubectl version --client` |
| K8s cluster access | —           | `kubectl cluster-info`     |
| Container Registry | —           | ACR / Docker Hub / Harbor  |

Ensure your `kubectl` context is set to the **devqa** cluster:

```bash
# List available contexts
kubectl config get-contexts

# Switch to devqa
kubectl config use-context <devqa-context-name>

# Verify
kubectl cluster-info
```

---

## Project Structure

```
.
├── app.py                  # Main Streamlit entry point
├── ar_app.py               # AR (Allocation Review) page
├── ar_engine.py            # AR automation engine
├── ar_output.py            # AR output formatter
├── browser_pool.py         # Selenium Chrome driver pool
├── campaign_app.py         # Campaign validation page
├── campaign_output.py      # Campaign output formatter
├── campaign_parser.py      # Campaign CSV parser
├── pdf_report.py           # PDF report generator
├── price_csv_generator.py  # Price CSV export
├── promo_app.py            # Promo code testing page
├── promo_engine.py         # Promo automation engine
├── sku_engine.py           # SKU validation engine
├── requirements.txt        # Python dependencies
├── cms_pid_cache.json      # CMS product ID cache
│
├── Dockerfile              # Multi-stage Docker build
├── .dockerignore           # Docker build exclusions
│
└── k8s/                    # Kubernetes manifests
    ├── namespace.yaml      # Namespace: sku-automation
    ├── configmap.yaml      # Environment variables
    ├── deployment.yaml     # Pod spec, probes, resources
    ├── service.yaml        # ClusterIP service (80→8501)
    └── ingress.yaml        # Nginx ingress + WebSocket
```

---

## Docker — Build & Test Locally

### Step 1: Build the image

```bash
cd "RITM-PROMO Automation_06-05-2026 - AR func"

# Build with a tag matching your registry
docker build -t sku-automation:1.0.0 .
```

> **Build time**: ~3-5 min (Chrome install is the slowest layer).
> Subsequent builds are faster due to Docker layer caching.

### Step 2: Run locally to verify

```bash
docker run -d \
  --name sku-auto-test \
  -p 8501:8501 \
  --shm-size=1g \
  sku-automation:1.0.0
```

> **Important**: The `--shm-size=1g` flag is critical. Chrome uses `/dev/shm` for
> shared memory during rendering. The default 64MB will cause Chrome to crash
> with `DevToolsActivePort` errors. In K8s, this is handled by the `dshm`
> emptyDir volume mount.

### Step 3: Verify locally

```bash
# Check container is running
docker ps | grep sku-auto

# Check logs
docker logs -f sku-auto-test

# Health check
curl http://localhost:8501/_stcore/health
# Expected: "ok"

# Open in browser
# http://localhost:8501
```

### Step 4: Clean up local test

```bash
docker stop sku-auto-test && docker rm sku-auto-test
```

---

## Container Registry — Push Image

### Option A: Azure Container Registry (ACR)

```bash
# Login to ACR
az acr login --name <your-acr-name>

# Tag
docker tag sku-automation:1.0.0 <your-acr-name>.azurecr.io/sku-automation:1.0.0

# Push
docker push <your-acr-name>.azurecr.io/sku-automation:1.0.0
```

### Option B: Docker Hub

```bash
docker login

docker tag sku-automation:1.0.0 <dockerhub-user>/sku-automation:1.0.0
docker push <dockerhub-user>/sku-automation:1.0.0
```

### Option C: Harbor / Internal Registry

```bash
docker login <harbor-url>

docker tag sku-automation:1.0.0 <harbor-url>/devqa/sku-automation:1.0.0
docker push <harbor-url>/devqa/sku-automation:1.0.0
```

---

## Kubernetes — Deploy to DevQA

### Step 1: Update placeholders

Before applying, update these values in the K8s manifests:

| File                  | Line | What to Replace                         | Example                                 |
| --------------------- | ---- | --------------------------------------- | --------------------------------------- |
| `k8s/deployment.yaml` | 40   | `<YOUR_REGISTRY>/sku-automation:latest` | `myacr.azurecr.io/sku-automation:1.0.0` |
| `k8s/ingress.yaml`    | 24   | `sku-automation.devqa.yourcompany.com`  | `sku-automation.devqa.acme.com`         |

If your registry is **private**, uncomment `imagePullSecrets` in `deployment.yaml` and create the secret:

```bash
kubectl -n sku-automation create secret docker-registry registry-credentials \
  --docker-server=<registry-url> \
  --docker-username=<username> \
  --docker-password=<password>
```

### Step 2: Apply manifests (in order)

```bash
# 1. Create namespace
kubectl apply -f k8s/namespace.yaml

# 2. Create config
kubectl apply -f k8s/configmap.yaml

# 3. Deploy the application
kubectl apply -f k8s/deployment.yaml

# 4. Expose via service
kubectl apply -f k8s/service.yaml

# 5. Create ingress (external access)
kubectl apply -f k8s/ingress.yaml
```

Or apply everything at once:

```bash
kubectl apply -f k8s/
```

### Step 3: Watch rollout

```bash
kubectl -n sku-automation rollout status deployment/sku-automation
# deployment "sku-automation" successfully rolled out
```

---

## Configuration & Environment Variables

All config is managed via the ConfigMap (`k8s/configmap.yaml`):

| Variable                               | Default                         | Description                         |
| -------------------------------------- | ------------------------------- | ----------------------------------- |
| `STREAMLIT_SERVER_PORT`                | `8501`                          | Streamlit listening port            |
| `STREAMLIT_SERVER_ADDRESS`             | `0.0.0.0`                       | Bind address                        |
| `STREAMLIT_SERVER_HEADLESS`            | `true`                          | No browser auto-launch              |
| `STREAMLIT_BROWSER_GATHER_USAGE_STATS` | `false`                         | Disable telemetry                   |
| `CHROME_BIN`                           | `/usr/bin/google-chrome-stable` | Chrome binary path in container     |
| `CHROMEDRIVER_PATH`                    | (empty)                         | Auto-detected via webdriver-manager |
| `PYTHONUNBUFFERED`                     | `1`                             | Flush logs immediately              |
| `PYTHONDONTWRITEBYTECODE`              | `1`                             | Skip .pyc files                     |

To update config:

```bash
kubectl -n sku-automation edit configmap sku-automation-config
# Then restart the pod to pick up changes:
kubectl -n sku-automation rollout restart deployment/sku-automation
```

---

## Post-Deployment Verification

### 1. Check pod status

```bash
kubectl -n sku-automation get pods -o wide
```

Expected output:

```
NAME                              READY   STATUS    RESTARTS   AGE
sku-automation-7b8f9d4c5-x2k9j   1/1     Running   0          2m
```

### 2. Check logs

```bash
# Stream logs
kubectl -n sku-automation logs -f deployment/sku-automation

# Expected: Streamlit startup message
#   You can now view your Streamlit app in your browser.
#   URL: http://0.0.0.0:8501
```

### 3. Test health endpoint

```bash
# Port-forward for quick test (no ingress needed)
kubectl -n sku-automation port-forward svc/sku-automation 8501:80 &

curl http://localhost:8501/_stcore/health
# Expected: "ok"
```

### 4. Test via ingress

```bash
curl -I https://sku-automation.devqa.yourcompany.com
# Expected: HTTP/1.1 200 OK
```

### 5. Verify WebSocket connectivity

Open the app URL in a browser. If the Streamlit UI loads and is interactive (buttons work, data updates), WebSocket connections are working correctly through the ingress.

---

## Troubleshooting

### Pod stuck in CrashLoopBackOff

```bash
# Check logs for the error
kubectl -n sku-automation logs deployment/sku-automation --previous

# Common causes:
# 1. Chrome crash → check /dev/shm size (must have dshm volume)
# 2. OOMKilled   → increase memory limit in deployment.yaml
# 3. Port conflict → verify port 8501 is not taken
```

### Chrome DevToolsActivePort error

```
selenium.common.exceptions.WebDriverException: unknown error: DevToolsActivePort file doesn't exist
```

**Fix**: Ensure the `/dev/shm` volume is mounted with `medium: Memory`:

```yaml
volumes:
  - name: dshm
    emptyDir:
      medium: Memory
      sizeLimit: 1Gi
```

### OOMKilled (exit code 137)

```bash
kubectl -n sku-automation describe pod <pod-name> | grep -A5 "Last State"
```

If `Reason: OOMKilled`, increase memory limits:

```yaml
resources:
  limits:
    memory: 4Gi # Increase from 3Gi
```

### Ingress not routing / 502 errors

```bash
# Check ingress status
kubectl -n sku-automation describe ingress sku-automation

# Verify service endpoints
kubectl -n sku-automation get endpoints sku-automation
# Should show the pod IP — if empty, selector labels don't match

# Check nginx ingress controller logs
kubectl -n ingress-nginx logs deployment/ingress-nginx-controller | tail -20
```

### Streamlit WebSocket disconnections

If you see "Connection closed" or the app becomes unresponsive:

- Verify ingress annotations include WebSocket upgrade headers
- Check `proxy-read-timeout` is high enough (default 120s in our config)
- If behind a load balancer, ensure sticky sessions or WebSocket support is enabled

---

## Scaling & Resource Tuning

### Resource guidelines

| Concurrent Users | Replicas | CPU Request | Memory Request | Memory Limit |
| ---------------- | -------- | ----------- | -------------- | ------------ |
| 1-5              | 1        | 500m        | 1Gi            | 3Gi          |
| 5-15             | 2        | 500m        | 1Gi            | 3Gi          |
| 15-30            | 3        | 1           | 2Gi            | 4Gi          |

> **Note**: Each Streamlit session spawns its own Chrome instance. Memory
> usage scales linearly with concurrent users. Monitor with:
>
> ```bash
> kubectl -n sku-automation top pods
> ```

### Horizontal Pod Autoscaler (optional)

```yaml
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: sku-automation
  namespace: sku-automation
spec:
  scaleTargetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: sku-automation
  minReplicas: 1
  maxReplicas: 5
  metrics:
    - type: Resource
      resource:
        name: memory
        target:
          type: Utilization
          averageUtilization: 75
```

---

## Maintenance & Updates

### Deploying a new version

```bash
# 1. Build new image
docker build -t <YOUR_REGISTRY>/sku-automation:1.1.0 .

# 2. Push
docker push <YOUR_REGISTRY>/sku-automation:1.1.0

# 3. Update deployment image
kubectl -n sku-automation set image deployment/sku-automation \
  sku-automation=<YOUR_REGISTRY>/sku-automation:1.1.0

# 4. Watch rollout
kubectl -n sku-automation rollout status deployment/sku-automation
```

### Rolling back a failed deployment

```bash
# Check rollout history
kubectl -n sku-automation rollout history deployment/sku-automation

# Rollback to previous version
kubectl -n sku-automation rollout undo deployment/sku-automation

# Rollback to a specific revision
kubectl -n sku-automation rollout undo deployment/sku-automation --to-revision=2
```

### Viewing resource usage

```bash
# Pod CPU/memory
kubectl -n sku-automation top pods

# Events (useful for debugging scheduling / probe failures)
kubectl -n sku-automation get events --sort-by='.lastTimestamp' | tail -20
```

### Cleaning up (full removal)

```bash
kubectl delete -f k8s/
```

---

## Quick Reference

| Action               | Command                                                             |
| -------------------- | ------------------------------------------------------------------- |
| View pods            | `kubectl -n sku-automation get pods`                                |
| Stream logs          | `kubectl -n sku-automation logs -f deploy/sku-automation`           |
| Shell into pod       | `kubectl -n sku-automation exec -it deploy/sku-automation -- bash`  |
| Port-forward locally | `kubectl -n sku-automation port-forward svc/sku-automation 8501:80` |
| Restart pods         | `kubectl -n sku-automation rollout restart deploy/sku-automation`   |
| Check resource usage | `kubectl -n sku-automation top pods`                                |
| Describe pod (debug) | `kubectl -n sku-automation describe pod <pod-name>`                 |
| View configmap       | `kubectl -n sku-automation get cm sku-automation-config -o yaml`    |
