# System Architecture — BTC, XAUT and NIFTY Observation Platform

Last reviewed: 2026-12-05

## 1. Operating principles

- This repository is an observation and research system, not a trading cockpit.
- All Playbook v2.0 evaluation is shadow-paper only: real capital is fixed at $0, and there is no exchange order-routing path.
- Strategy decisions are evaluated only after a completed 30-minute candle close.
- Price Action and AMT are the primary context. Futures OI and options measurements are descriptive confirmation/context, not standalone directional signals.
- Source collection, profile calculation, shadow logging, dashboard reads, and Supabase backup have separate database roles and explicit branch boundaries.
- Production migrations are manual. CI compiles and tests code but never applies a Neon or Supabase migration.

## 2. Cloud topology and source-of-truth boundaries

### Neon

Project: old-surf-34279165  
Database: amt_research

| Branch | Role | Main contents | Access pattern |
|---|---|---|---|
| br-lingering-grass-ao07mgrx | Collector/source branch | research.delta_candles, options_oi BTC/XAUT/NIFTY chain snapshots, NIFTY collection telemetry, Gamma Blast shadow ledger | Collectors write; dashboard, Playbook logger and backup use amt_dashboard_ro |
| br-snowy-water-aog0ilqw | Playbook/profile branch | amt_engine_v17.session_profiles, archived V1.4 shadow ledger, new amt_engine_v20 shadow state/trades/events | V1.7 profile writer and V2 shadow writer write only their designated objects; dashboard and backup read through amt_dashboard_ro |

The V2 logger reads source candles/options from br-lingering-grass-ao07mgrx and canonical BTC V1.7 profiles from br-snowy-water-aog0ilqw. Both read connections are transaction read-only. V2 writes only amt_engine_v20 on br-snowy-water-aog0ilqw.

### Supabase legacy archive

Project: btc-live-db  
Project ID: kjbspazuvqrflysgihor

The existing public V1.0 archive remains untouched. Its legacy AMT, Futures OI and Options snapshot/derived tables are not used as a new collector target. The new daily backup writes only to a separate private neon_backup schema. No existing V1.0 table is altered or overwritten.

### Railway services

| Service | Responsibility |
|---|---|
| btc-v17-v13-browser-dashboard | Browser dashboard, read-only Neon access |
| delta-amt-research-collector | Continuous BTC/XAUT candle and options collection plus scheduled NIFTY weekday collection |

The dashboard service reads Neon; it does not write strategy or collector records. The collector service writes only to the source branch objects assigned to its collection paths.

## 3. Schedules

All times below are UTC unless IST is explicitly stated.

| Process | Schedule | Notes |
|---|---|---|
| BTC and XAUT 30m collection | :02 and :32 each hour | Existing continuous collector cadence |
| SHADOW_V2_0 logger | :07 and :37 each hour | Runs after the collection window; completed bars only |
| NIFTY 50 Spot collection | Weekdays: 09:16, 09:46, 10:16, 10:46, 11:16, 11:46, 12:16, 12:46, 13:16, 13:46, 14:16, 14:46, 15:16, 15:31, 15:46 IST | Last two slots are 1 minute after cash close and the settled post-close chain |
| Neon → Supabase rolling backup | 00:15 UTC / 05:45 IST daily | Copies the previous 48 hours |
| Dashboard refresh | 60 seconds | In-memory query cache TTL is 60 seconds |

The NIFTY collector uses the existing continuous Railway worker. The GitHub Actions NIFTY collector workflow is manual-dispatch fallback only; it does not run a competing cron.

## 4. SHADOW_V2_0 — multi-regime asset-calibrated playbook

### Safety boundary

- Strategy version: SHADOW_V2_0.
- Mode: SHADOW_ONLY.
- real_capital_usd: database-constrained to 0.
- One open shadow position per asset, enforced by a partial unique index.
- Every entry, held bar and exit is recorded in shadow_events.
- No live order endpoint, execution key, or order table is used.
- Playbook v1.4 / SHADOW_V1_4 source and historical ledger remain preserved; its scheduled logger is disabled and the workflow is manual-only.

### Shared indicators and accounting

