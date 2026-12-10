# System Architecture — BTC, XAUT and NIFTY Observation Platform

Last reviewed: 2026-12-10

## 1. Operating principles

- This repository is an observation and research system, not a trading cockpit.
- Playbook V2.1 asset-calibrated evaluation remains shadow-paper only: real capital is fixed at $0, and there is no exchange order-routing path. Its persisted strategy identifier remains `SHADOW_V2_0`.
- Strategy decisions are evaluated only after a completed 30-minute candle close.
- Price Action and AMT are the primary context. Futures OI and options measurements are descriptive confirmation/context, not standalone directional signals.
- Source collection, profile calculation, shadow logging, Auction Intelligence evaluation, and dashboard reads have separate responsibilities and explicit Neon branch boundaries.
- Supabase is outside the active platform: no connection, query, migration, backup, or write is authorized or used.
- CI is an offline/test gate. It does not apply production database migrations or perform production collection.

## 2. Current cloud topology and source-of-truth boundaries

### Runtime and orchestration

| Component | Current responsibility | Operating boundary |
|---|---|---|
| GitHub Actions | Externally triggered `workflow_dispatch` for single-cycle source collection; chained Auction Intelligence observer and Phase 1D evaluation; separately scheduled Playbook shadow workflow; offline CI | An external cron/scheduler invokes the collector workflow through `workflow_dispatch`; the bounded collector supports `--once` / `RUN_ONCE=true`. Workflow runs use the approved Neon credentials and branch guards. CI does not run production collection or apply migrations. |
| Neon | Authoritative market/research data, profiles, shadow ledgers, and AIE report/outcome ledger | Three existing branches have distinct ownership, described below. |
| Render | Hosts the read-only FastAPI browser dashboard | `market-amt-dashboard` is the dashboard service, auto-deployed from `main`; Render is not the collector or database. |
| GitHub Actions artifacts | Daily Neon branch dump artifacts | The artifact backup is retained for 30 days. It is a bounded artifact-retention mechanism, not permanent archival. |
| Supabase | Not part of the active platform | 100% untouched: no connection, query, migration, backup, or write. |

The dashboard is hosted at https://market-amt-dashboard.onrender.com. Its Render service uses `browser_dashboard/Dockerfile` and reads Neon through read-only credentials. The dashboard does not collect market data or write strategy/collector records. Collector execution is orchestrated by GitHub Actions; there is no active Render collector service.

### Neon project and branch ownership

Project: `amt_research` (project ID `old-surf-34279165`).

| Branch | Authority | Authoritative contents | Access pattern |
|---|---|---|---|
| `br-lingering-grass-ao07mgrx` | Source / collector branch | Raw paired 30m BTCUSD and XAUTUSD PRICE/OI candles in `research.delta_candles`; research profiles in `research.amt_auction_daily`; BTC/XAUT/NIFTY options snapshots and Gamma Blast shadow objects in `options_oi.*`; NIFTY collection telemetry | Collectors write only their assigned source objects. Raw BTCUSD/XAUTUSD candles and all `options_oi.*` reads must use this branch. |
| `br-snowy-water-aog0ilqw` | Production profile / shadow branch | `amt_engine.daily_profiles` for BTCUSD only (V1.7); Playbook shadow state/trades/events for BTCUSD and XAUTUSD; NIFTY 50 SPOT data | Designated profile/shadow writers write their assigned objects; dashboard reads are read-only. Do not infer an XAUTUSD V1.7 persisted profile exists here. |
| `br-dark-forest-aol90jwa` | Auction Intelligence ledger branch | `auction_intelligence` reports, outcomes, and disagreement/evaluation records | AIE report/outcome ledger only. Although the branch may contain inherited objects from its fork point, it is not a second market-data source. |

The branches are intentionally not interchangeable. The source branch remains authoritative for raw BTCUSD/XAUTUSD candles and `options_oi.*`; the production branch owns the BTC-only V1.7 persisted profiles, shadow ledgers, and NIFTY data; the AIE branch owns AIE ledger records. No fourth branch or separate database is part of this architecture.

