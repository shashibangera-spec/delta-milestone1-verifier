# Neon database layout — Delta BTC research

> **Current operating boundary:** ₹0/month target; $0 real capital; shadow-only/no order routing. Neon is the only active database platform. Supabase is 100% untouched: do not connect, query, migrate, back up, or write to it. Draft PR #110 must remain open and unmerged. Any Supabase references below are historical context only and are not authorization to execute them.

## Current branch ownership (authoritative)

Neon project: `amt_research` (`old-surf-34279165`).

| Branch | Authoritative data | Rules |
|---|---|---|
| `br-lingering-grass-ao07mgrx` — source | Raw paired BTCUSD/XAUTUSD 30m PRICE/OI in `research.delta_candles`; research profiles in `research.amt_auction_daily`; all BTC/XAUT/NIFTY options snapshots and Gamma Blast shadow objects in `options_oi.*`; NIFTY collection telemetry | Always query this branch for raw BTCUSD/XAUTUSD candles and every `options_oi.*` table. |
| `br-snowy-water-aog0ilqw` — production | `amt_engine.daily_profiles` for BTCUSD only; Playbook shadow state/trades/events for BTCUSD and XAUTUSD; NIFTY 50 SPOT data | Do not assume a persisted V1.7 XAUTUSD profile exists here. |
| `br-dark-forest-aol90jwa` — AIE ledger | `auction_intelligence` reports, outcomes, and disagreements/evaluation records | Ledger only. Inherited objects from the fork point do not make this branch an alternate market-data source. |

The dashboard is hosted on Render. Market/research views and AIE ledger GETs use read-only access; authenticated human-review and shadow-trade POSTs use dedicated least-privilege writer roles on the AIE branch only. An external cron/scheduler triggers the bounded collection workflow through GitHub Actions `workflow_dispatch`; GitHub Actions runs the collector, chained AIE jobs, and (when configured) the shadow-trade lifecycle worker. Production migrations are manual and separate from CI. The Neon-only artifact backup is retained for 30 days in GitHub Actions; it is not a permanent archive. No fourth Neon branch or separate database is part of the active architecture.

---

## Existing immutable research objects
The existing `research.delta_candles`, `research.delta_candles_provisional`,
`research.amt_30m_features`, and `amt_engine` objects are outside the scope of
the options OI feature. This feature does not alter their schemas or data.

## Delta BTC options OI snapshots
Apply `migrations/20261129_delta_btc_options_oi.sql` manually to database
`amt_research` on collector branch `br-lingering-grass-ao07mgrx` after review.
It creates the isolated `options_oi.btc_chain_snapshots` table and grants SELECT
to the existing `amt_dashboard_ro` role. It does not create or change roles.

The continuous collector writes using its existing collector database URL in a
separate connection and transaction. The dashboard reads through its existing
read-only `SOURCE_DATABASE_URL` connection, which is validated against the
approved collector-branch host and `amt_dashboard_ro` identity.

Rows are sampled for the nearest two upcoming expiries and ATM +/- ten listed
strikes per expiry and option type (up to 84 rows). `expiry_ts` is 12:00 UTC on
the symbol's DDMMYY date. The retention predicate is
`expiry_ts < snapshot_ts - interval '14 days'`, i.e. settlement plus 24 hours.

## Rollback
No automatic rollback is performed. If rollback is separately approved, first
stop the collector's options subtask, then revoke the read-only grants and drop
only `options_oi.btc_chain_snapshots` and `options_oi` using the commented
rollback statements in the migration. Do not drop or modify `research` or
`amt_engine` objects.

## NIFTY 50 SPOT options context snapshots
The isolated `options_oi.nifty_chain_snapshots` table stores the nearest two NSE
expiries and ATM ±10 listed strikes for CE/PE (up to 84 rows per snapshot).
Fields preserve NSE open interest, change in OI, implied volatility, last price,
traded volume, spot, and expiry settlement timestamp.

Apply `migrations/20261129_nifty_options_oi.sql` manually to `amt_research`
on collector branch `br-lingering-grass-ao07mgrx` only after PR CI is green.
The migration grants SELECT on this table to existing `amt_dashboard_ro`.
The dashboard reads it through the existing read-only `SOURCE_DATABASE_URL`;
the collector uses the dedicated `NIFTY_OPTIONS_DATABASE_URL` secret.

