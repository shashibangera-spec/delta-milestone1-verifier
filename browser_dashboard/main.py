"""Single-page read-only V1.7 / Shadow Playbook v2.0 observation dashboard."""
from __future__ import annotations

import os
import json
import hmac
import hashlib
import time
import logging
import socket
import secrets
import threading
from datetime import date, datetime, timedelta, timezone
from uuid import UUID
from decimal import Decimal
from urllib.parse import urlparse

import psycopg
import certifi
from fastapi import FastAPI, HTTPException, Depends, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.responses import HTMLResponse, JSONResponse
from psycopg.rows import dict_row
from aie_shadow_trade_api import AIEShadowTradeConnectionError, build_shadow_trade_router

from amt_engine.playbook_v13 import classify_discovery
from amt_engine.playbook_v20 import slope_context as playbook_slope_context, display_slope_label
from browser_dashboard.auction_context import (
    build_prior_auction_context, classify_live_range, build_prior_structure_status,
)

EXPECTED_HOST = "ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech"
EXPECTED_SOURCE_HOST = "ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech"
EXPECTED_DATABASE = "amt_research"
EXPECTED_ROLE = "amt_dashboard_ro"

EXPECTED_AIE_HOST = "ep-quiet-fire-aonmrr31-pooler.c-2.ap-southeast-1.aws.neon.tech"
EXPECTED_AIE_ROLE = "aie_dashboard_reader"

logger = logging.getLogger(__name__)

app = FastAPI(title="BTC V1.7 / Shadow Playbook V2.0 Observation Dashboard")
security = HTTPBasic()
OVERVIEW_CACHE_TTL_SECONDS = 60
_response_cache = {}
_response_cache_lock = threading.Lock()


def _cached_json(cache_key, loader, ttl_seconds=OVERVIEW_CACHE_TTL_SECONDS):
    """Return a per-endpoint in-memory response cache without duplicate DB refreshes."""
    with _response_cache_lock:
        now = time.monotonic()
        cached = _response_cache.get(cache_key)
        if cached is not None and now - cached["at"] < ttl_seconds:
            return JSONResponse(cached["data"])
        data = loader()
        _response_cache[cache_key] = {"at": time.monotonic(), "data": data}
        return JSONResponse(data)


def _market_slope_context(rows):
    candles = []
    for row in rows or []:
        candles.append({
            "open": row.get("open_value", row.get("open")),
            "high": row.get("high_value", row.get("high")),
            "low": row.get("low_value", row.get("low")),
            "close": row.get("close_value", row.get("close")),
        })
    if not candles:
        return {"status": "UNAVAILABLE", "regime": None, "display_label": "UNAVAILABLE",
                "norm_slope": None, "ema19": None, "atr20": None}
    values = playbook_slope_context(candles)
    latest = values[-1] if values else {}
    return {"status": "READY" if latest.get("atr20") is not None else "WARMING",
            **latest, "display_label": display_slope_label(latest.get("regime"))}


def _futures_oi_flow(rows):
    ordered = sorted((row for row in (rows or []) if row.get("close_value") is not None),
                     key=lambda row: row.get("candle_time"))
    if not ordered:
        return {"status": "UNAVAILABLE", "delta_30m": None, "delta_session": None,
                "classification": "UNAVAILABLE"}
    latest = float(ordered[-1]["close_value"])
    previous = float(ordered[-2]["close_value"]) if len(ordered) > 1 else None
    opening = ordered[0].get("open_value")
    delta_30m = latest - previous if previous is not None else None
    delta_session = latest - float(opening) if opening is not None else None
    classification = ("UNAVAILABLE" if delta_30m is None else
                      "NEW_POSITIONING" if delta_30m > 0 else
                      "UNWINDING" if delta_30m < 0 else "FLAT")
    return {"status": "READY", "latest": latest, "previous": previous,
            "session_open": float(opening) if opening is not None else None,
            "delta_30m": delta_30m, "delta_session": delta_session,
            "classification": classification}


