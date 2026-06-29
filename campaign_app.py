"""
campaign_app.py  —  Generic Campaign Validator
===============================================
Replaces oh_snap_app.py.  Works for ANY promotion Excel file.

Auto-detects on upload:
  • Campaign name         (from filename / sheet names)
  • Promo date range      (from DAY X / WEEK X section headers)
  • Available deal types  (daily / weekly / evergreen / any)
  • Column positions      (from header row keywords)
  • Evergreen sheet       (by sheet name keywords)

render_campaign_page() is the public entry point — called from app.py.
render_oh_snap_page()  is kept as a backward-compat alias.
"""

import io
import time
import threading as _threading
from html import escape as _esc
from datetime import date, timedelta
from typing import Optional
import pandas as pd
import streamlit as st
import streamlit.components.v1 as _st_components

from campaign_parser import (        # type: ignore
    detect_campaign_info,
    parse_campaign_for_date,
    parse_campaign_all_dates,
    build_automation_df,
    CampaignInfo,
)
from campaign_output import generate_campaign_excel  # type: ignore
from price_csv_generator import (    # type: ignore
    generate_markdown_csv,
    generate_markup_csv,
    should_generate_markup,
)


# ─────────────────────────────────────────────────────────────────────────────
# Price-match numeric correction
# (fixes "17.0" != "$17.00" false mismatch from sku_engine string comparison)
# ─────────────────────────────────────────────────────────────────────────────

def _parse_price(val) -> Optional[float]:
    v = str(val or "").strip().lstrip("$").replace(",", "").strip()
    if not v or v in ("nan", "None", "N/A", "—", ""):
        return None
    try:
        return round(float(v), 2)
    except ValueError:
        return None


