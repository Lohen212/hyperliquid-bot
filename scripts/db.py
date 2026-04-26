import sqlite3
import os

DB_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "trades.db")


def get_connection():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")  # wait up to 30s if DB is locked by another thread
    conn.execute("PRAGMA wal_autocheckpoint=2000")  # checkpoint every 2000 pages (~8MB) to keep WAL small
    return conn


def init_db():
    conn = get_connection()
    c = conn.cursor()

    c.execute("""
        CREATE TABLE IF NOT EXISTS traders (
            address TEXT PRIMARY KEY,
            display_name TEXT,
            total_trades INTEGER DEFAULT 0,
            winning_trades INTEGER DEFAULT 0,
            win_rate REAL DEFAULT 0.0,
            avg_hold_seconds REAL DEFAULT 0.0,
            total_pnl REAL DEFAULT 0.0,
            last_updated TEXT
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            address TEXT NOT NULL,
            coin TEXT,
            side TEXT,
            size REAL,
            entry_price REAL,
            exit_price REAL,
            pnl REAL,
            open_time TEXT,
            close_time TEXT,
            hold_seconds REAL,
            UNIQUE(address, coin, open_time, size, entry_price),
            FOREIGN KEY (address) REFERENCES traders(address)
        )
    """)

    # Time-windowed stats per trader (30/90/180/365 days + all-time)
    c.execute("""
        CREATE TABLE IF NOT EXISTS trader_stats (
            address TEXT NOT NULL,
            window TEXT NOT NULL,
            trades INTEGER DEFAULT 0,
            wins INTEGER DEFAULT 0,
            win_rate REAL DEFAULT 0.0,
            total_pnl REAL DEFAULT 0.0,
            avg_pnl_per_trade REAL DEFAULT 0.0,
            best_coin TEXT,
            last_updated TEXT,
            PRIMARY KEY (address, window),
            FOREIGN KEY (address) REFERENCES traders(address)
        )
    """)

    # Composite ranking score
    c.execute("""
        CREATE TABLE IF NOT EXISTS trader_scores (
            address TEXT PRIMARY KEY,
            score REAL DEFAULT 0.0,
            rank INTEGER DEFAULT 0,
            win_rate_6mo REAL DEFAULT 0.0,
            pnl_6mo REAL DEFAULT 0.0,
            trades_6mo INTEGER DEFAULT 0,
            win_rate_all REAL DEFAULT 0.0,
            pnl_all REAL DEFAULT 0.0,
            trades_all INTEGER DEFAULT 0,
            consistency_score REAL DEFAULT 0.0,
            last_scored TEXT,
            FOREIGN KEY (address) REFERENCES traders(address)
        )
    """)

    # Watchlist: the top N traders we actively monitor
    c.execute("""
        CREATE TABLE IF NOT EXISTS watchlist (
            address TEXT PRIMARY KEY,
            rank INTEGER,
            score REAL,
            added_at TEXT,
            FOREIGN KEY (address) REFERENCES traders(address)
        )
    """)

    # Signals: detected confluence of top traders entering same position
    c.execute("""
        CREATE TABLE IF NOT EXISTS signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            coin TEXT NOT NULL,
            direction TEXT NOT NULL,
            wallet_count INTEGER,
            avg_rank REAL,
            total_size REAL,
            signal_strength TEXT,
            wallets TEXT,
            detected_at TEXT,
            status TEXT DEFAULT 'active'
        )
    """)

    # Paper trades: simulated trades from signals
    c.execute("""
        CREATE TABLE IF NOT EXISTS paper_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_id INTEGER,
            coin TEXT,
            direction TEXT,
            entry_price REAL,
            exit_price REAL,
            size_usd REAL DEFAULT 1000.0,
            pnl REAL DEFAULT 0.0,
            pnl_pct REAL DEFAULT 0.0,
            opened_at TEXT,
            closed_at TEXT,
            status TEXT DEFAULT 'open',
            FOREIGN KEY (signal_id) REFERENCES signals(id)
        )
    """)

    # Indexes
    c.execute("CREATE INDEX IF NOT EXISTS idx_traders_win_rate ON traders(win_rate DESC)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_trades_address ON trades(address)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_trades_open_time ON trades(open_time)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_trades_addr_time ON trades(address, open_time)")  # compound: speeds up per-trader window queries
    c.execute("CREATE INDEX IF NOT EXISTS idx_trades_addr_time_pnl ON trades(address, open_time, pnl)")  # covering: window queries need no table lookup
    c.execute("CREATE INDEX IF NOT EXISTS idx_trades_coin ON trades(coin)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_signals_detected ON signals(detected_at DESC)")

    # Migrations — add columns that may not exist in older DBs
    migrations = [
        "ALTER TABLE traders ADD COLUMN display_name TEXT",
        "ALTER TABLE traders ADD COLUMN deep_fetched_at TEXT",
        "ALTER TABLE trader_scores ADD COLUMN avg_tp_pct REAL DEFAULT 0.0",
        "ALTER TABLE trader_scores ADD COLUMN avg_sl_pct REAL DEFAULT 0.0",
        "ALTER TABLE trader_scores ADD COLUMN risk_reward REAL DEFAULT 0.0",
        "ALTER TABLE trader_scores ADD COLUMN avg_trade_size_usd REAL DEFAULT 0.0",
        "ALTER TABLE trader_scores ADD COLUMN profit_factor REAL DEFAULT 0.0",
        "ALTER TABLE watchlist ADD COLUMN tier TEXT DEFAULT 'elite'",
        "ALTER TABLE signals ADD COLUMN first_entry_price REAL",
        "ALTER TABLE signals ADD COLUMN first_entry_time TEXT",
        "ALTER TABLE signals ADD COLUMN trigger_wallet TEXT",
        "ALTER TABLE paper_trades ADD COLUMN tp_pct REAL DEFAULT 0.10",
        "ALTER TABLE paper_trades ADD COLUMN sl_pct REAL DEFAULT 0.05",
        "ALTER TABLE paper_trades ADD COLUMN skip_reason TEXT",
        "ALTER TABLE paper_trades ADD COLUMN conviction_tier TEXT DEFAULT 'standard'",
        "ALTER TABLE paper_trades ADD COLUMN tags TEXT",
        "ALTER TABLE signals ADD COLUMN timing_label TEXT",
        "ALTER TABLE signals ADD COLUMN avg_leverage REAL DEFAULT 1.0",
        "ALTER TABLE paper_trades ADD COLUMN sim_leverage REAL DEFAULT 1.0",
        "ALTER TABLE paper_trades ADD COLUMN lev_type TEXT DEFAULT 'none'",
        "ALTER TABLE paper_trades ADD COLUMN is_spot INTEGER DEFAULT 0",
        "ALTER TABLE paper_trades ADD COLUMN capital_pnl_pct REAL DEFAULT 0.0",
        "ALTER TABLE paper_trades ADD COLUMN partial_closed INTEGER DEFAULT 0",
        "ALTER TABLE paper_trades ADD COLUMN partial_close_price REAL",
        "ALTER TABLE paper_trades ADD COLUMN partial_pnl REAL DEFAULT 0.0",
    ]

    # Pattern performance tracker
    c.execute("""
        CREATE TABLE IF NOT EXISTS pattern_stats (
            tag TEXT PRIMARY KEY,
            trades INTEGER DEFAULT 0,
            wins INTEGER DEFAULT 0,
            total_pnl REAL DEFAULT 0.0,
            avg_pnl_pct REAL DEFAULT 0.0,
            last_updated TEXT
        )
    """)

    # Virtual wallet — tracks balance, equity curve, drawdown
    c.execute("""
        CREATE TABLE IF NOT EXISTS virtual_wallet (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            balance REAL DEFAULT 500.0,
            starting_balance REAL DEFAULT 500.0,
            peak_balance REAL DEFAULT 500.0,
            total_deposited REAL DEFAULT 500.0,
            last_updated TEXT
        )
    """)
    # Equity curve — one snapshot per trade close
    c.execute("""
        CREATE TABLE IF NOT EXISTS equity_curve (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            balance REAL,
            trade_id INTEGER,
            pnl REAL,
            recorded_at TEXT
        )
    """)
    # Seed wallet if empty — skip the INSERT if row already exists to avoid write lock contention
    c.execute("SELECT COUNT(*) FROM virtual_wallet WHERE id=1")
    if c.fetchone()[0] == 0:
        c.execute("""
            INSERT OR IGNORE INTO virtual_wallet (id, balance, starting_balance, peak_balance, total_deposited, last_updated)
            VALUES (1, 500.0, 500.0, 500.0, 500.0, datetime('now'))
        """)
    # Learned thresholds — bot's self-adjusting brain
    c.execute("""
        CREATE TABLE IF NOT EXISTS learned_thresholds (
            pattern TEXT PRIMARY KEY,
            rsi_long_max REAL DEFAULT 72.0,
            rsi_short_min REAL DEFAULT 28.0,
            min_volume_ratio REAL DEFAULT 0.7,
            min_chart_score REAL DEFAULT 40.0,
            size_mult REAL DEFAULT 1.0,
            enabled INTEGER DEFAULT 1,
            trades_evaluated INTEGER DEFAULT 0,
            win_rate REAL DEFAULT 0.0,
            last_updated TEXT
        )
    """)

    # Learner log — what changed, why, and when
    c.execute("""
        CREATE TABLE IF NOT EXISTS learner_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pattern TEXT,
            metric TEXT,
            old_value REAL,
            new_value REAL,
            win_rate REAL,
            trades INTEGER,
            reason TEXT,
            logged_at TEXT
        )
    """)

    # Chart snapshots — full indicator state at trade entry, linked to outcome
    # This is the raw material for the coin-specific learner and S/R validation
    c.execute("""
        CREATE TABLE IF NOT EXISTS chart_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id INTEGER UNIQUE,
            coin TEXT,
            direction TEXT,
            entry_price REAL,
            rsi REAL,
            ema_signal TEXT,
            momentum REAL,
            adx REAL,
            adx_label TEXT,
            volume_ratio REAL,
            bb_pct_b REAL,
            bb_squeeze INTEGER DEFAULT 0,
            chart_score INTEGER,
            chart_verdict TEXT,
            sr_label TEXT,
            nearest_support REAL,
            nearest_resistance REAL,
            conviction_tier TEXT,
            sim_leverage REAL DEFAULT 1.0,
            outcome TEXT,
            pnl_pct REAL,
            hold_seconds REAL,
            closed_at TEXT,
            recorded_at TEXT,
            FOREIGN KEY (trade_id) REFERENCES paper_trades(id)
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_coin ON chart_snapshots(coin)")

    # Wallet chart snapshots — retroactive chart state for elite wallet trades
    # Gives the learner thousands of labeled examples from proven traders
    c.execute("""
        CREATE TABLE IF NOT EXISTS wallet_chart_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            address TEXT,
            coin TEXT,
            direction TEXT,
            entry_price REAL,
            trade_time TEXT,
            rsi REAL,
            ema_signal TEXT,
            momentum REAL,
            adx REAL,
            adx_label TEXT,
            volume_ratio REAL,
            bb_pct_b REAL,
            bb_squeeze INTEGER DEFAULT 0,
            chart_score INTEGER,
            outcome TEXT,
            pnl_pct REAL,
            recorded_at TEXT,
            UNIQUE(address, coin, trade_time)
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_wsnap_coin ON wallet_chart_snapshots(coin)")

    # Coin profiles — per-coin playbooks built from watched wallet trades + chart snapshots
    c.execute("""
        CREATE TABLE IF NOT EXISTS coin_profiles (
            coin TEXT PRIMARY KEY,
            wallet_trades INTEGER DEFAULT 0,
            wallet_win_rate REAL DEFAULT 0.0,
            wallet_avg_tp_pct REAL DEFAULT 0.0,
            wallet_avg_sl_pct REAL DEFAULT 0.0,
            long_win_rate REAL DEFAULT 0.0,
            short_win_rate REAL DEFAULT 0.0,
            snapshot_trades INTEGER DEFAULT 0,
            best_adx_label TEXT,
            best_rsi_long_min REAL,
            best_rsi_long_max REAL,
            last_updated TEXT
        )
    """)

    # Chart signals — setups found by the autonomous chart scanner
    # Stores every notable setup with entry price and outcome data for learning
    c.execute("""
        CREATE TABLE IF NOT EXISTS chart_signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            coin TEXT NOT NULL,
            direction TEXT NOT NULL,
            score REAL,
            tf_alignment INTEGER DEFAULT 0,
            tf_scores TEXT,
            funding_rate REAL,
            funding_signal TEXT,
            scan_type TEXT,
            entry_price REAL,
            triggered_at TEXT,
            status TEXT DEFAULT 'pending',
            traded INTEGER DEFAULT 0,
            signal_type TEXT DEFAULT 'chart_only',
            outcome_1h REAL,
            outcome_4h REAL,
            outcome_24h REAL,
            outcome_checked_at TEXT
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_csig_coin_dir ON chart_signals(coin, direction, triggered_at)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_csig_status ON chart_signals(status, triggered_at)")

    # Combination indicator patterns — composite indicator states with known win rates
    # e.g. "rsi:high+adx:choppy+vol:low" may have 85% loss rate even if RSI alone is neutral
    c.execute("""
        CREATE TABLE IF NOT EXISTS learned_combos (
            combo_key TEXT PRIMARY KEY,
            trades INTEGER DEFAULT 0,
            wins INTEGER DEFAULT 0,
            win_rate REAL DEFAULT 0.0,
            total_pnl REAL DEFAULT 0.0,
            action TEXT DEFAULT 'none',
            size_mult REAL DEFAULT 1.0,
            last_updated TEXT
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_combo_action ON learned_combos(action, win_rate)")

    # Shadow candidates — wallets that co-trade with elite wallets (same coin/direction/time)
    c.execute("""
        CREATE TABLE IF NOT EXISTS shadow_candidates (
            address TEXT PRIMARY KEY,
            co_occurrences INTEGER DEFAULT 1,
            unique_elites_matched INTEGER DEFAULT 1,
            unique_coins_matched INTEGER DEFAULT 1,
            first_seen TEXT,
            last_seen TEXT,
            fetched INTEGER DEFAULT 0
        )
    """)

    migrations += [
        "ALTER TABLE signals ADD COLUMN quality_score REAL DEFAULT 0.0",
        "ALTER TABLE paper_trades ADD COLUMN trail_activated INTEGER DEFAULT 0",
        "ALTER TABLE paper_trades ADD COLUMN trail_stop_price REAL",
        "ALTER TABLE chart_snapshots ADD COLUMN tf_15m_score REAL",
        "ALTER TABLE chart_snapshots ADD COLUMN tf_1h_score REAL",
        "ALTER TABLE chart_snapshots ADD COLUMN tf_4h_score REAL",
        "ALTER TABLE chart_snapshots ADD COLUMN tf_1d_score REAL",
        "ALTER TABLE chart_snapshots ADD COLUMN tf_alignment INTEGER DEFAULT 0",
        "ALTER TABLE chart_snapshots ADD COLUMN funding_rate REAL",
        # Dynamic exits
        "ALTER TABLE signals ADD COLUMN tf_alignment_at_signal INTEGER DEFAULT 0",
        "ALTER TABLE chart_snapshots ADD COLUMN atr REAL",
        # Leverage graduation — per-coin+direction earned leverage caps
        "ALTER TABLE coin_profiles ADD COLUMN max_long_leverage REAL DEFAULT 5.0",
        "ALTER TABLE coin_profiles ADD COLUMN max_short_leverage REAL DEFAULT 5.0",
        "ALTER TABLE coin_profiles ADD COLUMN long_paper_trades INTEGER DEFAULT 0",
        "ALTER TABLE coin_profiles ADD COLUMN short_paper_trades INTEGER DEFAULT 0",
        "ALTER TABLE coin_profiles ADD COLUMN long_paper_wr REAL DEFAULT 0.0",
        "ALTER TABLE coin_profiles ADD COLUMN short_paper_wr REAL DEFAULT 0.0",
        # False negative tracking — skip outcome checks
        "ALTER TABLE paper_trades ADD COLUMN skip_outcome_4h REAL",
        "ALTER TABLE paper_trades ADD COLUMN skip_outcome_24h REAL",
        "ALTER TABLE paper_trades ADD COLUMN skip_outcome_at TEXT",
        # Per-coin exit parameters derived from chart_snapshots
        "ALTER TABLE coin_profiles ADD COLUMN best_atr_mult REAL DEFAULT 1.5",
        "ALTER TABLE coin_profiles ADD COLUMN best_rr_min REAL DEFAULT 1.5",
        # Specialist coin — the coin a watchlist wallet dominates (≥70% WR, ≥15 trades)
        "ALTER TABLE watchlist ADD COLUMN specialist_coin TEXT",
    ]

    for sql in migrations:
        try:
            c.execute(sql)
        except Exception:
            pass  # column already exists

    conn.commit()
    conn.close()


if __name__ == "__main__":
    init_db()
    print("Database initialized.")
