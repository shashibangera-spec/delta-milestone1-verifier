#!/usr/bin/env python3
"""NSE NIFTY option-chain collector with bounded Akamai retries and telemetry."""
from __future__ import annotations

import os
import random
import sys
import time as sleep_time
from pathlib import Path
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from options_oi.nifty_context import enrich_nifty_chain_with_greeks

BASE = "https://www.nseindia.com"
IST = ZoneInfo("Asia/Kolkata")
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": BASE + "/option-chain",
    "Origin": BASE,
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}
MAX_HTTP_ATTEMPTS = 4  # initial request plus three fresh-session retries
RETRY_BACKOFF_SECONDS = (4.0, 8.0, 15.0)
# Small randomized delay between legacy endpoint attempts / externally supplied sessions.
RETRY_JITTER_SECONDS = (0.5, 1.5)
MAX_MARKET_GRACE_MINUTE = 50


class NSEHTTPError(RuntimeError):
    def __init__(self, status_code: int, url: str):
        self.status_code = status_code
        self.url = url
        super().__init__(f"NSE HTTP {status_code} for {url}")


def parse_expiry(value):
    from datetime import datetime as dt
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d"):
        try:
            return dt.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"Unsupported NSE expiry date: {value!r}")


def _within_market_hours(local):
    """NSE weekday collection window, including the 15:46 post-close slot."""
    local_time = local.time().replace(tzinfo=None)
    return local.weekday() < 5 and time(9, 15) <= local_time <= time(15, MAX_MARKET_GRACE_MINUTE)


def active_expiry_dates(values, local):
    """Select active expiries; after 15:30 IST exclude today's expiring index contracts."""
    expiries = sorted({
        parse_expiry(value) for value in values
        if value and parse_expiry(value) >= local.date()
    })
    if local.time().replace(tzinfo=None) >= time(15, 30):
        expiries = [expiry for expiry in expiries if expiry > local.date()]
    return expiries


def _new_nse_session():
    from curl_cffi import requests as curl_requests
    session = curl_requests.Session(impersonate="chrome")
    session.headers.update(HEADERS)
    return session


def _reset_nse_session(session_state):
    # Production collection passes a mutable state dict so retries can replace
    # a blocked session. Tests and integrations may pass a session object
    # directly; that object is caller-owned and must not be subscripted/mutated.
    if not isinstance(session_state, dict):
        return
    old_session = session_state.get("session")
    if old_session is not None:
        try:
            old_session.close()
        except Exception:
            pass
    session_state["session"] = _new_nse_session()


def _warmup_nse_session(session_state, status_sink):
    """Warm Akamai cookies; tolerate a blocked homepage and try NSE page routes."""
    warmup_urls = (
        BASE + "/option-chain",
        BASE + "/market-data/live-equity-market",
    )
    for attempt in range(MAX_HTTP_ATTEMPTS):
        session = session_state["session"]
        try:
            response = session.get(BASE + "/", timeout=20)
            status = int(response.status_code)
            status_sink["http_status"] = status
            status_sink["http_statuses"].append(status)
            status_sink["attempts"] += 1
            if 200 <= status < 300:
                return
            if status == 403:
                print(
                    "[nse-warmup] BASE / returned 403; trying /option-chain fallback...",
                    flush=True,
                )
                for warmup_url in warmup_urls:
                    fallback = session.get(warmup_url, timeout=20)
                    fallback_status = int(fallback.status_code)
                    status_sink["http_status"] = fallback_status
                    status_sink["http_statuses"].append(fallback_status)
                    status_sink["attempts"] += 1
                    if 200 <= fallback_status < 300:
                        return
                    if fallback_status == 429:
                        break
            elif status != 429:
                raise NSEHTTPError(status, BASE + "/")
        except NSEHTTPError:
            raise
        except Exception:
            if attempt >= MAX_HTTP_ATTEMPTS - 1:
                raise
        if attempt < MAX_HTTP_ATTEMPTS - 1:
            sleep_time.sleep(RETRY_BACKOFF_SECONDS[attempt])
            _reset_nse_session(session_state)
    raise NSEHTTPError(status_sink["http_status"] or 403, BASE + "/")


