-- Apply manually to amt_research on production branch br-snowy-water-aog0ilqw.
-- V1.4 tables and historical rows are intentionally untouched.
CREATE SCHEMA IF NOT EXISTS amt_engine_v20;

CREATE TABLE IF NOT EXISTS amt_engine_v20.shadow_state (
    symbol TEXT PRIMARY KEY CHECK (symbol IN ('BTCUSD','XAUTUSD')),
    strategy_version TEXT NOT NULL CHECK (strategy_version = 'SHADOW_V2_0'),
    shadow_started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_processed_candle_open TIMESTAMPTZ NULL,
    starting_realized_r NUMERIC NOT NULL DEFAULT 0 CHECK (starting_realized_r = 0),
    real_capital_usd NUMERIC NOT NULL DEFAULT 0 CHECK (real_capital_usd = 0),
    mode TEXT NOT NULL DEFAULT 'SHADOW_ONLY' CHECK (mode = 'SHADOW_ONLY'),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS amt_engine_v20.shadow_trades (
    trade_key TEXT PRIMARY KEY CHECK (length(trade_key) = 64),
    strategy_version TEXT NOT NULL CHECK (strategy_version = 'SHADOW_V2_0'),
    symbol TEXT NOT NULL CHECK (symbol IN ('BTCUSD','XAUTUSD')),
    regime TEXT NOT NULL CHECK (regime IN ('A_TRAP_RECLAIM','B_TREND_BREAKOUT','C_POST_WASHOUT')),
    side TEXT NOT NULL CHECK (side IN ('LONG','SHORT')),
    status TEXT NOT NULL CHECK (status IN ('OPEN','CLOSED')),
    signal_candle_open TIMESTAMPTZ NOT NULL,
    signal_candle_close TIMESTAMPTZ NOT NULL,
    entry_time_utc TIMESTAMPTZ NOT NULL,
    entry_price NUMERIC NOT NULL CHECK (entry_price > 0),
    stop_price NUMERIC NOT NULL CHECK (stop_price > 0),
    target_price NUMERIC NOT NULL CHECK (target_price > 0),
    risk_points NUMERIC NOT NULL CHECK (risk_points > 0),
    prior_profile_date DATE NULL,
    prior_vah NUMERIC NULL,
    prior_poc NUMERIC NULL,
    prior_val NUMERIC NULL,
    developing_dvah NUMERIC NULL,
    developing_dval NUMERIC NULL,
    ema19 NUMERIC NULL,
    atr20 NUMERIC NULL,
    norm_slope NUMERIC NULL,
    futures_oi_delta NUMERIC NULL,
    futures_oi_change_2bar_pct NUMERIC NULL,
    rr25 NUMERIC NULL,
    atm_iv_0dte NUMERIC NULL,
    skew_expiry_rank SMALLINT NULL CHECK (skew_expiry_rank IN (1,2)),
    wall_expiry_rank SMALLINT NULL CHECK (wall_expiry_rank IN (1,2)),
    session_label TEXT NULL,
    value_step TEXT NULL,
    flush_extreme NUMERIC NULL,
    max_hold_bars SMALLINT NOT NULL CHECK (max_hold_bars > 0),
    bars_held SMALLINT NOT NULL DEFAULT 0 CHECK (bars_held >= 0),
    exit_candle_open TIMESTAMPTZ NULL,
    exit_candle_close TIMESTAMPTZ NULL,
    exit_price NUMERIC NULL,
    exit_reason TEXT NULL,
    gross_r NUMERIC NULL,
    fee_r NUMERIC NULL,
    net_r NUMERIC NULL,
    real_capital_usd NUMERIC NOT NULL DEFAULT 0 CHECK (real_capital_usd = 0),
    mode TEXT NOT NULL DEFAULT 'SHADOW_ONLY' CHECK (mode = 'SHADOW_ONLY'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (signal_candle_close = signal_candle_open + interval '30 minutes'),
    CHECK ((status = 'OPEN' AND exit_candle_close IS NULL AND net_r IS NULL)
        OR (status = 'CLOSED' AND exit_candle_close IS NOT NULL AND net_r IS NOT NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS shadow_trades_one_open_per_asset_idx
    ON amt_engine_v20.shadow_trades(symbol) WHERE status = 'OPEN';
CREATE INDEX IF NOT EXISTS shadow_trades_recent_idx
    ON amt_engine_v20.shadow_trades(symbol, entry_time_utc DESC);
CREATE INDEX IF NOT EXISTS shadow_trades_status_idx
    ON amt_engine_v20.shadow_trades(status, symbol);

CREATE TABLE IF NOT EXISTS amt_engine_v20.shadow_events (
    event_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trade_key TEXT NOT NULL REFERENCES amt_engine_v20.shadow_trades(trade_key),
    event_type TEXT NOT NULL CHECK (event_type IN ('ENTRY','BAR_HELD','EXIT')),
    event_at TIMESTAMPTZ NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS shadow_events_trade_idx
    ON amt_engine_v20.shadow_events(trade_key,event_at);

GRANT USAGE ON SCHEMA amt_engine_v20 TO amt_v17_writer_login, amt_dashboard_ro;
GRANT SELECT, INSERT, UPDATE ON amt_engine_v20.shadow_state TO amt_v17_writer_login;
GRANT SELECT, INSERT, UPDATE ON amt_engine_v20.shadow_trades TO amt_v17_writer_login;
GRANT SELECT, INSERT ON amt_engine_v20.shadow_events TO amt_v17_writer_login;
GRANT USAGE, SELECT ON SEQUENCE amt_engine_v20.shadow_events_event_id_seq TO amt_v17_writer_login;
GRANT SELECT ON ALL TABLES IN SCHEMA amt_engine_v20 TO amt_dashboard_ro;
