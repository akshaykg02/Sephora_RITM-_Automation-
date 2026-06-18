"""
ar_app.py — Streamlit UI for Auto-Replenishment Detection
===========================================================
render_ar_page() is the public entry point — called from app.py.
"""

import io
import time
import threading as _threading
from html import escape as _esc
from typing import Optional

import pandas as pd
import streamlit as st

from ar_engine import run_ar_automation, generate_executive_summary  # type: ignore
from ar_output import (  # type: ignore
    generate_detail_report,
    generate_summary_report,
    generate_failed_report,
    generate_combined_report,
)


def _safe_url(url: str) -> str:
    u = (url or "").strip()
    if u and u.lower().startswith(("http://", "https://")):
        return u
    return ""


# ─── Status badge HTML ──────────────────────────────────────────────────────

def _badge(cls: str, label: str) -> str:
    return f'<span class="status-badge {cls}">{_esc(label)}</span>'


def _ar_badge(available: str) -> str:
    a = (available or "").strip().lower()
    if a == "yes":
        return _badge("s-match", "✓ Available")
    if a == "no":
        return _badge("s-nomatch", "✗ Not Available")
    return _badge("s-na", available or "—")


def _scrape_badge(status: str) -> str:
    s = (status or "").strip().lower()
    if s == "success":
        return _badge("s-atb-ok", "✓ Success")
    if s == "failed":
        return _badge("s-fail", "✗ Failed")
    if s == "stopped":
        return _badge("s-skip", "⏹ Stopped")
    return _badge("s-na", status or "—")


# ─── Results Table ───────────────────────────────────────────────────────────

def _render_results_table(df: pd.DataFrame) -> str:
    rows_html = []
    for _, row in df.iterrows():
        sku = _esc(str(row.get("SKU_ID", "")))
        pid = _esc(str(row.get("PRODUCT_ID", "")))
        ar_avail = _ar_badge(str(row.get("Auto_Replenish_Available", "")))
        offer = _esc(str(row.get("Offer_Text", "")))
        savings = str(row.get("Savings_Percentage", 0))
        scrape = _scrape_badge(str(row.get("Scrape_Status", "")))
        reason = _esc(str(row.get("Failure_Reason", "")))
        url = _safe_url(str(row.get("Product_URL", "")))

        sku_link = f'<a href="{_esc(url)}" target="_blank" style="color:#60a5fa">{sku}</a>' if url else sku
        savings_display = f"{savings}%" if savings and savings != "0" else "—"

        rows_html.append(f"""<tr>
            <td>{sku_link}</td>
            <td>{pid}</td>
            <td>{ar_avail}</td>
            <td style="font-size:.78rem;color:#a78bfa">{offer}</td>
            <td style="text-align:center;font-weight:600;color:#22c55e">{savings_display}</td>
            <td>{scrape}</td>
            <td style="font-size:.78rem;color:#9ca3af;max-width:280px">{reason}</td>
        </tr>""")

    return f"""
    <div style="overflow-x:auto;border-radius:12px;border:1px solid rgba(255,255,255,.06);margin-top:12px">
    <table style="width:100%;border-collapse:collapse;font-size:.82rem">
    <thead>
        <tr style="background:rgba(255,255,255,.04);text-align:left">
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">SKU ID</th>
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">Product ID</th>
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">Auto-Replenish</th>
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">Offer Text</th>
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">Savings %</th>
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">Status</th>
            <th style="padding:10px 12px;color:#94a3b8;font-weight:600;white-space:nowrap">Failure Reason</th>
        </tr>
    </thead>
    <tbody>
        {''.join(rows_html)}
    </tbody>
    </table></div>
    """


# ─── Stats Cards ────────────────────────────────────────────────────────────