The V2 shadow logger reads source candles/options from the source branch and canonical BTC V1.7 profiles from the production branch using transaction-read-only reader connections. Its shadow writes are confined to the designated Playbook shadow objects on the production branch. AIE source-candle reads use the source branch; AIE ledger reads/writes are confined to the dedicated AIE branch and the approved AIE workflow boundary.

## 3. Workflow and deployment boundaries

All times below are UTC unless IST is explicitly stated.

| Process | Current orchestration | Notes |
|---|---|---|
| Single-cycle market collection | External cron/scheduler invokes the existing bounded GitHub Actions workflow using `workflow_dispatch` | BTCUSD/XAUTUSD candle and options collection; NIFTY collection only when a due weekday IST slot is reached. The collector exits after one pass. |
| Auction Intelligence observer | Chained after the source collection workflow | BTCUSD observer; writes its report to the dedicated AIE ledger branch. |
| Auction Intelligence Phase 1D | Chained after observer/evaluation prerequisites | Reads finalized source candles and AIE reports; persists horizon outcomes to the AIE ledger branch. Pending horizons are expected until sufficient future bars exist. |
| Playbook shadow logger | Existing standalone GitHub Actions workflow at :07/:37 UTC | Shadow-only. Do not conflate this with AIE Mentor interpretation or conditional scenarios. |
| Dashboard | Render auto-deploy from GitHub `main` | Read-only dashboard; request/UI refresh is separate from collection cadence. |
| Neon artifact backup | Daily GitHub Actions workflow | Neon-only branch artifacts; GitHub artifact retention is 30 days, not permanent storage. |

The external scheduler triggers the collector workflow using `workflow_dispatch`; GitHub Actions runs the collector's `--once` / `RUN_ONCE=true` mode for one bounded pass. It is not a continuously running Render worker. The AIE observer and Phase 1D jobs are workflow steps in the collection/evaluation chain, not separate always-on services. Offline pull-request CI must not dispatch production database-writing workflows merely to test code.

## 4. Playbook V2.1 — multi-regime asset-calibrated shadow logic

### Safety boundary

- Persisted strategy identifier: `SHADOW_V2_0` (the dashboard presents the current asset-calibrated shadow logic as Playbook V2.1).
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

BTC prior-session profiles come from canonical `amt_engine.daily_profiles` rows on the production branch, for BTCUSD only, with AMT Engine V1.7 and complete/available status.

- 1-DTE (expiry_rank 2) 25Δ RR25 is the continuous skew context. Wall confirmation normally uses expiry rank 1 and hands over to rank 2 during 10:00–12:00 UTC, the final two hours before 0-DTE settlement.
- Regime A — Trap Reclaim: internal slope FLAT; previous close outside prior value and current close reclaims inside; relevant option wall OI is not reducing; 1-DTE RR25 > -10 vol points for LONG and < +10 for SHORT. B+ blocks LONG at RR25 <= -10 and SHORT at RR25 >= +10. Stop is 1 ATR; target is prior POC constrained to 1R–2R; max hold 8 bars.
- Regime B — 24/7 Trend Breakout / Failed Retest: GREEN LONG or RED SHORT; value step must not oppose the trade; Futures OI must expand; 1-DTE RR25 >= +5 vol points for LONG and <= -5 for SHORT. Stop is 1 ATR; hard target is 2.5R; close back across EMA19 trails the position; max hold 12 bars.
- Regime C — Post-Washout Reversion: Futures OI contracts by at least 10% over the prior two bars; 0-DTE ATM IV is above 115% and contracting; take only the first reversal close after the washout. Stop is beyond the washout extreme by 1 ATR. Target is developing dVAL/dVAH when it is on the profitable side, otherwise 2R. Max hold 6 bars. Regime C is evaluated before Regime B and A. The reported 7-day BTC Candidate B+ result (+1.0556R, 100%) came from only two trades and covers the B+ A/B rules; it does not validate the additional Regime C module. Regime C remains a separate shadow-validation hypothesis.

