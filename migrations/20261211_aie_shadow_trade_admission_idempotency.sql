-- Manual additive Phase D migration.
-- Target ONLY amt_research on br-dark-forest-aol90jwa after reviewing the live
-- constraint. This widens the durable request-cache endpoint allowlist so
-- admission uses the same request_hash/cached-response idempotency contract.
BEGIN;
ALTER TABLE auction_intelligence.shadow_trade_requests
  DROP CONSTRAINT IF EXISTS shadow_trade_requests_endpoint_check;
ALTER TABLE auction_intelligence.shadow_trade_requests
  ADD CONSTRAINT shadow_trade_requests_endpoint_check
  CHECK (endpoint = ANY (ARRAY['/admit','/entry','/entry-plan','/close']::text[]));
COMMIT;
