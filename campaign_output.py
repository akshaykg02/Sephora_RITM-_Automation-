"""
campaign_output.py
==================
Generates the structured Excel validation report for ANY campaign.

Drop-in replacement for oh_snap_output.py.
generate_campaign_excel() is the public API.
generate_oh_snap_excel() is kept as a backward-compat alias.

Section metadata is fully dynamic — any deal_type key produces a labelled,
colour-coded section in the workbook. Three built-in types have dedicated
colours; all others fall back to a neutral palette.
"""

import io
from datetime import date
from typing import Dict, List, Optional
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter


# ── Color palette ─────────────────────────────────────────────────────────────
_COLORS = {
    # Section header bands
    "daily_header":     "1A56DB",   # blue
    "weekly_header":    "7E3AF2",   # purple
    "evergreen_header": "057A55",   # green
    "sc_header":        "057A55",   # green (kept for compat)
    "extra_header":     "B45309",   # amber — any other deal type
    # Column header
    "col_header_bg":    "1E293B",
    "col_header_fg":    "F9FAFB",
    # Row fills
    "row_even":         "F8FAFC",
    "row_odd":          "FFFFFF",
    "match":            "D1FAE5",
    "not_match":        "FEE2E2",
    "no_price":         "FEF3C7",
    "oos":              "FEE2E2",
    "skip":             "F1F5F9",
    "border":           "CBD5E1",
    # Title banner
    "banner_bg":        "0F172A",
}


# ─────────────────────────────────────────────────────────────────────────────
# Section metadata — dynamic, handles any deal_type string
# ─────────────────────────────────────────────────────────────────────────────

_BUILTIN_SECTION_META = {
    "daily":     ("Daily Deals",     "daily_header",     "One-day deal — active on selected date only"),
    "weekly":    ("Weekly Deals",    "weekly_header",    "Multi-day deal — active for the selected week"),
    "evergreen": ("Evergreen Deals", "evergreen_header", "Always-on deal — active entire promotion"),
    "sc":        ("Evergreen Deals", "sc_header",        "Always-on deal — active entire promotion"),
}


def _get_section_meta(deal_type: str) -> tuple:
    """
    Return (display_title, color_key, subtitle) for any deal_type string.
    Unknown types get a human-readable title and the amber colour.
    """
    meta = _BUILTIN_SECTION_META.get(deal_type.lower())
    if meta:
        return meta
    display = deal_type.replace("_", " ").title() + " Deals"
    return (display, "extra_header", "")


# ─────────────────────────────────────────────────────────────────────────────
# Style helpers
# ─────────────────────────────────────────────────────────────────────────────

def _thin_border(color="CBD5E1"):
    side = Side(border_style="thin", color=color)
    return Border(left=side, right=side, top=side, bottom=side)


def _font(bold=False, color="000000", size=10):
    return Font(bold=bold, color=color, size=size, name="Arial")


def _fill(hex_color: str) -> PatternFill:
    return PatternFill("solid", fgColor=hex_color)


def _center() -> Alignment:
    return Alignment(horizontal="center", vertical="center", wrap_text=True)


def _left() -> Alignment:
    return Alignment(horizontal="left", vertical="center", wrap_text=True)


def _fmt_price(val) -> str:
    v = str(val or "").strip()
    if not v or v in ("nan", "None", ""):
        return ""
    v = v.lstrip("$")
    try:
        return f"${float(v):.2f}"
    except ValueError:
        return f"${v}"


# ─────────────────────────────────────────────────────────────────────────────
# Row / cell helpers
# ─────────────────────────────────────────────────────────────────────────────

def _row_bg(price_status: str, atb_status: str) -> str:
    ps, at = (price_status or "").lower(), (atb_status or "").lower()
    if ps == "match" or "success" in at:          return _COLORS["match"]
    if ps == "not match" or "fail" in at:         return _COLORS["not_match"]
    if "no price" in ps:                          return _COLORS["no_price"]
    if "out of stock" in at:                      return _COLORS["oos"]
    if "skip" in at or "n/a" in at:               return _COLORS["skip"]
    return _COLORS["row_odd"]