def _request_json(session_state, url, params=None, *, status_sink=None, max_attempts=MAX_HTTP_ATTEMPTS):
    """Retry NSE 403/429 responses; preserve compatibility with direct sessions."""
    managed_state = isinstance(session_state, dict)
    session = session_state["session"] if managed_state else session_state
    if not managed_state:
        # Legacy direct-session callers retain their historical two-attempt cap.
        max_attempts = min(max_attempts, 2)
    if status_sink is not None:
        status_sink["http_status"] = None
    last_error = None
    for attempt in range(max_attempts):
        try:
            response = session.get(url, params=params, timeout=20)
            status = int(response.status_code)
            if status_sink is not None:
                status_sink["http_status"] = status
                status_sink.setdefault("http_statuses", []).append(status)
                status_sink["attempts"] = status_sink.get("attempts", 0) + 1
            if status in (403, 429):
                last_error = NSEHTTPError(status, url)
                if attempt < max_attempts - 1:
                    if managed_state:
                        sleep_time.sleep(RETRY_BACKOFF_SECONDS[attempt])
                        _reset_nse_session(session_state)
                        _warmup_nse_session(session_state, status_sink)
                    else:
                        # A caller-supplied session is not ours to replace or
                        # warm up; retry it in place with bounded jitter.
                        sleep_time.sleep(random.uniform(*RETRY_JITTER_SECONDS))
                    continue
                raise last_error
            if status < 200 or status >= 300:
                raise NSEHTTPError(status, url)
            return response.json()
        except NSEHTTPError as exc:
            last_error = exc
            if exc.status_code in (403, 429) and attempt < max_attempts - 1:
                if managed_state:
                    sleep_time.sleep(RETRY_BACKOFF_SECONDS[attempt])
                    _reset_nse_session(session_state)
                    _warmup_nse_session(session_state, status_sink)
                else:
                    sleep_time.sleep(random.uniform(*RETRY_JITTER_SECONDS))
                continue
            raise
        except Exception as exc:
            last_error = exc
            if attempt >= max_attempts - 1:
                raise
            if managed_state:
                sleep_time.sleep(RETRY_BACKOFF_SECONDS[attempt])
                _reset_nse_session(session_state)
                _warmup_nse_session(session_state, status_sink)
            else:
                sleep_time.sleep(random.uniform(*RETRY_JITTER_SECONDS))
    raise last_error or RuntimeError("NSE request failed")

def _chain_rows(payload):
    records = payload.get("records") or {}
    data = records.get("data") or payload.get("data")
    spot = records.get("underlyingValue", payload.get("underlyingValue"))
    if not isinstance(data, list):
        raise RuntimeError("NSE response missing records.data")
    if spot is None:
        raise RuntimeError("NSE response missing underlyingValue")
    return float(spot), data


def fetch_chain(session, expiry, status_sink=None):
    """Try option-chain-v3 first, then the legacy option-chain-indices endpoint."""
    params = {"type": "Indices", "symbol": "NIFTY", "expiry": expiry}
    errors = []
    for url, query in (
        (BASE + "/api/option-chain-v3", params),
        (BASE + "/api/option-chain-indices", {"symbol": "NIFTY", "expiry": expiry}),
    ):
        try:
            payload = _request_json(
                session, url, query, status_sink=status_sink,
                max_attempts=MAX_HTTP_ATTEMPTS if isinstance(session, dict) else 1,
            )
            return _chain_rows(payload)
        except Exception as exc:
            errors.append(exc)
            if url == BASE + "/api/option-chain-v3":
                sleep_time.sleep(random.uniform(*RETRY_JITTER_SECONDS))
    # Preserve the production collector's explicit WAF-403 handling for
    # managed sessions. Direct caller-owned sessions (including legacy
    # integrations/tests) receive the combined endpoint diagnostic.
    if isinstance(session, dict):
        for error in errors:
            if isinstance(error, NSEHTTPError) and error.status_code == 403:
                raise error
    raise RuntimeError(
        "Both NSE option-chain endpoints failed (two total attempts): "
        + " | ".join(str(x) for x in errors)
    )