Expiry settlement is 15:30 IST (10:00 UTC). The collector removes rows where
`expiry_ts < snapshot_ts - interval '24 hours'` in the save transaction.
The bounded GitHub Actions source-collector workflow invokes the existing collector for the weekday NSE collection slots at
09:16, 09:46, 10:16, 10:46, 11:16, 11:46, 12:16, 12:46, 13:16, 13:46,
14:16, 14:46, 15:16, and 15:31 IST. The GitHub Actions workflow is retained
as a manual `workflow_dispatch` fallback and uses the same NSE market-hours guard.

Dashboard metrics (local max pain, PCR, OI walls, OTM ±10 IV skew) are
descriptive chain summaries, not directional or execution signals.

## Playbook Options-Gamma v0.1 — isolated shadow ledger

Apply `migrations/20261129_gamma_blast_shadow.sql` manually to database
`amt_research` on collector branch `br-lingering-grass-ao07mgrx` only after
PR CI is green. The migration adds nullable `last_price` to the existing BTC
chain snapshot table (the option premium is required for debit-ticket sizing)
and creates the single isolated `options_oi.gamma_blast_shadow_trades` ledger.
It grants schema USAGE and table SELECT to the existing `amt_dashboard_ro`
role. It does not create roles or modify Playbook v1.4, AMT Engine, or NIFTY
objects.

The evaluator runs after the BTC chain snapshot is committed, inside the
existing collector's :02/:32 UTC cycle and same database connection. Evaluator
errors are isolated from core PRICE/OI and chain persistence. It uses the
previous complete UTC day's 48 confirmed PRICE candles for prior VA, today's
contiguous completed prefix for live developing VA, the completed Europe
sub-session profile step, same-bar Futures OI expansion, and the 0-DTE strike
OI rebuild. A unique expiry_date and unique entry_candle_time enforce the
one-trade-per-UTC-expiry-day cap and idempotency. No extra wake-up, scheduler,
or compute is introduced.

Each ticket's premium debit is $1.00 before fees (qty = $1 / option premium).
The approximate fee model per leg is the lesser of 0.03% of spot notional and
10% of premium notional, plus 18% GST on that fee. Entry fee is charged once
on the full quantity; exit fees apply to each partial/final close. Therefore
all-in loss can be slightly greater than the nominal $1 premium risk. These
are explicit research estimates, not a claim of exact exchange billing.

The dashboard card reads only this ledger through the existing source-branch
read-only `SOURCE_DATABASE_URL`. The feature is strictly shadow-only:
`$0` real capital and no live orders.

No-trade evaluation outcomes are also idempotently recorded in the same ledger with status `NO_TRADE`; they do not consume the daily trade cap. A partial unique index limits `OPEN`/`CLOSED` trades to one per expiry date, while the unique entry candle key prevents duplicate evaluations.


The NIFTY overview reads the latest non-null NSE `spot_price` through the
existing read-only `SOURCE_DATABASE_URL`. A current-session NSE observation
is the canonical CMP for the Value Ladder and Latest NIFTY 50 Spot card;
otherwise the latest completed Yahoo Finance 15-minute close is used. The
selected source and observation timestamp are included in the overview
payload. No schema or migration change is required.

## XAUT options OI snapshots
Apply `migrations/20261130_xaut_options_oi.sql` manually to database `amt_research` on the existing collector branch `br-lingering-grass-ao07mgrx`. No Neon branch is created. The migration adds only `options_oi.xaut_chain_snapshots` and SELECT access for the existing `amt_dashboard_ro` role; it does not alter BTC/NIFTY tables or role definitions.

The XAUT options collector is separate from the BTC options collector and Options-Gamma path. It samples the two nearest active expiries, ATM ±10 strikes, and uses the 16:00 UTC settlement convention and 0.001 XAUT contract value. The dashboard reads this table through the existing read-only source connection. The XAUT candle path writes paired `XAUTUSD` / `OI:XAUTUSD` rows to the existing `research.delta_candles` table with a seven-day idempotent backfill; it does not participate in BTC historical integrity checks.

