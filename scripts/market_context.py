"""
Market Context — reads the overall market mood before opening any trade.

Sources:
  1. Fear & Greed Index  — overall crypto sentiment (0-100, updates daily)
  2. BTC Dominance       — when BTC dominance rises, alts usually fall
  3. BTC 24h trend       — is the overall market going up or down today?
  4. BTC Funding Rate    — Hyperliquid 8h funding; positive = longs overcrowded
  5. BTC DVOL            — Deribit implied vol index; high = fear/uncertainty

The bot uses this to:
  - Reduce size or skip trades that go against the market mood
  - Boost confidence on trades that align with it
  - Go into "safe mode" during extreme readings

Cached for 1 hour — only hits the API once per hour, not every trade.
Funding rate cached for 30 minutes (changes every 8h, but spikes matter).
"""

import sys, os
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))

import requests
import time
from datetime import datetime

HL_INFO_API      = "https://api.hyperliquid.xyz/info"
FNG_API          = "https://api.alternative.me/fng/?limit=1"
COINGECKO_GLOBAL = "https://api.coingecko.com/api/v3/global"
DERIBIT_DVOL_API = "https://www.deribit.com/api/v2/public/get_volatility_index_data"
CACHE_SECONDS    = 3600   # refresh every hour
FUNDING_CACHE_S  = 1800   # refresh funding rate every 30 min

# In-memory cache
_cache = {
    "fng_score":         None,
    "fng_label":         None,
    "btc_dominance":     None,
    "btc_dom_prev":      None,   # previous reading to detect rising/falling
    "btc_trend_pct":     None,
    "btc_funding_rate":  None,   # latest 8h funding rate (decimal, e.g. 0.0001)
    "btc_dvol":          None,   # Deribit BTC implied vol index
    "last_updated":      0,
    "funding_updated":   0,      # separate funding refresh timer
}

# ── Per-coin OI cache ─────────────────────────────────────────────────────────
# Stores {coin: {"oi": float, "prev_oi": float, "updated": timestamp}}
# Refreshed every 5 minutes — short enough to catch spikes, long enough not to spam API
_oi_cache = {}
_oi_all_updated = 0
OI_CACHE_SECONDS = 300   # 5 minutes

# OI change thresholds for signal classification
OI_SPIKE_PCT    =  0.12   # OI up 12%+ since last check = money flowing in = confirming
OI_DROP_PCT     = -0.10   # OI down 10%+ = positions closing = warning
OI_LIQCASC_PCT  = -0.20   # OI down 20%+ with price move = likely liquidation cascade


def _fetch_all_oi():
    """
    Fetch open interest for all coins in one call via metaAndAssetCtxs.
    Returns dict: {coin: oi_usd}
    """
    try:
        resp = requests.post(HL_INFO_API,
                             json={"type": "metaAndAssetCtxs"},
                             timeout=10)
        if resp.status_code != 200:
            return {}
        data = resp.json()
        # data = [meta, [assetCtx, ...]]
        meta      = data[0].get("universe", [])
        asset_ctxs = data[1] if len(data) > 1 else []
        result = {}
        for i, ctx in enumerate(asset_ctxs):
            if i >= len(meta):
                break
            coin = meta[i].get("name", "")
            oi   = ctx.get("openInterest")
            mid  = ctx.get("midPx")
            if coin and oi is not None and mid is not None:
                try:
                    result[coin] = float(oi) * float(mid)   # OI in USD
                except Exception:
                    pass
        return result
    except Exception:
        return {}


def _refresh_oi_if_stale():
    global _oi_all_updated
    now = time.time()
    if now - _oi_all_updated < OI_CACHE_SECONDS:
        return
    fresh = _fetch_all_oi()
    if not fresh:
        return
    for coin, oi_usd in fresh.items():
        prev = _oi_cache.get(coin, {}).get("oi")
        _oi_cache[coin] = {
            "oi":      oi_usd,
            "prev_oi": prev if prev is not None else oi_usd,
            "updated": now,
        }
    _oi_all_updated = now