def _render_stats(stats: dict) -> None:
    cols = st.columns(8)
    with cols[0]:
        st.metric("Total", stats.get("total", 0))
    with cols[1]:
        st.metric("Unique PIDs", stats.get("unique_products", stats.get("total", 0)))
    with cols[2]:
        st.metric("✓ AR Available", stats.get("ar_available", 0))
    with cols[3]:
        st.metric("✗ No AR", stats.get("ar_not_available", 0))
    with cols[4]:
        st.metric("✓ Success", stats.get("success", 0))
    with cols[5]:
        st.metric("✗ Failed", stats.get("failed", 0))
    with cols[6]:
        duration = stats.get("duration_sec", 0)
        st.metric("⏱ Duration", f"{duration:.0f}s")
    with cols[7]:
        throughput = stats.get("skus_per_sec", 0)
        st.metric("⚡ Speed", f"{throughput:.2f}/s")


# ─── Distribution Chart ─────────────────────────────────────────────────────

def _render_distribution(stats: dict) -> None:
    dist = stats.get("savings_distribution", {})
    if not dist:
        st.info("No savings distribution data available.", icon="ℹ️")
        return

    # Build a DataFrame for the chart
    rows = []
    for k, v in sorted(dist.items(), key=lambda x: int(x[0].replace("%", "").strip())):
        rows.append({"Savings %": k, "SKU Count": v})
    dist_df = pd.DataFrame(rows)

    st.bar_chart(dist_df.set_index("Savings %"))


# ═════════════════════════════════════════════════════════════════════════════
# PUBLIC PAGE ENTRY POINT
# ═════════════════════════════════════════════════════════════════════════════

