# AIE Shadow Trade Manager Specification

**Version:** 1.0.0  
**Status:** Approved for Phases A–C implementation; Phase D remains separately gated  
**Scope:** BTCUSD only · SHADOW_ONLY · $0 real capital · no orders

## 1. Purpose and boundaries

The Shadow Trade Manager gives an explicitly human-approved Auction Intelligence (AIE) scenario a durable, auditable shadow-trade lifecycle. It is a research record, not an execution system, portfolio, broker position, or recommendation engine.

It must not submit, route, amend, or cancel orders; connect to an exchange; allocate capital; or represent simulated/human-reported prices as broker-verified fills. No real capital is used.

Price action and AMT remain primary research evidence. Futures OI and options observations are descriptive context only. AIE scenario grading remains separate from shadow-trade lifecycle state.

## 2. Branch and data ownership

- AIE ledger branch: `br-dark-forest-aol90jwa`, database `amt_research`, schema `auction_intelligence`. It owns AIE reports, scenario cards, reviews, trade registry, events, and request idempotency.
- Source branch: `br-lingering-grass-ao07mgrx` remains the only source for raw BTCUSD/XAUTUSD candles and `options_oi.*`; this manager initially reads BTCUSD 30m finalized price candles only.
- Production branch: `br-snowy-water-aog0ilqw` remains read-only context for the manager and is not a trade-ledger target.
- Supabase and its repository are separate and out of scope.

No migration is applied by CI. Phase A–C produce code, SQL, and disposable-database tests only. Phase D separately reviews live AIE catalog types, existing constraints, role memberships, grants, connection identities, migration ordering, and exact target branch before any live change.

## 3. Admission and episode identity

A human review with decision `APPROVE_TRACK_SHADOW` is the sole admission authority in this release. One shadow trade is admitted per review and per deterministic episode.

The observer assigns `episode_key` and `episode_started_at` to newly inserted eligible directional scenario cards. Identity is deterministic over version, symbol, scenario key, direction, and first candle open in the contiguous prefix-location episode. Historical scenario-card rows are not backfilled; their new columns remain NULL. Non-directional `STAND_ASIDE` cards do not receive a tradeable episode identity.

Initial supported symbol is exactly `BTCUSD`. Direction is `LONG` or `SHORT`. A repeated card within the same episode updates research context but must not create another trade.

## 4. Entry modes and plan validation

Two entry modes are supported:

1. `HUMAN_ACTUAL_ENTRY`: the user reports actual entry price and timestamp. The record must be labeled `HUMAN_REPORTED_NOT_BROKER_VERIFIED`. The system must not infer or substitute a candle open.
2. `SYSTEM_SHADOW_ENTRY`: the system simulates entry at the open of the first eligible finalized 30m candle. The entry is never backdated.

A complete plan requires direction, entry mode, invalidation, and target. For a plan with a known entry reference, the risk distance and reward distance must both be positive and risk/reward must be computed. For system entry, risk is finalized against the actual simulated opening price. An invalid or zero-distance plan is rejected and cannot be admitted as pending entry.

The plan is frozen when submitted. Entry, invalidation, target, mode, direction, risk, and reward cannot be silently revised after freezing. A revised idea requires a new review/episode, not mutation of the admitted plan.

The existing review `a9bf482e-d436-47dd-acea-eedf9da13f7d` for scenario card `ca0cfec0-4d78-4c74-be7e-eb3b3c52622b` is approved for tracking but remains `APPROVED_NEEDS_ENTRY_PLAN`. Its recorded SHORT plan has entry reference 47,700, invalidation 47,700, and target 46,815; its risk distance is zero and therefore invalid. Do not infer an alternative entry (including 47,500) without explicit recorded provenance.

## 5. Deterministic entry and expiry

For system entry, `NEXT_ELIGIBLE_30M_BAR_OPEN` is the first UTC 30m candle open at or after the approval timestamp. If approval is exactly on a 30m boundary, that boundary is eligible.

- `PENDING_ENTRY`: expires after four eligible, sequential finalized 30m bars (two hours) if entry has not been established.
- `ACTIVE`: expires at the close of active bar 24. The entry candle is bar 1 for system shadow entry; the following 23 bars complete the 12-hour horizon.
- `APPROVED_NEEDS_ENTRY_PLAN`: has no automatic expiry; it awaits a valid human-submitted plan.
- Pending-entry expiry has NULL `entry_price` and `entry_at`. Active-trade expiry requires both fields and uses a distinct expiry reason.

Missing finalized candles do not increment bar counters. The worker must replay missing bars chronologically before advancing. Data gaps pause active-trade evaluation; pending trades remain pending until the missing eligible sequence is recovered.

For a human entry occurring within a 30m candle, that partial candle is excluded from OHLC stop/target evaluation to avoid lookahead. If the human timestamp is exactly at the candle open, that candle may be processed. All reported timestamps must be timezone-aware; future entry/exit timestamps are rejected.

## 6. Lifecycle states

- `APPROVED_NEEDS_ENTRY_PLAN`
- `PENDING_ENTRY`
- `ACTIVE`
- `PAUSED_DATA_GAP`
- `CLOSED_TARGET`
- `CLOSED_INVALIDATED`
- `CLOSED_HUMAN`
- `EXPIRED`