def get_oi_signal(coin, direction):
    """
    Returns OI context for a coin relative to its last reading:

      'confirming'  — OI rising 12%+, money flowing in, signal supported
      'neutral'     — OI stable, no special read
      'warning'     — OI dropping 10%+, positions closing, reduce conviction
      'liq_cascade' — OI down 20%+, likely forced liquidations, avoid entry

    Also returns the raw OI change % for logging.
    """
    _refresh_oi_if_stale()
    entry = _oi_cache.get(coin)
    if not entry or entry.get("prev_oi", 0) == 0:
        return "neutral", 0.0

    oi      = entry["oi"]
    prev_oi = entry["prev_oi"]
    chg_pct = (oi - prev_oi) / prev_oi if prev_oi > 0 else 0.0

    if chg_pct <= OI_LIQCASC_PCT:
        return "liq_cascade", round(chg_pct * 100, 1)
    if chg_pct <= OI_DROP_PCT:
        return "warning", round(chg_pct * 100, 1)
    if chg_pct >= OI_SPIKE_PCT:
        return "confirming", round(chg_pct * 100, 1)
    return "neutral", round(chg_pct * 100, 1)


def get_oi_size_mult(coin, direction):
    """
    Returns a size multiplier based on OI signal:
      confirming  → 1.15x  (OI rising, more confidence)
      neutral     → 1.00x
      warning     → 0.80x  (positions closing, reduce size)
      liq_cascade → 0.50x  (forced liquidations, very cautious)
    """
    signal, _ = get_oi_signal(coin, direction)
    return {"confirming": 1.15, "neutral": 1.00, "warning": 0.80, "liq_cascade": 0.50}.get(signal, 1.0)


# ── Fetchers ──────────────────────────────────────────────────────────────────

def _fetch_fng():
    try:
        resp = requests.get(FNG_API, timeout=5)
        data = resp.json()["data"][0]
        return int(data["value"]), data["value_classification"]
    except Exception:
        return None, None


def _fetch_btc_trend():
    """Get BTC 24h price change % from Hyperliquid candles."""
    try:
        end_ms   = int(time.time() * 1000)
        start_ms = end_ms - (25 * 3600 * 1000)  # 25h back
        resp = requests.post(HL_INFO_API, json={
            "type": "candleSnapshot",
            "req": {"coin": "BTC", "interval": "1h", "startTime": start_ms, "endTime": end_ms}
        }, timeout=8)
        candles = resp.json()
        if candles and len(candles) >= 24:
            price_24h_ago = float(candles[-24]["c"])
            price_now     = float(candles[-1]["c"])
            return round((price_now - price_24h_ago) / price_24h_ago * 100, 2)
    except Exception:
        pass
    return None


def _fetch_btc_dominance():
    """
    Real BTC market cap dominance % from CoinGecko (free, no key needed).
    Returns the BTC dominance percentage (e.g. 54.3).
    """
    try:
        resp = requests.get(COINGECKO_GLOBAL, timeout=8)
        data = resp.json()["data"]
        return round(data["market_cap_percentage"]["btc"], 2)
    except Exception:
        return None


def _fetch_btc_funding_rate():
    """
    Latest BTC perpetual funding rate from Hyperliquid.
    Returns the most recent 8h rate as a float (e.g. 0.0001 = 0.01%/8h).
    Positive = longs paying shorts (market over-long).
    Negative = shorts paying longs (market over-short).
    """
    try:
        end_ms   = int(time.time() * 1000)
        start_ms = end_ms - (2 * 3600 * 1000)   # last 2 hours to get recent entry
        resp = requests.post(HL_INFO_API, json={
            "type": "fundingHistory",
            "coin": "BTC",
            "startTime": start_ms,
        }, timeout=8)
        entries = resp.json()
        if entries and isinstance(entries, list):
            latest = entries[-1]
            return float(latest.get("fundingRate", 0))
    except Exception:
        pass
    return None


