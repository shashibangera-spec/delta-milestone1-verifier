-- AIE branch only: amt_research / br-dark-forest-aol90jwa.
-- MANUAL migration. Never apply in CI, on source/production branches, or in Supabase.
-- Role is created without a password; securely provision one only after approval.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aie_human_review_login') THEN
    EXECUTE 'CREATE ROLE aie_human_review_login LOGIN NOINHERIT';
  END IF;
END
$$;

CREATE TABLE IF NOT EXISTS auction_intelligence.scenario_cards (
  scenario_card_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  report_id BIGINT NOT NULL REFERENCES auction_intelligence.reports(report_id) ON DELETE RESTRICT,
  scenario_key TEXT NOT NULL CHECK (scenario_key IN ('EDGE_FADE','SUSTAINED_ACCEPTANCE','STAND_ASIDE')),
  card_payload JSONB NOT NULL CHECK (jsonb_typeof(card_payload) = 'object'),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (report_id, scenario_key)
);

CREATE TABLE IF NOT EXISTS auction_intelligence.human_reviews (
  review_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  scenario_card_id UUID NOT NULL REFERENCES auction_intelligence.scenario_cards(scenario_card_id) ON DELETE RESTRICT,
  reviewer TEXT NOT NULL CHECK (length(trim(reviewer)) BETWEEN 1 AND 128),
  decision TEXT NOT NULL CHECK (decision IN ('APPROVE_TRACK_SHADOW','REJECT')),
  reviewed_at TIMESTAMPTZ NOT NULL,
  idempotency_key UUID NOT NULL UNIQUE,
  request_fingerprint CHAR(64) NOT NULL CHECK (request_fingerprint ~ '^[0-9a-f]{64}$'),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (scenario_card_id),
  UNIQUE (review_id, scenario_card_id)
);

CREATE TABLE IF NOT EXISTS auction_intelligence.scenario_outcomes (
  scenario_outcome_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  scenario_card_id UUID NOT NULL REFERENCES auction_intelligence.scenario_cards(scenario_card_id) ON DELETE RESTRICT,
  cohort TEXT NOT NULL CHECK (cohort IN ('SYSTEM_SCENARIO','HUMAN_APPROVED_SCENARIO')),
  review_id UUID,
  horizon_bars INTEGER NOT NULL CHECK (horizon_bars IN (2,8,24)),
  status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','RESOLVED','INSUFFICIENT_DATA')),
  evaluated_at TIMESTAMPTZ,
  resolved_through TIMESTAMPTZ,
  outcome_payload JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(outcome_payload) = 'object'),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (scenario_card_id, cohort, horizon_bars),
  CHECK ((cohort = 'SYSTEM_SCENARIO' AND review_id IS NULL)
      OR (cohort = 'HUMAN_APPROVED_SCENARIO' AND review_id IS NOT NULL)),
  FOREIGN KEY (review_id, scenario_card_id)
    REFERENCES auction_intelligence.human_reviews(review_id, scenario_card_id) ON DELETE RESTRICT,
  CHECK (status <> 'RESOLVED' OR (evaluated_at IS NOT NULL AND resolved_through IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS scenario_cards_report_idx
  ON auction_intelligence.scenario_cards (report_id, scenario_key);
CREATE INDEX IF NOT EXISTS scenario_outcomes_due_idx
  ON auction_intelligence.scenario_outcomes (status, horizon_bars, evaluated_at);

GRANT USAGE ON SCHEMA auction_intelligence TO aie_report_writer, aie_dashboard_reader, aie_human_review_login;

GRANT SELECT, INSERT ON auction_intelligence.scenario_cards TO aie_report_writer;
GRANT SELECT ON auction_intelligence.scenario_cards TO aie_dashboard_reader;

-- Human reviewer login can append reviews and read only columns needed to replay
-- idempotency keys. It cannot read reports, cards, or mutate prior reviews.
GRANT SELECT (review_id, scenario_card_id, reviewer, decision, reviewed_at, idempotency_key, request_fingerprint)
  ON auction_intelligence.human_reviews TO aie_human_review_login;
GRANT INSERT (scenario_card_id, reviewer, decision, reviewed_at, idempotency_key, request_fingerprint)
  ON auction_intelligence.human_reviews TO aie_human_review_login;
GRANT SELECT ON auction_intelligence.human_reviews TO aie_dashboard_reader;

GRANT SELECT, INSERT, UPDATE ON auction_intelligence.scenario_outcomes TO aie_report_writer;
GRANT SELECT ON auction_intelligence.scenario_outcomes TO aie_dashboard_reader;

-- Securely provision login password after separate explicit approval:
-- psql interactive command: \password aie_human_review_login
-- Then separately configure Render AIE_HUMAN_REVIEW_DATABASE_URL on the AIE branch.
-- No password is embedded in this migration.
-- Optional destructive rollback (requires separate approval):
-- REVOKE ALL PRIVILEGES ON auction_intelligence.scenario_outcomes FROM aie_report_writer, aie_dashboard_reader;
-- REVOKE ALL PRIVILEGES ON auction_intelligence.human_reviews FROM aie_human_review_login, aie_dashboard_reader;
-- REVOKE ALL PRIVILEGES ON auction_intelligence.scenario_cards FROM aie_report_writer, aie_dashboard_reader;
-- DROP TABLE auction_intelligence.scenario_outcomes;
-- DROP TABLE auction_intelligence.human_reviews;
-- DROP TABLE auction_intelligence.scenario_cards;
-- DROP ROLE aie_human_review_login;
