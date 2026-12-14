# BTC AMT & Derivatives Observation Cockpit

> **Current operating boundary:** $0 real capital; shadow-only/no order routing. Supabase is 100% untouched and must not be connected to, queried, migrated, or written. Draft PR #110 must remain open and unmerged. Legacy Supabase-backup descriptions below are historical documentation only, not authorization or an active workflow.

## Daily AMT profile engine

- **Canonical:** AMT Engine V1.7 persists BTCUSD daily profiles in `amt_engine_v17.*` on production branch `br-snowy-water-aog0ilqw`.
- **Primary trigger:** successful 00:02 UTC collector cycle on `main`; the chained workflow derives the prior UTC session date from the collector run timestamp and requires zero matching provisional PRICE/OI rows before persistence.
- **Fallback:** the existing 00:25 UTC V1.7 scheduled workflow remains enabled and idempotent.
- **V1.0:** `amt_engine.*` is `LEGACY_ARCHIVED`; historical schemas and rows remain preserved and untouched. The manual V1.0 workflow is retired. See [V1.0 archive notice](docs/amt-engine-v1-legacy-archive.md).

Read-only observation and research services for BTC auction structure, XAUTUSD,
and the separately isolated NIFTY 50 SPOT auction/options context.

## Current platform topology (authoritative)

- **₹0/month target:** GitHub Actions + Neon + Render free service; no paid LLM API and no additional always-on service. Free-tier availability/limits are provider-controlled, so this is a design target rather than a guarantee.
- **GitHub Actions:** runs the bounded single-cycle source collector and the chained Auction Intelligence observer/Phase 1D evaluation. An external cron/scheduler triggers the collection workflow through `workflow_dispatch`. The existing Playbook shadow workflow remains separate. Offline CI tests do not dispatch production collection or apply migrations.
- **Neon:** the only active database platform. Source branch `br-lingering-grass-ao07mgrx` owns raw BTCUSD/XAUTUSD 30m candles, research profiles, and all `options_oi.*`; production branch `br-snowy-water-aog0ilqw` owns BTCUSD-only V1.7 persisted profiles, BTCUSD/XAUTUSD Playbook shadow state/trades, and NIFTY 50 SPOT data; AIE branch `br-dark-forest-aol90jwa` owns AIE reports/outcomes/disagreements.
- **Render:** hosts only the read-only FastAPI dashboard at https://market-amt-dashboard.onrender.com, auto-deployed from `main` using `browser_dashboard/Dockerfile`. Render does not run the collector.
- **Backup:** daily Neon-only GitHub Actions artifacts, retained for 30 days. This is not permanent archival.
- **Supabase:** 100% untouched. No connection, query, migration, backup, or write. Draft PR #110 remains open and unmerged.

The source/production/AIE branch boundaries are authoritative; do not use the AIE branch as a market-data source. The dashboard and all readers must remain read-only. Price Action + AMT lead interpretation; Futures OI and options remain descriptive context, not standalone directional signals.


## Dashboard hosting

The FastAPI browser dashboard in `browser_dashboard/` is hosted on **Render** and auto-deploys from the repository's `main` branch. The former Railway dashboard service is legacy and stopped; it is not an active deployment target. Dashboard changes merged to `main` are deployed by Render. Market/research views and ledger GETs use read-only connections; the authenticated Mentor review and Shadow Trade Manager POST routes use dedicated least-privilege AIE-only writer roles. The dashboard does not run collectors.

## NIFTY 50 SPOT options context

The NIFTY suite samples the nearest two NSE expiries and up to 21 ATM-centred
strikes per expiry, storing CE/PE observations in
`options_oi.nifty_chain_snapshots`. Summaries are descriptive only. See
[DATABASE.md](DATABASE.md) for branch identity, migration, permissions,
retention, and data boundaries. The scheduled GitHub Actions collector invocation uses the approved Neon environment; the NIFTY collector uses its designated `NIFTY_OPTIONS_DATABASE_URL` secret where configured. The collector does not
write BTC, AMT, or Playbook data. The migration is manual and is never run by CI.

## Playbook Options-Gamma v0.1 shadow research

The isolated BTC 0-DTE Gamma Blast logger is shadow-only: fixed $1.00 premium
debit (1R), $0 real capital, and no order routing. It evaluates inside the
existing BTC options collector :02/:32 UTC cycle and writes only
`options_oi.gamma_blast_shadow_trades`. The BTCUSD dashboard card is read-only.
The ledger migration is manual and is never run by CI. See DATABASE.md for
branch identity, permissions, lifecycle accounting, and fee assumptions.


## NIFTY collection and canonical spot

The bounded GitHub Actions collector invocation runs the existing `continuous_collector.py` one-shot path and schedules the NSE options collector at 09:16, 09:46, 10:16, 10:46, 11:16, 11:46, 12:16, 12:46,
13:16, 13:46, 14:16, 14:46, 15:16, 15:31, and 15:46 IST on weekdays. The
GitHub Actions workflow remains available for manual `workflow_dispatch`;
it no longer runs a competing cron. Existing market-hours validation and
idempotent snapshot upserts are retained.