- EMA19 uses alpha 0.10 and is seeded from the first completed close.
- True Range is max(high-low, abs(high-prev_close), abs(low-prev_close)).
- ATR20 is seeded by SMA(20) of TR, then updated with Wilder smoothing: ATR[t] = (ATR[t-1] × 19 + TR[t]) / 20.
- NormSlope = (EMA19[t] - EMA19[t-3]) / (ATR20[t] × 3).
- GREEN: NormSlope > +0.12 and close > EMA19.
- RED: NormSlope < -0.12 and close < EMA19.
- FLAT: otherwise. The dashboard renders internal FLAT as the beginner-friendly YELLOW label.
- Fees are charged on both actual entry and exit notionals: 0.118% round-trip taker fee, split 0.059% per side, plus 18% GST on fees. Fee R = ((entry × 0.00059) + (exit × 0.00059)) × 1.18 / initial risk points.

### BTCUSD — Candidate B+ with Regimes A, B and C

BTC prior-session profiles come from canonical amt_engine_v17.session_profiles rows with method_version AMT_ENGINE_V1.7 and complete/available status.

- 1-DTE (expiry_rank 2) 25Δ RR25 is the continuous skew context. Wall confirmation normally uses expiry rank 1 and hands over to rank 2 during 10:00–12:00 UTC, the final two hours before 0-DTE settlement.
- Regime A — Trap Reclaim: internal slope FLAT; previous close outside prior value and current close reclaims inside; relevant option wall OI is not reducing; 1-DTE RR25 > -10 vol points for LONG and < +10 for SHORT. B+ blocks LONG at RR25 <= -10 and SHORT at RR25 >= +10. Stop is 1 ATR; target is prior POC constrained to 1R–2R; max hold 8 bars.
- Regime B — 24/7 Trend Breakout / Failed Retest: GREEN LONG or RED SHORT; value step must not oppose the trade; Futures OI must expand; 1-DTE RR25 >= +5 vol points for LONG and <= -5 for SHORT. Stop is 1 ATR; hard target is 2.5R; close back across EMA19 trails the position; max hold 12 bars.
- Regime C — Post-Washout Reversion: Futures OI contracts by at least 10% over the prior two bars; 0-DTE ATM IV is above 115% and contracting; take only the first reversal close after the washout. Stop is beyond the washout extreme by 1 ATR. Target is developing dVAL/dVAH when it is on the profitable side, otherwise 2R. Max hold 6 bars. Regime C is evaluated before Regime B and A. The reported 7-day BTC Candidate B+ result (+1.0556R, 100%) came from only two trades and covers the B+ A/B rules; it does not validate the additional Regime C module. Regime C remains a separate shadow-validation hypothesis.

### XAUTUSD — Candidate A

- 0-DTE is the primary expiry; no BTC-style 1-DTE wall handover is applied.
- Prior UTC-day profile is reconstructed only when all 48 completed 30m candles are present, using $1 TPO rows and 70% value area. It is explicitly Python-reconstructed and non-V1.7.
- Candidate A uses the flat-slope prior-value rejection/reclaim and a non-reducing relevant 0-DTE wall.
- The directional Futures OI alignment is an additional shadow gate: contracting OI (<0) for LONG and expanding OI (>0) for SHORT.
- Stop is 1 ATR; target is prior POC constrained to 1R–2R; max hold 8 bars.

The reported 7-day XAUT Candidate A result (+0.2882R, PF 1.10) came from four trades and did not include this added Futures OI filter. The XAUT Futures OI side filter is a conservative interpretation of the asset-calibrated OI requirement and is subject to shadow validation; it is not a claim of proven causality.

## 5. NSE NIFTY 50 Spot collector and synthetic Greeks

The NIFTY collector is isolated to options_oi.nifty_chain_snapshots and options_oi.nifty_collection_runs.

