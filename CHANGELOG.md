## V1.7 post-collector daily persistence and V1.0 archive
- Chain canonical BTCUSD V1.7 daily profile persistence only after a successful 00:02 UTC collector run on `main`; derive the previous UTC session date from the collector run timestamp, never downstream wall-clock time.
- Add a fail-closed source preflight requiring zero matching PRICE/OI rows in `research.delta_candles_provisional` before V1.7 persistence; retain the existing 00:25 UTC scheduled workflow as an idempotent fallback.
- Retire the V1.0 manual-dispatch workflow and mark `amt_engine/daily.py` and `amt_engine/daily_job.py` `LEGACY_ARCHIVED`.
- Preserve all historical `amt_engine.*` Neon schemas and rows unchanged. No Neon database/schema writes, Supabase access, Draft PR #110 changes, or real-capital behavior.

## AIE Phase 2 PR 5 — Human-in-the-Loop review and scenario grading (2026-12-10)
- Added dashboard `Approve / Track in Shadow` and `Reject` controls with authenticated POST, signed CSRF validation, idempotency-key replay protection, and one immutable decision per scenario card.
- Persisted the three scenario cards idempotently on the dedicated AIE ledger branch; no changes to existing immutable report payloads.
- Added separate Phase 1D `SYSTEM_SCENARIO` and `HUMAN_APPROVED_SCENARIO` outcome cohorts at 2/8/24 completed 30m bars; reviews after the first forward bar close are excluded.
- Added a manual-only AIE branch migration with narrow reviewer/evaluator/dashboard grants. SQL is presented for explicit approval; no migration or credential provisioning was executed.
- Outcome measurements are descriptive forward-path metrics only. No probabilities, live orders, or capital use. Source/production Neon branches and Supabase untouched; Draft PR #110 remains open/unmerged.

# Changelog

## PR #1 verification correction
- Preserve raw Delta ticker `oi[0]` contract counts and add BTC-normalized values using `contract_value_btc = 0.001`.
- Compare normalized stream OI (BTC) with REST `OI:BTCUSD` candle values (BTC).
- Label any 30-minute candle not fully covered by the observation window as `PROVISIONAL_INCOMPLETE`.
- Add regression tests for contract conversion, unit-consistent comparison, and provisional versus complete candle coverage.
- The original 65-minute Milestone 1 baseline report remains unchanged.


## Milestone 2 — continuous research collector

- Added a 24/7 Railway worker that polls Delta's BTCUSD PRICE and OI:BTCUSD 30-minute REST candles.
- Confirmed candles are saved atomically to `research.delta_candles` with conflict-safe upserts; unfinished candles are isolated in `research.delta_candles_provisional` and labelled `PROVISIONAL_INCOMPLETE`.
- Startup guards require the verified historical baseline (8,641 PRICE, 8,641 OI, 1,800 AMT feature rows). First confirmed save triggers row-count, checksum, and 30-minute grid verification.
- Collector is restricted to Neon database `amt_research`; branch ID is explicitly configured as `br-lingering-grass-ao07mgrx`.



## Neon collector baseline integrity correction

- Separate the immutable 8,641-row PRICE/OI historical prefix (through 2026-11-17 00:00 UTC) from subsequently appended confirmed candles; startup no longer compares live table totals against the original baseline counts.
- Pin the independently verified original PRICE/OI prefix checksums and UTC time range; startup fails closed if either historical prefix changes.
- Keep the 1,800-row AMT feature history unchanged and pin its independently verified original time range and checksum as an additional startup integrity guard.
- After the first new confirmed pair, verify historical checksums, PRICE/OI timestamp pairing, 30-minute grid alignment and continuity across each scoped series.
- Add regression coverage for valid expanded live history, historical row-count/checksum/time-range corruption, missing series, off-grid candles and 30-minute gaps.
- No Neon data, schema, Railway configuration or deployment changes are part of this correction.


## Neon collector checksum delimiter correction

- Correct the SQL checksum separator escaping so PostgreSQL hashes the immutable historical PRICE, OI and AMT feature baselines using the same literal backslash-n separator used when the approved baseline checksums were generated.
- Add a regression test to prevent the delimiter escaping from silently changing again.
- No market data, database schema, Railway variables, or dashboard behavior changed.