The NIFTY overview and Value Ladder share one CMP: the latest current-session
NSE option-chain `underlyingValue` when available, otherwise the latest
completed Yahoo Finance 15-minute close. The source is identified beside the
Latest NIFTY 50 Spot card. This does not change BTC collection or Playbook
logic.

## XAUTUSD observation tab

XAUTUSD is collected as an independent, observation-only market stream alongside the BTC :02/:32 UTC cycle. The XAUT worker fetches paired 30m `XAUTUSD` PRICE and `OI:XAUTUSD` candles with an idempotent seven-day startup backfill, plus the two nearest active option expiries and ATM ±10 listed strikes per expiry. Option OI is stored in both contracts and XAUT using the verified 0.001 XAUT contract multiplier. XAUT has no Playbook v1.4, Options-Gamma v0.1, signal, or execution integration. Apply the additive migration in `migrations/20261130_xaut_options_oi.sql` manually; CI never applies it.

## Phase 1 promotion — SHADOW_V2_0 (24/7, $0 real capital)

The scheduled Playbook v1.4 logger is archived/manual-only; its source and historical ledger are preserved. The current Playbook V2.1 asset-calibrated shadow logic processes completed BTCUSD and XAUTUSD 30-minute closes across Asia, Europe and US sessions (the persisted strategy identifier remains `SHADOW_V2_0`). It writes only amt_engine_v20.shadow_state, shadow_trades, and shadow_events on the Playbook production branch. The database enforces one open shadow trade per asset, real_capital_usd = 0, and mode = SHADOW_ONLY. There is no order-routing code or exchange execution credential.

BTC uses canonical V1.7 prior-session profiles and Candidate B+ with a continuous 1-DTE 25Δ skew, expiry-wall handover in the final two hours before 0-DTE settlement, and the post-washout Regime C. XAUT uses 0-DTE primary options and its 48-completed-bar, $1-row, 70% prior-day TPO reconstruction. The XAUT Candidate A logger applies the stated directional Futures OI alignment as an additional gate: contracting OI for LONG and expanding OI for SHORT. Fee R is calculated from entry and exit notionals at the 0.118% round-trip taker rate plus 18% GST. These are shadow observations, not profitability guarantees.

## NIFTY collection hardening and synthetic Greeks

The NSE collector uses curl_cffi with Chrome impersonation, homepage cookie warm-up, option-chain-v3/indices fallback, and bounded 401/403 retries. Failed and successful attempts are written to options_oi.nifty_collection_runs. The final weekday slots are 15:31 and 15:46 IST. The NIFTY-only Black-76 Greeks use an indicative zero-carry put-call-parity forward F = K + CE_LTP - PE_LTP (median of at least three matched strikes within 5% of spot), discount factor 1.0, and NSE IV converted from percent to decimal. The stored forward is explicitly synthetic, not an observed futures quote. 25Δ RR interpolation is strictly bracketed; missing brackets remain unavailable rather than extrapolated. No extra NSE API request is added.

## Live bar-close synthesis and cache

BTCUSD, XAUTUSD and NIFTY 50 Spot each display four descriptive 30-minute confluence cards: prior auction location, EMA19/Wilder ATR20 slope plus sub-session value step, Futures OI flow, and expiry options context. Call/put GEX walls show their available ~30-minute OI change as HOLDING or REDUCING; Max Pain is labeled an expiry reference / OI-derived estimate. NIFTY Spot explicitly reports Futures OI unavailable because no aligned spot Futures OI series is collected. Dashboard Neon query results are cached in memory for 60 seconds.


## Single-cycle collector mode for scheduled free-host execution

The collector supports a bounded invocation with `python continuous_collector.py --once`
or `RUN_ONCE=true`. It performs one BTCUSD PRICE/OI pass, BTC options collection
when the paired completed candle is ready, independent XAUTUSD candles/options
collection, the canonical guarded Playbook V2.1 shadow logger when its collection
prerequisites succeed, and NIFTY 50 SPOT collection only when a scheduled weekday
IST slot is due. It exits without entering the continuous polling/sleep loop.

A successful cycle (including NIFTY being legitimately not due) returns exit code
`0`. Any collection-step failure or missing BTC completed PRICE/OI pair returns
`1`, making failures visible to cron/scheduler hosts. Fatal startup, branch
identity, database identity, or frozen-baseline validation errors remain nonzero.

For a host scheduler, use cron UTC `16,46 * * * *` (the NIFTY 09:16 and 09:46 IST
slots align to 03:46 and 04:16 UTC; the cadence continues every half hour). The
application requires the existing approved Neon environment and credentials;
this documentation does not authorize or perform any hosting, database, or secret
configuration changes. The browser dashboard container binds to runtime `PORT`,
defaulting to 8080.

## Historical (inactive) Neon → Supabase backup proposal

This is retained as historical project context only. It is not an active or approved workflow. Do not configure SUPABASE_DB_URL, connect to Supabase, or execute this proposal. The current project guardrail is Supabase 100% untouched.

