"""
promo_engine.py — Sephora Promotion Code Validator
====================================================
Validates promo codes on Sephora (US / CA) by:
  1. Navigating to product page
  2. Adding product to basket
  3. Navigating to basket page
  4. Applying promo code
  5. Capturing success / error result

Input: DataFrame with columns [SKU, Product ID, Locale, Promo Code]
Output: DataFrame with promo application status per row.
"""

import logging
import os
import platform
import time
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

import pandas as pd
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.common.action_chains import ActionChains
from selenium.common.exceptions import (
    TimeoutException,
    StaleElementReferenceException,
    ElementClickInterceptedException,
    NoSuchElementException,
)

from browser_pool import (
    create_driver,
    get_driver_from_pool,
    cleanup_driver_between_skus,
    proactive_memory_cleanup,
)
from sku_engine import (
    normalize_locale,
    resolve_product_id,
    get_product_page_url,
    check_availability_and_cart,
    fetch_cms_metadata_for_skus,
    load_cms_cache,
    save_cms_cache,
    _SKU_PID_CACHE,
    _CMS_META_CACHE,
    BASE_URL_US,
    BASE_URL_CA,
)

# ─── Platform-aware modifier key ─────────────────────────────────────────────
# macOS uses Command for select-all; Linux/Windows use Control.
_SELECT_ALL_MOD = Keys.COMMAND if platform.system() == "Darwin" else Keys.CONTROL

# ─── Configuration ───────────────────────────────────────────────────────────
BASKET_LOAD_TIMEOUT = 25
PROMO_APPLY_TIMEOUT = 15
ATB_WAIT_TIMEOUT = 25
SCREENSHOT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "promo_screenshots")

BASKET_URL_US = f"{BASE_URL_US}/basket"
BASKET_URL_CA = f"{BASE_URL_CA}/basket"

# ─── Selectors ───────────────────────────────────────────────────────────────
PROMO_INPUT_SEL = "input[data-at='bsk_promo_input']"
PROMO_APPLY_BTN = "button[data-at='apply_btn']"
PROMO_ERROR_MSG = "p[role='alert']"
PROMO_ALERT_ICON = "span[data-at='alert_icon']"
VIEW_OFFERS_BTN = "button[data-comp*='BaseComponent']"

# ATB button selectors (reused from sku_engine pattern)
ATB_SELECTORS = [
    "button[data-at='add_to_basket_btn']",
    "button[data-at='add_to_basket_btn_small_view']",
    "button[data-at='add_to_basket_btn_sticky']",
]
OOS_SELECTOR = "button[data-at='out_of_stock_btn']"
CART_BADGE_SEL = "div[data-at='basket_count']"

# Applied promo tag: button inside FeaturedOffers that has both a <span> (label)
# and an <svg> (X close icon) — structural pattern, no fragile CSS classes
APPLIED_PROMO_TAG_BTN = "div[data-comp*='FeaturedOffers'] button[type='button']"
# Alert/error message inside the promo form
PROMO_ALERT_MSG = "p[role='alert']"

# Basket item remove button (data-at="bsk_sku_remove" on Sephora basket page)
BASKET_REMOVE_BTN = "button[data-at='bsk_sku_remove']"
BASKET_ITEM_SEL = "[data-at='basket_item'], [data-comp*='BasketItem']"

# ─── Login Selectors ─────────────────────────────────────────────────────────
SIGN_IN_TRIGGER = "button#account_drop_trigger"
SIGN_IN_EMAIL = "input[data-at='signin_email']"
SIGN_IN_PASSWORD = "input[data-at='signin_password']"
SIGN_IN_SUBMIT = "button[data-at='sign_in_button']"
SIGN_IN_MODAL = "div[data-at='modal_body']"
SIGNED_IN_INDICATOR = "[data-at='sign_in_header']"

LOGIN_TIMEOUT = 20


def _cleanup_after_login_failure(driver: webdriver.Chrome) -> None:
    """
    After a failed login, ensure the browser is in a clean state:
    close modals, dismiss overlays, press Escape.
    This prevents leftover modals from blocking subsequent navigation/ATB.
    """
    try:
        driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
        time.sleep(0.3)
    except Exception:
        pass

    try:
        driver.execute_script("""
            var closeSelectors = [
                '[data-at="modal_close"]', '[aria-label="close"]',
                '[data-at="cancel_button"]', 'button[class*="close"]'
            ];
            closeSelectors.forEach(function(sel) {
                var btn = document.querySelector(sel);
                if (btn) btn.click();
            });
            document.querySelectorAll('[class*="overlay"], [class*="backdrop"], [class*="modal-mask"]').forEach(function(el) {
                el.style.display = 'none';
            });
        """)
    except Exception:
        pass

    try:
        driver.get("about:blank")
        time.sleep(0.3)
    except Exception:
        pass


def _is_logged_in(driver: webdriver.Chrome) -> bool:
    """
    Quick check if the current session is still authenticated.
    Avoids re-login on every batch by detecting the signed-in state.
    """
    try:
        # If 'Sign In' text is NOT present in the header, user is logged in
        result = driver.execute_script("""
            var el = document.querySelector("[data-at='sign_in_header']");
            if (!el) return true;  // element gone = logged in
            var txt = (el.textContent || '').trim().toLowerCase();
            return txt !== 'sign in';
        """)
        return bool(result)
    except Exception:
        return False


def _login_to_sephora(
    driver: webdriver.Chrome, email: str, password: str, locale: str = "us"
) -> bool:
    """
    Log in to Sephora using the Sign In modal.
    Returns True if login was successful, False otherwise.
    """
    base_url = BASE_URL_CA if normalize_locale(locale) == "ca" else BASE_URL_US

    for attempt in range(1, 3):
        try:
            # Navigate to homepage to access the sign-in trigger
            driver.get(base_url)
            # Wait for page shell to render instead of blind sleep
            try:
                WebDriverWait(driver, 10).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "nav, header, [data-comp*='Header']"))
                )
            except TimeoutException:
                time.sleep(2)  # fallback if header never appears

            # Dismiss cookie-consent / overlay banners
            try:
                driver.execute_script("""
                    document.querySelectorAll(
                        '#onetrust-accept-btn-handler, '
                      + 'button[id*="accept"], '
                      + '[class*="cookie"] button, '
                      + '[class*="consent"] button'
                    ).forEach(function(b){ b.click(); });
                """)
                time.sleep(0.3)
            except Exception:
                pass

            # ── Step 1: Open account dropdown / modal ────────────────────────
            trigger_clicked = False

            # Strategy A: Primary selector
            try:
                sign_in_btn = WebDriverWait(driver, 8).until(
                    EC.element_to_be_clickable((By.CSS_SELECTOR, SIGN_IN_TRIGGER))
                )
                ActionChains(driver).move_to_element(sign_in_btn).click().perform()
                trigger_clicked = True
                time.sleep(0.5)
            except TimeoutException:
                pass

            # Strategy B: data-at='sign_in_header' (span in nav)
            if not trigger_clicked:
                try:
                    sign_in_span = driver.find_element(
                        By.CSS_SELECTOR, "[data-at='sign_in_header']"
                    )
                    ActionChains(driver).move_to_element(sign_in_span).click().perform()
                    trigger_clicked = True
                    time.sleep(0.5)
                except Exception:
                    pass

            # Strategy C: JS click on account trigger / sign-in header
            if not trigger_clicked:
                try:
                    clicked_js = driver.execute_script("""
                        var btn = document.querySelector('button#account_drop_trigger');
                        if (btn) { btn.click(); return true; }
                        var span = document.querySelector("[data-at='sign_in_header']");
                        if (span) { span.click(); return true; }
                        // Try any element that contains "Sign In" text in the header/nav area
                        var nav = document.querySelector('nav, header, [data-comp*="Header"]');
                        if (!nav) nav = document.body;
                        var els = nav.querySelectorAll('button, a, span');
                        for (var i = 0; i < els.length; i++) {
                            var t = (els[i].textContent || '').trim();
                            if (t === 'Sign In' && els[i].offsetParent !== null) {
                                els[i].click();
                                return true;
                            }
                        }
                        return false;
                    """)
                    if clicked_js:
                        trigger_clicked = True
                        time.sleep(1)
                        logging.info(f"[LOGIN] Dropdown opened via JS click (try {attempt})")
                except Exception:
                    pass

            if not trigger_clicked:
                logging.error(f"[LOGIN] Could not find Sign In trigger (attempt {attempt})")
                continue

            # ── Step 2: Check if modal opened directly (short wait) ──────────
            modal_open = False
            try:
                WebDriverWait(driver, 3).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, SIGN_IN_EMAIL))
                )
                modal_open = True
            except TimeoutException:
                pass

            # ── Step 3: If no modal, the trigger opened a dropdown.
            #            Click the "Sign In" link inside it. ──────────────────
            if not modal_open:
                logging.debug("[LOGIN] Modal not immediate — looking for Sign In link in dropdown")
                dropdown_sign_in_sels = [
                    "a[data-at='sign_in_link']",
                    "[data-at='sign_in_header']",
                    "button[data-at='sign_in_button']",
                    # text-based fallback
                    "a[href*='signin'], a[href*='sign-in']",
                ]
                clicked_dropdown = False
                for sel in dropdown_sign_in_sels:
                    try:
                        el = driver.find_element(By.CSS_SELECTOR, sel)
                        if el.is_displayed():
                            ActionChains(driver).move_to_element(el).click().perform()
                            clicked_dropdown = True
                            time.sleep(1)
                            break
                    except Exception:
                        continue

                if not clicked_dropdown:
                    # JS fallback: click any visible element containing "Sign In" text
                    try:
                        driver.execute_script("""
                            var links = document.querySelectorAll('a, button, span');
                            for (var i = 0; i < links.length; i++) {
                                var txt = (links[i].textContent || '').trim();
                                if (txt === 'Sign In' && links[i].offsetParent !== null) {
                                    links[i].click();
                                    break;
                                }
                            }
                        """)
                        time.sleep(1)
                    except Exception:
                        pass

                # Wait for the modal after the dropdown click
                try:
                    WebDriverWait(driver, 8).until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, SIGN_IN_EMAIL))
                    )
                    modal_open = True
                except TimeoutException:
                    pass

            if not modal_open:
                logging.warning(f"[LOGIN] Sign-in modal did not appear (attempt {attempt})")
                continue

            # ── Step 4: Fill credentials ─────────────────────────────────────
            email_input = driver.find_element(By.CSS_SELECTOR, SIGN_IN_EMAIL)
            ActionChains(driver).move_to_element(email_input).click().perform()
            email_input.send_keys(_SELECT_ALL_MOD + "a")
            email_input.send_keys(Keys.DELETE)
            email_input.send_keys(email)
            time.sleep(0.15)

            pwd_input = driver.find_element(By.CSS_SELECTOR, SIGN_IN_PASSWORD)
            ActionChains(driver).move_to_element(pwd_input).click().perform()
            pwd_input.send_keys(_SELECT_ALL_MOD + "a")
            pwd_input.send_keys(Keys.DELETE)
            pwd_input.send_keys(password)
            time.sleep(0.15)

            submit_btn = driver.find_element(By.CSS_SELECTOR, SIGN_IN_SUBMIT)
            ActionChains(driver).move_to_element(submit_btn).click().perform()

            # ── Step 5: Verify login succeeded ───────────────────────────────
            # Wait for Sign In header to disappear (confirms login success)
            # instead of blind time.sleep(3)
            try:
                WebDriverWait(driver, LOGIN_TIMEOUT).until_not(
                    EC.presence_of_element_located(
                        (By.XPATH, "//span[@data-at='sign_in_header' and contains(text(),'Sign In')]")
                    )
                )
                logging.info("[LOGIN] Successfully logged in to Sephora")
                return True
            except TimeoutException:
                try:
                    error_el = driver.find_element(By.CSS_SELECTOR, "div[data-at='modal_body'] p[role='alert']")
                    error_msg = error_el.text.strip()
                    logging.error(f"[LOGIN] Login failed: {error_msg}")
                except Exception:
                    logging.error("[LOGIN] Login may have failed — Sign In header still present")
                _cleanup_after_login_failure(driver)
                return False

        except Exception as e:
            logging.error(f"[LOGIN] Unexpected error during login (attempt {attempt}): {e}")
            _cleanup_after_login_failure(driver)

    logging.error("[LOGIN] Sign-in modal did not appear after 2 attempts")
    _cleanup_after_login_failure(driver)
    return False