Rollback is manual and requires separate approval. Revoke SELECT and drop only `options_oi.xaut_chain_snapshots`; do not drop the shared `options_oi` schema or any BTC/NIFTY objects.

## Playbook V2.1 — isolated multi-asset shadow ledger (persisted strategy key SHADOW_V2_0)

Apply migrations/20261205_playbook_v20_shadow.sql manually to amt_research on Playbook branch br-snowy-water-aog0ilqw. The migration creates only amt_engine_v20.shadow_state, shadow_trades, and shadow_events. V1.4 tables and historical rows are not modified. amt_v17_writer_login receives INSERT/UPDATE access to the v2 shadow objects; amt_dashboard_ro receives SELECT only. Database constraints enforce $0 real capital, SHADOW_ONLY mode, and one open position per asset.

The v2 logger reads completed 30m PRICE/OI candles and option snapshots from br-lingering-grass-ao07mgrx, and canonical BTC V1.7 profiles from br-snowy-water-aog0ilqw. The source and profile connections use amt_dashboard_ro and are transaction read-only. The only writes are the three new amt_engine_v20 tables on the Playbook branch. The v1.4 workflow is manual-only; v2 runs at :07/:37 UTC.

BTC Candidate B+ uses continuous 1-DTE 25Δ RR25; the wall confirmation rank is 1 normally and 2 during 10:00–12:00 UTC. Regime A requires flat slope, a trap reclaim, a non-reducing relevant wall, and RR25 greater than -10 for LONG / less than +10 for SHORT. Regime B is the 24/7 trend breakout/failed retest with aligned slope, value step, expanding Futures OI, and RR25 thresholds. Regime C is the post-washout reversal: 2-bar Futures OI contraction at least 10%, 0-DTE ATM IV above 115% and contracting, and the first reversal close; stop is beyond the flush extreme by one ATR, target is developing dVAL/dVAH or 2R, and max hold is six bars.

XAUT Candidate A uses 0-DTE primary options, a flat-slope prior-value rejection/reclaim, non-reducing relevant option wall, and the directional Futures OI alignment (OI contracting for LONG, expanding for SHORT). XAUT profiles are reconstructed from 48 completed UTC-day 30m bars, $1 TPO rows, and 70% value area; they are explicitly non-V1.7. Both assets use 30m EMA19 and Wilder ATR20. The fee model charges the 0.118% round-trip taker rate across actual entry and exit notionals plus 18% GST in R.

## NIFTY telemetry and synthetic Black-76 columns

Apply migrations/20261205_nifty_collection_telemetry.sql manually to amt_research on source branch br-lingering-grass-ao07mgrx. It adds only the NIFTY collection-run telemetry table and NIFTY-only synthetic forward/Greek columns to options_oi.nifty_chain_snapshots. The collector records scheduled time, snapshot time, final HTTP status plus the full per-request HTTP status history, rows captured, attempt count, success, spot and error text. amt_research_owner can write; the existing amt_dashboard_ro can read. No BTC/XAUT or Supabase V1.0 table is altered.

Synthetic Greeks use Black-76 with an indicative zero-carry parity forward F = K + CE_LTP - PE_LTP, requiring at least three matched CE/PE strikes and rejecting parity estimates more than 5% from spot. The median forward, MAD, matched-pair count, discount factor 1.0, time-to-expiry, signed delta, positive gamma and method label are stored per row. This is a synthetic estimate, not a quoted NSE futures forward. NIFTY 25Δ RR is interpolated only when both call and put delta sets bracket 0.25.

## Historical only — retired Neon-to-Supabase backup design (DO NOT EXECUTE)

This section is retained only as a record of a retired design. It is not an active workflow or migration instruction. Do not create/use `SUPABASE_DB_URL`, connect to Supabase, apply `migrations/20261205_supabase_neon_backup.sql`, or perform any Supabase operation. Supabase remains 100% untouched. The current backup is a Neon-only GitHub Actions artifact workflow with 30-day retention and no database destination.


## PR #120 — approved V2 source endpoint identity

