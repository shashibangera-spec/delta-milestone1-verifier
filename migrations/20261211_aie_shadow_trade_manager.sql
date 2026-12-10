-- AIE Shadow Trade Manager Phase A-C target migration.
-- MANUAL REVIEW ONLY. Apply only to amt_research / br-dark-forest-aol90jwa
-- after Phase D role and catalog review. CI uses disposable PostgreSQL only.
-- Never apply to source/production Neon branches or Supabase.

ALTER TABLE auction_intelligence.scenario_cards
  ADD COLUMN IF NOT EXISTS episode_key CHAR(64),
  ADD COLUMN IF NOT EXISTS episode_started_at TIMESTAMPTZ;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='scenario_cards_episode_key_ck') THEN
    ALTER TABLE auction_intelligence.scenario_cards
      ADD CONSTRAINT scenario_cards_episode_key_ck
      CHECK (episode_key IS NULL OR episode_key ~ '^[0-9a-f]{64}$');
  END IF;
END $$;
CREATE INDEX IF NOT EXISTS scenario_cards_episode_idx
  ON auction_intelligence.scenario_cards (episode_key)
  WHERE episode_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS auction_intelligence.shadow_trades (
  trade_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  scenario_card_id UUID NOT NULL REFERENCES auction_intelligence.scenario_cards(scenario_card_id) ON DELETE RESTRICT,
  review_id UUID NOT NULL REFERENCES auction_intelligence.human_reviews(review_id) ON DELETE RESTRICT,
  episode_key CHAR(64) NOT NULL CHECK (episode_key ~ '^[0-9a-f]{64}$'),
  symbol TEXT NOT NULL CHECK (symbol = 'BTCUSD'),
  direction TEXT NOT NULL CHECK (direction IN ('LONG','SHORT')),
  state TEXT NOT NULL CHECK (state IN (
    'APPROVED_NEEDS_ENTRY_PLAN','PENDING_ENTRY','ACTIVE','PAUSED_DATA_GAP',
    'CLOSED_TARGET','CLOSED_INVALIDATED','CLOSED_HUMAN','EXPIRED')),
  entry_mode TEXT CHECK (entry_mode IN ('HUMAN_ACTUAL_ENTRY','SYSTEM_SHADOW_ENTRY')),
  entry_plan JSONB CHECK (entry_plan IS NULL OR jsonb_typeof(entry_plan)='object'),
  entry_reference NUMERIC,
  invalidation_price NUMERIC,
  target_price NUMERIC,
  risk_distance NUMERIC,
  reward_distance NUMERIC,
  risk_reward NUMERIC,
  plan_frozen_at TIMESTAMPTZ,
  approved_at TIMESTAMPTZ NOT NULL,
  next_eligible_bar_open TIMESTAMPTZ,
  entry_price NUMERIC,
  entry_at TIMESTAMPTZ,
  entry_provenance TEXT,
  exit_price NUMERIC,
  exit_at TIMESTAMPTZ,
  exit_provenance TEXT,
  close_reason TEXT,
  expiry_reason TEXT,
  pending_bars_elapsed SMALLINT NOT NULL DEFAULT 0 CHECK (pending_bars_elapsed BETWEEN 0 AND 4),
  active_bars_elapsed SMALLINT NOT NULL DEFAULT 0 CHECK (active_bars_elapsed BETWEEN 0 AND 24),
  last_processed_candle_open TIMESTAMPTZ,
  last_processed_fingerprint CHAR(64),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (review_id),
  UNIQUE (episode_key),
  CHECK (
    (state IN ('APPROVED_NEEDS_ENTRY_PLAN') AND entry_mode IS NULL AND plan_frozen_at IS NULL)
    OR (state IN ('PENDING_ENTRY','ACTIVE','PAUSED_DATA_GAP','CLOSED_TARGET','CLOSED_INVALIDATED','CLOSED_HUMAN','EXPIRED')
        AND entry_mode IS NOT NULL AND plan_frozen_at IS NOT NULL)
  ),
  CHECK (state='APPROVED_NEEDS_ENTRY_PLAN' OR
         (entry_plan IS NOT NULL AND invalidation_price IS NOT NULL AND target_price IS NOT NULL)),
  CHECK (entry_reference IS NULL OR
         (direction='LONG' AND invalidation_price < entry_reference AND entry_reference < target_price) OR
         (direction='SHORT' AND target_price < entry_reference AND entry_reference < invalidation_price)),
  CHECK (entry_mode <> 'HUMAN_ACTUAL_ENTRY' OR state='APPROVED_NEEDS_ENTRY_PLAN' OR entry_reference IS NOT NULL),
  CHECK (state IN ('APPROVED_NEEDS_ENTRY_PLAN','PENDING_ENTRY') OR
         (state='EXPIRED' AND entry_price IS NULL AND expiry_reason='PENDING_ENTRY_4_ELIGIBLE_BARS') OR
         (risk_distance IS NOT NULL AND reward_distance IS NOT NULL AND risk_reward IS NOT NULL)),
  CHECK (
    (state IN ('APPROVED_NEEDS_ENTRY_PLAN','PENDING_ENTRY') AND entry_price IS NULL AND entry_at IS NULL)
    OR (state IN ('ACTIVE','PAUSED_DATA_GAP','CLOSED_TARGET','CLOSED_INVALIDATED','CLOSED_HUMAN')
        AND entry_price IS NOT NULL AND entry_at IS NOT NULL)
    OR (state='EXPIRED' AND (
        (entry_price IS NULL AND entry_at IS NULL AND expiry_reason='PENDING_ENTRY_4_ELIGIBLE_BARS')
        OR (entry_price IS NOT NULL AND entry_at IS NOT NULL AND expiry_reason='ACTIVE_24_BAR_LIMIT')
    ))
  ),
  CHECK ((state IN ('CLOSED_TARGET','CLOSED_INVALIDATED','CLOSED_HUMAN') AND exit_price IS NOT NULL AND exit_at IS NOT NULL)
      OR state NOT IN ('CLOSED_TARGET','CLOSED_INVALIDATED','CLOSED_HUMAN')),
  CHECK (state <> 'PENDING_ENTRY' OR next_eligible_bar_open IS NOT NULL),
  CHECK (state <> 'EXPIRED' OR
         (expiry_reason='PENDING_ENTRY_4_ELIGIBLE_BARS' AND entry_price IS NULL AND pending_bars_elapsed=4) OR
         (expiry_reason='ACTIVE_24_BAR_LIMIT' AND entry_price IS NOT NULL AND active_bars_elapsed=24)),
  CHECK (entry_price IS NULL OR entry_price > 0),
  CHECK (invalidation_price IS NULL OR invalidation_price > 0),
  CHECK (target_price IS NULL OR target_price > 0),
  CHECK (risk_distance IS NULL OR risk_distance > 0),
  CHECK (reward_distance IS NULL OR reward_distance > 0)
);

