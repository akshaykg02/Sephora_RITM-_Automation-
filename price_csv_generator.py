"""
price_csv_generator.py
======================
Generates Swagger-compatible bulk price update CSV files for:

  • Markdown  — markdown_flag=Y
                retail_price = Expected Sale Price
                original_retail_price = Expected List Price
                Used when today's SKU prices have NOT dropped to the sale price yet.

  • Markup    — markdown_flag=N
                retail_price = original_retail_price = Expected List Price
                Used when a deal has ENDED and the site still shows the old sale price.

CSV schema (Sephora bulk price update format):
  sku, territory, effective_start_date, retail_price, original_retail_price,
  price_execution_method, permanent_markdown, brand_funded, brand_funded_pct,
  final_sale_flag, markdown_flag

Upload endpoints:
  East: https://product-data-ingestion-prod.prod.internal.sephora.com/
        product-data-ingestion/v1/prices/bulkUpdate
  West: https://product-data-ingestion-prod-wus1.prod.internal.sephora.com/
        product-data-ingestion/v1/prices/bulkUpdate

Credentials: Set via environment variables SWAGGER_USERNAME and SWAGGER_PASSWORD
"""

import io
from datetime import date
from typing import Optional, Dict, List

import pandas as pd

# ── CSV column order (matches Swagger schema exactly) ──────────────────────────
_CSV_COLS = [
    "sku",
    "territory",
    "effective_start_date",
    "retail_price",
    "original_retail_price",
    "price_execution_method",
    "permanent_markdown",
    "brand_funded",
    "brand_funded_pct",
    "final_sale_flag",
    "markdown_flag",
]


# ── Helpers ────────────────────────────────────────────────────────────────────

def _parse_price(val) -> Optional[float]:
    """Strip $, commas → float rounded to 2dp. Returns None if unparseable."""
    v = str(val or "").strip().lstrip("$").replace(",", "").strip()
    if not v or v in ("nan", "None", "N/A", "—", ""):
        return None
    try:
        return round(float(v), 2)
    except ValueError:
        return None


def _sku_str(val) -> str:
    """Normalise SKU value to a clean string."""
    v = str(val or "").strip().split(".")[0]  # drop ".0" from numeric reads
    return v if v not in ("", "nan", "None") else ""


def _df_to_csv_bytes(rows: list) -> bytes:
    """Convert a list of dicts to a UTF-8 CSV bytes object."""
    out = pd.DataFrame(rows, columns=_CSV_COLS) if rows else pd.DataFrame(columns=_CSV_COLS)
    buf = io.BytesIO()
    out.to_csv(buf, index=False)
    return buf.getvalue()


# ── Public: Markdown CSV ───────────────────────────────────────────────────────

def generate_markdown_csv(
    df: pd.DataFrame,
    effective_date: date,
    territory: str = "US",
    price_mismatch_only: bool = True,
    promo_end: Optional[date] = None,
) -> bytes:
    """
    Generate a markdown price update CSV.

    Parameters
    ----------
    df                 : Automation results DataFrame.  Must contain columns:
                         SKU, Expected List Price, Expected Sale Price.
                         Optionally: Price Match Status (for filtering).
    effective_date     : Date to stamp in effective_start_date (YYYY-MM-DD).
    territory          : "US" or "CA".
    price_mismatch_only: If True (default), only include rows where
                         Price Match Status == "Not Match".
                         If False, include ALL rows that have valid prices.
    promo_end          : Campaign promo end date (used by deal_has_ended).
    Returns
    -------
    bytes  — UTF-8 CSV content ready for download / Swagger upload.
    
    NOTE: SKUs with missing prices are excluded (cannot update without valid price).
    """
    rows = []

    for _, row in df.iterrows():
        # ── FIRST: Check for valid prices (skip if missing) ────────────────
        sale_price = _parse_price(row.get("Expected Sale Price"))
        list_price = _parse_price(row.get("Expected List Price"))
        if sale_price is None or list_price is None:
            continue  # Skip SKUs without valid prices
        
        sku = _sku_str(row.get("SKU", ""))
        if not sku:
            continue

        # ── Optional filter: only mismatched rows ──────────────────────────
        if price_mismatch_only:
            status = str(row.get("Price Match Status", "") or "").strip()
            if status != "Not Match":
                continue

        rows.append({
            "sku":                    sku,
            "territory":              territory.upper(),
            "effective_start_date":   effective_date.strftime("%Y-%m-%d"),
            "retail_price":           sale_price,           # discounted price
            "original_retail_price":  list_price,           # full / original price
            "price_execution_method": "",
            "permanent_markdown":     "N",
            "brand_funded":           "N",
            "brand_funded_pct":       0,
            "final_sale_flag":        "N",
            "markdown_flag":          "Y",                  # ← markdown
        })

    return _df_to_csv_bytes(rows)


# ── Public: Markup CSV ─────────────────────────────────────────────────────────

