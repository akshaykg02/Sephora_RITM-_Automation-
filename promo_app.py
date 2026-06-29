"""
promo_app.py — Streamlit UI for Promo Code Validator
=====================================================
render_promo_page() is the public entry point — called from app.py.
"""

import io
import time
import threading as _threading
from html import escape as _esc
from typing import Optional
import pandas as pd
import streamlit as st

from promo_engine import run_promo_automation  # type: ignore


def _safe_url(url: str) -> str:
    """Only allow http/https URLs in rendered links."""
    u = (url or "").strip()
    if u and u.lower().startswith(("http://", "https://")):
        return u
    return ""


# ─── Status badge HTML ──────────────────────────────────────────────────────

def _badge(cls: str, label: str) -> str:
    return f'<span class="status-badge {cls}">{_esc(label)}</span>'


def _promo_status_badge(status: str) -> str:
    s = (status or "").strip().lower()
    if s == "applied":
        return _badge("s-match", "✓ Applied")
    if s == "failed":
        return _badge("s-nomatch", "✗ Failed")
    if s == "error":
        return _badge("s-fail", "⚠ Error")
    if s == "stopped":
        return _badge("s-skip", "⏹ Stopped")
    if s == "skipped":
        return _badge("s-na", "— Skipped")
    if s == "unknown":
        return _badge("s-noprice", "? Unknown")
    return _badge("s-na", status or "—")


def _atb_status_badge(status: str) -> str:
    s = (status or "").strip().lower()
    if s == "ok":
        return _badge("s-atb-ok", "✓ Added")
    if "out of stock" in s:
        return _badge("s-oos", "Out of Stock")
    if "stopped" in s:
        return _badge("s-skip", "⏹ Stopped")
    if s:
        return _badge("s-fail", status)
    return _badge("s-na", "—")


# ─── Results Table ───────────────────────────────────────────────────────────

def _render_results_table(df: pd.DataFrame) -> str:
    """Build an HTML table for promo results."""
    rows_html = []
    for _, row in df.iterrows():
        sku = _esc(str(row.get("SKU", "")))
        pid = _esc(str(row.get("Product ID", "")))
        locale = _esc(str(row.get("Locale", "")))
        promo = _esc(str(row.get("Promo Code", "")))
        atb_badge = _atb_status_badge(str(row.get("ATB Status", "")))
        promo_badge = _promo_status_badge(str(row.get("Promo Status", "")))
        message = _esc(str(row.get("Promo Message", "")))
        label = _esc(str(row.get("Promo Label", "")))
        url = _safe_url(str(row.get("Product URL", "")))

        sku_link = f'<a href="{_esc(url)}" target="_blank" style="color:#60a5fa">{sku}</a>' if url else sku

        rows_html.append(f"""<tr>
            <td>{sku_link}</td>
            <td>{pid}</td>
            <td>{locale}</td>
            <td><code style="color:#c084fc;background:rgba(167,139,250,.12);padding:2px 6px;border-radius:4px">{promo}</code></td>
            <td>{atb_badge}</td>
            <td>{promo_badge}</td>
            <td style="font-size:.78rem;color:#9ca3af;max-width:320px">{message}</td>
            <td style="font-size:.78rem;color:#a78bfa">{label}</td>
        </tr>""")

    return f"""
    <div style="overflow-x:auto;border-radius:12px;border:1px solid rgba(255,255,255,.06);margin-top:12px">
    <table style="width:100%;border-collapse:collapse;font-size:.82rem">
    <thead>
        <tr style="background:rgba(255,255,255,.04);text-align:left">
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">SKU</th>
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">Product ID</th>
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">Locale</th>
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">Promo Code</th>
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">ATB</th>
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">Promo Status</th>
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">Message</th>
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">Promo Label</th>
        </tr>
    </thead>
    <tbody>
        {''.join(rows_html)}
    </tbody>
    </table></div>
    """


# ─── Stats Cards ─────────────────────────────────────────────────────────────

