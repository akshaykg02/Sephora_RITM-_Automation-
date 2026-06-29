"""
app.py  —  SKU Automation Dashboard + Oh Snap Campaign Validator
Navigation: sidebar buttons → session_state["active_page"] → st.stop() gating
This approach is the ONLY reliable way to prevent page bleed in Streamlit.
"""

import io
import time
from html import escape as _esc
from datetime import date
import pandas as pd
import streamlit as st
import streamlit.components.v1 as _st_components

from price_csv_generator import generate_markdown_csv, generate_markup_csv  # type: ignore

# ── MUST BE FIRST st.* CALL ──────────────────────────────────────────────────
st.set_page_config(
    page_title="SKU Automation",
    page_icon="📦",
    layout="wide",
)

# ── GLOBAL CSS ───────────────────────────────────────────────────────────────
st.markdown("""
<style>
/* ── Base ──────────────────────────────────────────────────────────────────── */
body { background:#05060a; color:#f9fafb;
    font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text",system-ui,sans-serif; }
.block-container { padding-top:1.2rem; padding-bottom:2rem; }
[data-testid="stSidebar"] {
    background:radial-gradient(circle at top left,#1e293b,#020617);
    border-right:1px solid #111827;
}
[data-testid="stSidebar"] * { color:#e5e7eb !important; }
.stButton>button {
    border-radius:10px; padding:0.45rem 1.4rem; font-weight:600;
    letter-spacing:0.03em; border:1px solid rgba(59,130,246,.3);
    background:radial-gradient(circle at top left,#3b82f6,#1d4ed8);
    color:#f9fafb; box-shadow:0 8px 20px rgba(0,0,0,.5);
    transition: all 0.2s ease;
}
.stButton>button:hover { transform:translateY(-1px); box-shadow:0 10px 25px rgba(59,130,246,.3); }
div[data-testid="column"] .stButton>button[kind="secondary"] {
    background:rgba(255,255,255,.05) !important;
    border-color:rgba(255,255,255,.1) !important;
    color:#9ca3af !important;
}

/* ── Sidebar nav buttons: uniform sizing ──────────────────────────────────── */
[data-testid="stSidebar"] .nav-btn-grid .stButton>button {
    height:2.8rem; min-height:2.8rem; max-height:2.8rem;
    border-radius:10px; font-size:.85rem; font-weight:600;
    display:inline-flex; align-items:center; justify-content:center;
    white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
    padding:0 0.5rem; width:100%;
}
[data-testid="stSidebar"] .nav-btn-grid [data-testid="column"] {
    padding-left:3px !important; padding-right:3px !important;
}

/* ── Status badges ──────────────────────────────────────────────────────────── */
.status-badge {
    display:inline-flex; align-items:center; gap:4px; padding:3px 9px;
    border-radius:999px; font-size:.73rem; font-weight:600;
    white-space:nowrap; border:1px solid transparent;
}
.s-match    {background:rgba(34,197,94,.18);color:#22c55e;border-color:rgba(34,197,94,.35);}
.s-nomatch  {background:rgba(239,68,68,.18);color:#ef4444;border-color:rgba(239,68,68,.35);}
.s-noprice  {background:rgba(250,204,21,.18);color:#facc15;border-color:rgba(250,204,21,.35);}
.s-na       {background:rgba(148,163,184,.12);color:#9ca3af;border-color:rgba(148,163,184,.2);}
.s-atb-ok   {background:rgba(34,197,94,.15);color:#22c55e;border-color:rgba(34,197,94,.3);}
.s-oos      {background:rgba(239,68,68,.15);color:#ef4444;border-color:rgba(239,68,68,.3);}
.s-soon     {background:rgba(250,204,21,.15);color:#facc15;border-color:rgba(250,204,21,.3);}
.s-app      {background:rgba(167,139,250,.15);color:#a78bfa;border-color:rgba(167,139,250,.3);}
.s-store    {background:rgba(56,189,248,.15);color:#38bdf8;border-color:rgba(56,189,248,.3);}
.s-rouge    {background:rgba(244,114,182,.15);color:#f472b6;border-color:rgba(244,114,182,.3);}
.s-skip     {background:rgba(148,163,184,.12);color:#9ca3af;border-color:rgba(148,163,184,.2);}
.s-fail     {background:rgba(239,68,68,.15);color:#ef4444;border-color:rgba(239,68,68,.3);}

/* ── Flicker prevention: suppress element-container margin when it wraps    ──
   the hidden _data_ph div.  The div has display:none so it takes no space;
   its wrapper must also collapse to prevent any layout jitter on updates.   */
[data-testid="stMarkdownContainer"]:has(#sku-prog-data) {
    margin:0 !important; padding:0 !important;
    min-height:0 !important; height:0 !important;
    overflow:hidden !important; line-height:0 !important;
}
/* Fallback for browsers without :has() support */
#sku-prog-data { display:none !important; position:absolute !important;
    width:0 !important; height:0 !important; overflow:hidden !important;
    pointer-events:none !important; visibility:hidden !important; }
</style>
""", unsafe_allow_html=True)

PRICE_COL = "Price Match Status"
ATB_COL   = "Add to Basket Status"

# ── SESSION STATE ─────────────────────────────────────────────────────────────
_DEFAULTS = {
    "active_page": "sku",   # "sku" | "snap" | "promo" | "ar"  ← THE KEY: no st.tabs()
    "input_df": None,
    "result_df": None,
    "stats": None,
    "processing": False,
    "start_time_main": None,
    "start_time_retry": None,
}
for k, v in _DEFAULTS.items():
    if k not in st.session_state:
        st.session_state[k] = v