def _fix_price_match(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return df
    exp_sale_col, got_sale_col = "Expected Sale Price", "Fetched Sale Price"
    exp_list_col, got_list_col = "Expected List Price", "Fetched List Price"
    stat_col = "Price Match Status"
    # Need at least the sale price columns to do anything
    if exp_sale_col not in df.columns or got_sale_col not in df.columns:
        return df
    df = df.copy()
    if stat_col not in df.columns:
        df[stat_col] = ""

    def _to_float(s: pd.Series) -> pd.Series:
        cleaned = (s.astype(str).str.strip().str.lstrip("$")
                   .str.replace(",", "", regex=False).str.strip())
        cleaned = cleaned.where(~cleaned.isin(["", "nan", "None", "N/A", "—"]), other=None)
        return pd.to_numeric(cleaned, errors="coerce").round(2)

    exp_sale_f = _to_float(df[exp_sale_col])
    got_sale_f = _to_float(df[got_sale_col])
    sale_both  = exp_sale_f.notna() & got_sale_f.notna()
    # Use tolerance-based comparison (1 cent) to avoid IEEE 754 false mismatches
    sale_match = sale_both & ((exp_sale_f - got_sale_f).abs() < 0.011)

    # Also compare list prices when both columns are present
    has_list = (exp_list_col in df.columns and got_list_col in df.columns)
    if has_list:
        exp_list_f = _to_float(df[exp_list_col])
        got_list_f = _to_float(df[got_list_col])
        list_both  = exp_list_f.notna() & got_list_f.notna()
        list_match = list_both & ((exp_list_f - got_list_f).abs() < 0.011)

        # When PDP shows only one price (fetched list == fetched sale),
        # it means the site is displaying the sale price alone.
        # In that case, sale match alone is sufficient.
        single_price_on_pdp = (
            got_list_f.notna() & got_sale_f.notna()
            & ((got_list_f - got_sale_f).abs() < 0.011)
        )

        # Both prices must match when both are available;
        # if list prices are missing OR PDP shows a single price, sale-only is enough
        full_match = sale_match & (list_match | ~list_both | single_price_on_pdp)
        both = sale_both
    else:
        full_match = sale_match
        both = sale_both

    correct = pd.Series("Not Match", index=df.index)
    correct[full_match] = "Match"
    df.loc[both, stat_col] = correct[both]
    return df


def _get_skus_for_date(cached: dict, sel_date: date, campaign_info: "CampaignInfo") -> dict:
    """
    O(1) date lookup against the pre-built all-dates cache produced by
    parse_campaign_all_dates().  No file I/O — pure dict access.
    """
    promo_start = cached.get("_promo_start") or campaign_info.promo_start
    promo_end   = cached.get("_promo_end")   or campaign_info.promo_end
    day_data    = cached["_by_date"].get(sel_date, {})
    result = {
        "daily":     list(day_data.get("daily",   [])),
        "weekly":    list(day_data.get("weekly",  [])),
        "evergreen": list(cached["_evergreen"]) if promo_start <= sel_date <= promo_end else [],
    }
    return result


# ─────────────────────────────────────────────────────────────────────────────
# CSS
# ─────────────────────────────────────────────────────────────────────────────

_CSS = """
<style>
.camp-hero {
    background:linear-gradient(135deg,#0f172a 0%,#1e1b4b 50%,#0f172a 100%);
    border:1px solid #312e81; border-radius:16px;
    padding:24px 28px; margin-bottom:20px; position:relative; overflow:hidden;
}
.camp-hero::before {
    content:'📅'; position:absolute; right:24px; top:50%;
    transform:translateY(-50%); font-size:3rem; opacity:.15;
}
.camp-title  { font-size:1.5rem; font-weight:800; color:#e0e7ff; margin:0 0 4px; }
.camp-sub    { font-size:.85rem; color:#818cf8; margin:0; }
.camp-dates  { font-size:.78rem; color:#6366f1; margin-top:8px; }
.camp-name   { font-size:.9rem; color:#a5b4fc; font-weight:600; margin-top:4px; }
.deal-pill {
    display:inline-flex; align-items:center; gap:5px; padding:4px 12px;
    border-radius:999px; font-size:.73rem; font-weight:700; letter-spacing:.03em;
    margin-right:6px; border:1px solid transparent;
}
.pill-daily     { background:rgba(26,86,219,.15);  color:#3b82f6;  border-color:rgba(26,86,219,.4); }
.pill-weekly    { background:rgba(126,58,242,.15); color:#a78bfa;  border-color:rgba(126,58,242,.4); }
.pill-evergreen { background:rgba(5,122,85,.15);   color:#10b981;  border-color:rgba(5,122,85,.4); }
.pill-other     { background:rgba(180,83,9,.15);   color:#f59e0b;  border-color:rgba(180,83,9,.4); }
.sku-ticker {
    display:flex; align-items:center; gap:10px;
    background:rgba(99,102,241,.08); border:1px solid rgba(99,102,241,.25);
    border-radius:10px; padding:10px 14px; margin:6px 0 10px; font-size:.82rem;
}
.sku-ticker-dot {
    width:9px; height:9px; border-radius:50%; background:#818cf8; flex-shrink:0;
    animation:pulse-dot 1.2s ease-in-out infinite;
}
@keyframes pulse-dot {0%,100%{opacity:1;transform:scale(1);}50%{opacity:.4;transform:scale(.7);}}
.sku-ticker-label { color:#9ca3af; white-space:nowrap; }
.sku-ticker-value { color:#e2e8f0; font-family:"SF Mono","Fira Code",monospace;
    font-weight:600; overflow:hidden; text-overflow:ellipsis; max-width:220px; }
.sku-ticker-pct  { color:#818cf8; font-weight:700; margin-left:auto; white-space:nowrap; }
.sku-ticker-done { border-color:rgba(34,197,94,.3); background:rgba(34,197,94,.06); }
.sku-ticker-done .sku-ticker-dot { background:#22c55e; animation:none; }
</style>
"""

_IFRAME_CSS = """
<style>
body{margin:0;padding:4px;background:#05060a;color:#d1d5db;
 font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text",system-ui,sans-serif;font-size:.82rem;}
table{border-collapse:collapse;width:100%;font-size:.82rem;}
thead tr{background:#0f172a;}
th,td{border:1px solid #1e293b;padding:7px 11px;white-space:nowrap;}
tbody tr:nth-child(even){background:#020617;}
tbody tr:nth-child(odd){background:#030712;}
th{color:#e2e8f0;font-weight:700;} td{color:#cbd5e1;}
a{color:#60a5fa;text-decoration:none;} a:hover{text-decoration:underline;}
.sb{display:inline-flex;align-items:center;gap:4px;padding:3px 9px;border-radius:999px;
 font-size:.71rem;font-weight:600;white-space:nowrap;border:1px solid transparent;}
.sb-match   {background:rgba(34,197,94,.18);color:#22c55e;border-color:rgba(34,197,94,.35);}
.sb-nomatch {background:rgba(239,68,68,.18);color:#ef4444;border-color:rgba(239,68,68,.35);}
.sb-noprice {background:rgba(250,204,21,.18);color:#facc15;border-color:rgba(250,204,21,.35);}
.sb-atbok   {background:rgba(34,197,94,.15);color:#22c55e;border-color:rgba(34,197,94,.3);}
.sb-oos     {background:rgba(239,68,68,.15);color:#ef4444;border-color:rgba(239,68,68,.3);}
.sb-soon    {background:rgba(250,204,21,.15);color:#facc15;border-color:rgba(250,204,21,.3);}
.sb-app     {background:rgba(167,139,250,.15);color:#a78bfa;border-color:rgba(167,139,250,.3);}
.sb-store   {background:rgba(56,189,248,.15);color:#38bdf8;border-color:rgba(56,189,248,.3);}
.sb-rouge   {background:rgba(244,114,182,.15);color:#f472b6;border-color:rgba(244,114,182,.3);}
.sb-skip    {background:rgba(148,163,184,.12);color:#9ca3af;border-color:rgba(148,163,184,.2);}
.sb-fail    {background:rgba(239,68,68,.15);color:#ef4444;border-color:rgba(239,68,68,.3);}
.sb-na      {background:rgba(148,163,184,.1);color:#9ca3af;border-color:rgba(148,163,184,.15);}
tr.row-match td{background:rgba(34,197,94,.06)!important;}
tr.row-fail  td{background:rgba(239,68,68,.06)!important;}
tr.row-warn  td{background:rgba(250,204,21,.06)!important;}
</style>
"""

# ─────────────────────────────────────────────────────────────────────────────
# Badge helpers
# ─────────────────────────────────────────────────────────────────────────────

def _price_badge(val: str) -> str:
    low = (val or "").lower().strip()
    if low == "match":      return "<span class='sb sb-match'>✅ Match</span>"
    if low == "not match":  return "<span class='sb sb-nomatch'>❌ Not Match</span>"
    if "no price" in low:   return "<span class='sb sb-noprice'>⚠️ No Price</span>"
    return "<span class='sb sb-na'>—</span>"


def _atb_badge(val: str) -> str:
    low = (val or "").lower().strip()
    if "success"                    in low: return "<span class='sb sb-atbok'>✅ ATB OK</span>"
    if "rouge exclusive"            in low: return "<span class='sb sb-rouge'>💄 Rouge</span>"
    if "out of stock (coming soon)" in low: return "<span class='sb sb-soon'>🕐 Coming Soon</span>"
    if "out of stock"               in low: return "<span class='sb sb-oos'>🚫 OOS</span>"
    if "app exclusive"              in low: return "<span class='sb sb-app'>📱 App Only</span>"
    if "store only"                 in low: return "<span class='sb sb-store'>🏪 Store Only</span>"
    if "skipped" in low or "price-only" in low: return "<span class='sb sb-skip'>⏭ Skipped</span>"
    if "failed"  in low or "error"  in low or "disabled" in low:
        return "<span class='sb sb-fail'>❌ Failed</span>"
    return "<span class='sb sb-na'>—</span>"


def _row_class(ps: str, at: str) -> str:
    p, a = (ps or "").lower(), (at or "").lower()
    if p == "match"    or "success" in a:                 return "row-match"
    if p == "not match" or "fail"   in a or "error" in a: return "row-fail"
    if "no price" in p or "out of stock" in a:             return "row-warn"
    return ""


def _money(val) -> str:
    v = str(val or "").strip()
    # Return em-dash for any empty / missing / sentinel value,
    # including the "N/A" strings written by sku_engine when a price
    # cannot be fetched.  Without this check the bare except below
    # would produce "$N/A" instead of "—".
    _SENTINELS = {"", "nan", "None", "N/A", "N/A (ATB-only)", "—", "-"}
    if not v or v in _SENTINELS:
        return "—"
    v = v.lstrip("$").strip()
    if not v or v in _SENTINELS:   # re-check after stripping $
        return "—"
    try:
        return f"${float(v):.2f}"
    except ValueError:
        return "—"                  # unrecognised format → dash, never "$???"


def _get_col(row, *keys) -> str:
    for k in keys:
        for suffix in ("", "_y", "_x"):
            v = str(row.get(k + suffix, "") or "")
            if v and v not in ("nan", "None"):
                return v
    return ""


# ─────────────────────────────────────────────────────────────────────────────
# Table builder
# ─────────────────────────────────────────────────────────────────────────────

def _build_table(df: pd.DataFrame, atb_mode: str) -> str:
    if df is None or df.empty:
        return "<p style='color:#6b7280;font-size:.82rem;padding:8px'>No SKUs for this section.</p>"

    show_price = atb_mode != "atb_only"
    show_atb   = atb_mode != "price_only"

    headers = ["SKU ID", "SKU Name"]
    if show_price: headers += ["Expected Sale Price", "Actual Sale Price", "Price Match"]
    if show_atb:   headers.append("ATB Status")
    headers += ["Overall", "Product URL"]

    head_html = "".join(f"<th>{h}</th>" for h in headers)
    rows_html = []

    for _, row in df.iterrows():
        ps  = str(row.get("Price Match Status",   "") or "")
        at  = str(row.get("Add to Basket Status", "") or "")
        rc  = _row_class(ps, at)
        url = str(row.get("Product URL", "") or "")

        cells = [
            f"<td>{_esc(str(row.get('SKU', '')))}</td>",
            f"<td>{_esc(_get_col(row, 'SKU Name', 'CMS Product Name', 'Description'))}</td>",
        ]
        if show_price:
            cells += [
                f"<td>{_money(row.get('Expected Sale Price'))}</td>",
                f"<td>{_money(row.get('Fetched Sale Price'))}</td>",
                f"<td>{_price_badge(ps)}</td>",
            ]
        if show_atb:
            cells.append(f"<td>{_atb_badge(at)}</td>")

        # Overall badge
        p_ok = ps == "Match"
        a_ok = "success" in (at or "").lower()
        if atb_mode == "price_only":
            overall = _price_badge(ps)
        elif atb_mode == "atb_only":
            overall = _atb_badge(at)
        elif p_ok and a_ok:
            overall = "<span class='sb sb-match'>✅ Both OK</span>"
        elif p_ok:
            overall = "<span class='sb sb-noprice'>⚠️ Price OK</span>"
        elif a_ok:
            overall = "<span class='sb sb-noprice'>⚠️ ATB OK</span>"
        else:
            overall = "<span class='sb sb-fail'>❌ Failed</span>"

        url_td = f'<a href="{_esc(url, quote=True)}" target="_blank">Open ↗</a>' if url.startswith("http") else "—"
        cells += [f"<td>{overall}</td>", f"<td>{url_td}</td>"]

        rows_html.append(f"<tr class='{rc}'>{''.join(cells)}</tr>")

    return (
        "<div style='overflow-x:auto'><table>"
        f"<thead><tr>{head_html}</tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody>"
        "</table></div>"
    )


def _render_iframe(df: pd.DataFrame, atb_mode: str) -> None:
    if df is None or df.empty:
        st.caption("No SKUs match the current filters.")
        return
    html = _IFRAME_CSS + _build_table(df, atb_mode)
    _st_components.html(html, height=min(700, max(160, 58 + len(df) * 38)), scrolling=True)


def _kpi_metrics(df: pd.DataFrame, atb_mode: str) -> None:
    if df is None or df.empty:
        return
    total = len(df)
    prc = df.get("Price Match Status",   pd.Series([""] * total)).fillna("")
    atb = df.get("Add to Basket Status", pd.Series([""] * total)).fillna("")

    kpis = [("📦 Total", str(total))]
    if atb_mode != "atb_only":
        kpis += [("✅ Price Match", str((prc == "Match").sum())),
                 ("❌ Mismatch",   str((prc == "Not Match").sum()))]
    if atb_mode != "price_only":
        kpis += [("✅ ATB OK",  str(atb.str.contains("success",      case=False, na=False).sum())),
                 ("🚫 OOS",     str(atb.str.contains("out of stock", case=False, na=False).sum()))]

    for col, (label, value) in zip(st.columns(len(kpis)), kpis):
        col.metric(label=label, value=value)


def _apply_filters(df: pd.DataFrame, price_filter: str, atb_filter: str) -> pd.DataFrame:
    if df is None or df.empty:
        return df
    mask = pd.Series(True, index=df.index)
    if price_filter != "All" and "Price Match Status" in df.columns:
        mask &= (df["Price Match Status"] == price_filter)
    if "Add to Basket Status" in df.columns:
        atb = df["Add to Basket Status"]
        if atb_filter == "ATB Success":
            mask &= atb.str.contains("success", case=False, na=False)
        elif atb_filter == "Out of Stock":
            mask &= atb.str.contains("out of stock", case=False, na=False)
        elif atb_filter == "Failures Only":
            mask &= ~atb.str.contains(r"success|skipped|price-only|n/a",
                                      case=False, na=False, regex=True)
    return df if mask.all() else df[mask].reset_index(drop=True)


# ─────────────────────────────────────────────────────────────────────────────
# Deal-type pill helper
# ─────────────────────────────────────────────────────────────────────────────

_PILL_CLASS = {
    "daily": "pill-daily", "weekly": "pill-weekly",
    "evergreen": "pill-evergreen", "sc": "pill-evergreen",
}
_PILL_ICON = {"daily": "🔵", "weekly": "🟣", "evergreen": "🟢", "sc": "🟢"}

def _pill(deal_type: str, count: int) -> str:
    cls  = _PILL_CLASS.get(deal_type, "pill-other")
    icon = _PILL_ICON.get(deal_type, "🟡")
    label = deal_type.replace("_", " ").title()
    return f"<span class='deal-pill {cls}'>{icon} {label}: {count}</span>"


# ─────────────────────────────────────────────────────────────────────────────
# Main render function
# ─────────────────────────────────────────────────────────────────────────────

def render_campaign_page() -> None:
    st.markdown(_CSS, unsafe_allow_html=True)

    # ── Session state defaults ────────────────────────────────────────────
    _ss_defaults = {
        "camp_results":        None,
        "camp_stats":          {},
        "camp_sel_date":       date.today(),
        "camp_atb_mode":       "full",
        "camp_processing":     False,
        "camp_skus_by_type":   None,
        "camp_info":           None,
        "camp_parse_key":      None,
        "camp_info_key":       None,
        "camp_all_parsed":     None,   # full date-indexed cache (fast path)
        "camp_all_key":        None,   # cache key: name+size (no date)
        "camp_excel_bytes":    None,
        "camp_excel_key":      None,
        "camp_pdf_bytes":      None,
        "camp_pdf_key":        None,
        "camp_just_completed": None,
    }
    for k, v in _ss_defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v

    # ── Upload + Settings ─────────────────────────────────────────────────
    ctrl_left, ctrl_right = st.columns([3, 2])

    with ctrl_left:
        st.subheader("📁 Upload Assortment File")
        uploaded = st.file_uploader(
            "Campaign assortment Excel",
            type=["xlsx", "xls"],
            key="camp_upload",
            label_visibility="collapsed",
        )
        if uploaded:
            st.success(f"✅ **{uploaded.name}**", icon="📄")
        else:
            st.info("Upload any campaign assortment Excel file to get started.")

    # ── Auto-detect campaign info ─────────────────────────────────────────
    campaign_info: Optional[CampaignInfo] = None

    if uploaded:
        _info_key = f"info_{uploaded.name}_{uploaded.size}"
        if st.session_state.get("camp_info_key") != _info_key:
            try:
                uploaded.seek(0)
                campaign_info = detect_campaign_info(uploaded, filename=uploaded.name)
                st.session_state["camp_info"]     = campaign_info
                st.session_state["camp_info_key"] = _info_key
                # Reset date picker to detected start
                st.session_state["camp_sel_date"] = campaign_info.promo_start
            except Exception as e:
                st.error(f"Could not read campaign info: {e}")
        else:
            campaign_info = st.session_state["camp_info"]

    # ── Hero banner — shows detected campaign info ────────────────────────
    if campaign_info:
        date_range_str = (
            f"{campaign_info.promo_start.strftime('%b')} {campaign_info.promo_start.day} – "
            f"{campaign_info.promo_end.strftime('%b')} {campaign_info.promo_end.day}, {campaign_info.promo_end.year}"
        )
        types_display = " &nbsp;|&nbsp; ".join(
            dt.title() for dt in campaign_info.deal_types
        )
        st.markdown(f"""
        <div class='camp-hero'>
          <p class='camp-title'>📅 Campaign Validator</p>
          <p class='camp-name'>🏷️ {_esc(campaign_info.name)}</p>
          <p class='camp-sub'>Auto-detected &nbsp;·&nbsp; Deal types: {types_display}</p>
          <p class='camp-dates'>🗓 Promotion: {date_range_str}
            &nbsp;|&nbsp; Sheets: <em>{_esc(campaign_info.sheet_assortment)}</em>
            {"&nbsp;+&nbsp;<em>" + _esc(campaign_info.sheet_evergreen) + "</em>" if campaign_info.sheet_evergreen else ""}
          </p>
        </div>""", unsafe_allow_html=True)
    else:
        st.markdown("""
        <div class='camp-hero'>
          <p class='camp-title'>📅 Campaign Validator</p>
          <p class='camp-sub'>Upload an assortment Excel — dates, columns, and deal types are detected automatically.</p>
        </div>""", unsafe_allow_html=True)

    # ── Date picker + check type (driven by detected dates) ───────────────
    with ctrl_right:
        st.subheader("⚙️ Settings")

        min_date = campaign_info.promo_start if campaign_info else date.today()
        max_date = campaign_info.promo_end   if campaign_info else date.today() + timedelta(days=365)

        # Clamp session state date to valid range (prevents crash if cached
        # date from a previous campaign falls outside current min/max bounds)
        _raw_date = st.session_state["camp_sel_date"]
        _clamped  = max(min_date, min(max_date, _raw_date))
        if _clamped != _raw_date:
            st.session_state["camp_sel_date"] = _clamped

        sel_date = st.date_input(
            "📅 Validation date",
            value=st.session_state["camp_sel_date"],
            min_value=min_date,
            max_value=max_date,
            format="MM/DD/YYYY",
            key="camp_date",
        )
        check_type = st.radio(
            "Check type",
            ["Price + ATB", "Price Only", "ATB Only"],
            horizontal=True,
            key="camp_check_type",
        )
        atb_mode = {
            "Price + ATB": "full",
            "Price Only":  "price_only",
            "ATB Only":    "atb_only",
        }[check_type]

    # ── Parse & preview ───────────────────────────────────────────────────
    skus_by_type = None
    total_count  = 0

    if uploaded and sel_date and campaign_info:
        _all_key = f"all_{uploaded.name}_{uploaded.size}"
        try:
            # ── Step 1: read the Excel file ONCE per upload ────────────────
            # cache key is name+size only (no date) so this runs once even
            # when the user changes the date picker many times.
            if st.session_state.get("camp_all_key") != _all_key:
                uploaded.seek(0)
                all_parsed = parse_campaign_all_dates(
                    uploaded,
                    campaign_info=campaign_info,
                    filename=uploaded.name,
                )
                st.session_state["camp_all_parsed"] = all_parsed
                st.session_state["camp_all_key"]    = _all_key
                # invalidate any stale per-date slice
                st.session_state["camp_parse_key"]    = None
                st.session_state["camp_skus_by_type"] = None
            else:
                all_parsed = st.session_state["camp_all_parsed"]

            # ── Step 2: date-specific slice — O(1) dict lookup, no I/O ────
            _parse_key = f"parsed_{uploaded.name}_{uploaded.size}_{sel_date}"
            if st.session_state.get("camp_parse_key") != _parse_key:
                if all_parsed.get("_fast"):
                    # Fast path: pure in-memory lookup
                    skus_by_type = _get_skus_for_date(all_parsed, sel_date, campaign_info)
                else:
                    # Fallback for files with unnamed sections (no DAY X / WEEK X headers)
                    uploaded.seek(0)
                    skus_by_type = parse_campaign_for_date(
                        uploaded, sel_date,
                        campaign_info=campaign_info,
                        filename=uploaded.name,
                    )
                st.session_state["camp_skus_by_type"] = skus_by_type
                st.session_state["camp_parse_key"]    = _parse_key
            else:
                skus_by_type = st.session_state["camp_skus_by_type"]

            # SKU count pills
            pills_html = ""
            for dt, rows in skus_by_type.items():
                total_count += len(rows)
                pills_html  += _pill(dt, len(rows))

            st.markdown("---")
            st.markdown(
                f"**SKUs for {sel_date.strftime('%B %d, %Y')}:** &nbsp;"
                f"{pills_html}&nbsp;→&nbsp;<b>{total_count} total</b>",
                unsafe_allow_html=True,
            )

            with st.expander("👁 Preview SKU lists", expanded=False):
                tab_labels = [
                    f"{dt.title()} ({len(rows)})"
                    for dt, rows in skus_by_type.items()
                ]
                for tab, (dt, rows) in zip(st.tabs(tab_labels), skus_by_type.items()):
                    with tab:
                        if rows:
                            preview_cols = ["SKU", "Brand", "SKU Name",
                                           "Expected List Price", "Expected Sale Price"]
                            _pf = pd.DataFrame(rows)
                            st.dataframe(
                                _pf[[c for c in preview_cols if c in _pf.columns]],
                                use_container_width=True,
                            )
                        else:
                            st.caption("No SKUs for this deal type on the selected date.")

        except Exception as e:
            st.error(f"Failed to parse assortment file: {e}")
            skus_by_type = None

    # ── Run button ────────────────────────────────────────────────────────
    st.markdown("---")
    run_col, info_col = st.columns([2, 3])
    with run_col:
        can_run = (uploaded is not None
                   and skus_by_type is not None
                   and total_count > 0)
        run_btn = st.button(
            "▶ Run Validation",
            type="primary",
            disabled=(not can_run) or st.session_state["camp_processing"],
            use_container_width=True,
        )
    with info_col:
        if not can_run:
            st.caption("Upload the assortment file and select a date to enable.")
        else:
            st.caption(
                f"Will validate **{total_count} SKUs** for "
                f"**{sel_date.strftime('%B %d, %Y')}** in **{check_type}** mode."
            )

    # ── Launch automation in background thread ───────────────────────────
    if run_btn and can_run:
        st.session_state["camp_processing"] = True
        st.session_state["camp_results"]    = None

        from sku_engine import run_sku_automation  # type: ignore

        if skus_by_type is None:
            st.warning("No SKU data available.", icon="⚠️")
            st.session_state["camp_processing"] = False
            st.stop()
        df_input = build_automation_df(skus_by_type)

        if df_input.empty:
            st.warning("No SKUs found for the selected date.", icon="⚠️")
            st.session_state["camp_processing"] = False
        else:
            _stop_evt = _threading.Event()
            _prog = {
                "main_current": 0, "main_total": len(df_input),
                "main_sku": "",
                "retry_current": 0, "retry_total": 0, "retry_sku": "",
                "phase": "init", "phase_detail": 0,
                "result": None, "stats": None, "error": None,
            }
            st.session_state["camp_stop_event"] = _stop_evt
            st.session_state["camp_progress"]   = _prog
            st.session_state["camp_start_time"] = time.time()
            st.session_state["camp_ema_eta"]   = None  # Reset EMA for new run

            _input_copy = df_input.copy()
            _atb_copy   = atb_mode
            _sel_date   = sel_date

            def _main_cb(current, total, sku=""):
                _prog["main_current"] = current
                _prog["main_total"]   = total
                _prog["main_sku"]     = sku
                if _prog["phase"] == "init":
                    _prog["phase"] = "main"

            def _retry_cb(current, total, sku=""):
                _prog["retry_current"] = current
                _prog["retry_total"]   = total
                _prog["retry_sku"]     = sku
                _prog["phase"]         = "retry"

            def _status_cb(phase, detail=0):
                _prog["phase"]        = phase
                _prog["phase_detail"] = detail

            def _run():
                try:
                    result_df, stats = run_sku_automation(
                        _input_copy, atb_mode=_atb_copy,
                        main_progress_cb=_main_cb,
                        retry_progress_cb=_retry_cb,
                        status_cb=_status_cb,
                        stop_event=_stop_evt,
                    )

                    # Merge metadata (Deal Type, Brand, SKU Name)
                    if "Deal Type" in result_df.columns:
                        result_df = result_df.drop(columns=["Deal Type"])
                    meta_cols = [c for c in ["SKU", "Deal Type", "SKU Name", "Brand",
                                             "End Date", "MD Release"]
                                 if c in _input_copy.columns]
                    meta = _input_copy[meta_cols].drop_duplicates(subset=["SKU"])
                    result_df = result_df.merge(meta, on="SKU", how="left")

                    # Resolve pandas _x/_y suffixes
                    for col in ["SKU Name", "Brand"]:
                        col_x, col_y = col + "_x", col + "_y"
                        if col_y in result_df.columns:
                            result_df[col] = result_df[col_y].where(
                                result_df[col_y].notna() & (result_df[col_y] != ""),
                                result_df.get(col_x, ""),
                            )
                            result_df = result_df.drop(
                                columns=[c for c in [col_x, col_y] if c in result_df.columns]
                            )
                        elif col_x in result_df.columns:
                            result_df = result_df.rename(columns={col_x: col})

                    # Fix price match numeric comparison
                    result_df = _fix_price_match(result_df)

                    # Split by deal type
                    deal_types_found = result_df["Deal Type"].dropna().unique().tolist() \
                        if "Deal Type" in result_df.columns else []
                    camp_results = {
                        dt: result_df[result_df["Deal Type"] == dt].reset_index(drop=True)
                        for dt in deal_types_found
                    }

                    _prog["result"]     = camp_results
                    _prog["stats"]      = stats
                    _prog["_sel_date"]  = _sel_date
                    _prog["_atb_mode"]  = _atb_copy
                    _prog["phase"]      = "done"
                except Exception as e:
                    _prog["error"] = str(e)
                    _prog["phase"] = "error"

            _t = _threading.Thread(target=_run, daemon=True)
            _t.start()
            st.session_state["camp_thread"] = _t
            time.sleep(0.3)
            st.rerun()

    # ── Create stable placeholders BEFORE fragment (prevents flickering) ───
    # NOTE: Only *display* elements (markdown, progress) can be placed in
    # outside containers and updated from within a fragment.
    # Interactive widgets (buttons, inputs) MUST be rendered directly inside
    # the fragment — never via st.empty() placeholders created outside it.
    # That is why _stop_ph is intentionally absent here.
    if st.session_state.get("camp_processing"):
        # Create all display-only placeholders once, reused every second
        _eta_ph        = st.empty()
        _elapsed_ph    = st.empty()
        _throughput_ph = st.empty()
        _ticker_main   = st.empty()
        _ticker_retry  = st.empty()
        _main_bar      = st.progress(0, text="")
        _retry_bar     = st.progress(0, text="")

        # Store in session state so fragment can access them
        st.session_state["_camp_eta_ph"]        = _eta_ph
        st.session_state["_camp_elapsed_ph"]    = _elapsed_ph
        st.session_state["_camp_throughput_ph"] = _throughput_ph
        st.session_state["_camp_ticker_main"]   = _ticker_main
        st.session_state["_camp_ticker_retry"]  = _ticker_retry
        st.session_state["_camp_main_bar"]      = _main_bar
        st.session_state["_camp_retry_bar"]     = _retry_bar

    # ── Progress fragment: only this section re-renders each second ───────
    @st.fragment(run_every=1 if st.session_state.get("camp_processing") else None)
    def _camp_progress_ui():
        def _fmt(sec):
            sec = int(sec)
            m, s = divmod(sec, 60)
            h, m = divmod(m, 60)
            return (f"{h}h {m}m {s}s" if h else f"{m}m {s}s" if m else f"{s}s")

        # ── Show completion banner (one-shot after thread finishes) ───────
        _just = st.session_state.pop("camp_just_completed", None)
        if _just:
            _fs = st.session_state.get("camp_stats", {})
            _d  = _fs.get("duration_sec", 0)
            _tp = _fs.get("skus_per_sec", 0)
            st.success("Validation complete! Results below.", icon="✅")
            st.markdown(
                f"🎉 **Done in {_fmt(_d)}** &nbsp;|&nbsp; "
                f"Throughput: **{_tp:.2f} SKUs/s**",
                unsafe_allow_html=True,
            )

        # ── Bail early when idle — no progress to show ───────────────────
        # CRITICAL: The placeholder safety-check must only run when
        # camp_processing=True.  Running it unconditionally caused an infinite
        # rerun loop: placeholders are None when idle → not all([None,...])
        # is True → st.rerun() → repeat forever → uploads fail / UI freezes.
        if not st.session_state.get("camp_processing"):
            return

        # ── Get display-only placeholders from session state ─────────────
        # (created outside fragment — safe for markdown/progress updates)
        eta_ph        = st.session_state.get("_camp_eta_ph")
        elapsed_ph    = st.session_state.get("_camp_elapsed_ph")
        throughput_ph = st.session_state.get("_camp_throughput_ph")
        ticker_main   = st.session_state.get("_camp_ticker_main")
        ticker_retry  = st.session_state.get("_camp_ticker_retry")
        main_bar      = st.session_state.get("_camp_main_bar")
        retry_bar     = st.session_state.get("_camp_retry_bar")

        # Safety check: only reached when camp_processing=True, so all
        # placeholders should have been created by the block above.
        # Gracefully handle missing placeholders with None-safe operations.
        if not all([eta_ph, elapsed_ph, throughput_ph, ticker_main,
                    ticker_retry, main_bar, retry_bar]):
            # Placeholders may be stale from a previous fragment cycle.
            # Recreate them or mark for restart on next render.
            if eta_ph is None or elapsed_ph is None:
                st.warning("Progress UI placeholders initializing…")
                st.session_state["camp_processing"] = False
                time.sleep(0.2)
                st.rerun()
                return

        # ── Polling: render progress + stop button ────────────────────────
        if st.session_state.get("camp_processing"):
            _prog   = st.session_state.get("camp_progress", {})
            _thread = st.session_state.get("camp_thread")
            _stop   = st.session_state.get("camp_stop_event")

            # Stop button rendered DIRECTLY inside the fragment — never via an
            # outside st.empty() placeholder.  Streamlit raises
            # StreamlitFragmentWidgetsNotAllowedOutsideError if a widget is
            # written to a container created outside the fragment scope.
            if _stop is not None and not _stop.is_set():
                if st.button("⏹ Stop Validation", type="secondary",
                             key="camp_stop_btn"):
                    _stop.set()
            elif _stop is not None and _stop.is_set():
                st.warning("⏳ Stopping… finishing current SKU")

            # Read shared progress
            _phase   = _prog.get("phase", "init")
            _mc      = _prog.get("main_current", 0)
            _mt      = max(_prog.get("main_total", 1), 1)
            _ms      = _prog.get("main_sku", "")
            _elapsed = time.time() - st.session_state.get("camp_start_time", time.time())

            # ── Safely update placeholders with None-checks ───────────────
            if elapsed_ph is not None:
                elapsed_ph.markdown(
                    f"⏱ **Elapsed:** {_fmt(_elapsed)}", unsafe_allow_html=True)

            if _phase in ("init", "main"):
                _pct = _mc / _mt
                if main_bar is not None:
                    main_bar.progress(min(_pct, 1.0),
                        text=f"Main: {_mc}/{_mt} ({_pct*100:.0f}%)")
                if _ms and ticker_main is not None:
                    ticker_main.markdown(
                        f"<div class='sku-ticker'>"
                        f"<span class='sku-ticker-dot'></span>"
                        f"<span class='sku-ticker-label'>Processing</span>"
                        f"<span class='sku-ticker-value'>{_ms}</span>"
                        f"<span class='sku-ticker-pct'>{_pct*100:.0f}%</span>"
                        f"</div>", unsafe_allow_html=True)
                if _mc > 0:
                    _raw = (_elapsed / max(_mc, 1)) * max(_mt - _mc, 0)
                    _prev = st.session_state.get("camp_ema_eta")
                    _ema = _raw if _prev is None else 0.3 * _raw + 0.7 * _prev
                    st.session_state["camp_ema_eta"] = _ema
                    _icon = "🔴" if _ema > 1200 else "🟡" if _ema > 60 else "🟢"
                    if eta_ph is not None:
                        eta_ph.markdown(
                            f"<span style='font-size:16px;font-weight:600'>"
                            f"{_icon} ETA: {_fmt(_ema)}</span>",
                            unsafe_allow_html=True)
                    if throughput_ph is not None:
                        throughput_ph.markdown(
                            f"⚡ {_mc / max(_elapsed, 1):.2f} SKUs/sec",
                            unsafe_allow_html=True)
                else:
                    if eta_ph is not None:
                        eta_ph.markdown("⏳ Initializing browsers…")

            elif _phase == "main_done":
                _rc = _prog.get("phase_detail", 0)
                if main_bar is not None:
                    main_bar.progress(1.0, text="✔ Main pass done")
                if _rc > 0:
                    if eta_ph is not None:
                        eta_ph.markdown(
                            f"<span style='font-size:16px;font-weight:600'>"
                            f"🟡 Retrying {_rc} failed SKUs…</span>",
                            unsafe_allow_html=True)
                    if ticker_main is not None:
                        ticker_main.markdown(
                            f"<div class='sku-ticker' style='border-color:rgba(250,204,21,.25);"
                            f"background:rgba(250,204,21,.05)'>"
                            f"<span class='sku-ticker-dot' style='background:#facc15'></span>"
                            f"<span class='sku-ticker-label'>Retrying</span>"
                            f"<span class='sku-ticker-value'>{_rc} failed SKUs</span>"
                            f"<span class='sku-ticker-pct'>🔄</span></div>",
                            unsafe_allow_html=True)
                else:
                    if eta_ph is not None:
                        eta_ph.markdown(
                            "<span style='font-size:16px;font-weight:600'>"
                            "🟢 Finalizing…</span>",
                            unsafe_allow_html=True)

            elif _phase == "retry":
                _rr  = _prog.get("retry_current", 0)
                _rt  = max(_prog.get("retry_total", 1), 1)
                _rs  = _prog.get("retry_sku", "")
                # Cap raw ratio at 1.0 — retry workers can finish slightly
                # over-count (race condition on the shared counter) which
                # would otherwise show "104%" in both text and the ticker.
                _rpct     = min(_rr / _rt, 1.0)
                _rr_disp  = min(_rr, _rt)          # display count also capped
                if main_bar is not None:
                    main_bar.progress(1.0, text="✔ Main pass complete")
                if retry_bar is not None:
                    retry_bar.progress(_rpct,
                        text=f"Retry: {_rr_disp}/{_rt} ({_rpct*100:.0f}%)")
                if _rs and ticker_retry is not None:
                    ticker_retry.markdown(
                        f"<div class='sku-ticker' style='border-color:"
                        f"rgba(250,204,21,.25);background:rgba(250,204,21,.05)'>"
                        f"<span class='sku-ticker-dot' style='background:#facc15'>"
                        f"</span>"
                        f"<span class='sku-ticker-label'>Retrying</span>"
                        f"<span class='sku-ticker-value'>{_rs}</span>"
                        f"<span class='sku-ticker-pct' style='color:#facc15'>"
                        f"{_rpct*100:.0f}%</span></div>",
                        unsafe_allow_html=True)

            elif _phase == "finishing":
                if main_bar is not None:
                    main_bar.progress(1.0, text="✔ Cleaning up browsers…")
                if eta_ph is not None:
                    eta_ph.markdown(
                        "<span style='font-size:16px;font-weight:600'>"
                        "🟢 Almost done…</span>", unsafe_allow_html=True)

            # ── Check thread completion ─────────────────────────────────
            if _thread is not None and not _thread.is_alive():
                if _prog.get("phase") == "done" and _prog.get("result") is not None:
                    st.session_state["camp_results"]  = _prog["result"]
                    st.session_state["camp_stats"]    = _prog.get("stats", {})
                    st.session_state["camp_sel_date"] = _prog.get("_sel_date", sel_date)
                    st.session_state["camp_atb_mode"] = _prog.get("_atb_mode", atb_mode)
                elif _prog.get("phase") == "error":
                    st.error(f"Automation error: {_prog.get('error', 'Unknown')}")

                st.session_state["camp_processing"] = False
                st.session_state["camp_just_completed"] = True
                st.session_state["camp_run_id"] = time.time()

                # Clear progress display immediately so stale ETA/throughput
                # don't linger while the rerun propagates.
                if eta_ph is not None:
                    eta_ph.empty()
                if throughput_ph is not None:
                    throughput_ph.empty()
                if ticker_main is not None:
                    ticker_main.empty()
                if ticker_retry is not None:
                    ticker_retry.empty()

                # Purge stale placeholder DeltaGenerators — they belong to the
                # now-finished render cycle and must not survive into the next.
                for _k in (
                    "camp_stop_event", "camp_progress", "camp_thread", "camp_ema_eta",
                    "_camp_eta_ph", "_camp_elapsed_ph", "_camp_throughput_ph",
                    "_camp_ticker_main", "_camp_ticker_retry",
                    "_camp_main_bar", "_camp_retry_bar",
                ):
                    st.session_state.pop(_k, None)
                time.sleep(0.3)
                st.rerun(scope="app")

    _camp_progress_ui()

    # ─────────────────────────────────────────────────────────────────────
    # Results
    # ─────────────────────────────────────────────────────────────────────
    if not st.session_state.get("camp_results"):
        return

    camp_results = st.session_state["camp_results"]
    stats        = st.session_state.get("camp_stats", {})
    res_date     = st.session_state.get("camp_sel_date", sel_date)
    res_mode     = st.session_state.get("camp_atb_mode", atb_mode)
    res_name     = (st.session_state["camp_info"].name
                    if st.session_state.get("camp_info") else "Campaign")

    st.markdown("---")
    st.markdown(f"## 📊 Results — {res_date.strftime('%B %d, %Y')}")

    all_dfs = [df for df in camp_results.values() if not df.empty]
    if all_dfs:
        _kpi_metrics(pd.concat(all_dfs, ignore_index=True), res_mode)

    # Filters
    st.markdown("#### 🔍 Filters")
    f1, f2 = st.columns(2)
    with f1:
        price_filter = (
            st.selectbox("Price Match", ["All", "Match", "Not Match", "No Price Found"],
                         key="camp_pf")
            if res_mode != "atb_only" else "All"
        )
    with f2:
        atb_filter = (
            st.selectbox("ATB Status", ["All", "ATB Success", "Out of Stock", "Failures Only"],
                         key="camp_af")
            if res_mode != "price_only" else "All"
        )

    # Dynamic tabs — one per deal type found
    deal_types_in_results = list(camp_results.keys())
    all_combined = pd.concat(all_dfs, ignore_index=True) if all_dfs else pd.DataFrame()

    total_all = sum(len(df) for df in camp_results.values())
    tab_labels = [f"🗂 All Results ({total_all})"] + [
        f"{dt.title()} ({len(camp_results[dt])})" for dt in deal_types_in_results
    ]
    tabs = st.tabs(tab_labels)

    with tabs[0]:
        filtered = _apply_filters(all_combined, price_filter, atb_filter)
        st.caption(f"**{len(filtered)} row(s)** matching filters")
        _render_iframe(filtered, res_mode)

    for tab, dt in zip(tabs[1:], deal_types_in_results):
        with tab:
            df_dt = _apply_filters(camp_results.get(dt, pd.DataFrame()), price_filter, atb_filter)
            _kpi_metrics(df_dt, res_mode)
            _render_iframe(df_dt, res_mode)

    # ── Price Update CSV Export ───────────────────────────────────────────
    st.markdown("---")
    st.subheader("💲 Price Update Files")
    st.caption(
        "Swagger-compatible bulk price update CSVs. "
        "Upload to **both** East and West endpoints after downloading."
    )

    ts = int(time.time())
    pc1, pc2 = st.columns(2)

    with pc1:
        st.markdown("**📉 Markdown Fix CSV** — Push sale prices to site")
        st.caption("SKUs where Price Match = Not Match → `markdown_flag = Y`")
        _nm_count = int(
            (all_combined.get("Price Match Status", pd.Series()) == "Not Match").sum()
        ) if not all_combined.empty else 0

        if _nm_count > 0:
            _md_csv = generate_markdown_csv(
                all_combined, res_date, territory="US", price_mismatch_only=True,
                promo_end=campaign_info.promo_end if campaign_info else None
            )
            st.download_button(
                f"⬇ Markdown Fix CSV ({_nm_count} SKUs)",
                data=_md_csv,
                file_name=f"markdown_fix_{res_date.strftime('%Y-%m-%d')}_{ts}.csv",
                mime="text/csv",
                use_container_width=True,
                type="primary",
            )
        else:
            st.success("✅ All prices match — no markdown fix needed.", icon="✅")

    with pc2:
        st.markdown("**📈 Markup CSV** — Restore SKUs to full list price")
        st.caption(
            "For deals that have ended but site still shows sale price → `markdown_flag = N`"
        )
        _today = date.today()
        _markup_summary = should_generate_markup(
            camp_results, _today,
            promo_end=campaign_info.promo_end if campaign_info else None
        )
        _markup_types   = [dt for dt, info in _markup_summary.items() if info["needed"]]
        _markup_df = pd.concat(
            [camp_results[dt] for dt in _markup_types if not camp_results[dt].empty],
            ignore_index=True,
        ) if _markup_types else pd.DataFrame()

        if not _markup_df.empty:
            _markup_csv = generate_markup_csv(
                _markup_df, _today, territory="US", still_discounted_only=True,
                promo_end=campaign_info.promo_end if campaign_info else None
            )
            _type_labels = ", ".join(t.title() for t in _markup_types)
            st.download_button(
                f"⬇ Markup CSV ({sum(i['count'] for i in _markup_summary.values() if i['needed'])} SKUs — {_type_labels})",
                data=_markup_csv,
                file_name=f"markup_{_today.strftime('%Y-%m-%d')}_{ts}.csv",
                mime="text/csv",
                use_container_width=True,
                type="primary",
            )
            st.caption(f"Expired deal types: **{_type_labels}**")
        else:
            if not all_combined.empty:
                _manual_markup = generate_markup_csv(
                    all_combined, res_date, territory="US", still_discounted_only=False,
                    promo_end=campaign_info.promo_end if campaign_info else None
                )
                st.download_button(
                    "⬇ Markup CSV (Manual — all SKUs)",
                    data=_manual_markup,
                    file_name=f"markup_manual_{res_date.strftime('%Y-%m-%d')}_{ts}.csv",
                    mime="text/csv",
                    use_container_width=True,
                )
                st.caption("No expired deals auto-detected. Manual override — use with care.")

    with st.expander("📖 Swagger Upload SOP", expanded=False):
        st.markdown("""
**Step 1** — Download the CSV above.

**Step 2 — Upload via Swagger UI** *(both East & West)*
- **East:** `https://product-data-ingestion-prod.prod.internal.sephora.com/product-data-ingestion/swagger-ui/index.html#/ProductDataIngestion%20API/bulkPriceUpdate`
- **West:** `https://product-data-ingestion-prod-wus1.prod.internal.sephora.com/` *(same path)*
- Credentials → Set via environment variables `SWAGGER_USERNAME` and `SWAGGER_PASSWORD`

**Step 3 — Verify**
`https://product-data-ingestion-prod.prod.internal.sephora.com/product-data-ingestion/test/prices/check/skus?skuIds=<SKU_ID>`

**If Swagger is down — Postman CURL**
```
curl -X 'POST' 'https://product-data-ingestion-prod.prod.internal.sephora.com/product-data-ingestion/v1/prices/bulkUpdate' \\
  -H 'accept: */*' -H 'Content-Type: multipart/form-data' \\
  -F 'file=@your_price_file.csv;type=text/csv'
```
Repeat for the West URL.
""")

    # ── Standard Export ───────────────────────────────────────────────────
    st.markdown("---")
    st.subheader("⬇ Export")
    ex1, ex2, ex3 = st.columns(3)

    with ex1:
        try:
            _excel_key = f"excel_{st.session_state.get('camp_run_id', 0)}_{res_mode}"
            if st.session_state.get("camp_excel_key") != _excel_key:
                excel_bytes = generate_campaign_excel(
                    camp_results, res_date, res_mode, stats,
                    campaign_name=res_name,
                )
                st.session_state["camp_excel_bytes"] = excel_bytes
                st.session_state["camp_excel_key"]   = _excel_key
            else:
                excel_bytes = st.session_state["camp_excel_bytes"]
            st.download_button(
                "⬇ Validation Report (XLSX)",
                data=excel_bytes,
                file_name=f"campaign_results_{res_date.strftime('%m%d')}_{ts}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
            )
        except Exception as e:
            st.error(f"Excel export failed: {e}")

    with ex2:
        if all_dfs:
            csv_buf = io.BytesIO()
            pd.concat(
                [df.assign(**{"Deal Type": k})
                 for k, df in camp_results.items() if not df.empty],
                ignore_index=True,
            ).to_csv(csv_buf, index=False)
            csv_buf.seek(0)
            st.download_button(
                "⬇ Raw CSV",
                data=csv_buf.getvalue(),
                file_name=f"campaign_raw_{res_date.strftime('%m%d')}_{ts}.csv",
                mime="text/csv",
                use_container_width=True,
            )

    with ex3:
        try:
            from pdf_report import generate_oh_snap_pdf_report  # type: ignore
            _pdf_key = f"pdf_{st.session_state.get('camp_run_id', 0)}_{res_mode}_{res_date}"
            if st.session_state.get("camp_pdf_key") != _pdf_key:
                pdf_bytes = generate_oh_snap_pdf_report(
                    results_by_type=camp_results,
                    selected_date=res_date,
                    atb_mode=res_mode,
                    stats=stats,
                    company_name=res_name,
                    promo_start=st.session_state["camp_info"].promo_start if st.session_state.get("camp_info") else None,
                    promo_end=st.session_state["camp_info"].promo_end if st.session_state.get("camp_info") else None,
                )
                st.session_state["camp_pdf_bytes"] = pdf_bytes
                st.session_state["camp_pdf_key"]   = _pdf_key
            else:
                pdf_bytes = st.session_state["camp_pdf_bytes"]
            st.download_button(
                "⬇ PDF Report",
                data=pdf_bytes,
                file_name=f"campaign_report_{res_date.strftime('%m%d')}_{ts}.pdf",
                mime="application/pdf",
                use_container_width=True,
                type="primary",
            )
        except Exception as _pdf_err:
            st.error(f"PDF generation failed: {_pdf_err}")


# ─────────────────────────────────────────────────────────────────────────────
# Backward-compat alias
# ─────────────────────────────────────────────────────────────────────────────

def render_oh_snap_page():
    """Legacy alias — delegates to render_campaign_page()."""
    render_campaign_page()


# ─────────────────────────────────────────────────────────────────────────────
# Standalone run
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    st.set_page_config(page_title="Campaign Validator", page_icon="📅", layout="wide")
    render_campaign_page()