def require_dashboard_auth(credentials: HTTPBasicCredentials = Depends(security)):
    expected_user = os.environ.get("DASHBOARD_USERNAME", "")
    expected_password = os.environ.get("DASHBOARD_PASSWORD", "")
    if not expected_user or not expected_password:
        raise HTTPException(status_code=503, detail="Dashboard authentication is not configured")
    user_ok = secrets.compare_digest(credentials.username, expected_user)
    password_ok = secrets.compare_digest(credentials.password, expected_password)
    if not (user_ok and password_ok):
        raise HTTPException(
            status_code=401,
            detail="Invalid dashboard credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


def _make_aie_csrf_token(username: str) -> str:
    nonce=secrets.token_urlsafe(24)
    secret=os.environ.get("DASHBOARD_PASSWORD","")
    if not secret: raise HTTPException(status_code=503,detail="Dashboard authentication is not configured")
    signature=hmac.new(secret.encode(),f"{username}:{nonce}".encode(),digestmod="sha256").hexdigest()
    return nonce+"."+signature


def _validate_aie_csrf(request: Request, username: str) -> None:
    cookie=request.cookies.get("aie_csrf","")
    header=request.headers.get("X-AIE-CSRF-Token","")
    if not cookie or not header or not secrets.compare_digest(cookie,header):
        raise HTTPException(status_code=403,detail="CSRF_TOKEN_MISSING_OR_MISMATCH")
    try: nonce,signature=cookie.split(".",1)
    except ValueError: raise HTTPException(status_code=403,detail="CSRF_TOKEN_INVALID")
    secret=os.environ.get("DASHBOARD_PASSWORD","")
    expected=hmac.new(secret.encode(),f"{username}:{nonce}".encode(),digestmod="sha256").hexdigest()
    if not secret or not secrets.compare_digest(signature,expected):
        raise HTTPException(status_code=403,detail="CSRF_TOKEN_INVALID")


def _validated_aie_human_review_database_url() -> str:
    url=os.environ.get("AIE_HUMAN_REVIEW_DATABASE_URL","")
    parsed=urlparse(url)
    accepted={EXPECTED_AIE_HOST,EXPECTED_AIE_HOST.replace("-pooler.c-",".c-")}
    if parsed.scheme not in ("postgres","postgresql") or parsed.hostname not in accepted:
        raise RuntimeError("AIE_HUMAN_REVIEW_DATABASE_URL must use the dedicated AIE ledger branch host")
    if parsed.path.lstrip("/")!=EXPECTED_DATABASE or parsed.username!="aie_human_review_login":
        raise RuntimeError("AIE_HUMAN_REVIEW_DATABASE_URL database or role mismatch")
    return url


def _connect_aie_human_review_writer():
    url=_validated_aie_human_review_database_url()
    parsed=urlparse(url)
    hostname=parsed.hostname
    port=parsed.port or 5432
    ipv4_results=socket.getaddrinfo(
        hostname,port,socket.AF_INET,socket.SOCK_STREAM
    )
    if not ipv4_results:
        raise RuntimeError("AIE Neon endpoint did not resolve to an IPv4 address")
    ipv4_addr=ipv4_results[0][4][0]
    conn=psycopg.connect(
        url,hostaddr=ipv4_addr,sslmode="verify-full",sslrootcert=certifi.where(),row_factory=dict_row
    )
    try:
        identity=conn.execute("SELECT current_database() db,current_user usr,session_user su").fetchone()
        mode=conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"]
        if (identity["db"],identity["usr"],identity["su"])!=("amt_research","aie_human_review_login","aie_human_review_login"):
            raise RuntimeError("AIE_HUMAN_REVIEW_WRITER_IDENTITY_MISMATCH")
        if str(mode).lower() not in ("off","false","0"):
            raise RuntimeError("AIE_HUMAN_REVIEW_WRITER_READ_ONLY")
        return conn
    except Exception:
        conn.close()
        raise


def _connect_aie_shadow_trade_writer():
    """Open only the dedicated AIE shadow-trade writer; never source/production."""
    try:
        url=os.environ.get("AIE_SHADOW_TRADE_DATABASE_URL","")
        parsed=urlparse(url)
        accepted={EXPECTED_AIE_HOST,EXPECTED_AIE_HOST.replace("-pooler.c-",".c-")}
        if parsed.scheme not in ("postgres","postgresql") or parsed.hostname not in accepted:
            raise RuntimeError("AIE shadow-trade URL must use the approved AIE branch host")
        if parsed.path.lstrip("/")!="amt_research" or parsed.username!="aie_shadow_trade_login":
            raise RuntimeError("AIE shadow-trade URL database or role mismatch")
        hostname=parsed.hostname
        port=parsed.port or 5432
    except Exception as exc:
        raise AIEShadowTradeConnectionError("URL_VALIDATION",exc) from None

    try:
        results=socket.getaddrinfo(hostname,port,socket.AF_INET,socket.SOCK_STREAM)
        if not results:
            raise RuntimeError("AIE Neon endpoint did not resolve to IPv4")
        ipv4_addr=results[0][4][0]
    except Exception as exc:
        raise AIEShadowTradeConnectionError("DNS_IPV4",exc) from None

    try:
        # Explicitly use the maintained public CA bundle and verify the hostname.
        # host remains the Neon DNS name in the URL; hostaddr only pins the IPv4 route.
        conn=psycopg.connect(
            url,hostaddr=ipv4_addr,sslmode="verify-full",
            sslrootcert=certifi.where(),row_factory=dict_row,
        )
    except Exception as exc:
        raise AIEShadowTradeConnectionError("TLS_OR_AUTH",exc) from None

    try:
        identity=conn.execute("SELECT current_database() db,current_user usr,session_user su").fetchone()
        readonly=conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"]
        if (identity["db"],identity["usr"],identity["su"])!=("amt_research","aie_shadow_trade_login","aie_shadow_trade_login"):
            raise RuntimeError("AIE_SHADOW_TRADE_WRITER_IDENTITY_MISMATCH")
        if str(readonly).lower() not in ("off","false","0"):
            raise RuntimeError("AIE_SHADOW_TRADE_WRITER_READ_ONLY")
        return conn
    except Exception as exc:
        try:
            conn.close()
        except Exception:
            pass
        raise AIEShadowTradeConnectionError("IDENTITY_CHECK",exc) from None


app.include_router(build_shadow_trade_router(
    connect_writer=_connect_aie_shadow_trade_writer,
    connect_reader=lambda: _connect_aie_reader(),
    auth_dependency=require_dashboard_auth,
    csrf_validator=_validate_aie_csrf,
))


def _json(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {k: _json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json(v) for v in value]
    return value


def _as_utc_datetime(value):
    if value is None:
        return None
    if hasattr(value, 'to_pydatetime'):
        value = value.to_pydatetime()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _choose_nifty_canonical_cmp(yahoo_close, yahoo_timestamp, nse_spot, nse_timestamp, now):
    """Prefer a fresh current-session NSE underlyingValue over completed Yahoo bars."""
    from zoneinfo import ZoneInfo
    yahoo_ts = _as_utc_datetime(yahoo_timestamp)
    nse_ts = _as_utc_datetime(nse_timestamp)
    local_now = now.astimezone(ZoneInfo('Asia/Kolkata'))
    local_nse = nse_ts.astimezone(ZoneInfo('Asia/Kolkata')) if nse_ts else None
    local_minutes = (local_nse.hour * 60 + local_nse.minute) if local_nse else -1
    in_today_session = bool(
        local_nse and local_nse.date() == local_now.date()
        and 9 * 60 + 15 <= local_minutes <= 15 * 60 + 35
        and nse_ts <= now
    )
    yahoo_close_ts = yahoo_ts + timedelta(minutes=15) if yahoo_ts else None
    nse_is_newer = bool(nse_ts and (yahoo_close_ts is None or nse_ts > yahoo_close_ts))
    if nse_spot is not None and nse_ts is not None and (nse_is_newer or in_today_session):
        return {'close': float(nse_spot), 'timestamp': nse_ts, 'source': 'NSE', 'source_label': 'NSE live spot'}
    return {
        'close': None if yahoo_close is None else float(yahoo_close),
        'timestamp': yahoo_ts,
        'source': 'YAHOO' if yahoo_close is not None else 'UNAVAILABLE',
        'source_label': 'Yahoo Finance completed 15m candle' if yahoo_close is not None else 'Spot unavailable',
    }

def _validated_database_url(env_name, expected_host):
    url = os.environ.get(env_name, "")
    parsed = urlparse(url)
    accepted_hosts = {
        expected_host,
        expected_host.replace(".c-", "-pooler.c-"),
    }
    if parsed.scheme not in ("postgres", "postgresql") or parsed.hostname not in accepted_hosts:
        raise RuntimeError(f"{env_name} must use its approved amt_dashboard_ro Neon branch connection")
    if parsed.path.lstrip("/") != EXPECTED_DATABASE:
        raise RuntimeError(f"{env_name} must target amt_research")
    return url


def _connect(env_name="DATABASE_URL", expected_host=EXPECTED_HOST):
    url = _validated_database_url(env_name, expected_host)
    conn = psycopg.connect(url, sslmode="require", row_factory=dict_row)
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SELECT current_database() AS db,current_user AS usr,session_user AS su")
            identity = cur.fetchone()
        if (identity["db"], identity["usr"], identity["su"]) != (
            EXPECTED_DATABASE, EXPECTED_ROLE, EXPECTED_ROLE
        ):
            raise RuntimeError("Dashboard database identity must be amt_dashboard_ro on amt_research")
        return conn
    except Exception:
        conn.close()
        raise



def _validated_aie_database_url():
    url = os.environ.get("AIE_LEDGER_READONLY_DATABASE_URL", "")
    parsed = urlparse(url)
    accepted_hosts = {
        EXPECTED_AIE_HOST,
        EXPECTED_AIE_HOST.replace("-pooler.c-", ".c-"),
    }
    if parsed.scheme not in ("postgres", "postgresql") or parsed.hostname not in accepted_hosts:
        raise RuntimeError("AIE_LEDGER_READONLY_DATABASE_URL must use the dedicated AIE ledger branch")
    if parsed.path.lstrip("/") != EXPECTED_DATABASE:
        raise RuntimeError("AIE ledger reader must target amt_research")
    return url


def _connect_aie_reader():
    url = _validated_aie_database_url()
    parsed = urlparse(url)
    hostname = parsed.hostname
    port = parsed.port or 5432
    ipv4_results = socket.getaddrinfo(
        hostname, port, socket.AF_INET, socket.SOCK_STREAM
    )
    if not ipv4_results:
        raise RuntimeError("AIE Neon endpoint did not resolve to an IPv4 address")
    ipv4_addr = ipv4_results[0][4][0]
    conn = psycopg.connect(
        url, hostaddr=ipv4_addr, sslmode="verify-full", sslrootcert=certifi.where(), row_factory=dict_row
    )
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SELECT current_database() AS db,current_user AS usr,session_user AS su")
            identity = cur.fetchone()
        if (identity["db"], identity["usr"], identity["su"]) != (
            EXPECTED_DATABASE, EXPECTED_AIE_ROLE, EXPECTED_AIE_ROLE
        ):
            raise RuntimeError("AIE dashboard connection must use aie_dashboard_reader on amt_research")
        return conn
    except Exception:
        conn.close()
        raise


def _aie_live_freshness(candle_close, now=None):
    """Compute report age at request time; never trust persisted generation-time freshness."""
    now_utc = _as_utc_datetime(now or datetime.now(timezone.utc))
    close_utc = _as_utc_datetime(candle_close)
    if close_utc is None:
        return {"status": "UNAVAILABLE", "age_minutes": None, "threshold_minutes": 45}
    age_minutes = (now_utc - close_utc).total_seconds() / 60.0
    status = "CURRENT" if 0.0 <= age_minutes <= 45.0 else "STALE"
    return {
        "status": status,
        "age_minutes": round(age_minutes, 2),
        "threshold_minutes": 45,
    }


def load_auction_intelligence_latest():
    """Fetch the independent observer's latest immutable report and comparisons."""
    with _connect_aie_reader() as conn:
        report = conn.execute("""
            SELECT report_id, symbol, auction_start, candle_open, candle_close,
                   generated_at, observer_version, mentor_state, narrative,
                   evidence, hypotheses, data_quality, source_cutoff
            FROM auction_intelligence.reports
            WHERE symbol = 'BTCUSD'
            ORDER BY candle_close DESC, generated_at DESC
            LIMIT 1
        """).fetchone()
        if not report:
            return {
                "status": "WAITING_FOR_FIRST_REPORT",
                "report": None,
                "disagreements": [],
                "notice": "No Auction Intelligence report has been written yet.",
            }
        disagreements = conn.execute("""
            SELECT reference_engine, reference_as_of, reference_state,
                   mentor_state, comparison_status, explanation
            FROM auction_intelligence.disagreements
            WHERE report_id = %s
            ORDER BY reference_engine
        """, (report["report_id"],)).fetchall()
        try:
            with conn.transaction():
                scenario_card_records = conn.execute("""
                    SELECT sc.scenario_card_id,sc.scenario_key,hr.review_id,hr.decision,hr.reviewer,hr.reviewed_at
                    FROM auction_intelligence.scenario_cards sc
                    LEFT JOIN auction_intelligence.human_reviews hr USING(scenario_card_id)
                    WHERE sc.report_id=%s ORDER BY sc.scenario_key
                """,(report["report_id"],)).fetchall()
        except psycopg.errors.UndefinedTable:
            # PR5's migration is manual and may not yet be approved/applied.
            scenario_card_records=[]
    payload = _json({
        "status": "READY",
        "report": report,
        "disagreements": disagreements,
        "notice": "Independent observer · descriptive research only · no trade instructions",
    })
    # Calculated after the DB read on every HTTP request; this endpoint bypasses the
    # normal 60-second response cache so the age badge cannot be frozen by caching.
    payload["report"]["live_freshness"] = _aie_live_freshness(
        report.get("candle_close")
    )
    payload["report"]["scenario_card_records"] = _json(scenario_card_records)
    return payload


def _session_rows(rows, session_date):
    """Keep Discovery history isolated to one UTC auction day."""
    return [row for row in rows if row["candle_time"].astimezone(timezone.utc).date() == session_date]


def _discovery(closes, vah, val):
    if not closes or vah is None or val is None:
        return "UNKNOWN"
    ordered = sorted(closes, key=lambda row: row["candle_time"])
    times = [row["candle_time"].astimezone(timezone.utc) for row in ordered]
    if times[0].hour != 0 or times[0].minute != 0:
        return "UNKNOWN"
    if any((right - left) != timedelta(minutes=30) for left, right in zip(times, times[1:])):
        return "UNKNOWN"
    return classify_discovery(
        [float(row["close_value"]) for row in ordered],
        float(vah), float(val)
    )



def _calculate_v17_developing_profile(rows, session_start, now):
    """Calculate a read-only current-session profile using the frozen V1.7 TPO rules.

    Only a contiguous prefix of completed 30m candles from 00:00 UTC is eligible.
    The profile is withheld if the available prefix contains a gap or invalid OHLC.
    """
    from decimal import ROUND_FLOOR, ROUND_CEILING

    session_start = session_start.astimezone(timezone.utc)
    now = now.astimezone(timezone.utc)
    session_end = session_start + timedelta(hours=24)
    completed = []
    for row in sorted(rows, key=lambda item: item["candle_time"]):
        candle_open = row["candle_time"].astimezone(timezone.utc)
        candle_close = candle_open + timedelta(minutes=30)
        if candle_open < session_start or candle_open >= session_end or candle_close > now:
            continue
        completed.append(row)

    prefix = []
    expected_open = session_start
    status = "READY"
    for row in completed:
        candle_open = row["candle_time"].astimezone(timezone.utc)
        if candle_open != expected_open:
            status = "GAP_IN_COMPLETED_CANDLE_SEQUENCE"
            break
        try:
            low = Decimal(str(row["low_value"]))
            high = Decimal(str(row["high_value"]))
        except Exception:
            status = "INVALID_OHLC"
            break
        if not low.is_finite() or not high.is_finite() or low < 0 or high < low:
            status = "INVALID_OHLC"
            break
        prefix.append((low, high))
        expected_open += timedelta(minutes=30)

    result = {
        "progress": f"{len(prefix)}/48",
        "candle_count": len(prefix),
        "status": status if completed else "WAITING_FOR_FIRST_COMPLETED_CANDLE",
        "method_version": "AMT_ENGINE_V1.7",
        "row_size": 50,
        "value_area_fraction": 0.70,
        "session_start_utc": session_start,
        "dvah": None,
        "dpoc_lower": None,
        "dpoc_upper": None,
        "dval": None,
        "total_tpos": None,
    }
    if not prefix or status != "READY":
        return result

    # V1.7: zero-anchored $50 bins; each candle hits floor(low/50)..floor(high/50),
    # inclusive. The dense ladder retains zero-count rows between occupied bins.
    counts = {}
    for low, high in prefix:
        low_idx = int((low / Decimal(50)).to_integral_value(rounding=ROUND_FLOOR))
        high_idx = int((high / Decimal(50)).to_integral_value(rounding=ROUND_FLOOR))
        for row_index in range(low_idx, high_idx + 1):
            counts[row_index] = counts.get(row_index, 0) + 1

    min_index = min(counts)
    max_index = max(counts)
    dense = {idx: counts.get(idx, 0) for idx in range(min_index, max_index + 1)}
    total_tpos = sum(dense.values())
    target_tpos = int(
        (Decimal(total_tpos) * Decimal("0.70")).to_integral_value(rounding=ROUND_CEILING)
    )

    # V1.7 POC tie-break: lowest row_index among rows with the maximum TPO count.
    max_count = max(dense.values())
    poc_index = min(idx for idx, count in dense.items() if count == max_count)

    lo_index = hi_index = poc_index
    covered = dense[poc_index]
    while covered < target_tpos and (lo_index > min_index or hi_index < max_index):
        left_count = dense.get(lo_index - 1, 0)
        right_count = dense.get(hi_index + 1, 0)
        if lo_index == min_index:
            choose_left = False
        elif hi_index == max_index:
            choose_left = True
        else:
            # V1.7 tie-break: equal adjacent counts choose the lower row.
            choose_left = left_count >= right_count
        if choose_left:
            lo_index -= 1
            covered += left_count
        else:
            hi_index += 1
            covered += right_count

    result.update({
        "status": "READY",
        "dvah": Decimal((hi_index + 1) * 50),
        "dpoc_lower": Decimal(poc_index * 50),
        "dpoc_upper": Decimal((poc_index + 1) * 50),
        "dval": Decimal(lo_index * 50),
        "total_tpos": total_tpos,
        "target_tpos": target_tpos,
        "value_area_tpos": covered,
    })
    return result



def _calculate_subsession_value_progression(rows, session_date, now):
    """Build read-only $50 / 70% TPO profiles for today's UTC sub-sessions.

    Uses only already-loaded, completed 30m candles. POC is the midpoint of
    the selected $50 TPO row; VAL/VAH are its lower/upper row boundaries.
    """
    from decimal import ROUND_FLOOR, ROUND_CEILING

    now = now.astimezone(timezone.utc)
    session_start = datetime.combine(session_date, datetime.min.time(), tzinfo=timezone.utc)
    windows = [
        ("Prior US Overnight (20:00–00:00 UTC / 01:30–05:30 IST)", -4, 0, True),
        ("Asia (00:00–08:00 UTC / 05:30–13:30 IST)", 0, 8, False),
        ("Europe (08:00–13:30 UTC / 13:30–19:00 IST)", 8, 13.5, False),
        ("US Cash (13:30–00:00 UTC / 19:00–05:30 IST)", 13.5, 24, False),
    ]
    result = []
    previous_completed_profile = None

    for label, start_hour, end_hour, is_prior_overnight in windows:
        start = session_start + timedelta(hours=start_hour)
        end = session_start + timedelta(hours=end_hour)
        candles = []
        for row in sorted(rows, key=lambda item: item["candle_time"]):
            candle_open = row["candle_time"].astimezone(timezone.utc)
            candle_close = candle_open + timedelta(minutes=30)
            if start <= candle_open < end and candle_close <= now:
                candles.append(row)
        if is_prior_overnight:
            # The prior UTC date's final four-hour block contributes its last
            # eight completed 30m candles only.
            candles = candles[-8:]

        profile = None
        if candles:
            counts = {}
            for candle in candles:
                low = Decimal(str(candle["low_value"]))
                high = Decimal(str(candle["high_value"]))
                if not low.is_finite() or not high.is_finite() or low < 0 or high < low:
                    counts = {}
                    candles = []
                    break
                low_idx = int((low / Decimal(50)).to_integral_value(rounding=ROUND_FLOOR))
                high_idx = int((high / Decimal(50)).to_integral_value(rounding=ROUND_FLOOR))
                for row_index in range(low_idx, high_idx + 1):
                    counts[row_index] = counts.get(row_index, 0) + 1

            if counts:
                min_index, max_index = min(counts), max(counts)
                dense = {idx: counts.get(idx, 0) for idx in range(min_index, max_index + 1)}
                total_tpos = sum(dense.values())
                target_tpos = int(
                    (Decimal(total_tpos) * Decimal("0.70")).to_integral_value(rounding=ROUND_CEILING)
                )
                max_count = max(dense.values())
                poc_index = min(idx for idx, count in dense.items() if count == max_count)
                lo_index = hi_index = poc_index
                covered = dense[poc_index]
                while covered < target_tpos and (lo_index > min_index or hi_index < max_index):
                    left_count = dense.get(lo_index - 1, 0)
                    right_count = dense.get(hi_index + 1, 0)
                    if lo_index == min_index:
                        choose_left = False
                    elif hi_index == max_index:
                        choose_left = True
                    else:
                        choose_left = left_count >= right_count
                    if choose_left:
                        lo_index -= 1
                        covered += left_count
                    else:
                        hi_index += 1
                        covered += right_count
                profile = {
                    "val": Decimal(lo_index * 50),
                    "poc": Decimal(poc_index * 50 + 25),
                    "vah": Decimal((hi_index + 1) * 50),
                }

        value_step = "INITIAL"
        if profile is not None and previous_completed_profile is not None:
            current_levels = (profile["val"], profile["poc"], profile["vah"])
            previous_levels = (
                previous_completed_profile["val"],
                previous_completed_profile["poc"],
                previous_completed_profile["vah"],
            )
            if all(current > previous for current, previous in zip(current_levels, previous_levels)):
                value_step = "VALUE STEPPED UP"
            elif all(current < previous for current, previous in zip(current_levels, previous_levels)):
                value_step = "VALUE STEPPED DOWN"
            else:
                value_step = "OVERLAPPING / INSIDE"

        result.append({
            "sub_session": label,
            "candles": len(candles),
            "open": Decimal(str(candles[0]["open_value"])) if candles else None,
            "high": max((Decimal(str(row["high_value"])) for row in candles), default=None),
            "low": min((Decimal(str(row["low_value"])) for row in candles), default=None),
            "close": Decimal(str(candles[-1]["close_value"])) if candles else None,
            "val": profile["val"] if profile else None,
            "poc": profile["poc"] if profile else None,
            "vah": profile["vah"] if profile else None,
            "value_step": value_step,
        })

        # Only completed windows become the comparison baseline for the next row.
        if now >= end and profile is not None:
            previous_completed_profile = profile

    return result



def _calculate_atr20(candles, cmp, interval_minutes, now=None):
    """Calculate Wilder ATR(20) from already-loaded completed OHLC candles.

    No I/O is performed. Candle timestamps denote interval opens; unfinished
    intervals are excluded. The first available True Range is high-low.
    """
    import math

    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    interval = timedelta(minutes=interval_minutes)
    ordered = []
    for row in candles or []:
        timestamp = _as_utc_datetime(row.get("candle_time", row.get("timestamp")))
        if timestamp is None or timestamp + interval > now:
            continue
        try:
            high = float(row.get("high_value", row.get("high")))
            low = float(row.get("low_value", row.get("low")))
            close = float(row.get("close_value", row.get("close")))
        except (TypeError, ValueError):
            return None
        if not all(math.isfinite(value) for value in (high, low, close)) or high < low:
            return None
        ordered.append((timestamp, high, low, close))

    ordered.sort(key=lambda item: item[0])
    if len(ordered) < 20 or cmp is None:
        return None
    try:
        cmp_value = float(cmp)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(cmp_value) or cmp_value == 0:
        return None

    true_ranges = []
    previous_close = None
    for _, high, low, close in ordered:
        if previous_close is None:
            true_range = high - low
        else:
            true_range = max(
                high - low,
                abs(high - previous_close),
                abs(low - previous_close),
            )
        true_ranges.append(true_range)
        previous_close = close

    # Seed with the first 20 True Ranges, then apply Wilder's smoothing.
    atr = sum(true_ranges[:20]) / 20
    for true_range in true_ranges[20:]:
        atr = ((atr * 19) + true_range) / 20
    return {"points": atr, "percent": atr / abs(cmp_value) * 100}


def _build_value_ladder_model(market, cmp, prior, developing, completed_candles,
                              plot_height=320, min_label_gap=24):
    """Build display-only, price-proportional ladder coordinates and distance labels.

    This helper consumes values already loaded by the dashboard. It performs no
    I/O and does not alter AMT or Playbook state.
    """
    market = str(market).upper()
    cmp_value = float(cmp) if cmp is not None else None
    prior = prior or {}
    developing = developing or {}
    levels = [
        {"key": "prior_vah", "label": "Prior VAH", "lane": "prior", "value": prior.get("vah")},
        {"key": "prior_poc", "label": "Prior POC", "lane": "prior", "value": prior.get("poc")},
        {"key": "prior_val", "label": "Prior VAL", "lane": "prior", "value": prior.get("val")},
        {"key": "dvah", "label": "Live dVAH", "lane": "developing", "value": developing.get("vah")},
        {"key": "dpoc", "label": "Live dPOC", "lane": "developing", "value": developing.get("poc")},
        {"key": "dval", "label": "Live dVAL", "lane": "developing", "value": developing.get("val")},
    ]
    if int(completed_candles or 0) == 0:
        for item in levels:
            if item["lane"] == "developing":
                item["value"] = None
    for item in levels:
        try:
            item["value"] = float(item["value"]) if item["value"] is not None else None
        except (TypeError, ValueError):
            item["value"] = None

    available = [item["value"] for item in levels if item["value"] is not None]
    if cmp_value is not None:
        available.append(cmp_value)
    if available:
        low, high = min(available), max(available)
        span = high - low
        padding = max(span * 0.08, abs(high or 1.0) * 0.0005, 1e-6)
        low -= padding
        high += padding
    else:
        low, high = 0.0, 1.0
    # Reserve enough vertical room for the full label stack before mapping prices.
    # The desktop requirement is the larger gap, so one SVG height works at both widths.
    height = max(float(plot_height), 120.0)
    top, bottom_padding = 34.0, 24.0
    desktop_gap = max(float(min_label_gap), 38.0)
    mobile_gap = 32.0
    max_lane_labels = max(
        (sum(1 for item in levels if item["lane"] == lane) for lane in ("prior", "developing")),
        default=0,
    )
    required_label_span = max(0, max_lane_labels - 1) * desktop_gap
    available_label_span = max(0.0, height - top - bottom_padding)
    if required_label_span > available_label_span:
        height += required_label_span - available_label_span
    bottom = height - bottom_padding

    def y_for(value):
        return bottom - ((value - low) / (high - low)) * (bottom - top)

    for item in levels:
        item["y"] = y_for(item["value"]) if item["value"] is not None else None
        item["label_y"] = item["y"]
        item["label_y_mobile"] = item["y"]

    def stagger_lane(lane_items, gap):
        lane_items.sort(key=lambda item: item["y"])
        for index in range(1, len(lane_items)):
            if lane_items[index]["label_y"] - lane_items[index - 1]["label_y"] < gap:
                lane_items[index]["label_y"] = lane_items[index - 1]["label_y"] + gap
        if lane_items and lane_items[-1]["label_y"] > bottom:
            shift = lane_items[-1]["label_y"] - bottom
            for item in lane_items:
                item["label_y"] -= shift
        if lane_items and lane_items[0]["label_y"] < top:
            shift = top - lane_items[0]["label_y"]
            for item in lane_items:
                item["label_y"] += shift

    # Keep actual price coordinates unchanged; only the label anchors are staggered.
    for lane in ("prior", "developing"):
        desktop_items = [
            item for item in levels
            if item["lane"] == lane and item["y"] is not None
        ]
        mobile_items = [
            {**item, "label_y": item["y"]}
            for item in levels
            if item["lane"] == lane and item["y"] is not None
        ]
        stagger_lane(desktop_items, desktop_gap)
        stagger_lane(mobile_items, mobile_gap)
        mobile_positions = {item["key"]: item["label_y"] for item in mobile_items}
        for item in desktop_items:
            item["label_y_mobile"] = mobile_positions[item["key"]]

    above = min(
        (item["value"] for item in levels if item["value"] is not None and cmp_value is not None and item["value"] > cmp_value),
        default=None,
    )
    below = max(
        (item["value"] for item in levels if item["value"] is not None and cmp_value is not None and item["value"] < cmp_value),
        default=None,
    )
    def distance(level):
        if level is None or cmp_value is None or cmp_value == 0:
            return None
        points = level - cmp_value
        return {"level": level, "points": points, "percent": abs(points) / abs(cmp_value) * 100}
    return {
        "market": market,
        "cmp": cmp_value,
        "nearest_above": distance(above),
        "nearest_below": distance(below),
        "playbook_boundaries": market == "BTCUSD",
        "candle_count": int(completed_candles or 0),
        "plot_height": height,
        "levels": levels,
    }


def load_overview():
    now = datetime.now(timezone.utc)
    session_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    auction_query_start = session_start - timedelta(days=3)
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("""SELECT p.profile_id,p.reference_profile_id,p.session_date,p.method_version,p.profile_status,
                                  p.is_complete,p.expected_bars,p.observed_bars,p.missing_slots,
                                  p.duplicate_slots,p.invalid_slots,p.out_of_session_count,
                                  p.poc_lower,p.poc_upper,p.vah_upper,p.val_lower,p.total_tpos,
                                  o.opening_oi,o.latest_oi,o.absolute_change,o.percentage_change,
                                  o.context_state AS session_oi_class,o.units_verified
                           FROM amt_engine_v17.session_profiles p
                           LEFT JOIN amt_engine_v17.session_oi_context o USING(profile_id)
                           WHERE p.source='delta_india' AND p.symbol='BTCUSD'
                             AND p.method_version='AMT_ENGINE_V1.7'
                             AND p.profile_status IN ('DEVELOPING','COMPLETE')
                           ORDER BY p.session_date DESC LIMIT 1""")
            profile = cur.fetchone()

            prior_profile = None
            completed_profiles = []
            if profile:
                if profile.get("profile_id"):
                    reference_id = (
                        profile["reference_profile_id"]
                        if profile["profile_status"] == "DEVELOPING"
                        else profile["profile_id"]
                    )
                    cur.execute("""SELECT profile_id,session_date,poc_lower,poc_upper,vah_upper,val_lower
                                   FROM amt_engine_v17.session_profiles
                                   WHERE profile_id=%s AND profile_status='COMPLETE' AND is_complete=true""",
                                (reference_id,))
                    prior_profile = cur.fetchone()

            cur.execute("""SELECT session_date,poc_lower,vah_upper,val_lower
                           FROM amt_engine_v17.session_profiles
                           WHERE source='delta_india' AND symbol='BTCUSD'
                             AND method_version='AMT_ENGINE_V1.7'
                             AND profile_status='COMPLETE' AND is_complete=true
                             AND reference_status='AVAILABLE'
                           ORDER BY session_date DESC LIMIT 2""")
            completed_profiles = list(reversed(cur.fetchall()))

            # Live candles are read from the collector branch; production AMT profiles
            # and the shadow ledger remain on the production branch above/below.
            with _connect("SOURCE_DATABASE_URL", EXPECTED_SOURCE_HOST) as source_conn:
                with source_conn.cursor() as source_cur:
                    source_cur.execute("""SELECT candle_time,open_value,high_value,low_value,close_value,retrieved_at
                                          FROM research.delta_candles
                                          WHERE source='delta_india' AND series_type='PRICE' AND symbol='BTCUSD'
                                            AND resolution='30m'
                                            AND candle_time >= %s
                                            AND candle_time + interval '30 minutes' <= %s
                                          ORDER BY candle_time""", (auction_query_start, now))
                    latest_price_rows = source_cur.fetchall()

                    source_cur.execute("""SELECT candle_time,open_value,close_value,retrieved_at
                                          FROM research.delta_candles
                                          WHERE source='delta_india' AND series_type='OI' AND symbol='OI:BTCUSD'
                                            AND resolution='30m' AND candle_time >= %s
                                            AND retrieved_at <= %s
                                          ORDER BY retrieved_at""", (session_start, now))
                    oi_rows = source_cur.fetchall()

            cur.execute("""SELECT trade_key,session_date,pattern,side,status,signal_candle_close,
                                  entry_time_utc,entry_price,stop_price,target_price,risk_points,
                                  discovery_state,opening_oi,entry_oi,oi_delta,oi_class,
                                  exit_candle_close,exit_price,exit_reason,realized_r
                           FROM amt_engine_v17.playbook_v14_shadow_trades
                           ORDER BY signal_candle_close DESC LIMIT 12""")
            trades = cur.fetchall()

            cur.execute("""SELECT shadow_started_at,last_processed_candle_open,starting_realized_r
                           FROM amt_engine_v17.playbook_v14_shadow_state WHERE singleton=true""")
            shadow_state = cur.fetchone()
            cur.execute("""SELECT COALESCE(sum(realized_r),0) AS realized_r,
                                  count(*) AS total_trades,
                                  count(*) FILTER (WHERE status='OPEN') AS open_trades
                           FROM amt_engine_v17.playbook_v14_shadow_trades""")
            shadow_totals = cur.fetchone()

    vah = prior_profile.get("vah_upper") if prior_profile else None
    val = prior_profile.get("val_lower") if prior_profile else None
    current_session_rows = _session_rows(latest_price_rows, session_start.date())
    live_developing = _calculate_v17_developing_profile(
        current_session_rows, session_start, now
    )
    live_discovery = _discovery(current_session_rows, vah, val)
    candle_days = {}
    for candle in latest_price_rows:
        candle_day = candle["candle_time"].astimezone(timezone.utc).date()
        candle_days.setdefault(candle_day, []).append(candle)
    completed_candles = []
    for item in completed_profiles:
        day = item["session_date"]
        day_rows = candle_days.get(day, [])
        completed_candles.append({
            "session_date": day,
            "range": {
                "high": max((float(x["high_value"]) for x in day_rows), default=None),
                "low": min((float(x["low_value"]) for x in day_rows), default=None),
                "close": float(day_rows[-1]["close_value"]) if day_rows else None,
            } if day_rows else None,
        })
    auction_context = build_prior_auction_context(
        completed_profiles, completed_candles,
        candle_days.get(session_start.date(), []),
    )
    opening_row = next(
        (row for row in oi_rows if row["candle_time"].astimezone(timezone.utc) == session_start),
        None,
    )
    latest_oi_row = max(oi_rows, key=lambda row: row["retrieved_at"], default=None)
    oi_context = {
        "opening_oi": float(opening_row["open_value"])
            if opening_row and opening_row["open_value"] is not None else None,
        "entry_oi": float(latest_oi_row["close_value"])
            if latest_oi_row and latest_oi_row["close_value"] is not None else None,
    }
    if oi_context["opening_oi"] is None or oi_context["entry_oi"] is None:
        oi_context.update({"delta": None, "class": "UNKNOWN"})
    else:
        delta = oi_context["entry_oi"] - oi_context["opening_oi"]
        oi_context.update({"delta": delta, "class": "EXPANSION" if delta > 0 else "CONTRACTION_OR_FLAT"})

    futures_oi_flow = _futures_oi_flow(oi_rows)
    btc_slope = _market_slope_context(latest_price_rows)
    btc_progression = _calculate_subsession_value_progression(
        latest_price_rows, session_start.date(), now
    )
    latest_step = btc_progression[-1].get("value_step") if btc_progression else None

    btc_ladder = _build_value_ladder_model(
        "BTCUSD",
        latest_price_rows[-1]["close_value"] if latest_price_rows else None,
        {
            "vah": prior_profile.get("vah_upper") if prior_profile else None,
            "poc": ((float(prior_profile["poc_lower"]) + float(prior_profile["poc_upper"])) / 2)
                  if prior_profile and prior_profile.get("poc_lower") is not None and prior_profile.get("poc_upper") is not None else None,
            "val": prior_profile.get("val_lower") if prior_profile else None,
        },
        {"vah": live_developing.get("dvah"),
         "poc": ((float(live_developing["dpoc_lower"]) + float(live_developing["dpoc_upper"])) / 2)
               if live_developing.get("dpoc_lower") is not None and live_developing.get("dpoc_upper") is not None else None,
         "val": live_developing.get("dval")},
        live_developing.get("candle_count", 0),
    )
    btc_ladder["atr20"] = _calculate_atr20(
        latest_price_rows,
        latest_price_rows[-1]["close_value"] if latest_price_rows else None,
        30, now,
    )
    return _json({
        "value_ladder": btc_ladder,
        "as_of_utc": now,
        "profile": profile,
        "prior_profile": prior_profile,
        "developing": live_developing,
        "subsession_value_progression": btc_progression,
        "slope_context": btc_slope,
        "subsession_value_step": latest_step,
        "futures_oi_flow": futures_oi_flow,
        "auction_context": auction_context,
        "live": {
            "price": latest_price_rows[-1] if latest_price_rows else None,
            "discovery": live_discovery,
            "oi": oi_context,
        },
        "shadow": {"state": shadow_state, "totals": shadow_totals, "trades": trades},
    })




def _calculate_nifty_intraday_value_progression(bars, session_date, now, profile_calculator):
    """Build three read-only 10-point / 70% TPO profiles from loaded NSE brackets.

    Only completed, contiguous 30m brackets are included. The caller supplies
    the already-loaded bars and the frozen NIFTY V1.7 profile calculator;
    this helper performs no I/O and issues no database queries.
    """
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    now = now.astimezone(ist)
    windows = [
        ("Morning Open / IB (09:15–11:15 IST · Brackets 1–4)", 1, 4),
        ("Midday Session (11:15–13:45 IST · Brackets 5–9)", 5, 9),
        ("Afternoon Close (13:45–15:30 IST · Brackets 10–13)", 10, 13),
    ]
    ordered = sorted(bars, key=lambda item: int(item["bracket"]))
    result = []
    previous_completed_profile = None

    for label, first_bracket, last_bracket in windows:
        selected = []
        expected = first_bracket
        for bar in ordered:
            bracket = int(bar["bracket"])
            if bracket < first_bracket or bracket > last_bracket:
                continue
            if bracket != expected:
                break
            candle_start = datetime.combine(
                session_date, datetime.min.time(), tzinfo=ist
            ) + timedelta(minutes=15 + 30 * (bracket - 1))
            candle_duration = timedelta(minutes=15 if bracket == 13 else 30)
            if candle_start + candle_duration > now:
                break
            selected.append(bar)
            expected += 1

        profile = profile_calculator(selected) if selected else None
        value_step = "INITIAL" if first_bracket == 1 else "UNAVAILABLE"
        if profile is not None and first_bracket > 1 and previous_completed_profile is not None:
            current_levels = (profile["val"], profile["poc"], profile["vah"])
            previous_levels = (
                previous_completed_profile["val"],
                previous_completed_profile["poc"],
                previous_completed_profile["vah"],
            )
            if all(current > previous for current, previous in zip(current_levels, previous_levels)):
                value_step = "VALUE STEPPED UP"
            elif all(current < previous for current, previous in zip(current_levels, previous_levels)):
                value_step = "VALUE STEPPED DOWN"
            else:
                value_step = "OVERLAPPING / INSIDE"

        result.append({
            "session": label,
            "candles": len(selected),
            "open": selected[0]["open"] if selected else None,
            "high": max((bar["high"] for bar in selected), default=None),
            "low": min((bar["low"] for bar in selected), default=None),
            "close": selected[-1]["close"] if selected else None,
            "val": profile["val"] if profile else None,
            "poc": profile["poc"] if profile else None,
            "vah": profile["vah"] if profile else None,
            "value_step": value_step,
        })

        window_end = datetime.combine(
            session_date, datetime.min.time(), tzinfo=ist
        ) + timedelta(minutes=15 + 30 * (last_bracket - 1) + (15 if last_bracket == 13 else 30))
        if now >= window_end and profile is not None and len(selected) == (last_bracket - first_bracket + 1):
            previous_completed_profile = profile

    return result


def load_nifty_overview():
    from amt_engine.nifty_v17 import fetch_yahoo, aggregate_session, calculate_profile
    from zoneinfo import ZoneInfo
    now = datetime.now(timezone.utc)
    local_now = now.astimezone(ZoneInfo("Asia/Kolkata"))
    frame = fetch_yahoo("5d", local_now)
    day = local_now.date()
    current_rows = frame[frame["session_date"] == day]
    bars, diagnostics = aggregate_session(frame, day)
    prefix = []
    for bar in bars:
        if bar["bracket"] != len(prefix) + 1:
            break
        prefix.append(bar)
    developing = calculate_profile(prefix) if prefix else None
    latest = frame.iloc[-1] if not frame.empty else None
    yahoo_close = None if latest is None else float(latest["close"])
    yahoo_timestamp = None if latest is None else latest["timestamp"].to_pydatetime()
    with _connect("SOURCE_DATABASE_URL", EXPECTED_SOURCE_HOST) as source_conn:
        with source_conn.cursor() as source_cur:
            source_cur.execute("""SELECT snapshot_ts,spot_price
                                  FROM options_oi.nifty_chain_snapshots
                                  WHERE spot_price IS NOT NULL
                                  ORDER BY snapshot_ts DESC LIMIT 1""")
            nse_spot_row = source_cur.fetchone()
    canonical_cmp = _choose_nifty_canonical_cmp(
        yahoo_close, yahoo_timestamp,
        nse_spot_row["spot_price"] if nse_spot_row else None,
        nse_spot_row["snapshot_ts"] if nse_spot_row else None,
        now,
    )
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("""SELECT session_date,vah,poc,val,session_high,session_low,session_close,
                                  close_location,value_migration,range_structure,profile_sha256
                           FROM amt_nifty_v17.sessions ORDER BY session_date DESC LIMIT 1""")
            prior = cur.fetchone()
    current_range = None if current_rows.empty else {
        "high":float(current_rows["high"].max()),"low":float(current_rows["low"].min())}
    prior_range = None if prior is None else {
        "high":float(prior["session_high"]),"low":float(prior["session_low"])}
    nifty_live_swing = {"label":"Unavailable","current_range":None,"prior_range":prior_range,
                        "prior_structure_status":build_prior_structure_status(
                            prior.get("range_structure") if prior else None, None, None,
                            prior_range["high"] if prior_range else None,
                            prior_range["low"] if prior_range else None,
                            float(prior["vah"]) if prior and prior.get("vah") is not None else None,
                            float(prior["val"]) if prior and prior.get("val") is not None else None)}
    if current_range and prior_range:
        nifty_live_swing = {
            "label": classify_live_range(current_range["high"], current_range["low"],
                                          prior_range["high"], prior_range["low"]),
            "current_range": current_range, "prior_range": prior_range,
            "prior_structure_status": build_prior_structure_status(
                prior.get("range_structure") if prior else None,
                current_range["high"], current_range["low"],
                prior_range["high"], prior_range["low"],
                float(prior["vah"]) if prior and prior.get("vah") is not None else None,
                float(prior["val"]) if prior and prior.get("val") is not None else None)}
    nifty_ladder = _build_value_ladder_model(
        "NIFTY 50 SPOT",
        canonical_cmp["close"],
        {"vah": prior.get("vah") if prior else None,
         "poc": prior.get("poc") if prior else None,
         "val": prior.get("val") if prior else None},
        {"vah": developing.get("vah") if developing else None,
         "poc": developing.get("poc") if developing else None,
         "val": developing.get("val") if developing else None},
        len(prefix),
    )
    nifty_ladder["atr20"] = _calculate_atr20(
        frame.to_dict("records"), canonical_cmp["close"], 15, now,
    )
    nifty_30m_history=[]
    for session_day in sorted(frame["session_date"].dropna().unique()):
        day_bars,_=aggregate_session(frame,session_day)
        for bar in day_bars:
            if bar["bracket"] == 13:
                continue  # final 15-minute NSE close bracket is not a completed 30m bar
            bar_start=datetime.fromisoformat(bar["start"]).replace(tzinfo=ZoneInfo("Asia/Kolkata"))
            if bar_start+timedelta(minutes=30) <= local_now:
                nifty_30m_history.append({"open":bar["open"],"high":bar["high"],
                                          "low":bar["low"],"close":bar["close"]})
    nifty_slope=_market_slope_context(nifty_30m_history)
    nifty_progression=_calculate_nifty_intraday_value_progression(
        bars, day, local_now, calculate_profile
    )
    nifty_step=nifty_progression[-1].get("value_step") if nifty_progression else None
    nifty_oi_flow={"status":"UNAVAILABLE","delta_30m":None,"delta_session":None,
                   "classification":"UNAVAILABLE",
                   "reason":"NIFTY 50 Spot feed has no aligned Futures OI series"}
    return _json({"value_ladder":nifty_ladder,"as_of_utc":now,"latest_price":None if canonical_cmp["close"] is None else {
        **canonical_cmp},
        "prior":prior,"developing":None if developing is None else {
        "dvah":developing["vah"],"dpoc":developing["poc"],"dval":developing["val"],"status":"READY"},
        "progress":f"{len(prefix)}/13","diagnostics":diagnostics,
        "current_range":current_range,"prior_range":prior_range,
        "intraday_value_progression":nifty_progression,
        "slope_context":nifty_slope,"subsession_value_step":nifty_step,
        "futures_oi_flow":nifty_oi_flow,
        "live_intraday_swing":nifty_live_swing})




def _xaut_profile(rows, start, end, row_size=1.0):
    """Small-granularity descriptive 70% TPO profile for XAUT 30m candles."""
    from math import ceil
    selected=[r for r in rows if start <= r["candle_time"] < end and
              r["candle_time"]+timedelta(minutes=30) <= datetime.now(timezone.utc)]
    counts={}
    for row in selected:
        try: low,high=float(row["low_value"]),float(row["high_value"])
        except (TypeError,ValueError): continue
        if not (0 < low <= high): continue
        lo=int(low//row_size); hi=int(high//row_size)
        for idx in range(lo,hi+1): counts[idx]=counts.get(idx,0)+1
    if not counts:return {"vah":None,"poc":None,"val":None,"candles":len(selected)}
    lo,hi=min(counts),max(counts); total=sum(counts.values()); target=ceil(total*.70)
    poc=min(k for k,v in counts.items() if v==max(counts.values()))
    left=right=poc; covered=counts[poc]
    while covered<target and (left>lo or right<hi):
        lv=counts.get(left-1,0); rv=counts.get(right+1,0)
        if left==lo: choose_left=False
        elif right==hi: choose_left=True
        else: choose_left=lv>=rv
        if choose_left:left-=1;covered+=lv
        else:right+=1;covered+=rv
    return {"vah":(right+1)*row_size,"poc":(poc+.5)*row_size,
            "val":left*row_size,"candles":len(selected)}

def _xaut_value_step(profile, previous_completed_profile):
    """Classify XAUT sub-session value migration using the BTC/NIFTY comparison rule."""
    value_step = "INITIAL"
    if (
        profile is not None and previous_completed_profile is not None
        and all(profile.get(key) is not None for key in ("val", "poc", "vah"))
        and all(previous_completed_profile.get(key) is not None for key in ("val", "poc", "vah"))
    ):
        current_levels = (profile["val"], profile["poc"], profile["vah"])
        previous_levels = (
            previous_completed_profile["val"],
            previous_completed_profile["poc"],
            previous_completed_profile["vah"],
        )
        if all(current > previous for current, previous in zip(current_levels, previous_levels)):
            value_step = "VALUE STEPPED UP"
        elif all(current < previous for current, previous in zip(current_levels, previous_levels)):
            value_step = "VALUE STEPPED DOWN"
        else:
            value_step = "OVERLAPPING / INSIDE"
    return value_step


def load_xaut_overview():
    now=datetime.now(timezone.utc); today=now.replace(hour=0,minute=0,second=0,microsecond=0)
    with _connect("SOURCE_DATABASE_URL", EXPECTED_SOURCE_HOST) as conn:
      with conn.cursor() as cur:
        cur.execute("""SELECT candle_time,open_value,high_value,low_value,close_value,volume
          FROM research.delta_candles WHERE source='delta_india' AND resolution='30m'
          AND series_type='PRICE' AND symbol='XAUTUSD'
          AND candle_time >= %s ORDER BY candle_time""",(today-timedelta(days=3),))
        prices=[dict(r) for r in cur.fetchall()]
        cur.execute("""SELECT candle_time,open_value,close_value FROM research.delta_candles
          WHERE source='delta_india' AND resolution='30m' AND series_type='OI'
          AND symbol='OI:XAUTUSD' AND candle_time >= %s AND candle_time + interval '30 minutes' <= %s
          ORDER BY candle_time""",(today,now))
        oi=cur.fetchall()
    prior=_xaut_profile(prices,today-timedelta(days=1),today)
    developing=_xaut_profile(prices,today,now+timedelta(minutes=30))
    latest=prices[-1] if prices else None
    cmp=float(latest["close_value"]) if latest and latest["close_value"] is not None else None
    ladder=_build_value_ladder_model("XAUTUSD",cmp,prior,developing,developing["candles"],plot_height=320)
    ladder["atr20"]=_calculate_atr20(prices,cmp,30,now)
    xaut_slope=_market_slope_context(prices)
    xaut_oi_flow=_futures_oi_flow(oi)
    current_rows=[r for r in prices if today <= r["candle_time"] < now and r["candle_time"]+timedelta(minutes=30)<=now]
    previous_rows=[r for r in prices if today-timedelta(days=1)<=r["candle_time"]<today and r["candle_time"]+timedelta(minutes=30)<=now]
    current_range={"high":max((float(r["high_value"]) for r in current_rows if r["high_value"] is not None),default=None),
                   "low":min((float(r["low_value"]) for r in current_rows if r["low_value"] is not None),default=None)}
    prior_range={"high":max((float(r["high_value"]) for r in previous_rows if r["high_value"] is not None),default=None),
                 "low":min((float(r["low_value"]) for r in previous_rows if r["low_value"] is not None),default=None)}
    windows=[("Prior US Overnight",today-timedelta(hours=4),today),
             ("Asia",today,today+timedelta(hours=8)),
             ("Europe",today+timedelta(hours=8),today+timedelta(hours=13,minutes=30)),
             ("US Cash",today+timedelta(hours=13,minutes=30),now+timedelta(minutes=30))]
    progression=[]
    previous_completed_profile=None
    for label,start,end in windows:
        subset=[r for r in prices if start<=r["candle_time"]<end and
                r["candle_time"]+timedelta(minutes=30)<=now]
        profile=_xaut_profile(prices,start,end)
        value_step=_xaut_value_step(profile,previous_completed_profile)
        progression.append({"session":label,"candles":len(subset),
          "open":subset[0]["open_value"] if subset else None,
          "high":max((r["high_value"] for r in subset if r["high_value"] is not None),default=None),
          "low":min((r["low_value"] for r in subset if r["low_value"] is not None),default=None),
          "close":subset[-1]["close_value"] if subset else None,
          "val":profile["val"],"poc":profile["poc"],"vah":profile["vah"],
          "value_step":value_step})
        if now>=end and all(profile.get(key) is not None for key in ("val","poc","vah")):
            previous_completed_profile=profile
    latest_step=progression[-1].get("value_step") if progression else None
    return _json({"value_ladder":ladder,"latest_price":None if latest is None else {
      "close":cmp,"timestamp":latest["candle_time"]},"prior":prior,"developing":developing,
      "current_range":current_range,"prior_range":prior_range,
      "subsession_value_progression":progression,"subsession_value_step":latest_step,
      "slope_context":xaut_slope,"futures_oi_flow":xaut_oi_flow,
      "futures_oi":{"latest":xaut_oi_flow.get("latest"),"previous":xaut_oi_flow.get("previous"),
                    "delta":xaut_oi_flow.get("delta_30m"),"delta_session":xaut_oi_flow.get("delta_session")},
      "as_of_utc":now,"row_size":1,"value_area_percent":70})

def _xaut_largest_oi(strikes, side):
    """Return the largest per-strike OI and its strike for one XAUT option side."""
    import math

    oi_key = f"{side}_oi"
    candidates = []
    for strike, row in (strikes or {}).items():
        try:
            strike_value = float(strike)
            oi_value = float(row.get(oi_key) or 0)
        except (TypeError, ValueError):
            continue
        if math.isfinite(strike_value) and math.isfinite(oi_value) and oi_value >= 0:
            candidates.append((strike_value, oi_value))
    if not candidates:
        return None, None
    largest = max(candidates, key=lambda item: (item[1], -item[0]))
    return largest if largest[1] > 0 else (None, None)


def _calculate_xaut_iv_skew(calls, puts, spot):
    """Calculate bracketed XAUT 25-delta risk reversal; never substitute OTM averages."""
    import math

    def valid(rows):
        result = []
        for strike, iv, delta in rows or []:
            try:
                strike, iv = float(strike), float(iv)
                delta = float(delta) if delta is not None else None
            except (TypeError, ValueError):
                continue
            if not math.isfinite(strike) or not math.isfinite(iv) or iv < 0:
                continue
            if delta is not None and not math.isfinite(delta):
                delta = None
            result.append((strike, iv, delta))
        return result

    def interpolate_25d(rows):
        points = sorted(((abs(delta), iv) for _, iv, delta in rows
                         if delta is not None and delta != 0), key=lambda item: item[0])
        if not points:
            return None
        exact = [iv for delta, iv in points if math.isclose(delta, 0.25, abs_tol=1e-9)]
        if exact:
            return exact[0]
        lower = [(delta, iv) for delta, iv in points if delta < 0.25]
        upper = [(delta, iv) for delta, iv in points if delta > 0.25]
        if not lower or not upper:
            return None
        low_delta, low_iv = max(lower, key=lambda item: item[0])
        high_delta, high_iv = min(upper, key=lambda item: item[0])
        if high_delta <= low_delta:
            return None
        weight = (0.25 - low_delta) / (high_delta - low_delta)
        return low_iv + weight * (high_iv - low_iv)

    call_iv = interpolate_25d(valid(calls))
    put_iv = interpolate_25d(valid(puts))
    skew = (call_iv - put_iv) * 100.0 if call_iv is not None and put_iv is not None else None
    if skew is None:
        label = "IV Skew Unavailable"
        subtitle = "25Δ not bracketed on both sides · no extrapolation"
        method = "UNAVAILABLE"
        call_count = put_count = 0
    else:
        label = ("25Δ Call IV Premium" if skew > 0 else
                 "25Δ Put IV Premium" if skew < 0 else "Neutral 25Δ Skew")
        subtitle = "Interpolated IV at |Delta| = 0.25 · no extrapolation"
        method = "25_DELTA"
        call_count = put_count = 1
    return {"iv_skew": skew, "iv_skew_label": label, "iv_skew_method": method,
            "iv_skew_subtitle": subtitle, "iv_skew_call_count": call_count,
            "iv_skew_put_count": put_count}



def _build_research_preview(rows, baseline_rows, market, snapshot_ts, now=None):
    """Build in-memory RSOD and 1σ lognormal metrics from already-fetched option rows."""
    import math
    from statistics import median

    market = str(market).upper()
    now = _as_utc_datetime(now or datetime.now(timezone.utc))
    snapshot = _as_utc_datetime(snapshot_ts)
    stale = snapshot is None or (now - snapshot).total_seconds() > 45 * 60 or (snapshot - now).total_seconds() > 5 * 60
    if market == "BTCUSD":
        side_map, oi_key, iv_key, iv_scale, floor = {"CALL_OPTIONS": "CALL", "PUT_OPTIONS": "PUT"}, "oi_btc", "mark_iv", 1.0, 5.0
    elif market == "XAUTUSD":
        side_map, oi_key, iv_key, iv_scale, floor = {"C": "CALL", "P": "PUT"}, "oi_xaut", "implied_volatility", 1.0, 10.0
    else:
        side_map, oi_key, iv_key, iv_scale, floor = {"CE": "CALL", "PE": "PUT"}, "open_interest", "implied_volatility", 0.01, 500.0

    def number(value):
        try:
            result = float(value)
            return result if math.isfinite(result) else None
        except (TypeError, ValueError, OverflowError):
            return None

    def normalize(row):
        expiry = _as_utc_datetime(row.get("expiry_ts"))
        strike, oi = number(row.get("strike_price")), number(row.get(oi_key))
        side_field = "contract_type" if market == "BTCUSD" else "option_type"
        side = side_map.get(str(row.get(side_field, "")).upper())
        iv = number(row.get(iv_key))
        if iv is not None:
            iv *= iv_scale
        forward = number(row.get("synthetic_forward")) if market == "NIFTY 50 SPOT" else number(row.get("spot_price"))
        return {"expiry": expiry, "strike": strike, "oi": oi, "side": side,
                "iv": iv if iv is not None and iv > 0 else None, "forward": forward}

    current = [normalize(row) for row in (rows or [])]
    current = [item for item in current if item["expiry"] is not None and item["strike"] is not None
               and item["oi"] is not None and item["oi"] >= 0 and item["side"] in ("CALL", "PUT")]
    baseline = [normalize(row) for row in (baseline_rows or [])]
    baseline = [item for item in baseline if item["expiry"] is not None and item["strike"] is not None
                and item["oi"] is not None and item["oi"] >= 0 and item["side"] in ("CALL", "PUT")]
    baseline_times = [_as_utc_datetime(row.get("snapshot_ts")) for row in (baseline_rows or [])
                      if row.get("snapshot_ts") is not None]
    baseline_ts = max(baseline_times) if baseline_times else None
    baseline_age = snapshot - baseline_ts if snapshot is not None and baseline_ts is not None else None
    baseline_usable = baseline_age is not None and timedelta(minutes=20) <= baseline_age <= timedelta(minutes=45)

    expiries = []
    active_expiries = sorted({item["expiry"] for item in current if snapshot is not None and item["expiry"] > snapshot})[:2]
    for rank, expiry in enumerate(active_expiries, start=1):
        expiry_rows = [item for item in current if item["expiry"] == expiry]
        forwards = [item["forward"] for item in expiry_rows if item["forward"] is not None and item["forward"] > 0]
        forward = median(forwards) if forwards else None
        strikes_all = sorted({item["strike"] for item in expiry_rows})
        gaps = [right-left for left,right in zip(strikes_all,strikes_all[1:]) if right > left]
        step = median(gaps) if gaps else None
        side_ladders = {"CALL": {}, "PUT": {}}
        iv_by_side = {"CALL": {}, "PUT": {}}
        for item in expiry_rows:
            ladder = side_ladders[item["side"]]
            ladder[item["strike"]] = ladder.get(item["strike"], 0.0) + item["oi"]
            if item["iv"] is not None:
                iv_by_side[item["side"]].setdefault(item["strike"], []).append(item["iv"])

        baseline_by_key = {}
        if baseline_usable:
            for item in baseline:
                if item["expiry"] == expiry:
                    key = (item["side"], item["strike"])
                    baseline_by_key[key] = baseline_by_key.get(key, 0.0) + item["oi"]

        candidates, eligible_strikes = [], set()
        if not stale and forward is not None and step is not None and step > 0:
            for side, ladder in side_ladders.items():
                ordered = sorted(ladder)
                for index, strike in enumerate(ordered):
                    oi = ladder[strike]
                    if oi < floor or abs(strike-forward) <= 0.5*step:
                        continue
                    neighbors = [ladder[ordered[j]] for j in range(max(0,index-3),min(len(ordered),index+4))
                                 if j != index and abs(ordered[j]-forward) > 0.5*step
                                 and ladder[ordered[j]] >= floor]
                    if len(neighbors) < 3:
                        continue
                    neighbor_median = median(neighbors)
                    if neighbor_median <= 0:
                        continue
                    residual = math.log(oi)-math.log(neighbor_median)
                    quadrant = ("ITM Put (K > F)" if strike > forward else "OTM Put (K < F)") if side == "PUT" else (
                        "ITM Call (K < F)" if strike < forward else "OTM Call (K > F)")
                    prior_oi = baseline_by_key.get((side,strike)) if baseline_usable else None
                    candidates.append({"side":side,"strike":strike,"quadrant":quadrant,"oi":oi,
                        "raw":oi/neighbor_median,"residual":residual,
                        "delta_oi_30m":oi-prior_oi if prior_oi is not None else None})
                    eligible_strikes.add(strike)

        centers = {}
        for side in ("CALL","PUT"):
            residuals = [item["residual"] for item in candidates if item["side"] == side]
            center = median(residuals) if residuals else None
            mad = median([abs(value-center) for value in residuals]) if residuals else None
            centers[side] = (center,mad)
        for item in candidates:
            center,mad = centers[item["side"]]
            item["robust_z"] = ((item["residual"]-center)/(1.4826*mad)
                                if mad is not None and mad > 0 else None)
        partition_tops = {}
        for quadrant in ("ITM Put (K > F)", "OTM Put (K < F)", "ITM Call (K < F)", "OTM Call (K > F)"):
            partition_rows = [item for item in candidates if item["quadrant"] == quadrant and item["robust_z"] is not None]
            best = max(partition_rows, key=lambda item: (item["raw"], item["oi"], -item["strike"])) if partition_rows else None
            partition_tops[quadrant] = None if best is None else {
                "side": best["side"], "strike": best["strike"], "rsod_raw": best["raw"],
                "rsod_robust_z": best["robust_z"], "absolute_oi": best["oi"],
                "delta_oi_30m": best["delta_oi_30m"]}
        valid_z_candidates = [item for item in candidates if item["robust_z"] is not None]
        top = max(valid_z_candidates, key=lambda item: (item["raw"], item["oi"], -item["strike"])) if valid_z_candidates else None
        if top:
            top = {"quadrant": top["quadrant"], "side": top["side"], "strike": top["strike"],
                   "rsod_raw": top["raw"], "rsod_robust_z": top["robust_z"],
                   "absolute_oi": top["oi"], "delta_oi_30m": top["delta_oi_30m"]}
        total_strikes = len(strikes_all)
        coverage = len(eligible_strikes)/total_strikes if total_strikes else 0.0

        t_years = (expiry-snapshot).total_seconds()/(365.0*24*60*60) if snapshot is not None else None
        def interpolate_atm(points):
            strikes = sorted(points)
            if forward is None or not strikes:
                return None
            exact = [v for k in strikes if math.isclose(k,forward,rel_tol=0,abs_tol=1e-9) for v in points[k]]
            if exact:
                return median(exact)
            below,above = [k for k in strikes if k < forward],[k for k in strikes if k > forward]
            if not below or not above:
                return None
            low,high = max(below),min(above)
            low_iv,high_iv = median(points[low]),median(points[high])
            return low_iv+(forward-low)/(high-low)*(high_iv-low_iv)
        side_ivs = [v for v in (interpolate_atm(iv_by_side["CALL"]),interpolate_atm(iv_by_side["PUT"])) if v is not None]
        atm_iv = median(side_ivs) if side_ivs else None
        hygiene = ("STALE QUOTE" if stale else
                   "INSUFFICIENT ATM STRIKES" if forward is None or step is None or len(
                       {k for side in iv_by_side.values() for k in side}) < 2
                       or atm_iv is None or t_years is None or t_years <= 0 else
                   "MARK IV · NO BID/ASK STORED")
        lower=upper=move_pct=lower_strike=upper_strike=None
        if hygiene == "MARK IV · NO BID/ASK STORED":
            move=atm_iv*math.sqrt(t_years)
            lower,upper=forward*math.exp(-move),forward*math.exp(move)
            move_pct=(math.exp(move)-1.0)*100.0
            lower_strike=min(strikes_all,key=lambda k:abs(k-lower)) if strikes_all else None
            upper_strike=min(strikes_all,key=lambda k:abs(k-upper)) if strikes_all else None
        dte_days = (expiry - snapshot).total_seconds() / 86400.0 if snapshot is not None else None
        expiry_name = "Front" if rank == 1 else "Next"
        expiry_label = f"{expiry_name} · {dte_days:.2f} DTE" if dte_days is not None else f"{expiry_name} · DTE unavailable"
        expiries.append({"expiry_rank":rank,"expiry_label":expiry_label,"dte_days":dte_days,
            "expiry_ts":expiry,"forward":forward,"time_to_expiry_years":t_years,"atm_iv":atm_iv,
            "hygiene":hygiene,"lower_bound":lower,"upper_bound":upper,"move_pct":move_pct,
            "nearest_lower_strike":lower_strike,"nearest_upper_strike":upper_strike,"rsod_top":top,"rsod_partitions":partition_tops,
            "rsod_coverage":{"eligible_strikes":len(eligible_strikes),"total_strikes":total_strikes,
                             "fraction":coverage},
            "rsod_status":"STALE SNAPSHOT" if stale else "READY" if top else "N/A",
            "baseline_delta_status":"AVAILABLE" if baseline_usable else "UNAVAILABLE"})
    return {"status":"STALE SNAPSHOT" if stale else "READY" if expiries else "UNAVAILABLE",
        "snapshot_ts":snapshot,"snapshot_age_minutes":(now-snapshot).total_seconds()/60 if snapshot else None,
        "market":market,"expiries":expiries,
        "method":"RSOD_RAW + LOG_OI_MAD_Z + LIQUIDITY_FLOOR; 1σ LOGNORMAL · k=1",
        "observation_only":True}

def load_xaut_options_context():
    with _connect("SOURCE_DATABASE_URL", EXPECTED_SOURCE_HOST) as conn:
      with conn.cursor() as cur:
        cur.execute("""WITH latest AS (SELECT max(snapshot_ts) ts FROM options_oi.xaut_chain_snapshots),
          prev AS (SELECT max(snapshot_ts) ts FROM options_oi.xaut_chain_snapshots,latest
                   WHERE snapshot_ts < latest.ts AND snapshot_ts >= latest.ts-interval '45 minutes')
          SELECT 'current' label,s.* FROM options_oi.xaut_chain_snapshots s,latest
            WHERE s.snapshot_ts=latest.ts
          UNION ALL
          SELECT 'previous' label,s.* FROM options_oi.xaut_chain_snapshots s,prev
            WHERE s.snapshot_ts=prev.ts""")
        rows=[dict(r) for r in cur.fetchall()]
    current=[r for r in rows if r["label"]=="current"]
    previous_rows=[r for r in rows if r["label"]=="previous"]
    previous={(r["product_id"]):r for r in previous_rows}
    if not current:return {"status":"UNAVAILABLE","reason":"No XAUT option-chain snapshots","expiries":[],"strikes":[]}
    snapshot=current[0]["snapshot_ts"]; spot=float(current[0]["spot_price"])
    grouped={}
    for r in current:
        expiry=r["expiry_ts"]
        if expiry<=snapshot:continue
        g=grouped.setdefault(expiry,{"expiry_date":r["expiry_date"],"calls":[],"puts":[],"iv_calls":[],"iv_puts":[],"strikes":{}})
        side=r["option_type"]; strike=float(r["strike_price"]); oi=float(r["oi_xaut"] or 0)
        gamma=float(r["gamma"] or 0); iv=float(r["implied_volatility"]) if r["implied_volatility"] is not None else None
        delta=float(r["delta"]) if r.get("delta") is not None else None
        change=oi-float(previous.get(r["product_id"],{}).get("oi_xaut") or 0) if r["product_id"] in previous else None
        g["calls" if side=="C" else "puts"].append((strike,oi,iv,gamma))
        if iv is not None and iv >= 0:
            g["iv_calls" if side=="C" else "iv_puts"].append((strike,iv,delta))
        st=g["strikes"].setdefault(strike,{"strike_price":strike,"call_oi":0.0,"put_oi":0.0,
            "call_change":None,"put_change":None,"call_gex":0.0,"put_gex":0.0})
        st["call_oi" if side=="C" else "put_oi"]+=oi
        st["call_gex" if side=="C" else "put_gex"]+=gamma*oi*spot*spot
        if change is not None:st["call_change" if side=="C" else "put_change"]=change
    expiries=[]
    for expiry_rank,(expiry,g) in enumerate(sorted(grouped.items())[:2],start=1):
        calls,puts=g["calls"],g["puts"]; ct=sum(x[1] for x in calls);pt=sum(x[1] for x in puts)
        strikes=sorted(g["strikes"])
        payouts={k:sum(max(k-s,0)*v for s,v,_,_ in calls)+sum(max(s-k,0)*v for s,v,_,_ in puts) for k in strikes}
        cg={k:v["call_gex"] for k,v in g["strikes"].items()}; pg={k:v["put_gex"] for k,v in g["strikes"].items()}
        cwall=max(cg,key=cg.get) if cg and max(cg.values())>0 else None
        pwall=max(pg,key=pg.get) if pg and max(pg.values())>0 else None
        def wall_rows(gex,side):
            change_key=side+"_change"
            oi_key=side+"_oi"
            result=[]
            for strike,exposure in sorted(gex.items(),key=lambda item:(-item[1],item[0]))[:2]:
                change=g["strikes"][strike][change_key]
                result.append({"strike_price":strike,"gex":exposure,"oi":g["strikes"][strike][oi_key],
                    "change_in_oi_30m":change,
                    "status":"UNAVAILABLE" if change is None else ("HOLDING" if change>=0 else "REDUCING")})
            return result
        skew = _calculate_xaut_iv_skew(g["iv_calls"],g["iv_puts"],spot)
        largest_call_strike,largest_call_oi=_xaut_largest_oi(g["strikes"],"call")
        largest_put_strike,largest_put_oi=_xaut_largest_oi(g["strikes"],"put")
        expiries.append({"expiry_rank":expiry_rank,"expiry_date":g["expiry_date"],"expiry_ts":expiry,
          "call_oi":ct,"put_oi":pt,"pcr":pt/ct if ct else None,
          "max_pain":min(payouts,key=payouts.get) if payouts else None,
          "max_pain_label":"Expiry Reference / OI-Derived Estimate",
          "call_gex_wall":cwall,"put_gex_wall":pwall,
          "call_gex_walls":wall_rows(cg,"call"),"put_gex_walls":wall_rows(pg,"put"),
          "largest_call_strike":largest_call_strike,"largest_call_oi":largest_call_oi,
          "largest_put_strike":largest_put_strike,"largest_put_oi":largest_put_oi,**skew})
    front=expiries[0] if expiries else {}
    next_expiry_skew = None
    ordered_expiry_groups = sorted(grouped.items())
    if len(ordered_expiry_groups) > 1:
        next_expiry_ts, next_expiry_group = ordered_expiry_groups[1]
        # Use the same 25Δ interpolation helper directly on the fetched next-expiry rows.
        next_expiry_skew = {
            "expiry_rank": 2,
            "expiry_date": next_expiry_group["expiry_date"],
            "expiry_ts": next_expiry_ts,
            **_calculate_xaut_iv_skew(
                next_expiry_group["iv_calls"], next_expiry_group["iv_puts"], spot
            ),
        }
    return _json({"status":"READY","snapshot_ts":snapshot,"spot_price":spot,"expiries":expiries[:2],
      "next_expiry_skew":next_expiry_skew,
      "research_preview":_build_research_preview(current,previous_rows,"XAUTUSD",snapshot),
      "strikes":[{"expiry_date":r["expiry_date"],**v} for r in current
        for v in []] if False else [
          {"expiry_date":g["expiry_date"],**v}
          for expiry,g in sorted(grouped.items()) for _,v in sorted(g["strikes"].items())],
      "metrics":front,"contract_value_xaut":0.001})

@app.get("/api/xaut-overview")
def xaut_overview(_username: str = Depends(require_dashboard_auth)):
    try:return _cached_json("xaut",load_xaut_overview)
    except Exception as exc:raise HTTPException(status_code=503,detail=f"XAUT data unavailable: {type(exc).__name__}") from exc

@app.get("/api/xaut-options")
def xaut_options_overview(_username: str = Depends(require_dashboard_auth)):
    try:return _cached_json("xaut_options",load_xaut_options_context)
    except Exception as exc:raise HTTPException(status_code=503,detail=f"XAUT options unavailable: {type(exc).__name__}") from exc


@app.get("/api/nifty-overview")
def nifty_overview(_username: str = Depends(require_dashboard_auth)):
    try:
        return _cached_json("nifty", load_nifty_overview)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Nifty data unavailable: {type(exc).__name__}") from exc

def _build_nifty_next_expiry_summary(rows, snapshot_ts):
    """Summarize the second-nearest active expiry from one already-loaded chain snapshot."""
    import math
    if snapshot_ts is None:
        return None
    if snapshot_ts.tzinfo is None:
        snapshot_ts = snapshot_ts.replace(tzinfo=timezone.utc)
    snapshot_ts = snapshot_ts.astimezone(timezone.utc)
    expiries = {}
    for row in rows or []:
        expiry_ts = row.get("expiry_ts")
        if expiry_ts is None:
            continue
        if expiry_ts.tzinfo is None:
            expiry_ts = expiry_ts.replace(tzinfo=timezone.utc)
        expiry_ts = expiry_ts.astimezone(timezone.utc)
        if expiry_ts <= snapshot_ts:
            continue
        group = expiries.setdefault(expiry_ts, {
            "expiry_date": row.get("expiry_date"), "total_call_oi": 0.0,
            "total_put_oi": 0.0, "calls": [], "puts": [],
        })
        try:
            oi, strike = float(row.get("open_interest")), float(row.get("strike_price"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(oi) or not math.isfinite(strike) or oi < 0:
            continue
        if row.get("option_type") == "CE":
            group["total_call_oi"] += oi
            group["calls"].append((strike, oi))
        elif row.get("option_type") == "PE":
            group["total_put_oi"] += oi
            group["puts"].append((strike, oi))
    ordered = sorted(expiries.items())
    if len(ordered) < 2:
        return None
    _, selected = ordered[1]
    calls, puts = selected["calls"], selected["puts"]
    call_wall = max(calls, key=lambda item: (item[1], -item[0])) if calls else (None, None)
    put_wall = max(puts, key=lambda item: (item[1], -item[0])) if puts else (None, None)
    call_total, put_total = selected["total_call_oi"], selected["total_put_oi"]
    return {
        "expiry_date": selected["expiry_date"], "total_call_oi": call_total,
        "total_put_oi": put_total, "pcr": put_total / call_total if call_total else None,
        "largest_call_strike": call_wall[0], "largest_call_oi": call_wall[1],
        "largest_put_strike": put_wall[0], "largest_put_oi": put_wall[1],
    }


def load_nifty_options_context():
    from options_oi.nifty_context import build_nifty_context
    with _connect("SOURCE_DATABASE_URL", EXPECTED_SOURCE_HOST) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                WITH latest AS (SELECT max(snapshot_ts) AS ts FROM options_oi.nifty_chain_snapshots),
                anchors AS (
                    SELECT 'current'::text AS label, ts FROM latest
                    UNION ALL SELECT '30m', (SELECT max(snapshot_ts)
                        FROM options_oi.nifty_chain_snapshots, latest
                        WHERE snapshot_ts >= latest.ts - interval '45 minutes'
                          AND snapshot_ts <= latest.ts - interval '20 minutes')
                    UNION ALL SELECT 'session_open', (SELECT min(snapshot_ts)
                        FROM options_oi.nifty_chain_snapshots, latest
                        WHERE (snapshot_ts AT TIME ZONE 'Asia/Kolkata')::date =
                              (latest.ts AT TIME ZONE 'Asia/Kolkata')::date)
                )
                SELECT a.label,s.snapshot_ts,s.expiry_date,s.strike_price,s.option_type,
                       s.open_interest,s.change_in_oi,s.implied_volatility,s.last_price,
                       s.total_traded_volume,s.spot_price,s.expiry_ts,
                       s.synthetic_forward,s.synthetic_forward_mad,s.synthetic_forward_pair_count,
                       s.synthetic_delta,s.synthetic_gamma,s.discount_factor,
                       s.time_to_expiry_years,s.greeks_method
                FROM anchors a LEFT JOIN options_oi.nifty_chain_snapshots s
                  ON s.snapshot_ts=a.ts
                WHERE a.ts IS NOT NULL ORDER BY a.label,s.expiry_ts,s.strike_price
            """)
            fetched=cur.fetchall()
    grouped={"current":[],"30m":[],"session_open":[]}
    for row in fetched:
        if row["snapshot_ts"] is not None: grouped[row["label"]].append(dict(row))
    current=grouped["current"]
    if not current:
        return {"status":"UNAVAILABLE","reason":"No NIFTY options snapshots yet",
                "snapshot_ts":None,"spot_price":None,"metrics":{},"strikes":[],"changes":[],"next_expiry":None}
    result=build_nifty_context(current,current[0]["spot_price"],current[0]["snapshot_ts"],
                               {k:grouped[k] for k in ("30m","session_open")})
    result["baseline_status"]={k:bool(grouped[k]) for k in ("30m","session_open")}
    result["next_expiry"] = _build_nifty_next_expiry_summary(current, current[0]["snapshot_ts"])
    result["research_preview"] = _build_research_preview(current, grouped["30m"], "NIFTY 50 SPOT", current[0]["snapshot_ts"])
    return _json(result)


@app.get("/api/nifty-options")
@app.get("/api/nifty-options-oi")
def nifty_options_overview(_username: str = Depends(require_dashboard_auth)):
    try:
        return _cached_json("nifty_options",load_nifty_options_context)
    except Exception as exc:
        raise HTTPException(status_code=503,detail=f"NIFTY options unavailable: {type(exc).__name__}") from exc

def _expiry_dte_days(expiry_ts, snapshot_ts):
    """Return fractional days to the exact UTC settlement instant; expired means None."""
    expiry = _as_utc_datetime(expiry_ts)
    snapshot = _as_utc_datetime(snapshot_ts)
    if expiry is None or snapshot is None or expiry <= snapshot:
        return None
    return (expiry - snapshot).total_seconds() / 86400.0


def _build_options_strike_context(rows, spot_price, snapshot_ts, baseline_rows=None, now=None):
    """Build read-only front-expiry options metrics from the existing chain snapshot."""
    import math

    def num(value):
        try:
            value = float(value)
            return value if math.isfinite(value) else None
        except (TypeError, ValueError):
            return None

    spot = num(spot_price)
    unavailable = {
        "status": "UNAVAILABLE", "expiry_code": None, "spot_price": spot,
        "max_pain": None, "local_pcr": None, "call_gex_wall": None,
        "put_gex_wall": None, "iv_skew": None, "call_gex_walls": [], "put_gex_walls": [], "strikes": [],
        "window_scope": "ATM ±18 (37-strike)", "snapshot_quality": None,
    }
    if spot is None or spot <= 0 or snapshot_ts is None:
        return unavailable
    snapshot_ts = snapshot_ts.astimezone(timezone.utc)
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    active = []
    for row in rows or []:
        expiry_ts = row.get("expiry_ts")
        if expiry_ts is None:
            continue
        if expiry_ts.tzinfo is None:
            expiry_ts = expiry_ts.replace(tzinfo=timezone.utc)
        expiry_ts = expiry_ts.astimezone(timezone.utc)
        if expiry_ts > snapshot_ts:
            active.append((expiry_ts, row))
    if not active:
        return unavailable
    front_ts = min(item[0] for item in active)
    selected = []
    for expiry_ts, row in active:
        if expiry_ts != front_ts:
            continue
        strike, oi = num(row.get("strike_price")), num(row.get("oi_btc"))
        kind = row.get("contract_type")
        if strike is None or oi is None or strike <= 0 or oi < 0:
            continue
        if kind not in ("call_options", "put_options"):
            continue
        selected.append((row, strike, oi, kind))
    if not selected:
        return unavailable

    expiry_value = next((r.get("expiry_date") for r, _, _, _ in selected if r.get("expiry_date") is not None), None)
    expiry_code = expiry_value.strftime("%d%m%y") if isinstance(expiry_value, (date, datetime)) else front_ts.strftime("%d%m%y")
    by_strike = {}
    call_total = put_total = 0.0
    call_gex, put_gex = {}, {}
    iv_by_side = {"call_options": [], "put_options": []}
    oi_valid_contracts = len(selected)
    gamma_valid_contracts = 0
    greek_valid_contracts = 0
    previous_by_product = {
        int(row["product_id"]): row for row in (baseline_rows or [])
        if row.get("product_id") is not None
    }
    for row, strike, oi, kind in selected:
        item = by_strike.setdefault(strike, {
            "strike_price": strike, "call_oi_btc": 0.0, "put_oi_btc": 0.0,
            "call_gex": 0.0, "put_gex": 0.0,
            "call_change_btc": None, "put_change_btc": None,
        })
        gamma, iv, delta = num(row.get("gamma")), num(row.get("mark_iv")), num(row.get("delta"))
        if gamma is not None and gamma >= 0:
            gamma_valid_contracts += 1
        if gamma is not None and gamma >= 0 and delta is not None:
            greek_valid_contracts += 1
        exposure = gamma * oi * spot * spot if gamma is not None and gamma >= 0 else None
        prior = previous_by_product.get(int(row["product_id"])) if row.get("product_id") is not None else None
        oi_change = None if prior is None else oi - float(prior.get("oi_btc") or 0)
        if kind == "call_options":
            item["call_oi_btc"] += oi
            call_total += oi
            if oi_change is not None:
                item["call_change_btc"] = (item["call_change_btc"] or 0.0) + oi_change
            if exposure is not None:
                item["call_gex"] += exposure
                call_gex[strike] = call_gex.get(strike, 0.0) + exposure
        else:
            item["put_oi_btc"] += oi
            put_total += oi
            if oi_change is not None:
                item["put_change_btc"] = (item["put_change_btc"] or 0.0) + oi_change
            if exposure is not None:
                item["put_gex"] += exposure
                put_gex[strike] = put_gex.get(strike, 0.0) + exposure
        if iv is not None and iv >= 0:
            iv_by_side[kind].append((strike, iv, delta))

    candidate_strikes = sorted(by_strike)
    expected_strikes = len(candidate_strikes)
    call_coverage = len({strike for strike, item in by_strike.items() if item["call_oi_btc"] >= 0 and any(
        row_strike == strike and kind == "call_options" for _, row_strike, _, kind in selected
    )})
    put_coverage = len({strike for strike, item in by_strike.items() if item["put_oi_btc"] >= 0 and any(
        row_strike == strike and kind == "put_options" for _, row_strike, _, kind in selected
    )})
    snapshot_quality = {
        "snapshot_ts": snapshot_ts,
        "freshness_seconds": max(0.0, (now - snapshot_ts).total_seconds()),
        "call_strikes_received": call_coverage,
        "call_strikes_expected": expected_strikes,
        "put_strikes_received": put_coverage,
        "put_strikes_expected": expected_strikes,
        "coverage_basis": "distinct OI-valid strikes observed in the selected front-expiry ATM ±18 window",
        "oi_valid_contracts": oi_valid_contracts,
        "iv_valid_contracts": sum(len(values) for values in iv_by_side.values()),
        "greek_valid_contracts": greek_valid_contracts,
        "gamma_valid_contracts": gamma_valid_contracts,
        "completeness": "READY" if expected_strikes > 0 and call_coverage == expected_strikes and put_coverage == expected_strikes else "PARTIAL",
    }
    payouts = {}
    for settlement in candidate_strikes:
        payouts[settlement] = sum(
            (max(settlement - strike, 0.0) if kind == "call_options" else max(strike - settlement, 0.0)) * oi
            for _, strike, oi, kind in selected
        )
    max_pain = min(candidate_strikes, key=lambda strike: (payouts[strike], strike))

    # Prefer a standardized 25-delta risk reversal. Interpolate mark_iv in
    # absolute-delta space and never extrapolate beyond the observed chain.
    def interpolate_25d(side_rows):
        valid = sorted(
            ((abs(delta), iv) for _, iv, delta in side_rows
             if delta is not None and iv is not None and delta != 0 and iv >= 0),
            key=lambda item: item[0],
        )
        if not valid:
            return None
        exact = [iv for delta, iv in valid if math.isclose(delta, 0.25, abs_tol=1e-9)]
        if exact:
            return exact[0]
        lower = [(delta, iv) for delta, iv in valid if delta < 0.25]
        upper = [(delta, iv) for delta, iv in valid if delta > 0.25]
        if not lower or not upper:
            return None
        low_delta, low_iv = max(lower, key=lambda item: item[0])
        high_delta, high_iv = min(upper, key=lambda item: item[0])
        if high_delta == low_delta:
            return None
        weight = (0.25 - low_delta) / (high_delta - low_delta)
        return low_iv + weight * (high_iv - low_iv)

    call_25d = interpolate_25d(iv_by_side["call_options"])
    put_25d = interpolate_25d(iv_by_side["put_options"])
    skew_method = "25_DELTA" if call_25d is not None and put_25d is not None else "UNAVAILABLE"

    def vol_points(value):
        return value * 100.0 if value is not None and abs(value) <= 5 else value

    call_vol = vol_points(call_25d)
    put_vol = vol_points(put_25d)
    skew = call_vol - put_vol if call_vol is not None and put_vol is not None else None
    if skew is None:
        skew_label = "IV Skew Unavailable"
    else:
        skew_label = ("25Δ Call IV Premium" if skew > 0 else "25Δ Put IV Premium" if skew < 0 else
                      "Neutral 25Δ Skew")

    def top_walls(gex_by_strike, side):
        oi_key = "call_oi_btc" if side == "call" else "put_oi_btc"
        change_key = "call_change_btc" if side == "call" else "put_change_btc"
        walls = []
        for strike, exposure in sorted(gex_by_strike.items(), key=lambda item: (-item[1], item[0]))[:2]:
            item = by_strike[strike]
            change = item[change_key]
            walls.append({"strike_price": strike, "gex": exposure, "oi_btc": item[oi_key],
                          "change_in_oi_30m": change,
                          "status": "UNAVAILABLE" if change is None else ("HOLDING" if change >= 0 else "REDUCING")})
        return walls

    return {
        "status": "READY", "expiry_code": expiry_code, "spot_price": spot,
        "max_pain": max_pain, "max_pain_label": "Local-window Max Pain (ATM ±18)",
        "window_scope": "ATM ±18 (37-strike)", "snapshot_quality": snapshot_quality,
        "local_pcr": put_total / call_total if call_total else None,
        "call_gex_wall": max(call_gex, key=lambda k: (call_gex[k], -k)) if call_gex else None,
        "put_gex_wall": max(put_gex, key=lambda k: (put_gex[k], -k)) if put_gex else None,
        "call_gex_walls": top_walls(call_gex, "call"),
        "put_gex_walls": top_walls(put_gex, "put"),
        "iv_skew": skew, "iv_skew_label": skew_label, "iv_skew_method": skew_method,
        "rr25_status": "READY" if skew is not None and skew_method == "25_DELTA" else "UNAVAILABLE",
        "strikes": [by_strike[k] for k in sorted(by_strike, reverse=True)],
    }


def _build_significant_strike_oi_changes(current_rows, baselines, threshold_btc=1.0):
    """Use a valid paired 30m baseline even when no move reaches the display threshold."""
    def utc(value):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    current = list(current_rows or [])
    expiry_values = [utc(row.get("expiry_ts")) for row in current if row.get("expiry_ts") is not None]
    if not expiry_values:
        return {"baseline": "session_open", "baseline_interval": "session_open",
                "paired_contract_count": 0, "changes": [], "no_significant_change": True}
    front_expiry = min(expiry_values)
    front_rows = [row for row in current if utc(row.get("expiry_ts")) == front_expiry]

    def compare(baseline_name):
        previous_by_product = {
            int(row["product_id"]): row
            for row in ((baselines or {}).get(baseline_name) or [])
            if row.get("product_id") is not None
            and utc(row.get("expiry_ts")) == front_expiry
            and row.get("oi_btc") is not None
        }
        totals = {}
        paired = 0
        for row in front_rows:
            if row.get("product_id") is None or row.get("oi_btc") is None:
                continue
            previous = previous_by_product.get(int(row["product_id"]))
            if previous is None:
                continue
            try:
                change = float(row["oi_btc"]) - float(previous["oi_btc"])
                strike = float(row["strike_price"])
            except (TypeError, ValueError, KeyError):
                continue
            paired += 1
            key = (str(row.get("contract_type")), strike)
            totals[key] = totals.get(key, 0.0) + change
        changes = [
            {"contract_type": kind, "strike_price": strike, "change_btc": change}
            for (kind, strike), change in sorted(totals.items())
            if abs(change) >= threshold_btc
        ]
        return paired, changes

    paired_30m, changes_30m = compare("30m")
    if paired_30m > 0:
        baseline, paired, changes = "~30m", paired_30m, changes_30m
    else:
        paired, changes = compare("session_open")
        baseline = "session_open"
    return {
        "baseline": baseline,
        "baseline_interval": baseline,
        "paired_contract_count": paired,
        "changes": changes,
        "no_significant_change": not bool(changes),
    }


def _render_open_interest_by_strike_chart(context, oi_changes=None, baseline_label="session_open", baseline_paired_count=0, no_significant_change=False):
    """Render a responsive SVG of front-expiry Call/Put OI with a precise CMP line."""
    import html
    import math

    context = context or {}
    rows = context.get("strikes") or []
    spot = context.get("spot_price")
    try:
        spot = float(spot)
        if not math.isfinite(spot):
            spot = None
    except (TypeError, ValueError):
        spot = None
    if context.get("status") != "READY" or not rows or spot is None:
        return '<div class="oi-chart-empty">Open interest by strike unavailable · N/A</div>'
    change_map = {
        (item["contract_type"], float(item["strike_price"])): float(item["change_btc"])
        for item in (oi_changes or [])
    }
    data = []
    for row in rows:
        try:
            data.append((float(row["strike_price"]), max(0.0, float(row.get("call_oi_btc") or 0)),
                         max(0.0, float(row.get("put_oi_btc") or 0))))
        except (KeyError, TypeError, ValueError):
            continue
    data.sort(key=lambda x: x[0], reverse=True)
    if not data:
        return '<div class="oi-chart-empty">Open interest by strike unavailable · N/A</div>'
    top, bottom, row_h, center = 56.0, 22.0, 32.0, 500.0
    height = top + len(data) * row_h + bottom
    max_oi = max([v for _, c, p in data for v in (c, p)] + [1.0])
    low = min([x[0] for x in data] + [spot])
    high = max([x[0] for x in data] + [spot])
    if high == low:
        high += 1
        low -= 1

    def y(price):
        return top + (high - price) / (high - low) * (height - top - bottom)

    svg = ['<svg class="oi-chart-svg" viewBox="0 0 1000 ' + str(height) +
           '" role="img" aria-label="Open interest by strike, calls green, puts red, dashed CMP reference">']
    svg.append('<line class="oi-zero" x1="500" y1="30" x2="500" y2="' + str(height-bottom) + '"/>')
    for strike, calls, puts in data:
        yy, bh = y(strike), 18.0
        cw, pw = calls / max_oi * 320.0, puts / max_oi * 320.0
        svg.append('<rect class="oi-call-bar" x="500" y="{:.2f}" width="{:.2f}" height="18" rx="3"/>'.format(yy-bh/2, cw))
        svg.append('<rect class="oi-put-bar" x="{:.2f}" y="{:.2f}" width="{:.2f}" height="18" rx="3"/>'.format(500-pw, yy-bh/2, pw))
        call_change = change_map.get(("call_options", strike))
        put_change = change_map.get(("put_options", strike))
        if call_change is not None:
            badge = "{:+.1f} BTC".format(call_change)
            bx = min(913.0, 500.0 + cw + 6.0)
            svg.append('<rect class="oi-change-pill call" x="{:.2f}" y="{:.2f}" width="82" height="18" rx="8"/>'.format(bx, yy-9))
            svg.append('<text class="oi-change-text call" x="{:.2f}" y="{:.2f}" text-anchor="middle">{}</text>'.format(bx+41, yy+4, html.escape(badge)))
        if put_change is not None:
            badge = "{:+.1f} BTC".format(put_change)
            bx = max(5.0, 500.0 - pw - 88.0)
            svg.append('<rect class="oi-change-pill put" x="{:.2f}" y="{:.2f}" width="82" height="18" rx="8"/>'.format(bx, yy-9))
            svg.append('<text class="oi-change-text put" x="{:.2f}" y="{:.2f}" text-anchor="middle">{}</text>'.format(bx+41, yy+4, html.escape(badge)))
        svg.append('<text class="oi-strike-label" x="500" y="{:.2f}" text-anchor="middle">{}</text>'.format(yy-7, html.escape("{:,.0f}".format(strike))))
    cmp_y = y(spot)
    svg.append('<line class="oi-cmp-line" x1="18" y1="{:.2f}" x2="982" y2="{:.2f}"/>'.format(cmp_y, cmp_y))
    svg.append('<rect class="oi-cmp-tag" x="850" y="{:.2f}" width="132" height="22" rx="5"/>'.format(cmp_y-12))
    svg.append('<text class="oi-cmp-text" x="916" y="{:.2f}" text-anchor="middle">CMP {}</text>'.format(cmp_y+4, html.escape("$" + "{:,.0f}".format(spot))))
    subtitle = "SIGNIFICANT Δ OI BADGES · ≥1.0 BTC VS " + ("~30m BASELINE" if baseline_label == "~30m" else "SESSION_OPEN FALLBACK") + " · PAIRED " + str(baseline_paired_count) + (" · NO SIGNIFICANT CHANGE" if no_significant_change else "")
    svg.append('<text class="oi-axis-label" x="500" y="18" text-anchor="middle">' + html.escape(subtitle) + '</text>')
    svg.append('<text class="oi-axis-label" x="500" y="34" text-anchor="middle">PUT OI ← · CALL OI →</text></svg>')
    return ''.join(svg)


def load_options_oi_context():
    """Read options snapshots from the collector branch using its read-only identity."""
    from options_oi_tracker import build_options_context

    with _connect("SOURCE_DATABASE_URL", EXPECTED_SOURCE_HOST) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                WITH latest AS (SELECT max(snapshot_ts) AS ts FROM options_oi.btc_chain_snapshots),
                anchors AS (
                    SELECT 'current'::text AS label, ts FROM latest
                    UNION ALL SELECT '30m', (SELECT max(snapshot_ts) FROM options_oi.btc_chain_snapshots, latest
                                              WHERE snapshot_ts >= latest.ts - interval '45 minutes'
                                                AND snapshot_ts <= latest.ts - interval '20 minutes')
                    UNION ALL SELECT '1h', (SELECT max(snapshot_ts) FROM options_oi.btc_chain_snapshots, latest
                                            WHERE snapshot_ts >= latest.ts - interval '80 minutes'
                                              AND snapshot_ts <= latest.ts - interval '50 minutes')
                    UNION ALL SELECT 'session_open', (SELECT min(snapshot_ts) FROM options_oi.btc_chain_snapshots, latest
                        WHERE snapshot_ts >= date_trunc('day', latest.ts)
                          AND snapshot_ts < date_trunc('day', latest.ts) + interval '30 minutes'
                          AND snapshot_ts <= latest.ts)
                )
                SELECT a.label, a.ts AS anchor_ts, s.snapshot_ts, s.product_id, s.symbol,
                       s.expiry_date, s.expiry_ts, s.contract_type, s.strike_price,
                       s.oi_btc, s.oi_usd, s.mark_iv, s.delta, s.gamma, s.volume_btc, s.spot_price
                FROM anchors a LEFT JOIN options_oi.btc_chain_snapshots s ON s.snapshot_ts=a.ts
                WHERE a.ts IS NOT NULL
                ORDER BY a.label, s.expiry_ts, s.strike_price
            """)
            fetched = cur.fetchall()
    grouped = {"current": [], "30m": [], "1h": [], "session_open": []}
    timestamps = {}
    for row in fetched:
        label = row["label"]
        if row["snapshot_ts"] is not None:
            grouped[label].append(dict(row))
            timestamps[label] = row["snapshot_ts"]
    current = grouped["current"]
    if not current:
        empty_context = _build_options_strike_context([], None, None)
        return {"status": "UNAVAILABLE", "reason": "No options snapshots available",
                "expiries": [], "events": [], "snapshot_times": timestamps,
                "strike_context": empty_context, "strike_chart_svg": _render_open_interest_by_strike_chart(empty_context),
                "strike_chart_baseline": "session_open"}
    model = build_options_context(current, {k: grouped[k] for k in ("30m", "1h", "session_open")})
    strike_context = _build_options_strike_context(
        current, current[0]["spot_price"], current[0]["snapshot_ts"], grouped["30m"]
    )
    active_expiries = sorted({row["expiry_ts"] for row in current
                              if _expiry_dte_days(row.get("expiry_ts"), current[0]["snapshot_ts"]) is not None})
    expiry_metrics = []
    for expiry_rank, expiry_ts in enumerate(active_expiries[:2], start=1):
        expiry_rows = [row for row in current if row.get("expiry_ts") == expiry_ts]
        expiry_context = _build_options_strike_context(
            expiry_rows, current[0]["spot_price"], current[0]["snapshot_ts"], grouped["30m"]
        )
        expiry_metrics.append({"expiry_rank": expiry_rank, "expiry_ts": expiry_ts,
                               "expiry_date": expiry_rows[0].get("expiry_date") if expiry_rows else None,
                               "snapshot_ts": current[0]["snapshot_ts"],
                               "dte_days": _expiry_dte_days(expiry_ts, current[0]["snapshot_ts"]),
                               **expiry_context})
    oi_change_context = _build_significant_strike_oi_changes(
        current, {"30m": grouped["30m"], "session_open": grouped["session_open"]}
    )
    next_expiry_skew = None
    if len(active_expiries) > 1:
        next_expiry_ts = active_expiries[1]
        next_expiry_rows = [row for row in current if row.get("expiry_ts") == next_expiry_ts]
        # Run the exact same 25Δ interpolation helper against the already-fetched
        # second expiry rows, independently of the front-expiry chart selection.
        next_expiry_context = _build_options_strike_context(
            next_expiry_rows, current[0]["spot_price"], current[0]["snapshot_ts"], grouped["30m"]
        )
        next_expiry_skew = {
            "expiry_rank": 2,
            "expiry_ts": next_expiry_ts,
            "expiry_date": next_expiry_rows[0].get("expiry_date") if next_expiry_rows else None,
            "snapshot_ts": current[0]["snapshot_ts"],
            "dte_days": _expiry_dte_days(next_expiry_ts, current[0]["snapshot_ts"]),
            **next_expiry_context,
        }
    return _json({"status": "READY", **model, "snapshot_times": timestamps,
                  "spot_price": current[0]["spot_price"],
                  "research_preview": _build_research_preview(current, grouped["30m"], "BTCUSD", current[0]["snapshot_ts"]),
                  "strike_context": strike_context,
                  "expiry_metrics": expiry_metrics,
                  "next_expiry_skew": next_expiry_skew,
                  "strike_chart_baseline": oi_change_context["baseline"],
                  "strike_chart_paired_contracts": oi_change_context["paired_contract_count"],
                  "strike_chart_no_significant_change": oi_change_context["no_significant_change"],
                  "strike_chart_svg": _render_open_interest_by_strike_chart(
                      strike_context, oi_change_context["changes"], oi_change_context["baseline"],
                      oi_change_context["paired_contract_count"], oi_change_context["no_significant_change"]
                  )})


def load_v2_shadow_context():
    with _connect() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT to_regclass('amt_engine_v20.shadow_state') AS state_table")
            if cur.fetchone()["state_table"] is None:
                return {"status": "NOT_INITIALIZED", "mode": "SHADOW_ONLY",
                        "real_capital_usd": 0, "states": [], "open_positions": [],
                        "closed_ledger": [], "totals": []}
            cur.execute("SELECT * FROM amt_engine_v20.shadow_state ORDER BY symbol")
            states = cur.fetchall()
            cur.execute("""SELECT * FROM amt_engine_v20.shadow_trades
                           WHERE status='OPEN' ORDER BY symbol,entry_time_utc""")
            open_positions = cur.fetchall()
            cur.execute("""SELECT * FROM amt_engine_v20.shadow_trades
                           WHERE status='CLOSED' ORDER BY exit_candle_close DESC LIMIT 25""")
            closed_ledger = cur.fetchall()
            cur.execute("""SELECT symbol,COUNT(*) FILTER (WHERE status='CLOSED') AS trades,
                                  COUNT(*) FILTER (WHERE status='CLOSED' AND net_r>0) AS wins,
                                  COALESCE(SUM(net_r) FILTER (WHERE status='CLOSED'),0) AS cumulative_net_r
                           FROM amt_engine_v20.shadow_trades GROUP BY symbol ORDER BY symbol""")
            totals = cur.fetchall()
    return _json({"status": "READY", "strategy_version": "SHADOW_V2_0",
                  "mode": "SHADOW_ONLY", "real_capital_usd": 0,
                  "states": states, "open_positions": open_positions,
                  "closed_ledger": closed_ledger, "totals": totals,
                  "notice": "$0 REAL CAPITAL · SHADOW ONLY · NO ORDERS"})


@app.get("/api/shadow-v2")
def shadow_v2_overview(_username: str = Depends(require_dashboard_auth)):
    try:
        return _cached_json("shadow_v2", load_v2_shadow_context)
    except Exception as exc:
        return JSONResponse({"status": "UNAVAILABLE", "mode": "SHADOW_ONLY",
            "real_capital_usd": 0, "states": [], "open_positions": [],
            "closed_ledger": [], "totals": [],
            "notice": f"SHADOW_V2_0 ledger unavailable: {type(exc).__name__}"})


@app.get("/api/options-oi")
def options_oi_overview(_username: str = Depends(require_dashboard_auth)):
    try:
        return _cached_json("options_oi", load_options_oi_context)
    except Exception as exc:
        # A missing migration or inaccessible source branch is shown as unavailable;
        # it must not interfere with the existing BTC overview endpoint.
        return JSONResponse({"status": "UNAVAILABLE",
                             "reason": f"Options OI unavailable: {type(exc).__name__}",
                             "expiries": [], "events": [], "snapshot_times": {}})


def load_gamma_blast_shadow_context():
    from options_oi.gamma_blast import load_dashboard_context
    with _connect("SOURCE_DATABASE_URL", EXPECTED_SOURCE_HOST) as conn:
        return _json(load_dashboard_context(conn))


@app.get("/api/options-gamma-shadow")
def options_gamma_shadow_overview(_username: str = Depends(require_dashboard_auth)):
    try:
        return _cached_json("options_gamma_shadow", load_gamma_blast_shadow_context)
    except Exception as exc:
        return JSONResponse({"status": "UNAVAILABLE",
            "reason": f"Gamma Blast shadow ledger unavailable: {type(exc).__name__}",
            "trade_count": 0, "win_rate": None, "cumulative_net_r": 0,
            "active": None, "recent": [],
            "notice": "SHADOW ONLY · $0 REAL CAPITAL · NO ORDERS"})


@app.get("/api/options-gamma-shadow-v02")
def options_gamma_shadow_v02_overview(_username: str = Depends(require_dashboard_auth)):
    """Read-only V0.2 shadow ledger from the approved source Neon branch."""
    try:
        return _cached_json("options_gamma_shadow_v02", load_gamma_blast_v02_shadow_context)
    except Exception as exc:
        return JSONResponse({"status": "UNAVAILABLE",
            "reason": f"Gamma Blast V0.2 ledger unavailable: {type(exc).__name__}",
            "trade_count": 0, "recent": [],
            "notice": "SHADOW ONLY · $0 REAL CAPITAL · NO ORDERS"})


def load_gamma_blast_v02_shadow_context():
    """Expose V0.2 ledger rows without importing or invoking either evaluator."""
    with _connect("SOURCE_DATABASE_URL", EXPECTED_SOURCE_HOST) as conn:
        rows = conn.execute("""SELECT entry_ts AS timestamp, status, decision_reason,
            strike_price AS strike, entry_price AS entry_premium, realized_r
            FROM options_oi.gamma_blast_v2_shadow_trades
            ORDER BY entry_ts DESC LIMIT 50""").fetchall()
    return _json({
        "status": "READY",
        "trade_count": len(rows),
        "recent": rows,
        "notice": "V0.2 · SHADOW ONLY · $0 REAL CAPITAL · NO ORDERS",
    })


@app.get("/api/auction-intelligence/latest")
def auction_intelligence_latest(_username: str = Depends(require_dashboard_auth)):
    try:
        response = _cached_json(
            "auction_intelligence_latest", load_auction_intelligence_latest,
            ttl_seconds=900,
        )
        # Report content is cached, but the age badge remains request-time accurate.
        payload = json.loads(response.body)
        if payload.get("report"):
            payload["report"]["live_freshness"] = _aie_live_freshness(
                payload["report"].get("candle_close")
            )
        return JSONResponse(payload)
    except Exception as exc:
        logger.exception("Auction Intelligence endpoint failed")
        return JSONResponse({
            "status": "UNAVAILABLE",
            "report": None,
            "disagreements": [],
            "notice": f"Auction Intelligence ledger unavailable: {type(exc).__name__}",
        }, status_code=503)


@app.get("/", response_class=HTMLResponse)
def index(_username: str = Depends(require_dashboard_auth)):
    token=_make_aie_csrf_token(_username)
    response=HTMLResponse(HTML.replace("__AIE_CSRF_TOKEN__",json.dumps(token)))
    response.set_cookie("aie_csrf",token,secure=True,httponly=True,samesite="strict",max_age=1800,path="/")
    return response



@app.post("/api/auction-intelligence/scenarios/{scenario_card_id}/review")
async def review_auction_scenario(scenario_card_id: UUID, request: Request,
                                 _username: str = Depends(require_dashboard_auth)):
    _validate_aie_csrf(request,_username)
    try: body=await request.json()
    except Exception: raise HTTPException(status_code=400,detail="INVALID_JSON_BODY")
    decision=body.get("decision") if isinstance(body,dict) else None
    if decision not in {"APPROVE_TRACK_SHADOW","REJECT"}:
        raise HTTPException(status_code=422,detail="INVALID_REVIEW_DECISION")
    try:
        body_key=UUID(str(body.get("idempotency_key")))
        header_key=UUID(str(request.headers.get("Idempotency-Key","")))
    except (ValueError,TypeError,AttributeError):
        raise HTTPException(status_code=400,detail="IDEMPOTENCY_KEY_REQUIRED_AS_UUID")
    if body_key!=header_key: raise HTTPException(status_code=400,detail="IDEMPOTENCY_KEY_HEADER_BODY_MISMATCH")
    reviewer=_username
    fingerprint=hashlib.sha256(json.dumps({"scenario_card_id":str(scenario_card_id),"reviewer":reviewer,"decision":decision},
        sort_keys=True,separators=(",",":")).encode()).hexdigest()

    # Eligibility is read through the existing AIE read-only role.
    with _connect_aie_reader() as reader:
        card=reader.execute("SELECT card_payload FROM auction_intelligence.scenario_cards WHERE scenario_card_id=%s",
            (scenario_card_id,)).fetchone()
    if not card: raise HTTPException(status_code=404,detail="SCENARIO_CARD_NOT_FOUND")
    card_payload=card["card_payload"] or {}
    if card_payload.get("status") not in {"CONDITIONAL","ACTIVE_DEFAULT"}:
        raise HTTPException(status_code=409,detail="SCENARIO_CARD_NOT_ACTIVE_FOR_REVIEW")

    try:
        with _connect_aie_human_review_writer() as writer:
            with writer.transaction():
                row=writer.execute("""
                  INSERT INTO auction_intelligence.human_reviews
                    (scenario_card_id,reviewer,decision,reviewed_at,idempotency_key,request_fingerprint)
                  VALUES (%s,%s,%s,clock_timestamp(),%s,%s)
                  ON CONFLICT (idempotency_key) DO NOTHING
                  RETURNING review_id,scenario_card_id,reviewer,decision,reviewed_at,idempotency_key,request_fingerprint
                """,(scenario_card_id,reviewer,decision,body_key,fingerprint)).fetchone()
                duplicate=False
                if row is None:
                    row=writer.execute("""
                      SELECT review_id,scenario_card_id,reviewer,decision,reviewed_at,idempotency_key,request_fingerprint
                      FROM auction_intelligence.human_reviews WHERE idempotency_key=%s
                    """,(body_key,)).fetchone()
                    if row is None: raise HTTPException(status_code=409,detail="IDEMPOTENCY_KEY_CONFLICT")
                    if row["request_fingerprint"]!=fingerprint:
                        raise HTTPException(status_code=409,detail="IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST")
                    duplicate=True
    except HTTPException:
        raise
    except psycopg.errors.UniqueViolation as exc:
        raise HTTPException(status_code=409,detail="SCENARIO_CARD_ALREADY_REVIEWED") from exc
    except Exception as exc:
        logger.exception("AIE human review persistence unavailable")
        raise HTTPException(status_code=503,detail="AIE human review writer unavailable or not provisioned") from exc
    return JSONResponse(_json({"status":"RECORDED","review_id":row["review_id"],
      "scenario_card_id":row["scenario_card_id"],"reviewer":row["reviewer"],"decision":row["decision"],
      "reviewed_at":row["reviewed_at"],"duplicate":duplicate}))


@app.get("/health")
def health():
    return {"status": "ok", "service": "btc-v17-v2-dashboard"}


@app.get("/api/overview")
def overview(_username: str = Depends(require_dashboard_auth)):
    try:
        return _cached_json("btc", load_overview)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Dashboard data unavailable: {type(exc).__name__}") from exc


HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Market AMT Dashboard · Auction Intelligence Mentor</title>
<style>
:root{color-scheme:dark;--bg:#0b1018;--panel:#121b28;--line:#243247;--muted:#93a4b8;--text:#e8eef7;--cyan:#58c7dc;--green:#52d6a1;--red:#ff7b86;--amber:#f2c66d}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 Inter,ui-sans-serif,system-ui,sans-serif}
main{max-width:1440px;margin:auto;padding:22px}header{display:flex;justify-content:space-between;align-items:center;gap:16px;border-bottom:1px solid var(--line);padding-bottom:16px;margin-bottom:18px}.header-actions{display:flex;align-items:center;gap:12px}#manual-refresh{border:1px solid var(--cyan);border-radius:8px;padding:8px 12px;background:var(--panel);color:var(--text);font-weight:700;cursor:pointer}#manual-refresh:disabled{opacity:.55;cursor:wait}
h1{font-size:20px;margin:0;letter-spacing:.02em}h2{font-size:13px;color:var(--muted);font-weight:650;text-transform:uppercase;letter-spacing:.09em;margin:0 0 14px}
small,.muted{color:var(--muted)}.stamp{font:12px ui-monospace,monospace;color:var(--muted)}
.grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-bottom:12px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px;min-width:0}
.metric{font:600 23px ui-monospace,monospace;margin-top:7px}.sub{font-size:12px;color:var(--muted);margin-top:4px}
.section{margin-top:14px}.levels{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
.options-kpis{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:9px;margin:14px 0}
.options-kpi{padding:12px;border:1px solid var(--line);border-radius:9px;min-width:0}
.options-kpi small{display:block;color:var(--muted);font-size:11px}
.options-kpi strong{display:block;margin-top:5px;font:600 18px ui-monospace,monospace;overflow-wrap:anywhere}
.options-chart-wrap{border-top:1px solid var(--line);padding-top:14px;margin-top:8px}
.options-chart-wrap h3{font-size:12px;color:var(--muted);letter-spacing:.06em}
.oi-expiry-layout{display:grid;grid-template-columns:minmax(150px,1fr) minmax(0,2.4fr) minmax(150px,1fr);gap:12px;align-items:stretch;margin-top:10px}
.oi-expiry-summary{min-width:0;padding:12px;border:1px solid var(--line);border-radius:9px;background:#0b1420;display:flex;flex-direction:column;gap:8px}
.oi-expiry-summary h4{font-size:11px;letter-spacing:.07em;color:var(--muted);margin:0;text-transform:uppercase}
.oi-expiry-summary .expiry-date{font:650 15px ui-monospace,monospace;overflow-wrap:anywhere}
.oi-expiry-summary dl{display:grid;grid-template-columns:1fr;gap:7px;margin:0}
.oi-expiry-summary dl div{display:flex;justify-content:space-between;gap:8px;border-top:1px solid var(--line);padding-top:6px}
.oi-expiry-summary dt{font-size:10px;color:var(--muted)}
.oi-expiry-summary dd{margin:0;font:600 12px ui-monospace,monospace;text-align:right;overflow-wrap:anywhere}
.oi-expiry-summary.next{border-style:dashed}
.oi-expiry-layout .options-chart-wrap{margin:0;min-width:0}
@media(max-width:1023px){.oi-expiry-layout{grid-template-columns:minmax(0,1fr)}.oi-expiry-summary{min-height:0}.oi-expiry-summary dl{grid-template-columns:repeat(2,minmax(0,1fr))}}
.oi-chart-svg{display:block;width:100%;height:auto;max-height:650px;overflow:visible}
.oi-call-bar{fill:#58c7dc;opacity:.82}.oi-put-bar{fill:#ff7b86;opacity:.82}
.oi-zero{stroke:var(--line);stroke-width:1}.oi-strike-label{fill:var(--text);font-size:10px}
.oi-cmp-line{stroke:#f2c66d;stroke-width:1.6;stroke-dasharray:7 5}
.oi-cmp-tag{fill:#f2c66d}.oi-cmp-text{fill:#121b28;font-size:11px;font-weight:700}
.oi-chart-empty{padding:30px;text-align:center;color:var(--muted);border:1px dashed var(--line);border-radius:8px}
@media(max-width:1100px){.options-kpis{grid-template-columns:repeat(3,minmax(0,1fr))}}@media(max-width:650px){.options-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}}

.level{padding:12px;border:1px solid var(--line);border-radius:9px}.level b{display:block;font:600 18px ui-monospace,monospace;margin-top:5px}
table{width:100%;border-collapse:collapse;font-size:12px}th,td{text-align:left;padding:9px 8px;border-bottom:1px solid var(--line);white-space:nowrap}th{color:var(--muted);font-weight:600}
.scroll{overflow-x:auto}.pill{display:inline-block;border:1px solid var(--line);border-radius:999px;padding:3px 8px;font-size:11px}
.green{color:var(--green)}.red{color:var(--red)}.amber{color:var(--amber)}.cyan{color:var(--cyan)}
footer{margin-top:18px;color:var(--muted);font-size:11px}.structure-status{margin-top:9px;padding:8px 10px;border:1px solid var(--line);border-radius:8px;font-weight:700}
.tabbar{display:flex;gap:8px;margin:0 0 16px}.tab{border:1px solid var(--line);background:var(--panel);color:var(--muted);padding:9px 16px;border-radius:9px;font-weight:650;cursor:pointer}.tab.active{color:var(--text);border-color:var(--cyan);box-shadow:inset 0 -2px var(--cyan)}
@media(max-width:900px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:560px){main{padding:12px}.grid{grid-template-columns:1fr 1fr}.metric{font-size:19px}.levels{grid-template-columns:1fr}}
 
.context-chart-grid{display:grid;grid-template-columns:minmax(0,1fr);gap:14px;align-items:stretch;margin-top:14px}
.context-chart-grid>.panel{min-width:0;margin-top:0}
.ladder-card{overflow:hidden;display:flex;flex-direction:column}.ladder-heading{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;margin-bottom:12px}
.ladder-heading h2{margin:0 0 3px}.ladder-metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-bottom:12px}
.ladder-metric{min-width:0;padding:9px 11px;border:1px solid var(--line);border-radius:9px;background:#0e1723}
.ladder-metric small{display:block;font-size:10px;letter-spacing:.07em;text-transform:uppercase}
.ladder-metric strong{display:block;font:650 clamp(14px,1.5vw,20px) ui-monospace,monospace;margin-top:3px;overflow-wrap:anywhere}
.ladder-metric .detail{font-size:11px;color:var(--muted);overflow-wrap:anywhere}
.ladder-metric.cmp strong{color:var(--green)}.ladder-metric.above strong{color:var(--amber)}.ladder-metric.below strong{color:var(--cyan)}
.ladder-plot{width:100%;min-width:0;flex:1;display:flex;flex-direction:column}.ladder-svg{display:block;width:100%;height:100%;min-height:320px;flex:1;overflow:visible}
.ladder-svg text{font-family:Inter,ui-sans-serif,system-ui,sans-serif}.ladder-svg .lane-title{fill:var(--muted);font-size:13px;font-weight:700;letter-spacing:.04em}
.ladder-svg .level-label{fill:var(--text);font-size:14px;font-weight:700}.ladder-svg .level-price{fill:var(--text);font-family:ui-monospace,monospace;font-size:16px;font-weight:700}
.ladder-svg .prior-line{stroke:#8394ad;stroke-width:1.2;stroke-dasharray:4 4;opacity:.8}.ladder-svg .dev-line{stroke:var(--cyan);stroke-width:1.3;stroke-dasharray:3 4;opacity:.9}
.ladder-svg .leader{stroke:#71839b;stroke-width:1;fill:none}.ladder-svg .cmp-line{stroke:var(--green);stroke-width:3.5}.ladder-svg .cmp-label{fill:#062d22;stroke:var(--green);stroke-width:1}
.ladder-svg .cmp-text{fill:#d8fff0;font-size:15px;font-weight:800}.ladder-svg .axis{stroke:#a8b8cb;stroke-width:2}.ladder-svg .axis-tick{stroke:#a8b8cb;stroke-width:1.5}
.ladder-note{margin-top:9px}.ladder-empty{padding:20px;text-align:center;color:var(--muted);border:1px dashed var(--line);border-radius:9px}
 .options-kpis{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:9px;margin:12px 0}
 .options-kpi{min-width:0;padding:10px 11px;border:1px solid var(--line);border-radius:9px;background:#0e1723}
 .options-kpi small{display:block;color:var(--muted);font-size:10px;letter-spacing:.06em;text-transform:uppercase}
 .options-kpi strong{display:block;margin-top:4px;font:650 clamp(14px,1.5vw,19px) ui-monospace,monospace;overflow-wrap:anywhere}
 .options-chart-wrap{margin:14px 0 18px;padding:12px;border:1px solid var(--line);border-radius:9px;background:#0e1723}
 .options-chart-wrap h3{margin:0 0 8px;color:var(--muted);font-size:11px;letter-spacing:.08em}
 .oi-chart-svg{display:block;width:100%;height:auto;min-width:0;overflow:visible}
 .oi-chart-svg text{font-family:Inter,ui-sans-serif,system-ui,sans-serif}
 .oi-zero{stroke:#65758b;stroke-width:1;opacity:.6}
 .oi-call-bar{fill:#52d6a1;opacity:.88}.oi-put-bar{fill:#ff7b86;opacity:.88}
 .oi-strike-label{fill:#f3f6fb;font-size:12px;font-weight:700;paint-order:stroke;stroke:#0e1723;stroke-width:4px}
 .oi-cmp-line{stroke:#f2c66d;stroke-width:2;stroke-dasharray:7 5}
 .oi-cmp-tag{fill:#3a2d13;stroke:#f2c66d;stroke-width:1}
 .oi-cmp-text{fill:#ffe3a1;font-size:12px;font-weight:800}
 .oi-axis-label{fill:var(--muted);font-size:11px;font-weight:650}
 .oi-change-pill{stroke-width:1}.oi-change-pill.call{fill:#123d30;stroke:#52d6a1}.oi-change-pill.put{fill:#48252c;stroke:#ff7b86}
 .oi-change-text{font-size:10px;font-weight:800}.oi-change-text.call{fill:#c9ffe9}.oi-change-text.put{fill:#ffe0e3}
 .oi-chart-empty{padding:18px;text-align:center;color:var(--muted);border:1px dashed var(--line);border-radius:8px}
 @media(max-width:900px){.options-kpis{grid-template-columns:repeat(3,minmax(0,1fr))}}
 @media(max-width:560px){.options-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.options-kpi{padding:8px}.options-kpi strong{font-size:14px}.options-chart-wrap{padding:7px}}
@media(max-width:767px){main{padding:10px}.ladder-card{padding:10px}.ladder-heading{gap:6px}.ladder-heading h2{font-size:11px}.ladder-heading .sub{font-size:10px}.ladder-metrics{grid-template-columns:repeat(2,minmax(0,1fr));gap:5px}.ladder-metric{padding:7px 6px}.ladder-metric small{font-size:9px;line-height:1.25}.ladder-metric strong{font-size:clamp(11px,3.2vw,15px)}.ladder-metric .detail{font-size:9px;line-height:1.3}.ladder-svg .lane-title{font-size:12px}.ladder-svg .level-label{font-size:13px}.ladder-svg .level-price{font-size:15px}.ladder-svg .cmp-text{font-size:15px}}
@media(max-width:390px){.ladder-metric{padding:6px 4px}.ladder-metric strong{font-size:11px}.ladder-metric .detail{font-size:8px}}
.oi-chart-svg .oi-strike-label{font-size:15px!important;font-weight:800!important}
.oi-chart-svg .oi-change-text{font-size:13px!important;font-weight:800!important}
.oi-chart-svg .oi-cmp-text{font-size:14px!important;font-weight:850!important}
.oi-chart-svg .oi-axis-label{font-size:11px!important}
 .confluence-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-top:12px}.confluence-card{min-width:0;padding:13px;border:1px solid var(--line);border-radius:10px;background:#0e1723}.confluence-card h3{margin:0 0 8px;color:var(--muted);font-size:11px;letter-spacing:.06em;text-transform:uppercase}.confluence-card .primary{display:flex;align-items:center;justify-content:space-between;gap:8px;font-weight:700}.confluence-card .secondary{margin-top:7px;color:var(--muted);font-size:11px;line-height:1.55;overflow-wrap:anywhere}.status-pill{display:inline-flex;align-items:center;flex-shrink:0;border:1px solid currentColor;border-radius:999px;padding:2px 8px;font-size:9px;line-height:1.5;letter-spacing:.06em;font-weight:800}.status-pill.green{color:var(--green);background:#123d30}.status-pill.red{color:var(--red);background:#48252c}.status-pill.amber{color:var(--amber);background:#3a2d13}.status-pill.cyan{color:var(--cyan);background:#123541}.status-pill.neutral{color:var(--muted);background:#172232}@media(max-width:650px){.confluence-grid{grid-template-columns:1fr}.confluence-card{padding:10px}}
.archive-drawer{margin-top:14px;border:1px solid var(--line);border-radius:12px;background:var(--panel);padding:0 14px}.archive-drawer>summary{cursor:pointer;list-style:none;padding:14px 2px;color:var(--muted);font-size:12px;font-weight:750;letter-spacing:.07em}.archive-drawer>summary::-webkit-details-marker{display:none}.archive-drawer>summary:before{content:"＋";display:inline-block;margin-right:9px;color:var(--cyan)}.archive-drawer[open]>summary:before{content:"−"}.archive-drawer>section{margin-top:8px;margin-bottom:14px}.archive-drawer>section:last-of-type{margin-bottom:16px}.shadow-v2-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:0 0 14px}.shadow-v2-card{min-width:0}.shadow-v2-card strong{display:block;font:650 clamp(14px,1.5vw,20px) ui-monospace,monospace;margin-top:3px;overflow-wrap:anywhere}.shadow-v2-card .detail{font-size:11px;color:var(--muted);overflow-wrap:anywhere}@media(max-width:767px){.shadow-v2-grid{grid-template-columns:repeat(3,minmax(0,1fr));gap:5px}.shadow-v2-card{padding:7px 6px}.shadow-v2-card small{font-size:9px;line-height:1.25}.shadow-v2-card strong{font-size:clamp(10px,2.8vw,14px)}.shadow-v2-card .detail{font-size:9px;line-height:1.3}}@media(max-width:390px){.shadow-v2-card{padding:6px 4px}.shadow-v2-card strong{font-size:10px}.shadow-v2-card .detail{font-size:8px}}

 .mentor-scenario-section{margin-top:14px}.mentor-scenario-section>h3{margin:0 0 9px;color:var(--cyan);font-size:11px;letter-spacing:.07em}.mentor-scenario-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}.mentor-scenario-card{min-width:0;padding:12px;border:1px solid var(--line);border-radius:9px;background:#0e1723}.mentor-scenario-card.scenario-not-met{opacity:.58;border-color:#263442;background:#0b131d}.mentor-scenario-card.scenario-active-conditional{border:1px solid #36c7d5;box-shadow:0 0 0 1px rgba(54,199,213,.22),0 0 16px rgba(54,199,213,.10)}.mentor-scenario-card h4{margin:0 0 7px;font-size:12px}.mentor-scenario-card .scenario-status{font-size:9px;font-weight:800;letter-spacing:.06em;color:var(--cyan)}.mentor-scenario-card dl{display:grid;grid-template-columns:1fr;gap:7px;margin:9px 0}.mentor-scenario-card dt{font-size:9px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}.mentor-scenario-card dd{margin:2px 0 0;font-size:11px;line-height:1.4;overflow-wrap:anywhere}.mentor-scenario-card .scenario-provenance{border-top:1px solid var(--line);padding-top:7px;color:var(--muted);font-size:10px;line-height:1.45}.mentor-scenario-card .scenario-provenance div{margin:4px 0}.scenario-review-controls{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px;padding-top:9px;border-top:1px solid var(--line)}.scenario-review-button{border:1px solid var(--line);border-radius:6px;padding:7px 9px;background:#172635;color:var(--text);font-size:10px;font-weight:700;cursor:pointer}.scenario-review-button:disabled{opacity:.42;cursor:not-allowed}.scenario-review-message{flex-basis:100%;font-size:10px;line-height:1.4;color:var(--muted)}@media(max-width:900px){.mentor-scenario-grid{grid-template-columns:1fr}}
 .mentor-hero{border-color:#3b566a;background:linear-gradient(145deg,#142536,#101a27 72%)}.mentor-hero>h2{color:var(--cyan)}.mentor-processing-status{margin:-2px 0 14px;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:#101e2c;color:var(--cyan);font-size:11px;font-weight:750;letter-spacing:.035em;line-height:1.5}.mentor-evidence-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-top:14px}.mentor-evidence-item{min-width:0;padding:12px;border:1px solid var(--line);border-radius:9px;background:#0e1723}.mentor-evidence-item h3{margin:0 0 7px;color:var(--muted);font-size:11px;letter-spacing:.06em}.market-group{padding:16px}.market-group>.context-chart-grid{margin-top:0}@media(max-width:650px){.mentor-evidence-grid{grid-template-columns:1fr}.market-group{padding:10px}}
.research-preview{margin-top:14px;padding:14px;border:1px solid var(--line);border-radius:10px;background:#0b1420}.research-preview h3{font-size:12px;letter-spacing:.06em;color:var(--cyan);margin:0 0 8px}.research-preview .preview-expiry{border-top:1px solid var(--line);padding-top:9px;margin-top:9px}.research-preview dl{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:7px;margin:8px 0}.research-preview dl div{min-width:0}.research-preview dt{font-size:10px;color:var(--muted)}.research-preview dd{margin:2px 0 0;font:12px ui-monospace,monospace;overflow-wrap:anywhere}.research-preview .preview-note{font-size:11px;color:var(--muted)}.research-kpi-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:9px;margin:12px 0}.research-kpi{min-width:0;padding:12px;border:1px solid var(--line);border-radius:9px;background:#111e2d}.research-kpi small{display:block;color:var(--muted);font-size:10px;font-weight:750;letter-spacing:.045em}.research-kpi strong{display:block;margin:7px 0 5px;font:700 clamp(17px,2vw,25px) ui-monospace,monospace;overflow-wrap:anywhere}.research-kpi span{display:block;color:var(--muted);font-size:11px;line-height:1.45;overflow-wrap:anywhere}.research-kpi .research-zone-badge{display:inline-block;width:max-content;margin-top:4px;padding:4px 7px;border-radius:99px;background:#263b36;color:#a7e2c4;font-weight:750}.research-kpi.ceiling .research-zone-badge{background:#40332a;color:#ffd0a5}.research-audit{margin-top:10px;border-top:1px solid var(--line);padding-top:8px}.research-audit>summary{cursor:pointer;list-style:none;color:var(--muted);font-size:11px;font-weight:750;letter-spacing:.04em;padding:6px 0}.research-audit>summary::-webkit-details-marker{display:none}.research-audit>summary:before{content:"＋";color:var(--cyan);margin-right:8px}.research-audit[open]>summary:before{content:"−"}.research-audit dl{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;margin:9px 0}.research-audit dl div{min-width:0}.research-audit dt{font-size:10px;color:var(--muted)}.research-audit dd{margin:3px 0 0;font:11px ui-monospace,monospace;overflow-wrap:anywhere}.research-audit dd div{margin:3px 0}@media(max-width:900px){.research-kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:767px){.research-preview dl,.research-audit dl{grid-template-columns:repeat(2,minmax(0,1fr))}}

/* Learner-first AIE mentor presentation; data and scenario rules remain unchanged. */
.aie-learning-brief{margin:0 0 14px;padding:18px;border:1px solid #36576a;border-radius:12px;background:linear-gradient(135deg,#102638,#101a27 76%)}
.aie-learning-kicker{font-size:10px;font-weight:850;letter-spacing:.11em;color:var(--cyan);margin-bottom:8px}
.aie-learning-brief h2{font-size:clamp(18px,2vw,25px);line-height:1.25;margin:0 0 8px;color:var(--text)}
.aie-learning-brief>p{font-size:13px;line-height:1.65;color:var(--text);margin:0;max-width:1050px}
.aie-learning-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:9px;margin-top:14px}
.aie-learning-grid article{min-width:0;padding:11px;border:1px solid var(--line);border-radius:9px;background:#0b1723}
.aie-learning-grid small{display:block;color:var(--muted);font-size:9px;font-weight:850;letter-spacing:.08em;margin-bottom:6px}
.aie-learning-grid strong{display:block;font-size:13px;line-height:1.4;color:var(--text);overflow-wrap:anywhere}
.aie-learning-grid span{display:block;color:var(--muted);font-size:11px;line-height:1.5;margin-top:5px}
.aie-learning-caution{margin-top:11px;padding:9px 11px;border-left:3px solid #d6a65a;background:#211d17;color:#e7c994;font-size:10px;line-height:1.5}
.aie-source-narrative>summary,.aie-shared-evidence>summary{cursor:pointer;color:var(--muted);font-size:11px;font-weight:750;padding:4px 0}
.aie-shared-evidence{margin-top:12px;padding:11px;border:1px solid var(--line);border-radius:9px;background:#0b1420}
.aie-shared-evidence #aie-shared-evidence{font-size:11px;line-height:1.6;color:var(--muted);padding-top:8px}
.mentor-scenario-card .scenario-learning-status{font-size:11px;line-height:1.55;margin:8px 0;color:var(--text)}
.mentor-scenario-card .scenario-condition{padding:9px 10px;border-radius:7px;background:#132332;font-size:11px;line-height:1.5}
.mentor-scenario-card .scenario-condition b{display:block;color:var(--cyan);font-size:9px;letter-spacing:.07em;margin-bottom:4px}
.mentor-scenario-card details{margin-top:9px;border-top:1px solid var(--line);padding-top:8px}
.mentor-scenario-card details summary{cursor:pointer;color:var(--muted);font-size:10px;font-weight:700}
.mentor-scenario-card .scenario-review-explainer{font-size:10px;line-height:1.45;color:var(--muted);margin-top:9px}
@media(max-width:767px){.aie-learning-grid{grid-template-columns:1fr}.aie-learning-brief{padding:13px}.aie-learning-brief>p{font-size:12px}}

</style></head>
<body><main>
<header><div><h1>MARKET AMT DASHBOARD</h1><div class="muted">Read-only market structure and observation</div></div><div class="header-actions"><button id="manual-refresh" type="button">Refresh</button><div class="stamp" id="asof">Loading…</div></div></header>
<nav class="tabbar" aria-label="Market dashboard"><button id="tab-btc" class="tab active" type="button">BTCUSD</button><button id="tab-nifty" class="tab" type="button">NIFTY 50 SPOT</button><button id="tab-xaut" class="tab" type="button">XAUTUSD</button></nav>
<section id="nifty-view" class="section" hidden>
<section class="panel section market-group" id="nifty-auction-map"><div class="ladder-heading"><div><h2>AUCTION MAP</h2><div class="sub">NIFTY 50 SPOT · Prior and developing value, followed by intraday value progression.</div></div><span class="pill">PRICE / AMT FIRST</span></div><div class="context-chart-grid nifty-context-grid">
<section class="panel section ladder-card" id="nifty-value-ladder-card" aria-label="NIFTY 50 Spot prior and developing value ladder">
 <div class="ladder-heading"><div><h2>VALUE LADDER · PRIOR VS LIVE DEVELOPING</h2><div class="sub">NIFTY 50 SPOT · Descriptive nearest-level references; no active Playbook triggers</div></div><span class="pill">READ-ONLY</span></div>
 <div class="ladder-metrics" id="nifty-ladder-metrics"></div><div class="ladder-plot" id="nifty-ladder-plot" aria-live="polite"></div>
 <div class="sub ladder-note">Nearest levels are descriptive references only. No NIFTY Playbook trigger or trade-boundary rule is implied.</div>
</section>
<section class="panel section"><h2>NSE INTRADAY VALUE PROGRESSION (IST)</h2>
<div class="scroll"><table><thead><tr><th>Session</th><th>Candles</th><th>Open</th><th>High</th><th>Low</th><th>Close</th><th>VAL</th><th>POC</th><th>VAH</th><th>Value Step</th></tr></thead>
<tbody id="nifty-intraday-value-progression"><tr><td colspan="10">Loading completed NSE brackets…</td></tr></tbody></table></div>
<div class="sub">Read-only profiles from the already-loaded completed 30m NSE brackets · 10-point TPO rows · 70% Value Area.</div></section>
</div>
</section>
<section class="panel section market-group" id="nifty-evidence-context"><div class="ladder-heading"><div><h2>EVIDENCE &amp; CONTEXT</h2><div class="sub">Price and AMT context first · NIFTY 50 SPOT has no Futures OI assumption · options remain descriptive.</div></div><span class="pill">OBSERVATION ONLY</span></div>
<section class="grid">
<div class="panel"><h2>Latest NIFTY 50 Spot</h2><div class="metric" id="nifty-price">—</div><div class="sub" id="nifty-price-time">Completed 15m Yahoo candle</div></div>
<div class="panel"><h2>Prior Session Close Location</h2><div class="metric" id="nifty-close-location">—</div><div class="sub" id="nifty-session-date">—</div></div>
<div class="panel"><h2>Value Migration</h2><div class="metric" id="nifty-migration">—</div><div class="sub">Prior completed auction</div></div>
<div class="panel"><h2>Range Structure</h2><div class="metric" id="nifty-range-structure">—</div><div class="sub">Compared with previous completed session</div></div>
</section>
<section class="panel section"><h2>Live Intraday Range vs. Prior Day</h2><div class="levels"><div class="level"><small>Current High</small><b id="nifty-current-high">—</b></div><div class="level"><small>Current Low</small><b id="nifty-current-low">—</b></div><div class="level"><small>Prior Range</small><b id="nifty-prior-range">—</b></div></div><div class="sub" id="nifty-range-status">Read-only completed 15m Yahoo range comparison.</div><div class="sub" id="nifty-range-classification">Live range structure: —</div><div class="sub structure-status" id="nifty-prior-structure-status">Prior structure: —</div></section>
<section class="panel section" id="nifty-options-context-card">
 <div class="ladder-heading"><div><h2>NIFTY OPTIONS · LOCAL CHAIN CONTEXT</h2><div class="sub">NSE NIFTY 50 SPOT · Two nearest expiries · ATM ±10 strikes · descriptive only</div></div><span class="pill">READ-ONLY</span></div>
 <div class="sub" id="nifty-options-status">Waiting for NIFTY option-chain snapshots…</div>
 <div class="options-kpis" id="nifty-options-kpis">
  <div class="options-kpi"><small>Local Max Pain</small><strong>N/A</strong></div><div class="options-kpi"><small>Local OI PCR</small><strong>N/A</strong></div>
  <div class="options-kpi"><small>Largest Call OI Wall</small><strong>N/A</strong></div><div class="options-kpi"><small>Largest Put OI Wall</small><strong>N/A</strong></div>
  <div class="options-kpi"><small>25Δ Risk Reversal</small><strong>N/A</strong></div>
 </div>
 <div class="oi-expiry-layout" id="nifty-oi-expiry-layout">
 <aside class="oi-expiry-summary" id="nifty-front-expiry-summary" aria-label="NIFTY active expiry summary"></aside>
 <div class="options-chart-wrap"><h3>OPEN INTEREST BY STRIKE</h3><div id="nifty-options-chart"><div class="oi-chart-empty">Awaiting NIFTY option snapshots…</div></div><div class="sub">Mirrored Call / Put OI · dashed yellow line marks snapshot CMP · change badges ≥5,000 lots</div></div>
 <aside class="oi-expiry-summary next" id="nifty-next-expiry-summary" aria-label="NIFTY next expiry summary"></aside>
</div>
 <section class="research-preview" id="nifty-research-preview" aria-label="Research preview RSOD and expected move observation only">
  <h3>RESEARCH PREVIEW · RSOD &amp; 1σ EXPECTED MOVE (OBSERVATION ONLY)</h3>
  <div class="preview-note">In-memory from fetched option snapshots · stored IV only; bid/ask not available for quote-spread verification</div>
  <div class="preview-content">Awaiting option snapshots…</div>
 </section>
 </section>
</section>
<details class="archive-drawer section" id="nifty-research-archive"><summary>RESEARCH ARCHIVE · REPEATED CONFLUENCE &amp; HISTORICAL DIAGNOSTICS</summary>
<section class="panel section confluence-panel" id="nifty-confluence-panel">
 <div class="ladder-heading"><div><h2>LIVE BAR-CLOSE CONFLUENCE SYNTHESIS · 30M</h2><div class="sub">Completed candles only · descriptive context, not trade instructions</div></div><span class="pill">OBSERVATION</span></div>
 <div class="confluence-grid">
  <article class="confluence-card"><h3>1 · Auction Location</h3><div id="nifty-confluence-auction">Waiting for completed auction…</div></article>
  <article class="confluence-card"><h3>2 · Slope & Sub-Session Flow</h3><div id="nifty-confluence-slope">Waiting for 30m indicators…</div></article>
  <article class="confluence-card"><h3>3 · Futures OI Flow</h3><div id="nifty-confluence-oi">Waiting for aligned OI…</div></article>
  <article class="confluence-card"><h3>4 · Options Regime</h3><div id="nifty-confluence-options">Waiting for expiry snapshots…</div></article>
 </div>
</section>
</details>

<footer>NIFTY 50 Spot · Yahoo Finance ^NSEI · 10-point TPO rows · 70% value area · 09:15–15:30 IST. No OI or BTC data dependency.</footer>
</section>

<section id="xaut-view" class="section" hidden>
 <section class="panel section market-group" id="xaut-auction-map"><div class="ladder-heading"><div><h2>AUCTION MAP</h2><div class="sub">XAUTUSD · 1.00 price rows · 70% value area · completed-candle structure.</div></div><span class="pill">PRICE / AMT FIRST</span></div>
 <section class="panel section ladder-card" id="xaut-value-ladder-card" aria-label="XAUTUSD prior and live developing value ladder">
  <div class="ladder-heading"><div><h2>VALUE LADDER · PRIOR VS LIVE DEVELOPING</h2><div class="sub">XAUTUSD · 1.00 price rows · 70% value area · descriptive only</div></div><span class="pill">READ-ONLY</span></div>
  <div class="ladder-metrics" id="xaut-ladder-metrics"></div><div class="ladder-plot" id="xaut-ladder-plot" aria-live="polite"></div>
  <div class="sub ladder-note">TPO profile from completed 30m XAUTUSD candles. No Playbook, directional trigger, or execution logic.</div>
 </section>
 
<section class="panel section"><h2>SUB-SESSION VALUE PROGRESSION</h2>
  <div class="scroll"><table><thead><tr><th>Session</th><th>Candles</th><th>Open</th><th>High</th><th>Low</th><th>Close</th><th>VAL</th><th>POC</th><th>VAH</th><th>Value Step</th></tr></thead>
  <tbody id="xaut-subsession-progression"><tr><td colspan="10">Loading completed XAUT candles…</td></tr></tbody></table></div>
  <div class="sub">Prior US Overnight · Asia · Europe · US Cash · 1.00 TPO rows · 70% value area.</div>
 </section>
</section>
<section class="panel section market-group" id="xaut-evidence-context"><div class="ladder-heading"><div><h2>EVIDENCE &amp; CONTEXT</h2><div class="sub">Price and Futures OI observations first; options OI and volatility are descriptive context only.</div></div><span class="pill">OBSERVATION ONLY</span></div>
<section class="grid">
  <div class="panel"><h2>Latest XAUTUSD CMP</h2><div class="metric" id="xaut-price">—</div><div class="sub" id="xaut-price-time">Completed 30m candle</div></div>
  <div class="panel"><h2>Futures OI</h2><div class="metric" id="xaut-oi">—</div><div class="sub" id="xaut-oi-delta">Δ unavailable</div></div>
 </section>
<section class="panel section" id="xaut-options-card">
  <div class="ladder-heading"><div><h2>OPTIONS OI · EXPIRY & STRIKE CONTEXT</h2><div class="sub">Delta India XAUT options · 0.001 XAUT contract multiplier · descriptive context only</div></div><span class="pill">READ-ONLY</span></div>
  <div class="sub" id="xaut-options-status">Waiting for XAUT option-chain snapshots…</div>
  <div class="options-kpis" id="xaut-options-kpis">
   <div class="options-kpi"><small>Max Pain</small><strong>N/A</strong></div><div class="options-kpi"><small>OI PCR</small><strong>N/A</strong></div><div class="options-kpi"><small>Call GEX Wall</small><strong>N/A</strong></div><div class="options-kpi"><small>Put GEX Wall</small><strong>N/A</strong></div><div class="options-kpi"><small>IV Skew</small><strong>N/A</strong></div>
  </div>
  <div class="oi-expiry-layout" id="xaut-oi-expiry-layout">
   <aside class="oi-expiry-summary" id="xaut-front-expiry-summary" aria-label="XAUT active expiry summary"></aside>
   <div class="options-chart-wrap"><h3>OPEN INTEREST BY STRIKE</h3><div id="xaut-options-chart"><div class="oi-chart-empty">Awaiting XAUT option snapshots…</div></div><div class="sub">Mirrored Call / Put OI · signed Δ OI badges in XAUT · dashed yellow line marks snapshot CMP</div></div>
   <aside class="oi-expiry-summary next" id="xaut-next-expiry-summary" aria-label="XAUT next expiry summary"></aside>
  </div>
 <section class="research-preview" id="xaut-research-preview" aria-label="Research preview RSOD and expected move observation only">
  <h3>RESEARCH PREVIEW · RSOD &amp; 1σ EXPECTED MOVE (OBSERVATION ONLY)</h3>
  <div class="preview-note">In-memory from fetched option snapshots · stored IV only; bid/ask not available for quote-spread verification</div>
  <div class="preview-content">Awaiting option snapshots…</div>
 </section>
 </section>
</section>
<details class="archive-drawer section" id="xaut-research-archive"><summary>RESEARCH ARCHIVE · REPEATED CONFLUENCE &amp; HISTORICAL DIAGNOSTICS</summary>
<section class="panel section confluence-panel" id="xaut-confluence-panel">
 <div class="ladder-heading"><div><h2>LIVE BAR-CLOSE CONFLUENCE SYNTHESIS · 30M</h2><div class="sub">Completed candles only · descriptive context, not trade instructions</div></div><span class="pill">OBSERVATION</span></div>
 <div class="confluence-grid">
  <article class="confluence-card"><h3>1 · Auction Location</h3><div id="xaut-confluence-auction">Waiting for completed auction…</div></article>
  <article class="confluence-card"><h3>2 · Slope & Sub-Session Flow</h3><div id="xaut-confluence-slope">Waiting for 30m indicators…</div></article>
  <article class="confluence-card"><h3>3 · Futures OI Flow</h3><div id="xaut-confluence-oi">Waiting for aligned OI…</div></article>
  <article class="confluence-card"><h3>4 · Options Regime</h3><div id="xaut-confluence-options">Waiting for expiry snapshots…</div></article>
 </div>
</section>
</details>
 <footer>XAUTUSD · Delta India PRICE / OI 30m candles · two nearest active option expiries · read-only observation. No retired playbook or Gamma Blast UI dependency.</footer>
</section>

<div id="btc-view">
<section class="panel section mentor-hero" id="auction-intelligence-panel" aria-label="Auction Intelligence Mentor · BTCUSD independent observer">
 <div class="shadow-v2-header ladder-heading">
  <div><h2>BTC AUCTION STATE OBSERVER</h2>
   <div class="sub">BTCUSD · completed 30m auction observations · descriptive research · no trade instructions or order routing</div>
  </div><span class="pill">RESEARCH · SHADOW ONLY</span>
 </div>
 <section class="aie-learning-brief" id="aie-learning-brief" aria-label="AI mentor learning summary">
  <div class="aie-learning-kicker">CONTINUOUS OBSERVATION · COMPLETED 30M CANDLES</div>
  <h2 id="aie-learning-title">Waiting for the latest completed auction</h2>
  <p id="aie-learning-summary">The latest close is compared with developing value. Earlier outside-value excursions are shown separately from the current state.</p>
  <div class="aie-learning-grid">
   <article><small>WHERE IS PRICE?</small><strong id="aie-learning-location">Awaiting evidence</strong><span id="aie-learning-location-detail">Completed 30m close and developing value relationship.</span></article>
   <article><small>WHAT DOES IT MEAN?</small><strong id="aie-learning-meaning">Not yet assessed</strong><span id="aie-learning-meaning-detail">Auction location compares the latest close with developing value; structure compares confirmed swing highs and lows over time.</span></article>
   <article><small>NEXT STRUCTURAL OBSERVATION</small><strong id="aie-learning-watch">Awaiting scenario conditions</strong><span id="aie-learning-watch-detail">A developing swing remains provisional until its later completed-candle confirmation condition occurs.</span></article>
  </div>
  <div class="aie-learning-caution" id="aie-learning-caution">Research only. The developing TPO profile is provisional and is not certified for canonical AMT V1.7 parity.</div>
 </section>
 <div class="shadow-v2-grid" id="aie-kpis">
  <div class="shadow-v2-card">Waiting for first ledger report…</div>
 </div>
 <div class="mentor-processing-status" id="aie-processing-status" aria-live="polite">Waiting for the first report; candle timing is not yet anchored.</div>
 <details class="research-preview aie-source-narrative">
  <summary>Technical source narrative · original observer text</summary>
  <div id="aie-narrative" aria-live="polite">Waiting for the first completed report.</div>
 </details>
 <section class="mentor-scenario-section" aria-label="Structural events">
  <h3>STRUCTURAL EVENTS · OBSERVATION ONLY</h3>
  <div class="sub">Confirmed and developing price-structure events from completed 30-minute candles. No trade instructions or shadow admissions are generated here.</div>
  <div class="mentor-scenario-grid" id="aie-structural-events-list"><div class="mentor-scenario-card">Waiting for structural observations.</div></div>
 </section>
 <details class="research-preview" id="aie-legacy-shadow-scenario-review">
  <summary>Separate shadow scenario review · legacy human-review workflow</summary>
  <section class="mentor-scenario-section" aria-label="Separate legacy shadow scenario review">
   <h3>SHADOW SCENARIO REVIEW · SEPARATE WORKFLOW</h3>
   <div class="sub">This review surface belongs to the existing human-approved shadow-trade lifecycle. The continuous auction observer does not create or approve directional scenarios.</div>
   <div class="mentor-scenario-grid" id="aie-scenarios"><div class="mentor-scenario-card">No legacy scenario payload.</div></div>
   <details class="aie-shared-evidence" id="aie-shared-evidence-details">
    <summary>Shared evidence used across scenarios · timestamps and source notes</summary>
    <div id="aie-shared-evidence">Waiting for timestamped evidence.</div>
   </details>
  </section>
 </details>
 <div class="mentor-evidence-grid"><div class="mentor-evidence-item"><h3>OBSERVED EVIDENCE &amp; DATA QUALITY</h3><div class="sub" id="aie-evidence">Evidence and data-quality details will appear here.</div></div><div class="mentor-evidence-item"><h3>ALTERNATIVE HYPOTHESES / COUNTER-EVIDENCE</h3><div class="sub" id="aie-hypotheses">No alternative hypotheses supplied yet.</div></div></div>
 <details class="research-audit"><summary>Reference engine comparisons · audit detail</summary>
 <h3>INDEPENDENT READING VS REFERENCE ENGINES</h3>
 <div class="scroll"><table><thead><tr><th>Reference</th><th>As Of</th><th>Reference State</th><th>Mentor State</th><th>Comparison</th><th>Note</th></tr></thead>
 <tbody id="aie-disagreements"><tr><td colspan="6">Waiting for first comparison record…</td></tr></tbody></table></div>
 </details>
 <div class="sub" id="aie-status">Ledger status: waiting…</div>
</section>


<section class="panel section market-group" id="btc-shadow-trade-manager" aria-label="BTCUSD Shadow Trade Manager">
 <div class="ladder-heading"><div><h2>BTCUSD · SHADOW TRADE MANAGER</h2><div class="sub">Human-approved scenarios only · finalized 30m lifecycle · no orders / no capital</div></div><span class="pill">SHADOW ONLY · $0</span></div>
 <div class="shadow-v2-grid" id="shadow-trade-counts"></div>
 <div id="shadow-trade-status" class="sub">Loading AIE shadow-trade ledger…</div>
 <div id="shadow-trade-pending-reviews" class="mentor-scenario-grid"></div>
 <div id="shadow-trade-cards" class="mentor-scenario-grid"><div class="mentor-scenario-card">Awaiting trade ledger.</div></div>
</section>

<section class="panel section market-group" id="btc-auction-map"><div class="ladder-heading"><div><h2>AUCTION MAP</h2><div class="sub">BTCUSD · Prior and developing value, sub-session progression and completed-candle structure.</div></div><span class="pill">PRICE / AMT FIRST</span></div>
<div class="context-chart-grid btc-context-grid">
<section class="panel section ladder-card" id="btc-value-ladder-card" aria-label="BTCUSD prior and developing value ladder">
 <div class="ladder-heading"><div><h2>VALUE LADDER · PRIOR VS LIVE DEVELOPING</h2><div class="sub">BTCUSD · Prior VAH/VAL are historical profile boundary references only</div></div><span class="pill">READ-ONLY</span></div>
 <div class="ladder-metrics" id="btc-ladder-metrics"></div><div class="ladder-plot" id="btc-ladder-plot" aria-live="polite"></div>
 <div class="sub ladder-note">Prior VAH / VAL are frozen historical profile boundaries, not automatic entry signals. Developing values use completed current-session candles only.</div>
</section>
<section class="panel section">
 <h3>SUB-SESSION VALUE PROGRESSION (UTC / IST)</h3>
 <div class="scroll"><table><thead><tr><th>Sub-Session</th><th>Candles</th><th>Open</th><th>High</th><th>Low</th><th>Close</th><th>VAL</th><th>POC</th><th>VAH</th><th>Value Step</th></tr></thead><tbody id="subsession-value-progression"><tr><td colspan="10">Loading today’s completed candles…</td></tr></tbody></table></div>
 <div class="sub" id="live-swing-vs-prior">Live intraday swing vs prior completed auction: awaiting completed candles</div><div class="sub structure-status amber" id="btc-prior-structure-status">PRIOR STRUCTURE UNAVAILABLE</div>
 <div class="sub">Range development only; factual comparison of completed 30m candles, no directional prediction</div>
</section>
</div>
</section>
<section class="panel section market-group" id="btc-evidence-context"><div class="ladder-heading"><div><h2>EVIDENCE &amp; CONTEXT</h2><div class="sub">Price / AMT → Futures OI → Options. Derivatives are descriptive context, not standalone signals.</div></div><span class="pill">OBSERVATION ONLY</span></div>
<section class="grid">
 <div class="panel"><h2>Latest BTC price</h2><div class="metric" id="price">—</div><div class="sub" id="price-time">—</div></div>
 <div class="panel"><h2>Causal discovery</h2><div class="metric" id="discovery">—</div><div class="sub">Completed 30m closes only</div></div>
 <div class="panel"><h2>Live OI class</h2><div class="metric" id="oi-class">—</div><div class="sub" id="oi-delta">—</div></div>
 
</section>
<section class="panel section" id="options-oi-card">
 <div class="ladder-heading"><div><h2>OPTIONS OI · EXPIRY & STRIKE CONTEXT</h2>
 <div class="sub">Delta India live chain snapshots · descriptive OI context only; not directional or execution signals</div></div><span class="pill">READ-ONLY</span></div>
 <div class="sub" id="options-oi-status">Loading options chain snapshot…</div>
 <div class="options-kpis" id="options-oi-kpis" aria-label="Front and next expiry options context">
  <div class="options-kpi"><small>Local-window Max Pain (ATM ±18)</small><strong>N/A</strong></div>
  <div class="options-kpi"><small>Local BTC OI PCR</small><strong>N/A</strong></div>
  <div class="options-kpi"><small>Call OI Wall · ATM ±18</small><strong>N/A</strong></div>
  <div class="options-kpi"><small>Put OI Wall · ATM ±18</small><strong>N/A</strong></div>
  <div class="options-kpi"><small>0-DTE · Front Expiry · 25Δ IV Skew</small><strong>N/A</strong></div>
  <div class="options-kpi"><small>1-DTE · Next Expiry · 25Δ IV Skew</small><strong>N/A</strong></div>
 </div>
 <div class="oi-expiry-layout" id="btc-oi-expiry-layout">
  <aside class="oi-expiry-summary" id="btc-front-expiry-summary" aria-label="BTC active expiry summary"></aside>
  <div class="options-chart-wrap"><h3>OPEN INTEREST BY STRIKE</h3>
   <div id="options-oi-strike-chart" aria-live="polite"><div class="oi-chart-empty">Awaiting options snapshots…</div></div>
   <div class="sub" id="options-oi-chart-subtitle">Front expiry · ATM ±18 (37-strike) · Call OI (green) and Put OI (red); dashed yellow line marks exact snapshot CMP.</div>
   <div class="sub" id="options-oi-quality">Snapshot freshness and Call/Put strike coverage pending…</div>
  </div>
  <aside class="oi-expiry-summary next" id="btc-next-expiry-summary" aria-label="BTC next expiry summary"></aside>
 </div>
 <div class="sub">PCR = put OI / call OI in the selected BTC ATM ±18 strike window. Walls are highest observed OI in that same window. Missing comparison snapshots are not inferred.</div>
 <section class="research-preview" id="btc-research-preview" aria-label="Research preview RSOD and expected move observation only">
  <h3>RESEARCH PREVIEW · RSOD &amp; 1σ EXPECTED MOVE (OBSERVATION ONLY)</h3>
  <div class="preview-note">In-memory from fetched option snapshots · stored IV only; bid/ask not available for quote-spread verification</div>
  <div class="preview-content">Awaiting option snapshots…</div>
 </section>
</section>
</section>




<section class="panel section confluence-panel" id="btc-confluence-panel">
 <div class="ladder-heading"><div><h2>LIVE BAR-CLOSE CONFLUENCE SYNTHESIS · 30M</h2><div class="sub">Completed candles only · descriptive context, not trade instructions</div></div><span class="pill">OBSERVATION</span></div>
 <div class="confluence-grid">
  <article class="confluence-card"><h3>1 · Auction Location</h3><div id="btc-confluence-auction">Waiting for completed auction…</div></article>
  <article class="confluence-card"><h3>2 · Slope & Sub-Session Flow</h3><div id="btc-confluence-slope">Waiting for 30m indicators…</div></article>
  <article class="confluence-card"><h3>3 · Futures OI Flow</h3><div id="btc-confluence-oi">Waiting for aligned OI…</div></article>
  <article class="confluence-card"><h3>4 · Options Regime</h3><div id="btc-confluence-options">Waiting for expiry snapshots…</div></article>
 </div>
</section>

<footer>Research-only. No order routing, alerts, or execution. Developing values show persisted candle-by-candle V1.7 snapshots; live price and causal state use the latest available completed source candles. Manual refresh only; no automatic database polling.</footer>
</div><!-- /btc-view -->
</main>
<script>window.AIE_CSRF_TOKEN=__AIE_CSRF_TOKEN__;
let activeMarket='btc';
let latestBtcOverview=null,latestBtcOptions=null;
let latestXautOverview=null,latestXautOptions=null;
let latestNiftyOverview=null,latestNiftyOptions=null;
function setText(id,val){const el=document.getElementById(id);if(el)el.textContent=val;}
// Shared null-safe formatter for renderers that execute outside refresh-local scopes.
function n(v){return v===null||v===undefined||!Number.isFinite(Number(v))?'N/A':Number(v).toLocaleString('en-US',{maximumFractionDigits:2});}

function renderConfluence(market,overview,options){
 if(!overview)return;
 const put=(suffix,html,label='OBSERVED',tone='neutral')=>{const el=document.getElementById(market+'-confluence-'+suffix);if(el)el.innerHTML=html.replace('<div class="primary">','<div class="primary"><span class="status-pill '+tone+'">'+escHtml(label)+'</span>');};
 const n=v=>v===null||v===undefined||!Number.isFinite(Number(v))?'N/A':Number(v).toLocaleString('en-US',{maximumFractionDigits:2});
 const prior=market==='btc'?(overview.prior_profile||{}):(overview.prior||{});
 const vah=prior.vah_upper??prior.vah??null,val=prior.val_lower??prior.val??null;
 const poc=prior.poc??(prior.poc_lower!==undefined&&prior.poc_upper!==undefined?(Number(prior.poc_lower)+Number(prior.poc_upper))/2:null);
 const cmp=market==='btc'?overview.live?.price?.close_value:(overview.latest_price?.close??overview.canonical_cmp?.close);
 const range=market==='btc'?overview.auction_context?.live_intraday_swing?.current_range:overview.current_range;
 const priorRange=market==='btc'?overview.auction_context?.live_intraday_swing?.prior_range:overview.prior_range;
 let location='Prior value unavailable';
 if(cmp!==null&&cmp!==undefined&&vah!==null&&val!==null){
  if(Number(cmp)>Number(vah))location='Above prior VAH · breakout area';
  else if(Number(cmp)<Number(val))location='Below prior VAL · breakdown area';
  else if(range&&priorRange&&range.high!==null&&range.low!==null&&priorRange.high!==null&&priorRange.low!==null&&Number(range.high)<=Number(priorRange.high)&&Number(range.low)>=Number(priorRange.low))location='Inside-day balance';
  else location='Within prior value · balance / stasis';
 }
 put('auction','<div class="primary">'+escHtml(location)+'</div><div class="secondary">VAH (upper value) '+n(vah)+' · POC (point of control) '+n(poc)+' · VAL (lower value) '+n(val)+'<br>Latest completed close '+n(cmp)+(prior.session_date?' · Profile '+escHtml(prior.session_date):'')+'</div>',location==='Prior value unavailable'?'UNAVAILABLE':(location==='Inside-day balance'||location.startsWith('Within prior value')?'IN VALUE':'OUTSIDE VALUE'),location==='Prior value unavailable'?'neutral':(location==='Inside-day balance'||location.startsWith('Within prior value')?'cyan':'amber'));
 const slope=overview.slope_context||{},regime=slope.status==='WARMING'?'WARMING':(slope.display_label||({GREEN:'GREEN',RED:'RED',FLAT:'YELLOW'}[slope.regime]||'UNAVAILABLE'));
 let step=overview.subsession_value_step;
 if(!step){const rows=overview.subsession_value_progression||overview.intraday_value_progression||[];step=rows.length?rows[rows.length-1].value_step:null;}
 const stepLabel=step==='STEP_UP'?'Value stepping above the previous range':step==='STEP_DOWN'?'Value stepping below the previous range':step==='OVERLAP'?'Value overlapping the previous range':'UNAVAILABLE';
 put('slope','<div class="primary">30m slope: '+escHtml(regime)+'</div><div class="secondary">GREEN = rising · RED = falling · YELLOW = flat / mixed<br>'+escHtml(stepLabel)+'<br>EMA19 '+n(slope.ema19)+' · Wilder ATR20 '+n(slope.atr20)+' · NormSlope '+n(slope.norm_slope)+'</div>',regime,regime==='GREEN'?'green':regime==='RED'?'red':regime==='YELLOW'?'amber':'neutral');
 const oi=overview.futures_oi_flow||{};
 if(oi.status!=='READY')put('oi','<div class="primary">Futures OI feed unavailable</div><div class="secondary">'+escHtml(oi.reason||'No aligned 30m Futures OI series for this spot feed')+'</div>','UNAVAILABLE','neutral');
 else put('oi','<div class="primary">'+escHtml(oi.classification==='NEW_POSITIONING'?'OI expanding · new positioning':oi.classification==='UNWINDING'?'OI contracting · position reduction':'OI unchanged')+'</div><div class="secondary">30m Δ OI '+(oi.delta_30m>0?'+':'')+n(oi.delta_30m)+' · Session Δ OI '+(oi.delta_session>0?'+':'')+n(oi.delta_session)+'<br>ΔOI = change in Futures Open Interest. Rising can indicate new positioning; falling indicates position reduction, not directional proof.</div>',oi.classification==='NEW_POSITIONING'?'NEW POSITIONING':oi.classification==='UNWINDING'?'UNWINDING':'FLAT',oi.classification==='NEW_POSITIONING'?'cyan':oi.classification==='UNWINDING'?'amber':'neutral');
 if(!options){put('options','<div class="primary">Options context unavailable</div><div class="secondary">Waiting for the latest aligned expiry snapshots.</div>','UNAVAILABLE','neutral');return;}
 let expiries=market==='btc'?(options.expiry_metrics||[]):(options.expiries||[]);
 let front=expiries[0]||(market==='nifty'?options.metrics:null);
 let next=expiries[1]||(market==='nifty'?options.next_expiry:null);
 const wallLines=(label,walls)=>'<div class="wall-line"><b>'+label+'</b> '+((walls||[]).length?(walls||[]).map((w,i)=>'#'+(i+1)+' '+n(w.strike_price)+' · ΔOI '+(w.change_in_oi_30m>0?'+':'')+n(w.change_in_oi_30m)+' · '+escHtml(w.status||'UNAVAILABLE')).join(' · '):'N/A')+'</div>';
 const skew=row=>{const value=row?(row.rr25??row.iv_skew):null;return value===null||value===undefined?'N/A':(Number(value)>0?'+':'')+n(value)+' vol pts';};
 const expiryLabel=(row,rank)=>{if(market!=='btc'){const raw=row&&(row.expiry_date||row.expiry_ts);if(!raw)return 'Rank '+rank;const day=String(raw).slice(0,10),today=new Date().toISOString().slice(0,10);const days=Math.round((Date.parse(day+'T00:00:00Z')-Date.parse(today+'T00:00:00Z'))/86400000);return days===0?'0-DTE':days===1?'1-DTE':'Rank '+rank+' · '+days+'d';}if(!row||!row.expiry_ts||!row.snapshot_ts)return 'Rank '+rank;const expiryMs=Date.parse(row.expiry_ts),snapshotMs=Date.parse(row.snapshot_ts);if(!Number.isFinite(expiryMs)||!Number.isFinite(snapshotMs))return 'Rank '+rank;const dte=Math.max(0,(expiryMs-snapshotMs)/86400000);const expiryText=new Date(expiryMs).toISOString().replace('T',' ').slice(0,16)+' UTC';return (rank===1?'Front':'Next')+' · '+dte.toFixed(2)+' DTE · expires '+expiryText;};
 const maxPain=front?(front.max_pain??front.max_pain_price):null;
 const maxLabel=front?(front.max_pain_label||'Expiry Reference / OI-Derived Estimate'):'Expiry Reference / OI-Derived Estimate';
 put('options','<div class="primary">'+expiryLabel(front,1)+' 25Δ RR25: '+skew(front)+' · '+expiryLabel(next,2)+': '+skew(next)+'</div>'+
  wallLines((market==='btc'?'Call OI walls · ATM ±18 (37-strike)':'Call GEX walls')+' · '+expiryLabel(front,1),front&&front.call_gex_walls)+
  wallLines((market==='btc'?'Put OI walls · ATM ±18 (37-strike)':'Put GEX walls')+' · '+expiryLabel(front,1),front&&front.put_gex_walls)+
  '<div class="secondary">Max Pain '+n(maxPain)+' · '+escHtml(maxLabel)+'<br>'+(market==='btc'?'Gamma-weighted OI concentration is unsigned (gamma × OI × spot²); it is not signed dealer GEX. ':'Gamma × OI estimates option concentration. ')+'Wall ΔOI is the recent change. HOLDING means OI did not fall; REDUCING means it fell.'+
  (market==='nifty'?'<br>Synthetic forward '+n(front&&front.synthetic_forward)+' · '+escHtml(front&&front.greeks_method||'Black-76 unavailable')+' · matched pairs '+n(front&&front.synthetic_forward_pair_count):'')+'</div>',front?'AVAILABLE':'UNAVAILABLE',front?'cyan':'neutral');
}
function selectMarket(market){
 activeMarket=market;
 document.getElementById('auction-intelligence-panel').hidden=market!=='btc';
 document.getElementById('btc-view').hidden=market!=='btc';
 document.getElementById('nifty-view').hidden=market!=='nifty';
 document.getElementById('xaut-view').hidden=market!=='xaut';
 document.getElementById('tab-btc').classList.toggle('active',market==='btc');
 document.getElementById('tab-nifty').classList.toggle('active',market==='nifty');
 document.getElementById('tab-xaut').classList.toggle('active',market==='xaut');
 refreshActiveMarket().catch(e=>setText(market==='xaut'?'xaut-options-status':market==='nifty'?'nifty-developing-status':'asof',market.toUpperCase()+' data unavailable: '+e.message));
}
function expirySummaryHtml(title,expiry,callOi,putOi,ratio,callWall,putWall,unavailable=false,spot=null,notionalMultiplier=1){
 const value=v=>v===null||v===undefined||!Number.isFinite(Number(v))?'N/A':Number(v).toLocaleString('en-US',{maximumFractionDigits:2});
 const usdNotional=oi=>spot===null||spot===undefined||oi===null||oi===undefined||!Number.isFinite(Number(oi)*Number(spot)*notionalMultiplier)?'N/A':'$'+new Intl.NumberFormat('en-US',{notation:'compact',maximumFractionDigits:2}).format(Number(oi)*Number(spot)*notionalMultiplier);
 const oiValue=oi=>value(oi)+(usdNotional(oi)==='N/A'?'':' ('+usdNotional(oi)+')');
 const wall=v=>v&&v.strike_price!==undefined?value(v.strike_price)+' · '+oiValue(v.oi_btc):'N/A';
 return '<h4>'+escHtml(title)+'</h4><div class="expiry-date">'+escHtml(expiry||'N/A')+'</div><dl>'+
  '<div><dt>Call OI</dt><dd>'+oiValue(callOi)+'</dd></div>'+
  '<div><dt>Put OI</dt><dd>'+oiValue(putOi)+'</dd></div>'+
  '<div><dt>Put / Call</dt><dd>'+value(ratio)+'</dd></div>'+
  '<div><dt>Largest Call OI</dt><dd>'+wall(callWall)+'</dd></div>'+
  '<div><dt>Largest Put OI</dt><dd>'+wall(putWall)+'</dd></div></dl>'+
  (unavailable?'<div class="sub">Next-expiry summary unavailable in this snapshot.</div>':'');
}
function renderNiftyExpirySummaries(data,metrics){
 const rows=data.strikes||[];
 const calls=rows.reduce((sum,r)=>sum+(Number(r.call_oi)||0),0);
 const puts=rows.reduce((sum,r)=>sum+(Number(r.put_oi)||0),0);
 const cw=rows.reduce((best,r)=>!best||(Number(r.call_oi)||0)>(Number(best.call_oi)||0)?r:best,null);
 const pw=rows.reduce((best,r)=>!best||(Number(r.put_oi)||0)>(Number(best.put_oi)||0)?r:best,null);
 document.getElementById('nifty-front-expiry-summary').innerHTML=expirySummaryHtml('Active Expiry',data.expiry_date,calls,puts,metrics.local_pcr,cw?{strike_price:cw.strike_price,oi_btc:cw.call_oi}:null,pw?{strike_price:pw.strike_price,oi_btc:pw.put_oi}:null);
 const next=data.next_expiry;
 document.getElementById('nifty-next-expiry-summary').innerHTML=expirySummaryHtml('Next Expiry',
  next&&next.expiry_date,next&&next.total_call_oi,next&&next.total_put_oi,next&&next.pcr,
  next?{strike_price:next.largest_call_strike,oi_btc:next.largest_call_oi}:null,
  next?{strike_price:next.largest_put_strike,oi_btc:next.largest_put_oi}:null,!next);
}
async function refreshNiftyOptions(){
 const status=document.getElementById('nifty-options-status');
 try{
  const r=await fetch('/api/nifty-options-oi',{cache:'no-store'});if(!r.ok)throw new Error('API '+r.status);
  const d=await r.json(),m=d.metrics||{};
  latestNiftyOptions=d;renderResearchPreview('nifty-research-preview',d.research_preview);renderConfluence('nifty',latestNiftyOverview,latestNiftyOptions);
  if(d.status!=='READY'){
   status.textContent=d.reason||'NIFTY options context unavailable';
   document.getElementById('nifty-options-chart').innerHTML='<div class="oi-chart-empty">NIFTY option-chain context unavailable · N/A</div>';
   document.getElementById('nifty-front-expiry-summary').innerHTML=expirySummaryHtml('Active Expiry','N/A',null,null,null,null,null,true);
   document.getElementById('nifty-next-expiry-summary').innerHTML=expirySummaryHtml('Next Expiry','Not supplied',null,null,null,null,null,true);
   return;
  }
  const n=v=>v===null||v===undefined?'N/A':Number(v).toLocaleString('en-IN',{maximumFractionDigits:2});
  renderNiftyExpirySummaries(d,m);
  const card=(label,value)=>'<div class="options-kpi"><small>'+escHtml(label)+'</small><strong>'+escHtml(value)+'</strong></div>';
  document.getElementById('nifty-options-kpis').innerHTML=card('Local Max Pain',n(m.max_pain))+card('Local OI PCR',n(m.local_pcr))+card('Largest Call OI Wall',n(m.call_oi_wall))+card('Largest Put OI Wall',n(m.put_oi_wall))+card('25Δ Risk Reversal',m.rr25==null?'N/A':(m.rr25>0?'+':'')+n(m.rr25)+' vol pts');
  const rows=d.strikes||[],spot=Number(d.spot_price),max=Math.max(1,...rows.flatMap(x=>[Number(x.call_oi)||0,Number(x.put_oi)||0]));
  if(!rows.length){document.getElementById('nifty-options-chart').innerHTML='<div class="oi-chart-empty">No strike rows</div>';return;}
  const changes=d.changes||[],baseline=changes.some(x=>x.baseline==='30m')?'30m':'session_open';
  const changeMap=new Map(changes.filter(x=>x.baseline===baseline&&Math.abs(Number(x.change_in_oi)||0)>=5000)
   .map(x=>[String(x.option_type)+':'+Number(x.strike_price),Number(x.change_in_oi)]));
  const top=24,rowH=27,height=top+rows.length*rowH+12;let svg='<svg class="oi-chart-svg" viewBox="0 0 1000 '+height+'" role="img" aria-label="NIFTY Call and Put open interest by strike with significant 30-minute change badges"><line class="oi-zero" x1="500" y1="18" x2="500" y2="'+(height-8)+'"/>';
  rows.slice().sort((a,b)=>Number(b.strike_price)-Number(a.strike_price)).forEach((x,i)=>{const y=top+i*rowH+4,c=Number(x.call_oi)||0,p=Number(x.put_oi)||0,cw=c/max*330,pw=p/max*330;svg+='<rect class="oi-call-bar" x="500" y="'+y+'" width="'+cw.toFixed(1)+'" height="17" rx="3"/><rect class="oi-put-bar" x="'+(500-pw).toFixed(1)+'" y="'+y+'" width="'+pw.toFixed(1)+'" height="17" rx="3"/><text class="oi-strike-label" x="500" y="'+(y-2)+'" text-anchor="middle">'+n(x.strike_price)+'</text>';
   for(const side of ['CE','PE']){const delta=changeMap.get(side+':'+Number(x.strike_price));if(delta===undefined)continue;
    const badge=(delta>0?'+':'')+n(delta)+' lots',isCall=side==='CE',bx=isCall?Math.max(504,Math.min(904,500+cw+6)):Math.max(2,Math.min(410,500-pw-96)),pillClass=isCall?'call':'put';
    svg+='<rect class="oi-change-pill '+pillClass+'" x="'+bx.toFixed(1)+'" y="'+(y-1)+'" width="92" height="19" rx="8"/><text class="oi-change-text '+pillClass+'" x="'+(bx+46).toFixed(1)+'" y="'+(y+13)+'" text-anchor="middle">'+escHtml(badge)+'</text>';
   }
  });

  const lo=Math.min(...rows.map(x=>Number(x.strike_price))),hi=Math.max(...rows.map(x=>Number(x.strike_price))),cmpY=top+(hi-spot)/(hi-lo||1)*(rows.length*rowH);
  svg+='<line class="oi-cmp-line" x1="18" y1="'+cmpY.toFixed(1)+'" x2="982" y2="'+cmpY.toFixed(1)+'"/><rect class="oi-cmp-tag" x="850" y="'+(cmpY-11).toFixed(1)+'" width="132" height="22" rx="5"/><text class="oi-cmp-text" x="916" y="'+(cmpY+4).toFixed(1)+'" text-anchor="middle">CMP '+n(spot)+'</text></svg>';
  document.getElementById('nifty-options-chart').innerHTML=svg;
  observeOiChart(document.getElementById('nifty-options-chart'));
  const b=d.baseline_status||{};status.textContent='Expiry '+d.expiry_date+' · Spot '+n(spot)+' · Snapshot '+new Date(d.snapshot_ts).toISOString().replace('T',' ').slice(0,19)+' UTC · ~30m '+(b['30m']?'available':'unavailable')+' · Session open '+(b.session_open?'available':'unavailable')+' · 25Δ bracket '+(m.rr25_status||'UNAVAILABLE');
 }catch(e){status.textContent='NIFTY options context unavailable: '+e.message;document.getElementById('nifty-front-expiry-summary').innerHTML=expirySummaryHtml('Active Expiry','N/A',null,null,null,null,null,true);document.getElementById('nifty-next-expiry-summary').innerHTML=expirySummaryHtml('Next Expiry','Not supplied',null,null,null,null,null,true);}
}
async function refreshNiftyOptionsSafe(){return refreshNiftyOptions();}
async function refreshNifty(){
 await refreshNiftyOptionsSafe();
 const r=await fetch('/api/nifty-overview',{cache:'no-store'});if(!r.ok)throw new Error('API '+r.status);
 const d=await r.json(),p=d.prior||{},v=d.developing||{},cr=d.current_range||{},pr=d.prior_range||{},px=d.latest_price||{};latestNiftyOverview=d;renderConfluence('nifty',latestNiftyOverview,latestNiftyOptions); renderValueLadder('nifty',d.value_ladder);
 setText('nifty-price',fmt(px.close));
 setText('nifty-price-time',px.timestamp?(px.source_label||'Spot')+' · '+new Date(px.timestamp).toISOString().slice(0,16)+' UTC':'No current spot available');
 setText('nifty-session-date',p.session_date?'Session '+p.session_date:'No persisted completed session');
 setText('nifty-close-location',p.close_location||'—');
 setText('nifty-migration',p.value_migration||'—');
 setText('nifty-range-structure',p.range_structure||'—');
 setText('nifty-current-high',fmt(cr.high));setText('nifty-current-low',fmt(cr.low));
 setText('nifty-prior-range',pr.high===undefined?'—':fmt(pr.low)+' – '+fmt(pr.high));
 setText('nifty-range-status',cr.high===undefined?'Current completed-candle range unavailable.':'Current completed-candle range '+fmt(cr.low)+' – '+fmt(cr.high)+(pr.high===undefined?'':' vs prior '+fmt(pr.low)+' – '+fmt(pr.high)));
 const ns=d.live_intraday_swing||{},nps=ns.prior_structure_status||{},ni=nps.inflection||{};
 setText('nifty-range-classification','LIVE RANGE STRUCTURE · '+(ns.label||'Unavailable'));
 setText('nifty-prior-structure-status',(nps.label||'PRIOR STRUCTURE UNAVAILABLE')+(ni.price_name?' · '+ni.price_name+' '+fmt(ni.price)+' · '+ni.value_name+' '+fmt(ni.value):''));
 document.getElementById('nifty-prior-structure-status').className='sub structure-status '+(nps.status==='BROKEN'?'red':nps.status==='INTACT'?'green':'amber');
 const progression=d.intraday_value_progression||[];
 document.getElementById('nifty-intraday-value-progression').innerHTML=progression.map(s=>
  '<tr><td>'+escHtml(s.session)+'</td><td>'+s.candles+'</td><td>'+fmt(s.open)+'</td><td>'+fmt(s.high)+'</td><td>'+fmt(s.low)+'</td><td>'+fmt(s.close)+'</td><td>'+fmt(s.val)+'</td><td>'+fmt(s.poc)+'</td><td>'+fmt(s.vah)+'</td><td>'+escHtml(s.value_step)+'</td></tr>'
 ).join('')||'<tr><td colspan="10">No completed NSE brackets available</td></tr>';
}



function xautExpirySummary(title,row,spot){
 if(!row){return '<h4>'+title+'</h4><div class="expiry-date">N/A</div><div class="sub">Expiry summary unavailable.</div>';}
 const n=v=>v===null||v===undefined?'N/A':Number(v).toLocaleString('en-US',{maximumFractionDigits:4});
 const usdNotional=oi=>spot===null||spot===undefined||oi===null||oi===undefined||!Number.isFinite(Number(oi)*1000*Number(spot))?'N/A':'$'+new Intl.NumberFormat('en-US',{notation:'compact',maximumFractionDigits:2}).format(Number(oi)*1000*Number(spot));
 const oiValue=oi=>n(oi)+(usdNotional(oi)==='N/A'?'':' ('+usdNotional(oi)+')');
 const largest=(strike,oi)=>strike===null||strike===undefined||oi===null||oi===undefined?'N/A':n(strike)+' · '+oiValue(oi);
 return '<h4>'+title+'</h4><div class="expiry-date">'+escHtml(row.expiry_date)+'</div><dl>'+
 '<div><dt>Call OI</dt><dd>'+oiValue(row.call_oi)+'</dd></div><div><dt>Put OI</dt><dd>'+oiValue(row.put_oi)+'</dd></div>'+
 '<div><dt>Put / Call</dt><dd>'+n(row.pcr)+'</dd></div>'+
 '<div><dt>Largest Call OI</dt><dd>'+largest(row.largest_call_strike,row.largest_call_oi)+'</dd></div>'+
 '<div><dt>Largest Put OI</dt><dd>'+largest(row.largest_put_strike,row.largest_put_oi)+'</dd></div></dl>';
}
async function refreshXautOptions(){
 const status=document.getElementById('xaut-options-status');
 try{
  const r=await fetch('/api/xaut-options',{cache:'no-store'});if(!r.ok)throw new Error('API '+r.status);
  const d=await r.json();
  latestXautOptions=d;renderResearchPreview('xaut-research-preview',d.research_preview);renderConfluence('xaut',latestXautOverview,latestXautOptions);
  if(d.status!=='READY'){status.textContent=d.reason||'XAUT options unavailable';return;}
  const expiries=d.expiries||[],m=expiries[0]||{},next=expiries[1]||{};
  document.getElementById('xaut-front-expiry-summary').innerHTML=xautExpirySummary('Active Expiry',m,d.spot_price);
  document.getElementById('xaut-next-expiry-summary').innerHTML=xautExpirySummary('Next Expiry',next,d.spot_price);
  const n=v=>v===null||v===undefined?'N/A':Number(v).toLocaleString('en-US',{maximumFractionDigits:4});
  const card=(label,value)=>'<div class="options-kpi"><small>'+escHtml(label)+'</small><strong>'+escHtml(value)+'</strong></div>';
  const skewLabel='IV Skew · '+(m.iv_skew_label||'Unavailable');
  const skewValue=m.iv_skew==null?'N/A':(m.iv_skew>0?'+':'')+n(m.iv_skew)+' vol pts';
  const skewCard='<div class="options-kpi"><small>'+escHtml(skewLabel)+'</small><strong>'+escHtml(skewValue)+'</strong><small class="sub">'+escHtml(m.iv_skew_subtitle||'')+'</small></div>';
  const nextSkew=d.next_expiry_skew||next;
  const nextSkewValue=nextSkew.iv_skew==null?'N/A':(nextSkew.iv_skew>0?'+':'')+n(nextSkew.iv_skew)+' vol pts';
  const nextSkewCard=card('1-DTE · Next Expiry · 25Δ IV Skew',nextSkewValue);
  document.getElementById('xaut-options-kpis').innerHTML=
   card('Window Max Pain',n(m.max_pain))+card('OI PCR · Window',n(m.pcr))+card('Call GEX Wall · Window',n(m.call_gex_wall))+
   card('Put GEX Wall · Window',n(m.put_gex_wall))+skewCard+nextSkewCard;
  const rows=(d.strikes||[]).filter(x=>String(x.expiry_date)===String(m.expiry_date)).sort((a,b)=>b.strike_price-a.strike_price);
  if(!rows.length){document.getElementById('xaut-options-chart').innerHTML='<div class="oi-chart-empty">No active expiry strike rows</div>';return;}
  const max=Math.max(1,...rows.flatMap(x=>[x.call_oi,x.put_oi].map(v=>Number(v)||0)));
  const top=24,rowH=27,height=top+rows.length*rowH+12;let svg='<svg class="oi-chart-svg" viewBox="0 0 1000 '+height+'" role="img" aria-label="XAUT mirrored Call and Put open interest by strike">';
  svg+='<line class="oi-zero" x1="500" y1="18" x2="500" y2="'+(height-8)+'"/>';
  rows.forEach((x,i)=>{const y=top+i*rowH+4,c=Number(x.call_oi)||0,p=Number(x.put_oi)||0,cw=c/max*330,pw=p/max*330;
   svg+='<rect class="oi-call-bar" x="500" y="'+y+'" width="'+cw.toFixed(1)+'" height="17" rx="3"/><rect class="oi-put-bar" x="'+(500-pw).toFixed(1)+'" y="'+y+'" width="'+pw.toFixed(1)+'" height="17" rx="3"/><text class="oi-strike-label" x="500" y="'+(y-2)+'" text-anchor="middle">'+n(x.strike_price)+'</text>';
   for(const side of ['call','put']){const delta=x[side+'_change'];if(delta===null||delta===undefined)continue;const call=side==='call',bx=call?Math.max(504,Math.min(904,500+cw+6)):Math.max(2,Math.min(410,500-pw-96)),v=Number(delta);
    svg+='<rect class="oi-change-pill '+(call?'call':'put')+'" x="'+bx.toFixed(1)+'" y="'+(y-1)+'" width="92" height="19" rx="8"/><text class="oi-change-text '+(call?'call':'put')+'" x="'+(bx+46).toFixed(1)+'" y="'+(y+13)+'" text-anchor="middle">'+(v>0?'+':'')+n(v)+' XAUT</text>';
   }
  });
  const spot=Number(d.spot_price),lo=Math.min(...rows.map(x=>Number(x.strike_price))),hi=Math.max(...rows.map(x=>Number(x.strike_price))),cy=top+(hi-spot)/(hi-lo||1)*(rows.length*rowH);
  svg+='<line class="oi-cmp-line" x1="18" y1="'+cy.toFixed(1)+'" x2="982" y2="'+cy.toFixed(1)+'"/><rect class="oi-cmp-tag" x="850" y="'+(cy-11).toFixed(1)+'" width="132" height="22" rx="5"/><text class="oi-cmp-text" x="916" y="'+(cy+4).toFixed(1)+'" text-anchor="middle">CMP '+n(spot)+'</text></svg>';
  document.getElementById('xaut-options-chart').innerHTML=svg;observeOiChart(document.getElementById('xaut-options-chart'));
  status.textContent='Snapshot '+new Date(d.snapshot_ts).toISOString().replace('T',' ').slice(0,19)+' UTC · Spot '+n(spot)+' · active '+(m.expiry_date||'N/A')+' · next '+(next.expiry_date||'N/A')+' · GEX descriptive';
 }catch(e){status.textContent='XAUT options unavailable: '+e.message;}
}
async function refreshXaut(){
 await refreshXautOptions();
 const r=await fetch('/api/xaut-overview',{cache:'no-store'});if(!r.ok)throw new Error('API '+r.status);
 const d=await r.json();latestXautOverview=d;renderConfluence('xaut',latestXautOverview,latestXautOptions);renderValueLadder('xaut',d.value_ladder);
 const p=d.latest_price||{},oi=d.futures_oi||{};
 setText('xaut-price',fmt(p.close));
 setText('xaut-price-time',p.timestamp?'Candle '+new Date(p.timestamp).toISOString().slice(0,16)+' UTC':'No XAUT candle');
 setText('xaut-oi',fmt(oi.latest));
 setText('xaut-oi-delta',oi.delta===null?'Δ unavailable':'Δ '+fmt(oi.delta));
 const rows=d.subsession_value_progression||[];
 const progressionNode=document.getElementById('xaut-subsession-progression');
 if(progressionNode)progressionNode.innerHTML=rows.map(s=>'<tr><td>'+escHtml(s.session)+'</td><td>'+s.candles+'</td><td>'+fmt(s.open)+'</td><td>'+fmt(s.high)+'</td><td>'+fmt(s.low)+'</td><td>'+fmt(s.close)+'</td><td>'+fmt(s.val)+'</td><td>'+fmt(s.poc)+'</td><td>'+fmt(s.vah)+'</td><td>'+escHtml(s.value_step)+'</td></tr>').join('')||'<tr><td colspan="10">No completed XAUT candles available</td></tr>';
}

function escHtml(value){return String(value??'').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));}
function ladderNumber(v){return v===null||v===undefined||!Number.isFinite(Number(v))?'N/A':Number(v).toLocaleString('en-US',{maximumFractionDigits:2});}
const ladderModels={};
const ladderObservedPlots=new WeakSet();
const ladderResizeObserver=new ResizeObserver(entries=>{for(const entry of entries){const prefix=entry.target.id.replace(/-ladder-plot$/,'');const model=ladderModels[prefix];if(model)renderValueLadder(prefix,model);}});
function renderValueLadder(prefix,model){
 ladderModels[prefix]=model;
 const metrics=document.getElementById(prefix+'-ladder-metrics'),plot=document.getElementById(prefix+'-ladder-plot');
 if(!model||model.cmp===null||model.cmp===undefined){metrics.innerHTML='<div class="ladder-metric cmp"><small>LIVE CMP</small><strong>N/A</strong></div><div class="ladder-metric"><small>Nearest Level Above</small><strong>N/A</strong></div><div class="ladder-metric"><small>Nearest Level Below</small><strong>N/A</strong></div><div class="ladder-metric"><small>ATR (20)</small><strong>N/A</strong><div class="detail">Insufficient completed candles</div></div>';plot.innerHTML='<div class="ladder-empty">Value ladder unavailable — source CMP is not available.</div>';return;}
 const metric=(label,item,kind)=>'<div class="ladder-metric '+escHtml(kind)+'"><small>'+escHtml(label)+'</small><strong>'+ (item?ladderNumber(item.level):'N/A')+'</strong><div class="detail">'+(item?((item.points>0?'+':'')+ladderNumber(item.points)+' pts · '+ladderNumber(item.percent)+'%'):'No level available')+'</div></div>';
 const atr=model.atr20;
 metrics.innerHTML='<div class="ladder-metric cmp"><small>LIVE CMP</small><strong>'+ladderNumber(model.cmp)+'</strong><div class="detail">Latest available source price</div></div>'+
  metric('Nearest Level Above',model.nearest_above,'above')+metric('Nearest Level Below',model.nearest_below,'below')+
  '<div class="ladder-metric"><small>ATR (20)</small><strong>'+(atr?ladderNumber(atr.points)+' pts':'N/A')+'</strong><div class="detail">'+(atr?ladderNumber(atr.percent)+'% of CMP':'Insufficient completed candles')+'</div></div>';
 const mobile=window.matchMedia('(max-width:767px)').matches,width=mobile?360:1000,baseHeight=Math.max(320,Number(model.plot_height)||320),height=Math.max(baseHeight,Math.round((plot.clientHeight||baseHeight)*width/(plot.clientWidth||width))),leftX=mobile?8:24,rightX=mobile?352:976,axisX=mobile?180:500,dividerLeft=mobile?120:333,dividerRight=mobile?240:667,top=34,bottom=height-24;
 const values=model.levels.filter(x=>x.value!==null&&x.value!==undefined).map(x=>Number(x.value)).concat([Number(model.cmp)]);
 let lo=Math.min(...values),hi=Math.max(...values),span=hi-lo,pad=Math.max(span*.08,Math.abs(hi)*.0005,1e-6);lo-=pad;hi+=pad;
 const y=value=>bottom-((Number(value)-lo)/(hi-lo))*(bottom-top);
 const laneTitles='<text class="lane-title" x="'+leftX+'" y="20">'+(mobile?'PRIOR':'PRIOR VALUE')+'</text><text class="lane-title" x="'+axisX+'" y="20" text-anchor="middle">'+(mobile?'PRICE AXIS':'SHARED PRICE AXIS')+'</text><text class="lane-title" x="'+rightX+'" y="20" text-anchor="end">'+(mobile?'LIVE DEV':'LIVE DEVELOPING VALUE')+'</text>';
 let svg='<svg class="ladder-svg" viewBox="0 0 '+width+' '+height+'" preserveAspectRatio="xMidYMid meet" role="img" aria-label="'+escHtml(model.market)+' price-proportional prior and developing value ladder">';
 svg+=laneTitles+'<line x1="'+dividerLeft+'" y1="28" x2="'+dividerLeft+'" y2="'+(height-10)+'" stroke="#243247"/><line x1="'+dividerRight+'" y1="28" x2="'+dividerRight+'" y2="'+(height-10)+'" stroke="#243247"/><line class="axis" x1="'+axisX+'" y1="30" x2="'+axisX+'" y2="'+(height-12)+'"/>';
 for(let t=0;t<7;t++){let yy=top+(bottom-top)*t/6;svg+='<line class="axis-tick" x1="'+(axisX-7)+'" y1="'+yy+'" x2="'+(axisX+7)+'" y2="'+yy+'"/>';}
 const prior=model.levels.filter(x=>x.lane==='prior'&&x.value!==null).sort((a,b)=>a.y-b.y);
 const dev=model.levels.filter(x=>x.lane==='developing'&&x.value!==null).sort((a,b)=>a.y-b.y);
 const cmpAnchorY=y(model.cmp);
 for(const item of model.levels.filter(x=>x.value!==null)){
  const yy=y(item.value),isPrior=item.lane==='prior';let labelY=Number(mobile?item.label_y_mobile:item.label_y)*height/baseHeight;
  if(prefix==='nifty'&&item.key==='dvah'&&Math.abs(Number(item.value)-Number(model.cmp))<=15){
   const offset=cmpAnchorY<height/2?34:-34;
   labelY=Math.max(top+18,Math.min(bottom-18,cmpAnchorY+offset));
  }
  const lineClass=isPrior?'prior-line':'dev-line',x1=isPrior?dividerLeft:dividerRight,x2=isPrior?axisX-25:axisX+25;
  svg+='<line class="'+lineClass+'" x1="'+x1+'" y1="'+yy+'" x2="'+x2+'" y2="'+yy+'"/>';
  if(Math.abs(labelY-yy)>1)svg+='<path class="leader" d="M '+x2+' '+yy+' L '+(isPrior?dividerLeft-10:dividerRight+10)+' '+labelY+'"/>';
  const tx=isPrior?leftX:rightX,anchor=isPrior?'start':'end',label=item.label+(model.playbook_boundaries&&(item.key==='prior_vah'||item.key==='prior_val')?' · V1.4':'');
  svg+='<text class="level-label" x="'+tx+'" y="'+(labelY-3)+'" text-anchor="'+anchor+'">'+escHtml(label)+'</text><text class="level-price" x="'+tx+'" y="'+(labelY+13)+'" text-anchor="'+anchor+'">'+ladderNumber(item.value)+'</text>';
 }
 for(const lane of ['prior','developing']){
  const missing=model.levels.filter(x=>x.lane===lane&&(x.value===null||x.value===undefined));
  missing.forEach((item,index)=>{
   const yy=top+(bottom-top)*(index+1)/(missing.length+1),isPrior=lane==='prior',tx=isPrior?leftX:rightX,anchor=isPrior?'start':'end';
   svg+='<text class="level-label" x="'+tx+'" y="'+(yy-3)+'" text-anchor="'+anchor+'">'+item.label+'</text><text class="level-price" x="'+tx+'" y="'+(yy+13)+'" text-anchor="'+anchor+'">N/A</text>';
  });
 }
 const cmpY=y(model.cmp),cmpText='LIVE CMP — '+ladderNumber(model.cmp);
 svg+='<line class="cmp-line" x1="4" y1="'+cmpY+'" x2="'+(width-4)+'" y2="'+cmpY+'"/><rect class="cmp-label" x="'+(axisX-82)+'" y="'+(cmpY-13)+'" width="164" height="26" rx="8"/><text class="cmp-text" x="'+axisX+'" y="'+(cmpY+5)+'" text-anchor="middle">'+cmpText+'</text></svg>';
 plot.innerHTML=svg;
 if(!ladderObservedPlots.has(plot)){ladderObservedPlots.add(plot);ladderResizeObserver.observe(plot);}
}
window.addEventListener('resize',()=>{for(const [key,model] of Object.entries(ladderModels))renderValueLadder(key,model)});
const oiChartObserved=new WeakSet();
const oiChartResizeObserver=new ResizeObserver(entries=>entries.forEach(entry=>resizeOiChart(entry.target)));
function resizeOiChart(container){
 const svg=container.querySelector('.oi-chart-svg'),width=Math.floor(container.clientWidth);
 if(!svg||width<1)return;
 const baseWidth=Number(svg.dataset.oiBaseWidth||1000),ratio=width/baseWidth;
 const vb=(svg.getAttribute('viewBox')||'0 0 1000 320').split(/\s+/),height=Number(vb[3])||320;
 svg.dataset.oiBaseWidth=String(baseWidth);
 svg.querySelectorAll('[x],[x1],[x2],[width]').forEach(el=>{
  for(const attr of ['x','x1','x2','width']){
   if(!el.hasAttribute(attr))continue;
   const key='oiBase'+attr.toUpperCase();
   if(!el.hasAttribute('data-'+key.toLowerCase()))el.setAttribute('data-'+key.toLowerCase(),el.getAttribute(attr));
   el.setAttribute(attr,(Number(el.getAttribute('data-'+key.toLowerCase()))*ratio).toFixed(2));
  }
 });
 svg.querySelectorAll('.oi-change-pill').forEach(rect=>{
  const x=Math.max(2,Math.min(width-86,Number(rect.getAttribute('x'))));
  rect.setAttribute('x',x.toFixed(2));rect.setAttribute('width','84');
  const label=rect.nextElementSibling;
  if(label&&label.classList.contains('oi-change-text'))label.setAttribute('x',(x+42).toFixed(2));
 });
 const cmp=svg.querySelector('.oi-cmp-tag'),cmpText=svg.querySelector('.oi-cmp-text');
 if(cmp){cmp.setAttribute('x',String(Math.max(2,width-114)));cmp.setAttribute('width','110');}
 if(cmpText)cmpText.setAttribute('x',String(width-59));
 svg.setAttribute('viewBox','0 0 '+width+' '+height);
 svg.setAttribute('preserveAspectRatio','none');
 svg.style.width='100%';
}
function observeOiChart(container){
 if(container&&!oiChartObserved.has(container)){oiChartObserved.add(container);oiChartResizeObserver.observe(container);}
 if(container)resizeOiChart(container);
}
const fmt=v=>v===null||v===undefined?'—':Number(v).toLocaleString('en-US',{maximumFractionDigits:2});
const cls=v=>String(v||'').includes('ABOVE')||v==='EXPANSION'?'green':String(v||'').includes('BELOW')||v==='CONTRACTION_OR_FLAT'?'red':'amber';

function renderResearchPreview(targetId,preview){
 const root=document.getElementById(targetId);if(!root)return;
 const node=root.querySelector('.preview-content');if(!node)return;
 const esc=escHtml;
 if(!preview||!Array.isArray(preview.expiries)||!preview.expiries.length){
  node.textContent=preview&&preview.status==='STALE SNAPSHOT'?'STALE SNAPSHOT · RSOD / EXPECTED MOVE N/A':'No active expiry snapshot · N/A';return;
 }
 const n=(v,d=2)=>v===null||v===undefined||!Number.isFinite(Number(v))?'N/A':Number(v).toLocaleString('en-US',{maximumFractionDigits:d});
 node.innerHTML=preview.expiries.map(e=>{
  const r=e.rsod_top||{},c=e.rsod_coverage||{},p=e.rsod_partitions||{};
  const put=p['OTM Put (K < F)'],call=p['OTM Call (K > F)'];
  const partitions=['ITM Put (K > F)','OTM Put (K < F)','ITM Call (K < F)','OTM Call (K > F)'].map(label=>{
   const row=p[label];return '<div><dt>'+esc(label)+'</dt><dd>'+(!row?'N/A':n(row.strike,4)+' · RAW '+n(row.rsod_raw,3)+' · Z '+n(row.rsod_robust_z,3))+'</dd></div>';
  }).join('');
  const ready=e.rsod_status==='READY',expected=e.hygiene==='MARK IV · NO BID/ASK STORED';
  const cards='<div class="research-kpi-grid">'+
   '<article class="research-kpi"><small>FORWARD PRICE (F)</small><strong>'+n(e.forward,2)+'</strong><span>ATM IV '+n(Number(e.atm_iv)*100,2)+'%</span></article>'+
   '<article class="research-kpi"><small>1σ EXPECTED RANGE</small><strong>'+n(e.lower_bound,2)+' – '+n(e.upper_bound,2)+'</strong><span>±'+n(e.move_pct,2)+'% · nearest strikes '+n(e.nearest_lower_strike,2)+' / '+n(e.nearest_upper_strike,2)+'</span></article>'+
   '<article class="research-kpi floor"><small>PUT FLOOR · OTM PUT (K < F)</small><strong>'+n(put&&put.strike,2)+'</strong><span class="research-zone-badge">Trap-Reclaim Zone</span></article>'+
   '<article class="research-kpi ceiling"><small>CALL CEILING · OTM CALL (K > F)</small><strong>'+n(call&&call.strike,2)+'</strong><span class="research-zone-badge">Resistance Wall</span></article>'+
   '</div>';
  const audit='<details class="research-audit"><summary>Technical Audit Details</summary><dl>'+
   '<div><dt>Exact T (years)</dt><dd>'+n(e.time_to_expiry_years,8)+'</dd></div>'+
   '<div><dt>RSOD_RAW</dt><dd>'+n(r.rsod_raw,4)+'</dd></div>'+
   '<div><dt>RSOD_ROBUST_Z</dt><dd>'+n(r.rsod_robust_z,4)+'</dd></div>'+
   '<div><dt>RSOD_COVERAGE</dt><dd>'+n(c.eligible_strikes,0)+' / '+n(c.total_strikes,0)+' ('+n((c.fraction||0)*100,1)+'%)</dd></div>'+
   '<div><dt>Quote hygiene</dt><dd>'+esc(e.hygiene||'N/A')+'</dd></div>'+
   '<div><dt>ITM Put (K > F)</dt><dd>'+n(p['ITM Put (K > F)']&&p['ITM Put (K > F)'].strike,4)+' · RAW '+n(p['ITM Put (K > F)']&&p['ITM Put (K > F)'].rsod_raw,3)+' · Z '+n(p['ITM Put (K > F)']&&p['ITM Put (K > F)'].rsod_robust_z,3)+'</dd></div>'+
   '<div><dt>ITM Call (K < F)</dt><dd>'+n(p['ITM Call (K < F)']&&p['ITM Call (K < F)'].strike,4)+' · RAW '+n(p['ITM Call (K < F)']&&p['ITM Call (K < F)'].rsod_raw,3)+' · Z '+n(p['ITM Call (K < F)']&&p['ITM Call (K < F)'].rsod_robust_z,3)+'</dd></div>'+
   '<div><dt>Top quadrant / strike</dt><dd>'+esc(r.quadrant||'N/A')+' · '+n(r.strike,4)+'</dd></div>'+
   '<div><dt>Absolute OI</dt><dd>'+n(r.absolute_oi,4)+'</dd></div>'+
   '<div><dt>~30m ΔOI</dt><dd>'+n(r.delta_oi_30m,4)+'</dd></div>'+
   '<div><dt>OTM Put / Call partition audit</dt><dd>'+partitions+'</dd></div>'+
   '<div><dt>1σ Lognormal bounds</dt><dd>'+n(e.lower_bound,4)+' – '+n(e.upper_bound,4)+'</dd></div>'+
   '<div><dt>± Move / nearest strikes</dt><dd>'+n(e.move_pct,3)+'% · '+n(e.nearest_lower_strike,4)+' / '+n(e.nearest_upper_strike,4)+'</dd></div>'+
   '</dl><div class="preview-note">RSOD status '+esc(e.rsod_status||'N/A')+' · '+esc(e.baseline_delta_status||'UNAVAILABLE')+' baseline</div></details>';
  return '<div class="preview-expiry"><strong>'+esc(e.expiry_label)+' · '+esc(e.expiry_ts||'')+'</strong>'+
   '<div class="preview-note">RSOD · liquidity floor applied · same-side ±3 neighbours · '+esc(e.baseline_delta_status||'UNAVAILABLE')+' baseline</div>'+
   cards+(!ready?'<div class="preview-note">RSOD N/A · '+esc(e.rsod_status||'INSUFFICIENT ELIGIBLE NEIGHBOURS')+'</div>':'')+
   (!expected?'<div class="preview-note">Expected Move N/A · '+esc(e.hygiene||'INSUFFICIENT ATM STRIKES')+'</div>':'')+
   audit+'</div>';
 }).join('')+'<div class="preview-note">Snapshot age '+n(preview.snapshot_age_minutes,1)+' min · '+esc(preview.method||'')+' · Observation only</div>';
}
function compactBtcOiStrikeChart(svgMarkup, spotValue){
 if(!svgMarkup||typeof svgMarkup!=='string')return svgMarkup;
 const spot=Number(spotValue);
 if(!Number.isFinite(spot))return svgMarkup;
 const labels=[...svgMarkup.matchAll(/<text class="oi-strike-label" x="500" y="([\d.]+)" text-anchor="middle">([\d,]+)<\/text>/g)]
  .map(match=>({strike:Number(match[2].replace(/,/g,'')),center:Number(match[1])+7}));
 if(!labels.length)return svgMarkup;
 const above=labels.filter(row=>row.strike>spot).sort((a,b)=>a.strike-b.strike).slice(0,10);
 const equal=labels.filter(row=>row.strike===spot);
 const below=labels.filter(row=>row.strike<spot).sort((a,b)=>b.strike-a.strike).slice(0,10);
 const selected=[...above,...equal,...below].sort((a,b)=>b.strike-a.strike);
 const selectedByStrike=new Map(selected.map(row=>[row.strike,row]));
 const top=56,rowHeight=32,bottom=22,height=top+selected.length*rowHeight+bottom;
 let output=svgMarkup.replace(/<rect class="(oi-call-bar|oi-put-bar|oi-change-pill call|oi-change-pill put)"([^>]*)\/>|<text class="(oi-change-text call|oi-change-text put|oi-strike-label)"([^>]*)>(.*?)<\/text>/g,
  (element,rectClass,rectAttrs,textClass,textAttrs,textContent)=>{
   const isRect=Boolean(rectClass),kind=isRect?rectClass:textClass,attrs=isRect?rectAttrs:textAttrs;
   const yMatch=attrs.match(/\by="([\d.]+)"/);
   if(!yMatch)return element;
   let strike,offset;
   if(kind==='oi-strike-label'){
    strike=Number((textContent||'').replace(/,/g,''));offset=7;
   }else{
    offset=isRect?9:-4;
    const sourceCenter=Number(yMatch[1])+offset;
    const row=labels.reduce((best,item)=>!best||Math.abs(item.center-sourceCenter)<Math.abs(best.center-sourceCenter)?item:best,null);
    if(!row||Math.abs(row.center-sourceCenter)>0.1)return element;
    strike=row.strike;
   }
   if(!selectedByStrike.has(strike))return '';
   const index=selected.findIndex(row=>row.strike===strike);
   const newCenter=top+index*rowHeight;
   const newY=(newCenter-offset).toFixed(2);
   const nextAttrs=attrs.replace(/(\by=")[\d.]+(")/,'$1'+newY+'$2');
   return isRect?'<rect class="'+kind+'"'+nextAttrs+'/>':'<text class="'+kind+'"'+nextAttrs+'>'+(textContent||'')+'</text>';
  });
 let cmpY;
 const exact=selected.find(row=>row.strike===spot);
 if(exact)cmpY=top+selected.indexOf(exact)*rowHeight;
 else{
  const aboveRow=selected.filter(row=>row.strike>spot).sort((a,b)=>a.strike-b.strike)[0];
  const belowRow=selected.filter(row=>row.strike<spot).sort((a,b)=>b.strike-a.strike)[0];
  if(aboveRow&&belowRow){
   const aboveY=top+selected.indexOf(aboveRow)*rowHeight;
   const belowY=top+selected.indexOf(belowRow)*rowHeight;
   cmpY=aboveY+((aboveRow.strike-spot)/(aboveRow.strike-belowRow.strike))*(belowY-aboveY);
  }else if(aboveRow)cmpY=top+selected.indexOf(aboveRow)*rowHeight;
  else if(belowRow)cmpY=top+selected.indexOf(belowRow)*rowHeight;
  else cmpY=top;
 }
 output=output.replace(/(<line class="oi-cmp-line"[^>]*\by1=")[\d.]+("[^>]*\by2=")[\d.]+(")/,
  '$1'+cmpY.toFixed(2)+'$2'+cmpY.toFixed(2)+'$3');
 output=output.replace(/(<rect class="oi-cmp-tag"[^>]*\by=")[-\d.]+(")/,'$1'+(cmpY-12).toFixed(2)+'$2');
 output=output.replace(/(<text class="oi-cmp-text"[^>]*\by=")[-\d.]+(")/,'$1'+(cmpY+4).toFixed(2)+'$2');
 output=output.replace(/viewBox="0 0 1000 [\d.]+"/,'viewBox="0 0 1000 '+height+'"');
 return output;
}

async function refreshOptionsOi(){
 const status=document.getElementById('options-oi-status');
 try{
  const response=await fetch('/api/options-oi',{cache:'no-store'});
  const data=await response.json();latestBtcOptions=data;renderResearchPreview('btc-research-preview',data.research_preview);renderConfluence('btc',latestBtcOverview,latestBtcOptions);
  if(data.status!=='READY'){
   status.textContent=data.reason||'Options OI unavailable; no snapshots available.';
   document.getElementById('btc-front-expiry-summary').innerHTML=expirySummaryHtml('Active Expiry','N/A',null,null,null,null,null,true);
   document.getElementById('btc-next-expiry-summary').innerHTML=expirySummaryHtml('Next Expiry','N/A',null,null,null,null,null,true);
    document.getElementById('options-oi-kpis').innerHTML=['Local-window Max Pain (ATM ±18)','Local BTC OI PCR','Call OI Wall · ATM ±18','Put OI Wall · ATM ±18','Front Expiry · 25Δ IV Skew','Next Expiry · 25Δ IV Skew'].map(label=>'<div class="options-kpi"><small>'+label+'</small><strong>N/A</strong></div>').join('');
   document.getElementById('options-oi-strike-chart').innerHTML='<div class="oi-chart-empty">Open interest by strike unavailable · N/A</div>';
   return;
  }
  const n=v=>v===null||v===undefined||!Number.isFinite(Number(v))?'N/A':Number(v).toLocaleString('en-US',{maximumFractionDigits:2});
  const times=data.snapshot_times||{};
  const expiryRows=data.expiries||[];
  const renderBtcExpiry=(id,title,row)=>{
   const p=row&&row.pcr||{},c=row&&row.top_call_walls&&row.top_call_walls[0],q=row&&row.top_put_walls&&row.top_put_walls[0];
   document.getElementById(id).innerHTML=expirySummaryHtml(title,row&&row.expiry_date,p.call_oi_btc,p.put_oi_btc,p.put_call_ratio,c,q,!row,data.spot_price);
  };
  renderBtcExpiry('btc-front-expiry-summary','Active Expiry',expiryRows[0]);
  renderBtcExpiry('btc-next-expiry-summary','Next Expiry',expiryRows[1]);
  const strikeContext=data.strike_context||{};
  const kpiValue=(label,value)=>'<div class="options-kpi"><small>'+escHtml(label)+'</small><strong>'+escHtml(value)+'</strong></div>';
  const usd=value=>value===null||value===undefined?'N/A':'$'+fmt(value);
  const expiryMetrics=data.expiry_metrics||[];
  const frontExpirySkew=expiryMetrics.find(row=>row.expiry_rank===1);
  const nextExpirySkew=data.next_expiry_skew||expiryMetrics.find(row=>row.expiry_rank===2);
  const formatExpirySkew=row=>!row||row.iv_skew===null||row.iv_skew===undefined?'N/A':
   (Number(row.iv_skew)>0?'+':'')+Number(row.iv_skew).toFixed(2)+' vol pts';
  const btcExpiryLabel=(row,rank)=>{if(!row||!row.expiry_ts||!row.snapshot_ts)return 'Rank '+rank;const expiryMs=Date.parse(row.expiry_ts),snapshotMs=Date.parse(row.snapshot_ts);if(!Number.isFinite(expiryMs)||!Number.isFinite(snapshotMs))return 'Rank '+rank;const dte=Math.max(0,(expiryMs-snapshotMs)/86400000);const expiryText=new Date(expiryMs).toISOString().replace('T',' ').slice(0,16)+' UTC';return (rank===1?'Front':'Next')+' · '+dte.toFixed(2)+' DTE · expires '+expiryText;};
  document.getElementById('options-oi-kpis').innerHTML=
   kpiValue('Local-window Max Pain (ATM ±18)',usd(strikeContext.max_pain))+
   kpiValue('Local BTC OI PCR',strikeContext.local_pcr===null||strikeContext.local_pcr===undefined?'N/A':Number(strikeContext.local_pcr).toFixed(2))+
   kpiValue('Call OI Wall · ATM ±18',usd(strikeContext.call_gex_wall))+
   kpiValue('Put OI Wall · ATM ±18',usd(strikeContext.put_gex_wall))+
   kpiValue(btcExpiryLabel(frontExpirySkew,1)+' · 25Δ IV Skew',formatExpirySkew(frontExpirySkew))+
   kpiValue(btcExpiryLabel(nextExpirySkew,2)+' · 25Δ IV Skew',formatExpirySkew(nextExpirySkew));
  // Keep the SVG heading and its adjacent footer pinned to the same API count.
  const pairedContracts=n(data.strike_chart_paired_contracts);
  const strikeChartSvg=data.strike_chart_svg||
   '<div class="oi-chart-empty">Open interest by strike unavailable · N/A</div>';
  document.getElementById('options-oi-strike-chart').innerHTML=
   compactBtcOiStrikeChart(strikeChartSvg,data.spot_price).replace(/· PAIRED \d+/, '· PAIRED '+pairedContracts);
  observeOiChart(document.getElementById('options-oi-strike-chart'));
  const chartBaseline=data.strike_chart_baseline||'session_open';
  setText('options-oi-chart-subtitle',
   'Front expiry · Call OI (green) / Put OI (red) · ATM ±18 (37-strike) · Badges show |Δ OI| ≥1.0 BTC vs '+
   (chartBaseline==='~30m'?'~30m baseline':'session_open fallback')+' · paired contracts '+pairedContracts+' · '+(data.strike_chart_no_significant_change?'no significant change':'significant changes shown')+' · Dashed yellow line = snapshot CMP');
  const quality=strikeContext.snapshot_quality||{};
  const freshness=quality.freshness_seconds===undefined?'N/A':(quality.freshness_seconds<60?Math.round(quality.freshness_seconds)+'s':Math.round(quality.freshness_seconds/60)+'m');
  setText('options-oi-quality','Gamma-weighted OI concentration (unsigned; gamma × OI × spot²) · Snapshot '+(quality.completeness||'PARTIAL')+' · freshness '+freshness+' · Call strikes '+n(quality.call_strikes_received)+'/'+n(quality.call_strikes_expected)+' · Put strikes '+n(quality.put_strikes_received)+'/'+n(quality.put_strikes_expected)+' · expected = observed window strike set');
  status.textContent='Latest snapshot '+(times.current?new Date(times.current).toISOString().replace('T',' ').slice(0,19)+' UTC':'unavailable')+
   ' · ~30m '+(times['30m']?'available':'unavailable')+' · ~1h '+(times['1h']?'available':'unavailable')+
   ' · Session Open '+(times.session_open?'available':'unavailable')+' · Spot '+fmt(data.spot_price);
 }catch(e){
  status.textContent='Options OI unavailable: '+e.message;
 }
}
function fmtGammaEntryTime(value){
 if(!value)return '—';
 const utc=new Date(value);
 if(Number.isNaN(utc.getTime()))return '—';
 const ist=new Date(utc.getTime()+330*60000);
 const hhmm=d=>String(d.getUTCHours()).padStart(2,'0')+':'+String(d.getUTCMinutes()).padStart(2,'0');
 return hhmm(ist)+' IST / '+hhmm(utc)+' UTC';
}

let latestAieTimingReport=null;
function buildAieBarTiming(report,nowValue){
 const reportCloseMs=Date.parse(report&&report.candle_close);
 const nowMs=nowValue&&typeof nowValue.getTime==='function'?nowValue.getTime():Date.parse(nowValue);
 if(!Number.isFinite(reportCloseMs)||!Number.isFinite(nowMs))return null;
 const intervalMs=30*60*1000;
 const latestClosedBoundaryMs=Math.floor(nowMs/intervalMs)*intervalMs;
 const expectedCloseMs=Math.max(reportCloseMs+intervalMs,latestClosedBoundaryMs);
 const workflowAtMs=expectedCloseMs+16*60*1000;
 const status=nowMs<expectedCloseMs?'NEXT BAR FORMING':
  nowMs<workflowAtMs?'AWAITING SCHEDULED EVALUATION':'AWAITING REPORT';
 return {expectedCloseMs,workflowAtMs,status};
}
function aieIstAndUtcStamp(milliseconds){
 if(!Number.isFinite(milliseconds))return '—';
 const utc=new Date(milliseconds);
 const ist=new Date(milliseconds+330*60000);
 return ist.toISOString().slice(0,16).replace('T',' ')+' IST / '+
  utc.toISOString().slice(0,16).replace('T',' ')+' UTC';
}
function renderAieBarTiming(report,nowValue=new Date()){
 const timing=buildAieBarTiming(report,nowValue);
 const node=document.getElementById('aie-processing-status');
 if(!timing){node.textContent='Candle timing unavailable · report close timestamp is missing or invalid.';return;}
 const expected=aieIstAndUtcStamp(timing.expectedCloseMs);
 const workflow=aieIstAndUtcStamp(timing.workflowAtMs);
 const processed=aieIstAndUtcStamp(Date.parse(report.candle_close));
 const detail=timing.status==='NEXT BAR FORMING'
  ? 'Next 30m close is expected at '+expected+'.'
  : timing.status==='AWAITING SCHEDULED EVALUATION'
   ? 'The expected close has passed. Scheduled evaluation target: '+workflow+'.'
   : 'The scheduled target '+workflow+' has passed; waiting for a refreshed immutable report.';
 node.textContent=timing.status+' · '+detail+' Last processed report close: '+processed+'.';
}
function normalizeAieLearnerText(value){return String(value??'').replace(/&#x54;he/gi,'The');}
function renderAieLearningBrief(report,current){
  const profile=current.developing_profile||{};
  const auction=current.auction_state||{};
  const structure=current.market_structure||{};
  const num=v=>v===null||v===undefined||v===''?NaN:Number(v);
  const price=num(current.last_close);
  const stateLabels={INSIDE_VALUE_BALANCED:'Inside value · balanced',EXPLORING_OUTSIDE_VALUE:'Exploring outside value',ACCEPTED_OUTSIDE_VALUE:'Accepted outside value',FAILED_AUCTION_RETURN_TO_VALUE:'Failed auction · returned to value',AUCTION_DATA_INCOMPLETE:'Auction data incomplete',DATA_DELAYED:'Source data delayed',UNAVAILABLE:'Auction state unavailable'};
  const locationLabels={WITHIN_DEVELOPING_VALUE:'Inside developing value',ABOVE_DEVELOPING_VALUE:'Above developing value',BELOW_DEVELOPING_VALUE:'Below developing value'};
  const fmt=v=>Number.isFinite(num(v))?num(v).toLocaleString('en-US',{maximumFractionDigits:2}):'Unavailable';
  const timeLabel=value=>value?String(value).replace('T',' ').replace('Z',' UTC'):'time unavailable';
  const location=locationLabels[auction.latest_location||current.price_location]||'Price location unavailable';
  const reportState=String(report.mentor_state||'');
  const auctionState=stateLabels[reportState]&&['AUCTION_DATA_INCOMPLETE','DATA_DELAYED'].includes(reportState)
   ?stateLabels[reportState]:(stateLabels[auction.state]||'Auction state · '+String(auction.state||'UNAVAILABLE').replaceAll('_',' ').toLowerCase());
  const structureLabel=structure.condition_label||'Overlapping / unclear structure';
  const pct=num(current.price_change_pct_from_open);
  const pctText=Number.isFinite(pct)?' Auction change from open: '+(pct>0?'+':'')+pct.toFixed(2)+'%.':'';

  let auctionExplanation='Auction location is unavailable until a completed close and developing value references are available.';
  if(auction.latest_location==='WITHIN_DEVELOPING_VALUE'){
   auctionExplanation='The latest completed close '+fmt(price)+' is between developing VAL '+fmt(profile.val)+' and VAH '+fmt(profile.vah)+'. The current location is inside value; this describes where price is now.';
  }else if(auction.latest_location==='ABOVE_DEVELOPING_VALUE'||auction.latest_location==='BELOW_DEVELOPING_VALUE'){
   const side=auction.latest_location==='ABOVE_DEVELOPING_VALUE'?'above':'below';
   const closes=Number(auction.completed_closes_outside_value||0);
   auctionExplanation=auction.state==='ACCEPTED_OUTSIDE_VALUE'
    ?'The latest close is '+side+' developing value. '+closes+' adjacent completed 30-minute closes on the same side meet the observer’s descriptive acceptance condition; this is not a directional prediction.'
    :'The latest close is '+side+' developing value, but only '+closes+' consecutive completed close(s) are outside. The two-close acceptance condition has not been met.';
  }else if(auction.state==='FAILED_AUCTION_RETURN_TO_VALUE'){
   auctionExplanation='The latest completed close has returned inside developing value after the immediately preceding close was outside. The outside attempt did not persist into the latest close.';
  }else if(auction.state==='INSIDE_VALUE_BALANCED'){
   auctionExplanation='The latest completed close is inside the developing value area. The current location is balanced.';
  }

  const episode=auction.latest_outside_episode||{};
  let episodeExplanation='';
  if(episode.returned_to_value){
   const side=episode.side==='BELOW'?'below':'above';
   episodeExplanation=' Earlier in this auction, '+Number(episode.completed_closes||0)+' consecutive completed close(s) were '+side+' developing value, from '+timeLabel(episode.first_candle_open)+' through '+timeLabel(episode.last_candle_open)+'. Price returned inside value on '+timeLabel(episode.return_candle_open)+'. That is a historical event, not the current location.';
  }else if(episode.completed_closes){
   episodeExplanation=' The latest outside-value run contains '+episode.completed_closes+' completed close(s) on the '+String(episode.side||'').toLowerCase()+' side.';
  }
  const summary=Number.isFinite(price)?'Latest completed 30-minute close: '+fmt(price)+'. '+auctionState+'. '+auctionExplanation+episodeExplanation+pctText:'Latest completed price observation unavailable. '+auctionState+'.';

  const poc=profile.poc||{},val=num(profile.val),vah=num(profile.vah),pocLow=num(poc.low),pocHigh=num(poc.high);
  const profileDetail=Number.isFinite(val)&&Number.isFinite(vah)?'Developing VAL '+fmt(val)+' · POC '+(Number.isFinite(pocLow)&&Number.isFinite(pocHigh)?fmt(pocLow)+'–'+fmt(pocHigh):'Unavailable')+' · VAH '+fmt(vah)+'.':'Developing value references unavailable.';
  let meaning='Market structure is assessed independently from auction location. Auction location compares the latest close with developing value; market structure compares confirmed swing highs and lows over time. ';
  if(structure.condition==='LOWER_HIGHS_LOWER_LOWS'){
   meaning+='Confirmed swing highs and confirmed swing lows have both moved lower. Price can still be inside today’s developing value while that broader swing sequence remains lower.';
  }else if(structure.condition==='HIGHER_HIGHS_HIGHER_LOWS'){
   meaning+='Confirmed swing highs and confirmed swing lows have both moved higher. Price can still be inside today’s developing value while that broader swing sequence remains higher.';
  }else{
   meaning+='These observations can differ because one describes current value location and the other describes the sequence of confirmed swings.';
  }
  const structureDetail=meaning+' '+(structure.last_change||'No confirmed structural change recorded.')+(structure.data_gap?' Candle continuity gap detected; unfinished candidates were cleared.':'');

  let watch=structure.next_observation||'Wait for completed 30-minute price candles.';
  let watchExplanation='These are observation checkpoints based on completed candles, not trade triggers.';
  const high=structure.developing_high||{},low=structure.developing_low||{};
  if(high.reaction_reference!==null&&high.reaction_reference!==undefined){
   watch='Watch for a completed 30m close below reaction low '+fmt(high.reaction_reference)+'.';
   watchExplanation='The high at '+fmt(high.price)+' is still a candidate. Price then reacted down to '+fmt(high.reaction_reference)+' and recovered only to '+fmt(high.opposing_swing)+'. A later completed 30-minute close below '+fmt(high.reaction_reference)+' is required to confirm that high. If price does not close below it, the candidate remains unconfirmed; that alone does not establish a reversal.';
  }else if(low.reaction_reference!==null&&low.reaction_reference!==undefined){
   watch='Watch for a completed 30m close above reaction high '+fmt(low.reaction_reference)+'.';
   watchExplanation='The low at '+fmt(low.price)+' is still a candidate. Price then reacted up to '+fmt(low.reaction_reference)+' and pulled back only to '+fmt(low.opposing_swing)+'. A later completed 30-minute close above '+fmt(low.reaction_reference)+' is required to confirm that low. If price does not close above it, the candidate remains unconfirmed; that alone does not establish a reversal.';
  }
  const developing=[];
  if(high.price!==undefined)developing.push('Developing high '+fmt(high.price));
  if(low.price!==undefined)developing.push('Developing low '+fmt(low.price));
  const confirmedHigh=(structure.confirmed_highs||[]).slice(-1)[0];
  const confirmedLow=(structure.confirmed_lows||[]).slice(-1)[0];
  const referenceText='Last confirmed high: '+(confirmedHigh?fmt(confirmedHigh.price):'Unavailable')+' · Last confirmed low: '+(confirmedLow?fmt(confirmedLow.price):'Unavailable')+'.';
  const watchDetail=normalizeAieLearnerText(watchExplanation+' '+(developing.length?developing.join(' · ')+'. ':'')+referenceText);
  document.getElementById('aie-learning-title').textContent=auctionState;
  document.getElementById('aie-learning-summary').textContent=summary;
  document.getElementById('aie-learning-location').textContent=location;
  document.getElementById('aie-learning-location-detail').textContent=profileDetail;
  document.getElementById('aie-learning-meaning').textContent=structureLabel;
  document.getElementById('aie-learning-meaning-detail').textContent=structureDetail;
  document.getElementById('aie-learning-watch').textContent=watch;
  document.getElementById('aie-learning-watch-detail').textContent=watchDetail;
  const provisional=profile.method&&String(profile.method).includes('prototype');
  document.getElementById('aie-learning-caution').textContent=(provisional?'Profile caveat: '+profile.method+' is provisional and is not certified for canonical AMT V1.7 parity. ':'Profile methodology status is not specified. ')+'Auction state and market structure are separate observations. Futures OI and Options OI are descriptive context only. No LONG/SHORT call or trade instruction is generated.';
}


setInterval(()=>{if(latestAieTimingReport)renderAieBarTiming(latestAieTimingReport);},30000);

async function refreshAuctionIntelligence(){
 const status=document.getElementById('aie-status');
 try{
  const response=await fetch('/api/auction-intelligence/latest',{cache:'no-store'});
  const data=await response.json();
  if(!response.ok)throw new Error(data.notice||('API '+response.status));
  const report=data.report;
  if(!report){
   latestAieTimingReport=null;
   document.getElementById('aie-kpis').innerHTML='<div class="shadow-v2-card">No report written yet</div>';
   document.getElementById('aie-processing-status').textContent='Waiting for the first report; candle timing and workflow target are not yet anchored.';
   document.getElementById('aie-narrative').textContent=data.notice||'Waiting for first report.';
   document.getElementById('aie-disagreements').innerHTML='<tr><td colspan="6">No comparison records yet</td></tr>';
   status.textContent='Ledger status · '+(data.status||'WAITING');
   return;
  }
  const stamp=v=>v?new Date(v).toISOString().replace('T',' ').slice(0,19)+' UTC':'—';
  const card=(label,value,detail)=>'<article class="ladder-metric shadow-v2-card"><small>'+escHtml(label)+'</small><strong>'+escHtml(value||'—')+'</strong><div class="detail">'+escHtml(detail||'')+'</div></article>';
  latestAieTimingReport=report;
  const timing=buildAieBarTiming(report,new Date());
  const live=report.live_freshness||{status:'UNAVAILABLE',age_minutes:null,threshold_minutes:45};
  const liveAge=live.age_minutes===null?'age unavailable':Number(live.age_minutes).toFixed(2)+' minutes old';
  const liveLabel=live.status==='STALE'?'STALE ('+liveAge+')':live.status;
  document.getElementById('aie-kpis').innerHTML=
   card('OBSERVER STATE',report.mentor_state,report.observer_version)+
   card('LIVE FRESHNESS',liveLabel,'CURRENT only when report age ≤ '+live.threshold_minutes+' minutes')+
   card('LAST PROCESSED BAR',stamp(report.candle_close),'Candle open '+stamp(report.candle_open))+
   card('LATEST COMPLETED BAR · EXPECTED',timing?aieIstAndUtcStamp(timing.expectedCloseMs):'—','30m clock-derived close; awaiting report confirmation')+
   card('SCHEDULED WORKFLOW · TARGET',timing?aieIstAndUtcStamp(timing.workflowAtMs):'—','Expected slot · external UTC cron :16 / :46')+
   card('REPORT GENERATED',stamp(report.generated_at),'Source cutoff '+stamp(report.source_cutoff));
  renderAieBarTiming(report);
  const dq=report.data_quality||{};
  const evidence=report.evidence||{};
  const auction=evidence.auction||{};
  const current=auction.current||{};
  await refreshShadowTradeManager();
  document.getElementById('aie-narrative').textContent=report.narrative||'No narrative supplied.';
  renderAieLearningBrief(report,current);
  const structure=current.market_structure||{};
  const meaningfulEventTypes=new Set(['CONFIRMED_STRUCTURAL_HIGH','CONFIRMED_STRUCTURAL_LOW','BEARISH_STRUCTURE_BROKEN','BULLISH_STRUCTURE_BROKEN','STRUCTURE_REESTABLISHED','CANDLE_SEQUENCE_GAP']);
  const events=(structure.events||[]).filter(item=>meaningfulEventTypes.has(item.type)).slice().reverse().slice(0,8);
  const eventLabels={CONFIRMED_STRUCTURAL_HIGH:'Confirmed structural high',CONFIRMED_STRUCTURAL_LOW:'Confirmed structural low',BEARISH_STRUCTURE_BROKEN:'Bearish structure broken · transition',BULLISH_STRUCTURE_BROKEN:'Bullish structure broken · transition',STRUCTURE_REESTABLISHED:'Structure re-established',CANDIDATE_HIGH_STARTED:'Developing candidate high',CANDIDATE_LOW_STARTED:'Developing candidate low',CANDIDATE_HIGH_REPLACED:'Candidate high replaced',CANDIDATE_LOW_REPLACED:'Candidate low replaced',CANDLE_SEQUENCE_GAP:'Completed-candle sequence gap'};
  document.getElementById('aie-structural-events-list').innerHTML=events.map(item=>{
   const label=eventLabels[item.type]||String(item.type||'Structural observation').replaceAll('_',' ');
   const price=item.price===null||item.price===undefined?'':' · '+Number(item.price).toLocaleString('en-US',{maximumFractionDigits:2});
   const confirmed=item.confirmation_candle_close?' · confirmation available '+stamp(item.confirmation_candle_close):'';
   return '<article class="mentor-scenario-card"><h4>'+escHtml(label)+'</h4><div class="scenario-status">PRICE STRUCTURE · COMPLETED 30M'+escHtml(price)+'</div><p class="scenario-learning-status">'+escHtml(item.confirmation_reason||item.type||'Structural event recorded.')+escHtml(confirmed)+'</p></article>';
  }).join('')||'<div class="mentor-scenario-card">No new structural event on this report. Developing candidates remain provisional until the required completed-candle break.</div>';
  const scenarioCards=current.conditional_scenarios||[];
  const persistedScenarioCards=report.scenario_card_records||[];
  const scenarioStatusCopy=item=>{
   if(item.status==='NOT_MET')return 'Not established yet. The required condition has not appeared in the completed-bar evidence, so this remains a hypothesis being monitored.';
   if(item.status==='CONDITIONAL')return 'Conditional research state. Review the evidence and qualification before deciding whether to track it in shadow.';
   if(item.status==='ACTIVE_DEFAULT')return 'Default research stance. Neither conditional scenario is established, or the evidence is not sufficient. This is not a trade recommendation.';
   return 'The observer has not supplied a recognised status explanation. Treat this scenario as unresolved.';
  };
  const scenarioField=(label,value)=>'<div><dt>'+escHtml(label)+'</dt><dd>'+escHtml(value||'Unavailable')+'</dd></div>';
  document.getElementById('aie-scenarios').innerHTML=scenarioCards.map(item=>{
   const review=persistedScenarioCards.find(row=>row.scenario_key===item.id)||{};
   const active=['CONDITIONAL','ACTIVE_DEFAULT'].includes(item.status);
   const cardId=review.scenario_card_id||'';
   const reviewed=review.decision?('Human review recorded: '+review.decision+' by '+review.reviewer+' · '+stamp(review.reviewed_at)):'No human review recorded.';
   const persistedAdmissionRetry=review.decision==='APPROVE_TRACK_SHADOW'&&review.review_id?
    '<button type="button" class="scenario-review-button scenario-admit-retry" data-review-id="'+escHtml(review.review_id)+'" data-idempotency-key="'+shadowTradeRequestKey()+'">Retry shadow admission</button>':'';
   const reviewControls='<div class="scenario-review-controls">'+
    '<button class="scenario-review-button" data-review-card="'+escHtml(cardId)+'" data-review-decision="APPROVE_TRACK_SHADOW" '+(!cardId||!active||review.decision?'disabled':'')+'>Approve for shadow tracking</button>'+
    '<button class="scenario-review-button" data-review-card="'+escHtml(cardId)+'" data-review-decision="REJECT" '+(!cardId||!active||review.decision?'disabled':'')+'>Reject for shadow tracking</button>'+
    persistedAdmissionRetry+
    '<span class="scenario-review-message">'+escHtml(reviewed||(!cardId?'Review unavailable until scenario-card persistence is configured.':'No human review recorded.'))+'</span></div>';
   const visualState=item.status==='NOT_MET'?' scenario-not-met':(item.status==='CONDITIONAL'?' scenario-active-conditional':'');
   const technical='<details><summary>Technical references · evidence and qualification</summary><dl>'+
    scenarioField('Entry reference',item.entry_reference)+scenarioField('Invalidation reference',item.hard_stop_invalidation)+
    scenarioField('Target reference',item.target)+'</dl><div class="scenario-provenance">'+escHtml(item.qualification||'Conditional research only.')+'</div></details>';
   return '<article class="mentor-scenario-card'+visualState+'" data-scenario-status="'+escHtml(item.status||'UNAVAILABLE')+'"><h4>'+escHtml(item.title||item.id)+'</h4>'+
    '<div class="scenario-status">'+escHtml(item.status||'UNAVAILABLE')+' · '+escHtml(item.direction||'UNRESOLVED')+'</div>'+
    '<p class="scenario-learning-status">'+escHtml(scenarioStatusCopy(item))+'</p>'+
    '<div class="scenario-condition"><b>WHAT MUST HAPPEN / WHAT THE AI IS WATCHING</b>'+escHtml(item.trigger||'No trigger condition supplied.')+'</div>'+
    technical+
    '<div class="scenario-review-explainer">Human review records whether this scenario should enter shadow tracking. Approval does not place an order or use real capital.</div>'+reviewControls+'</article>';
  }).join('')||'<div class="mentor-scenario-card">No legacy scenario payload. New directional scenarios are disabled in this observer.</div>';
  const provenanceOrder=['Price / AMT','Futures OI','Options OI Walls'];
  const sharedProvenance=(scenarioCards[0]&&scenarioCards[0].evidence_provenance||[])
   .slice().sort((a,b)=>provenanceOrder.indexOf(a.layer)-provenanceOrder.indexOf(b.layer));
  document.getElementById('aie-shared-evidence').innerHTML=sharedProvenance.map(layer=>
   '<div><b>'+escHtml(layer.layer)+'</b> · '+escHtml(layer.status||'UNAVAILABLE')+' · '+escHtml(stamp(layer.timestamp))+'<br>'+escHtml(layer.detail||'')+'</div>'
  ).join('')||'No shared evidence provenance supplied.';
  // Delegate from the stable document root so clicks survive repeated innerHTML
  // refreshes of the scenario cards. Buttons themselves are recreated every poll.
  document.addEventListener('click',async event=>{
   const retry=event.target&&event.target.closest?event.target.closest('.scenario-admit-retry'):null;
   if(retry&&!retry.disabled){
    event.preventDefault();retry.disabled=true;const controls=retry.closest('.scenario-review-controls');
    const message=controls&&controls.querySelector('.scenario-review-message');
    try{const admitted=await shadowTradePost('/api/auction-intelligence/shadow-trades/admit',{review_id:retry.dataset.reviewId},retry.dataset.idempotencyKey);
     if(message)message.textContent='Review recorded · trade admitted '+admitted.status+' · '+admitted.trade_id;
     retry.textContent='Admitted';await refreshShadowTradeManager();
    }catch(error){if(message)message.textContent='Review recorded — trade admission pending · '+error.message;retry.disabled=false;retry.textContent='Retry admission';}
    return;
   }
   const button=event.target&&event.target.closest?event.target.closest('.scenario-review-button'):null;
   if(!button||button.disabled)return;
   const cardId=button.dataset.reviewCard,decision=button.dataset.reviewDecision;
   if(!cardId||!['APPROVE_TRACK_SHADOW','REJECT'].includes(decision))return;
   event.preventDefault();
   const controls=button.closest('.scenario-review-controls');
   if(!controls)return;
   const message=controls.querySelector('.scenario-review-message');
   const buttons=Array.from(controls.querySelectorAll('button'));
   const labels=buttons.map(b=>b.textContent);
   buttons.forEach(b=>b.disabled=true);
   button.textContent='Saving...';
   message.textContent='Submitting authenticated review…';
   const csrfToken=window.AIE_CSRF_TOKEN;
   const idempotencyKey=(window.crypto&&typeof window.crypto.randomUUID==='function')
    ?window.crypto.randomUUID()
    :'aie-'+Date.now().toString(36)+'-'+Math.random().toString(36).slice(2)+'-'+Math.random().toString(36).slice(2);
   try{
    if(!csrfToken)throw new Error('CSRF token unavailable; reload the dashboard and retry.');
    const response=await fetch('/api/auction-intelligence/scenarios/'+encodeURIComponent(cardId)+'/review',{
     method:'POST',
     headers:{'Content-Type':'application/json','X-AIE-CSRF-Token':csrfToken,'Idempotency-Key':idempotencyKey},
     credentials:'same-origin',
     body:JSON.stringify({decision:decision,idempotency_key:idempotencyKey})
    });
    let result={};
    try{result=await response.json();}catch(_parseError){}
    if(!response.ok)throw new Error(result.detail||('Review request failed (HTTP '+response.status+')'));
    if(decision==='APPROVE_TRACK_SHADOW'){
     const admissionKey=shadowTradeRequestKey();
     try{
      const admitted=await shadowTradePost('/api/auction-intelligence/shadow-trades/admit',{review_id:result.review_id},admissionKey);
      message.textContent='Review recorded · trade admitted '+admitted.status+' · '+admitted.trade_id;
      button.textContent='Approved · Tracking';await refreshShadowTradeManager();
     }catch(admissionError){
      message.textContent='Review recorded — trade admission pending · '+admissionError.message;
      const retry=document.createElement('button');retry.type='button';retry.className='scenario-review-button scenario-admit-retry';
      retry.textContent='Retry admission';retry.dataset.reviewId=result.review_id;retry.dataset.idempotencyKey=admissionKey;
      controls.appendChild(retry);button.textContent='Review saved';
     }
    }else{
     message.textContent='Recorded '+result.decision+' by '+result.reviewer+' · '+stamp(result.reviewed_at)+' · '+(result.duplicate?'idempotent replay':'saved');
     button.textContent='Rejected';
    }
   }catch(error){
    message.textContent='Review not recorded: '+(error&&error.message?error.message:String(error));
    buttons.forEach((b,i)=>{b.disabled=false;b.textContent=labels[i];});
    if(typeof window.alert==='function')window.alert(message.textContent);
   }
  });
  document.getElementById('aie-evidence').textContent=
   'Live staleness · '+live.status+' ('+liveAge+') · Stored-at-generation freshness · '+(dq.freshness||'UNKNOWN')+
   ' · OI alignment · '+(dq.oi_alignment||'UNKNOWN')+
   ' · Price OHLC · '+(dq.price_ohlc_quality||'UNKNOWN')+
   ' · Sequence · '+(dq.sequence_quality||'UNKNOWN')+
   ' · Completed bars in auction · '+(current.completed_bars??'—')+
   ' · Location episode · '+((current.location_episode&&current.location_episode.label)||'Unavailable')+
   ' · Episode state · '+((current.location_episode&&current.location_episode.state)||'Unavailable')+
   ' · Intrabar boundary wick · '+((current.intrabar_boundary_wick_interaction&&current.intrabar_boundary_wick_interaction.tags||[]).join(', ')||'No classified interaction')+
   ' · Wick reference · '+((current.intrabar_boundary_wick_interaction&&current.intrabar_boundary_wick_interaction.reference)||'Unavailable')+
   ' · Prototype profile · '+(current.developing_profile&&current.developing_profile.method||'not available');
  const hypotheses=report.hypotheses;
  const noHypotheses=hypotheses==null||(Array.isArray(hypotheses)&&hypotheses.length===0)||(typeof hypotheses==='string'&&!hypotheses.trim());
  document.getElementById('aie-hypotheses').textContent=noHypotheses?'None recorded':(typeof hypotheses==='string'?hypotheses:JSON.stringify(hypotheses));
  const rows=data.disagreements||[];
  document.getElementById('aie-disagreements').innerHTML=rows.map(row=>
   '<tr><td>'+escHtml(row.reference_engine)+'</td><td>'+escHtml(stamp(row.reference_as_of))+'</td>'+
   '<td>'+escHtml(row.reference_state||'Unavailable')+'</td><td>'+escHtml(row.mentor_state||'Unavailable')+'</td>'+
   '<td>'+escHtml(row.comparison_status)+'</td><td>'+escHtml(row.explanation||'')+'</td></tr>'
  ).join('')||'<tr><td colspan="6">No reference comparison records</td></tr>';
  status.textContent=(data.notice||'Independent observer')+' · '+report.symbol+' · report #'+report.report_id;
 }catch(e){
  status.textContent='Auction Intelligence unavailable: '+e.message;
 }
}


const shadowTradeStates=['APPROVED_NEEDS_ENTRY_PLAN','PENDING_ENTRY','ACTIVE','PAUSED_DATA_GAP','CLOSED_TARGET','CLOSED_INVALIDATED','CLOSED_HUMAN','EXPIRED'];
function shadowTradeRequestKey(){return (window.crypto&&typeof window.crypto.randomUUID==='function')?window.crypto.randomUUID():'shadow-'+Date.now().toString(36)+'-'+Math.random().toString(36).slice(2);}
async function shadowTradePost(path,payload,key){
 const csrf=window.AIE_CSRF_TOKEN;if(!csrf)throw new Error('CSRF token unavailable; reload dashboard.');
 const response=await fetch(path,{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-AIE-CSRF-Token':csrf,'Idempotency-Key':key||shadowTradeRequestKey()},body:JSON.stringify(payload)});
 let body={};try{body=await response.json();}catch(_){}
 if(!response.ok)throw new Error(body.detail||('HTTP '+response.status));return body;
}
function filterCurrentAuctionPendingReviews(pending, report, nowMs){
 const now=Number.isFinite(nowMs)?nowMs:Date.now();
 const cutoff=now-4*60*60*1000;
 const sessionStart=report&&report.auction_start?Date.parse(report.auction_start):NaN;
 return (pending||[]).filter(review=>{
  const reviewedAt=Date.parse(review.reviewed_at||'');
  const candleOpen=Date.parse(review.candle_open||'');
  const withinRecentWindow=Number.isFinite(reviewedAt)&&reviewedAt<=now&&reviewedAt>=cutoff;
  const belongsToActiveSession=Number.isFinite(sessionStart)&&Number.isFinite(candleOpen)&&candleOpen>=sessionStart&&candleOpen<=now;
  return withinRecentWindow||belongsToActiveSession;
 });
}
function renderShadowTradePanel(trades,pending){
 const terminal=['CLOSED_TARGET','CLOSED_INVALIDATED','CLOSED_HUMAN','EXPIRED'];
 const counts=shadowTradeStates.map(state=>({state,count:trades.filter(t=>t.state===state).length}));
 document.getElementById('shadow-trade-counts').innerHTML=counts.map(x=>'<article class="ladder-metric shadow-v2-card"><small>'+escHtml(x.state)+'</small><strong>'+x.count+'</strong><div class="detail">BTCUSD shadow ledger</div></article>').join('');
 const currentSessionPending=filterCurrentAuctionPendingReviews(pending,latestAieTimingReport,Date.now());
 document.getElementById('shadow-trade-pending-reviews').innerHTML=currentSessionPending.map(review=>
  '<article class="mentor-scenario-card"><h4>APPROVED REVIEW · '+escHtml(review.scenario_key)+' · '+escHtml(review.direction)+'</h4><div class="scenario-status">APPROVED REVIEW · AWAITING TRADE ADMISSION</div><div class="scenario-provenance">Review '+escHtml(review.review_id)+' · Reviewed '+escHtml(review.reviewed_at)+' · Report candle '+escHtml(review.candle_open)+'</div><button type="button" class="scenario-review-button shadow-admit-review" data-review-id="'+escHtml(review.review_id)+'" data-idempotency-key="'+shadowTradeRequestKey()+'">Admit approved review to shadow tracking</button></article>'
 ).join('')||((pending||[]).length?'<div class="mentor-scenario-card">No recent approved reviews awaiting admission.</div>':'');
 document.getElementById('shadow-trade-cards').innerHTML=trades.map(t=>{
  const id=escHtml(t.trade_id),state=t.state;
  const fields=[['Direction',t.direction],['Entry mode',t.entry_mode],['Entry reference',t.entry_reference],['Entry price',t.entry_price],['Invalidation',t.invalidation_price],['Target',t.target_price],['Entry timestamp',t.entry_at],['Next eligible bar',t.next_eligible_bar_open],['Pending bars',t.pending_bars_elapsed],['Active bars',t.active_bars_elapsed],['Close reason',t.close_reason||t.expiry_reason]];
  const detail=fields.map(([k,v])=>'<div><dt>'+escHtml(k)+'</dt><dd>'+escHtml(v==null?'—':v)+'</dd></div>').join('');
  let actions='';
  if(state==='APPROVED_NEEDS_ENTRY_PLAN')actions='<form class="shadow-entry-plan" data-direction="'+escHtml(t.direction)+'" data-trade="'+id+'"><h4>Freeze entry plan</h4><label>Entry mode <select name="entry_mode"><option value="SYSTEM_SHADOW_ENTRY">SYSTEM_SHADOW_ENTRY · NEXT_ELIGIBLE_30M_BAR_OPEN</option><option value="HUMAN_ACTUAL_ENTRY">HUMAN_ACTUAL_ENTRY · HUMAN_REPORTED</option></select></label><label>Entry reference (optional for system; required for human) <input name="entry_reference" type="number" step="any"></label><label>Invalidation <input name="invalidation_price" type="number" step="any" required></label><label>Target <input name="target_price" type="number" step="any" required></label><button class="scenario-review-button" type="submit">Submit frozen entry plan</button><span class="scenario-review-message"></span></form>';
  if(state==='PENDING_ENTRY'&&t.entry_mode==='HUMAN_ACTUAL_ENTRY')actions='<form class="shadow-human-entry-report" data-trade="'+id+'"><h4>Record human-reported entry</h4><label>Actual entry price <input name="entry_price" type="number" step="any" required></label><label>Actual entry timestamp <input name="entry_at" type="datetime-local" required></label><small>Recorded as HUMAN_REPORTED_NOT_BROKER_VERIFIED; no broker verification.</small><button class="scenario-review-button" type="submit">Record actual entry</button><span class="scenario-review-message"></span></form>';
  if(state==='ACTIVE'||state==='PAUSED_DATA_GAP')actions+='<form class="shadow-manual-close" data-trade="'+id+'"><h4>Manual close · CLOSED_HUMAN</h4><label>Exit price <input name="exit_price" type="number" step="any" required></label><label>Exit timestamp <input name="exit_at" type="datetime-local" required></label><label>Reason <input name="reason" value="HUMAN_CLOSE"></label><button class="scenario-review-button" type="submit">Record manual close</button><span class="scenario-review-message"></span></form>';
  return '<article class="mentor-scenario-card"><h4>'+escHtml(t.direction+' · '+t.symbol)+'</h4><div class="scenario-status">'+escHtml(state)+'</div><div class="scenario-provenance">Trade '+id+' · Review '+escHtml(t.review_id)+' · '+escHtml(t.episode_key)+'</div><dl>'+detail+'</dl>'+actions+'<div class="scenario-review-controls"><button class="scenario-review-button shadow-events-toggle" data-trade="'+id+'">View append-only event history</button><span class="scenario-review-message" id="shadow-events-'+id+'"></span></div></article>';
 }).join('')||'<div class="mentor-scenario-card">No admitted BTCUSD shadow trades yet.</div>';
 document.getElementById('shadow-trade-status').textContent='Ledger rows '+trades.length+' · terminal states '+trades.filter(t=>terminal.includes(t.state)).length+' · SHADOW_ONLY · $0 real capital.';
}
async function refreshShadowTradeManager(){
 const status=document.getElementById('shadow-trade-status');if(!status)return;
 try{const responses=await Promise.all([fetch('/api/auction-intelligence/shadow-trades',{credentials:'same-origin'}),fetch('/api/auction-intelligence/shadow-trades/pending-reviews',{credentials:'same-origin'})]);if(responses.some(r=>!r.ok))throw new Error('AIE trade/review ledger read unavailable');const data=await responses[0].json(),pending=await responses[1].json();renderShadowTradePanel(data.trades||[],pending.reviews||[]);}
 catch(e){status.textContent='Shadow Trade Manager unavailable: '+e.message;}
}
document.addEventListener('change',event=>{
 const select=event.target&&event.target.closest?event.target.closest('.shadow-entry-plan select[name="entry_mode"]'):null;
 if(!select)return;const form=select.closest('form');const human=form.querySelector('.shadow-human-entry');if(human)human.hidden=select.value!=='HUMAN_ACTUAL_ENTRY';
});
document.addEventListener('submit',async event=>{
 const form=event.target;if(!form||(!form.matches('.shadow-entry-plan')&&!form.matches('.shadow-human-entry-report')&&!form.matches('.shadow-manual-close')))return;
 event.preventDefault();const message=form.querySelector('.scenario-review-message');const buttons=form.querySelectorAll('button');buttons.forEach(b=>b.disabled=true);
 const trade=form.dataset.trade;
 try{
  if(form.matches('.shadow-entry-plan')){
   const mode=form.elements.entry_mode.value,reference=form.elements.entry_reference.value;
   if(mode==='HUMAN_ACTUAL_ENTRY'&&!reference)throw new Error('Human entry mode requires a reference price to validate the frozen risk plan.');
   const plan={direction:form.dataset.direction,entry_mode:mode,entry_reference:reference===''?null:reference,invalidation_price:form.elements.invalidation_price.value,target_price:form.elements.target_price.value};
   const result=await shadowTradePost('/api/auction-intelligence/shadow-trades/'+encodeURIComponent(trade)+'/entry-plan',plan);
   message.textContent=mode==='HUMAN_ACTUAL_ENTRY'?'Entry plan frozen · record the actual price and timestamp after entry occurs.':'Entry plan frozen · '+result.status+' · NEXT_ELIGIBLE_30M_BAR_OPEN '+(result.next_eligible_bar_open||'');
  }else if(form.matches('.shadow-human-entry-report')){
   const payload={entry_price:form.elements.entry_price.value,entry_at:new Date(form.elements.entry_at.value).toISOString(),entry_provenance:'HUMAN_REPORTED'};
   const entered=await shadowTradePost('/api/auction-intelligence/shadow-trades/'+encodeURIComponent(trade)+'/entry',payload);
   message.textContent='Human entry recorded · '+entered.status+' · HUMAN_REPORTED_NOT_BROKER_VERIFIED';
  }else{
   const payload={exit_price:form.elements.exit_price.value,exit_at:new Date(form.elements.exit_at.value).toISOString(),reason:form.elements.reason.value};
   const result=await shadowTradePost('/api/auction-intelligence/shadow-trades/'+encodeURIComponent(trade)+'/close',payload);
   message.textContent='Manual exit recorded · '+result.status+' · HUMAN_REPORTED_NOT_BROKER_VERIFIED';
  }
  await refreshShadowTradeManager();
 }catch(e){message.textContent='Not completed: '+e.message;buttons.forEach(b=>b.disabled=false);}
});
document.addEventListener('click',async event=>{
 const admit=event.target&&event.target.closest?event.target.closest('.shadow-admit-review'):null;
 if(admit&&!admit.disabled){event.preventDefault();admit.disabled=true;const reviewId=admit.dataset.reviewId;try{const result=await shadowTradePost('/api/auction-intelligence/shadow-trades/admit',{review_id:reviewId},admit.dataset.idempotencyKey);admit.textContent='Admitted · '+result.status;await refreshShadowTradeManager();}catch(e){admit.disabled=false;admit.textContent='Retry admission · '+e.message;}return;}
 const button=event.target&&event.target.closest?event.target.closest('.shadow-events-toggle'):null;if(!button)return;
 const trade=button.dataset.trade,target=document.getElementById('shadow-events-'+trade);if(!target)return;
 button.disabled=true;try{const r=await fetch('/api/auction-intelligence/shadow-trades/'+encodeURIComponent(trade)+'/events',{credentials:'same-origin'});if(!r.ok)throw new Error('HTTP '+r.status);const data=await r.json();target.textContent=(data.events||[]).map(e=>e.event_type+' · '+e.created_at+' · '+JSON.stringify(e.payload)).join(' | ')||'No events';}catch(e){target.textContent='Events unavailable: '+e.message;}finally{button.disabled=false;}
});

async function refreshGammaBlast(){
 const status=document.getElementById('gamma-blast-active');
 try{
  const response=await fetch('/api/options-gamma-shadow',{cache:'no-store'});
  const data=await response.json();
  const n=v=>v===null||v===undefined?'—':Number(v).toFixed(2);
  document.getElementById('gamma-blast-kpis').innerHTML=
   '<div class="options-kpi"><small>Shadow Trades</small><strong>'+Number(data.trade_count||0)+'</strong></div>'+
   '<div class="options-kpi"><small>Win Rate</small><strong>'+(data.win_rate===null?'—':n(data.win_rate)+'%')+'</strong></div>'+
   '<div class="options-kpi"><small>Cumulative Net R</small><strong>'+n(data.cumulative_net_r)+'R</strong></div>';
  const active=data.active;
  status.textContent='Active Ticket Status · '+(active?
   active.side+' '+active.symbol+' · '+active.status+' · mark '+n(active.last_mark_price)+' · current '+n(active.current_r)+'R · peak '+n(active.peak_r)+'R':
   (data.reason||'No active shadow ticket'))+' · '+(data.notice||'SHADOW ONLY · $0 REAL CAPITAL · NO ORDERS');
  document.getElementById('gamma-blast-recent').innerHTML=(data.recent||[]).map(t=>
   '<tr><td>'+escHtml(t.expiry_date)+'</td><td>'+fmtGammaEntryTime(t.entry_ts||t.entry_candle_ts)+'</td><td>'+escHtml(t.side)+'</td><td>'+escHtml(t.symbol)+'</td><td>'+escHtml(t.status)+'</td>'+
   '<td>'+n(t.entry_price)+'</td><td>'+n(t.last_mark_price)+'</td>'+
   '<td>'+n(t.current_r)+'R / '+n(t.peak_r)+'R</td><td>'+n(t.realized_net_r)+'R</td>'+
   '<td>'+escHtml(t.exit_reason||'—')+'</td></tr>'
  ).join('')||'<tr><td colspan="10">No shadow trades logged yet</td></tr>';
 }catch(e){status.textContent='Gamma Blast shadow ledger unavailable: '+e.message+' · SHADOW ONLY · $0 REAL CAPITAL · NO ORDERS';}
}
async function refreshGammaBlastV02(){
 const status=document.getElementById('gamma-blast-v02-status');
 try{
  const response=await fetch('/api/options-gamma-shadow-v02',{cache:'no-store'});
  if(!response.ok) throw new Error('API '+response.status);
  const data=await response.json();
  const rows=data.recent||[];
  const num=v=>v===null||v===undefined?'—':Number(v).toFixed(2);
  document.getElementById('gamma-blast-v02-kpis').innerHTML=
   '<div class="options-kpi"><small>V0.2 Evaluations</small><strong>'+Number(data.trade_count||0)+'</strong></div>';
  document.getElementById('gamma-blast-v02-recent').innerHTML=rows.map(t=>
   '<tr><td>'+fmtGammaEntryTime(t.timestamp)+'</td><td>'+escHtml(t.status||'—')+'</td>'+
   '<td>'+escHtml(t.decision_reason||'—')+'</td><td>'+num(t.strike)+'</td>'+
   '<td>'+num(t.entry_premium)+'</td><td>'+num(t.realized_r)+'R</td></tr>'
  ).join('')||'<tr><td colspan="6">No V0.2 evaluations logged yet</td></tr>';
  status.textContent=(data.notice||'V0.2 · SHADOW ONLY · $0 REAL CAPITAL · NO ORDERS')+
   ' · '+(data.status==='READY'?'Latest 50 rows by evaluation timestamp':'Ledger unavailable');
 }catch(e){
  status.textContent='Gamma Blast V0.2 unavailable: '+e.message+' · SHADOW ONLY · $0 REAL CAPITAL · NO ORDERS';
  document.getElementById('gamma-blast-v02-recent').innerHTML=
   '<tr><td colspan="6">V0.2 ledger unavailable</td></tr>';
 }
}
async function refresh(){
 const r=await fetch('/api/overview',{cache:'no-store'});if(!r.ok)throw new Error('API '+r.status);
 const d=await r.json();latestBtcOverview=d;renderConfluence('btc',latestBtcOverview,latestBtcOptions);await Promise.all([refreshAuctionIntelligence(),refreshOptionsOi()]);const l=d.live||{},sh=d.shadow||{};
 renderValueLadder('btc',d.value_ladder);
 setText('asof','UTC '+new Date(d.as_of_utc).toISOString().replace('T',' ').slice(0,19));
 const px=l.price||{};setText('price',fmt(px.close_value));
 setText('price-time',px.candle_time?'Candle '+new Date(px.candle_time).toISOString().slice(0,16)+' UTC':'No live candle');
 const dis=document.getElementById('discovery');dis.textContent=l.discovery||'UNKNOWN';dis.className='metric '+cls(l.discovery);
 const oi=l.oi||{};const oiEl=document.getElementById('oi-class');oiEl.textContent=oi.class||'UNKNOWN';oiEl.className='metric '+cls(oi.class);
 setText('oi-delta',oi.delta===null?'OI unavailable':'Δ '+fmt(oi.delta)+' BTC');
 
 
 
 
 
 
 const state=sh.state||{};setText('shadow-state',state.shadow_started_at?'Started '+new Date(state.shadow_started_at).toISOString().slice(0,16)+' · baseline '+fmt(state.starting_realized_r)+'R':'Shadow migration not applied');
 const auction=d.auction_context||{};
 setText('auction-close',auction.close_location||'Unavailable');
 setText('auction-migration',auction.value_migration||'Unavailable');
 setText('auction-swing',auction.swing_structure||'Unavailable');
 setText('auction-date',auction.session_date?'Completed auction '+auction.session_date+' UTC · descriptive, non-predictive':'Completed auction context unavailable');
 const liveSwing=auction.live_intraday_swing||{};
 const currentRange=liveSwing.current_range, priorRange=liveSwing.prior_range;
 const priorStatus=liveSwing.prior_structure_status||{}, inflection=priorStatus.inflection||{};
 const liveSwingText=currentRange&&priorRange
  ? 'LIVE RANGE COMPARISON VS PRIOR AUCTION · NOT CONFIRMED SWING STRUCTURE · '+(liveSwing.label||'Unavailable')+' · Current '+fmt(currentRange.low)+' – '+fmt(currentRange.high)+' vs prior '+fmt(priorRange.low)+' – '+fmt(priorRange.high)+' · '+(liveSwing.completed_candles||0)+' completed candles'
  : 'LIVE INTRADAY RANGE · '+(liveSwing.label||'Unavailable')+' · Range comparison unavailable';
 const statusText=(priorStatus.label||'PRIOR STRUCTURE UNAVAILABLE')+(inflection.price_name?' · '+inflection.price_name+' '+fmt(inflection.price)+' · '+inflection.value_name+' '+fmt(inflection.value):'');
 setText('live-swing-vs-prior',liveSwingText);
 const btcStatusNode=document.getElementById('btc-prior-structure-status');
 if(btcStatusNode)btcStatusNode.className='sub structure-status '+(priorStatus.status==='BROKEN'?'red':priorStatus.status==='INTACT'?'green':'amber');
 setText('btc-prior-structure-status',statusText);

 const progression=d.subsession_value_progression||[];
 const progressionNode=document.getElementById('subsession-value-progression');
 if(progressionNode)progressionNode.innerHTML=progression.map(s=>
  '<tr><td>'+escHtml(s.sub_session)+'</td><td>'+s.candles+'</td><td>'+fmt(s.open)+'</td><td>'+fmt(s.high)+'</td><td>'+fmt(s.low)+'</td><td>'+fmt(s.close)+'</td><td>'+fmt(s.val)+'</td><td>'+fmt(s.poc)+'</td><td>'+fmt(s.vah)+'</td><td>'+escHtml(s.value_step)+'</td></tr>'
 ).join('')||'<tr><td colspan="10">No completed candles available for today</td></tr>';
 const trades=sh.trades||[];const open=trades.filter(t=>t.status==='OPEN').length;const total=trades.filter(t=>t.realized_r!==null).reduce((a,t)=>a+Number(t.realized_r),0);
 const totals=sh.totals||{};setText('shadow-r',Number(totals.realized_r||0).toFixed(2)+'R');const shadowStateNode=document.getElementById('shadow-state');if(shadowStateNode)setText('shadow-state',(shadowStateNode.textContent||'')+' · '+(totals.open_trades||0)+' open · '+(totals.total_trades||0)+' total trades');
}
document.getElementById('tab-btc').addEventListener('click',()=>selectMarket('btc'));document.getElementById('tab-nifty').addEventListener('click',()=>selectMarket('nifty'));document.getElementById('tab-xaut').addEventListener('click',()=>selectMarket('xaut'));
let activeRefreshPromise=null;
function refreshActiveMarket(){
 if(document.hidden)return Promise.resolve();
 if(activeRefreshPromise)return activeRefreshPromise;
 activeRefreshPromise=(async()=>{
  if(activeMarket==='btc')await refresh();
  else if(activeMarket==='xaut')await refreshXaut();
  else await refreshNifty();
 })();
 return activeRefreshPromise.finally(()=>{activeRefreshPromise=null;});
}
const manualRefreshButton=document.getElementById('manual-refresh');
manualRefreshButton.addEventListener('click',async()=>{
 manualRefreshButton.disabled=true;manualRefreshButton.textContent='Refreshing…';
 try{await refreshActiveMarket();}
 catch(e){setText('asof','Data unavailable: '+e.message);}
 finally{manualRefreshButton.disabled=false;manualRefreshButton.textContent='Refresh';}
});
if(!document.hidden)refreshActiveMarket().catch(e=>{setText('asof','Data unavailable: '+e.message);});
</script></body></html>"""