# ── SIDEBAR: navigation lives here, BEFORE page content ──────────────────────
with st.sidebar:
    # Logo / app name
    st.markdown("""
    <div style='padding:10px 0 6px'>
        <span style='font-size:1.3rem;font-weight:800;color:#e0e7ff'>📦 SKU Automation</span><br>
        <span style='font-size:.75rem;color:#6b7280'>Price & ATB validation tool</span>
    </div>""", unsafe_allow_html=True)

    st.markdown("---")

    # ── Navigation buttons ── use session_state, NOT st.tabs ─────────────────
    st.markdown("<p style='font-size:.7rem;color:#6b7280;margin:0 0 8px;text-transform:uppercase;"
                "letter-spacing:.1em;font-weight:600'>Navigation</p>", unsafe_allow_html=True)

    # 2×2 grid for uniform button sizing
    st.markdown('<div class="nav-btn-grid">', unsafe_allow_html=True)
    nav_r1c1, nav_r1c2 = st.columns(2)
    with nav_r1c1:
        sku_type  = "primary"   if st.session_state["active_page"] == "sku"  else "secondary"
        if st.button("📦 SKU", use_container_width=True, type=sku_type, key="nav_sku"):
            st.session_state["active_page"] = "sku"
            st.rerun()
    with nav_r1c2:
        snap_type = "primary"   if st.session_state["active_page"] == "snap" else "secondary"
        if st.button("📅 Campaign", use_container_width=True, type=snap_type, key="nav_snap"):
            st.session_state["active_page"] = "snap"
            st.rerun()
    nav_r2c1, nav_r2c2 = st.columns(2)
    with nav_r2c1:
        promo_type = "primary"  if st.session_state["active_page"] == "promo" else "secondary"
        if st.button("🎫 Promo", use_container_width=True, type=promo_type, key="nav_promo"):
            st.session_state["active_page"] = "promo"
            st.rerun()
    with nav_r2c2:
        ar_type = "primary"  if st.session_state["active_page"] == "ar" else "secondary"
        if st.button("🔄 AR", use_container_width=True, type=ar_type, key="nav_ar"):
            st.session_state["active_page"] = "ar"
            st.rerun()
    st.markdown('</div>', unsafe_allow_html=True)

    st.markdown("---")

    # Show sidebar controls relevant to active page
    check_type = "Price + ATB"
    atb_mode = "full"
    if st.session_state["active_page"] == "sku":
        st.markdown("#### 📤 Upload Input File")
        uploaded_file = st.file_uploader(
            "SKU file", type=["xlsx", "xls", "csv"],
            label_visibility="collapsed", key="sku_uploader",
        )
        st.markdown("---")
        st.markdown("#### 🎯 Check Type")
        check_type = st.radio("Check Type",
            ["Price + ATB", "Price Only", "ATB Only"],
            index=0, label_visibility="collapsed")
        atb_mode = {"Price + ATB": "full", "Price Only": "price_only",
                    "ATB Only": "atb_only"}[check_type]
        st.caption({
            "Price + ATB": "Fetches prices and tests Add-to-Basket.",
            "Price Only":  "Fetches prices only — ATB skipped.",
            "ATB Only":    "⚡ Skips price fetch, tests ATB only.",
        }[check_type])

        st.markdown("---")
        st.markdown(
            "<a href='http://azruvuprep01:8087/sku-insight/#/sku-insight' target='_blank'"
            " style='display:block;text-align:center;padding:9px;background:linear-gradient(135deg,#3b82f6,#1d4ed8);"
            "border-radius:8px;color:#fff;font-size:.82rem;font-weight:700;text-decoration:none'>"
            "🔍 Open SKU Insight</a>", unsafe_allow_html=True,
        )
    elif st.session_state["active_page"] == "ar":
        st.markdown("""
        <div style='background:rgba(52,211,153,.1);border:1px solid rgba(52,211,153,.3);
         border-radius:10px;padding:12px 14px;font-size:.82rem;color:#34d399'>
          🔄 <b>Auto-Replenishment Detector</b><br>
          <span style='color:#6b7280;font-size:.75rem'>
            Upload a file with SKU_ID (and optional PRODUCT_ID) —
            detects Auto-Replenish offers and savings percentages.
          </span>
        </div>""", unsafe_allow_html=True)
    else:
        if st.session_state["active_page"] == "promo":
            # Promo validator sidebar hint
            st.markdown("""
            <div style='background:rgba(167,139,250,.1);border:1px solid rgba(167,139,250,.3);
             border-radius:10px;padding:12px 14px;font-size:.82rem;color:#a78bfa'>
              🎫 <b>Promo Code Validator</b><br>
              <span style='color:#6b7280;font-size:.75rem'>
                Upload a file with SKU, Product ID, Locale, Promo Code —
                validates promo codes on Sephora basket page.
              </span>
            </div>""", unsafe_allow_html=True)
        else:
            # Campaign validator sidebar hint
            st.markdown("""
            <div style='background:rgba(99,102,241,.1);border:1px solid rgba(99,102,241,.3);
             border-radius:10px;padding:12px 14px;font-size:.82rem;color:#818cf8'>
              📅 <b>Campaign Validator</b><br>
              <span style='color:#6b7280;font-size:.75rem'>
                Upload any campaign assortment Excel — dates, columns and deal types
                are detected automatically.
              </span>
            </div>""", unsafe_allow_html=True)

    st.markdown("---")
    st.caption("© 2026 SKU Automation Tool")

# ═════════════════════════════════════════════════════════════════════════════
# ── PAGE ROUTER ── MUST come before ANY main-panel content ───────────────────
# ═════════════════════════════════════════════════════════════════════════════
if st.session_state["active_page"] == "snap":
    from campaign_app import render_campaign_page  # type: ignore
    render_campaign_page()
    st.stop()   # ← CRITICAL: nothing below renders when on Oh Snap page

if st.session_state["active_page"] == "promo":
    from promo_app import render_promo_page  # type: ignore
    render_promo_page()
    st.stop()   # ← CRITICAL: nothing below renders when on Promo page

if st.session_state["active_page"] == "ar":
    from ar_app import render_ar_page  # type: ignore
    render_ar_page()
    st.stop()   # ← CRITICAL: nothing below renders when on AR page
# ─────────────────────────────────────────────────────────────────────────────
# Everything below only runs when active_page == "sku"
# ─────────────────────────────────────────────────────────────────────────────

# ── SKU DASHBOARD ─────────────────────────────────────────────────────────────
st.title("SKU Automation Dashboard")
st.markdown("Run price & Add-to-Basket validation across SKUs with parallel browsers and live ETA.")

def _clean_price_value(v):
    """Round floating-point price to 2 decimal places to eliminate IEEE 754 noise.
    E.g. 27.200000000000003 → 27.2, 104.0 → 104.0"""
    if pd.isna(v) or v is None:
        return v
    if isinstance(v, float):
        return round(v, 2)
    # Handle string prices that look like floats
    s = str(v).strip().lstrip("$")
    try:
        return round(float(s), 2)
    except (ValueError, TypeError):
        return v


def normalize_input_columns(df):
    if "Expected Original Price" in df.columns and "Expected List Price" not in df.columns:
        df = df.rename(columns={"Expected Original Price": "Expected List Price"})
    # Fix SKU/Product ID floats from Excel (e.g. 2896215.0 → "2896215")
    for col in ["SKU", "Product ID"]:
        if col in df.columns:
            df[col] = df[col].apply(
                lambda v: str(int(v)) if pd.notna(v) and isinstance(v, float) and v == int(v)
                else str(v).strip() if pd.notna(v) else ""
            )
    # Fix floating-point precision in price columns (e.g. 27.200000000000003 → 27.2)
    for col in ["Expected List Price", "Expected Sale Price"]:
        if col in df.columns:
            df[col] = df[col].apply(_clean_price_value)
    return df


