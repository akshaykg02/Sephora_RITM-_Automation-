import re
import os
import time
import json
import math
import gc
import random
import multiprocessing
from pathlib import Path
import threading
from multiprocessing import cpu_count
from typing import List, Dict, Any, Tuple, Callable, Optional

# ── Force 'spawn' start method on ALL platforms ──────────────────────────────
# On Linux, Python defaults to 'fork'. Forking after Selenium/Chrome threads
# are created causes deadlocks, zombie chromedriver processes, and shared
# file-descriptor corruption. 'spawn' is safe everywhere (Windows already
# uses it; on Linux/macOS it starts a fresh interpreter per worker).
# Using get_context("spawn") is safer than set_start_method because it doesn't
# conflict with Streamlit's own multiprocessing or other libraries.
_MP_CTX = multiprocessing.get_context("spawn")

import requests
from requests.adapters import HTTPAdapter
from requests.exceptions import RequestException

import pandas as pd
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
import logging
from logging.handlers import RotatingFileHandler

from browser_pool import (
    create_driver,
    get_driver_from_pool,
    shutdown_pool,
    proactive_memory_cleanup,
    cleanup_driver_between_skus,
)

# ==========================
# CONFIGURATION
# ==========================

BASE_URL_US = "https://www.sephora.com"
BASE_URL_CA = "https://www.sephora.com/ca/en"

CMS_BASE_URL = (
    "https://catalog-master-service-prod.prod.internal.sephora.com/"
    "catalog-master-service/v1"
)
CMS_FALLBACK_URL = (
    "https://catalog-master-service-prod-wus1.prod.internal.sephora.com/"
    "catalog-master-service/v1"
)

PAGE_LOAD_TIMEOUT      = 20
PRICE_WAIT_TIMEOUT     = 12
LOCALE_WAIT_TIMEOUT    = 10
ADD_TO_BASKET_WAIT_TIMEOUT = 10
CART_COUNT_WAIT_TIMEOUT    = 8

MAIN_PARALLEL_PROCESSES   = 3
MAX_PROCESSES_HARD_LIMIT  = 8


def _get_safe_process_count(target: int = MAIN_PARALLEL_PROCESSES) -> int:
    """Scale down workers if system memory is insufficient.
    Each headless Chrome needs ~1.6 GB (1024 MB V8 heap + OS overhead).
    Reduced from 2.2 GB estimate after lowering V8 cap to 1024 MB and
    blocking images/fonts/media/analytics — measured peak is ~1.2 GB."""
    try:
        import psutil as _ps
        available_gb = _ps.virtual_memory().available / (1024 ** 3)
        max_by_memory = max(1, int(available_gb / 1.6))
        chosen = min(target, max_by_memory)
        if chosen < target:
            logging.info(
                f"[POOL] Scaling workers {target}→{chosen} "
                f"(available RAM: {available_gb:.1f} GB)"
            )
        return chosen
    except Exception:
        return target


CMS_BATCH_SIZE  = 100
CMS_TIMEOUT_SEC = 8
CMS_RETRY_COUNT = 2

LOG_LEVEL     = logging.INFO
LOG_FILE_PATH = "sku_automation.log"

# ==========================
# LOGGING SETUP
# ==========================

_root_logger = logging.getLogger()
if not _root_logger.handlers:
    _root_logger.setLevel(LOG_LEVEL)
    log_formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(processName)s - %(message)s",
        datefmt="%H:%M:%S",
    )
    file_handler = RotatingFileHandler(
        LOG_FILE_PATH,
        mode="a",
        maxBytes=10_000_000,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(log_formatter)
    _root_logger.addHandler(file_handler)

for noisy in ("selenium", "urllib3", "WDM", "webdriver_manager"):
    logging.getLogger(noisy).setLevel(logging.WARNING)


def get_log_file_path() -> str:
    return LOG_FILE_PATH


# ==========================
# HELPER FUNCTIONS & CACHES
# ==========================

def _clean_sku(value: Any) -> str:
    """Strip trailing .0 from SKU values read as floats from Excel."""
    s = str(value).strip()
    if s.endswith(".0"):
        try:
            return str(int(float(s)))
        except (ValueError, OverflowError):
            pass
    return s


def normalize_locale(locale: str) -> str:
    """
    Normalize locale input to 'us' or 'ca'.
    Handles mixed case, full names, and null values.
    
    Examples:
      'US', 'us', 'USA' → 'us'
      'CA', 'ca', 'Canada' → 'ca'
      '' or None → 'us' (default)
    """
    if not locale:
        return "us"
    
    locale_str = str(locale).strip().lower()
    
    # Handle full names and abbreviations
    if locale_str.startswith("ca"):
        return "ca"
    if locale_str in ("canada", "canadian"):
        return "ca"
    if locale_str in ("usa", "us", "united states", "american"):
        return "us"
    
    # Default to US — warn loudly so data errors are visible
    logging.warning(f"Unknown locale '{locale}' — defaulting to 'us'. Check input data.")
    return "us"


_SKU_PID_CACHE: Dict[str, str] = {}
_CMS_META_CACHE: Dict[str, Dict[str, Any]] = {}
CMS_CACHE_FILE = Path("cms_pid_cache.json")


def save_cms_cache() -> None:
    """Save CMS metadata cache to disk with atomic write to prevent corruption."""
    import tempfile
    tmp_path = None
    try:
        dir_path = str(CMS_CACHE_FILE.parent) or "."
        fd, tmp_path = tempfile.mkstemp(
            dir=dir_path, suffix=".tmp", prefix=".cms_cache_"
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(_CMS_META_CACHE, f)
        # Atomic replace — file is never truncated; always old or new, never partial
        os.replace(tmp_path, str(CMS_CACHE_FILE))
        tmp_path = None  # rename succeeded — no cleanup needed
        logging.debug(f"CMS cache saved ({len(_CMS_META_CACHE)} entries)")
    except Exception as e:
        logging.error(f"Failed to save CMS cache: {type(e).__name__}: {e}")
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def load_cms_cache() -> None:
    """Load CMS metadata cache from disk. Log errors instead of silently failing."""
    global _CMS_META_CACHE, _SKU_PID_CACHE
    if not CMS_CACHE_FILE.exists():
        logging.debug(f"CMS cache file not found: {CMS_CACHE_FILE}")
        return
    
    try:
        with open(CMS_CACHE_FILE, "r", encoding="utf-8") as f:
            _CMS_META_CACHE = json.load(f)
            _SKU_PID_CACHE = {}
            for k, v in _CMS_META_CACHE.items():
                if not isinstance(v, dict):
                    continue
                pid = v.get("productId") or v.get("product_id")
                if isinstance(pid, str) and pid.strip():
                    _SKU_PID_CACHE[k.strip()] = pid.strip()
        logging.info(f"CMS cache loaded ({len(_CMS_META_CACHE)} entries, {len(_SKU_PID_CACHE)} PIDs)")
    except json.JSONDecodeError as e:
        logging.warning(f"CMS cache corrupted (invalid JSON): {e} — will refetch")
        _CMS_META_CACHE = {}
        _SKU_PID_CACHE = {}
    except IOError as e:
        logging.error(f"Failed to read CMS cache: {e}")
    except Exception as e:
        logging.error(f"Unexpected error loading CMS cache: {type(e).__name__}: {e}")


# ==========================
# PRODUCT ID RESOLUTION (CMS)
# ==========================

# Shared session for CMS API calls — reuses TCP connections (HTTP keep-alive)
# across batches, eliminating TLS handshake overhead on subsequent requests.
_CMS_SESSION: Optional[requests.Session] = None


def _get_cms_session() -> requests.Session:
    """Get or create a shared requests.Session with connection pooling."""
    global _CMS_SESSION
    if _CMS_SESSION is None:
        _CMS_SESSION = requests.Session()
        _CMS_SESSION.headers.update({"User-Agent": "SKU-Automation/1.0"})
        # Increase pool size for parallel batch fetches
        adapter = HTTPAdapter(
            pool_connections=8, pool_maxsize=8, max_retries=0
        )
        _CMS_SESSION.mount("https://", adapter)
        _CMS_SESSION.mount("http://", adapter)
    return _CMS_SESSION


def fetch_cms_metadata_for_skus(skus: List[str]) -> Dict[str, Dict[str, Any]]:
    meta: Dict[str, Dict[str, Any]] = {}

    unique = sorted(
        {
            _clean_sku(sku)
            for sku in skus
            if sku is not None and _clean_sku(sku) != ""
        }
    )
    if not unique:
        return meta

    from concurrent.futures import ThreadPoolExecutor, as_completed

    def fetch_batch(batch: List[str], primary_url: str, fallback_url: str) -> Dict[str, Dict[str, Any]]:
        sku_param = ",".join(batch)
        urls_to_try = [primary_url, fallback_url]  # Primary: East; Fallback: West
        session = _get_cms_session()
        
        for url in urls_to_try:
            full_url = url.rstrip("/") + "/skus"
            endpoint_name = "East" if url == primary_url else "West"
            
            for attempt in range(1, CMS_RETRY_COUNT + 1):
                try:
                    resp = session.get(
                        full_url,
                        params={"skuIds": sku_param},
                        timeout=CMS_TIMEOUT_SEC,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        batch_meta: Dict[str, Dict[str, Any]] = {}
                        for item in data.get("skuInfo", []):
                            sid = str(item.get("skuId") or "").strip()
                            if sid:
                                batch_meta[sid] = item
                        if batch_meta:
                            logging.debug(f"CMS {endpoint_name} endpoint successful for batch ({len(batch)} SKUs)")
                        return batch_meta
                    if 500 <= resp.status_code < 600 and attempt < CMS_RETRY_COUNT:
                        # Exponential backoff with jitter: (0.1 × 2^attempt) + random(0, 0.1s)
                        base_delay = 0.1 * (2 ** attempt)
                        jitter = random.uniform(0, 0.1)
                        sleep_time = min(base_delay + jitter, 2.0)  # Cap at 2s
                        logging.debug(f"CMS {endpoint_name} 5xx, retrying in {sleep_time:.2f}s")
                        time.sleep(sleep_time)
                        continue
                    elif 500 <= resp.status_code < 600:
                        logging.warning(f"CMS {endpoint_name} returned 5xx; trying fallback")
                        break  # Try next URL
                    else:
                        return {}  # Non-5xx errors are permanent
                except requests.Timeout:
                    if attempt < CMS_RETRY_COUNT:
                        sleep_time = min(0.1 * (2 ** attempt), 2.0) + random.uniform(0, 0.1)
                        logging.debug(f"CMS {endpoint_name} timeout, retrying in {sleep_time:.2f}s")
                        time.sleep(sleep_time)
                    else:
                        logging.warning(f"CMS {endpoint_name} timeout (final attempt)")
                        break
                except RequestException as e:
                    if attempt < CMS_RETRY_COUNT:
                        sleep_time = min(0.1 * (2 ** attempt), 2.0) + random.uniform(0, 0.1)
                        logging.debug(f"CMS {endpoint_name} error: {type(e).__name__}, retrying in {sleep_time:.2f}s")
                        time.sleep(sleep_time)
                    else:
                        logging.debug(f"CMS {endpoint_name} request failed: {type(e).__name__}; trying fallback")
                        break  # Try next URL
                except ValueError:
                    return {}  # JSON parse error is permanent
        
        # Both URLs failed
        logging.error(f"CMS metadata fetch failed for batch ({len(batch)} SKUs) — both East and West endpoints unreachable")
        return {}

    batches = [
        unique[i : i + CMS_BATCH_SIZE] for i in range(0, len(unique), CMS_BATCH_SIZE)
    ]

    # Scale workers with batch count (up to 8) for faster parallel fetching
    cms_workers = min(8, len(batches))
    with ThreadPoolExecutor(max_workers=cms_workers) as executor:
        futures = {executor.submit(fetch_batch, batch, CMS_BASE_URL, CMS_FALLBACK_URL): batch for batch in batches}
        for future in as_completed(futures):
            batch_meta = future.result()
            meta.update(batch_meta)

    logging.info(
        f"CMS metadata fetched for {len(meta)} of {len(unique)} unique SKUs"
    )
    return meta


def resolve_product_id(sku: str) -> Optional[str]:
    key = (sku or "").strip()
    if not key:
        return None
    pid = _SKU_PID_CACHE.get(key)
    if pid:
        return pid
    logging.warning(f"SKU {key} | Product ID not found in CMS cache")
    return None


# ==========================
# URL BUILDER
# ==========================

def get_product_page_url(sku: str, product_id: str, locale: str) -> str:
    loc = normalize_locale(locale)
    clean_pid = str(product_id).strip().lstrip("P")
    if loc == "ca":
        return (
            f"{BASE_URL_CA}/product/P{clean_pid}?"
            f"skuId={sku}&country_switch=ca&lang=en"
        )
    return (
        f"{BASE_URL_US}/product/P{clean_pid}?"
        f"skuId={sku}&country_switch=us&lang=en"
    )


# ==========================
# PRICE EXTRACTION
# ==========================

def _is_valid_product_page(driver: webdriver.Chrome) -> bool:
    """
    Check if the current page is a valid Sephora PDP (Product Detail Page).
    Returns False for 404s, error pages, "product not carried", etc.
    """
    try:
        current_url = (driver.current_url or "").lower()
        # URL-based detection
        if "/error/" in current_url or current_url.endswith("/error"):
            return False
        if "productnotcarried" in current_url:
            return False
        if "/404" in current_url:
            return False
    except Exception:
        pass

    # Body text detection for error states (check BEFORE waiting for product_name
    # so we don't waste time waiting on a definite error page)
    try:
        body_text = (driver.find_element(By.TAG_NAME, "body").text or "")[:3000].lower()
        error_indicators = [
            "page you're looking for cannot be found",
            "page you\u2019re looking for cannot be found",
            "this product is not available",
            "product not carried",
            "we couldn't find that page",
            "we couldn\u2019t find that page",
            "sorry, this page isn't available",
            "sorry, this page isn\u2019t available",
        ]
        for indicator in error_indicators:
            if indicator in body_text:
                return False
    except Exception:
        pass

    # Wait for any PDP marker — product_name, ATB button, or OOS button.
    _PDP_MARKERS = (
        "[data-at='product_name'], "
        "[data-at='add_to_basket_btn'], "
        "[data-at='out_of_stock_btn']"
    )
    try:
        WebDriverWait(driver, 5).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, _PDP_MARKERS))
        )
        return True
    except Exception:
        pass

    # Final fallback: check if product_name exists without wait
    try:
        product_name_els = driver.find_elements(
            By.CSS_SELECTOR, "[data-at='product_name']"
        )
        if product_name_els:
            return True
    except Exception:
        pass

    return False