## AMT Engine V1 daily calculation preparation
- Added a standalone daily AMT calculation package for the Neon research project; collector and live dashboard remain untouched.
- Enforced 48 exact 30-minute UTC candles per session (00:00 UTC / 05:30 IST), strict timestamp/OHLC/duplicate/provisional validation, and no final profile on invalid input.
- Implemented zero-origin $50 TPO rows, exact-boundary higher-row assignment, lower-price POC and VA tie-breaks, and Option A zero-count VA expansion candidates.
- Separated revision numbers from execution attempt numbers; unchanged-input retries stay in the same revision and unavailable fingerprints remain NULL.
- Added a read-only historical parity utility for all 183 completed profiles and 8,113 reference TPO rows. Historical session assignment remains CONDITIONAL.
- Added a review-only SQL migration. No SQL, Neon permission, Railway, deployment, dashboard, or validation-branch changes were performed.


## AMT Engine V1.0 daily writer foundation
- Applied the three-table `amt_engine` schema to the dedicated Neon research branch `br-lingering-grass-ao07mgrx`.
- Created `amt_engine_writer` with schema-scoped access; granted SELECT on only the required source columns and SELECT/INSERT on AMT outputs, plus column-limited status updates on calculation runs.
- Verified source INSERT is denied, unapproved source columns are not selectable, and output DELETE is denied. Existing read-only identities were not modified.
- Added a manually triggered research-branch daily execution workflow; it requires the repository secret `AMT_ENGINE_DATABASE_URL` and does not deploy or run automatically.
- Historical parity evidence and conditional session-assignment qualification remain unchanged.

## AMT Engine V1.0 closed-session guard hardening
- Enforce the completed UTC-session boundary inside the daily writer entrypoint as well as the CLI, so direct callers cannot bypass the 48-candle session-close requirement.
- Add a focused offline regression test confirming an open-session direct call exits before identity checks or any database writes.
- No calculation methodology, source data, schema, collector, dashboard, Pine, or production systems changed.

## AMT Engine V1.0 persistence verification coverage
- Strengthen the offline writer transaction fake so rollback removes the profile insert, all TPO inserts, and the in-transaction SUCCEEDED audit update before the separate FAILED audit update is recorded.
- Add the writer test file to pull-request workflow path filters so changes to daily writer behavior cannot bypass the offline test workflow.
- No runtime calculation, methodology, database, schema, collector, dashboard, Pine, or production changes.


## Delta BTC options OI observation context
- Add isolated Delta India options ticker snapshots on the collector branch, storing a dynamic ATM +/- six strike window for the nearest two upcoming expiries (up to 52 rows per cycle).
- Preserve UTC expiry settlement at 12:00 and retain rows until 24 hours after settlement; add a standalone, review-only Neon migration in the `options_oi` schema.
- Piggyback the existing :02/:32 UTC collector cycle using a separate connection and transaction; options failures are logged without affecting PRICE/OI candle collection.
- Add a read-only BTCUSD dashboard card with current/next expiry PCR, highest OI call/put strikes and descriptive unwind/rebuild comparisons against the ~30m snapshot. Missing baselines remain unavailable.
- Add offline parsing, selection, settlement-purge, PCR/wall, event-threshold and fail-safe isolation tests. No migration is applied automatically.

## NIFTY 50 SPOT options context suite
- Add an isolated NSE NIFTY options collector for the nearest two expiries and ATM ±10 strikes, recording CE/PE OI, change in OI, IV, last price, volume, spot, and 15:30 IST expiry settlement.
- Add a weekday market-hours GitHub Actions collector using the dedicated `NIFTY_OPTIONS_DATABASE_URL` secret and settlement-plus-24-hour retention.
- Add local descriptive Max Pain, OI PCR, Call/Put OI walls, and OTM ±10 IV skew to the NIFTY 50 SPOT dashboard below its Value Ladder, plus mirrored strike OI and ≥5,000-lot change context.
- Add offline metrics and expiry parsing tests. The Neon migration remains manual and is not applied by CI.

## Playbook Options-Gamma v0.1 shadow research
- Add nullable option `last_price` persistence to the existing BTC options chain snapshots for premium-based shadow ticket sizing.
- Add an isolated `options_oi.gamma_blast_shadow_trades` ledger with a database-enforced one-trade-per-UTC-expiry-day cap and entry-candle idempotency.
- Evaluate 0-DTE AMT breakout, Europe value-step alignment, strike OI rebuild, and same-bar Futures OI expansion inside the existing :02/:32 options collector cycle; no additional compute wake-ups.
- Track 30-minute marks, +4R 50% partial exits, +10R / 11:32 UTC final exits, and estimated taker fees plus GST in net R.
- Add a read-only BTCUSD shadow ledger card and offline trigger, risk, fee, lifecycle, schema-boundary, and embedded JavaScript syntax tests.
- Strictly shadow-only: $0 real capital, no order placement. No Playbook v1.4, AMT Engine, or NIFTY behavior is changed. Migration is manual and not run by CI.


