# pdf_report.py — Client-facing PDF reports for SKU Validator & Oh Snap Campaign
# Clean, professional output — no internal test/speed metrics.

import io
from datetime import date, datetime
from typing import Dict, List, Optional

import pandas as pd

from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    HRFlowable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
    KeepTogether,
)
from reportlab.lib.colors import Color, HexColor


# ── PALETTE ──────────────────────────────────────────────────────────────────
C_NAVY       = HexColor("#0a0f1e")
C_DARK       = HexColor("#1e293b")
C_BLUE       = HexColor("#3b82f6")
C_GREEN      = HexColor("#16a34a")
C_RED        = HexColor("#dc2626")
C_AMBER      = HexColor("#d97706")
C_VIOLET     = HexColor("#7c3aed")
C_CYAN       = HexColor("#0891b2")
C_INDIGO     = HexColor("#4f46e5")
C_WHITE      = HexColor("#ffffff")
C_LIGHT      = HexColor("#f8fafc")
C_MID        = HexColor("#e2e8f0")
C_SLATE      = HexColor("#64748b")
C_TEXT       = HexColor("#1e293b")
C_ROW_ALT    = HexColor("#f1f5f9")
C_GREEN_ROW  = HexColor("#f0fdf4")
C_RED_ROW    = HexColor("#fff5f5")
C_AMBER_ROW  = HexColor("#fffbeb")


# ── STYLES ────────────────────────────────────────────────────────────────────
S_SECTION = ParagraphStyle(
    "sec", fontName="Helvetica-Bold", fontSize=9,
    textColor=C_TEXT, spaceBefore=8, spaceAfter=3, leading=13,
)
S_BODY = ParagraphStyle(
    "body", fontName="Helvetica", fontSize=8, textColor=C_SLATE, leading=11,
)
S_TH = ParagraphStyle(
    "th", fontName="Helvetica-Bold", fontSize=6.5,
    textColor=C_WHITE, leading=9, alignment=TA_LEFT,
)
S_TD = ParagraphStyle(
    "td", fontName="Helvetica", fontSize=7,
    textColor=C_TEXT, leading=9, alignment=TA_LEFT,
)
S_TD_R = ParagraphStyle(
    "td_r", fontName="Helvetica", fontSize=7,
    textColor=C_TEXT, leading=9, alignment=TA_RIGHT,
)
S_BAND = ParagraphStyle(
    "band", fontName="Helvetica-Bold", fontSize=8,
    textColor=C_WHITE, leading=11, alignment=TA_LEFT,
)
S_KPI_LBL = ParagraphStyle(
    "kl", fontName="Helvetica", fontSize=7,
    textColor=C_SLATE, leading=9, alignment=TA_CENTER,
)


# ── HELPERS ───────────────────────────────────────────────────────────────────
def _money(val) -> str:
    v = str(val or "").strip().lstrip("$").replace(",", "").strip()
    if not v or v in ("nan", "None", ""):
        return "—"
    try:
        return f"${float(v):.2f}"
    except ValueError:
        return f"${v}"


def _safe(val) -> str:
    v = str(val or "").strip()
    return "—" if v in ("", "nan", "None") else v


def _price_color(val: str) -> Color:
    v = (val or "").lower().strip()
    if v == "match":     return C_GREEN
    if v == "not match": return C_RED
    if "no price" in v:  return C_AMBER
    return C_SLATE


def _atb_color(val: str) -> Color:
    v = (val or "").lower().strip()
    if "success"       in v: return C_GREEN
    if "out of stock"  in v: return C_RED
    if "coming soon"   in v: return C_AMBER
    if "app exclusive" in v: return C_VIOLET
    if "store only"    in v: return C_CYAN
    if "rouge"         in v: return HexColor("#db2777")
    if "failed"        in v or "error" in v: return C_RED
    return C_SLATE


def _price_label(val: str) -> str:
    v = (val or "").lower().strip()
    if v == "match":     return "Match"
    if v == "not match": return "Mismatch"
    if "no price" in v:  return "No Price"
    return val or "—"


def _atb_label(val: str) -> str:
    v = (val or "").lower().strip()
    if "success"       in v: return "ATB Success"
    if "coming soon"   in v: return "Coming Soon"
    if "out of stock"  in v: return "Out of Stock"
    if "app exclusive" in v: return "App Exclusive"
    if "store only"    in v: return "Store Only"
    if "rouge"         in v: return "Rouge Exclusive"
    if "skipped"       in v or "price-only" in v: return "Skipped"
    if "failed"        in v or "error" in v: return "Failed"
    return val or "—"