def _extract_prices_from_dom(driver: webdriver.Chrome) -> Tuple[Optional[str], Optional[str]]:
    """
    Single-round-trip JS extraction: reads ALL price signals from the DOM
    in one execute_script call, eliminating multi-IPC race conditions where
    the sale price element hydrates between separate find_elements calls.

    Returns (original_price, sale_price) or (None, None).
    """
    _PRICE_EXTRACT_JS = """
    var result = {sale: null, original: null, generic: [], jsonLd: null};

    // ── data-at selectors (highest reliability) ─────────────────────────
    var priceRe = /\\$\\d{1,3}(?:[,\\d]*)(?:\\.\\d{2})?/g;

    function extractFirst(selector) {
        var els = document.querySelectorAll(selector);
        for (var i = 0; i < els.length; i++) {
            var t = (els[i].innerText || els[i].textContent || '').trim();
            if (!t || t.charAt(0) !== '$') continue;
            var m = t.match(priceRe);
            if (m && m.length) return m;
        }
        return null;
    }

    var saleMatches = extractFirst("[data-at='price_sale']");
    if (saleMatches) result.sale = saleMatches[0];

    var origMatches = extractFirst("[data-at='price_original']");
    if (origMatches) {
        result.original = origMatches.length > 1
            ? origMatches[origMatches.length - 1] : origMatches[0];
    }

    // ── Generic <b> selectors (fallback) ────────────────────────────────
    var noiseRe = /klarna|afterpay|affirm|4\\s*payments|pay\\s*in\\s*\\d|installment|auto.?replenish/i;
    var genericSels = [
        'span.css-18jtttk b', 'div.css-y5yat9 b',
        "span[class*='price'] b", "div[class*='price'] b"
    ];
    var seen = {};
    for (var s = 0; s < genericSels.length; s++) {
        var elems = document.querySelectorAll(genericSels[s]);
        for (var j = 0; j < elems.length; j++) {
            var txt = (elems[j].innerText || elems[j].textContent || '').trim();
            if (!txt || txt.charAt(0) !== '$' || seen[txt]) continue;
            // Check parent for installment noise
            var parent = elems[j].parentElement;
            if (parent && noiseRe.test(parent.innerText || '')) continue;
            seen[txt] = true;
            result.generic.push(txt);
            if (result.generic.length >= 2) break;
        }
        if (result.generic.length >= 2) break;
    }

    // ── Scoped text regex (tertiary fallback) ───────────────────────────
    if (!result.sale && !result.original && result.generic.length === 0) {
        var container = document.querySelector(
            '[data-comp*="ProductDetails"],'
          + '[data-comp*="ProductPage"],'
          + '[data-at="product_detail"]'
        );
        var areaText = container
            ? (container.innerText || '')
            : (document.body.innerText || '').substring(0, 2000);
        if (areaText) {
            var lines = areaText.split('\\n');
            var filtered = [];
            for (var k = 0; k < lines.length; k++) {
                if (!noiseRe.test(lines[k])) filtered.push(lines[k]);
            }
            var allText = filtered.join('\\n');
            var rm = allText.match(priceRe);
            if (rm) {
                var rSeen = {};
                for (var r = 0; r < rm.length && result.generic.length < 2; r++) {
                    if (!rSeen[rm[r]]) {
                        rSeen[rm[r]] = true;
                        result.generic.push(rm[r]);
                    }
                }
            }
        }
    }

    // ── JSON-LD structured data (quaternary fallback) ────────────────────
    try {
        var scripts = document.querySelectorAll("script[type='application/ld+json']");
        for (var q = 0; q < scripts.length; q++) {
            var raw = scripts[q].textContent || '';
            if (raw.indexOf('"price"') >= 0 || raw.indexOf('"lowPrice"') >= 0) {
                var data = JSON.parse(raw);
                if (Array.isArray(data) && data.length) data = data[0];
                var offers = (data && data.offers) || {};
                result.jsonLd = {
                    price: offers.price || null,
                    low:   offers.lowPrice || null,
                    high:  offers.highPrice || null
                };
                break;
            }
        }
    } catch(e) {}

    return result;
    """
    try:
        r = driver.execute_script(_PRICE_EXTRACT_JS)
    except Exception:
        return None, None

    if not r or not isinstance(r, dict):
        return None, None

    sale = r.get("sale")
    original = r.get("original")

    # Strategy 1: data-at selectors
    if sale and original:
        return original, sale
    if sale and not original:
        return sale, sale
    if original and not sale:
        # Only original found — but don't return yet; check generics
        # which may have the sale price that data-at missed during hydration
        pass

    # Strategy 2: generic selectors
    generic = r.get("generic") or []

    def _price_val(s):
        """Extract numeric value from price string for magnitude comparison."""
        try:
            return float(re.sub(r'[^\d.]', '', s or ''))
        except (ValueError, TypeError):
            return 0.0

    if original and len(generic) >= 1:
        # If the generic list has a price different from original, that's likely sale
        for gp in generic:
            if gp != original:
                return original, gp
        # All generic match original — it's a non-sale item
        return original, original
    if len(generic) >= 2:
        # Use magnitude to determine order: higher = original, lower = sale
        # DOM order isn't guaranteed (sale can appear before or after original)
        v0, v1 = _price_val(generic[0]), _price_val(generic[1])
        if v0 >= v1:
            return generic[0], generic[1]  # generic[0] is original (higher)
        else:
            return generic[1], generic[0]  # generic[1] is original (higher)
    if len(generic) == 1:
        if original and generic[0] != original:
            return original, generic[0]
        return generic[0], generic[0]
    if original:
        return original, original

    # Strategy 3: JSON-LD
    jld = r.get("jsonLd")
    if jld and isinstance(jld, dict):
        low = jld.get("low")
        high = jld.get("high")
        price = jld.get("price")
        if low and high:
            return str(high), str(low)
        if price:
            return str(price), str(price)

    return None, None


# Klarna/Afterpay noise filter (module-level, compiled once)
_INSTALLMENT_NOISE_PATTERNS = re.compile(
    r"(klarna|afterpay|affirm|4\s*payments|pay\s*in\s*\d|installment|auto.?replenish)",
    re.IGNORECASE
)