def validate_price_columns(df: pd.DataFrame) -> dict:
    """
    Validate price columns. Returns a report of issues found.
    
    Returns:
      {
        "valid": bool,
        "errors": [list of error messages],
        "warnings": [list of warning messages],
        "invalid_row_count": int,
      }
    """
    errors = []
    warnings = []
    invalid_rows = set()
    
    for col in ["Expected List Price", "Expected Sale Price"]:
        if col not in df.columns:
            continue
        
        for row_idx, (idx, val) in enumerate(df[col].items()):
            if pd.isna(val) or str(val).strip() == "":
                invalid_rows.add(idx)
                continue
            
            row_num = row_idx + 2
            try:
                price = float(str(val).strip().lstrip("$"))
                if price < 0:
                    warnings.append(f"Row {row_num}: {col} is negative (${price:.2f})")
                    invalid_rows.add(idx)
                elif price == 0:
                    warnings.append(f"Row {row_num}: {col} is zero (${price:.2f})")
            except (ValueError, AttributeError):
                errors.append(f"Row {row_num}: {col} is not a valid price ('{val}')")
                invalid_rows.add(idx)
    
    return {
        "valid": len(errors) == 0 and len(invalid_rows) == 0,
        "errors": errors,
        "warnings": warnings,
        "invalid_row_count": len(invalid_rows),
    }


REQUIRED_COLS = ["SKU", "Locale", "Expected List Price", "Expected Sale Price"]

col_main, col_side = st.columns([3, 2])

with col_main:
    if st.session_state.get("sku_uploader") is not None:
        uploaded_file = st.session_state["sku_uploader"]
        try:
            if uploaded_file.name.endswith(".csv"):
                df_raw = pd.read_csv(uploaded_file)
            else:
                df_raw = pd.read_excel(uploaded_file)
            df_raw = normalize_input_columns(df_raw)
            df_clean = df_raw.drop_duplicates().reset_index(drop=True)
            st.session_state["input_df"] = df_clean
            st.subheader("📋 Input Preview")
            st.dataframe(df_clean.head(20), use_container_width=True)
            st.caption(f"Rows: {len(df_raw)} • Unique: {len(df_clean)}")
            
            # ── Column validation ──────────────────────────────────────────
            missing = [c for c in REQUIRED_COLS if c not in df_clean.columns]
            if missing:
                st.warning(f"Missing columns: {', '.join(missing)}", icon="⚠️")
            
            # ── Price validation ───────────────────────────────────────────
            price_report = validate_price_columns(df_clean)
            if price_report["errors"]:
                st.error(f"**Price Validation Errors ({len(price_report['errors'])}):**", icon="❌")
                for err in price_report["errors"][:10]:  # Show first 10
                    st.error(f"  • {err}", icon="❌")
                if len(price_report["errors"]) > 10:
                    st.error(f"  ... and {len(price_report['errors'])-10} more", icon="❌")
            
            if price_report["warnings"]:
                st.warning(f"**Price Warnings ({len(price_report['warnings'])}):**", icon="⚠️")
                for wrn in price_report["warnings"][:5]:  # Show first 5
                    st.warning(f"  • {wrn}", icon="⚠️")
                if len(price_report["warnings"]) > 5:
                    st.warning(f"  ... and {len(price_report['warnings'])-5} more", icon="⚠️")
        except Exception as e:
            st.error(f"File read error: {e}")
    else:
        st.info("Upload your input file from the left sidebar to start.")