The V2 shadow logger source connection is pinned to source branch `br-lingering-grass-ao07mgrx` and database `amt_research`. Its only accepted source URL hostnames are the explicit direct endpoint `ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech` and pooler endpoint `ep-sparkling-queen-aoqgp0mw-pooler.c-2.ap-southeast-1.aws.neon.tech`. Both retain the existing `amt_dashboard_ro` connected-role/session-role checks and transaction read-only setting. The production writer remains pinned to `br-snowy-water-aog0ilqw`; the target profile read remains separately pinned to that branch and its read-only identity.

Canonical branch placement: source branch contains `research.delta_candles` (PRICE/OI distinguished by `series_type`) and `options_oi.btc_chain_snapshots` / `options_oi.xaut_chain_snapshots`. The production branch contains `amt_engine.daily_profiles` for BTCUSD only and the Playbook V2 shadow state/trade/event ledgers (persisted strategy key `SHADOW_V2_0`). Do not assume the source candle relation is mirrored to production.

No schema, migration, Supabase, or collector data changes are part of the endpoint allowlist fix.

## AIE Phase 1C — outcome evaluation boundary

The Phase 1C evaluator is currently a pure offline Python module. It consumes an immutable report snapshot plus finalized BTCUSD 30-minute candle rows supplied by its caller; it has no database connection or persistence adapter. It anchors forward measurements to the report's original `candle_close` and frozen report VAH/VAL, with 2/8/24-bar horizons and a one-hour post-horizon grace period. No schema migration, SQL write, permission change, or scheduled database query is included. The existing `auction_intelligence.outcomes` table remains untouched; mapping evaluator results to persisted outcome rows is a separate future change requiring explicit design/approval.


## AIE Phase 1D — read and persistence boundary

The `aie_phase1d.py` workflow adapter reads `research.delta_candles` from source branch `br-lingering-grass-ao07mgrx` and AIE reports/outcomes from the dedicated ledger branch. Each reader begins with `SET TRANSACTION READ ONLY`. The source window starts inclusively at the report's original `candle_close`, is capped at 12 hours (24 subsequent 30-minute bars), and excludes any candle whose interval has not closed by the supplied `as_of` time.

The scheduled Phase 1D workflow persists deterministic horizon results only to `auction_intelligence.outcomes` on the AIE ledger branch. The persistence adapter is tested against disposable PostgreSQL in CI as well as exercised by the approved workflow. RESOLVED rows are immutable; INSUFFICIENT_DATA may later resolve but cannot be downgraded to PENDING. It does not write source candles, Playbook ledgers, or Supabase.


## PR 5 — Human review and separate scenario outcome grading (manual AIE-branch migration)

Migration `migrations/20261210_aie_human_review_scenarios.sql` is manual and limited to
`amt_research` on `br-dark-forest-aol90jwa`. It creates `auction_intelligence.scenario_cards`,
`human_reviews`, and `scenario_outcomes`, plus the least-privilege `aie_human_review_login`.
It is never applied by CI. AIE reports and their card payloads remain immutable; cards are
persisted idempotently by report id and scenario key.

The dashboard review POST is HTTP Basic-authenticated, HMAC-signed CSRF-token and
HttpOnly/Secure/SameSite cookie protected, and requires a UUID idempotency key. Each card
accepts one immutable decision: `APPROVE_TRACK_SHADOW` or `REJECT`. Review writer grants
are limited to insert and select of idempotency columns on `human_reviews`; it cannot read
market reports/cards or update/delete decisions. The dashboard's existing AIE read-only
role is used for card eligibility and display.

Phase 1D records separate `SYSTEM_SCENARIO` and `HUMAN_APPROVED_SCENARIO` cohorts at
2/8/24 completed 30-minute bars. Approved cohort inclusion requires the review timestamp
to be strictly before `report.candle_close + interval '30 minutes'`, excluding reviews
submitted after the first forward bar has closed. Outcomes contain path-return/excursion
measurements and scenario target/invalidation-touch observations, not trade fills, win
probabilities, or execution claims. Resolved rows are immutable; pending/insufficient rows
follow the existing Phase 1D status progression.

No SQL was executed. Source/production Neon branches and Supabase remain untouched.


## AIE Shadow Trade Manager — Phase A–C migration target (not applied)

