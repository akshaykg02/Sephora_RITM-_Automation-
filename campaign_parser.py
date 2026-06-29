"""
campaign_parser.py
==================
Generic campaign assortment parser — works for ANY promotion Excel file.

Auto-detects:
  ✅ Sheet names        (assortment sheet + evergreen/always-on sheet)
  ✅ Header row         (scans first 20 rows for recognisable column names)
  ✅ Column positions   (maps by header text, not fixed indices)
  ✅ Promo date range   (scans all DAY / WEEK section headers in the file)
  ✅ Campaign year      (reads 4-digit year from file content or filename)
  ✅ Campaign name      (from filename or sheet title)
  ✅ Deal types present (daily / weekly / evergreen — any combination)

Returned deal type keys:
  "daily"     — one-day deal sections  (DAY 1 … DAY N)
  "weekly"    — multi-day deal sections (WEEKLY DEALS: WEEK 1 …)
  "evergreen" — always-on sections     (SC EVERGREEN, ALWAYS ON, etc.)

Drop-in replacement for oh_snap_parser.py.
build_automation_df() has an identical signature.
"""

import re
import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Optional, Tuple
import pandas as pd


# ─────────────────────────────────────────────────────────────────────────────
# CampaignInfo — returned by detect_campaign_info()
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class CampaignInfo:
    name:              str
    promo_start:       date
    promo_end:         date
    deal_types:        List[str]          # e.g. ["daily","weekly","evergreen"]
    sheet_assortment:  str                # primary sheet name
    sheet_evergreen:   Optional[str]      # evergreen sheet name or None
    all_dates:         List[date] = field(default_factory=list)  # every detected live date


# ─────────────────────────────────────────────────────────────────────────────
# Internal: sheet detection
# ─────────────────────────────────────────────────────────────────────────────

_ASSORTMENT_KEYWORDS  = ["assortment", "deals", "main", "final", "sku", "items"]
_EVERGREEN_KEYWORDS   = ["evergreen", "sc evergreen", "sc collection", "sc-", "always on",
                          "core", "permanent"]


def _detect_sheets(xl: pd.ExcelFile) -> Tuple[str, Optional[str]]:
    """
    Identify (assortment_sheet, evergreen_sheet_or_None) by sheet name keywords.
    Falls back to first and second sheets if nothing matches.
    """
    sheets: List[str] = [str(s) for s in xl.sheet_names]
    assortment: Optional[str] = None
    evergreen:  Optional[str] = None

    for name in sheets:
        nl = name.lower().strip()
        if assortment is None and any(kw in nl for kw in _ASSORTMENT_KEYWORDS):
            assortment = name
        elif evergreen is None and any(kw in nl for kw in _EVERGREEN_KEYWORDS):
            evergreen = name

    # Fallbacks
    if assortment is None:
        assortment = sheets[0]
    if evergreen is None and len(sheets) > 1:
        # Use second sheet only if it looks like evergreen content
        nl2 = sheets[1].lower()
        if any(kw in nl2 for kw in _EVERGREEN_KEYWORDS):
            evergreen = sheets[1]

    assert assortment is not None
    return assortment, evergreen


# ─────────────────────────────────────────────────────────────────────────────
# Internal: year detection
# ─────────────────────────────────────────────────────────────────────────────

def _detect_year(df: pd.DataFrame, filename: str = "") -> int:
    """
    Scan the first 20 rows and the filename for a 4-digit year (20xx).
    Falls back to the current year.
    """
    # Check filename first
    m = re.search(r'\b(20\d{2})\b', filename)
    if m:
        return int(m.group(1))

    for _, row in df.iloc[:20].iterrows():
        for val in row:
            if pd.isna(val):
                continue
            m = re.search(r'\b(20\d{2})\b', str(val))
            if m:
                return int(m.group(1))

    return date.today().year


# ─────────────────────────────────────────────────────────────────────────────
# Internal: header row + column-map detection
# ─────────────────────────────────────────────────────────────────────────────