def _row_bg(price_status: str, atb_status: str) -> Color:
    ps = (price_status or "").lower()
    at = (atb_status or "").lower()
    if ps == "match" or "success" in at:                   return C_GREEN_ROW
    if ps == "not match" or "fail" in at or "error" in at: return C_RED_ROW
    if "no price" in ps or "out of stock" in at:           return C_AMBER_ROW
    return C_WHITE


def _get(row, *keys) -> str:
    for k in keys:
        for sfx in ("", "_y", "_x"):
            v = str(row.get(k + sfx, "") or "")
            if v and v not in ("nan", "None"):
                return v
    return ""


# ── PAGE CANVAS ───────────────────────────────────────────────────────────────
class _Canvas:
    def __init__(self, title: str, subtitle: str, right: str, run_dt: str):
        self.title    = title
        self.subtitle = subtitle
        self.right    = right
        self.run_dt   = run_dt

    def draw(self, canvas, doc):
        W, H = landscape(A4)
        canvas.saveState()

        canvas.setFillColor(C_NAVY)
        canvas.rect(0, H - 22 * mm, W, 22 * mm, fill=1, stroke=0)
        canvas.setFillColor(C_BLUE)
        canvas.rect(0, H - 22 * mm, W, 0.8 * mm, fill=1, stroke=0)

        canvas.setFillColor(C_WHITE)
        canvas.setFont("Helvetica-Bold", 12)
        canvas.drawString(12 * mm, H - 9 * mm, self.title)
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(HexColor("#94a3b8"))
        canvas.drawString(12 * mm, H - 16 * mm, self.subtitle)

        canvas.setFont("Helvetica", 7)
        canvas.drawRightString(W - 12 * mm, H - 9 * mm, self.right)
        canvas.drawRightString(W - 12 * mm, H - 16 * mm, f"Generated: {self.run_dt}")

        canvas.setFillColor(C_MID)
        canvas.rect(0, 0, W, 7 * mm, fill=1, stroke=0)
        canvas.setFillColor(C_SLATE)
        canvas.setFont("Helvetica", 6)
        canvas.drawCentredString(W / 2, 2.2 * mm, f"Page {doc.page}  ·  Confidential")

        canvas.restoreState()


# ── SUMMARY KPI BAR ───────────────────────────────────────────────────────────
def _kpi_bar(total: int, matched: int, issues: int, date_label: str) -> Table:
    pct = f"{matched / total * 100:.0f}%" if total else "—"

    def _cell(val, color, label):
        vs = ParagraphStyle("kv", fontName="Helvetica-Bold", fontSize=18,
                            textColor=color, leading=22, alignment=TA_CENTER)
        return [Paragraph(val, vs), Paragraph(label, S_KPI_LBL)]

    data = [[
        _cell(str(total),   C_BLUE,  "TOTAL SKUs"),
        _cell(str(matched), C_GREEN, f"PRICE MATCH  ({pct})"),
        _cell(str(issues),  C_RED,   "ISSUES / MISMATCH"),
        _cell(date_label,   C_INDIGO,"VALIDATION DATE"),
    ]]
    W = 42 * mm
    t = Table(data, colWidths=[W, W, W, W])
    t.setStyle(TableStyle([
        ("BACKGROUND",    (0, 0), (-1, -1), C_LIGHT),
        ("BOX",           (0, 0), (-1, -1), 0.5, C_MID),
        ("INNERGRID",     (0, 0), (-1, -1), 0.5, C_MID),
        ("TOPPADDING",    (0, 0), (-1, -1), 10),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
        ("LEFTPADDING",   (0, 0), (-1, -1), 6),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 6),
        ("VALIGN",        (0, 0), (-1, -1), "MIDDLE"),
    ]))
    return t


# ═══════════════════════════════════════════════════════════════════════════════
# SKU VALIDATOR PDF REPORT
# ═══════════════════════════════════════════════════════════════════════════════

_SKU_COLS = [
    # (header,               df_column,                    width,   right?)
    ("SKU",                  "SKU",                        20*mm,   False),
    ("Locale",               "Locale",                      9*mm,   False),
    ("Expected List Price",  "Expected List Price",         24*mm,   True),
    ("Expected Sale Price",  "Expected Sale Price",         24*mm,   True),
    ("Actual List Price",    "Fetched List Price",          24*mm,   True),
    ("Actual Sale Price",    "Fetched Sale Price",          24*mm,   True),
    ("Price Check",          "Price Match Status",          24*mm,   False),
    ("ATB Status",           "Add to Basket Status",        34*mm,   False),
]