def _get_basket_url(locale: str) -> str:
    return BASKET_URL_CA if normalize_locale(locale) == "ca" else BASKET_URL_US


def _slugify(name: str) -> str:
    """Convert product name to Sephora-style URL slug."""
    slug = name.lower().strip()
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    slug = re.sub(r"[\s]+", "-", slug)
    slug = re.sub(r"-+", "-", slug).strip("-")
    return slug


def _build_product_url_with_slug(
    sku: str, product_id: str, locale: str,
) -> str:
    """
    Build a Sephora product URL.
    Format: /product/P<id>?skuId=<sku>&country_switch=<cc>&lang=en
    """
    loc = normalize_locale(locale)
    clean_pid = str(product_id).strip().lstrip("P")
    base = BASE_URL_CA if loc == "ca" else BASE_URL_US
    country = "ca" if loc == "ca" else "us"

    return f"{base}/product/P{clean_pid}?skuId={sku}&country_switch={country}&lang=en"


# ─── Add to Basket (uses sku_engine's proven ATB logic) ─────────────────────

def _detect_already_in_basket(driver: webdriver.Chrome) -> bool:
    """
    Detect if the product is already in the basket.
    Sephora replaces the ATB button with a quantity selector showing
    'N in basket' when the item is already in cart.
    """
    try:
        result = driver.execute_script("""
            // Check for 'in basket' text in quantity selector area
            var qtySelects = document.querySelectorAll('select[data-at="sku_qty"]');
            for (var i = 0; i < qtySelects.length; i++) {
                var parent = qtySelects[i].closest('div[data-comp*="SkuQuantity"]')
                          || qtySelects[i].parentElement;
                if (parent) {
                    var txt = (parent.innerText || '').toLowerCase();
                    if (txt.indexOf('in basket') >= 0) return true;
                }
            }
            // Check for any span/div with 'in basket' near the ATB area
            var container = document.querySelector(
                '[data-comp*="SkuQuantity"], [data-comp*="AddToBasket"], '
              + '[data-comp*="ProductPage"]'
            ) || document.body;
            var allSpans = container.querySelectorAll('span, div');
            for (var j = 0; j < allSpans.length; j++) {
                var t = (allSpans[j].textContent || '').trim().toLowerCase();
                if (/\\d+\\s+in\\s+basket/.test(t)) return true;
            }
            return false;
        """)
        return bool(result)
    except Exception:
        return False


def _add_to_basket(driver: webdriver.Chrome, product_url: str) -> str:
    """
    Navigate to product page and add item to basket.
    Uses sku_engine's check_availability_and_cart for robust ATB detection.
    Returns: 'OK' on success, error string on failure.
    """
    MAX_NAV_RETRIES = 3
    for attempt in range(MAX_NAV_RETRIES):
        try:
            driver.get(product_url)
            logging.info(f"[PROMO] Navigated to: {product_url} (attempt {attempt+1})")
        except Exception as e:
            logging.error(f"[PROMO] Page load exception: {e}")
            return f"Page load failed: {e}"

        # ── Wait for SPA to settle (reliable flat wait) ────────────────
        time.sleep(4)

        # ── Early 404 / error-page detection ─────────────────────────────
        is_404 = False
        try:
            current_url = (driver.current_url or "").lower()
            if "/error/" in current_url or current_url.endswith("/error"):
                is_404 = True
            if "productnotcarried" in current_url:
                logging.warning(f"[PROMO] Redirected to productnotcarried: {driver.current_url}")
                return "Product not carried / discontinued"
        except Exception:
            pass
        if not is_404:
            try:
                body_text_early = (driver.find_element(By.TAG_NAME, "body").text or "").lower()
                if "page you're looking for cannot be found" in body_text_early or \
                   "page you\u2019re looking for cannot be found" in body_text_early:
                    is_404 = True
                if "this product is not available" in body_text_early:
                    logging.warning("[PROMO] Product not available page detected")
                    return "Product not available"
            except Exception:
                pass

        if is_404 and attempt < MAX_NAV_RETRIES - 1:
            wait_s = 5 * (attempt + 1)
            logging.warning(f"[PROMO] Got 404, retrying in {wait_s}s (attempt {attempt+1}/{MAX_NAV_RETRIES})")
            time.sleep(wait_s)
            continue
        elif is_404:
            logging.warning(f"[PROMO] Redirected to 404 after {MAX_NAV_RETRIES} attempts")
            return "Product not found (404)"
        break  # page loaded OK

    # ── Dismiss cookie consent that may block ATB button ─────────────────
    try:
        driver.execute_script("""
            document.querySelectorAll(
                '#onetrust-accept-btn-handler, '
              + 'button[id*="accept"], '
              + '[class*="cookie"] button, '
              + '[class*="consent"] button'
            ).forEach(function(b){ b.click(); });
        """)
    except Exception:
        pass

    # ── Check if product is already in basket ────────────────────────────
    # When an item is already in cart, Sephora replaces ATB with a qty
    # selector showing "N in basket". This is fine for promo testing.
    if _detect_already_in_basket(driver):
        logging.info("[PROMO] Product already in basket — skipping ATB click")
        return "OK"

    # ── Use sku_engine's proven ATB logic ─────────────────────────────────
    atb_result = check_availability_and_cart(driver)
    logging.info(f"[PROMO] sku_engine ATB result: {atb_result}")

    if "success" in atb_result.lower():
        return "OK"

    # After ATB attempt, re-check for "already in basket" (click may have
    # triggered the qty selector instead of the usual cart count change)
    if _detect_already_in_basket(driver):
        logging.info("[PROMO] Product now in basket (qty selector appeared)")
        return "OK"

    # ── ATB Retry: If "Button not found", page may not have rendered ─────
    # This happens when Sephora shows a consent wall, bot challenge, or
    # slow SPA hydration. Retry with a fresh navigation + longer wait.
    if "button not found" in atb_result.lower():
        logging.warning("[PROMO] ATB button not found — retrying with fresh navigation")
        try:
            driver.execute_script("""
                document.querySelectorAll(
                    '#onetrust-accept-btn-handler, '
                  + 'button[id*="accept"], '
                  + '[class*="cookie"] button, '
                  + '[class*="consent"] button, '
                  + '[class*="challenge"] button'
                ).forEach(function(b){ b.click(); });
            """)
            time.sleep(0.5)
        except Exception:
            pass

        # Re-navigate with longer settle time on retry
        try:
            driver.get(product_url)
            time.sleep(6)  # longer settle for retry
        except Exception:
            pass

        # Dismiss cookies again
        try:
            driver.execute_script("""
                document.querySelectorAll(
                    '#onetrust-accept-btn-handler, '
                  + 'button[id*="accept"], '
                  + '[class*="cookie"] button, '
                  + '[class*="consent"] button'
                ).forEach(function(b){ b.click(); });
            """)
        except Exception:
            pass

        if _detect_already_in_basket(driver):
            logging.info("[PROMO] Product already in basket on retry")
            return "OK"

        atb_result2 = check_availability_and_cart(driver)
        logging.info(f"[PROMO] sku_engine ATB result (retry): {atb_result2}")

        if "success" in atb_result2.lower():
            return "OK"

        if _detect_already_in_basket(driver):
            return "OK"

        return atb_result2

    return atb_result


# ─── Clear Basket ────────────────────────────────────────────────────────────

