from bisect import bisect_left, bisect_right
import html as _html
import io
import json
import re
import threading
import time as _time
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st
import streamlit.components.v1 as components
import yfinance as yf
from plotly.subplots import make_subplots
from streamlit_autorefresh import st_autorefresh

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
IST = ZoneInfo("Asia/Kolkata")
STATE_FILE = Path(__file__).with_name("paper_state.json")
PAPER_DAYS = 30
DEFAULT_CAPITAL = 100000
SQUARE_OFF = time(15, 15)
MAIN_URL = "https://archives.nseindia.com/content/equities/EQUITY_L.csv"
SME_URL = "https://archives.nseindia.com/emerge/corporates/content/SME_EQUITY_L.csv"
FALLBACK = ["RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "SBIN", "ITC", "LT",
            "BHARTIARTL", "TATAMOTORS", "ONGC", "NHPC", "IRFC", "YESBANK", "SUZLON"]

st.set_page_config(page_title="Trading Assistant v2.7", page_icon="📈", layout="wide")

NOTE_BG = {"info": "#1d4ed8", "success": "#15803d", "warning": "#b45309", "error": "#b91c1c", "wait": "#475569"}


def note(kind: str, text: str):
    """Solid-colour alert box with white text: readable in both light and dark themes."""
    t = _html.escape(str(text))
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    t = t.replace("\n\n", "<br><br>").replace("\n", "<br>")
    st.markdown(f'<div class="note" style="background:{NOTE_BG[kind]};color:#ffffff !important;padding:12px 14px;'
                f'border-radius:10px;margin:6px 0;line-height:1.5;font-size:0.97rem">{t}</div>',
                unsafe_allow_html=True)


def show_table(df, fmt=None, max_rows=200):
    """Themed HTML table (readable on any theme, scrolls sideways on mobile)."""
    fm = {k: (lambda v, f=f: f.format(v) if pd.notna(v) else "—") for k, f in (fmt or {}).items() if k in df.columns}
    h = df.head(max_rows).to_html(index=False, classes="tbl", border=0, escape=True, formatters=fm)
    for txt, c in (("BUY WATCH", "g"), ("SELL SETUP", "r"), ("WAIT / NO TRADE", "n"), ("TAKE PROFIT", "o"), ("EXIT", "r"), ("HOLD", "n"),
                   ("✅ BUY", "g"), ("⚠️ BUY (careful)", "o"), ("⏳ WAIT", "o"), ("❌ DO NOT BUY", "r")):
        h = h.replace(f">{txt}<", f'><span class="pill {c}">{txt}</span><')
    h = "".join(line.strip() for line in h.splitlines())
    st.markdown(f'<div class="tblwrap">{h}</div>', unsafe_allow_html=True)


# Optional password (set APP_PASSWORD in Streamlit Cloud -> Settings -> Secrets)
try:
    _pw = st.secrets.get("APP_PASSWORD")
except Exception:
    _pw = None
if _pw and not st.session_state.get("auth"):
    _entered = st.text_input("Password / கடவுச்சொல்", type="password")
    if _entered and _entered == _pw:
        st.session_state["auth"] = True
        st.rerun()
    elif _entered:
        note("error", "Wrong password")
    st.stop()


def now_ist() -> datetime:
    return datetime.now(IST)


# ----------------------------------------------------------------------------
# Session state
# ----------------------------------------------------------------------------
for k, v in {"alerted": set(), "alert_log": [], "speak_queue": [], "scan": None, "do_scan": False}.items():
    if k not in st.session_state:
        st.session_state[k] = v


def new_state(capital: float) -> dict:
    return {"start": now_ist().isoformat(), "capital": float(capital), "cash": float(capital),
            "positions": [], "closed": [], "next_id": 1}


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return new_state(DEFAULT_CAPITAL)


def save_state():
    try:
        STATE_FILE.write_text(json.dumps(st.session_state.paper, indent=1))
    except Exception:
        pass  # read-only / ephemeral hosting: state lives in the session only


if "paper" not in st.session_state:
    st.session_state.paper = load_state()
    # Safe capital migration: preserve cash, positions and history; add only the
    # difference to bring older ₹5,000 accounts up to the requested ₹1,00,000.
    _paper = st.session_state.paper
    _old_cap = float(_paper.get("capital", DEFAULT_CAPITAL) or DEFAULT_CAPITAL)
    if _old_cap < DEFAULT_CAPITAL:
        _paper["cash"] = float(_paper.get("cash", _old_cap)) + (DEFAULT_CAPITAL - _old_cap)
        _paper["capital"] = float(DEFAULT_CAPITAL)
    _paper.setdefault("positions", [])
    _paper.setdefault("closed", [])
    _paper.setdefault("next_id", 1)
    save_state()

# ----------------------------------------------------------------------------
# Sidebar
# ----------------------------------------------------------------------------
THEMES = {
    "Dark": dict(bg="#0b1220", sb="#111a2e", fg="#f8fafc", muted="#cbd5e1", card="#16223b",
                 border="#2b3a5c", accent="#3b82f6", plotly="plotly_dark"),
    "Light": dict(bg="#ffffff", sb="#f1f5f9", fg="#0f172a", muted="#475569", card="#f1f5f9",
                  border="#cbd5e1", accent="#2563eb", plotly="plotly_white"),
}

with st.sidebar:
    st.header("Settings")
    view = st.radio("View", ["Simple", "Advanced"], horizontal=True)
    simple = view == "Simple"
    mode = st.radio("1️⃣ Trading style", ["Intraday (same day)", "Swing (2–5 days)", "Both (Swing + Intraday)"], index=2)
    is_both = mode.startswith("Both")
    if is_both:
        active_scan = st.radio("Scanner view / Auto paper-trade", ["Intraday", "Swing"], horizontal=True)
        is_intraday = active_scan == "Intraday"
        st.caption("Both scanners run in the background. This selector changes the results shown; Automatic mode can paper-buy qualifying setups from BOTH scanners.")
    else:
        is_intraday = mode.startswith("Intraday")
    auto_mode = st.radio("🤖 Buy / sell mode", ["Manual (I press Paper BUY)", "Automatic (app trades paper money)"],
                         index=1).startswith("Automatic")

    st.markdown("**2️⃣ Share price filter**")
    use_price = st.checkbox("Use price filter", value=True)
    pc1, pc2 = st.columns(2)
    p_min = pc1.number_input("Min ₹", 0, 100000, 0, 10, disabled=not use_price)
    p_max = pc2.number_input("Max ₹", 0, 100000, 100000, 10, disabled=not use_price)
    price_lo, price_hi = (p_min, max(p_min, p_max)) if use_price else (0, 10**9)
    pf_text = f"₹{price_lo:,}–₹{price_hi:,}" if use_price else "off"

    query = st.text_input("3️⃣ 🔎 Search stock (name or symbol)", key="query")
    trade_cap = st.number_input("💰 Amount per trade (₹) — whole shares only", 100, 1000000, 1000, 100)

    with st.expander("⚙️ More settings"):
        no_limits = st.checkbox("♾ No limits for now (unlimited buy & sell, no daily-loss stop, no 30-day end)", value=False)
        st.caption("The limit boxes below only work when ♾ is switched off.")
        theme_name = st.radio("Theme", ["Dark", "Light"], horizontal=True)
        alert_lang = st.radio("Alert language / எச்சரிக்கை மொழி", ["Tamil + English", "Tamil", "English"])
        speak = st.checkbox("Speak alerts (browser voice)", value=False)
        boards = st.multiselect("Segment", ["Main Board", "SME"], default=["Main Board", "SME"])
        risk_pct = st.slider("Risk per trade (% of capital)", 0.1, 1.0, 0.5, 0.1)
        st.markdown("**💸 INDmoney / INDstocks charges** (edit if your plan differs)")
        free_delivery = st.checkbox("My plan has FREE delivery brokerage", value=False)
        brk_pct = st.number_input("Brokerage % of order value", 0.0, 1.0, 0.1, 0.01)
        brk_cap = st.number_input("Brokerage cap ₹ per order", 0.0, 100.0, 20.0, 1.0)
        brk_min = st.number_input("Brokerage minimum ₹ per order", 0.0, 20.0, 2.0, 0.5)
        dp_fee = st.number_input("DP charge ₹ when you SELL a delivery stock (before 18% GST)", 0.0, 50.0, 18.5, 0.5)
        stcg_pct = st.number_input("Tax on short-term delivery profit (%) — 20% + 4% cess", 0.0, 50.0, 20.8, 0.1)
        slab_pct = st.number_input("Tax on intraday profit (%) — your income-tax slab", 0.0, 50.0, 20.0, 1.0)
        mkt_filter = st.checkbox("Don't buy when Nifty 50 is in a downtrend", value=True)
        st.markdown("**📐 Opening deviation (intraday)**")
        dev_pct = st.number_input("9:20 close ± this %", 0.05, 2.0, 0.4011, 0.0001, format="%.4f")
        dev_rr = st.selectbox("Opening deviation: reward : risk", [3, 4], index=0)
        loss_limit = st.number_input("Daily loss limit (% of capital)", 0.5, 10.0, 2.0, 0.5)
        max_pos = st.number_input("Max open positions", 1, 10, 5, 1)
        max_trades_day = st.number_input("Max new trades per day", 1, 20, 5, 1)
        swing_days = st.number_input("Swing: max days to hold", 2, 30, 10, 1)
        auto_min_strats = 1  # one strategy's full rules are enough; no cross-strategy vote
        st.caption("Auto BUY: one strategy's complete rules + shared safety checks are enough. Other strategies need not match.")
        auto_max_open = st.number_input("Automatic: max trades open at once", 1, 10, 3, 1)
        refresh_seconds = st.selectbox("Market-data fetch interval (s)", [30, 60, 120], index=1)
        ui_seconds = st.selectbox("UI refresh (s) — 10 is gentler on mobile data", [1, 2, 5, 10], index=3)
        compact_chart = st.checkbox("Compact charts (mobile)", value=False)
        st.markdown("**Auto picks**")
        auto_scan = st.checkbox("Auto-scan for picks (no button needed)", value=True)
        scan_every = st.selectbox("Auto-scan every (min)", [3, 5, 10, 15], index=1)
        scan_size = st.selectbox("Stocks per auto-scan", [100, 200, 400, 800, 2000], index=2)
        safe_only = st.checkbox("Picks: safe stocks only (Main Board, EQ, liquid)", value=True)
        pick_n = st.selectbox("Stocks to line up (best first)", [5, 10, 20, 30], index=1)
        st.caption("NSE list blocked? Upload EQUITY_L.csv (Main) and/or SME_EQUITY_L.csv (file name with 'SME' = SME).")
        uploads = st.file_uploader("NSE CSV files", type="csv", accept_multiple_files=True)
        st.caption("Yahoo Finance data is free, unofficial and may be delayed.")
compact_chart = compact_chart or simple
if no_limits:
    max_pos = max_trades_day = loss_limit = auto_max_open = 10**6


def calc_charges(side: str, value: float, product: str) -> float:
    """Charges for ONE order, INDstocks style: brokerage + STT + exchange + SEBI + stamp duty + DP (delivery sell) + 18% GST."""
    if value <= 0:
        return 0.0
    delivery = product == "delivery"
    brokerage = 0.0 if (delivery and free_delivery) else max(min(value * brk_pct / 100, brk_cap), brk_min)
    exch, sebi = value * 0.00297 / 100, value * 0.0001 / 100
    if delivery:
        stt = value * 0.1 / 100
        stamp = value * 0.015 / 100 if side == "BUY" else 0.0
        dp = dp_fee if side == "SELL" else 0.0
    else:
        stt = value * 0.025 / 100 if side == "SELL" else 0.0
        stamp = value * 0.003 / 100 if side == "BUY" else 0.0
        dp = 0.0
    gst = 0.18 * (brokerage + exch + sebi + dp)
    return brokerage + stt + exch + sebi + stamp + dp + gst


def trade_economics(qty: int, buy_px: float, sell_px: float, product: str) -> dict:
    gross = (sell_px - buy_px) * qty
    ch = calc_charges("BUY", buy_px * qty, product) + calc_charges("SELL", sell_px * qty, product)
    net = gross - ch
    tax = max(net, 0.0) * (slab_pct if product == "intraday" else stcg_pct) / 100
    return dict(gross=gross, charges=ch, net=net, tax=tax, after_tax=net - tax)


prod_now = "intraday" if is_intraday else "delivery"
# average per-side % at your trade size (used only by the old approximate formulas)
fee_pct = round((calc_charges("BUY", trade_cap, prod_now) + calc_charges("SELL", trade_cap, prod_now)) / (2 * trade_cap) * 100, 4)
flat_sell_fee = 0.0

T = THEMES[theme_name]
CSS = """
.stApp, [data-testid="stAppViewContainer"], [data-testid="stMain"] { background: __BG__ !important; }
[data-testid="stHeader"] { background: __BG__ !important; }
[data-testid="stHeader"] * { color: __FG__ !important; fill: __FG__ !important; }
[data-testid="stSidebar"], [data-testid="stSidebar"] > div { background: __SB__ !important; }
.stApp h1, .stApp h2, .stApp h3, .stApp h4, .stApp p, .stApp li, .stApp label, .stApp span, .stApp summary,
.stApp small, [data-testid="stMarkdownContainer"] *, [data-testid="stWidgetLabel"] *, label * { color: __FG__ !important; }
.stApp h1, .stApp h2, .stApp h3 { font-weight: 700 !important; }
:where(.stApp *:not(.note):not(.note *):not(.pill):not(button):not(button *):not(a)) { color: __FG__ !important; }
:where([data-baseweb="popover"] *:not(button):not(button *)) { color: __FG__ !important; }
[data-baseweb="tooltip"], [data-baseweb="tooltip"] div { background: __CARD__ !important; color: __FG__ !important; }
[data-testid="stToast"], [data-testid="stToast"] > div, div[data-baseweb="toast"], div[data-baseweb="toast"] > div {
  background: #1d4ed8 !important; border-radius: 10px !important; }
[data-testid="stToast"] *, div[data-baseweb="toast"] * { color: #ffffff !important; }
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] * { color: __MUTED__ !important; opacity: 1 !important; }
[data-testid="stMetric"] { background: __CARD__; border: 1px solid __BORDER__; padding: 10px 14px; border-radius: 10px; }
[data-testid="stMetricLabel"] * { color: __MUTED__ !important; }
[data-testid="stMetricValue"] * { color: __FG__ !important; font-weight: 700; }
button[role="tab"] p { color: __FG__ !important; font-weight: 600; }
button[role="tab"][aria-selected="true"] p { color: __ACCENT__ !important; }
[data-testid="stExpander"] { background: __CARD__; border: 1px solid __BORDER__ !important; border-radius: 10px; }
[data-testid="stExpander"] summary * { color: __FG__ !important; font-weight: 600; }
[data-testid="stVerticalBlockBorderWrapper"] { border-color: __BORDER__ !important; }
input, textarea, [data-baseweb="select"] > div, [data-baseweb="input"], [data-baseweb="base-input"] {
  background: __CARD__ !important; color: __FG__ !important; border-color: __BORDER__ !important; }
[data-baseweb="select"] *, input, textarea { color: __FG__ !important; }
[data-baseweb="popover"], [data-baseweb="popover"] ul, [data-baseweb="popover"] li, [data-baseweb="menu"] {
  background: __CARD__ !important; color: __FG__ !important; }
[data-testid="stNumberInput"] button { background: __CARD__ !important; }
[data-testid="stNumberInput"] button * { color: __FG__ !important; fill: __FG__ !important; }
[data-testid="stFileUploaderDropzone"] { background: __CARD__ !important; border: 1px dashed __BORDER__; }
[data-testid="stFileUploader"] button { background: __ACCENT__ !important; }
[data-testid="stFileUploader"] button * { color: #ffffff !important; }
.stButton > button, .stDownloadButton > button { background: __ACCENT__; border: none; border-radius: 8px; font-weight: 600; }
.stButton > button *, .stDownloadButton > button * { color: #ffffff !important; }
.stButton > button:disabled { background: __BORDER__; opacity: 0.6; }
.stApp .note, .stApp .note * { color: #ffffff !important; }
.stApp .plan, .stApp .plan * { color: #ffffff !important; }
.tblwrap { overflow-x: auto; }
.tbl { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
.tbl th { background: __CARD__; text-align: left !important; padding: 8px; border-bottom: 2px solid __BORDER__; white-space: nowrap; }
.tbl td { padding: 7px 8px; border-bottom: 1px solid __BORDER__; white-space: nowrap; }
.tbl th, .tbl td { color: __FG__ !important; }
.tbl td:last-child { white-space: normal; min-width: 220px; }
.stApp .pill { display: inline-block; padding: 2px 9px; border-radius: 999px; font-weight: 700; font-size: 0.8rem; color: #ffffff !important; }
.pill.g { background: #15803d; } .pill.r { background: #b91c1c; } .pill.o { background: #b45309; } .pill.n { background: #475569; }
@media (max-width: 640px) {
  .block-container { padding: 1rem 0.6rem !important; }
  h1 { font-size: 1.5rem !important; }
  [data-testid="stMetricValue"] { font-size: 1.15rem !important; }
}
"""
for _k, _v in (("BG", T["bg"]), ("SB", T["sb"]), ("FG", T["fg"]), ("MUTED", T["muted"]), ("CARD", T["card"]),
               ("BORDER", T["border"]), ("ACCENT", T["accent"])):
    CSS = CSS.replace(f"__{_k}__", _v)
st.markdown(f"<style>{CSS}</style>", unsafe_allow_html=True)

# Pause the 1-second refresh while the scanner runs, otherwise reruns would interrupt it.
if not st.session_state.do_scan:
    st_autorefresh(interval=ui_seconds * 1000, key="ui_refresh")

st.title("Trading Assistant v2.6")
st.caption("Educational paper-trading prototype | No broker orders | Not investment advice | Data may be delayed")
with st.expander("❓ How to use — 4 steps / எப்படி பயன்படுத்துவது", expanded=simple):
    st.markdown("""
**1. Choose (left sidebar — on mobile tap the ❯ arrow at top-left):** Intraday, Swing, or Both scanners → price range → search → pick the stock. In Both mode, choose which scanner to view and auto-paper-trade.
**2. Read the big colour box:**
✅ **BUY** = buy now (🔵 buy price, 🔴 stop-loss, 🟢 target are shown) · ⏳ **WAIT** = good stock, wrong time · ❌ **DO NOT BUY** = skip it.
**3. Practice first:** Automatic mode can paper-buy multiple qualifying setups (within configured limits), or use **Paper BUY** manually. Each strategy has its own required rules; every core rule and the shared stop-loss / minimum 1:2 risk:reward checks must pass. The app tracks each trade's rules, stop/target and result.
**4. Find ideas:** open the **Find stocks** tab → *Run scanner* → pick a 🟢 BUY WATCH stock.
**Real money (later):** place the order yourself in your broker app with a stop-loss. This app never places orders.

பச்சை = வாங்கும் கவனிப்பு · சிவப்பு = விற்க/வெளியேறு · ஆரஞ்சு = லாபம் எடு · சாம்பல் = காத்திரு.
""")


# ----------------------------------------------------------------------------
# Alerts (Tamil + English)
# ----------------------------------------------------------------------------
def alert(key: str, en: str, ta: str, trade_id=None):
    if key in st.session_state.alerted:
        return
    st.session_state.alerted.add(key)
    msg = {"Tamil + English": f"{ta}\n{en}", "Tamil": ta, "English": en}[alert_lang]
    st.session_state.alert_log.insert(0, {"time": now_ist().strftime("%d %b %H:%M:%S"), "message": msg,
                                          "trade_id": trade_id, "key": str(key)})
    st.session_state.alert_log = st.session_state.alert_log[:100]
    st.toast(msg, icon="🔔")
    if speak:
        if alert_lang in ("Tamil + English", "Tamil"):
            st.session_state.speak_queue.append((ta, "ta-IN"))
        if alert_lang in ("Tamil + English", "English"):
            st.session_state.speak_queue.append((en, "en-IN"))


# ----------------------------------------------------------------------------
# Universe
# ----------------------------------------------------------------------------
def parse_nse(d: pd.DataFrame, board: str) -> pd.DataFrame:
    d.columns = [c.strip() for c in d.columns]
    sym = d["SYMBOL"].astype(str).str.strip()
    name = d["NAME OF COMPANY"].astype(str).str.strip() if "NAME OF COMPANY" in d else sym
    ser = d["SERIES"].astype(str).str.strip() if "SERIES" in d else "EQ"
    return pd.DataFrame({"Symbol": sym, "Name": name, "Board": board, "Series": ser, "Ticker": sym + ".NS"})