def _fetch_btc_dvol():
    """
    Deribit BTC implied volatility index (DVOL), analogous to VIX for crypto.
    Returns the current DVOL value (e.g. 55.0 = 55% annualized IV).
    High DVOL (>70) = market fearful / expecting big moves.
    Low DVOL (<30)  = complacency, vol likely to spike.
    Normal range:    40-65 for BTC.
    """
    try:
        end_ms   = int(time.time() * 1000)
        start_ms = end_ms - (2 * 3600 * 1000)
        resp = requests.get(DERIBIT_DVOL_API, params={
            "currency":        "BTC",
            "start_timestamp": start_ms,
            "end_timestamp":   end_ms,
            "resolution":      3600,
        }, timeout=8)
        data = resp.json().get("result", {}).get("data", [])
        if data:
            # data entries: [timestamp, open, high, low, close]
            return round(float(data[-1][4]), 1)   # latest close
    except Exception:
        pass
    return None


def _refresh_funding_if_stale():
    """Refresh funding rate and DVOL on their own 30-min timer."""
    now = time.time()
    if now - _cache["funding_updated"] < FUNDING_CACHE_S:
        return
    rate = _fetch_btc_funding_rate()
    dvol = _fetch_btc_dvol()
    if rate is not None:
        _cache["btc_funding_rate"] = rate
    if dvol is not None:
        _cache["btc_dvol"] = dvol
    _cache["funding_updated"] = now


# ── Main context builder ──────────────────────────────────────────────────────

def get_market_context(force_refresh=False):
    """
    Returns current market context dict. Cached for 1 hour.

    Keys:
        fng_score        : 0-100
        fng_label        : 'Extreme Fear' | 'Fear' | 'Neutral' | 'Greed' | 'Extreme Greed'
        btc_trend_pct    : BTC 24h % change
        btc_funding_rate : latest 8h perpetual funding rate (decimal)
        btc_dvol         : Deribit BTC implied vol index
        mood             : 'risk_on' | 'neutral' | 'risk_off'
        long_bias        : 1.0 = neutral, >1 = market favors longs, <1 = favors shorts
        short_bias       : 1.0 = neutral, >1 = market favors shorts
        safe_mode        : True = extreme reading, be very selective
        summary          : plain English one-liner
    """
    now = time.time()

    # Funding/DVOL refresh runs on its own 30-min timer regardless of main cache
    _refresh_funding_if_stale()

    if not force_refresh and _cache["last_updated"] > 0 and (now - _cache["last_updated"]) < CACHE_SECONDS:
        return _build_context_from_cache()

    # Full hourly refresh
    score, label = _fetch_fng()
    btc_trend    = _fetch_btc_trend()
    new_dom      = _fetch_btc_dominance()

    _cache["btc_dom_prev"]  = _cache["btc_dominance"]  # save previous reading
    _cache["fng_score"]     = score
    _cache["fng_label"]     = label
    _cache["btc_trend_pct"] = btc_trend
    _cache["btc_dominance"] = new_dom
    _cache["last_updated"]  = now

    return _build_context_from_cache()


