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
