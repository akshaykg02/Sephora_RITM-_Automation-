import atexit
import gc
import logging
import os
import platform
import shutil
import psutil
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options

# ==== OPTIMIZED CONFIG ====
HEADLESS = True
PAGE_LOAD_TIMEOUT = 30  # Allow headroom above Chrome's internal 25s renderer timeout

# ChromeDriver path — override via CHROMEDRIVER_PATH env var.
# If not set (or file not found), webdriver-manager auto-downloads the
# correct binary for the current OS (Windows / macOS / Linux).
CHROMEDRIVER_PATH = os.environ.get("CHROMEDRIVER_PATH", "")

# FAST mode tuning
FAST_SCROLL_DOM = 5  # Reduced from 8
FAST_PRICE_WAIT = 2  # Reduced from 4

# Persistent driver pool (per-process)
_DRIVER_POOL = []
MAX_POOL = 6
CPU_CORES = psutil.cpu_count(logical=True)
# We only need 1 driver per process for this automation
_POOL_SIZE = 1


def _build_service() -> Service:
    """
    Build a ChromeDriver Service that works on any OS.

    Priority:
      1. CHROMEDRIVER_PATH env var (or hardcoded path above) — for production
         machines where the binary is pre-installed.
      2. webdriver-manager — auto-downloads the correct ChromeDriver for the
         current OS / Chrome version (Windows, macOS, Linux).
      3. PATH fallback — assumes chromedriver is already on the system PATH.
    """
    # Selenium 4.10+ renamed log_path → log_output; use whichever the
    # installed version supports, silencing chromedriver logs either way.
    import inspect
    _svc_params = inspect.signature(Service.__init__).parameters
    _log_kwarg = {"log_output": os.devnull} if "log_output" in _svc_params else {"log_path": os.devnull}

    if CHROMEDRIVER_PATH and os.path.exists(CHROMEDRIVER_PATH):
        logging.debug(f"[POOL] Using explicit ChromeDriver: {CHROMEDRIVER_PATH}")
        return Service(executable_path=CHROMEDRIVER_PATH, **_log_kwarg)

    try:
        from webdriver_manager.chrome import ChromeDriverManager
        driver_path = ChromeDriverManager().install()
        logging.debug(f"[POOL] webdriver-manager resolved ChromeDriver: {driver_path}")
        return Service(executable_path=driver_path, **_log_kwarg)
    except Exception as wdm_err:
        logging.warning(
            f"[POOL] webdriver-manager failed ({wdm_err}); "
            "falling back to system PATH chromedriver"
        )

    # Last resort: let Selenium find chromedriver on PATH
    return Service(**_log_kwarg)