def _successful_label(ps: str, at: str, atb_mode: str) -> str:
    if atb_mode == "price_only":
        if ps == "Match":     return "✅ Match"
        if ps == "Not Match": return "❌ Not Match"
        return ps or "—"
    if atb_mode == "atb_only":
        at_l = at.lower()
        if "success"        in at_l: return "✅ ATB Success"
        if "out of stock"   in at_l: return "🚫 Out of Stock"
        if "coming soon"    in at_l: return "🕐 Coming Soon"
        if "app exclusive"  in at_l: return "📱 App Exclusive"
        if "store only"     in at_l: return "🏪 Store Only"
        if "rouge"          in at_l: return "💄 Rouge Exclusive"
        return at or "—"
    p_ok = ps == "Match"
    a_ok = "success" in (at or "").lower()
    if p_ok and a_ok:  return "✅ Price + ATB OK"
    if p_ok:           return f"⚠️ Price OK | ATB: {at}"
    if a_ok:           return f"⚠️ ATB OK | Price: {ps}"
    return f"❌ {ps} | {at}"


def _get_val(row: dict, *keys) -> str:
    """Try multiple column name variants (handles pandas _x / _y suffixes)."""
    for k in keys:
        for suffix in ("", "_y", "_x"):
            v = str(row.get(k + suffix, "") or "")
            if v and v not in ("nan", "None"):
                return v
    return ""


# ─────────────────────────────────────────────────────────────────────────────
# Column definitions
# ─────────────────────────────────────────────────────────────────────────────

_COLS_ALWAYS = [("SKU ID", 14), ("Brand", 22), ("SKU Name", 40)]
_COLS_PRICE  = [
    ("Desired Sale Price",   16), ("Actual Sale Price",    16),
    ("List Price (Expected)", 18), ("List Price (Actual)", 18),
    ("Price Match",          16),
]
_COLS_ATB    = [("ATB Status", 30)]
_COLS_END    = [("Successful", 26), ("Product URL", 50)]


def _get_cols(atb_mode: str):
    cols = list(_COLS_ALWAYS)
    if atb_mode != "atb_only":   cols += _COLS_PRICE
    if atb_mode != "price_only": cols += _COLS_ATB
    cols += _COLS_END
    return [c[0] for c in cols], [c[1] for c in cols]


# ─────────────────────────────────────────────────────────────────────────────
# Section writer
# ─────────────────────────────────────────────────────────────────────────────

