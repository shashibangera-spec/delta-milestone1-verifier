# Neon database layout — Delta BTC research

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

Rows are sampled for the nearest two upcoming expiries and ATM +/- six listed
strikes per expiry and option type (up to 52 rows). `expiry_ts` is 12:00 UTC on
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
The 24/7 Railway collector schedules the weekday NSE collection slots at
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

The XAUT options collector is separate from the BTC options collector and Options-Gamma path. It samples the two nearest active expiries, ATM ±12 strikes, and uses the 16:00 UTC settlement convention and 0.001 XAUT contract value. The dashboard reads this table through the existing read-only source connection. The XAUT candle path writes paired `XAUTUSD` / `OI:XAUTUSD` rows to the existing `research.delta_candles` table with a seven-day idempotent backfill; it does not participate in BTC historical integrity checks.

Rollback is manual and requires separate approval. Revoke SELECT and drop only `options_oi.xaut_chain_snapshots`; do not drop the shared `options_oi` schema or any BTC/NIFTY objects.