def get_prices(driver: webdriver.Chrome, product_url: str, locale: str):
    # ── Cache-bust: clear HTTP cache BEFORE navigation ───────────────────
    # CDN and browser-level caches can serve stale HTML where the sale price
    # hasn't been updated yet. Clearing before driver.get() ensures a fresh
    # network fetch.
    try:
        driver.execute_cdp_cmd("Network.clearBrowserCache", {})
    except Exception:
        pass

    driver.get(product_url)

    # ── Phase 1: Wait for the page shell (product_name or any price) ─────
    _SHELL_SELECTORS = (
        "[data-at='product_name'],"
        "[data-at='price_original'],"
        "[data-at='price_sale'],"
        "span.css-18jtttk b,"
        "div.css-y5yat9 b,"
        "span[class*='price'],"
        "div[class*='price']"
    )
    try:
        WebDriverWait(driver, PRICE_WAIT_TIMEOUT).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, _SHELL_SELECTORS))
        )
    except Exception:
        pass

    # ── Guard: Verify we're on a valid product page ──────────────────────
    # NOTE: Refresh-retry REMOVED — it added ~20s per invalid page with zero
    # success rate in production logs. If the first load is invalid (404,
    # discontinued, not-carried), a refresh won't change that. The retry
    # phase handles transient failures at the batch level.
    if not _is_valid_product_page(driver):
        logging.warning(f"[PRICE] Not a valid PDP — returning no prices for {product_url}")
        return None, None

    # ── Phase 2: Wait for SPA price hydration ────────────────────────────
    # The page shell loads first (product_name appears), then React hydrates
    # the price components asynchronously. The sale price element often
    # renders 200-800ms AFTER the original price. We poll until BOTH price
    # selectors are populated, or until timeout.
    _PRICE_HYDRATION_JS = """
        var sale = document.querySelector("[data-at='price_sale']");
        var orig = document.querySelector("[data-at='price_original']");
        // Check if at least one price element has visible $ text
        var saleOk = sale && /\\$/.test(sale.innerText || '');
        var origOk = orig && /\\$/.test(orig.innerText || '');
        // If both exist and both have text → fully hydrated
        if (saleOk && origOk) return 'both';
        // If only original → might be non-sale OR sale not yet hydrated
        if (origOk) return 'orig_only';
        // Check generic price elements as fallback signal
        var bolds = document.querySelectorAll('span.css-18jtttk b');
        var count = 0;
        for (var i = 0; i < bolds.length; i++) {
            if (/^\\$/.test((bolds[i].innerText || '').trim())) count++;
        }
        if (count >= 2) return 'generic_both';
        if (count === 1) return 'generic_one';
        if (saleOk) return 'sale_only';
        return 'none';
    """

    # Poll for up to 2 seconds for the sale price to hydrate.
    # If we see 'orig_only' or 'generic_one', keep waiting — the sale price
    # may still be incoming. Stop early if we get 'both' or 'generic_both'.
    _hydration_deadline = time.time() + 2.0
    _hydration_state = "none"
    while time.time() < _hydration_deadline:
        try:
            _hydration_state = driver.execute_script(_PRICE_HYDRATION_JS) or "none"
        except Exception:
            break
        if _hydration_state in ("both", "generic_both"):
            break  # Fully hydrated — proceed immediately
        if _hydration_state == "sale_only":
            break  # Sale found, original might come from generic
        time.sleep(0.12)

    # ── Phase 3: Extract all prices in a single JS round-trip ────────────
    # This eliminates the multi-IPC race condition where separate
    # find_elements calls see the DOM at different hydration states.
    original_price, sale_price = _extract_prices_from_dom(driver)

    # ── Phase 4: Safety net — if only one price found and hydration was
    # partial, do one final re-read after a brief settle ──────────────────
    if original_price and sale_price and original_price == sale_price:
        if _hydration_state in ("orig_only", "generic_one", "none"):
            # We got identical prices but hydration wasn't complete.
            # Brief settle then re-extract — catches late-arriving sale price.
            time.sleep(0.3)
            retry_orig, retry_sale = _extract_prices_from_dom(driver)
            if retry_orig and retry_sale and retry_orig != retry_sale:
                original_price, sale_price = retry_orig, retry_sale

    return original_price, sale_price


# ==========================
# AVAILABILITY + ATB
# ==========================

def _wait_for_atb_button(driver: webdriver.Chrome, timeout: float = 12.0) -> None:
    """
    Single-phase wait for any signal that the PDP shell is rendered
    (product name OR any ATB/OOS button).  Phase-2 removed — the
    check_availability_and_cart find_btn() loop handles late-appearing buttons.
    """
    SHELL_CSS = ", ".join([
        "button[data-at='add_to_basket_btn']",
        "button[data-at='add_to_basket_btn_small_view']",
        "button[data-at='add_to_basket_btn_sticky']",
        "button[data-at='out_of_stock_btn']",
        "[data-at='product_name']",
        "h1[data-at='product_name']",
    ])

    try:
        WebDriverWait(driver, timeout).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, SHELL_CSS))
        )
    except Exception:
        return