## AIE Phase 1C — offline forward-outcome evaluator

The isolated `outcome_evaluator.py` module evaluates BTCUSD report outcomes over 2, 8, and 24 finalized 30-minute candles. It anchors strictly to the original report `candle_close`, excludes the anchor candle, and uses only the report's frozen developing VAH/VAL. It calculates forward close return, maximum upside/downside excursion, and future close counts above/within/below that frozen value area. Missing or invalid data remains `PENDING` for a one-hour grace period after the horizon; at the deadline it becomes `INSUFFICIENT_DATA`. This phase is a pure offline evaluator with unittest coverage only: it does not read databases, write `auction_intelligence.outcomes`, alter reports, or run in the scheduled observer workflow.


## AIE Phase 1D — scheduled outcome evaluation and ledger persistence

The Phase 1D workflow runs after the Auction Intelligence observer. It reads finalized BTCUSD PRICE 30-minute candles from the source branch and eligible AIE reports from the dedicated ledger branch, evaluates the 2/8/24-bar horizons against the original report close and frozen value-area levels, and persists deterministic outcome records to the AIE ledger branch. Reads use transaction-read-only connections; writes are limited to the AIE outcome ledger and preserve resolved-row immutability. Pending horizons remain pending until sufficient future finalized bars are available. This workflow does not write source candles, Playbook shadow ledgers, or Supabase.


## AIE Phase 2 PR 5 — human review and scenario grading (manual migration)

The Mentor dashboard presents authenticated `Approve / Track in Shadow` and `Reject`
controls for active conditional/default scenario cards. Reviews are append-only, per-card
one-decision records protected by CSRF and request idempotency. Approval means tracking
the scenario in shadow research only; it never places or authorizes an order.

Phase 1D separately grades system-generated and on-time human-approved scenario cohorts at
2, 8, and 24 completed 30-minute bars. Reviews after the first forward bar close are excluded
from the human-approved cohort to avoid hindsight. Measurements are descriptive only:
forward return, excursions, and reference target/invalidation touch; no probability claims.

The AIE-only schema and narrow role grants are in the manual SQL file
`migrations/20261210_aie_human_review_scenarios.sql`. This migration and the Render
human-review connection secret are not applied/configured until separately approved.


## AIE Shadow Trade Manager — approved v1.0.0, Phases A–C

The AIE Shadow Trade Manager tracks only explicitly human-approved BTCUSD scenarios. It supports human-reported entries and deterministic system shadow entries, freezes the original risk plan, records an append-only event history, and expires pending entries after four eligible 30m bars or active trades at bar 24. It is strictly `SHADOW_ONLY`: $0 real capital and no broker/order path.

The implementation is being delivered as an isolated PR with offline engine/API code, a manual-only AIE-branch migration artifact, and disposable PostgreSQL tests. CI never connects to Neon and never applies the migration. Historical scenario-card rows retain NULL episode identity; the observer assigns deterministic identity only to newly inserted directional cards. Live AIE schema/role/grant review and any migration, secret provisioning, worker activation, or deployment remain separately gated Phase D. See [docs/AIE_SHADOW_TRADE_MANAGER_SPEC.md](docs/AIE_SHADOW_TRADE_MANAGER_SPEC.md).


## AIE Shadow Trade Manager integration (PR work)

- The BTCUSD Mentor approval flow now records the immutable human review, then separately admits it to the AIE shadow-trade ledger with a durable `/admit` idempotency key. If admission fails after review succeeds, the dashboard preserves the review and offers a retry.
- The BTCUSD Shadow Trade Manager panel reads the AIE ledger and exposes entry-plan submission, explicit human-reported entry, manual close, and append-only event history. It remains BTCUSD-only, `SHADOW_ONLY`, $0 real capital, and has no order/broker path.
- The scheduled collector workflow runs the lifecycle worker after the Mentor/Phase 1D cycle only when `AIE_SHADOW_TRADE_DATABASE_URL` is configured; otherwise it exits successfully without changing existing cycle behavior.
- The additive admission idempotency constraint migration is a manual Phase D artifact. CI tests it on disposable PostgreSQL; it is not applied automatically to live Neon.


## Aiven raw-only market-data archive (PR #179)

The isolated Aiven archive stores unmodified exchange observations only. The feature branch adds `scripts/collect_aiven_raw.py --feed delta|nifty`, using only `AIVEN_RAW_DATABASE_URL` and requiring an `.aivencloud.com` hostname, the `defaultdb` database, TLS, and a live database-identity check. Delta collection covers BTCUSD/XAUTUSD 30m PRICE/OI candles and their options observations; NIFTY collection covers Yahoo Finance `^NSEI` 15m OHLCV and the original raw 11-column NSE options chain. The Aiven path bypasses Neon baseline checks, AMT profiles, synthetic NIFTY Greeks, locally derived XAUT `oi_xaut`, shadow processing, and archive cleanup. New scheduled workflows also expose manual dispatch for a separately approved single-cycle test. CI tests are offline and do not connect to Aiven or Neon.