CREATE INDEX IF NOT EXISTS shadow_trades_state_cursor_idx
  ON auction_intelligence.shadow_trades (state,last_processed_candle_open)
  WHERE state IN ('PENDING_ENTRY','ACTIVE','PAUSED_DATA_GAP');
CREATE INDEX IF NOT EXISTS shadow_trades_card_idx
  ON auction_intelligence.shadow_trades (scenario_card_id,created_at DESC);

CREATE TABLE IF NOT EXISTS auction_intelligence.shadow_trade_events (
  event_id BIGSERIAL PRIMARY KEY,
  trade_id UUID NOT NULL REFERENCES auction_intelligence.shadow_trades(trade_id) ON DELETE RESTRICT,
  event_key CHAR(64) NOT NULL CHECK (event_key ~ '^[0-9a-f]{64}$'),
  event_type TEXT NOT NULL CHECK (length(trim(event_type)) BETWEEN 1 AND 64),
  event_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  candle_open TIMESTAMPTZ,
  candle_fingerprint CHAR(64),
  payload JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(payload)='object'),
  UNIQUE (trade_id,event_key)
);
CREATE INDEX IF NOT EXISTS shadow_trade_events_trade_idx
  ON auction_intelligence.shadow_trade_events (trade_id,event_id);

CREATE TABLE IF NOT EXISTS auction_intelligence.shadow_trade_requests (
  endpoint TEXT NOT NULL CHECK (endpoint IN ('/entry','/entry-plan','/close')),
  idempotency_key TEXT NOT NULL CHECK (length(trim(idempotency_key)) BETWEEN 1 AND 200),
  request_hash CHAR(64) NOT NULL CHECK (request_hash ~ '^[0-9a-f]{64}$'),
  response_json JSONB,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  completed_at TIMESTAMPTZ,
  PRIMARY KEY (endpoint,idempotency_key),
  CHECK ((response_json IS NULL AND completed_at IS NULL) OR
         (response_json IS NOT NULL AND completed_at IS NOT NULL))
);

CREATE OR REPLACE FUNCTION auction_intelligence.guard_shadow_trade_update()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.state IN ('CLOSED_TARGET','CLOSED_INVALIDATED','CLOSED_HUMAN','EXPIRED') THEN
    RAISE EXCEPTION 'SHADOW_TRADE_TERMINAL_STATE_IMMUTABLE' USING ERRCODE='55000';
  END IF;
  IF OLD.plan_frozen_at IS NOT NULL AND (
      NEW.direction IS DISTINCT FROM OLD.direction OR
      NEW.entry_mode IS DISTINCT FROM OLD.entry_mode OR
      NEW.entry_plan IS DISTINCT FROM OLD.entry_plan OR
      NEW.entry_reference IS DISTINCT FROM OLD.entry_reference OR
      NEW.invalidation_price IS DISTINCT FROM OLD.invalidation_price OR
      NEW.target_price IS DISTINCT FROM OLD.target_price OR
      NEW.risk_distance IS DISTINCT FROM OLD.risk_distance OR
      NEW.reward_distance IS DISTINCT FROM OLD.reward_distance OR
      NEW.risk_reward IS DISTINCT FROM OLD.risk_reward OR
      NEW.plan_frozen_at IS DISTINCT FROM OLD.plan_frozen_at
  ) THEN
    RAISE EXCEPTION 'SHADOW_TRADE_FROZEN_PLAN_IMMUTABLE' USING ERRCODE='55000';
  END IF;
  NEW.updated_at := clock_timestamp();
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS shadow_trades_guard_update ON auction_intelligence.shadow_trades;
CREATE TRIGGER shadow_trades_guard_update
BEFORE UPDATE ON auction_intelligence.shadow_trades
FOR EACH ROW EXECUTE FUNCTION auction_intelligence.guard_shadow_trade_update();

CREATE OR REPLACE FUNCTION auction_intelligence.reject_shadow_trade_event_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'SHADOW_TRADE_EVENTS_APPEND_ONLY' USING ERRCODE='55000';
END $$;
DROP TRIGGER IF EXISTS shadow_trade_events_no_update_delete ON auction_intelligence.shadow_trade_events;
CREATE TRIGGER shadow_trade_events_no_update_delete
BEFORE UPDATE OR DELETE ON auction_intelligence.shadow_trade_events
FOR EACH ROW EXECUTE FUNCTION auction_intelligence.reject_shadow_trade_event_mutation();

-- Proposed least-privilege grants are intentionally withheld until Phase D.
-- No roles, passwords, grants, or live credentials are created by this migration.
