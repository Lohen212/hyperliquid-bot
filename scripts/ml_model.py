"""
Phase 2 ML Model — Signal Confidence Scorer
============================================
Trains a gradient boosting classifier on closed trade history to predict
whether a new signal is likely to win or lose.

Outputs ml_confidence (0.0–1.0) used as a position sizing multiplier:
  ≥ 0.65 → size × 1.20  (high confidence)
  ≥ 0.50 → size × 1.00  (neutral)
  ≥ 0.40 → size × 0.80  (low confidence)
  <  0.40 → size × 0.60  (very low — near skip)

Retrains automatically when:
  - 25 new closed trades since last training
  - Model accuracy on recent 30 trades drops below 52%

Uses sklearn HistGradientBoostingClassifier:
  - Handles missing values natively (NaN safe)
  - No scaling required
  - Fast on small datasets
  - Comparable to XGBoost for tabular data

Walk-forward validation:
  - Trains on all data except most recent 30 trades
  - Validates on most recent 30 trades
  - Always uses chronological split (no look-ahead)
"""

import sys, os, pickle, json
sys.path.insert(0, os.path.expanduser("~/Library/Python/3.9/lib/python/site-packages"))
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np
from datetime import datetime, timezone

try:
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.metrics import accuracy_score, classification_report
    _SKLEARN_OK = True
except ImportError:
    _SKLEARN_OK = False

from db import get_connection

# ── Paths ──────────────────────────────────────────────────────────────────────
_MODEL_DIR  = os.path.join(os.path.dirname(__file__), "..", "data")
_MODEL_PATH = os.path.join(_MODEL_DIR, "ml_model.pkl")
_META_PATH  = os.path.join(_MODEL_DIR, "ml_model_meta.json")
_LOG_PATH   = os.path.join(_MODEL_DIR, "ml_model.log")

# ── Config ─────────────────────────────────────────────────────────────────────
MIN_TRAIN_ROWS       = 60    # minimum labelled trades before training
RETRAIN_EVERY_N      = 25    # retrain after this many new closed trades
RETRAIN_IF_ACC_BELOW = 0.52  # force retrain if recent accuracy drops here
VALIDATION_WINDOW    = 30    # most recent N trades held out for validation
TRAIN_WINDOW         = 200   # max training rows (rolling — recency bias)
CONFIDENCE_HIGH      = 0.65
CONFIDENCE_LOW       = 0.40

# Size multipliers keyed by confidence band
CONFIDENCE_SIZE_MAP = [
    (CONFIDENCE_HIGH, 1.20),
    (0.50,            1.00),
    (CONFIDENCE_LOW,  0.80),
    (0.0,             0.60),
]

# ── Logging ────────────────────────────────────────────────────────────────────

