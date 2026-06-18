"""
ar_output.py — Auto-Replenishment Excel Report Generator
==========================================================
Generates three Excel workbooks:
  1. Detailed SKU-Level Report
  2. Summary / Distribution Report
  3. Failed SKU Report

Plus an executive summary string for the dashboard.
"""

import io
from datetime import date
from typing import Dict, List, Optional

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter


# ── Color palette ────────────────────────────────────────────────────────────
_COLORS = {
    "banner_bg":     "0F172A",
    "banner_fg":     "F9FAFB",
    "col_header_bg": "1E293B",
    "col_header_fg": "E2E8F0",
    "row_even":      "F8FAFC",
    "row_odd":       "FFFFFF",
    "ar_yes":        "D1FAE5",   # green tint
    "ar_no":         "FEE2E2",   # red tint
    "failed":        "FEF3C7",   # amber tint
    "border":        "CBD5E1",
    "section_bg":    "1A56DB",   # blue header
    "summary_bg":    "7E3AF2",   # purple header
    "fail_bg":       "B91C1C",   # red header
}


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


# ─────────────────────────────────────────────────────────────────────────────
# 1. Detailed Report
# ─────────────────────────────────────────────────────────────────────────────

def generate_detail_report(df: pd.DataFrame) -> bytes:
    """
    Generate Auto_Replenishment_Detail_Report.xlsx
    One row per SKU with all detection results.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "Detail Report"

    # ── Banner ───────────────────────────────────────────────────────────
    ws.merge_cells("A1:H1")
    banner = ws["A1"]
    banner.value = f"Auto-Replenishment Detail Report — {date.today().strftime('%B %d, %Y')}"
    banner.font = _font(bold=True, color=_COLORS["banner_fg"], size=14)
    banner.fill = _fill(_COLORS["banner_bg"])
    banner.alignment = _center()
    ws.row_dimensions[1].height = 38

    # ── Column headers ───────────────────────────────────────────────────
    columns = [
        ("SKU_ID", 16),
        ("PRODUCT_ID", 16),
        ("Auto_Replenish_Available", 24),
        ("Offer_Text", 36),
        ("Savings_Percentage", 20),
        ("Product_URL", 50),
        ("Scrape_Status", 16),
        ("Failure_Reason", 40),
    ]

    for col_idx, (col_name, width) in enumerate(columns, start=1):
        cell = ws.cell(row=2, column=col_idx, value=col_name.replace("_", " "))
        cell.font = _font(bold=True, color=_COLORS["col_header_fg"], size=10)
        cell.fill = _fill(_COLORS["col_header_bg"])
        cell.alignment = _center()
        cell.border = _thin_border()
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    # ── Data rows ────────────────────────────────────────────────────────
    col_names = [c[0] for c in columns]
    for row_idx, (_, row) in enumerate(df.iterrows(), start=3):
        is_even = (row_idx - 3) % 2 == 0

        # Row fill based on AR availability
        ar_val = str(row.get("Auto_Replenish_Available", "")).strip().lower()
        scrape = str(row.get("Scrape_Status", "")).strip().lower()

        if scrape != "success":
            row_fill = _fill(_COLORS["failed"])
        elif ar_val == "yes":
            row_fill = _fill(_COLORS["ar_yes"])
        elif ar_val == "no":
            row_fill = _fill(_COLORS["ar_no"])
        else:
            row_fill = _fill(_COLORS["row_even"] if is_even else _COLORS["row_odd"])

        for col_idx, col_name in enumerate(col_names, start=1):
            val = row.get(col_name, "")
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.font = _font(size=10)
            cell.fill = row_fill
            cell.alignment = _left() if col_name in ("Offer_Text", "Failure_Reason", "Product_URL") else _center()
            cell.border = _thin_border()

    # Auto-filter
    ws.auto_filter.ref = f"A2:{get_column_letter(len(columns))}{len(df) + 2}"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ─────────────────────────────────────────────────────────────────────────────
# 2. Summary Report
# ─────────────────────────────────────────────────────────────────────────────

def generate_summary_report(df: pd.DataFrame, stats: Dict) -> bytes:
    """
    Generate Auto_Replenishment_Summary.xlsx
    Contains:
      - Sheet 1: Savings Percentage Distribution
      - Sheet 2: Executive Summary
    """
    wb = Workbook()

    # ── Sheet 1: Distribution ────────────────────────────────────────────
    ws1 = wb.active
    ws1.title = "Savings Distribution"

    ws1.merge_cells("A1:C1")
    banner = ws1["A1"]
    banner.value = "Auto-Replenishment Savings Distribution"
    banner.font = _font(bold=True, color="FFFFFF", size=13)
    banner.fill = _fill(_COLORS["summary_bg"])
    banner.alignment = _center()
    ws1.row_dimensions[1].height = 34

    # Headers
    for col_idx, (label, width) in enumerate([("Savings %", 16), ("SKU Count", 14), ("Percentage of Total", 20)], start=1):
        cell = ws1.cell(row=2, column=col_idx, value=label)
        cell.font = _font(bold=True, color=_COLORS["col_header_fg"])
        cell.fill = _fill(_COLORS["col_header_bg"])
        cell.alignment = _center()
        cell.border = _thin_border()
        ws1.column_dimensions[get_column_letter(col_idx)].width = width

    # Build distribution from data
    ar_df = df[df["Auto_Replenish_Available"].astype(str).str.lower() == "yes"].copy()
    total_ar = len(ar_df)

    if total_ar > 0 and "Savings_Percentage" in ar_df.columns:
        dist = ar_df["Savings_Percentage"].value_counts().sort_index()
        row_num = 3
        for pct_val, count in dist.items():
            pct_val_int = int(pct_val) if pct_val else 0
            pct_of_total = round((count / total_ar) * 100, 1) if total_ar > 0 else 0

            ws1.cell(row=row_num, column=1, value=f"{pct_val_int}%").border = _thin_border()
            ws1.cell(row=row_num, column=1).alignment = _center()
            ws1.cell(row=row_num, column=2, value=count).border = _thin_border()
            ws1.cell(row=row_num, column=2).alignment = _center()
            ws1.cell(row=row_num, column=3, value=f"{pct_of_total}%").border = _thin_border()
            ws1.cell(row=row_num, column=3).alignment = _center()

            is_even = (row_num - 3) % 2 == 0
            fill = _fill(_COLORS["row_even"] if is_even else _COLORS["row_odd"])
            for c in range(1, 4):
                ws1.cell(row=row_num, column=c).fill = fill

            row_num += 1
    else:
        ws1.cell(row=3, column=1, value="No Auto-Replenish offers found")
        ws1.merge_cells("A3:C3")
        ws1.cell(row=3, column=1).alignment = _center()

    # ── Sheet 2: Executive Summary ───────────────────────────────────────
    ws2 = wb.create_sheet("Executive Summary")

    ws2.merge_cells("A1:B1")
    banner2 = ws2["A1"]
    banner2.value = "Executive Summary"
    banner2.font = _font(bold=True, color="FFFFFF", size=13)
    banner2.fill = _fill(_COLORS["section_bg"])
    banner2.alignment = _center()
    ws2.row_dimensions[1].height = 34

    ws2.column_dimensions["A"].width = 30
    ws2.column_dimensions["B"].width = 24

    total = stats.get("total", 0)
    ar_available = stats.get("ar_available", 0)
    ar_not = stats.get("ar_not_available", 0)
    success = stats.get("success", 0)
    failed = stats.get("failed", 0)
    success_rate = round((success / total) * 100, 1) if total > 0 else 0
    dist_map = stats.get("savings_distribution", {})

    highest = "N/A"
    most_common = "N/A"
    if dist_map:
        parsed = {}
        for k, v in dist_map.items():
            try:
                parsed[int(k.replace("%", "").strip())] = v
            except ValueError:
                continue
        if parsed:
            highest = f"{max(parsed.keys())}%"
            most_common = f"{max(parsed, key=parsed.get)}%"

    summary_rows = [
        ("Total SKUs Processed", total),
        ("Auto-Replenishment Available", ar_available),
        ("No Auto-Replenishment", ar_not),
        ("Highest Offer", highest),
        ("Most Common Offer", most_common),
        ("Success Rate", f"{success_rate}%"),
        ("Failed Records", failed),
    ]

    for row_idx, (label, value) in enumerate(summary_rows, start=2):
        cell_label = ws2.cell(row=row_idx, column=1, value=label)
        cell_label.font = _font(bold=True, size=11)
        cell_label.alignment = _left()
        cell_label.border = _thin_border()

        cell_val = ws2.cell(row=row_idx, column=2, value=value)
        cell_val.font = _font(size=11)
        cell_val.alignment = _center()
        cell_val.border = _thin_border()

        is_even = (row_idx - 2) % 2 == 0
        fill = _fill(_COLORS["row_even"] if is_even else _COLORS["row_odd"])
        cell_label.fill = fill
        cell_val.fill = fill

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ─────────────────────────────────────────────────────────────────────────────
# 3. Failed SKU Report
# ─────────────────────────────────────────────────────────────────────────────

def generate_failed_report(df: pd.DataFrame) -> Optional[bytes]:
    """
    Generate a report of failed SKUs only.
    Returns None if there are no failures.
    """
    failed_df = df[df["Scrape_Status"].astype(str).str.lower() != "success"].copy()
    if failed_df.empty:
        return None

    wb = Workbook()
    ws = wb.active
    ws.title = "Failed SKUs"

    # Banner
    ws.merge_cells("A1:D1")
    banner = ws["A1"]
    banner.value = f"Failed SKU Report — {date.today().strftime('%B %d, %Y')}"
    banner.font = _font(bold=True, color="FFFFFF", size=13)
    banner.fill = _fill(_COLORS["fail_bg"])
    banner.alignment = _center()
    ws.row_dimensions[1].height = 34

    # Headers
    fail_cols = [
        ("SKU_ID", 16),
        ("PRODUCT_ID", 16),
        ("Scrape_Status", 16),
        ("Failure_Reason", 60),
    ]
    for col_idx, (col_name, width) in enumerate(fail_cols, start=1):
        cell = ws.cell(row=2, column=col_idx, value=col_name.replace("_", " "))
        cell.font = _font(bold=True, color=_COLORS["col_header_fg"])
        cell.fill = _fill(_COLORS["col_header_bg"])
        cell.alignment = _center()
        cell.border = _thin_border()
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    # Data
    for row_idx, (_, row) in enumerate(failed_df.iterrows(), start=3):
        is_even = (row_idx - 3) % 2 == 0
        fill = _fill(_COLORS["row_even"] if is_even else _COLORS["row_odd"])
        for col_idx, (col_name, _) in enumerate(fail_cols, start=1):
            val = row.get(col_name, "")
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.font = _font(size=10)
            cell.fill = fill
            cell.alignment = _left() if col_name == "Failure_Reason" else _center()
            cell.border = _thin_border()

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ─────────────────────────────────────────────────────────────────────────────
# Combined download helper (single workbook with all sheets)
# ─────────────────────────────────────────────────────────────────────────────

def generate_combined_report(df: pd.DataFrame, stats: Dict) -> bytes:
    """
    Generate a single Excel workbook with four sheets:
      1. Detail Report
      2. Savings Distribution
      3. Executive Summary
      4. Failed SKUs (if any)
    """
    wb = Workbook()

    # ── Sheet 1: Detail ──────────────────────────────────────────────────
    ws1 = wb.active
    ws1.title = "Detail Report"

    ws1.merge_cells("A1:H1")
    b1 = ws1["A1"]
    b1.value = f"Auto-Replenishment Detail Report — {date.today().strftime('%B %d, %Y')}"
    b1.font = _font(bold=True, color=_COLORS["banner_fg"], size=14)
    b1.fill = _fill(_COLORS["banner_bg"])
    b1.alignment = _center()
    ws1.row_dimensions[1].height = 38

    detail_cols = [
        ("SKU_ID", 16), ("PRODUCT_ID", 16), ("Auto_Replenish_Available", 24),
        ("Offer_Text", 36), ("Savings_Percentage", 20), ("Product_URL", 50),
        ("Scrape_Status", 16), ("Failure_Reason", 40),
    ]
    for ci, (cn, w) in enumerate(detail_cols, start=1):
        c = ws1.cell(row=2, column=ci, value=cn.replace("_", " "))
        c.font = _font(bold=True, color=_COLORS["col_header_fg"])
        c.fill = _fill(_COLORS["col_header_bg"])
        c.alignment = _center()
        c.border = _thin_border()
        ws1.column_dimensions[get_column_letter(ci)].width = w

    col_names = [c[0] for c in detail_cols]
    for ri, (_, row) in enumerate(df.iterrows(), start=3):
        ar_val = str(row.get("Auto_Replenish_Available", "")).strip().lower()
        scrape = str(row.get("Scrape_Status", "")).strip().lower()
        if scrape != "success":
            rf = _fill(_COLORS["failed"])
        elif ar_val == "yes":
            rf = _fill(_COLORS["ar_yes"])
        elif ar_val == "no":
            rf = _fill(_COLORS["ar_no"])
        else:
            rf = _fill(_COLORS["row_even"])
        for ci, cn in enumerate(col_names, start=1):
            c = ws1.cell(row=ri, column=ci, value=row.get(cn, ""))
            c.font = _font(size=10)
            c.fill = rf
            c.alignment = _left() if cn in ("Offer_Text", "Failure_Reason", "Product_URL") else _center()
            c.border = _thin_border()

    ws1.auto_filter.ref = f"A2:{get_column_letter(len(detail_cols))}{len(df) + 2}"

    # ── Sheet 2: Savings Distribution ────────────────────────────────────
    ws2 = wb.create_sheet("Savings Distribution")

    ws2.merge_cells("A1:C1")
    b2 = ws2["A1"]
    b2.value = "Savings Percentage Distribution"
    b2.font = _font(bold=True, color="FFFFFF", size=13)
    b2.fill = _fill(_COLORS["summary_bg"])
    b2.alignment = _center()
    ws2.row_dimensions[1].height = 34

    for ci, (lbl, w) in enumerate([("Savings %", 16), ("SKU Count", 14), ("% of AR SKUs", 18)], start=1):
        c = ws2.cell(row=2, column=ci, value=lbl)
        c.font = _font(bold=True, color=_COLORS["col_header_fg"])
        c.fill = _fill(_COLORS["col_header_bg"])
        c.alignment = _center()
        c.border = _thin_border()
        ws2.column_dimensions[get_column_letter(ci)].width = w

    ar_df = df[df["Auto_Replenish_Available"].astype(str).str.lower() == "yes"].copy()
    total_ar = len(ar_df)
    if total_ar > 0 and "Savings_Percentage" in ar_df.columns:
        dist = ar_df["Savings_Percentage"].value_counts().sort_index()
        rn = 3
        for pv, cnt in dist.items():
            pv_int = int(pv) if pv else 0
            pct_t = round((cnt / total_ar) * 100, 1)
            ws2.cell(row=rn, column=1, value=f"{pv_int}%").border = _thin_border()
            ws2.cell(row=rn, column=1).alignment = _center()
            ws2.cell(row=rn, column=2, value=cnt).border = _thin_border()
            ws2.cell(row=rn, column=2).alignment = _center()
            ws2.cell(row=rn, column=3, value=f"{pct_t}%").border = _thin_border()
            ws2.cell(row=rn, column=3).alignment = _center()
            fl = _fill(_COLORS["row_even"] if (rn - 3) % 2 == 0 else _COLORS["row_odd"])
            for cc in range(1, 4):
                ws2.cell(row=rn, column=cc).fill = fl
            rn += 1
    else:
        ws2.cell(row=3, column=1, value="No Auto-Replenish offers found")
        ws2.merge_cells("A3:C3")
        ws2.cell(row=3, column=1).alignment = _center()

    # ── Sheet 3: Executive Summary ───────────────────────────────────────
    ws3 = wb.create_sheet("Executive Summary")
    ws3.merge_cells("A1:B1")
    b3 = ws3["A1"]
    b3.value = "Executive Summary"
    b3.font = _font(bold=True, color="FFFFFF", size=13)
    b3.fill = _fill(_COLORS["section_bg"])
    b3.alignment = _center()
    ws3.row_dimensions[1].height = 34
    ws3.column_dimensions["A"].width = 30
    ws3.column_dimensions["B"].width = 24

    total = stats.get("total", 0)
    success = stats.get("success", 0)
    failed = stats.get("failed", 0)
    ar_yes_count = stats.get("ar_available", 0)
    ar_no_count = stats.get("ar_not_available", 0)
    sr = round((success / total) * 100, 1) if total > 0 else 0
    dist_map = stats.get("savings_distribution", {})

    highest = "N/A"
    most_common = "N/A"
    if dist_map:
        parsed = {}
        for k, v in dist_map.items():
            try:
                parsed[int(k.replace("%", "").strip())] = v
            except ValueError:
                continue
        if parsed:
            highest = f"{max(parsed.keys())}%"
            most_common = f"{max(parsed, key=parsed.get)}%"

    summ = [
        ("Total SKUs Processed", total),
        ("Auto-Replenishment Available", ar_yes_count),
        ("No Auto-Replenishment", ar_no_count),
        ("Highest Offer", highest),
        ("Most Common Offer", most_common),
        ("Success Rate", f"{sr}%"),
        ("Failed Records", failed),
        ("Duration (seconds)", stats.get("duration_sec", 0)),
        ("Throughput (SKUs/sec)", stats.get("skus_per_sec", 0)),
    ]
    for ri, (lbl, val) in enumerate(summ, start=2):
        cl = ws3.cell(row=ri, column=1, value=lbl)
        cl.font = _font(bold=True, size=11)
        cl.alignment = _left()
        cl.border = _thin_border()
        cv = ws3.cell(row=ri, column=2, value=val)
        cv.font = _font(size=11)
        cv.alignment = _center()
        cv.border = _thin_border()
        fl = _fill(_COLORS["row_even"] if (ri - 2) % 2 == 0 else _COLORS["row_odd"])
        cl.fill = fl
        cv.fill = fl

    # ── Sheet 4: Failed SKUs ─────────────────────────────────────────────
    failed_df = df[df["Scrape_Status"].astype(str).str.lower() != "success"]
    if not failed_df.empty:
        ws4 = wb.create_sheet("Failed SKUs")
        ws4.merge_cells("A1:D1")
        b4 = ws4["A1"]
        b4.value = f"Failed SKU Report — {date.today().strftime('%B %d, %Y')}"
        b4.font = _font(bold=True, color="FFFFFF", size=13)
        b4.fill = _fill(_COLORS["fail_bg"])
        b4.alignment = _center()
        ws4.row_dimensions[1].height = 34

        fcols = [("SKU_ID", 16), ("PRODUCT_ID", 16), ("Scrape_Status", 16), ("Failure_Reason", 60)]
        for ci, (cn, w) in enumerate(fcols, start=1):
            c = ws4.cell(row=2, column=ci, value=cn.replace("_", " "))
            c.font = _font(bold=True, color=_COLORS["col_header_fg"])
            c.fill = _fill(_COLORS["col_header_bg"])
            c.alignment = _center()
            c.border = _thin_border()
            ws4.column_dimensions[get_column_letter(ci)].width = w

        for ri, (_, row) in enumerate(failed_df.iterrows(), start=3):
            fl = _fill(_COLORS["row_even"] if (ri - 3) % 2 == 0 else _COLORS["row_odd"])
            for ci, (cn, _) in enumerate(fcols, start=1):
                c = ws4.cell(row=ri, column=ci, value=row.get(cn, ""))
                c.font = _font(size=10)
                c.fill = fl
                c.alignment = _left() if cn == "Failure_Reason" else _center()
                c.border = _thin_border()

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