with col_side:
    st.subheader("⚙ Run Automation")
    input_df = st.session_state.get("input_df")

    if input_df is not None:
        st.metric("Unique SKUs", len(input_df))
        st.metric("Check Type",  check_type)

        run_btn = st.button("▶ Run SKU Processing", type="primary",
                            disabled=st.session_state["processing"])

        # ── Launch automation in background thread ──────────────────────────
        if run_btn and not st.session_state["processing"]:
            import threading as _threading
            from sku_engine import run_sku_automation  # type: ignore

            st.session_state["processing"]       = True
            st.session_state["start_time_main"]  = time.time()
            st.session_state["start_time_retry"] = None
            st.session_state["_ema_eta"]         = None

            _stop_evt = _threading.Event()
            _prog_lock = _threading.Lock()
            _prog = {
                "main_current": 0, "main_total": len(input_df),
                "main_sku": "",
                "retry_current": 0, "retry_total": 0, "retry_sku": "",
                "phase": "init", "phase_detail": 0,
                "result": None, "stats": None, "error": None,
            }
            st.session_state["_stop_event"] = _stop_evt
            st.session_state["_progress"]   = _prog
            st.session_state["_prog_lock"]  = _prog_lock

            # Validate all prerequisites
            if not isinstance(input_df, pd.DataFrame):
                st.error(f"Invalid input: expected DataFrame, got {type(input_df)}")
                st.session_state["processing"] = False
                st.rerun()

            if input_df.empty:
                st.error("Input file is empty")
                st.session_state["processing"] = False
                st.rerun()

            required_cols = ["SKU", "Locale", "Expected List Price", "Expected Sale Price"]
            missing_cols = [c for c in required_cols if c not in input_df.columns]
            if missing_cols:
                st.error(f"Missing required columns: {', '.join(missing_cols)}")
                st.session_state["processing"] = False
                st.rerun()

            # Validate ATB mode
            VALID_ATB_MODES = {"full", "price_only", "atb_only"}
            if atb_mode not in VALID_ATB_MODES:
                st.error(f"Invalid ATB mode: {atb_mode}. Must be one of: {', '.join(VALID_ATB_MODES)}")
                st.session_state["processing"] = False
                st.rerun()

            _input_copy = input_df.copy()
            _atb_copy   = atb_mode

            def _main_cb(current, total, sku=""):
                with _prog_lock:
                    _prog["main_current"] = current
                    _prog["main_total"]   = total
                    _prog["main_sku"]     = sku
                    if _prog["phase"] == "init":
                        _prog["phase"] = "main"

            def _retry_cb(current, total, sku=""):
                with _prog_lock:
                    _prog["retry_current"] = current
                    _prog["retry_total"]   = total
                    _prog["retry_sku"]     = sku
                    _prog["phase"]         = "retry"

            def _status_cb(phase, detail=0):
                with _prog_lock:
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
                    _prog["result"] = result_df
                    _prog["stats"]  = stats
                    _prog["phase"]  = "done"
                except Exception as e:
                    _prog["error"] = str(e)
                    _prog["phase"] = "error"

            _t = _threading.Thread(target=_run, daemon=True)
            _t.start()
            st.session_state["_auto_thread"] = _t
            time.sleep(0.3)
            st.rerun()

        # ══════════════════════════════════════════════════════════════════════
        # PROGRESS UI — final architecture: zero-flicker DOM-polling
        # ══════════════════════════════════════════════════════════════════════
        #
        # Root causes of ALL previous flickering (fully eliminated here):
        #
        #  ❌ BUG 1 — height=1 sender iframe INSIDE fragment:
        #     Streamlit wraps every st.components.v1.html in an element-container
        #     div with margin-bottom:1rem.  A 16-px gap flashed every second.
        #
        #  ❌ BUG 2 — _stop_ph=st.empty() + _warn_ph=st.empty() INSIDE fragment:
        #     Two fresh DOM nodes were created in the fragment region every tick.
        #
        #  ❌ BUG 3 — stop button re-rendered inside fragment every tick:
        #     React replaced the button node each second → visible flash.
        #
        #  ❌ BUG 4 — BroadcastChannel b.close() race condition:
        #     close() fired synchronously after postMessage; some browsers drop
        #     the message before it is delivered.
        #
        # NEW ARCHITECTURE — the fragment renders NOTHING in its own region:
        #
        #  ┌─ Outer st.empty() slots (stable, allocated before fragment) ──────┐
        #  │  _btn_ph  → stop button / completion banner                       │
        #  │  _msg_ph  → warning messages (stopping…)                          │
        #  │  _data_ph → hidden JSON div  (display:none, zero visual footprint) │
        #  └────────────────────────────────────────────────────────────────────┘
        #
        #  ┌─ Visual widget (st.components.v1.html, 220 px) ────────────────────┐
        #  │  Rendered ONCE per full app-rerun — never touched by the fragment. │
        #  │  Self-contained iframe with:                                        │
        #  │    • setInterval 500 ms → reads _data_ph's hidden div via           │
        #  │      window.parent.document.getElementById('sku-prog-data')         │
        #  │      (works for all direct / internal deployments)                  │
        #  │    • BroadcastChannel listener as secondary fallback                │
        #  │    • setInterval 200 ms → smooth elapsed-timer tick                 │
        #  │    • In-place DOM patching — NO element teardown → NO flicker       │
        #  └────────────────────────────────────────────────────────────────────┘
        #
        #  ┌─ Fragment (run_every=1) ────────────────────────────────────────────┐
        #  │  Renders NOTHING in its own region.  Only:                          │
        #  │    a) writes JSON to _data_ph via closure (hidden, zero visual)     │
        #  │    b) writes stop button to _btn_ph via closure                     │
        #  │    c) writes warnings to _msg_ph via closure                        │
        #  │    d) detects thread completion → st.rerun(scope="app")             │
        #  └────────────────────────────────────────────────────────────────────┘

        # ── Three outer stable slots (must be allocated BEFORE the fragment) ──
        _btn_ph  = st.empty()   # stop button / completion banner
        _msg_ph  = st.empty()   # status warnings
        _data_ph = st.empty()   # hidden JSON carrier — zero visual footprint

        # ── Visual widget ─────────────────────────────────────────────────────
        # Rendered once per full app-rerun.  The fragment NEVER touches this.
        _VISUAL_WIDGET = """
<style>
  * { box-sizing:border-box; margin:0; padding:0; }
  body {
    background:transparent;
    font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text",system-ui,sans-serif;
    color:#e2e8f0; font-size:13px; padding:4px 0; overflow:hidden;
  }
  #stats-row { display:flex; flex-wrap:wrap; gap:6px 16px; margin-bottom:10px; font-size:.82rem; }
  .prog-stat { color:#9ca3af; }
  .prog-stat b { color:#e2e8f0; }
  .prog-label { font-size:.78rem; color:#94a3b8; margin-bottom:2px; font-weight:500; }
  .prog-track { height:8px; border-radius:99px; background:rgba(255,255,255,.07);
                overflow:hidden; margin:4px 0 2px; }
  .prog-fill { height:100%; border-radius:99px;
               background:linear-gradient(90deg,#3b82f6,#60a5fa);
               transition:width .6s cubic-bezier(.4,0,.2,1); will-change:width; }
  .prog-fill.done  { background:linear-gradient(90deg,#22c55e,#4ade80); }
  .prog-fill.retry { background:linear-gradient(90deg,#facc15,#fde68a); }
  #ticker { display:flex; align-items:center; gap:10px;
            background:rgba(59,130,246,.06); border:1px solid rgba(59,130,246,.22);
            border-radius:10px; padding:10px 14px; margin:6px 0 10px; font-size:.82rem;
            transition:border-color .3s,background .3s; }
  #ticker.retry-mode { border-color:rgba(250,204,21,.25); background:rgba(250,204,21,.05); }
  #ticker-dot { width:9px; height:9px; border-radius:50%; background:#22c55e;
                flex-shrink:0; animation:pulse-dot 1.2s ease-in-out infinite; }
  @keyframes pulse-dot { 0%,100%{opacity:1;transform:scale(1);}50%{opacity:.4;transform:scale(.7);} }
  #ticker-label { color:#9ca3af; white-space:nowrap; }
  #ticker-value { color:#e2e8f0; font-family:"SF Mono","Fira Code",monospace;
                  font-weight:600; overflow:hidden; text-overflow:ellipsis; max-width:220px; }
  #ticker-pct   { color:#3b82f6; font-weight:700; margin-left:auto; white-space:nowrap; }
  #ticker-pct.retry-col { color:#facc15; }
  #eta-line { font-size:15px; font-weight:600; margin:8px 0 2px; }
  #retry-section { display:none; margin-top:10px; }
</style>
<div id="stats-row">
  <span class="prog-stat">⏱ <b id="s-elapsed">0s</b></span>
  <span class="prog-stat" id="s-eta-wrap" style="display:none">
    <span id="s-eta-icon">🟢</span> ETA: <b id="s-eta">—</b>
  </span>
  <span class="prog-stat" id="s-tput-wrap" style="display:none">
    ⚡ <b id="s-tput">0</b> SKUs/sec
  </span>
</div>
<div class="prog-label" id="main-label">⏳ Initializing browsers…</div>
<div class="prog-track"><div class="prog-fill" id="main-fill" style="width:0%"></div></div>
<div id="retry-section">
  <div class="prog-label" id="retry-label">Retry: 0/0 (0%)</div>
  <div class="prog-track"><div class="prog-fill retry" id="retry-fill" style="width:0%"></div></div>
</div>
<div id="ticker" style="display:none">
  <span id="ticker-dot"></span>
  <span id="ticker-label">Processing</span>
  <span id="ticker-value">—</span>
  <span id="ticker-pct">0%</span>
</div>
<div id="eta-line"></div>
<script>
(function(){
  "use strict";
  var _startTs = null, _emaEta = null, _lastTxt = null;
  var _isDone = false;   // ✅ NEW FLAG

  // ── helpers ──────────────────────────────────────────────────────────────
  function fmt(sec) {
    sec = Math.round(Math.max(sec, 0));
    var h = Math.floor(sec/3600), m = Math.floor((sec%3600)/60), s = sec%60;
    return h ? h+'h '+m+'m '+s+'s' : m ? m+'m '+s+'s' : s+'s';
  }
  function g(id)  { return document.getElementById(id); }
  function tx(id, v) { var e=g(id); if(e && e.textContent!==String(v)) e.textContent=String(v); }
  function sw(id, p, v) { var e=g(id); if(e) e.style[p]=v; }
  function cls(id, c, add) {
    var e=g(id); if(!e) return;
    add ? e.classList.add(c) : e.classList.remove(c);
  }
  function show(id) { var e=g(id); if(e) e.style.display=''; }
  function hide(id) { var e=g(id); if(e) e.style.display='none'; }

  // ── independent elapsed tick (200 ms — silky smooth between Python ticks) ─
  setInterval(function() {
    if (_isDone) return;   // ✅ STOP updating after completion
    if (_startTs) tx('s-elapsed', fmt((Date.now()-_startTs)/1000));
  }, 200);

  // ── core DOM patcher ──────────────────────────────────────────────────────
  function applyData(d) {
    if (!d) return;
    var phase = d.phase||'init', mc = d.mc||0, mt = Math.max(d.mt||1,1);
    var ms = d.ms||'', rr = d.rr||0, rt = Math.max(d.rt||1,1);
    var rs = d.rs||'', rc = d.rc||0;

    // ✅ FIX: Reset EMA and start time on fresh run
    if (d.fresh_start) {
      _startTs = null;
      _emaEta = null;
      _isDone = false;
    }

    // Anchor JS clock to Python epoch once
    if (!_startTs && d.start_ts) _startTs = d.start_ts * 1000;
    var elapsed = _startTs ? (Date.now()-_startTs)/1000 : 0;

    // ETA + throughput (shown once first SKU completes)
    if (mc > 0 && elapsed > 0) {
      var raw = (elapsed/mc) * Math.max(mt-mc, 0);
      _emaEta = (_emaEta===null) ? raw : 0.3*raw + 0.7*_emaEta;
      tx('s-eta-icon', _emaEta>1200 ? '🔴' : _emaEta>60 ? '🟡' : '🟢');
      tx('s-eta',  fmt(_emaEta));
      tx('s-tput', (mc/Math.max(elapsed,1)).toFixed(2));
      show('s-eta-wrap'); show('s-tput-wrap');
    }

    if (phase==='init' || phase==='main') {
      var pct = mc/mt;
      g('main-fill').className = 'prog-fill';
      sw('main-fill','width', Math.min(pct*100,100).toFixed(1)+'%');
      tx('main-label','Main: '+mc+'/'+mt+' ('+Math.round(pct*100)+'%)');
      hide('retry-section');
      if (ms) {
        cls('ticker','retry-mode',false);
        tx('ticker-label','Processing'); tx('ticker-value',ms);
        tx('ticker-pct',Math.round(pct*100)+'%');
        cls('ticker-pct','retry-col',false); show('ticker');
      } else if (mc===0) { hide('ticker'); }
      tx('eta-line', phase==='init' ? '⏳ Initializing browsers…' : '');

    } else if (phase==='main_done') {
      g('main-fill').className = 'prog-fill done';
      sw('main-fill','width','100%'); tx('main-label','✔ Main pass done');
      hide('retry-section');
      if (rc>0) {
        tx('eta-line','🟡 Retrying '+rc+' failed SKUs…');
        cls('ticker','retry-mode',true);
        tx('ticker-label','Retrying'); tx('ticker-value',rc+' failed SKUs');
        tx('ticker-pct','🔄'); show('ticker');
      } else {
        tx('eta-line','🟢 Finalizing…'); hide('ticker');
      }

    } else if (phase==='retry') {
      var rpct = rr/rt;
      g('main-fill').className = 'prog-fill done';
      sw('main-fill','width','100%'); tx('main-label','✔ Main pass complete');
      show('retry-section');
      sw('retry-fill','width', Math.min(rpct*100,100).toFixed(1)+'%');
      tx('retry-label','Retry: '+rr+'/'+rt+' ('+Math.round(rpct*100)+'%)');
      if (rs) {
        cls('ticker','retry-mode',true); tx('ticker-label','Retrying');
        tx('ticker-value',rs); tx('ticker-pct',Math.round(rpct*100)+'%');
        cls('ticker-pct','retry-col',true); show('ticker');
      }
      tx('eta-line','');

    } else if (phase==='finishing') {
      g('main-fill').className = 'prog-fill done';
      sw('main-fill','width','100%'); tx('main-label','✔ Cleaning up browsers…');
      hide('retry-section'); hide('ticker'); tx('eta-line','🟢 Almost done…');

    } else if (phase==='done' || phase==='error') {
      _isDone = true;   // ✅ STOP TIMER

      g('main-fill').className = 'prog-fill done';
      sw('main-fill','width','100%');
      tx('main-label', phase==='done' ? '✔ Complete' : '❌ Error');
      hide('retry-section'); hide('ticker'); tx('eta-line','');

      // ✅ FIX: Reset ETA and throughput on completion
      hide('s-eta-wrap');
      hide('s-tput-wrap');

      // Show final elapsed time
      if (_startTs) tx('s-elapsed', fmt((Date.now()-_startTs)/1000));
    }
  }

  // ── DATA SOURCE 1: poll window.parent DOM at 500 ms ──────────────────────
  // Python writes JSON to _data_ph (a hidden div in the main Streamlit page).
  // We read it every 500 ms via window.parent.document.
  // Handles null gracefully (React reconciliation transiently removes element).
  setInterval(function() {
    try {
      var el = window.parent.document.getElementById('sku-prog-data');
      if (!el) return;                         // transient null → skip, retry next tick
      var txt = (el.textContent || el.innerText || '').trim();
      if (!txt || txt === _lastTxt) return;    // no change since last read
      _lastTxt = txt;
      var d = JSON.parse(txt);
      if (d) applyData(d);
    } catch(ignored) {}                        // SecurityError on cross-origin → silent
  }, 500);

  // ── DATA SOURCE 2: BroadcastChannel (fallback for cloud / embedded) ──────
  // If a BC sender exists in the environment, we also receive from it.
  // No sender iframe is rendered in the fragment (avoids flicker), so BC
  // is purely passive here and fires only if some future sender appears.
  try {
    var _bc = new BroadcastChannel('sku_prog_v1');
    _bc.onmessage = function(e) { if (e.data) applyData(e.data); };
  } catch(e) { /* browser doesn't support BC — DOM polling handles it */ }

})();
</script>
"""
        _st_components.html(_VISUAL_WIDGET, height=220, scrolling=False)

        # ── Fragment: ticks every 1 s, renders NOTHING in its own region ─────
        #
        # The fragment's region is completely empty — no iframes, no buttons,
        # no st.empty() calls inside.  Everything visible is written to the
        # outer stable slots (_btn_ph, _msg_ph, _data_ph) via closure refs.
        # This is the key to zero flicker: React has nothing to update in the
        # fragment's own DOM section on every tick.
        @st.fragment(run_every=1 if st.session_state.get("processing") else None)
        def _progress_ui():
            import json as _json

            def _fmt(sec):
                sec = int(sec); m, s = divmod(sec, 60); h, m = divmod(m, 60)
                return (f"{h}h {m}m {s}s" if h else f"{m}m {s}s" if m else f"{s}s")

            def _write_data(snap: dict):
                """Write JSON to the hidden data carrier div (zero visual impact)."""
                try:
                    payload = _json.dumps(snap)
                except Exception:
                    return
                _data_ph.markdown(
                    f'<div id="sku-prog-data"'
                    f' style="display:none;position:absolute;width:0;height:0;'
                    f'overflow:hidden;pointer-events:none;visibility:hidden">'
                    f'{payload}</div>',
                    unsafe_allow_html=True,
                )

            if not st.session_state.get("processing"):
                return

            _prog   = st.session_state.get("_progress", {}) or {}
            _thread = st.session_state.get("_auto_thread")
            _stop   = st.session_state.get("_stop_event")

            # ── Push latest snapshot to hidden data carrier ───────────────────
            # This is the ONLY write the fragment does — it goes to _data_ph
            # (hidden div, invisible), not into the fragment's own DOM region.
            _write_data({
                "phase":    _prog.get("phase", "init"),
                "mc":       _prog.get("main_current", 0),
                "mt":       max(_prog.get("main_total", 1) or 1, 1),
                "ms":       _prog.get("main_sku", "") or "",
                "rr":       _prog.get("retry_current", 0),
                "rt":       max(_prog.get("retry_total", 0) or 1, 1),
                "rs":       _prog.get("retry_sku", "") or "",
                "rc":       _prog.get("phase_detail", 0),
                "start_ts": st.session_state.get("start_time_main", 0) or 0,
                "fresh_start": _prog.get("phase") == "init" and _prog.get("main_current") == 0,
            })

            # ── Track button click in session state (no widget creation here) ─
            # Button will be rendered in main scope outside fragment
            if _stop and _stop.is_set():
                st.session_state["_stopping_in_progress"] = True

            # ── Thread completion detection ───────────────────────────────────
            # Update session state flags; main scope handles the UI messages
            if _thread is not None and not _thread.is_alive():
                if _prog.get("phase") == "done" and _prog.get("result") is not None:
                    st.session_state["result_df"] = _prog["result"]
                    st.session_state["stats"]     = _prog.get("stats") or {}
                    st.session_state["_completion_message"] = "success"
                elif _prog.get("phase") == "error":
                    st.session_state["_error_message"] = _prog.get('error', 'Unknown error')
                    st.session_state["_completion_message"] = "error"
                st.session_state["processing"]      = False
                st.session_state["_just_completed"] = True
                for _k in ("_stop_event", "_progress", "_auto_thread", "_ema_eta"):
                    st.session_state.pop(_k, None)
                time.sleep(0.3)
                st.rerun(scope="app")

        _progress_ui()

        # ── Render widgets in MAIN SCOPE (outside fragment) ──────────────────
        # This section handles all widget creation and messages
        _prog   = st.session_state.get("_progress", {}) or {}
        _stop   = st.session_state.get("_stop_event")

        # ── Handle completion messages ────────────────────────────────────────
        _just = st.session_state.pop("_just_completed", None)
        if _just:
            _fs  = st.session_state.get("stats", {}) or {}
            _ws  = _fs.get("stopped", False)
            _dur = _fs.get("duration_sec", 0)
            _comp_msg = st.session_state.pop("_completion_message", None)
            
            # Update data carrier so visual bar turns green
            def _fmt(sec):
                sec = int(sec); m, s = divmod(sec, 60); h, m = divmod(m, 60)
                return (f"{h}h {m}m {s}s" if h else f"{m}m {s}s" if m else f"{s}s")
            
            import json as _json
            try:
                _data_ph.markdown(
                    f'<div id="sku-prog-data"'
                    f' style="display:none;position:absolute;width:0;height:0;'
                    f'overflow:hidden;pointer-events:none;visibility:hidden">'
                    f'{_json.dumps({"phase": "done", "mc": 1, "mt": 1, "ms": "", "rr": 0, "rt": 1, "rs": "", "rc": 0, "start_ts": 0})}</div>',
                    unsafe_allow_html=True,
                )
            except Exception:
                pass
            
            if _comp_msg == "error":
                _btn_ph.error(
                    f"Automation error: {st.session_state.pop('_error_message', 'Unknown error')}"
                )
            elif _ws:
                _btn_ph.warning(
                    f"\u23f9 Stopped by user. "
                    f"{_fs.get('total', 0)} SKUs processed \u2014 "
                    f"partial results below.",
                    icon="\u23f9\ufe0f",
                )
            else:
                _btn_ph.success(
                    f"\U0001f389 Completed in {_fmt(_dur)}. Results below \u2193",
                    icon="\u2705",
                )

        # ── Stop button (main scope) ──────────────────────────────────────────
        elif st.session_state.get("processing"):
            if _stop and not _stop.is_set():
                if _btn_ph.button(
                    "\u23f9 Stop Automation", type="secondary", key="stop_btn"
                ):
                    _stop.set()
            
            if _stop and _stop.is_set():
                _msg_ph.warning("\u23f3 Stopping\u2026 finishing current SKU")

    else:
        st.metric("Unique SKUs", 0)
        st.button("▶ Run SKU Processing", disabled=True)