def _build_context_from_cache():
    score        = _cache["fng_score"]
    label        = _cache["fng_label"] or "Unknown"
    btc_trend    = _cache["btc_trend_pct"]
    btc_dom      = _cache["btc_dominance"]
    btc_dom_prev = _cache["btc_dom_prev"]
    funding_rate = _cache.get("btc_funding_rate")
    dvol         = _cache.get("btc_dvol")
    btc_dom_change = round(btc_dom - btc_dom_prev, 2) if (btc_dom and btc_dom_prev) else 0.0

    context = {
        "fng_score":         score,
        "fng_label":         label,
        "btc_trend_pct":     btc_trend,
        "btc_dominance":     btc_dom,
        "btc_dom_change":    btc_dom_change,
        "btc_funding_rate":  funding_rate,
        "btc_dvol":          dvol,
        "mood":              "neutral",
        "long_bias":         1.0,
        "short_bias":        1.0,
        "safe_mode":         False,
        "summary":           "Market context unavailable",
    }

    if score is None:
        return context

    # ── Fear & Greed → mood and bias ─────────────────────────────────────────
    # Contrarian logic: extreme fear = oversold, good to buy
    #                   extreme greed = overbought, good to short
    if score <= 15:
        # Extreme Fear — market is panicking, could bounce but risky
        context["mood"]      = "risk_off"
        context["long_bias"] = 0.7   # reduce long size — could go lower
        context["short_bias"]= 0.8   # shorts risky too — bounce possible
        context["safe_mode"] = True
        context["summary"]   = f"Extreme Fear ({score}) — market panicking, reduce all sizes, wait for stabilization"

    elif score <= 30:
        # Fear — cautious, slight contrarian long lean
        context["mood"]      = "risk_off"
        context["long_bias"] = 0.85  # slightly reduced longs
        context["short_bias"]= 1.0
        context["summary"]   = f"Fear ({score}) — market nervous, prefer shorts or wait for chart confirmation on longs"

    elif score <= 45:
        # Mild Fear — near neutral
        context["mood"]      = "neutral"
        context["long_bias"] = 0.95
        context["short_bias"]= 1.0
        context["summary"]   = f"Mild Fear ({score}) — slightly cautious, normal trading"

    elif score <= 55:
        # Neutral
        context["mood"]      = "neutral"
        context["long_bias"] = 1.0
        context["short_bias"]= 1.0
        context["summary"]   = f"Neutral ({score}) — balanced market, follow chart signals"

    elif score <= 70:
        # Greed — market confident
        context["mood"]      = "risk_on"
        context["long_bias"] = 1.1   # market momentum favors longs
        context["short_bias"]= 0.9
        context["summary"]   = f"Greed ({score}) — market confident, longs favored but watch for reversal"

    elif score <= 85:
        # High Greed
        context["mood"]      = "risk_on"
        context["long_bias"] = 1.0
        context["short_bias"]= 1.1   # starting to favor shorts (overbought)
        context["summary"]   = f"High Greed ({score}) — market extended, be cautious on new longs"

    else:
        # Extreme Greed — market overheated
        context["mood"]      = "risk_on"
        context["long_bias"] = 0.7   # reduce longs — likely near top
        context["short_bias"]= 1.2   # favor shorts
        context["safe_mode"] = True
        context["summary"]   = f"Extreme Greed ({score}) — market overheated, reduce sizes, favor shorts"

    # ── BTC trend adjustment ─────────────────────────────────────────────────
    if btc_trend is not None:
        if btc_trend <= -5:
            # BTC dumping hard — everything is probably falling
            context["long_bias"]  *= 0.8
            context["short_bias"] *= 1.1
            context["summary"]   += f" | BTC down {btc_trend:.1f}% today — market-wide selling"
        elif btc_trend >= 5:
            # BTC pumping — market-wide risk on
            context["long_bias"]  *= 1.1
            context["short_bias"] *= 0.9
            context["summary"]   += f" | BTC up +{btc_trend:.1f}% today — market-wide buying"
        else:
            context["summary"] += f" | BTC {btc_trend:+.1f}% today"

    # ── BTC dominance note ───────────────────────────────────────────────────
    if btc_dom is not None:
        dom_str = f" | BTC dom {btc_dom:.1f}%"
        if btc_dom_change > 0.3:
            dom_str += f" ↑+{btc_dom_change:.1f}% (alts under pressure)"
        elif btc_dom_change < -0.3:
            dom_str += f" ↓{btc_dom_change:.1f}% (alt season forming)"
        context["summary"] += dom_str

    # ── BTC funding rate adjustment ───────────────────────────────────────────
    # Positive funding = longs overcrowded → fade longs, favor shorts
    # Negative funding = shorts overcrowded → fade shorts, favor longs
    if funding_rate is not None:
        fr_pct = funding_rate * 100   # convert to percent (e.g. 0.01%)
        if funding_rate >= 0.0005:   # ≥0.05%/8h — longs very overcrowded
            context["long_bias"]  *= 0.85
            context["short_bias"] *= 1.10
            context["summary"]   += f" | Funding +{fr_pct:.3f}% (longs overcrowded, shorts favored)"
        elif funding_rate >= 0.0002:  # ≥0.02%/8h — mild long bias in market
            context["long_bias"]  *= 0.95
            context["short_bias"] *= 1.05
            context["summary"]   += f" | Funding +{fr_pct:.3f}% (mild long crowding)"
        elif funding_rate <= -0.0003:  # ≤-0.03%/8h — shorts very overcrowded
            context["long_bias"]  *= 1.10
            context["short_bias"] *= 0.85
            context["summary"]   += f" | Funding {fr_pct:.3f}% (shorts overcrowded, longs favored)"
        elif funding_rate <= -0.0001:  # mild short crowding
            context["long_bias"]  *= 1.05
            context["short_bias"] *= 0.95
            context["summary"]   += f" | Funding {fr_pct:.3f}% (mild short crowding)"
        else:
            context["summary"]   += f" | Funding {fr_pct:+.3f}%"

    # ── Deribit DVOL (implied volatility index) ───────────────────────────────
    # High DVOL = market pricing in big moves = size down, be defensive
    # Low DVOL  = complacency = watch for vol expansion
    if dvol is not None:
        context["btc_dvol"] = dvol
        if dvol >= 80:
            # Very high fear/uncertainty — cut all sizes significantly
            context["long_bias"]  *= 0.75
            context["short_bias"] *= 0.75
            context["safe_mode"]   = True
            context["summary"]   += f" | DVOL {dvol:.0f} ⚠ (extreme vol, reduce all sizes)"
        elif dvol >= 65:
            # Elevated vol — be more cautious
            context["long_bias"]  *= 0.90
            context["short_bias"] *= 0.90
            context["summary"]   += f" | DVOL {dvol:.0f} (elevated vol, be selective)"
        elif dvol <= 25:
            # Suspiciously low vol — complacency, vol expansion likely
            context["summary"]   += f" | DVOL {dvol:.0f} (very low vol, watch for spike)"
        else:
            context["summary"]   += f" | DVOL {dvol:.0f}"

    # Clamp biases to reasonable range
    context["long_bias"]  = round(max(0.5, min(1.5, context["long_bias"])),  2)
    context["short_bias"] = round(max(0.5, min(1.5, context["short_bias"])), 2)

    return context