def fetch_csv(url: str) -> pd.DataFrame:
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/csv,*/*"}, timeout=20)
    r.raise_for_status()
    return pd.read_csv(io.StringIO(r.text))


@st.cache_data(ttl=86400, show_spinner="Loading NSE Main Board + SME lists…")
def load_universe():
    frames, notes = [], []
    for url, board in ((MAIN_URL, "Main Board"), (SME_URL, "SME")):
        try:
            frames.append(parse_nse(fetch_csv(url), board))
        except Exception as e:
            notes.append(f"{board} list unavailable ({type(e).__name__})")
    if not frames:
        fb = pd.DataFrame({"Symbol": FALLBACK, "Name": FALLBACK, "Board": "Main Board"})
        fb["Ticker"] = fb["Symbol"] + ".NS"
        fb["Series"] = "EQ"
        return fb, "Using small built-in fallback list. " + "; ".join(notes)
    return pd.concat(frames, ignore_index=True), "; ".join(notes)


universe, uni_note = load_universe()
extra = []
for f in uploads or []:
    try:
        extra.append(parse_nse(pd.read_csv(f), "SME" if "sme" in f.name.lower() else "Main Board"))
    except Exception as e:
        with st.sidebar:
            note("error", f"{f.name}: {e}")
if extra:
    universe = pd.concat([universe] + extra, ignore_index=True)
universe = universe.drop_duplicates("Ticker").reset_index(drop=True)
if uni_note and not extra:
    with st.sidebar:
        note("warning", uni_note)

uni_board = universe[universe["Board"].isin(boards)]
matches = uni_board
if query:
    q = query.strip().lower()
    matches = uni_board[uni_board["Symbol"].str.lower().str.contains(q, regex=False)
                        | uni_board["Name"].str.lower().str.contains(q, regex=False)]
if query:
    matches = (matches.assign(_x=matches["Symbol"].str.lower() != query.strip().lower())
               .sort_values(["_x", "Symbol"]).drop(columns="_x").head(400))
else:
    matches = matches.sort_values("Symbol").head(400)
if matches.empty:
    note("warning", "No stocks match your search / segment selection.")
    st.stop()
labels = {r.Ticker: f"{r.Symbol} — {r.Name[:35]} [{'SME' if r.Board == 'SME' else 'Main'}]"
          for r in matches.itertuples()}
with st.sidebar:
    ticker = st.selectbox(f"4️⃣ Pick stock ({len(matches):,} matches)", list(labels), format_func=labels.get)

period, interval = ("5d", "5m") if is_intraday else ("6mo", "1d")
chart_period = "5d" if is_intraday else "1y"
bucket = int(_time.time() // refresh_seconds)


# ----------------------------------------------------------------------------
# Data + indicators
# ----------------------------------------------------------------------------
def flatten(df: pd.DataFrame) -> pd.DataFrame:
    if isinstance(df.columns, pd.MultiIndex):
        df = df.copy()
        df.columns = df.columns.get_level_values(0)
    return df


@st.cache_data(ttl=900, max_entries=300, show_spinner=False)
def get_ohlc(tk: str, per: str, itv: str, bucket_: int) -> pd.DataFrame:
    df = yf.download(tk, period=per, interval=itv, auto_adjust=True, progress=False, threads=False)
    return flatten(df).dropna()


def add_indicators(df: pd.DataFrame, intraday: bool) -> pd.DataFrame:
    df = df.copy()
    c = df["Close"]
    df["EMA20"] = c.ewm(span=20, adjust=False).mean()
    df["EMA50"] = c.ewm(span=50, adjust=False).mean()
    d = c.diff()
    gain = d.clip(lower=0).rolling(14).mean()
    loss = (-d.clip(upper=0)).rolling(14).mean()
    rsi = 100 - 100 / (1 + gain / loss.replace(0, np.nan))
    df["RSI14"] = rsi.where(loss != 0, 100.0)
    df["VolAvg20"] = df["Volume"].rolling(20).mean()
    tr = pd.concat([df["High"] - df["Low"], (df["High"] - c.shift()).abs(),
                    (df["Low"] - c.shift()).abs()], axis=1).max(axis=1)
    df["ATR14"] = tr.rolling(14).mean()
    ma, sd = c.rolling(20).mean(), c.rolling(20).std()
    df["BB_U"], df["BB_L"] = ma + 2 * sd, ma - 2 * sd
    macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    df["MACD"] = macd
    df["MACD_S"] = macd.ewm(span=9, adjust=False).mean()
    df["MACD_H"] = df["MACD"] - df["MACD_S"]
    df["EMA200"] = c.ewm(span=200, adjust=False).mean()
    tp_ = (df["High"] + df["Low"] + c) / 3
    mad = tp_.rolling(20).apply(lambda x: np.abs(x - x.mean()).mean(), raw=True)
    df["CCI20"] = (tp_ - tp_.rolling(20).mean()) / (0.015 * mad.replace(0, np.nan))
    hl2 = ((df["High"] + df["Low"]) / 2).to_numpy()
    atr10 = tr.rolling(10).mean().to_numpy()
    cl_ = c.to_numpy()
    n_ = len(df)
    ub, lb = hl2 + 3 * atr10, hl2 - 3 * atr10
    fub, flb = ub.copy(), lb.copy()
    st_line, st_dir = np.full(n_, np.nan), np.zeros(n_)
    for i in range(n_):                                   # Supertrend (10, 3)
        if not np.isfinite(ub[i]):
            continue
        if i == 0 or not np.isfinite(st_line[i - 1]):
            st_dir[i] = 1.0 if cl_[i] > hl2[i] else -1.0
        else:
            fub[i] = ub[i] if (ub[i] < fub[i - 1] or cl_[i - 1] > fub[i - 1]) else fub[i - 1]
            flb[i] = lb[i] if (lb[i] > flb[i - 1] or cl_[i - 1] < flb[i - 1]) else flb[i - 1]
            if st_dir[i - 1] > 0:
                st_dir[i] = -1.0 if cl_[i] < flb[i] else 1.0
            else:
                st_dir[i] = 1.0 if cl_[i] > fub[i] else -1.0
        st_line[i] = flb[i] if st_dir[i] > 0 else fub[i]
    df["ST"], df["ST_DIR"] = st_line, st_dir
    df["ST_10_2"] = supertrend_10_2(df)[0]
    if intraday:
        day = pd.Series(df.index.date, index=df.index)
        tp = (df["High"] + df["Low"] + df["Close"]) / 3
        df["VWAP"] = (tp * df["Volume"]).groupby(day).cumsum() / df["Volume"].groupby(day).cumsum()
    return df


def supertrend_10_2(df: pd.DataFrame):
    """Independent Supertrend(10,2), leaving the app's existing Supertrend(10,3) untouched."""
    h = df["High"].to_numpy(float); l = df["Low"].to_numpy(float); c = df["Close"].to_numpy(float)
    prev = np.r_[np.nan, c[:-1]]
    tr = np.maximum.reduce([h-l, np.abs(h-prev), np.abs(l-prev)])
    atr = pd.Series(tr, index=df.index).rolling(10, min_periods=10).mean().to_numpy()
    mid = (h+l)/2.0
    basic_u, basic_l = mid + 2.0*atr, mid - 2.0*atr
    final_u, final_l = basic_u.copy(), basic_l.copy()
    line = np.full(len(df), np.nan); direction = np.zeros(len(df), dtype=int)
    for i in range(len(df)):
        if not np.isfinite(atr[i]):
            continue
        if i == 0 or not np.isfinite(line[i-1]):
            direction[i] = 1 if c[i] >= mid[i] else -1
        else:
            final_u[i] = basic_u[i] if (basic_u[i] < final_u[i-1] or c[i-1] > final_u[i-1]) else final_u[i-1]
            final_l[i] = basic_l[i] if (basic_l[i] > final_l[i-1] or c[i-1] < final_l[i-1]) else final_l[i-1]
            if direction[i-1] > 0:
                direction[i] = -1 if c[i] < final_l[i] else 1
            else:
                direction[i] = 1 if c[i] > final_u[i] else -1
        line[i] = final_l[i] if direction[i] > 0 else final_u[i]
    return line, direction


def opening_range_15m(df: pd.DataFrame, min_bars: int = 4):
    """Opening range from 09:15 inclusive to 09:30 exclusive, independently per day."""
    n=len(df); hi=np.full(n,np.nan); lo=np.full(n,np.nan)
    if n == 0: return hi,lo
    ix=df.index.tz_convert(IST) if df.index.tz is not None else df.index
    mins=(ix.hour*60+ix.minute).to_numpy(); dates=pd.Index(ix.date)
    H=df["High"].to_numpy(float); L=df["Low"].to_numpy(float)
    for day in dates.unique():
        pos=np.where(dates==day)[0]; pm=mins[pos]
        opening=pos[(pm>=555)&(pm<570)]
        after=pos[pm>=570]
        if len(opening) >= min_bars:  # five 3-minute candles expected; tolerate one missing candle
            hi[after]=np.nanmax(H[opening]); lo[after]=np.nanmin(L[opening])
    return hi,lo


def evaluate(df: pd.DataFrame) -> dict:
    r = df.iloc[-1]
    price, ema20, ema50 = float(r["Close"]), float(r["EMA20"]), float(r["EMA50"])
    rsi = float(r["RSI14"]) if pd.notna(r["RSI14"]) else 50.0
    va = r["VolAvg20"]
    vol_ok = bool(pd.notna(va) and float(r["Volume"]) > float(va))
    trend_ok = ema20 > ema50
    sig = "BUY WATCH" if trend_ok and price > ema20 and 45 <= rsi <= 68 and vol_ok else "WAIT / NO TRADE"
    vr = float(r["Volume"]) / float(va) if pd.notna(va) and va else np.nan
    atr = float(r["ATR14"]) if pd.notna(r["ATR14"]) else price * 0.01
    mh = float(r["MACD_H"]) if pd.notna(r["MACD_H"]) else 0.0
    if price < ema20 and (mh < 0 or ema20 < ema50):
        ex = "EXIT"
    elif rsi >= 72:
        ex = "TAKE PROFIT"
    else:
        ex = "HOLD"
    return dict(price=price, ema20=ema20, ema50=ema50, rsi=rsi, vol_ok=vol_ok, trend_ok=trend_ok,
                signal=sig, vol_ratio=vr, atr=atr, macd_h=mh, exit_sig=ex)


def size_trade(price: float, cash: float, capital: float, swing: bool, atr=None):
    risk_cash = capital * risk_pct / 100
    stop_dist = price * 0.01 if not atr else min(max(1.5 * atr, price * 0.005), price * 0.03)
    stop_dist = max(stop_dist, 0.01)
    qty = int(risk_cash // stop_dist)
    qty = max(0, min(qty, int(cash // (price * (1 + fee_pct / 100)))))
    return qty, price - stop_dist, price + stop_dist * (2 if swing else 1.5), stop_dist


def market_open() -> bool:
    n = now_ist()
    return n.weekday() < 5 and time(9, 15) <= n.time() <= time(15, 30)


def avg_turnover(df: pd.DataFrame) -> float:
    day = pd.Series(df.index.date, index=df.index)
    return float((df["Close"] * df["Volume"]).groupby(day).sum().mean())


def backtest(df: pd.DataFrame, intraday: bool, max_hold: int = 5) -> dict:
    d = add_indicators(df, intraday).dropna(subset=["EMA50", "RSI14", "VolAvg20", "ATR14"])
    sig = ((d["EMA20"] > d["EMA50"]) & (d["Close"] > d["EMA20"])
           & d["RSI14"].between(45, 68) & (d["Volume"] > d["VolAvg20"])).to_numpy()
    cl, hi, lo, at = (d[c].to_numpy(float) for c in ("Close", "High", "Low", "ATR14"))
    idx, rr = d.index, (1.5 if intraday else 2.0)
    n, i, trades = len(d), 0, []
    while i < n - 1:
        if not (sig[i] and (not intraday or time(9, 30) <= idx[i].time() <= time(14, 45))):
            i += 1
            continue
        entry = cl[i]
        sd = min(max(1.5 * at[i], entry * 0.005), entry * 0.03)
        stop, tgt = entry - sd, entry + sd * rr
        j, exit_px = i + 1, None
        while j < n:
            if intraday and idx[j].date() != idx[i].date():
                exit_px, j = cl[j - 1], j - 1
                break
            if lo[j] <= stop:
                exit_px = stop
                break
            if hi[j] >= tgt:
                exit_px = tgt
                break
            if (intraday and idx[j].time() >= SQUARE_OFF) or (not intraday and j - i >= max_hold):
                exit_px = cl[j]
                break
            j += 1
        if exit_px is None:
            j, exit_px = n - 1, cl[-1]
        trades.append(((exit_px - entry) / sd, (exit_px / entry - 1) * 100 - 2 * fee_pct))
        i = j + 1
    if not trades:
        return {"n": 0}
    r = np.array([t[0] for t in trades])
    pc = np.array([t[1] for t in trades])
    return {"n": len(trades), "win": float((pc > 0).mean() * 100), "avg_r": float(r.mean()),
            "total": float(pc.sum()), "worst": float(pc.min())}


# ----------------------------------------------------------------------------
# Paper trading engine
# ----------------------------------------------------------------------------
def paper_window():
    s = st.session_state.paper
    start = datetime.fromisoformat(s["start"])
    end = start + timedelta(days=PAPER_DAYS)
    day_no = (now_ist() - start).days + 1 if no_limits else min(PAPER_DAYS, (now_ist() - start).days + 1)
    return start, end, day_no, (now_ist() >= end) and not no_limits


def live_price(tk: str):
    try:
        d = get_ohlc(tk, "1d", "1m", bucket)
        return float(d["Close"].iloc[-1]) if not d.empty else None
    except Exception:
        return None


def position_signal(p: dict):
    try:
        intr = p["mode"] == "Intraday"
        dd = add_indicators(get_ohlc(p["ticker"], "5d" if intr else "6mo", "5m" if intr else "1d", bucket), intr)
        return evaluate(dd), dd.index[-1]
    except Exception:
        return None, None


def first_hit(p: dict):
    """First time the stop-loss or target was touched since the buy (1-minute candles for the last 5 days, daily before
    that) — found even if the app was closed or the price jumped through the stop between two refreshes."""
    try:
        entry_dt = datetime.fromisoformat(p["time"]).replace(tzinfo=None)

        def naive(ix):
            ix = pd.DatetimeIndex(ix)
            return ix.tz_convert(IST).tz_localize(None) if ix.tz is not None else ix

        frames, start1 = [], None
        d1 = get_ohlc(p["ticker"], "5d", "1m", bucket)
        if d1 is not None and not d1.empty:
            d1 = d1.copy()
            d1.index = naive(d1.index)
            start1 = d1.index[0]
            frames.append(d1[d1.index >= entry_dt])
        if p.get("mode") != "Intraday":
            dd = get_ohlc(p["ticker"], "6mo", "1d", bucket)
            if dd is not None and not dd.empty:
                dd = dd.copy()
                dd.index = naive(dd.index)
                m = dd.index.normalize() > pd.Timestamp(entry_dt.date())
                if start1 is not None:
                    m = m & (dd.index.normalize() < start1.normalize())
                frames.insert(0, dd[m])
        frames = [x for x in frames if len(x)]
        if not frames:
            return None
        f = pd.concat(frames).sort_index()
        stop0, stop1 = p.get("stop0", p["stop"]), p["stop"]
        if p.get("be_time"):
            be = datetime.fromisoformat(p["be_time"]).replace(tzinfo=None)
            stop_arr = np.where(f.index >= be, stop1, stop0)
        else:
            stop_arr = np.full(len(f), stop1, dtype=float)
        o, h, l = f["Open"].to_numpy(float), f["High"].to_numpy(float), f["Low"].to_numpy(float)
        tgt = float(p["target"])
        si, ti = np.where((o <= stop_arr) | (l <= stop_arr))[0], np.where(h >= tgt)[0]
        si, ti = (si[0] if len(si) else None), (ti[0] if len(ti) else None)
        if si is None and ti is None:
            return None
        if ti is None or (si is not None and si <= ti):
            return ("stop", float(o[si]) if o[si] <= stop_arr[si] else float(stop_arr[si]))
        return ("target", float(o[ti]) if o[ti] >= tgt else tgt)
    except Exception:
        return None


def smart_exit(p: dict, e: dict, n, entry_dt):
    """Swing: HOLD a normal dip, but leave early when the recovery is not confirmed."""
    days = (n - entry_dt).days
    if days < 1 or not e:
        return None
    c = e["price"]
    if c < e["ema50"]:
        return "Trend break (price fell below EMA 50)"
    if e["ema20"] < e["ema50"] and c < e["ema20"]:
        return "Trend lost (EMA 20 fell below EMA 50)"
    if days >= 4 and c < p["entry"] * 0.995 and e["rsi"] < 45:
        return f"No recovery confirmed after {days} days"
    return None


def hold_text(p: dict, e) -> str:
    if not e or p.get("mode") != "Swing":
        return ""
    why = smart_exit(p, e, now_ist(), datetime.fromisoformat(p["time"]))
    if why:
        return f"🔴 exit: {why}"
    return "🟢 hold: normal dip — trend still up, the stop protects you" if e["price"] < p["entry"] else "🟢 hold"


def today_pnl() -> float:
    t = now_ist().date().isoformat()
    return float(sum(c["pnl"] for c in st.session_state.paper["closed"] if c["exit_time"][:10] == t))


def trade_review_thanglish(trade: dict) -> tuple[str, str]:
    """Explain a closed paper trade; diagnosis is a clue, not proof of market causation."""
    pnl = float(trade.get("pnl", 0) or 0)
    strategy = trade.get("strategy") or "Strategy name save aagala (old trade)"
    reason = str(trade.get("reason", "Manual close"))
    entry = float(trade.get("entry", 0) or 0)
    exit_px = float(trade.get("exit", 0) or 0)
    qty = int(trade.get("qty", 0) or 0)
    fees = float(trade.get("charges", trade.get("entry_fee", 0)) or 0)
    gross = (exit_px - entry) * qty
    if pnl > 0:
        if "Target" in reason:
            return (f"{strategy} → PROFIT. Target reach aagi trade close aachu. Net profit ₹{pnl:,.2f}.",
                    "Next time: same setup conditions, entry reason, SL discipline maintain pannunga; profit vandhadhunaala risk increase panna vendam.")
        return (f"{strategy} → PROFIT. {reason} moolama close aachu. Net profit ₹{pnl:,.2f}.",
                "Next time: entry setup valid-aa irundhucha, exit early-aa pannomaa nu chart-oda compare pannunga.")
    if pnl < 0:
        if gross > 0:
            return (f"{strategy} → NET LOSS. Price movement gross-aa +₹{gross:,.2f}; charges ₹{fees:,.2f} nala final P&L ₹{pnl:,.2f} aachu.",
                    "Next time: small target trades avoid pannitu, brokerage + taxes cover aagura minimum target/R:R irukka nu entry-ku munnaadi check pannunga.")
        if "Stop-loss" in reason:
            return (f"{strategy} → LOSS. Stop-loss hit aagi ₹{pnl:,.2f} loss. Price entry-ku opposite direction-la move aagi SL touch pannirukku.",
                    "Possible reasons: breakout/retest confirm aagala, entry late aagirukkalam, support/resistance fail aagirukkalam, illa market volatility adhigam. Next time: candle close confirmation + volume + trend check pannitu entry; SL-ai random-aa widen panna koodathu.")
        if "Trend break" in reason or "Trend lost" in reason or "recovery" in reason.lower():
            return (f"{strategy} → LOSS. {reason}. Net loss ₹{pnl:,.2f}.",
                    "Next time: EMA20/EMA50 trend alignment, swing structure (HH-HL), and recovery confirmation check pannunga. Signal weak aana trade skip pannalaam.")
        return (f"{strategy} → LOSS. Close reason: {reason}. Net loss ₹{pnl:,.2f}.",
                "Exact cause confirm panna entry/exit chart review venum. Next time: entry reason, candle confirmation, trend, volume, SL distance, and risk:reward note pannunga.")
    return (f"{strategy} → BREAK-EVEN. Net P&L ₹{pnl:,.2f}.",
            "Next time: charges include pannina apram trade genuinely profitable-aa nu check pannunga.")


def close_position(p: dict, price: float, reason: str):
    s = st.session_state.paper
    value = price * p["qty"]
    product = "intraday" if p["mode"] == "Intraday" else "delivery"
    exit_fee = calc_charges("SELL", value, product)
    gross_pnl = (price - p["entry"]) * p["qty"]
    charges_total = float(p.get("entry_fee", 0.0)) + exit_fee
    pnl_before_tax = gross_pnl - charges_total
    tax_rate = slab_pct if product == "intraday" else stcg_pct
    tax_estimate = max(pnl_before_tax, 0.0) * tax_rate / 100.0
    # Paper wallet and reported P&L both reflect estimated tax as well as charges.
    s["cash"] += value - exit_fee - tax_estimate
    pnl = pnl_before_tax - tax_estimate
    s["positions"] = [x for x in s["positions"] if x["id"] != p["id"]]
    closed_trade = {**p, "exit": round(price, 2), "exit_time": now_ist().isoformat(timespec="seconds"),
                    "pnl": round(pnl, 2), "gross_pnl": round(gross_pnl, 2), "tax_estimate": round(tax_estimate, 2),
                    "reason": reason, "charges": round(charges_total, 2)}
    closed_trade["review_thanglish"], closed_trade["next_time_tip"] = trade_review_thanglish(closed_trade)
    s["closed"].append(closed_trade)
    save_state()


def open_position(tk: str, sym: str, price: float, qty: int, stop: float, target: float,
                  strategy: str = "", why: str = "", auto: bool = False, trade_mode: str | None = None,
                  rule_checks=None, strategy_matches: int = 1, strategy_rule_sets=None, trail_tf_min: int = 3):
    s = st.session_state.paper
    trailing_orb = strategy in TRAIL_NAMES
    chosen_mode = "Intraday" if trailing_orb else (trade_mode or ("Intraday" if is_intraday else "Swing"))
    intraday_plan = chosen_mode == "Intraday"
    if not trailing_orb and not valid_long_plan(float(price), float(stop), float(target), intraday_plan):
        raise ValueError(f"Invalid {chosen_mode} BUY plan: SL/target distance or minimum 1:2 risk:reward check failed.")
    if trailing_orb and (not np.isfinite(stop) or stop <= 0 or stop >= price):
        raise ValueError("15-minute ORB Supertrend stop must be below the BUY entry.")
    product = "intraday" if intraday_plan else "delivery"
    cost = price * qty
    fee = calc_charges("BUY", cost, product)
    s["cash"] -= cost + fee
    s["positions"].append({"id": s["next_id"], "ticker": tk, "symbol": sym,
                           "mode": chosen_mode, "qty": qty,
                           "entry": round(price, 2), "stop": round(stop, 2), "target": (None if trailing_orb else round(target, 2)),
                           "trail_supertrend_10_2": trailing_orb, "trail_tf_min": int(trail_tf_min),
                           "entry_fee": fee, "strategy": strategy, "why": why,
                           "strategy_rules": [{"rule": str(lab), "passed": bool(ok)} for lab, ok in (rule_checks or [])],
                           "strategy_matches": int(strategy_matches),
                           "strategy_rule_sets": strategy_rule_sets or [],
                           "stop0": round(stop, 2), "auto": auto,
                           "time": now_ist().isoformat(timespec="seconds")})
    s["next_id"] += 1
    save_state()
    if auto:
        alert(f"entry_{s['next_id']}", f"AUTO BUY: {sym} x{qty} @ ₹{price:,.2f} · stop ₹{stop:,.2f}" + (" · Supertrend trailing exit" if trailing_orb else f" · target ₹{target:,.2f}"),
              f"தானியங்கி வாங்கல்: {sym} x{qty} @ ₹{price:,.2f} · ஸ்டாப் ₹{stop:,.2f}", trade_id=s["next_id"] - 1)
    else:
        alert(f"entry_{s['next_id']}", f"Paper BUY: {sym} x{qty} @ ₹{price:,.2f}" + (" · Supertrend trailing exit" if trailing_orb else ""),
              f"பேப்பர் வாங்கல்: {sym} x{qty} @ ₹{price:,.2f}", trade_id=s["next_id"] - 1)


def manage_positions():
    s = st.session_state.paper
    n = now_ist()
    _, _, _, expired = paper_window()
    for p in list(s["positions"]):
        px = live_price(p["ticker"])
        if px is None:
            continue
        sym, entry_dt = p["symbol"], datetime.fromisoformat(p["time"])
        k = f"exit_{p['id']}"
        if p.get("trail_supertrend_10_2"):
            try:
                _tfm = int(p.get("trail_tf_min", 3))
                _m1 = get_ohlc(p["ticker"], "5d", "1m", int(_time.time() // refresh_seconds))
                _m3 = _m1.resample(f"{_tfm}min", origin="start_day", offset="9h15min").agg(
                    {"Open":"first","High":"max","Low":"min","Close":"last","Volume":"sum"}).dropna(subset=["Close"])
                _cutoff = pd.Timestamp(n).floor(f"{_tfm}min")
                if _m3.index.tz is not None:
                    _cutoff = _cutoff.tz_convert(_m3.index.tz)
                else:
                    _cutoff = _cutoff.tz_localize(None)
                _m3 = _m3[_m3.index < _cutoff]
                if len(_m3) >= 12:
                    _st2, _ = supertrend_10_2(_m3)
                    _trail = float(_st2[-1]); _bar_close = float(_m3["Close"].iloc[-1])
                    if np.isfinite(_trail):
                        p["stop"] = round(max(float(p["stop"]), _trail), 2)
                        save_state()
                        if _bar_close <= _trail:
                            close_position(p, _bar_close, "Supertrend(10,2) trailing exit")
                            alert(k, f"Supertrend(10,2) exit: {sym} closed at ₹{_bar_close:,.2f}.",
                                  f"Supertrend(10,2) line-kku keezha {_tfm}-minute close; {sym} ₹{_bar_close:,.2f}-la exit.", trade_id=p["id"])
                            continue
            except Exception:
                pass
            if px <= float(p["stop"]):
                close_position(p, px, "Supertrend(10,2) trailing stop hit")
                alert(k, f"Supertrend trailing stop hit: {sym} at ₹{px:,.2f}.",
                      f"Supertrend trailing stop hit; {sym} ₹{px:,.2f}-la close.", trade_id=p["id"])
                continue
            if p["mode"] == "Intraday" and (n.time() >= SQUARE_OFF or n.date() > entry_dt.date()):
                close_position(p, px, "Intraday square-off")
                alert(k, f"Intraday square-off: {sym} closed at ₹{px:,.2f}.", f"இன்ட்ராடே முடிவு: {sym} ₹{px:,.2f} இல் மூடப்பட்டது.")
            continue
        hit = first_hit(p)
        if hit:
            if hit[0] == "stop":
                close_position(p, hit[1], "Stop-loss")
                alert(k, f"Stop-loss hit: {sym} — sold at ₹{hit[1]:,.2f} (the price touched your stop).",
                      f"ஸ்டாப்-லாஸ் தொட்டது: {sym} — ₹{hit[1]:,.2f} இல் விற்கப்பட்டது.", trade_id=p["id"])
            else:
                close_position(p, hit[1], "Target")
                alert(k, f"Target reached: {sym} — sold at ₹{hit[1]:,.2f}.", f"இலக்கை அடைந்தது: {sym} — ₹{hit[1]:,.2f} இல் விற்கப்பட்டது.", trade_id=p["id"])
            continue
        sd0 = p["entry"] - p.get("stop0", p["stop"])
        if auto_mode and sd0 > 0 and px >= p["entry"] + sd0 and p["stop"] < p["entry"]:
            p["stop"] = p["entry"]
            p["be_time"] = now_ist().isoformat(timespec="seconds")
            save_state()
            alert(f"be_{p['id']}", f"Profit locked: {sym} reached +1R, stop moved to your buy price ₹{p['entry']:,.2f}.",
                  f"லாபம் பாதுகாப்பு: {sym} +1R அடைந்தது; ஸ்டாப் வாங்கிய விலைக்கு மாற்றப்பட்டது.")
        if px <= p["stop"]:
            close_position(p, px, "Stop-loss")
            alert(k, f"Stop-loss hit: {sym} at ₹{px:,.2f}. Paper position closed.",
                  f"ஸ்டாப்-லாஸ் தொட்டது: {sym} ₹{px:,.2f}. பேப்பர் நிலை மூடப்பட்டது.", trade_id=p["id"])
        elif px >= p["target"]:
            close_position(p, px, "Target")
            alert(k, f"Target reached: {sym} at ₹{px:,.2f}. Paper position closed.",
                  f"இலக்கை அடைந்தது: {sym} ₹{px:,.2f}. பேப்பர் நிலை மூடப்பட்டது.", trade_id=p["id"])
        elif p["mode"] == "Intraday" and (n.time() >= SQUARE_OFF or n.date() > entry_dt.date()):
            close_position(p, px, "Intraday square-off")
            alert(k, f"Intraday square-off: {sym} closed at ₹{px:,.2f}.",
                  f"இன்ட்ராடே முடிவு: {sym} ₹{px:,.2f} இல் மூடப்பட்டது.")
        elif p["mode"] == "Swing" and (n - entry_dt).days >= swing_days:
            close_position(p, px, f"Swing time-exit ({swing_days} days)")
            alert(k, f"Swing holding limit ({swing_days} days) reached: {sym} closed.",
                  f"ஸ்விங் கால வரம்பு ({swing_days} நாட்கள்) முடிந்தது: {sym} மூடப்பட்டது.")
        elif expired:
            close_position(p, px, "30-day window ended")
            alert(k, f"30-day window ended: {sym} closed.", f"30 நாள் காலம் முடிந்தது: {sym} மூடப்பட்டது.")
        else:
            e, last_bar = position_signal(p)
            why_exit = smart_exit(p, e, n, entry_dt) if (auto_mode and p["mode"] == "Swing" and e) else None
            if why_exit:
                close_position(p, px, why_exit)
                alert(k, f"Exit: {sym} — {why_exit}. Sold at ₹{px:,.2f}.",
                      f"வெளியேற்றம்: {sym} — {why_exit}. ₹{px:,.2f} இல் விற்கப்பட்டது.")
            elif e and e["exit_sig"] == "EXIT":
                alert(f"hold_{p['id']}_EXIT_{last_bar}", f"EXIT signal: {sym} — trend weakening. Consider selling.",
                      f"வெளியேறு சிக்னல்: {sym} — டிரெண்ட் பலவீனம். விற்பனை பரிசீலிக்கவும்.")
            elif e and e["exit_sig"] == "TAKE PROFIT":
                alert(f"hold_{p['id']}_TP_{last_bar}", f"Take-profit zone: {sym} — RSI high; book profit or tighten stop.",
                      f"லாபம் எடுக்கும் நிலை: {sym} — RSI அதிகம்; லாபம் பதிவு செய்யவும் / ஸ்டாப்பை இறுக்கவும்.")
    if expired:
        alert("paper_done", "30-day paper trading is complete. Review your results.",
              "30 நாள் பேப்பர் டிரேடிங் முடிந்தது. முடிவுகளைப் பாருங்கள்.")


manage_positions()

MY_FILE = Path(__file__).with_name("my_trades.json")


def load_mine() -> dict:
    try:
        return json.loads(MY_FILE.read_text())
    except Exception:
        return {"open": [], "closed": [], "next_id": 1}


def save_mine():
    try:
        MY_FILE.write_text(json.dumps(st.session_state.mine, indent=1))
    except Exception:
        pass


if "mine" not in st.session_state:
    st.session_state.mine = load_mine()


def trades_today() -> int:
    t = now_ist().date().isoformat()
    pst = st.session_state.paper
    return sum(1 for x in pst["positions"] + pst["closed"] if x["time"][:10] == t)


def my_eval(h: dict, px: float, e=None):
    """State of a real trade: STOP / TARGET / WEAK / FALLING / HOLD, plus trailing stop."""
    sd = max(h["entry"] - h["stop"], 0.01)
    peak = max(h.get("peak", h["entry"]), px)
    trail = h["stop"]
    if peak >= h["entry"] + sd:                       # +1R reached -> stop to breakeven, then trail
        trail = max(h["stop"], h["entry"], peak - sd)
    if px <= trail:
        state = "STOP"
    elif px >= h["target"]:
        state = "TARGET"
    elif e and e["exit_sig"] == "EXIT":
        state = "WEAK"
    elif px <= h["entry"] - 0.5 * sd:
        state = "FALLING"
    else:
        state = "HOLD"
    return state, trail, peak, sd


def check_my_trades():
    m = st.session_state.mine
    changed = False
    banners = []
    for h in m["open"]:
        px = live_price(h["ticker"])
        if px is None:
            continue
        e, _ = position_signal(h)
        state, trail, peak, sd = my_eval(h, px, e)
        hit = first_hit(h)
        if hit:
            state = "STOP" if hit[0] == "stop" else "TARGET"
            px = hit[1]
            if state == "STOP":
                trail = hit[1]
        if state == "STOP":
            banners.append(f"🔴 **EXIT NOW — {h['symbol']}:** the price touched your stop-loss (₹{trail:,.2f}). Sell it in your "
                           f"INDmoney app now and press “I sold it” in My real trades.  \n"
                           f"உடனே விற்கவும்: {h['symbol']} ஸ்டாப்-லாஸ் தொட்டது.")
        if peak > h.get("peak", 0):
            h["peak"], changed = round(peak, 2), True
        sym_, pct = h["symbol"], (px / h["entry"] - 1) * 100
        if state == "STOP":
            alert(f"my_{h['id']}_stop_{round(trail, 2)}",
                  f"STOP HIT: {sym_} ₹{px:,.2f} is at/below your stop ₹{trail:,.2f}. Exit now in your broker app.",
                  f"ஸ்டாப் தொட்டது: {sym_} ₹{px:,.2f}. உடனே உங்கள் ப்ரோக்கர் ஆப்பில் விற்கவும்.")
        elif state == "TARGET":
            alert(f"my_{h['id']}_target", f"Target reached: {sym_} ₹{px:,.2f}. Book profit or trail the stop.",
                  f"இலக்கை அடைந்தது: {sym_} ₹{px:,.2f}. லாபம் எடுக்கவும்.")
        elif state == "WEAK":
            alert(f"my_{h['id']}_weak_{now_ist().date()}", f"Trend weak: {sym_}. Consider exiting or tightening the stop.",
                  f"டிரெண்ட் பலவீனம்: {sym_}. வெளியேறலாம் அல்லது ஸ்டாப்பை இறுக்கவும்.")
        elif state == "FALLING":
            alert(f"my_{h['id']}_fall_{now_ist().date()}",
                  f"Caution: {sym_} is {abs(pct):.2f}% below your buy price ₹{h['entry']:,.2f}. Stop is ₹{trail:,.2f}.",
                  f"எச்சரிக்கை: {sym_} உங்கள் வாங்கிய விலையை விட {abs(pct):.2f}% குறைவு. ஸ்டாப் ₹{trail:,.2f}.")
    if changed:
        save_mine()
    return banners


real_banners = check_my_trades()


# ----------------------------------------------------------------------------
# Chart
# ----------------------------------------------------------------------------
def build_chart(df: pd.DataFrame, show: list, levels=None, overlays=None, lines=None, height=None) -> go.Figure:
    panels = ["price"] + [p for p in ("Volume", "RSI", "MACD", "CCI") if p in show]
    hs = {"price": 0.55, "Volume": 0.12, "RSI": 0.16, "MACD": 0.17, "CCI": 0.15}
    tot = sum(hs[p] for p in panels)
    fig = make_subplots(rows=len(panels), cols=1, shared_xaxes=True, vertical_spacing=0.02,
                        row_heights=[hs[p] / tot for p in panels])
    fig.add_trace(go.Candlestick(x=df.index, open=df["Open"], high=df["High"], low=df["Low"], close=df["Close"],
                                 name="Price", increasing_line_color="#16a34a", decreasing_line_color="#dc2626"),
                  row=1, col=1)
    for label, col, colr in (("EMA 20", "EMA20", "#2563eb"), ("EMA 50", "EMA50", "#f97316"), ("EMA 200", "EMA200", "#a855f7")):
        if label in show:
            fig.add_trace(go.Scatter(x=df.index, y=df[col], name=label, line=dict(width=2.4, color=colr)), row=1, col=1)
    if "Bollinger" in show:
        for col in ("BB_U", "BB_L"):
            fig.add_trace(go.Scatter(x=df.index, y=df[col], name=col.replace("_", " "),
                                     line=dict(width=1, dash="dot"), opacity=0.6), row=1, col=1)
    if "VWAP" in show and "VWAP" in df:
        fig.add_trace(go.Scatter(x=df.index, y=df["VWAP"], name="VWAP", line=dict(width=1.6, dash="dash")), row=1, col=1)
    if "Supertrend" in show and "ST" in df:
        fig.add_trace(go.Scatter(x=df.index, y=df["ST"], name="Supertrend (10,3)", line=dict(width=2, color="#14b8a6")), row=1, col=1)
    if "Supertrend 10,2" in show and "ST_10_2" in df:
        fig.add_trace(go.Scatter(x=df.index, y=df["ST_10_2"], name="Supertrend (10,2)", line=dict(width=2.4, color="#22c55e")), row=1, col=1)
    ov = overlays or {}
    plan = ov.get("plan")
    if plan:
        x_start = df.index[max(0, len(df) - 35)]
        x_end = df.index[-1] if is_intraday else df.index[-1] + pd.offsets.BDay(10)
        if not is_intraday:
            fig.add_trace(go.Scatter(x=[x_end], y=[plan["entry"]], mode="markers", marker=dict(opacity=0), showlegend=False,
                                     hoverinfo="skip"), row=1, col=1)
        for y0, y1, colr in ((plan["stop"], plan["entry"], "#dc2626"), (plan["entry"], plan["target"], "#16a34a")):
            fig.add_shape(type="rect", x0=x_start, x1=x_end, y0=y0, y1=y1, fillcolor=colr, opacity=0.14, line_width=0,
                          layer="below", row=1, col=1)
        for name, y, colr in (("TARGET", plan["target"], "#16a34a"), ("BUY", plan["entry"], "#2563eb"),
                              ("STOP-LOSS", plan["stop"], "#dc2626")):
            fig.add_shape(type="line", x0=x_start, x1=x_end, y0=y, y1=y, line=dict(color=colr, width=2), row=1, col=1)
            fig.add_annotation(x=x_end, y=y, text=f"{name} ₹{y:,.2f}", showarrow=False, xanchor="right", yanchor="bottom",
                               bgcolor=colr, font=dict(color="#ffffff", size=12), row=1, col=1)
    for y0, y1, colr, txt in ov.get("zones", []):
        fig.add_hrect(y0=y0, y1=y1, fillcolor=colr, opacity=0.2, line_width=0, row=1, col=1)
        fig.add_hline(y=(y0 + y1) / 2, line_color=colr, line_width=1.6, line_dash="dot", row=1, col=1,
                      annotation_text=txt, annotation_position="top left", annotation_font=dict(size=12, color=colr))
    for y, colr, txt, dash in ov.get("hlines", []):
        fig.add_hline(y=y, line_color=colr, line_width=2, line_dash=dash, row=1, col=1,
                      annotation_text=txt, annotation_position="top left", annotation_font=dict(size=12, color=colr))
    for name, ser, colr in ov.get("lines", []):
        fig.add_trace(go.Scatter(x=ser.index, y=ser.values, name=name, line=dict(width=2, color=colr, dash="dash")),
                      row=1, col=1)
    for m in ov.get("markers", []):
        fig.add_trace(go.Scatter(x=[m["x"]], y=[m["y"]], mode="markers+text", showlegend=False,
                                 marker=dict(symbol=m["symbol"], size=m.get("size", 13), color=m["color"],
                                             line=dict(width=1, color="#ffffff")),
                                 text=[m["text"]], textposition=m.get("pos", "bottom center"),
                                 textfont=dict(size=11, color=m["color"]), hovertext=m.get("hover", ""),
                                 hoverinfo="text"), row=1, col=1)
    for nt in ov.get("notes", []):
        fig.add_annotation(x=nt["x"], y=nt["y"], text=nt["text"], showarrow=True, arrowhead=2, arrowwidth=2,
                           arrowcolor=nt["color"], ax=-20, ay=nt.get("ay", 55), bgcolor=nt["color"], bordercolor=nt["color"],
                           font=dict(color="#ffffff", size=12), row=1, col=1)
    if levels:
        for name, y, col in levels:
            fig.add_hline(y=y, line_dash="dash", line_color=col, line_width=2, row=1, col=1,
                          annotation_text=f"{name} ₹{y:,.2f}", annotation_position="top right",
                          annotation_font=dict(size=12, color=col))
    for ln in (lines or []):
        lab = ln.get("label") or "My line"
        if ln["kind"] == "h":
            fig.add_hline(y=ln["price"], line_color=ln["color"], line_width=2.4, row=1, col=1,
                          annotation_text=f"{lab} ₹{ln['price']:,.2f}", annotation_position="bottom left",
                          annotation_font=dict(size=12, color=ln["color"]))
        else:
            x0, x1, y0, y1 = pd.Timestamp(ln["x0"]), pd.Timestamp(ln["x1"]), ln["y0"], ln["y1"]
            dt = (x1 - x0).total_seconds()
            if ln.get("extend") and df.index[-1] > x1 and dt > 0:
                y1 = y1 + (y1 - y0) / dt * (df.index[-1] - x1).total_seconds()
                x1 = df.index[-1]
            fig.add_shape(type="line", x0=x0, y0=y0, x1=x1, y1=y1, line=dict(color=ln["color"], width=2.6), row=1, col=1)
            fig.add_annotation(x=x1, y=y1, text=lab, showarrow=False, xanchor="right", yanchor="bottom",
                               font=dict(color=ln["color"], size=12), row=1, col=1)
    for i, p in enumerate(panels[1:], start=2):
        if p == "Volume":
            fig.add_trace(go.Bar(x=df.index, y=df["Volume"], name="Volume"), row=i, col=1)
            fig.add_trace(go.Scatter(x=df.index, y=df["VolAvg20"], name="Vol avg 20", line=dict(width=1)), row=i, col=1)
        elif p == "RSI":
            fig.add_trace(go.Scatter(x=df.index, y=df["RSI14"], name="RSI 14", line=dict(width=1.4)), row=i, col=1)
            for y in (30, 40, 70):
                fig.add_hline(y=y, line_dash="dot", opacity=0.5, row=i, col=1)
        elif p == "MACD":
            fig.add_trace(go.Bar(x=df.index, y=df["MACD_H"], name="MACD hist"), row=i, col=1)
            fig.add_trace(go.Scatter(x=df.index, y=df["MACD"], name="MACD", line=dict(width=1)), row=i, col=1)
            fig.add_trace(go.Scatter(x=df.index, y=df["MACD_S"], name="Signal", line=dict(width=1)), row=i, col=1)
        elif p == "CCI":
            fig.add_trace(go.Scatter(x=df.index, y=df["CCI20"], name="CCI 20", line=dict(width=1.4)), row=i, col=1)
            for y in (-100, 0, 100):
                fig.add_hline(y=y, line_dash="dot", opacity=0.5, row=i, col=1)
    breaks = [dict(bounds=["sat", "mon"])]
    if len(df) > 2 and (df.index[1] - df.index[0]) < pd.Timedelta(hours=20):
        breaks.append(dict(bounds=[15.5, 9.25], pattern="hour"))
    fig.update_xaxes(rangeslider_visible=False, rangebreaks=breaks)
    fig.update_layout(height=height or ((340 + 110 * len(panels)) if compact_chart else 420 + 170 * len(panels)),
                      template=T["plotly"], paper_bgcolor=T["bg"], plot_bgcolor=T["card"], font=dict(color=T["fg"]),
                      margin=dict(l=10, r=10, t=25, b=10), legend=dict(orientation="h", y=1.04))
    return fig


# ----------------------------------------------------------------------------
# Scanner
# ----------------------------------------------------------------------------
def extract(raw: pd.DataFrame, tk: str):
    if isinstance(raw.columns, pd.MultiIndex):
        lv0 = raw.columns.get_level_values(0)
        if tk in lv0:
            return raw[tk]
        return flatten(raw) if raw.columns.nlevels == 2 and "Close" in lv0 else None
    return raw


def valid_long_plan(entry: float, stop: float, target: float, intraday: bool = False) -> bool:
    """Last defensive gate before a BUY: finite prices, stop below entry, target above entry, valid risk and >=1:2 RR."""
    vals = np.asarray([entry, stop, target], dtype=float)
    if not np.isfinite(vals).all() or entry <= 0 or stop <= 0 or target <= entry or stop >= entry:
        return False
    risk_pct = (entry - stop) / entry * 100.0
    rr = (target - entry) / (entry - stop)
    reward_pct = (target - entry) / entry * 100.0
    # Reject unrealistically tight stops / tiny targets. A 1–2 tick target is
    # not a useful intraday plan once spread, slippage and charges are considered.
    min_risk_pct = 0.20 if intraday else 0.50
    max_risk_pct = 2.50 if intraday else 8.0
    min_reward_pct = 0.60 if intraday else 1.20
    return bool(min_risk_pct <= risk_pct <= max_risk_pct
                and reward_pct >= min_reward_pct
                and rr >= 2.0 - 1e-9)


def pack_strategy_rule_sets(hits, t: int):
    """Persist the full per-strategy rule checklist for every strategy matching this candle."""
    packed = []
    for k, strategy in hits:
        checks = [{"rule": str(label), "passed": bool(values[t]),
                   "kind": ("shared_safety" if "Stop-loss" in label or "Reward : Risk" in label else "strategy_core")}
                  for label, values in strategy["conds"]]
        packed.append({"strategy": STRAT_NAMES[k], "checks": checks})
    return packed


def pack_last_rule_sets(strategy_results):
    """Create the same rulebook structure for the selected-stock/manual trade view."""
    packed = []
    for k, result in enumerate(strategy_results):
        if not result.get("signal"):
            continue
        checks = [{"rule": str(label), "passed": bool(passed),
                   "kind": ("shared_safety" if "Stop-loss" in label or "Reward : Risk" in label else "strategy_core")}
                  for label, passed in result.get("checks", [])]
        packed.append({"strategy": STRAT_NAMES[k], "checks": checks})
    return packed


def scan_impl(tickers: tuple, per: str, itv: str, intraday: bool) -> pd.DataFrame:
    """Runs every strategy on the latest candle of every stock. Pure function (safe for the background thread)."""
    rows = []
    try:
        raw = yf.download(list(tickers), period=per, interval=itv, auto_adjust=True, progress=False,
                          threads=True, group_by="ticker")
    except Exception:
        return pd.DataFrame()
    for tk in tickers:
        try:
            d = extract(raw, tk)
            if d is None:
                continue
            d = d.dropna(subset=["Close"])
            if intraday and not d.empty:
                # Yahoo intraday timestamps are candle-start times. Only use
                # completed 5-minute candles; never trigger from a live candle.
                ix = pd.DatetimeIndex(d.index)
                now_ts = pd.Timestamp(now_ist())
                if ix.tz is None:
                    now_ts = now_ts.tz_localize(None)
                else:
                    now_ts = now_ts.tz_convert(ix.tz)
                d = d.loc[(ix + pd.Timedelta(minutes=5)) <= now_ts]
                if d.empty:
                    continue
                last_ts = pd.Timestamp(d.index[-1])
                compare_now = now_ts
                if last_ts.tzinfo is None and compare_now.tzinfo is not None:
                    last_ts = last_ts.tz_localize(compare_now.tz)
                elif last_ts.tzinfo is not None and compare_now.tzinfo is None:
                    compare_now = compare_now.tz_localize(last_ts.tz)
                age = compare_now - last_ts
                if age < pd.Timedelta(0) or age > pd.Timedelta(minutes=12):
                    continue
            if len(d) < 80:
                continue
            d = add_indicators(d, intraday)
            e = evaluate(d)
            A = prep_strategy_data(d)
            reg = market_regime(d)
            t = len(d) - 1
            hits, near = [], None
            for k in range(len(STRAT_NAMES)):
                S = compute_strategy(d, A, k)
                if (S["entry"][t] and
                        valid_long_plan(float(e["price"]), float(S["stop"][t]), float(S["target"][t]), intraday)):
                    hits.append((k, S))
                elif near is None and reg["name"] != "DOWNTREND":
                    miss = [lab for lab, arr in S["conds"] if not arr[t]]
                    if len(miss) == 1:
                        near = (STRAT_NAMES[k], miss[0])
            hist = {}
            for k, S in hits:                      # how did this strategy do on THIS stock over the data window?
                done = [x for x in simulate(d, S, cost_pct=0.2) if not x["open"]]
                hist[k] = (len(done), float(np.mean([x["r"] for x in done])) if done else 0.0,
                           float(np.mean([x["ret"] > 0 for x in done]) * 100) if done else np.nan)
            prev = float(d["Close"].iloc[-2])
            vr = e["vol_ratio"] if pd.notna(e["vol_ratio"]) else 0.0
            sup_c = float(A["sup_cnt"][t]) if np.isfinite(A["sup_lvl"][t]) else 0.0
            k0, S0 = (max(hits, key=lambda h: (hist[h[0]][1] * min(hist[h[0]][0], 3) / 3, -h[0])) if hits else (-1, None))
            hn, hr, hw = hist[k0] if hits else (0, 0.0, np.nan)
            score = (len(hits) * 2 + min(vr, 3.0) + (1.5 if reg["name"] == "UPTREND" else 0.0) + min(sup_c, 3) * 0.3
                     + float(np.clip(hr, -1, 2)) * min(hn, 4) / 4 * 1.5)
            row = {"Ticker": tk, "Price": e["price"], "Chg %": (e["price"] / prev - 1) * 100, "RSI": e["rsi"],
                   "Vol ×avg": vr, "Market": reg["name"], "N": len(hits),
                   "Signal": "BUY WATCH" if hits else "WAIT / NO TRADE", "Exit": e["exit_sig"], "Score": score,
                   "Turnover": avg_turnover(d), "Near": near[0] if near else "", "Missing": near[1] if near else "",
                   "Strategy": "", "Strategies": "", "Why": "", "K": -1, "Stop": np.nan, "Target": np.nan,
                   "HistN": hn, "HistR": hr, "HistWin": hw, "Ext": (e["price"] - e["ema20"]) / max(e["atr"], 1e-9),
                   "RuleChecks": [], "RuleSets": [], "CoreRulesPassed": 0, "CoreRulesTotal": 0}
            if hits:
                rule_checks = [(lab, bool(arr[t])) for lab, arr in S0["conds"]]
                core_checks = rule_checks[:-2]  # final two are shared SL-distance and reward:risk safeguards
                row.update(K=k0, Strategy=STRAT_NAMES[k0], Strategies=", ".join(STRAT_NAMES[k] for k, _ in hits),
                           Why=reason_text(S0, A, d, t), Stop=float(S0["stop"][t]), Target=float(S0["target"][t]),
                           RuleChecks=rule_checks, RuleSets=pack_strategy_rule_sets(hits, t),
                           CoreRulesPassed=sum(ok for _, ok in core_checks),
                           CoreRulesTotal=len(core_checks))
            rows.append(row)
        except Exception:
            continue
    return pd.DataFrame(rows)


# ----------------------------------------------------------------------------
# Strategy framework: every rule explains itself on the chart
# ----------------------------------------------------------------------------
STRAT_NAMES = ["Pullback to support (main)", "EMA 20 crossover", "Support & resistance bounce",
               "Breakout & retest", "RSI bounce", "VWAP reclaim", "MACD crossover", "Supertrend flip",
               "CCI momentum bounce", "Bollinger bounce", "Trend + momentum (Supertrend, EMA, RSI, CCI)",
               "Fibonacci golden pocket / OTE (0.5–0.79)", "Premium–discount (SMC)", "ORB — opening range breakout",
               "Opening deviation (9:20 close ± 0.4011%)", "Sniper: BOS + consolidation + liquidity sweep + FVG",
               "Candlestick reversal (engulfing / harami)", "NR7 breakout", "POI / order-block retest",
               "BOS / CHoCH retest", "Equal-high / equal-low liquidity sweep",
               "15-Minute ORB + Supertrend (10,2) — separate",
               "ORB + 3 Rules — independent",
               "15-Minute ORB + Supertrend (10,2) — 1/3/5 min"]
TRAIL_NAMES = ("15-Minute ORB + Supertrend (10,2) — separate", "15-Minute ORB + Supertrend (10,2) — 1/3/5 min")   # strategies that exit on a trailing Supertrend(10,2), not a fixed target
TRAIL_KS = (21, 23)
TF_MIN = {"1 min": 1, "3 min": 3, "5 min": 5}
DEV_K = 14
DIRECT_KS = (11, 12, 14, 15)          # strategies with their own target: reward:risk is checked against it
STRAT_ALL = STRAT_NAMES + ["Quick screen rule (scanner)"]


def cluster_levels(vals, tol):
    if not vals:
        return []
    vals = sorted(vals)
    groups = [[vals[0]]]
    for x in vals[1:]:
        if x - float(np.mean(groups[-1])) <= tol:
            groups[-1].append(x)
        else:
            groups.append([x])
    return [(float(np.mean(g)), len(g)) for g in groups]


def sr_arrays(d, w=5, lookback=150):
    """Support / resistance known at each bar (pivots are used only after they are confirmed: no look-ahead)."""
    h, l, c, at, e50 = (d[k].to_numpy(float) for k in ("High", "Low", "Close", "ATR14", "EMA50"))
    n = len(d)
    ph = [i for i in range(w, n - w) if h[i] >= h[i - w:i + w + 1].max()]
    pl = [i for i in range(w, n - w) if l[i] <= l[i - w:i + w + 1].min()]
    res_near, sup_lvl = np.full(n, np.nan), np.full(n, np.nan)
    sup_cnt, sup_kind = np.zeros(n), np.zeros(n)
    low3 = pd.Series(l).rolling(3, min_periods=1).min().to_numpy()
    for t in range(2 * w, n):
        tol = 0.6 * at[t] if np.isfinite(at[t]) else c[t] * 0.01
        pool = ([h[i] for i in ph[bisect_left(ph, t - lookback):bisect_right(ph, t - w)]]
                + [l[i] for i in pl[bisect_left(pl, t - lookback):bisect_right(pl, t - w)]])
        groups = cluster_levels(pool, tol)
        above = [g[0] for g in groups if g[0] > c[t] * 1.003]
        if above:
            res_near[t] = min(above)
        best = None
        for lv, cnt in groups:
            if lv < c[t] and low3[t] <= lv + tol and low3[t] >= lv - 1.5 * tol and (best is None or lv > best[0]):
                best = (lv, cnt)
        if best:
            sup_lvl[t], sup_cnt[t], sup_kind[t] = best[0], best[1], 1
        elif np.isfinite(e50[t]) and c[t] > e50[t] and e50[t] - 1.5 * tol <= low3[t] <= e50[t] + tol:
            sup_lvl[t], sup_cnt[t], sup_kind[t] = e50[t], 0, 2
    return dict(res_near=res_near, sup_lvl=sup_lvl, sup_cnt=sup_cnt, sup_kind=sup_kind, low3=low3)


def retest_arrays(d, lookback=20, window=10):
    """Breakout above the prior 20-day high (with volume), then a retest of that level within 10 bars."""
    h, l, c, v, va, at = (d[k].to_numpy(float) for k in ("High", "Low", "Close", "Volume", "VolAvg20", "ATR14"))
    n = len(d)
    lvl, retest, brk = np.full(n, np.nan), np.zeros(n, bool), np.full(n, -1)
    active = None
    for t in range(lookback + 1, n):
        tol = 0.6 * at[t] if np.isfinite(at[t]) else c[t] * 0.01
        if active is not None and (t - active[0] > window or c[t] < active[1] - tol):
            active = None
        if active is None:
            r_ = h[t - lookback:t].max()
            if c[t] > r_ and np.isfinite(va[t]) and v[t] > va[t]:
                active = (t, r_)
            continue
        if t > active[0]:
            lvl[t], brk[t] = active[1], active[0]
            retest[t] = bool(l[t] <= active[1] + tol and c[t] > active[1])
    return dict(rt_lvl=lvl, rt_retest=retest, rt_brk=brk)


def smc_arrays(d, w=2):
    """Market structure (BOS / CHoCH), Fibonacci legs, fair value gaps, order blocks and the liquidity-sweep 'sniper'
    state machine. Built bar by bar from swing points that are already confirmed (no look-ahead)."""
    o, h, l, c, at = (d[x].to_numpy(float) for x in ("Open", "High", "Low", "Close", "ATR14"))
    n = len(d)
    is_ph, is_pl = np.zeros(n, bool), np.zeros(n, bool)
    for i in range(w, n - w):
        if h[i] >= h[i - w:i + w + 1].max() and h[i] > h[i - 1]:
            is_ph[i] = True
        if l[i] <= l[i - w:i + w + 1].min() and l[i] < l[i - 1]:
            is_pl[i] = True
    nanf = lambda: np.full(n, np.nan)
    brk_kind, struct = np.zeros(n), np.zeros(n)
    ub_age, ub_lvl, ub_kind = np.full(n, 999.0), nanf(), np.zeros(n)
    leg_H, leg_L = nanf(), nanf()
    fvg_in, poi_in, poi_any, sn_entry = (np.zeros(n, bool) for _ in range(4))
    fvg_top, fvg_bot, poi_top, poi_bot, poi_ztop, poi_zbot = (nanf() for _ in range(6))
    sn_prog, sn_s, sn_b, sn_cnt = np.zeros(n), np.full(n, -1.0), np.full(n, -1.0), np.zeros(n)
    sn_lvl, sn_ftop, sn_fbot, sn_low = nanf(), nanf(), nanf(), nanf()
    last_sh = last_sl = np.nan
    trend, up_idx, up_lvl, up_kind = 0, -1, np.nan, 0
    leg, pl_piv, fvgs, obs, setup = None, [], [], [], None
    for t in range(n):
        tol = 0.3 * at[t] if np.isfinite(at[t]) else c[t] * 0.003
        p = t - w
        if p >= w:
            if is_ph[p]:
                last_sh = h[p]
                lo_ = l[max(0, p - 40):p + 1].min()
                if np.isfinite(at[p]) and h[p] - lo_ >= 2 * at[p]:
                    leg = (lo_, h[p])
            if is_pl[p]:
                last_sl = l[p]
                pl_piv.append((p, l[p]))
        broke_up = False
        if np.isfinite(last_sh) and c[t] > last_sh:                       # bullish structure break
            kind = 1 if trend >= 0 else 2                                    # 1 = BOS, 2 = CHoCH (against the old trend)
            brk_kind[t], up_idx, up_lvl, up_kind = kind, t, last_sh, kind
            trend, last_sh, broke_up = 1, np.nan, True
        elif np.isfinite(last_sl) and c[t] < last_sl:                     # bearish structure break
            brk_kind[t] = -1 if trend <= 0 else -2
            trend, last_sl = -1, np.nan
        struct[t] = trend
        if up_idx >= 0:
            ub_age[t], ub_lvl[t], ub_kind[t] = t - up_idx, up_lvl, up_kind
        if leg is not None and c[t] < leg[0]:
            leg = None
        if leg is not None:
            leg_L[t], leg_H[t] = leg
        # ---- fair value gaps (bullish) ----
        if t >= 2 and l[t] > h[t - 2] and c[t - 1] > o[t - 1]:
            fvgs.append((h[t - 2], l[t], t))
        keep, hit = [], None
        for fb, ft, f0 in fvgs:
            if f0 == t:
                keep.append((fb, ft, f0))
                continue
            if t - f0 > 40 or c[t] < fb:
                continue
            keep.append((fb, ft, f0))
            if l[t] <= ft and c[t] >= fb:
                hit = (fb, ft)
        fvgs = keep
        if hit:
            fvg_in[t], fvg_bot[t], fvg_top[t] = True, hit[0], hit[1]
        # ---- order blocks (point of interest) ----
        if broke_up:
            for j in range(t - 1, max(-1, t - 11), -1):
                if c[j] < o[j]:
                    obs.append((l[j], h[j], t))
                    break
        keep, hit = [], None
        for ob_, ot_, f0 in obs:
            if t - f0 > 40 or c[t] < ob_:
                continue
            keep.append((ob_, ot_, f0))
            if t > f0 and l[t] <= ot_ and c[t] >= ob_:
                hit = (ob_, ot_)
        obs = keep
        if obs:
            poi_any[t], poi_zbot[t], poi_ztop[t] = True, obs[-1][0], obs[-1][1]
        if hit:
            poi_in[t], poi_bot[t], poi_top[t] = True, hit[0], hit[1]
        # ---- sniper: consolidation -> liquidity sweep of a 3-touch line -> BOS -> back into the FVG ----
        pool = [lv for pi, lv in pl_piv[-14:] if t - 80 <= pi <= t - w]
        cand = [(lv, cnt) for lv, cnt in cluster_levels(pool, tol) if cnt >= 3 and l[t] < lv and c[t] > lv]
        consol = t >= 10 and np.isfinite(at[t]) and (h[t - 10:t].max() - l[t - 10:t].min()) < 3.0 * at[t]
        if cand and consol:
            lv, cnt = max(cand)
            setup = dict(s=t, lvl=lv, cnt=cnt, low=l[t], hi=h[t - 10:t].max(), b=-1, fv=[])
        elif setup is not None:
            if t - setup["s"] > 25 or c[t] < setup["low"]:
                setup = None
            else:
                if t >= 2 and l[t] > h[t - 2] and c[t - 1] > o[t - 1]:
                    setup["fv"].append((h[t - 2], l[t]))
                if setup["b"] < 0:
                    if c[t] > setup["hi"]:
                        setup["b"] = t
                else:
                    for fb, ft in setup["fv"]:
                        if l[t] <= ft and c[t] >= fb:
                            sn_entry[t] = True
                            break
        if setup is not None:
            sn_prog[t] = 3 if sn_entry[t] else (2 if setup["b"] >= 0 else 1)
            sn_s[t], sn_b[t], sn_cnt[t], sn_lvl[t], sn_low[t] = setup["s"], setup["b"], setup["cnt"], setup["lvl"], setup["low"]
            if setup["fv"]:
                sn_fbot[t], sn_ftop[t] = setup["fv"][-1]
            if sn_entry[t]:
                setup = None
    return dict(brk_kind=brk_kind, struct=struct, ub_age=ub_age, ub_lvl=ub_lvl, ub_kind=ub_kind, leg_H=leg_H, leg_L=leg_L,
                fvg_in=fvg_in, fvg_top=fvg_top, fvg_bot=fvg_bot, poi_in=poi_in, poi_any=poi_any, poi_top=poi_top,
                poi_bot=poi_bot, poi_ztop=poi_ztop, poi_zbot=poi_zbot, sn_entry=sn_entry, sn_prog=sn_prog, sn_s=sn_s,
                sn_b=sn_b, sn_cnt=sn_cnt, sn_lvl=sn_lvl, sn_ftop=sn_ftop, sn_fbot=sn_fbot, sn_low=sn_low)


def intraday_arrays(d):
    """Opening range (9:15–9:30) breakout and the 9:20-close ± deviation levels, per trading day."""
    n = len(d)
    nanf = lambda: np.full(n, np.nan)
    out = dict(is_intra=False, or_hi=nanf(), or_lo=nanf(), orb_long=np.zeros(n, bool), orb_short=np.zeros(n, bool),
               dev_ref=nanf(), dev_up=nanf(), dev_dn=nanf(), dev_long=np.zeros(n, bool), dev_short=np.zeros(n, bool))
    if n < 5:
        return out
    idx = d.index
    step = pd.Series(idx[1:] - idx[:-1]).median()
    if step >= pd.Timedelta(hours=20):
        return out
    out["is_intra"] = True
    step_m = int(round(step.total_seconds() / 60))
    ix = idx.tz_convert(IST) if idx.tz is not None else idx
    mins = (ix.hour * 60 + ix.minute).to_numpy()
    codes = pd.factorize(ix.date)[0]
    h, l, c = (d[x].to_numpy(float) for x in ("High", "Low", "Close"))
    for dc in np.unique(codes):
        pos = np.where(codes == dc)[0]
        pm = mins[pos]
        if step_m <= 15:
            in_or = (pm >= 555) & (pm < 570)
            if in_or.any():
                orh, orl = h[pos[in_or]].max(), l[pos[in_or]].min()
                after = pm >= 570
                out["or_hi"][pos[after]], out["or_lo"][pos[after]] = orh, orl
                cand = pos[after & (pm < 870)]
                up, dn = cand[c[cand] > orh], cand[c[cand] < orl]
                if len(up):
                    out["orb_long"][up[0]] = True
                if len(dn):
                    out["orb_short"][dn[0]] = True
        if step_m <= 5:
            ref_bars = pos[(pm >= 555) & (pm + step_m <= 560)]
            if len(ref_bars):
                ref = c[ref_bars[-1]]
                upv, dnv = ref * (1 + dev_pct / 100), ref * (1 - dev_pct / 100)
                aft = pm >= 560
                out["dev_ref"][pos[aft]], out["dev_up"][pos[aft]], out["dev_dn"][pos[aft]] = ref, upv, dnv
                cand = pos[aft & (pm < 900)]
                up, dn = cand[c[cand] > upv], cand[c[cand] < dnv]
                if len(up):
                    out["dev_long"][up[0]] = True
                if len(dn):
                    out["dev_short"][dn[0]] = True
    return out


def prep_strategy_data(d):
    o, h, l, c = (d[k].to_numpy(float) for k in ("Open", "High", "Low", "Close"))
    n = len(d)
    idx = np.arange(n)
    ok, ok4 = idx >= 1, idx >= 4
    rng = np.maximum(h - l, 1e-9)
    body = np.abs(c - o)
    body_eff = np.maximum(body, 0.1 * rng)
    upper, lower = h - np.maximum(o, c), np.minimum(o, c) - l
    po, pc, ph_ = np.roll(o, 1), np.roll(c, 1), np.roll(h, 1)
    green, red = c > o, c < o
    bull_engulf = ok & green & (pc < po) & (c >= po) & (o <= pc)
    hammer = ok & green & (lower >= 2 * body_eff) & (upper <= body_eff) & (c >= l + 0.6 * rng)
    bull_close = ok & green & (c > ph_) & (body >= 0.4 * rng)
    shoot = ok4 & (upper >= 2 * body_eff) & (lower <= 0.35 * body_eff) & (c <= l + 0.45 * rng) & (pc > np.roll(c, 4))
    bear_engulf = ok & red & (pc > po) & (c <= po) & (o >= pc)
    tp, vol = (h + l + c) / 3, d["Volume"].to_numpy(float)
    vwap20 = (pd.Series(tp * vol).rolling(20).sum() / pd.Series(vol).rolling(20).sum()).to_numpy()
    A = dict(ok=ok, bull_engulf=bull_engulf, hammer=hammer, bull_close=bull_close,
             bull_confirm=bull_engulf | hammer | bull_close, shoot=shoot, bear_engulf=bear_engulf, vwap20=vwap20)
    A["bull_harami"] = ok & green & (pc < po) & (o > pc) & (c < po) & (body < np.abs(po - pc))
    A["bear_harami"] = ok & red & (pc > po) & (o < pc) & (c > po) & (body < np.abs(pc - po))
    rngb = h - l
    nr7 = ok4 & (idx >= 6) & (rngb <= pd.Series(rngb).rolling(7).min().to_numpy() + 1e-12)
    nr7_prev = np.roll(nr7, 1) & ok
    A["nr7"], A["nr7_prev"] = nr7, nr7_prev
    A["nr7_up"] = nr7_prev & (c > ph_) & green
    A["nr7_lo"] = np.roll(l, 1)
    A["hh40"] = pd.Series(h).rolling(40, min_periods=10).max().to_numpy()
    A["ll40"] = pd.Series(l).rolling(40, min_periods=10).min().to_numpy()
    A.update(sr_arrays(d))
    A.update(retest_arrays(d))
    A.update(smc_arrays(d))
    A.update(intraday_arrays(d))
    return A


# ---- ORB + 3 Rules (independent copy of the ORB strategy; originals stay untouched) ----
ORB3_MAX_EXT_ATR = 0.75      # Rule 2: furthest allowed entry above the OR high, in ATR (tune by backtest)
ORB3_RETEST_TOL_ATR = 0.15   # Rule 2: how close a pullback must come to the OR high to count as a retest
ORB3_STOP_BUF_ATR = 0.10     # Rule 3: buffer below breakout-candle / retest low
ORB3_MIN_RISK_PCT, ORB3_MAX_RISK_PCT = 0.15, 2.5   # Rule 3: risk too tiny (noise) or too big -> skip


def orb3_signals(d, res):
    """Per day, scan candles from 09:30 to 14:30. Candidate = fresh breakout candle (first close above the 15-minute
    high of the day) or a later retest candle (touches the OR high zone, closes back above it as a green candle).
    Each candidate must pass Rule 2 (not extended) and Rule 3 (valid stop and >= 1:2 with room to resistance).
    A failed candidate is skipped and the next candidate of that day is awaited. One entry per day."""
    n = len(d)
    o, h, l, c, at = (d[x].to_numpy(float) for x in ("Open", "High", "Low", "Close", "ATR14"))
    orh, _ = opening_range_15m(d)
    ix = d.index.tz_convert(IST) if d.index.tz is not None else d.index
    mins = (ix.hour * 60 + ix.minute).to_numpy()
    dates = pd.Index(ix.date)
    r1, r2, r3, first = (np.zeros(n, bool) for _ in range(4))
    stop = l - ORB3_STOP_BUF_ATR * at
    for day in dates.unique():
        pos = np.where(dates == day)[0]
        broke = done = False
        for i in pos:
            if mins[i] < 570 or mins[i] >= 870 or not (np.isfinite(orh[i]) and np.isfinite(at[i])):
                continue
            is_bo = (not broke) and c[i] > orh[i]                      # Rule 1: fresh, first close above OR high
            is_rt = broke and i > 0 and l[i] <= orh[i] + ORB3_RETEST_TOL_ATR * at[i] and c[i] > orh[i] and c[i] > o[i]
            if is_bo:
                broke = True
            if not (is_bo or is_rt):
                continue
            r1[i] = True
            if is_rt:                                                  # Rule 3: stop at retest low
                stop[i] = min(l[i], l[i - 1]) - ORB3_STOP_BUF_ATR * at[i]
            ext_ok = (c[i] - orh[i]) <= ORB3_MAX_EXT_ATR * at[i]       # Rule 2: don't chase
            risk = c[i] - stop[i]
            rp = risk / max(c[i], 1e-9) * 100.0
            rr_ok = (risk > 0) and (ORB3_MIN_RISK_PCT <= rp <= ORB3_MAX_RISK_PCT) and \
                    ((not np.isfinite(res[i])) or (res[i] - c[i] >= 2.0 * risk))   # Rule 3: min 1:2 else SKIP
            r2[i], r3[i] = ext_ok, rr_ok
            if ext_ok and rr_ok and not done:
                first[i] = done = True
    return dict(r1=r1, r2=r2, r3=r3, first=first, stop=stop)


def pattern_name(A, t):
    if A["bull_engulf"][t]:
        return "bullish engulfing candle"
    if A["bull_harami"][t]:
        return "bullish harami candle"
    if A["hammer"][t]:
        return "hammer candle"
    if A["bull_close"][t]:
        return "strong close above the previous high"
    return ""


def market_regime(d):
    c, e20, e50 = (float(d[k].iloc[-1]) for k in ("Close", "EMA20", "EMA50"))
    prev = float(d["EMA50"].iloc[-11]) if len(d) > 11 else e50
    slope = (e50 / prev - 1) * 100
    if e20 > e50 and c > e50 and slope > 0.3:
        return dict(name="UPTREND", kind="success",
                    en="EMA 20 above EMA 50 and rising. Best time to buy pullbacks at support.",
                    ta="ஏற்றம்: ஆதரவு (support) பகுதியில் வாங்கலாம்.")
    if e20 < e50 and c < e50 and slope < -0.3:
        return dict(name="DOWNTREND", kind="error",
                    en="Price is below a falling EMA 50. Avoid new buys; wait for EMA 20 to cross back above EMA 50.",
                    ta="இறக்கம்: புதிதாக வாங்க வேண்டாம்; EMA 20 மேலே செல்லும் வரை காத்திருக்கவும்.")
    return dict(name="SIDEWAYS", kind="warning",
                en="No clear trend. Buy only at clear support, sell near resistance, use smaller size. Breakouts fail often here.",
                ta="பக்கவாட்டு சந்தை: தெளிவான ஆதரவில் மட்டும் வாங்கவும்; சிறிய அளவில் மட்டும்.")


def compute_strategy(d, A, k):
    c, o, l, at = (d[x].to_numpy(float) for x in ("Close", "Open", "Low", "ATR14"))
    e20, e50, rsi = (d[x].to_numpy(float) for x in ("EMA20", "EMA50", "RSI14"))
    ok, up, green, low3 = A["ok"], e20 > e50, c > o, A["low3"]
    low5 = pd.Series(l).rolling(5, min_periods=1).min().to_numpy()
    sup, res = A["sup_lvl"], A["res_near"]
    below_sup = np.minimum(np.where(np.isfinite(sup), sup, np.inf), low3) - 0.25 * at
    tgt_over = None
    if k == 0:
        conds = [("EMA 20 is above EMA 50 (uptrend)", up),
                 ("Price pulled back into a support area", np.isfinite(sup)),
                 ("Bullish confirmation candle closed (engulfing / hammer / strong close)", A["bull_confirm"])]
        stop = below_sup
    elif k == 1:
        cross20 = ok & (c > e20) & (np.roll(c, 1) <= np.roll(e20, 1))
        cross_ma = ok & up & (np.roll(e20, 1) <= np.roll(e50, 1)) & (c > e20)
        conds = [("EMA 20 is above EMA 50 (uptrend)", up),
                 ("Price just crossed above EMA 20 (or EMA 20 crossed above EMA 50)", cross20 | cross_ma),
                 ("Green candle closed", green)]
        stop = low5 - 0.25 * at
    elif k == 2:
        conds = [("Market is not in a downtrend", ~((e20 < e50) & (c < e50))),
                 ("Price bounced at a support level", np.isfinite(sup)),
                 ("Bullish confirmation candle closed", A["bull_confirm"])]
        stop = below_sup
    elif k == 3:
        lvl = A["rt_lvl"]
        conds = [("Resistance was broken recently with above-average volume", np.isfinite(lvl)),
                 ("Price came back to retest the broken level and held above it", A["rt_retest"]),
                 ("Bullish confirmation candle closed", A["bull_confirm"]),
                 ("Price is above EMA 50", c > e50)]
        stop = np.minimum(np.where(np.isfinite(lvl), lvl, np.inf), low3) - 0.25 * at
    elif k == 4:
        rmin = pd.Series(rsi).shift(1).rolling(5).min().to_numpy()
        conds = [("Uptrend: EMA 20 above EMA 50 and price above EMA 50", up & (c > e50)),
                 ("RSI dipped below 40 and turned back up", ok & (rmin < 40) & (rsi > 40) & (rsi > np.roll(rsi, 1))),
                 ("Green candle closed", green)]
        stop = low5 - 0.25 * at
    elif k == 5:
        vw = d["VWAP"].to_numpy(float) if "VWAP" in d.columns else A["vwap20"]
        conds = [("EMA 20 is above EMA 50 (uptrend)", up),
                 ("Price dipped below VWAP and closed back above it", (l < vw) & (c > vw)),
                 ("Green candle closed", green)]
        stop = low3 - 0.25 * at
    elif k == 6:
        m, sg = d["MACD"].to_numpy(float), d["MACD_S"].to_numpy(float)
        conds = [("EMA 20 is above EMA 50 (uptrend)", up),
                 ("MACD line crossed above its signal line", ok & (m > sg) & (np.roll(m, 1) <= np.roll(sg, 1))),
                 ("Price closed above EMA 20", c > e20)]
        stop = low5 - 0.25 * at
    elif k == 7:
        sdir, sline = d["ST_DIR"].to_numpy(float), d["ST"].to_numpy(float)
        conds = [("Supertrend flipped to BUY (price closed above the Supertrend line)",
                  ok & (sdir > 0) & (np.roll(sdir, 1) < 0)),
                 ("Price is above EMA 50", c > e50),
                 ("Green candle closed", green)]
        stop = sline - 0.1 * at
    elif k == 8:
        cci = d["CCI20"].to_numpy(float)
        conds = [("Uptrend: EMA 20 above EMA 50 and price above EMA 50", up & (c > e50)),
                 ("CCI was below -100 and moved back up through -100 (momentum returning)",
                  ok & (np.roll(cci, 1) <= -100) & (cci > -100)),
                 ("Green candle closed", green)]
        stop = low5 - 0.25 * at
    elif k == 9:
        bbl = d["BB_L"].to_numpy(float)
        conds = [("EMA 20 is above EMA 50 (uptrend)", up),
                 ("Price dipped to the lower Bollinger band and closed back inside", (l <= bbl) & (c > bbl)),
                 ("Green candle closed", green)]
        stop = low3 - 0.25 * at
    elif k == 10:
        sdir, sline, cci = (d[x].to_numpy(float) for x in ("ST_DIR", "ST", "CCI20"))
        conds = [("Trend: Supertrend is BUY and EMA 20 is above EMA 50", (sdir > 0) & up),
                 ("Momentum: RSI between 50 and 68 and rising", (rsi >= 50) & (rsi <= 68) & (rsi > np.roll(rsi, 1))),
                 ("Momentum: CCI just crossed above 0", ok & (np.roll(cci, 1) <= 0) & (cci > 0)),
                 ("Green candle closed", green)]
        stop = np.minimum(sline, low5) - 0.1 * at
    elif k == 11:                                           # Fibonacci golden pocket / OTE
        legH, legL = A["leg_H"], A["leg_L"]
        R_ = legH - legL
        in_zone = np.isfinite(R_) & (l <= legH - 0.5 * R_) & (c >= legH - 0.79 * R_)
        conds = [("A clear up-leg exists (swing low → swing high)", np.isfinite(R_)),
                 ("Price pulled back into the 0.50–0.79 zone (golden pocket / OTE)", in_zone),
                 ("Structure is bullish (uptrend or bullish BOS)", up | (A["struct"] > 0)),
                 ("Bullish confirmation candle closed", A["bull_confirm"])]
        stop = legL - 0.25 * at
        tgt_over = legH + 0.618 * R_                       # 1.618 extension of the leg
    elif k == 12:                                           # premium / discount
        hh, ll = A["hh40"], A["ll40"]
        eq = (hh + ll) / 2
        conds = [("Structure turned bullish recently (BOS / CHoCH up in the last 20 bars)", A["ub_age"] <= 20),
                 ("Price is in DISCOUNT (below the 50% equilibrium of the range)", c < eq),
                 ("Bullish confirmation candle closed", A["bull_confirm"])]
        stop = low5 - 0.25 * at
        tgt_over = hh                                      # buy discount, sell premium
    elif k == 13:                                           # opening range breakout
        vw = d["VWAP"].to_numpy(float) if "VWAP" in d.columns else A["vwap20"]
        conds = [("Price closed above the opening-range high (9:15–9:30 high)", A["orb_long"]),
                 ("Trending: price above VWAP and EMA 20 above EMA 50", (c > vw) & up)]
        stop = (A["or_hi"] + A["or_lo"]) / 2
    elif k == 14:                                           # opening deviation: 9:20 close + x%
        vw = d["VWAP"].to_numpy(float) if "VWAP" in d.columns else A["vwap20"]
        conds = [(f"Price closed above the 9:20 close + {dev_pct:g}%", A["dev_long"]),
                 ("Trending: EMA 20 above EMA 50 and price above VWAP", up & (c > vw))]
        stop = A["dev_ref"]
        tgt_over = c + dev_rr * (c - stop)
    elif k == 15:                                           # sniper: BOS + consolidation + liquidity sweep + FVG
        pr = A["sn_prog"]
        conds = [("Rule 1 — BOS: price closed above the consolidation high after the sweep", pr >= 2),
                 ("Rule 2 — Consolidation (tight range) before the sweep", pr >= 1),
                 ("Rule 3 — Liquidity sweep of a line touched 3+ times (equal lows), closed back above", pr >= 1),
                 ("Rule 4 — Price came back inside the fair value gap (FVG)", pr >= 3)]
        stop = A["sn_low"] - 0.1 * at
        tgt_over = c + 3 * (c - stop)
    elif k == 16:                                           # engulfing / harami reversal
        hh, ll = A["hh40"], A["ll40"]
        conds = [("Bullish engulfing or bullish harami candle closed", A["bull_engulf"] | A["bull_harami"]),
                 ("At a support area or in the discount half of the range", np.isfinite(sup) | (c < (hh + ll) / 2)),
                 ("Market is not in a downtrend", ~((e20 < e50) & (c < e50)))]
        stop = np.minimum(l, np.roll(l, 1)) - 0.25 * at
    elif k == 17:                                           # NR7
        conds = [("Yesterday's candle was the narrowest of the last 7 (NR7)", A["nr7_prev"]),
                 ("Price broke above the NR7 high with a green candle", A["nr7_up"]),
                 ("Price is above EMA 50 (not a downtrend)", c > e50)]
        stop = A["nr7_lo"] - 0.1 * at
    elif k == 18:                                           # point of interest / order block
        conds = [("A bullish structure break left an order block (last down candle before the push)", A["poi_any"]),
                 ("Price returned into the order-block zone and held", A["poi_in"]),
                 ("Bullish confirmation candle closed", A["bull_confirm"])]
        stop = A["poi_bot"] - 0.25 * at
    elif k == 19:                                           # BOS / CHoCH retest
        lvl_, age_ = A["ub_lvl"], A["ub_age"]
        conds = [("Bullish BOS / CHoCH happened in the last 12 bars", (age_ >= 1) & (age_ <= 12)),
                 ("Price came back to retest the broken level and held above it", (l <= lvl_ + 0.3 * at) & (c > lvl_)),
                 ("Bullish confirmation candle closed", A["bull_confirm"])]
        stop = np.minimum(lvl_, low3) - 0.25 * at
    elif k == 20:                                           # equal lows swept = bullish; mirrored short is equal highs
        pool = A["sup_lvl"]
        touches = A["sup_cnt"]
        swept = np.isfinite(pool) & (touches >= 2) & (l < pool - 0.10 * at) & (c > pool)
        conds = [("A repeated liquidity level exists (2+ prior support touches)", np.isfinite(pool) & (touches >= 2)),
                 ("Price swept below equal lows and closed back above the liquidity level", swept),
                 ("Bullish confirmation candle closed after the sweep", A["bull_confirm"]),
                 ("Price is above EMA 50 (avoid bearish market)", c > e50)]
        stop = np.minimum(l, pool) - 0.15 * at
    elif k == 21:                                           # separate 15m ORB + Supertrend(10,2)
        st2, st2_dir = supertrend_10_2(d)
        orh, orl = opening_range_15m(d)
        prev_c = np.r_[np.nan, c[:-1]]
        fresh_break = (c > orh + 1.0) & (prev_c <= orh + 1.0)
        is_3m = len(d.index) > 2 and abs((d.index[1]-d.index[0]).total_seconds()/60 - 3) < 0.2
        conds = [("Use the 3-minute chart for this strategy", np.full(len(d), is_3m)),
                 ("First 15-minute opening range (09:15–09:30) is available", np.isfinite(orh) & np.isfinite(orl)),
                 ("Fresh 3-minute candle close is at least ₹1 above 15-minute high", fresh_break),
                 ("Entry candle closed above independent Supertrend(10,2)", (c > st2) & (st2_dir > 0))]
        stop = st2
        tgt_over = c + 2.0 * np.maximum(c - stop, 0.0)  # display/risk validation only; actual exit trails ST2
    elif k == 22:                                           # copy of ORB (13) + 3 rules, fully independent
        vw = d["VWAP"].to_numpy(float) if "VWAP" in d.columns else A["vwap20"]
        orh, orl = opening_range_15m(d)
        O3 = orb3_signals(d, res)
        is_3m = len(d.index) > 2 and abs((d.index[1]-d.index[0]).total_seconds()/60 - 3) < 0.2
        conds = [("Use the 3-minute chart for this strategy", np.full(len(d), is_3m)),
                 ("15-minute opening range (09:15–09:30) is available", np.isfinite(orh) & np.isfinite(orl)),
                 ("Trending: price above VWAP and EMA 20 above EMA 50 (same filter as the ORB strategy)", (c > vw) & up),
                 ("Rule 1 — Fresh 3-minute close above the 15-minute high (first breakout of the day, or a confirmed retest)", O3["r1"]),
                 (f"Rule 2 — Late-entry protection: entry within {ORB3_MAX_EXT_ATR:g} ATR of the 15-minute high", O3["r2"]),
                 ("Rule 3 — Stop at breakout-candle / retest low, risk sensible, Reward : Risk at least 1 : 2", O3["r3"]),
                 ("First valid signal of the day (a skipped signal waits for the next one)", O3["first"])]
        stop = O3["stop"]
    elif k == 23:                                           # independent 15m ORB + Supertrend(10,2) on 1 / 3 / 5-minute candles
        st2, st2_dir = supertrend_10_2(d)
        step_m = int(round((d.index[1] - d.index[0]).total_seconds() / 60)) if len(d.index) > 2 else 0
        orh, orl = opening_range_15m(d, min_bars=max(1, 15 // max(step_m, 1) - 1))   # 1m:14 · 3m:4 · 5m:2 candles
        prev_c = np.r_[np.nan, c[:-1]]
        fresh_break = (c > orh + 1.0) & (prev_c <= orh + 1.0)
        conds = [("Use the 1, 3 or 5-minute chart for this strategy", np.full(len(d), step_m in (1, 3, 5))),
                 ("First 15-minute opening range (09:15–09:30) is available", np.isfinite(orh) & np.isfinite(orl)),
                 ("Fresh candle close is at least ₹1 above the 15-minute high", fresh_break),
                 ("Entry candle closed above Supertrend(10,2)", (c > st2) & (st2_dir > 0))]
        stop = st2
        tgt_over = c + 2.0 * np.maximum(c - stop, 0.0)  # display only; the real exit trails Supertrend(10,2)
    else:
        va, v = d["VolAvg20"].to_numpy(float), d["Volume"].to_numpy(float)
        conds = [("EMA 20 above EMA 50", up), ("Price above EMA 20", c > e20),
                 ("RSI between 45 and 68", (rsi >= 45) & (rsi <= 68)), ("Volume above 20-day average", v > va)]
        stop = c - np.clip(1.5 * at, 0.005 * c, 0.03 * c)
    risk = c - stop
    target = c + 2 * risk if tgt_over is None else tgt_over
    if k < len(STRAT_NAMES) and k not in TRAIL_KS:
        rp = risk / c * 100
        conds.append(("Stop-loss below the setup is a sensible distance away", (rp >= (0.08 if A["is_intra"] else 0.3)) & (rp <= 8)))
        if k in DIRECT_KS:
            conds.append(("Reward : Risk is at least 1 : 2", (target - c) >= 2 * risk - 1e-9))
        else:
            conds.append(("Reward : Risk is at least 1 : 2 (no resistance too close)",
                          ~np.isfinite(res) | ((res - c) >= 2 * risk)))
        if k == 2:
            target = np.where(np.isfinite(res), res, target)
    entry = np.logical_and.reduce([x for _, x in conds])
    return dict(k=k, conds=conds, stop=stop, target=target, entry=entry)


def reason_text(S, A, d, t):
    k = S["k"]
    c, e20, e50, rsi = (float(d[x].iloc[t]) for x in ("Close", "EMA20", "EMA50", "RSI14"))
    stop, tgt = float(S["stop"][t]), float(S["target"][t])
    pat = pattern_name(A, t) or "bullish candle"
    sup, cnt, kind = A["sup_lvl"][t], int(A["sup_cnt"][t]), A["sup_kind"][t]
    lvl = A["rt_lvl"][t]
    vw = float(d["VWAP"].iloc[t]) if "VWAP" in d.columns else float(A["vwap20"][t])
    sup_txt = "EMA 50" if kind == 2 else f"{cnt} touches"
    cci_, st_ = float(d["CCI20"].iloc[t]), float(d["ST"].iloc[t])
    legH, legL = A["leg_H"][t], A["leg_L"][t]
    R_ = legH - legL
    fr = min((0.5, 0.618, 0.705, 0.786), key=lambda x: abs((legH - c) / R_ - x)) if np.isfinite(R_) and R_ > 0 else 0.618
    hh_, orh, ref, dup = A["hh40"][t], A["or_hi"][t], A["dev_ref"][t], A["dev_up"][t]
    snc, snl, snt, snb = A["sn_cnt"][t], A["sn_lvl"][t], A["sn_ftop"][t], A["sn_fbot"][t]
    nr_hi = float(np.roll(d["High"].to_numpy(float), 1)[t])
    pot, pob, ubl, ubk = A["poi_top"][t], A["poi_bot"][t], A["ub_lvl"][t], A["ub_kind"][t]
    base = {0: f"Uptrend (EMA20 ₹{e20:,.2f} > EMA50 ₹{e50:,.2f}) + pullback to support ₹{sup:,.2f} ({sup_txt}) + {pat}",
            1: f"Price crossed above EMA 20 (₹{e20:,.2f}) while EMA 20 > EMA 50 (uptrend)",
            2: f"Bounce at support ₹{sup:,.2f} ({sup_txt}) + {pat}; target = next resistance",
            3: f"Broke resistance ₹{lvl:,.2f} with volume, then retested it and held + {pat}",
            4: f"RSI dipped below 40 and turned up (now {rsi:.0f}) in an uptrend",
            5: f"Price dipped below VWAP (₹{vw:,.2f}) and closed back above it in an uptrend",
            6: "MACD crossed above its signal line in an uptrend (EMA 20 > EMA 50)",
            7: f"Supertrend flipped to BUY (line ₹{st_:,.2f}) and price is above EMA 50",
            8: f"CCI came back up through -100 (now {cci_:.0f}) in an uptrend — momentum returning",
            9: "Price dipped to the lower Bollinger band and closed back inside, in an uptrend",
            10: f"Trend + momentum agree: Supertrend BUY, EMA 20 > EMA 50, RSI {rsi:.0f} rising, CCI crossed above 0",
            11: f"Pulled back to the {fr:g} Fibonacci level of the last up-leg ₹{legL:,.2f}→₹{legH:,.2f} (OTE zone 0.62–0.79) + {pat}",
            12: f"Price is in the DISCOUNT half after a bullish BOS/CHoCH + {pat}; target = range high ₹{hh_:,.2f}",
            13: f"Closed above the opening-range high ₹{orh:,.2f} (9:15–9:30) while above VWAP in an uptrend",
            14: f"Closed above the 9:20 close ₹{ref:,.2f} + {dev_pct:g}% = ₹{dup:,.2f} in an uptrend; target {dev_rr}R",
            15: f"Sniper: consolidation → liquidity sweep of a {int(snc)}-touch line ₹{snl:,.2f} → BOS → price back inside the FVG ₹{snb:,.2f}–₹{snt:,.2f}",
            16: f"{pat.capitalize()} at support / in the discount half of the range, market not in a downtrend",
            17: f"NR7 breakout: closed above the narrow-range candle high ₹{nr_hi:,.2f} in a market that is not falling",
            18: f"Returned into the order block ₹{pob:,.2f}–₹{pot:,.2f} after a bullish break and held + {pat}",
            19: f"Bullish {'BOS' if ubk == 1 else 'CHoCH'} at ₹{ubl:,.2f}; the retest held + {pat}",
            21: f"Fresh 3-minute close above 15-minute OR high ₹{orh:,.2f} + ₹1, with Supertrend(10,2) support; exit trails the Supertrend line",
            22: f"ORB + 3 Rules: fresh 3-minute close (or confirmed retest) above 15-minute high ₹{orh:,.2f}, within {ORB3_MAX_EXT_ATR:g} ATR; SL at breakout/retest low; target 2R",
            23: f"Fresh close above 15-minute OR high ₹{orh:,.2f} + ₹1, above Supertrend(10,2); stop = Supertrend line, exit when a candle closes below it",
            len(STRAT_NAMES): "Quick screen: EMA20 > EMA50, price > EMA20, RSI 45–68, volume above average"}[k]
    rr = (tgt - c) / (c - stop) if c > stop else float("nan")
    return f"{base}. Stop ₹{stop:,.2f} · Target ₹{tgt:,.2f} · R:R 1:{rr:.1f}"


def strategy_last(d, A, S):
    t = len(d) - 1
    checks = [(lab, bool(arr[t])) for lab, arr in S["conds"]]
    c, stop, tgt = float(d["Close"].iloc[t]), float(S["stop"][t]), float(S["target"][t])
    ok = bool(np.isfinite(stop) and stop < c)
    sig = bool(S["entry"][t])
    return dict(signal=sig, checks=checks, entry=c, stop=stop if ok else np.nan, target=tgt if ok else np.nan,
                rr=(tgt - c) / (c - stop) if ok else np.nan, reason=reason_text(S, A, d, t) if sig else "",
                missing=[lab for lab, v in checks if not v])


_FLIP = [("dipped below", "spiked above"), ("turned back up", "turned back down"), ("up through", "down through"),
         ("above", "below"), ("Above", "Below"), ("uptrend", "downtrend"), ("Uptrend", "Downtrend"), ("bullish", "bearish"),
         ("Bullish", "Bearish"), ("support", "resistance"), ("Support", "Resistance"), ("BUY", "SELL"), ("Green", "Red"),
         ("green", "red"), ("lower", "upper"), ("DISCOUNT", "PREMIUM"), ("equal lows", "equal highs"), ("rising", "falling"),
         ("-100", "+100"), ("down-leg", "up-leg"), ("narrowest", "narrowest"), ("up-leg", "down-leg")]
_FLIPMAP = {}
for _a, _b in _FLIP:
    _FLIPMAP.setdefault(_a, _b)
    _FLIPMAP.setdefault(_b, _a)
_FLIPRE = re.compile("|".join(re.escape(x) for x in sorted(_FLIPMAP, key=len, reverse=True)))


def flip_label(lab: str) -> str:
    return _FLIPRE.sub(lambda m: _FLIPMAP[m.group(0)], lab)


def dev_short(d, A):
    c = d["Close"].to_numpy(float)
    e20, e50 = d["EMA20"].to_numpy(float), d["EMA50"].to_numpy(float)
    vw = d["VWAP"].to_numpy(float) if "VWAP" in d.columns else A["vwap20"]
    conds = [(f"Price closed below the 9:20 close − {dev_pct:g}%", A["dev_short"]),
             ("Trending down: EMA 20 below EMA 50 and price below VWAP", (e20 < e50) & (c < vw))]
    stop = A["dev_ref"]
    target = c - dev_rr * (stop - c)
    return dict(k=DEV_K, conds=conds, stop=stop, target=target, entry=np.logical_and.reduce([x for _, x in conds]))


def compute_short(d, intraday, A):
    """Bearish mirror of every strategy: the same rules on mirrored prices give SELL (short) setups."""
    K = float(d["High"].max() + d["Low"].min())
    m = pd.DataFrame({"Open": K - d["Open"], "High": K - d["Low"], "Low": K - d["High"], "Close": K - d["Close"],
                      "Volume": d["Volume"]}, index=d.index)
    dm = add_indicators(m, intraday)
    Am = prep_strategy_data(dm)
    out = {}
    for k in range(len(STRAT_NAMES)):
        if k == DEV_K:
            out[k] = dev_short(d, A)
            continue
        S = compute_strategy(dm, Am, k)
        out[k] = dict(k=k, conds=[(flip_label(lab), arr) for lab, arr in S["conds"]], stop=K - S["stop"],
                      target=K - S["target"], entry=S["entry"])
    return out


def short_last(d, S):
    t = len(d) - 1
    checks = [(lab, bool(arr[t])) for lab, arr in S["conds"]]
    c, stop, tgt = float(d["Close"].iloc[t]), float(S["stop"][t]), float(S["target"][t])
    ok = bool(np.isfinite(stop) and np.isfinite(tgt) and stop > c > tgt)
    return dict(signal=bool(S["entry"][t]) and ok, checks=checks, entry=c, stop=stop if ok else np.nan,
                target=tgt if ok else np.nan, rr=(c - tgt) / (stop - c) if ok else np.nan,
                missing=[lab for lab, v in checks if not v])


def simulate(d, S, cost_pct=0.0, max_hold=20):
    """Sequential trades: signal on a close -> buy next open; stop / target / EMA50 break / time exit."""
    o, h, l, c, e50 = (d[x].to_numpy(float) for x in ("Open", "High", "Low", "Close", "EMA50"))
    entry, stop, target = S["entry"], S["stop"], S["target"]
    n, i, trades = len(d), 0, []
    while i < n - 1:
        if not entry[i]:
            i += 1
            continue
        e, st_, tg = o[i + 1], stop[i], target[i]
        if not (np.isfinite(st_) and np.isfinite(tg) and st_ < e < tg):
            i += 1
            continue
        j, xp, why = i + 1, None, ""
        while j < n:
            if o[j] <= st_:
                xp, why = o[j], "Stop hit"
                break
            if l[j] <= st_:
                xp, why = st_, "Stop hit"
                break
            if h[j] >= tg:
                xp, why = tg, "Target hit — take profit"
                break
            if j > i + 1 and c[j] < e50[j]:
                xp, why = c[j], "Trend break (closed below EMA 50)"
                break
            if j - (i + 1) >= max_hold:
                xp, why = c[j], "Time exit"
                break
            j += 1
        is_open = xp is None
        if is_open:
            j, xp, why = n - 1, c[-1], "Still open"
        ret = (xp / e - 1) * 100 - cost_pct
        trades.append(dict(sig=i, entry_idx=i + 1, entry=e, stop=st_, target=tg, exit_idx=j, exit=xp, why=why,
                           open=is_open, ret=ret, r=ret / ((e - st_) / e * 100)))
        if is_open:
            break
        i = j
    return trades


def sr_levels_now(d, w=5, lookback=250):
    h, l, c, at = (d[x].to_numpy(float) for x in ("High", "Low", "Close", "ATR14"))
    n = len(d)
    lo_i = max(w, n - lookback)
    pool = ([h[i] for i in range(lo_i, n - w) if h[i] >= h[i - w:i + w + 1].max()]
            + [l[i] for i in range(lo_i, n - w) if l[i] <= l[i - w:i + w + 1].min()])
    tol = 0.6 * at[-1] if np.isfinite(at[-1]) else c[-1] * 0.01
    groups = cluster_levels(pool, tol)
    return {"sup": sorted([g for g in groups if g[0] < c[-1] * 0.999], key=lambda g: -g[0]),
            "res": sorted([g for g in groups if g[0] > c[-1] * 1.001], key=lambda g: g[0])}


def build_overlays(d, A, S, trades, zones, k, show_sr=False, show_hist=False, show_warn=False, plan=None, view_n=120,
                   short_plan=None, show_struct=False):
    """Clean by default: only today's BUY marker + the trade plan. Support/resistance, past trades and warnings are opt-in."""
    ov = {"zones": [], "hlines": [], "lines": [], "markers": [], "notes": [], "plan": plan}
    idx = d.index
    i0 = max(0, len(d) - view_n)
    at = float(d["ATR14"].iloc[-1]) if np.isfinite(d["ATR14"].iloc[-1]) else float(d["Close"].iloc[-1]) * 0.01
    if k in (21, 22, 23):
        _orh = A["or_hi"][-1] if len(A.get("or_hi", [])) else np.nan
        _orl = A["or_lo"][-1] if len(A.get("or_lo", [])) else np.nan
        if np.isfinite(_orh): ov["hlines"].append((float(_orh), "#22c55e", f"15m OR High ₹{_orh:,.2f}", "dash"))
        if np.isfinite(_orl): ov["hlines"].append((float(_orl), "#ef4444", f"15m OR Low ₹{_orl:,.2f}", "dash"))
    if show_sr:
        for lv, cnt in zones["sup"][:2]:
            ov["zones"].append((lv - 0.4 * at, lv + 0.4 * at, "#16a34a", f"Support ₹{lv:,.2f} · {cnt} touches"))
        for lv, cnt in zones["res"][:2]:
            ov["zones"].append((lv - 0.4 * at, lv + 0.4 * at, "#dc2626", f"Resistance ₹{lv:,.2f} · {cnt} touches"))
        if k == 3:
            fin = np.where(np.isfinite(A["rt_lvl"][-15:]))[0]
            if len(fin):
                t = len(d) - 15 + fin[-1]
                ov["hlines"].append((float(A["rt_lvl"][t]), "#a855f7", f"Breakout level ₹{A['rt_lvl'][t]:,.2f}", "dash"))
    if show_hist:
        for tr in trades:
            i, j = tr["sig"], tr["exit_idx"]
            if i < i0:
                continue
            ov["markers"].append(dict(x=idx[i], y=float(d["Low"].iloc[i]) - 0.7 * at, symbol="triangle-up", color="#16a34a",
                                      text="BUY", pos="bottom center", size=14, hover="BUY — " + reason_text(S, A, d, i)))
            if not tr["open"] and j >= i0:
                w = tr["why"]
                col, txt = (("#f59e0b", "SELL +profit") if w.startswith("Target") else
                            ("#dc2626", "STOP") if w.startswith("Stop") else
                            ("#f97316", "EXIT") if w.startswith("Trend") else ("#64748b", "TIME EXIT"))
                ov["markers"].append(dict(x=idx[j], y=float(d["High"].iloc[j]) + 0.7 * at, symbol="triangle-down", color=col,
                                          text=txt, pos="top center", size=14,
                                          hover=f"{w} — sold ≈ ₹{tr['exit']:,.2f} ({tr['ret']:+.1f}%)"))
    if S["entry"][-1]:
        ov["markers"].append(dict(x=idx[-1], y=float(d["Low"].iloc[-1]) - 0.7 * at, symbol="triangle-up", color="#16a34a",
                                  text="BUY", pos="bottom center", size=18,
                                  hover="BUY today — " + reason_text(S, A, d, len(d) - 1)))
    for i in np.where(A["shoot"] | A["bear_engulf"])[0]:
        if i < i0 or not (show_warn or i == len(d) - 1):
            continue
        nm = "Shooting star" if A["shoot"][i] else "Bearish engulfing"
        ov["markers"].append(dict(x=idx[i], y=float(d["High"].iloc[i]) + 0.7 * at, symbol="triangle-down", color="#f97316",
                                  text=nm, pos="top center", size=12,
                                  hover=f"{nm}: buyers failed at the high. If you hold: tighten the stop or book profit."))
    if k == 5:
        vw = d["VWAP"] if "VWAP" in d.columns else pd.Series(A["vwap20"], index=idx)
        ov["lines"].append(("VWAP", vw.iloc[i0:], "#a855f7"))
    if k in (7, 10):
        ov["lines"].append(("Supertrend", d["ST"].iloc[i0:], "#14b8a6"))
    t = len(d) - 1
    if k == 11 and np.isfinite(A["leg_H"][t]):
        H_, L_ = float(A["leg_H"][t]), float(A["leg_L"][t])
        R_ = H_ - L_
        ov["zones"].append((H_ - 0.79 * R_, H_ - 0.62 * R_, "#a855f7", "OTE zone 0.62–0.79"))
        for r_, nm in ((0.5, "0.50"), (0.618, "0.618 golden"), (0.786, "0.786")):
            ov["hlines"].append((H_ - r_ * R_, "#a855f7", f"Fib {nm} ₹{H_ - r_ * R_:,.2f}", "dot"))
        ov["hlines"].append((H_, "#64748b", f"Leg high ₹{H_:,.2f}", "dash"))
        ov["hlines"].append((L_, "#64748b", f"Leg low ₹{L_:,.2f}", "dash"))
    if k in (12, 16) and np.isfinite(A["hh40"][t]):
        hh, ll = float(A["hh40"][t]), float(A["ll40"][t])
        eq = (hh + ll) / 2
        ov["zones"].append((eq, hh, "#dc2626", "PREMIUM (sell zone)"))
        ov["zones"].append((ll, eq, "#16a34a", "DISCOUNT (buy zone)"))
        ov["hlines"].append((eq, "#64748b", f"Equilibrium 50% ₹{eq:,.2f}", "dash"))
    if k == 13 and np.isfinite(A["or_hi"][t]):
        ov["hlines"].append((float(A["or_hi"][t]), "#16a34a", f"Opening range high ₹{A['or_hi'][t]:,.2f}", "dash"))
        ov["hlines"].append((float(A["or_lo"][t]), "#dc2626", f"Opening range low ₹{A['or_lo'][t]:,.2f}", "dash"))
    if k == 14 and np.isfinite(A["dev_ref"][t]):
        ov["hlines"].append((float(A["dev_up"][t]), "#16a34a", f"9:20 close + {dev_pct:g}% ₹{A['dev_up'][t]:,.2f}", "dash"))
        ov["hlines"].append((float(A["dev_ref"][t]), "#64748b", f"9:20 close ₹{A['dev_ref'][t]:,.2f}", "dot"))
        ov["hlines"].append((float(A["dev_dn"][t]), "#dc2626", f"9:20 close − {dev_pct:g}% ₹{A['dev_dn'][t]:,.2f}", "dash"))
    if k == 15:
        act = np.where(A["sn_prog"] >= 1)[0]
        if len(act) and act[-1] >= len(d) - 40:
            j = act[-1]
            s_, b_ = int(A["sn_s"][j]), int(A["sn_b"][j])
            ov["hlines"].append((float(A["sn_lvl"][j]), "#f59e0b", f"Liquidity line ({int(A['sn_cnt'][j])} touches) ₹{A['sn_lvl'][j]:,.2f}", "dash"))
            ov["markers"].append(dict(x=idx[s_], y=float(d["Low"].iloc[s_]) - 0.7 * at, symbol="diamond", color="#f59e0b",
                                      text="Sweep", pos="bottom center", size=13, hover="Liquidity sweep: stops below the equal lows were taken"))
            if b_ >= 0:
                ov["markers"].append(dict(x=idx[b_], y=float(d["High"].iloc[b_]) + 0.7 * at, symbol="diamond", color="#2563eb",
                                          text="BOS", pos="top center", size=13, hover="Break of structure after the sweep"))
            if np.isfinite(A["sn_ftop"][j]):
                ov["zones"].append((float(A["sn_fbot"][j]), float(A["sn_ftop"][j]), "#2563eb", "FVG (fair value gap)"))
    if k == 17:
        nz = np.where(A["nr7"])[0]
        if len(nz) and nz[-1] >= len(d) - 10:
            j = nz[-1]
            ov["hlines"].append((float(d["High"].iloc[j]), "#16a34a", f"NR7 high ₹{d['High'].iloc[j]:,.2f}", "dash"))
            ov["hlines"].append((float(d["Low"].iloc[j]), "#dc2626", f"NR7 low ₹{d['Low'].iloc[j]:,.2f}", "dash"))
    if k == 18 and np.isfinite(A["poi_ztop"][t]):
        ov["zones"].append((float(A["poi_zbot"][t]), float(A["poi_ztop"][t]), "#2563eb", "POI — order block"))
    if show_struct or k == 19:
        for i in np.where(A["brk_kind"] != 0)[0]:
            if i < i0:
                continue
            kd = A["brk_kind"][i]
            nm = "BOS" if abs(kd) == 1 else "CHoCH"
            up_ = kd > 0
            ov["markers"].append(dict(x=idx[i], y=float(d["High" if not up_ else "Low"].iloc[i]) + (0.7 if not up_ else -0.7) * at,
                                      symbol="diamond", color="#2563eb" if abs(kd) == 1 else "#f97316",
                                      text=nm + (" ↑" if up_ else " ↓"), pos="top center" if not up_ else "bottom center", size=11,
                                      hover=("Break of structure (trend continues)" if abs(kd) == 1 else
                                             "Change of character (first break against the old trend)")))
    if short_plan:
        for nm, y, col in (("SELL stop", short_plan["stop"], "#dc2626"), ("SELL target", short_plan["target"], "#16a34a")):
            ov["hlines"].append((float(y), col, f"{nm} ₹{y:,.2f}", "dash"))
        ov["markers"].append(dict(x=idx[-1], y=float(d["High"].iloc[-1]) + 0.7 * at, symbol="triangle-down", color="#dc2626",
                                  text="SELL setup", pos="top center", size=18, hover="Bearish (short) setup today"))
    return ov


def buy_decision(signal: bool, chg: float, rsi: float, regime: str, exit_sig: str = "HOLD", econ=None,
                 hist_n: int = 0, hist_r: float = 0.0, ext: float = 0.0):
    """One clear answer: buy it, wait, or do not buy."""
    # Do not apply one universal EMA/RSI veto to every strategy. Each strategy's
    # own required trend/price-action rules decide whether its setup is valid.
    if not signal:
        return "⏳ WAIT", "no strategy setup yet", "wait"
    if mkt_filter and nifty_name == "DOWNTREND":
        return "⏳ WAIT", "Nifty 50 is in a downtrend — most stocks fall together with the market", "warning"
    if econ is not None and (econ["net"] < max(5.0, 2.0 * econ["charges"])
                             or econ["charges"] > 0.30 * max(econ["gross"], 1e-9)):
        return ("❌ DO NOT BUY", f"target profit after charges is too small (gross ₹{econ['gross']:,.2f}, "
                                 f"charges ₹{econ['charges']:,.2f}, net ₹{econ['net']:,.2f}). "
                                 "Need a larger realistic target / trade amount.", "error")
    # Strategy-specific core conditions are authoritative. Shared gates are:
    # valid SL/target plan, minimum 1:2 RR, optional Nifty downtrend filter,
    # trade limits, fresh data, liquidity and charges.
    if regime == "SIDEWAYS":
        return "⚠️ BUY (careful)", "sideways market — small size, take profit quickly near resistance", "warning"
    return "✅ BUY", "all the rules agree", "success"


def plan_boxes(price, zone_lo, zone_hi, stop, target):
    def box(bg, title, big, small):
        return (f'<div style="flex:1;min-width:150px;background:{bg};border-radius:12px;padding:12px 14px">'
                f'<div style="font-size:0.8rem;color:#fff !important">{title}</div>'
                f'<div style="font-size:1.4rem;font-weight:800;color:#fff !important">{big}</div>'
                f'<div style="font-size:0.85rem;color:#fff !important">{small}</div></div>')
    html = ('<div class="plan" style="display:flex;gap:10px;flex-wrap:wrap;margin:6px 0">'
            + box("#2563eb", "🔵 BUY", f"₹{price:,.2f}", f"buy zone ₹{zone_lo:,.2f}–₹{zone_hi:,.2f}")
            + box("#dc2626", "🔴 STOP-LOSS — sell if it falls here", f"₹{stop:,.2f}", f"{(stop / price - 1) * 100:+.1f}%")
            + box("#16a34a", "🟢 TARGET — sell to take profit", f"₹{target:,.2f}", f"{(target / price - 1) * 100:+.1f}%")
            + "</div>")
    st.markdown(html, unsafe_allow_html=True)


@st.cache_data(ttl=6 * 3600, max_entries=40, show_spinner=False)
def get_history(tk: str) -> pd.DataFrame:
    d = yf.download(tk, period="max", interval="1wk", auto_adjust=True, progress=False, threads=False)
    return flatten(d).dropna()


def daily_pnl(closed: list) -> pd.DataFrame:
    if not closed:
        return pd.DataFrame()
    d = pd.DataFrame(closed)
    d["Date"] = d["exit_time"].astype(str).str[:10]
    g = (d.groupby("Date").agg(Trades=("pnl", "size"), Wins=("pnl", lambda x: int((x > 0).sum())),
                               Losses=("pnl", lambda x: int((x <= 0).sum())), PnL=("pnl", "sum")).reset_index())
    g["Cumulative"] = g["PnL"].cumsum()
    return g


def daily_pnl_show(g: pd.DataFrame):
    show_table(g.iloc[::-1].rename(columns={"PnL": "Profit / loss ₹", "Cumulative": "Total so far ₹"}),
               {"Profit / loss ₹": "{:+,.2f}", "Total so far ₹": "{:+,.2f}"})


def daily_pnl_figure(g: pd.DataFrame) -> go.Figure:
    fig = go.Figure(go.Bar(x=g["Date"], y=g["PnL"], marker_color=["#16a34a" if v >= 0 else "#dc2626" for v in g["PnL"]],
                           text=[f"₹{v:+,.0f}" for v in g["PnL"]], textposition="outside"))
    fig.update_layout(height=260, template=T["plotly"], paper_bgcolor=T["bg"], plot_bgcolor=T["card"],
                      font=dict(color=T["fg"]), margin=dict(l=10, r=10, t=20, b=10), yaxis_title="₹")
    return fig


def paper_summary():
    pst = st.session_state.paper
    today = now_ist().date().isoformat()
    sold_today = sum(c["pnl"] for c in pst["closed"] if str(c["exit_time"])[:10] == today)
    total = sum(c["pnl"] for c in pst["closed"])
    open_pnl = sum(((live_price(p["ticker"]) or p["entry"]) - p["entry"]) * p["qty"] for p in pst["positions"])
    return sold_today, open_pnl, total


def bar_point(df, day, part):
    sub = df[pd.Series(df.index.date, index=df.index) == day]
    if sub.empty:
        sub = df.iloc[[-1]]
    if part == "Low":
        return sub["Low"].idxmin(), float(sub["Low"].min())
    if part == "High":
        return sub["High"].idxmax(), float(sub["High"].max())
    return sub.index[-1], float(sub["Close"].iloc[-1])


LINES_FILE = Path(__file__).with_name("my_lines.json")


def load_lines() -> dict:
    try:
        return json.loads(LINES_FILE.read_text())
    except Exception:
        return {}


def save_lines():
    try:
        LINES_FILE.write_text(json.dumps(st.session_state.lines, indent=1))
    except Exception:
        pass


if "lines" not in st.session_state:
    st.session_state.lines = load_lines()


# ----------------------------------------------------------------------------
# Background auto-scanner: runs on its own thread, so UI refresh never interrupts it
# ----------------------------------------------------------------------------
@st.cache_resource
def scanner_state() -> dict:
    return {"cfg": None, "key": None, "results": {}, "event": threading.Event(),
            "started": False, "progress": (0, 0), "error": None}


def _scan_worker(stt: dict):
    while True:
        cfg = stt["cfg"]
        wait = 5
        if cfg and cfg["enabled"]:
            modes = [True, False] if cfg.get("both") else [cfg["intraday"]]
            tks, aborted = cfg["tickers"], False
            try:
                for intr in modes:
                    per, itv = ("5d", "5m") if intr else ("1y", "1d")
                    parts = []
                    for i in range(0, len(tks), 40):
                        if stt["cfg"] is not cfg:
                            aborted = True
                            break
                        parts.append(scan_impl(tuple(tks[i:i + 40]), per, itv, intr))
                        stt["progress"] = (min(i + 40, len(tks)), len(tks))
                    if aborted:
                        break
                    good = [x for x in parts if not x.empty]
                    stt["results"][intr] = {"df": pd.concat(good, ignore_index=True) if good else pd.DataFrame(),
                                            "time": now_ist(), "n": len(tks)}
                if not aborted:
                    stt["error"] = None
            except Exception as ex:
                stt["error"] = str(ex)
            wait = 0 if aborted else (cfg["every"] * 60 if market_open() else 1800)
        if wait > 0:
            stt["event"].wait(timeout=wait)
        stt["event"].clear()


st_scan = scanner_state()
if not st_scan["started"]:
    st_scan["started"] = True
    threading.Thread(target=_scan_worker, args=(st_scan,), daemon=True).start()
scan_tickers = (uni_board.assign(_m=uni_board["Board"] != "Main Board")
                .sort_values(["_m", "Symbol"])["Ticker"].head(scan_size).tolist())
_key = (tuple(scan_tickers), None if is_both else is_intraday, is_both, scan_every, auto_scan)
if st_scan["key"] != _key:
    st_scan["key"] = _key
    st_scan["cfg"] = {"tickers": scan_tickers, "intraday": is_intraday, "both": is_both,
                      "every": scan_every, "enabled": auto_scan}
    st_scan["event"].set()
scan_res = st_scan["results"].get(is_intraday)
meta = universe.set_index("Ticker")[["Symbol", "Name", "Board", "Series"]]


def entry_block(qty: int, trade_mode: str | None = None):
    pst = st.session_state.paper
    check_intraday = (trade_mode == "Intraday") if trade_mode else is_intraday
    _, _, _, exp = paper_window()
    if exp:
        return "30-day paper window ended"
    if qty < 1:
        return "Quantity is 0"
    if len(pst["positions"]) >= max_pos:
        return f"Max open positions ({max_pos}) reached"
    if trades_today() >= max_trades_day:
        return f"Trades-per-day limit ({max_trades_day}) reached — fewer, better trades"
    if today_pnl() <= -pst["capital"] * loss_limit / 100:
        return "Daily loss limit reached"
    if check_intraday and not (market_open() and now_ist().time() < time(15, 0)):
        return "Intraday entries only 9:15–15:00 IST"
    return None


def auto_window(intraday: bool | None = None) -> bool:
    """Swing entries wait until the daily candle is almost final; intraday entries are mid-session only."""
    n = now_ist()
    use_intraday = is_intraday if intraday is None else intraday
    if use_intraday:
        return market_open() and time(9, 30) <= n.time() < time(14, 45)
    return n.weekday() < 5 and n.time() >= time(15, 15)


def split_candidates(df: pd.DataFrame, top: int, watch_n: int = 8, fee_override: float | None = None):
    pst = st.session_state.paper
    qty_fee_pct = fee_pct if fee_override is None else fee_override
    d = df.join(meta, on="Ticker")
    d = d[d["Price"].between(price_lo, price_hi)]
    if safe_only:
        d = d[(d["Board"] == "Main Board") & d["Series"].astype(str).isin(["EQ", "nan"]) & (d["Turnover"] >= 5e6)]
    buy = d[(d["N"] > 0) & (d["Exit"] != "EXIT")]
    if not buy.empty:
        q = np.minimum(trade_cap // buy["Price"], pst["cash"] // (buy["Price"] * (1 + qty_fee_pct / 100))).astype(int)
        buy = buy.assign(Qty=q)
        buy = buy[buy["Qty"] >= 1].sort_values("Score", ascending=False).head(top)
    w = d[(d["N"] == 0) & (d["Near"] != "") & (d["Price"] <= trade_cap)]
    return buy, w.sort_values("Score", ascending=False).head(watch_n)


def auto_paper_buy_secondary_mode():
    """Automatic paper entries for the selected scanner or BOTH scanners, using each strategy's complete rule set."""
    if not (auto_mode and auto_scan):
        return
    modes = [True, False] if is_both else [is_intraday]
    today_s = now_ist().date().isoformat()
    opened_by_mode = {"Intraday": [], "Swing": []}
    pst_s = st.session_state.paper

    for intraday_mode in modes:
        result = st_scan["results"].get(intraday_mode)
        if result is None or result["df"].empty:
            continue
        freshness_limit = 12 * 60 if intraday_mode else 90 * 60
        if (now_ist() - result["time"]).total_seconds() > freshness_limit or not auto_window(intraday_mode):
            continue

        mode_name = "Intraday" if intraday_mode else "Swing"
        product_name = "intraday" if intraday_mode else "delivery"
        mode_fee = round((calc_charges("BUY", trade_cap, product_name) +
                          calc_charges("SELL", trade_cap, product_name)) / (2 * trade_cap) * 100, 4)
        candidates, _ = split_candidates(result["df"], pick_n, fee_override=mode_fee)
        if candidates.empty:
            continue

        decisions = candidates.apply(
            lambda r: buy_decision(True, r["Chg %"], r["RSI"], r["Market"], r["Exit"],
                                   trade_economics(int(r["Qty"]), r["Price"], r["Target"], product_name),
                                   int(r["HistN"]), float(r["HistR"]), float(r.get("Ext", 0.0))), axis=1)
        candidates = candidates.assign(Decision=[x[0] for x in decisions])

        for candidate in candidates.sort_values("Score", ascending=False).itertuples():
            if getattr(candidate, "Strategy", "") in TRAIL_NAMES:
                continue  # requires the dedicated trail lifecycle; never auto-enter from another timeframe
            if sum(1 for x in pst_s["positions"] if x.get("auto")) >= auto_max_open:
                break
            if not candidate.Decision.startswith("✅"):
                continue
            if (any(x["ticker"] == candidate.Ticker for x in pst_s["positions"]) or
                    any(x["ticker"] == candidate.Ticker and x["time"][:10] == today_s for x in pst_s["closed"])):
                continue
            entry_px = float(candidate.Price)
            live_px = live_price(candidate.Ticker)
            if live_px is None or not np.isfinite(live_px) or live_px <= 0:
                continue
            max_chase_pct = 0.25 if intraday_mode else 0.75
            if abs(live_px / entry_px - 1.0) * 100 > max_chase_pct:
                continue  # signal candle has moved; wait for a fresh setup
            # Keep the original structural SL/target; only enter if the current
            # quote still leaves the full risk/reward plan valid.
            entry_px = float(live_px)
            qty_s = int(min(trade_cap // entry_px,
                            pst_s["cash"] // (entry_px * (1 + mode_fee / 100))))
            if qty_s < 1:
                continue
            if not valid_long_plan(entry_px, float(candidate.Stop), float(candidate.Target), intraday_mode):
                continue
            target_econ = trade_economics(qty_s, entry_px, float(candidate.Target), product_name)
            if target_econ["net"] < max(5.0, 2.0 * target_econ["charges"]):
                continue
            blocked = entry_block(qty_s, mode_name)
            if blocked:
                break
            open_position(candidate.Ticker, candidate.Symbol, entry_px, qty_s,
                          float(candidate.Stop), float(candidate.Target), strategy=candidate.Strategy,
                          why=candidate.Why, auto=True, trade_mode=mode_name,
                          rule_checks=candidate.RuleChecks, strategy_matches=int(candidate.N),
                          strategy_rule_sets=candidate.RuleSets)
            opened_by_mode[mode_name].append(candidate.Symbol)

    for mode_name, opened in opened_by_mode.items():
        if opened:
            st.caption(f"🤖 Automatic paper BUY ({mode_name}): " + ", ".join(opened))


@st.cache_data(ttl=900, max_entries=80, show_spinner=False)
def pick_figure(tk: str, k: int, intraday: bool, theme: str, bucket_: int):
    raw = get_ohlc(tk, "5d" if intraday else "1y", "5m" if intraday else "1d", bucket_)
    df = add_indicators(raw, intraday)
    A = prep_strategy_data(df)
    S = compute_strategy(df, A, k)
    L = strategy_last(df, A, S)
    n = 200 if intraday else 120
    plan = (dict(entry=float(df["Close"].iloc[-1]), stop=L["stop"], target=L["target"])
            if L["signal"] and np.isfinite(L["stop"]) else None)
    ov = build_overlays(df, A, S, [], sr_levels_now(df), k, plan=plan, view_n=n)
    return build_chart(df.iloc[-n:], ["EMA 20", "EMA 50"], None, ov, None, height=360), L


for m_ in real_banners:
    note("error", m_)


@st.cache_data(ttl=900, show_spinner=False)
def nifty_state(b_: int):
    d = add_indicators(flatten(yf.download("^NSEI", period="1y", interval="1d", auto_adjust=True, progress=False,
                                           threads=False)).dropna(), False)
    return market_regime(d)["name"]


try:
    nifty_name = nifty_state(int(_time.time() // 900))
except Exception:
    nifty_name = "UNKNOWN"
_nk = {"UPTREND": "success", "SIDEWAYS": "warning", "DOWNTREND": "error"}.get(nifty_name, "info")
note(_nk, f"📊 **Nifty 50 (whole market) is in {nifty_name}.** "
          + ("Good: new buys are allowed." if nifty_name == "UPTREND" else
             "Careful: buy only strong setups, smaller size." if nifty_name == "SIDEWAYS" else
             "Most stocks fall when the market falls — new buys wait (switch off in ⚙️ More settings)."
             if nifty_name == "DOWNTREND" else "Could not read the Nifty trend."))

_cd = calc_charges("BUY", trade_cap, "delivery") + calc_charges("SELL", trade_cap, "delivery")
_ci = calc_charges("BUY", trade_cap, "intraday") + calc_charges("SELL", trade_cap, "intraday")
note("warning" if _cd / trade_cap > 0.01 else "info",
     f"💸 **Costs on a ₹{trade_cap:,} trade (INDmoney / INDstocks rates — editable in ⚙️ More settings):** "
     f"delivery (swing) ≈ ₹{_cd:,.2f} = {_cd / trade_cap * 100:.1f}% · intraday ≈ ₹{_ci:,.2f} = {_ci / trade_cap * 100:.1f}% "
     f"for buy + sell. The price must rise about that much before you earn anything. The DP fee "
     f"(₹{dp_fee:g} + 18% GST on every delivery sell) is fixed, so a bigger amount per trade hurts less. "
     f"Profit on shares held under 12 months is taxed at about {stcg_pct:g}% (short-term); intraday profit is taxed at your "
     f"slab rate. Profits shown in this app are after charges; “after tax” is an estimate, not tax advice.\n\n"
     f"செலவுகள்: வாங்க + விற்க ≈ ₹{_cd:,.2f}; இதை விட அதிகம் விலை உயர்ந்தால் தான் லாபம்.")

with st.expander("❓ Why 3:15 PM? How do I buy after 3:15 PM?"):
    st.markdown("""
**Why the app waits until 3:15 PM (swing):** a swing signal is based on the day's candle (for example “bullish candle closed”).
Until the market closes at **3:30 PM** that candle can still change, so a signal seen at 11 AM may disappear by evening.
At 3:15 PM the candle is almost final.

**How to buy in your INDmoney app:**
1. Between **3:15 and 3:30 PM**, place a **LIMIT** order near the buy zone (delivery / CNC for swing).
2. After 3:30 PM the market is closed. If your app offers an **AMO (after-market order)**, it is sent at the next open — the
   price can gap, so if the next day's open is far above the buy zone, **cancel it** and skip the trade.
3. Right after the buy is filled, place the **stop-loss** (and a target) in the app. Real stop-loss orders are your safety;
   this app can only warn you.

**In paper mode** the app buys at the price it sees from 3:15 PM onward and sells by itself at the stop-loss, the target or when
the trade is no longer healthy (see “hold or exit” below).

**Hold or exit:** a normal dip above the stop-loss is **held** while the uptrend is intact (price above EMA 50 and EMA 20 above
EMA 50). It is **sold early** if price closes below EMA 50, EMA 20 falls below EMA 50, or the price is still below your buy
price with weak RSI after 4 days — “recovery not confirmed”.

3:15 PM-க்கு பிறகு: 3:15–3:30 PM-க்குள் LIMIT ஆர்டர்; 3:30-க்கு பிறகு AMO இருந்தால் மறுநாள் திறப்பில் — விலை அதிகமாக இருந்தால் ரத்து செய்யவும்.
""")

with st.expander("ℹ️ What do Supertrend, CCI, RSI, EMA, MACD, VWAP mean?"):
    st.markdown("""
- **EMA 20 / EMA 50 / EMA 200** — smooth average prices (short / medium / long). EMA 20 above EMA 50 = uptrend.
- **Supertrend** — a line that sits *below* the price in an uptrend and *above* it in a downtrend. When the price closes above it
  and the line flips below, the trend has turned up (**use: trend direction + a ready-made stop-loss**).
- **RSI (0–100)** — speed of the move. Under 30–40 = beaten down, over 70 = stretched. Buy a *dip that turns up*, not an over-70 rush.
- **CCI** — how far the price is from its average. Below −100 = oversold; crossing back above −100 or above 0 = momentum returning
  (**use: momentum**, a good partner for RSI).
- **MACD** — two averages; when the fast one crosses above the slow one, momentum is turning up.
- **VWAP** — the average price weighted by volume; closing back above it means buyers are in control.
- **Bollinger bands** — a channel around the average; a dip to the lower band that closes back inside = bounce.
- **Support / resistance** — price levels where the stock repeatedly stopped falling / rising.
""")

rt_, un_, tot_ = paper_summary()
y1_, y2_, y3_, y4_ = st.columns(4)
y1_.metric("Today's profit / loss (sold)", f"₹{rt_:+,.2f}")
y2_.metric("Open trades right now", f"₹{un_:+,.2f}")
y3_.metric("Total profit / loss", f"₹{tot_ + un_:+,.2f}")
y4_.metric("Wallet cash", f"₹{st.session_state.paper['cash']:,.0f}")

st.subheader(f"🎯 Buy stage — best first (top {pick_n}, {'Intraday' if is_intraday else 'Swing'}{' · both scanners active' if is_both else ''}, auto-updated)")
if auto_mode:
    note("info", ("♾ **No limits:** it buys every ✅ setup, best first, until the wallet cash runs out. " if no_limits else
                  f"Multiple matching trades allowed; max {auto_max_open} automatic open trades and {max_trades_day} new trades/day. ") +
                 f"🤖 **AUTOMATIC mode — paper money only.** It spends about ₹{trade_cap:,} per trade (whole shares only, the "
                 f"rest of the wallet stays untouched), sets the stop-loss and target itself, and sells at target / stop / "
                 f"trend break / time limit. It never places real broker orders and only works while this app is open."
                 f"\n\nதானியங்கி முறை: பேப்பர் பணத்தில் மட்டும்; ஒரு டிரேடுக்கு சுமார் ₹{trade_cap:,}.")
    st.caption("Swing: buys after 3:15 PM IST (daily candle nearly complete). Intraday: buys 9:30–14:45 IST, sells by 3:15 PM. "
               "When Both is selected, both scanners can automatically paper-buy qualifying setups in their valid time windows. "
               "The app can open several qualified trades in one scan, within your risk limits.")
else:
    st.caption("Manual mode: look at the Decision column, then press **Paper BUY** on the stock you like.")
st.caption(f"Auto BUY: each selected strategy must pass ALL its own rules + shared SL/R:R, cost, market and risk checks. Cross-strategy agreement is NOT required. Open positions: {len(st.session_state.paper['positions'])}.")
if not auto_scan:
    note("info", "Auto-scan is OFF (⚙️ More settings → Auto picks).")
elif scan_res is None:
    done, tot = st_scan["progress"]
    note("info", f"Scanning {len(scan_tickers)} stocks with all {len(STRAT_NAMES)} strategies in the background… first list in 1–3 minutes "
                 f"({done}/{tot}). No button needed.")
else:
    age = int((now_ist() - scan_res["time"]).total_seconds() // 60)
    st.caption(f"Scanned {scan_res['n']} stocks at {scan_res['time']:%H:%M:%S} IST ({age} min ago) · "
               f"updates every {scan_every} min while market is open"
               + ("" if market_open() else " · market closed → based on last close"))
    if st_scan["error"]:
        st.caption(f"⚠️ last scan error: {st_scan['error']}")
    if scan_res["df"].empty:
        buy, watch = pd.DataFrame(), pd.DataFrame()
    else:
        buy, watch = split_candidates(scan_res["df"], pick_n)
    if not buy.empty:
        dd_ = buy.apply(lambda r: buy_decision(True, r["Chg %"], r["RSI"], r["Market"], r["Exit"],
                                            trade_economics(int(r["Qty"]), r["Price"], r["Target"], prod_now),
                                            int(r["HistN"]), float(r["HistR"]), float(r.get("Ext", 0.0))), axis=1)
        buy = buy.assign(Decision=[x[0] for x in dd_], DWhy=[x[1] for x in dd_])
        buy = (buy.assign(_w=buy["Decision"].str.startswith("⏳")).sort_values(["_w", "Score"], ascending=[True, False])
               .drop(columns="_w"))
    if buy.empty:
        note("wait", f"⚪ No safe BUY-stage stock right now (stocks above ₹{trade_cap:,} per share are skipped). "
                     "NO TRADE is a valid decision.\n\nஇப்போது வாங்கும் பங்கு இல்லை. காத்திருக்கவும்.")
    else:
        # ---- automatic: best first ----
        bought_now, auto_msg = set(), ""
        if auto_mode:
            # Actual auto execution is handled once by auto_paper_buy_secondary_mode()
            # so BOTH mode cannot double-buy or mislabel the selected scanner's mode.
            auto_msg = "Auto engine checks both scanners independently; only strong BUY + fresh quote + valid net target + risk gates can enter."
        for r in buy[buy["Decision"].str.startswith("✅")].head(3).itertuples():
            if market_open():
                alert(f"pick_{r.Ticker}_{now_ist().date()}_{int(is_intraday)}",
                      f"New buy setup: {r.Symbol} ({r.Strategy}) — stop ₹{r.Stop:,.2f}, target ₹{r.Target:,.2f}.",
                      f"புதிய வாங்கும் வாய்ப்பு: {r.Symbol} ({r.Strategy}) — ஸ்டாப் ₹{r.Stop:,.2f}, இலக்கு ₹{r.Target:,.2f}.")
        n_buy = int(buy["Decision"].str.startswith("✅").sum())
        note("success" if n_buy else "wait",
             f"🟢 **{n_buy} stock(s) you can BUY now** · {len(buy) - n_buy} at the right setup but WAIT. Best first (⭐).\n\n"
             f"{n_buy} பங்குகளை இப்போது வாங்கலாம்.")
        if auto_mode and auto_msg:
            st.caption(f"🤖 Automatic: {auto_msg}")
        held_t = {x["ticker"] for x in st.session_state.paper["positions"]}
        ranked = list(enumerate(buy.itertuples(), 1))
        best_i = next((i for i, r in ranked if not r.Decision.startswith("⏳")), None)

        def _status(i, r):
            if r.Ticker in bought_now:
                return "🤖 BOUGHT now"
            if r.Ticker in held_t:
                return "✅ Holding"
            if r.Decision.startswith("⏳"):
                return f"Wait: {r.DWhy}"
            if auto_mode:
                q_status = int(min(trade_cap // r.Price, st.session_state.paper["cash"] // (r.Price * (1 + fee_pct / 100))))
                blocked_now = entry_block(q_status, "Intraday" if is_intraday else "Swing")
                if blocked_now:
                    return "⛔ " + blocked_now
                if not r.Decision.startswith("✅"):
                    return "⚠️ Not auto-buy: needs strong BUY"
                if i == best_i:
                    return "⭐ BEST — checking live quote + SL/target"
                return "Queued — risk/cash/position limits"
            return "Setup ready"

        rows_ = []
        for i, r in ranked:
            rows_.append({"#": i, "Stock": r.Symbol, "Decision": r.Decision, "🔵 Buy ₹": f"₹{r.Price:,.2f}",
                          "🔴 Stop-loss ₹": f"₹{r.Stop:,.2f} ({(r.Stop / r.Price - 1) * 100:.1f}%)",
                          "🟢 Target ₹": f"₹{r.Target:,.2f} ({(r.Target / r.Price - 1) * 100:+.1f}%)",
                          "Qty": r.Qty, "Invest ₹": r.Qty * r.Price, "Strategy": r.Strategy,
                          "Strategy rules": f"{int(r.CoreRulesPassed)}/{int(r.CoreRulesTotal)} passed",
                          "Status": _status(i, r)})
        show_table(pd.DataFrame(rows_), {"Invest ₹": "₹{:,.0f}"})

        # ---- chart + details ----
        st.markdown("**📈 Chart and details**")
        all_c = st.checkbox(f"Show chart + details for all {len(buy)} stocks", value=False, key="pick_all_charts")
        opts = [f"#{i} {r.Symbol} — {r.Decision}" for i, r in ranked]
        sel = st.selectbox("Choose a stock", opts)
        show_cards = ranked if all_c else [ranked[opts.index(sel)]]
        for i, r in show_cards:
            try:
                fig, Lp = pick_figure(r.Ticker, int(r.K), is_intraday, theme_name, bucket)
            except Exception:
                fig, Lp = None, None
            stop_, tgt_ = (Lp["stop"], Lp["target"]) if Lp and Lp["signal"] else (r.Stop, r.Target)
            econ_t = trade_economics(int(r.Qty), r.Price, tgt_, prod_now)
            loss_ = -trade_economics(int(r.Qty), r.Price, stop_, prod_now)["net"]
            gain_ = econ_t["net"]
            blk = entry_block(int(r.Qty)) or ("Already holding this stock in paper" if r.Ticker in held_t else None)
            cls = "g" if r.Decision.startswith("✅") else ("o" if r.Decision.startswith(("⚠️", "⏳")) else "r")
            with st.container(border=True):
                st.markdown(f'<span class="pill {cls}">#{i} {r.Decision}</span> **{r.Symbol}** · '
                            f'{_html.escape(str(r.Name)[:30])} — **₹{r.Price:,.2f}** · {r.Market}', unsafe_allow_html=True)
                st.markdown(f"**Why:** {r.Why}" + (f"\n\n**But:** {r.DWhy}" if r.Decision.startswith("⏳") else ""))
                plan_boxes(r.Price, r.Price * 0.997, r.Price * 1.002, stop_, tgt_)
                st.caption(f"Qty {r.Qty} ≈ ₹{r.Qty * r.Price:,.0f} · Max loss ₹{loss_:,.2f} · Net profit at target "
                           f"₹{gain_:,.2f} (≈ ₹{econ_t['after_tax']:,.2f} after tax · charges ₹{econ_t['charges']:,.2f}) · "
                           f"Selected strategy rules: {int(r.CoreRulesPassed)}/{int(r.CoreRulesTotal)} passed · "
                           f"Other strategies also matching: {r.Strategies} · past on this stock: "
                           + (f"{int(r.HistN)} past trades · {getattr(r, 'HistWin', 0):.0f}% historical win rate · {r.HistR:+.1f}R avg" if r.HistN > 0 and pd.notna(getattr(r, 'HistWin', np.nan)) else (f"{int(r.HistN)} past trades · {r.HistR:+.1f}R avg" if r.HistN > 0 else "no past trade")))
                with st.expander("📋 All matching strategies — exact BUY rules"):
                    saved_rule_sets = r.RuleSets or []
                    if saved_rule_sets:
                        for rule_set in saved_rule_sets:
                            st.markdown(f"**{rule_set.get('strategy', 'Strategy')}**")
                            for check in rule_set.get("checks", []):
                                st.write(("✅ " if check.get("passed") else "❌ ") + str(check.get("rule", "")))
                    else:
                        for lab, okk in r.RuleChecks:
                            st.write(("✅ " if okk else "❌ ") + lab)
                    st.caption("BUY requires all core rules of at least one strategy + shared valid stop-loss, target and minimum 1:2 reward:risk checks.")
                if fig is not None:
                    st.plotly_chart(fig, use_container_width=True, key=f"pickchart_{r.Ticker}")
                c1_, c2_ = st.columns(2)
                c1_.button("📈 Open in Stock tab", key=f"view_{r.Ticker}",
                           on_click=lambda t=r.Symbol: st.session_state.update(query=t))
                if c2_.button(f"Paper BUY × {r.Qty}", key=f"pbuy_{r.Ticker}", disabled=bool(blk)):
                    open_position(r.Ticker, r.Symbol, float(r.Price), int(r.Qty), float(stop_), float(tgt_),
                                  strategy=r.Strategy, why=r.Why, rule_checks=r.RuleChecks,
                                  strategy_matches=int(r.N), strategy_rule_sets=r.RuleSets)
                    st.rerun()
                if blk:
                    st.caption(f"⛔ Paper BUY unavailable: {blk}")
    auto_paper_buy_secondary_mode()
    if not watch.empty:
        st.markdown("**👀 Almost there — one condition missing** (❌ not yet)")
        show_table(watch[["Symbol", "Price", "Market", "Near", "Missing"]].rename(
            columns={"Near": "Strategy close to a signal", "Missing": "Still waiting for"}), {"Price": "₹{:,.2f}"})
    auto_rows = [x for x in st.session_state.paper["positions"] + st.session_state.paper["closed"] if x.get("auto")]
    if auto_rows:
        with st.expander(f"🤖 Automatic trades ({len(auto_rows)})"):
            show_table(pd.DataFrame([{"Stock": x["symbol"], "Strategy": x.get("strategy", ""), "Buy ₹": x["entry"],
                                      "Stop ₹": x["stop"], "Target ₹": ("Supertrend trail" if x.get("trail_supertrend_10_2") else x.get("target")), "P&L ₹": x.get("pnl", np.nan),
                                      "Status": x.get("reason", "Open")} for x in auto_rows[-20:]]),
                       {"Buy ₹": "₹{:,.2f}", "Stop ₹": "₹{:,.2f}", "Target ₹": "₹{:,.2f}", "P&L ₹": "{:+,.2f}"})
    st.caption("Rule-based signals, not guaranteed. Each strategy is checked against its own complete core rule set; one fully valid strategy is enough. "
               "All matched strategies and their individual rule checks are saved with the trade. Shared SL / target / minimum 1:2 RR safety gates still apply. Always keep the stop-loss.")


# ----------------------------------------------------------------------------
# Tabs
# ----------------------------------------------------------------------------
tab_a, tab_s, tab_m, tab_p, tab_c, tab_l = st.tabs(
    ["📈 Stock", "🔍 Find stocks", "📌 My real trades", "🧾 Paper trades", "🧪 Compare strategies", "🔔 Alerts"])
sym = ticker.replace(".NS", "")

TFS = ["1 min", "3 min", "5 min", "15 min", "1 hour", "4 hour", "1 day"]
TF_SRC = {"1 min": ("5d", "1m", None), "3 min": ("5d", "1m", "3min"), "5 min": ("10d", "5m", None),
          "15 min": ("30d", "15m", None), "1 hour": ("3mo", "60m", None), "4 hour": ("1y", "60m", "4h"),
          "1 day": ("1y", "1d", None)}


@st.cache_data(ttl=300, max_entries=120, show_spinner=False)
def get_tf(tk: str, tf: str, bucket_: int) -> pd.DataFrame:
    per, itv, rule = TF_SRC[tf]
    dd = get_ohlc(tk, per, itv, bucket_)
    if dd is None or dd.empty:
        return pd.DataFrame()
    if rule:
        dd = dd.resample(rule, origin="start_day", offset="9h15min").agg(
            {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}).dropna(subset=["Close"])
    return dd


# ---- Analysis ---------------------------------------------------------------
with tab_a:
    tf = st.selectbox("🕒 Chart timeframe", TFS, index=(2 if is_intraday else 6), key=f"tf_sel_{'i' if is_intraday else 's'}")
    tf_intra = tf != "1 day"
    mh_ = 20 if not tf_intra else 60
    try:
        raw = get_tf(ticker, tf, bucket)
    except Exception as ex:
        raw = pd.DataFrame()
        note("warning", f"Market data fetch failed: {ex}")
    if raw.empty or len(raw) < 60:
        note("warning", "Not enough candles for this symbol (need at least 60). Try another stock; thinly traded SME stocks often fail.")
    else:
        df = add_indicators(raw, tf_intra)
        ev = evaluate(df)
        price = ev["price"]
        A = prep_strategy_data(df)
        reg = market_regime(df)
        S_all = [compute_strategy(df, A, k) for k in range(len(STRAT_NAMES))]
        L_all = [strategy_last(df, A, S_) for S_ in S_all]
        try:
            S_sh = compute_short(df, tf_intra, A)
            Ls_all = [short_last(df, S_sh[k_]) for k_ in range(len(STRAT_NAMES))]
        except Exception:
            Ls_all = [dict(signal=False, missing=[], checks=[], stop=np.nan, target=np.nan, rr=np.nan) for _ in STRAT_NAMES]
        row = universe[universe["Ticker"] == ticker].iloc[0]
        pst = st.session_state.paper
        chg = (price / float(df["Close"].iloc[-2]) - 1) * 100
        zones = sr_levels_now(df)

        st.subheader(labels[ticker])
        t1_, t2_, t3_ = st.columns(3)
        t1_.metric("Latest close", f"₹{price:,.2f}", f"{chg:+.2f}% " + ("vs previous candle" if tf_intra else "today"))
        t2_.metric("Market", reg["name"])
        t3_.metric("Strategies saying", f"{sum(x['signal'] for x in L_all)} BUY · {sum(x['signal'] for x in Ls_all)} SELL")
        if not price_lo <= price <= price_hi:
            note("info", f"Price ₹{price:,.2f} is outside your price filter ({pf_text}).")
        if row["Board"] == "SME":
            note("warning", "SME stock: usually needs a large minimum lot (often ₹1 lakh+ per order) and trades thinly — "
                            "not practical for small trades.\n\nSME பங்குகளுக்கு பெரிய லாட் தேவை.")

        strat = st.selectbox("Strategy", STRAT_NAMES, key="strat_sel")
        k_sel = STRAT_NAMES.index(strat)
        S, L = S_all[k_sel], L_all[k_sel]
        Ls = Ls_all[k_sel]
        if k_sel in TRAIL_KS and Ls.get("signal"):
            note("warning", f"SELL setup confirmed: entry around ₹{price:,.2f} · initial Supertrend(10,2) stop ₹{Ls['stop']:,.2f} · indicative 2R reference ₹{Ls['target']:,.2f}. Exit when a completed {3 if k_sel == 21 else TF_MIN.get(tf, 3)}-minute candle closes back above Supertrend(10,2). This version displays the SELL signal; paper short-selling is not enabled in the account engine.")
        trending_now = reg["name"] in ("UPTREND", "DOWNTREND")
        if k_sel == 23:
            st.caption("15-Minute ORB + Supertrend(10,2) (1 / 3 / 5 min): range = first 15 minutes (09:15–09:30) · entry = candle close ₹1 above the 15-minute high while above Supertrend(10,2) · stop = Supertrend line · exit when a candle closes below it. Pick the 1, 3 or 5 min chart.")
            if tf not in TF_MIN:
                note("info", "Switch **Chart timeframe** to 1 / 3 / 5 minute for this strategy.")
        if k_sel == 22:
            st.caption(f"ORB + 3 Rules (3-minute chart): 15-minute range high break · no chasing beyond {ORB3_MAX_EXT_ATR:g} ATR · stop at breakout/retest low · minimum 1:2 or SKIP. The normal ORB strategies are unchanged.")
        if tf == "3 min":
            st.caption("15-Minute ORB + Supertrend(10,2): opening range is calculated from 09:15–09:30; signals only after 09:30. This strategy has a trailing Supertrend exit, not a fixed target.")
        st.caption(("📈 Market is TRENDING → best fit: ORB, opening deviation, Supertrend, EMA, trend + momentum."
                    if trending_now else
                    "↔️ Market is RANGING → best fit: SMC & price action — liquidity sweep + FVG, premium/discount, "
                    "support/resistance, engulfing/harami, NR7, order blocks.")
                   + " ORB and the opening deviation need the 1 / 3 / 5 minute chart (ORB also 15 minute).")
        if k_sel in (13, 14) and not (tf in ("1 min", "3 min", "5 min") or (k_sel == 13 and tf == "15 min")):
            note("info", "This strategy works on the opening candles, so switch **Chart timeframe** to 1 / 3 / 5 minute"
                         + (" (15 minute also works for ORB)." if k_sel == 13 else "."))
        stop, target = L["stop"], L["target"]
        have = bool(np.isfinite(stop))

        # ---- 1) ONE clear answer ----
        prod_ = "intraday" if (is_intraday or k_sel in TRAIL_KS) else "delivery"
        qty = max(0, int(min(trade_cap // price, pst["cash"] // (price * (1 + fee_pct / 100)))))
        econ_t = trade_economics(qty, price, target, prod_) if (have and qty) else None
        econ_s = trade_economics(qty, price, stop, prod_) if (have and qty) else None
        tr_hist = ([] if k_sel in TRAIL_KS else [x for x in simulate(df, S, cost_pct=0.2, max_hold=mh_) if not x["open"]])
        hist_r_ = float(np.mean([x["r"] for x in tr_hist])) if tr_hist else 0.0
        ext_ = (price - ev["ema20"]) / max(ev["atr"], 1e-9)
        dec, dwhy, dkind = buy_decision(L["signal"], chg, ev["rsi"], reg["name"], ev["exit_sig"], econ_t,
                                        len(tr_hist), hist_r_, ext_)
        can_buy = L["signal"] and dec.startswith(("✅", "⚠️"))
        if can_buy:
            note(dkind, f"**{dec}** — {strat}\n{L['reason']}\n\nவாங்கலாம்: காரணம் மேலே; ஸ்டாப்-லாஸ் மற்றும் இலக்கு கீழே.")
            alert(f"strat_{ticker}_{k_sel}_{df.index[-1]}",
                  f"BUY signal ({strat}): {sym} — stop ₹{stop:,.2f}, target ₹{target:,.2f}. Not a recommendation.",
                  f"வாங்கும் சிக்னல் ({strat}): {sym} — ஸ்டாப் ₹{stop:,.2f}, இலக்கு ₹{target:,.2f}.")
        elif L["signal"]:
            note(dkind, f"**{dec}** — {dwhy}. The {strat} setup is there, but the timing is not good.")
        elif dec.startswith("❌"):
            note("error", f"**{dec}** — {dwhy}.\n\nவாங்க வேண்டாம்.")
        else:
            note("wait", f"**{dec}** — {strat}: still missing — " + "; ".join(L["missing"][:2]) +
                         "\n\nகாத்திருக்கவும்.")

        if Ls["signal"]:
            note("error", f"🔻 **SELL setup (short) — {strat}:** sell near ₹{price:,.2f} · stop-loss ₹{Ls['stop']:,.2f} · "
                          f"target ₹{Ls['target']:,.2f} (R:R 1:{Ls['rr']:.1f}).\n\nThis is an intraday short-selling idea — only if your "
                          "broker allows it. This app's paper trading is long-only, so it is shown but not traded.\n\n"
                          "விற்பனை (short) வாய்ப்பு — பேப்பர் டிரேடிங்கில் இல்லை.")
        # ---- 2) the plan: buy / stop-loss / target ----
        loss_stop = -econ_s["net"] if econ_s else np.nan
        gain_tgt = econ_t["gross"] if econ_t else np.nan
        charges = econ_t["charges"] if econ_t else np.nan
        plan = dict(entry=price, stop=stop, target=target) if (L["signal"] and have) else None
        if plan:
            if strat in TRAIL_NAMES:
                plan_boxes(price, price * 0.997, price * 1.002, stop, price + 2 * (price-stop))
                st.caption("Target box is an indicative 2R reference only. Actual exit for this strategy is a completed candle close (3-minute for the separate strategy, your chosen 1/3/5-minute chart for the 1/3/5 version) below Supertrend(10,2); the stop trails upward with the line.")
                st.caption(f"Qty {qty} ≈ ₹{price * qty:,.0f} · Initial SL ₹{stop:,.2f} · Estimated initial risk incl. charges ₹{loss_stop:,.2f}")
            else:
                plan_boxes(price, price * 0.997, price * 1.002, stop, target)
                st.caption(f"Qty {qty} ≈ ₹{price * qty:,.0f} (your ₹{trade_cap:,} amount, whole shares) · "
                           f"Max loss ₹{loss_stop:,.2f} (incl. charges) · Net profit at target ₹{gain_tgt - charges:,.2f} "
                           f"(≈ ₹{(econ_t['after_tax'] if econ_t else 0):,.2f} after tax)")
        if price > trade_cap:
            note("warning", f"One share costs ₹{price:,.2f}, more than your ₹{trade_cap:,} amount per trade — it will be skipped.")

        # ---- 3) clean chart (extras are opt-in) ----
        g1_, g2_, g3_, g4_ = st.columns(4)
        show_sr = g1_.checkbox("Support / resistance", value=False, key="tg_sr")
        show_hist = g2_.checkbox("Past buys & sells", value=False, key="tg_hist")
        show_warn = g3_.checkbox("Warnings", value=False, key="tg_warn")
        show_struct = g4_.checkbox("BOS / CHoCH", value=False, key="tg_struct")
        if simple:
            show = ["EMA 20", "EMA 50"]
        else:
            show = st.multiselect("Indicators", ["EMA 20", "EMA 50", "EMA 200", "Supertrend", "Supertrend 10,2", "Bollinger", "VWAP", "Volume", "RSI", "MACD", "CCI"],
                                  default=["EMA 20", "EMA 50", "Volume", "RSI", "MACD"] + (["Supertrend 10,2"] if k_sel in TRAIL_KS else []))
        view_n = 240 if tf_intra else 120
        sp_ = dict(stop=Ls["stop"], target=Ls["target"]) if Ls["signal"] else None
        ov = build_overlays(df, A, S, ([] if k_sel in TRAIL_KS else simulate(df, S, max_hold=mh_)), zones, k_sel, show_sr, show_hist, show_warn, plan, view_n,
                            sp_, show_struct)
        levels = []
        for h_ in st.session_state.mine["open"]:
            if h_["ticker"] == ticker:
                _, tr2_, _, _ = my_eval(h_, price)
                levels += [("My buy", h_["entry"], "#a855f7"), ("My stop", tr2_, "#f97316")]
        my_lines = st.session_state.lines.get(ticker, [])
        st.plotly_chart(build_chart(df.iloc[-view_n:], show, levels or None, ov, my_lines), use_container_width=True)
        st.caption("🔵 BUY · 🔴 STOP-LOSS (sell if the price falls here) · 🟢 TARGET (sell to take profit). "
                   "Blue line = EMA 20, orange line = EMA 50. Tick the boxes above the chart for more detail.")

        # ---- 4) paper buy ----
        t_pnl = today_pnl()
        _, _, _, expired = paper_window()
        override = st.checkbox("Allow a paper trade without a BUY decision (not recommended)", key="override")
        blocked = None
        if expired:
            blocked = "30-day paper window has ended. Reset it in the Paper trades tab."
        elif not (can_buy or override):
            blocked = f"Decision is {dec} — discipline: skip."
        elif qty < 1:
            blocked = f"Quantity is 0 (amount ₹{trade_cap:,}, wallet cash ₹{pst['cash']:,.0f}). Use ➕ Add ₹5,000 in the Paper trades tab."
        elif len(pst["positions"]) >= max_pos:
            blocked = f"Max open positions ({max_pos}) reached."
        elif trades_today() >= max_trades_day:
            blocked = f"Trades-per-day limit ({max_trades_day}) reached."
        elif t_pnl <= -pst["capital"] * loss_limit / 100:
            blocked = "Daily loss limit reached — stop trading for today."
        elif is_intraday and not (market_open() and now_ist().time() < time(15, 0)):
            blocked = "Intraday entries only between 9:15 and 15:00 IST on trading days."
        if blocked:
            st.caption(f"⛔ Paper BUY unavailable: {blocked}")
        if st.button(f"Paper BUY {sym} × {qty} @ ₹{price:,.2f}", disabled=bool(blocked)):
            stop_use = stop if have else price - max(1.5 * ev["atr"], price * 0.01)
            tgt_use = target if have else price + 2 * (price - stop_use)
            if strat in TRAIL_NAMES:
                tgt_use = 0.0  # position manager uses the live 3-minute Supertrend trail, not a fixed target
            open_position(ticker, sym, price, qty, stop_use, tgt_use, strategy=strat,
                          why=L["reason"] or "Manual (no signal)", rule_checks=L["checks"],
                          strategy_matches=sum(1 for x in L_all if x["signal"]),
                          strategy_rule_sets=pack_last_rule_sets(L_all), trail_tf_min=TF_MIN.get(tf, 3))
            st.rerun()

        # ---- 5) details, all collapsed ----
        with st.expander("🧾 How to place this in your broker app (manual — this app never places orders)"):
            if plan:
                st.markdown(f"""
1. {sym} · NSE · **BUY** · LIMIT ₹{price * 1.002:,.2f} (zone ₹{price * 0.997:,.2f}–₹{price * 1.002:,.2f}) · Qty **{qty}** · Product **{'MIS (intraday)' if is_intraday else 'CNC (delivery)'}**
2. Right after it fills: **SELL stop-loss** trigger **₹{stop:,.2f}**
3. **SELL target** LIMIT **₹{target:,.2f}**{'' if is_intraday else ' (use GTT / OCO so it stays active)'}
4. When price reaches ₹{price + (price - stop):,.2f} (+1R) move the stop up to your buy price.

வாங்கியவுடன் ஸ்டாப்-லாஸ் வையுங்கள்; ஸ்டாப் இல்லாமல் டிரேட் வேண்டாம்.
""")
            else:
                st.caption("No BUY plan right now — wait for a ✅ BUY.")
        with st.expander("✅ Rule-by-rule: why this decision"):
            for lab, okk in L["checks"]:
                st.write(("✅ " if okk else "❌ ") + lab)
            sup_t = f"₹{zones['sup'][0][0]:,.2f} ({zones['sup'][0][1]} touches)" if zones["sup"] else "none found"
            res_t = f"₹{zones['res'][0][0]:,.2f} ({zones['res'][0][1]} touches)" if zones["res"] else "none (at highs)"
            st.caption(f"Nearest support {sup_t} · nearest resistance {res_t}")
        ser = str(row.get("Series", "EQ"))
        turnover = avg_turnover(raw)
        try:
            ts = pd.Timestamp(df.index[-1])
            ts = ts.tz_localize(IST) if ts.tzinfo is None else ts
            fresh = (not market_open()) or (not is_intraday) or (now_ist() - ts).total_seconds() < 1200
        except Exception:
            fresh = True
        checks = [
            (row["Board"] == "Main Board", "Main Board stock (SME = big lot size, thin liquidity)"),
            (ser in ("EQ", "nan"), f"Series is EQ (this one: {ser}); BE / trade-to-trade has no intraday"),
            (turnover >= 5e6, f"Liquidity: avg daily turnover ₹{turnover / 1e5:,.1f} lakh (want ≥ ₹50 lakh)"),
            (fresh, "Latest candle is fresh"),
            (qty >= 1, f"Quantity ≥ 1 with your ₹{trade_cap:,} amount (now {qty})"),
            ((not have) or L["rr"] >= 1.99, "Reward:Risk at least 1:2"),
            ((not have) or charges <= 0.25 * max(gain_tgt, 1e-9), "Charges are small compared with the target profit"),
        ]
        if not no_limits:
            checks += [(len(pst["positions"]) < max_pos, f"Open positions {len(pst['positions'])} < max {max_pos}"),
                       (trades_today() < max_trades_day, f"New trades today {trades_today()} < limit {max_trades_day}"),
                       (t_pnl > -pst["capital"] * loss_limit / 100, f"Daily loss limit not hit (today ₹{t_pnl:+,.2f})")]
        with st.expander("🛡 Safety checklist (before any REAL order)"):
            for okk, txt in checks:
                st.write(("✅ " if okk else "⚠️ ") + txt)
            if no_limits:
                st.caption("♾ Limits are OFF: no max positions, trades per day or daily-loss stop. Switch them on again before real money.")
            if can_buy and all(okk for okk, _ in checks):
                note("success", "All checks passed. Still your own decision — keep the stop-loss.")
        rows_ = [{"Strategy": nm, "Signal": "BUY WATCH" if x["signal"] else ("SELL SETUP" if y_["signal"] else "WAIT / NO TRADE"),
                  "Stop": x["stop"] if x["signal"] else np.nan, "Target": x["target"] if x["signal"] else np.nan,
                  "Why / what is missing": (x["reason"][:110] if x["signal"] else
                                            "Missing: " + (x["missing"][0] if x["missing"] else "—"))}
                 for nm, x, y_ in zip(STRAT_NAMES, L_all, Ls_all)]
        with st.expander(f"📋 All {len(STRAT_NAMES)} strategies + their exact rules"):
            show_table(pd.DataFrame(rows_), {"Stop": "₹{:,.2f}", "Target": "₹{:,.2f}"})
            st.caption("ஒவ்வொரு strategy-க்கும் தனித்தனி core rules. அந்த strategy-யின் எல்லா core rules-ம் pass ஆக வேண்டும்; கீழே உள்ள shared safety rules-ம் கட்டாயம்.")
            rule_choice = st.selectbox("See exact rules for", STRAT_NAMES, key=f"rulebook_{ticker}_{tf}")
            rule_i = STRAT_NAMES.index(rule_choice)
            rule_result = L_all[rule_i]
            core_checks = [x for x in rule_result["checks"] if "Stop-loss" not in x[0] and "Reward : Risk" not in x[0]]
            safety_checks = [x for x in rule_result["checks"] if x not in core_checks]
            st.markdown("**Strategy-specific rules**")
            for label, passed in core_checks:
                st.write(("✅ " if passed else "❌ ") + label)
            st.markdown("**Shared safety rules (all strategies)**")
            for label, passed in safety_checks:
                st.write(("✅ " if passed else "❌ ") + label)
            if rule_result["signal"]:
                st.caption(f"BUY setup valid · SL ₹{rule_result['stop']:,.2f} · Target ₹{rule_result['target']:,.2f} · R:R {rule_result['rr']:.2f}")
            else:
                st.caption("இன்னும் எல்லா கட்டாய விதிகளும் match ஆகவில்லை; BUY இல்லை.")
        with st.expander("📊 Past trades of this strategy on this stock (chart period, after charges)"):
            tr_c = [] if k_sel in TRAIL_KS else simulate(df, S, cost_pct=2 * fee_pct + 0.10, max_hold=mh_)
            if k_sel in TRAIL_KS:
                st.caption("Historical backtest is intentionally not shown here: this strategy exits on a moving Supertrend(10,2) line, not the app's standard fixed 1:2 simulator. Use the separate paper-trade results for this strategy.")
            elif not tr_c:
                st.caption("This strategy had no signals on this stock in the chart period.")
            else:
                done = [x for x in tr_c if not x["open"]]
                if done:
                    wins_ = sum(1 for x in done if x["ret"] > 0)
                    st.caption(f"{len(done)} closed trades · win rate {wins_ / len(done) * 100:.0f}% · "
                               f"average {np.mean([x['r'] for x in done]):+.2f} R · sum {sum(x['ret'] for x in done):+.1f}%  "
                               "(with a 1:2 target you need roughly 35–40% wins to break even)")
                fd = lambda i: df.index[i].strftime("%d %b %H:%M" if tf_intra else "%d %b")
                show_table(pd.DataFrame([{"Buy date": fd(x["entry_idx"]), "Buy ₹": x["entry"], "Sell date": fd(x["exit_idx"]),
                                          "Sell ₹": x["exit"], "Result %": x["ret"], "R": x["r"], "Why sold": x["why"]}
                                         for x in tr_c[-15:]]),
                           {"Buy ₹": "₹{:,.2f}", "Sell ₹": "₹{:,.2f}", "Result %": "{:+.2f}", "R": "{:+.2f}"})
        with st.expander("📜 Full history since listing (long-term view)"):
            try:
                hh = get_history(ticker)
            except Exception:
                hh = pd.DataFrame()
            if hh.empty or len(hh) < 20:
                st.caption("Not enough history for this stock.")
            else:
                ath, atl = float(hh["High"].max()), float(hh["Low"].min())
                ema40 = hh["Close"].ewm(span=40, adjust=False).mean()
                last_c = float(hh["Close"].iloc[-1])
                wk52 = hh.tail(52)
                f1_, f2_, f3_, f4_ = st.columns(4)
                f1_.metric("First traded", hh.index[0].strftime("%b %Y"))
                f2_.metric("All-time high", f"₹{ath:,.2f}", f"{(last_c / ath - 1) * 100:.0f}% from it")
                f3_.metric("52-week range", f"₹{wk52['Low'].min():,.0f}–{wk52['High'].max():,.0f}")
                f4_.metric("Long-term trend", "UP" if last_c > float(ema40.iloc[-1]) else "DOWN")
                fh = go.Figure()
                fh.add_trace(go.Scatter(x=hh.index, y=hh["Close"], name="Weekly close", line=dict(width=2, color="#2563eb")))
                fh.add_trace(go.Scatter(x=hh.index, y=ema40, name="40-week average", line=dict(width=2, color="#f97316")))
                fh.add_hline(y=ath, line_dash="dot", line_color="#16a34a", annotation_text=f"All-time high ₹{ath:,.2f}",
                             annotation_position="top left", annotation_font=dict(size=12, color="#16a34a"))
                fh.update_layout(height=320, template=T["plotly"], paper_bgcolor=T["bg"], plot_bgcolor=T["card"],
                                 font=dict(color=T["fg"]), margin=dict(l=10, r=10, t=25, b=10),
                                 legend=dict(orientation="h", y=1.1))
                st.plotly_chart(fh, use_container_width=True, key=f"hist_{ticker}")
                st.caption("Context only — not used in the buy rules. A stock far below its all-time high, or in a long-term "
                           f"DOWN trend, needs extra care. All-time low ₹{atl:,.2f}.")
        with st.expander(f"✏️ My lines on {sym} — draw / delete ({len(my_lines)})"):
            colors = {"Blue": "#3b82f6", "Purple": "#a855f7", "Pink": "#ec4899", "Yellow": "#eab308",
                      "Cyan": "#06b6d4", "Theme text": T["fg"]}
            kind = st.radio("Line type", ["Horizontal (price level)", "Trend line (2 points)"], horizontal=True, key="ln_kind")
            lab_in = st.text_input("Label (e.g. my support)", key="ln_label")
            col_in = st.selectbox("Colour", list(colors), key="ln_color")
            if kind.startswith("Horizontal"):
                pr_in = st.number_input("Price (₹)", 0.0, 1000000.0, float(round(price, 2)), 0.05, key=f"ln_price_{ticker}")
                if st.button("Add horizontal line", key="ln_add_h") and pr_in > 0:
                    st.session_state.lines.setdefault(ticker, []).append(
                        {"id": int(_time.time() * 1000), "kind": "h", "label": lab_in, "color": colors[col_in], "price": pr_in})
                    save_lines()
                    st.rerun()
            else:
                days = sorted(set(df.index.date))
                fmt_d = lambda x: x.strftime("%d %b %Y")
                u1_, u2_ = st.columns(2)
                d0 = u1_.selectbox("Start date", days, index=max(0, len(days) - 30), format_func=fmt_d, key=f"ln_d0_{ticker}")
                p0 = u1_.selectbox("Start point", ["Low", "High", "Close"], key=f"ln_p0_{ticker}")
                d1 = u2_.selectbox("End date", days, index=len(days) - 1, format_func=fmt_d, key=f"ln_d1_{ticker}")
                p1 = u2_.selectbox("End point", ["Low", "High", "Close"], key=f"ln_p1_{ticker}")
                ext = st.checkbox("Extend the line to the latest candle", value=True, key="ln_ext")
                if st.button("Add trend line", key="ln_add_t"):
                    xa, ya = bar_point(df, d0, p0)
                    xb, yb = bar_point(df, d1, p1)
                    if xa == xb:
                        note("error", "Pick two different points.")
                    else:
                        if xa > xb:
                            xa, ya, xb, yb = xb, yb, xa, ya
                        st.session_state.lines.setdefault(ticker, []).append(
                            {"id": int(_time.time() * 1000), "kind": "t", "label": lab_in, "color": colors[col_in],
                             "x0": xa.isoformat(), "y0": ya, "x1": xb.isoformat(), "y1": yb, "extend": ext})
                        save_lines()
                        st.rerun()
            for ln in list(my_lines):
                l1_, l2_ = st.columns([4, 1])
                desc = f"₹{ln['price']:,.2f}" if ln["kind"] == "h" else f"₹{ln['y0']:,.2f} → ₹{ln['y1']:,.2f}"
                l1_.markdown(f"<span style='color:{ln['color']} !important;font-weight:700'>━━</span> "
                             f"{_html.escape(ln.get('label') or 'My line')} · {'Horizontal' if ln['kind'] == 'h' else 'Trend'} · {desc}",
                             unsafe_allow_html=True)
                if l2_.button("🗑 Delete", key=f"lndel_{ln['id']}"):
                    st.session_state.lines[ticker] = [x for x in my_lines if x["id"] != ln["id"]]
                    save_lines()
                    st.rerun()
            if my_lines and st.button("🗑 Delete ALL my lines on this stock", key="ln_del_all"):
                st.session_state.lines[ticker] = []
                save_lines()
                st.rerun()

# ---- Find stocks (auto results) ---------------------------------------------
with tab_s:
    st.write(f"Auto-scan watches **{len(scan_tickers)}** stocks ({mode}). Results update by themselves — "
             f"price filter ({pf_text}) is applied.")
    st.button("🔄 Scan now", on_click=st_scan["event"].set)
    if scan_res is None:
        note("info", "First scan is running in the background…")
    elif scan_res["df"].empty:
        note("warning", "No usable data returned. Yahoo may be throttling — it will retry automatically.")
    else:
        res = scan_res["df"].join(meta, on="Ticker")
        res = res[res["Price"].between(price_lo, price_hi)]
        only = st.checkbox("Show BUY WATCH only", value=True)
        if only:
            res = res[res["Signal"] == "BUY WATCH"]
        res = res.assign(_b=(res["Signal"] != "BUY WATCH")).sort_values(["_b", "Score"], ascending=[True, False])
        st.caption(f"{len(res)} rows · scanned {scan_res['n']} · {scan_res['time']:%H:%M:%S} IST")
        scan_cols = (["Symbol", "Price", "Stop", "Target", "Strategy", "Signal"] if simple else
                     ["Symbol", "Name", "Board", "Price", "Stop", "Target", "N", "Strategies", "Market", "Chg %", "RSI",
                      "Vol ×avg", "Signal", "Exit", "Score", "Near", "Missing"])
        show_table(res[scan_cols], {"Price": "₹{:,.2f}", "Stop": "₹{:,.2f}", "Target": "₹{:,.2f}", "Chg %": "{:.2f}",
                                    "RSI": "{:.1f}", "Vol ×avg": "{:.2f}", "Score": "{:.2f}"})
        st.caption("To chart a result, type its symbol in the sidebar search.")

# ---- Paper trading ----------------------------------------------------------
with tab_p:
    s = st.session_state.paper
    start, end, day_no, expired = paper_window()
    marks = {p["id"]: (live_price(p["ticker"]) or p["entry"]) for p in s["positions"]}
    equity = s["cash"] + sum(p["qty"] * marks[p["id"]] for p in s["positions"])
    pnl_total = equity - s["capital"]
    closed = pd.DataFrame(s["closed"])
    wins = int((closed["pnl"] > 0).sum()) if not closed.empty else 0
    today_key = now_ist().date().isoformat()
    closed_today = [x for x in s["closed"] if str(x.get("exit_time", ""))[:10] == today_key]
    daily_wins = sum(1 for x in closed_today if float(x.get("pnl", 0)) > 0)
    daily_win_rate = (daily_wins / len(closed_today) * 100) if closed_today else None
    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric("Start capital", f"₹{s['capital']:,.0f}")
    m2.metric("Cash", f"₹{s['cash']:,.2f}")
    m3.metric("Equity", f"₹{equity:,.2f}", f"{pnl_total:+,.2f} ({pnl_total / s['capital'] * 100:+.2f}%)")
    m4.metric("Day", (f"{day_no}" if no_limits else f"{day_no} / {PAPER_DAYS}") if not expired else "Complete")
    m5.metric("Overall win rate", f"{wins / len(closed) * 100:.0f}%" if len(closed) else "—")
    m6.metric("Today's win rate", f"{daily_win_rate:.0f}%" if daily_win_rate is not None else "—",
              f"{daily_wins} wins / {len(closed_today)} closed" if closed_today else "No closed trades today")
    if no_limits:
        st.caption(f"Started {start:%d %b %Y} · no day limit (♾ mode)")
    else:
        st.progress(min(1.0, (now_ist() - start).total_seconds() / (PAPER_DAYS * 86400)),
                    text=f"Started {start:%d %b %Y} → ends {end:%d %b %Y}")

    if st.button("➕ Add ₹5,000 to paper wallet (one more swing trade)"):
        s["cash"] += 5000
        s["capital"] += 5000
        save_state()
        st.rerun()
    st.subheader("Open positions")
    if not s["positions"]:
        st.caption("No open positions.")
    for p in list(s["positions"]):
        px = marks[p["id"]]
        u = (px - p["entry"]) * p["qty"]
        e_, _ = position_signal(p)
        sg = {"EXIT": "🔴 EXIT", "TAKE PROFIT": "🟠 BOOK PROFIT", "HOLD": "🟢 HOLD"}.get(e_["exit_sig"], "—") if e_ else "—"
        hold_ = hold_text(p, e_)
        cols = st.columns([2, 1, 1, 1, 1, 1, 1])
        cols[0].write(f"**{p['symbol']}** ({p['mode']})")
        cols[0].caption(f"Strategy: {p.get('strategy') or 'Not recorded'}")
        cols[1].write(f"Qty {p['qty']}")
        cols[2].write(f"In ₹{p['entry']:,.2f}")
        cols[3].write(f"Now ₹{px:,.2f}")
        cols[4].write(f"SL ₹{p['stop']:,.2f} / " + ("Supertrend trail" if p.get("trail_supertrend_10_2") else f"T ₹{p['target']:,.2f}"))
        cols[5].write(f"P&L {u:+,.2f}  \n{sg}" + (f"  \n{hold_}" if hold_ else ""))
        with st.expander(f"Entry rules & confirmations — {p['symbol']}"):
            rule_sets = p.get("strategy_rule_sets") or []
            if rule_sets:
                for rule_set in rule_sets:
                    st.markdown(f"**{rule_set.get('strategy', 'Strategy')}**")
                    for check in rule_set.get("checks", []):
                        st.write(("✅ " if check.get("passed") else "❌ ") + str(check.get("rule", "")))
            else:
                for check in p.get("strategy_rules", []):
                    st.write(("✅ " if check.get("passed") else "❌ ") + str(check.get("rule", "")))
            st.caption("Core rules + shared SL / 1:2 RR checks were saved at entry.")
        with st.expander(f"🔔 Alerts for trade #{p['id']}"):
            _trade_alerts = [a for a in st.session_state.alert_log if isinstance(a, dict) and a.get("trade_id") == p["id"]]
            if _trade_alerts:
                for _a in _trade_alerts:
                    st.write(f"**{_a['time']}** — {_a['message']}")
            else:
                st.caption("No alert recorded for this trade yet.")
        if cols[6].button("Close", key=f"close_{p['id']}"):
            close_position(p, px, "Manual close")
            st.rerun()

    st.subheader("📅 Daily profit / loss")
    dp_ = daily_pnl(s["closed"])
    if dp_.empty:
        st.caption("No sold trades yet — the daily result appears here after the first sell.")
    else:
        st.plotly_chart(daily_pnl_figure(dp_), use_container_width=True, key="daily_pnl_paper")
        daily_pnl_show(dp_)
    st.subheader("Closed trades — Strategy-wise review")
    if closed.empty:
        st.caption("No closed trades yet. Trade close aana apram strategy result + loss review inga varum.")
    else:
        # Per-strategy scoreboard: based only on this paper account's closed trades.
        strat_rows = []
        for strat_name, group in closed.groupby(closed["strategy"].fillna("Strategy not recorded")):
            ntr = len(group)
            nw = int((pd.to_numeric(group["pnl"], errors="coerce").fillna(0) > 0).sum())
            net = float(pd.to_numeric(group["pnl"], errors="coerce").fillna(0).sum())
            _pnl_series = pd.to_numeric(group["pnl"], errors="coerce").fillna(0)
            strat_rows.append({"Strategy": strat_name, "Trades": ntr, "Wins": nw,
                               "Losses": int((_pnl_series < 0).sum()),
                               "Win rate %": round(nw / ntr * 100, 1), "Net P&L ₹": round(net, 2),
                               "Avg P&L / trade ₹": round(net / ntr, 2)})
        st.markdown("**Strategy performance**")
        strat_df = pd.DataFrame(strat_rows).sort_values(["Net P&L ₹", "Win rate %"], ascending=False)
        show_table(strat_df, {"Win rate %": "{:.1f}%", "Net P&L ₹": "{:+,.2f}", "Avg P&L / trade ₹": "{:+,.2f}"})
        _all_pnl = pd.to_numeric(closed.sort_values("exit_time")["pnl"], errors="coerce").fillna(0).cumsum()
        _dd = _all_pnl - _all_pnl.cummax()
        _best = strat_df.iloc[0] if not strat_df.empty else None
        r1,r2,r3 = st.columns(3)
        r1.metric("Best net strategy", str(_best["Strategy"])[:28] if _best is not None else "—", f"₹{_best['Net P&L ₹']:+,.2f}" if _best is not None else "")
        r2.metric("Worst peak-to-trough drawdown", f"₹{float(_dd.min()):,.2f}" if len(_dd) else "₹0.00")
        r3.metric("Closed trades", f"{len(closed)}", f"{int((pd.to_numeric(closed['pnl'], errors='coerce').fillna(0)>0).sum())} wins")
        st.caption("Win rate = strategy wins / its closed trades. Trade count kammi-na result reliable illa; 1–2 trades base panni best strategy decide panna vendam.")

        st.markdown("**Individual trade result + why loss + next-time correction**")
        for ix, tr in enumerate(s["closed"][::-1]):
            label_strategy = tr.get("strategy") or "Strategy not recorded"
            result_label = "PROFIT" if float(tr.get("pnl", 0)) > 0 else ("LOSS" if float(tr.get("pnl", 0)) < 0 else "BREAK-EVEN")
            title = f"{tr.get('symbol', tr.get('ticker', 'Trade'))} · {label_strategy} · {result_label} ₹{float(tr.get('pnl', 0)):+,.2f}"
            with st.expander(title):
                review_text, tip_text = trade_review_thanglish(tr)
                st.write(f"**Strategy:** {label_strategy}")
                saved_rules = tr.get("strategy_rules") or []
                if saved_rules:
                    st.write("**Entry rules used:**")
                    for rr_ in saved_rules:
                        st.write(("✅ " if rr_.get("passed") else "❌ ") + str(rr_.get("rule", "")))
                st.write(f"**Other strategies matching at entry:** {int(tr.get('strategy_matches', 1) or 1)}")
                for rule_set in tr.get("strategy_rule_sets", []) or []:
                    st.markdown(f"**Matched strategy: {rule_set.get('strategy', 'Strategy')}**")
                    for check in rule_set.get("checks", []):
                        st.write(("✅ " if check.get("passed") else "❌ ") + str(check.get("rule", "")))
                st.write(f"**Entry reason:** {tr.get('why') or 'Reason save pannala'}")
                st.write(f"**Exit reason:** {tr.get('reason', '—')}")
                st.write(f"**Charges:** ₹{float(tr.get('charges', 0) or 0):,.2f} · **Estimated tax:** ₹{float(tr.get('tax_estimate', 0) or 0):,.2f}")
                with st.expander(f"🔔 Alerts for trade #{tr.get('id', '—')}"):
                    _trade_alerts = [a for a in st.session_state.alert_log if isinstance(a, dict) and a.get("trade_id") == tr.get("id")]
                    if _trade_alerts:
                        for _a in _trade_alerts:
                            st.write(f"**{_a['time']}** — {_a['message']}")
                    else:
                        st.caption("Alert log may have been cleared or this is a trade from an older app version.")
                st.write(f"**Result:** {review_text}")
                st.info(f"**Next time correction:** {tip_text}")
                st.caption("Note: idhu available trade data base pannina possible explanation mattum; exact market cause confirm panna entry/exit chart candles review pannanum.")
        view = closed.reindex(columns=["symbol", "strategy", "mode", "qty", "entry", "exit", "gross_pnl", "charges", "tax_estimate", "pnl", "reason", "time",
                                    "exit_time", "review_thanglish", "next_time_tip"]).fillna({"strategy": "—"})
        show_table(view.iloc[::-1], {"entry": "₹{:,.2f}", "exit": "₹{:,.2f}", "pnl": "{:+,.2f}"})
        st.download_button("Download trades (CSV)", view.to_csv(index=False), "paper_trades.csv", "text/csv")

    with st.expander("Backup / restore (needed on cloud hosting)"):
        st.download_button("Download paper account (JSON)", json.dumps(s, indent=1), "paper_state.json", "application/json")
        up = st.file_uploader("Restore paper_state.json", type="json", key="restore")
        if up is not None and st.button("Restore now"):
            try:
                st.session_state.paper = json.loads(up.read())
                save_state()
                st.rerun()
            except Exception as ex:
                note("error", f"Restore failed: {ex}")

    with st.expander("Reset paper account / புதிதாக தொடங்கு"):
        cap = st.number_input("Starting capital (₹)", 1000, 1000000, DEFAULT_CAPITAL, 500)
        if st.button("Reset and start a new 30-day run"):
            st.session_state.paper = new_state(cap)
            save_state()
            st.rerun()

# ---- My real trades ---------------------------------------------------------
with tab_m:
    mine = st.session_state.mine
    note("info", "Mark the price you REALLY bought at. The app draws it on the chart, tracks the live price, moves a "
                 "trailing stop up as profit grows, and warns you (Tamil + English) when the price falls.\n\n"
                 "நீங்கள் வாங்கிய உண்மையான விலையை பதிவு செய்யுங்கள்; விலை குறைந்தால் எச்சரிக்கை வரும்.")
    with st.expander(f"➕ Add a trade I bought: {sym}", expanded=not mine["open"]):
        lp = live_price(ticker) or 0.0
        m1, m2 = st.columns(2)
        buy_px = m1.number_input("My buy price (₹)", 0.0, 1000000.0, float(round(lp, 2)), 0.05, key=f"mybuy_{ticker}")
        qty_in = m2.number_input("Quantity", 1, 1000000, 1, 1, key=f"myqty_{ticker}")
        try:
            atr_ = evaluate(add_indicators(get_ohlc(ticker, period, interval, bucket), is_intraday))["atr"]
        except Exception:
            atr_ = None
        base_ = buy_px or lp
        dflt = float(np.clip(1.5 * atr_ / base_ * 100, 0.5, 3.0)) if atr_ and base_ else 1.0
        m3, m4 = st.columns(2)
        stop_pct = m3.number_input("Stop-loss % below buy price", 0.3, 10.0, round(dflt, 2), 0.1, key=f"mystop_{ticker}")
        rr_in = m4.selectbox("Target (reward : risk)", [1.5, 2.0, 3.0], index=1, key="myrr")
        why_in = st.text_input("Why did I buy? (strategy / reason, optional)", key=f"mywhy_{ticker}")
        if st.button("Add to my trades", key="myadd"):
            if buy_px <= 0:
                note("error", "Enter your buy price.")
            else:
                stop_ = buy_px * (1 - stop_pct / 100)
                mine["open"].append({"id": mine["next_id"], "ticker": ticker, "symbol": sym,
                                     "mode": "Intraday" if is_intraday else "Swing", "entry": round(buy_px, 2),
                                     "qty": int(qty_in), "stop": round(stop_, 2),
                                     "target": round(buy_px + (buy_px - stop_) * rr_in, 2), "peak": round(buy_px, 2), "note": why_in,
                                     "time": now_ist().isoformat(timespec="seconds")})
                mine["next_id"] += 1
                save_mine()
                st.rerun()

    st.subheader("My open trades")
    if not mine["open"]:
        st.caption("No open trades. Add one above after you buy in your broker app.")
    for h in list(mine["open"]):
        px = live_price(h["ticker"]) or h["entry"]
        e, _ = position_signal(h)
        state, trail, peak, sd = my_eval(h, px, e)
        hit_ = first_hit(h)
        if hit_:
            state, px = ("STOP" if hit_[0] == "stop" else "TARGET"), hit_[1]
            if state == "STOP":
                trail = hit_[1]
        pnl, pct = (px - h["entry"]) * h["qty"], (px / h["entry"] - 1) * 100
        msgs = {
            "STOP": ("error", f"🔴 **EXIT NOW** — price is at/below your stop ₹{trail:,.2f}. Sell in your broker app. "
                              "Do not average down.\n\nஉடனே விற்கவும்: ஸ்டாப் தொட்டது."),
            "TARGET": ("success", "🟢 **Target reached** — book profit, or sell half and trail the stop.\n\n"
                                  "இலக்கை அடைந்தது — லாபம் எடுக்கவும்."),
            "WEAK": ("warning", "🟠 **Trend weak** — price is below EMA 20 with weak momentum. Consider exiting or "
                                f"tightening the stop to ₹{trail:,.2f}.\n\nடிரெண்ட் பலவீனம்; வெளியேறலாம்."),
            "FALLING": ("warning", f"⚠️ **Falling** — {abs(pct):.2f}% below your buy price. If it touches ₹{trail:,.2f}, exit.\n\n"
                                   f"விலை குறைகிறது; ₹{trail:,.2f} தொட்டால் விற்கவும்."),
            "HOLD": ("info", f"🟢 **HOLD** — within plan. Stop ₹{trail:,.2f} · Target ₹{h['target']:,.2f}."),
        }
        with st.container(border=True):
            st.markdown(f"**{h['symbol']}** × {h['qty']} · my buy **₹{h['entry']:,.2f}** · now **₹{px:,.2f}** "
                        f"({pct:+.2f}%) · P&L **₹{pnl:+,.2f}**")
            st.caption(f"Stop ₹{trail:,.2f}{' (trailing)' if trail > h['stop'] else ''} · Target ₹{h['target']:,.2f} · "
                       f"Highest since buy ₹{peak:,.2f}" + (f" · Why: {h['note']}" if h.get("note") else ""))
            note(*msgs[state])
            if st.button("✅ I sold it (record at current price)", key=f"mysold_{h['id']}"):
                mine["open"] = [x for x in mine["open"] if x["id"] != h["id"]]
                mine["closed"].append({**h, "exit": round(px, 2), "pnl": round(pnl, 2),
                                       "exit_time": now_ist().isoformat(timespec="seconds")})
                save_mine()
                st.rerun()

    cl = pd.DataFrame(mine["closed"])
    if not cl.empty:
        st.subheader("My review (find your pattern)")
        w_, l_ = cl[cl["pnl"] > 0]["pnl"], cl[cl["pnl"] <= 0]["pnl"]
        r1, r2, r3, r4 = st.columns(4)
        r1.metric("Total P&L", f"₹{cl['pnl'].sum():+,.2f}")
        r2.metric("Win rate", f"{len(w_) / len(cl) * 100:.0f}%")
        r3.metric("Avg win", f"₹{w_.mean():,.2f}" if len(w_) else "—")
        r4.metric("Avg loss", f"₹{l_.mean():,.2f}" if len(l_) else "—")
        if len(w_) and len(l_) and abs(l_.mean()) > w_.mean():
            note("warning", "Your average loss is bigger than your average win. Exit at the stop, never average down, "
                            "and don't move the stop lower.")
        st.markdown("**📅 Daily profit / loss (my real trades)**")
        daily_pnl_show(daily_pnl(mine["closed"]))
        show_table(cl[["symbol", "qty", "entry", "exit", "pnl", "time", "exit_time"]].iloc[::-1],
                   {"entry": "₹{:,.2f}", "exit": "₹{:,.2f}", "pnl": "{:+,.2f}"})
    with st.expander("Backup / restore my trades"):
        st.download_button("Download my trades (JSON)", json.dumps(mine, indent=1), "my_trades.json", "application/json")
        up_ = st.file_uploader("Restore my_trades.json", type="json", key="restore_mine")
        if up_ is not None and st.button("Restore my trades now"):
            try:
                st.session_state.mine = json.loads(up_.read())
                save_mine()
                st.rerun()
            except Exception as ex:
                note("error", f"Restore failed: {ex}")


# ---- Compare strategies -----------------------------------------------------
LIQUID = ["RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "SBIN", "ITC", "LT", "BHARTIARTL", "AXISBANK",
          "KOTAKBANK", "HINDUNILVR", "BAJFINANCE", "MARUTI", "SUNPHARMA", "TATASTEEL", "NTPC", "POWERGRID", "ONGC",
          "COALINDIA", "WIPRO", "HCLTECH", "ASIANPAINT", "ADANIPORTS", "TITAN", "ULTRACEMCO", "JSWSTEEL", "TECHM",
          "BPCL", "IOC", "HINDALCO", "GRASIM"]


@st.cache_data(ttl=3600, show_spinner=False)
def get_basket(tickers: tuple, per: str) -> dict:
    raw = yf.download(list(tickers), period=per, interval="1d", auto_adjust=True, progress=False,
                      threads=True, group_by="ticker")
    out = {}
    for t in tickers:
        d = extract(raw, t)
        if d is not None:
            d = d.dropna(subset=["Close"])
            if len(d) > 200:
                out[t] = d
    return out


def run_compare(data: dict) -> dict:
    cost = 2 * fee_pct + 0.10                                   # charges both sides + 0.10% slippage
    used = {t: d for t, d in data.items() if price_lo <= float(d["Close"].iloc[-1]) <= price_hi}
    res, bh = {k: [] for k in range(len(STRAT_ALL))}, []
    for t, d0 in used.items():
        d = add_indicators(d0.copy(), False)
        if len(d) < 200:
            continue
        A = prep_strategy_data(d)
        bh.append((d["Close"].iloc[-1] / d["Close"].iloc[0] - 1) * 100)
        for k in range(len(STRAT_ALL)):
            res[k] += [x for x in simulate(d, compute_strategy(d, A, k), cost_pct=cost) if not x["open"]]
    rows = []
    for k, nm in enumerate(STRAT_ALL):
        tr = res[k]
        if not tr:
            rows.append({"Strategy": nm, "Trades": 0})
            continue
        r, pc = np.array([x["r"] for x in tr]), np.array([x["ret"] for x in tr])
        gw, gl = pc[pc > 0].sum(), -pc[pc < 0].sum()
        rows.append({"Strategy": nm, "Trades": len(tr), "Win %": (pc > 0).mean() * 100, "Avg R": r.mean(),
                     "Avg % / trade": pc.mean(), "Profit factor": gw / gl if gl > 0 else np.nan,
                     "Sum of returns %": pc.sum(), "Worst trade %": pc.min(),
                     "Avg days held": np.mean([x["exit_idx"] - x["entry_idx"] for x in tr])})
    return {"rows": pd.DataFrame(rows), "stocks": len(bh), "cost": cost,
            "bh_avg": float(np.mean(bh)) if bh else np.nan,
            "bh_pos": float((np.array(bh) > 0).mean() * 100) if bh else np.nan}


with tab_c:
    note("info", "Strategy rule logic: ovvoru strategy-kum thani core rules irukkum. Andha strategy-oda ella core rules-um pass aaganum; appuram common SL distance + minimum 1:2 RR safety checks pass aaganum. "
                 "Sniper example: consolidation + equal-low liquidity sweep + BOS + FVG retest. EMA crossover example: EMA cross + trend alignment + candle confirmation. "
                 "One strategy complete-aa pass aana pothum; other strategies match aaganum-nu compulsory illa.")
    note("warning", "Historical win rates are backward-looking sample results, not the probability that your next trade will win. "
                    "A small sample can be misleading.\n\nSEBI's FY23 study: 71% of individual intraday traders in equity cash lost money (80% among very "
                    "frequent traders). No strategy is guaranteed. This tab tests every strategy (plus the old scanner "
                    "rule) on past data AFTER costs, so you can see which are even worth paper-trading.\n\n"
                    "எந்த உத்தியும் லாபத்துக்கு உத்தரவாதம் இல்லை; கட்டணங்களுக்குப் பிறகு எது தாக்குப்பிடிக்கிறது என்று சோதிக்கவும்.")
    st.button("▶ Compare strategies", on_click=lambda: st.session_state.update(do_scan=True))
    st.caption("ORB and the opening deviation need intraday candles, so they show 0 trades here (Yahoo gives only a few days "
               "of minute data). Test those in the Stock tab on the 5-minute chart.")
    st.caption("Uses ~30 liquid NSE stocks inside your price filter and 3 years of daily data. Takes 30–90 seconds. "
               "Every strategy uses the same rules as the Stock tab: stop below the setup, target 2× the risk. "
               "The equal-high/low strategy checks for a sweep of a repeated liquidity level and a close back through it.")
    if st.session_state.do_scan:
        with st.spinner("Downloading 3 years of data and testing strategies…"):
            try:
                st.session_state.cmp = run_compare(get_basket(tuple(f"{x}.NS" for x in LIQUID), "3y"))
            except Exception as ex:
                st.session_state.cmp = {"error": str(ex)}
        st.session_state.do_scan = False
        st.rerun()
    cmp_ = st.session_state.get("cmp")
    if cmp_ is None:
        note("info", "Press **Compare strategies** to see results.")
    elif "error" in cmp_:
        note("error", f"Comparison failed: {cmp_['error']}")
    else:
        rows_ = cmp_["rows"]
        show_table(rows_, {"Win %": "{:.0f}", "Avg R": "{:+.2f}", "Avg % / trade": "{:+.2f}", "Profit factor": "{:.2f}",
                           "Sum of returns %": "{:+.1f}", "Worst trade %": "{:.1f}", "Avg days held": "{:.1f}"})
        st.caption(f"{cmp_['stocks']} stocks · cost {cmp_['cost']:.2f}% per round trip (charges + slippage) · "
                   f"Buy & hold on the same stocks over 3 years: avg {cmp_['bh_avg']:+.0f}% per stock, "
                   f"{cmp_['bh_pos']:.0f}% of them ended positive. With a 1:2 target, roughly 35–40% wins are needed to break even.")
        if "Avg % / trade" not in rows_.columns:
            note("warning", "No strategy produced trades with your price filter. Widen the price range.")
        else:
            ok_ = rows_[rows_["Trades"] >= 30].sort_values("Avg % / trade", ascending=False)
            if ok_.empty or ok_.iloc[0]["Avg % / trade"] <= 0:
                note("error", "❌ No tested strategy (with at least 30 trades) made money after costs on this basket. Don't use "
                              "real money on these rules. Keep paper trading, or consider simply investing instead of trading.\n\n"
                              "எந்த உத்தியும் கட்டணங்களுக்குப் பிறகு லாபம் தரவில்லை; உண்மை பணத்தில் வேண்டாம்.")
            else:
                b_ = ok_.iloc[0]
                note("info", f"Best on past data: **{b_['Strategy']}** — avg {b_['Avg % / trade']:+.2f}% per trade "
                             f"({b_['Avg R']:+.2f} R) over {int(b_['Trades'])} trades. Past results never guarantee the future; this uses "
                             "today's large caps (survivorship bias flatters results). Paper-trade it for 30 days before real money.")
    with st.expander("What usually reduces losses (not a guarantee)"):
        st.markdown("""
- **Trade less.** In SEBI's data, loss-makers traded more often than profit-makers. Swing (the default) over intraday.
- **Only trade when the rules agree:** uptrend → pullback to support → bullish candle close → stop below support → at least 1:2.
- **Costs matter at ₹5,000.** Flat brokerage + taxes + spread can eat the whole target. Check "Profit at target (net)".
- **Never skip the stop-loss, never average down.** Small, equal losses survive; one big loss does not.
- **Avoid the first and last 15 minutes**, thin stocks, SME and very low-priced stocks.
- **Prove it first:** 30 days of paper trading, then review the numbers before any real money.

குறைவான டிரேடுகள், எப்போதும் ஸ்டாப்-லாஸ், விலை குறையும்போது மேலும் வாங்க வேண்டாம், முதலில் 30 நாள் பேப்பர் டிரேடிங்.
""")


# ---- Alerts -----------------------------------------------------------------
with tab_l:
    if st.button("Clear alert log"):
        st.session_state.alert_log = []
    if not st.session_state.alert_log:
        st.caption("No alerts yet. / எச்சரிக்கைகள் இல்லை.")
    for _item in st.session_state.alert_log:
        if isinstance(_item, dict):
            ts, msg, _tid = _item.get("time", ""), _item.get("message", ""), _item.get("trade_id")
            st.markdown(f"**{ts}**  " + (f"· Trade #{_tid}  " if _tid is not None else "") + "\n" + str(msg).replace(chr(10), "  " + chr(10)))
        else:
            ts, msg = _item
            st.markdown(f"**{ts}**  \n{msg.replace(chr(10), '  ' + chr(10))}")

# ---- Browser voice ----------------------------------------------------------
if st.session_state.speak_queue:
    items = json.dumps(st.session_state.speak_queue)
    st.session_state.speak_queue = []
    components.html(f"""<script>
      const q = {items};
      q.forEach(([t, l]) => {{ const u = new SpeechSynthesisUtterance(t); u.lang = l; speechSynthesis.speak(u); }});
    </script>""", height=0)

st.caption(f"Mode: {mode} | Interval: {interval} | Page time: {now_ist():%d %b %Y %H:%M:%S} IST | "
           "Data: Yahoo Finance via yfinance (unofficial, may be delayed). Not suitable for live execution.")
