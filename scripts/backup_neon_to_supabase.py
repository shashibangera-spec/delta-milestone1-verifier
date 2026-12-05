#!/usr/bin/env python3
"""Idempotent rolling 48-hour Neon -> Supabase backup into neon_backup.records.

Neon connections are branch-pinned, role-verified and transaction read-only.
Only the isolated Supabase neon_backup schema is written.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlparse
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

PROJECT_ID = "old-surf-34279165"
DATABASE = "amt_research"
SOURCE_BRANCH = "br-lingering-grass-ao07mgrx"
PLAYBOOK_BRANCH = "br-snowy-water-aog0ilqw"
SOURCE_HOST = "ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech"
PLAYBOOK_HOST = "ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech"
SUPABASE_HOST = "db.kjbspazuvqrflysgihor.supabase.co"
WINDOW = timedelta(hours=48)
BATCH_SIZE = 500

# (schema, table, primary-key columns, timestamp column)
SOURCE_TABLES = (
    ("research", "delta_candles", ("id",), "candle_time"),
    ("options_oi", "btc_chain_snapshots", ("snapshot_ts", "product_id"), "snapshot_ts"),
    ("options_oi", "xaut_chain_snapshots", ("snapshot_ts", "product_id"), "snapshot_ts"),
    ("options_oi", "nifty_chain_snapshots",
     ("snapshot_ts", "expiry_date", "strike_price", "option_type"), "snapshot_ts"),
    ("options_oi", "nifty_collection_runs", ("collection_run_id",), "recorded_at"),
    ("options_oi", "gamma_blast_shadow_trades", ("id",), "updated_at"),
)
PLAYBOOK_TABLES = (
    ("amt_engine_v17", "session_profiles", ("profile_id",), "calculated_at"),
    ("amt_engine_v17", "playbook_v13_shadow_state", ("singleton",), "updated_at"),
    ("amt_engine_v17", "playbook_v13_shadow_trades", ("trade_key",), "updated_at"),
    ("amt_engine_v17", "playbook_v13_shadow_events", ("event_id",), "event_at"),
    ("amt_engine_v17", "playbook_v14_shadow_events", ("event_id",), "event_at"),
    ("amt_engine_v17", "playbook_v14_shadow_trades", ("trade_key",), "updated_at"),
    ("amt_engine_v17", "playbook_v14_shadow_state", ("singleton",), "updated_at"),
    ("amt_engine_v20", "shadow_events", ("event_id",), "event_at"),
    ("amt_engine_v20", "shadow_trades", ("trade_key",), "updated_at"),
    ("amt_engine_v20", "shadow_state", ("symbol",), "updated_at"),
)


class BackupError(RuntimeError):
    pass


def _validate_neon_url(url: str, expected_host: str, label: str) -> None:
    parsed = urlparse(url or "")
    if parsed.scheme not in ("postgres", "postgresql"):
        raise BackupError(f"{label} must be a PostgreSQL URL")
    if parsed.hostname != expected_host or parsed.path.lstrip("/") != DATABASE:
        raise BackupError(f"{label} is not pinned to its approved Neon branch/database")


def _connect_neon(url: str, expected_host: str, label: str):
    _validate_neon_url(url, expected_host, label)
    conn = psycopg.connect(url, sslmode="require", connect_timeout=20, row_factory=dict_row)
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SELECT current_database() AS database_name, current_user AS current_user, session_user AS session_user")
            identity = cur.fetchone()
            database, user, session_user = identity["database_name"], identity["current_user"], identity["session_user"]
        if (database, user, session_user) != (DATABASE, "amt_dashboard_ro", "amt_dashboard_ro"):
            raise BackupError(f"{label} identity mismatch: {database}/{user}/{session_user}")
        return conn
    except Exception:
        conn.close()
        raise


def _json_safe(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (Decimal, UUID)):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def record_key(row: dict, key_columns: tuple[str, ...]) -> str:
    missing = [name for name in key_columns if name not in row or row[name] is None]
    if missing:
        raise BackupError(f"Backup row is missing primary-key values: {missing}")
    return json.dumps([_json_safe(row[name]) for name in key_columns],
                      sort_keys=True, separators=(",", ":"))


def _fetch_records(conn, source_branch: str, spec, cutoff: datetime):
    schema, table, key_columns, timestamp_column = spec
    query = sql.SQL("SELECT t.*,row_to_json(t)::text AS __payload_json FROM {}.{} AS t WHERE t.{} >= %s ORDER BY t.{}").format(
        sql.Identifier(schema), sql.Identifier(table),
        sql.Identifier(timestamp_column), sql.Identifier(timestamp_column),
    )
    with conn.cursor() as cur:
        cur.execute(query, (cutoff,))
        rows = cur.fetchall()
    records = []
    for row in rows:
        payload_json = row.pop("__payload_json")
        timestamp = row[timestamp_column]
        if timestamp is None:
            continue
        records.append((
            source_branch, schema, table, record_key(row, key_columns), timestamp,
            payload_json,
        ))
    return records


UPSERT_SQL = """
INSERT INTO neon_backup.records
    (source_branch,source_schema,source_table,record_key,source_time,payload,synced_at)