The approved target specification is [docs/AIE_SHADOW_TRADE_MANAGER_SPEC.md](docs/AIE_SHADOW_TRADE_MANAGER_SPEC.md). The SQL artifact is `migrations/20261211_aie_shadow_trade_manager.sql`, targeting only `amt_research` on AIE branch `br-dark-forest-aol90jwa`, schema `auction_intelligence`. It adds nullable deterministic episode identity to newly observed scenario cards and defines the proposed `shadow_trades`, append-only `shadow_trade_events`, and durable `shadow_trade_requests` objects.

The trade table separates pending-entry expiry (NULL entry price/time, `PENDING_ENTRY_4_ELIGIBLE_BARS`) from active-trade expiry (entry price/time required, `ACTIVE_24_BAR_LIMIT`). A database BEFORE UPDATE trigger freezes the admitted plan and terminal states; a BEFORE UPDATE OR DELETE trigger enforces event append-only behavior. API idempotency stores a request hash and cached JSON response transactionally.

**This migration is an artifact only. It has not been applied.** No live branch has been connected to or changed by Phase A–C. No roles, grants, passwords, production secrets, worker activation, or deployment changes are included. Phase D must first verify actual live schema types, role catalog and memberships, ownership, existing grants, and migration conventions, then obtain separate approval before any live operation. CI uses a disposable PostgreSQL service only. The Source and Production branches, Supabase, and Draft PR #110 remain untouched.


## AIE Shadow Trade Manager — integration PR

The AIE branch `br-dark-forest-aol90jwa` owns `auction_intelligence.shadow_trades`, `shadow_trade_events`, and `shadow_trade_requests`. The dashboard's `AIE_SHADOW_TRADE_DATABASE_URL` uses only the `aie_shadow_trade_login` role on this branch; its reader remains the separate `aie_dashboard_reader`. The worker reads finalized BTCUSD 30m PRICE candles from source branch `br-lingering-grass-ao07mgrx` using `V17_SOURCE_READONLY_DATABASE_URL` and writes lifecycle transitions only to AIE.

`migrations/20261211_aie_shadow_trade_admission_idempotency.sql` widens the existing `shadow_trade_requests_endpoint_check` to allow `/admit`. This is a manual additive migration artifact: CI applies it only to disposable PostgreSQL, never to live Neon. Apply it to the AIE branch only after explicit live-migration approval and before enabling approval-to-admission writes. The worker step skips cleanly until its GitHub Actions secret exists.


## Aiven raw-only archive target (PR #179)

Aiven PostgreSQL service `pg-206cf283`, database `defaultdb`, is a separate raw-observation archive; it is not a replacement for Neon. The six approved target tables are:

- `research.delta_candles` and `research.delta_candles_provisional`: Delta 30m BTCUSD/XAUTUSD PRICE and OI series, including source payloads and provisional observations.
- `research.nifty_ohlc_15m`: Yahoo Finance `^NSEI` 15m OHLCV; volume remains nullable.
- `options_oi.btc_chain_snapshots`: Delta BTC option-chain exchange observations and parsed contract metadata, including last price and exchange IV/Greeks.
- `options_oi.xaut_chain_snapshots`: Delta XAUT option-chain observations; raw archive mode retains `oi_contracts` and omits locally calculated `oi_xaut`.
- `options_oi.nifty_chain_snapshots`: original 11 NSE-provided/parsed columns only; no synthetic Greeks or `nifty_collection_runs` telemetry.

The dedicated Aiven collector accepts only `AIVEN_RAW_DATABASE_URL`, checks the PostgreSQL URL host suffix `.aivencloud.com`, requires URL database `defaultdb`, enforces TLS, and confirms `current_database() = 'defaultdb'` before collection. It has no fallback to `DATABASE_URL`, Neon branch variables, Supabase variables, or production credentials. The new Aiven workflows are separate from all existing Neon workflows. No raw archive cleanup is performed; storage growth and any retention policy require separate review and approval. Tests use offline fakes only. The Aiven workflow's manual dispatch is not run as part of PR validation.

Neon remains the authoritative research/production platform under its existing branch boundaries. The Aiven archive contains no AMT/TPO profiles, calculated research features, shadow trades/state, or execution records.
