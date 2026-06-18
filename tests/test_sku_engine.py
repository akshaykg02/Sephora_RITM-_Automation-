"""
Unit tests for sku_engine.py — pure-logic functions only (no browser needed).

Run:  python -m pytest tests/ -v
"""

import pytest
from sku_engine import (
    normalize_locale,
    get_product_page_url,
    clean_price,
    _to_float,
    compare_prices,
    is_error_result,
    BASE_URL_US,
    BASE_URL_CA,
)


# ═══════════════════════════════════════════════════════════════════════════════
# normalize_locale
# ═══════════════════════════════════════════════════════════════════════════════

class TestNormalizeLocale:
    # ── US variants ──────────────────────────────────────────────────────────
    @pytest.mark.parametrize("inp", ["us", "US", "Us", "usa", "USA", "united states"])
    def test_us_variants(self, inp):
        assert normalize_locale(inp) == "us"

    # ── CA variants ──────────────────────────────────────────────────────────
    @pytest.mark.parametrize("inp", ["ca", "CA", "Ca", "canada", "Canadian"])
    def test_ca_variants(self, inp):
        assert normalize_locale(inp) == "ca"

    # ── Empty / None → default US ────────────────────────────────────────────
    @pytest.mark.parametrize("inp", [None, "", "  "])
    def test_empty_defaults_to_us(self, inp):
        assert normalize_locale(inp) == "us"

    # ── Unknown locale → default US ──────────────────────────────────────────
    def test_unknown_defaults_to_us(self):
        assert normalize_locale("mx") == "us"
        assert normalize_locale("UK") == "us"

    # ── Whitespace padding ───────────────────────────────────────────────────
    def test_whitespace_stripped(self):
        assert normalize_locale("  us  ") == "us"
        assert normalize_locale("  CA  ") == "ca"


# ═══════════════════════════════════════════════════════════════════════════════
# get_product_page_url
# ═══════════════════════════════════════════════════════════════════════════════

class TestGetProductPageUrl:
    def test_us_url_format(self):
        url = get_product_page_url("1234567", "P12345", "us")
        assert url == f"{BASE_URL_US}/product/P12345?skuId=1234567&country_switch=us&lang=en"

    def test_ca_url_format(self):
        url = get_product_page_url("1234567", "P12345", "CA")
        assert url == f"{BASE_URL_CA}/product/P12345?skuId=1234567&country_switch=ca&lang=en"

    def test_product_id_strips_leading_P(self):
        """PID 'P12345' and '12345' should both produce P12345 in the URL."""
        url_with_p = get_product_page_url("111", "P99999", "us")
        url_without = get_product_page_url("111", "99999", "us")
        assert url_with_p == url_without
        assert "/product/P99999?" in url_with_p

    def test_whitespace_in_product_id(self):
        url = get_product_page_url("111", "  P12345  ", "us")
        assert "/product/P12345?" in url

    def test_locale_normalization_in_url(self):
        """URL builder uses normalize_locale internally."""
        url = get_product_page_url("111", "P100", "canada")
        assert "country_switch=ca" in url
        assert BASE_URL_CA in url


# ═══════════════════════════════════════════════════════════════════════════════
# clean_price
# ═══════════════════════════════════════════════════════════════════════════════

class TestCleanPrice:
    # ── Standard US prices ───────────────────────────────────────────────────
    @pytest.mark.parametrize("inp,expected", [
        ("$17.50", "17.50"),
        ("$6.00", "6.00"),
        ("$0.99", "0.99"),
        ("$1,234.99", "1234.99"),
        ("$12,345.00", "12345.00"),
    ])
    def test_us_format(self, inp, expected):
        assert clean_price(inp) == expected

    # ── EU format prices ─────────────────────────────────────────────────────
    @pytest.mark.parametrize("inp,expected", [
        ("€17,50", "17.50"),       # EU decimal comma
        ("€1.234,99", "1234.99"),  # EU thousands period + decimal comma
    ])
    def test_eu_format(self, inp, expected):
        assert clean_price(inp) == expected

    # ── Edge cases: None, empty, whitespace ──────────────────────────────────
    @pytest.mark.parametrize("inp", [None, "", "   ", "N/A"])
    def test_empty_or_none(self, inp):
        assert clean_price(inp) == ""

    # ── Currency symbols stripped ─────────────────────────────────────────────
    @pytest.mark.parametrize("inp,expected", [
        ("£25.00", "25.00"),
        ("¥1000", "1000"),
        ("C$42.50", "42.50"),
    ])
    def test_currency_symbols_stripped(self, inp, expected):
        assert clean_price(inp) == expected

    # ── Negative prices ──────────────────────────────────────────────────────
    def test_negative_price(self):
        assert clean_price("-$5.00") == "-5.00"

    # ── Integer prices (no decimals) ─────────────────────────────────────────
    def test_integer_price(self):
        assert clean_price("$100") == "100"

    # ── Thousands-only comma (3+ digits after comma = thousands separator) ──
    def test_thousands_comma_only(self):
        assert clean_price("$1,234") == "1234"

    # ── Garbage input ────────────────────────────────────────────────────────
    def test_non_numeric_garbage(self):
        assert clean_price("abc") == ""
        assert clean_price("$$$") == ""

    # ── Already clean numbers ────────────────────────────────────────────────
    def test_plain_number_string(self):
        assert clean_price("17.50") == "17.50"
        assert clean_price("0") == "0"


