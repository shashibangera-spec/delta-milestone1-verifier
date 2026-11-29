-- Playbook Options-Gamma v0.1: isolated shadow-only ledger.
-- Apply manually to amt_research on br-lingering-grass-ao07mgrx after PR CI is green.
-- No Playbook v1.4, AMT Engine, NIFTY, or execution objects are modified.
ALTER TABLE options_oi.btc_chain_snapshots
    ADD COLUMN IF NOT EXISTS last_price numeric NULL;

CREATE TABLE IF NOT EXISTS options_oi.gamma_blast_shadow_trades (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    expiry_date date NOT NULL,
    entry_candle_time timestamptz NOT NULL UNIQUE,
    entry_ts timestamptz NOT NULL,
    side text NULL CHECK (side IN ('CALL','PUT')),
    product_id bigint NULL,
    symbol text NULL,
    contract_type text NULL CHECK (contract_type IN ('call_options','put_options')),
    strike_price numeric NULL,
    entry_price numeric NULL CHECK (entry_price IS NULL OR entry_price > 0),
    qty numeric NULL CHECK (qty IS NULL OR qty > 0),
    remaining_qty numeric NULL CHECK (remaining_qty IS NULL OR remaining_qty >= 0),
    risk_usd numeric NOT NULL DEFAULT 1.00 CHECK (risk_usd = 1.00),
    spot_price numeric NULL CHECK (spot_price IS NULL OR spot_price > 0),
    entry_fee_usd numeric NOT NULL DEFAULT 0,
    status text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','CLOSED','NO_TRADE')),
    decision_reason text NULL,
    last_mark_price numeric NULL,
    last_mark_ts timestamptz NULL,
    current_r numeric NOT NULL DEFAULT 0,
    peak_r numeric NOT NULL DEFAULT 0,
    partial_qty numeric NOT NULL DEFAULT 0,
    partial_exit_price numeric NULL,
    partial_exit_ts timestamptz NULL,
    partial_net_r numeric NOT NULL DEFAULT 0,
    realized_net_r numeric NOT NULL DEFAULT 0,
    exit_ts timestamptz NULL,
    exit_price numeric NULL,
    exit_reason text NULL,
    exit_history jsonb NOT NULL DEFAULT '[]'::jsonb,
    mark_history jsonb NOT NULL DEFAULT '[]'::jsonb,
    evidence jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (remaining_qty IS NULL OR qty IS NULL OR remaining_qty <= qty),
    CHECK (qty IS NULL OR partial_qty <= qty),
    CHECK (status = 'NO_TRADE' OR (side IS NOT NULL AND product_id IS NOT NULL AND symbol IS NOT NULL AND contract_type IS NOT NULL AND strike_price IS NOT NULL AND entry_price IS NOT NULL AND qty IS NOT NULL AND remaining_qty IS NOT NULL AND spot_price IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS gamma_blast_one_trade_per_expiry_idx
    ON options_oi.gamma_blast_shadow_trades (expiry_date)
    WHERE status IN ('OPEN','CLOSED');
CREATE INDEX IF NOT EXISTS gamma_blast_shadow_status_idx
    ON options_oi.gamma_blast_shadow_trades (status, entry_ts DESC);
CREATE INDEX IF NOT EXISTS gamma_blast_shadow_recent_idx
    ON options_oi.gamma_blast_shadow_trades (entry_ts DESC);

GRANT USAGE ON SCHEMA options_oi TO amt_dashboard_ro;
GRANT SELECT ON TABLE options_oi.gamma_blast_shadow_trades TO amt_dashboard_ro;