def _clear_basket(driver: webdriver.Chrome, locale: str) -> None:
    """Navigate to basket and remove all items + applied promos."""
    basket_url = _get_basket_url(locale)
    try:
        driver.get(basket_url)
        WebDriverWait(driver, BASKET_LOAD_TIMEOUT).until(
            EC.presence_of_element_located(
                (By.CSS_SELECTOR, f"{BASKET_ITEM_SEL}, [data-at='empty_basket'],"
                 " [data-comp*='EmptyBasket'], h2")
            )
        )
    except Exception:
        return

    # Remove applied promo tags first (click the X button on each promo tag)
    try:
        promo_close_btns = driver.execute_script("""
            const fo = document.querySelector("div[data-comp*='FeaturedOffers']");
            if (!fo) return [];
            const btns = fo.querySelectorAll("button[type='button']");
            const closeBtns = [];
            btns.forEach(btn => {
                const svg = btn.querySelector('svg');
                const span = btn.querySelector('span');
                if (svg && span) {
                    const text = (span.textContent || '').trim().toLowerCase();
                    if (text && text !== 'view featured offers' &&
                        text !== 'add promo or reward code' && text !== 'apply') {
                        closeBtns.push(btn);
                    }
                }
            });
            return closeBtns;
        """)
        for btn in (promo_close_btns or []):
            try:
                ActionChains(driver).move_to_element(btn).click().perform()
                time.sleep(0.5)
            except Exception:
                try:
                    driver.execute_script("arguments[0].click();", btn)
                    time.sleep(0.5)
                except Exception:
                    pass
    except Exception:
        pass

    # Keep removing items until none left (max 20 iterations to avoid infinite loop)
    for _ in range(20):
        try:
            remove_btns = driver.find_elements(By.CSS_SELECTOR, BASKET_REMOVE_BTN)
            if not remove_btns:
                remove_btns = driver.find_elements(
                    By.CSS_SELECTOR,
                    "button[aria-label*='Remove'], button[aria-label*='remove'],"
                    " button[data-at='remove_item'], button[data-at='basket_remove_btn']"
                )
            if not remove_btns:
                break
            driver.execute_script("arguments[0].click();", remove_btns[0])
            time.sleep(1.0)
        except (StaleElementReferenceException, IndexError):
            time.sleep(0.3)
            continue
        except Exception:
            break


# ─── Handle Promo Selection Modal ────────────────────────────────────────────

def _handle_promo_modal(driver: webdriver.Chrome, wait_seconds: float = 0.5) -> bool:
    """
    After clicking Apply, some promos trigger a modal asking the user to select
    free gift items (e.g. "Select 1 item(s) below.").
    Detects the modal, clicks the first Add button, waits for "Added", clicks Done.
    Returns True if a modal was handled, False otherwise.

    wait_seconds: how long to wait for the modal to appear initially.
    """
    MODAL_SEL = "[data-at='modal_dialog'], [data-at='add_promo_modal_title']"
    ADD_BTN_SEL = "[data-at='promo_item_add_button']"
    ADDED_SEL = "[data-at='applied_promo']"
    DONE_BTN_SEL = "[data-at='done_button']"
    CANCEL_BTN_SEL = "[data-at='cancel_button']"

    # Wait for modal to appear (returns early if found)
    try:
        if wait_seconds <= 1.0:
            time.sleep(wait_seconds)
            quick = driver.find_elements(By.CSS_SELECTOR, MODAL_SEL)
            if not quick:
                return False
        else:
            WebDriverWait(driver, wait_seconds).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, MODAL_SEL))
            )
    except (TimeoutException, Exception):
        return False

    # Modal element found — wait for it to be fully rendered
    try:
        WebDriverWait(driver, 3).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, MODAL_SEL))
        )
    except (TimeoutException, Exception):
        return False

    logging.info("[PROMO] Promo selection modal detected — selecting item")

    # Wait for Add button to appear inside modal (event-driven)
    try:
        WebDriverWait(driver, 5).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "[data-at='promo_item_add_button']"))
        )
    except TimeoutException:
        time.sleep(0.5)  # fallback

    # Click the first available "Add" button in the modal
    add_clicked = False

    # Strategy 1: WebDriverWait + ActionChains
    try:
        add_btn = WebDriverWait(driver, 5).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, ADD_BTN_SEL))
        )
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", add_btn)
        time.sleep(0.3)
        ActionChains(driver).move_to_element(add_btn).click().perform()
        add_clicked = True
        logging.info("[PROMO] Clicked Add on first promo item (ActionChains)")
    except Exception:
        pass

    # Strategy 2: JS click on first Add button
    if not add_clicked:
        try:
            clicked = driver.execute_script("""
                var btns = document.querySelectorAll("[data-at='promo_item_add_button']");
                for (var i = 0; i < btns.length; i++) {
                    if (btns[i].offsetParent !== null) {
                        btns[i].click();
                        return true;
                    }
                }
                if (btns.length > 0) { btns[0].click(); return true; }
                return false;
            """)
            if clicked:
                add_clicked = True
                logging.info("[PROMO] Clicked Add on first promo item (JS click)")
        except Exception:
            pass

    # Strategy 3: Find button within modal dialog specifically
    if not add_clicked:
        try:
            clicked = driver.execute_script("""
                var modal = document.querySelector("[data-at='modal_dialog']");
                if (!modal) return false;
                var btn = modal.querySelector("[data-at='promo_item_add_button']");
                if (!btn) {
                    // Fallback: look for any button containing "Add" text inside modal
                    var allBtns = modal.querySelectorAll("button");
                    for (var i = 0; i < allBtns.length; i++) {
                        var txt = (allBtns[i].textContent || '').trim();
                        if (txt === 'Add') { btn = allBtns[i]; break; }
                    }
                }
                if (btn) { btn.click(); return true; }
                return false;
            """)
            if clicked:
                add_clicked = True
                logging.info("[PROMO] Clicked Add on first promo item (modal-scoped JS)")
        except Exception:
            pass

    if not add_clicked:
        logging.warning("[PROMO] Could not click Add in promo modal — all strategies failed")
        try:
            driver.execute_script(
                "var btn = document.querySelector(\"[data-at='cancel_button']\"); if(btn) btn.click();"
            )
        except Exception:
            pass
        return False

    # Wait for "Added" confirmation (data-at='applied_promo' appears)
    try:
        WebDriverWait(driver, 5).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, ADDED_SEL))
        )
        logging.info("[PROMO] Item added confirmation seen")
    except TimeoutException:
        logging.warning("[PROMO] Did not see 'Added' confirmation, proceeding to Done anyway")

    time.sleep(0.5)

    # Click the Done button (it becomes enabled after item is added)
    done_clicked = False
    # Wait for Done button to become enabled (disabled attr removed)
    try:
        WebDriverWait(driver, 5).until(
            lambda d: d.execute_script("""
                var btn = document.querySelector("[data-at='done_button']");
                return btn && !btn.disabled;
            """)
        )
    except Exception:
        pass

    # Strategy 1: Selenium click
    try:
        done_btn = driver.find_element(By.CSS_SELECTOR, DONE_BTN_SEL)
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", done_btn)
        time.sleep(0.3)
        ActionChains(driver).move_to_element(done_btn).click().perform()
        done_clicked = True
        logging.info("[PROMO] Clicked Done on promo modal")
    except Exception:
        pass

    # Strategy 2: JS click
    if not done_clicked:
        try:
            driver.execute_script(
                "var btn = document.querySelector(\"[data-at='done_button']\"); if(btn) btn.click();"
            )
            done_clicked = True
            logging.info("[PROMO] Clicked Done on promo modal (JS)")
        except Exception:
            logging.warning("[PROMO] Could not click Done button")

    # Wait for modal to close
    try:
        WebDriverWait(driver, 5).until(
            EC.invisibility_of_element_located((By.CSS_SELECTOR, "[data-at='modal_dialog']"))
        )
    except TimeoutException:
        # Force close via JS
        try:
            driver.execute_script("""
                var modal = document.querySelector("[data-at='modal_dialog']");
                if (modal) modal.style.display = 'none';
            """)
        except Exception:
            pass

    time.sleep(1.0)
    return True


# ─── Apply Promo Code ───────────────────────────────────────────────────────