def _render_stats(stats: dict) -> None:
    cols = st.columns(7)
    with cols[0]:
        st.metric("Total", stats.get("total", 0))
    with cols[1]:
        st.metric("✓ Applied", stats.get("applied", 0))
    with cols[2]:
        st.metric("✗ Failed", stats.get("failed", 0))
    with cols[3]:
        st.metric("⚠ Error", stats.get("error", 0))
    with cols[4]:
        st.metric("— Skipped", stats.get("skipped", 0) + stats.get("unknown", 0))
    with cols[5]:
        duration = stats.get("duration_sec", 0)
        st.metric("⏱ Duration", f"{duration:.0f}s")
    with cols[6]:
        throughput = stats.get("skus_per_sec", 0)
        st.metric("⚡ Speed", f"{throughput:.2f}/s")


# ─── Export to Excel ─────────────────────────────────────────────────────────

def _export_excel(df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="xlsxwriter") as writer:
        df.to_excel(writer, index=False, sheet_name="Promo Results")
        workbook = writer.book
        worksheet = writer.sheets["Promo Results"]

        # Column widths
        col_widths = {"SKU": 14, "Product ID": 14, "Locale": 8, "Promo Code": 16,
                      "Product URL": 40, "ATB Status": 14, "Promo Status": 14,
                      "Promo Message": 50, "Promo Label": 24}
        for i, col in enumerate(df.columns):
            width = col_widths.get(col, 14)
            worksheet.set_column(i, i, width)

        # Header format
        header_fmt = workbook.add_format({
            "bold": True, "bg_color": "#1e293b", "font_color": "#e2e8f0",
            "border": 1, "border_color": "#334155",
        })
        for i, col in enumerate(df.columns):
            worksheet.write(0, i, col, header_fmt)

        # Conditional formatting for Promo Status column
        status_col_idx = list(df.columns).index("Promo Status") if "Promo Status" in df.columns else -1
        if status_col_idx >= 0:
            green_fmt = workbook.add_format({"bg_color": "#064e3b", "font_color": "#34d399"})
            red_fmt = workbook.add_format({"bg_color": "#7f1d1d", "font_color": "#fca5a5"})
            yellow_fmt = workbook.add_format({"bg_color": "#713f12", "font_color": "#fde68a"})

            last_row = len(df)
            col_letter = chr(ord('A') + status_col_idx)
            rng = f"{col_letter}2:{col_letter}{last_row + 1}"
            worksheet.conditional_format(rng, {"type": "text", "criteria": "containing",
                                               "value": "Applied", "format": green_fmt})
            worksheet.conditional_format(rng, {"type": "text", "criteria": "containing",
                                               "value": "Failed", "format": red_fmt})
            worksheet.conditional_format(rng, {"type": "text", "criteria": "containing",
                                               "value": "Error", "format": yellow_fmt})

    return buf.getvalue()


# ═════════════════════════════════════════════════════════════════════════════
# PUBLIC PAGE ENTRY POINT
# ═════════════════════════════════════════════════════════════════════════════

