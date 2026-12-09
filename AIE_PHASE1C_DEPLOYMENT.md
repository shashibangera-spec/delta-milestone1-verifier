# Auction Intelligence Engine — Phase 1C

## Worker schedule

The workflow `.github/workflows/auction-intelligence-observer.yml` runs at minute 00 and 30 UTC and supports manual dispatch. GitHub scheduled workflows are best-effort and can be delayed under load.

**Required file placement:** add the supplied `auction_observer_phase1b.py` to the repository root, exactly as named. The workflow invokes that root-level path.

Add these repository secrets under **Settings → Secrets and variables → Actions**:

- `V17_SOURCE_READONLY_DATABASE_URL`: existing read-only Neon source branch connection for `br-lingering-grass-ao07mgrx`, database `amt_research`.
- `V17_PROD_TARGET_READONLY_DATABASE_URL`: optional read-only production connection for `br-snowy-water-aog0ilqw`, database `amt_research`.
- `AIE_LEDGER_DATABASE_URL`: dedicated AIE branch connection using role `aie_report_writer`, branch `br-dark-forest-aol90jwa`, database `amt_research`.

Never use a database owner/admin URL. Keep credentials in GitHub Secrets, not source control, workflow literals, dashboard HTML, or chat. The writer role is restricted to INSERT plus the limited SELECT columns needed for idempotency; it has no UPDATE or DELETE.

Run the workflow manually once after placing the script and adding secrets. Verify `ledger_write_performed: true` and a report ID in the log. Re-running unchanged input should report a duplicate, not create a duplicate report. Confirm rows using a read-only query on the dedicated ledger branch.

## Render alternative

Use a separate Render Cron Job (if enabled for the account) or Background Worker—not the FastAPI web process. Point it to the same repository and command `python auction_observer_phase1b.py`; install `psycopg[binary]==3.2.3`; configure the same three environment variables. Set the schedule to every 30 minutes and verify Render's displayed timezone before saving. Do not run a timer loop inside FastAPI: restarts or multiple web instances can create missed or duplicate runs. Database idempotency remains the duplicate guard.

## FastAPI dashboard

The dashboard change adds `GET /api/auction-intelligence/latest` and a BTCUSD-only independent-observer panel. Configure this additional Render web-service secret:

- `AIE_LEDGER_READONLY_DATABASE_URL`: dedicated AIE branch connection using role `aie_dashboard_reader`, branch `br-dark-forest-aol90jwa`, database `amt_research`.

Do not reuse the writer credential. The endpoint validates the dedicated branch host, database and role, sets its transaction read-only, and returns only the latest BTCUSD report plus comparison rows. The browser never receives database credentials.

The panel displays observer state, last completed candle, report generation time, narrative, data freshness/quality and V1.7/V2.0 reference rows. Comparisons remain `UNAVAILABLE` until shared state semantics are explicitly validated; raw reference states are shown without pretending that they agree or disagree.

## Safety and limitations

- Only finalized BTCUSD 30m price candles are used; OI is matched by exact candle timestamp.
- Provisional rows are excluded.
- Delayed source data is labelled `DATA_DELAYED` / `STALE_SOURCE`.
- Missing credentials or database failures fail the scheduled run; persistence is not silently skipped.
- Source and production branches remain read-only. Only the dedicated ledger branch receives report inserts.
- The developing TPO calculation remains a prototype, not certified AMT parity.
- This is an observation/research service: no entries, stops, targets, orders, or real-capital execution.
