-- Isolated XAUTUSD options-chain observations.
-- Apply manually to amt_research on collector branch br-lingering-grass-ao07mgrx.
-- No BTC/NIFTY objects are altered; CI never applies this migration.
BEGIN;
CREATE SCHEMA IF NOT EXISTS options_oi;
CREATE TABLE IF NOT EXISTS options_oi.xaut_chain_snapshots (
    snapshot_ts timestamptz NOT NULL,
    product_id bigint NOT NULL,
    symbol text NOT NULL,
    expiry_date date NOT NULL,
    expiry_ts timestamptz NOT NULL,
    option_type text NOT NULL CHECK (option_type IN ('C','P')),
    strike_price numeric(18,4) NOT NULL CHECK (strike_price > 0),
    oi_contracts numeric(24,8) NOT NULL CHECK (oi_contracts >= 0),
    oi_xaut numeric(24,10) NOT NULL CHECK (oi_xaut >= 0),
    oi_usd numeric(28,8),
    change_oi_contracts numeric(24,8),
    implied_volatility numeric(18,10),
    delta numeric(18,10),
    gamma numeric(24,14),
    volume_contracts numeric(24,8),
    last_price numeric(24,10),
    spot_price numeric(18,4) NOT NULL CHECK (spot_price > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (snapshot_ts, product_id),
    CHECK (expiry_ts = (expiry_date::timestamp AT TIME ZONE 'UTC') + interval '16 hours')
);
CREATE INDEX IF NOT EXISTS xaut_chain_snapshots_expiry_time_idx
    ON options_oi.xaut_chain_snapshots (expiry_ts, snapshot_ts DESC);
CREATE INDEX IF NOT EXISTS xaut_chain_snapshots_strike_time_idx
    ON options_oi.xaut_chain_snapshots (option_type, strike_price, snapshot_ts DESC);
GRANT USAGE ON SCHEMA options_oi TO amt_dashboard_ro;
GRANT SELECT ON options_oi.xaut_chain_snapshots TO amt_dashboard_ro;
COMMIT;

-- Manual rollback only with separate approval:
-- REVOKE SELECT ON options_oi.xaut_chain_snapshots FROM amt_dashboard_ro;
-- DROP TABLE options_oi.xaut_chain_snapshots;