def _apply_promo_code(driver: webdriver.Chrome, locale: str, promo_code: str, sku: str = "") -> Dict[str, str]:
    """
    Navigate to basket and apply promo code.

    Returns:
        {
            "status": "Applied" | "Failed" | "Error",
            "message": description of result,
            "promo_label": applied promo label (if successful),
            "screenshot": path to screenshot file (if captured),
        }
    """
    def _result_with_screenshot(status: str, message: str, promo_label: str = "") -> Dict[str, str]:
        """Capture screenshot at the moment result is determined, then return."""
        screenshot = ""
        if sku and status in ("Applied", "Failed"):
            screenshot = _capture_promo_screenshot(driver, sku, promo_code)
        return {"status": status, "message": message, "promo_label": promo_label, "screenshot": screenshot}

    basket_url = _get_basket_url(locale)
    try:
        driver.get(basket_url)
    except Exception as e:
        return {"status": "Error", "message": f"Basket page load failed: {e}", "promo_label": ""}

    # Wait for basket to load
    try:
        WebDriverWait(driver, BASKET_LOAD_TIMEOUT).until(
            EC.presence_of_element_located(
                (By.CSS_SELECTOR, f"{PROMO_INPUT_SEL}, [data-at='empty_basket'],"
                 " [data-comp*='EmptyBasket'], [data-comp*='FeaturedOffers']")
            )
        )
    except TimeoutException:
        return {"status": "Error", "message": "Basket page timed out", "promo_label": ""}

    # Check if basket is empty
    try:
        empty_indicators = driver.find_elements(
            By.CSS_SELECTOR,
            "[data-at='empty_basket'], [data-comp*='EmptyBasket']"
        )
        if empty_indicators:
            return {"status": "Error", "message": "Basket is empty — product not added", "promo_label": ""}
    except Exception:
        pass

    # ── Expand the FeaturedOffers / promo section ──────────────────────────────
    # The promo input is hidden behind an "Add promo or reward code" toggle button.
    # Must click it first to reveal the input field + Apply button.
    def _click_expand_promo_section() -> bool:
        """Try multiple strategies to expand the promo code input section.
        Returns True if a button was clicked."""

        # Strategy 1: XPath text-match on button text (handles exact text)
        try:
            offers_btn = driver.find_elements(
                By.XPATH,
                "//button[contains(text(),'View featured offers') or "
                "contains(text(),'view featured offers') or "
                "contains(text(),'Add promo or reward code') or "
                "contains(text(),'add promo or reward code')]"
            )
            if offers_btn:
                driver.execute_script("arguments[0].scrollIntoView({block:'center'});", offers_btn[0])
                time.sleep(0.3)
                ActionChains(driver).move_to_element(offers_btn[0]).click().perform()
                logging.info("[PROMO] Expand button clicked via XPath text match")
                return True
        except Exception:
            pass

        # Strategy 2: JS — find button by innerText (handles text inside child spans)
        try:
            clicked = driver.execute_script("""
                var fo = document.querySelector("div[data-comp*='FeaturedOffers']");
                var root = fo || document.body;
                var buttons = root.querySelectorAll("button[data-comp*='BaseComponent'], button[type='button']");
                for (var i = 0; i < buttons.length; i++) {
                    var txt = (buttons[i].innerText || buttons[i].textContent || '').trim().toLowerCase();
                    if (txt.indexOf('add promo') >= 0 || txt.indexOf('reward code') >= 0
                        || txt.indexOf('featured offers') >= 0 || txt.indexOf('promo code') >= 0) {
                        buttons[i].scrollIntoView({block: 'center'});
                        buttons[i].click();
                        return true;
                    }
                }
                return false;
            """)
            if clicked:
                logging.info("[PROMO] Expand button clicked via JS innerText scan")
                return True
        except Exception:
            pass

        # Strategy 3: CSS selector for FeaturedOffers toggle button
        # Sephora uses data-comp="BaseComponent" buttons inside FeaturedOffers
        try:
            fo_buttons = driver.find_elements(
                By.CSS_SELECTOR,
                "div[data-comp*='FeaturedOffers'] button[data-comp*='BaseComponent']"
            )
            for btn in fo_buttons:
                try:
                    txt = (btn.text or "").strip().lower()
                    if any(kw in txt for kw in ("promo", "reward", "offer", "code")):
                        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", btn)
                        time.sleep(0.2)
                        ActionChains(driver).move_to_element(btn).click().perform()
                        logging.info("[PROMO] Expand button clicked via CSS BaseComponent match")
                        return True
                except StaleElementReferenceException:
                    continue
        except Exception:
            pass

        return False

    # First expand attempt
    expand_clicked = _click_expand_promo_section()
    if expand_clicked:
        time.sleep(1.0)

    # Dismiss overlays ONLY if they are blocking the promo input
    try:
        driver.execute_script("""
            var promoInput = document.querySelector("input[data-at='bsk_promo_input']");
            if (promoInput) {
                var rect = promoInput.getBoundingClientRect();
                if (rect.width > 0 && rect.height > 0) {
                    var blocking = document.elementFromPoint(
                        rect.x + rect.width / 2, rect.y + rect.height / 2
                    );
                    if (blocking && blocking !== promoInput
                        && !promoInput.contains(blocking)) {
                        var overlay = blocking.closest(
                            '[class*="modal"],[class*="overlay"],[class*="popup"]'
                        );
                        if (overlay) overlay.style.display = 'none';
                    }
                }
            }
            document.querySelectorAll('dialog[open]').forEach(d => d.close());
        """)
        time.sleep(0.3)
    except Exception:
        pass

    # Find promo input — wait for CLICKABLE (not just present)
    promo_input = None
    try:
        promo_input = WebDriverWait(driver, 8).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, PROMO_INPUT_SEL))
        )
    except TimeoutException:
        try:
            promo_input = driver.find_element(By.CSS_SELECTOR, PROMO_INPUT_SEL)
        except NoSuchElementException:
            promo_input = None

    # ── Retry: if input still not found, the expand section wasn't clicked ────
    # This handles cases where the first expand attempt was silently swallowed,
    # or the page hadn't fully rendered the FeaturedOffers section yet.
    if promo_input is None:
        logging.warning("[PROMO] Promo input not found after first attempt — retrying expand")
        # Wait a moment for SPA to finish rendering
        time.sleep(1.5)
        retry_clicked = _click_expand_promo_section()
        if retry_clicked:
            time.sleep(1.5)
        # Also try data-testid selector as fallback
        try:
            promo_input = WebDriverWait(driver, 8).until(
                EC.element_to_be_clickable((By.CSS_SELECTOR,
                    f"{PROMO_INPUT_SEL}, input[data-testid='promoInput']"))
            )
        except TimeoutException:
            try:
                promo_input = driver.find_element(
                    By.CSS_SELECTOR, f"{PROMO_INPUT_SEL}, input[data-testid='promoInput']"
                )
            except NoSuchElementException:
                return {"status": "Error", "message": "Promo input field not found", "promo_label": ""}

    # ── Type promo code using ActionChains (generates real key events) ────────
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", promo_input)
        time.sleep(0.3)
        ActionChains(driver).move_to_element(promo_input).click().perform()
        time.sleep(0.2)
        promo_input.send_keys(_SELECT_ALL_MOD + "a")
        promo_input.send_keys(Keys.DELETE)
        time.sleep(0.1)
        promo_input.send_keys(promo_code)
        time.sleep(0.3)
    except Exception as e:
        logging.warning(f"[PROMO] ActionChains type failed ({e}), using JS fallback")
        try:
            driver.execute_script(
                "var inp = arguments[0]; var val = arguments[1];"
                "var nset = Object.getOwnPropertyDescriptor("
                "  window.HTMLInputElement.prototype, 'value').set;"
                "nset.call(inp, val);"
                "inp.dispatchEvent(new Event('input',  {bubbles:true}));"
                "inp.dispatchEvent(new Event('change', {bubbles:true}));",
                promo_input, promo_code
            )
            time.sleep(0.3)
        except Exception as e2:
            return {"status": "Error", "message": f"Could not enter promo code: {e2}", "promo_label": ""}

    # Verify input value was set
    try:
        actual_val = promo_input.get_attribute("value") or ""
        logging.info(f"[PROMO] Input value after typing: '{actual_val}'")
    except Exception:
        pass

    pre_apply_labels = set()
    try:
        pre_apply_labels = _get_applied_promo_labels(driver)
        if pre_apply_labels:
            logging.info(f"[PROMO] Pre-apply promo tags in DOM: {pre_apply_labels}")
    except Exception:
        pass

    # ── Click Apply button (multi-strategy) ─────────────────────────────────────
    apply_clicked = False

    # ── BEFORE clicking Apply: inject a MutationObserver on document.body to
    #    capture transient error messages. MUST be on document.body because:
    #    - Sephora's React re-renders replace the entire FeaturedOffers container
    #    - An observer on the old container goes stale and misses errors
    #    - document.body is ALWAYS stable regardless of React reconciliation
    #    The observer captures p[role='alert'], InputMsg, and alert_icon appearances
    #    even if React removes them 200ms later.
    try:
        driver.execute_script("""
            window.__promoErrors = [];
            window.__promoAlertIconSeen = false;
            window.__promoObserver = new MutationObserver(function(mutations) {
                mutations.forEach(function(m) {
                    // Handle added nodes (new elements inserted)
                    m.addedNodes.forEach(function(node) {
                        if (node.nodeType !== 1) return;
                        var targets = [];
                        if (node.matches && (node.matches("p[role='alert']")
                            || node.matches("[data-comp*='InputMsg']"))) {
                            targets.push(node);
                        }
                        var children = node.querySelectorAll
                            ? node.querySelectorAll("p[role='alert'], [data-comp*='InputMsg']")
                            : [];
                        for (var i = 0; i < children.length; i++) targets.push(children[i]);
                        targets.forEach(function(t) {
                            var txt = (t.textContent || '').trim();
                            if (txt && window.__promoErrors.indexOf(txt) === -1) {
                                window.__promoErrors.push(txt);
                            }
                        });
                        if (node.matches && node.matches("span[data-at='alert_icon']")) {
                            window.__promoAlertIconSeen = true;
                        }
                        var icons = node.querySelectorAll
                            ? node.querySelectorAll("span[data-at='alert_icon']")
                            : [];
                        if (icons.length > 0) window.__promoAlertIconSeen = true;
                    });

                    // Handle characterData changes (text updates to existing nodes)
                    if (m.type === 'characterData') {
                        var parent = m.target.parentElement;
                        if (parent && (parent.matches("p[role='alert']")
                            || parent.matches("[data-comp*='InputMsg']"))) {
                            var txt = (parent.textContent || '').trim();
                            if (txt && window.__promoErrors.indexOf(txt) === -1) {
                                window.__promoErrors.push(txt);
                            }
                        }
                    }

                    // Handle attribute changes (role='alert' being set)
                    if (m.type === 'attributes' && m.attributeName === 'role') {
                        var el = m.target;
                        if (el.getAttribute && el.getAttribute('role') === 'alert') {
                            var txt = (el.textContent || '').trim();
                            if (txt && window.__promoErrors.indexOf(txt) === -1) {
                                window.__promoErrors.push(txt);
                            }
                        }
                    }
                });
            });
            window.__promoObserver.observe(document.body, {
                childList: true,
                subtree: true,
                characterData: true,
                attributes: true,
                attributeFilter: ['role']
            });
        """)
    except Exception:
        pass

    # Strategy 1: ActionChains trusted click on the Apply button
    # IMPORTANT: Scope to FeaturedOffers form to avoid clicking the Beauty Insider "Apply" button
    SCOPED_APPLY_BTN = "div[data-comp*='FeaturedOffers'] form button[data-at='apply_btn']"
    try:
        apply_btn = WebDriverWait(driver, 5).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, SCOPED_APPLY_BTN))
        )
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", apply_btn)
        time.sleep(0.2)
        ActionChains(driver).move_to_element(apply_btn).click().perform()
        logging.info("[PROMO] Apply button clicked via ActionChains")
        apply_clicked = True
    except (TimeoutException, ElementClickInterceptedException, StaleElementReferenceException):
        logging.warning("[PROMO] Apply button ActionChains failed, trying fallbacks")
    except Exception as e:
        logging.warning(f"[PROMO] Apply button click error: {e}")

    # Strategy 2: JS click on Apply button (scoped, then fallback to global)
    if not apply_clicked:
        try:
            apply_btn = driver.find_element(By.CSS_SELECTOR, SCOPED_APPLY_BTN)
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", apply_btn)
            time.sleep(0.2)
            driver.execute_script("arguments[0].click();", apply_btn)
            logging.info("[PROMO] Apply button clicked via JS (scoped)")
            apply_clicked = True
        except Exception:
            pass

    # Strategy 2b: Fallback to unscoped selector (in case form structure differs)
    if not apply_clicked:
        try:
            apply_btn = driver.find_element(By.CSS_SELECTOR, PROMO_APPLY_BTN)
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", apply_btn)
            time.sleep(0.2)
            driver.execute_script("arguments[0].click();", apply_btn)
            logging.info("[PROMO] Apply button clicked via JS (global)")
            apply_clicked = True
        except Exception:
            pass

    # Strategy 3: Submit the form directly
    if not apply_clicked:
        try:
            driver.execute_script("""
                const fo = document.querySelector("div[data-comp*='FeaturedOffers']");
                if (fo) {
                    const form = fo.querySelector('form');
                    if (form) {
                        form.requestSubmit();
                        return true;
                    }
                }
                return false;
            """)
            logging.info("[PROMO] Promo form submitted via JS requestSubmit")
            apply_clicked = True
        except Exception:
            pass

    # Strategy 4: Press Enter on the promo input
    if not apply_clicked:
        try:
            promo_input.send_keys(Keys.RETURN)
            logging.info("[PROMO] Promo submitted via Enter key on input")
            apply_clicked = True
        except (StaleElementReferenceException, Exception):
            # Re-find the input and try again
            try:
                fresh_input = driver.find_element(By.CSS_SELECTOR, PROMO_INPUT_SEL)
                fresh_input.send_keys(Keys.RETURN)
                logging.info("[PROMO] Promo submitted via Enter key on re-found input")
                apply_clicked = True
            except Exception:
                pass

    if not apply_clicked:
        # Clean up observer
        try:
            driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
        except Exception:
            pass
        return {"status": "Error", "message": "Apply button not clickable (all strategies failed)", "promo_label": ""}

    # ── Check for promo selection modal (free gift / GWP promos) ────────────
    # Some valid promos trigger a modal asking user to select item(s).
    # If detected: click Add on first item, click Done, then confirm promo tag.
    modal_handled = _handle_promo_modal(driver)
    if modal_handled:
        # Modal was handled — promo is valid. Check for the promo tag now.
        time.sleep(1.0)
        try:
            current_labels = _get_applied_promo_labels(driver)
            new_labels = current_labels - pre_apply_labels
            if new_labels:
                label = next(iter(new_labels))
                logging.info(f"[PROMO] Promo tag confirmed after modal: '{label}'")
                try:
                    driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                except Exception:
                    pass
                return _result_with_screenshot("Applied", f"Promo applied: {label}", label)
        except Exception:
            pass
        # Even if no tag yet, the modal confirmed validity — still mark Applied
        logging.info("[PROMO] Promo modal handled — marking as Applied (modal confirmation)")
        try:
            driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
        except Exception:
            pass
        return _result_with_screenshot("Applied", f"Promo applied (item selected from modal): {promo_code}", promo_code)

    # ── Rapid early check: poll every 100ms for first 3s after Apply click ──
    # This catches errors that React renders and removes within milliseconds.
    # The main poll (0.5s interval) would miss these transient renders.
    for _rapid in range(30):  # 30 x 100ms = 3s
        time.sleep(0.1)
        try:
            rapid_result = driver.execute_script("""
                // Check for promo selection modal first
                var modal = document.querySelector("[data-at='modal_dialog']") ||
                            document.querySelector("[data-at='add_promo_modal_title']");
                if (modal) return {source: 'modal', msg: ''};
                // Check observer captures first (highest priority)
                if (window.__promoErrors && window.__promoErrors.length > 0) {
                    return {source: 'observer', msg: window.__promoErrors[0]};
                }
                // Check live DOM
                var fo = document.querySelector("div[data-comp*='FeaturedOffers']");
                var root = fo || document.body;
                var alert = root.querySelector("p[role='alert']");
                if (alert) {
                    var txt = (alert.textContent || '').trim();
                    if (txt) return {source: 'dom_alert', msg: txt};
                }
                var im = root.querySelector("[data-comp*='InputMsg']");
                if (im) {
                    var txt2 = (im.textContent || '').trim();
                    if (txt2) return {source: 'dom_inputmsg', msg: txt2};
                }
                // Check aria-invalid on promo input (Sephora sets this on rejection)
                var inp = document.querySelector("input[data-at='bsk_promo_input']");
                if (inp && inp.getAttribute('aria-invalid') === 'true') {
                    var errId = inp.getAttribute('aria-describedby') || '';
                    if (errId) {
                        var errEl = document.getElementById(errId);
                        if (errEl) {
                            var etxt = (errEl.textContent || '').trim();
                            if (etxt) return {source: 'aria_invalid', msg: etxt};
                        }
                    }
                }
                var icon = root.querySelector("span[data-at='alert_icon']");
                if (icon) return {source: 'icon', msg: ''};
                return null;
            """)
            if rapid_result:
                msg = (rapid_result.get("msg") or "").strip()
                src = rapid_result.get("source", "")
                if src == "modal":
                    # Modal appeared during rapid poll — handle it immediately
                    logging.info("[PROMO] Modal detected during rapid poll — handling")
                    modal_handled_rapid = _handle_promo_modal(driver, wait_seconds=0.1)
                    if modal_handled_rapid:
                        time.sleep(1.0)
                        try:
                            current_labels = _get_applied_promo_labels(driver)
                            new_labels = current_labels - pre_apply_labels
                            if new_labels:
                                label = next(iter(new_labels))
                                logging.info(f"[PROMO] Promo tag confirmed after modal (rapid): '{label}'")
                                try:
                                    driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                                except Exception:
                                    pass
                                return _result_with_screenshot("Applied", f"Promo applied: {label}", label)
                        except Exception:
                            pass
                        logging.info("[PROMO] Modal handled in rapid poll — marking as Applied")
                        try:
                            driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                        except Exception:
                            pass
                        return _result_with_screenshot("Applied", f"Promo applied (item selected from modal): {promo_code}", promo_code)
                    # Modal detected but handling failed — continue polling
                    continue
                if msg:
                    logging.info(f"[PROMO] Error caught in rapid check ({src}): {msg}")
                    try:
                        driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                    except Exception:
                        pass
                    return _result_with_screenshot("Failed", msg, "")
                elif src == "icon":
                    # icon seen but no text yet — wait a bit more for text
                    time.sleep(0.3)
                    try:
                        icon_errs = driver.execute_script("return window.__promoErrors || [];") or []
                    except Exception:
                        icon_errs = []
                    if icon_errs:
                        logging.info(f"[PROMO] Error via icon+observer: {icon_errs[0]}")
                        try:
                            driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                        except Exception:
                            pass
                        return _result_with_screenshot("Failed", icon_errs[0].strip(), "")
                    # Check DOM one more time
                    try:
                        icon_text = driver.execute_script("""
                            var fo = document.querySelector("div[data-comp*='FeaturedOffers']");
                            var root = fo || document.body;
                            var alert = root.querySelector("p[role='alert']");
                            if (alert) return (alert.textContent || '').trim();
                            var im = root.querySelector("[data-comp*='InputMsg']");
                            if (im) return (im.textContent || '').trim();
                            return '';
                        """) or ""
                    except Exception:
                        icon_text = ""
                    if icon_text.strip():
                        logging.info(f"[PROMO] Error via icon+DOM: {icon_text.strip()}")
                        try:
                            driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                        except Exception:
                            pass
                        return _result_with_screenshot("Failed", icon_text.strip(), "")
        except Exception:
            pass

    # ── Post-rapid-poll modal check ────────────────────────────────────────
    # If no error was detected in the rapid 3s, check if a modal appeared
    # (it can take 1-3s to appear after Apply click for GWP/selection promos)
    modal_handled = _handle_promo_modal(driver, wait_seconds=2.0)
    if modal_handled:
        time.sleep(1.0)
        try:
            current_labels = _get_applied_promo_labels(driver)
            new_labels = current_labels - pre_apply_labels
            if new_labels:
                label = next(iter(new_labels))
                logging.info(f"[PROMO] Promo tag confirmed after modal (post-rapid): '{label}'")
                try:
                    driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                except Exception:
                    pass
                return _result_with_screenshot("Applied", f"Promo applied: {label}", label)
        except Exception:
            pass
        logging.info("[PROMO] Promo modal handled (post-rapid) — marking as Applied")
        try:
            driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
        except Exception:
            pass
        return _result_with_screenshot("Applied", f"Promo applied (item selected from modal): {promo_code}", promo_code)

    # ── Main poll loop (every 0.5s for remaining ~17s) ─────────────────────
    # Definitive signals:
    #   SUCCESS: New promo tag button appeared in FeaturedOffers
    #   FAILURE: MutationObserver captured error OR alert_icon/p[role='alert'] in DOM
    # "Input cleared" alone is NEVER treated as success.
    #
    # The MutationObserver (injected before Apply click) captures transient
    # p[role='alert'] / InputMsg text even if React removes it before our poll.
    input_cleared_at = -1  # poll index when input first cleared, -1 = not yet

    for poll_i in range(40):  # 40 x 0.5s = 20s
        time.sleep(0.5)

        # ── Priority 0: Check MutationObserver captured errors ──────────────
        # These are errors that appeared in the DOM at ANY point since Apply
        # click, even if React already removed them.
        try:
            observer_data = driver.execute_script("""
                return {
                    errors: window.__promoErrors || [],
                    iconSeen: !!window.__promoAlertIconSeen
                };
            """) or {}
        except Exception:
            observer_data = {}

        captured_errors = observer_data.get("errors", [])
        if captured_errors:
            error_msg = captured_errors[0].strip()
            logging.info(f"[PROMO] Error captured by observer: {error_msg}")
            try:
                driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
            except Exception:
                pass
            return _result_with_screenshot("Failed", error_msg, "")

        if observer_data.get("iconSeen"):
            # alert_icon was seen — wait briefly for error text to also be captured
            time.sleep(0.5)
            try:
                late_errors = driver.execute_script("return window.__promoErrors || [];") or []
            except Exception:
                late_errors = []
            if late_errors:
                msg = late_errors[0].strip()
            else:
                msg = "Promo rejected (error icon appeared)"
            logging.info(f"[PROMO] Error detected via observer alert_icon: {msg}")
            try:
                driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
            except Exception:
                pass
            return _result_with_screenshot("Failed", msg, "")

        # ── Also check current DOM state (belt-and-suspenders) ──────────────
        error_result = None
        try:
            error_result = driver.execute_script("""
                var result = {alertText: '', hasAlertIcon: false, inputValue: '', ariaInvalid: false};
                var fo = document.querySelector("div[data-comp*='FeaturedOffers']");
                var searchRoot = fo || document.body;

                var icon = searchRoot.querySelector("span[data-at='alert_icon']");
                if (icon) result.hasAlertIcon = true;

                var alerts = searchRoot.querySelectorAll("p[role='alert']");
                for (var i = 0; i < alerts.length; i++) {
                    var txt = (alerts[i].textContent || '').trim();
                    if (txt) { result.alertText = txt; break; }
                }
                if (!result.alertText) {
                    var msgs = searchRoot.querySelectorAll("[data-comp*='InputMsg']");
                    for (var j = 0; j < msgs.length; j++) {
                        var mtxt = (msgs[j].textContent || '').trim();
                        if (mtxt) { result.alertText = mtxt; break; }
                    }
                }

                var inp = document.querySelector("input[data-at='bsk_promo_input']");
                if (inp) {
                    result.inputValue = (inp.value || '').trim();
                    if (inp.getAttribute('aria-invalid') === 'true') {
                        result.ariaInvalid = true;
                        if (!result.alertText) {
                            var errId = inp.getAttribute('aria-describedby') || '';
                            if (errId) {
                                var errEl = document.getElementById(errId);
                                if (errEl) result.alertText = (errEl.textContent || '').trim();
                            }
                        }
                    }
                }
                return result;
            """)
        except Exception:
            error_result = None

        if error_result:
            alert_text = (error_result.get("alertText") or "").strip()
            has_alert_icon = error_result.get("hasAlertIcon", False)
            inp_val = (error_result.get("inputValue") or "").strip()

            if alert_text:
                logging.info(f"[PROMO] Error detected via DOM alert text: {alert_text}")
                try:
                    driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                except Exception:
                    pass
                return _result_with_screenshot("Failed", alert_text, "")

            if has_alert_icon:
                time.sleep(1)
                try:
                    late_errors = driver.execute_script("return window.__promoErrors || [];") or []
                except Exception:
                    late_errors = []
                try:
                    late_text = driver.execute_script("""
                        var fo = document.querySelector("div[data-comp*='FeaturedOffers']");
                        var root = fo || document.body;
                        var alert = root.querySelector("p[role='alert']");
                        if (alert) return (alert.textContent || '').trim();
                        var msg = root.querySelector("[data-comp*='InputMsg']");
                        if (msg) return (msg.textContent || '').trim();
                        return '';
                    """) or ""
                except Exception:
                    late_text = ""
                msg = (late_errors[0].strip() if late_errors else
                       late_text.strip() if late_text.strip() else
                       "Promo rejected (error icon appeared)")
                logging.info(f"[PROMO] Error detected via alert_icon: {msg}")
                try:
                    driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                except Exception:
                    pass
                return _result_with_screenshot("Failed", msg, "")

            # aria-invalid="true" with promo code still in input = definitive rejection
            if error_result.get("ariaInvalid") and inp_val:
                # The input still has the promo code AND aria-invalid is true
                # Try one more time to get error text
                time.sleep(0.3)
                try:
                    aria_msg = driver.execute_script("""
                        var inp = document.querySelector("input[data-at='bsk_promo_input']");
                        if (!inp) return '';
                        var errId = inp.getAttribute('aria-describedby') || '';
                        if (errId) {
                            var el = document.getElementById(errId);
                            if (el) return (el.textContent || '').trim();
                        }
                        var fo = document.querySelector("div[data-comp*='FeaturedOffers']");
                        var root = fo || document.body;
                        var p = root.querySelector("p[role='alert']");
                        if (p) return (p.textContent || '').trim();
                        var im = root.querySelector("[data-comp*='InputMsg']");
                        if (im) return (im.textContent || '').trim();
                        return '';
                    """) or ""
                except Exception:
                    aria_msg = ""
                if aria_msg.strip():
                    logging.info(f"[PROMO] Error detected via aria-invalid: {aria_msg.strip()}")
                    try:
                        driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                    except Exception:
                        pass
                    return _result_with_screenshot("Failed", aria_msg.strip(), "")
                # aria-invalid=true but no text found — still a rejection
                logging.info("[PROMO] aria-invalid=true detected with no error text")
                try:
                    driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                except Exception:
                    pass
                return _result_with_screenshot("Failed", "Promo rejected (input marked invalid)", "")

        else:
            inp_val = None

        # ── Check for NEW applied promo tag ──────────────────────────────────
        try:
            current_labels = _get_applied_promo_labels(driver)
            new_labels = current_labels - pre_apply_labels
            if new_labels:
                label = next(iter(new_labels))
                logging.info(f"[PROMO] Promo tag detected: '{label}'")
                try:
                    driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                except Exception:
                    pass
                return _result_with_screenshot("Applied", f"Promo applied: {label}", label)
        except Exception:
            pass

        # ── Check for late-appearing promo modal (every 5th poll = every 2.5s) ──
        if poll_i % 5 == 4:
            try:
                modal_els = driver.find_elements(By.CSS_SELECTOR, "[data-at='modal_dialog'], [data-at='add_promo_modal_title']")
                if modal_els:
                    logging.info(f"[PROMO] Modal detected during main poll (iteration {poll_i})")
                    modal_handled_late = _handle_promo_modal(driver, wait_seconds=0.1)
                    if modal_handled_late:
                        time.sleep(1.0)
                        try:
                            current_labels = _get_applied_promo_labels(driver)
                            new_labels = current_labels - pre_apply_labels
                            if new_labels:
                                label = next(iter(new_labels))
                                logging.info(f"[PROMO] Promo tag confirmed after late modal: '{label}'")
                                try:
                                    driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                                except Exception:
                                    pass
                                return _result_with_screenshot("Applied", f"Promo applied: {label}", label)
                        except Exception:
                            pass
                        logging.info("[PROMO] Late modal handled — marking as Applied")
                        try:
                            driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                        except Exception:
                            pass
                        return _result_with_screenshot("Applied", f"Promo applied (item selected from modal): {promo_code}", promo_code)
            except Exception:
                pass

        # ── Track input state ────────────────────────────────────────────────
        if error_result:
            inp_val = (error_result.get("inputValue") or "").strip()

        if inp_val == "" and input_cleared_at < 0:
            input_cleared_at = poll_i
            logging.info(f"[PROMO] Input cleared at poll {poll_i}")

        if input_cleared_at >= 0 and inp_val:
            logging.info(f"[PROMO] Input repopulated to '{inp_val}' — transient clear")
            input_cleared_at = -1

        # ── After 20+ polls (10s) since input clear: final determination ────
        if input_cleared_at >= 0 and (poll_i - input_cleared_at) >= 20:
            # Final check: observer may have captured errors we missed
            try:
                final_obs = driver.execute_script("return window.__promoErrors || [];") or []
            except Exception:
                final_obs = []
            if final_obs:
                msg = final_obs[0].strip()
                logging.info(f"[PROMO] Late observer error: {msg}")
                try:
                    driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                except Exception:
                    pass
                return _result_with_screenshot("Failed", msg, "")

            # Try to find a promo tag
            promo_label = ""
            for _retry in range(3):
                try:
                    current_labels = _get_applied_promo_labels(driver)
                    new_labels = current_labels - pre_apply_labels
                    if new_labels:
                        promo_label = next(iter(new_labels))
                        break
                except Exception:
                    pass
                promo_label = ""
                time.sleep(0.5)

            try:
                driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
            except Exception:
                pass

            if promo_label:
                logging.info(f"[PROMO] Input cleared + promo tag confirmed: '{promo_label}'")
                return _result_with_screenshot("Applied", f"Promo applied: {promo_label}", promo_label)

            # No promo tag → verify by re-applying the promo
            logging.info(f"[PROMO] Input cleared but NO promo tag — re-applying to verify")
            verify_result = _verify_promo_by_reapply(driver, promo_code, sku=sku)
            if verify_result:
                try:
                    driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                except Exception:
                    pass
                return verify_result
            # If verify returned None, fall through to Unknown
            logging.info(f"[PROMO] Re-apply verification inconclusive")
            try:
                driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
            except Exception:
                pass
            return _result_with_screenshot("Failed", "Promo not applied — no confirmation tag found after verification", "")

    # ── Timeout: 20s elapsed with no definitive signal ───────────────────────
    # Check observer one final time.
    try:
        final_obs_errors = driver.execute_script("return window.__promoErrors || [];") or []
    except Exception:
        final_obs_errors = []
    try:
        driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
    except Exception:
        pass

    if final_obs_errors:
        msg = final_obs_errors[0].strip()
        logging.info(f"[PROMO] Final observer error: {msg}")
        return _result_with_screenshot("Failed", msg, "")

    # Final DOM check
    try:
        final_state = driver.execute_script("""
            var result = {inputValue: '', alertText: '', hasIcon: false};
            var inp = document.querySelector("input[data-at='bsk_promo_input']");
            if (inp) result.inputValue = (inp.value || '').trim();
            var fo = document.querySelector("div[data-comp*='FeaturedOffers']");
            if (fo) {
                var icon = fo.querySelector("span[data-at='alert_icon']");
                if (icon) result.hasIcon = true;
                var alert = fo.querySelector("p[role='alert']");
                var msg = fo.querySelector("[data-comp*='InputMsg']");
                result.alertText = (alert ? alert.textContent : msg ? msg.textContent : '') || '';
            }
            return result;
        """) or {}
    except Exception:
        final_state = {}

    if final_state.get("hasIcon") or final_state.get("alertText", "").strip():
        msg = final_state.get("alertText", "").strip() or "Promo rejected (error icon appeared)"
        return _result_with_screenshot("Failed", msg, "")

    # Check for promo tag
    try:
        current_labels = _get_applied_promo_labels(driver)
        new_labels = current_labels - pre_apply_labels
        if new_labels:
            label = next(iter(new_labels))
            return _result_with_screenshot("Applied", f"Promo applied: {label}", label)
    except Exception:
        pass

    # Last resort: verify by re-applying
    if input_cleared_at >= 0:
        verify_result = _verify_promo_by_reapply(driver, promo_code, sku=sku)
        if verify_result:
            return verify_result
        return _result_with_screenshot("Failed", "Promo not applied — no confirmation tag found after verification", "")

    return _result_with_screenshot("Failed", "No promo tag or confirmation detected", "")