VALUES (%s,%s,%s,%s,%s,%s::jsonb,now())
ON CONFLICT (source_branch,source_schema,source_table,record_key)
DO UPDATE SET source_time=EXCLUDED.source_time,
              payload=EXCLUDED.payload,
              synced_at=now()
"""


def run_backup(*, source_url=None, playbook_url=None, supabase_url=None, now=None):
    source_url = source_url or os.environ.get("NEON_SOURCE_DATABASE_URL")
    playbook_url = playbook_url or os.environ.get("NEON_PLAYBOOK_DATABASE_URL")
    supabase_url = supabase_url or os.environ.get("SUPABASE_DB_URL")
    if not all((source_url, playbook_url, supabase_url)):
        raise BackupError("NEON_SOURCE_DATABASE_URL, NEON_PLAYBOOK_DATABASE_URL and SUPABASE_DB_URL are required")
    supabase_host = urlparse(supabase_url).hostname
    if supabase_host != SUPABASE_HOST:
        raise BackupError("SUPABASE_DB_URL is not pinned to the approved btc-live-db project")
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = current - WINDOW

    counts = {}
    total = 0
    with _connect_neon(source_url, SOURCE_HOST, "source branch") as source_conn, \
         _connect_neon(playbook_url, PLAYBOOK_HOST, "playbook branch") as playbook_conn, \
         psycopg.connect(supabase_url, sslmode="require", connect_timeout=20) as target:
        with target.cursor() as cur:
            cur.execute("SELECT current_database()")
            if cur.fetchone()[0] != "postgres":
                raise BackupError("Supabase connection did not select the postgres database")
            cur.execute(
                "INSERT INTO neon_backup.backup_runs(status) VALUES ('RUNNING') RETURNING run_id"
            )
            run_id = cur.fetchone()[0]
        target.commit()

        try:
            with target.cursor() as cur:
                for branch, conn, table_specs in (
                    (SOURCE_BRANCH, source_conn, SOURCE_TABLES),
                    (PLAYBOOK_BRANCH, playbook_conn, PLAYBOOK_TABLES),
                ):
                    for spec in table_specs:
                        schema, table, _, _ = spec
                        rows = _fetch_records(conn, branch, spec, cutoff)
                        counts[f"{branch}:{schema}.{table}"] = len(rows)
                        for offset in range(0, len(rows), BATCH_SIZE):
                            cur.executemany(UPSERT_SQL, rows[offset:offset + BATCH_SIZE])
                        total += len(rows)
                # Keep the Supabase mirror bounded to the requested rolling 48-hour window.
                cur.execute("DELETE FROM neon_backup.records WHERE source_time < %s", (cutoff,))
                cur.execute(
                    """UPDATE neon_backup.backup_runs
                       SET finished_at=now(),status='SUCCEEDED',records_upserted=%s,source_counts=%s
                       WHERE run_id=%s""",
                    (total, Jsonb(counts), run_id),
                )
            target.commit()
        except Exception as exc:
            target.rollback()
            with target.cursor() as cur:
                cur.execute(
                    """UPDATE neon_backup.backup_runs
                       SET finished_at=now(),status='FAILED',error_message=%s
                       WHERE run_id=%s""",
                    (f"{type(exc).__name__}: {exc}"[:2000], run_id),
                )
            target.commit()
            raise
    return {"status": "SUCCEEDED", "run_id": run_id, "records_upserted": total,
            "cutoff_utc": cutoff.isoformat(), "source_counts": counts}


if __name__ == "__main__":
    print(json.dumps(run_backup(), default=str, sort_keys=True))
