# BTC AMT & Derivatives Observation Cockpit

Read-only observation and research services for BTC auction structure and the
separately isolated NIFTY 50 SPOT auction/options context.

## NIFTY 50 SPOT options context

The NIFTY suite samples the nearest two NSE expiries and up to 21 ATM-centred
strikes per expiry, storing CE/PE observations in
`options_oi.nifty_chain_snapshots`. Summaries are descriptive only. See
[DATABASE.md](DATABASE.md) for branch identity, migration, permissions,
retention, and data boundaries. The collector requires the
`NIFTY_OPTIONS_DATABASE_URL` secret and does not write BTC, AMT, or Playbook
data. The migration is manual and is never run by CI.

## Playbook Options-Gamma v0.1 shadow research

The isolated BTC 0-DTE Gamma Blast logger is shadow-only: fixed $1.00 premium
debit (1R), $0 real capital, and no order routing. It evaluates inside the
existing BTC options collector :02/:32 UTC cycle and writes only
`options_oi.gamma_blast_shadow_trades`. The BTCUSD dashboard card is read-only.
The ledger migration is manual and is never run by CI. See DATABASE.md for
branch identity, permissions, lifecycle accounting, and fee assumptions.