def _log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with open(_LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    if sys.stdout.isatty():
        print(line, flush=True)


# ── Feature extraction ─────────────────────────────────────────────────────────

# Categorical encodings — fixed so model stays consistent across retrains
DIRECTION_ENC   = {"A": 1, "B": 0}
VERDICT_ENC     = {"GO": 2, "CAUTION": 1, "NO": 0}
ADX_ENC         = {"strong": 3, "trending": 2, "weak": 1, "choppy": 0, "unknown": -1}
EMA_ENC         = {"above": 1, "below": 0, "unknown": -1}
REGIME_ENC      = {"trending": 2, "ranging": 1, "choppy": 0, "unknown": -1}
CVD_ENC         = {"bullish": 2, "divergence_bull": 1, "neutral": 0,
                   "divergence_bear": -1, "bearish": -2}
CONVICTION_ENC  = {"chart": 2, "standard": 1, "watch": 0, "weak": 0}

# Top coins by trade volume — label-encoded (unknown → -1)
_COIN_LIST = [
    "BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "AVAX", "LINK", "SUI",
    "HYPE", "MON", "ENA", "FARTCOIN", "PUMP", "LTC", "BCH", "APT", "ARB",
    "WLD", "INJ", "SNX", "CRV", "AAVE", "UNI", "NEAR", "FIL", "SEI",
    "STX", "RSR", "TRX", "kLUNC", "USTC", "TRB", "WLFI", "BRETT", "ONDO",
]
COIN_ENC = {c: i for i, c in enumerate(_COIN_LIST)}


def extract_features(row_dict):
    """
    Convert a chart_snapshots row (dict) into a fixed-length feature vector.
    Returns numpy array of shape (N_FEATURES,). Missing values become np.nan.

    Feature order (32 features):
      0  chart_score          — composite TA score (0-100)
      1  tf_alignment         — timeframes aligned (0-4)
      2  direction_enc        — long=1, short=0
      3  rsi                  — RSI (0-100), nan if missing
      4  adx_enc              — ADX label encoded
      5  adx_val              — raw ADX value, nan if missing
      6  volume_ratio         — vol vs average
      7  bb_pct_b             — Bollinger %B, nan if missing
      8  bb_squeeze           — 0/1
      9  momentum             — price momentum %
      10 tf_15m               — 15m score, nan if missing
      11 tf_1h                — 1h score, nan if missing
      12 tf_4h                — 4h score, nan if missing
      13 tf_1d                — 1d score, nan if missing
      14 funding_rate         — funding rate, nan if missing
      15 atr_pct              — ATR as % of price, nan if missing
      16 verdict_enc          — GO/CAUTION/NO encoded
      17 ema_enc              — above/below EMA200
      18 regime_enc           — trending/ranging/choppy
      19 cvd_enc              — CVD signal encoded
      20 coin_enc             — coin label encoded
      21 conviction_enc       — chart/standard/watch encoded
      22 is_long              — 1 if direction=A
      23 score_x_align        — chart_score × tf_alignment (interaction)
      24 rsi_distance         — distance from 50 (extremity)
      25 tf_spread            — max-min of available TF scores
      26 high_conviction      — 1 if score>70 AND align>=3
      27 rsi_overbought       — 1 if rsi>65 and long, or rsi<35 and short
      28 adx_choppy           — 1 if adx_label=choppy
      29 funding_headwind     — 1 if funding signal is headwind direction
      30 score_tier           — 0-3 (NO/CAUTION/OK/GO) from score
      31 align_tier           — 0-3 (0/1/2-3/4 aligned)
    """
    def _f(key, default=np.nan):
        v = row_dict.get(key)
        if v is None or v == "" or v != v:  # nan check
            return default
        try:
            return float(v)
        except (TypeError, ValueError):
            return default

    def _e(key, enc_dict, default=-1):
        v = row_dict.get(key)
        return float(enc_dict.get(v, default))

    score       = _f("chart_score", 50.0)
    tf_align    = _f("tf_alignment", 0.0)
    direction   = _e("direction", DIRECTION_ENC, 0)
    rsi         = _f("rsi")
    adx_enc     = _e("adx_label", ADX_ENC)
    adx_val     = _f("adx")
    vol_ratio   = _f("volume_ratio", 1.0)
    bb_pct_b    = _f("bb_pct_b")
    bb_squeeze  = _f("bb_squeeze", 0.0)
    momentum    = _f("momentum", 0.0)
    tf_15m      = _f("tf_15m_score")
    tf_1h       = _f("tf_1h_score")
    tf_4h       = _f("tf_4h_score")
    tf_1d       = _f("tf_1d_score")
    funding     = _f("funding_rate")
    atr         = _f("atr")
    entry_price = _f("entry_price", 1.0)
    atr_pct     = (atr / entry_price * 100) if not np.isnan(atr) and entry_price > 0 else np.nan
    verdict_enc = _e("chart_verdict", VERDICT_ENC, 1)
    ema_enc     = _e("ema_signal", EMA_ENC)
    regime_enc  = _e("regime", REGIME_ENC)
    cvd_enc     = _e("cvd_signal", CVD_ENC)
    coin_enc    = float(COIN_ENC.get(row_dict.get("coin", ""), -1))
    conv_enc    = _e("conviction_tier", CONVICTION_ENC)

    is_long     = 1.0 if row_dict.get("direction") == "A" else 0.0

    # Interaction features
    score_x_align  = score * tf_align / 4.0  # normalise alignment
    rsi_dist       = abs(rsi - 50.0) if not np.isnan(rsi) else np.nan
    tf_vals        = [x for x in [tf_15m, tf_1h, tf_4h, tf_1d] if not np.isnan(x)]
    tf_spread      = (max(tf_vals) - min(tf_vals)) if len(tf_vals) >= 2 else np.nan
    high_conv      = 1.0 if (score > 70 and tf_align >= 3) else 0.0
    rsi_ob         = 0.0
    if not np.isnan(rsi):
        if is_long and rsi > 65:    rsi_ob = 1.0
        elif not is_long and rsi < 35: rsi_ob = 1.0
    adx_choppy     = 1.0 if row_dict.get("adx_label") == "choppy" else 0.0
    funding_hw     = 0.0
    if not np.isnan(funding):
        if is_long and funding > 0.0005:       funding_hw = 1.0
        elif not is_long and funding < -0.0005: funding_hw = 1.0
    score_tier     = 0.0 if score < 40 else (1.0 if score < 55 else (2.0 if score < 70 else 3.0))
    align_tier     = 0.0 if tf_align == 0 else (1.0 if tf_align == 1 else (2.0 if tf_align <= 3 else 3.0))

    return np.array([
        score, tf_align, direction, rsi, adx_enc, adx_val,
        vol_ratio, bb_pct_b, bb_squeeze, momentum,
        tf_15m, tf_1h, tf_4h, tf_1d, funding, atr_pct,
        verdict_enc, ema_enc, regime_enc, cvd_enc,
        coin_enc, conv_enc, is_long,
        score_x_align, rsi_dist, tf_spread,
        high_conv, rsi_ob, adx_choppy, funding_hw,
        score_tier, align_tier,
    ], dtype=float)


N_FEATURES = 32


# ── Data loading ───────────────────────────────────────────────────────────────

def load_training_data(conn, limit=TRAIN_WINDOW):
    """
    Load feature matrix X and label vector y from chart_snapshots + paper_trades.
    Returns (X, y, row_dicts) — X is (n, N_FEATURES), y is (n,) binary.
    Only uses closed trades with non-zero PnL and known outcome.
    Ordered chronologically — do NOT shuffle (walk-forward integrity).
    """
    c = conn.cursor()
    c.execute("""
        SELECT
            cs.chart_score, cs.tf_alignment, cs.direction,
            cs.rsi, cs.adx_label, cs.adx, cs.volume_ratio,
            cs.bb_pct_b, cs.bb_squeeze, cs.momentum,
            cs.tf_15m_score, cs.tf_1h_score, cs.tf_4h_score, cs.tf_1d_score,
            cs.funding_rate, cs.atr, cs.entry_price,
            cs.chart_verdict, cs.ema_signal,
            cs.outcome, cs.coin, cs.conviction_tier,
            cs.recorded_at,
            pt.tags
        FROM chart_snapshots cs
        JOIN paper_trades pt ON cs.trade_id = pt.id
        WHERE pt.status='closed'
          AND pt.pnl IS NOT NULL AND pt.pnl != 0
          AND cs.outcome IN ('win', 'loss')
        ORDER BY cs.recorded_at ASC
        LIMIT ?
    """, (limit,))
    rows = c.fetchall()
    cols = [
        "chart_score", "tf_alignment", "direction",
        "rsi", "adx_label", "adx", "volume_ratio",
        "bb_pct_b", "bb_squeeze", "momentum",
        "tf_15m_score", "tf_1h_score", "tf_4h_score", "tf_1d_score",
        "funding_rate", "atr", "entry_price",
        "chart_verdict", "ema_signal",
        "outcome", "coin", "conviction_tier",
        "recorded_at", "tags"
    ]

    # Enrich with regime/CVD from tags if available
    row_dicts = []
    for row in rows:
        d = dict(zip(cols, row))
        tags = d.get("tags") or ""
        # Extract regime/CVD from tags if snapshot predates Phase 1
        for tag in tags.split(","):
            tag = tag.strip()
            if tag.startswith("regime:"):
                d.setdefault("regime", tag.split(":", 1)[1])
            if tag.startswith("cvd:"):
                d.setdefault("cvd_signal", tag.split(":", 1)[1])
        row_dicts.append(d)

    if not row_dicts:
        return None, None, []

    X = np.array([extract_features(d) for d in row_dicts])
    y = np.array([1 if d["outcome"] == "win" else 0 for d in row_dicts])
    return X, y, row_dicts


# ── Training ───────────────────────────────────────────────────────────────────

def train(conn, verbose=True):
    """
    Train the model on all available labelled data.
    Walk-forward: trains on [0 : -VALIDATION_WINDOW], validates on [-VALIDATION_WINDOW:].
    Saves model + metadata. Returns accuracy on validation set.
    """
    if not _SKLEARN_OK:
        _log("ERROR: scikit-learn not installed")
        return None

    X, y, rows = load_training_data(conn)
    if X is None or len(X) < MIN_TRAIN_ROWS:
        _log(f"Not enough data to train ({len(X) if X is not None else 0} rows, need {MIN_TRAIN_ROWS})")
        return None

    n = len(X)
    val_size   = min(VALIDATION_WINDOW, max(10, n // 5))
    train_size = n - val_size

    X_train, y_train = X[:train_size], y[:train_size]
    X_val,   y_val   = X[train_size:], y[train_size:]

    model = HistGradientBoostingClassifier(
        max_iter=200,
        learning_rate=0.05,
        max_depth=4,
        min_samples_leaf=8,
        l2_regularization=1.0,
        random_state=42,
        early_stopping=True,
        validation_fraction=0.15,
        n_iter_no_change=20,
        class_weight="balanced",
    )
    model.fit(X_train, y_train)

    val_preds = model.predict(X_val)
    val_proba = model.predict_proba(X_val)[:, 1]
    val_acc   = accuracy_score(y_val, val_preds)
    train_acc = accuracy_score(y_train, model.predict(X_train))

    # Save model
    os.makedirs(_MODEL_DIR, exist_ok=True)
    with open(_MODEL_PATH, "wb") as f:
        pickle.dump(model, f)

    # Save metadata
    meta = {
        "trained_at":     datetime.now(timezone.utc).isoformat(),
        "n_train":        train_size,
        "n_val":          val_size,
        "train_accuracy": round(train_acc, 4),
        "val_accuracy":   round(val_acc, 4),
        "total_rows":     n,
        "win_rate_train": round(float(y_train.mean()), 4),
        "win_rate_val":   round(float(y_val.mean()), 4),
        "last_trade_at":  rows[-1]["recorded_at"] if rows else None,
        "closed_trades_at_train": n,
    }
    with open(_META_PATH, "w") as f:
        json.dump(meta, f, indent=2)

    if verbose:
        _log(f"── ML Model trained ─────────────────────────────────────────")
        _log(f"  Rows: {train_size} train + {val_size} val = {n} total")
        _log(f"  Train accuracy:      {train_acc*100:.1f}%")
        _log(f"  Validation accuracy: {val_acc*100:.1f}%")
        _log(f"  Val win rate:        {y_val.mean()*100:.1f}%")
        # Confidence calibration check
        high_conf  = val_proba >= CONFIDENCE_HIGH
        if high_conf.sum() > 0:
            _log(f"  High-conf (≥{CONFIDENCE_HIGH}) trades: {high_conf.sum()} — "
                 f"actual WR: {y_val[high_conf].mean()*100:.1f}%")
        low_conf = val_proba < CONFIDENCE_LOW
        if low_conf.sum() > 0:
            _log(f"  Low-conf  (<{CONFIDENCE_LOW}) trades:  {low_conf.sum()} — "
                 f"actual WR: {y_val[low_conf].mean()*100:.1f}%")

    return val_acc


# ── Model loading + prediction ─────────────────────────────────────────────────

_model_cache = None
_model_mtime = None


def _load_model():
    """Load model from disk, cache in memory. Reload if file changed."""
    global _model_cache, _model_mtime
    if not os.path.exists(_MODEL_PATH):
        return None
    try:
        mtime = os.path.getmtime(_MODEL_PATH)
        if _model_cache is None or mtime != _model_mtime:
            with open(_MODEL_PATH, "rb") as f:
                _model_cache = pickle.load(f)
            _model_mtime = mtime
        return _model_cache
    except Exception:
        return None


def predict_confidence(features_dict):
    """
    Predict win probability for a trade about to be opened.

    features_dict should contain the chart analysis dict plus:
      coin, direction, conviction_tier

    Returns float 0.0–1.0. Returns 0.5 (neutral) if model not ready.
    """
    model = _load_model()
    if model is None:
        return 0.5   # model not trained yet — neutral

    try:
        feat = extract_features(features_dict).reshape(1, -1)
        # Replace inf/-inf with nan
        feat[~np.isfinite(feat)] = np.nan
        proba = model.predict_proba(feat)[0][1]
        return float(round(proba, 4))
    except Exception as e:
        return 0.5


def confidence_to_size_mult(confidence):
    """
    Convert ml_confidence to a position size multiplier.
    Bands are defined in CONFIDENCE_SIZE_MAP.
    """
    for threshold, mult in CONFIDENCE_SIZE_MAP:
        if confidence >= threshold:
            return mult
    return 0.60


# ── Auto-retrain trigger ───────────────────────────────────────────────────────

def should_retrain(conn):
    """
    Returns (bool, reason_str).
    True if:
      1. No model exists yet and MIN_TRAIN_ROWS are available
      2. RETRAIN_EVERY_N new closed trades since last training
      3. Recent accuracy on last VALIDATION_WINDOW trades drops below threshold
    """
    c = conn.cursor()

    # Count total usable training rows
    c.execute("""
        SELECT COUNT(*) FROM chart_snapshots cs
        JOIN paper_trades pt ON cs.trade_id = pt.id
        WHERE pt.status='closed' AND pt.pnl IS NOT NULL AND pt.pnl != 0
          AND cs.outcome IN ('win','loss')
    """)
    total_rows = c.fetchone()[0] or 0

    # No model yet
    if not os.path.exists(_MODEL_PATH):
        if total_rows >= MIN_TRAIN_ROWS:
            return True, f"no model yet, {total_rows} rows available"
        return False, f"no model, only {total_rows}/{MIN_TRAIN_ROWS} rows"

    # Load metadata
    try:
        with open(_META_PATH) as f:
            meta = json.load(f)
        rows_at_train = meta.get("closed_trades_at_train", 0)
    except Exception:
        return True, "metadata missing — retrain"

    # New trades trigger
    new_trades = total_rows - rows_at_train
    if new_trades >= RETRAIN_EVERY_N:
        return True, f"{new_trades} new trades since last training"

    # Accuracy drop trigger — check recent prediction performance
    model = _load_model()
    if model and total_rows >= MIN_TRAIN_ROWS + VALIDATION_WINDOW:
        X, y, _ = load_training_data(conn, limit=VALIDATION_WINDOW * 2)
        if X is not None and len(X) >= VALIDATION_WINDOW:
            X_recent = X[-VALIDATION_WINDOW:]
            y_recent = y[-VALIDATION_WINDOW:]
            try:
                preds   = model.predict(X_recent)
                acc     = accuracy_score(y_recent, preds)
                if acc < RETRAIN_IF_ACC_BELOW:
                    return True, f"accuracy dropped to {acc*100:.1f}% on recent trades"
            except Exception:
                pass

    return False, f"no retrain needed ({new_trades}/{RETRAIN_EVERY_N} new trades)"


def maybe_retrain(conn, verbose=False):
    """
    Called from the learner cycle. Retrains if needed.
    Returns True if retrained.
    """
    needs, reason = should_retrain(conn)
    if needs:
        _log(f"Retraining ML model: {reason}")
        acc = train(conn, verbose=True)
        if acc is not None:
            _log(f"ML model retrained — val accuracy: {acc*100:.1f}%")
            return True
        else:
            _log("ML model retrain failed — not enough data")
    elif verbose:
        _log(f"ML model: {reason}")
    return False


# ── Model report ───────────────────────────────────────────────────────────────

def print_model_report(conn):
    """Print a summary of model status and recent performance."""
    if not os.path.exists(_META_PATH):
        print("No model trained yet.")
        return

    with open(_META_PATH) as f:
        meta = json.load(f)

    print(f"\n{'═'*50}")
    print(f"  🤖  ML MODEL REPORT")
    print(f"{'═'*50}")
    print(f"  Trained:       {meta.get('trained_at','?')[:16]}")
    print(f"  Training rows: {meta.get('n_train','?')}")
    print(f"  Val rows:      {meta.get('n_val','?')}")
    print(f"  Train acc:     {meta.get('train_accuracy',0)*100:.1f}%")
    print(f"  Val acc:       {meta.get('val_accuracy',0)*100:.1f}%")

    needs, reason = should_retrain(conn)
    print(f"  Retrain:       {'⚠️ YES — ' + reason if needs else '✅ ' + reason}")
    print(f"{'═'*50}\n")


# ── Entry point (standalone training) ─────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Train the ML signal confidence model")
    parser.add_argument("--force", action="store_true", help="Force retrain even if not needed")
    parser.add_argument("--report", action="store_true", help="Show model report only")
    args = parser.parse_args()

    conn = get_connection()

    if args.report:
        print_model_report(conn)
    elif args.force:
        print("Force retraining...")
        acc = train(conn, verbose=True)
        print(f"Done. Val accuracy: {acc*100:.1f}%" if acc else "Failed — not enough data")
    else:
        retrained = maybe_retrain(conn, verbose=True)
        if not retrained:
            print_model_report(conn)

    conn.close()
