import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import streamlit as st
import pandas as pd
import sqlite3
import json
import requests
from datetime import datetime, timezone

DB_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "trades.db")
HL_INFO_API = "https://api.hyperliquid.xyz/info"

st.set_page_config(
    page_title="Hyperliquid Tracker",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ── Styling ──────────────────────────────────────────────────────────────────
st.markdown("""
<style>
.metric-box {
    background: #1a1a2e; border-radius: 12px; padding: 18px 22px;
    text-align: center; margin-bottom: 8px;
}
.metric-box .label { color: #888; font-size: 13px; margin-bottom: 4px; }
.metric-box .value { font-size: 26px; font-weight: bold; color: #fff; }
.metric-box .value.green { color: #00d26a; }
.metric-box .value.red { color: #ff4b4b; }
.metric-box .value.blue { color: #4b9fff; }
.signal-strong { background:#003d1a; border-left:4px solid #00d26a; padding:12px; border-radius:8px; margin:6px 0; }
.signal-medium { background:#1a2d00; border-left:4px solid #a3d900; padding:12px; border-radius:8px; margin:6px 0; }
.signal-weak   { background:#1a1a00; border-left:4px solid #ffcc00; padding:12px; border-radius:8px; margin:6px 0; }
.section-header { font-size:22px; font-weight:700; margin:20px 0 8px 0; }
</style>
""", unsafe_allow_html=True)


# ── DB helpers ────────────────────────────────────────────────────────────────
def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def query(sql, params=()):
    try:
        conn = get_conn()
        df = pd.read_sql_query(sql, conn, params=params)
        conn.close()
        return df
    except Exception:
        return pd.DataFrame()


def execute(sql, params=()):
    conn = get_conn()
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def query_val(sql, params=(), default=0):
    df = query(sql, params)
    if df.empty:
        return default
    return df.iloc[0, 0]


def get_current_price(coin):
    try:
        resp = requests.post(HL_INFO_API, json={"type": "allMids"}, timeout=4)
        return float(resp.json().get(coin, 0))
    except Exception:
        return 0.0


# ── Nav ───────────────────────────────────────────────────────────────────────
st.sidebar.image("https://hyperliquid.xyz/icon.png", width=48)
st.sidebar.title("Hyperliquid Tracker")
page = st.sidebar.radio(
    "Navigate",
    ["🏆  Top Traders", "🚨  Live Signals", "📡  Open Positions", "📈  Paper Trading", "🔍  Trader Details", "🧠  Learner", "📊  Chart Scanner", "🩺  Audit", "⚙️  Settings"],
    label_visibility="collapsed",
)

# ── Audit health badge in sidebar ────────────────────────────────────────────
try:
    audit_row = query("SELECT status, fixes_applied, alerts, summary, run_at FROM audit_log ORDER BY id DESC LIMIT 1")
    if not audit_row.empty:
        ar = audit_row.iloc[0]
        _status = ar["status"]
        _badge  = {"green": "🟢", "yellow": "🟡", "red": "🔴"}.get(_status, "⚪")
        _time   = str(ar["run_at"])[:16].replace("T", " ")
        st.sidebar.markdown(f"**{_badge} Bot Health** — last audit {_time}")
        if _status == "yellow":
            st.sidebar.caption(f"Fixed {ar['fixes_applied']} issue(s) automatically")
        elif _status == "red":
            st.sidebar.error(f"⚠️ {ar['alerts']} alert(s) need attention — check Audit page")
    else:
        st.sidebar.caption("⚪ Audit not yet run")
except Exception:
    pass

# ── Check if scored ───────────────────────────────────────────────────────────
scored = query_val("SELECT COUNT(*) as n FROM trader_scores WHERE score > 0")

if scored == 0 and page not in ["⚙️  Settings"]:
    st.warning("⚠️ Traders haven't been scored yet. Run `python3 scripts/scorer.py` to rank all traders, then refresh.")


# ══════════════════════════════════════════════════════════════════════════════
# PAGE 1 — TOP TRADERS
# ══════════════════════════════════════════════════════════════════════════════
if page == "🏆  Top Traders":
    st.title("🏆 Top Traders")
    st.caption("Ranked by: win rate (45%), profit factor (35%), consistency (20%). Position size does NOT affect the score.")

    # Summary stats
    total_traders   = query_val("SELECT COUNT(*) as n FROM traders")
    elite_count     = query_val("SELECT COUNT(*) as n FROM watchlist WHERE tier='elite'")
    rising_count    = query_val("SELECT COUNT(*) as n FROM watchlist WHERE tier='rising'")
    total_trades    = query_val("SELECT COUNT(*) as n FROM trades")

    col1, col2, col3, col4 = st.columns(4)
    with col1:
        st.metric("Total Traders Tracked", f"{total_traders:,}")
    with col2:
        st.metric("⭐ Proven Elite", f"{elite_count}")
    with col3:
        st.metric("📈 Rising", f"{rising_count}")
    with col4:
        st.metric("Total Trades in Database", f"{total_trades:,}")

    st.divider()

    # Time period selector
    period_labels = ["1 Week", "1 Month", "3 Months", "6 Months", "1 Year", "All Time"]
    period_windows = {"1 Week": "7d", "1 Month": "30d", "3 Months": "90d",
                      "6 Months": "180d", "1 Year": "365d", "All Time": "all"}
    selected_period = st.radio("📅 Time Period", period_labels, index=3, horizontal=True)
    window = period_windows[selected_period]

    # Shared color functions
    def color_wr(val):
        if val >= 80: return "color: #00d26a; font-weight: bold"
        if val >= 70: return "color: #00d26a"
        if val >= 60: return "color: #ffcc00"
        return "color: #ff4b4b"

    def color_pnl(val):
        return f"color: {'#00d26a' if val > 0 else '#ff4b4b'}"

    def color_size(val):
        if val <= 500:   return "color: #00d26a"
        if val <= 2000:  return "color: #a3d900"
        if val <= 5000:  return "color: #ffcc00"
        if val <= 15000: return "color: #ff8c00"
        return "color: #ff4b4b"

    def color_rr(val):
        if val >= 2.0: return "color: #00d26a; font-weight: bold"
        if val >= 1.0: return "color: #a3d900"
        return "color: #ff8c00"

    def color_pf(val):
        if val >= 3.0: return "color: #00d26a; font-weight: bold"
        if val >= 2.0: return "color: #a3d900"
        if val >= 1.5: return "color: #ffcc00"
        return "color: #ff8c00"

    def color_tp(val):
        return "color: #00d26a" if val > 0 else "color: #888"

    def color_sl(val):
        return "color: #ff4b4b" if val < 0 else "color: #888"

    tab_elite, tab_rising = st.tabs(["⭐ Proven Elite", "📈 Rising"])

    # ── Shared query builder ──────────────────────────────────────────────────
    def trader_table(tier, window, min_score=0, min_trades=1, min_wr=0):
        return query("""
            SELECT
                w.rank as "Rank",
                ts.address as "Wallet",
                ROUND(ts.score, 1) as "Score",
                ROUND(tst.win_rate * 100, 1) as "Win Rate %",
                ROUND(tst.total_pnl, 0) as "PnL ($)",
                ROUND(tst.avg_pnl_per_trade, 2) as "Avg Profit / Trade ($)",
                tst.trades as "Trades",
                ROUND(ts.avg_trade_size_usd, 0) as "Avg Trade Size ($)",
                ROUND(ts.profit_factor, 2) as "Profit Factor",
                ROUND(ts.avg_tp_pct, 2) as "Avg TP %",
                ROUND(ts.avg_sl_pct, 2) as "Avg SL %",
                ROUND(ts.risk_reward, 2) as "Risk:Reward",
                ROUND(COALESCE(hold_data.avg_hold_hrs, 0), 1) as "Avg Hold (hrs)"
            FROM trader_scores ts
            JOIN watchlist w ON ts.address = w.address AND w.tier = ?
            LEFT JOIN trader_stats tst ON ts.address = tst.address AND tst.window = ?
            LEFT JOIN (
                SELECT address,
                    ROUND((julianday(MAX(open_time)) - julianday(MIN(open_time))) / COUNT(*) * 24, 1) as avg_hold_hrs
                FROM trades
                WHERE address IN (SELECT address FROM watchlist) AND pnl != 0
                GROUP BY address
            ) hold_data ON ts.address = hold_data.address
            WHERE ts.score >= ? AND COALESCE(tst.trades, 0) >= ? AND COALESCE(tst.win_rate, 0) * 100 >= ?
            ORDER BY w.rank
        """, (tier, window, min_score, min_trades, min_wr))

    def style_table(df):
        cols_wr   = [c for c in ["Win Rate %"] if c in df.columns]
        cols_pnl  = [c for c in ["Avg Profit / Trade ($)", "PnL ($)"] if c in df.columns]
        cols_size = [c for c in ["Avg Trade Size ($)"] if c in df.columns]
        cols_tp   = [c for c in ["Avg TP %"] if c in df.columns]
        cols_sl   = [c for c in ["Avg SL %"] if c in df.columns]
        cols_rr   = [c for c in ["Risk:Reward"] if c in df.columns]
        cols_pf   = [c for c in ["Profit Factor"] if c in df.columns]
        fmt = {
            "Score": "{:.1f}", "Win Rate %": "{:.1f}%",
            "PnL ($)": "${:,.0f}", "Avg Profit / Trade ($)": "${:,.2f}",
            "Avg Trade Size ($)": "${:,.0f}", "Avg TP %": "+{:.2f}%",
            "Avg SL %": "{:.2f}%", "Risk:Reward": "{:.2f}x",
            "Profit Factor": "{:.2f}x", "Avg Hold (hrs)": "{:.1f}h",
        }
        s = df.style
        if cols_wr:   s = s.applymap(color_wr,   subset=cols_wr)
        if cols_pnl:  s = s.applymap(color_pnl,  subset=cols_pnl)
        if cols_size: s = s.applymap(color_size,  subset=cols_size)
        if cols_tp:   s = s.applymap(color_tp,    subset=cols_tp)
        if cols_sl:   s = s.applymap(color_sl,    subset=cols_sl)
        if cols_rr:   s = s.applymap(color_rr,    subset=cols_rr)
        if cols_pf:   s = s.applymap(color_pf,    subset=cols_pf)
        return s.format({k: v for k, v in fmt.items() if k in df.columns})

    # ── Proven Elite tab ──────────────────────────────────────────────────────
    with tab_elite:
        st.markdown("**Sustained excellence across multiple time windows. Highest conviction traders.**")
        with st.expander("🔧 Filters", expanded=False):
            col_a, col_b, col_c = st.columns(3)
            with col_a: min_score_e = st.slider("Min Score", 0, 100, 0, key="e_score")
            with col_b: min_trades_e = st.number_input("Min Trades", 1, 500, 1, key="e_trades")
            with col_c: min_wr_e = st.slider("Min Win Rate %", 0, 100, 0, key="e_wr")

        df_elite = trader_table("elite", window, min_score_e, min_trades_e, min_wr_e)
        if df_elite.empty:
            st.info("No Proven Elite traders match your filters.")
        else:
            st.dataframe(style_table(df_elite), use_container_width=True, hide_index=True, height=520)
            st.caption(f"{len(df_elite)} Proven Elite traders — stats for {selected_period}")

    # ── Rising tab ────────────────────────────────────────────────────────────
    with tab_rising:
        st.markdown("**Exceptional recent performance (last 90 days). Watch closely — graduate to Elite if they sustain it.**")
        st.info("⚠️ Rising traders have strong recent stats but less proven track records. Consider following at smaller size until they establish a longer history.")

        with st.expander("🔧 Filters", expanded=False):
            col_a, col_b, col_c = st.columns(3)
            with col_a: min_score_r = st.slider("Min Score", 0, 100, 0, key="r_score")
            with col_b: min_trades_r = st.number_input("Min Trades", 1, 500, 1, key="r_trades")
            with col_c: min_wr_r = st.slider("Min Win Rate %", 0, 100, 0, key="r_wr")

        df_rising = trader_table("rising", window, min_score_r, min_trades_r, min_wr_r)
        if df_rising.empty:
            st.info("No Rising traders right now.")
        else:
            st.dataframe(style_table(df_rising), use_container_width=True, hide_index=True, height=520)
            st.caption(f"{len(df_rising)} Rising traders — stats for {selected_period}")

    st.divider()
    st.subheader("How the Score Works")
    cols = st.columns(3)
    with cols[0]:
        st.success("**Win Rate — 45%**\n\nThe most important factor. 80%+ win rate scores very high. Below 60% = not on the list at all.")
    with cols[1]:
        st.success("**Profit Factor — 35%**\n\nTotal $ won ÷ total $ lost. 2.0 = makes $2 for every $1 lost. Elite traders are 3.0+. Above 25 = likely arb, filtered out.")
    with cols[2]:
        st.info("**Consistency — 20%**\n\nWin rate checked across every time period. Their *worst* window sets this score — no one-hit wonders.")


# ══════════════════════════════════════════════════════════════════════════════
# PAGE 2 — LIVE SIGNALS
# ══════════════════════════════════════════════════════════════════════════════
elif page == "🚨  Live Signals":
    st.title("🚨 Live Trading Signals")
    st.caption("A signal fires when multiple top-ranked wallets enter the same coin in the same direction within 60 minutes.")

    # ── Market Context Bar ────────────────────────────────────────────────────
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
        from market_context import get_market_context
        mkt = get_market_context()
        score = mkt["fng_score"]
        label = mkt["fng_label"]
        btc   = mkt["btc_trend_pct"]
        mood  = mkt["mood"]

        if score is not None:
            if score <= 25:   fg_color = "#ff4b4b"
            elif score <= 45: fg_color = "#ff944b"
            elif score <= 55: fg_color = "#ffcc00"
            elif score <= 75: fg_color = "#a3d900"
            else:             fg_color = "#00d26a"

            mc1, mc2, mc3, mc4 = st.columns(4)
            mc1.metric("Fear & Greed", f"{score} — {label}")
            mc2.metric("BTC 24h", f"{btc:+.2f}%" if btc else "N/A")
            mc3.metric("Long Size Bias", f"{mkt['long_bias']}x")
            mc4.metric("Short Size Bias", f"{mkt['short_bias']}x")
            if mkt["safe_mode"]:
                st.warning(f"⚠️ Safe Mode Active — {mkt['summary']}")
            else:
                st.caption(f"Market: {mkt['summary']}")
            st.divider()
    except Exception:
        pass

    col1, col2 = st.columns([3, 1])
    with col2:
        if st.button("🔄 Scan for New Signals Now", use_container_width=True):
            with st.spinner("Scanning top wallets..."):
                try:
                    import sys
                    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
                    from signals import detect_signals
                    fired = detect_signals()
                    if fired:
                        st.success(f"{len(fired)} new signal(s) detected!")
                    else:
                        st.info("No new signals right now.")
                except Exception as e:
                    st.error(f"Error: {e}")

    st.divider()

    # Signal strength legend
    cols = st.columns(3)
    with cols[0]:
        st.markdown('<div style="background:#003d1a;padding:10px;border-radius:8px;border-left:4px solid #00d26a"><b>🟢 STRONG Signal</b><br>2+ wallets from the top 20 ranked traders entered the same position within 36 hours</div>', unsafe_allow_html=True)
    with cols[1]:
        st.markdown('<div style="background:#1a2d00;padding:10px;border-radius:8px;border-left:4px solid #a3d900"><b>🟡 MEDIUM Signal</b><br>3+ wallets from the top 50 ranked traders entered the same position within 36 hours</div>', unsafe_allow_html=True)
    with cols[2]:
        st.markdown('<div style="background:#1a1a00;padding:10px;border-radius:8px;border-left:4px solid #ffcc00"><b>⚪ WEAK Signal</b><br>5+ any watchlist wallet entered the same position within 36 hours</div>', unsafe_allow_html=True)

    st.divider()

    # ── WATCH alerts ─────────────────────────────────────────────────────────
    st.subheader("👁 Watch Alerts — Early Warning")
    st.caption("A single top-10 Elite wallet just opened this position. Not confirmed yet — but worth watching.")
    watches = query("""
        SELECT
            coin as "Coin",
            CASE direction WHEN 'B' THEN '📈 LONG' ELSE '📉 SHORT' END as "Direction",
            trigger_wallet as "Trigger Wallet",
            ROUND(avg_rank, 0) as "Wallet Rank",
            ROUND(first_entry_price, 4) as "Entry Price",
            first_entry_time as "Entered At",
            detected_at as "Alert At"
        FROM signals WHERE status = 'watch'
        ORDER BY detected_at DESC
        LIMIT 20
    """)
    if watches.empty:
        st.info("No active watch alerts.")
    else:
        for _, row in watches.iterrows():
            st.markdown(f"""
            <div style="background:#0d2233;border-left:4px solid #4b9fff;padding:12px;border-radius:8px;margin:6px 0">
                <b>👁 {row['Coin']} — {row['Direction']}</b> &nbsp;|&nbsp;
                Rank #{int(row['Wallet Rank'])} &nbsp;|&nbsp;
                Entry @ ${row['Entry Price']} &nbsp;|&nbsp;
                <span style="color:#aaa">{str(row['Entered At'])[:16]}</span>
            </div>
            """, unsafe_allow_html=True)

    st.divider()

    # Active signals
    st.subheader("Active Signals")
    active = query("""
        SELECT
            coin as "Coin",
            CASE direction WHEN 'B' THEN '📈 LONG (Buy)' ELSE '📉 SHORT (Sell)' END as "Direction",
            wallet_count as "# Top Wallets",
            ROUND(avg_rank, 0) as "Avg Wallet Rank",
            signal_strength as "Strength",
            ROUND(total_size, 2) as "Combined Size",
            ROUND(first_entry_price, 4) as "1st Entry Price",
            detected_at as "Detected At"
        FROM signals WHERE status = 'active'
        ORDER BY detected_at DESC
        LIMIT 50
    """)

    if active.empty:
        st.info("No active signals yet. Click 'Scan for New Signals' above, or make sure the live streamer is running.")
    else:
        for _, row in active.iterrows():
            strength = row["Strength"]
            cls = "signal-strong" if strength == "STRONG" else "signal-medium" if strength == "MEDIUM" else "signal-weak"
            icon = "🟢" if strength == "STRONG" else "🟡" if strength == "MEDIUM" else "⚪"
            first_px = row.get('1st Entry Price', 0)
            st.markdown(f"""
            <div class="{cls}">
                <b>{icon} {row['Coin']} — {row['Direction']}</b><br>
                <span style="color:#ccc">
                    {row['# Top Wallets']} top wallets &nbsp;|&nbsp;
                    Avg Rank: #{int(row['Avg Wallet Rank'])} &nbsp;|&nbsp;
                    1st Entry: ${first_px} &nbsp;|&nbsp;
                    {row['Detected At'][:16]}
                </span>
            </div>
            """, unsafe_allow_html=True)

    st.divider()
    st.subheader("All Signal History")
    history = query("""
        SELECT
            coin as "Coin",
            CASE direction WHEN 'B' THEN '📈 Long' ELSE '📉 Short' END as "Direction",
            wallet_count as "Wallets",
            signal_strength as "Strength",
            detected_at as "Detected At",
            status as "Status"
        FROM signals ORDER BY detected_at DESC LIMIT 200
    """)
    if not history.empty:
        st.dataframe(history, use_container_width=True, hide_index=True)


# ══════════════════════════════════════════════════════════════════════════════
# PAGE 3 — OPEN POSITIONS
# ══════════════════════════════════════════════════════════════════════════════
elif page == "📡  Open Positions":
    st.title("📡 Open Positions — Live")
    st.caption("What are the top traders holding right now? Fetches live data directly from Hyperliquid for all watchlist wallets.")

    # ── Elite Sentiment Bar ───────────────────────────────────────────────────
    st.subheader("📊 Elite Trader Sentiment")
    st.caption("Live long/short bias across all open positions of watchlist traders right now.")
    sent_col1, sent_col2 = st.columns([3, 1])
    with sent_col2:
        show_sentiment = st.button("🔄 Refresh Sentiment", use_container_width=True)

    if "sentiment_data" not in st.session_state:
        st.session_state.sentiment_data = None

    if show_sentiment:
        watchlist_df = query("SELECT address, rank FROM watchlist ORDER BY rank")
        if not watchlist_df.empty:
            with st.spinner("Fetching live positions..."):
                try:
                    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
                    from positions import fetch_all_positions
                    wl = dict(zip(watchlist_df["address"], watchlist_df["rank"]))
                    positions, _, _ = fetch_all_positions(wl)
                    st.session_state.sentiment_data = positions
                except Exception as e:
                    st.error(f"Error: {e}")

    if st.session_state.sentiment_data:
        positions_sent = st.session_state.sentiment_data
        longs  = [p for p in positions_sent if p["direction"] == "LONG"]
        shorts = [p for p in positions_sent if p["direction"] == "SHORT"]
        total  = len(longs) + len(shorts)
        if total > 0:
            long_pct  = len(longs) / total * 100
            short_pct = len(shorts) / total * 100
            long_val  = sum(p["pos_value"] for p in longs)
            short_val = sum(p["pos_value"] for p in shorts)
            avg_lev_long  = sum(p.get("leverage",1) for p in longs)  / max(len(longs),1)
            avg_lev_short = sum(p.get("leverage",1) for p in shorts) / max(len(shorts),1)

            bias = "🟢 BULLISH" if long_pct >= 60 else "🔴 BEARISH" if short_pct >= 60 else "⚪ NEUTRAL"
            sc1, sc2, sc3, sc4, sc5 = st.columns(5)
            sc1.metric("Bias", bias)
            sc2.metric("Longs", f"{len(longs)} ({long_pct:.0f}%)")
            sc3.metric("Shorts", f"{len(shorts)} ({short_pct:.0f}%)")
            sc4.metric("Long Value", f"${long_val:,.0f} | {avg_lev_long:.0f}x avg lev")
            sc5.metric("Short Value", f"${short_val:,.0f} | {avg_lev_short:.0f}x avg lev")

            # Visual bar
            bar_html = f"""
            <div style="background:#333;border-radius:8px;overflow:hidden;height:24px;margin:8px 0">
                <div style="background:#00d26a;width:{long_pct:.0f}%;height:100%;float:left;display:flex;align-items:center;justify-content:center;font-size:12px;font-weight:bold">
                    {"LONG "+str(int(long_pct))+"%" if long_pct > 15 else ""}
                </div>
                <div style="background:#ff4b4b;width:{short_pct:.0f}%;height:100%;float:left;display:flex;align-items:center;justify-content:center;font-size:12px;font-weight:bold">
                    {"SHORT "+str(int(short_pct))+"%" if short_pct > 15 else ""}
                </div>
            </div>"""
            st.markdown(bar_html, unsafe_allow_html=True)

            # Top coins by conviction (most wallets + highest leverage)
            from collections import defaultdict
            coin_data = defaultdict(lambda: {"longs":0,"shorts":0,"lev":[],"val":0})
            for p in positions_sent:
                d = coin_data[p["coin"]]
                if p["direction"] == "LONG": d["longs"] += 1
                else: d["shorts"] += 1
                d["lev"].append(p.get("leverage", 1))
                d["val"] += p["pos_value"]
            top_coins = sorted(coin_data.items(),
                               key=lambda x: x[1]["longs"]+x[1]["shorts"], reverse=True)[:8]
            if top_coins:
                st.caption("Top coins by number of open positions:")
                cols = st.columns(min(len(top_coins), 4))
                for i, (coin, d) in enumerate(top_coins[:4]):
                    avg_l = sum(d["lev"])/len(d["lev"]) if d["lev"] else 1
                    bias_c = "🟢" if d["longs"] > d["shorts"] else "🔴" if d["shorts"] > d["longs"] else "⚪"
                    cols[i].metric(f"{bias_c} {coin}",
                                   f"L:{d['longs']} S:{d['shorts']}",
                                   f"avg {avg_l:.0f}x lev")

    st.divider()

    col1, col2 = st.columns([3, 1])
    with col2:
        refresh = st.button("🔄 Fetch Live Positions", use_container_width=True, type="primary")

    if "positions_data" not in st.session_state:
        st.session_state.positions_data = None
        st.session_state.positions_accounts = None
        st.session_state.positions_ts = None

    if refresh:
        watchlist_df = query("SELECT address, rank FROM watchlist ORDER BY rank")
        if watchlist_df.empty:
            st.warning("Watchlist is empty. Run scorer.py first.")
        else:
            watchlist = dict(zip(watchlist_df["address"], watchlist_df["rank"]))
            with st.spinner(f"Fetching live positions for {len(watchlist)} traders... (~10 seconds)"):
                try:
                    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
                    from positions import fetch_all_positions, position_consensus
                    positions, accounts, ts = fetch_all_positions(watchlist)
                    st.session_state.positions_data = positions
                    st.session_state.positions_accounts = accounts
                    st.session_state.positions_ts = ts
                    st.success(f"Fetched {len(positions)} open positions across {len([a for a in accounts if a['open_positions'] > 0])} traders.")
                except Exception as e:
                    st.error(f"Error: {e}")

    if st.session_state.positions_data is not None:
        positions = st.session_state.positions_data
        accounts  = st.session_state.positions_accounts
        ts        = st.session_state.positions_ts
        st.caption(f"Last refreshed: {ts[:19].replace('T', ' ')} UTC")

        from positions import position_consensus
        consensus = position_consensus(positions)

        # ── Summary metrics ──────────────────────────────────────────────────
        total_equity   = sum(a["account_value"] for a in accounts)
        traders_active = len([a for a in accounts if a["open_positions"] > 0])
        total_unreal   = sum(p["unreal_pnl"] for p in positions)
        longs  = len([p for p in positions if p["direction"] == "LONG"])
        shorts = len([p for p in positions if p["direction"] == "SHORT"])

        c1, c2, c3, c4, c5 = st.columns(5)
        c1.metric("Traders with Open Positions", traders_active)
        c2.metric("Total Open Positions", len(positions))
        c3.metric("Unrealized PnL (All)", f"${total_unreal:+,.0f}")
        c4.metric("Longs / Shorts", f"{longs} / {shorts}")
        c5.metric("Combined Equity", f"${total_equity:,.0f}")

        st.divider()

        # ── Consensus table ──────────────────────────────────────────────────
        st.subheader("Position Consensus — Where Are Multiple Traders Piling In?")
        st.caption("Coins where 2+ watchlist traders have an open position right now, sorted by number of traders.")

        if consensus:
            import pandas as pd
            cons_df = pd.DataFrame([{
                "Coin":           c["coin"],
                "Direction":      "📈 LONG" if c["direction"] == "LONG" else "📉 SHORT",
                "# Traders":      c["traders"],
                "Avg Rank":       round(c["avg_rank"], 0),
                "Best Rank":      c["top_rank"],
                "Total Value ($)": round(c["total_value"], 0),
                "Unrealized PnL ($)": round(c["total_unreal"], 0),
            } for c in consensus if c["traders"] >= 2])

            if cons_df.empty:
                st.info("No coin has 2+ traders positioned right now.")
            else:
                def color_dir(val):
                    return "color: #00d26a" if "LONG" in val else "color: #ff4b4b"

                def color_unreal(val):
                    return "color: #00d26a" if val > 0 else "color: #ff4b4b" if val < 0 else "color: white"

                styled = cons_df.style \
                    .applymap(color_dir, subset=["Direction"]) \
                    .applymap(color_unreal, subset=["Unrealized PnL ($)"]) \
                    .format({
                        "Total Value ($)": "${:,.0f}",
                        "Unrealized PnL ($)": "${:+,.0f}",
                        "Avg Rank": "#{:.0f}",
                        "Best Rank": "#{:.0f}",
                    })
                st.dataframe(styled, use_container_width=True, hide_index=True)
        else:
            st.info("No open positions found.")

        st.divider()

        # ── All positions table ───────────────────────────────────────────────
        st.subheader("All Open Positions")
        if positions:
            import pandas as pd
            pos_df = pd.DataFrame([{
                "Rank":           p["rank"],
                "Wallet":         p["address"],
                "Coin":           p["coin"],
                "Direction":      "📈 LONG" if p["direction"] == "LONG" else "📉 SHORT",
                "Leverage":       f"{p.get('leverage',1)}x {p.get('lev_type','cross')}",
                "Size":           round(p["size"], 4),
                "Entry Price ($)": round(p["entry_px"], 4),
                "Position Value ($)": round(p["pos_value"], 0),
                "Unrealized PnL ($)": round(p["unreal_pnl"], 0),
                "Liq. Price ($)": round(p["liq_px"], 4) if p["liq_px"] else "—",
            } for p in sorted(positions, key=lambda x: x["rank"])])

            def color_unreal2(val):
                if isinstance(val, str): return ""
                return "color: #00d26a" if val > 0 else "color: #ff4b4b" if val < 0 else "color: white"

            styled2 = pos_df.style \
                .applymap(color_dir, subset=["Direction"]) \
                .applymap(color_unreal2, subset=["Unrealized PnL ($)"]) \
                .format({
                    "Position Value ($)": "${:,.0f}",
                    "Unrealized PnL ($)": "${:+,.0f}",
                    "Entry Price ($)": "${:,.4f}",
                })
            st.dataframe(styled2, use_container_width=True, hide_index=True, height=450)

        st.divider()

        # ── Account balances table ────────────────────────────────────────────
        st.subheader("Account Balances")
        if accounts:
            import pandas as pd
            acc_df = pd.DataFrame([{
                "Rank":            a["rank"],
                "Wallet":          a["address"],
                "Account Value ($)": round(a["account_value"], 0),
                "Margin Used ($)": round(a["margin_used"], 0),
                "Open Positions":  a["open_positions"],
                "Total Position ($)": round(a["total_position"], 0),
                "Withdrawable ($)": round(a["withdrawable"], 0),
            } for a in sorted(accounts, key=lambda x: x["rank"])])

            def color_acct(val):
                if val >= 100000: return "color: #00d26a; font-weight: bold"
                if val >= 10000:  return "color: #a3d900"
                if val >= 1000:   return "color: #ffcc00"
                return "color: #888"

            styled3 = acc_df.style \
                .applymap(color_acct, subset=["Account Value ($)"]) \
                .format({
                    "Account Value ($)":  "${:,.0f}",
                    "Margin Used ($)":    "${:,.0f}",
                    "Total Position ($)": "${:,.0f}",
                    "Withdrawable ($)":   "${:,.0f}",
                })
            st.dataframe(styled3, use_container_width=True, hide_index=True, height=400)

    else:
        st.info("Click **Fetch Live Positions** above to load current data. Takes about 10 seconds.")


# ══════════════════════════════════════════════════════════════════════════════
# PAGE 4 — PAPER TRADING
# ══════════════════════════════════════════════════════════════════════════════
elif page == "📈  Paper Trading":
    st.title("📈 Paper Trading")
    st.caption("Every signal opens a simulated trade. Sizes scale with conviction tier — WATCH=$10, WEAK=$50, MEDIUM/STRONG=$100+. Starting wallet: $500.")

    # ── Virtual Wallet ────────────────────────────────────────────────────────
    wallet = query("SELECT balance, peak_balance, starting_balance FROM virtual_wallet WHERE id=1")
    if not wallet.empty:
        w = wallet.iloc[0]
        bal = float(w["balance"] or 500.0)
        peak = float(w["peak_balance"] or 500.0)
        start = float(w["starting_balance"] or 500.0)
        drawdown = (peak - bal) / peak * 100 if peak > 0 else 0
        net_pnl = bal - start

        wc1, wc2, wc3, wc4 = st.columns(4)
        wc1.metric("Wallet Balance", f"${bal:,.2f}", delta=f"${net_pnl:+,.2f} since start")
        wc2.metric("Peak Balance", f"${peak:,.2f}")
        wc3.metric("Max Drawdown", f"{drawdown:.1f}%", delta_color="inverse")
        wc4.metric("Starting Balance", f"${start:,.2f}")

    # ── Equity Curve ──────────────────────────────────────────────────────────
    equity = query("SELECT balance, recorded_at FROM equity_curve ORDER BY id ASC")
    if not equity.empty:
        equity["recorded_at"] = pd.to_datetime(equity["recorded_at"], format="ISO8601")
        equity = equity.set_index("recorded_at")
        st.line_chart(equity["balance"], use_container_width=True, height=200)
        st.caption("Equity curve — wallet balance after each trade closes")
    else:
        st.info("Equity curve will appear once the first trade closes.")

    st.divider()

    # ── Trade Summary metrics ─────────────────────────────────────────────────
    summary = query("""
        SELECT
            COUNT(*) as total,
            SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
            SUM(pnl) as total_pnl,
            AVG(pnl_pct) as avg_pct
        FROM paper_trades WHERE status = 'closed'
    """)

    open_count = query_val("SELECT COUNT(*) as n FROM paper_trades WHERE status='open'")
    deployed = query_val("SELECT COALESCE(SUM(size_usd), 0) as n FROM paper_trades WHERE status='open'")

    if not summary.empty and summary.iloc[0]["total"] > 0:
        row = summary.iloc[0]
        total = int(row["total"] or 0)
        wins = int(row["wins"] or 0)
        win_rate = wins / total if total > 0 else 0
        total_pnl = row["total_pnl"] or 0
        avg_pct = row["avg_pct"] or 0

        col1, col2, col3, col4, col5, col6 = st.columns(6)
        col1.metric("Closed Trades", total)
        col2.metric("Win Rate", f"{win_rate*100:.1f}%", delta=f"{win_rate*100-50:.1f}% vs 50/50")
        col3.metric("Total Paper PnL", f"${total_pnl:+,.2f}", delta_color="normal")
        col4.metric("Avg Per Trade", f"{avg_pct:+.2f}%")
        col5.metric("Open Trades", open_count)
        col6.metric("Deployed Capital", f"${deployed:,.2f}")
    else:
        st.info("No closed paper trades yet. Signals need to fire and trades need to close first.")
        col1, col2, col3 = st.columns(3)
        col1.metric("Closed Trades", 0)
        col2.metric("Open Trades", open_count)
        col3.metric("Deployed Capital", f"${deployed:,.2f}")

    col_a, col_b = st.columns(2)
    with col_a:
        if st.button("▶️ Open Paper Trades for New Signals", use_container_width=True):
            with st.spinner("Opening trades..."):
                try:
                    from paper_trader import open_paper_trades
                    opened = open_paper_trades(get_conn())
                    st.success(f"Opened {opened} new paper trade(s)")
                except Exception as e:
                    st.error(str(e))
    with col_b:
        if st.button("🔁 Update Open Trades (Check TP/SL)", use_container_width=True):
            with st.spinner("Updating..."):
                try:
                    from paper_trader import close_paper_trades
                    closed = close_paper_trades(get_conn())
                    st.success(f"Closed {closed} trade(s)")
                except Exception as e:
                    st.error(str(e))

    st.divider()

    tab1, tab2 = st.tabs(["Open Trades", "Trade History"])

    with tab1:
        open_trades = query("""
            SELECT
                p.coin,
                p.direction,
                ROUND(p.entry_price, 6) as entry_price,
                ROUND(p.tp_pct * 100, 1) as tp_pct,
                ROUND(p.sl_pct * 100, 1) as sl_pct,
                p.size_usd,
                COALESCE(p.sim_leverage, 1.0) as sim_leverage,
                CASE
                    WHEN p.is_spot = 1 THEN 'Spot'
                    WHEN COALESCE(p.sim_leverage, 1.0) > 1.0
                        THEN ROUND(p.sim_leverage, 0) || 'x ' || COALESCE(p.lev_type, '')
                    ELSE '1x'
                END as leverage_label,
                p.opened_at,
                s.signal_strength,
                s.wallet_count
            FROM paper_trades p
            LEFT JOIN signals s ON p.signal_id = s.id
            WHERE p.status = 'open'
            ORDER BY p.opened_at DESC
        """)
        if open_trades.empty:
            st.info("No open paper trades right now.")
        else:
            # Fetch all current prices in one API call
            try:
                mids = requests.post(HL_INFO_API, json={"type": "allMids"}, timeout=5).json()
            except Exception:
                mids = {}

            def calc_unrealized(row):
                price = float(mids.get(row["coin"], 0))
                if price <= 0 or row["entry_price"] <= 0:
                    return price, None
                if row["direction"] == "A":
                    move = (price - row["entry_price"]) / row["entry_price"]
                else:
                    move = (row["entry_price"] - price) / row["entry_price"]
                pnl = row["size_usd"] * move * row["sim_leverage"]
                return round(price, 6), round(pnl, 2)

            open_trades[["Current Price", "Unrealized PnL ($)"]] = open_trades.apply(
                lambda r: calc_unrealized(r), axis=1, result_type="expand"
            )

            display = open_trades.rename(columns={
                "coin": "Coin",
                "direction": "_dir",
                "entry_price": "Entry Price",
                "tp_pct": "TP %",
                "sl_pct": "SL %",
                "size_usd": "Size ($)",
                "leverage_label": "Leverage",
                "opened_at": "Opened At",
                "signal_strength": "Signal",
                "wallet_count": "# Wallets",
            }).drop(columns=["_dir", "sim_leverage"])

            # Color unrealized PnL
            def color_pnl(val):
                if val is None: return ""
                color = "#00d26a" if val > 0 else "#ff4b4b" if val < 0 else "white"
                return f"color: {color}"

            styled = display.style.applymap(color_pnl, subset=["Unrealized PnL ($)"])
            st.dataframe(styled, use_container_width=True, hide_index=True)

    with tab2:
        closed_trades = query("""
            SELECT
                p.coin as "Coin",
                CASE p.direction WHEN 'B' THEN '📈 Long' ELSE '📉 Short' END as "Direction",
                ROUND(p.entry_price, 4) as "Entry Price",
                ROUND(p.exit_price, 4) as "Exit Price",
                ROUND(p.tp_pct * 100, 1) as "TP %",
                ROUND(p.sl_pct * 100, 1) as "SL %",
                CASE
                    WHEN p.is_spot = 1 THEN 'Spot'
                    WHEN COALESCE(p.sim_leverage, 1.0) > 1.0
                        THEN ROUND(p.sim_leverage, 0) || 'x ' || COALESCE(p.lev_type, '')
                    ELSE '1x'
                END as "Leverage",
                ROUND(p.pnl, 2) as "PnL ($)",
                ROUND(p.pnl_pct, 2) as "PnL %",
                ROUND(p.capital_pnl_pct, 2) as "Capital PnL %",
                p.opened_at as "Opened",
                p.closed_at as "Closed",
                s.signal_strength as "Signal"
            FROM paper_trades p
            LEFT JOIN signals s ON p.signal_id = s.id
            WHERE p.status = 'closed'
            ORDER BY p.closed_at DESC
        """)
        if closed_trades.empty:
            st.info("No closed trades yet.")
        else:
            def color_pnl(val):
                color = "#00d26a" if val > 0 else "#ff4b4b" if val < 0 else "white"
                return f"color: {color}"

            styled = closed_trades.style.applymap(color_pnl, subset=["PnL ($)", "PnL %", "Capital PnL %"])
            st.dataframe(styled, use_container_width=True, hide_index=True)

    st.divider()
    st.info("""
    **How paper trading works:**
    - WATCH alerts → **$10** micro observation trades
    - WEAK signals → **$50** small tracking trades
    - MEDIUM/STRONG signals → **$100–$500** dynamic sizing based on trader score + leverage conviction
    - Trades close when: **TP hit**, **SL hit**, **72h time limit**, or **Elite wallets exit the position**
    - Starting wallet: **$500** — if balance hits $0 the strategy needs rethinking
    - No real money is used — this is purely to test if the signals are profitable before live trading
    """)


# ══════════════════════════════════════════════════════════════════════════════
# PAGE 4 — TRADER DETAILS
# ══════════════════════════════════════════════════════════════════════════════
elif page == "🔍  Trader Details":
    st.title("🔍 Trader Deep Dive")
    st.caption("Select any top trader to see their full performance breakdown, trade history, and best coins.")

    wallets = query("SELECT address, rank FROM watchlist ORDER BY rank")
    if wallets.empty:
        st.warning("Watchlist is empty. Run scorer.py first.")
    else:
        options = [f"#{row['rank']}  {row['address']}" for _, row in wallets.iterrows()]
        selected = st.selectbox("Choose a trader", options)
        address = selected.split("  ")[1]

        # Score summary
        score_row = query("SELECT * FROM trader_scores WHERE address=?", (address,))
        if not score_row.empty:
            r = score_row.iloc[0]
            st.subheader(f"Trader: `{address}`")

            col1, col2, col3, col4 = st.columns(4)
            col1.metric("Overall Score", f"{r['score']:.1f} / 100")
            col2.metric("Leaderboard Rank", f"#{int(r['rank'])}")
            col3.metric("6-Month Win Rate", f"{r['win_rate_6mo']*100:.1f}%")
            col4.metric("6-Month PnL", f"${r['pnl_6mo']:+,.0f}")

            col5, col6, col7, col8 = st.columns(4)
            avg_tp  = r.get('avg_tp_pct') or 0.0
            avg_sl  = r.get('avg_sl_pct') or 0.0
            rr      = r.get('risk_reward') or 0.0
            ts      = r.get('avg_trade_size_usd') or 0.0
            col5.metric("Avg Take Profit", f"+{avg_tp:.2f}%")
            col6.metric("Avg Stop Loss", f"{avg_sl:.2f}%")
            col7.metric("Risk : Reward", f"{rr:.2f}x")
            col8.metric("Avg Trade Size", f"${ts:,.0f}")

            st.divider()

        # Time window breakdown
        st.subheader("Performance by Time Period")
        stats = query("""
            SELECT
                CASE window
                    WHEN '30d' THEN 'Last 30 Days'
                    WHEN '90d' THEN 'Last 3 Months'
                    WHEN '180d' THEN 'Last 6 Months'
                    WHEN '365d' THEN 'Last 12 Months'
                    WHEN 'all' THEN 'All Time'
                END as "Period",
                trades as "# Trades",
                ROUND(win_rate * 100, 1) as "Win Rate %",
                ROUND(total_pnl, 0) as "Total PnL ($)",
                ROUND(avg_pnl_per_trade, 2) as "Avg PnL Per Trade ($)",
                best_coin as "Best Coin"
            FROM trader_stats WHERE address=?
            ORDER BY CASE window WHEN '30d' THEN 1 WHEN '90d' THEN 2 WHEN '180d' THEN 3 WHEN '365d' THEN 4 ELSE 5 END
        """, (address,))

        if not stats.empty:
            def color_row(row):
                styles = [""] * len(row)
                wr_idx = stats.columns.get_loc("Win Rate %")
                pnl_idx = stats.columns.get_loc("Total PnL ($)")
                styles[wr_idx] = "color: #00d26a" if row["Win Rate %"] >= 60 else "color: #ffcc00" if row["Win Rate %"] >= 50 else "color: #ff4b4b"
                styles[pnl_idx] = "color: #00d26a" if row["Total PnL ($)"] > 0 else "color: #ff4b4b"
                return styles

            st.dataframe(
                stats.style.apply(color_row, axis=1).format({
                    "Win Rate %": "{:.1f}%",
                    "Total PnL ($)": "${:,.0f}",
                    "Avg PnL Per Trade ($)": "${:,.2f}",
                }),
                use_container_width=True, hide_index=True
            )

        st.divider()
        st.subheader("Recent Trades")
        trades = query("""
            SELECT
                coin as "Coin",
                CASE side WHEN 'B' THEN '📈 Long' ELSE '📉 Short' END as "Side",
                ROUND(size, 4) as "Size",
                ROUND(entry_price, 4) as "Price",
                ROUND(pnl, 2) as "PnL ($)",
                open_time as "Time"
            FROM trades WHERE address=?
            ORDER BY open_time DESC LIMIT 100
        """, (address,))

        if trades.empty:
            st.info("No trade records for this wallet.")
        else:
            def color_pnl(val):
                color = "#00d26a" if val > 0 else "#ff4b4b" if val < 0 else "white"
                return f"color: {color}"

            st.dataframe(
                trades.style.applymap(color_pnl, subset=["PnL ($)"]),
                use_container_width=True, hide_index=True, height=400
            )


# ══════════════════════════════════════════════════════════════════════════════
# PAGE 5 — LEARNER
# ══════════════════════════════════════════════════════════════════════════════
elif page == "🧠  Learner":
    st.title("🧠 What the Bot Has Learned")
    st.caption("The bot analyzes its own closed trades and automatically adjusts filters to improve over time. Every change is logged here.")

    # Current learned thresholds
    thresholds = query("""
        SELECT pattern,
               ROUND(win_rate*100,1) as "Win Rate %",
               trades_evaluated as "Trades",
               ROUND(rsi_long_max,1) as "RSI Long Max",
               ROUND(rsi_short_min,1) as "RSI Short Min",
               ROUND(min_volume_ratio,2) as "Min Volume",
               ROUND(min_chart_score,1) as "Min Score",
               ROUND(size_mult,2) as "Size Mult",
               CASE enabled WHEN 1 THEN 'Active' ELSE 'Paused' END as "Status",
               last_updated as "Last Updated"
        FROM learned_thresholds
        WHERE trades_evaluated >= 5
        ORDER BY win_rate DESC
    """)

    if thresholds.empty:
        st.info("No patterns learned yet — needs at least 10 closed trades per coin/direction. Check back after the bot has been running for a few hours.")
    else:
        st.subheader(f"{len(thresholds)} Learned Pattern(s)")
        def color_wr(val):
            if isinstance(val, float):
                if val >= 60: return "color: #00d26a"
                if val <= 38: return "color: #ff4b4b"
            return ""
        styled = thresholds.style.applymap(color_wr, subset=["Win Rate %"])
        st.dataframe(styled, use_container_width=True, hide_index=True)

    st.divider()

    # Recent learning changes
    st.subheader("Recent Adjustments")
    changes = query("""
        SELECT logged_at as "Time", pattern as "Pattern", metric as "What Changed",
               ROUND(old_value,2) as "Was", ROUND(new_value,2) as "Now",
               ROUND(win_rate*100,1) as "Win Rate %", trades as "Trades", reason as "Reason"
        FROM learner_log ORDER BY id DESC LIMIT 30
    """)
    if changes.empty:
        st.info("No adjustments made yet.")
    else:
        st.dataframe(changes, use_container_width=True, hide_index=True)

    st.divider()

    if st.button("▶️ Run Learner Now"):
        with st.spinner("Analyzing patterns..."):
            try:
                from learner import run_learner as _rl
                from db import get_connection as _gc
                _conn = _gc()
                updated = _rl(_conn)
                _conn.close()
                st.success(f"Learner ran — {updated} pattern(s) evaluated")
                st.rerun()
            except Exception as e:
                st.error(str(e))

    st.divider()
    st.subheader("How it works")
    st.markdown("""
- Runs every **~12 minutes** automatically inside the autopilot
- Looks at the last **30 trades** per coin+direction (rolling window — adapts to market shifts)
- Needs at least **10 trades** before making any changes
- **Win rate below 38%** → tightens filters (raises RSI bar, requires better chart setup, reduces size)
- **Win rate above 62%** → loosens filters (accepts more trades, increases size)
- **No trades for 48 hours** → auto-loosens slightly so the bot doesn't get paralyzed
- Maximum adjustment per cycle: **7 units** — never jumps wildly
- Every change is logged above with the exact reason
    """)


# ══════════════════════════════════════════════════════════════════════════════
# PAGE 6 — CHART SCANNER
# ══════════════════════════════════════════════════════════════════════════════
elif page == "📊  Chart Scanner":
    st.title("📊 Chart Scanner")
    st.caption("Technical signals from RSI, MACD, Bollinger Bands, and volume. Independent of wallet signals — combines into hybrid trades when both agree.")

    # ── Health banner ─────────────────────────────────────────────────────────
    try:
        last_signal_row = query("SELECT MAX(signal_time) as t FROM chart_signals")
        if not last_signal_row.empty and last_signal_row.iloc[0]["t"]:
            last_t = pd.to_datetime(last_signal_row.iloc[0]["t"], utc=True)
            now_utc = pd.Timestamp.now(tz="UTC")
            hours_ago = (now_utc - last_t).total_seconds() / 3600
            if hours_ago > 6:
                st.error(f"⚠️ Scanner silent — last signal was {hours_ago:.1f}h ago. Is chart_scanner.py running?")
            elif hours_ago > 2:
                st.warning(f"🟡 Last signal: {hours_ago:.1f}h ago")
            else:
                st.success(f"🟢 Scanner active — last signal {hours_ago:.1f}h ago")
        else:
            st.info("No chart signals recorded yet — chart_scanner.py needs to run first.")
    except Exception:
        st.info("chart_signals table not yet created — will appear after next pipeline run.")

    # ── Top-line metrics ──────────────────────────────────────────────────────
    try:
        m1, m2, m3, m4 = st.columns(4)
        with m1:
            n24h = query_val("SELECT COUNT(*) FROM chart_signals WHERE signal_time >= datetime('now','-1 day')")
            st.metric("Signals (24h)", n24h)
        with m2:
            n7d = query_val("SELECT COUNT(*) FROM chart_signals WHERE signal_time >= datetime('now','-7 days')")
            st.metric("Signals (7d)", n7d)
        with m3:
            wr_fast = query_val("""
                SELECT ROUND(AVG(CASE WHEN outcome_1h > 0 THEN 1.0 ELSE 0.0 END)*100, 1)
                FROM chart_signals
                WHERE scan_type='fast' AND outcome_1h IS NOT NULL
                  AND signal_time >= datetime('now','-7 days')
            """, default=None)
            st.metric("Fast Scan 1h WR", f"{wr_fast:.1f}%" if wr_fast is not None else "—")
        with m4:
            wr_full = query_val("""
                SELECT ROUND(AVG(CASE WHEN outcome_1h > 0 THEN 1.0 ELSE 0.0 END)*100, 1)
                FROM chart_signals
                WHERE scan_type='full' AND outcome_1h IS NOT NULL
                  AND signal_time >= datetime('now','-7 days')
            """, default=None)
            st.metric("Full Scan 1h WR", f"{wr_full:.1f}%" if wr_full is not None else "—")
    except Exception:
        pass

    st.divider()

    # ── Learned thresholds ────────────────────────────────────────────────────
    st.subheader("🧠 Adaptive Thresholds")
    st.caption("The learner adjusts these automatically based on chart signal outcomes.")
    try:
        chart_thresh = query("""
            SELECT
                CASE pattern
                    WHEN 'chart_fast' THEN 'Fast Scan'
                    WHEN 'chart_full' THEN 'Full Scan'
                    ELSE pattern
                END as "Scan Type",
                ROUND(min_chart_score, 1) as "Min Score",
                ROUND(win_rate*100, 1) as "Win Rate %",
                trades_evaluated as "Signals Evaluated",
                CASE enabled WHEN 1 THEN 'Active' ELSE 'Paused' END as "Status",
                last_updated as "Last Updated"
            FROM learned_thresholds
            WHERE pattern IN ('chart_fast', 'chart_full')
            ORDER BY pattern
        """)
        if chart_thresh.empty:
            st.info("No chart thresholds learned yet — defaults in use (Fast: 75, Full: 70).")
        else:
            def color_chart_wr(val):
                if isinstance(val, float):
                    if val >= 55: return "color: #00d26a"
                    if val >= 45: return "color: #ffcc00"
                    return "color: #ff4b4b"
                return ""
            styled_thresh = chart_thresh.style.applymap(color_chart_wr, subset=["Win Rate %"])
            st.dataframe(styled_thresh, use_container_width=True, hide_index=True)
    except Exception:
        st.info("Threshold table not available yet.")

    st.divider()

    # ── Win rate by outcome window ────────────────────────────────────────────
    st.subheader("Win Rates by Outcome Window")
    try:
        wr_table = query("""
            SELECT
                scan_type as "Scan Type",
                COUNT(*) as "Signals",
                ROUND(AVG(CASE WHEN outcome_1h > 0 THEN 1.0 ELSE 0.0 END)*100, 1) as "1h WR %",
                ROUND(AVG(CASE WHEN outcome_4h > 0 THEN 1.0 ELSE 0.0 END)*100, 1) as "4h WR %",
                ROUND(AVG(CASE WHEN outcome_24h > 0 THEN 1.0 ELSE 0.0 END)*100, 1) as "24h WR %"
            FROM chart_signals
            WHERE outcome_1h IS NOT NULL
              AND signal_time >= datetime('now','-7 days')
            GROUP BY scan_type
        """)
        if wr_table.empty:
            st.info("No outcome data yet — signals need 1h+ to record outcomes.")
        else:
            def color_wr_pct(val):
                if not isinstance(val, float): return ""
                if val >= 55: return "color: #00d26a"
                if val >= 45: return "color: #ffcc00"
                return "color: #ff4b4b"
            st.dataframe(
                wr_table.style.applymap(color_wr_pct, subset=["1h WR %", "4h WR %", "24h WR %"]),
                use_container_width=True, hide_index=True
            )
    except Exception:
        pass

    # ── Score distribution ────────────────────────────────────────────────────
    try:
        score_dist = query("""
            SELECT
                CASE
                    WHEN score >= 85 THEN '85-100 (Excellent)'
                    WHEN score >= 75 THEN '75-84 (Good)'
                    WHEN score >= 65 THEN '65-74 (Marginal)'
                    ELSE '<65 (Filtered)'
                END as "Score Range",
                COUNT(*) as "Signals",
                ROUND(AVG(CASE WHEN outcome_1h > 0 THEN 1.0 ELSE 0.0 END)*100, 1) as "1h WR %"
            FROM chart_signals
            WHERE signal_time >= datetime('now','-7 days')
            GROUP BY 1
            ORDER BY MIN(score) DESC
        """)
        if not score_dist.empty and score_dist["Signals"].sum() > 0:
            st.subheader("Performance by Score Range (7d)")
            st.dataframe(score_dist, use_container_width=True, hide_index=True)
    except Exception:
        pass

    st.divider()

    # ── Recent signals feed ───────────────────────────────────────────────────
    st.subheader("Recent Signals")
    try:
        recent_sigs = query("""
            SELECT
                signal_time as "Time",
                coin as "Coin",
                CASE direction WHEN 'B' THEN '📈 Long' ELSE '📉 Short' END as "Dir",
                scan_type as "Type",
                ROUND(score, 1) as "Score",
                align_count as "Aligned",
                CASE
                    WHEN outcome_1h IS NULL THEN '⏳ Pending'
                    WHEN outcome_1h > 0 THEN '✅ Win'
                    ELSE '❌ Loss'
                END as "1h Result",
                ROUND(outcome_1h * 100, 2) as "1h Move %",
                ROUND(outcome_4h * 100, 2) as "4h Move %",
                ROUND(outcome_24h * 100, 2) as "24h Move %"
            FROM chart_signals
            ORDER BY signal_time DESC
            LIMIT 100
        """)
        if recent_sigs.empty:
            st.info("No signals recorded yet.")
        else:
            def color_result(val):
                if "Win" in str(val): return "color: #00d26a"
                if "Loss" in str(val): return "color: #ff4b4b"
                return "color: #888"

            def color_move(val):
                if not isinstance(val, float): return ""
                return "color: #00d26a" if val > 0 else "color: #ff4b4b" if val < 0 else ""

            def color_score(val):
                if not isinstance(val, float): return ""
                if val >= 85: return "color: #00d26a; font-weight:bold"
                if val >= 75: return "color: #a3d900"
                return "color: #ffcc00"

            styled_sigs = recent_sigs.style \
                .applymap(color_result, subset=["1h Result"]) \
                .applymap(color_move, subset=["1h Move %", "4h Move %", "24h Move %"]) \
                .applymap(color_score, subset=["Score"]) \
                .format({
                    "1h Move %": "{:+.2f}%",
                    "4h Move %": "{:+.2f}%",
                    "24h Move %": "{:+.2f}%",
                }, na_rep="—")
            st.dataframe(styled_sigs, use_container_width=True, hide_index=True, height=480)
            st.caption(f"Showing last 100 chart signals")
    except Exception as e:
        st.info(f"Signal table not available yet ({e})")

    st.divider()
    st.subheader("How Chart Signals Work")
    st.markdown("""
- **Fast scan** runs every ~5 min — RSI extremes + volume spike. Score threshold adapts (default 75).
- **Full scan** runs every ~30 min — all indicators (RSI, MACD, Bollinger, volume). Default threshold 70.
- **Align count** — how many independent indicators agree. Requires ≥2.
- **Hybrid trades** — when a chart signal and a wallet signal agree within 30 minutes, size doubles and TP is raised 20%.
- **Learner feedback** — 1h outcomes feed back into adaptive thresholds every 4 hours.
- **Funding headwind** — signals are skipped if funding rate opposes the direction.
    """)


# ══════════════════════════════════════════════════════════════════════════════
# PAGE 7 — AUDIT
# ══════════════════════════════════════════════════════════════════════════════
elif page == "🩺  Audit":
    st.title("🩺 System Audit")
    st.caption("Runs every ~5 minutes automatically. Auto-fixes safe housekeeping issues. Alerts flag anything that needs human review.")

    # Latest status banner
    latest = query("SELECT status, fixes_applied, alerts, summary, run_at FROM audit_log ORDER BY id DESC LIMIT 1")
    if not latest.empty:
        ar = latest.iloc[0]
        _s = ar["status"]
        if _s == "green":
            st.success(f"🟢 Last audit passed — {ar['run_at'][:16].replace('T',' ')}")
        elif _s == "yellow":
            st.warning(f"🟡 Last audit applied {ar['fixes_applied']} fix(es) — {ar['run_at'][:16].replace('T',' ')}")
        else:
            st.error(f"🔴 Last audit found {ar['alerts']} alert(s) requiring attention — {ar['run_at'][:16].replace('T',' ')}")
        st.caption(ar["summary"])
    else:
        st.info("No audit has run yet — it runs automatically every ~5 minutes inside the autopilot.")

    if st.button("▶️ Run Audit Now", use_container_width=False):
        with st.spinner("Running audit..."):
            try:
                sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
                from audit import run_audit
                from db import get_connection as _gc
                _conn = _gc()
                _status, _fixes, _alerts = run_audit(_conn)
                _conn.close()
                if _status == "green":
                    st.success("All checks passed — nothing to fix.")
                elif _status == "yellow":
                    st.warning(f"Fixed {len(_fixes)} issue(s):")
                    for f in _fixes:
                        st.write(f"  • {f}")
                else:
                    st.error(f"{len(_alerts)} alert(s) found:")
                    for a in _alerts:
                        st.write(f"  ⚠️ {a}")
                    if _fixes:
                        st.write(f"Also applied {len(_fixes)} auto-fix(es).")
                st.rerun()
            except Exception as e:
                st.error(str(e))

    st.divider()

    # Audit history table
    st.subheader("Audit History")
    history = query("""
        SELECT
            run_at as "Time",
            UPPER(status) as "Status",
            fixes_applied as "Fixes Applied",
            alerts as "Alerts",
            summary as "Summary"
        FROM audit_log ORDER BY id DESC LIMIT 50
    """)
    if history.empty:
        st.info("No audit history yet.")
    else:
        def color_status(val):
            if val == "GREEN":  return "color: #00d26a"
            if val == "YELLOW": return "color: #ffcc00"
            if val == "RED":    return "color: #ff4b4b"
            return ""
        styled = history.style.applymap(color_status, subset=["Status"])
        st.dataframe(styled, use_container_width=True, hide_index=True)

    st.divider()

    # What each check does — plain English for the user
    st.subheader("What the audit checks")
    st.markdown("""
**Auto-fixed automatically:**
- **Stuck open trades** — any trade open longer than 72 hours gets closed at today's price so it doesn't sit there forever
- **Wallet balance drift** — if the wallet math doesn't add up after a crash or restart, it recalculates the correct balance from the actual trade records
- **Duplicate trades** — if the same signal accidentally opened 2+ identical trades, extras are cancelled and the money is returned to the wallet
- **Expired signals** — signals older than 8 hours that are still marked "active" get expired so no new trades open from them

**Flagged for your review (never silently changed):**
- **Exit price accuracy** — compares our recorded exit price against real Hyperliquid candle data. If we closed a trade at a price that never actually existed in the market, you'll know exactly which trade and by how much
- **Error spikes** — if the autopilot throws 5+ errors in 30 minutes, you get a red alert with the details
    """)


# ══════════════════════════════════════════════════════════════════════════════
# PAGE 6 — SETTINGS
# ══════════════════════════════════════════════════════════════════════════════
elif page == "⚙️  Settings":
    st.title("⚙️ Settings & System Status")

    st.subheader("Database Status")
    stats = {
        "Traders": query_val("SELECT COUNT(*) as n FROM traders"),
        "Trades": query_val("SELECT COUNT(*) as n FROM trades"),
        "Scored traders": query_val("SELECT COUNT(*) as n FROM trader_scores WHERE score > 0"),
        "Watchlist size": query_val("SELECT COUNT(*) as n FROM watchlist"),
        "Signals fired": query_val("SELECT COUNT(*) as n FROM signals"),
        "Paper trades": query_val("SELECT COUNT(*) as n FROM paper_trades"),
    }
    for k, v in stats.items():
        st.metric(k, f"{v:,}")

    last_refresh = query_val(
        "SELECT MAX(last_updated) FROM traders", default=None
    )
    last_deep = query_val(
        "SELECT MAX(deep_fetched_at) FROM traders", default=None
    )
    if last_refresh:
        st.caption(f"Last data update: {str(last_refresh)[:19].replace('T',' ')} UTC"
                   + (f"  |  Last deep fetch: {str(last_deep)[:19].replace('T',' ')} UTC" if last_deep else ""))

    st.divider()
    st.subheader("How to Run Everything")
    st.code("""
# 1. Fetch all trader history (run once, ~5 min)
cd scripts
/usr/bin/python3 fetcher.py

# 2. Discover new traders from Coinversaa's 710K+ wallet database (~2 min)
/usr/bin/python3 discover_coinversaa.py

# 3. Score and rank all traders (~2 min)
/usr/bin/python3 scorer.py

# 4. Run the live trade streamer (keep running in background)
/usr/bin/python3 streamer.py

# 5. Scan for signals manually
/usr/bin/python3 signals.py

# 6. Update paper trades (check TP/SL)
/usr/bin/python3 paper_trader.py

# 7. Weekly refresh — leaderboard + Coinversaa discovery + re-score (replaces steps 1-3)
/usr/bin/python3 refresh.py

# 8. Launch this dashboard
export PATH="$PATH:/Users/lohen/Library/Python/3.9/bin"
streamlit run dashboard/app.py
    """, language="bash")

    st.divider()
    st.subheader("Signal Settings")
    st.info("""
    Current signal settings (edit `scripts/signals.py` to change):
    - **Lookback window:** 36 hours
    - **STRONG signal:** 2+ wallets from top 20 ranked traders, OR 10+ any watchlist wallet
    - **MEDIUM signal:** 3+ wallets from top 50 ranked traders
    - **WEAK signal:** 5+ any watchlist wallet
    """)

    st.subheader("Paper Trading Settings")
    st.info("""
    Current paper trade settings (edit `scripts/paper_trader.py` to change):
    - **Trade size:** $1,000 per signal
    - **Take profit:** +10%
    - **Stop loss:** -5%
    - **Max hold time:** 24 hours
    """)
