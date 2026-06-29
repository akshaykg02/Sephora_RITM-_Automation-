"""
ar_engine.py — Auto-Replenishment Offer Detection Engine
==========================================================
Detects Auto-Replenish (Auto-Ship / Subscription) offers on Sephora
product pages for each SKU.

Performance design:
  • Single JavaScript call extracts all AR data from the DOM — no
    multi-strategy Selenium element lookups.
  • Page load timeout reduced to 12s (AR text is in the initial HTML payload).
  • Hard sleeps eliminated — replaced with a single short JS poll.
  • Product-ID deduplication: SKUs sharing a Product ID are checked once.
  • ThreadPoolExecutor with N browser instances processes SKUs in parallel.
  • PDP validation removed — not needed for read-only AR detection.

Input:  DataFrame with columns [SKU_ID, PRODUCT_ID]
Output: DataFrame with AR detection results + stats dict.
"""

import logging
import os
import re
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional, Tuple

import pandas as pd
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import (
    TimeoutException,
    StaleElementReferenceException,
    NoSuchElementException,
    WebDriverException,
)

import json as _json

from browser_pool import create_driver
from sku_engine import (
    normalize_locale,
    resolve_product_id,
    get_product_page_url,
    fetch_cms_metadata_for_skus,
    load_cms_cache,
    save_cms_cache,
    _clean_sku,
    _SKU_PID_CACHE,
    _CMS_META_CACHE,
    BASE_URL_US,
)

# ─── Configuration ───────────────────────────────────────────────────────────
# AR text is server-rendered in the initial HTML — 12s is plenty.
AR_PAGE_LOAD_TIMEOUT = 12
# Number of parallel browser workers (each ~1.5 GB RAM in headless mode)
AR_PARALLEL_WORKERS = 3

# ─── Regex for extracting savings percentage ─────────────────────────────────
_SAVINGS_RE = re.compile(r"Save\s+(\d+)%\s+on\s+this\s+item", re.IGNORECASE)