def _sku_table(df: pd.DataFrame) -> Table:
    avail = [(h, c, w, r) for h, c, w, r in _SKU_COLS if c in df.columns]
    headers    = [Paragraph(h, S_TH) for h, _, _, _ in avail]
    col_widths = [w for _, _, w, _ in avail]

    rows = [headers]
    row_styles = []

    for r_idx, (_, row) in enumerate(df.iterrows(), start=1):
        ps = str(row.get("Price Match Status",   "") or "")
        at = str(row.get("Add to Basket Status", "") or "")
        bg = _row_bg(ps, at)

        cells = []
        for _, df_col, _, right in avail:
            raw = str(row.get(df_col, "") or "")
            if raw in ("nan", "None"): raw = ""

            if df_col == "Price Match Status":
                s = ParagraphStyle("p", fontName="Helvetica-Bold", fontSize=6.5,
                                   textColor=_price_color(raw), leading=9)
                cells.append(Paragraph(_price_label(raw), s))
            elif df_col == "Add to Basket Status":
                s = ParagraphStyle("a", fontName="Helvetica-Bold", fontSize=6.5,
                                   textColor=_atb_color(raw), leading=9)
                cells.append(Paragraph(_atb_label(raw), s))
            elif df_col in ("Expected List Price", "Expected Sale Price",
                            "Fetched List Price",  "Fetched Sale Price"):
                cells.append(Paragraph(_money(raw) if raw else "—", S_TD_R))
            elif df_col == "Locale":
                cells.append(Paragraph(raw.upper() or "—", S_TD))
            else:
                cells.append(Paragraph(raw or "—", S_TD))

        rows.append(cells)
        if bg != C_WHITE:
            row_styles.append(("BACKGROUND", (0, r_idx), (-1, r_idx), bg))

    pi = next((i for i, (_, c, _, _) in enumerate(avail) if c == "Price Match Status"), None)
    ai = next((i for i, (_, c, _, _) in enumerate(avail) if c == "Add to Basket Status"), None)

    cmds = [
        ("BACKGROUND",    (0, 0), (-1, 0),  C_DARK),
        ("TOPPADDING",    (0, 0), (-1, 0),  6),
        ("BOTTOMPADDING", (0, 0), (-1, 0),  6),
        ("LINEBELOW",     (0, 0), (-1, 0),  1.2, C_BLUE),
        ("FONTSIZE",      (0, 1), (-1, -1), 7),
        ("TOPPADDING",    (0, 1), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 4),
        ("LEFTPADDING",   (0, 0), (-1, -1), 5),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 5),
        ("VALIGN",        (0, 0), (-1, -1), "MIDDLE"),
        ("ROWBACKGROUNDS",(0, 1), (-1, -1), [C_WHITE, C_ROW_ALT]),
        ("GRID",          (0, 0), (-1, -1), 0.3, C_MID),
    ] + row_styles

    if pi is not None:
        cmds.append(("BACKGROUND", (pi, 0), (pi, 0), HexColor("#1e3a5f")))
    if ai is not None:
        cmds.append(("BACKGROUND", (ai, 0), (ai, 0), HexColor("#2d1a5c")))

    t = Table(rows, colWidths=col_widths, repeatRows=1)
    t.setStyle(TableStyle(cmds))
    return t


def generate_pdf_report(
    df: pd.DataFrame,
    stats: dict,
    locale_label: str = "All Locales",
    company_name: str = "SKU Automation Tool",
    logo_path: Optional[str] = None,
) -> bytes:
    """Generate client-facing SKU Validator PDF report."""
    buf    = io.BytesIO()
    run_dt = datetime.now().strftime("%d %b %Y  %H:%M")
    MARGIN = 12 * mm

    PRICE_COL = "Price Match Status"
    total   = len(df)
    matched = int((df[PRICE_COL] == "Match").sum()) if PRICE_COL in df.columns else 0
    issues  = total - matched

    cv = _Canvas(
        title=company_name,
        subtitle=f"SKU Price & Add-to-Basket Validation Report  ·  {locale_label}",
        right=locale_label,
        run_dt=run_dt,
    )

    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        leftMargin=MARGIN, rightMargin=MARGIN,
        topMargin=26 * mm, bottomMargin=10 * mm,
        title=f"SKU Report — {locale_label}",
    )

    story = []
    story.append(_kpi_bar(total, matched, issues, run_dt[:11]))
    story.append(Spacer(1, 5 * mm))
    story.append(HRFlowable(width="100%", thickness=0.5, color=C_MID))
    story.append(Spacer(1, 3 * mm))
    story.append(Paragraph(f"Validation Results — {total} SKUs  ·  {locale_label}", S_SECTION))
    story.append(Spacer(1, 2 * mm))

    if df.empty:
        story.append(Paragraph("No data available.", S_BODY))
    else:
        story.append(_sku_table(df))

    doc.build(story, onFirstPage=cv.draw, onLaterPages=cv.draw)
    buf.seek(0)
    return buf.getvalue()