def create_driver() -> webdriver.Chrome:
    """
    ULTRA-OPTIMIZED Chrome driver:
    - Maximum resource blocking
    - Minimal logging
    - Anti-detection
    - Memory efficient
    """
    options = Options()

    # ── Auto-detect Chrome/Chromium binary on Linux ──────────────────────
    # On Linux servers, Chrome may not be on PATH as 'google-chrome'.
    # Check common locations and set binary_location explicitly.
    if platform.system() == "Linux":
        chrome_bin = os.environ.get("CHROME_BIN", "")
        if not chrome_bin:
            _linux_chrome_candidates = [
                "/usr/bin/google-chrome",
                "/usr/bin/google-chrome-stable",
                "/usr/bin/chromium-browser",
                "/usr/bin/chromium",
                "/snap/bin/chromium",
                "/usr/lib/chromium/chromium",
            ]
            for candidate in _linux_chrome_candidates:
                if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                    chrome_bin = candidate
                    break
        if not chrome_bin:
            # Try shutil.which as final fallback
            chrome_bin = shutil.which("google-chrome") or shutil.which("chromium-browser") or shutil.which("chromium") or ""
        if chrome_bin:
            options.binary_location = chrome_bin
            logging.info(f"[POOL] Using Chrome binary: {chrome_bin}")
        else:
            logging.warning(
                "[POOL] Chrome/Chromium not found on this Linux system. "
                "Install with: apt-get install -y google-chrome-stable  OR  "
                "apt-get install -y chromium-browser"
            )

    # Page load strategy: "eager" fires DOMContentLoaded instead of waiting
    # for every sub-resource (images, fonts, etc. — all blocked anyway).
    # Reduces renderer burden and prevents timeouts on heavy SPAs.
    options.page_load_strategy = "eager"

    # ==== HEADLESS MODE ====
    if HEADLESS:
        options.add_argument("--headless=new")

    # ==== CORE PERFORMANCE FLAGS ====
    options.add_argument("--window-size=1280,800")  # Smaller window = less rendering
    options.add_argument("--disable-gpu")
    # NOTE: --disable-software-rasterizer REMOVED — it disabled the only
    # remaining rasterizer when --disable-gpu is set, leaving Chrome with
    # NO rendering backend → "Timed out receiving message from renderer".

    # ── Renderer-crash prevention (ALL platforms, not just Linux) ─────
    # --disable-dev-shm-usage: forces /tmp for shared memory instead of
    #   /dev/shm (Linux) or the small Windows memory-mapped temp file.
    #   Without this, 3 concurrent headless Chrome instances exhaust
    #   shared memory → "Timed out receiving message from renderer".
    # --no-sandbox: removes IPC sandboxing that can block renderer comms
    #   under heavy parallel load in headless automation.
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")

    # Aggressive resource blocking
    options.add_argument("--blink-settings=imagesEnabled=false")
    options.add_argument("--disable-remote-fonts")
    options.add_argument("--disable-extensions")
    options.add_argument("--disable-plugins")
    options.add_argument("--disable-plugins-discovery")

    # Disable unnecessary features
    options.add_argument("--disable-webgl")
    options.add_argument("--disable-webgl2")
    options.add_argument("--disable-3d-apis")
    options.add_argument("--disable-accelerated-2d-canvas")
    options.add_argument("--disable-accelerated-video-decode")
    options.add_argument("--disable-background-timer-throttling")
    options.add_argument("--disable-backgrounding-occluded-windows")
    options.add_argument("--disable-renderer-backgrounding")
    options.add_argument("--disable-background-networking")
    options.add_argument("--disable-breakpad")
    options.add_argument("--disable-component-extensions-with-background-pages")
    # RendererCodeIntegrity: Windows-only — OS code integrity scanner can kill
    #   the renderer process under heavy load; disabling prevents that.
    # IsolateOrigins + site-per-process: reduces the number of renderer
    #   sub-processes Chrome spawns per instance (less memory pressure).
    #
    # REMOVED from disabled features (Chrome 146 regressions):
    #   VizDisplayCompositor — mandatory display compositor since Chrome ~120;
    #     disabling it removes the entire compositing pipeline → renderer crash.
    #   BlinkGenPropertyTrees — merged into mainline, flag no longer exists.
    options.add_argument("--disable-features=TranslateUI,"
                         "RendererCodeIntegrity,"
                         "IsolateOrigins,site-per-process")
    options.add_argument("--disable-site-isolation-trials")
    options.add_argument("--force-device-scale-factor=1")
    # NOTE: --disable-ipc-flooding-protection REMOVED — it allowed CDP
    # commands from concurrent workers to overwhelm the renderer's IPC
    # channel, causing "Timed out receiving message from renderer".
    options.add_argument("--disable-hang-monitor")
    options.add_argument("--disable-prompt-on-repost")
    options.add_argument("--disable-sync")
    options.add_argument("--disable-client-side-phishing-detection")
    options.add_argument("--disable-popup-blocking")
    # Suppress crash reporter + first-run dialog (prevents stall on first launch)
    options.add_argument("--disable-crash-reporter")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")

    # Memory management — 1024 MB is sufficient for Sephora's SPA renderer
    # with images/fonts/media blocked. Lower heap = less RAM per worker =
    # more parallel workers on the same machine (1024 * 3 = 3 GB vs 4.5 GB).
    # expose-gc is kept so the pool can trigger GC between SKUs.
    # NOTE: V8 flags MUST be space-separated (not comma). Comma-separated
    # format was silently malforming V8 init in Chrome 146 → fragile renderer.
    options.add_argument("--js-flags=--expose-gc --max-old-space-size=1024")

    # Disable media
    options.add_argument("--autoplay-policy=user-gesture-required")
    options.add_argument("--mute-audio")

    # Network optimization
    options.add_argument("--enable-features=NetworkService,NetworkServiceInProcess")

    # Auto-assign debugging port to avoid collisions
    options.add_argument("--remote-debugging-port=0")

    # Minimize logging
    options.add_experimental_option("excludeSwitches", ["enable-logging", "enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    options.add_argument("--log-level=3")
    options.add_argument("--silent")

    # Anti-detection
    options.add_argument("--disable-blink-features=AutomationControlled")
    # NOTE: Do NOT override user-agent with a hardcoded version string.
    # Let Chrome use its native UA to avoid version mismatch bot detection.
    # The --disable-blink-features flag above is sufficient for anti-detection.

    # Content blocking via prefs
    prefs = {
        "profile.managed_default_content_settings.images": 2,
        "profile.managed_default_content_settings.stylesheets": 1,
        "profile.managed_default_content_settings.fonts": 2,
        "profile.managed_default_content_settings.media_stream": 2,
        "profile.managed_default_content_settings.mediastream_mic": 2,
        "profile.managed_default_content_settings.mediastream_camera": 2,
        "profile.managed_default_content_settings.geolocation": 2,
        "profile.managed_default_content_settings.notifications": 2,
        "profile.managed_default_content_settings.plugins": 2,
        "profile.managed_default_content_settings.popups": 2,
        "credentials_enable_service": False,
        "profile.password_manager_enabled": False,
        "autofill.profile_enabled": False,
        "profile.default_content_setting_values.automatic_downloads": 2,
        "download_restrictions": 3,
        "safebrowsing.enabled": False,
        "profile.default_content_setting_values.notifications": 2,
    }
    options.add_experimental_option("prefs", prefs)

    service = _build_service()

    driver = webdriver.Chrome(service=service, options=options)
    driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT)

    # Anti-detection via CDP
    driver.execute_cdp_cmd(
        "Page.addScriptToEvaluateOnNewDocument",
        {
            "source": """
                Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                window.chrome = { runtime: {} };
                Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
                Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
                const originalQuery = window.navigator.permissions.query;
                window.navigator.permissions.query = (parameters) => (
                    parameters.name === 'notifications'
                        ? Promise.resolve({ state: Notification.permission })
                        : originalQuery(parameters)
                );
                Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 });
                Object.defineProperty(navigator, 'deviceMemory', { get: () => 8 });
            """
        },
    )

    # Block heavy resources
    driver.execute_cdp_cmd("Network.enable", {})
    driver.execute_cdp_cmd(
        "Network.setBlockedURLs",
        {
            "urls": [
                "*google-analytics.com*",
                "*googletagmanager.com*",
                "*facebook.com*",
                "*doubleclick.net*",
                "*analytics.*",
                "*.gif",
                "*.svg",
                "*.woff",
                "*.woff2",
                "*.ttf",
                "*.eot",
                "*favicon.ico",
                "*.mp4",
                "*.webm",
                "*.mp3",
                "*.wav",
                "*optimizely.com*",
                "*hotjar.com*",
                "*newrelic.com*",
                "*nr-data.net*",
                "*segment.io*",
                "*segment.com*",
                "*tealium.com*",
                "*demdex.net*",
                "*omtrdc.net*",
                "*adobedtm.com*",
                "*pinterest.com*",
                "*twitter.com*",
                "*snapchat.com*",
                "*tiktok.com*",
                "*bazaarvoice.com*",
            ]
        },
    )

    # NOTE: Network emulation removed — it was capping throughput at 50Mbps
    # which throttles connections faster than that. Native speed is preferred.

    return driver


def _create_driver_with_retry(max_attempts: int = 2) -> webdriver.Chrome:
    """
    Wrapper around create_driver() that retries on renderer-timeout failures.

    Chrome 146 can sporadically fail the very first page load (about:blank)
    with "Timed out receiving message from renderer" when multiple instances
    start simultaneously.  A single retry with a brief pause is sufficient
    because the transient contention resolves once the first instance finishes
    its heavy initialization.
    """
    import time as _time
    last_err = None
    for attempt in range(1, max_attempts + 1):
        try:
            return create_driver()
        except Exception as e:
            last_err = e
            if attempt < max_attempts:
                logging.warning(
                    f"[POOL] create_driver attempt {attempt} failed "
                    f"({type(e).__name__}), retrying in 3s..."
                )
                _time.sleep(3)
            else:
                raise last_err


def _is_driver_alive(driver: webdriver.Chrome) -> bool:
    """
    Robust liveness probe.  Returns False for ANY of:
      • renderer crash  → WebDriverException / TimeoutException
      • dead ChromeDriver process (WinError 10061 / connection refused)
      • driver quit/GC'd

    The plain `execute_script("return 1")` probe already catches most cases,
    but a fully-dead ChromeDriver HTTP server raises a urllib3
    NewConnectionError which is wrapped as a WebDriverException.  We catch
    the broad Exception so both paths are handled.
    """
    try:
        result = driver.execute_script("return typeof window !== 'undefined' ? 1 : 0;")
        return result == 1
    except Exception:
        return False


def get_driver_from_pool(index: int) -> webdriver.Chrome:
    """
    Per-process driver pool.
    For this automation we only keep 1 driver per process (_POOL_SIZE = 1).
    """
    global _DRIVER_POOL

    if not _DRIVER_POOL:
        # Stagger startup: sleep 0-2s based on process ID to avoid all workers
        # hammering Chrome initialization simultaneously (reduces renderer
        # timeout failures caused by resource contention during startup).
        import time as _time
        try:
            _pid_offset = os.getpid() % 5
            if _pid_offset > 0:
                _time.sleep(_pid_offset * 0.5)
        except Exception:
            pass

        logging.info(f"[POOL] Initializing {_POOL_SIZE} persistent Chrome drivers...")
        for i in range(_POOL_SIZE):
            try:
                drv = _create_driver_with_retry(max_attempts=2)
                drv.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
                _DRIVER_POOL.append(drv)
            except Exception as e:
                logging.error(f"[POOL] Failed to create driver {i}: {e}")
        logging.info(f"[POOL] Started {len(_DRIVER_POOL)} drivers successfully")

    if not _DRIVER_POOL:
        raise RuntimeError("No drivers available in pool")

    if index >= len(_DRIVER_POOL):
        index = index % len(_DRIVER_POOL)

    try:
        if not _is_driver_alive(_DRIVER_POOL[index]):
            raise RuntimeError("driver not alive")
    except Exception:
        logging.warning(f"[POOL] Driver {index} crashed — rebuilding...")
        try:
            _DRIVER_POOL[index].quit()
        except Exception:
            pass
        drv = _create_driver_with_retry(max_attempts=2)
        drv.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
        _DRIVER_POOL[index] = drv
        logging.info(f"[POOL] Driver {index} rebuilt successfully")

    return _DRIVER_POOL[index]


def shutdown_pool():
    """
    Clean shutdown with memory cleanup.
    """
    global _DRIVER_POOL

    logging.info(f"[POOL] Shutting down {len(_DRIVER_POOL)} drivers...")
    for i, driver in enumerate(_DRIVER_POOL):
        try:
            driver.quit()
            logging.debug(f"[POOL] Driver {i} closed")
        except Exception as e:
            logging.warning(f"[POOL] Error closing driver {i}: {e}")
    _DRIVER_POOL = []
    gc.collect()

    process = psutil.Process()
    memory_mb = process.memory_info().rss / 1024 / 1024
    logging.info(f"[POOL] All drivers closed | Memory usage: {memory_mb:.1f} MB")


def get_pool_stats() -> dict:
    """
    Get current pool statistics (per-process).
    """
    active_count = 0
    crashed_count = 0

    for driver in _DRIVER_POOL:
        try:
            driver.execute_script("return 1")
            active_count += 1
        except Exception:
            crashed_count += 1

    process = psutil.Process()
    memory_mb = process.memory_info().rss / 1024 / 1024

    return {
        "total_drivers": len(_DRIVER_POOL),
        "active_drivers": active_count,
        "crashed_drivers": crashed_count,
        "memory_mb": round(memory_mb, 1),
        "cpu_percent": process.cpu_percent(interval=0.1),
    }


def warm_up_pool():
    """
    Pre-warm drivers in this process (only useful if called in the same process
    that will later use get_driver_from_pool()).
    """
    if not _DRIVER_POOL:
        return

    logging.info("[POOL] Warming up drivers...")
    for i, driver in enumerate(_DRIVER_POOL):
        if not _is_driver_alive(driver):
            logging.warning(f"[POOL] Driver {i} dead during warm-up — skipping")
            continue
        try:
            driver.get("about:blank")
            logging.debug(f"[POOL] Driver {i} warmed up")
        except Exception as e:
            logging.warning(f"[POOL] Failed to warm up driver {i}: {e}")
    logging.info("[POOL] Warm-up complete")



# ── Heap threshold for proactive GC (override via env var) ───────────────────
# 350 MB = ~34% of the 1024 MB V8 cap — leaves headroom before the next heavy
# SPA page tips the renderer over the limit mid-load.
_PROACTIVE_GC_THRESHOLD_MB: float = float(
    os.environ.get("PROACTIVE_GC_THRESHOLD_MB", "350")
)


def proactive_memory_cleanup(driver: webdriver.Chrome) -> bool:
    """
    Called BEFORE each SKU page load.

    Queries V8 heap via CDP `Memory.getHeapStatistics`.  If used heap
    exceeds _PROACTIVE_GC_THRESHOLD_MB, runs GC + native memory pressure +
    cache + cookie flush — WITHOUT navigating to about:blank (the upcoming
    driver.get(product_url) replaces the page so a blank-page hop is a
    redundant round-trip).

    Why this is the key remaining fix
    ──────────────────────────────────
    cleanup_driver_between_skus() runs AFTER the result is saved, but the
    renderer crash happens DURING the NEXT driver.get() call — the old
    page's V8 heap is still partially resident when Chrome starts parsing
    the new SPA bundle.  By running GC immediately before navigation we
    drain that residual heap so the renderer has headroom for the next page.

    Cost: ~10-20 ms per SKU for the CDP heap query; the full cleanup only
    fires when threshold is exceeded (roughly every 2-3 SKUs on Sephora
    luxury/fragrance PDPs which carry the heaviest JS bundles).

    Returns True if cleanup was triggered (for debug logging).
    """
    try:
        stats   = driver.execute_cdp_cmd("Memory.getHeapStatistics", {})
        used_mb = stats.get("usedJSHeapSize", 0) / (1024.0 * 1024.0)
    except Exception:
        return False  # CDP unavailable — skip silently

    if used_mb < _PROACTIVE_GC_THRESHOLD_MB:
        return False

    logging.debug(
        f"[POOL] Proactive GC fired: heap {used_mb:.0f} MB "
        f">= {_PROACTIVE_GC_THRESHOLD_MB:.0f} MB threshold"
    )

    # 1. V8 explicit GC — drains old-generation JS objects
    try:
        driver.execute_script("if (typeof gc !== 'undefined') gc();")
    except Exception:
        pass

    # 2. CDP memory pressure — reclaims native Blink/compositor memory
    try:
        driver.execute_cdp_cmd(
            "Memory.simulatePressureNotification", {"level": "critical"}
        )
    except Exception:
        pass

    # 3. Delete cookies (no about:blank — page nav handles renderer reset)
    # NOTE: HTTP cache clear removed — get_prices() does a pre-navigation
    # cache bust, so clearing here is redundant.
    try:
        driver.delete_all_cookies()
    except Exception:
        pass

    return True


def cleanup_driver_between_skus(driver: webdriver.Chrome, preserve_cookies: bool = False) -> None:
    """
    Lightweight renderer reset called AFTER each SKU result is saved.

    Runs V8 GC + cookie deletion. The expensive CDP calls (pressure, cache)
    are handled by proactive_memory_cleanup() BEFORE the next page load,
    and get_prices() clears the HTTP cache pre-navigation.
    """
    try:
        driver.execute_script("if (typeof gc !== 'undefined') gc();")
    except Exception:
        pass

    if not preserve_cookies:
        try:
            driver.delete_all_cookies()
        except Exception:
            pass


def cleanup_on_exit():
    """Automatically cleanup on script exit (per-process)."""
    if _DRIVER_POOL:
        logging.info("[POOL] Cleanup triggered by script exit")
        shutdown_pool()


atexit.register(cleanup_on_exit)