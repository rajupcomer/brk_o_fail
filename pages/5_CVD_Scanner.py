"""
CVD Scanner - Cumulative Volume Delta dashboard
================================================
Shows a TradingView-style Cumulative Volume Delta (CVD) candlestick chart
(with a zero mid-line) for NIFTY, BANKNIFTY, FINNIFTY (CNXFINANCE) and
NIFTY IT (CNXIT) on a single screen, with a timeframe selector and
per-panel expand/collapse.

HOW CVD IS COMPUTED
--------------------
tvDatafeed only returns OHLCV bars (no raw tick / bid-ask data), so this
replicates TradingView's own approach for building CVD from bar data:

  1. Fetch a LOW timeframe (1 minute) series for the lookback window.
  2. Classify each 1-minute bar's volume as buy or sell:
        close > open  -> +volume (buy)
        close < open  -> -volume (sell)
        close == open ->  0
  3. Cumulatively sum that per-minute delta (optionally resetting at the
     start of each session/day - this matches TradingView's default
     "reset every day" behaviour for intraday CVD).
  4. Resample the resulting cumulative-delta series into OHLC candles at
     whatever timeframe you pick (5 min, 15 min, 1H, 1D, ...), exactly the
     way a price series is turned into candles. That gives you real
     open/high/low/close CVD candles, not just a single line.

DATA SOURCE / ASSUMPTIONS (please verify and edit if needed)
--------------------------------------------------------------
- Uses tvDatafeed (unofficial TradingView scraper library) in anonymous /
  guest mode, as requested. Guest mode has tighter rate limits and TV may
  block or throttle heavy polling - keep auto-refresh intervals modest
  (60s+) and avoid hammering it.
- Symbols default to the exact ones you use elsewhere (NIFTY, BANKNIFTY,
  CNXFINANCE, CNXIT on NSE). Spot indices sometimes report zero/blank
  volume on TradingView. If a panel shows a flat CVD line, flip the
  "Use futures volume proxy" toggle in the sidebar, which switches to the
  continuous futures contract (NIFTY1!, BANKNIFTY1!, FINNIFTY1!) for that
  symbol's volume instead - edit FUT_MAP below if your broker/TV uses
  different continuous-contract tickers.
- tvDatafeed is an unofficial, community-maintained library that scrapes
  TradingView; it isn't an official API and can break or run against TV's
  terms of use - use at your own discretion, ideally with a paid TV
  account for reliability.

USAGE
-----
Drop this file into your existing app's `pages/` folder (rename with your
usual numeric prefix, e.g. `4_CVD_Scanner.py`) alongside your fractal /
option-strike scanner pages, or run standalone:

    pip install streamlit plotly pandas git+https://github.com/rongardF/tvdatafeed.git
    streamlit run CVD_Scanner.py
"""

from __future__ import annotations

import streamlit as st
import pandas as pd
import numpy as np
import plotly.graph_objects as go
from datetime import datetime

from tvDatafeed import TvDatafeed, Interval

st.set_page_config(page_title="CVD Scanner", layout="wide")

# ----------------------------------------------------------------------
# CONFIG - edit symbols here if your TradingView tickers differ
# ----------------------------------------------------------------------
SYMBOL_MAP = {
    "NIFTY 50":        ("NIFTY",      "NSE"),
    "BANK NIFTY":      ("BANKNIFTY",  "NSE"),
    "NIFTY FIN SERVICE": ("CNXFINANCE", "NSE"),
    "NIFTY MID SELECT" : ("NIFTY_MID_SELECT", "NSE"),
    "NIFTY IT":        ("CNXIT",      "NSE"),
    "HDFCBANK":        ("HDFCBANK",   "NSE"),
    "RELIANCE":        ("RELIANCE",    "NSE"),
}

# Continuous-futures fallback, used when "Use futures volume proxy" is on
FUT_MAP = {
    "NIFTY 50":          ("NIFTY1!",     "NSE"),
    "BANK NIFTY":        ("BANKNIFTY1!", "NSE"),
    "NIFTY FIN SERVICE": ("FINNIFTY1!",  "NSE"),
    "NIFTY MID SELECT" : ("NIFTY_MID_SELECT", "NSE"),
    "NIFTY IT":          ("CNXIT",       "NSE"),
    "HDFCBANK":        ("HDFCBANK",   "NSE"),    # no liquid IT futures - keep spot
    "RELIANCE":        ("RELIANCE",    "NSE"),
}

TF_OPTIONS = {
    "3 min":  "3min",
    "5 min":  "5min",
    "15 min": "15min",
    "30 min": "30min",
    "1 Hour":  "1h",
    "1 Day":   "1D",
}

# ----------------------------------------------------------------------
# TV connection (cached so we don't reconnect on every rerun)
# ----------------------------------------------------------------------
@st.cache_resource
def get_tv():
    return TvDatafeed()  # anonymous / guest mode