def _write_section(
    ws,
    rows: List[dict],
    deal_type: str,
    atb_mode: str,
    start_row: int,
) -> int:
    title, color_key, subtitle = _get_section_meta(deal_type)
    section_color = _COLORS.get(color_key, _COLORS["extra_header"])

    output_cols, col_widths = _get_cols(atb_mode)
    num_cols = len(output_cols)
    last_col = get_column_letter(num_cols)

    # Column widths
    for i, w in enumerate(col_widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    # Section title band
    ws.merge_cells(f"A{start_row}:{last_col}{start_row}")
    tc = ws.cell(row=start_row, column=1,
                 value=f"  {title}" + (f"  —  {subtitle}" if subtitle else ""))
    tc.font      = Font(bold=True, color="FFFFFF", size=12, name="Arial")
    tc.fill      = _fill(section_color)
    tc.alignment = _left()
    ws.row_dimensions[start_row].height = 22
    start_row += 1

    # Column header row
    for i, col_name in enumerate(output_cols, start=1):
        cell = ws.cell(row=start_row, column=i, value=col_name)
        cell.font      = _font(bold=True, color=_COLORS["col_header_fg"], size=9)
        cell.fill      = _fill(_COLORS["col_header_bg"])
        cell.alignment = _center()
        cell.border    = _thin_border("374151")
    start_row += 1

    if not rows:
        ws.merge_cells(f"A{start_row}:{last_col}{start_row}")
        no_data = ws.cell(row=start_row, column=1,
                          value="  No SKUs found for this deal type on the selected date.")
        no_data.font = Font(italic=True, color="9CA3AF", size=9, name="Arial")
        no_data.fill = _fill("F9FAFB")
        return start_row + 2

    # Data rows
    for row in rows:
        ps     = str(row.get("Price Match Status",   "") or "")
        at     = str(row.get("Add to Basket Status", "") or "")
        bg     = _row_bg(ps, at)
        brand  = _get_val(row, "Brand")
        sname  = _get_val(row, "SKU Name", "CMS Product Name", "Description")

        all_vals = {
            "SKU ID":                row.get("SKU", ""),
            "Brand":                 brand,
            "SKU Name":              sname,
            "Desired Sale Price":    _fmt_price(row.get("Expected Sale Price")),
            "Actual Sale Price":     _fmt_price(row.get("Fetched Sale Price")),
            "List Price (Expected)": _fmt_price(row.get("Expected List Price")),
            "List Price (Actual)":   _fmt_price(row.get("Fetched List Price")),
            "Price Match":           ps if ps not in ("nan", "") else "—",
            "ATB Status":            at if at not in ("nan", "") else "—",
            "Successful":            _successful_label(ps, at, atb_mode),
            "Product URL":           row.get("Product URL", ""),
        }
        values = [all_vals.get(c, "") for c in output_cols]

        for i, val in enumerate(values, start=1):
            cell = ws.cell(row=start_row, column=i,
                           value="" if str(val) == "nan" else val)
            cell.font      = _font(size=9)
            cell.fill      = _fill(bg)
            cell.alignment = _left()
            cell.border    = _thin_border(_COLORS["border"])

        start_row += 1

    return start_row + 1   # spacer


# ─────────────────────────────────────────────────────────────────────────────
# Summary sheet
# ─────────────────────────────────────────────────────────────────────────────

def _write_summary_sheet(
    wb: Workbook,
    results_by_type: Dict[str, pd.DataFrame],
    campaign_name: str,
    selected_date: date,
    atb_mode: str,
    stats: dict,
) -> None:
    ws = wb.create_sheet("Summary", 0)
    ws.column_dimensions["A"].width = 32
    ws.column_dimensions["B"].width = 20

    r = 1
    for text, bold, size, color in [
        (f"{campaign_name} — Validation Report", True,  14, "1A56DB"),
        (f"Date: {selected_date.strftime('%B %d, %Y')}", False, 10, "4B5563"),
        (f"Mode: {atb_mode}",                           False, 10, "4B5563"),
        ("", False, 10, "000000"),
    ]:
        cell = ws.cell(row=r, column=1, value=text)
        cell.font = Font(bold=bold, size=size, color=color, name="Arial")
        r += 1

    for deal_type, df_s in results_by_type.items():
        title, color_key, _ = _get_section_meta(deal_type)
        color = _COLORS.get(color_key, _COLORS["extra_header"])
        ws.cell(row=r, column=1, value=title).font = Font(
            bold=True, size=11, color=color, name="Arial")
        r += 1

        if df_s is None or df_s.empty:
            ws.cell(row=r, column=1,
                    value="  No SKUs").font = Font(italic=True, color="9CA3AF", size=9, name="Arial")
            r += 2
            continue

        kpis: dict = {"Total SKUs": len(df_s)}
        if "Price Match Status" in df_s.columns and atb_mode != "atb_only":
            prc = df_s["Price Match Status"]
            kpis["✅ Price Match"]    = (prc == "Match").sum()
            kpis["❌ Price Mismatch"] = (prc == "Not Match").sum()
            kpis["⚠️ No Price Found"] = prc.str.contains("No Price", na=False).sum()
        if "Add to Basket Status" in df_s.columns and atb_mode != "price_only":
            atb = df_s["Add to Basket Status"]
            kpis["✅ ATB Success"]  = atb.str.contains("success",      case=False, na=False).sum()
            kpis["🚫 Out of Stock"] = atb.str.contains("out of stock", case=False, na=False).sum()

        for k, v in kpis.items():
            ws.cell(row=r, column=1, value=f"  {k}").font = Font(size=9, name="Arial")
            ws.cell(row=r, column=2, value=v).font         = Font(bold=True, size=9, name="Arial")
            r += 1
        r += 1

    # Overall totals
    ws.cell(row=r, column=1, value="Overall").font = Font(bold=True, size=11, name="Arial")
    r += 1
    for k, v in {
        "Total SKUs":  stats.get("total", 0),
        "Retried":     stats.get("retried", 0),
        "Duration":    f"{stats.get('duration_sec', 0):.0f}s",
        "Throughput":  f"{stats.get('skus_per_sec', 0):.2f} SKUs/s",
    }.items():
        ws.cell(row=r, column=1, value=f"  {k}").font = Font(size=9, name="Arial")
        ws.cell(row=r, column=2, value=v).font         = Font(bold=True, size=9, name="Arial")
        r += 1


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────

def generate_campaign_excel(
    results_by_type: Dict[str, pd.DataFrame],
    selected_date: date,
    atb_mode: str = "full",
    stats: Optional[dict] = None,
    campaign_name: str = "Campaign",
) -> bytes:
    """
    Build and return a formatted Excel report for any campaign validation run.

    Parameters
    ----------
    results_by_type : dict of {deal_type_str: DataFrame}
                      Keys can be any string (daily, weekly, evergreen, sc, …).
    selected_date   : date of the validation run.
    atb_mode        : "full" | "price_only" | "atb_only"
    stats           : summary stats dict from run_sku_automation.
    campaign_name   : display name shown in the report header.

    Returns
    -------
    bytes : Excel file content.
    """
    if stats is None:
        stats = {}

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = f"Results {selected_date.strftime('%m-%d')}"
    ws.freeze_panes = "A2"

    # Banner row
    max_cols = len(_get_cols(atb_mode)[0])
    ws.merge_cells(f"A1:{get_column_letter(max_cols)}1")
    banner = ws.cell(
        row=1, column=1,
        value=f"{campaign_name}  —  Site Validation   |   "
              f"{selected_date.strftime('%B %d, %Y')}",
    )
    banner.font      = Font(bold=True, color="FFFFFF", size=14, name="Arial")
    banner.fill      = _fill(_COLORS["banner_bg"])
    banner.alignment = _left()
    ws.row_dimensions[1].height = 28

    current_row = 3
    for deal_type, df_s in results_by_type.items():
        rows = df_s.to_dict("records") if df_s is not None and not df_s.empty else []
        current_row = _write_section(ws, rows, deal_type, atb_mode, current_row)

    # Summary sheet
    _write_summary_sheet(wb, results_by_type, campaign_name, selected_date, atb_mode, stats)

    # Raw data sheet
    # Columns to drop based on mode
    _RAW_PRICE_COLS = {
        "Expected Sale Price", "Fetched Sale Price",
        "Expected List Price", "Fetched List Price",
        "Price Match Status",
    }
    _RAW_ATB_COLS = {"Add to Basket Status"}

    all_dfs = []
    for dt, df_s in results_by_type.items():
        if df_s is not None and not df_s.empty:
            df_copy = df_s.copy()
            # Drop existing "Deal Type" if present (to avoid duplicate insert error)
            if "Deal Type" in df_copy.columns:
                df_copy = df_copy.drop(columns=["Deal Type"])
            df_copy.insert(0, "Deal Type", dt.title())
            for drop_col in ["ATB_MODE", "Index", "_section"]:
                if drop_col in df_copy.columns:
                    df_copy = df_copy.drop(columns=[drop_col])
            # Filter columns based on mode
            if atb_mode == "atb_only":
                df_copy = df_copy.drop(columns=[c for c in _RAW_PRICE_COLS if c in df_copy.columns])
            elif atb_mode == "price_only":
                df_copy = df_copy.drop(columns=[c for c in _RAW_ATB_COLS if c in df_copy.columns])
            all_dfs.append(df_copy)

    if all_dfs:
        df_all  = pd.concat(all_dfs, ignore_index=True)
        ws_raw  = wb.create_sheet("Raw Data")
        for i, col in enumerate(df_all.columns, start=1):
            cell = ws_raw.cell(row=1, column=i, value=col)
            cell.font = Font(bold=True, color="F9FAFB", name="Arial", size=9)
            cell.fill = _fill("1E293B")
        for r_idx, row_data in enumerate(df_all.itertuples(index=False), start=2):
            for i, val in enumerate(row_data, start=1):
                ws_raw.cell(row=r_idx, column=i, value=val)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.read()


# Backward-compat alias
def generate_oh_snap_excel(
    results_by_type: Dict[str, pd.DataFrame],
    selected_date: date,
    atb_mode: str = "full",
    stats: Optional[dict] = None,
) -> bytes:
    """Legacy alias — delegates to generate_campaign_excel."""
    return generate_campaign_excel(
        results_by_type, selected_date, atb_mode, stats,
        campaign_name="Oh Snap Campaign",
    )
