"""
Unit tests for promo_engine.py — pure-logic functions only (no browser needed).

Run:  python -m pytest tests/ -v
"""

import pytest
from promo_engine import (
    _slugify,
    _build_product_url_with_slug,
    _get_basket_url,
    BASE_URL_US,
    BASE_URL_CA,
    BASKET_URL_US,
    BASKET_URL_CA,
)


# ═══════════════════════════════════════════════════════════════════════════════
# _slugify
# ═══════════════════════════════════════════════════════════════════════════════

class TestSlugify:
    def test_basic_slug(self):
        assert _slugify("Rare Beauty Blush") == "rare-beauty-blush"

    def test_special_characters_removed(self):
        assert _slugify("Sol de Janeiro™ Body Cream") == "sol-de-janeiro-body-cream"

    def test_multiple_spaces_collapsed(self):
        assert _slugify("Too   Faced    Lipstick") == "too-faced-lipstick"

    def test_leading_trailing_whitespace(self):
        assert _slugify("  Fenty Beauty  ") == "fenty-beauty"

    def test_hyphens_preserved(self):
        assert _slugify("Mini-Size Lipstick") == "mini-size-lipstick"

    def test_consecutive_hyphens_collapsed(self):
        assert _slugify("Lip --- Gloss") == "lip-gloss"

    def test_empty_string(self):
        assert _slugify("") == ""

    def test_numbers_preserved(self):
        assert _slugify("Vitamin C 15% Serum") == "vitamin-c-15-serum"

    def test_all_special_chars(self):
        assert _slugify("!!!@#$%") == ""

    def test_unicode_accents_removed(self):
        assert _slugify("Lancôme Rénergie") == "lancme-rnergie"


# ═══════════════════════════════════════════════════════════════════════════════
# _build_product_url_with_slug
# ═══════════════════════════════════════════════════════════════════════════════

class TestBuildProductUrlWithSlug:
    def test_us_url(self):
        url = _build_product_url_with_slug("2584571", "P12345", "us")
        assert url == f"{BASE_URL_US}/product/P12345?skuId=2584571&country_switch=us&lang=en"

    def test_ca_url(self):
        url = _build_product_url_with_slug("2584571", "P12345", "ca")
        assert url == f"{BASE_URL_CA}/product/P12345?skuId=2584571&country_switch=ca&lang=en"

    def test_strips_leading_P(self):
        url1 = _build_product_url_with_slug("111", "P99999", "us")
        url2 = _build_product_url_with_slug("111", "99999", "us")
        assert url1 == url2
        assert "/product/P99999?" in url1

    def test_locale_normalization(self):
        url = _build_product_url_with_slug("111", "P100", "Canada")
        assert "country_switch=ca" in url

    def test_whitespace_stripped(self):
        url = _build_product_url_with_slug("111", "  P100  ", "us")
        assert "/product/P100?" in url


# ═══════════════════════════════════════════════════════════════════════════════
# _get_basket_url
# ═══════════════════════════════════════════════════════════════════════════════

class TestGetBasketUrl:
    def test_us_basket(self):
        assert _get_basket_url("us") == BASKET_URL_US

    def test_ca_basket(self):
        assert _get_basket_url("ca") == BASKET_URL_CA

    def test_locale_normalization(self):
        assert _get_basket_url("US") == BASKET_URL_US
        assert _get_basket_url("Canada") == BASKET_URL_CA

    def test_default_locale(self):
        assert _get_basket_url("") == BASKET_URL_US