def check_availability_and_cart(driver: webdriver.Chrome) -> str:
    """
    5-signal ATB success detection with extended timeouts and improved
    MutationObserver to eliminate the most common false-negative causes.

    KEY FIXES vs previous version:
    ─────────────────────────────
    1. MutationObserver now also watches for the basket_count element being
       ADDED to the DOM from scratch (empty-cart case where badge doesn't
       exist at arm time — the body observer now fires 'badge_appeared' and
       immediately attaches a child observer to the new badge element).

    2. WebDriverWait polling window: 20s → 35s (poll_frequency 0.1 → 0.15).
       Extended settle sub-windows raised to 3.5s each.

    3. Explicit fallback cart-count polling loop (10 × 0.5s = 5s) runs after
       all signal checks fail — catches cases where the badge updates but the
       observer/modal/toast all miss it.

    4. Retry wait between first and second click: 0.8s → 1.5s.

    5. _wait_for_atb_button default timeout: 12s → 20s (phase-2: 6s → 10s).

    6. NEW — Network (XHR/fetch) intercept: JS hooks window.fetch and
       XMLHttpRequest BEFORE the click to detect a successful /basket API
       call. Checked first in _check_all_signals — fires even when the DOM
       update lags behind the network response.

    7. NEW — Stable cart baseline: reads the cart count 3 times with 300ms
       gaps and uses the stable value to eliminate transient DOM flicker from
       corrupting the pre-click baseline.

    8. NEW — Post-click grace window: 0.8s sleep immediately after the click
       fires, before the WebDriverWait poll starts. Avoids missing ultra-fast
       UI transitions that complete before the first poll tick.

    9. NEW — URL redirect fallback: checks whether the page has navigated to
       a basket URL before returning RETRY_NEEDED.
    """
    import time
    from selenium.common.exceptions import (
        StaleElementReferenceException,
        ElementClickInterceptedException,
        ElementNotInteractableException,
        MoveTargetOutOfBoundsException,
    )

    _wait_for_atb_button(driver, timeout=5.0)

    try:
        driver.execute_script("window.scrollTo(0, 600);")
    except Exception:
        pass

    CART_BADGE_SELECTOR = "div[data-at='basket_count']"
    OOS_BUTTON_SELECTOR = "button[data-at='out_of_stock_btn']"
    ATB_MODAL_SELECTOR  = "div[data-at='atb_modal']"

    ADD_BUTTON_SELECTORS = [
        "button[data-at='add_to_basket_btn']",
        "button[data-at='add_to_basket_btn_small_view']",
        "button[data-at='add_to_basket_btn_sticky']",
    ]

    _atb_xpath_base = (
        "//button[@data-at='add_to_basket_btn' or "
        "@data-at='add_to_basket_btn_small_view' or "
        "@data-at='add_to_basket_btn_sticky']"
    )
    _lower_fn = "translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')"

    # Dismiss any ATB modal left over from the previous SKU
    try:
        if driver.find_elements(By.CSS_SELECTOR, ATB_MODAL_SELECTOR):
            from selenium.webdriver.common.keys import Keys
            driver.find_element(By.CSS_SELECTOR, "body").send_keys(Keys.ESCAPE)
            time.sleep(0.15)
    except Exception:
        pass

    # ── Signal 3: robust cart count via JS innerText ──────────────────────────
    _COUNT_JS = """
        var el = document.querySelector("[data-at='basket_count']");
        if (!el) return -1;
        var txt = (el.innerText || el.textContent || '').trim();
        var m = txt.match(/\\d+/);
        return m ? parseInt(m[0], 10) : 0;
    """

    def get_cart_count(drv: webdriver.Chrome) -> int:
        try:
            val = drv.execute_script(_COUNT_JS)
            return int(val) if val is not None else 0
        except Exception:
            return 0

    def cart_changed(baseline: int, current: int) -> bool:
        if baseline == -1 and current > 0:
            return True   # badge appeared (was absent = empty cart)
        if baseline >= 0 and current > baseline:
            return True   # count increased
        return False

    # ── Signal 4: button state change detection ───────────────────────────────
    _BTN_SUCCESS_TEXT = {
        "added", "in basket", "in your basket", "item added",
        "added to basket", "added to bag", "in bag"
    }

    def btn_succeeded(btn_el) -> bool:
        try:
            if not btn_el.is_enabled():
                txt = btn_el.text.strip().lower()
                if txt not in {"out of stock", "coming soon", "rouge exclusive",
                               "app exclusive", "available in store only", ""}:
                    return True
        except Exception:
            pass
        try:
            if any(s in btn_el.text.strip().lower() for s in _BTN_SUCCESS_TEXT):
                return True
        except Exception:
            pass
        try:
            aria = btn_el.get_attribute("aria-label") or ""
            if any(s in aria.lower() for s in _BTN_SUCCESS_TEXT):
                return True
        except Exception:
            pass
        return False

    # ── Signal 5: toast / snackbar / notification ─────────────────────────────
    _TOAST_SELECTORS = [
        "[data-at='toast_message']", "[data-at='snackbar']",
        "[data-at='notification']", "[class*='Toast']", "[class*='toast']",
        "[class*='Snackbar']", "[class*='snackbar']",
        "[role='alert']", "[role='status']",
    ]
    _TOAST_SUCCESS_KW = ["added", "basket", "cart", "bag", "success", "item"]

    _TOAST_COMBINED_CSS = ", ".join(_TOAST_SELECTORS)

    def toast_succeeded(drv: webdriver.Chrome) -> bool:
        try:
            for el in drv.find_elements(By.CSS_SELECTOR, _TOAST_COMBINED_CSS):
                txt = (el.text or "").strip().lower()
                if txt and any(kw in txt for kw in _TOAST_SUCCESS_KW):
                    return True
        except Exception:
            pass
        return False

    # ── Signal 0: Network (XHR / fetch) intercept ────────────────────────────
    # FIX 1 (NEW — MOST IMPORTANT): Hooks window.fetch and XMLHttpRequest
    # BEFORE the click fires. Any /basket API call that returns HTTP 200 sets
    # window.__atb_network_success = true. This fires even when the DOM badge
    # or modal update is delayed, making it the earliest possible signal.
    # Checked FIRST in _check_all_signals so it short-circuits all other checks.
    _NETWORK_OBSERVER_JS = """
        window.__atb_network_success = false;
        window.__atb_network_url     = '';

        (function() {
            // ── fetch hook ────────────────────────────────────────────────────
            var origFetch = window.fetch;
            window.fetch = function() {
                return origFetch.apply(this, arguments).then(function(res) {
                    try {
                        var url = res.url || '';
                        if (url.includes('/basket') && res.status === 200) {
                            window.__atb_network_success = true;
                            window.__atb_network_url     = url;
                        }
                    } catch(e) {}
                    return res;
                });
            };

            // ── XMLHttpRequest hook ───────────────────────────────────────────
            var origOpen = XMLHttpRequest.prototype.open;
            XMLHttpRequest.prototype.open = function(method, url) {
                this._atb_url = url;
                return origOpen.apply(this, arguments);
            };

            var origSend = XMLHttpRequest.prototype.send;
            XMLHttpRequest.prototype.send = function() {
                this.addEventListener('load', function() {
                    try {
                        if (this._atb_url && this._atb_url.includes('/basket')
                                && this.status === 200) {
                            window.__atb_network_success = true;
                            window.__atb_network_url     = this._atb_url;
                        }
                    } catch(e) {}
                });
                return origSend.apply(this, arguments);
            };
        })();
    """

    def network_succeeded(drv: webdriver.Chrome) -> bool:
        try:
            return bool(drv.execute_script(
                "return window.__atb_network_success === true;"
            ))
        except Exception:
            return False

    # ── Signal 1: MutationObserver JS ─────────────────────────────────────────
    # FIX: Observer now also watches for basket_count being ADDED to the DOM.
    # Previously, if the cart was empty, `badge` was null at arm time so no
    # badge-level observer was attached. After ATB the badge appeared but
    # nothing fired → false negative.
    # Now the body observer catches `da === 'basket_count'` additions AND
    # immediately attaches a child observer to the newly appeared badge.
    _OBSERVER_JS = """
        window.__seph_atb_ok   = false;
        window.__seph_atb_what = '';

        function attachBadgeObserver(badgeEl) {
            new MutationObserver(function() {
                window.__seph_atb_ok   = true;
                window.__seph_atb_what = 'badge_mutated';
            }).observe(badgeEl, {childList:true, subtree:true,
                                 characterData:true, attributes:true});
        }

        var badge = document.querySelector("[data-at='basket_count']");
        if (badge) {
            attachBadgeObserver(badge);
        }

        new MutationObserver(function(mutations) {
            for (var i = 0; i < mutations.length; i++) {
                var added = mutations[i].addedNodes;
                for (var j = 0; j < added.length; j++) {
                    var n = added[j];
                    if (n.nodeType !== 1) continue;
                    var da = n.getAttribute ? n.getAttribute('data-at') : '';

                    // ATB confirmation modal
                    if (da === 'atb_modal' ||
                        (n.querySelector && n.querySelector("[data-at='atb_modal']"))) {
                        window.__seph_atb_ok   = true;
                        window.__seph_atb_what = 'modal_added';
                    }

                    // FIX: basket_count badge appeared from scratch (empty cart)
                    if (da === 'basket_count') {
                        window.__seph_atb_ok   = true;
                        window.__seph_atb_what = 'badge_appeared';
                        attachBadgeObserver(n);
                    } else if (n.querySelector) {
                        var newBadge = n.querySelector("[data-at='basket_count']");
                        if (newBadge) {
                            window.__seph_atb_ok   = true;
                            window.__seph_atb_what = 'badge_appeared_nested';
                            attachBadgeObserver(newBadge);
                        }
                    }
                }
            }
        }).observe(document.body, {childList:true, subtree:true});
    """

    def observer_fired(drv: webdriver.Chrome) -> bool:
        try:
            return bool(drv.execute_script("return window.__seph_atb_ok === true;"))
        except Exception:
            return False

    # ── Combined JS: read all fast signals in ONE round-trip ──────────────────
    # Previously _check_all_signals made 3+ separate execute_script calls plus
    # find_elements per poll tick (~15 Selenium commands). This single JS call
    # replaces network_succeeded + get_cart_count + observer_fired + modal check
    # with ONE round-trip, cutting per-tick overhead from ~150ms to ~20ms.
    _COMBINED_SIGNAL_JS = """
        var el = document.querySelector("[data-at='basket_count']");
        var cart = -1;
        if (el) {
            var txt = (el.innerText || el.textContent || '').trim();
            var m = txt.match(/\\d+/);
            cart = m ? parseInt(m[0], 10) : 0;
        }
        // Button state check (避免 separate Selenium IPC)
        var btnOk = false;
        var btnSel = arguments[0];
        if (btnSel) {
            try {
                var b = (typeof btnSel === 'string') ?
                        document.querySelector(btnSel) : btnSel;
                if (b) {
                    var bt = (b.innerText || '').trim().toLowerCase();
                    var ba = (b.getAttribute('aria-label') || '').toLowerCase();
                    var kws = ['added','in basket','in your basket','item added',
                               'added to basket','added to bag','in bag'];
                    for (var i=0; i<kws.length; i++) {
                        if (bt.indexOf(kws[i])>=0 || ba.indexOf(kws[i])>=0) {
                            btnOk = true; break;
                        }
                    }
                    if (!btnOk && b.disabled) {
                        var skip = ['out of stock','coming soon','rouge exclusive',
                                    'app exclusive','available in store only',''];
                        if (skip.indexOf(bt) < 0) btnOk = true;
                    }
                }
            } catch(e) {}
        }
        // Toast check
        var toastOk = false;
        try {
            var tSel = "[data-at='toast_message'],[data-at='snackbar']," +
                       "[data-at='notification'],[class*='Toast'],[class*='toast']," +
                       "[class*='Snackbar'],[class*='snackbar'],[role='alert'],[role='status']";
            var toasts = document.querySelectorAll(tSel);
            var tkws = ['added','basket','cart','bag','success','item'];
            for (var j=0; j<toasts.length; j++) {
                var tt = (toasts[j].innerText || '').trim().toLowerCase();
                if (tt) {
                    for (var k=0; k<tkws.length; k++) {
                        if (tt.indexOf(tkws[k])>=0) { toastOk = true; break; }
                    }
                }
                if (toastOk) break;
            }
        } catch(e) {}
        return {
            network:  (window.__atb_network_success === true),
            observer: (window.__seph_atb_ok === true),
            cart:     cart,
            modal:    !!document.querySelector("div[data-at='atb_modal']"),
            btnOk:    btnOk,
            toastOk:  toastOk
        };
    """

    def _check_all_signals(drv, baseline, btn_el, label="") -> Optional[str]:
        """Poll all 7 signals in a single JS round-trip (zero extra IPC)."""
        try:
            sigs = drv.execute_script(_COMBINED_SIGNAL_JS, selector_used)
        except Exception:
            return None

        if sigs.get("network"):
            return f"Add to Basket success: Network Call{label}"

        raw_cart = sigs.get("cart")
        cur = int(raw_cart) if raw_cart is not None else 0

        if sigs.get("observer"):
            if sigs.get("modal"):
                return f"Add to Basket success: Confirmation Modal Found{label}"
            if cart_changed(baseline, cur):
                return f"Add to Basket success: Cart Count Increased{label}"
            return f"Add to Basket success: Cart DOM Changed{label}"

        if sigs.get("modal"):
            return f"Add to Basket success: Confirmation Modal Found{label}"
        if cart_changed(baseline, cur):
            return f"Add to Basket success: Cart Count Increased{label}"

        # Button + toast now checked inside JS — no extra Selenium calls
        if sigs.get("btnOk"):
            return f"Add to Basket success: Button State Changed{label}"
        if sigs.get("toastOk"):
            return f"Add to Basket success: Toast Notification{label}"
        return None

    # ── Fallback: explicit cart-count polling loop ────────────────────────────
    # FIX: Added as a last-resort signal. Polls the cart count directly for up
    # to 5s (10 × 0.5s). Catches cases where the badge updates but the
    # observer/modal/toast all miss the change window.
    def _poll_cart_count_fallback(
        drv: webdriver.Chrome,
        baseline: int,
        label: str = "",
        max_polls: int = 10,
        interval: float = 0.5,
    ) -> Optional[str]:
        for _ in range(max_polls):
            time.sleep(interval)
            cur = get_cart_count(drv)
            if cart_changed(baseline, cur):
                return f"Add to Basket success: Cart Count Increased{label} (fallback poll)"
            # Also re-check toast/modal while we're here
            try:
                if drv.find_elements(By.CSS_SELECTOR, ATB_MODAL_SELECTOR):
                    return f"Add to Basket success: Confirmation Modal Found{label} (fallback poll)"
            except Exception:
                pass
            if toast_succeeded(drv):
                return f"Add to Basket success: Toast Notification{label} (fallback poll)"
        return None

    # ── CDP physical click helper ─────────────────────────────────────────────
    def _cdp_click(btn_el) -> bool:
        try:
            rect = driver.execute_script(
                "var r = arguments[0].getBoundingClientRect();"
                "return {x: r.left + r.width/2, y: r.top + r.height/2};",
                btn_el
            )
            if not rect:
                return False
            x, y = int(rect["x"]), int(rect["y"])
            for etype in ("mousePressed", "mouseReleased"):
                driver.execute_cdp_cmd("Input.dispatchMouseEvent", {
                    "type": etype, "x": x, "y": y,
                    "button": "left", "clickCount": 1, "modifiers": 0,
                })
            logging.debug(f"ATB: CDP click dispatched at ({x},{y})")
            return True
        except Exception as e:
            logging.debug(f"ATB: CDP click failed: {e}")
            return False

    def find_btn():
        for sel in ADD_BUTTON_SELECTORS:
            try:
                c = driver.find_element(By.CSS_SELECTOR, sel)
                if c.is_displayed():
                    return c, sel
            except Exception:
                continue
        for sel in ADD_BUTTON_SELECTORS:
            try:
                c = driver.find_element(By.CSS_SELECTOR, sel)
                return c, sel
            except Exception:
                continue
        return None, None

    btn, selector_used = find_btn()

    if btn is None:
        try:
            WebDriverWait(driver, 4).until(
                EC.presence_of_element_located(
                    (By.CSS_SELECTOR, ", ".join(ADD_BUTTON_SELECTORS))
                )
            )
            btn, selector_used = find_btn()
        except Exception:
            pass

    # ── No ATB button — classify page state ───────────────────────────────────
    if btn is None:
        try:
            oos_els = driver.find_elements(By.CSS_SELECTOR, OOS_BUTTON_SELECTOR)
            if oos_els:
                oos_text = oos_els[0].text.strip().lower()
                if "coming soon" in oos_text:
                    return "Out of Stock (Coming Soon)"
                return "Out of Stock"
        except Exception:
            pass
        try:
            if driver.find_elements(By.XPATH,
                    f"{_atb_xpath_base}[contains({_lower_fn}, 'rouge exclusive')]"):
                return "Rouge Exclusive"
            if driver.find_elements(By.XPATH,
                    f"{_atb_xpath_base}[contains({_lower_fn}, 'app exclusive')]"):
                return "App Exclusive – Not purchasable on web"
            if driver.find_elements(By.XPATH,
                    f"{_atb_xpath_base}[contains({_lower_fn}, 'available in store only')]"):
                return "Available in Store Only"
        except Exception:
            pass
        return "Add to Basket failed: Button not found"

    # ── StaleElementReferenceException-safe is_enabled() check ───────────────
    _enabled = True
    _btn_text_for_disabled = ""
    for _attempt in range(3):
        try:
            _enabled = btn.is_enabled()
            _btn_text_for_disabled = btn.text.strip().lower()
            break
        except StaleElementReferenceException:
            btn, selector_used = find_btn()
            if btn is None:
                return "Add to Basket failed: Button not found"
        except Exception:
            break

    if not _enabled:
        if "rouge exclusive" in _btn_text_for_disabled:
            return "Rouge Exclusive"
        if "app exclusive" in _btn_text_for_disabled:
            return "App Exclusive – Not purchasable on web"
        if "store only" in _btn_text_for_disabled:
            return "Available in Store Only"
        if "coming soon" in _btn_text_for_disabled:
            return "Out of Stock (Coming Soon)"
        if "out of stock" in _btn_text_for_disabled:
            return "Out of Stock"
        return "Add to Basket disabled"

    def _do_click_attempt(current_btn, current_selector, baseline_count, attempt_label=""):
        """
        One complete click + 5-signal confirmation + fallback cart poll.

        FIX: WebDriverWait polling window raised from 20s → 35s.
        FIX: Extended settle window split into 2s + 3s sub-windows so a
             mid-range slow response is caught before the full 5s elapses.
        FIX: Fallback cart-count polling loop (5s) runs after all signals miss.

        Returns: success string | None (btn gone) | "RETRY_NEEDED"
        """
        # Re-ref button fresh to avoid stale element
        try:
            current_btn = WebDriverWait(driver, 3).until(
                EC.element_to_be_clickable((By.CSS_SELECTOR, current_selector))
            )
        except Exception:
            # Wait failed — try a direct find as final attempt
            current_btn, current_selector = find_btn()
            if current_btn is None:
                return None

        driver.execute_script(
            "arguments[0].scrollIntoView({block:'center', behavior:'instant'});",
            current_btn
        )
        time.sleep(0.05)

        # ── Reset stale signal flags from any previous click attempt ───────
        try:
            driver.execute_script(
                "window.__atb_network_success = false;"
                "window.__atb_network_url = '';"
                "window.__seph_atb_ok = false;"
                "window.__seph_atb_what = '';"
            )
        except Exception:
            pass

        # ── Arm network interceptor + MutationObserver BEFORE click ──────────
        # FIX 1: Network hook must be injected before the click so it catches
        #         the very first /basket XHR/fetch that fires on button press.
        # FIX 4: Both observers re-armed together in a single execute_script
        #         call to minimise the gap between arming and click.
        try:
            driver.execute_script(_NETWORK_OBSERVER_JS + "\n" + _OBSERVER_JS)
        except Exception:
            pass

        # ── Click strategy cascade ────────────────────────────────────────────
        click_succeeded = False
        try:
            current_btn.click()
            click_succeeded = True
            logging.debug(f"ATB{attempt_label}: native click fired")
        except (ElementClickInterceptedException, ElementNotInteractableException,
                MoveTargetOutOfBoundsException) as intercept_err:
            logging.warning(
                f"ATB{attempt_label}: native click intercepted "
                f"({type(intercept_err).__name__}) — ESC + JS click"
            )
            try:
                from selenium.webdriver.common.keys import Keys
                driver.find_element(By.CSS_SELECTOR, "body").send_keys(Keys.ESCAPE)
                time.sleep(0.2)
            except Exception:
                pass
            try:
                driver.execute_script("arguments[0].click();", current_btn)
                click_succeeded = True
                logging.debug(f"ATB{attempt_label}: JS click fired after ESC")
            except Exception:
                pass
        except StaleElementReferenceException:
            current_btn, current_selector = find_btn()
            if current_btn is None:
                return None
            try:
                driver.execute_script("arguments[0].click();", current_btn)
                click_succeeded = True
            except Exception:
                pass
        except Exception:
            try:
                driver.execute_script("arguments[0].click();", current_btn)
                click_succeeded = True
            except Exception:
                pass

        if not click_succeeded:
            return "Add to Basket failed: Click could not be executed"

        # ── FIX 4: Post-click grace window ────────────────────────────────────
        # Post-click grace: brief pause for network hook to catch first response.
        time.sleep(0.05)

        # Poll all signals for up to 8s (poll_frequency 0.1)
        # Network signal fires in <2s normally; 8s is generous.
        try:
            WebDriverWait(driver, 8, poll_frequency=0.1).until(
                lambda drv: _check_all_signals(drv, baseline_count, current_btn) is not None
            )
        except Exception:
            pass

        sig = _check_all_signals(driver, baseline_count, current_btn, attempt_label)
        if sig:
            return sig

        # Single settle window (0.2s) — catches signals that arrive just after
        # the WebDriverWait timeout boundary.
        time.sleep(0.2)
        sig = _check_all_signals(driver, baseline_count, current_btn,
                                  f"{attempt_label} (delayed)")
        if sig:
            return sig

        # ── Fallback explicit cart-count poll (3 × 0.1s = 0.3s) ─────────────
        # Compact poll — catches late badge renders without wasting time.
        sig = _poll_cart_count_fallback(
            driver, baseline_count, attempt_label,
            max_polls=3, interval=0.1
        )
        if sig:
            logging.info(f"ATB{attempt_label}: caught by fallback cart poll")
            return sig

        # ── FIX 5: URL redirect fallback ──────────────────────────────────────
        # Some implementations navigate to /basket after a successful ATB
        # instead of updating the badge in-place.
        try:
            if "basket" in driver.current_url.lower():
                return f"Add to Basket success: Redirect{attempt_label}"
        except Exception:
            pass

        return "RETRY_NEEDED"

    # ── FIX 3: Stable cart baseline ───────────────────────────────────────────
    # Reads the cart count 3 times with 300ms gaps. Uses the stable (converged)
    # value to avoid transient DOM flicker corrupting the pre-click baseline.
    def get_stable_cart_count(drv: webdriver.Chrome, retries: int = 2) -> int:
        last = get_cart_count(drv)
        for _ in range(retries):
            time.sleep(0.05)
            cur = get_cart_count(drv)
            if cur == last:
                return cur
            last = cur
        return last

    # Read stable cart count IMMEDIATELY before clicking
    initial_count = get_stable_cart_count(driver)

    # ── First click attempt ───────────────────────────────────────────────────
    try:
        result = _do_click_attempt(btn, selector_used, initial_count)
    except Exception as e:
        if "timed out receiving message from renderer" in str(e).lower():
            raise
        logging.warning(f"ATB: first attempt exception: {e}")
        result = "RETRY_NEEDED"

    if result is None:
        try:
            oos_els = driver.find_elements(By.CSS_SELECTOR, OOS_BUTTON_SELECTOR)
            if oos_els:
                oos_text = oos_els[0].text.strip().lower()
                if "coming soon" in oos_text:
                    return "Out of Stock (Coming Soon)"
                return "Out of Stock"
        except Exception:
            pass
        return "Add to Basket failed: Button disappeared during click"

    if result != "RETRY_NEEDED":
        return result

    logging.warning("ATB: first click produced no signal — retrying")
    time.sleep(0.15)

    btn2, sel2 = find_btn()
    if btn2 is None:
        try:
            oos_els = driver.find_elements(By.CSS_SELECTOR, OOS_BUTTON_SELECTOR)
            if oos_els:
                oos_text = oos_els[0].text.strip().lower()
                if "coming soon" in oos_text:
                    return "Out of Stock (Coming Soon)"
                return "Out of Stock"
        except Exception:
            pass
        return "Add to Basket failed: No Modal/Count Change"

    retry_baseline = get_stable_cart_count(driver)
    try:
        result2 = _do_click_attempt(btn2, sel2, retry_baseline, " (retry)")
    except Exception as e2:
        if "timed out receiving message from renderer" in str(e2).lower():
            raise
        logging.warning(f"ATB retry exception: {e2}")
        result2 = "RETRY_NEEDED"

    if result2 is None:
        try:
            oos_els = driver.find_elements(By.CSS_SELECTOR, OOS_BUTTON_SELECTOR)
            if oos_els:
                oos_text = oos_els[0].text.strip().lower()
                if "coming soon" in oos_text:
                    return "Out of Stock (Coming Soon)"
                return "Out of Stock"
        except Exception:
            pass
        return "Add to Basket failed: Button disappeared during retry"
    if result2 != "RETRY_NEEDED":
        return result2

    # ── Retry 2: CDP physical mouse click — ultimate fallback ─────────────────
    logging.warning("ATB: retry also no signal — attempting CDP physical click")
    btn3, sel3 = find_btn()
    if btn3 is not None:
        cdp_baseline = get_stable_cart_count(driver)
        try:
            driver.execute_script(_OBSERVER_JS)  # re-arm observer
        except Exception:
            pass
        if _cdp_click(btn3):
            time.sleep(0.08)
            # CDP confirmation: 5s poll + single settle
            try:
                WebDriverWait(driver, 5, poll_frequency=0.1).until(
                    lambda drv: _check_all_signals(drv, cdp_baseline, btn3) is not None
                )
            except Exception:
                pass
            sig = _check_all_signals(driver, cdp_baseline, btn3, " (CDP)")
            if sig:
                return sig
            time.sleep(0.3)
            sig = _check_all_signals(driver, cdp_baseline, btn3, " (CDP delayed)")
            if sig:
                return sig
            # FIX: fallback poll after CDP too
            sig = _poll_cart_count_fallback(
                driver, cdp_baseline, " (CDP)",
                max_polls=3, interval=0.15
            )
            if sig:
                logging.info("ATB (CDP): caught by fallback cart poll")
                return sig

    return "Add to Basket failed: No Modal/Count Change"


