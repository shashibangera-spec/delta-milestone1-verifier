"""Post-ingestion AIE observer + Phase 1D outcome cycle.

Runs only after the source collector has completed successfully. Source candles
and AIE report candidates are read with read-only roles; outcome rows are written
only to the dedicated AIE ledger branch with its writer role.
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timezone
from urllib.parse import urlparse

import psycopg

from aie_phase1d import (
    SOURCE_ALLOWED_HOSTS,
    SOURCE_READONLY_ROLE,
    build_outcome_record,
    persist_outcomes,
    read_report_horizon_candidates,
    read_source_window,
)

AIE_LEDGER_READONLY_ROLE = "aie_dashboard_reader"
AIE_LEDGER_WRITER_ROLE = "aie_report_writer"
AIE_LEDGER_ALLOWED_HOSTS = frozenset({
    "ep-quiet-fire-aonmrr31-pooler.c-2.ap-southeast-1.aws.neon.tech",
    "ep-quiet-fire-aonmrr31.c-2.ap-southeast-1.aws.neon.tech",
})


def _required_dsn(name: str, expected_role: str, allowed_hosts=None) -> str:
    dsn = os.environ[name]
    parsed = urlparse(dsn)
    if not parsed.hostname or parsed.path.lstrip("/") != "amt_research":
        raise RuntimeError(f"{name}_DATABASE_IDENTITY_INVALID")
    if parsed.username != expected_role:
        raise RuntimeError(f"{name}_ROLE_MISMATCH")
    if allowed_hosts is not None and parsed.hostname not in allowed_hosts:
        raise RuntimeError(f"{name}_HOST_NOT_ALLOWLISTED")
    return dsn


def evaluate_pending_outcomes(now_utc=None) -> dict:
    """Evaluate every due BTCUSD 2/8/24-bar candidate and persist outcomes."""
    now = now_utc or datetime.now(timezone.utc)
    source_dsn = _required_dsn(
        "V17_SOURCE_READONLY_DATABASE_URL",
        SOURCE_READONLY_ROLE,
        SOURCE_ALLOWED_HOSTS,
    )
    ledger_read_dsn = _required_dsn(
        "AIE_LEDGER_READONLY_DATABASE_URL", AIE_LEDGER_READONLY_ROLE,
        AIE_LEDGER_ALLOWED_HOSTS,
    )
    ledger_write_dsn = _required_dsn(
        "AIE_LEDGER_DATABASE_URL", AIE_LEDGER_WRITER_ROLE,
        AIE_LEDGER_ALLOWED_HOSTS,
    )

    read_host = urlparse(ledger_read_dsn).hostname
    write_host = urlparse(ledger_write_dsn).hostname
    if read_host.replace("-pooler.", ".") != write_host.replace("-pooler.", "."):
        raise RuntimeError("AIE_LEDGER_READ_WRITE_ENDPOINT_MISMATCH")

    with psycopg.connect(ledger_read_dsn, sslmode="require", connect_timeout=20) as ledger_reader:
            candidates = read_report_horizon_candidates(
                ledger_reader, expected_host=read_host,
                expected_role=AIE_LEDGER_READONLY_ROLE,
            )
            grouped = {}
            for candidate in candidates:
                grouped.setdefault(candidate["report_id"], candidate)

            records = []
            for report_id, seed in grouped.items():
                report = {
                    "report_id": report_id,
                    "symbol": seed["symbol"],
                    "candle_close": seed["candle_close"],
                    "observer_version": seed["observer_version"],
                    "input_fingerprint": seed["input_fingerprint"],
                    "evidence": seed["evidence"],
                }
                # Each call starts its own READ ONLY transaction.
                with psycopg.connect(source_dsn, sslmode="require", connect_timeout=20) as report_source:
                    future = read_source_window(
                        report_source, seed["candle_close"], now
                    )
                for candidate in (row for row in candidates if row["report_id"] == report_id):
                    record = build_outcome_record(
                        report, future,
                        horizon_bars=candidate["horizon_bars"],
                        as_of=now,
                    )
                    records.append(record)

    if not records:
        return {"candidate_reports": 0, "evaluated_horizons": 0, "persisted": 0}

    with psycopg.connect(ledger_write_dsn, sslmode="require", connect_timeout=20) as writer:
        info = writer.info
        if info.dbname != "amt_research" or info.user != AIE_LEDGER_WRITER_ROLE:
            raise RuntimeError("AIE_LEDGER_WRITER_CONNECTION_IDENTITY_MISMATCH")
        if info.host.replace("-pooler.", ".") != read_host.replace("-pooler.", "."):
            raise RuntimeError("AIE_LEDGER_WRITER_CONNECTION_HOST_MISMATCH")
        persisted = persist_outcomes(writer, records)

    return {
        "candidate_reports": len(grouped),
        "evaluated_horizons": len(records),
        "persisted": len(persisted),
        "statuses": {
            status: sum(1 for record in records if record["status"] == status)
            for status in ("RESOLVED", "PENDING", "INSUFFICIENT_DATA")
        },
    }


def run_cycle(observer_runner=None, outcome_runner=None) -> dict:
    """Run observer first; fail closed and never evaluate if observer fails."""
    observer = observer_runner or (
        lambda: subprocess.run(
            [sys.executable, "auction_observer_phase1b.py"],
            check=True,
        )
    )
    outcomes = outcome_runner or evaluate_pending_outcomes
    observer_result = observer()
    outcome_result = outcomes()
    return {"observer": observer_result, "outcomes": outcome_result}


def main() -> None:
    result = run_cycle()
    print(result)


if __name__ == "__main__":
    main()