st.markdown("---")

# ── RESULTS ───────────────────────────────────────────────────────────────────
def _pb(v):  # price badge
    l = (v or "").lower().strip()
    if l == "match":      return "<span class='status-badge s-match'>✅ Match</span>"
    if l == "not match":  return "<span class='status-badge s-nomatch'>❌ Not Match</span>"
    if "no price" in l:   return "<span class='status-badge s-noprice'>⚠️ No Price</span>"
    if "stopped" in l:    return "<span class='status-badge s-skip'>⏹ Stopped</span>"
    return "<span class='status-badge s-na'>—</span>"

def _ab(v):  # atb badge
    l = (v or "").lower().strip()
    if "success" in l:                     return "<span class='status-badge s-atb-ok'>✅ ATB Success</span>"
    if "rouge exclusive" in l:             return "<span class='status-badge s-rouge'>💄 Rouge Exclusive</span>"
    if "out of stock (coming soon)" in l:  return "<span class='status-badge s-soon'>🕐 Coming Soon</span>"
    if "out of stock" in l:                return "<span class='status-badge s-oos'>🚫 Out of Stock</span>"
    if "app exclusive" in l:               return "<span class='status-badge s-app'>📱 App Exclusive</span>"
    if "store only" in l:                  return "<span class='status-badge s-store'>🏪 Store Only</span>"
    if "skipped" in l or "price-only" in l: return "<span class='status-badge s-skip'>⏭ Skipped</span>"
    if "stopped" in l:                       return "<span class='status-badge s-skip'>⏹ Stopped</span>"
    if "failed" in l or "error" in l or "disabled" in l:
        return "<span class='status-badge s-fail'>❌ Failed</span>"
    return "<span class='status-badge s-na'>—</span>"

