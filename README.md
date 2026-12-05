# BTC AMT & Derivatives Observation Cockpit

Read-only observation and research services for BTC auction structure and the
separately isolated NIFTY 50 SPOT auction/options context.

## NIFTY 50 SPOT options context

The NIFTY suite samples the nearest two NSE expiries and up to 21 ATM-centred
strikes per expiry, storing CE/PE observations in
`options_oi.nifty_chain_snapshots`. Summaries are descriptive only. See
[DATABASE.md](DATABASE.md) for branch identity, migration, permissions,
retention, and data boundaries. The Railway worker passes its existing `DATABASE_URL`; manual GitHub Actions
dispatch uses the `NIFTY_OPTIONS_DATABASE_URL` secret. The collector does not
write BTC, AMT, or Playbook data. The migration is manual and is never run by CI.

## Playbook Options-Gamma v0.1 shadow research

The isolated BTC 0-DTE Gamma Blast logger is shadow-only: fixed $1.00 premium
debit (1R), $0 real capital, and no order routing. It evaluates inside the
existing BTC options collector :02/:32 UTC cycle and writes only
`options_oi.gamma_blast_shadow_trades`. The BTCUSD dashboard card is read-only.
The ledger migration is manual and is never run by CI. See DATABASE.md for
branch identity, permissions, lifecycle accounting, and fee assumptions.


## NIFTY Railway collection and canonical spot

The 24/7 `continuous_collector.py` worker schedules the existing NSE options
collector at 09:16, 09:46, 10:16, 10:46, 11:16, 11:46, 12:16, 12:46,
13:16, 13:46, 14:16, 14:46, 15:16, and 15:31 IST on weekdays. The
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