def render_promo_page() -> None:
    """Render the Promo Code Validator page."""

    # ── Session state defaults ───────────────────────────────────────────────
    for key, default in {
        "promo_input_df": None,
        "promo_result_df": None,
        "promo_stats": None,
        "promo_processing": False,
        "promo_start_time": None,
    }.items():
        if key not in st.session_state:
            st.session_state[key] = default

    # ── Header ───────────────────────────────────────────────────────────────
    st.markdown("""
    <div style="margin-bottom:18px">
        <h1 style="margin:0;font-size:1.8rem;font-weight:800;
            background:linear-gradient(135deg,#a78bfa,#6366f1);
            -webkit-background-clip:text;-webkit-text-fill-color:transparent">
            🎫 Promo Code Validator
        </h1>
        <p style="color:#6b7280;font-size:.88rem;margin:4px 0 0">
            Validate promotion codes on Sephora — add product to basket,
            apply promo, and capture the result.
        </p>
    </div>""", unsafe_allow_html=True)

    # ── Sidebar upload ───────────────────────────────────────────────────────
    with st.sidebar:
        st.markdown("#### 📤 Upload Promo Input")
        promo_file = st.file_uploader(
            "Promo file", type=["xlsx", "xls", "csv"],
            label_visibility="collapsed", key="promo_uploader",
        )
        st.markdown("---")
        st.markdown("""
        <div style='background:rgba(167,139,250,.08);border:1px solid rgba(167,139,250,.25);
         border-radius:10px;padding:12px 14px;font-size:.8rem;color:#a78bfa'>
          📝 <b>Required columns:</b><br>
          <span style='color:#9ca3af;font-size:.75rem'>
            SKU &nbsp;·&nbsp; Product ID &nbsp;·&nbsp; Locale &nbsp;·&nbsp; Promo Code
          </span>
        </div>""", unsafe_allow_html=True)

    # ── Main content ─────────────────────────────────────────────────────────
    col_main, col_side = st.columns([3, 2])

    with col_main:
        if promo_file is not None:
            try:
                if promo_file.name.endswith(".csv"):
                    df_raw = pd.read_csv(promo_file)
                else:
                    df_raw = pd.read_excel(promo_file)

                df_clean = df_raw.drop_duplicates().reset_index(drop=True)
                st.session_state["promo_input_df"] = df_clean

                st.subheader("📋 Input Preview")
                st.dataframe(df_clean.head(20), use_container_width=True)
                st.caption(f"Rows: {len(df_raw)} • Unique: {len(df_clean)}")

                # Validate required columns
                required = ["SKU", "Promo Code"]
                missing = [c for c in required if c not in df_clean.columns]
                if missing:
                    st.warning(f"Missing required columns: {', '.join(missing)}", icon="⚠️")

                # Warn about optional columns
                optional = ["Product ID", "Locale"]
                miss_opt = [c for c in optional if c not in df_clean.columns]
                if miss_opt:
                    st.info(
                        f"Optional columns not found: {', '.join(miss_opt)}. "
                        "Defaults will be used (US locale, CMS Product ID lookup).",
                        icon="ℹ️",
                    )

            except Exception as e:
                st.error(f"File read error: {e}")
        else:
            st.info("Upload your promo input file from the sidebar to start.")

    with col_side:
        st.subheader("⚙ Run Promo Check")

        # ── Sephora Login Credentials ────────────────────────────────────────
        st.markdown("""
        <div style='background:rgba(99,102,241,.08);border:1px solid rgba(99,102,241,.25);
         border-radius:10px;padding:12px 14px;font-size:.8rem;color:#818cf8;margin-bottom:12px'>
          🔐 <b>Sephora Login</b> (required for member-only promos)<br>
          <span style='color:#9ca3af;font-size:.75rem'>
            Account tiers: Insider · VIB · Rouge
          </span>
        </div>""", unsafe_allow_html=True)

        sephora_email = st.text_input(
            "Email Address", key="sephora_email",
            placeholder="your@email.com",
        )
        sephora_password = st.text_input(
            "Password", key="sephora_password",
            type="password",
            placeholder="••••••••",
        )
        st.markdown("<div style='height:8px'></div>", unsafe_allow_html=True)

        input_df = st.session_state.get("promo_input_df")

        if input_df is not None:
            st.metric("Total Rows", len(input_df))
            promo_codes = input_df["Promo Code"].dropna().nunique() if "Promo Code" in input_df.columns else 0
            st.metric("Unique Promos", promo_codes)

            run_btn = st.button(
                "▶ Run Promo Validation", type="primary",
                disabled=st.session_state["promo_processing"],
            )

            if run_btn and not st.session_state["promo_processing"]:
                if "Promo Code" not in input_df.columns:
                    st.error("Missing required column: Promo Code")
                elif "SKU" not in input_df.columns:
                    st.error("Missing required column: SKU")
                else:
                    st.session_state["promo_processing"] = True
                    st.session_state["promo_result_df"] = None
                    st.session_state["promo_stats"] = None
                    st.session_state["promo_start_time"] = time.time()

                    _stop_evt = _threading.Event()
                    _prog = {
                        "current": 0, "total": len(input_df),
                        "sku": "", "phase": "init",
                        "result": None, "stats": None, "error": None,
                    }
                    st.session_state["_promo_stop"] = _stop_evt
                    st.session_state["_promo_prog"] = _prog

                    _input_copy = input_df.copy()
                    _email = sephora_email.strip() if sephora_email else ""
                    _password = sephora_password if sephora_password else ""

                    def _progress_cb(current, total, sku=""):
                        _prog["current"] = current
                        _prog["total"] = total
                        _prog["sku"] = sku
                        _prog["phase"] = "running"

                    def _run():
                        try:
                            credentials = None
                            if _email and _password:
                                credentials = {"email": _email, "password": _password}
                            result_df, stats = run_promo_automation(
                                _input_copy,
                                progress_cb=_progress_cb,
                                stop_event=_stop_evt,
                                credentials=credentials,
                            )
                            _prog["result"] = result_df
                            _prog["stats"] = stats
                            _prog["phase"] = "done"
                        except Exception as e:
                            _prog["error"] = str(e)
                            _prog["phase"] = "error"

                    _t = _threading.Thread(target=_run, daemon=True)
                    _t.start()
                    st.session_state["_promo_thread"] = _t
                    time.sleep(0.3)
                    st.rerun()

        # ── Progress display ─────────────────────────────────────────────────
        if st.session_state.get("promo_processing"):
            prog = st.session_state.get("_promo_prog", {})
            phase = prog.get("phase", "init")

            if phase == "error":
                st.error(f"Automation error: {prog.get('error', 'Unknown')}", icon="❌")
                st.session_state["promo_processing"] = False

            elif phase == "done":
                st.session_state["promo_result_df"] = prog.get("result")
                st.session_state["promo_stats"] = prog.get("stats")
                st.session_state["promo_processing"] = False
                st.success("Promo validation complete!", icon="✅")
                st.rerun()

            else:
                current = prog.get("current", 0)
                total = prog.get("total", 1)
                sku = prog.get("sku", "")
                pct = current / total if total > 0 else 0

                # Elapsed timer and ETA
                start_t = st.session_state.get("promo_start_time")
                elapsed = time.time() - start_t if start_t else 0
                elapsed_str = f"{int(elapsed // 60)}m {int(elapsed % 60)}s" if elapsed >= 60 else f"{int(elapsed)}s"

                if phase == "init":
                    st.info("⏳ Initializing browser...", icon="🔄")
                else:
                    st.progress(pct, text=f"Processing {current}/{total} — SKU: {sku}")

                    # Live stats row
                    throughput = current / elapsed if elapsed > 0 else 0
                    eta = (total - current) / throughput if throughput > 0 else 0
                    eta_str = f"{int(eta // 60)}m {int(eta % 60)}s" if eta >= 60 else f"{int(eta)}s"

                    st.markdown(
                        f"""<div style="display:flex;gap:24px;margin:6px 0 4px;">
                        <div><span style="color:#94a3b8;font-size:.75rem">⏱ Elapsed</span><br>
                        <span style="color:#e2e8f0;font-size:1.05rem;font-weight:600">{elapsed_str}</span></div>
                        <div><span style="color:#94a3b8;font-size:.75rem">⚡ Speed</span><br>
                        <span style="color:#e2e8f0;font-size:1.05rem;font-weight:600">{throughput:.2f}/s</span></div>
                        <div><span style="color:#94a3b8;font-size:.75rem">⏳ ETA</span><br>
                        <span style="color:#e2e8f0;font-size:1.05rem;font-weight:600">{eta_str}</span></div>
                        <div><span style="color:#94a3b8;font-size:.75rem">✅ Done</span><br>
                        <span style="color:#e2e8f0;font-size:1.05rem;font-weight:600">{current}/{total}</span></div>
                        </div>""",
                        unsafe_allow_html=True,
                    )

                # Stop button
                if st.button("⏹ Stop", key="promo_stop_btn"):
                    stop_evt = st.session_state.get("_promo_stop")
                    if stop_evt:
                        stop_evt.set()
                    st.warning("Stopping...", icon="⏹")

                # Auto-refresh via rerun with short sleep (non-blocking for Streamlit)
                time.sleep(0.5)
                st.rerun()

    # ── Results ──────────────────────────────────────────────────────────────
    result_df = st.session_state.get("promo_result_df")
    stats = st.session_state.get("promo_stats")

    if result_df is not None and not result_df.empty:
        st.markdown("---")
        st.subheader("📊 Promo Validation Results")

        if stats:
            _render_stats(stats)

        # Render HTML results table
        st.markdown(_render_results_table(result_df), unsafe_allow_html=True)

        # Export buttons
        st.markdown("---")
        exp_cols = st.columns(2)
        with exp_cols[0]:
            excel_bytes = _export_excel(result_df)
            st.download_button(
                "📥 Download Excel",
                data=excel_bytes,
                file_name="promo_results.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
            )
        with exp_cols[1]:
            csv_data = result_df.to_csv(index=False).encode("utf-8")
            st.download_button(
                "📥 Download CSV",
                data=csv_data,
                file_name="promo_results.csv",
                mime="text/csv",
                use_container_width=True,
            )