# Keywords that identify each logical column (case-insensitive substring match)
_COL_KEYWORDS: Dict[str, List[str]] = {
    "sku":         ["sku #", "sku#", "sku"],
    "product_id":  ["product id", "product_id", "pid"],
    "brand":       ["brand name", "brand"],
    "description": ["product description", "description", "product name", "shade"],
    "list_price":  ["us original retail", "original retail", "list price",
                    "original price", "regular price", "msrp"],
    "sale_price":  ["us sale retail", "sale retail", "sale price",
                    "promo price", "markdown price"],
    "md_release":  ["markdown release", "md release", "release date", "live date"],
    "end_date":    ["end date", "end_date", "expiry date", "expires"],
}

# Minimum number of recognised column keywords required to accept a row as a header
_HEADER_MIN_MATCHES = 2


def _find_header_row(df: pd.DataFrame) -> int:
    """
    Return the 0-based row index of the header row, or -1 if not found.
    
    Extended search from first 20 rows to first 50 rows to gracefully handle
    complex Excel files with deep title pages, metadata sections, or formatting rows.
    This prevents false negatives on assortment files with custom headers.
    """
    all_kw = [kw for kws in _COL_KEYWORDS.values() for kw in kws]
    search_limit = min(50, len(df))  # Gracefully search up to 50 rows
    for idx in range(search_limit):
        row_text = " ".join(
            str(v).lower().strip()
            for v in df.iloc[idx].tolist()
            if not pd.isna(v)
        )
        matches = sum(1 for kw in all_kw if kw in row_text)
        if matches >= _HEADER_MIN_MATCHES:
            logging.debug(f"Header row detected at row {idx} ({matches} keyword matches)")
            return idx
    logging.warning(f"Header row not found in first {search_limit} rows — check file format")
    return -1


def _build_col_map(df: pd.DataFrame, header_row: int) -> Dict[str, int]:
    """
    Parse the header row and return a {field_name: col_index} mapping.
    Only includes fields that were actually found.
    """
    if header_row < 0:
        return {}

    headers = [
        str(v).lower().strip() if not pd.isna(v) else ""
        for v in df.iloc[header_row].tolist()
    ]

    col_map: Dict[str, int] = {}
    for field_name, kws in _COL_KEYWORDS.items():
        for idx, h in enumerate(headers):
            if any(kw in h for kw in kws):
                col_map[field_name] = idx
                break

    return col_map


# ─────────────────────────────────────────────────────────────────────────────
# Internal: date + promo range detection
# ─────────────────────────────────────────────────────────────────────────────

def _parse_single_date(month: int, day: int, year: int) -> Optional[date]:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _extract_day_date(label: str, year: int) -> Optional[date]:
    """'DAY 1 (3/06)' → date(year, 3, 6)"""
    m = re.search(r"\((\d{1,2})/(\d{1,2})\)", label)
    if m:
        return _parse_single_date(int(m.group(1)), int(m.group(2)), year)
    return None


def _extract_week_range(label: str, year: int) -> Tuple[Optional[date], Optional[date]]:
    """'WEEKLY DEALS: WEEK 1 ( 3/06 - 3/12)' → (date(year,3,6), date(year,3,12))"""
    m = re.search(r"(\d{1,2})/(\d{1,2})\s*[-–]\s*(\d{1,2})/(\d{1,2})", label)
    if m:
        d1 = _parse_single_date(int(m.group(1)), int(m.group(2)), year)
        d2 = _parse_single_date(int(m.group(3)), int(m.group(4)), year)
        # Handle year rollover within a single range (e.g., 12/28 - 1/3)
        if d1 and d2 and d2 < d1:
            d2 = _parse_single_date(int(m.group(3)), int(m.group(4)), year + 1)
        return d1, d2
    return None, None


def _fix_year_rollover(dates: List[date]) -> None:
    """In-place fix for campaigns spanning Dec→Jan: bump year on month decrease."""
    if not dates:
        return
    base_year = dates[0].year
    bumped = False
    for i in range(1, len(dates)):
        if not bumped and dates[i-1].month >= 10 and dates[i].month <= 3:
            bumped = True
        if bumped and dates[i].year == base_year:
            dates[i] = dates[i].replace(year=base_year + 1)