# ==========================
# PRICE COMPARISON
# ==========================

def clean_price(price: Any) -> str:
    """
    Extract numeric price, handling currency symbols, commas, and locales.
    Examples: '$17.50' → '17.50', '€17,50' → '17.50', '$1,234.99' → '1234.99'
    """
    if price is None:
        return ""

    price_str = str(price).strip()
    if not price_str:
        return ""

    # Preserve negative sign
    is_negative = price_str.startswith('-')

    # Remove everything except digits, commas, periods
    cleaned = re.sub(r'[^\d.,\-]', '', price_str)
    if not cleaned or cleaned in ('-', '.', ','):
        return ""
    if cleaned.startswith('-'):
        cleaned = cleaned[1:]

    # Detect locale format by separator positions:
    #   US/UK: 1,234.99  (comma=thousands, period=decimal)
    #   EU:    1.234,99  (period=thousands, comma=decimal)
    last_comma = cleaned.rfind(',')
    last_period = cleaned.rfind('.')

    if last_comma >= 0 and last_period >= 0:
        # Both separators present — the LAST one is the decimal separator
        if last_comma > last_period:
            # EU format (e.g. 1.234,99): comma is decimal
            cleaned = cleaned.replace('.', '').replace(',', '.')
        else:
            # US format (e.g. 1,234.99): period is decimal
            cleaned = cleaned.replace(',', '')
    elif last_comma >= 0 and last_period < 0:
        # Only commas present — disambiguate by digit count after last comma
        after_comma = cleaned[last_comma + 1:]
        if len(after_comma) == 2:
            # Likely EU decimal: 17,50
            cleaned = cleaned.replace(',', '.')
        else:
            # Likely thousands: 1,234
            cleaned = cleaned.replace(',', '')
    # else: only periods or neither → leave as-is

    # Remove duplicate decimal points
    if cleaned.count('.') > 1:
        parts = cleaned.split('.')
        cleaned = parts[0] + '.' + ''.join(parts[1:])

    # Validate it's a real number
    try:
        float(cleaned)
    except ValueError:
        return ""

    return '-' + cleaned if is_negative else cleaned


