# AGENTS.md — Delta / BTC AMT Research Project

## Purpose and operating philosophy

This repository supports a research and observation system, not an automated trading system. Price action and Auction Market Theory (AMT) are the primary analytical framework. Futures open interest and options-derived measures are descriptive context only; they are not standalone directional signals. Avoid unsupported causal claims about participant identity or dealer behaviour.

All execution-related work remains shadow-only. The system must not route orders, place trades, or deploy real capital.

## Project journey: Milestone 1 through PR #120

- **Milestone 1 — Delta BTCUSD observation baseline:** established a bounded observation of Delta BTCUSD ticker open interest and compared BTC-normalized stream OI with the exchange's 30-minute OI candles. Incomplete observation windows were explicitly labelled provisional; the baseline did not claim full-candle OHLC parity.
- **Milestone 2 — isolated Neon research ingestion:** created the isolated `amt_research` data path and retained immutable historical checksums while incrementally collecting Delta PRICE and OI 30-minute candles.
- **AMT V1.7:** added the 48-bar, 30-minute closed-session profile path. The canonical auction session is 05:30 IST to the following 05:30 IST (00:00–00:00 UTC), with a single completed profile per closed session.
- **Options and cross-asset collection:** added BTC and XAUT option-chain snapshots and XAUT candle collection, with bounded strike slices and explicit expiry handling. NIFTY options collection is separately scheduled to Indian market time.
- **Playbook V2.0 shadow path:** added the canonical `amt_engine.playbook_v20_shadow_logger.run_shadow_v20()` hook after BTC candles/options and XAUT collection complete. It reads approved source/profile branches and writes only the isolated V2 shadow ledger on the approved production branch. It is idempotent by asset and completed candle.
- **Dashboard integration:** dashboard views expose AMT, futures, options, confluence and shadow observations. UI filtering is per asset; historical shadow/archive panels remain secondary to current observation.
- **PR #118–#119:** refined the dashboard and corrected the collector image's unittest invocation, adding a unittest-compatible strike-slice regression suite and retaining the AMT package image test.
- **PR #120:** accepts both explicitly allowlisted direct and `-pooler` Neon endpoint hostnames for the approved source branch. It does not weaken database-name, database-role, branch-ID, production-writer, or target-branch identity checks. It also documents these invariants and tests the source endpoint allowlist.

## Canonical Neon topology and schemas

Neon project: `old-surf-34279165`; database: `amt_research`.

### Source / collector branch

Branch ID: `br-lingering-grass-ao07mgrx`.

- `research.delta_candles` stores both PRICE and OI observations in one relation, distinguished by `series_type` (`PRICE` or `OI`). Do not assume a separate `research.delta_oi_candles` table.
- `options_oi.btc_chain_snapshots`
- `options_oi.xaut_chain_snapshots`

The approved source endpoint hostnames are:
- `ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech`
- `ep-sparkling-queen-aoqgp0mw-pooler.c-2.ap-southeast-1.aws.neon.tech`

Both hostnames are explicitly allowlisted for this one source branch. No suffix/prefix wildcard or arbitrary Neon endpoint is permitted.

### Production profile / shadow branch

Branch ID: `br-snowy-water-aog0ilqw`.

- `amt_engine_v17.session_profiles` — completed V1.7 session profiles.
- `amt_engine_v20.shadow_state` — per-asset V2 shadow processing state and candle cursor.
- V2 shadow events/trades are stored in the corresponding `amt_engine_v20` shadow ledger relations.

The production writer endpoint and role validation remain separately pinned. The collector's live source URL must never be substituted for the production writer URL.

## Environment and identity guardrails

- `SOURCE_DATABASE_URL` is the collector's source-branch connection; it must resolve to `br-lingering-grass-ao07mgrx`.
- `V17_SOURCE_READONLY_DATABASE_URL` is the V2 logger's source read-only connection and must use one of the two allowlisted source endpoint hosts, database `amt_research`, and expected read-only role.
- `V17_PROD_DATABASE_URL` is the V2 production writer connection and must resolve to `br-snowy-water-aog0ilqw` with the configured writer identity.
- `V17_PROD_TARGET_READONLY_DATABASE_URL` is the read-only profile-branch connection and must resolve to the approved production branch and read-only role.
- Project ID, branch IDs, database name, URL host, and connected PostgreSQL role/session identity are independent checks. Never replace them with a loose hostname substring test.
- The collector's environment is restored exactly after the shadow hook runs.

## Non-negotiable safety constraints

1. **$0 real capital:** no real orders, order routing, exchange execution, or capital allocation. V2 remains `SHADOW_ONLY`, with `real_capital_usd=0` and `orders_sent=0`.
2. **Supabase 100% untouched:** do not connect to, query, mutate, migrate, configure, or otherwise use Supabase for this project work.
3. **Draft PR #110 remains open and unmerged:** never merge, close, retarget, or otherwise alter its draft status.
4. **No unapproved production/database changes:** schema migrations, SQL writes outside the approved shadow logger, Neon branch changes, Railway environment changes, restarts, and manual deployments require explicit approval.
5. **No weakening of identity boundaries:** do not broaden endpoint allowlists, remove role/database checks, or silently redirect source reads to production or production writes to source.
6. **Research integrity:** align derivatives observations to the relevant AMT candle close; describe OI/options as context, not participant-side proof or causal signals.
7. **Documentation:** architectural changes must update `README.md`, `DATABASE.md`, and `CHANGELOG.md` under the repository documentation contract. This PR adds this agent guide as an additional orientation document.

## Test and deployment expectations

- Run the collector's Dockerfile unittest suite, including the direct/pooler source endpoint allowlist tests.
- Verify the PR's GitHub Actions checks before merging; do not describe pending or absent checks as green.
- After a merge-triggered Railway deployment, verify the `delta-amt-research-collector` deployment status and inspect application logs for `shadow_v20_run_error` and `shadow_v20_run_completed`.
- A Railway deployment marked `SUCCESS` confirms deployment/build status, not by itself a successful live shadow cycle. Report these separately.