_TBL_CSS = """<style>
body{margin:0;padding:4px;background:#05060a;color:#d1d5db;
 font-family:system-ui;font-size:.83rem;}
table{border-collapse:collapse;width:100%;}
thead tr{background:#020617;}
th,td{border:1px solid #111827;padding:6px 10px;white-space:nowrap;}
tbody tr:nth-child(even){background:#020617;}
tbody tr:nth-child(odd){background:#030712;}
th{color:#e5e7eb;font-weight:600;}td{color:#d1d5db;}
a{color:#3b82f6;text-decoration:none;}a:hover{text-decoration:underline;}
.status-badge{display:inline-flex;align-items:center;gap:4px;padding:3px 9px;
 border-radius:999px;font-size:.73rem;font-weight:600;white-space:nowrap;border:1px solid transparent;}
.s-match   {background:rgba(34,197,94,.18);color:#22c55e;border-color:rgba(34,197,94,.35);}
.s-nomatch {background:rgba(239,68,68,.18);color:#ef4444;border-color:rgba(239,68,68,.35);}
.s-noprice {background:rgba(250,204,21,.18);color:#facc15;border-color:rgba(250,204,21,.35);}
.s-na      {background:rgba(148,163,184,.12);color:#9ca3af;border-color:rgba(148,163,184,.2);}
.s-atb-ok  {background:rgba(34,197,94,.15);color:#22c55e;border-color:rgba(34,197,94,.3);}
.s-oos     {background:rgba(239,68,68,.15);color:#ef4444;border-color:rgba(239,68,68,.3);}
.s-soon    {background:rgba(250,204,21,.15);color:#facc15;border-color:rgba(250,204,21,.3);}
.s-app     {background:rgba(167,139,250,.15);color:#a78bfa;border-color:rgba(167,139,250,.3);}
.s-store   {background:rgba(56,189,248,.15);color:#38bdf8;border-color:rgba(56,189,248,.3);}
.s-rouge   {background:rgba(244,114,182,.15);color:#f472b6;border-color:rgba(244,114,182,.3);}
.s-skip    {background:rgba(148,163,184,.12);color:#9ca3af;border-color:rgba(148,163,184,.2);}
.s-fail    {background:rgba(239,68,68,.15);color:#ef4444;border-color:rgba(239,68,68,.3);}
tr.rm td{background:rgba(34,197,94,.05)!important;}
tr.rf td{background:rgba(239,68,68,.05)!important;}
tr.rw td{background:rgba(250,204,21,.05)!important;}
</style>"""