def _to_float(s: str) -> Optional[float]:
    """Convert a clean price string to float, or None if empty/unparseable."""
    if not s:
        return None
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def compare_prices(
    fetched_original: Any,
    fetched_sale: Any,
    expected_original: Any,
    expected_sale: Any,
    tolerance: float = 0.01  # 1 cent tolerance for floating-point errors
) -> str:
    """
    Compare prices with floating-point tolerance to avoid false mismatches
    from rounding or formatting differences.
    """
    def prices_match(a: Optional[float], b: Optional[float]) -> bool:
        if a is None or b is None:
            return a == b
        # Allow tolerance for floating-point errors
        return abs(a - b) < tolerance
    
    co_s = clean_price(fetched_original)
    cs_s = clean_price(fetched_sale)
    eo_s = clean_price(expected_original)
    es_s = clean_price(expected_sale)

    if not co_s and not cs_s:
        return "No Price Found"

    co = _to_float(co_s)
    cs = _to_float(cs_s)
    eo = _to_float(eo_s)
    es = _to_float(es_s)

    # Both prices present — compare numerically with tolerance
    if co is not None and cs is not None and eo is not None and es is not None:
        orig_match = prices_match(co, eo)
        sale_match = prices_match(cs, es)
        # When PDP shows only one price (fetched list == fetched sale),
        # it means the site is displaying the sale price alone.
        # In that case, if the fetched price matches the expected sale price,
        # treat it as a match — the list price simply isn't shown on PDP.
        if not orig_match and sale_match and prices_match(co, cs):
            return "Match"
        return "Match" if (orig_match and sale_match) else "Not Match"

    # No expected sale price — only validate original/list price
    if es is None and eo is not None:
        orig_match = prices_match(co, eo)
        return "Match" if orig_match else "Not Match"

    # No expected list price — only validate sale price
    if eo is None and es is not None:
        # The fetched sale price (cs) must match the expected sale price (es).
        # Also accept the case where the site shows only one price (co == cs)
        # and that price matches the expected sale price.
        sale_match = prices_match(cs, es) if cs is not None else False
        if not sale_match and co is not None:
            sale_match = prices_match(co, es)
        return "Match" if sale_match else "Not Match"

    # Fallback: string comparison
    if co_s == eo_s and cs_s == es_s:
        return "Match"

    return "Not Match"


# ==========================
# CORE PROCESSING
# ==========================

def process_record(
    driver: webdriver.Chrome,
    row: Dict[str, Any],
    atb_mode: str = "full",
) -> Dict[str, Any]:
    sku = _clean_sku(row["SKU"])
    raw_pid = row.get("Product ID", "")
    product_id = _clean_sku(raw_pid) if raw_pid else ""
    if product_id.lower() in ("nan", "none"):
        product_id = ""

    locale = str(row["Locale"]).strip()
    expected_original = str(row.get("Expected List Price", "")).strip()
    expected_sale     = str(row.get("Expected Sale Price", "")).strip()
    # Normalize NaN/None strings that leak from pandas/Excel serialization
    if expected_original.lower() in ("nan", "none", "n/a", "—"):
        expected_original = ""
    if expected_sale.lower() in ("nan", "none", "n/a", "—"):
        expected_sale = ""
    idx = row["Index"]

    if atb_mode == "price_only":
        default_atb = "ATB Skipped (Price-only mode)"
    else:
        default_atb = "Failed"

    default_price_status = "Skipped (ATB-only mode)" if atb_mode == "atb_only" else "Failed"

    result: Dict[str, Any] = {
        "Index":                idx,
        "Product URL":          "",
        "Fetched List Price":   "N/A (ATB-only)" if atb_mode == "atb_only" else "N/A",
        "Fetched Sale Price":   "N/A (ATB-only)" if atb_mode == "atb_only" else "N/A",
        "Price Match Status":   default_price_status,
        "Add to Basket Status": default_atb,
        "Resolved Product ID":  product_id,
    }

    try:
        if not product_id:
            resolved_pid = resolve_product_id(sku)
            if not resolved_pid:
                msg = "Missing Product ID (SKU lookup failed via CMS)"
                result["Price Match Status"]   = msg
                result["Add to Basket Status"] = msg
                return result
            product_id = resolved_pid
            result["Resolved Product ID"] = resolved_pid

        product_url = get_product_page_url(sku, product_id, locale)
        result["Product URL"] = product_url

        if atb_mode == "atb_only":
            driver.get(product_url)
            # Validate page before attempting ATB
            try:
                WebDriverWait(driver, PRICE_WAIT_TIMEOUT).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR,
                        "[data-at='product_name'], [data-at='add_to_basket_btn'], "
                        "[data-at='out_of_stock_btn']"
                    ))
                )
            except Exception:
                pass
            if not _is_valid_product_page(driver):
                result["Add to Basket Status"] = "Product Not Found / Not Active"
                return result
            result["Add to Basket Status"] = check_availability_and_cart(driver)
            return result

        fetched_original, fetched_sale = get_prices(driver, product_url, locale)
        result["Fetched List Price"]  = fetched_original
        result["Fetched Sale Price"]  = fetched_sale
        result["Price Match Status"]  = compare_prices(
            fetched_original, fetched_sale, expected_original, expected_sale
        )

        if atb_mode == "price_only":
            return result

        # Skip ATB if product page was not valid (get_prices returned None, None)
        if fetched_original is None and fetched_sale is None:
            result["Add to Basket Status"] = "Product Not Found / Not Active"
            return result

        result["Add to Basket Status"] = check_availability_and_cart(driver)
        return result

    except Exception as e:
        err_str = str(e)
        if "timed out receiving message from renderer" in err_str.lower():
            crash_msg = "Error: Timed out receiving message from renderer"
            result["Price Match Status"]   = crash_msg
            result["Add to Basket Status"] = crash_msg
        else:
            msg = f"Error: {e}"
            if atb_mode != "atb_only":
                result["Price Match Status"] = msg
            if atb_mode != "price_only":
                result["Add to Basket Status"] = msg
        return result


# ==========================
# MULTIPROCESSING
# ==========================