@st.cache_data(ttl=60, show_spinner=False)
def fetch_1min(symbol: str, exchange: str, n_bars: int):
    tv = get_tv()
    df = tv.get_hist(symbol=symbol, exchange=exchange,
                      interval=Interval.in_1_minute, n_bars=n_bars)
    if df is None or df.empty:
        return None
    df = df.rename(columns=str.lower)
    # ------------------------------------------------------------------
    # SERVER TIMEZONE FIX (Locks chart to Indian Standard Time)
    #  Enable below time zone code ONLY IF DEPLOY otherwise for local use  comment below
    # ------------------------------------------------------------------
    try:
        if df.index.tz is not None:
            # If the data comes with timezone details, convert directly to IST
            df.index = df.index.tz_convert('Asia/Kolkata').tz_localize(None)
        else:
            # If it's a raw/naive timestamp, treat it as UTC, convert to IST,
            # and strip the zone info so Plotly can't warp it back to UTC.
            df.index = df.index.tz_localize('UTC').tz_convert('Asia/Kolkata').tz_localize(None)
    except Exception:
        # Safe fallback: if it's already in IST or matching format, leave it
        pass
    # ------------------------------------------------------------------

    return df


# ----------------------------------------------------------------------
# CVD math
# ----------------------------------------------------------------------
def compute_intrabar_delta(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["delta"] = np.where(
        df["close"] > df["open"], df["volume"],
        np.where(df["close"] < df["open"], -df["volume"], 0)
    )
    return df


def compute_cvd(df: pd.DataFrame, reset_daily: bool) -> pd.DataFrame:
    df = compute_intrabar_delta(df)
    if reset_daily:
        df["cvd"] = df.groupby(df.index.date)["delta"].cumsum()
    else:
        df["cvd"] = df["delta"].cumsum()
    return df


def resample_cvd_ohlc(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    ohlc = df["cvd"].resample(rule).ohlc()
    ohlc = ohlc.dropna(how="all")
    return ohlc


SESSION_START = "09:15"
SESSION_END = "15:30"


def filter_to_session(ohlc: pd.DataFrame, only_latest_session: bool) -> tuple[pd.DataFrame, pd.Timestamp | None]:
    """Keep only the most recent trading day present in the data (i.e. 'today'
    during market hours, or the last completed session otherwise)."""
    if ohlc.empty or not only_latest_session:
        return ohlc, None
    latest_date = ohlc.index[-1].date()
    filtered = ohlc[ohlc.index.date == latest_date]
    return filtered, pd.Timestamp(latest_date)


def make_cvd_figure(ohlc: pd.DataFrame, title: str, height: int,
                     session_date: pd.Timestamp | None = None) -> go.Figure:
    fig = go.Figure()
    colors_up = "#26a69a"
    colors_down = "#ef5350"

    fig.add_trace(go.Candlestick(
        x=ohlc.index, open=ohlc["open"], high=ohlc["high"],
        low=ohlc["low"], close=ohlc["close"],
        increasing_line_color=colors_up, decreasing_line_color=colors_down,
        name="CVD",
        hoverlabel=dict(
            font_size=16,  # Increases the text size inside the top candlestick info bar
            font_family="Arial"
        )
    ))

    # zero mid-line
    fig.add_hline(y=0, line_width=1.5, line_dash="dash", line_color="white")

    fig.update_layout(
        title=dict(
            text=title,
            font=dict(size=18)  # Increased main chart title font size
        ),
        height=height,
        margin=dict(l=40, r=20, t=40, b=20),
        xaxis_rangeslider_visible=False,
        template="plotly_dark",
        showlegend=False,
    )
    fig.update_xaxes(showgrid=False,
                     tickfont=dict(size=14, color="white"),  # Increases font size of X-axis dates/times
     )
    if session_date is not None:
        # Fix the x-range to the full NSE session so candles are sized to
        # fill the chart instead of clustering tiny on the left - no zoom needed.
        day = session_date.strftime("%Y-%m-%d")
        fig.update_xaxes(
            range=[f"{day} {SESSION_START}:00", f"{day} {SESSION_END}:00"],
            rangebreaks=[dict(bounds=["sat", "mon"])],
        )
    fig.update_yaxes(
        showgrid=True, gridcolor="rgba(128,128,128,0.15)",
        #title="CVD",
        title=dict(
            text="CVD",
            font=dict(size=16, color="white")  # Increases font size of the Y-axis title label
        ),
        tickfont=dict(size=14, color="white"),  # Increases font size of Y-axis numeric scale value
        autorange=True,
    )
    return fig


# ----------------------------------------------------------------------
# Sidebar settings
# ----------------------------------------------------------------------
st.sidebar.header("CVD Settings")

tf_label = st.sidebar.selectbox("Chart timeframe", list(TF_OPTIONS.keys()), index=1)  # default 5 min
tf_rule = TF_OPTIONS[tf_label]

only_latest_session = st.sidebar.checkbox(
    "Show only today's session", value=True,
    help="Fits the chart to just the latest trading day's candles at the chosen timeframe, sized to fill the view without needing to zoom.",
)

lookback_bars = st.sidebar.slider(
    "1-min lookback bars (base resolution)", min_value=375, max_value=10000,
    value=3000, step=375,
    help="375 bars = 1 NSE trading day. tvDatafeed guest mode may cap how far back it will actually return.",
)

reset_daily = st.sidebar.checkbox("Reset CVD every session (day)", value=True)

use_futures = st.sidebar.checkbox(
    "Use futures volume proxy", value=False,
    help="Spot indices often report zero volume on TradingView. Enable this to pull volume from the continuous futures contract instead.",
)

auto_refresh = st.sidebar.checkbox("Auto-refresh", value=False)
refresh_secs = st.sidebar.number_input(
    "Refresh interval (seconds)", min_value=30, max_value=600, value=60, step=15,
    disabled=not auto_refresh,
)

if st.sidebar.button("Refresh now"):
    fetch_1min.clear()

st.sidebar.caption(
    "CVD approximated from 1-min bar direction (close vs open), matching "
    "TradingView's own lower-timeframe CVD method. Guest/anonymous TV "
    "access - keep refresh interval reasonable."
)

if auto_refresh:
    st_autorefresh_ms = refresh_secs * 1000
    try:
        from streamlit_autorefresh import st_autorefresh
        st_autorefresh(interval=st_autorefresh_ms, key="cvd_autorefresh")
    except ImportError:
        st.sidebar.warning(
            "Install `streamlit-autorefresh` (`pip install streamlit-autorefresh`) "
            "for auto-refresh, or use the 'Refresh now' button."
        )

# ----------------------------------------------------------------------
# Expand/collapse state
# ----------------------------------------------------------------------
if "expanded_panel" not in st.session_state:
    st.session_state.expanded_panel = None


def render_panel(name: str, container):
    symbol_map_active = FUT_MAP if use_futures else SYMBOL_MAP
    symbol, exchange = symbol_map_active[name]

    with container:
        header_col, btn_col = st.columns([6, 1])
        header_col.subheader(f"{name}  `{symbol} ({exchange})`")
        is_expanded = st.session_state.expanded_panel == name
        btn_label = "Collapse" if is_expanded else "Expand"
        if btn_col.button(btn_label, key=f"btn_{name}"):
            st.session_state.expanded_panel = None if is_expanded else name
            st.rerun()

        try:
            raw = fetch_1min(symbol, exchange, lookback_bars)
        except Exception as e:
            st.error(f"Data fetch failed for {name}: {e}")
            return

        if raw is None or raw.empty:
            st.warning(f"No data returned for {symbol} ({exchange}). Check the symbol/exchange mapping.")
            return

        cvd_1min = compute_cvd(raw, reset_daily=reset_daily)
        ohlc = resample_cvd_ohlc(cvd_1min, tf_rule)

        if ohlc.empty:
            st.warning("Not enough data to build CVD candles at this timeframe.")
            return

        ohlc_view, session_date = filter_to_session(ohlc, only_latest_session)
        if ohlc_view.empty:
            ohlc_view, session_date = ohlc, None  # fallback if filtering wiped everything

        last_cvd = ohlc_view["close"].iloc[-1]
        delta_color = "green" if last_cvd >= 0 else "red"
        session_note = f" · Session: {session_date.strftime('%d-%b-%Y')}" if session_date is not None else ""
        st.markdown(
            f"Last CVD: :{delta_color}[**{last_cvd:,.0f}**]  ·  "
            f"Timeframe: {tf_label}  ·  Candles: {len(ohlc_view)}{session_note}"
        )

        height = 750 if is_expanded else 450
        fig = make_cvd_figure(ohlc_view, title="", height=height, session_date=session_date)
        st.plotly_chart(fig, use_container_width=True, key=f"chart_{name}")


st.title("Cumulative Volume Delta Scanner")
st.caption(
    f"NIFTY · BANK NIFTY · NIFTY FIN SERVICE · NIFTY IT  —  "
    f"{tf_label} candles, refreshed as of {datetime.now().strftime('%H:%M:%S')}"
)

names = list(SYMBOL_MAP.keys())

# One chart at a time, stacked full-width, in order.
if st.session_state.expanded_panel in names:
    # Show the expanded one first, then the rest collapsed below.
    ordered = [st.session_state.expanded_panel] + [n for n in names if n != st.session_state.expanded_panel]
else:
    ordered = names

for i, panel_name in enumerate(ordered):
    render_panel(panel_name, st.container())
    if i < len(ordered) - 1:
        st.divider()
