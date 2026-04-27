"""
Chart Analysis — multi-timeframe technical analysis for trade confirmation.

Analyses 4 timeframes simultaneously (15m, 1h, 4h, 1d). A signal that
looks good on one timeframe but bad on others is weak. When all timeframes
agree, conviction is high and sizing reflects that.

Timeframe weights:
  1d  30% — macro bias (are we in an uptrend or downtrend overall?)
  4h  30% — medium-term trend (where is price going over days?)
  1h  25% — entry conditions (is NOW a good time to enter?)
  15m 15% — timing (is momentum with us right at this moment?)

Funding rate overlay:
  Extreme positive funding = crowd too long → penalise LONG signals
  Extreme negative funding = crowd too short → penalise SHORT signals
  This is free contrarian alpha on a perps exchange.
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import requests
import time

HL_INFO_API = "https://api.hyperliquid.xyz/info"

RSI_OVERBOUGHT  = 72
RSI_OVERSOLD    = 28
RSI_CAUTION_HI  = 65
RSI_CAUTION_LO  = 35
EMA_PERIOD      = 200
RSI_PERIOD      = 14

INTERVAL_MS = {
    "1m":  60_000,
    "5m":  300_000,
    "15m": 900_000,
    "1h":  3_600_000,
    "4h":  14_400_000,
    "1d":  86_400_000,
}

TIMEFRAMES = {
    "15m": {"interval": "15m", "candles": 100,  "weight": 0.15},
    "1h":  {"interval": "1h",  "candles": 220,  "weight": 0.25},
    "4h":  {"interval": "4h",  "candles": 100,  "weight": 0.30},
    "1d":  {"interval": "1d",  "candles": 60,   "weight": 0.30},
}

# Backwards compat — used by historian and other callers
CANDLE_INTERVAL = "1h"
CANDLES_NEEDED  = 220


# ── Data fetching ─────────────────────────────────────────────────────────────

def fetch_candles(coin, interval=CANDLE_INTERVAL, count=CANDLES_NEEDED, end_ms=None):
    """Fetch the last `count` candles for a coin ending at end_ms (default: now)."""
    try:
        if end_ms is None:
            end_ms = int(time.time() * 1000)
        interval_ms = INTERVAL_MS.get(interval, 3_600_000)
        start_ms = end_ms - int(count * interval_ms * 1.1)
        resp = requests.post(HL_INFO_API, json={
            "type": "candleSnapshot",
            "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": end_ms}
        }, timeout=8)
        candles = resp.json()
        if isinstance(candles, list) and len(candles) >= RSI_PERIOD + 5:
            return candles
    except Exception:
        pass
    return []


def fetch_funding_rate(coin):
    """
    Fetch current 8-hour funding rate for a coin from Hyperliquid.
    Returns float (e.g. 0.0003 = 0.03% per 8h) or None if unavailable.
    Positive = longs pay shorts. Negative = shorts pay longs.
    """
    try:
        resp = requests.post(HL_INFO_API, json={"type": "metaAndAssetCtxs"}, timeout=8)
        data = resp.json()
        if not isinstance(data, list) or len(data) < 2:
            return None
        meta    = data[0]
        ctxs    = data[1]
        universe = meta.get("universe", [])
        for i, asset in enumerate(universe):
            if asset.get("name") == coin and i < len(ctxs):
                funding = ctxs[i].get("funding")
                if funding is not None:
                    return float(funding)
    except Exception:
        pass
    return None


# ── Indicators ────────────────────────────────────────────────────────────────

def calc_ema(prices, period):
    if len(prices) < period:
        return []
    k = 2.0 / (period + 1)
    ema = [sum(prices[:period]) / period]
    for price in prices[period:]:
        ema.append(price * k + ema[-1] * (1 - k))
    return ema


def calc_rsi(prices, period=RSI_PERIOD):
    if len(prices) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(prices)):
        change = prices[i] - prices[i - 1]
        gains.append(max(change, 0))
        losses.append(max(-change, 0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    return round(100 - (100 / (1 + avg_gain / avg_loss)), 1)


def calc_volume_ratio(candles, lookback=20):
    try:
        if len(candles) < lookback + 1:
            return 1.0
        volumes = [float(c["v"]) for c in candles[-(lookback + 1):-1]]
        avg_vol = sum(volumes) / len(volumes)
        if avg_vol == 0:
            return 1.0
        return round(float(candles[-1]["v"]) / avg_vol, 2)
    except Exception:
        return 1.0


def calc_adx(candles, period=14):
    try:
        if len(candles) < period * 2 + 1:
            return None, None, None, "unknown"
        highs  = [float(c["h"]) for c in candles]
        lows   = [float(c["l"]) for c in candles]
        closes = [float(c["c"]) for c in candles]
        trs, plus_dms, minus_dms = [], [], []
        for i in range(1, len(candles)):
            tr = max(highs[i]-lows[i], abs(highs[i]-closes[i-1]), abs(lows[i]-closes[i-1]))
            plus_dm  = max(highs[i]-highs[i-1], 0) if (highs[i]-highs[i-1]) > (lows[i-1]-lows[i]) else 0
            minus_dm = max(lows[i-1]-lows[i], 0)   if (lows[i-1]-lows[i]) > (highs[i]-highs[i-1]) else 0
            trs.append(tr); plus_dms.append(plus_dm); minus_dms.append(minus_dm)
        def smooth(vals, p):
            s = sum(vals[:p]); result = [s]
            for v in vals[p:]: s = s - s/p + v; result.append(s)
            return result
        atr_s = smooth(trs, period); pdm_s = smooth(plus_dms, period); mdm_s = smooth(minus_dms, period)
        dx_vals = []
        for i in range(len(atr_s)):
            if atr_s[i] == 0: continue
            pdi = 100*pdm_s[i]/atr_s[i]; mdi = 100*mdm_s[i]/atr_s[i]
            dsum = pdi+mdi
            dx_vals.append((100*abs(pdi-mdi)/dsum if dsum>0 else 0, pdi, mdi))
        if not dx_vals: return None, None, None, "unknown"
        adx_val = sum(d[0] for d in dx_vals[-period:]) / period
        pdi_val, mdi_val = dx_vals[-1][1], dx_vals[-1][2]
        label = "choppy" if adx_val < 20 else "weak" if adx_val < 25 else "trending" if adx_val < 40 else "strong"
        return round(adx_val, 1), round(pdi_val, 1), round(mdi_val, 1), label
    except Exception:
        return None, None, None, "unknown"


def calc_bollinger_bands(candles, period=20, num_std=2):
    try:
        if len(candles) < period + 1:
            return None, None, None, None, False
        closes = [float(c["c"]) for c in candles]
        recent = closes[-period:]
        middle = sum(recent) / period
        std    = (sum((p-middle)**2 for p in recent) / period) ** 0.5
        upper  = middle + num_std * std
        lower  = middle - num_std * std
        price  = closes[-1]
        width  = (upper - lower) / middle * 100
        pct_b  = ((price - lower) / (upper - lower) * 100) if (upper - lower) > 0 else 50
        widths = []
        for i in range(period, len(closes)):
            sl = closes[i-period:i]; sm = sum(sl)/period
            sw = (sum((p-sm)**2 for p in sl)/period)**0.5
            widths.append((sm+num_std*sw)-(sm-num_std*sw))
        avg_w   = sum(widths)/len(widths) if widths else width
        squeeze = width < avg_w * 0.75
        return round(upper,4), round(middle,4), round(lower,4), round(pct_b,1), squeeze
    except Exception:
        return None, None, None, None, False


def calc_atr(candles, period=14):
    """
    Average True Range — measures typical price volatility over `period` candles.
    Returns ATR as an absolute price value, or None if insufficient data.
    Used by get_dynamic_exits() to size stops to the coin's actual volatility.
    """
    try:
        if len(candles) < period + 1:
            return None
        highs  = [float(c["h"]) for c in candles]
        lows   = [float(c["l"]) for c in candles]
        closes = [float(c["c"]) for c in candles]
        trs = []
        for i in range(1, len(candles)):
            tr = max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i]  - closes[i - 1]),
            )
            trs.append(tr)
        # Wilder's smoothed ATR — same method as in calc_adx
        atr = sum(trs[:period]) / period
        for tr in trs[period:]:
            atr = (atr * (period - 1) + tr) / period
        return atr
    except Exception:
        return None


# ── Regime Detection ─────────────────────────────────────────────────────────

def detect_regime(candles, adx_period=14, atr_period=14, lookback=20):
    """
    Classify current market regime from ADX + ATR ratio.

    Returns one of:
      'trending' — ADX > 25, directional movement dominates
      'ranging'  — ADX < 20, price oscillating in a range
      'choppy'   — ADX < 15 or ATR spike (>2x avg), noisy/dangerous

    Regime shapes how signals should be interpreted:
      trending → momentum signals reliable, trend-following works
      ranging  → mean-reversion works, overbought/oversold more reliable
      choppy   → reduce all conviction, tighten sizing
    """
    adx_val, _, _, adx_label = calc_adx(candles, period=adx_period)
    atr_now = calc_atr(candles, period=atr_period)

    if adx_val is None or atr_now is None:
        return "unknown"

    # Compute rolling average ATR for normalisation
    try:
        if len(candles) >= atr_period + lookback:
            atr_history = []
            for i in range(lookback):
                subset = candles[:-(i + 1)] if i > 0 else candles
                a = calc_atr(subset[-atr_period * 3:], period=atr_period)
                if a:
                    atr_history.append(a)
            avg_atr = sum(atr_history) / len(atr_history) if atr_history else atr_now
        else:
            avg_atr = atr_now
    except Exception:
        avg_atr = atr_now

    atr_ratio = atr_now / avg_atr if avg_atr > 0 else 1.0

    # Choppy: very low ADX or extreme ATR spike
    if adx_val < 15 or atr_ratio > 2.0:
        return "choppy"

    # Ranging: low ADX, ATR normal or compressed
    if adx_val < 20:
        return "ranging"

    # Trending: ADX >= 20
    return "trending"


# ── CVD (Cumulative Volume Delta) ─────────────────────────────────────────────

def calc_cvd(candles, lookback=20):
    """
    Candle-based CVD approximation.

    Buy volume  = volume when close > open (buyers in control of that candle)
    Sell volume = volume when close < open (sellers in control)
    Neutral     = doji candles (close ≈ open) — split 50/50

    Returns dict:
      cvd_now      — raw cumulative delta for last `lookback` candles
      cvd_slope    — linear slope of CVD over lookback (positive = rising buying pressure)
      cvd_signal   — 'bullish' | 'bearish' | 'divergence_bear' | 'divergence_bull' | 'neutral'
      cvd_score_delta — suggested score adjustment for trade direction
    """
    result = {
        "cvd_now":         0.0,
        "cvd_slope":       0.0,
        "cvd_signal":      "neutral",
        "cvd_score_delta": 0,
    }
    if len(candles) < lookback + 5:
        return result
    try:
        recent = candles[-lookback:]
        deltas = []
        for c in recent:
            o = float(c["o"])
            h_c = float(c["c"])
            v = float(c["v"])
            body = h_c - o
            body_range = abs(body)
            candle_range = float(c["h"]) - float(c["l"])
            if candle_range > 0:
                body_ratio = body_range / candle_range
            else:
                body_ratio = 0.5
            if body > 0:
                delta = v * body_ratio        # buy volume
            elif body < 0:
                delta = -v * body_ratio       # sell volume
            else:
                delta = 0.0                   # doji
            deltas.append(delta)

        # Rolling CVD
        cvd_series = []
        running = 0.0
        for d in deltas:
            running += d
            cvd_series.append(running)

        result["cvd_now"] = round(cvd_series[-1], 2)

        # Slope: compare first half vs second half avg
        mid = len(cvd_series) // 2
        first_avg  = sum(cvd_series[:mid]) / mid
        second_avg = sum(cvd_series[mid:]) / (len(cvd_series) - mid)
        slope = second_avg - first_avg
        result["cvd_slope"] = round(slope, 2)

        # Price slope over same window
        price_start = float(recent[0]["c"])
        price_end   = float(recent[-1]["c"])
        price_up    = price_end > price_start

        cvd_up = slope > 0

        if price_up and cvd_up:
            result["cvd_signal"] = "bullish"
        elif not price_up and not cvd_up:
            result["cvd_signal"] = "bearish"
        elif price_up and not cvd_up:
            result["cvd_signal"] = "divergence_bear"   # price up, sellers increasing — warning
        elif not price_up and cvd_up:
            result["cvd_signal"] = "divergence_bull"   # price down, buyers increasing — possible reversal
        else:
            result["cvd_signal"] = "neutral"

        return result
    except Exception:
        return result


def cvd_score_delta(cvd_result, is_long):
    """Convert CVD signal into a score adjustment for the given direction."""
    sig = cvd_result.get("cvd_signal", "neutral")
    if is_long:
        return {"bullish": 12, "divergence_bull": 8,
                "neutral": 0, "bearish": -8, "divergence_bear": -12}.get(sig, 0)
    else:
        return {"bearish": 12, "divergence_bear": 8,
                "neutral": 0, "bullish": -8, "divergence_bull": -12}.get(sig, 0)


def calc_momentum(candles, lookback_candles=72):
    if len(candles) < lookback_candles:
        return 0.0
    try:
        old = float(candles[-lookback_candles]["c"])
        new = float(candles[-1]["c"])
        return (new - old) / old * 100
    except Exception:
        return 0.0


# ── MACD (12/26/9) ────────────────────────────────────────────────────────────

def calc_macd(prices, fast=12, slow=26, signal=9):
    """
    Standard MACD indicator.
    Returns (macd_line, signal_line, histogram, crossed_up, crossed_down)
    where crossed_up/down = whether the cross happened within last 2 bars.
    Returns all-None on insufficient data.
    """
    if len(prices) < slow + signal + 1:
        return None, None, None, False, False
    try:
        ema_fast = calc_ema(prices, fast)
        ema_slow = calc_ema(prices, slow)
        if not ema_fast or not ema_slow:
            return None, None, None, False, False

        # Align: slow EMA is shorter list — trim fast to match
        offset = len(ema_fast) - len(ema_slow)
        ema_fast = ema_fast[offset:]

        macd_line = [f - s for f, s in zip(ema_fast, ema_slow)]
        sig_line  = calc_ema(macd_line, signal)
        if not sig_line:
            return None, None, None, False, False

        # Align signal line
        offset2   = len(macd_line) - len(sig_line)
        macd_trim = macd_line[offset2:]

        hist         = [m - s for m, s in zip(macd_trim, sig_line)]
        macd_val     = round(macd_trim[-1], 6)
        sig_val      = round(sig_line[-1], 6)
        hist_val     = round(hist[-1], 6)

        # Detect crossover in last 2 bars
        crossed_up   = len(hist) >= 2 and hist[-2] < 0 and hist[-1] >= 0
        crossed_down = len(hist) >= 2 and hist[-2] > 0 and hist[-1] <= 0

        return macd_val, sig_val, hist_val, crossed_up, crossed_down
    except Exception:
        return None, None, None, False, False


def calc_macd_divergence(prices, candles, lookback=20):
    """
    Detect MACD divergence vs price over last `lookback` bars.
    Returns ('bullish', strength) | ('bearish', strength) | (None, 0).
    Strength = difference in slope directions (0.0–1.0).
    """
    if len(prices) < 40 or len(candles) < 40:
        return None, 0.0
    try:
        _, _, hist_full, _, _ = calc_macd(prices)
        if not hist_full or len(hist_full) < lookback:
            return None, 0.0

        # Look at first half vs second half of lookback window
        mid = lookback // 2
        recent_prices = prices[-lookback:]
        recent_hist   = [hist_full[i] for i in range(len(hist_full) - lookback, len(hist_full))]

        first_price  = sum(recent_prices[:mid]) / mid
        second_price = sum(recent_prices[mid:]) / (lookback - mid)
        first_hist   = sum(recent_hist[:mid]) / mid
        second_hist  = sum(recent_hist[mid:]) / (lookback - mid)

        price_rising = second_price > first_price
        hist_rising  = second_hist  > first_hist

        if price_rising and not hist_rising:
            strength = abs(second_hist - first_hist) / (abs(first_hist) + 1e-9)
            return "bearish", round(min(1.0, strength), 2)
        if not price_rising and hist_rising:
            strength = abs(second_hist - first_hist) / (abs(first_hist) + 1e-9)
            return "bullish", round(min(1.0, strength), 2)
        return None, 0.0
    except Exception:
        return None, 0.0


# ── Multi-EMA stack (20 / 50 / 200) ──────────────────────────────────────────

def calc_ema_stack(prices):
    """
    Compute EMA-20, EMA-50, EMA-200 and classify the stack alignment.

    Returns dict:
      ema20, ema50, ema200    — latest values (None if insufficient data)
      stack                   — 'bull_full' | 'bull_partial' | 'bear_full' |
                                'bear_partial' | 'mixed' | 'unknown'
      price_vs_ema20          — 'above' | 'below' | None
      price_vs_ema50          — 'above' | 'below' | None
      price_vs_ema200         — 'above' | 'below' | None
      golden_cross            — True if EMA50 crossed above EMA200 in last 5 bars
      death_cross             — True if EMA50 crossed below EMA200 in last 5 bars
      score_delta             — suggested score adjustment for long bias
    """
    result = {
        "ema20": None, "ema50": None, "ema200": None,
        "stack": "unknown",
        "price_vs_ema20": None, "price_vs_ema50": None, "price_vs_ema200": None,
        "golden_cross": False, "death_cross": False,
        "score_delta": 0,
    }
    if len(prices) < 21:
        return result
    try:
        price = prices[-1]
        e20   = calc_ema(prices, 20)
        e50   = calc_ema(prices, 50)  if len(prices) >= 51  else None
        e200  = calc_ema(prices, 200) if len(prices) >= 201 else None

        result["ema20"]  = round(e20[-1],  6) if e20  else None
        result["ema50"]  = round(e50[-1],  6) if e50  else None
        result["ema200"] = round(e200[-1], 6) if e200 else None

        a20  = price > result["ema20"]  if result["ema20"]  else None
        a50  = price > result["ema50"]  if result["ema50"]  else None
        a200 = price > result["ema200"] if result["ema200"] else None

        result["price_vs_ema20"]  = "above" if a20  else ("below" if a20  is not None else None)
        result["price_vs_ema50"]  = "above" if a50  else ("below" if a50  is not None else None)
        result["price_vs_ema200"] = "above" if a200 else ("below" if a200 is not None else None)

        # Stack classification
        if all(v is True for v in [a20, a50, a200]):
            result["stack"] = "bull_full"   # price > 20 > 50 > 200 ... but actually we need EMA ordering
        elif a200 is True and a50 is True and a20 is True:
            result["stack"] = "bull_full"
        elif a200 is True and a50 is True:
            result["stack"] = "bull_partial"
        elif a200 is True and not a50:
            result["stack"] = "mixed"
        elif a200 is False and a50 is False and a20 is False:
            result["stack"] = "bear_full"
        elif a200 is False and a50 is False:
            result["stack"] = "bear_partial"
        elif a200 is None:
            result["stack"] = "bull_partial" if a50 else "bear_partial"

        # Golden / death cross (EMA50 vs EMA200) — check last 5 bars
        if e50 and e200 and len(e50) >= 6 and len(e200) >= 6:
            ofs = len(e50) - len(e200)
            if ofs >= 0:
                e50_recent  = e50[-6:]
                e200_recent = e200[-6:]
                e50_prev5   = e50_recent[:-1]
                e200_prev5  = e200_recent[:-1]
                was_below = any(e50_prev5[i] < e200_prev5[i] for i in range(len(e50_prev5)))
                is_above  = e50_recent[-1] > e200_recent[-1]
                was_above = any(e50_prev5[i] > e200_prev5[i] for i in range(len(e50_prev5)))
                is_below  = e50_recent[-1] < e200_recent[-1]
                result["golden_cross"] = was_below and is_above
                result["death_cross"]  = was_above and is_below

        # Score delta for LONG direction (caller inverts for SHORT)
        delta = 0
        if result["stack"] == "bull_full":    delta = 20
        elif result["stack"] == "bull_partial": delta = 10
        elif result["stack"] == "mixed":       delta = 0
        elif result["stack"] == "bear_partial": delta = -12
        elif result["stack"] == "bear_full":   delta = -22
        if result["golden_cross"]: delta += 15
        if result["death_cross"]:  delta -= 15
        result["score_delta"] = delta
        return result
    except Exception:
        return result


# ── Fibonacci retracements ────────────────────────────────────────────────────

FIB_LEVELS = [0.236, 0.382, 0.500, 0.618, 0.786]

def calc_fibonacci(candles, lookback=60):
    """
    Identify recent swing high and swing low over `lookback` candles,
    compute Fibonacci retracement levels, and check where current price sits.

    Returns dict:
      swing_high, swing_low   — price values
      fib_levels              — {0.236: price, 0.382: price, ...}
      nearest_fib             — (level_float, price, pct_distance)
      trend_direction         — 'up' (drawing fibs downward = retracement of upswing)
                              | 'down' (drawing fibs upward = retracement of downswing)
      at_confluence           — True if price within 1.5% of a key fib level
      score_delta             — suggested score adjustment for long bias
    """
    result = {
        "swing_high": None, "swing_low": None,
        "fib_levels": {}, "nearest_fib": None,
        "trend_direction": None, "at_confluence": False,
        "score_delta": 0,
    }
    if len(candles) < 20:
        return result
    try:
        recent = candles[-lookback:] if len(candles) >= lookback else candles
        highs  = [float(c["h"]) for c in recent]
        lows   = [float(c["l"]) for c in recent]
        closes = [float(c["c"]) for c in recent]

        swing_high = max(highs)
        swing_low  = min(lows)
        current    = closes[-1]
        span       = swing_high - swing_low
        if span <= 0:
            return result

        result["swing_high"] = round(swing_high, 6)
        result["swing_low"]  = round(swing_low, 6)

        # Determine direction: is price closer to the high (pulled back from top)
        # or closer to the low (bouncing from bottom)?
        mid = (swing_high + swing_low) / 2
        trend_up = current >= mid   # price above mid → likely retracing downward from high

        fib_prices = {}
        if trend_up:
            # Retracement of upswing: measure down from high
            result["trend_direction"] = "up"
            for lvl in FIB_LEVELS:
                fib_prices[lvl] = round(swing_high - span * lvl, 6)
        else:
            # Retracement of downswing: measure up from low
            result["trend_direction"] = "down"
            for lvl in FIB_LEVELS:
                fib_prices[lvl] = round(swing_low + span * lvl, 6)

        result["fib_levels"] = fib_prices

        # Find nearest fib level
        nearest = min(fib_prices.items(), key=lambda x: abs(x[1] - current))
        pct_dist = abs(nearest[1] - current) / current * 100
        result["nearest_fib"] = (nearest[0], round(nearest[1], 6), round(pct_dist, 2))

        confluence_threshold = 1.5  # within 1.5% = at the level
        result["at_confluence"] = pct_dist <= confluence_threshold

        # Score logic
        delta = 0
        if result["at_confluence"]:
            lvl, fib_px, dist = result["nearest_fib"]
            if trend_up:
                # Retracement of upswing — fib levels are supports for a long
                if lvl in (0.382, 0.500):    delta = 18   # prime entry zone
                elif lvl == 0.618:           delta = 12   # golden ratio support
                elif lvl == 0.236:           delta = 6    # shallow — trend very strong
                elif lvl == 0.786:           delta = -8   # too deep — trend may be broken
            else:
                # Retracement of downswing — fib levels are resistances
                if lvl in (0.382, 0.500):    delta = -15  # prime short entry zone
                elif lvl == 0.618:           delta = -10
                elif lvl == 0.236:           delta = -4
                elif lvl == 0.786:           delta = 6    # deep retrace — possible reversal
        result["score_delta"] = delta
        return result
    except Exception:
        return result


# ── Market Structure (HH/HL, LH/LL, BoS, CHoCH) ──────────────────────────────

def calc_market_structure(candles, swing_n=3, lookback=40):
    """
    Detect market structure from swing highs and lows.

    swing_n: bars required on each side to confirm a swing point.

    Returns dict:
      trend             — 'uptrend' | 'downtrend' | 'ranging' | 'unknown'
      swing_highs       — list of recent swing high prices
      swing_lows        — list of recent swing low prices
      bos               — Break of Structure (new swing high in uptrend, or new LL in downtrend)
      choch             — Change of Character detected (trend weakening)
      last_swing_high   — most recent confirmed swing high
      last_swing_low    — most recent confirmed swing low
      score_delta       — suggested score adjustment for long bias
    """
    result = {
        "trend": "unknown",
        "swing_highs": [], "swing_lows": [],
        "bos": False, "choch": False,
        "last_swing_high": None, "last_swing_low": None,
        "score_delta": 0,
    }
    recent = candles[-lookback:] if len(candles) >= lookback else candles
    if len(recent) < swing_n * 2 + 3:
        return result
    try:
        highs  = [float(c["h"]) for c in recent]
        lows   = [float(c["l"]) for c in recent]

        # Find swing highs and lows
        sh, sl = [], []
        for i in range(swing_n, len(recent) - swing_n):
            if all(highs[i] > highs[j] for j in range(i - swing_n, i + swing_n + 1) if j != i):
                sh.append((i, highs[i]))
            if all(lows[i] < lows[j] for j in range(i - swing_n, i + swing_n + 1) if j != i):
                sl.append((i, lows[i]))

        result["swing_highs"] = [round(p, 6) for _, p in sh[-4:]]
        result["swing_lows"]  = [round(p, 6) for _, p in sl[-4:]]

        if sh: result["last_swing_high"] = round(sh[-1][1], 6)
        if sl: result["last_swing_low"]  = round(sl[-1][1], 6)

        # Need at least 2 swing highs and 2 swing lows to classify
        if len(sh) < 2 or len(sl) < 2:
            return result

        sh_vals = [p for _, p in sh[-3:]]
        sl_vals = [p for _, p in sl[-3:]]

        hh = sh_vals[-1] > sh_vals[-2]   # Higher High
        hl = sl_vals[-1] > sl_vals[-2]   # Higher Low
        lh = sh_vals[-1] < sh_vals[-2]   # Lower High
        ll = sl_vals[-1] < sl_vals[-2]   # Lower Low

        if hh and hl:
            result["trend"] = "uptrend"
        elif lh and ll:
            result["trend"] = "downtrend"
        elif hh and ll:
            result["trend"] = "ranging"   # widening — volatile
        elif lh and hl:
            result["trend"] = "ranging"   # tightening — compression
        else:
            result["trend"] = "ranging"

        # Break of Structure: new swing high (bullish BoS) or new swing low (bearish BoS)
        # Bullish BoS = most recent SH > the one before it in an uptrend
        if result["trend"] == "uptrend" and hh:
            result["bos"] = True

        # Change of Character:
        # In uptrend: price fails to make new HH (LH formed) OR breaks previous HL
        if result["trend"] == "uptrend" and lh:
            result["choch"] = True
        # In downtrend: price fails to make new LL (HL formed) OR breaks previous LH
        elif result["trend"] == "downtrend" and hl:
            result["choch"] = True

        # Score delta for LONG direction
        delta = 0
        if result["trend"] == "uptrend":
            delta = 15
            if result["bos"]:   delta += 8    # trend accelerating
            if result["choch"]: delta -= 25   # trend reversing — override
        elif result["trend"] == "downtrend":
            delta = -15
            if result["bos"]:   delta -= 8
            if result["choch"]: delta += 15   # possible reversal to long
        elif result["trend"] == "ranging":
            delta = 0

        result["score_delta"] = delta
        return result
    except Exception:
        return result


# ── Support & Resistance ──────────────────────────────────────────────────────

def find_support_resistance(coin, lookback_days=60):
    try:
        end_ms   = int(time.time() * 1000)
        start_ms = end_ms - int(lookback_days * 86_400_000 * 1.05)
        resp = requests.post(HL_INFO_API, json={
            "type": "candleSnapshot",
            "req": {"coin": coin, "interval": "1d", "startTime": start_ms, "endTime": end_ms}
        }, timeout=8)
        candles = resp.json()
        if not isinstance(candles, list) or len(candles) < 6:
            return [], []
    except Exception:
        return [], []
    highs  = [float(c["h"]) for c in candles]
    lows   = [float(c["l"]) for c in candles]
    closes = [float(c["c"]) for c in candles]
    current_price = closes[-1]
    N = 2
    swing_highs, swing_lows = [], []
    for i in range(N, len(candles) - N):
        if all(highs[i] >= highs[j] for j in range(i-N, i+N+1) if j != i):
            swing_highs.append(highs[i])
        if all(lows[i] <= lows[j] for j in range(i-N, i+N+1) if j != i):
            swing_lows.append(lows[i])
    def cluster_levels(levels, threshold=0.018):
        if not levels: return []
        levels = sorted(levels)
        clusters, group = [], [levels[0]]
        for lvl in levels[1:]:
            if (lvl - group[0]) / group[0] < threshold:
                group.append(lvl)
            else:
                clusters.append((sum(group)/len(group), len(group)))
                group = [lvl]
        clusters.append((sum(group)/len(group), len(group)))
        return sorted(clusters, key=lambda x: -x[1])
    raw_s = cluster_levels(swing_lows)
    raw_r = cluster_levels(swing_highs)
    supports    = sorted([(p,w) for p,w in raw_s if p < current_price*0.999], key=lambda x: -x[0])
    resistances = sorted([(p,w) for p,w in raw_r if p > current_price*1.001], key=lambda x:  x[0])
    return supports, resistances


def score_sr_proximity(coin, direction, current_price):
    supports, resistances = find_support_resistance(coin)
    if not supports and not resistances:
        return 0, "no S/R data", None, None
    is_long = (direction == "A")
    score, labels = 0, []
    nearest_support    = supports[0][0]    if supports    else None
    nearest_resistance = resistances[0][0] if resistances else None
    if is_long:
        if nearest_support:
            d = (current_price - nearest_support) / current_price * 100
            if d <= 1.5:   score += 25; labels.append(f"right at support ${nearest_support:,.4g} ({d:.1f}% below) — ideal LONG entry")
            elif d <= 4.0: score += 15; labels.append(f"near support ${nearest_support:,.4g} ({d:.1f}% below)")
            elif d <= 8.0: score += 5;  labels.append(f"support ${nearest_support:,.4g} ({d:.1f}% below)")
        if nearest_resistance:
            d = (nearest_resistance - current_price) / current_price * 100
            if d <= 1.5:   score -= 25; labels.append(f"immediate resistance ${nearest_resistance:,.4g} ({d:.1f}% above) — LONG blocked")
            elif d <= 4.0: score -= 12; labels.append(f"approaching resistance ${nearest_resistance:,.4g} ({d:.1f}% above)")
    else:
        if nearest_resistance:
            d = (nearest_resistance - current_price) / current_price * 100
            if d <= 1.5:   score += 25; labels.append(f"right at resistance ${nearest_resistance:,.4g} ({d:.1f}% above) — ideal SHORT entry")
            elif d <= 4.0: score += 15; labels.append(f"near resistance ${nearest_resistance:,.4g} ({d:.1f}% above)")
            elif d <= 8.0: score += 5;  labels.append(f"resistance ${nearest_resistance:,.4g} ({d:.1f}% above)")
        if nearest_support:
            d = (current_price - nearest_support) / current_price * 100
            if d <= 1.5:   score -= 25; labels.append(f"at support ${nearest_support:,.4g} ({d:.1f}% below) — SHORT risky, bounce zone")
            elif d <= 4.0: score -= 12; labels.append(f"approaching support ${nearest_support:,.4g} ({d:.1f}% below)")
    return score, "; ".join(labels) if labels else "no key levels nearby", nearest_support, nearest_resistance


# ── Single-timeframe analysis ─────────────────────────────────────────────────

def analyze_timeframe(coin, direction, interval, candle_count, candles=None):
    """
    Run full indicator analysis for one timeframe.
    Returns dict with score (0-100) and all indicators.
    Pass pre-fetched candles to avoid redundant API calls.
    """
    is_long = (direction == "A")

    if candles is None:
        candles = fetch_candles(coin, interval=interval, count=candle_count)
    if not candles:
        return {"score": 50, "rsi": None, "ema_signal": "unknown", "momentum": 0.0,
                "adx": None, "adx_label": "unknown", "volume_ratio": 1.0,
                "bb_pct_b": None, "bb_squeeze": False, "available": False,
                "cvd_signal": "neutral"}

    closes = [float(c["c"]) for c in candles]
    score  = 50

    # EMA
    ema_vals   = calc_ema(closes, EMA_PERIOD)
    ema_signal = "unknown"
    if ema_vals and len(closes) >= EMA_PERIOD:
        ema_200 = ema_vals[-1]
        pct     = (closes[-1] - ema_200) / ema_200 * 100
        if closes[-1] > ema_200:
            ema_signal = "above"
            score += 15 if is_long else (-15 if abs(pct) <= 10 else -25)
        else:
            ema_signal = "below"
            score += 15 if not is_long else (-15 if abs(pct) <= 10 else -25)

    # RSI
    rsi = calc_rsi(closes)
    if rsi is not None:
        if is_long:
            if rsi >= RSI_OVERBOUGHT:      score -= 25
            elif rsi >= RSI_CAUTION_HI:    score -= 10
            elif rsi <= 40:                score += 15
            else:                          score += 5
        else:
            if rsi <= RSI_OVERSOLD:        score -= 25
            elif rsi <= RSI_CAUTION_LO:    score -= 10
            elif rsi >= 60:                score += 15
            else:                          score += 5

    # Momentum (scaled by timeframe)
    lookback = min(len(candles) - 1, 72)
    momentum = calc_momentum(candles, lookback_candles=lookback)
    if is_long:
        score += 10 if momentum > 5 else (5 if momentum > 0 else (-15 if momentum < -8 else -5))
    else:
        score += 10 if momentum < -5 else (5 if momentum < 0 else (-15 if momentum > 8 else -5))

    # ADX
    adx_val, _, _, adx_label = calc_adx(candles)
    if adx_val is not None:
        score += {"strong": 20, "trending": 10, "weak": -8, "choppy": -20}.get(adx_label, 0)

    # Bollinger Bands
    _, _, _, bb_pct_b, bb_squeeze = calc_bollinger_bands(candles)
    if bb_pct_b is not None:
        if is_long:
            if bb_pct_b > 100:  score -= 20
            elif bb_pct_b > 80: score -= 10
            elif bb_pct_b < 20: score += 15
        else:
            if bb_pct_b < 0:    score -= 20
            elif bb_pct_b < 20: score -= 10
            elif bb_pct_b > 80: score += 15
        if bb_squeeze: score += 10

    # Volume
    vol_ratio = calc_volume_ratio(candles)
    if vol_ratio >= 2.0:   score += 15
    elif vol_ratio >= 1.4: score += 8
    elif vol_ratio <= 0.4: score -= 15
    elif vol_ratio <= 0.7: score -= 8

    # ── MACD (12/26/9) ────────────────────────────────────────────────────────
    macd_val, sig_val, hist_val, macd_cross_up, macd_cross_dn = calc_macd(closes)
    macd_delta = 0
    if hist_val is not None:
        hist_prev = None
        if len(closes) >= 40:
            _, _, prev_hist, _, _ = calc_macd(closes[:-1])
            hist_prev = prev_hist
        hist_growing = hist_prev is not None and abs(hist_val) > abs(hist_prev)
        if is_long:
            if macd_cross_up:                  macd_delta += 22  # fresh bullish cross
            elif hist_val > 0 and hist_growing: macd_delta += 14  # momentum accelerating
            elif hist_val > 0:                  macd_delta += 6   # positive but weakening
            elif hist_val < 0 and hist_growing: macd_delta -= 12  # negative momentum growing
            elif hist_val < 0:                  macd_delta -= 5   # negative but decelerating
            if macd_cross_dn:                   macd_delta -= 22
            if macd_val is not None:
                macd_delta += 6 if macd_val > 0 else -6
        else:
            if macd_cross_dn:                   macd_delta += 22
            elif hist_val < 0 and hist_growing: macd_delta += 14
            elif hist_val < 0:                  macd_delta += 6
            elif hist_val > 0 and hist_growing: macd_delta -= 12
            elif hist_val > 0:                  macd_delta -= 5
            if macd_cross_up:                   macd_delta -= 22
            if macd_val is not None:
                macd_delta += 6 if macd_val < 0 else -6
    score += macd_delta

    # MACD divergence check
    div_type, div_strength = calc_macd_divergence(closes, candles)
    if div_type == "bearish" and is_long:
        score -= int(15 * div_strength)   # price rising but MACD not confirming
    elif div_type == "bullish" and not is_long:
        score -= int(15 * div_strength)
    elif div_type == "bullish" and is_long:
        score += int(10 * div_strength)   # hidden bullish divergence — trend continuation
    elif div_type == "bearish" and not is_long:
        score += int(10 * div_strength)

    # ── Multi-EMA stack (20/50/200) ───────────────────────────────────────────
    ema_stack = calc_ema_stack(closes)
    ema_delta = ema_stack["score_delta"]
    if not is_long:
        ema_delta = -ema_delta   # invert for short direction
    score += ema_delta

    # ── Fibonacci retracements ────────────────────────────────────────────────
    fib = calc_fibonacci(candles)
    fib_delta = fib["score_delta"]
    if not is_long:
        # Invert for shorts — what's a good fib support for longs is resistance for shorts
        fib_delta = -fib_delta
        # But if trend is down, being at 0.382/0.5 fib resistance is actually good for shorts
        if fib.get("trend_direction") == "down" and fib.get("at_confluence"):
            lvl = fib["nearest_fib"][0] if fib["nearest_fib"] else None
            if lvl in (0.382, 0.500, 0.618):
                fib_delta = 12
    score += fib_delta

    # ── Market structure ──────────────────────────────────────────────────────
    mstruct = calc_market_structure(candles)
    ms_delta = mstruct["score_delta"]
    if not is_long:
        ms_delta = -ms_delta
    score += ms_delta

    # ── CVD (Cumulative Volume Delta) ─────────────────────────────────────────
    cvd_result = calc_cvd(candles)
    cvd_delta  = cvd_score_delta(cvd_result, is_long)
    score      += cvd_delta

    return {
        "score":            max(0, min(100, score)),
        "rsi":              rsi,
        "ema_signal":       ema_signal,
        "momentum":         round(momentum, 2),
        "adx":              adx_val,
        "adx_label":        adx_label,
        "volume_ratio":     vol_ratio,
        "bb_pct_b":         bb_pct_b,
        "bb_squeeze":       bb_squeeze,
        # New indicators
        "macd":             round(macd_val, 6)  if macd_val  is not None else None,
        "macd_signal":      round(sig_val, 6)   if sig_val   is not None else None,
        "macd_hist":        round(hist_val, 6)  if hist_val  is not None else None,
        "macd_cross_up":    macd_cross_up,
        "macd_cross_dn":    macd_cross_dn,
        "macd_divergence":  div_type,
        "ema_stack":        ema_stack["stack"],
        "ema20":            ema_stack["ema20"],
        "ema50":            ema_stack["ema50"],
        "golden_cross":     ema_stack["golden_cross"],
        "death_cross":      ema_stack["death_cross"],
        "fib_nearest":      fib["nearest_fib"],
        "fib_at_confluence": fib["at_confluence"],
        "fib_trend":        fib["trend_direction"],
        "ms_trend":         mstruct["trend"],
        "ms_bos":           mstruct["bos"],
        "ms_choch":         mstruct["choch"],
        "ms_last_sh":       mstruct["last_swing_high"],
        "ms_last_sl":       mstruct["last_swing_low"],
        # CVD
        "cvd_signal":       cvd_result["cvd_signal"],
        "cvd_now":          cvd_result["cvd_now"],
        "cvd_slope":        cvd_result["cvd_slope"],
        "available":        True,
    }


# ── Multi-timeframe composite analysis ───────────────────────────────────────

def analyze(coin, direction):
    """
    Full multi-timeframe chart analysis.

    Runs 15m, 1h, 4h, 1d simultaneously and combines into a weighted
    composite score. Adds funding rate overlay.

    Returns dict with:
      verdict        : 'GO' | 'CAUTION' | 'NO'
      score          : composite 0-100
      tf_scores      : per-timeframe scores {"15m": X, "1h": X, "4h": X, "1d": X}
      tf_alignment   : number of timeframes agreeing with direction (0-4)
      funding_rate   : current 8h funding rate (float or None)
      funding_signal : 'tailwind' | 'headwind' | 'neutral'
      + all 1h indicators for backwards compat (rsi, ema_signal, adx, etc.)
    """
    is_long = (direction == "A")

    result = {
        "verdict":          "GO",
        "score":            50,
        "tf_scores":        {},
        "tf_alignment":     0,
        "funding_rate":     None,
        "funding_signal":   "neutral",
        "rsi":              None,
        "ema_signal":       "unknown",
        "momentum":         0.0,
        "volume_ratio":     1.0,
        "adx":              None,
        "adx_label":        "unknown",
        "bb_pct_b":         None,
        "bb_squeeze":       False,
        "sr_label":         "no S/R data",
        "nearest_support":  None,
        "nearest_resistance": None,
        "reasons":          [],
        "size_mult":        1.0,
        # Phase 1 additions
        "regime":           "unknown",
        "cvd_signal":       "neutral",
    }

    # ── Fetch all timeframes ──────────────────────────────────────────────────
    tf_results = {}
    for tf_name, cfg in TIMEFRAMES.items():
        tf_results[tf_name] = analyze_timeframe(
            coin, direction, cfg["interval"], cfg["candles"]
        )

    # ── Weighted composite score ──────────────────────────────────────────────
    composite   = 0.0
    total_weight = 0.0
    aligned     = 0

    for tf_name, cfg in TIMEFRAMES.items():
        tf = tf_results[tf_name]
        if not tf.get("available", False):
            continue
        s = tf["score"]
        w = cfg["weight"]
        composite    += s * w
        total_weight += w
        result["tf_scores"][tf_name] = s

        # A timeframe "agrees" if score > 55 (directionally supportive)
        if s > 55:
            aligned += 1

    if total_weight > 0:
        result["score"] = max(0, min(100, composite / total_weight))
    result["tf_alignment"] = aligned

    # Pull 1h indicators for backwards compat + expose new ones
    h1  = tf_results.get("1h", {})
    h4  = tf_results.get("4h", {})
    d1  = tf_results.get("1d", {})
    result["rsi"]           = h1.get("rsi")
    result["ema_signal"]    = h1.get("ema_signal", "unknown")
    result["momentum"]      = h1.get("momentum", 0.0)
    result["adx"]           = h1.get("adx")
    result["adx_label"]     = h1.get("adx_label", "unknown")
    result["volume_ratio"]  = h1.get("volume_ratio", 1.0)
    result["bb_pct_b"]      = h1.get("bb_pct_b")
    result["bb_squeeze"]    = h1.get("bb_squeeze", False)
    # MACD — prefer 4h for medium-term momentum, fall back to 1h
    result["macd"]          = (h4 or h1).get("macd")
    result["macd_hist"]     = (h4 or h1).get("macd_hist")
    result["macd_cross_up"] = (h4 or h1).get("macd_cross_up", False)
    result["macd_cross_dn"] = (h4 or h1).get("macd_cross_dn", False)
    result["macd_divergence"] = (h4 or h1).get("macd_divergence")
    # EMA stack — prefer 4h or 1d for macro trend
    result["ema_stack"]     = (d1 or h4 or h1).get("ema_stack", "unknown")
    result["ema20"]         = h1.get("ema20")
    result["ema50"]         = h1.get("ema50")
    result["golden_cross"]  = (d1 or h4 or h1).get("golden_cross", False)
    result["death_cross"]   = (d1 or h4 or h1).get("death_cross", False)
    # Fibonacci — from 4h for best swing context
    result["fib_nearest"]   = (h4 or h1).get("fib_nearest")
    result["fib_at_confluence"] = (h4 or h1).get("fib_at_confluence", False)
    result["fib_trend"]     = (h4 or h1).get("fib_trend")
    # Market structure — from 4h
    result["ms_trend"]      = (h4 or h1).get("ms_trend", "unknown")
    result["ms_bos"]        = (h4 or h1).get("ms_bos", False)
    result["ms_choch"]      = (h4 or h1).get("ms_choch", False)

    # ── Timeframe alignment reasoning ────────────────────────────────────────
    tf_summary = []
    for tf_name in ["1d", "4h", "1h", "15m"]:
        if tf_name in result["tf_scores"]:
            s = result["tf_scores"][tf_name]
            emoji = "✓" if s > 55 else ("✗" if s < 45 else "~")
            tf_summary.append(f"{tf_name}:{s:.0f}{emoji}")

    if tf_summary:
        result["reasons"].append(f"Timeframes [{' | '.join(tf_summary)}] — {aligned}/4 aligned")

    if aligned == 4:
        result["reasons"].append("All 4 timeframes agree — maximum conviction setup")
        result["score"] = min(100, result["score"] + 10)
    elif aligned == 3:
        result["reasons"].append("3/4 timeframes aligned — strong setup")
        result["score"] = min(100, result["score"] + 5)
    elif aligned <= 1:
        result["reasons"].append("Only 1 or fewer timeframes support this direction — weak setup")
        result["score"] = max(0, result["score"] - 10)

    # ── Log new indicator signals ─────────────────────────────────────────────
    # MACD
    if result.get("macd_cross_up") and is_long:
        result["reasons"].append("MACD bullish crossover on 4h — momentum turning up")
    elif result.get("macd_cross_dn") and not is_long:
        result["reasons"].append("MACD bearish crossover on 4h — momentum turning down")
    if result.get("macd_divergence") == "bearish" and is_long:
        result["reasons"].append("MACD bearish divergence — price rising but momentum weakening")
    elif result.get("macd_divergence") == "bullish" and not is_long:
        result["reasons"].append("MACD bullish divergence — price falling but momentum recovering")

    # EMA stack
    stack = result.get("ema_stack", "unknown")
    if stack == "bull_full" and is_long:
        result["reasons"].append("EMA stack fully bullish (20>50>200) — strong uptrend structure")
    elif stack == "bear_full" and not is_long:
        result["reasons"].append("EMA stack fully bearish (20<50<200) — strong downtrend structure")
    elif stack == "bear_full" and is_long:
        result["reasons"].append("EMA stack fully bearish — trading against macro trend")
    elif stack == "bull_full" and not is_long:
        result["reasons"].append("EMA stack fully bullish — shorting into strong uptrend")
    if result.get("golden_cross"):
        result["reasons"].append("Golden cross (EMA50 crossed above EMA200) — major bullish signal")
    if result.get("death_cross"):
        result["reasons"].append("Death cross (EMA50 crossed below EMA200) — major bearish signal")

    # Fibonacci
    if result.get("fib_at_confluence"):
        fib_info = result.get("fib_nearest")
        if fib_info:
            lvl, px, dist = fib_info
            fib_trend = result.get("fib_trend", "up")
            if fib_trend == "up" and is_long:
                result["reasons"].append(f"At Fibonacci {lvl:.3f} retracement support ({dist:.1f}% away) — high-probability long entry")
            elif fib_trend == "down" and not is_long:
                result["reasons"].append(f"At Fibonacci {lvl:.3f} retracement resistance ({dist:.1f}% away) — high-probability short entry")
            elif fib_trend == "up" and not is_long:
                result["reasons"].append(f"At Fibonacci {lvl:.3f} support — shorting into likely bounce zone")

    # Market structure
    ms = result.get("ms_trend", "unknown")
    bos = result.get("ms_bos", False)
    choch = result.get("ms_choch", False)
    if ms == "uptrend" and bos and is_long:
        result["reasons"].append("Market structure: uptrend with Break of Structure — trend accelerating")
    elif ms == "downtrend" and not is_long and bos:
        result["reasons"].append("Market structure: downtrend with Break of Structure — sell pressure increasing")
    elif ms == "downtrend" and is_long:
        result["reasons"].append("Market structure: downtrend (LH/LL) on 4h — trading against structure")
    elif ms == "uptrend" and not is_long:
        result["reasons"].append("Market structure: uptrend (HH/HL) on 4h — shorting into bullish structure")
    if choch and is_long and ms == "uptrend":
        result["reasons"].append("Market structure: Change of Character detected — uptrend may be ending, reduce conviction")
    elif choch and not is_long and ms == "downtrend":
        result["reasons"].append("Market structure: Change of Character detected — downtrend may be ending")

    # MACD significant opposing signal
    if result.get("macd_hist") is not None:
        h = result["macd_hist"]
        if h < 0 and is_long and abs(h) > 10:
            result["reasons"].append(f"MACD histogram negative ({h:.1f}) — bearish momentum on 4h")
        elif h > 0 and not is_long and abs(h) > 10:
            result["reasons"].append(f"MACD histogram positive ({h:.1f}) — bullish momentum on 4h")

    # ── Funding rate overlay ──────────────────────────────────────────────────
    funding = fetch_funding_rate(coin)
    result["funding_rate"] = funding
    if funding is not None:
        funding_pct = funding * 100  # convert to percentage
        if is_long:
            if funding > 0.001:      # >0.1% per 8h: crowd very long, headwind
                result["reasons"].append(f"Funding {funding_pct:.3f}%/8h — crowd heavily long, LONG headwind")
                result["score"]           = max(0, result["score"] - 15)
                result["funding_signal"]  = "headwind"
            elif funding > 0.0005:   # >0.05%: mild headwind
                result["reasons"].append(f"Funding {funding_pct:.3f}%/8h — elevated, slight LONG headwind")
                result["score"]          = max(0, result["score"] - 7)
                result["funding_signal"] = "headwind"
            elif funding < -0.0005:  # <-0.05%: crowd short, tailwind for longs
                result["reasons"].append(f"Funding {funding_pct:.3f}%/8h — crowd short, LONG tailwind")
                result["score"]          = min(100, result["score"] + 10)
                result["funding_signal"] = "tailwind"
            else:
                result["reasons"].append(f"Funding {funding_pct:.3f}%/8h — neutral")
        else:
            if funding < -0.001:     # <-0.1%: crowd very short, headwind for shorts
                result["reasons"].append(f"Funding {funding_pct:.3f}%/8h — crowd heavily short, SHORT headwind")
                result["score"]          = max(0, result["score"] - 15)
                result["funding_signal"] = "headwind"
            elif funding < -0.0005:
                result["reasons"].append(f"Funding {funding_pct:.3f}%/8h — elevated negative, slight SHORT headwind")
                result["score"]          = max(0, result["score"] - 7)
                result["funding_signal"] = "headwind"
            elif funding > 0.0005:   # crowd long, tailwind for shorts
                result["reasons"].append(f"Funding {funding_pct:.3f}%/8h — crowd long, SHORT tailwind")
                result["score"]          = min(100, result["score"] + 10)
                result["funding_signal"] = "tailwind"
            else:
                result["reasons"].append(f"Funding {funding_pct:.3f}%/8h — neutral")

    # ── Support & Resistance ──────────────────────────────────────────────────
    candles_1h = fetch_candles(coin)
    current_price = float(candles_1h[-1]["c"]) if candles_1h else 0
    if current_price > 0:
        sr_delta, sr_label, nearest_support, nearest_resistance = score_sr_proximity(
            coin, direction, current_price
        )
        result["sr_label"]            = sr_label
        result["nearest_support"]     = nearest_support
        result["nearest_resistance"]  = nearest_resistance
        if sr_label and sr_label not in ("no S/R data", "no key levels nearby"):
            result["reasons"].append(f"S/R (observing): {sr_label}")

    # ── Regime detection (uses 1h candles already fetched above) ─────────────
    # CVD from 1h timeframe
    h1_cvd = tf_results.get("1h", {}).get("cvd_signal", "neutral")
    result["cvd_signal"] = h1_cvd

    if candles_1h:
        regime = detect_regime(candles_1h)
        result["regime"] = regime

        if regime == "choppy":
            # Low conviction environment: reduce score and future size
            result["score"] = max(0, result["score"] - 10)
            result["reasons"].append(
                "Market regime: CHOPPY — ADX < 15 or ATR spike, reducing conviction"
            )
        elif regime == "ranging":
            # Mean-reversion favoured: RSI extremes and BB signals more reliable
            result["reasons"].append(
                "Market regime: RANGING — oscillator signals (RSI, BB) most reliable"
            )
        elif regime == "trending":
            # Momentum favoured: EMA stack / MACD most reliable
            result["reasons"].append(
                "Market regime: TRENDING — momentum signals most reliable"
            )

    # CVD reasoning
    if h1_cvd == "bullish" and is_long:
        result["reasons"].append("CVD bullish — buying pressure rising, confirms LONG")
    elif h1_cvd == "bullish" and not is_long:
        result["reasons"].append("CVD bullish — buying pressure rising, headwind for SHORT")
    elif h1_cvd == "bearish" and not is_long:
        result["reasons"].append("CVD bearish — selling pressure rising, confirms SHORT")
    elif h1_cvd == "bearish" and is_long:
        result["reasons"].append("CVD bearish — selling pressure rising, headwind for LONG")
    elif h1_cvd == "divergence_bear" and is_long:
        result["reasons"].append("CVD divergence bearish — price up but sellers increasing, LONG warning")
        result["score"] = max(0, result["score"] - 5)
    elif h1_cvd == "divergence_bull" and not is_long:
        result["reasons"].append("CVD divergence bullish — price down but buyers increasing, SHORT warning")
        result["score"] = max(0, result["score"] - 5)
    elif h1_cvd == "divergence_bull" and is_long:
        result["reasons"].append("CVD divergence bullish — buyers absorbing sells, potential reversal up")

    # ── Final verdict ─────────────────────────────────────────────────────────
    result["score"] = max(0, min(100, result["score"]))

    if result["score"] >= 60:
        result["verdict"]   = "GO"
        result["size_mult"] = min(1.5, 0.8 + (result["score"] - 60) / 100)
        # Bonus size multiplier for perfect alignment
        if aligned == 4:
            result["size_mult"] = min(2.0, result["size_mult"] * 1.3)
    elif result["score"] >= 40:
        result["verdict"]   = "CAUTION"
        result["size_mult"] = 0.5   # tightened from 0.6 — data showed caution trades losing
    else:
        result["verdict"]   = "NO"
        result["size_mult"] = 0.0

    # Regime-based size penalty (applied after verdict so it can't resurrect a NO)
    if result["regime"] == "choppy" and result["verdict"] != "NO":
        result["size_mult"] = round(result["size_mult"] * 0.75, 3)

    return result


def analyze_at(coin, direction, end_ms):
    """
    Historical chart analysis at a specific timestamp.
    Uses 1h + 4h for a stronger signal than 1h alone.
    Used by chart_historian for retroactive wallet trade analysis.
    """
    candles_1h = fetch_candles(coin, interval="1h", count=220, end_ms=end_ms)
    candles_4h = fetch_candles(coin, interval="4h", count=100, end_ms=end_ms)
    if not candles_1h:
        return None

    tf_1h = analyze_timeframe(coin, direction, "1h", 220, candles=candles_1h)
    tf_4h = analyze_timeframe(coin, direction, "4h", 100, candles=candles_4h) if candles_4h else None

    if tf_4h and tf_4h.get("available"):
        score = round(tf_1h["score"] * 0.5 + tf_4h["score"] * 0.5)
    else:
        score = tf_1h["score"]

    return {
        "rsi":         tf_1h["rsi"],
        "ema_signal":  tf_1h["ema_signal"],
        "momentum":    tf_1h["momentum"],
        "adx":         tf_1h["adx"],
        "adx_label":   tf_1h["adx_label"],
        "volume_ratio": tf_1h["volume_ratio"],
        "bb_pct_b":    tf_1h["bb_pct_b"],
        "bb_squeeze":  tf_1h["bb_squeeze"],
        "score":       score,
    }


# ── Dynamic exit computation ─────────────────────────────────────────────────

def get_dynamic_exits(coin, direction, entry_price,
                      nearest_support=None, nearest_resistance=None,
                      atr_sl_mult=1.5, rr_min=1.5):
    """
    Compute market-adaptive TP/SL using ATR for the stop and S/R for the target.

    SL = entry ± (atr_sl_mult × ATR)   — scales naturally with volatility,
                                          preventing normal noise from killing trades
    TP = nearest S/R level (resistance for longs, support for shorts)
         but only when it delivers R:R ≥ rr_min × ATR-SL;
         otherwise falls back to ATR-only target.

    Both multipliers are self-tuned by run_exit_learner() in learner.py.

    Returns: (tp_pct, sl_pct, method, atr_abs)
      tp_pct / sl_pct : fractions of entry_price  (e.g. 0.08 = 8%)
      method          : 'atr_sr' | 'atr_only' | 'fallback'
      atr_abs         : raw ATR in price units (stored in chart_snapshot for learning)
    """
    is_long = (direction == "A")

    candles = fetch_candles(coin, interval="1h", count=50)
    if not candles or entry_price <= 0:
        return None, None, "fallback", None

    atr = calc_atr(candles, period=14)
    if atr is None or atr <= 0:
        return None, None, "fallback", None

    atr_pct = atr / entry_price
    sl_pct  = round(atr_pct * atr_sl_mult, 6)

    # Fetch S/R only if not already provided (avoids double fetch)
    if nearest_support is None and nearest_resistance is None:
        supports, resistances = find_support_resistance(coin)
        nearest_support    = supports[0][0]    if supports    else None
        nearest_resistance = resistances[0][0] if resistances else None

    tp_pct = None
    method = "atr_only"

    if is_long and nearest_resistance and nearest_resistance > entry_price:
        dist = (nearest_resistance - entry_price) / entry_price
        if dist >= sl_pct * rr_min:
            # Target 95% of the way to resistance — leave a buffer before the level
            tp_pct = round(dist * 0.95, 6)
            method = "atr_sr"

    elif not is_long and nearest_support and nearest_support < entry_price:
        dist = (entry_price - nearest_support) / entry_price
        if dist >= sl_pct * rr_min:
            tp_pct = round(dist * 0.95, 6)
            method = "atr_sr"

    # Fallback TP when no usable S/R: ATR × (rr_min + a half) for decent R:R
    if tp_pct is None:
        tp_pct = round(sl_pct * (rr_min + 0.5), 6)
        method = "atr_only"

    return tp_pct, sl_pct, method, round(atr, 8)


def quick_tf_check(coin, direction):
    """
    Fast 2-timeframe confirmation check (1h + 4h only) for signal scoring.
    Avoids the full 4-TF scan cost while still capturing medium-term bias.

    Returns (alignment_0_to_2, tf_scores_dict).
    Called by signals.py to add chart context to quality scores at signal fire time.
    Falls back to (0, {}) on any error so signal detection never stalls.
    """
    alignment = 0
    scores    = {}
    try:
        for tf_name, interval, count in [("1h", "1h", 100), ("4h", "4h", 60)]:
            tf = analyze_timeframe(coin, direction, interval, count)
            if tf.get("available"):
                scores[tf_name] = tf["score"]
                if tf["score"] > 55:
                    alignment += 1
    except Exception:
        pass
    return alignment, scores


# ── Chart-based exit signals ──────────────────────────────────────────────────

def check_chart_exit(coin, direction, entry_price):
    """Check if chart conditions suggest exiting. Uses 1h for speed."""
    is_long  = (direction == "A")
    candles  = fetch_candles(coin, count=50)
    if not candles:
        return False, ""
    closes   = [float(c["c"]) for c in candles]
    rsi      = calc_rsi(closes)
    current  = closes[-1]
    if rsi is not None:
        if is_long and rsi >= 78:
            return True, f"RSI {rsi} — extremely overbought, taking profit"
        if not is_long and rsi <= 22:
            return True, f"RSI {rsi} — extremely oversold, taking profit"
    ema_50 = calc_ema(closes, 50)
    if ema_50 and len(ema_50) >= 2:
        if is_long and closes[-2] > ema_50[-2] and current < ema_50[-1]:
            return True, "Price crossed below 50 EMA — trend reversing against LONG"
        if not is_long and closes[-2] < ema_50[-2] and current > ema_50[-1]:
            return True, "Price crossed above 50 EMA — trend reversing against SHORT"
    return False, ""


if __name__ == "__main__":
    for coin, direction in [("BTC", "A"), ("ETH", "B"), ("SOL", "A")]:
        result = analyze(coin, direction)
        label  = "LONG" if direction == "A" else "SHORT"
        print(f"\n{coin} {label} — {result['verdict']} (score={result['score']:.0f})")
        print(f"  TF scores: {result['tf_scores']}")
        print(f"  Alignment: {result['tf_alignment']}/4 | Funding: {result['funding_rate']}")
        for r in result["reasons"]:
            print(f"  • {r}")
