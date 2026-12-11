# AIE Auction State & Market Structure Observer V1.0

## Purpose

Replace the Phase 1B directional mentor behavior with a continuous, descriptive BTCUSD auction observer. It reports where the auction is relative to developing value and separately tracks confirmed intraday market structure. It does not issue LONG/SHORT calls, entries, stops, targets, probabilities, or execution instructions.

## Inputs and boundaries

- BTCUSD finalized 30-minute PRICE candles from `research.delta_candles` on source branch `br-lingering-grass-ao07mgrx`.
- Existing Phase 1B developing TPO profile is retained and explicitly remains provisional pending canonical parity.
- Futures OI and Options OI remain descriptive context only; neither can confirm auction acceptance or market structure.
- Only completed candles advance state. Provisional rows are excluded.
- The production comparison connection remains read-only. The only write is the existing isolated AIE report ledger.
- No schema migration, source/production database write, Supabase operation, trade-manager change, or execution behavior is introduced.

## Independent dimensions

### Auction state

1. `INSIDE_VALUE_BALANCED`
2. `EXPLORING_OUTSIDE_VALUE`
3. `ACCEPTED_OUTSIDE_VALUE`
4. `FAILED_AUCTION_RETURN_TO_VALUE`

Acceptance requires at least two consecutive completed 30-minute closes outside developing value on the same side. A close returning inside value immediately after an outside close is labelled failed auction / return to value. These are location descriptions, not trade triggers.

### Market structure

Bullish structural low:
1. A candidate low forms.
2. A later candle establishes the reaction high.
3. A subsequent pullback holds above the candidate low, establishing a potential higher low.
4. Only a later completed 30-minute close above the reaction high confirms the candidate low.

Bearish structural high is the exact reverse:
1. A candidate high forms.
2. A later candle establishes the reaction low.
3. A subsequent recovery fails below the candidate high, establishing a potential lower high.
4. Only a later completed 30-minute close below the reaction low confirms the candidate high.

The confirmed pivot retains its original extreme timestamp and a separate confirmation candle timestamp. No backdating of confirmation is permitted.

A completed higher high invalidates/replaces an unconfirmed high candidate; a completed lower low invalidates/replaces an unconfirmed low candidate. Confirmed pivots remain as references. Breaking a confirmed lower high or higher low produces a `TRANSITION`, not an automatic opposite trend. Re-establishment requires fresh confirmed pivots on both sides after the transition. Mixed/overlapping sequences remain `OVERLAPPING / UNCLEAR STRUCTURE`.

## Continuity and immutability

- The latest structural snapshot is carried in immutable report JSON evidence and loaded for the next candle.
- On bootstrap, the observer replays its available finalized candle window chronologically.
- Repeated/older candles do not advance the structural state.
- A detected 30-minute sequence gap clears unfinished candidates, retains confirmed references, and records a gap event. No synthetic candle is inserted.
- Report persistence is first-write-per-candle per observer version, serialized with a transaction-scoped advisory lock. A changed input fingerprint on the same candle does not create a second interpretation under that version.
- Historical reports are never updated. A future logic change requires a new observer version and separate review.

## Explicit non-goals

- No fixed five-candle swing rule, ATR or percentage threshold, score, new indicator, or directional scenario generator.
- No coupling of auction state and structure into one state machine.
- No AMT value boundary used as swing confirmation.
- No change to the separate AIE shadow-trade manager lifecycle.
- No merge, deployment, workflow dispatch, database mutation, or real-capital action as part of this PR.

## Offline acceptance tests

The PR adds tests for candidate-high and candidate-low confirmation timing, candidate invalidation/replacement, structural transition behavior, gap handling, idempotent replay, and same-side auction acceptance. CI runs the existing offline AIE suite and dashboard regression suite.