def _verify_promo_by_reapply(driver: webdriver.Chrome, promo_code: str, sku: str = "") -> Optional[Dict[str, str]]:
    """
    Verification step: re-type and re-apply the promo code on the current basket page.
    If the promo was truly applied before, Sephora will show an error like
    "already applied" or similar. If it failed/expired, the original error appears.
    Returns a result dict or None if inconclusive.
    """
    try:
        # Re-inject observer for this attempt
        driver.execute_script("""
            window.__promoErrors = [];
            window.__promoAlertIconSeen = false;
            if (window.__promoObserver) window.__promoObserver.disconnect();
            window.__promoObserver = new MutationObserver(function(mutations) {
                mutations.forEach(function(m) {
                    m.addedNodes.forEach(function(node) {
                        if (node.nodeType !== 1) return;
                        var targets = [];
                        if (node.matches && (node.matches("p[role='alert']")
                            || node.matches("[data-comp*='InputMsg']"))) {
                            targets.push(node);
                        }
                        var children = node.querySelectorAll
                            ? node.querySelectorAll("p[role='alert'], [data-comp*='InputMsg']")
                            : [];
                        for (var i = 0; i < children.length; i++) targets.push(children[i]);
                        targets.forEach(function(t) {
                            var txt = (t.textContent || '').trim();
                            if (txt && window.__promoErrors.indexOf(txt) === -1) {
                                window.__promoErrors.push(txt);
                            }
                        });
                        if (node.matches && node.matches("span[data-at='alert_icon']")) {
                            window.__promoAlertIconSeen = true;
                        }
                        var icons = node.querySelectorAll
                            ? node.querySelectorAll("span[data-at='alert_icon']")
                            : [];
                        if (icons.length > 0) window.__promoAlertIconSeen = true;
                    });
                    if (m.type === 'characterData') {
                        var parent = m.target.parentElement;
                        if (parent && (parent.matches("p[role='alert']")
                            || parent.matches("[data-comp*='InputMsg']"))) {
                            var txt = (parent.textContent || '').trim();
                            if (txt && window.__promoErrors.indexOf(txt) === -1) {
                                window.__promoErrors.push(txt);
                            }
                        }
                    }
                    if (m.type === 'attributes' && m.attributeName === 'role') {
                        var el = m.target;
                        if (el.getAttribute && el.getAttribute('role') === 'alert') {
                            var txt = (el.textContent || '').trim();
                            if (txt && window.__promoErrors.indexOf(txt) === -1) {
                                window.__promoErrors.push(txt);
                            }
                        }
                    }
                });
            });
            window.__promoObserver.observe(document.body, {
                childList: true, subtree: true,
                characterData: true, attributes: true, attributeFilter: ['role']
            });
        """)

        # Find and fill the promo input
        promo_input = driver.find_element(By.CSS_SELECTOR, PROMO_INPUT_SEL)
        ActionChains(driver).move_to_element(promo_input).click().perform()
        time.sleep(0.2)
        promo_input.send_keys(_SELECT_ALL_MOD + "a")
        promo_input.send_keys(Keys.DELETE)
        promo_input.send_keys(promo_code)
        time.sleep(0.3)

        # Click Apply
        try:
            apply_btn = driver.find_element(By.CSS_SELECTOR, PROMO_APPLY_BTN)
            ActionChains(driver).move_to_element(apply_btn).click().perform()
        except Exception:
            promo_input.send_keys(Keys.RETURN)

        logging.info(f"[PROMO] Re-apply verification: submitted '{promo_code}'")

        # Rapid poll: check every 100ms for 5s
        for _ in range(50):
            time.sleep(0.1)
            try:
                result = driver.execute_script("""
                    var r = {errors: window.__promoErrors || [], icon: !!window.__promoAlertIconSeen};
                    // Also check live DOM
                    var fo = document.querySelector("div[data-comp*='FeaturedOffers']");
                    var root = fo || document.body;
                    var alert = root.querySelector("p[role='alert']");
                    if (alert) {
                        var txt = (alert.textContent || '').trim();
                        if (txt && r.errors.indexOf(txt) === -1) r.errors.push(txt);
                    }
                    var im = root.querySelector("[data-comp*='InputMsg']");
                    if (im) {
                        var txt2 = (im.textContent || '').trim();
                        if (txt2 && r.errors.indexOf(txt2) === -1) r.errors.push(txt2);
                    }
                    // Check aria-invalid + aria-describedby error element
                    var inp = document.querySelector("input[data-at='bsk_promo_input']");
                    if (inp && inp.getAttribute('aria-invalid') === 'true') {
                        var errId = inp.getAttribute('aria-describedby') || '';
                        if (errId) {
                            var errEl = document.getElementById(errId);
                            if (errEl) {
                                var etxt = (errEl.textContent || '').trim();
                                if (etxt && r.errors.indexOf(etxt) === -1) r.errors.push(etxt);
                            }
                        }
                    }
                    var iconEl = root.querySelector("span[data-at='alert_icon']");
                    if (iconEl) r.icon = true;
                    return r;
                """) or {}

                errors = result.get("errors", [])
                if errors:
                    msg = errors[0].strip()
                    logging.info(f"[PROMO] Re-apply verification caught error: {msg}")
                    try:
                        driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                    except Exception:
                        pass
                    ss = _capture_promo_screenshot(driver, sku, promo_code) if sku else ""
                    return {"status": "Failed", "message": msg, "promo_label": "", "screenshot": ss}

                if result.get("icon"):
                    time.sleep(0.5)
                    try:
                        late = driver.execute_script("return window.__promoErrors || [];") or []
                    except Exception:
                        late = []
                    msg = late[0].strip() if late else "Promo rejected (error icon appeared)"
                    logging.info(f"[PROMO] Re-apply verification: icon error: {msg}")
                    try:
                        driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                    except Exception:
                        pass
                    ss = _capture_promo_screenshot(driver, sku, promo_code) if sku else ""
                    return {"status": "Failed", "message": msg, "promo_label": "", "screenshot": ss}
            except Exception:
                pass

        # Check for promo tag (success)
        try:
            labels = _get_applied_promo_labels(driver)
            if labels:
                label = next(iter(labels))
                logging.info(f"[PROMO] Re-apply verification: promo tag found: '{label}'")
                try:
                    driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
                except Exception:
                    pass
                ss = _capture_promo_screenshot(driver, sku, promo_code) if sku else ""
                return {"status": "Applied", "message": f"Promo applied: {label}", "promo_label": label, "screenshot": ss}
        except Exception:
            pass

        try:
            driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
        except Exception:
            pass
        return None

    except Exception as e:
        logging.warning(f"[PROMO] Re-apply verification failed: {e}")
        try:
            driver.execute_script("if(window.__promoObserver) window.__promoObserver.disconnect();")
        except Exception:
            pass
        return None