def render_ar_page() -> None:
    """Render the Auto-Replenishment Detection page."""

    # ── Session state defaults ───────────────────────────────────────────
    for key, default in {
        "ar_input_df": None,
        "ar_result_df": None,
        "ar_stats": None,
        "ar_processing": False,
        "ar_start_time": None,
    }.items():
        if key not in st.session_state:
            st.session_state[key] = default

    # ── Header ───────────────────────────────────────────────────────────
    st.markdown("""
    <div style="margin-bottom:18px">
        <h1 style="margin:0;font-size:1.8rem;font-weight:800;
            background:linear-gradient(135deg,#34d399,#06b6d4);
            -webkit-background-clip:text;-webkit-text-fill-color:transparent">
            🔄 Auto-Replenishment Detector
        </h1>
        <p style="color:#6b7280;font-size:.88rem;margin:4px 0 0">
            Detect Auto-Replenish (subscription) offers on Sephora product pages
            and extract savings percentages.
        </p>
    </div>""", unsafe_allow_html=True)

    # ── Sidebar upload ───────────────────────────────────────────────────
    with st.sidebar:
        st.markdown("#### 📤 Upload AR Input")
        ar_file = st.file_uploader(
            "AR file", type=["xlsx", "xls", "csv"],
            label_visibility="collapsed", key="ar_uploader",
        )
        st.markdown("---")
        st.markdown("""
        <div style='background:rgba(52,211,153,.08);border:1px solid rgba(52,211,153,.25);
         border-radius:10px;padding:12px 14px;font-size:.8rem;color:#34d399'>
          📝 <b>Required columns:</b><br>
          <span style='color:#9ca3af;font-size:.75rem'>
            SKU_ID &nbsp;·&nbsp; PRODUCT_ID (optional — resolved via CMS)
          </span>
        </div>""", unsafe_allow_html=True)

    # ── Main content ─────────────────────────────────────────────────────
    col_main, col_side = st.columns([3, 2])

    with col_main:
        if ar_file is not None:
            try:
                if ar_file.name.endswith(".csv"):
                    df_raw = pd.read_csv(ar_file)
                else:
                    df_raw = pd.read_excel(ar_file)

                # Fix SKU/Product ID floats from Excel (e.g. 2896215.0 → "2896215")
                for col in df_raw.columns:
                    col_upper = col.strip().upper().replace(" ", "_")
                    if col_upper in ("SKU_ID", "SKUID", "SKU", "PRODUCT_ID", "PRODUCTID", "PID"):
                        df_raw[col] = df_raw[col].apply(
                            lambda v: str(int(v)) if pd.notna(v) and isinstance(v, float) and v == int(v)
                            else str(v).strip() if pd.notna(v) else ""
                        )

                # Deduplicate only on SKU_ID column (not all columns)
                # to preserve the full input count visible to the user
                col_upper_map = {c: c.strip().upper().replace(" ", "_") for c in df_raw.columns}
                sku_col = next((c for c, u in col_upper_map.items() if u in ("SKU_ID", "SKUID", "SKU")), None)
                if sku_col:
                    df_clean = df_raw.drop_duplicates(subset=[sku_col]).reset_index(drop=True)
                else:
                    df_clean = df_raw.drop_duplicates().reset_index(drop=True)
                st.session_state["ar_input_df"] = df_clean

                st.subheader("📋 Input Preview")
                st.dataframe(df_clean.head(20), use_container_width=True)
                st.caption(f"Rows: {len(df_raw)} • Unique SKUs: {len(df_clean)}")

                # Validate required columns — flexible matching
                col_upper = [c.strip().upper().replace(" ", "_") for c in df_clean.columns]
                has_sku = any(c in ("SKU_ID", "SKUID", "SKU") for c in col_upper)
                if not has_sku:
                    st.warning("Missing required column: SKU_ID (or SKU)", icon="⚠️")

                has_pid = any(c in ("PRODUCT_ID", "PRODUCTID", "PID") for c in col_upper)
                if not has_pid:
                    st.info(
                        "PRODUCT_ID column not found — will be resolved via CMS lookup.",
                        icon="ℹ️",
                    )

            except Exception as e:
                st.error(f"File read error: {e}")
        else:
            st.info("Upload your input file from the sidebar to start.")

    with col_side:
        st.subheader("⚙ Run AR Detection")

        input_df = st.session_state.get("ar_input_df")

        if input_df is not None:
            st.metric("Total SKUs", len(input_df))

            run_btn = st.button(
                "▶ Run Auto-Replenish Detection", type="primary",
                disabled=st.session_state["ar_processing"],
            )

            if run_btn and not st.session_state["ar_processing"]:
                # Validate at least SKU column exists
                col_upper = [c.strip().upper().replace(" ", "_") for c in input_df.columns]
                has_sku = any(c in ("SKU_ID", "SKUID", "SKU") for c in col_upper)
                if not has_sku:
                    st.error("Missing required column: SKU_ID (or SKU)")
                else:
                    st.session_state["ar_processing"] = True
                    st.session_state["ar_result_df"] = None
                    st.session_state["ar_stats"] = None
                    st.session_state["ar_start_time"] = time.time()

                    _stop_evt = _threading.Event()
                    _prog = {
                        "current": 0, "total": len(input_df),
                        "sku": "", "phase": "init",
                        "result": None, "stats": None, "error": None,
                    }
                    st.session_state["_ar_stop"] = _stop_evt
                    st.session_state["_ar_prog"] = _prog

                    _input_copy = input_df.copy()

                    def _progress_cb(current, total, sku=""):
                        _prog["current"] = current
                        _prog["total"] = total
                        _prog["sku"] = sku
                        _prog["phase"] = "running"

                    def _run():
                        try:
                            result_df, stats = run_ar_automation(
                                _input_copy,
                                progress_cb=_progress_cb,
                                stop_event=_stop_evt,
                            )
                            _prog["result"] = result_df
                            _prog["stats"] = stats
                            _prog["phase"] = "done"
                        except Exception as e:
                            _prog["error"] = str(e)
                            _prog["phase"] = "error"

                    _t = _threading.Thread(target=_run, daemon=True)
                    _t.start()
                    st.session_state["_ar_thread"] = _t
                    time.sleep(0.3)
                    st.rerun()

        # ── Progress display ─────────────────────────────────────────────
        if st.session_state.get("ar_processing"):
            prog = st.session_state.get("_ar_prog", {})
            phase = prog.get("phase", "init")

            if phase == "error":
                st.error(f"Automation error: {prog.get('error', 'Unknown')}", icon="❌")
                st.session_state["ar_processing"] = False

            elif phase == "done":
                st.session_state["ar_result_df"] = prog.get("result")
                st.session_state["ar_stats"] = prog.get("stats")
                st.session_state["ar_processing"] = False
                st.success("Auto-Replenishment detection complete!", icon="✅")
                st.rerun()

            else:
                current = prog.get("current", 0)
                total = prog.get("total", 1)
                sku = prog.get("sku", "")
                pct = current / total if total > 0 else 0

                start_t = st.session_state.get("ar_start_time")
                elapsed = time.time() - start_t if start_t else 0
                elapsed_str = f"{int(elapsed // 60)}m {int(elapsed % 60)}s" if elapsed >= 60 else f"{int(elapsed)}s"

                if phase == "init":
                    st.info("⏳ Initializing browser...", icon="🔄")
                else:
                    st.progress(pct, text=f"Processing {current}/{total} — SKU: {sku}")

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
                        </div>""", unsafe_allow_html=True,
                    )

                # Stop button
                if st.button("⏹ Stop", key="ar_stop_btn"):
                    stop_evt = st.session_state.get("_ar_stop")
                    if stop_evt:
                        stop_evt.set()
                    st.warning("Stopping after current SKU...", icon="⏹")

                time.sleep(2)
                st.rerun()

    # ═════════════════════════════════════════════════════════════════════
    # RESULTS SECTION
    # ═════════════════════════════════════════════════════════════════════

    result_df = st.session_state.get("ar_result_df")
    ar_stats = st.session_state.get("ar_stats")

    if result_df is not None and ar_stats is not None:
        st.markdown("---")

        # ── Stats cards ──────────────────────────────────────────────────
        _render_stats(ar_stats)

        # ── Executive Summary ────────────────────────────────────────────
        st.markdown("---")
        col_summary, col_dist = st.columns([1, 1])

        with col_summary:
            st.subheader("📊 Executive Summary")
            summary_text = generate_executive_summary(ar_stats)
            st.code(summary_text, language=None)

        with col_dist:
            st.subheader("📈 Savings Distribution")
            _render_distribution(ar_stats)

        # ── Results table ────────────────────────────────────────────────
        st.markdown("---")
        st.subheader("📋 Detailed Results")
        html_table = _render_results_table(result_df)
        st.markdown(html_table, unsafe_allow_html=True)

        # ── Download buttons ─────────────────────────────────────────────
        st.markdown("---")
        st.subheader("📥 Download Reports")

        dl_cols = st.columns(4)

        with dl_cols[0]:
            combined_bytes = generate_combined_report(result_df, ar_stats)
            st.download_button(
                "📦 Combined Report",
                data=combined_bytes,
                file_name="Auto_Replenishment_Combined_Report.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                type="primary",
            )

        with dl_cols[1]:
            detail_bytes = generate_detail_report(result_df)
            st.download_button(
                "📋 Detail Report",
                data=detail_bytes,
                file_name="Auto_Replenishment_Detail_Report.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )

        with dl_cols[2]:
            summary_bytes = generate_summary_report(result_df, ar_stats)
            st.download_button(
                "📊 Summary Report",
                data=summary_bytes,
                file_name="Auto_Replenishment_Summary.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )

        with dl_cols[3]:
            failed_bytes = generate_failed_report(result_df)
            if failed_bytes:
                st.download_button(
                    "⚠ Failed SKUs",
                    data=failed_bytes,
                    file_name="Auto_Replenishment_Failed_SKUs.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            else:
                st.success("No failed SKUs!", icon="✅")