def _scan_dates_in_df(df: pd.DataFrame, year: int) -> List[date]:
    """Walk column 0 collecting all dates from DAY and WEEK section headers."""
    found: List[date] = []
    for _, row in df.iterrows():
        cell = str(row.iloc[0]).strip() if not pd.isna(row.iloc[0]) else ""
        upper = cell.upper()

        if re.match(r"DAY\s+\d+", upper) or upper.startswith("DAY "):
            d = _extract_day_date(cell, year)
            if d:
                found.append(d)
        elif "WEEK" in upper:
            start, end = _extract_week_range(cell, year)
            if start:
                found.append(start)
            if end:
                found.append(end)

    _fix_year_rollover(found)
    return found


# ─────────────────────────────────────────────────────────────────────────────
# Internal: deal-type normaliser
# ─────────────────────────────────────────────────────────────────────────────

def _normalise_deal_type(section_upper: str) -> Optional[str]:
    """
    Map section header text to a normalised deal-type key.
    Returns None for divider rows that should reset context.
    """
    if re.match(r"DAY\s*\d+", section_upper) or "FLASH" in section_upper:
        return "daily"
    if "WEEKLY" in section_upper or re.match(r"WEEK\s+\d+", section_upper):
        return "weekly"
    if any(k in section_upper for k in
           ("EVERGREEN", "SC EVERGREEN", "SC COLLECTION", "ALWAYS ON", "PERMANENT")):
        return "evergreen"
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Internal: row helpers
# ─────────────────────────────────────────────────────────────────────────────

def _is_data_row(row: pd.Series, sku_col: int) -> bool:
    val = row.iloc[sku_col]
    if pd.isna(val):
        return False
    try:
        int(str(val).strip().split(".")[0])
        return True
    except ValueError:
        return False


