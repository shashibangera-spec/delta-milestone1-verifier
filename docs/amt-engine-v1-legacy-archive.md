# AMT Engine V1.0 — legacy archive notice

**Status: LEGACY_ARCHIVED.** The V1.0 daily calculation and writer modules are retained only as historical implementation references. They are not an active daily engine and must not be scheduled, dispatched, or extended.

## Canonical daily profile engine

AMT Engine V1.7 is the sole canonical daily profile engine. It persists BTCUSD daily profiles to `amt_engine_v17.*` on Neon production branch `br-snowy-water-aog0ilqw`.

The primary trigger is the successful 00:02 UTC single-cycle collector run on `main`. The V1.7 post-collector workflow derives the previous UTC session date from the collector run's UTC `created_at` timestamp, requires the exact 48 PRICE/OI slots, and fails closed if any matching provisional rows remain in `research.delta_candles_provisional`. The existing 00:25 UTC V1.7 scheduled workflow remains an idempotent fallback.

## Historical V1.0 preservation

- The former `amt-engine-daily-research.yml` manual-dispatch workflow is retired.
- `amt_engine/daily.py` and `amt_engine/daily_job.py` are marked `LEGACY_ARCHIVED`.
- Existing `amt_engine.*` Neon schemas, tables, rows, fingerprints, and calculation history are preserved without modification.
- No schema drop, data deletion, migration, or database write is part of this archive.
- Do not recreate a second overlapping daily profile schedule for V1.0.

## Boundaries

This archive is repository-operational only. It does not access or modify Supabase, Neon data/schema, Draft PR #110, live capital, or order-routing behavior. The system remains `$0 real capital · SHADOW_ONLY`.