### XAUTUSD — Candidate A

- 0-DTE is the primary expiry; no BTC-style 1-DTE wall handover is applied.
- Prior UTC-day profile is reconstructed only when all 48 completed 30m candles are present, using `build_tpo_profile(rows, row_size=1.0, value_area_pct=0.70)` in `amt_engine/playbook_v20.py` via the shadow logger. It is explicitly Python-reconstructed and non-V1.7.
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

The current dashboard includes an independent Auction Intelligence observer panel alongside existing market-context and shadow-research panels. The planned Phase 1 Mentor-first layout is not implemented by this documentation PR; it requires a separate reviewed UI-only change. Each BTCUSD, XAUTUSD and NIFTY 50 Spot tab currently displays four descriptive live bar-close cards:

1. Auction Location — prior VAH/POC/VAL and inside-day balance/stasis vs above-VAH/below-VAL context.
2. Slope & Sub-Session Flow — 30m EMA19/Wilder ATR20 regime and value step.
3. Futures OI Flow — latest 30m ΔOI and session ΔOI; expanding/contracting is descriptive.
4. Options Regime — top two Call and Put Gamma × OI walls with available ~30m ΔOI HOLDING/REDUCING status, 0-DTE/1-DTE 25Δ RR, and labeled Max Pain.

The Playbook V2.1 panel shows live shadow positions, recent closed ledger and per-asset net R with a permanent $0 REAL CAPITAL · SHADOW ONLY badge; the persisted strategy identifier remains `SHADOW_V2_0`. The v1.4 panel is visibly archived.

Neon dashboard query results are cached in memory for 60 seconds. This reduces duplicate reads from multiple auto-refreshing tabs. The Neon compute auto-suspend setting is not managed by this repository; verify the 60-second setting manually in the Neon Console.

## 7. Backup and archival boundary

The active backup workflow is Neon-only. It creates compressed branch dump artifacts in GitHub Actions and retains those artifacts for 30 days. This is a recoverability aid with finite retention, not a permanent historical archive. No Supabase destination, credential, schema, or workflow is used.

All legacy Neon-to-Supabase backup descriptions and Supabase migration references in the repository are historical context only. They do not describe an active workflow and must not be executed. Supabase remains 100% untouched.

## 8. Storage and cost controls

- The dashboard is hosted on the Render Free service; collection and AIE evaluation are scheduled through GitHub Actions; Neon is the data platform.
- GitHub Actions artifact retention is 30 days; artifacts are not a permanent archive.
- Dashboard Neon query results use an in-memory cache (60-second TTL where configured).
- Keep the current design within the ₹0/month target: no paid LLM API, no additional database, no additional always-on service. Provider free-tier limits and usage policies can change; this is a target, not a guarantee of indefinite free availability.
- Neon compute auto-suspend is a provider-side setting and is not changed by repository documentation or CI.

## 9. Migrations, CI and rollout

Production Neon schema changes are separate, explicitly reviewed/manual operations. Pull-request CI is an offline/test gate and must not apply migrations, write production Neon data, invoke Supabase, or dispatch production collection solely for testing. Normal scheduled workflows may perform their already-approved collection, shadow-ledger, and AIE-ledger writes within their branch ownership boundaries.

The active dashboard deployment target is Render service `market-amt-dashboard`, auto-deployed from `main`. There is no active Railway dashboard/collector deployment in the current architecture. Legacy Railway deployment notes elsewhere in the historical changelog describe past states only.

AIE Phase 1B observer, Phase 1C offline evaluator, and Phase 1D read/persistence adapters have distinct boundaries. The AIE prototype profile method is a research prototype and is not canonical AMT Engine parity. Phase 1D's scheduled persistence is limited to the dedicated AIE ledger branch; it does not change source candles, Playbook ledgers, or Supabase.