_COLS_ALWAYS = ["SKU", "Locale", "Product URL"]
_COLS_PRICE  = ["Expected List Price", "Expected Sale Price",
                "Fetched List Price",  "Fetched Sale Price",
                PRICE_COL]
_COLS_ATB    = [ATB_COL]

def _display_cols_for_mode(mode: str):
    cols = list(_COLS_ALWAYS)
    if mode != "atb_only":   cols += _COLS_PRICE
    if mode != "price_only": cols += _COLS_ATB
    return cols

def _build_table(df, mode="full"):
    if df.empty:
        return "<p style='color:#9ca3af;padding:8px'>No rows.</p>"
    cols = [c for c in _display_cols_for_mode(mode) if c in df.columns]
    head = "".join(f"<th>{c}</th>" for c in cols)
    # Price columns that should be displayed with clean formatting
    _PRICE_DISPLAY_COLS = {"Expected List Price", "Expected Sale Price",
                           "Fetched List Price", "Fetched Sale Price"}

    def _fmt_price_cell(v):
        """Format a price value for display: round floats, strip trailing zeros."""
        if v in ("nan", "None", "", "N/A", "N/A (ATB-only)"):
            return "—" if v in ("nan", "None", "") else _esc(v)
        try:
            fv = float(str(v).strip().lstrip("$"))
            # Format to 2 decimal places, then strip unnecessary trailing zeros
            # e.g. 27.200000000000003 → "27.2", 104.0 → "104.0", 33.60 → "33.60"
            formatted = f"{fv:.2f}"
            # Keep at least one decimal place: "104.00" → "104.0" but "33.60" stays
            if formatted.endswith("0") and not formatted.endswith(".00"):
                formatted = formatted.rstrip("0")
            elif formatted.endswith(".00"):
                formatted = formatted[:-1]  # "104.00" → "104.0"
            return _esc(formatted)
        except (ValueError, TypeError):
            return _esc(v)

    rows = []
    for _, row in df.iterrows():
        ps = str(row.get(PRICE_COL, "") or "")
        at = str(row.get(ATB_COL,   "") or "")
        p, a = ps.lower(), at.lower()
        rc = "rm" if (p == "match" or "success" in a) else \
             "rf" if (p == "not match" or "fail" in a or "error" in a) else \
             "rw" if ("no price" in p or "out of stock" in a) else ""
        cells = []
        for c in cols:
            v = str(row.get(c, "") or "")
            if c == "Product URL":
                cell = f'<a href="{_esc(v, quote=True)}" target="_blank">Open ↗</a>' if v.startswith("http") else "—"
            elif c == PRICE_COL:
                cell = _pb(v)
            elif c == ATB_COL:
                cell = _ab(v)
            elif c in _PRICE_DISPLAY_COLS:
                cell = _fmt_price_cell(v)
            else:
                cell = _esc(v) if v not in ("nan", "None", "") else "—"
            cells.append(f"<td>{cell}</td>")
        rows.append(f"<tr class='{rc}'>{''.join(cells)}</tr>")
    return (f"<div style='overflow-x:auto'><table>"
            f"<thead><tr>{head}</tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div>")