# ═══════════════════════════════════════════════════════════════════════════════
# _to_float
# ═══════════════════════════════════════════════════════════════════════════════

class TestToFloat:
    def test_valid_prices(self):
        assert _to_float("17.50") == 17.50
        assert _to_float("0") == 0.0
        assert _to_float("1234.99") == 1234.99

    def test_empty_returns_none(self):
        assert _to_float("") is None
        assert _to_float(None) is None

    def test_rounding(self):
        # Python's round() uses banker's rounding: 17.505 → 17.5 (not 17.51)
        assert _to_float("17.505") == 17.5
        assert _to_float("17.506") == 17.51

    def test_garbage_returns_none(self):
        assert _to_float("abc") is None


# ═══════════════════════════════════════════════════════════════════════════════
# compare_prices
# ═══════════════════════════════════════════════════════════════════════════════

class TestComparePrices:
    # ── Exact match ──────────────────────────────────────────────────────────
    def test_exact_match(self):
        assert compare_prices("$17.50", "$6.00", "$17.50", "$6.00") == "Match"

    def test_exact_match_no_symbols(self):
        assert compare_prices("17.50", "6.00", "17.50", "6.00") == "Match"

    # ── Not match ────────────────────────────────────────────────────────────
    def test_price_mismatch(self):
        assert compare_prices("$17.50", "$6.00", "$20.00", "$6.00") == "Not Match"

    def test_sale_mismatch(self):
        assert compare_prices("$17.50", "$6.00", "$17.50", "$8.00") == "Not Match"

    def test_both_mismatch(self):
        assert compare_prices("$17.50", "$6.00", "$20.00", "$8.00") == "Not Match"

    # ── No price found ───────────────────────────────────────────────────────
    def test_no_price_found(self):
        assert compare_prices(None, None, "$17.50", "$6.00") == "No Price Found"
        assert compare_prices("", "", "$17.50", "$6.00") == "No Price Found"

    # ── Tolerance: within 1 cent (0.01) ───────────────────────────────────
    def test_within_tolerance_match(self):
        # 0.005 diff is within 0.01 tolerance
        assert compare_prices("$17.50", "$6.00", "$17.505", "$6.005") == "Match"

    def test_beyond_tolerance_no_match(self):
        # 0.02 diff exceeds 0.01 tolerance
        assert compare_prices("$17.50", "$6.00", "$17.52", "$6.00") == "Not Match"

    def test_just_outside_tolerance(self):
        # 0.011 just outside 0.01 → Not Match
        assert compare_prices("$17.50", "$6.00", "$17.511", "$6.00") == "Not Match"

    # ── No expected sale price → only compare original ───────────────────────
    def test_no_expected_sale(self):
        assert compare_prices("$17.50", "$17.50", "$17.50", "") == "Match"
        assert compare_prices("$17.50", "$17.50", "$20.00", "") == "Not Match"

    # ── Same price (no sale, regular item) ───────────────────────────────────
    def test_same_original_and_sale(self):
        assert compare_prices("$42.00", "$42.00", "$42.00", "$42.00") == "Match"

    # ── Cross-format: fetched with $, expected without ───────────────────────
    def test_mixed_format(self):
        assert compare_prices("$17.50", "$6.00", "17.50", "6.00") == "Match"

    # ── EU commas vs US dots ─────────────────────────────────────────────────
    def test_eu_vs_us_format(self):
        assert compare_prices("€17,50", "€6,00", "$17.50", "$6.00") == "Match"


# ═══════════════════════════════════════════════════════════════════════════════
# is_error_result
# ═══════════════════════════════════════════════════════════════════════════════

class TestIsErrorResult:
    # ── Should retry ─────────────────────────────────────────────────────────
    @pytest.mark.parametrize("price_status,atb_status", [
        ("Error: Timed out receiving message from renderer",
         "Error: Timed out receiving message from renderer"),
        ("Match", "Add to Basket failed: Button not found"),
        ("Match", "Add to Basket failed: Button not clickable"),
        ("Match", "Error: Worker Chrome session died — will retry"),
        ("Error: something broke", "OK"),
        ("Worker Error: crash", "OK"),
    ])
    def test_retryable_errors(self, price_status, atb_status):
        result = {
            "Price Match Status": price_status,
            "Add to Basket Status": atb_status,
        }
        assert is_error_result(result) is True

    # ── Should NOT retry ─────────────────────────────────────────────────────
    @pytest.mark.parametrize("price_status,atb_status", [
        ("Match", "Add to Basket success: Cart Count Increased"),
        ("Not Match", "Add to Basket success: Confirmation Modal Found"),
        ("Match", "Out of Stock"),
        ("Match", "Out of Stock (Coming Soon)"),
        ("Match", "Rouge Exclusive"),
        ("Match", "App Exclusive – Not purchasable on web"),
        ("No Price Found", "Add to Basket success: Network Call"),
        ("Match", "ATB Skipped (Price-only mode)"),
        ("Missing Product ID (SKU lookup failed via CMS)",
         "Missing Product ID (SKU lookup failed via CMS)"),
    ])
    def test_non_retryable_results(self, price_status, atb_status):
        result = {
            "Price Match Status": price_status,
            "Add to Basket Status": atb_status,
        }
        assert is_error_result(result) is False

    # ── Empty / missing fields ───────────────────────────────────────────────
    def test_empty_result(self):
        assert is_error_result({}) is False

    def test_missing_keys(self):
        assert is_error_result({"Price Match Status": "Match"}) is False