# ═══════════════════════════════════════════════════════════════════════════════
# OH SNAP CAMPAIGN PDF REPORT
# ═══════════════════════════════════════════════════════════════════════════════

_SNAP_META = {
    "daily":     ("Daily Deals",     HexColor("#1a56db"), "One-day markdown — active today only"),
    "weekly":    ("Weekly Deals",    HexColor("#7e3af2"), "7-day markdown — active this week"),
    "sc":        ("SC Evergreen",    HexColor("#057a55"), "SC Collection — active full promotion"),
    "evergreen": ("Evergreen Deals", HexColor("#057a55"), "Always-on deal — active entire promotion"),
}

_SNAP_FULL = [
    ("SKU",             18*mm, False),
    ("Brand",           26*mm, False),
    ("SKU Name",        52*mm, False),
    ("Expected Price",  22*mm, True),
    ("Actual Price",    22*mm, True),
    ("Price Match",     22*mm, False),
    ("ATB Status",      28*mm, False),
]
_SNAP_PRICE_ONLY = [
    ("SKU",             18*mm, False),
    ("Brand",           26*mm, False),
    ("SKU Name",        60*mm, False),
    ("Expected Price",  24*mm, True),
    ("Actual Price",    24*mm, True),
    ("Price Match",     26*mm, False),
]
_SNAP_ATB_ONLY = [
    ("SKU",             18*mm, False),
    ("Brand",           26*mm, False),
    ("SKU Name",        70*mm, False),
    ("ATB Status",      36*mm, False),
]


def _snap_mode_cols(atb_mode: str):
    if atb_mode == "price_only": return _SNAP_PRICE_ONLY
    if atb_mode == "atb_only":   return _SNAP_ATB_ONLY
    return _SNAP_FULL