# ─── Single JavaScript extraction — DOM-targeted, not broad text search.
#
# Priority order (most specific → broadest):
#   1. Delivery option label: <label aria-controls="delivery_option_...">
#      containing "Auto-Replenish" → sibling has "Save X% on this item"
#      This is SCOPED to the main product only (not recommendations).
#   2. Promo banner: <a href="...auto-replenish..."> inside a Banner component
#      → text contains "Get X% off"
#   3. Fallback: Scoped body text search within the main product detail area
#
# Returns JSON: {found: bool, offerText: str, savingsPct: int, source: str}
_AR_EXTRACT_JS = r"""
return (function() {
    var result = {found: false, offerText: 'N/A', savingsPct: 0, source: 'none'};
    var body = document.body;
    if (!body) return JSON.stringify(result);

    // ── Strategy 1: Delivery option <label> (AUTHORITATIVE) ─────────
    // The main product's AR control lives inside:
    //   <label aria-controls="delivery_option_1">
    //     <span class="header ...">Auto-Replenish</span>
    //     <div><span>Save 10% on this item</span></div>
    //   </label>
    // Only labels with aria-controls starting with "delivery_option"
    // belong to the current product — recommendation cards never have these.
    var deliveryLabels = document.querySelectorAll('label[aria-controls^="delivery_option"]');
    for (var i = 0; i < deliveryLabels.length; i++) {
        var label = deliveryLabels[i];
        var labelText = (label.textContent || '');
        // Check if this delivery option IS the Auto-Replenish one
        if (labelText.indexOf('Auto-Replenish') === -1) continue;

        result.found = true;
        result.source = 'delivery_option';

        // Extract savings from within this specific label only
        var saveMatch = labelText.match(/Save\s+(\d+)%\s+on\s+this\s+item/i);
        if (saveMatch) {
            result.offerText = saveMatch[0];
            result.savingsPct = parseInt(saveMatch[1], 10);
            return JSON.stringify(result);
        }
        // Check any percentage within this label
        var pctMatch = labelText.match(/(\d+)\s*%/);
        if (pctMatch) {
            result.offerText = 'Save ' + pctMatch[1] + '% on this item';
            result.savingsPct = parseInt(pctMatch[1], 10);
            return JSON.stringify(result);
        }
        result.offerText = 'Auto-Replenish available (offer text not captured)';
        return JSON.stringify(result);
    }

    // ── Strategy 2: Promo banner with /auto-replenish link ──────────
    // Structure: <div id="ppage_..._banner_...">
    //              <a href="/beauty/auto-replenish?...">
    //                <p>Get 10% off... Sephora Collection...</p>
    var arLinks = document.querySelectorAll('a[href*="auto-replenish"]');
    for (var k = 0; k < arLinks.length; k++) {
        var banner = arLinks[k].closest('div[data-comp*="Banner"]') || arLinks[k].parentElement;
        if (!banner) continue;
        var bText = (banner.textContent || '').trim();
        var bMatch = bText.match(/Get\s+(\d+)%\s+off/i);
        if (bMatch) {
            result.found = true;
            result.source = 'banner';
            result.offerText = 'Get ' + bMatch[1] + '% off (Auto-Replenish banner)';
            result.savingsPct = parseInt(bMatch[1], 10);
            return JSON.stringify(result);
        }
        result.found = true;
        result.source = 'banner';
        result.offerText = 'Auto-Replenish banner present (percentage not captured)';
        return JSON.stringify(result);
    }

    // ── Strategy 3: Scoped text search in product detail area ───────
    // Limit to the main product container to avoid recommendation noise.
    var scope = document.querySelector(
        '[data-comp*="ProductDetails"],'
      + '[data-comp*="ProductPage"],'
      + '[data-at="product_detail"]'
    );
    var text = scope ? (scope.innerText || '') : '';

    // If scoped area is empty or too small, fall back to first 4000 chars
    // of body (above the fold — before recommendations).
    if (text.length < 200) {
        text = (body.innerText || '').substring(0, 4000);
    }

    if (text.indexOf('Auto-Replenish') === -1) {
        return JSON.stringify(result);
    }

    result.found = true;
    result.source = 'body_text';

    var lines = text.split('\n');
    var arIdx = -1;
    for (var m = 0; m < lines.length; m++) {
        if (lines[m].indexOf('Auto-Replenish') !== -1) { arIdx = m; break; }
    }
    if (arIdx >= 0) {
        var start = Math.max(0, arIdx - 1);
        var end = Math.min(lines.length, arIdx + 4);
        for (var n = start; n < end; n++) {
            var lineMatch = lines[n].match(/Save\s+(\d+)%\s+on\s+this\s+item/i);
            if (lineMatch) {
                result.offerText = lineMatch[0];
                result.savingsPct = parseInt(lineMatch[1], 10);
                return JSON.stringify(result);
            }
        }
    }

    result.offerText = 'Auto-Replenish available (offer text not captured)';
    return JSON.stringify(result);
})();
"""

# ─── Lightweight page-ready check via JS (no Selenium WebDriverWait overhead)
_PAGE_READY_JS = """
    return !!(document.querySelector("[data-at='product_name']")
           || document.querySelector("[data-at='add_to_basket_btn']")
           || document.querySelector("[data-at='out_of_stock_btn']"));
"""

# ─── Error page check (fast, avoids full PDP validation overhead)
_ERROR_PAGE_JS = """
    var url = window.location.href.toLowerCase();
    if (url.indexOf('/error') !== -1 || url.indexOf('productnotcarried') !== -1
        || url.indexOf('/404') !== -1) return true;
    var t = (document.body ? document.body.innerText : '').substring(0, 2000).toLowerCase();
    return t.indexOf('page you') !== -1 && t.indexOf('cannot be found') !== -1;
"""


# ─── Single Record Processing ───────────────────────────────────────────────