def _get_applied_promo_labels(driver: webdriver.Chrome) -> set:
    """
    Get all currently applied promo labels from FeaturedOffers.
    Uses stable structural pattern: button[type='button'] containing both
    a <span> (label text) and an <svg> (X close icon) — no CSS class dependency.

    Returns a set of label strings.
    """
    labels = set()
    exclude_texts = {
        "view featured offers", "add promo or reward code",
        "apply", "promo code", "sign in",
    }
    try:
        result = driver.execute_script("""
            const fo = document.querySelector("div[data-comp*='FeaturedOffers']");
            if (!fo) return [];
            const buttons = fo.querySelectorAll("button[type='button']");
            const labels = [];
            buttons.forEach(btn => {
                const svg = btn.querySelector('svg');
                const span = btn.querySelector('span');
                if (svg && span) {
                    const text = (span.textContent || '').trim();
                    if (text) labels.push(text);
                }
            });
            return labels;
        """)
        if result:
            for lbl in result:
                clean = (lbl or "").strip()
                if clean and clean.lower() not in exclude_texts:
                    labels.add(clean)
    except Exception:
        pass
    return labels


def _detect_applied_promo(driver: webdriver.Chrome) -> str:
    """
    Detect if a promo tag was applied in the FeaturedOffers section.
    Returns the promo label text or empty string.

    Uses stable structural pattern: button[type='button'] with <span> + <svg>
    inside FeaturedOffers — avoids fragile auto-generated CSS class selectors.
    """
    # Strategy 1 (Primary — JS, no CSS class dependency):
    # Applied promos render as: button[type='button'] > span(label) + svg(X icon)
    labels = _get_applied_promo_labels(driver)
    if labels:
        return next(iter(labels))

    # Strategy 2 (Fallback — Selenium element walk):
    # Find buttons with both <span> and <svg> children inside FeaturedOffers
    try:
        btns = driver.find_elements(
            By.CSS_SELECTOR,
            "div[data-comp*='FeaturedOffers'] button[type='button']"
        )
        exclude_texts = {
            "view featured offers", "add promo or reward code",
            "apply", "promo code",
        }
        for btn in btns:
            try:
                svgs = btn.find_elements(By.CSS_SELECTOR, "svg")
                spans = btn.find_elements(By.CSS_SELECTOR, "span")
                if svgs and spans:
                    label = (spans[0].text or "").strip()
                    if label and label.lower() not in exclude_texts:
                        return label
            except StaleElementReferenceException:
                continue
    except Exception:
        pass

    return ""