def generate_markup_csv(
    df: pd.DataFrame,
    effective_date: date,
    territory: str = "US",
    still_discounted_only: bool = True,
    promo_end: Optional[date] = None,
) -> bytes:
    """
    Generate a markup (price restore) CSV to bring SKUs back to list price.

    Parameters
    ----------
    df                    : Automation results DataFrame.  Must contain columns:
                            SKU, Expected List Price.
                            Optionally: Fetched Sale Price (used to detect
                            if the site still shows the sale price).
    effective_date        : Date for effective_start_date.
    territory             : "US" or "CA".
    still_discounted_only : If True (default), only include SKUs where the
                            current Fetched Sale Price ≠ Expected List Price
                            (i.e. still showing the old sale price).
                            If False, include ALL rows with a valid list price.
    promo_end             : Campaign promo end date (used by deal_has_ended).

    Returns
    -------
    bytes  — UTF-8 CSV content.
    
    NOTE: SKUs with missing prices are excluded (cannot update without valid price).
    """
    rows = []

    for _, row in df.iterrows():
        # ── FIRST: Check for valid list price (skip if missing) ────────────
        list_price = _parse_price(row.get("Expected List Price"))
        if list_price is None:
            continue  # Skip SKUs without valid prices
        
        sku = _sku_str(row.get("SKU", ""))
        if not sku:
            continue

        # ── Optional: skip SKUs already back at list price ─────────────────
        if still_discounted_only:
            fetched = _parse_price(
                row.get("Fetched Sale Price") or row.get("Fetched List Price")
            )
            if fetched is not None and fetched == list_price:
                continue  # already restored — nothing to do

        rows.append({
            "sku":                    sku,
            "territory":              territory.upper(),
            "effective_start_date":   effective_date.strftime("%Y-%m-%d"),
            "retail_price":           list_price,           # restore to full price
            "original_retail_price":  list_price,           # same — no markdown
            "price_execution_method": "",
            "permanent_markdown":     "N",
            "brand_funded":           "N",
            "brand_funded_pct":       0,
            "final_sale_flag":        "N",
            "markdown_flag":          "N",                  # ← markup (no markdown)
        })

    return _df_to_csv_bytes(rows)


# ── Public: deal expiry helpers ──────────────────────────────────────────────

def deal_has_ended(
    deal_type: str,
    check_date: date,
    end_date_str: str = "",
    promo_end: Optional[date] = None,
) -> bool:
    """
    Return True if the deal period for this deal type has ended by check_date.

    Parameters
    ----------
    deal_type    : "daily" | "weekly" | "evergreen" | "sc"
    check_date   : usually today's date
    end_date_str : the "End Date" value from the results DataFrame row
                   (used for daily/weekly deals).
    promo_end    : Campaign promo end date (for evergreen/sc deals).
                   If None, deal is assumed not ended.
    
    Returns
    -------
    bool — True if deal period has ended
    """
    if deal_type.lower() in ("daily", "weekly"):
        # Parse the end date from the row
        end = _parse_end_date(end_date_str)
        return end is not None and check_date > end
    
    elif deal_type.lower() in ("evergreen", "sc"):
        # Evergreen/SC deals end when the promo ends
        if promo_end is None:
            return False  # cannot determine without promo end date
        return check_date > promo_end
    
    return False


def _parse_end_date(s: str) -> Optional[date]:
    """Parse various date string formats into a date object."""
    if not s or str(s).strip() in ("", "nan", "None"):
        return None
    s = str(s).strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%d/%m/%Y",
                "%Y-%m-%d %H:%M:%S", "%m-%d-%Y"):
        try:
            import datetime
            return datetime.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def should_generate_markup(
    results_by_type: dict,
    check_date: date,
    promo_end: Optional[date] = None,
) -> dict:
    """
    Analyze campaign results and return which deal types need markup.
    
    Inspects when deals have ended and still have discounted SKUs that need
    to be returned to list price. Excludes SKUs with missing prices.

    Parameters
    ----------
    results_by_type : {"daily": df, "weekly": df, "evergreen": df, ...}
                      Results DataFrames by deal type
    check_date      : usually today's date - used to check if deals have ended
    promo_end       : Campaign promo end date (for evergreen/sc deals).
    Returns
    -------
    {
      "daily":     {"needed": bool, "count": int},
      "weekly":    {"needed": bool, "count": int},
      "evergreen": {"needed": bool, "count": int},
    }
    
    Logic:
    - Counts SKUs per deal type that:
      1. Deal has ended (check_date > end_date or promo_end)
      2. Have a valid Expected List Price
      3. Site still shows Fetched Sale Price ≠ Expected List Price
    """
    summary = {}
    for deal_type, df in results_by_type.items():
        if df is None or df.empty:
            summary[deal_type] = {"needed": False, "count": 0}
            continue

        # Get sample end date from first row (for daily/weekly)
        end_date_str = ""
        if "End Date" in df.columns:
            non_null = df["End Date"].dropna()
            if not non_null.empty:
                end_date_str = str(non_null.iloc[0])

        # Check if this deal type has ended
        ended = deal_has_ended(deal_type, check_date, end_date_str, promo_end)

        if not ended:
            summary[deal_type] = {"needed": False, "count": 0}
            continue

        # Count SKUs still showing sale price (need markup)
        count = 0
        if "Expected List Price" in df.columns:
            for _, row in df.iterrows():
                # Must have valid list price to process
                list_p = _parse_price(row.get("Expected List Price"))
                if list_p is None:
                    continue  # Skip SKUs without valid prices
                
                # Check if site still shows sale price
                fetched = _parse_price(
                    row.get("Fetched Sale Price") or row.get("Fetched List Price")
                )
                if fetched is not None and fetched != list_p:
                    count += 1

        summary[deal_type] = {"needed": count > 0, "count": count}

    return summary