def fetch_futures(session, local, status_sink=None):
    """Fetch NIFTY index-futures contracts from NSE's current derivatives quote API.

    Returns one aggregate snapshot: nearest active expiry plus OI totals across
    all active FUTIDX contracts. OI values are in contracts, as reported by NSE.
    """
    url = (BASE + "/api/NextApi/apiClient/GetQuoteApi"
           "?functionName=getSymbolDerivativesData&symbol=NIFTY")
    payload = _request_json(session, url, status_sink=status_sink)
    data = payload.get("data")
    if not isinstance(data, list):
        raise RuntimeError("NSE derivatives response missing data list")

    contracts = []
    for item in data:
        if not isinstance(item, dict):
            continue
        instrument = str(item.get("instrumentType") or "").upper()
        if instrument != "FUTIDX":
            continue
        expiry_value = item.get("expiryDate")
        if not expiry_value:
            continue
        expiry = parse_expiry(expiry_value)
        if expiry < local.date() or (local.time().replace(tzinfo=None) >= time(15, 30) and expiry <= local.date()):
            continue
        metadata = item.get("metadata") or {}
        trade_info = ((item.get("marketDeptOrderBook") or {}).get("tradeInfo") or {})
        price = item.get("lastPrice", metadata.get("lastPrice"))
        oi = item.get("openInterest", trade_info.get("openInterest"))
        oi_change = item.get(
            "changeinOpenInterest",
            item.get("changeInOpenInterest", trade_info.get("changeinOpenInterest")),
        )
        if price is None or oi is None or oi_change is None:
            raise RuntimeError(f"Incomplete NSE NIFTY futures fields for expiry {expiry}")
        contracts.append({
            "expiry": expiry,
            "price": float(price),
            "oi": float(oi),
            "oi_change": float(oi_change),
        })

    if not contracts:
        raise RuntimeError("NSE returned no active NIFTY FUTIDX contracts")
    contracts.sort(key=lambda row: row["expiry"])
    near = contracts[0]
    return (
        near["expiry"], near["price"], near["oi"], near["oi_change"],
        sum(row["oi"] for row in contracts),
        sum(row["oi_change"] for row in contracts),
    )


def _expiry_dates(session, status_sink=None):
    payload = _request_json(
        session, BASE + "/api/option-chain-contract-info",
        {"symbol": "NIFTY"}, status_sink=status_sink,
    )
    values = payload.get("expiryDates") or (payload.get("records") or {}).get("expiryDates") or []
    return values


def _record_telemetry(database_url, *, scheduled_at, http_status, http_status_history,
                      rows_captured, attempt_count, success, error_message,
                      snapshot_ts=None, spot_price=None):
    """Persist success and failure evidence; telemetry errors never mask collector errors."""
    try:
        with psycopg.connect(database_url, sslmode="require", connect_timeout=15) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO options_oi.nifty_collection_runs
                       (scheduled_at, snapshot_ts, http_status, http_status_history,
                        rows_captured, attempt_count, success, spot_price, error_message)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (scheduled_at, snapshot_ts, http_status, Jsonb(http_status_history or []),
                     rows_captured, attempt_count, success, spot_price,
                     (error_message or "")[:2000] or None),
                )
    except Exception as telemetry_error:
        print(f"NIFTY_TELEMETRY_WRITE_FAILED: {type(telemetry_error).__name__}: {telemetry_error}", flush=True)