# ─── Screenshot Capture ─────────────────────────────────────────────────────

def _capture_promo_screenshot(driver: webdriver.Chrome, sku: str, promo_code: str) -> str:
    """
    Capture a full-page screenshot of the basket after promo application.
    Returns the file path of the saved screenshot, or empty string on failure.
    """
    try:
        os.makedirs(SCREENSHOT_DIR, exist_ok=True)
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        safe_promo = re.sub(r'[^a-zA-Z0-9_-]', '', promo_code)
        filename = f"SKU_{sku}_{safe_promo}_{timestamp}.png"
        filepath = os.path.join(SCREENSHOT_DIR, filename)
        driver.save_screenshot(filepath)
        return filepath
    except Exception as e:
        logging.warning(f"[PROMO] Failed to capture screenshot: {e}")
        return ""


# ─── Single Record Processing ───────────────────────────────────────────────

def process_promo_record(
    driver: webdriver.Chrome,
    row: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Process a single promo check record.

    Required row keys: SKU, Product ID, Locale, Promo Code, Index
    """
    sku = str(row.get("SKU", "")).strip()
    product_id = str(row.get("Product ID", "")).strip()
    if product_id.lower() in ("nan", "none", ""):
        product_id = ""
    locale = str(row.get("Locale", "us")).strip()
    promo_code = str(row.get("Promo Code", "")).strip()
    idx = row.get("Index", 0)

    result: Dict[str, Any] = {
        "Index": idx,
        "SKU": sku,
        "Product ID": product_id,
        "Locale": locale.upper(),
        "Promo Code": promo_code,
        "Product URL": "",
        "ATB Status": "",
        "Promo Status": "",
        "Promo Message": "",
        "Promo Label": "",
    }

    if not promo_code:
        result["Promo Status"] = "Skipped"
        result["Promo Message"] = "No promo code provided"
        return result

    # Resolve product ID if missing
    if not product_id:
        resolved_pid = resolve_product_id(sku)
        if not resolved_pid:
            result["ATB Status"] = "Failed"
            result["Promo Status"] = "Error"
            result["Promo Message"] = "Missing Product ID (SKU lookup failed via CMS)"
            return result
        product_id = resolved_pid
        result["Product ID"] = product_id

    # Build URL with product name slug from CMS metadata
    product_name = ""
    brand_name = ""
    cms_meta = _CMS_META_CACHE.get(sku)
    if isinstance(cms_meta, dict):
        product_name = cms_meta.get("productName", "") or ""
        brand_name = cms_meta.get("brandName", "") or ""
    product_url = _build_product_url_with_slug(sku, product_id, locale)
    result["Product URL"] = product_url
    logging.info(f"[PROMO] === SKU {sku} | Promo: {promo_code} | URL: {product_url} ===")

    # Step 1: Add to basket
    atb_result = _add_to_basket(driver, product_url)
    result["ATB Status"] = atb_result
    logging.info(f"[PROMO] SKU {sku} | ATB result: {atb_result}")

    if atb_result != "OK":
        result["Promo Status"] = "Error"
        result["Promo Message"] = f"Cannot test promo — ATB failed: {atb_result}"
        return result

    # Step 2: Apply promo code on basket page
    promo_result = _apply_promo_code(driver, locale, promo_code, sku=sku)
    result["Promo Status"] = promo_result["status"]
    result["Promo Message"] = promo_result["message"]
    result["Promo Label"] = promo_result.get("promo_label", "")
    result["Screenshot"] = promo_result.get("screenshot", "")
    logging.info(f"[PROMO] SKU {sku} | Promo '{promo_code}': {promo_result['status']} — {promo_result['message']}")
    if result["Screenshot"]:
        logging.info(f"[PROMO] Screenshot saved: {result['Screenshot']}")

    # Step 3: Clear basket for next test
    try:
        _clear_basket(driver, locale)
    except Exception as e:
        logging.warning(f"Failed to clear basket after promo test: {e}")

    return result


# ─── Main Automation Entry Point ─────────────────────────────────────────────

def run_promo_automation(
    df_input: pd.DataFrame,
    progress_cb: Optional[Callable] = None,
    stop_event: Optional[Any] = None,
    credentials: Optional[Dict[str, str]] = None,
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """
    Run promo code validation for all rows in the input DataFrame.

    Args:
        df_input:     DataFrame with [SKU, Product ID, Locale, Promo Code]
        progress_cb:  Callback(current, total, sku) for progress updates
        stop_event:   threading.Event to signal stop
        credentials:  Optional dict {"email": ..., "password": ...} for Sephora login

    Returns:
        (result_df, stats_dict)
    """
    global _SKU_PID_CACHE, _CMS_META_CACHE

    df = df_input.copy()
    df["Index"] = df.index

    # Normalize columns
    if "Product ID" not in df.columns:
        df["Product ID"] = ""
    if "Locale" not in df.columns:
        df["Locale"] = "us"
    if "Promo Code" not in df.columns:
        raise ValueError("Input file must contain column 'Promo Code'")
    if "SKU" not in df.columns:
        raise ValueError("Input file must contain column 'SKU'")

    df["Locale"] = df["Locale"].astype(str).str.strip().str.lower()

    # Load CMS cache and resolve product IDs
    load_cms_cache()
    all_skus = df["SKU"].astype(str).str.strip().tolist()
    cms_meta_new = fetch_cms_metadata_for_skus(all_skus)
    if cms_meta_new:
        _CMS_META_CACHE.update(cms_meta_new)
        save_cms_cache()

    # Rebuild PID cache
    _SKU_PID_CACHE.clear()
    for sid, meta in _CMS_META_CACHE.items():
        if isinstance(meta, dict):
            pid = meta.get("productId") or meta.get("product_id")
            if isinstance(pid, str) and pid.strip():
                _SKU_PID_CACHE[sid.strip()] = pid.strip()

    # Fill Product ID from CMS if missing
    # Reset index so positional iteration aligns with label-based access
    df = df.reset_index(drop=True)
    sku_series = df["SKU"].astype(str).str.strip()
    pid_mapping = {
        sid: meta.get("productId", "")
        for sid, meta in _CMS_META_CACHE.items()
        if isinstance(meta, dict)
    }
    cms_pids = sku_series.map(pid_mapping).fillna("")

    def _choose_pid(row_idx):
        orig = str(df.iloc[row_idx]["Product ID"]).strip()
        if orig and orig.lower() not in ("nan", "none", ""):
            return orig
        return str(cms_pids.iloc[row_idx]).strip() if row_idx < len(cms_pids) else ""

    df["Product ID"] = [_choose_pid(i) for i in range(len(df))]

    records = df.to_dict("records")
    total = len(records)
    start_time = time.time()

    stats = {
        "total": total,
        "applied": 0,
        "failed": 0,
        "error": 0,
        "skipped": 0,
        "unknown": 0,
        "duration_sec": 0.0,
        "skus_per_sec": 0.0,
    }

    results: List[Dict[str, Any]] = []
    driver = None

    try:
        driver = create_driver()
        if driver is None:
            raise RuntimeError("Failed to create Chrome driver")

        # ── Login if credentials provided ────────────────────────────────────
        _login_creds = credentials if (credentials and credentials.get("email") and credentials.get("password")) else None
        if _login_creds:
            first_locale = str(records[0].get("Locale", "us")).strip() if records else "us"
            login_success = _login_to_sephora(
                driver,
                _login_creds["email"],
                _login_creds["password"],
                first_locale,
            )
            if not login_success:
                logging.warning("[LOGIN] Login failed — continuing without authentication")

        for i, row in enumerate(records):
            # Check stop signal
            if stop_event and stop_event.is_set():
                for rem in records[i:]:
                    results.append({
                        "Index": rem.get("Index"),
                        "SKU": str(rem.get("SKU", "")),
                        "Product ID": str(rem.get("Product ID", "")),
                        "Locale": str(rem.get("Locale", "")).upper(),
                        "Promo Code": str(rem.get("Promo Code", "")),
                        "Product URL": "",
                        "ATB Status": "Stopped",
                        "Promo Status": "Stopped",
                        "Promo Message": "Processing stopped by user",
                        "Promo Label": "",
                    })
                    stats["skipped"] += 1
                break

            sku_label = str(row.get("SKU", "?")).strip()
            if progress_cb:
                progress_cb(i + 1, total, sku_label)

            # Proactive memory cleanup
            proactive_memory_cleanup(driver)

            # Re-login if session expired (every 10 SKUs or on detected logout)
            if _login_creds and i > 0 and i % 10 == 0:
                if not _is_logged_in(driver):
                    logging.info("[LOGIN] Session expired — re-authenticating")
                    locale_for_login = str(row.get("Locale", "us")).strip()
                    _login_to_sephora(driver, _login_creds["email"], _login_creds["password"], locale_for_login)

            res = process_promo_record(driver, row)
            results.append(res)

            # Update stats
            status = res.get("Promo Status", "").lower()
            if status == "applied":
                stats["applied"] += 1
            elif status == "failed":
                stats["failed"] += 1
            elif status == "error":
                stats["error"] += 1
            elif status == "skipped":
                stats["skipped"] += 1
            else:
                stats["unknown"] += 1

            # Cleanup between records — preserve cookies to maintain login session
            cleanup_driver_between_skus(driver, preserve_cookies=True)

    except Exception as e:
        logging.error(f"Promo automation error: {e}")
        # Mark remaining records
        processed_indices = {r["Index"] for r in results}
        for row in records:
            if row.get("Index") not in processed_indices:
                results.append({
                    "Index": row.get("Index"),
                    "SKU": str(row.get("SKU", "")),
                    "Product ID": str(row.get("Product ID", "")),
                    "Locale": str(row.get("Locale", "")).upper(),
                    "Promo Code": str(row.get("Promo Code", "")),
                    "Product URL": "",
                    "ATB Status": "Error",
                    "Promo Status": "Error",
                    "Promo Message": f"Worker error: {e}",
                    "Promo Label": "",
                })
                stats["error"] += 1
    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass

    # Build result DataFrame
    result_df = pd.DataFrame(results)
    if not result_df.empty and "Index" in result_df.columns:
        result_df = result_df.sort_values("Index").reset_index(drop=True)

    # Merge with original input for any extra columns
    output_cols = [
        "SKU", "Product ID", "Locale", "Promo Code", "Product URL",
        "ATB Status", "Promo Status", "Promo Message", "Promo Label",
    ]
    for col in output_cols:
        if col not in result_df.columns:
            result_df[col] = ""

    # Compute duration
    duration = round(time.time() - start_time, 2)
    stats["duration_sec"] = duration
    stats["skus_per_sec"] = round(total / duration, 2) if duration > 0 else 0.0

    return result_df[output_cols], stats