def get_altcoin_bias(context):
    """
    Extra size multiplier for altcoins (anything not BTC) based on BTC dominance change.
    When BTC dominance rises, altcoins bleed. When it falls, altcoins pump.
    Returns a multiplier: 0.7 – 1.2
    """
    dom_change = context.get("btc_dom_change", 0) or 0
    if dom_change > 0.8:
        return 0.70   # dominance spiking — alts getting crushed
    elif dom_change > 0.4:
        return 0.85   # dominance rising — alts under pressure
    elif dom_change > 0.15:
        return 0.95   # slight dominance rise — mild caution
    elif dom_change < -0.8:
        return 1.20   # dominance dropping fast — alt season
    elif dom_change < -0.4:
        return 1.10   # dominance falling — alts outperforming
    elif dom_change < -0.15:
        return 1.05   # slight dominance drop — slight alt tailwind
    return 1.0        # dominance stable — neutral


def get_size_multiplier(direction, context):
    """
    Returns a size multiplier for a trade given market context.
    direction: 'A' = long, 'B' = short
    """
    if direction == "A":
        return context["long_bias"]
    return context["short_bias"]


# ── Test ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    ctx = get_market_context(force_refresh=True)
    fr  = ctx.get("btc_funding_rate")
    dvol = ctx.get("btc_dvol")
    print(f"\nMarket Context:")
    print(f"  Fear & Greed:  {ctx['fng_score']} — {ctx['fng_label']}")
    print(f"  BTC 24h:       {ctx['btc_trend_pct']:+.2f}%" if ctx['btc_trend_pct'] else "  BTC 24h:       N/A")
    print(f"  BTC Funding:   {fr*100:+.4f}%/8h" if fr is not None else "  BTC Funding:   N/A")
    print(f"  BTC DVOL:      {dvol:.1f}" if dvol is not None else "  BTC DVOL:      N/A")
    print(f"  Mood:          {ctx['mood']}")
    print(f"  Long bias:     {ctx['long_bias']}x")
    print(f"  Short bias:    {ctx['short_bias']}x")
    print(f"  Safe mode:     {ctx['safe_mode']}")
    print(f"  Summary:       {ctx['summary']}")
