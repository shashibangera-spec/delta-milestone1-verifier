-- Apply manually to amt_research on br-lingering-grass-ao07mgrx after CI passes.
CREATE SCHEMA IF NOT EXISTS options_oi;
CREATE TABLE IF NOT EXISTS options_oi.nifty_chain_snapshots (
 snapshot_ts timestamptz NOT NULL,
 expiry_date date NOT NULL,
 strike_price numeric(12,2) NOT NULL,
 option_type text NOT NULL CHECK (option_type IN ('CE','PE')),
 open_interest bigint NOT NULL CHECK (open_interest>=0),
 change_in_oi bigint NOT NULL,
 implied_volatility numeric(12,6),
 last_price numeric(14,4),
 total_traded_volume bigint NOT NULL DEFAULT 0 CHECK (total_traded_volume>=0),
 spot_price numeric(14,4) NOT NULL CHECK (spot_price>0),
 expiry_ts timestamptz NOT NULL,
 PRIMARY KEY(snapshot_ts,expiry_date,strike_price,option_type)
);
CREATE INDEX IF NOT EXISTS nifty_chain_snapshots_latest_idx
 ON options_oi.nifty_chain_snapshots(snapshot_ts DESC,expiry_date,strike_price);
GRANT USAGE ON SCHEMA options_oi TO amt_dashboard_ro;
GRANT SELECT ON TABLE options_oi.nifty_chain_snapshots TO amt_dashboard_ro;
-- Retention, executed atomically by collector after each save:
-- DELETE FROM options_oi.nifty_chain_snapshots
-- WHERE expiry_ts < snapshot_ts - INTERVAL '24 hours';