def process_sku_batch(
    chunk_idx: int,
    sku_batch: List[Dict[str, Any]],
    _shared: Optional[Any] = None,
    _lock: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """
    Persistent Chrome worker. Crash detection + zombie prevention.
    """
    _CRASH_SIGNAL = "timed out receiving message from renderer"
    batch_results: List[Dict[str, Any]] = []
    if not sku_batch:
        return batch_results

    # Workers (spawn mode on ALL platforms) don't inherit main-process cache — reload from disk
    load_cms_cache()

    def _inc_done(sku_name: str = "") -> None:
        """Atomically increment the shared progress counter."""
        if _shared is None:
            return
        try:
            if _lock is not None:
                with _lock:
                    _shared["done"] = _shared.get("done", 0) + 1
                    _shared["last"] = sku_name
            else:
                _shared["done"] = _shared.get("done", 0) + 1
                _shared["last"] = sku_name
        except Exception:
            pass

    driver = None
    try:
        driver = get_driver_from_pool(0)
        if driver is None:
            raise RuntimeError(f"[WORKER {chunk_idx}] Failed to acquire driver")

        for row_idx, row in enumerate(sku_batch):
            # ── Stop check ────────────────────────────────────────────────────
            if _shared is not None:
                try:
                    if _shared.get("stop", False):
                        _stopped_msg = "Processing stopped by user"
                        for rem_row in sku_batch[row_idx:]:
                            rem_sku = _clean_sku(rem_row.get("SKU", "?"))
                            batch_results.append({
                                "Index":                rem_row.get("Index"),
                                "Product URL":          "",
                                "Fetched List Price":   "N/A",
                                "Fetched Sale Price":   "N/A",
                                "Price Match Status":   _stopped_msg,
                                "Add to Basket Status": _stopped_msg,
                                "Resolved Product ID":  str(rem_row.get("Product ID", "")),
                            })
                            _inc_done(rem_sku)
                        logging.info(
                            f"[WORKER {chunk_idx}] Stopped by user — "
                            f"{len(sku_batch) - row_idx} SKUs skipped"
                        )
                        return batch_results
                except Exception:
                    pass

            sku = _clean_sku(row.get("SKU", "?"))

            if _shared is not None:
                try:
                    _shared[f"w{chunk_idx}"] = sku
                except Exception:
                    pass

            # ── Proactive heap check before page load ─────────────────────────
            # Queries V8 heap via CDP. If used heap ≥ threshold (600 MB),
            # runs GC + CDP pressure + cache/cookie flush BEFORE driver.get()
            # so the renderer has headroom while parsing the next SPA bundle.
            # This is what eliminates crashes that slip through the post-SKU
            # cleanup — those run AFTER the result, but the crash happens
            # DURING the next page load while the previous heap is still live.
            proactive_memory_cleanup(driver)

            res = process_record(driver, row, atb_mode=row.get("ATB_MODE", "full"))

            combined = (
                str(res.get("Price Match Status", ""))
                + " "
                + str(res.get("Add to Basket Status", ""))
            ).lower()

            if _CRASH_SIGNAL in combined:
                logging.warning(
                    f"[WORKER {chunk_idx}] SKU {sku} — "
                    "renderer crash detected, rebuilding driver and retrying once..."
                )
                rebuild_ok = False
                try:
                    driver = get_driver_from_pool(0)
                    rebuild_ok = True
                except Exception as rebuild_err:
                    logging.error(
                        f"[WORKER {chunk_idx}] Driver rebuild failed: {rebuild_err}"
                    )
                    batch_results.append(res)
                    _inc_done(sku)
                    _dead_msg = "Error: Worker Chrome session died — will retry"
                    for rem_row in sku_batch[row_idx + 1:]:
                        rem_sku = _clean_sku(rem_row.get("SKU", "?"))
                        batch_results.append({
                            "Index":                rem_row.get("Index"),
                            "Product URL":          "",
                            "Fetched List Price":   "N/A",
                            "Fetched Sale Price":   "N/A",
                            "Price Match Status":   _dead_msg,
                            "Add to Basket Status": _dead_msg,
                            "Resolved Product ID":  str(rem_row.get("Product ID", "")),
                        })
                        _inc_done(rem_sku)
                    logging.warning(
                        f"[WORKER {chunk_idx}] Exiting early — "
                        f"{len(sku_batch) - row_idx - 1} remaining SKUs queued for retry."
                    )
                    return batch_results

                if rebuild_ok:
                    try:
                        res = process_record(
                            driver, row, atb_mode=row.get("ATB_MODE", "full")
                        )
                        logging.info(
                            f"[WORKER {chunk_idx}] SKU {sku} — "
                            f"retry after crash: {res.get('Price Match Status','')} / "
                            f"{res.get('Add to Basket Status','')}"
                        )
                    except Exception as retry_exc:
                        logging.error(
                            f"[WORKER {chunk_idx}] SKU {sku} — "
                            f"retry after crash also failed: {retry_exc}"
                        )

            batch_results.append(res)
            _inc_done(sku)

            # ── Post-SKU renderer reset ───────────────────────────────────────
            # Full 5-step cleanup: V8 GC → CDP memory pressure →
            # HTTP cache clear → cookies → about:blank.
            cleanup_driver_between_skus(driver)

        return batch_results

    except Exception as batch_err:
        logging.critical(f"[WORKER {chunk_idx}] Batch processing failed: {batch_err}")
        # Mark ALL remaining rows as failed
        for row in sku_batch:
            if not any(r.get("Index") == row.get("Index") for r in batch_results):
                batch_results.append({
                    "Index":                row.get("Index"),
                    "Product URL":          "",
                    "Fetched List Price":   "N/A",
                    "Fetched Sale Price":   "N/A",
                    "Price Match Status":   f"Worker crashed: {type(batch_err).__name__}",
                    "Add to Basket Status": f"Worker crashed: {type(batch_err).__name__}",
                    "Resolved Product ID":  str(row.get("Product ID", "")),
                })
        return batch_results

    finally:
        # ── Driver cleanup — the ONLY correct responsibility of this finally ──
        # All stop-handling is done inside the for loop in the try block above.
        # All exception-handling is done in the except block above.
        # Putting ANY processing logic here causes:
        #   1. done counter double-incremented (1 extra per worker process)
        #      → progress bar overshoots 100 % (e.g. "52/50, 104 %")
        #   2. process_record() called on an already-quit driver → error results
        #      overwrite good results for the last SKU of every batch
        if driver is not None:
            try:
                driver.quit()
            except Exception as cleanup_err:
                logging.warning(
                    f"[WORKER {chunk_idx}] Driver cleanup failed: {cleanup_err}"
                )


def _worker_indexed(args: Tuple) -> Tuple:
    chunk_idx, batch, shared, lock = args
    return chunk_idx, process_sku_batch(chunk_idx, batch, shared, lock)


def run_pool_for_records(
    records: List[Dict[str, Any]],
    num_processes: int,
    progress_callback: Optional[Callable] = None,
    stop_event: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    if not records:
        return []

    max_allowed = min(cpu_count(), MAX_PROCESSES_HARD_LIMIT)
    safe = _get_safe_process_count(num_processes)
    # Use as many workers as RAM allows, up to cpu_count/hard limit.
    # Old formula (records // 3) was overly conservative for large batches.
    ideal = max(1, min(len(records), max_allowed))
    num_processes = min(safe, ideal, max_allowed)
    if num_processes <= 0:
        num_processes = 1

    chunk_size = math.ceil(len(records) / num_processes)
    data_chunks = [
        records[i : i + chunk_size] for i in range(0, len(records), chunk_size)
    ]

    total_skus = len(records)
    logging.info(
        f"Starting pool with {num_processes} processes for {len(records)} SKUs"
    )

    all_results: List[Dict[str, Any]] = []

    _mgr = _MP_CTX.Manager()
    _shared = _mgr.dict()
    _lock = _mgr.Lock()
    _shared["done"]    = 0
    _shared["last"]    = ""
    _shared["running"] = True
    _shared["stop"]    = False

    indexed_chunks = [(idx, batch, _shared, _lock) for idx, batch in enumerate(data_chunks)]

    POLL_INTERVAL_SEC = 0.25

    def _poll_progress():
        _last_reported = -1
        while True:
            try:
                # Propagate stop signal from UI thread to worker processes
                if stop_event is not None and stop_event.is_set():
                    try:
                        _shared["stop"] = True
                    except Exception:
                        pass

                running = _shared.get("running", False)
                done    = int(_shared.get("done", 0))
                last    = str(_shared.get("last", ""))
                if progress_callback and done != _last_reported and done > 0:
                    _last_reported = done
                    try:
                        progress_callback(done, total_skus, last)
                    except TypeError:
                        try:
                            progress_callback(done, total_skus)
                        except Exception:
                            pass
                    except Exception:
                        pass
                if not running:
                    break
            except Exception:
                pass
            time.sleep(POLL_INTERVAL_SEC)

    poll_thread = threading.Thread(target=_poll_progress, daemon=True)
    poll_thread.start()

    try:
        # Resolve _worker_indexed via sys.modules so the function reference
        # matches what pickle expects — prevents "it's not the same object"
        # errors when Streamlit re-imports the module between passes.
        import sys as _sys
        _worker_fn = getattr(_sys.modules[__name__], '_worker_indexed', _worker_indexed)

        with _MP_CTX.Pool(processes=num_processes) as pool:
            results_iter = pool.imap_unordered(
                _worker_fn, indexed_chunks
            )
            # Collect results from ALL workers individually — a single worker
            # exception must NOT discard results from other healthy workers.
            for _ in range(len(indexed_chunks)):
                try:
                    _idx, batch_results = next(results_iter)
                    all_results.extend(batch_results)
                    done = int(_shared.get("done", 0))
                    last = str(_shared.get("last", ""))
                    if progress_callback:
                        try:
                            progress_callback(done, total_skus, last)
                        except TypeError:
                            try:
                                progress_callback(done, total_skus)
                            except Exception:
                                pass
                except StopIteration:
                    break
                except Exception as worker_err:
                    logging.error(f"Worker failed: {worker_err} — continuing with remaining workers")
    except Exception as e:
        logging.error(f"Error during multiprocessing: {e}")
    finally:
        try:
            _shared["running"] = False
        except Exception:
            pass
        poll_thread.join(timeout=3)
        try:
            _mgr.shutdown()
        except Exception:
            pass

    if progress_callback:
        try:
            progress_callback(total_skus, total_skus, "")
        except TypeError:
            try:
                progress_callback(total_skus, total_skus)
            except Exception:
                pass

    return all_results


def is_error_result(result: Dict[str, Any]) -> bool:
    _RETRY_SIGNALS = (
        "timed out receiving message from renderer",
        "add to basket failed: button not clickable",
        "add to basket failed: button not found",
        "worker chrome session died",
    )
    price_st = str(result.get("Price Match Status", "")).strip()
    atb_st   = str(result.get("Add to Basket Status", "")).strip().lower()
    if price_st.lower().startswith("error") or price_st.startswith("Worker Error"):
        return True
    if any(sig in price_st.lower() for sig in _RETRY_SIGNALS):
        return True
    if any(sig in atb_st for sig in _RETRY_SIGNALS):
        return True
    return False


def run_retry_parallel(
    remaining_records: List[Dict[str, Any]],
    results_by_index: Dict[int, Dict[str, Any]],
    progress_callback: Optional[Callable] = None,
    atb_mode: str = "full",
    stop_event: Optional[Any] = None,
) -> None:
    if not remaining_records:
        if progress_callback:
            try:
                progress_callback(0, 0, "")
            except TypeError:
                progress_callback(0, 0)
        return

    if len(remaining_records) <= 8:
        run_retry_sequential(remaining_records, results_by_index, progress_callback,
                             stop_event=stop_event)
        return

    retry_results = run_pool_for_records(
        remaining_records,
        num_processes=3,
        progress_callback=progress_callback,
        stop_event=stop_event,
    )

    for res in retry_results:
        idx = res.get("Index")
        if idx is not None:
            results_by_index[idx] = res

    # Fallback: if pool produced no results (e.g. pickle error), retry sequentially
    still_failed = [
        rec for rec in remaining_records
        if is_error_result(results_by_index.get(rec["Index"], {}))
    ]
    if still_failed:
        logging.warning(
            f"Pool retry produced no results for {len(still_failed)} SKUs "
            "— falling back to sequential retry"
        )
        run_retry_sequential(
            still_failed, results_by_index, progress_callback,
            stop_event=stop_event,
        )


def run_retry_sequential(
    remaining_records: List[Dict[str, Any]],
    results_by_index: Dict[int, Dict[str, Any]],
    progress_callback: Optional[Callable] = None,
    stop_event: Optional[Any] = None,
) -> None:
    if not remaining_records:
        return

    try:
        driver = create_driver()
        driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
    except Exception as e:
        logging.critical(f"Failed to start WebDriver for retry: {e}")
        return

    total_retry = len(remaining_records)
    processed = 0

    try:
        for rec in remaining_records:
            if stop_event is not None and stop_event.is_set():
                break
            res = process_record(driver, rec, atb_mode=rec.get("ATB_MODE", "full"))
            idx = res.get("Index")
            if idx is not None:
                results_by_index[idx] = res
            processed += 1
            if progress_callback:
                try:
                    progress_callback(processed, total_retry, _clean_sku(rec.get("SKU", "")))
                except TypeError:
                    progress_callback(processed, total_retry)
    finally:
        try:
            driver.quit()
        except Exception:
            pass


# ==========================
# CMS CONNECTIVITY CHECK
# ==========================

def check_cms_connectivity() -> bool:
    """Quick health check — verifies at least one CMS endpoint is reachable."""
    for url in [CMS_BASE_URL, CMS_FALLBACK_URL]:
        try:
            resp = requests.get(
                url.rstrip("/") + "/skus",
                params={"skuIds": "0000000"},
                timeout=5,
                headers={"User-Agent": "SKU-Automation/1.0"},
            )
            if resp.status_code < 500:
                return True
        except Exception:
            continue
    return False


# ==========================
# PUBLIC ENTRYPOINT
# ==========================

def run_sku_automation(
    df_input: pd.DataFrame,
    atb_mode: str = "full",
    main_progress_cb: Optional[Callable] = None,
    retry_progress_cb: Optional[Callable] = None,
    status_cb: Optional[Callable] = None,
    stop_event: Optional[Any] = None,
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    global _SKU_PID_CACHE, _CMS_META_CACHE

    df = df_input.copy()
    df["ATB_MODE"] = atb_mode
    df["Index"]    = df.index

    load_cms_cache()

    # Pre-check CMS connectivity — warn early if VPN/network is down
    if not _CMS_META_CACHE and not check_cms_connectivity():
        logging.warning(
            "[CMS] Both East and West CMS endpoints unreachable. "
            "SKUs without cached Product IDs will fail."
        )

    if "Expected Original Price" in df.columns and "Expected List Price" not in df.columns:
        df.rename(columns={"Expected Original Price": "Expected List Price"}, inplace=True)

    # Fix IEEE 754 floating-point noise in price columns from Excel
    # e.g. 27.200000000000003 → 27.2, 124.80000000000001 → 124.8
    for _pcol in ["Expected List Price", "Expected Sale Price"]:
        if _pcol in df.columns:
            df[_pcol] = df[_pcol].apply(
                lambda v: round(float(v), 2) if pd.notna(v) and isinstance(v, (int, float)) else v
            )

    try:
        all_skus = df["SKU"].tolist()
    except KeyError as exc:
        raise ValueError("Input file must contain column 'SKU'") from exc

    cms_meta_new = fetch_cms_metadata_for_skus(all_skus)
    if cms_meta_new:
        _CMS_META_CACHE.update(cms_meta_new)
        save_cms_cache()

    _SKU_PID_CACHE = {}
    for sid, meta in _CMS_META_CACHE.items():
        if isinstance(meta, dict):
            pid = meta.get("productId") or meta.get("product_id")
            if isinstance(pid, str) and pid.strip():
                _SKU_PID_CACHE[sid.strip()] = pid.strip()

    sku_series = df["SKU"].astype(str).str.strip()

    def _map_cms_field(field: str) -> pd.Series:
        mapping = {
            sid: meta.get(field)
            for sid, meta in _CMS_META_CACHE.items()
            if isinstance(meta, dict)
        }
        return sku_series.map(mapping)

    if _CMS_META_CACHE:
        df["CMS Product ID"]   = _map_cms_field("productId")
        df["CMS Product Name"] = _map_cms_field("productName")
        df["CMS Brand Name"]   = _map_cms_field("brandName")
        df["CMS Active"]       = _map_cms_field("isActive")
        df["CMS Hazmat"]       = _map_cms_field("isHazmat")
        df["CMS On Hold US"]   = _map_cms_field("isOnHoldUS")
        df["CMS On Hold CA"]   = _map_cms_field("isOnHoldCA")
    else:
        for col in [
            "CMS Product ID", "CMS Product Name", "CMS Brand Name",
            "CMS Active", "CMS Hazmat", "CMS On Hold US", "CMS On Hold CA",
        ]:
            df[col] = ""

    if "Product ID" not in df.columns:
        df["Product ID"] = ""

    def _choose_pid(row: pd.Series) -> str:
        orig = (
            str(row.get("Product ID", "")).strip()
            if pd.notna(row.get("Product ID")) else ""
        )
        cms_pid = (
            str(row.get("CMS Product ID", "")).strip()
            if pd.notna(row.get("CMS Product ID")) else ""
        )
        if orig and orig.lower() not in ("nan", "none"):
            return orig
        return cms_pid

    df["Product ID"] = df.apply(_choose_pid, axis=1)

    required_columns = [
        "SKU", "Product ID", "Locale",
        "Expected List Price", "Expected Sale Price",
        "Index", "ATB_MODE",
    ]
    if not all(col in df.columns for col in required_columns):
        missing = [c for c in required_columns if c not in df.columns]
        raise ValueError(f"Missing required columns: {missing}")

    df["Locale"] = df["Locale"].astype(str).str.strip().str.lower()
    if len(df) > 10:
        df = df.sort_values(
            by="Locale", key=lambda x: x.map({"us": 0, "ca": 1}).fillna(2)
        )

    all_records: List[Dict[str, Any]] = [
        {str(k): v for k, v in rec.items()}
        for rec in df[required_columns].to_dict("records")
    ]
    total_skus    = len(all_records)

    if total_skus == 0:
        return df, {
            "total": 0, "success": 0, "failed": 0,
            "retried": 0, "duration_sec": 0.0, "skus_per_sec": 0.0,
        }

    logging.info(f"Total SKUs to process: {total_skus}")
    start_time = time.time()

    results_by_index: Dict[int, Dict[str, Any]] = {}

    main_results = run_pool_for_records(
        all_records, MAIN_PARALLEL_PROCESSES, main_progress_cb,
        stop_event=stop_event,
    )
    for res in main_results:
        idx = res.get("Index")
        if idx is not None:
            results_by_index[idx] = res

    stopped = stop_event is not None and stop_event.is_set()

    remaining_records: List[Dict[str, Any]] = [
        dict(rec) for rec in all_records
        if is_error_result(results_by_index.get(rec["Index"], {}))
    ]
    retried_count = len(remaining_records)

    if status_cb:
        try:
            status_cb("main_done", retried_count)
        except Exception:
            pass

    if not stopped and remaining_records:
        logging.warning(f"{len(remaining_records)} SKUs failed in main pass, retrying...")

        retry_start = time.time()
        run_retry_parallel(
            remaining_records, results_by_index,
            progress_callback=retry_progress_cb,
            atb_mode=atb_mode,
            stop_event=stop_event,
        )
        retry_end = time.time()
        logging.info(
            f"Retry phase completed in {retry_end - retry_start:.2f}s for {retried_count} SKUs"
        )
    elif stopped:
        logging.info("Skipping retry phase — automation stopped by user")
        retried_count = 0

    if status_cb:
        try:
            status_cb("finishing")
        except Exception:
            pass

    final_results = [results_by_index[i] for i in sorted(results_by_index.keys())]
    end_time      = time.time()
    duration      = round(end_time - start_time, 2)

    _ATB_NEUTRAL = {
        "", "n/a", "n/a (atb-only)", "atb skipped (price-only mode)",
        "skipped (atb-only mode)",
    }
    _ATB_NEUTRAL_CONTAINS = (
        "skipped", "out of stock", "coming soon", "app exclusive", "store only",
    )
    _ATB_PASS_CONTAINS = ("success", "rouge exclusive")

    if atb_mode == "atb_only":
        success_count = sum(
            1 for r in final_results
            if any(kw in str(r.get("Add to Basket Status", "")).lower()
                   for kw in _ATB_PASS_CONTAINS)
        )
        failed_count = sum(
            1 for r in final_results
            if str(r.get("Add to Basket Status", "")).lower() not in _ATB_NEUTRAL
            and not any(kw in str(r.get("Add to Basket Status", "")).lower()
                        for kw in _ATB_PASS_CONTAINS + _ATB_NEUTRAL_CONTAINS)
        )
    else:
        success_count = sum(
            1 for r in final_results if str(r.get("Price Match Status")) == "Match"
        )
        failed_count = sum(
            1 for r in final_results
            if str(r.get("Price Match Status")) not in (
                "Match", "No Price Found", "Skipped (ATB-only mode)"
            )
        )

    df_out = df.copy()
    for res in final_results:
        idx = res["Index"]
        for k, v in res.items():
            if k not in ("Index", "ATB_MODE"):
                df_out.loc[idx, k] = v

    summary = {
        "total":        len(final_results),
        "success":      success_count,
        "failed":       failed_count,
        "retried":      retried_count,
        "duration_sec": duration,
        "skus_per_sec": round(len(final_results) / duration, 2) if duration > 0 else 0.0,
        "stopped":      stopped,
    }

    try:
        shutdown_pool()
    except Exception as e:
        logging.warning(f"Error during shutdown_pool(): {e}")

    return df_out, summary