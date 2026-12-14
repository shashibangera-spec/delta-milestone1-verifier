"""Orchestrate isolated raw-only collection into Aiven PostgreSQL.

The only accepted connection input is AIVEN_RAW_DATABASE_URL. This module
never reads DATABASE_URL, Neon variables, branch identifiers, or Supabase URLs.
"""
from __future__ import annotations

import argparse
import os
from datetime import datetime, time, timedelta, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo


def validate_aiven_url(database_url):
    if not database_url:
        raise RuntimeError("AIVEN_RAW_DATABASE_URL is required")
    parsed = urlparse(database_url)
    if parsed.scheme not in ("postgres", "postgresql"):
        raise RuntimeError("AIVEN_RAW_DATABASE_URL must be a PostgreSQL URL")
    host = (parsed.hostname or "").lower()
    if not host.endswith(".aivencloud.com"):
        raise RuntimeError("Refusing database URL: hostname must end with .aivencloud.com")
    if parsed.path.rstrip("/") != "/defaultdb":
        raise RuntimeError("Refusing database URL: database path must be /defaultdb")
    return database_url


def verify_database_identity(database_url, connector=None):
    validate_aiven_url(database_url)
    if connector is None:
        import psycopg
        connector = psycopg.connect
    with connector(database_url, sslmode="require", connect_timeout=15) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            row = cur.fetchone()
            actual = row[0] if not isinstance(row, dict) else row["current_database"]
    if actual != "defaultdb":
        raise RuntimeError(f"Refusing writes: connected database is {actual!r}, not defaultdb")
    return True


def nifty_option_slot_due(now):
    ist = now.astimezone(ZoneInfo("Asia/Kolkata"))
    if ist.weekday() >= 5:
        return False
    slots = [(9,16),(9,46),(10,16),(10,46),(11,16),(11,46),(12,16),(12,46),
             (13,16),(13,46),(14,16),(14,46),(15,16),(15,31),(15,46)]
    return any(ist.hour == h and ist.minute == m for h, m in slots)


def run(feed, database_url=None, now=None, connector=None):
    database_url = validate_aiven_url(
        database_url if database_url is not None else os.environ.get("AIVEN_RAW_DATABASE_URL")
    )
    verify_database_identity(database_url, connector=connector)
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    results = {}
    if feed == "delta":
        from scripts.collect_btc_candles_raw import collect as collect_btc_candles
        from scripts.collect_xaut_candles import collect as collect_xaut_candles
        from options_oi_tracker import collect_options_snapshot
        from scripts.collect_xaut_options import collect as collect_xaut_options
        results["btc_candles"] = collect_btc_candles(database_url)
        results["btc_options"] = collect_options_snapshot(database_url, raw_only=True)
        results["xaut_candles"] = collect_xaut_candles(database_url=database_url)
        results["xaut_options"] = collect_xaut_options(database_url=database_url, raw_only=True)
    elif feed == "nifty":
        from scripts.collect_nifty_spot_raw import collect as collect_nifty_spot
        from scripts.collect_nifty_options import collect as collect_nifty_options
        results["nifty_spot"] = collect_nifty_spot(database_url)
        if nifty_option_slot_due(now):
            results["nifty_options"] = collect_nifty_options(
                database_url=database_url, snapshot_at=now, raw_only=True
            )
        else:
            results["nifty_options"] = {"skipped": "not an NSE options collection slot"}
    else:
        raise ValueError("feed must be 'delta' or 'nifty'")
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description="Aiven raw-only market data collector")
    parser.add_argument("--feed", choices=("delta", "nifty"), required=True)
    args = parser.parse_args(argv)
    result = run(args.feed)
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
