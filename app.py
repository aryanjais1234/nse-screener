"""Streamlit dashboard.  Run:  streamlit run app.py

The scan engine runs in a background thread (one per server process), so the UI
never blocks; the page just re-reads the latest result every few seconds.
"""
from __future__ import annotations

import logging

import numpy as np
import pandas as pd
import streamlit as st
from streamlit_autorefresh import st_autorefresh

from config import SETTINGS
from scanner import ScanEngine, now_ist

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

st.set_page_config(page_title="NSE Momentum Screener", page_icon="📈", layout="wide")
st.markdown(
    """
    <style>
      .block-container {padding-top: 1.6rem;}
      div[data-testid="stMetric"] {background:#161b22; border:1px solid #262c36; padding:10px 14px; border-radius:10px;}
      div[data-testid="stMetricLabel"] p {font-size:0.8rem; opacity:.7;}
    </style>
    """,
    unsafe_allow_html=True,
)


@st.cache_resource(show_spinner="Starting scan engine…")
def get_engine() -> ScanEngine:
    engine = ScanEngine(SETTINGS)
    engine.start()
    return engine


def show_table(view: pd.DataFrame, config: dict) -> None:
    styled = view.style.apply(
        lambda row: ["background-color: rgba(0, 200, 120, 0.20)" if row["New"] else ""] * len(row), axis=1
    )
    try:  # newer Streamlit
        st.dataframe(styled, column_config=config, hide_index=True, width="stretch", height=760)
    except TypeError:  # older Streamlit
        st.dataframe(styled, column_config=config, hide_index=True, use_container_width=True, height=760)


def build_view(top: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "Rank": top["rank"].astype(int),
            "Symbol": top["symbol"],
            "CMP": top["cmp"],
            "1d Change %": top["change_pct"],
            "Vol 1d": top["vol_1d"].round().astype("int64"),
            "Avg Vol 1Wk": top["avg_vol_1w"].round().astype("int64"),
            "Volume Ratio (x)": top["vol_ratio"],
            "Momentum Score": top["score"],
            "New": top["is_new"].astype(bool),
            "Last Updated": top["last_updated"],
        }
    )


COLUMN_CONFIG = {
    "Rank": st.column_config.NumberColumn(width="small"),
    "Symbol": st.column_config.TextColumn(width="small"),
    "CMP": st.column_config.NumberColumn(format="₹%.2f"),
    "1d Change %": st.column_config.NumberColumn(format="%+.2f%%"),
    "Vol 1d": st.column_config.NumberColumn(format="%d"),
    "Avg Vol 1Wk": st.column_config.NumberColumn(format="%d"),
    "Volume Ratio (x)": st.column_config.NumberColumn(format="%.2fx"),
    "Momentum Score": st.column_config.ProgressColumn(format="%.1f", min_value=0, max_value=100),
    "New": st.column_config.CheckboxColumn("🆕 New", width="small"),
}

# ------------------------------------------------------------------ page
engine = get_engine()
st_autorefresh(interval=15_000, key="tick")  # redraw every 15s; scans run independently
state = engine.snapshot()
result, now = state["result"], now_ist()

st.title("📈 NSE Momentum & Volume-Spike Screener")

with st.sidebar:
    st.header("Controls")
    if st.button("▶ Scan now", type="primary"):
        engine.trigger_now()
        st.toast("Scan triggered")
    st.caption("Manual scans work any time and use the latest available bars.")
    st.divider()
    st.subheader("Active filters")
    st.markdown(
        f"- CMP > ₹{SETTINGS.min_price:g}\n"
        f"- Volume ratio ≥ {SETTINGS.min_vol_ratio:g}x"
        f"{' (time-adjusted)' if SETTINGS.time_adjust_volume else ''}\n"
        f"- 1d return > {SETTINGS.min_return_pct:g}%\n"
        f"- Avg 1W volume ≥ {SETTINGS.min_avg_volume:,.0f}\n"
        f"- Top {SETTINGS.top_n} by composite score"
    )
    st.caption(f"Provider: `{SETTINGS.provider}` · Universe: `{SETTINGS.universe}`")
    st.divider()
    st.subheader("Telegram")
    st.caption(f"Mode: `{SETTINGS.telegram_mode}` · {'configured ✅' if engine.notifier.enabled else 'not configured'}")
    if st.button("Send test message"):
        st.toast("Sent ✅" if engine.notifier.send_test() else "Failed - check token / chat id")

# ---- status row
c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Market", "🟢 Open" if state["market_open"] else "🔴 Closed")
nxt = state["next_run"]
c2.metric("Next scan", nxt.strftime("%a %H:%M:%S") if nxt else "-",
          delta=f"in {max(0, int((nxt - now).total_seconds() // 60))} min" if nxt else None, delta_color="off")
c3.metric("Last scan", result.scanned_at.strftime("%H:%M:%S") if result else "-")
c4.metric("Universe scanned", f"{result.snapshot_size:,}" if result and result.snapshot_size else "-")
c5.metric("Passing filters", f"{result.candidates}" if result else "-")

if state["running"]:
    st.info("⏳ Scan in progress…")
if state["last_error"]:
    st.warning(f"Last scheduled scan problem: {state['last_error']}")

if result is None:
    st.info("Waiting for the first scan. Click **Scan now** in the sidebar to run one immediately.")
else:
    if result.status in {"stale", "no_data"} or result.message:
        st.warning(result.message) if result.status != "ok" else st.caption(result.message)
    if result.status == "restored":
        st.caption(f"Saved scan from {result.scanned_at:%d %b %H:%M:%S}.")
    if len(result.top):
        view = build_view(result.top)
        n_new = int(view["New"].sum())
        st.subheader(f"Top {len(view)} · {n_new} new this scan" if n_new else f"Top {len(view)}")
        show_table(view, COLUMN_CONFIG)
        st.download_button("⬇ Download CSV", view.to_csv(index=False).encode(), "nse_top20.csv", "text/csv")
    elif result.status == "ok":
        st.info("No stocks pass all filters right now.")

hist = state["history"]
if hist:
    with st.expander(f"Today's scan history ({len(hist)} scans)"):
        st.dataframe(pd.DataFrame(hist).iloc[::-1], hide_index=True)

st.caption(
    "For information only, not investment advice. Free data sources can be delayed; "
    "verify prices on your broker terminal before acting."
)