def _build_record(row: pd.Series, col_map: Dict[str, int], deal_type: str) -> Dict:
    def safe(key: str) -> str:
        idx = col_map.get(key)
        if idx is None:
            return ""
        val = row.iloc[idx]
        if pd.isna(val):
            return ""
        return str(val).strip().split(".")[0] if key == "sku" else str(val).strip()

    brand       = safe("brand")
    description = safe("description")
    return {
        "SKU":                  safe("sku"),
        "Product ID":           safe("product_id"),
        "Brand":                brand,
        "SKU Name":             f"{brand} {description}".strip() if brand else description,
        "Locale":               "us",
        "Expected List Price":  safe("list_price"),
        "Expected Sale Price":  safe("sale_price"),
        "MD Release":           safe("md_release"),
        "End Date":             safe("end_date"),
        "Deal Type":            deal_type,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Internal: assortment sheet parser
# ─────────────────────────────────────────────────────────────────────────────

def _parse_assortment_sheet(
    df_raw: pd.DataFrame,
    selected_date: date,
    year: int,
) -> Dict[str, List[Dict]]:
    """
    Walk the assortment sheet, detect header row and column positions,
    then classify each data row into daily / weekly.
    Returns {"daily": [...], "weekly": [...]}
    """
    header_row = _find_header_row(df_raw)
    col_map    = _build_col_map(df_raw, header_row)

    if "sku" not in col_map:
        # Hard fallback: use the original Oh Snap column indices so the tool
        # never silently returns nothing on the original file format.
        col_map = {
            "sku": 3, "product_id": 6, "brand": 7, "description": 8,
            "list_price": 12, "sale_price": 13, "md_release": 24, "end_date": 25,
        }

    buckets: Dict[str, List[Dict]] = {"daily": [], "weekly": []}
    current_type:     Optional[str] = None
    in_relevant:      bool           = False
    _eff_year:        int            = year   # bumped on Dec→Jan rollover
    _prev_section_month: int         = 0

    # Divider labels that reset context (section separators, not data)
    _DIVIDERS = {"ONE-DAY DEALS", "WEEKLY DEALS", "SC EVERGREEN",
                 "SC COLLECTION", "ALWAYS ON"}

    for _, row in df_raw.iterrows():
        cell0 = str(row.iloc[0]).strip() if not pd.isna(row.iloc[0]) else ""
        upper = cell0.upper()

        # ── High-level dividers ────────────────────────────────────────────
        if upper in _DIVIDERS or "MERCH" in upper or "ASSORTMENT:" in upper:
            in_relevant  = False
            current_type = None
            continue

        # ── DAY section ───────────────────────────────────────────────────
        if re.match(r"DAY\s*\d+", upper):
            section_date = _extract_day_date(cell0, _eff_year)
            if section_date and _prev_section_month >= 10 and section_date.month <= 3:
                _eff_year += 1
                section_date = section_date.replace(year=_eff_year)
            if section_date:
                _prev_section_month = section_date.month
            current_type = "daily"
            in_relevant  = (section_date == selected_date) if section_date else False
            continue

        # ── WEEK section ──────────────────────────────────────────────────────
        if "WEEKLY DEALS: WEEK" in upper or re.match(r"WEEK(LY)?\s+(DEALS\s*:?\s*)?WEEK\s+\d+", upper):
            start, end = _extract_week_range(cell0, _eff_year)
            if start and _prev_section_month >= 10 and start.month <= 3:
                _eff_year += 1
                start = start.replace(year=_eff_year)
                if end:
                    end = end.replace(year=_eff_year)
            if start:
                _prev_section_month = (end or start).month
            current_type = "weekly"
            in_relevant  = bool(start and end and start <= selected_date <= end)
            continue

        # ── Generic deal-type detection (catch-all for other campaign formats)
        guessed = _normalise_deal_type(upper)
        if guessed and not _is_data_row(row, col_map["sku"]):
            # This looks like a section header, not data
            current_type = guessed
            # For unknown formats we can't evaluate the date range, so include all
            in_relevant  = True
            continue

        # ── Data row ──────────────────────────────────────────────────────
        if in_relevant and current_type and _is_data_row(row, col_map["sku"]):
            rec = _build_record(row, col_map, current_type)
            if rec["SKU"] and current_type in buckets:
                buckets[current_type].append(rec)

    return buckets


# ─────────────────────────────────────────────────────────────────────────────
# Internal: evergreen sheet parser
# ─────────────────────────────────────────────────────────────────────────────

def _parse_evergreen_sheet(
    df_raw: pd.DataFrame,
    selected_date: date,
    promo_start: date,
    promo_end: date,
) -> List[Dict]:
    """
    Parse the evergreen / SC sheet.
    Returns all rows if selected_date falls within [promo_start, promo_end].
    """
    if not (promo_start <= selected_date <= promo_end):
        return []

    header_row = _find_header_row(df_raw)
    col_map    = _build_col_map(df_raw, header_row)

    if "sku" not in col_map:
        # Hard fallback to original SC column indices
        col_map = {
            "sku": 2, "product_id": 5, "brand": 6, "description": 7,
            "list_price": 11, "sale_price": 12, "md_release": 23, "end_date": 24,
        }

    data_start = (header_row + 1) if header_row >= 0 else 4
    results: List[Dict] = []

    for _, row in df_raw.iloc[data_start:].iterrows():
        if _is_data_row(row, col_map["sku"]):
            rec = _build_record(row, col_map, "evergreen")
            if rec["SKU"]:
                results.append(rec)

    return results


# ─────────────────────────────────────────────────────────────────────────────
# Internal: full-file date-indexed parse (used by parse_campaign_all_dates)
# ─────────────────────────────────────────────────────────────────────────────

def _parse_assortment_all(
    df_raw: pd.DataFrame,
    year: int,
) -> Tuple[Dict[date, Dict[str, List[Dict]]], bool]:
    """
    Single-pass walk of the assortment sheet.  Builds a {date → {type: rows}}
    index for EVERY section so date changes become O(1) dict lookups.

    Returns
    -------
    by_date   : {date: {"daily": [...], "weekly": [...]}}
    has_dated : True if at least one DAY X / WEEK X header with a parseable
                date was found.  False means the file uses unnamed sections and
                the caller should fall back to the original per-date parser.
    """
    from datetime import timedelta

    header_row = _find_header_row(df_raw)
    col_map    = _build_col_map(df_raw, header_row)
    if "sku" not in col_map:
        col_map = {
            "sku": 3, "product_id": 6, "brand": 7, "description": 8,
            "list_price": 12, "sale_price": 13, "md_release": 24, "end_date": 25,
        }

    by_date:       Dict[date, Dict[str, List[Dict]]] = {}
    current_type:  Optional[str]  = None
    current_dates: List[date]     = []
    has_dated:     bool           = False
    _eff_year:     int            = year   # bumped on Dec→Jan rollover
    _prev_section_month: int      = 0

    _DIVIDERS = {"ONE-DAY DEALS", "WEEKLY DEALS", "SC EVERGREEN",
                 "SC COLLECTION", "ALWAYS ON"}

    for _, row in df_raw.iterrows():
        cell0 = str(row.iloc[0]).strip() if not pd.isna(row.iloc[0]) else ""
        upper = cell0.upper()

        # ── Dividers reset context ─────────────────────────────────────────
        if upper in _DIVIDERS or "MERCH" in upper or "ASSORTMENT:" in upper:
            current_type  = None
            current_dates = []
            continue

        # ── DAY X section header ───────────────────────────────────────────
        if re.match(r"DAY\s*\d+", upper):
            section_date = _extract_day_date(cell0, _eff_year)
            if section_date and _prev_section_month >= 10 and section_date.month <= 3:
                _eff_year += 1
                section_date = section_date.replace(year=_eff_year)
            current_type = "daily"
            if section_date:
                current_dates = [section_date]
                has_dated = True
                _prev_section_month = section_date.month
            else:
                current_dates = []
            continue

        # ── WEEKLY DEALS: WEEK X section header ───────────────────────────────
        if "WEEKLY DEALS: WEEK" in upper or re.match(
            r"WEEK(LY)?\s+(DEALS\s*:?\s*)?WEEK\s+\d+", upper
        ):
            start, end = _extract_week_range(cell0, _eff_year)
            if start and _prev_section_month >= 10 and start.month <= 3:
                _eff_year += 1
                start = start.replace(year=_eff_year)
                if end:
                    end = end.replace(year=_eff_year)
            current_type = "weekly"
            if start and end:
                # Expand week range → one entry per day so lookup is O(1)
                current_dates = []
                d = start
                while d <= end:
                    current_dates.append(d)
                    d += timedelta(days=1)
                has_dated = True
                _prev_section_month = (end or start).month
            else:
                current_dates = []
            continue

        # ── Generic section header (unknown format) ────────────────────────
        guessed = _normalise_deal_type(upper)
        if guessed and not _is_data_row(row, col_map["sku"]):
            current_type  = guessed
            current_dates = []  # no date info → skip in fast path
            continue

        # ── Data row ──────────────────────────────────────────────────────
        if current_type and current_dates and _is_data_row(row, col_map["sku"]):
            rec = _build_record(row, col_map, current_type)
            if rec["SKU"]:
                for d in current_dates:
                    bucket = by_date.setdefault(d, {"daily": [], "weekly": []})
                    lst = bucket.get(current_type)
                    if lst is not None:
                        lst.append(rec)

    return by_date, has_dated


# ─────────────────────────────────────────────────────────────────────────────
# Public: detect_campaign_info
# ─────────────────────────────────────────────────────────────────────────────

def detect_campaign_info(
    file_or_buffer,
    filename: str = "",
) -> CampaignInfo:
    """
    Auto-detect campaign metadata from an uploaded Excel file.

    Parameters
    ----------
    file_or_buffer : path or file-like object
    filename       : original filename (used for year and name hints)

    Returns
    -------
    CampaignInfo  dataclass with all detected fields populated.
    """
    xl = pd.ExcelFile(file_or_buffer)

    assortment_sheet, evergreen_sheet = _detect_sheets(xl)

    df_main = pd.read_excel(xl, sheet_name=assortment_sheet, header=None)

    year = _detect_year(df_main, filename)

    # ── Promo date range ──────────────────────────────────────────────────
    all_dates = _scan_dates_in_df(df_main, year)
    if all_dates:
        promo_start = min(all_dates)
        promo_end   = max(all_dates)
    else:
        today       = date.today()
        promo_start = today
        promo_end   = today

    # ── Deal types present ────────────────────────────────────────────────
    deal_types: List[str] = []
    for _, row in df_main.iterrows():
        cell = str(row.iloc[0]).strip() if not pd.isna(row.iloc[0]) else ""
        upper = cell.upper()
        if re.match(r"DAY\s*\d+", upper) and "daily" not in deal_types:
            deal_types.append("daily")
        if ("WEEK" in upper) and "weekly" not in deal_types:
            deal_types.append("weekly")
        if "daily" in deal_types and "weekly" in deal_types:
            break  # both found — no need to scan remaining rows
    if evergreen_sheet and "evergreen" not in deal_types:
        deal_types.append("evergreen")

    # ── Campaign name ─────────────────────────────────────────────────────
    # 1. Try filename (strip extension, dates, underscores)
    name = ""
    if filename:
        stem = re.sub(r"\.(xlsx?|csv)$", "", filename, flags=re.I)
        stem = re.sub(r"[\-_]?(assortment|final|v\d+|\d{4}[-/]\d+[-/]\d+|\d{2}[-/]\d{2})", "",
                      stem, flags=re.I)
        stem = re.sub(r"[-_]+", " ", stem).strip().title()
        if len(stem) > 2:
            name = stem

    # 2. Try sheet name
    if not name:
        sheet_stem = re.sub(r"[-_\s]*(assortment|final|deals|sku|main)[-_\s]*", " ",
                            assortment_sheet, flags=re.I).strip()
        if len(sheet_stem) > 2:
            name = sheet_stem.title()

    # 3. Ultimate fallback
    if not name:
        name = "Campaign"

    return CampaignInfo(
        name             = name,
        promo_start      = promo_start,
        promo_end        = promo_end,
        deal_types       = deal_types or ["daily"],
        sheet_assortment = assortment_sheet,
        sheet_evergreen  = evergreen_sheet,
        all_dates        = sorted(set(all_dates)),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Public: parse_campaign_for_date
# (drop-in replacement for parse_oh_snap_for_date)
# ─────────────────────────────────────────────────────────────────────────────

def parse_campaign_for_date(
    file_or_buffer,
    selected_date: date,
    campaign_info: Optional[CampaignInfo] = None,
    filename: str = "",
) -> Dict[str, List[Dict]]:
    """
    Extract SKUs for a specific date from any campaign assortment Excel.

    Parameters
    ----------
    file_or_buffer  : path or file-like object
    selected_date   : the date to extract SKUs for
    campaign_info   : optional pre-detected CampaignInfo (avoids re-reading the file)
    filename        : original filename hint for year/name detection

    Returns
    -------
    {
      "daily":     [list of SKU dicts],
      "weekly":    [list of SKU dicts],
      "evergreen": [list of SKU dicts],
    }
    Each dict has keys: SKU, Product ID, Brand, SKU Name, Locale,
                        Expected List Price, Expected Sale Price,
                        MD Release, End Date, Deal Type
    """
    xl = pd.ExcelFile(file_or_buffer)

    if campaign_info is None:
        campaign_info = detect_campaign_info(file_or_buffer, filename)

    year = campaign_info.promo_start.year

    # ── Main assortment sheet ─────────────────────────────────────────────
    df_main    = pd.read_excel(xl, sheet_name=campaign_info.sheet_assortment, header=None)
    buckets    = _parse_assortment_sheet(df_main, selected_date, year)

    # ── Evergreen sheet ───────────────────────────────────────────────────
    if campaign_info.sheet_evergreen:
        df_ev = pd.read_excel(xl, sheet_name=campaign_info.sheet_evergreen, header=None)
        buckets["evergreen"] = _parse_evergreen_sheet(
            df_ev, selected_date,
            campaign_info.promo_start, campaign_info.promo_end,
        )
    else:
        buckets["evergreen"] = []

    return buckets


# ─────────────────────────────────────────────────────────────────────────────
# Public: parse_campaign_all_dates  (fast-path — reads Excel exactly once)
# ─────────────────────────────────────────────────────────────────────────────

def parse_campaign_all_dates(
    file_or_buffer,
    campaign_info: Optional[CampaignInfo] = None,
    filename: str = "",
) -> Dict:
    """
    Read the Excel file ONCE and build a full date-indexed cache.

    Parameters
    ----------
    file_or_buffer : path or file-like object  (seekable)
    campaign_info  : pre-detected CampaignInfo (skips a second file read)
    filename       : original filename hint

    Returns
    -------
    A cache dict (opaque to callers — pass to get_skus_for_date):
    {
        "_by_date":    {date: {"daily": [...], "weekly": [...]}},
        "_evergreen":  [...],
        "_fast":       bool,     # True → use fast path; False → fall back
        "_promo_start": date,
        "_promo_end":   date,
    }

    Performance
    -----------
    • File is read once (two pd.read_excel calls, one per sheet).
    • Subsequent date changes are pure Python dict lookups — zero I/O.
    """
    xl = pd.ExcelFile(file_or_buffer)

    if campaign_info is None:
        # detect_campaign_info already read the file; reuse the ExcelFile handle
        campaign_info = detect_campaign_info(xl, filename)

    year = campaign_info.promo_start.year

    df_main            = pd.read_excel(xl, sheet_name=campaign_info.sheet_assortment, header=None)
    by_date, has_dated = _parse_assortment_all(df_main, year)

    # Evergreen sheet — always applicable across the whole promo window
    evergreen: List[Dict] = []
    if campaign_info.sheet_evergreen:
        df_ev    = pd.read_excel(xl, sheet_name=campaign_info.sheet_evergreen, header=None)
        # Pass promo_start as selected_date so the date-range guard always passes
        evergreen = _parse_evergreen_sheet(
            df_ev,
            selected_date=campaign_info.promo_start,
            promo_start=campaign_info.promo_start,
            promo_end=campaign_info.promo_end,
        )

    logging.info(
        f"[PARSER] parse_campaign_all_dates: "
        f"{sum(len(v.get('daily', [])) + len(v.get('weekly', [])) for v in by_date.values())} "
        f"SKU-date assignments across {len(by_date)} dates, "
        f"{len(evergreen)} evergreen SKUs — fast_path={has_dated}"
    )

    return {
        "_by_date":     by_date,
        "_evergreen":   evergreen,
        "_fast":        has_dated,
        "_promo_start": campaign_info.promo_start,
        "_promo_end":   campaign_info.promo_end,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Backward-compat alias (used by old oh_snap_app.py imports)
# ─────────────────────────────────────────────────────────────────────────────

def parse_oh_snap_for_date(
    file_or_buffer,
    selected_date: date,
) -> Dict[str, List[Dict]]:
    """Legacy alias — delegates to parse_campaign_for_date."""
    result = parse_campaign_for_date(file_or_buffer, selected_date)
    # Remap "evergreen" → "sc" for backward compat with old callers
    result["sc"] = result.pop("evergreen", [])
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Public: build_automation_df (unchanged signature)
# ─────────────────────────────────────────────────────────────────────────────

def build_automation_df(skus_by_type: Dict[str, List[Dict]]) -> "pd.DataFrame":
    """
    Flatten all deal types into a single DataFrame suitable for run_sku_automation().
    Signature is identical to the original in oh_snap_parser.py.
    """
    all_rows = []
    for rows in skus_by_type.values():
        all_rows.extend(rows)
    if not all_rows:
        return pd.DataFrame()

    df = pd.DataFrame(all_rows)
    for col in ["Expected List Price", "Expected Sale Price", "Product ID"]:
        if col not in df.columns:
            df[col] = ""
    df["Expected List Price"] = df["Expected List Price"].fillna("").astype(str)
    df["Expected Sale Price"] = df["Expected Sale Price"].fillna("").astype(str)
    df = df.reset_index(drop=True)
    return df