## Gamma mark integrity, OI baseline freshness, dashboard escaping, and NIFTY close grace
- Record missing/invalid current Gamma contract marks as STALE_MARK without refreshing the last-mark timestamp or allowing stale target/partial exits; the 11:32 UTC scheduled exit remains the only pre-settlement stale-mark exit.
- Bound BTC Gamma and dashboard OI comparison anchors to explicit ~30m (20–45 minute age) and ~1h (50–80 minute age) windows; bound NIFTY ~30m context identically.
- Require at least two contiguous Europe candles before classifying a value step.
- HTML-escape dynamic dashboard strings before inserting them into innerHTML.
- Extend the NIFTY weekday collector close guard through 15:35 IST to absorb GitHub Actions scheduler jitter.
- Add offline regression coverage; no Playbook v1.4 or AMT Engine signal logic, schema, migration, or production data changes.


## NIFTY Railway cadence and unified spot CMP
- Move scheduled NIFTY NSE option-chain collection into the existing 24/7 Railway collector at the specified weekday IST slots; retain the GitHub Actions workflow for manual dispatch only.
- Preserve the collector's NSE market-hours guard, conflict-safe snapshot upsert, and expiry cleanup.
- Use one canonical NIFTY CMP across the Value Ladder, nearest-level calculations, and Latest NIFTY 50 Spot card, preferring current-session NSE underlyingValue and falling back to Yahoo's latest completed 15-minute close.
- Add scheduler, recovery-window, idempotency timestamp, CMP-source selection, and dashboard wiring regression tests.
- No BTC Playbook rules, BTC collector cadence, database schema, or migration changes.


## Railway NIFTY collector image packaging correction
- Include the existing `scripts/collect_nifty_options.py` module in the Railway collector image so the continuous worker can import and execute it.
- Add a Dockerfile regression test for the packaged collector module.

## XAUTUSD observation-only extension
- Add an independent XAUTUSD 30m PRICE/OI collector with a seven-day idempotent backfill and separate error isolation from BTC integrity checks.
- Add the separate XAUT options-chain collector for the two nearest active expiries and ATM ±10 strikes, persisting contract and XAUT-normalized OI to `options_oi.xaut_chain_snapshots` (0.001 XAUT contract value; 16:00 UTC settlement).
- Add XAUT read-only dashboard APIs and a third XAUTUSD tab with prior/developing value ladder, expiry/strike OI context, sub-session value progression, and Futures OI context. No Playbook v1.4 or Options-Gamma v0.1 logic is applied to XAUT.
- Add offline tests; the additive Neon migration is manual and is not run by CI.


## Phase 3 — BTC/XAUT options strike coverage
- Expand Delta BTC and XAUT chain snapshots to ATM ±10 listed strikes for both nearest expiries (up to 84 BTC rows per cycle).
- Preserve existing 25Δ interpolation bracketing and descriptive-only options context; no order or signal routing is introduced.

## Phase 1 promotion and Phases 2–4 unified release (draft PR #111)
- Add the isolated amt_engine.playbook_v20 SHADOW_V2_0 engine with True Wilder ATR(20), EMA19 slope regimes, BTC Candidate B+ Regimes A/B/C, deterministic shadow trade keys, stop-first exits, and entry/exit-notional taker fee plus 18% GST in R.
- Add the scheduled BTC/XAUT 30m shadow logger and separate amt_engine_v20 state/trade/event schema. Freeze scheduled V1.4 logging as manual-only while preserving its source and historical ledger. Enforce $0 real capital and no order routing.
- Harden NSE NIFTY collection with curl_cffi Chrome impersonation, homepage cookie warm-up, bounded 401/403 backoff, v3/indices fallback, and persistent Neon collection telemetry. Move final weekday collection slots to 15:31 and 15:46 IST.
- Add NIFTY-only synthetic Black-76 delta/gamma using a labelled zero-carry put-call-parity forward, store forward-quality metadata, and calculate strictly bracketed 25Δ risk reversal plus Gamma × OI walls.
- Keep BTC/XAUT options collection at ATM ±10 listed strikes and reduce BTC strike OI badges to |ΔOI| ≥1.0 BTC.
- Replace the prior-auction strip with four 30m bar-close confluence cards across BTCUSD, XAUTUSD and NIFTY 50 Spot. Show top-two Call/Put GEX walls with ~30m ΔOI status, 0-DTE/1-DTE 25Δ skew and explicitly labelled Max Pain reference.
- Add the V2 $0 real-capital shadow positions/closed-ledger dashboard panel and 60-second in-memory Neon query cache.
- Add a daily 00:15 UTC rolling 48-hour Neon → Supabase backup into a private neon_backup schema, preserving all Supabase V1.0 tables.
- Add unit tests for ATR, regimes, exits, fee math, NIFTY Black-76, strict 25Δ interpolation, collector retries/telemetry, backup idempotency, dashboard synthesis and embedded JavaScript syntax.
- All database migrations remain manual; the backup workflow requires the SUPABASE_DB_URL GitHub secret. No live NIFTY smoke collection is run on weekends/off-session; perform the HTTP 200 + persisted-row verification during the next NSE session.