def collect(database_url=None, snapshot_at=None, raw_only=False):
    url = database_url if database_url is not None else (None if raw_only else os.environ.get("NIFTY_OPTIONS_DATABASE_URL"))
    if not url:
        raise RuntimeError("Explicit database_url is required" if raw_only else "NIFTY_OPTIONS_DATABASE_URL is required; generic DATABASE_URL is intentionally ignored")
    from urllib.parse import urlparse
    db_host = (urlparse(url).hostname or "").lower()
    if not db_host.endswith(".aivencloud.com"):
        raise RuntimeError("NIFTY collector database destination must be an Aiven *.aivencloud.com endpoint")
    now = datetime.now(timezone.utc)
    local = now.astimezone(IST)
    snapshot_ts = snapshot_at or now
    if snapshot_ts.tzinfo is None:
        raise ValueError("snapshot_at must be timezone-aware")
    snapshot_ts = snapshot_ts.astimezone(timezone.utc)
    if not _within_market_hours(local):
        raise RuntimeError("Only NSE weekdays 09:15–15:50 IST are permitted")

    status_sink = {"http_status": None, "http_statuses": [], "attempts": 0}
    rows = []
    spot = None
    inserted_rows = 0
    try:
        session_state = {"session": _new_nse_session()}
        try:
            _warmup_nse_session(session_state, status_sink)

            values = _expiry_dates(session_state, status_sink)
            expiries = active_expiry_dates(values, local)
            if len(expiries) < 2:
                raise RuntimeError("Fewer than two active expiries returned")
            for expiry in expiries[:2]:
                expiry_text = expiry.strftime("%d-%b-%Y")
                expiry_spot, data = fetch_chain(session_state, expiry_text, status_sink)
                spot = expiry_spot if spot is None else spot
                indexed = {
                    int(item["strikePrice"]): item for item in data
                    if isinstance(item, dict) and item.get("strikePrice") is not None
                }
                strikes = sorted(indexed)
                if not strikes:
                    continue
                atm = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot))
                selected = strikes[max(0, atm - 10):atm + 11]
                settlement = datetime.combine(expiry, time(10, 0), tzinfo=timezone.utc)
                expiry_rows = []
                for strike in selected:
                    item = indexed[strike]
                    for side in ("CE", "PE"):
                        quote = item.get(side)
                        if not isinstance(quote, dict):
                            continue
                        expiry_rows.append({
                            "snapshot_ts": snapshot_ts, "expiry_date": expiry,
                            "strike_price": strike, "option_type": side,
                            "open_interest": int(quote.get("openInterest") or 0),
                            "change_in_oi": int(quote.get("changeinOpenInterest") or 0),
                            "implied_volatility": float(quote["impliedVolatility"]) if quote.get("impliedVolatility") is not None else None,
                            "last_price": float(quote["lastPrice"]) if quote.get("lastPrice") is not None else None,
                            "total_traded_volume": int(quote.get("totalTradedVolume") or 0),
                            "spot_price": spot, "expiry_ts": settlement,
                        })
                if raw_only:
                    rows.extend((
                        row["snapshot_ts"], row["expiry_date"], row["strike_price"],
                        row["option_type"], row["open_interest"], row["change_in_oi"],
                        row["implied_volatility"], row["last_price"],
                        row["total_traded_volume"], row["spot_price"], row["expiry_ts"],
                    ) for row in expiry_rows)
                else:
                    enriched_rows = enrich_nifty_chain_with_greeks(expiry_rows, spot, settlement, snapshot_ts)
                    for row in enriched_rows:
                        rows.append((
                            row["snapshot_ts"], row["expiry_date"], row["strike_price"],
                            row["option_type"], row["open_interest"], row["change_in_oi"],
                            row["implied_volatility"], row["last_price"], row["total_traded_volume"],
                            row["spot_price"], row["expiry_ts"], row["synthetic_forward"],
                            row["synthetic_forward_mad"], row["synthetic_forward_pair_count"],
                            row["synthetic_delta"], row["synthetic_gamma"], row["discount_factor"],
                            row["time_to_expiry_years"], row["greeks_method"],
                        ))
            futures_snapshot = None
            futures_error = None
            try:
                futures_snapshot = fetch_futures(session_state, local, status_sink)
            except Exception as exc:
                # Futures is an optional enrichment: NSE blocks/rate limits must
                # not prevent the primary options-chain snapshot from succeeding.
                futures_error = f"{type(exc).__name__}: {exc}"
                print(f"NIFTY_FUTURES_COLLECTION_SKIPPED: {futures_error}", flush=True)
            if not rows:
                raise RuntimeError("No CE/PE contracts returned in ATM ±10 window")
            with psycopg.connect(url, sslmode="require", connect_timeout=20) as conn:
                with conn.cursor() as cur:
                    if raw_only:
                        cur.executemany(
                            """INSERT INTO options_oi.nifty_chain_snapshots
                            (snapshot_ts,expiry_date,strike_price,option_type,open_interest,change_in_oi,
                             implied_volatility,last_price,total_traded_volume,spot_price,expiry_ts)
                            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                            ON CONFLICT (snapshot_ts,expiry_date,strike_price,option_type) DO UPDATE SET
                            open_interest=EXCLUDED.open_interest,change_in_oi=EXCLUDED.change_in_oi,
                            implied_volatility=EXCLUDED.implied_volatility,last_price=EXCLUDED.last_price,
                            total_traded_volume=EXCLUDED.total_traded_volume,spot_price=EXCLUDED.spot_price,
                            expiry_ts=EXCLUDED.expiry_ts""", rows,
                        )
                        inserted_rows = max(cur.rowcount, 0)
                    else:
                        cur.executemany(
                            """INSERT INTO options_oi.nifty_chain_snapshots
                            (snapshot_ts,expiry_date,strike_price,option_type,open_interest,change_in_oi,
                             implied_volatility,last_price,total_traded_volume,spot_price,expiry_ts,
                             synthetic_forward,synthetic_forward_mad,synthetic_forward_pair_count,
                             synthetic_delta,synthetic_gamma,discount_factor,time_to_expiry_years,greeks_method)
                            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                            ON CONFLICT (snapshot_ts,expiry_date,strike_price,option_type) DO UPDATE SET
                            open_interest=EXCLUDED.open_interest,change_in_oi=EXCLUDED.change_in_oi,
                            implied_volatility=EXCLUDED.implied_volatility,last_price=EXCLUDED.last_price,
                            total_traded_volume=EXCLUDED.total_traded_volume,spot_price=EXCLUDED.spot_price,
                            expiry_ts=EXCLUDED.expiry_ts,synthetic_forward=EXCLUDED.synthetic_forward,
                            synthetic_forward_mad=EXCLUDED.synthetic_forward_mad,
                            synthetic_forward_pair_count=EXCLUDED.synthetic_forward_pair_count,
                            synthetic_delta=EXCLUDED.synthetic_delta,synthetic_gamma=EXCLUDED.synthetic_gamma,
                            discount_factor=EXCLUDED.discount_factor,time_to_expiry_years=EXCLUDED.time_to_expiry_years,
                            greeks_method=EXCLUDED.greeks_method""", rows,
                        )
                    futures_write_error = None
                    if futures_snapshot is not None:
                        cur.execute("SAVEPOINT futures_snapshot_write")
                        try:
                            cur.execute(
                                """INSERT INTO options_oi.nifty_futures_snapshots
                                   (snapshot_ts, near_expiry, near_price, near_oi, near_oi_chg,
                                    total_fut_oi, total_fut_oi_chg)
                                   VALUES (%s,%s,%s,%s,%s,%s,%s)
                                   ON CONFLICT (snapshot_ts) DO UPDATE SET
                                   near_expiry=EXCLUDED.near_expiry, near_price=EXCLUDED.near_price,
                                   near_oi=EXCLUDED.near_oi, near_oi_chg=EXCLUDED.near_oi_chg,
                                   total_fut_oi=EXCLUDED.total_fut_oi,
                                   total_fut_oi_chg=EXCLUDED.total_fut_oi_chg""",
                                (snapshot_ts, *futures_snapshot),
                            )
                            cur.execute("RELEASE SAVEPOINT futures_snapshot_write")
                        except Exception as exc:
                            cur.execute("ROLLBACK TO SAVEPOINT futures_snapshot_write")
                            cur.execute("RELEASE SAVEPOINT futures_snapshot_write")
                            futures_write_error = f"{type(exc).__name__}: {exc}"
                            print(f"NIFTY_FUTURES_DB_WRITE_SKIPPED: {futures_write_error}", flush=True)
                    if not raw_only:
                        cur.execute(
                            "DELETE FROM options_oi.nifty_chain_snapshots WHERE expiry_ts < %s - INTERVAL '24 hours'",
                            (now,),
                        )
                        cur.execute(
                            """INSERT INTO options_oi.nifty_collection_runs
                               (scheduled_at,snapshot_ts,http_status,http_status_history,
                                rows_captured,attempt_count,success,spot_price,error_message)
                               VALUES (%s,%s,%s,%s,%s,%s,true,%s,NULL)""",
                            (snapshot_ts, snapshot_ts, status_sink["http_status"],
                             Jsonb(status_sink["http_statuses"]), len(rows),
                             status_sink["attempts"], spot),
                        )
            result = {"snapshot_ts": snapshot_ts.isoformat(), "spot_price": spot,
                      "futures_snapshot": ({
                          "near_expiry": futures_snapshot[0].isoformat(),
                          "near_price": futures_snapshot[1],
                          "near_oi": futures_snapshot[2],
                          "near_oi_chg": futures_snapshot[3],
                          "total_fut_oi": futures_snapshot[4],
                          "total_fut_oi_chg": futures_snapshot[5],
                      } if futures_snapshot is not None and not futures_write_error else None),
                      "futures_error": futures_error or futures_write_error,
                      "rows_saved": len(rows), "rows_captured": len(rows),
                      "rows_inserted": inserted_rows if raw_only else len(rows),
                      "http_status": status_sink["http_status"],
                      "http_status_history": status_sink["http_statuses"],
                      "greeks_rows": 0 if raw_only else sum(1 for row in rows if row[14] is not None and row[15] is not None),
                      "attempt_count": status_sink["attempts"]}
            print(
                "NIFTY_OPTIONS_RESULT "
                f"success=true snapshot_ts={snapshot_ts.isoformat()} "
                f"http_status={status_sink['http_status']} "
                f"http_status_history={status_sink['http_statuses']} "
                f"captured_rows={len(rows)} inserted_rows={result['rows_inserted']}",
                flush=True,
            )
            return result
        finally:
            session_state["session"].close()
    except Exception as exc:
        if isinstance(exc, NSEHTTPError) and exc.status_code == 403:
            failure = {
                "success": False,
                "http_status": 403,
                "error": "NSE WAF 403 on cloud runner IP",
                "http_status_history": status_sink["http_statuses"],
                "attempt_count": status_sink["attempts"],
                "rows_captured": len(rows),
                "rows_inserted": inserted_rows,
            }
            print(
                "NIFTY_OPTIONS_RESULT success=false http_status=403 "
                "error=NSE_WAF_403_on_cloud_runner_IP",
                flush=True,
            )
            if not raw_only:
                _record_telemetry(
                    url, scheduled_at=snapshot_ts, snapshot_ts=None,
                    http_status=403,
                    http_status_history=status_sink["http_statuses"],
                    rows_captured=len(rows), attempt_count=status_sink["attempts"],
                    success=False, spot_price=spot,
                    error_message=failure["error"],
                )
            return failure
        print(
            "NIFTY_OPTIONS_RESULT "
            f"success=false http_status={status_sink['http_status']} "
            f"http_status_history={status_sink['http_statuses']} "
            f"captured_rows={len(rows)} inserted_rows={inserted_rows} "
            f"error={type(exc).__name__}: {exc}",
            flush=True,
        )
        if not raw_only:
            _record_telemetry(
                url, scheduled_at=snapshot_ts, snapshot_ts=None,
                http_status=getattr(exc, "status_code", status_sink["http_status"]),
                http_status_history=status_sink["http_statuses"],
                rows_captured=len(rows), attempt_count=status_sink["attempts"],
                success=False, spot_price=spot,
                error_message=f"{type(exc).__name__}: {exc}",
            )
        raise



if __name__ == "__main__":
    print(collect())
