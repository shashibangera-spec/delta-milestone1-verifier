-- Apply manually to amt_research on br-lingering-grass-ao07mgrx after review.
-- Isolated operational telemetry; no legacy research or V1 tables are altered.
CREATE TABLE IF NOT EXISTS options_oi.nifty_collection_runs (
    collection_run_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scheduled_at TIMESTAMPTZ NOT NULL,
    snapshot_ts TIMESTAMPTZ NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    http_status INTEGER NULL CHECK (http_status IS NULL OR http_status BETWEEN 100 AND 599),
    http_status_history JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(http_status_history)='array'),
    rows_captured INTEGER NOT NULL DEFAULT 0 CHECK (rows_captured >= 0),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    success BOOLEAN NOT NULL,
    spot_price NUMERIC(14,4) NULL CHECK (spot_price IS NULL OR spot_price > 0),
    error_message TEXT NULL
);
ALTER TABLE options_oi.nifty_collection_runs
    ADD COLUMN IF NOT EXISTS http_status_history JSONB NOT NULL DEFAULT '[]'::jsonb;
CREATE INDEX IF NOT EXISTS nifty_collection_runs_recorded_idx
    ON options_oi.nifty_collection_runs(recorded_at DESC);
CREATE INDEX IF NOT EXISTS nifty_collection_runs_scheduled_idx
    ON options_oi.nifty_collection_runs(scheduled_at DESC);
GRANT INSERT, SELECT ON TABLE options_oi.nifty_collection_runs TO amt_research_owner;
GRANT USAGE, SELECT ON SEQUENCE options_oi.nifty_collection_runs_collection_run_id_seq TO amt_research_owner;
GRANT SELECT ON TABLE options_oi.nifty_collection_runs TO amt_dashboard_ro;

-- NIFTY-only synthetic Black-76 fields; existing BTC/XAUT and Supabase V1 tables are untouched.
ALTER TABLE options_oi.nifty_chain_snapshots
    ADD COLUMN IF NOT EXISTS synthetic_forward NUMERIC NULL,
    ADD COLUMN IF NOT EXISTS synthetic_forward_mad NUMERIC NULL,
    ADD COLUMN IF NOT EXISTS synthetic_forward_pair_count INTEGER NULL,
    ADD COLUMN IF NOT EXISTS synthetic_delta NUMERIC NULL,
    ADD COLUMN IF NOT EXISTS synthetic_gamma NUMERIC NULL,
    ADD COLUMN IF NOT EXISTS discount_factor NUMERIC NULL,
    ADD COLUMN IF NOT EXISTS time_to_expiry_years NUMERIC NULL,
    ADD COLUMN IF NOT EXISTS greeks_method TEXT NULL;