Terminal states are immutable. A terminal state is written once, and later requests cannot overwrite it. Manual close is allowed only for entered, nonterminal trades. Exit details supplied by a human are labeled human-reported, not broker-verified.

If one finalized candle touches both target and invalidation, resolve conservatively as invalidation and record the ambiguity. Never choose the favorable outcome after the fact.

## 7. Persistence model

### `auction_intelligence.shadow_trades`

One row per admitted trade. Stores source scenario/review identity, episode key, symbol/direction, state, frozen plan, entry/exit provenance, risk measures, expiry counters, source-candle cursor, and timestamps. Unique constraints prevent more than one trade per review or episode.

### `auction_intelligence.shadow_trade_events`

Append-only event ledger. Every admission, plan submission, entry, processed candle, data-gap transition, closure, and expiry is represented by a deterministic event key. Database triggers reject UPDATE and DELETE.

### `auction_intelligence.shadow_trade_requests`

Persistent idempotency storage keyed by endpoint and client idempotency key. It stores SHA-256 `request_hash` and the cached JSON response. Same-key/same-request retries return the stored response after restarts. Same-key/different-request reuse is rejected. The request record and business mutation commit in one transaction.

The database has a BEFORE UPDATE trigger on `shadow_trades` that rejects frozen-plan mutation and every update to terminal rows. Pending-entry expiry is explicitly permitted with NULL entry fields; active expiry requires non-NULL entry fields.

## 8. API contracts

Mutating routes require dashboard authentication, CSRF validation, an `Idempotency-Key` header, and the dedicated AIE shadow-trade writer identity:

- `POST /api/auction-intelligence/shadow-trades/admit` materializes one approved review as a trade (unique review/episode constraints make retries idempotent).\n- `POST /api/auction-intelligence/shadow-trades/{trade_id}/entry-plan`
- `POST /api/auction-intelligence/shadow-trades/{trade_id}/entry`
- `POST /api/auction-intelligence/shadow-trades/{trade_id}/close`

Read-only routes use the AIE dashboard reader:

- `GET /api/auction-intelligence/shadow-trades`
- `GET /api/auction-intelligence/shadow-trades/{trade_id}`
- `GET /api/auction-intelligence/shadow-trades/{trade_id}/events`

Mutations are transactional: lock the trade, validate current state, apply one transition, append its event, and persist the idempotent response. First terminal transition wins.

## 9. Worker contract

The lifecycle evaluator is deterministic and restart-safe. `aie_shadow_trade_worker.py` provides the injected-connection worker adapter and a source query constrained to finalized BTCUSD 30m PRICE candles. It consumes finalized BTCUSD 30m candles in chronological order, processes each trade/candle identity at most once, and persists state plus event atomically. The cursor includes candle open and source fingerprint. It must never consume provisional candles, skip gaps, or advance counters on unavailable data.

The worker is independent of dashboard uptime. The approved operating design is an idempotent step in the existing 30-minute post-collection GitHub Actions pipeline, after collection and Phase 1B/1D evaluators, with optional on-demand sync after a human entry or manual close. No paid Render worker or reliance on Render web-service uptime is introduced. Runtime activation and writer-role provisioning are Phase D, not Phase A–C.

## 10. Security and operational constraints

- No live orders, broker credentials, capital, or execution APIs.
- Dedicated least-privilege AIE shadow-trade writer and existing read-only dashboard identity; exact role catalog and grants are reviewed in Phase D.
- Never write to source or production branches.
- No production secrets are created or changed in Phases A–C.
- SQL migration is a reviewed artifact only; never auto-apply it in CI.
- Dashboard is a view/controller, not the lifecycle authority.
- Event history is append-only; trade plans and terminal states are immutable.

## 11. Acceptance criteria

Phases A–C are complete only when:
1. This approved v1.0.0 document is committed.
2. Observer writes deterministic episode identity for new eligible cards and leaves historical rows NULL.
3. Offline lifecycle engine and validation contracts pass U001–U050.
4. Migration includes the split EXPIRED entry-field check, frozen-plan/terminal-state trigger, append-only event trigger, and durable idempotency table.
5. Disposable PostgreSQL migration and integration suite passes I001–I035, including trigger enforcement and retry-after-restart behavior.
6. Existing AIE observer, Phase 1D, and dashboard regression tests pass in CI.
7. A PR against `main` is opened and reviewed.

## 12. Phase gates

- **Phase A:** Commit this specification and implement the offline engine, deterministic observer episode identity, and validation contracts.
- **Phase B:** Implement the migration SQL and disposable PostgreSQL integration tests.
- **Phase C:** Implement authenticated API handlers, persistent idempotency, run all existing AIE regression tests plus U001–U050 and I001–I035, and open a PR.
- **Phase D:** Separate explicit review of live AIE Neon schema/types, roles, grants, secrets, branch identity, and manual migration. No Phase D action is authorized by this specification approval.

Approval of the specification authorizes Phases A–C only. It does not authorize live migration, role creation, secret provisioning, production deployment, or any live-environment write.