def _snap_section(df, deal_type: str, atb_mode: str) -> List:
    title, color, subtitle = _SNAP_META.get(deal_type, (deal_type.title(), C_BLUE, ""))
    cols      = _snap_mode_cols(atb_mode)
    col_w     = [w for _, w, _ in cols]
    total_w   = sum(col_w)
    count     = len(df) if df is not None and not df.empty else 0

    band = Table(
        [[Paragraph(f"  {title}  ·  {count} SKUs  ·  {subtitle}", S_BAND)]],
        colWidths=[total_w],
    )
    band.setStyle(TableStyle([
        ("BACKGROUND",    (0, 0), (-1, -1), color),
        ("TOPPADDING",    (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING",   (0, 0), (-1, -1), 8),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 8),
    ]))

    if df is None or df.empty:
        empty = Table(
            [[Paragraph("No SKUs for this deal type on the selected date.", S_BODY)]],
            colWidths=[total_w],
        )
        empty.setStyle(TableStyle([
            ("BACKGROUND",    (0, 0), (-1, -1), C_LIGHT),
            ("TOPPADDING",    (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ("LEFTPADDING",   (0, 0), (-1, -1), 10),
        ]))
        return [KeepTogether([band, empty]), Spacer(1, 5 * mm)]

    header = [Paragraph(h, S_TH) for h, _, _ in cols]
    rows   = [header]
    rstyles = []

    for r_idx, (_, row) in enumerate(df.iterrows(), start=1):
        ps = str(row.get("Price Match Status",   "") or "")
        at = str(row.get("Add to Basket Status", "") or "")
        bg = _row_bg(ps, at)
        cells = []
        for col_label, _, _ in cols:
            if col_label == "SKU":
                cells.append(Paragraph(_safe(row.get("SKU", "")), S_TD))
            elif col_label == "Brand":
                cells.append(Paragraph(_safe(_get(row, "Brand")), S_TD))
            elif col_label == "SKU Name":
                cells.append(Paragraph(_safe(_get(row, "SKU Name", "CMS Product Name", "Description")), S_TD))
            elif col_label == "Expected Price":
                cells.append(Paragraph(_money(row.get("Expected Sale Price", "")), S_TD_R))
            elif col_label == "Actual Price":
                cells.append(Paragraph(_money(row.get("Fetched Sale Price", "")), S_TD_R))
            elif col_label == "Price Match":
                s = ParagraphStyle("pm", fontName="Helvetica-Bold", fontSize=6.5,
                                   textColor=_price_color(ps), leading=9)
                cells.append(Paragraph(_price_label(ps), s))
            elif col_label == "ATB Status":
                s = ParagraphStyle("am", fontName="Helvetica-Bold", fontSize=6.5,
                                   textColor=_atb_color(at), leading=9)
                cells.append(Paragraph(_atb_label(at), s))
            else:
                cells.append(Paragraph("—", S_TD))
        rows.append(cells)
        if bg != C_WHITE:
            rstyles.append(("BACKGROUND", (0, r_idx), (-1, r_idx), bg))

    cmds = [
        ("BACKGROUND",    (0, 0), (-1, 0),  C_DARK),
        ("TOPPADDING",    (0, 0), (-1, 0),  5),
        ("BOTTOMPADDING", (0, 0), (-1, 0),  5),
        ("LINEBELOW",     (0, 0), (-1, 0),  1.2, color),
        ("FONTSIZE",      (0, 1), (-1, -1), 7),
        ("TOPPADDING",    (0, 1), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 4),
        ("LEFTPADDING",   (0, 0), (-1, -1), 5),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 5),
        ("VALIGN",        (0, 0), (-1, -1), "MIDDLE"),
        ("ROWBACKGROUNDS",(0, 1), (-1, -1), [C_WHITE, C_ROW_ALT]),
        ("GRID",          (0, 0), (-1, -1), 0.3, C_MID),
    ] + rstyles

    tbl = Table(rows, colWidths=col_w, repeatRows=1)
    tbl.setStyle(TableStyle(cmds))
    return [KeepTogether([band]), tbl, Spacer(1, 7 * mm)]


def generate_oh_snap_pdf_report(
    results_by_type: Dict[str, pd.DataFrame],
    selected_date: date,
    atb_mode: str = "full",
    stats: Optional[dict] = None,
    company_name: str = "Campaign Validator",
    promo_start: Optional[date] = None,
    promo_end: Optional[date] = None,
) -> bytes:
    """Generate client-facing Campaign PDF report (formerly Oh Snap specific)."""
    if stats is None:
        stats = {}

    buf    = io.BytesIO()
    run_dt = datetime.now().strftime("%d %b %Y  %H:%M")
    MARGIN = 12 * mm

    all_dfs  = [df for df in results_by_type.values() if not df.empty]
    combined = pd.concat(all_dfs, ignore_index=True) if all_dfs else pd.DataFrame()
    total    = len(combined)

    PRICE_COL = "Price Match Status"
    matched = int((combined[PRICE_COL] == "Match").sum()) if PRICE_COL in combined.columns and atb_mode != "atb_only" else 0
    issues  = total - matched if atb_mode != "atb_only" else 0

    mode_label = {
        "full":       "Price + ATB Check",
        "price_only": "Price Check Only",
        "atb_only":   "ATB Check Only",
    }.get(atb_mode, atb_mode)

    # Build dynamic promo date string — avoid hardcoded campaign dates
    if promo_start and promo_end:
        promo_str = f"{promo_start.strftime('%b %d')} – {promo_end.strftime('%b %d, %Y')}"
    else:
        promo_str = "All Dates"

    cv = _Canvas(
        title=f"{company_name} — Site Validation Report",
        subtitle=f"Promotion: {promo_str}  ·  Date: {selected_date.strftime('%B %d, %Y')}  ·  {mode_label}",
        right=selected_date.strftime("%B %d, %Y"),
        run_dt=run_dt,
    )

    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        leftMargin=MARGIN, rightMargin=MARGIN,
        topMargin=26 * mm, bottomMargin=10 * mm,
        title=f"Campaign Report — {selected_date.strftime('%b %d, %Y')}",
    )

    story = []
    story.append(_kpi_bar(total, matched, issues, selected_date.strftime("%b %d, %Y")))
    story.append(Spacer(1, 5 * mm))
    story.append(HRFlowable(width="100%", thickness=0.5, color=C_MID))
    story.append(Spacer(1, 4 * mm))

    # Render all deal types present in results (not hardcoded to daily/weekly/sc)
    # Render known types first in order, then any extras
    _KNOWN_ORDER = ["daily", "weekly", "evergreen", "sc"]
    ordered = [dt for dt in _KNOWN_ORDER if dt in results_by_type]
    extras  = [dt for dt in results_by_type if dt not in _KNOWN_ORDER]
    for deal_type in ordered + extras:
        story.extend(_snap_section(results_by_type.get(deal_type), deal_type, atb_mode))

    doc.build(story, onFirstPage=cv.draw, onLaterPages=cv.draw)
    buf.seek(0)
    return buf.getvalue()