- HTTP uses curl_cffi with impersonate=chrome, an NSE homepage cookie warm-up, option-chain-v3 primary endpoint and option-chain-indices fallback.
- HTTP 401/403 receives bounded retry/backoff with jitter; no rapid retry loop. A failed scheduled slot is consumed so the worker waits for the next slot.
- Telemetry records scheduled timestamp, snapshot timestamp, final HTTP status, the complete per-request HTTP status history, rows captured, attempt count, success, spot price and error message.
- Capture window: ATM ±10 listed strikes for each of the two nearest active expiries.
- Synthetic forward is an indicative zero-carry put-call-parity estimate: F = K + CE_LTP - PE_LTP. At least three matched CE/PE strikes are required; candidate forwards more than 5% away from spot are rejected; the median is used.
- Black-76 uses discount factor 1.0 and NSE IV converted from percent to decimal. Signed forward delta and positive gamma are stored with synthetic forward, MAD, matched-pair count, time to expiry and method label.
- This is a synthetic forward estimate, not an observed NSE futures quote. If parity pairs or valid IV are insufficient, Greeks remain unavailable.
- 25Δ RR is interpolated only if both call and put absolute-delta observations bracket 0.25. There is no extrapolation, including during high-IV spikes.
- GEX walls are Gamma × OI estimates. Max Pain is labeled “Expiry Reference / OI-Derived Estimate”.

NIFTY is spot-only in the current feed. Its Futures OI confluence card therefore reports unavailable rather than substituting options OI.

## 6. Dashboard synthesis

Each BTCUSD, XAUTUSD and NIFTY 50 Spot tab displays four live bar-close cards:

1. Auction Location — prior VAH/POC/VAL and inside-day balance/stasis vs above-VAH/below-VAL context.
2. Slope & Sub-Session Flow — 30m EMA19/Wilder ATR20 regime and value step.
3. Futures OI Flow — latest 30m ΔOI and session ΔOI; expanding/contracting is descriptive.
4. Options Regime — top two Call and Put Gamma × OI walls with available ~30m ΔOI HOLDING/REDUCING status, 0-DTE/1-DTE 25Δ RR, and labeled Max Pain.

The global SHADOW_V2_0 panel shows live shadow positions, recent closed ledger and per-asset net R with a permanent $0 REAL CAPITAL · SHADOW ONLY badge. The v1.4 panel is visibly archived.

Neon dashboard query results are cached in memory for 60 seconds. This reduces duplicate reads from multiple auto-refreshing tabs. The Neon compute auto-suspend setting is not managed by this repository; verify the 60-second setting manually in the Neon Console.

## 7. Daily Neon → Supabase rolling backup

The daily 00:15 UTC workflow reads the last 48 hours from the collector branch and Playbook branch using branch-pinned amt_dashboard_ro connections. It stores each complete source row as JSONB in the private Supabase neon_backup.records table with source branch, source schema/table and primary-key identity. UPSERT is idempotent. After a successful copy, rows older than 48 hours are removed from the mirror. Run metadata is written to neon_backup.backup_runs.

The backup is a bounded rolling mirror, not a permanent historical archive. It writes only to the private neon_backup schema; public Supabase V1.0 tables remain untouched. The GitHub repository requires a SUPABASE_DB_URL secret pointing to the postgres database of btc-live-db.

## 8. Storage and cost controls

- Dashboard read cache: 60 seconds.
- Neon branch reads use amt_dashboard_ro; the shadow logger writes only three new Playbook objects and the NIFTY collector writes only NIFTY telemetry/chain objects on the source branch.
- Supabase mirror retention: 48 hours.
- A read-only estimate of the current 48-hour Neon source payload was approximately 7 MB before JSONB/index overhead. Supabase database size was approximately 325 MB at review time; continue monitoring the Free-tier 500 MB storage ceiling.
- Verify Neon auto-suspend manually in the Neon Console; no compute setting is changed by this PR.

## 9. Migrations, CI and rollout

Neon migrations included in this PR and applied manually before enabling the relevant services:

- migrations/20261205_playbook_v20_shadow.sql → amt_research on br-snowy-water-aog0ilqw.
- migrations/20261205_nifty_collection_telemetry.sql → amt_research on br-lingering-grass-ao07mgrx.

The Supabase migration migrations/20261205_supabase_neon_backup.sql is applied idempotently by the daily backup workflow before each copy. CI must pass before merge. After Neon migrations and merge, verify the SHADOW_V2_0 logger workflow, the dashboard Railway service and the continuous collector Railway service. The NIFTY HTTP 200 + persisted-row smoke test should be performed during the next NSE weekday session; do not create a false “live” snapshot during a weekend/off-session period.