if st.session_state["result_df"] is not None:
    result_df = st.session_state["result_df"]
    stats     = st.session_state["stats"] or {}

    _run_mode = "full"
    if "ATB_MODE" in result_df.columns:
        m = result_df["ATB_MODE"].dropna().unique().tolist()
        if m: _run_mode = str(m[0])

    st.subheader("📑 Results")

    fc1, fc2, fc3 = st.columns(3)
    with fc1:
        sf = st.selectbox("Price Match", ["All","Match","Not Match","No Price Found"],
                          key="sku_pf") if _run_mode != "atb_only" else "All"
    with fc2:
        af = st.selectbox("ATB Status",
            ["All","Success Only","Failures Only","Out of Stock","App Exclusive","Store Only","Rouge Exclusive"],
            key="sku_af") if _run_mode != "price_only" else "All"
    with fc3:
        lf = st.selectbox("Locale", ["All","US","CA"], key="sku_lf")

    view = result_df.copy()
    if lf != "All" and "Locale" in view.columns:
        view = view[view["Locale"].astype(str).str.upper() == lf]
    if sf != "All" and PRICE_COL in view.columns:
        view = view[view[PRICE_COL].astype(str) == sf]
    _atb_map = {"Success Only": ("success",True), "Failures Only": ("success",False),
                "Out of Stock": ("out of stock",True), "App Exclusive": ("app exclusive",True),
                "Store Only": ("store only",True), "Rouge Exclusive": ("rouge exclusive",True)}
    if af in _atb_map and ATB_COL in view.columns:
        kw, inc = _atb_map[af]
        mask = view[ATB_COL].astype(str).str.contains(kw, case=False, na=False)
        view = view[mask if inc else ~mask]

    t_all, t_us, t_ca = st.tabs(["🟢 Filtered", "🇺🇸 US", "🇨🇦 CA"])
    with t_all:
        st.caption(f"**{len(view)} rows** matching filters")
        _st_components.html(_TBL_CSS + _build_table(view, _run_mode),
            height=min(700, max(220, 70 + len(view) * 38)), scrolling=True)
    with t_us:
        if "Locale" in result_df.columns:
            df_us = result_df[result_df["Locale"].astype(str).str.upper() == "US"]
        else:
            df_us = pd.DataFrame(columns=result_df.columns)
        _st_components.html(_TBL_CSS + _build_table(df_us, _run_mode),
            height=min(700, max(220, 70 + len(df_us) * 38)), scrolling=True)
    with t_ca:
        if "Locale" in result_df.columns:
            df_ca = result_df[result_df["Locale"].astype(str).str.upper() == "CA"]
        else:
            df_ca = pd.DataFrame(columns=result_df.columns)
        _st_components.html(_TBL_CSS + _build_table(df_ca, _run_mode),
            height=min(700, max(220, 70 + len(df_ca) * 38)), scrolling=True)

    # ── Export ─────────────────────────────────────────────────────────────────
    st.markdown("---")
    st.subheader("⬇ Export")
    ts = int(time.time())
    # Filter columns based on mode for exports
    _export_drop_price = {"Expected List Price", "Expected Sale Price",
                          "Fetched List Price", "Fetched Sale Price",
                          PRICE_COL}
    _export_drop_atb   = {ATB_COL}
    _export_df = result_df.copy()
    if _run_mode == "atb_only":
        _export_df = _export_df.drop(columns=[c for c in _export_drop_price if c in _export_df.columns])
    elif _run_mode == "price_only":
        _export_df = _export_df.drop(columns=[c for c in _export_drop_atb if c in _export_df.columns])

    # Clean floating-point noise in price columns before export
    for _pcol in ["Expected List Price", "Expected Sale Price",
                  "Fetched List Price", "Fetched Sale Price"]:
        if _pcol in _export_df.columns:
            _export_df[_pcol] = _export_df[_pcol].apply(
                lambda v: round(float(v), 2) if pd.notna(v) and isinstance(v, (int, float)) else v
            )

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="xlsxwriter") as w:
        _export_df.to_excel(w, index=False, sheet_name="All Results")
        try:
            if _run_mode != "atb_only" and PRICE_COL in _export_df.columns:
                _export_df[_export_df[PRICE_COL].astype(str) != "Match"].to_excel(
                    w, index=False, sheet_name="Failed Only")
        except Exception: pass
    buf.seek(0)
    e1, e2, e3 = st.columns(3)
    with e1:
        st.download_button("⬇ All Results (XLSX)", data=buf.getvalue(),
            file_name=f"sku_results_{ts}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True)
    with e2:
        csv_buf = io.BytesIO()
        _export_df.to_csv(csv_buf, index=False)
        csv_buf.seek(0)
        st.download_button("⬇ Raw CSV", data=csv_buf.getvalue(),
            file_name=f"sku_results_{ts}.csv", mime="text/csv",
            use_container_width=True)
    with e3:
        try:
            from pdf_report import generate_pdf_report  # type: ignore
            _locale_label = lf if lf != "All" else "All Locales"
            _pdf_df = result_df if lf == "All" else view
            pdf_bytes = generate_pdf_report(
                df=_pdf_df,
                stats=stats,
                locale_label=_locale_label,
                company_name="SKU Automation Tool",
            )
            st.download_button(
                "⬇ PDF Report",
                data=pdf_bytes,
                file_name=f"sku_report_{ts}.pdf",
                mime="application/pdf",
                use_container_width=True,
                type="primary",
            )
        except Exception as _pdf_err:
            st.error(f"PDF generation failed: {_pdf_err}")

    # ── Price CSV Exports (Markdown/Markup) ─────────────────────────────────────
    # Only show when price checking is enabled (not atb_only mode)
    if _run_mode != "atb_only":
        st.markdown("---")
        st.markdown("#### 💰 Price Update CSVs")
        st.caption("For Swagger bulk price update API (markdown/markup)")
        
        # Territory selector
        pcs1, pcs2 = st.columns([2, 1])
        with pcs1:
            st.caption("📍 Territory for price updates:")
        with pcs2:
            territory = st.radio("Territory", ["US", "CA"], horizontal=True, 
                                label_visibility="collapsed", key="price_territory")
        
        p1, p2 = st.columns(2)
        
        with p1:
            # ── Markdown CSV (for today's price mismatches) ──────────────────
            try:
                markdown_csv = generate_markdown_csv(
                    df=result_df,
                    effective_date=date.today(),
                    territory=territory,
                    price_mismatch_only=True,
                )
                st.download_button(
                    "⬇ Markdown CSV (Not Match)",
                    data=markdown_csv,
                    file_name=f"markdown_prices_{territory}_{date.today().isoformat()}.csv",
                    mime="text/csv",
                    use_container_width=True,
                    type="secondary",
                )
                st.caption("📌 Today's price mismatches (markdown_flag=Y)")
            except Exception as _md_err:
                st.error(f"Markdown CSV failed: {_md_err}")
        
        with p2:
            # ── Markup CSV (for price restore after deals end) ───────────────
            try:
                markup_csv = generate_markup_csv(
                    df=result_df,
                    effective_date=date.today(),
                    territory=territory,
                    still_discounted_only=True,
                )
                st.download_button(
                    "⬇ Markup CSV (Restore Price)",
                    data=markup_csv,
                    file_name=f"markup_prices_{territory}_{date.today().isoformat()}.csv",
                    mime="text/csv",
                    use_container_width=True,
                    type="secondary",
                )
                st.caption("📌 Still discounted SKUs (markdown_flag=N)")
            except Exception as _mu_err:
                st.error(f"Markup CSV failed: {_mu_err}")

    # ── Summary ────────────────────────────────────────────────────────────────
    st.markdown("---")
    st.subheader("📊 Summary")
    dur = stats.get("duration_sec", 0)
    m, s = divmod(int(dur), 60)
    k1, k2, k3 = st.columns(3)
    k1.metric("📦 Total SKUs", stats.get("total", len(result_df)))
    k2.metric("⏱ Total Time",  f"{m}m {s}s")
    k3.metric("⚡ SKUs/sec",   f"{stats.get('skus_per_sec', 0):.2f}")

    st.markdown("---")
    with st.expander("🧾 Logs"):
        try:
            from sku_engine import get_log_file_path  # type: ignore
            with open(get_log_file_path(), encoding="utf-8") as f:
                st.text_area("Logs", value=f.read(), height=500)
        except Exception:
            st.info("No logs yet.")
else:
    st.info("Results will appear here after processing.")