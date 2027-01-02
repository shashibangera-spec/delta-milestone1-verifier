"""Orchestrate isolated raw-only collection into Aiven PostgreSQL.

The only accepted connection input is AIVEN_RAW_DATABASE_URL. This module
never reads DATABASE_URL, Neon variables, branch identifiers, or Supabase URLs.
"""
from __future__ import annotations

import argparse
import os
import time as sleep_time
import urllib.error

import psycopg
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
        from options_oi_tracker import connect_with_retry
        connector = connect_with_retry
    with connector(database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            row = cur.fetchone()
            actual = row[0] if not isinstance(row, dict) else row["current_database"]
    if actual != "defaultdb":
        raise RuntimeError(f"Refusing writes: connected database is {actual!r}, not defaultdb")
    return True


RETRYABLE_HTTP_STATUS = {403, 429, 502, 503, 504}
RETRY_DELAYS_SECONDS = (2, 5)


def _run_with_retry(label, collector, *args, **kwargs):
    """Retry one complete collector step for transient network/API/DB errors."""
    for attempt in range(3):
        try:
            return collector(*args, **kwargs)
        except (psycopg.OperationalError, urllib.error.URLError) as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code not in RETRYABLE_HTTP_STATUS:
                raise
            if attempt == 2:
                raise
            delay = RETRY_DELAYS_SECONDS[attempt]
            print(
                f"WARNING: {label} transient failure "
                f"({type(exc).__name__}: {exc}); attempt {attempt + 2}/3 "
                f"in {delay}s.",
                flush=True,
            )
            sleep_time.sleep(delay)


NIFTY_OPTION_SLOT_TOLERANCE_MINUTES = 12


def nifty_option_slot_at(now, tolerance_minutes=NIFTY_OPTION_SLOT_TOLERANCE_MINUTES):
    """Return the canonical :02/:32 slot or the final 15:45 IST close slot.

    Regular slots begin at 09:32 IST and repeat every 30 minutes through
    15:32 IST. The final derivatives close is captured under a dedicated
    15:45 IST slot, accepting external runner starts from 15:35 through
    15:55 IST (including a 15:47 trigger with 12-minute tolerance).
    Returning the canonical slot timestamp keeps retries idempotent.
    """
    ist = now.astimezone(ZoneInfo("Asia/Kolkata"))
    if ist.weekday() >= 5:
        return None
    final_close_slot = datetime.combine(ist.date(), time(15, 45), tzinfo=ist.tzinfo)
    current_time = ist.timetz().replace(tzinfo=None)
    if time(15, 35) <= current_time <= time(15, 55):
        # Give the dedicated final-close window precedence over the nearby
        # 15:32 regular slot so every accepted trigger maps to 15:45.
        if abs(final_close_slot - ist) <= timedelta(minutes=tolerance_minutes):
            return final_close_slot.astimezone(timezone.utc)
        return None

    first = datetime.combine(ist.date(), time(9, 32), tzinfo=ist.tzinfo)
    last_regular = datetime.combine(ist.date(), time(15, 32), tzinfo=ist.tzinfo)
    slots = []
    slot = first
    while slot <= last_regular:
        slots.append(slot)
        slot += timedelta(minutes=30)

    nearest = min(slots, key=lambda candidate: abs(candidate - ist))
    if abs(nearest - ist) > timedelta(minutes=tolerance_minutes):
        return None
    return nearest.astimezone(timezone.utc)


def nifty_option_slot_due(now):
    """Whether an ordinary or final-close NIFTY options collection slot is due."""
    return nifty_option_slot_at(now) is not None


def nifty_snapshot_exists(database_url, snapshot_ts, connector=None):
    """Prevent a second NSE request for a canonical slot already in Aiven."""
    if connector is None:
        from options_oi_tracker import connect_with_retry
        connector = connect_with_retry
    with connector(database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT EXISTS (SELECT 1 FROM options_oi.nifty_chain_snapshots WHERE snapshot_ts = %s)",
                (snapshot_ts,),
            )
            row = cur.fetchone()
    return bool(row[0] if not isinstance(row, dict) else row["exists"])



def _fetch_nse_nifty_index_quote():
    """Best-effort current NIFTY 50 quote when Yahoo Finance is rate-limited."""
    from curl_cffi import requests as curl_requests

    base = "https://www.nseindia.com"
    session = curl_requests.Session(impersonate="chrome")
    session.headers.update({
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": base + "/",
        "Origin": base,
    })
    try:
        session.get(base + "/", timeout=12)
        response = session.get(base + "/api/allIndices", timeout=12)
        response.raise_for_status()
        payload = response.json()
        for item in payload.get("data", []):
            if item.get("index") == "NIFTY 50":
                return {
                    "source": "nse_all_indices",
                    "index": item.get("index"),
                    "last": item.get("last"),
                    "open": item.get("open"),
                    "high": item.get("high"),
                    "low": item.get("low"),
                    "change": item.get("change"),
                    "percent_change": item.get("percentChange"),
                    "timestamp": item.get("timestamp"),
                }
        raise RuntimeError("NSE allIndices response did not contain NIFTY 50")
    finally:
        session.close()


def _collect_nifty_spot_safely(database_url, now):
    """Retry Yahoo once; never let a spot-feed outage block NIFTY options."""
    from scripts.collect_nifty_spot_raw import collect as collect_nifty_spot

    last_error = None
    for attempt in range(2):
        try:
            return collect_nifty_spot(database_url, now=now)
        except Exception as exc:
            last_error = exc
            if attempt == 0:
                print(
                    f"WARNING: NIFTY spot Yahoo collection failed "
                    f"({type(exc).__name__}: {exc}); retrying once.",
                    flush=True,
                )
                sleep_time.sleep(2)
    print(
        f"WARNING: NIFTY spot Yahoo collection failed after retry "
        f"({type(last_error).__name__}: {last_error}); trying NSE index quote fallback.",
        flush=True,
    )
    try:
        quote = _fetch_nse_nifty_index_quote()
        print(f"WARNING: Using NSE quote fallback; no Yahoo OHLC candles saved: {quote}", flush=True)
        return {"warning": "Yahoo Finance unavailable after retry", "nse_quote_fallback": quote}
    except Exception as fallback_error:
        print(
            f"WARNING: NSE index quote fallback also failed "
            f"({type(fallback_error).__name__}: {fallback_error}); continuing to NIFTY options.",
            flush=True,
        )
        return {
            "warning": "NIFTY spot collection unavailable; NIFTY options will still run",
            "yahoo_error": f"{type(last_error).__name__}: {last_error}",
            "nse_fallback_error": f"{type(fallback_error).__name__}: {fallback_error}",
        }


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
        from options_oi_tracker import collect_options_snapshot, connect_with_retry
        from scripts.collect_xaut_options import collect as collect_xaut_options
        step_statuses = {}
        step_errors = {}

        # Each collector is an independent unit: an exhausted retry sequence
        # is recorded, but must not prevent the remaining feeds from running.
        try:
            results["btc_candles"] = _run_with_retry(
                "btc_candles", collect_btc_candles, database_url
            )
            step_statuses["btc_candles"] = "success"
        except Exception as exc:
            step_statuses["btc_candles"] = "failed"
            step_errors["btc_candles"] = f"{type(exc).__name__}: {exc}"
            print(f"ERROR: btc_candles failed after retries ({step_errors['btc_candles']}).", flush=True)

        try:
            results["btc_options"] = _run_with_retry(
                "btc_options", collect_options_snapshot,
                database_url, raw_only=True, connector=connector or connect_with_retry
            )
            step_statuses["btc_options"] = "success"
        except Exception as exc:
            step_statuses["btc_options"] = "failed"
            step_errors["btc_options"] = f"{type(exc).__name__}: {exc}"
            print(f"ERROR: btc_options failed after retries ({step_errors['btc_options']}).", flush=True)

        try:
            results["xaut_candles"] = _run_with_retry(
                "xaut_candles", collect_xaut_candles, database_url=database_url
            )
            step_statuses["xaut_candles"] = "success"
        except Exception as exc:
            step_statuses["xaut_candles"] = "failed"
            step_errors["xaut_candles"] = f"{type(exc).__name__}: {exc}"
            print(f"ERROR: xaut_candles failed after retries ({step_errors['xaut_candles']}).", flush=True)

        # Run retention only in the daily 00:32 UTC slot, after both
        # snapshots persist, using XAUT's existing short-lived connection.
        retention_cleanup_due = (
            os.environ.get("GITHUB_EVENT_NAME") == "schedule"
            and now.hour == 0 and 32 <= now.minute <= 44
        )
        try:
            results["xaut_options"] = _run_with_retry(
                "xaut_options", collect_xaut_options,
                database_url=database_url, raw_only=True,
                retention_cleanup=retention_cleanup_due,
            )
            step_statuses["xaut_options"] = "success"
        except Exception as exc:
            step_statuses["xaut_options"] = "failed"
            step_errors["xaut_options"] = f"{type(exc).__name__}: {exc}"
            print(f"ERROR: xaut_options failed after retries ({step_errors['xaut_options']}).", flush=True)

        results["step_statuses"] = step_statuses
        results["step_errors"] = step_errors
    elif feed == "nifty":
        from scripts.collect_nifty_spot_raw import collect as collect_nifty_spot
        from scripts.collect_nifty_options import collect as collect_nifty_options
        results["nifty_spot"] = _collect_nifty_spot_safely(database_url, now)
        option_slot = nifty_option_slot_at(now)
        if option_slot is None:
            results["nifty_options"] = {
                "skipped": "outside :02/:32 IST NIFTY options slot tolerance",
                "slot_tolerance_minutes": NIFTY_OPTION_SLOT_TOLERANCE_MINUTES,
            }
        elif nifty_snapshot_exists(database_url, option_slot, connector=connector):
            results["nifty_options"] = {
                "skipped": "duplicate snapshot already exists for canonical slot",
                "snapshot_ts": option_slot.isoformat(),
            }
        else:
            results["nifty_options"] = collect_nifty_options(
                database_url=database_url, snapshot_at=option_slot, raw_only=True
            )
    else:
        raise ValueError("feed must be 'delta' or 'nifty'")
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description="Aiven raw-only market data collector")
    parser.add_argument("--feed", choices=("delta", "nifty"), required=True)
    args = parser.parse_args(argv)
    result = run(args.feed)
    print(result)
    if args.feed == "delta" and any(
        status != "success"
        for status in result.get("step_statuses", {}).values()
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