## Zero-Supabase daily Neon artifact backup and BTC term-structure skew strip
- Replace the Supabase-dependent backup workflow with a daily 00:15 UTC Neon-only artifact backup using `pg_dump | gzip -9` for the source and production branches; retain GitHub Actions artifacts for 30 days and keep a manual dispatch option.
- Display independently calculated 25Δ IV skew for the front expiry (0-DTE label) and next expiry (1-DTE label) side-by-side in the BTC Options OI strip, using the existing expiry-ranked metrics and preserving the no-extrapolation rule.
- No Supabase database, storage, schema, or credentials are required by the new backup workflow; no market-data or strategy logic changes.


## PR #113 — Guarded multi-asset V2 shadow logging
- After the BTC 30m candle pair and options snapshot succeed and XAUT candles/options collection completes, invoke the canonical `amt_engine.playbook_v20_shadow_logger.run_shadow_v20()` once per collector cycle.
- Require all three production writer/source-read-only/target-read-only V17 connection URLs; temporarily pin the runner environment to the approved production branch and restore the collector environment afterward.
- Runner exceptions are logged and isolated from the continuous collector. V2 remains `SHADOW_ONLY` with zero real capital and no order path.
- Add offline tests for credential gating, collection gates, production branch environment pinning/restoration, and runner exception isolation.
- No Supabase access or changes.


## PR #120 — V2 source endpoint pin and project guardrails
- Allow only the approved direct and `-pooler` hostnames for source branch `br-lingering-grass-ao07mgrx` in the canonical V2 logger; preserve the database path, read-only role/session identity, transaction read-only setting, and independent production writer/profile endpoint checks.
- Add offline unittest coverage for both accepted endpoints and rejection of an unapproved host, wrong database, and non-PostgreSQL URL; run the test in the collector Docker build.
- Add root `AGENTS.md` describing Milestone 1 through PR #120, the source/production schema split, and the $0 real-capital, zero-Supabase, and Draft PR #110 guardrails.
- Clarify that legacy Supabase backup/migration descriptions are historical only and not active authorization. No Supabase connection, query, migration, or write is performed by this change.
- No Neon data/schema writes, Railway environment changes, manual restarts, or manual deployments are part of this code change.

## Single-cycle collector and runtime-port support
- Add `--once` and `RUN_ONCE=true` modes for a single bounded collector pass without entering the continuous loop.
- Return exit code 0 only when the one-shot collection succeeds (NIFTY outside a due weekday IST slot is not applicable); collection-step failures return exit code 1 for scheduler visibility.
- Keep existing BTC immutable baseline and approved source-branch guards, XAUT isolation, and the canonical guarded Playbook v2.0 runner.
- Make the browser dashboard Docker command bind to runtime `PORT`, defaulting to 8080.
- Add offline tests for one-cycle success/failure and runtime Docker port configuration. No database, Neon schema, Supabase, Railway, thresholds, or real-capital behavior changed.

## AIE Phase 1C — isolated offline outcome evaluator
- Add a pure BTCUSD forward-outcome evaluator for 2/8/24 finalized 30-minute bars, anchored to the original report close and frozen report value area.
- Measure forward return, maximum upside/downside excursion, and future close counts above/within/below frozen VAH/VAL; exact VAH/VAL closes classify as within.
- Keep incomplete/invalid horizons pending for a one-hour grace period, then mark insufficient data; late-arriving data can resolve on retry.
- Add offline unittest coverage and a pull-request-only CI test step. No scheduled workflow behavior, ledger persistence, schema, Neon data, Supabase, or production integration is changed.