def process_ar_record(
    driver: webdriver.Chrome,
    record: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Process a single SKU for Auto-Replenishment detection.
    Optimized: single JS extraction, no scrolling, no PDP validation retry.
    """
    sku_id = _clean_sku(record.get("SKU_ID", ""))
    product_id = _clean_sku(record.get("PRODUCT_ID", ""))

    result = {
        "SKU_ID": sku_id,
        "PRODUCT_ID": product_id,
        "Auto_Replenish_Available": "No",
        "Offer_Text": "N/A",
        "Savings_Percentage": 0,
        "Product_URL": "",
        "Scrape_Status": "Failed",
        "Failure_Reason": "",
    }

    if not sku_id:
        result["Failure_Reason"] = "Empty SKU_ID"
        return result

    if not product_id or product_id.lower() in ("nan", "none", ""):
        resolved = resolve_product_id(sku_id)
        if resolved:
            product_id = resolved
            result["PRODUCT_ID"] = product_id
        else:
            result["Failure_Reason"] = "Product ID not found in CMS"
            return result

    product_url = get_product_page_url(sku_id, product_id, "us")
    result["Product_URL"] = product_url

    try:
        # Navigate — eager page_load_strategy means this returns at
        # DOMContentLoaded, not window.onload (images/fonts already blocked).
        driver.get(product_url)

        # Fast poll: wait up to AR_PAGE_LOAD_TIMEOUT for any PDP marker.
        # Uses execute_script polling (0.3s interval) instead of
        # WebDriverWait which has higher per-tick overhead.
        deadline = time.monotonic() + AR_PAGE_LOAD_TIMEOUT
        page_ready = False
        while time.monotonic() < deadline:
            try:
                if driver.execute_script(_PAGE_READY_JS):
                    page_ready = True
                    break
            except WebDriverException:
                break
            time.sleep(0.3)

        if not page_ready:
            # Check if it's an error page (fast JS check, no retry/refresh)
            try:
                is_error = driver.execute_script(_ERROR_PAGE_JS)
                if is_error:
                    result["Failure_Reason"] = "Invalid product page (404 or discontinued)"
                else:
                    result["Failure_Reason"] = "Page load timeout"
                    logging.warning(f"[AR] Page load timeout for {product_url}")
            except Exception:
                result["Failure_Reason"] = "Page load timeout"
                logging.warning(f"[AR] Page load timeout for {product_url}")
            return result

        # Single JS call to extract all AR data — no scrolling needed,
        # AR text is in the initial server-rendered HTML.
        raw = driver.execute_script(_AR_EXTRACT_JS)
        if raw is None:
            # Fallback: JS returned undefined — try plain text search
            try:
                body_text = driver.execute_script("return document.body ? document.body.innerText : '';")
                ar_data = {"found": False, "offerText": "N/A", "savingsPct": 0}
                if body_text and ("Auto-Replenish" in body_text or "auto-replenish" in body_text.lower()):
                    ar_data["found"] = True
                    m = _SAVINGS_RE.search(body_text)
                    if m:
                        ar_data["offerText"] = m.group(0)
                        ar_data["savingsPct"] = int(m.group(1))
                    else:
                        ar_data["offerText"] = "Auto-Replenish available (offer text not captured)"
            except Exception:
                ar_data = {"found": False, "offerText": "N/A", "savingsPct": 0}
        else:
            ar_data = _json.loads(raw)

        result["Auto_Replenish_Available"] = "Yes" if ar_data["found"] else "No"
        result["Offer_Text"] = ar_data.get("offerText", "N/A")
        result["Savings_Percentage"] = ar_data.get("savingsPct", 0)
        result["Scrape_Status"] = "Success"

        source = ar_data.get("source", "")
        logging.info(
            f"[AR] SKU {sku_id} | AR={'Yes' if ar_data['found'] else 'No'} "
            f"| Savings={ar_data.get('savingsPct', 0)}% "
            f"| Source={source} | Text={ar_data.get('offerText', '')}"
        )

    except WebDriverException as e:
        result["Failure_Reason"] = f"Browser error: {str(e)[:200]}"
        logging.error(f"[AR] SKU {sku_id} | WebDriver error: {e}")
    except Exception as e:
        result["Failure_Reason"] = f"{type(e).__name__}: {str(e)[:200]}"
        logging.error(f"[AR] SKU {sku_id} | Unexpected error: {e}")

    return result


# ─── Parallel Worker ────────────────────────────────────────────────────────

def _worker_process_batch(
    records: List[Dict[str, Any]],
    worker_id: int,
    progress_counter: Any,
    total: int,
    progress_cb: Optional[Callable],
    stop_event: Optional[threading.Event],
) -> List[Dict[str, Any]]:
    """
    Process a batch of records in a single browser instance.
    Each worker gets its own Chrome driver.
    """
    results = []
    driver = None

    try:
        driver = create_driver()
        if driver is None:
            raise RuntimeError(f"Worker {worker_id}: Failed to create Chrome driver")

        for record in records:
            if stop_event and stop_event.is_set():
                results.append({
                    "SKU_ID": _clean_sku(record.get("SKU_ID", "")),
                    "PRODUCT_ID": _clean_sku(record.get("PRODUCT_ID", "")),
                    "Auto_Replenish_Available": "N/A",
                    "Offer_Text": "N/A",
                    "Savings_Percentage": 0,
                    "Product_URL": "",
                    "Scrape_Status": "Stopped",
                    "Failure_Reason": "Processing stopped by user",
                })
                continue

            res = process_ar_record(driver, record)
            results.append(res)

            # Thread-safe progress update
            if progress_cb:
                with progress_counter:
                    progress_counter.value += 1
                    current = progress_counter.value
                progress_cb(current, total, _clean_sku(record.get("SKU_ID", "?")))

    except Exception as e:
        logging.error(f"[AR] Worker {worker_id} error: {e}")
        processed_skus = {r["SKU_ID"] for r in results}
        for record in records:
            sku = _clean_sku(record.get("SKU_ID", ""))
            if sku not in processed_skus:
                results.append({
                    "SKU_ID": sku,
                    "PRODUCT_ID": _clean_sku(record.get("PRODUCT_ID", "")),
                    "Auto_Replenish_Available": "N/A",
                    "Offer_Text": "N/A",
                    "Savings_Percentage": 0,
                    "Product_URL": "",
                    "Scrape_Status": "Failed",
                    "Failure_Reason": f"Worker error: {e}",
                })
    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass

    return results


class _Counter:
    """Thread-safe counter for progress tracking across workers."""
    def __init__(self):
        self.value = 0
        self._lock = threading.Lock()
    def __enter__(self):
        self._lock.acquire()
        return self
    def __exit__(self, *args):
        self._lock.release()


# ─── Main Automation Runner ─────────────────────────────────────────────────

def run_ar_automation(
    df_input: pd.DataFrame,
    progress_cb: Optional[Callable] = None,
    stop_event: Optional[Any] = None,
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """
    Run Auto-Replenishment detection for all rows in the input DataFrame.
    Uses parallel browser workers and Product-ID deduplication.
    """
    global _SKU_PID_CACHE, _CMS_META_CACHE

    df = df_input.copy()

    # ── Normalize column names ───────────────────────────────────────────
    col_map = {}
    for col in df.columns:
        cl = col.strip().upper().replace(" ", "_")
        if cl in ("SKU_ID", "SKUID", "SKU"):
            col_map[col] = "SKU_ID"
        elif cl in ("PRODUCT_ID", "PRODUCTID", "PID", "PRODUCT ID"):
            col_map[col] = "PRODUCT_ID"
    df = df.rename(columns=col_map)

    if "SKU_ID" not in df.columns:
        raise ValueError("Input file must contain column 'SKU_ID' (or 'SKU')")
    if "PRODUCT_ID" not in df.columns:
        df["PRODUCT_ID"] = ""

    # ── CMS product ID resolution ────────────────────────────────────────
    load_cms_cache()
    all_skus = df["SKU_ID"].astype(str).str.strip().tolist()
    cms_meta_new = fetch_cms_metadata_for_skus(all_skus)
    if cms_meta_new:
        _CMS_META_CACHE.update(cms_meta_new)
        save_cms_cache()

    _SKU_PID_CACHE.clear()
    for sid, meta in _CMS_META_CACHE.items():
        if isinstance(meta, dict):
            pid = meta.get("productId") or meta.get("product_id")
            if isinstance(pid, str) and pid.strip():
                _SKU_PID_CACHE[sid.strip()] = pid.strip()

    # Fill PRODUCT_ID from CMS where missing
    # Reset index so positional iteration aligns with label-based access
    df = df.reset_index(drop=True)
    sku_series = df["SKU_ID"].astype(str).str.strip()
    pid_mapping = {
        sid: meta.get("productId", "")
        for sid, meta in _CMS_META_CACHE.items()
        if isinstance(meta, dict)
    }
    cms_pids = sku_series.map(pid_mapping).fillna("")

    def _choose_pid(idx):
        orig = str(df.iloc[idx]["PRODUCT_ID"]).strip()
        if orig and orig.lower() not in ("nan", "none", ""):
            return orig
        return str(cms_pids.iloc[idx]).strip() if idx < len(cms_pids) else ""

    df["PRODUCT_ID"] = [_choose_pid(i) for i in range(len(df))]

    records = df[["SKU_ID", "PRODUCT_ID"]].to_dict("records")
    total = len(records)
    start_time = time.time()

    # ── Product-ID deduplication ─────────────────────────────────────────
    # SKUs sharing the same Product ID have identical AR status.
    # We only scrape one representative SKU per Product ID, then propagate.
    pid_to_skus: Dict[str, List[int]] = {}  # pid → list of record indices
    unique_records: List[Dict[str, Any]] = []
    unique_idx_map: Dict[int, int] = {}  # unique_record_idx → original first index

    for i, rec in enumerate(records):
        pid = str(rec.get("PRODUCT_ID", "")).strip()
        if pid and pid.lower() not in ("nan", "none", ""):
            if pid not in pid_to_skus:
                pid_to_skus[pid] = [i]
                unique_idx_map[len(unique_records)] = i
                unique_records.append(rec)
            else:
                pid_to_skus[pid].append(i)
        else:
            # No PID — must process individually
            pid_to_skus[f"__nokey_{i}"] = [i]
            unique_idx_map[len(unique_records)] = i
            unique_records.append(rec)

    unique_total = len(unique_records)
    skipped_by_dedup = total - unique_total
    if skipped_by_dedup > 0:
        logging.info(
            f"[AR] Product-ID dedup: {total} SKUs → {unique_total} unique products "
            f"({skipped_by_dedup} duplicate lookups skipped)"
        )

    # ── Determine worker count ───────────────────────────────────────────
    num_workers = min(AR_PARALLEL_WORKERS, unique_total)
    if num_workers < 1:
        num_workers = 1

    # Scale down if system memory is tight
    try:
        import psutil
        available_gb = psutil.virtual_memory().available / (1024 ** 3)
        max_by_memory = max(1, int(available_gb / 2.0))
        if num_workers > max_by_memory:
            logging.info(
                f"[AR] Scaling workers {num_workers}→{max_by_memory} "
                f"(available RAM: {available_gb:.1f} GB)"
            )
            num_workers = max_by_memory
    except Exception:
        pass

    # ── Split records into worker batches (round-robin for balance) ──────
    batches: List[List[Dict[str, Any]]] = [[] for _ in range(num_workers)]
    for i, rec in enumerate(unique_records):
        batches[i % num_workers].append(rec)

    # ── Execute in parallel ──────────────────────────────────────────────
    progress_counter = _Counter()
    unique_results: List[Dict[str, Any]] = []

    if num_workers == 1:
        # Single worker — no thread overhead
        unique_results = _worker_process_batch(
            batches[0], 0, progress_counter, unique_total, progress_cb, stop_event
        )
    else:
        logging.info(f"[AR] Starting {num_workers} parallel workers for {unique_total} unique products")
        with ThreadPoolExecutor(max_workers=num_workers) as executor:
            futures = {
                executor.submit(
                    _worker_process_batch, batch, wid,
                    progress_counter, unique_total, progress_cb, stop_event
                ): wid
                for wid, batch in enumerate(batches)
            }
            for future in as_completed(futures):
                try:
                    unique_results.extend(future.result())
                except Exception as e:
                    logging.error(f"[AR] Worker future error: {e}")

    # ── Propagate results to duplicate SKUs ───────────────────────────────
    # Build a PID → result lookup from unique results
    pid_result_map: Dict[str, Dict[str, Any]] = {}
    for res in unique_results:
        pid = str(res.get("PRODUCT_ID", "")).strip()
        if pid and pid.lower() not in ("nan", "none", ""):
            pid_result_map[pid] = res

    all_results: List[Dict[str, Any]] = []
    for rec in records:
        sku_id = str(rec.get("SKU_ID", "")).strip()
        pid = str(rec.get("PRODUCT_ID", "")).strip()

        # Check if this SKU was the representative (already in unique_results)
        if pid and pid in pid_result_map:
            template = pid_result_map[pid]
            all_results.append({
                "SKU_ID": sku_id,
                "PRODUCT_ID": pid,
                "Auto_Replenish_Available": template["Auto_Replenish_Available"],
                "Offer_Text": template["Offer_Text"],
                "Savings_Percentage": template["Savings_Percentage"],
                "Product_URL": get_product_page_url(sku_id, pid, "us"),
                "Scrape_Status": template["Scrape_Status"],
                "Failure_Reason": template["Failure_Reason"],
            })
        else:
            # No PID — find matching result by SKU_ID
            matched = next((r for r in unique_results if r["SKU_ID"] == sku_id), None)
            if matched:
                all_results.append(matched)
            else:
                all_results.append({
                    "SKU_ID": sku_id,
                    "PRODUCT_ID": pid,
                    "Auto_Replenish_Available": "N/A",
                    "Offer_Text": "N/A",
                    "Savings_Percentage": 0,
                    "Product_URL": "",
                    "Scrape_Status": "Failed",
                    "Failure_Reason": "No result from worker",
                })

    # ── Build stats ──────────────────────────────────────────────────────
    stats = {
        "total": total,
        "unique_products": unique_total,
        "ar_available": 0,
        "ar_not_available": 0,
        "success": 0,
        "failed": 0,
        "stopped": 0,
        "duration_sec": 0.0,
        "skus_per_sec": 0.0,
        "savings_distribution": {},
    }

    for res in all_results:
        scrape = str(res.get("Scrape_Status", "")).lower()
        if scrape == "success":
            stats["success"] += 1
            if res["Auto_Replenish_Available"] == "Yes":
                stats["ar_available"] += 1
                pct = res["Savings_Percentage"]
                key = f"{pct}%"
                stats["savings_distribution"][key] = stats["savings_distribution"].get(key, 0) + 1
            else:
                stats["ar_not_available"] += 1
        elif scrape == "stopped":
            stats["stopped"] += 1
        else:
            stats["failed"] += 1

    duration = round(time.time() - start_time, 2)
    stats["duration_sec"] = duration
    stats["skus_per_sec"] = round(total / duration, 2) if duration > 0 else 0.0

    # ── Build result DataFrame ───────────────────────────────────────────
    result_df = pd.DataFrame(all_results)
    output_cols = [
        "SKU_ID", "PRODUCT_ID", "Auto_Replenish_Available",
        "Offer_Text", "Savings_Percentage", "Product_URL",
        "Scrape_Status", "Failure_Reason",
    ]
    for col in output_cols:
        if col not in result_df.columns:
            result_df[col] = ""

    return result_df[output_cols], stats


def generate_executive_summary(stats: Dict[str, Any]) -> str:
    """Generate a plain-text executive summary from stats."""
    total = stats.get("total", 0)
    ar_yes = stats.get("ar_available", 0)
    ar_no = stats.get("ar_not_available", 0)
    failed = stats.get("failed", 0)
    success = stats.get("success", 0)
    dist = stats.get("savings_distribution", {})
    unique = stats.get("unique_products", total)

    success_rate = round((success / total) * 100, 1) if total > 0 else 0

    highest_offer = "N/A"
    most_common_offer = "N/A"
    if dist:
        parsed = {}
        for k, v in dist.items():
            try:
                pct_val = int(k.replace("%", "").strip())
                parsed[pct_val] = v
            except ValueError:
                continue
        if parsed:
            highest_offer = f"{max(parsed.keys())}%"
            most_common_offer = f"{max(parsed, key=parsed.get)}%"

    lines = [
        f"Total SKUs Processed: {total}",
        f"Unique Products Checked: {unique}",
        "",
        "Auto-Replenishment Available:",
        f"  {ar_yes} SKUs",
        "",
        "No Auto-Replenishment:",
        f"  {ar_no} SKUs",
        "",
        "Offer Distribution:",
    ]

    if dist:
        sorted_dist = sorted(dist.items(), key=lambda x: int(x[0].replace("%", "").strip()))
        for pct_key, count in sorted_dist:
            lines.append(f"  {pct_key} Savings : {count} SKUs")
    else:
        lines.append("  No offers detected")

    lines += [
        "",
        "Highest Offer:",
        f"  {highest_offer}",
        "",
        "Most Common Offer:",
        f"  {most_common_offer}",
        "",
        "Success Rate:",
        f"  {success_rate}%",
        "",
        "Failed Records:",
        f"  {failed}",
    ]

    return "\n".join(lines)

    return "\n".join(lines)