## AIE Phase 1D — isolated adapters and local PostgreSQL tests
- Add read-only BTCUSD source-candle and AIE report/horizon retrieval adapters, anchored at the original report close and limited to 24 finalized 30-minute PRICE candles.
- Add deterministic provenance payload construction around the unchanged Phase 1C evaluator, preserving the original report fingerprint and frozen value-area levels.
- Add an isolated outcome persistence adapter with immutable RESOLVED rows and recoverable INSUFFICIENT_DATA transitions; exercise it only against disposable PostgreSQL in pull-request CI.
- Add a pull-request-only test workflow with a disposable PostgreSQL service. No Neon connections or writes, migrations, scheduled observer behavior, Supabase operations, or Playbook v2.1 integration are introduced.

- Pin Phase 1D source reads to the approved source endpoint allowlist and require the dedicated ledger reader's expected host, database, and role; support both psycopg tuple and mapping row factories.


## Phase 0 — current platform documentation reconciliation (2026-12-10)
- Reconcile the current operating architecture as a ₹0/month target using GitHub Actions for bounded collection/AIE orchestration, Neon as the only active database platform, and Render for the read-only dashboard.
- Document the distinct Neon source, production, and Auction Intelligence ledger branch responsibilities; explicitly preserve source-branch authority for raw BTCUSD/XAUTUSD candles and all `options_oi.*` tables.
- Clarify that the dashboard is hosted on Render and collectors are orchestrated by GitHub Actions; legacy Railway references describe historical deployment states only.
- Clarify that daily Neon branch dumps are GitHub Actions artifacts with 30-day retention, not a permanent archive.
- Mark all Neon-to-Supabase backup/migration material as historical only. Supabase remains 100% untouched; Draft PR #110 remains open and unmerged.
- Documentation-only change: no Python, collector, workflow, dashboard, Neon schema/data/permissions, Supabase, or deployment changes.


## AIE Shadow Trade Manager v1.0.0 — Phases A–C (PR work)

- Commit the approved shadow-trade manager specification and add deterministic BTCUSD episode identity to newly inserted observer scenario cards; historical rows remain NULL and are not backfilled.
- Add an offline lifecycle engine with human-reported and system-shadow entry modes, risk geometry validation, deterministic eligible-bar timing, four-bar pending expiry, 24-active-bar expiry, data-gap handling, conservative same-candle stop/target ambiguity, and terminal-state rules.
- Add authenticated entry-plan, human-entry, and human-close APIs with a dedicated AIE writer boundary, read-only GET routes, append-only event records, and persistent request-hash/cached-response idempotency across restarts.
- Add a manual-only AIE migration target with a split pending/active EXPIRED constraint, frozen-plan/terminal-state BEFORE UPDATE guard, append-only event BEFORE UPDATE OR DELETE guard, and request idempotency table.
- Add U001–U050 offline tests and I001–I035 disposable PostgreSQL tests; run existing AIE observer, Phase 1D, and dashboard regression suites in pull-request CI.
- CI does not connect to Neon or apply migrations. No live AIE/source/production Neon branch, secret, Supabase object, Draft PR #110, or deployment is changed. Phase D remains separately gated.


## AIE Shadow Trade Manager integration PR

- Connect approved Mentor reviews to durable idempotent shadow-trade admission, with a retry path when review persistence succeeds but admission fails.
- Add BTCUSD shadow-trade dashboard panel with lifecycle counts, frozen entry-plan controls, system/human entry flows, manual close, and event history.
- Add identity-validated standalone worker CLI and optional final step in the scheduled single-cycle workflow; the step skips when the dedicated AIE writer secret is absent.
- Add a manual AIE request-cache endpoint constraint migration for `/admit`; CI validates it on disposable PostgreSQL only. No live schema change or deployment is performed by this PR.

- Adds a read-only queue for already-approved BTCUSD reviews that have not yet been admitted, so historical approvals can be materialized explicitly without changing the review record or inventing an entry.


## Aiven raw-only archive collector PR (2026-12-14)
- Add an isolated Aiven raw-only runner and BTCUSD 30m PRICE/OI and Yahoo Finance NIFTY 50 SPOT 15m collectors.
- Add raw-only persistence modes for BTC, XAUT, and NIFTY options; preserve BTC/XAUT exchange observations, omit XAUT `oi_xaut`, and persist only the original 11 NSE option columns without synthetic Greeks or collection-run telemetry.
- Add dedicated Delta and NIFTY GitHub Actions workflows with bounded schedules and manual dispatch; both consume only `AIVEN_RAW_DATABASE_URL`.
- Add offline safety, raw-schema, and idempotency regression tests; document the Aiven/Neon separation. No Aiven/Neon database writes, production schedule dispatch, secret edits, or deployment changes are part of the PR.
