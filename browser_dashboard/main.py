"""Single-page read-only V1.7 / Playbook v1.4 observation dashboard."""
from __future__ import annotations

import os
import time
import secrets
import threading
from datetime import date, datetime, timedelta, timezone
from uuid import UUID
from decimal import Decimal
from urllib.parse import urlparse

import psycopg
from fastapi import FastAPI, HTTPException, Depends
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.responses import HTMLResponse, JSONResponse
from psycopg.rows import dict_row

from amt_engine.playbook_v13 import classify_discovery
from browser_dashboard.auction_context import (
    build_prior_auction_context, classify_live_range, build_prior_structure_status,
)

EXPECTED_HOST = "ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech"
EXPECTED_SOURCE_HOST = "ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech"
EXPECTED_DATABASE = "amt_research"
EXPECTED_ROLE = "amt_dashboard_ro"

app = FastAPI(title="BTC V1.7 / Playbook V1.4 Observation Dashboard")
security = HTTPBasic()
OVERVIEW_CACHE_TTL_SECONDS = 45
_response_cache = {}
_response_cache_lock = threading.Lock()


def _cached_json(cache_key, loader):
    """Return a per-endpoint in-memory response cache without duplicate DB refreshes."""
    with _response_cache_lock:
        now = time.monotonic()
        cached = _response_cache.get(cache_key)
        if cached is not None and now - cached["at"] < OVERVIEW_CACHE_TTL_SECONDS:
            return JSONResponse(cached["data"])
        data = loader()
        _response_cache[cache_key] = {"at": time.monotonic(), "data": data}
        return JSONResponse(data)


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
    return _json({
        "value_ladder": btc_ladder,
        "as_of_utc": now,
        "profile": profile,
        "prior_profile": prior_profile,
        "developing": live_developing,
        "subsession_value_progression": _calculate_subsession_value_progression(
            latest_price_rows, session_start.date(), now
        ),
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
        None if latest is None else latest["close"],
        {"vah": prior.get("vah") if prior else None,
         "poc": prior.get("poc") if prior else None,
         "val": prior.get("val") if prior else None},
        {"vah": developing.get("vah") if developing else None,
         "poc": developing.get("poc") if developing else None,
         "val": developing.get("val") if developing else None},
        len(prefix),
    )
    return _json({"value_ladder":nifty_ladder,"as_of_utc":now,"latest_price":None if latest is None else {
        "close":float(latest["close"]),"timestamp":latest["timestamp"].to_pydatetime()},
        "prior":prior,"developing":None if developing is None else {
        "dvah":developing["vah"],"dpoc":developing["poc"],"dval":developing["val"],"status":"READY"},
        "progress":f"{len(prefix)}/13","diagnostics":diagnostics,
        "current_range":current_range,"prior_range":prior_range,
        "intraday_value_progression":_calculate_nifty_intraday_value_progression(
            bars, day, local_now, calculate_profile
        ),
        "live_intraday_swing":nifty_live_swing})


@app.get("/api/nifty-overview")
def nifty_overview(_username: str = Depends(require_dashboard_auth)):
    try:
        return _cached_json("nifty", load_nifty_overview)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Nifty data unavailable: {type(exc).__name__}") from exc

def _build_options_strike_context(rows, spot_price, snapshot_ts):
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
        "put_gex_wall": None, "iv_skew": None, "strikes": [],
    }
    if spot is None or spot <= 0 or snapshot_ts is None:
        return unavailable
    snapshot_ts = snapshot_ts.astimezone(timezone.utc)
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
    call_gex, put_gex, call_iv, put_iv = {}, {}, [], []
    for row, strike, oi, kind in selected:
        item = by_strike.setdefault(strike, {
            "strike_price": strike, "call_oi_btc": 0.0, "put_oi_btc": 0.0,
            "call_gex": 0.0, "put_gex": 0.0,
        })
        gamma, iv = num(row.get("gamma")), num(row.get("mark_iv"))
        exposure = gamma * oi * spot * spot if gamma is not None and gamma >= 0 else None
        if kind == "call_options":
            item["call_oi_btc"] += oi
            call_total += oi
            if exposure is not None:
                item["call_gex"] += exposure
                call_gex[strike] = call_gex.get(strike, 0.0) + exposure
            if strike >= spot and iv is not None and iv >= 0:
                call_iv.append(iv)
        else:
            item["put_oi_btc"] += oi
            put_total += oi
            if exposure is not None:
                item["put_gex"] += exposure
                put_gex[strike] = put_gex.get(strike, 0.0) + exposure
            if strike <= spot and iv is not None and iv >= 0:
                put_iv.append(iv)

    candidate_strikes = sorted(by_strike)
    payouts = {}
    for settlement in candidate_strikes:
        payouts[settlement] = sum(
            (max(settlement - strike, 0.0) if kind == "call_options" else max(strike - settlement, 0.0)) * oi
            for _, strike, oi, kind in selected
        )
    max_pain = min(candidate_strikes, key=lambda strike: (payouts[strike], strike))
    call_avg = sum(call_iv) / len(call_iv) if call_iv else None
    put_avg = sum(put_iv) / len(put_iv) if put_iv else None
    scale = 100.0 if call_avg is not None and put_avg is not None and max(abs(call_avg), abs(put_avg)) <= 5 else 1.0
    skew = (call_avg - put_avg) * scale if call_avg is not None and put_avg is not None else None
    return {
        "status": "READY", "expiry_code": expiry_code, "spot_price": spot,
        "max_pain": max_pain, "local_pcr": put_total / call_total if call_total else None,
        "call_gex_wall": max(call_gex, key=lambda k: (call_gex[k], -k)) if call_gex else None,
        "put_gex_wall": max(put_gex, key=lambda k: (put_gex[k], -k)) if put_gex else None,
        "iv_skew": skew,
        "strikes": [by_strike[k] for k in sorted(by_strike, reverse=True)],
    }


def _render_open_interest_by_strike_chart(context):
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
    top, bottom, row_h, center = 42.0, 22.0, 32.0, 500.0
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
        cw, pw = calls / max_oi * 410.0, puts / max_oi * 410.0
        svg.append('<rect class="oi-call-bar" x="500" y="{:.2f}" width="{:.2f}" height="18" rx="3"/>'.format(yy-bh/2, cw))
        svg.append('<rect class="oi-put-bar" x="{:.2f}" y="{:.2f}" width="{:.2f}" height="18" rx="3"/>'.format(500-pw, yy-bh/2, pw))
        svg.append('<text class="oi-strike-label" x="500" y="{:.2f}" text-anchor="middle">{}</text>'.format(yy-7, html.escape("{:,.0f}".format(strike))))
    cmp_y = y(spot)
    svg.append('<line class="oi-cmp-line" x1="18" y1="{:.2f}" x2="982" y2="{:.2f}"/>'.format(cmp_y, cmp_y))
    svg.append('<rect class="oi-cmp-tag" x="850" y="{:.2f}" width="132" height="22" rx="5"/>'.format(cmp_y-12))
    svg.append('<text class="oi-cmp-text" x="916" y="{:.2f}" text-anchor="middle">CMP {}</text>'.format(cmp_y+4, html.escape("$" + "{:,.0f}".format(spot))))
    svg.append('<text class="oi-axis-label" x="500" y="18" text-anchor="middle">PUT OI ← · CALL OI →</text></svg>')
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
                                              WHERE snapshot_ts <= latest.ts - interval '30 minutes')
                    UNION ALL SELECT '1h', (SELECT max(snapshot_ts) FROM options_oi.btc_chain_snapshots, latest
                                            WHERE snapshot_ts <= latest.ts - interval '1 hour')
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
                "strike_context": empty_context, "strike_chart_svg": _render_open_interest_by_strike_chart(empty_context)}
    model = build_options_context(current, {k: grouped[k] for k in ("30m", "1h", "session_open")})
    strike_context = _build_options_strike_context(current, current[0]["spot_price"], current[0]["snapshot_ts"])
    return _json({"status": "READY", **model, "snapshot_times": timestamps,
                  "spot_price": current[0]["spot_price"], "strike_context": strike_context,
                  "strike_chart_svg": _render_open_interest_by_strike_chart(strike_context)})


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


@app.get("/", response_class=HTMLResponse)
def index(_username: str = Depends(require_dashboard_auth)):
    return HTML


@app.get("/health")
def health():
    return {"status": "ok", "service": "btc-v17-v14-dashboard"}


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
<title>BTCUSD | NIFTY 50 Spot · AMT Dashboard</title>
<style>
:root{color-scheme:dark;--bg:#0b1018;--panel:#121b28;--line:#243247;--muted:#93a4b8;--text:#e8eef7;--cyan:#58c7dc;--green:#52d6a1;--red:#ff7b86;--amber:#f2c66d}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 Inter,ui-sans-serif,system-ui,sans-serif}
main{max-width:1440px;margin:auto;padding:22px}header{display:flex;justify-content:space-between;align-items:center;gap:16px;border-bottom:1px solid var(--line);padding-bottom:16px;margin-bottom:18px}
h1{font-size:20px;margin:0;letter-spacing:.02em}h2{font-size:13px;color:var(--muted);font-weight:650;text-transform:uppercase;letter-spacing:.09em;margin:0 0 14px}
small,.muted{color:var(--muted)}.stamp{font:12px ui-monospace,monospace;color:var(--muted)}
.grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-bottom:12px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px;min-width:0}
.metric{font:600 23px ui-monospace,monospace;margin-top:7px}.sub{font-size:12px;color:var(--muted);margin-top:4px}
.section{margin-top:14px}.levels{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
.level{padding:12px;border:1px solid var(--line);border-radius:9px}.level b{display:block;font:600 18px ui-monospace,monospace;margin-top:5px}
table{width:100%;border-collapse:collapse;font-size:12px}th,td{text-align:left;padding:9px 8px;border-bottom:1px solid var(--line);white-space:nowrap}th{color:var(--muted);font-weight:600}
.scroll{overflow-x:auto}.pill{display:inline-block;border:1px solid var(--line);border-radius:999px;padding:3px 8px;font-size:11px}
.green{color:var(--green)}.red{color:var(--red)}.amber{color:var(--amber)}.cyan{color:var(--cyan)}
footer{margin-top:18px;color:var(--muted);font-size:11px}.structure-status{margin-top:9px;padding:8px 10px;border:1px solid var(--line);border-radius:8px;font-weight:700}
.tabbar{display:flex;gap:8px;margin:0 0 16px}.tab{border:1px solid var(--line);background:var(--panel);color:var(--muted);padding:9px 16px;border-radius:9px;font-weight:650;cursor:pointer}.tab.active{color:var(--text);border-color:var(--cyan);box-shadow:inset 0 -2px var(--cyan)}
@media(max-width:900px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:560px){main{padding:12px}.grid{grid-template-columns:1fr 1fr}.metric{font-size:19px}.levels{grid-template-columns:1fr}}
 
.ladder-card{overflow:hidden}.ladder-heading{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;margin-bottom:12px}
.ladder-heading h2{margin:0 0 3px}.ladder-metrics{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-bottom:12px}
.ladder-metric{min-width:0;padding:9px 11px;border:1px solid var(--line);border-radius:9px;background:#0e1723}
.ladder-metric small{display:block;font-size:10px;letter-spacing:.07em;text-transform:uppercase}
.ladder-metric strong{display:block;font:650 clamp(14px,1.5vw,20px) ui-monospace,monospace;margin-top:3px;overflow-wrap:anywhere}
.ladder-metric .detail{font-size:11px;color:var(--muted);overflow-wrap:anywhere}
.ladder-metric.cmp strong{color:var(--green)}.ladder-metric.above strong{color:var(--amber)}.ladder-metric.below strong{color:var(--cyan)}
.ladder-plot{width:100%;min-width:0}.ladder-svg{display:block;width:100%;height:auto;overflow:visible}
.ladder-svg text{font-family:Inter,ui-sans-serif,system-ui,sans-serif}.ladder-svg .lane-title{fill:var(--muted);font-size:13px;font-weight:700;letter-spacing:.04em}
.ladder-svg .level-label{fill:var(--text);font-size:13px;font-weight:650}.ladder-svg .level-price{fill:var(--muted);font:12px ui-monospace,monospace}
.ladder-svg .prior-line{stroke:#8394ad;stroke-width:1.2;stroke-dasharray:4 4;opacity:.8}.ladder-svg .dev-line{stroke:var(--cyan);stroke-width:1.3;stroke-dasharray:3 4;opacity:.9}
.ladder-svg .leader{stroke:#71839b;stroke-width:1;fill:none}.ladder-svg .cmp-line{stroke:var(--green);stroke-width:3.5}.ladder-svg .cmp-label{fill:#062d22;stroke:var(--green);stroke-width:1}
.ladder-svg .cmp-text{fill:#d8fff0;font-size:14px;font-weight:800}.ladder-svg .axis{stroke:#a8b8cb;stroke-width:2}.ladder-svg .axis-tick{stroke:#a8b8cb;stroke-width:1.5}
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
 .oi-chart-empty{padding:18px;text-align:center;color:var(--muted);border:1px dashed var(--line);border-radius:8px}
 @media(max-width:900px){.options-kpis{grid-template-columns:repeat(3,minmax(0,1fr))}}
 @media(max-width:560px){.options-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.options-kpi{padding:8px}.options-kpi strong{font-size:14px}.options-chart-wrap{padding:7px}}
@media(max-width:767px){main{padding:10px}.ladder-card{padding:10px}.ladder-heading{gap:6px}.ladder-heading h2{font-size:11px}.ladder-heading .sub{font-size:10px}.ladder-metrics{gap:5px}.ladder-metric{padding:7px 6px}.ladder-metric small{font-size:9px;line-height:1.25}.ladder-metric strong{font-size:clamp(11px,3.2vw,15px)}.ladder-metric .detail{font-size:9px;line-height:1.3}.ladder-svg .lane-title{font-size:12px}.ladder-svg .level-label{font-size:12px}.ladder-svg .level-price{font-size:11px}.ladder-svg .cmp-text{font-size:13px}}
@media(max-width:390px){.ladder-metric{padding:6px 4px}.ladder-metric strong{font-size:11px}.ladder-metric .detail{font-size:8px}}
</style></head>
<body><main>
<header><div><h1>MARKET AMT DASHBOARD</h1><div class="muted">Read-only market structure and observation</div></div><div class="stamp" id="asof">Loading…</div></header>
<nav class="tabbar" aria-label="Market dashboard"><button id="tab-btc" class="tab active" type="button">BTCUSD</button><button id="tab-nifty" class="tab" type="button">NIFTY 50 SPOT</button></nav>
<section id="nifty-view" class="section" hidden>
<section class="panel section ladder-card" id="nifty-value-ladder-card" aria-label="NIFTY 50 Spot prior and developing value ladder">
 <div class="ladder-heading"><div><h2>VALUE LADDER · PRIOR VS LIVE DEVELOPING</h2><div class="sub">NIFTY 50 SPOT · Descriptive nearest-level references; no active Playbook triggers</div></div><span class="pill">READ-ONLY</span></div>
 <div class="ladder-metrics" id="nifty-ladder-metrics"></div><div class="ladder-plot" id="nifty-ladder-plot" aria-live="polite"></div>
 <div class="sub ladder-note">Nearest levels are descriptive references only. No NIFTY Playbook trigger or trade-boundary rule is implied.</div>
</section>
<section class="grid">
<div class="panel"><h2>Latest NIFTY 50 Spot</h2><div class="metric" id="nifty-price">—</div><div class="sub" id="nifty-price-time">Completed 15m Yahoo candle</div></div>
<div class="panel"><h2>Prior Session Close Location</h2><div class="metric" id="nifty-close-location">—</div><div class="sub" id="nifty-session-date">—</div></div>
<div class="panel"><h2>Value Migration</h2><div class="metric" id="nifty-migration">—</div><div class="sub">Prior completed auction</div></div>
<div class="panel"><h2>Range Structure</h2><div class="metric" id="nifty-range-structure">—</div><div class="sub">Compared with previous completed session</div></div>
</section>
<section class="panel section"><h2>Prior Completed Session · VAH / POC / VAL</h2><div class="levels"><div class="level"><small>VAH</small><b id="nifty-vah">—</b></div><div class="level"><small>POC</small><b id="nifty-poc">—</b></div><div class="level"><small>VAL</small><b id="nifty-val">—</b></div></div></section>
<section class="panel section"><h2>Live Developing Value · <span id="nifty-progress">0/13</span> completed brackets</h2><div class="levels"><div class="level"><small>dVAH</small><b id="nifty-dvah">—</b></div><div class="level"><small>dPOC</small><b id="nifty-dpoc">—</b></div><div class="level"><div><small>dVAL</small><b id="nifty-dval">—</b></div></div></div><div class="sub" id="nifty-developing-status">Completed 15m Yahoo candles only.</div></section>
<section class="panel section"><h2>Live Intraday Range vs. Prior Day</h2><div class="levels"><div class="level"><small>Current High</small><b id="nifty-current-high">—</b></div><div class="level"><small>Current Low</small><b id="nifty-current-low">—</b></div><div class="level"><small>Prior Range</small><b id="nifty-prior-range">—</b></div></div><div class="sub" id="nifty-range-status">Read-only completed 15m Yahoo range comparison.</div><div class="sub" id="nifty-range-classification">Live range structure: —</div><div class="sub structure-status" id="nifty-prior-structure-status">Prior structure: —</div></section>
<section class="panel section"><h2>NSE INTRADAY VALUE PROGRESSION (IST)</h2>
<div class="scroll"><table><thead><tr><th>Session</th><th>Candles</th><th>Open</th><th>High</th><th>Low</th><th>Close</th><th>VAL</th><th>POC</th><th>VAH</th><th>Value Step</th></tr></thead>
<tbody id="nifty-intraday-value-progression"><tr><td colspan="10">Loading completed NSE brackets…</td></tr></tbody></table></div>
<div class="sub">Read-only profiles from the already-loaded completed 30m NSE brackets · 10-point TPO rows · 70% Value Area.</div></section>
<footer>NIFTY 50 Spot · Yahoo Finance ^NSEI · 10-point TPO rows · 70% value area · 09:15–15:30 IST. No OI or BTC data dependency.</footer>
</section>
<div id="btc-view">
<section class="panel section ladder-card" id="btc-value-ladder-card" aria-label="BTCUSD prior and developing value ladder">
 <div class="ladder-heading"><div><h2>VALUE LADDER · PRIOR VS LIVE DEVELOPING</h2><div class="sub">BTCUSD · Prior VAH/VAL are Playbook v1.4 boundary references only</div></div><span class="pill">READ-ONLY</span></div>
 <div class="ladder-metrics" id="btc-ladder-metrics"></div><div class="ladder-plot" id="btc-ladder-plot" aria-live="polite"></div>
 <div class="sub ladder-note">Prior VAH / VAL are frozen Playbook v1.4 boundary references, not automatic entry signals. Developing values use completed current-session candles only.</div>
</section>
<section class="panel section" id="options-oi-card">
 <div class="ladder-heading"><div><h2>OPTIONS OI · EXPIRY & STRIKE CONTEXT</h2>
 <div class="sub">Delta India live chain snapshots · descriptive OI context only; not directional or execution signals</div></div><span class="pill">READ-ONLY</span></div>
 <div class="sub" id="options-oi-status">Loading options chain snapshot…</div>
 <div class="options-kpis" id="options-oi-kpis" aria-label="Front expiry options context">
  <div class="options-kpi"><small>Max Pain</small><strong>N/A</strong></div>
  <div class="options-kpi"><small>Local BTC OI PCR</small><strong>N/A</strong></div>
  <div class="options-kpi"><small>Call GEX Wall</small><strong>N/A</strong></div>
  <div class="options-kpi"><small>Put GEX Wall</small><strong>N/A</strong></div>
  <div class="options-kpi"><small>IV Skew · Call IV Premium</small><strong>N/A</strong></div>
 </div>
 <div class="options-chart-wrap"><h3>OPEN INTEREST BY STRIKE</h3>
  <div id="options-oi-strike-chart" aria-live="polite"><div class="oi-chart-empty">Awaiting options snapshots…</div></div>
  <div class="sub">Front expiry · Call OI (green) and Put OI (red); dashed yellow line marks exact snapshot CMP.</div>
 </div>
 <div class="scroll"><table><thead><tr><th>Expiry</th><th>Call OI (BTC)</th><th>Put OI (BTC)</th><th>Put / Call</th><th>Largest Call OI</th><th>Largest Put OI</th></tr></thead>
 <tbody id="options-oi-expiries"><tr><td colspan="6">Awaiting options snapshots…</td></tr></tbody></table></div>
 <h3>STRIKE OI CHANGES VS ~30M BASELINE</h3>
 <div class="scroll"><table><thead><tr><th>Baseline</th><th>Contract</th><th>Strike</th><th>Observation</th><th>Δ OI (BTC)</th><th>Δ OI (%)</th></tr></thead>
 <tbody id="options-oi-events"><tr><td colspan="6">Awaiting comparable snapshots…</td></tr></tbody></table></div>
 <div class="sub">PCR = put OI / call OI in the selected ATM ±6 strike window. Walls are highest observed OI in that same window. Missing comparison snapshots are not inferred.</div>
</section>
<section class="grid">
 <div class="panel"><h2>Latest BTC price</h2><div class="metric" id="price">—</div><div class="sub" id="price-time">—</div></div>
 <div class="panel"><h2>Causal discovery</h2><div class="metric" id="discovery">—</div><div class="sub">Completed 30m closes only</div></div>
 <div class="panel"><h2>Live OI class</h2><div class="metric" id="oi-class">—</div><div class="sub" id="oi-delta">—</div></div>
 <div class="panel"><h2>Shadow ledger</h2><div class="metric" id="shadow-r">0.0R</div><div class="sub" id="shadow-state">—</div></div>
</section>
<section class="panel section"><h2>AMT structure — latest complete V1.7 session</h2>
 <div class="levels">
  <div class="level"><small>Prior VAH / current profile</small><b id="vah">—</b></div>
  <div class="level"><small>Prior POC</small><b id="poc">—</b></div>
  <div class="level"><small>Prior VAL</small><b id="val">—</b></div>
 </div>
 <div class="sub" id="profile-meta">—</div>
</section>
<section class="panel section"><h2>LIVE DEVELOPING VALUE · CURRENT SESSION (<span id="developing-progress">0/48</span> CANDLES)</h2>
 <div class="levels">
  <div class="level"><small>dVAH</small><b id="dvah">—</b></div>
  <div class="level"><small>dPOC</small><b id="dpoc">—</b></div>
  <div class="level"><small>dVAL</small><b id="dval">—</b></div>
 </div>
 <div class="sub" id="developing-meta">Live intraday visual aid only · separate from frozen Prior Reference VAH/POC/VAL used by Playbook v1.4.</div>
</section>
<section class="panel section"><h2>Prior Completed Auction · 00:00–00:00 UTC / 05:30–05:30 IST</h2>
 <div class="levels">
  <div class="level"><small>Close Location</small><b id="auction-close">—</b></div>
  <div class="level"><small>Value Migration</small><b id="auction-migration">—</b></div>
  <div class="level"><small>Swing Structure</small><b id="auction-swing">—</b></div>
 </div><div class="sub" id="auction-date">Descriptive context only · compares the latest two completed auctions</div>
</section>
<section class="panel section"><h2>Sub-Session Development · UTC</h2>
 <div class="levels" id="subsessions">
  <div class="level"><small>Asia · 00:00–08:00</small><b>—</b><div class="sub">Range / extension</div></div>
  <div class="level"><small>Europe · 08:00–13:30</small><b>—</b><div class="sub">Range / extension</div></div>
  <div class="level"><small>US · 13:30–00:00</small><b>—</b><div class="sub">Range / extension</div></div>
 </div>
 <h3>SUB-SESSION VALUE PROGRESSION (UTC / IST)</h3>
 <div class="scroll"><table><thead><tr><th>Sub-Session</th><th>Candles</th><th>Open</th><th>High</th><th>Low</th><th>Close</th><th>VAL</th><th>POC</th><th>VAH</th><th>Value Step</th></tr></thead><tbody id="subsession-value-progression"><tr><td colspan="10">Loading today’s completed candles…</td></tr></tbody></table></div>
 <div class="sub" id="live-swing-vs-prior">Live intraday swing vs prior completed auction: awaiting completed candles</div><div class="sub structure-status amber" id="btc-prior-structure-status">PRIOR STRUCTURE UNAVAILABLE</div>
 <div class="sub">Range development only; factual comparison of completed 30m candles, no directional prediction</div>
</section>
<section class="panel section"><h2>Playbook v1.4 · SHADOW_V1_4 — active and recent shadow trades</h2>
 <div class="scroll"><table><thead><tr><th>Session</th><th>Pattern</th><th>Side</th><th>Status</th><th>Entry</th><th>Stop</th><th>Target</th><th>Discovery</th><th>OI class</th><th>Exit</th><th>R</th></tr></thead><tbody id="trades"><tr><td colspan="11">Loading…</td></tr></tbody></table></div>
</section>
<footer>Research-only. No order routing, alerts, or execution. Developing values show persisted candle-by-candle V1.7 snapshots; live price and causal state use the latest available completed source candles. Refreshes every 60 seconds while this browser tab is visible.</footer>
</div><!-- /btc-view -->
</main>
<script>
let activeMarket='btc';
function selectMarket(market){
 activeMarket=market;
 document.getElementById('btc-view').hidden=market!=='btc';
 document.getElementById('nifty-view').hidden=market!=='nifty';
 document.getElementById('tab-btc').classList.toggle('active',market==='btc');
 document.getElementById('tab-nifty').classList.toggle('active',market==='nifty');
 if(market==='nifty')refreshNifty().catch(e=>{document.getElementById('nifty-developing-status').textContent='Nifty data unavailable: '+e.message});
}
async function refreshNifty(){
 const r=await fetch('/api/nifty-overview',{cache:'no-store'});if(!r.ok)throw new Error('API '+r.status);
 const d=await r.json(),p=d.prior||{},v=d.developing||{},cr=d.current_range||{},pr=d.prior_range||{},px=d.latest_price||{}; renderValueLadder('nifty',d.value_ladder);
 document.getElementById('nifty-price').textContent=fmt(px.close);
 document.getElementById('nifty-price-time').textContent=px.timestamp?'Completed 15m candle · '+new Date(px.timestamp).toISOString().slice(0,16)+' UTC':'No completed Yahoo candle';
 document.getElementById('nifty-session-date').textContent=p.session_date?'Session '+p.session_date:'No persisted completed session';
 document.getElementById('nifty-close-location').textContent=p.close_location||'—';
 document.getElementById('nifty-migration').textContent=p.value_migration||'—';
 document.getElementById('nifty-range-structure').textContent=p.range_structure||'—';
 document.getElementById('nifty-vah').textContent=fmt(p.vah);document.getElementById('nifty-poc').textContent=fmt(p.poc);document.getElementById('nifty-val').textContent=fmt(p.val);
 document.getElementById('nifty-progress').textContent=d.progress||'0/13';
 document.getElementById('nifty-dvah').textContent=fmt(v.dvah);document.getElementById('nifty-dpoc').textContent=fmt(v.dpoc);document.getElementById('nifty-dval').textContent=fmt(v.dval);
 document.getElementById('nifty-developing-status').textContent=v.status==='READY'?'Computed from '+d.progress+' completed brackets; informational only.':'No contiguous completed bracket prefix yet.';
 document.getElementById('nifty-current-high').textContent=fmt(cr.high);document.getElementById('nifty-current-low').textContent=fmt(cr.low);
 document.getElementById('nifty-prior-range').textContent=pr.high===undefined?'—':fmt(pr.low)+' – '+fmt(pr.high);
 document.getElementById('nifty-range-status').textContent=cr.high===undefined?'Current completed-candle range unavailable.':'Current completed-candle range '+fmt(cr.low)+' – '+fmt(cr.high)+(pr.high===undefined?'':' vs prior '+fmt(pr.low)+' – '+fmt(pr.high));
 const ns=d.live_intraday_swing||{},nps=ns.prior_structure_status||{},ni=nps.inflection||{};
 document.getElementById('nifty-range-classification').textContent='LIVE RANGE STRUCTURE · '+(ns.label||'Unavailable');
 document.getElementById('nifty-prior-structure-status').textContent=(nps.label||'PRIOR STRUCTURE UNAVAILABLE')+(ni.price_name?' · '+ni.price_name+' '+fmt(ni.price)+' · '+ni.value_name+' '+fmt(ni.value):'');
 document.getElementById('nifty-prior-structure-status').className='sub structure-status '+(nps.status==='BROKEN'?'red':nps.status==='INTACT'?'green':'amber');
 const progression=d.intraday_value_progression||[];
 document.getElementById('nifty-intraday-value-progression').innerHTML=progression.map(s=>
  '<tr><td>'+s.session+'</td><td>'+s.candles+'</td><td>'+fmt(s.open)+'</td><td>'+fmt(s.high)+'</td><td>'+fmt(s.low)+'</td><td>'+fmt(s.close)+'</td><td>'+fmt(s.val)+'</td><td>'+fmt(s.poc)+'</td><td>'+fmt(s.vah)+'</td><td>'+s.value_step+'</td></tr>'
 ).join('')||'<tr><td colspan="10">No completed NSE brackets available</td></tr>';
}


function ladderNumber(v){return v===null||v===undefined||!Number.isFinite(Number(v))?'N/A':Number(v).toLocaleString('en-US',{maximumFractionDigits:2});}
const ladderModels={};
function renderValueLadder(prefix,model){
 ladderModels[prefix]=model;
 const metrics=document.getElementById(prefix+'-ladder-metrics'),plot=document.getElementById(prefix+'-ladder-plot');
 if(!model||model.cmp===null||model.cmp===undefined){metrics.innerHTML='<div class="ladder-metric cmp"><small>LIVE CMP</small><strong>N/A</strong></div><div class="ladder-metric"><small>Nearest Level Above</small><strong>N/A</strong></div><div class="ladder-metric"><small>Nearest Level Below</small><strong>N/A</strong></div>';plot.innerHTML='<div class="ladder-empty">Value ladder unavailable — source CMP is not available.</div>';return;}
 const metric=(label,item,kind)=>'<div class="ladder-metric '+kind+'"><small>'+label+'</small><strong>'+ (item?ladderNumber(item.level):'N/A')+'</strong><div class="detail">'+(item?((item.points>0?'+':'')+ladderNumber(item.points)+' pts · '+ladderNumber(item.percent)+'%'):'No level available')+'</div></div>';
 metrics.innerHTML='<div class="ladder-metric cmp"><small>LIVE CMP</small><strong>'+ladderNumber(model.cmp)+'</strong><div class="detail">Latest available source price</div></div>'+
  metric('Nearest Level Above',model.nearest_above,'above')+metric('Nearest Level Below',model.nearest_below,'below');
 const mobile=window.matchMedia('(max-width:767px)').matches,width=mobile?360:1000,height=Math.max(320,Number(model.plot_height)||320),leftX=mobile?8:24,rightX=mobile?352:976,axisX=mobile?180:500,dividerLeft=mobile?120:333,dividerRight=mobile?240:667,top=34,bottom=height-24;
 const values=model.levels.filter(x=>x.value!==null&&x.value!==undefined).map(x=>Number(x.value)).concat([Number(model.cmp)]);
 let lo=Math.min(...values),hi=Math.max(...values),span=hi-lo,pad=Math.max(span*.08,Math.abs(hi)*.0005,1e-6);lo-=pad;hi+=pad;
 const y=value=>bottom-((Number(value)-lo)/(hi-lo))*(bottom-top);
 const laneTitles='<text class="lane-title" x="'+leftX+'" y="20">'+(mobile?'PRIOR':'PRIOR VALUE')+'</text><text class="lane-title" x="'+axisX+'" y="20" text-anchor="middle">'+(mobile?'PRICE AXIS':'SHARED PRICE AXIS')+'</text><text class="lane-title" x="'+rightX+'" y="20" text-anchor="end">'+(mobile?'LIVE DEV':'LIVE DEVELOPING VALUE')+'</text>';
 let svg='<svg class="ladder-svg" viewBox="0 0 '+width+' '+height+'" role="img" aria-label="'+model.market+' price-proportional prior and developing value ladder">';
 svg+=laneTitles+'<line x1="'+dividerLeft+'" y1="28" x2="'+dividerLeft+'" y2="'+(height-10)+'" stroke="#243247"/><line x1="'+dividerRight+'" y1="28" x2="'+dividerRight+'" y2="'+(height-10)+'" stroke="#243247"/><line class="axis" x1="'+axisX+'" y1="30" x2="'+axisX+'" y2="'+(height-12)+'"/>';
 for(let t=0;t<7;t++){let yy=top+(bottom-top)*t/6;svg+='<line class="axis-tick" x1="'+(axisX-7)+'" y1="'+yy+'" x2="'+(axisX+7)+'" y2="'+yy+'"/>';}
 const prior=model.levels.filter(x=>x.lane==='prior'&&x.value!==null).sort((a,b)=>a.y-b.y);
 const dev=model.levels.filter(x=>x.lane==='developing'&&x.value!==null).sort((a,b)=>a.y-b.y);
 for(const item of model.levels.filter(x=>x.value!==null)){
  const yy=y(item.value),isPrior=item.lane==='prior',labelY=Number(mobile?item.label_y_mobile:item.label_y),lineClass=isPrior?'prior-line':'dev-line',x1=isPrior?dividerLeft:dividerRight,x2=isPrior?axisX-25:axisX+25;
  svg+='<line class="'+lineClass+'" x1="'+x1+'" y1="'+yy+'" x2="'+x2+'" y2="'+yy+'"/>';
  if(Math.abs(labelY-yy)>1)svg+='<path class="leader" d="M '+x2+' '+yy+' L '+(isPrior?dividerLeft-10:dividerRight+10)+' '+labelY+'"/>';
  const tx=isPrior?leftX:rightX,anchor=isPrior?'start':'end',label=item.label+(model.playbook_boundaries&&(item.key==='prior_vah'||item.key==='prior_val')?' · V1.4':'');
  svg+='<text class="level-label" x="'+tx+'" y="'+(labelY-3)+'" text-anchor="'+anchor+'">'+label+'</text><text class="level-price" x="'+tx+'" y="'+(labelY+13)+'" text-anchor="'+anchor+'">'+ladderNumber(item.value)+'</text>';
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
}
window.addEventListener('resize',()=>{for(const [key,model] of Object.entries(ladderModels))renderValueLadder(key,model)});
const fmt=v=>v===null||v===undefined?'—':Number(v).toLocaleString('en-US',{maximumFractionDigits:2});
const cls=v=>String(v||'').includes('ABOVE')||v==='EXPANSION'?'green':String(v||'').includes('BELOW')||v==='CONTRACTION_OR_FLAT'?'red':'amber';
async function refreshOptionsOi(){
 const status=document.getElementById('options-oi-status');
 try{
  const response=await fetch('/api/options-oi',{cache:'no-store'});
  const data=await response.json();
  if(data.status!=='READY'){
   status.textContent=data.reason||'Options OI unavailable; no snapshots available.';
   document.getElementById('options-oi-expiries').innerHTML='<tr><td colspan="6">Unavailable</td></tr>';
   document.getElementById('options-oi-events').innerHTML='<tr><td colspan="5">No comparable snapshot data</td></tr>';
   document.getElementById('options-oi-kpis').innerHTML=['Max Pain','Local BTC OI PCR','Call GEX Wall','Put GEX Wall','IV Skew · Call IV Premium'].map(label=>'<div class="options-kpi"><small>'+label+'</small><strong>N/A</strong></div>').join('');
   document.getElementById('options-oi-strike-chart').innerHTML='<div class="oi-chart-empty">Open interest by strike unavailable · N/A</div>';
   return;
  }
  const times=data.snapshot_times||{};
  const strikeContext=data.strike_context||{};
  const kpiValue=(label,value)=>'<div class="options-kpi"><small>'+label+'</small><strong>'+value+'</strong></div>';
  const usd=value=>value===null||value===undefined?'N/A':'  const kpiValue=(label,value)=>'<div class="options-kpi"><small>'+label+'</small><strong>'+value+'</strong></div>';
  const usd=value=>value===null||value===undefined?'N/A':'
  const pcr=v=>v===null||v===undefined?'—':Number(v).toFixed(3);
  const oi=v=>v===null||v===undefined?'—':fmt(v);
  document.getElementById('options-oi-expiries').innerHTML=(data.expiries||[]).map(e=>{
   const c=e.top_call_walls&&e.top_call_walls[0],p=e.top_put_walls&&e.top_put_walls[0];
   return '<tr><td>'+e.expiry_date+'</td><td>'+oi(e.pcr.call_oi_btc)+'</td><td>'+oi(e.pcr.put_oi_btc)+'</td><td>'+pcr(e.pcr.put_call_ratio)+'</td>'+
    '<td>'+(c?fmt(c.strike_price)+' · '+oi(c.oi_btc):'—')+'</td><td>'+(p?fmt(p.strike_price)+' · '+oi(p.oi_btc):'—')+'</td></tr>';
  }).join('')||'<tr><td colspan="6">No current expiry rows</td></tr>';
  document.getElementById('options-oi-events').innerHTML=(data.events||[]).map(e=>
   '<tr><td>'+e.baseline+'</td><td>'+e.contract_type.replace('_options','').toUpperCase()+'</td><td>'+fmt(e.strike_price)+'</td><td>'+e.kind+'</td><td>'+fmt(e.change_btc)+'</td><td>'+(e.change_pct===null?'—':fmt(e.change_pct)+'%')+'</td></tr>'
  ).join('')||'<tr><td colspan="6">No strike crossed the descriptive unwind/rebuild thresholds, or comparison snapshots are unavailable.</td></tr>';
 }catch(e){
  status.textContent='Options OI unavailable: '+e.message;
 }
}
async function refresh(){
 const r=await fetch('/api/overview',{cache:'no-store'});if(!r.ok)throw new Error('API '+r.status);
 const d=await r.json();refreshOptionsOi();const p=d.profile||{},v=d.developing||{},l=d.live||{},sh=d.shadow||{};
 renderValueLadder('btc',d.value_ladder);
 document.getElementById('asof').textContent='UTC '+new Date(d.as_of_utc).toISOString().replace('T',' ').slice(0,19);
 const px=l.price||{};document.getElementById('price').textContent=fmt(px.close_value);
 document.getElementById('price-time').textContent=px.candle_time?'Candle '+new Date(px.candle_time).toISOString().slice(0,16)+' UTC':'No live candle';
 const dis=document.getElementById('discovery');dis.textContent=l.discovery||'UNKNOWN';dis.className='metric '+cls(l.discovery);
 const oi=l.oi||{};const oiEl=document.getElementById('oi-class');oiEl.textContent=oi.class||'UNKNOWN';oiEl.className='metric '+cls(oi.class);
 document.getElementById('oi-delta').textContent=oi.delta===null?'OI unavailable':'Δ '+fmt(oi.delta)+' BTC';
 document.getElementById('vah').textContent=fmt((d.prior_profile||{}).vah_upper);document.getElementById('poc').textContent=fmt((d.prior_profile||{}).poc_lower)+'–'+fmt((d.prior_profile||{}).poc_upper);document.getElementById('val').textContent=fmt((d.prior_profile||{}).val_lower);
 document.getElementById('profile-meta').textContent=p.session_date?'Developing session '+p.session_date+' · '+p.profile_status+' · '+p.observed_bars+'/48 candles · prior reference '+((d.prior_profile||{}).session_date||'unavailable'):'No V1.7 session profile';
 document.getElementById('developing-progress').textContent=v.progress||'0/48';
 document.getElementById('dvah').textContent=fmt(v.dvah);document.getElementById('dpoc').textContent=fmt(v.dpoc_lower)+'–'+fmt(v.dpoc_upper);document.getElementById('dval').textContent=fmt(v.dval);
 const developingStatus=v.status==='READY'?'Computed from '+(v.candle_count||0)+' completed 30m candles · V1.7 $50-bin TPO. Visual aid only; separate from frozen Prior Reference VAH/POC/VAL used by Playbook v1.4.':(v.status||'LIVE DEVELOPING PROFILE UNAVAILABLE')+' · No developing levels displayed. Visual aid only; Playbook v1.4 continues to use frozen Prior Reference VAH/POC/VAL.';
 document.getElementById('developing-meta').textContent=developingStatus;
 const state=sh.state||{};document.getElementById('shadow-state').textContent=state.shadow_started_at?'Started '+new Date(state.shadow_started_at).toISOString().slice(0,16)+' · baseline '+fmt(state.starting_realized_r)+'R':'Shadow migration not applied';
 const auction=d.auction_context||{};
 document.getElementById('auction-close').textContent=auction.close_location||'Unavailable';
 document.getElementById('auction-migration').textContent=auction.value_migration||'Unavailable';
 document.getElementById('auction-swing').textContent=auction.swing_structure||'Unavailable';
 document.getElementById('auction-date').textContent=auction.session_date?'Completed auction '+auction.session_date+' UTC · descriptive, non-predictive':'Completed auction context unavailable';
 const liveSwing=auction.live_intraday_swing||{};
 const currentRange=liveSwing.current_range, priorRange=liveSwing.prior_range;
 const priorStatus=liveSwing.prior_structure_status||{}, inflection=priorStatus.inflection||{};
 const liveSwingText=currentRange&&priorRange
  ? 'LIVE INTRADAY SWING VS PRIOR DAY · LIVE RANGE · '+(liveSwing.label||'Unavailable')+' · Current '+fmt(currentRange.low)+' – '+fmt(currentRange.high)+' vs prior '+fmt(priorRange.low)+' – '+fmt(priorRange.high)+' · '+(liveSwing.completed_candles||0)+' completed candles'
  : 'LIVE INTRADAY RANGE · '+(liveSwing.label||'Unavailable')+' · Range comparison unavailable';
 const statusText=(priorStatus.label||'PRIOR STRUCTURE UNAVAILABLE')+(inflection.price_name?' · '+inflection.price_name+' '+fmt(inflection.price)+' · '+inflection.value_name+' '+fmt(inflection.value):'');
 document.getElementById('live-swing-vs-prior').textContent=liveSwingText;
 const btcStatusNode=document.getElementById('btc-prior-structure-status');
 btcStatusNode.textContent=statusText;
 btcStatusNode.className='sub structure-status '+(priorStatus.status==='BROKEN'?'red':priorStatus.status==='INTACT'?'green':'amber');

 document.getElementById('subsessions').innerHTML=(auction.subsessions||[]).map((s,i)=>{
  const range=s.range?fmt(s.range.low)+' – '+fmt(s.range.high):'Not started';
  const label=['Asia · 00:00–08:00','Europe · 08:00–13:30','US · 13:30–00:00'][i];
  return '<div class="level"><small>'+label+' UTC</small><b>'+range+'</b><div class="sub">'+(s.development||'Unavailable')+'</div></div>';
 }).join('');
 const progression=d.subsession_value_progression||[];
 document.getElementById('subsession-value-progression').innerHTML=progression.map(s=>
  '<tr><td>'+s.sub_session+'</td><td>'+s.candles+'</td><td>'+fmt(s.open)+'</td><td>'+fmt(s.high)+'</td><td>'+fmt(s.low)+'</td><td>'+fmt(s.close)+'</td><td>'+fmt(s.val)+'</td><td>'+fmt(s.poc)+'</td><td>'+fmt(s.vah)+'</td><td>'+s.value_step+'</td></tr>'
 ).join('')||'<tr><td colspan="10">No completed candles available for today</td></tr>';
 const trades=sh.trades||[];const open=trades.filter(t=>t.status==='OPEN').length;const total=trades.filter(t=>t.realized_r!==null).reduce((a,t)=>a+Number(t.realized_r),0);
 const totals=sh.totals||{};document.getElementById('shadow-r').textContent=Number(totals.realized_r||0).toFixed(2)+'R';document.getElementById('shadow-state').textContent+=' · '+(totals.open_trades||0)+' open · '+(totals.total_trades||0)+' total trades';
 document.getElementById('trades').innerHTML=trades.length?trades.map(t=>'<tr><td>'+t.session_date+'</td><td>'+t.pattern+'</td><td>'+t.side+'</td><td>'+t.status+'</td><td>'+fmt(t.entry_price)+'</td><td>'+fmt(t.stop_price)+'</td><td>'+fmt(t.target_price)+'</td><td>'+t.discovery_state+'</td><td>'+t.oi_class+'</td><td>'+ (t.exit_reason||'—')+'</td><td>'+ (t.realized_r===null?'—':Number(t.realized_r).toFixed(2)+'R')+'</td></tr>').join(''):'<tr><td colspan="11">No shadow trades logged yet</td></tr>';
}
document.getElementById('tab-btc').addEventListener('click',()=>selectMarket('btc'));document.getElementById('tab-nifty').addEventListener('click',()=>selectMarket('nifty'));
const REFRESH_INTERVAL_MS=60000;
let refreshTimer=null;
function refreshActiveMarket(){
 if(document.hidden)return;
 if(activeMarket==='btc')refresh().catch(()=>{});
 else refreshNifty().catch(()=>{});
}
function stopRefreshTimer(){
 if(refreshTimer!==null){clearInterval(refreshTimer);refreshTimer=null;}
}
function startRefreshTimer(){
 stopRefreshTimer();
 if(document.hidden)return;
 refreshTimer=setInterval(refreshActiveMarket,REFRESH_INTERVAL_MS);
}
if(!document.hidden)refresh().catch(e=>{document.getElementById('asof').textContent='Data unavailable: '+e.message});
startRefreshTimer();
document.addEventListener('visibilitychange',()=>{
 if(document.hidden){stopRefreshTimer();return;}
 refreshActiveMarket();
 startRefreshTimer();
});
const skew=strikeContext.iv_skew===null||strikeContext.iv_skew===undefined?'N/A':(strikeContext.iv_skew>0?'+':'')+Number(strikeContext.iv_skew).toFixed(2)+'%';
  document.getElementById('options-oi-kpis').innerHTML=
   kpiValue('Max Pain',usd(strikeContext.max_pain))+
   kpiValue('Local BTC OI PCR',strikeContext.local_pcr===null||strikeContext.local_pcr===undefined?'N/A':Number(strikeContext.local_pcr).toFixed(2))+
   kpiValue('Call GEX Wall',usd(strikeContext.call_gex_wall))+
   kpiValue('Put GEX Wall',usd(strikeContext.put_gex_wall))+
   kpiValue('IV Skew · Call IV Premium',skew);
  document.getElementById('options-oi-strike-chart').innerHTML=data.strike_chart_svg||
   '<div class="oi-chart-empty">Open interest by strike unavailable · N/A</div>';
  status.textContent='Latest snapshot '+(times.current?new Date(times.current).toISOString().replace('T',' ').slice(0,19)+' UTC':'unavailable')+
   ' · ~30m '+(times['30m']?'available':'unavailable')+' · ~1h '+(times['1h']?'available':'unavailable')+
   ' · Session Open '+(times.session_open?'available':'unavailable')+' · Spot '+fmt(data.spot_price);
  const pcr=v=>v===null||v===undefined?'—':Number(v).toFixed(3);
  const oi=v=>v===null||v===undefined?'—':fmt(v);
  document.getElementById('options-oi-expiries').innerHTML=(data.expiries||[]).map(e=>{
   const c=e.top_call_walls&&e.top_call_walls[0],p=e.top_put_walls&&e.top_put_walls[0];
   return '<tr><td>'+e.expiry_date+'</td><td>'+oi(e.pcr.call_oi_btc)+'</td><td>'+oi(e.pcr.put_oi_btc)+'</td><td>'+pcr(e.pcr.put_call_ratio)+'</td>'+
    '<td>'+(c?fmt(c.strike_price)+' · '+oi(c.oi_btc):'—')+'</td><td>'+(p?fmt(p.strike_price)+' · '+oi(p.oi_btc):'—')+'</td></tr>';
  }).join('')||'<tr><td colspan="6">No current expiry rows</td></tr>';
  document.getElementById('options-oi-events').innerHTML=(data.events||[]).map(e=>
   '<tr><td>'+e.baseline+'</td><td>'+e.contract_type.replace('_options','').toUpperCase()+'</td><td>'+fmt(e.strike_price)+'</td><td>'+e.kind+'</td><td>'+fmt(e.change_btc)+'</td><td>'+(e.change_pct===null?'—':fmt(e.change_pct)+'%')+'</td></tr>'
  ).join('')||'<tr><td colspan="6">No strike crossed the descriptive unwind/rebuild thresholds, or comparison snapshots are unavailable.</td></tr>';
 }catch(e){
  status.textContent='Options OI unavailable: '+e.message;
 }
}
async function refresh(){
 const r=await fetch('/api/overview',{cache:'no-store'});if(!r.ok)throw new Error('API '+r.status);
 const d=await r.json();refreshOptionsOi();const p=d.profile||{},v=d.developing||{},l=d.live||{},sh=d.shadow||{};
 renderValueLadder('btc',d.value_ladder);
 document.getElementById('asof').textContent='UTC '+new Date(d.as_of_utc).toISOString().replace('T',' ').slice(0,19);
 const px=l.price||{};document.getElementById('price').textContent=fmt(px.close_value);
 document.getElementById('price-time').textContent=px.candle_time?'Candle '+new Date(px.candle_time).toISOString().slice(0,16)+' UTC':'No live candle';
 const dis=document.getElementById('discovery');dis.textContent=l.discovery||'UNKNOWN';dis.className='metric '+cls(l.discovery);
 const oi=l.oi||{};const oiEl=document.getElementById('oi-class');oiEl.textContent=oi.class||'UNKNOWN';oiEl.className='metric '+cls(oi.class);
 document.getElementById('oi-delta').textContent=oi.delta===null?'OI unavailable':'Δ '+fmt(oi.delta)+' BTC';
 document.getElementById('vah').textContent=fmt((d.prior_profile||{}).vah_upper);document.getElementById('poc').textContent=fmt((d.prior_profile||{}).poc_lower)+'–'+fmt((d.prior_profile||{}).poc_upper);document.getElementById('val').textContent=fmt((d.prior_profile||{}).val_lower);
 document.getElementById('profile-meta').textContent=p.session_date?'Developing session '+p.session_date+' · '+p.profile_status+' · '+p.observed_bars+'/48 candles · prior reference '+((d.prior_profile||{}).session_date||'unavailable'):'No V1.7 session profile';
 document.getElementById('developing-progress').textContent=v.progress||'0/48';
 document.getElementById('dvah').textContent=fmt(v.dvah);document.getElementById('dpoc').textContent=fmt(v.dpoc_lower)+'–'+fmt(v.dpoc_upper);document.getElementById('dval').textContent=fmt(v.dval);
 const developingStatus=v.status==='READY'?'Computed from '+(v.candle_count||0)+' completed 30m candles · V1.7 $50-bin TPO. Visual aid only; separate from frozen Prior Reference VAH/POC/VAL used by Playbook v1.4.':(v.status||'LIVE DEVELOPING PROFILE UNAVAILABLE')+' · No developing levels displayed. Visual aid only; Playbook v1.4 continues to use frozen Prior Reference VAH/POC/VAL.';
 document.getElementById('developing-meta').textContent=developingStatus;
 const state=sh.state||{};document.getElementById('shadow-state').textContent=state.shadow_started_at?'Started '+new Date(state.shadow_started_at).toISOString().slice(0,16)+' · baseline '+fmt(state.starting_realized_r)+'R':'Shadow migration not applied';
 const auction=d.auction_context||{};
 document.getElementById('auction-close').textContent=auction.close_location||'Unavailable';
 document.getElementById('auction-migration').textContent=auction.value_migration||'Unavailable';
 document.getElementById('auction-swing').textContent=auction.swing_structure||'Unavailable';
 document.getElementById('auction-date').textContent=auction.session_date?'Completed auction '+auction.session_date+' UTC · descriptive, non-predictive':'Completed auction context unavailable';
 const liveSwing=auction.live_intraday_swing||{};
 const currentRange=liveSwing.current_range, priorRange=liveSwing.prior_range;
 const priorStatus=liveSwing.prior_structure_status||{}, inflection=priorStatus.inflection||{};
 const liveSwingText=currentRange&&priorRange
  ? 'LIVE INTRADAY SWING VS PRIOR DAY · LIVE RANGE · '+(liveSwing.label||'Unavailable')+' · Current '+fmt(currentRange.low)+' – '+fmt(currentRange.high)+' vs prior '+fmt(priorRange.low)+' – '+fmt(priorRange.high)+' · '+(liveSwing.completed_candles||0)+' completed candles'
  : 'LIVE INTRADAY RANGE · '+(liveSwing.label||'Unavailable')+' · Range comparison unavailable';
 const statusText=(priorStatus.label||'PRIOR STRUCTURE UNAVAILABLE')+(inflection.price_name?' · '+inflection.price_name+' '+fmt(inflection.price)+' · '+inflection.value_name+' '+fmt(inflection.value):'');
 document.getElementById('live-swing-vs-prior').textContent=liveSwingText;
 const btcStatusNode=document.getElementById('btc-prior-structure-status');
 btcStatusNode.textContent=statusText;
 btcStatusNode.className='sub structure-status '+(priorStatus.status==='BROKEN'?'red':priorStatus.status==='INTACT'?'green':'amber');

 document.getElementById('subsessions').innerHTML=(auction.subsessions||[]).map((s,i)=>{
  const range=s.range?fmt(s.range.low)+' – '+fmt(s.range.high):'Not started';
  const label=['Asia · 00:00–08:00','Europe · 08:00–13:30','US · 13:30–00:00'][i];
  return '<div class="level"><small>'+label+' UTC</small><b>'+range+'</b><div class="sub">'+(s.development||'Unavailable')+'</div></div>';
 }).join('');
 const progression=d.subsession_value_progression||[];
 document.getElementById('subsession-value-progression').innerHTML=progression.map(s=>
  '<tr><td>'+s.sub_session+'</td><td>'+s.candles+'</td><td>'+fmt(s.open)+'</td><td>'+fmt(s.high)+'</td><td>'+fmt(s.low)+'</td><td>'+fmt(s.close)+'</td><td>'+fmt(s.val)+'</td><td>'+fmt(s.poc)+'</td><td>'+fmt(s.vah)+'</td><td>'+s.value_step+'</td></tr>'
 ).join('')||'<tr><td colspan="10">No completed candles available for today</td></tr>';
 const trades=sh.trades||[];const open=trades.filter(t=>t.status==='OPEN').length;const total=trades.filter(t=>t.realized_r!==null).reduce((a,t)=>a+Number(t.realized_r),0);
 const totals=sh.totals||{};document.getElementById('shadow-r').textContent=Number(totals.realized_r||0).toFixed(2)+'R';document.getElementById('shadow-state').textContent+=' · '+(totals.open_trades||0)+' open · '+(totals.total_trades||0)+' total trades';
 document.getElementById('trades').innerHTML=trades.length?trades.map(t=>'<tr><td>'+t.session_date+'</td><td>'+t.pattern+'</td><td>'+t.side+'</td><td>'+t.status+'</td><td>'+fmt(t.entry_price)+'</td><td>'+fmt(t.stop_price)+'</td><td>'+fmt(t.target_price)+'</td><td>'+t.discovery_state+'</td><td>'+t.oi_class+'</td><td>'+ (t.exit_reason||'—')+'</td><td>'+ (t.realized_r===null?'—':Number(t.realized_r).toFixed(2)+'R')+'</td></tr>').join(''):'<tr><td colspan="11">No shadow trades logged yet</td></tr>';
}
document.getElementById('tab-btc').addEventListener('click',()=>selectMarket('btc'));document.getElementById('tab-nifty').addEventListener('click',()=>selectMarket('nifty'));
const REFRESH_INTERVAL_MS=60000;
let refreshTimer=null;
function refreshActiveMarket(){
 if(document.hidden)return;
 if(activeMarket==='btc')refresh().catch(()=>{});
 else refreshNifty().catch(()=>{});
}
function stopRefreshTimer(){
 if(refreshTimer!==null){clearInterval(refreshTimer);refreshTimer=null;}
}
function startRefreshTimer(){
 stopRefreshTimer();
 if(document.hidden)return;
 refreshTimer=setInterval(refreshActiveMarket,REFRESH_INTERVAL_MS);
}
if(!document.hidden)refresh().catch(e=>{document.getElementById('asof').textContent='Data unavailable: '+e.message});
startRefreshTimer();
document.addEventListener('visibilitychange',()=>{
 if(document.hidden){stopRefreshTimer();return;}
 refreshActiveMarket();
 startRefreshTimer();
});
</script></body></html>"""
+fmt(value);
  const pcr=v=>v===null||v===undefined?'—':Number(v).toFixed(3);
  const oi=v=>v===null||v===undefined?'—':fmt(v);
  document.getElementById('options-oi-expiries').innerHTML=(data.expiries||[]).map(e=>{
   const c=e.top_call_walls&&e.top_call_walls[0],p=e.top_put_walls&&e.top_put_walls[0];
   return '<tr><td>'+e.expiry_date+'</td><td>'+oi(e.pcr.call_oi_btc)+'</td><td>'+oi(e.pcr.put_oi_btc)+'</td><td>'+pcr(e.pcr.put_call_ratio)+'</td>'+
    '<td>'+(c?fmt(c.strike_price)+' · '+oi(c.oi_btc):'—')+'</td><td>'+(p?fmt(p.strike_price)+' · '+oi(p.oi_btc):'—')+'</td></tr>';
  }).join('')||'<tr><td colspan="6">No current expiry rows</td></tr>';
  document.getElementById('options-oi-events').innerHTML=(data.events||[]).map(e=>
   '<tr><td>'+e.baseline+'</td><td>'+e.contract_type.replace('_options','').toUpperCase()+'</td><td>'+fmt(e.strike_price)+'</td><td>'+e.kind+'</td><td>'+fmt(e.change_btc)+'</td><td>'+(e.change_pct===null?'—':fmt(e.change_pct)+'%')+'</td></tr>'
  ).join('')||'<tr><td colspan="6">No strike crossed the descriptive unwind/rebuild thresholds, or comparison snapshots are unavailable.</td></tr>';
 }catch(e){
  status.textContent='Options OI unavailable: '+e.message;
 }
}
async function refresh(){
 const r=await fetch('/api/overview',{cache:'no-store'});if(!r.ok)throw new Error('API '+r.status);
 const d=await r.json();refreshOptionsOi();const p=d.profile||{},v=d.developing||{},l=d.live||{},sh=d.shadow||{};
 renderValueLadder('btc',d.value_ladder);
 document.getElementById('asof').textContent='UTC '+new Date(d.as_of_utc).toISOString().replace('T',' ').slice(0,19);
 const px=l.price||{};document.getElementById('price').textContent=fmt(px.close_value);
 document.getElementById('price-time').textContent=px.candle_time?'Candle '+new Date(px.candle_time).toISOString().slice(0,16)+' UTC':'No live candle';
 const dis=document.getElementById('discovery');dis.textContent=l.discovery||'UNKNOWN';dis.className='metric '+cls(l.discovery);
 const oi=l.oi||{};const oiEl=document.getElementById('oi-class');oiEl.textContent=oi.class||'UNKNOWN';oiEl.className='metric '+cls(oi.class);
 document.getElementById('oi-delta').textContent=oi.delta===null?'OI unavailable':'Δ '+fmt(oi.delta)+' BTC';
 document.getElementById('vah').textContent=fmt((d.prior_profile||{}).vah_upper);document.getElementById('poc').textContent=fmt((d.prior_profile||{}).poc_lower)+'–'+fmt((d.prior_profile||{}).poc_upper);document.getElementById('val').textContent=fmt((d.prior_profile||{}).val_lower);
 document.getElementById('profile-meta').textContent=p.session_date?'Developing session '+p.session_date+' · '+p.profile_status+' · '+p.observed_bars+'/48 candles · prior reference '+((d.prior_profile||{}).session_date||'unavailable'):'No V1.7 session profile';
 document.getElementById('developing-progress').textContent=v.progress||'0/48';
 document.getElementById('dvah').textContent=fmt(v.dvah);document.getElementById('dpoc').textContent=fmt(v.dpoc_lower)+'–'+fmt(v.dpoc_upper);document.getElementById('dval').textContent=fmt(v.dval);
 const developingStatus=v.status==='READY'?'Computed from '+(v.candle_count||0)+' completed 30m candles · V1.7 $50-bin TPO. Visual aid only; separate from frozen Prior Reference VAH/POC/VAL used by Playbook v1.4.':(v.status||'LIVE DEVELOPING PROFILE UNAVAILABLE')+' · No developing levels displayed. Visual aid only; Playbook v1.4 continues to use frozen Prior Reference VAH/POC/VAL.';
 document.getElementById('developing-meta').textContent=developingStatus;
 const state=sh.state||{};document.getElementById('shadow-state').textContent=state.shadow_started_at?'Started '+new Date(state.shadow_started_at).toISOString().slice(0,16)+' · baseline '+fmt(state.starting_realized_r)+'R':'Shadow migration not applied';
 const auction=d.auction_context||{};
 document.getElementById('auction-close').textContent=auction.close_location||'Unavailable';
 document.getElementById('auction-migration').textContent=auction.value_migration||'Unavailable';
 document.getElementById('auction-swing').textContent=auction.swing_structure||'Unavailable';
 document.getElementById('auction-date').textContent=auction.session_date?'Completed auction '+auction.session_date+' UTC · descriptive, non-predictive':'Completed auction context unavailable';
 const liveSwing=auction.live_intraday_swing||{};
 const currentRange=liveSwing.current_range, priorRange=liveSwing.prior_range;
 const priorStatus=liveSwing.prior_structure_status||{}, inflection=priorStatus.inflection||{};
 const liveSwingText=currentRange&&priorRange
  ? 'LIVE INTRADAY SWING VS PRIOR DAY · LIVE RANGE · '+(liveSwing.label||'Unavailable')+' · Current '+fmt(currentRange.low)+' – '+fmt(currentRange.high)+' vs prior '+fmt(priorRange.low)+' – '+fmt(priorRange.high)+' · '+(liveSwing.completed_candles||0)+' completed candles'
  : 'LIVE INTRADAY RANGE · '+(liveSwing.label||'Unavailable')+' · Range comparison unavailable';
 const statusText=(priorStatus.label||'PRIOR STRUCTURE UNAVAILABLE')+(inflection.price_name?' · '+inflection.price_name+' '+fmt(inflection.price)+' · '+inflection.value_name+' '+fmt(inflection.value):'');
 document.getElementById('live-swing-vs-prior').textContent=liveSwingText;
 const btcStatusNode=document.getElementById('btc-prior-structure-status');
 btcStatusNode.textContent=statusText;
 btcStatusNode.className='sub structure-status '+(priorStatus.status==='BROKEN'?'red':priorStatus.status==='INTACT'?'green':'amber');

 document.getElementById('subsessions').innerHTML=(auction.subsessions||[]).map((s,i)=>{
  const range=s.range?fmt(s.range.low)+' – '+fmt(s.range.high):'Not started';
  const label=['Asia · 00:00–08:00','Europe · 08:00–13:30','US · 13:30–00:00'][i];
  return '<div class="level"><small>'+label+' UTC</small><b>'+range+'</b><div class="sub">'+(s.development||'Unavailable')+'</div></div>';
 }).join('');
 const progression=d.subsession_value_progression||[];
 document.getElementById('subsession-value-progression').innerHTML=progression.map(s=>
  '<tr><td>'+s.sub_session+'</td><td>'+s.candles+'</td><td>'+fmt(s.open)+'</td><td>'+fmt(s.high)+'</td><td>'+fmt(s.low)+'</td><td>'+fmt(s.close)+'</td><td>'+fmt(s.val)+'</td><td>'+fmt(s.poc)+'</td><td>'+fmt(s.vah)+'</td><td>'+s.value_step+'</td></tr>'
 ).join('')||'<tr><td colspan="10">No completed candles available for today</td></tr>';
 const trades=sh.trades||[];const open=trades.filter(t=>t.status==='OPEN').length;const total=trades.filter(t=>t.realized_r!==null).reduce((a,t)=>a+Number(t.realized_r),0);
 const totals=sh.totals||{};document.getElementById('shadow-r').textContent=Number(totals.realized_r||0).toFixed(2)+'R';document.getElementById('shadow-state').textContent+=' · '+(totals.open_trades||0)+' open · '+(totals.total_trades||0)+' total trades';
 document.getElementById('trades').innerHTML=trades.length?trades.map(t=>'<tr><td>'+t.session_date+'</td><td>'+t.pattern+'</td><td>'+t.side+'</td><td>'+t.status+'</td><td>'+fmt(t.entry_price)+'</td><td>'+fmt(t.stop_price)+'</td><td>'+fmt(t.target_price)+'</td><td>'+t.discovery_state+'</td><td>'+t.oi_class+'</td><td>'+ (t.exit_reason||'—')+'</td><td>'+ (t.realized_r===null?'—':Number(t.realized_r).toFixed(2)+'R')+'</td></tr>').join(''):'<tr><td colspan="11">No shadow trades logged yet</td></tr>';
}
document.getElementById('tab-btc').addEventListener('click',()=>selectMarket('btc'));document.getElementById('tab-nifty').addEventListener('click',()=>selectMarket('nifty'));
const REFRESH_INTERVAL_MS=60000;
let refreshTimer=null;
function refreshActiveMarket(){
 if(document.hidden)return;
 if(activeMarket==='btc')refresh().catch(()=>{});
 else refreshNifty().catch(()=>{});
}
function stopRefreshTimer(){
 if(refreshTimer!==null){clearInterval(refreshTimer);refreshTimer=null;}
}
function startRefreshTimer(){
 stopRefreshTimer();
 if(document.hidden)return;
 refreshTimer=setInterval(refreshActiveMarket,REFRESH_INTERVAL_MS);
}
if(!document.hidden)refresh().catch(e=>{document.getElementById('asof').textContent='Data unavailable: '+e.message});
startRefreshTimer();
document.addEventListener('visibilitychange',()=>{
 if(document.hidden){stopRefreshTimer();return;}
 refreshActiveMarket();
 startRefreshTimer();
});
const skew=strikeContext.iv_skew===null||strikeContext.iv_skew===undefined?'N/A':(strikeContext.iv_skew>0?'+':'')+Number(strikeContext.iv_skew).toFixed(2)+'%';
  document.getElementById('options-oi-kpis').innerHTML=
   kpiValue('Max Pain',usd(strikeContext.max_pain))+
   kpiValue('Local BTC OI PCR',strikeContext.local_pcr===null||strikeContext.local_pcr===undefined?'N/A':Number(strikeContext.local_pcr).toFixed(2))+
   kpiValue('Call GEX Wall',usd(strikeContext.call_gex_wall))+
   kpiValue('Put GEX Wall',usd(strikeContext.put_gex_wall))+
   kpiValue('IV Skew · Call IV Premium',skew);
  document.getElementById('options-oi-strike-chart').innerHTML=data.strike_chart_svg||
   '<div class="oi-chart-empty">Open interest by strike unavailable · N/A</div>';
  status.textContent='Latest snapshot '+(times.current?new Date(times.current).toISOString().replace('T',' ').slice(0,19)+' UTC':'unavailable')+
   ' · ~30m '+(times['30m']?'available':'unavailable')+' · ~1h '+(times['1h']?'available':'unavailable')+
   ' · Session Open '+(times.session_open?'available':'unavailable')+' · Spot '+fmt(data.spot_price);
  const pcr=v=>v===null||v===undefined?'—':Number(v).toFixed(3);
  const oi=v=>v===null||v===undefined?'—':fmt(v);
  document.getElementById('options-oi-expiries').innerHTML=(data.expiries||[]).map(e=>{
   const c=e.top_call_walls&&e.top_call_walls[0],p=e.top_put_walls&&e.top_put_walls[0];
   return '<tr><td>'+e.expiry_date+'</td><td>'+oi(e.pcr.call_oi_btc)+'</td><td>'+oi(e.pcr.put_oi_btc)+'</td><td>'+pcr(e.pcr.put_call_ratio)+'</td>'+
    '<td>'+(c?fmt(c.strike_price)+' · '+oi(c.oi_btc):'—')+'</td><td>'+(p?fmt(p.strike_price)+' · '+oi(p.oi_btc):'—')+'</td></tr>';
  }).join('')||'<tr><td colspan="6">No current expiry rows</td></tr>';
  document.getElementById('options-oi-events').innerHTML=(data.events||[]).map(e=>
   '<tr><td>'+e.baseline+'</td><td>'+e.contract_type.replace('_options','').toUpperCase()+'</td><td>'+fmt(e.strike_price)+'</td><td>'+e.kind+'</td><td>'+fmt(e.change_btc)+'</td><td>'+(e.change_pct===null?'—':fmt(e.change_pct)+'%')+'</td></tr>'
  ).join('')||'<tr><td colspan="6">No strike crossed the descriptive unwind/rebuild thresholds, or comparison snapshots are unavailable.</td></tr>';
 }catch(e){
  status.textContent='Options OI unavailable: '+e.message;
 }
}
async function refresh(){
 const r=await fetch('/api/overview',{cache:'no-store'});if(!r.ok)throw new Error('API '+r.status);
 const d=await r.json();refreshOptionsOi();const p=d.profile||{},v=d.developing||{},l=d.live||{},sh=d.shadow||{};
 renderValueLadder('btc',d.value_ladder);
 document.getElementById('asof').textContent='UTC '+new Date(d.as_of_utc).toISOString().replace('T',' ').slice(0,19);
 const px=l.price||{};document.getElementById('price').textContent=fmt(px.close_value);
 document.getElementById('price-time').textContent=px.candle_time?'Candle '+new Date(px.candle_time).toISOString().slice(0,16)+' UTC':'No live candle';
 const dis=document.getElementById('discovery');dis.textContent=l.discovery||'UNKNOWN';dis.className='metric '+cls(l.discovery);
 const oi=l.oi||{};const oiEl=document.getElementById('oi-class');oiEl.textContent=oi.class||'UNKNOWN';oiEl.className='metric '+cls(oi.class);
 document.getElementById('oi-delta').textContent=oi.delta===null?'OI unavailable':'Δ '+fmt(oi.delta)+' BTC';
 document.getElementById('vah').textContent=fmt((d.prior_profile||{}).vah_upper);document.getElementById('poc').textContent=fmt((d.prior_profile||{}).poc_lower)+'–'+fmt((d.prior_profile||{}).poc_upper);document.getElementById('val').textContent=fmt((d.prior_profile||{}).val_lower);
 document.getElementById('profile-meta').textContent=p.session_date?'Developing session '+p.session_date+' · '+p.profile_status+' · '+p.observed_bars+'/48 candles · prior reference '+((d.prior_profile||{}).session_date||'unavailable'):'No V1.7 session profile';
 document.getElementById('developing-progress').textContent=v.progress||'0/48';
 document.getElementById('dvah').textContent=fmt(v.dvah);document.getElementById('dpoc').textContent=fmt(v.dpoc_lower)+'–'+fmt(v.dpoc_upper);document.getElementById('dval').textContent=fmt(v.dval);
 const developingStatus=v.status==='READY'?'Computed from '+(v.candle_count||0)+' completed 30m candles · V1.7 $50-bin TPO. Visual aid only; separate from frozen Prior Reference VAH/POC/VAL used by Playbook v1.4.':(v.status||'LIVE DEVELOPING PROFILE UNAVAILABLE')+' · No developing levels displayed. Visual aid only; Playbook v1.4 continues to use frozen Prior Reference VAH/POC/VAL.';
 document.getElementById('developing-meta').textContent=developingStatus;
 const state=sh.state||{};document.getElementById('shadow-state').textContent=state.shadow_started_at?'Started '+new Date(state.shadow_started_at).toISOString().slice(0,16)+' · baseline '+fmt(state.starting_realized_r)+'R':'Shadow migration not applied';
 const auction=d.auction_context||{};
 document.getElementById('auction-close').textContent=auction.close_location||'Unavailable';
 document.getElementById('auction-migration').textContent=auction.value_migration||'Unavailable';
 document.getElementById('auction-swing').textContent=auction.swing_structure||'Unavailable';
 document.getElementById('auction-date').textContent=auction.session_date?'Completed auction '+auction.session_date+' UTC · descriptive, non-predictive':'Completed auction context unavailable';
 const liveSwing=auction.live_intraday_swing||{};
 const currentRange=liveSwing.current_range, priorRange=liveSwing.prior_range;
 const priorStatus=liveSwing.prior_structure_status||{}, inflection=priorStatus.inflection||{};
 const liveSwingText=currentRange&&priorRange
  ? 'LIVE INTRADAY SWING VS PRIOR DAY · LIVE RANGE · '+(liveSwing.label||'Unavailable')+' · Current '+fmt(currentRange.low)+' – '+fmt(currentRange.high)+' vs prior '+fmt(priorRange.low)+' – '+fmt(priorRange.high)+' · '+(liveSwing.completed_candles||0)+' completed candles'
  : 'LIVE INTRADAY RANGE · '+(liveSwing.label||'Unavailable')+' · Range comparison unavailable';
 const statusText=(priorStatus.label||'PRIOR STRUCTURE UNAVAILABLE')+(inflection.price_name?' · '+inflection.price_name+' '+fmt(inflection.price)+' · '+inflection.value_name+' '+fmt(inflection.value):'');
 document.getElementById('live-swing-vs-prior').textContent=liveSwingText;
 const btcStatusNode=document.getElementById('btc-prior-structure-status');
 btcStatusNode.textContent=statusText;
 btcStatusNode.className='sub structure-status '+(priorStatus.status==='BROKEN'?'red':priorStatus.status==='INTACT'?'green':'amber');

 document.getElementById('subsessions').innerHTML=(auction.subsessions||[]).map((s,i)=>{
  const range=s.range?fmt(s.range.low)+' – '+fmt(s.range.high):'Not started';
  const label=['Asia · 00:00–08:00','Europe · 08:00–13:30','US · 13:30–00:00'][i];
  return '<div class="level"><small>'+label+' UTC</small><b>'+range+'</b><div class="sub">'+(s.development||'Unavailable')+'</div></div>';
 }).join('');
 const progression=d.subsession_value_progression||[];
 document.getElementById('subsession-value-progression').innerHTML=progression.map(s=>
  '<tr><td>'+s.sub_session+'</td><td>'+s.candles+'</td><td>'+fmt(s.open)+'</td><td>'+fmt(s.high)+'</td><td>'+fmt(s.low)+'</td><td>'+fmt(s.close)+'</td><td>'+fmt(s.val)+'</td><td>'+fmt(s.poc)+'</td><td>'+fmt(s.vah)+'</td><td>'+s.value_step+'</td></tr>'
 ).join('')||'<tr><td colspan="10">No completed candles available for today</td></tr>';
 const trades=sh.trades||[];const open=trades.filter(t=>t.status==='OPEN').length;const total=trades.filter(t=>t.realized_r!==null).reduce((a,t)=>a+Number(t.realized_r),0);
 const totals=sh.totals||{};document.getElementById('shadow-r').textContent=Number(totals.realized_r||0).toFixed(2)+'R';document.getElementById('shadow-state').textContent+=' · '+(totals.open_trades||0)+' open · '+(totals.total_trades||0)+' total trades';
 document.getElementById('trades').innerHTML=trades.length?trades.map(t=>'<tr><td>'+t.session_date+'</td><td>'+t.pattern+'</td><td>'+t.side+'</td><td>'+t.status+'</td><td>'+fmt(t.entry_price)+'</td><td>'+fmt(t.stop_price)+'</td><td>'+fmt(t.target_price)+'</td><td>'+t.discovery_state+'</td><td>'+t.oi_class+'</td><td>'+ (t.exit_reason||'—')+'</td><td>'+ (t.realized_r===null?'—':Number(t.realized_r).toFixed(2)+'R')+'</td></tr>').join(''):'<tr><td colspan="11">No shadow trades logged yet</td></tr>';
}
document.getElementById('tab-btc').addEventListener('click',()=>selectMarket('btc'));document.getElementById('tab-nifty').addEventListener('click',()=>selectMarket('nifty'));
const REFRESH_INTERVAL_MS=60000;
let refreshTimer=null;
function refreshActiveMarket(){
 if(document.hidden)return;
 if(activeMarket==='btc')refresh().catch(()=>{});
 else refreshNifty().catch(()=>{});
}
function stopRefreshTimer(){
 if(refreshTimer!==null){clearInterval(refreshTimer);refreshTimer=null;}
}
function startRefreshTimer(){
 stopRefreshTimer();
 if(document.hidden)return;
 refreshTimer=setInterval(refreshActiveMarket,REFRESH_INTERVAL_MS);
}
if(!document.hidden)refresh().catch(e=>{document.getElementById('asof').textContent='Data unavailable: '+e.message});
startRefreshTimer();
document.addEventListener('visibilitychange',()=>{
 if(document.hidden){stopRefreshTimer();return;}
 refreshActiveMarket();
 startRefreshTimer();
});
</script></body></html>"""
+fmt(value);
  const skew=strikeContext.iv_skew===null||strikeContext.iv_skew===undefined?'N/A':(strikeContext.iv_skew>0?'+':'')+Number(strikeContext.iv_skew).toFixed(2)+'%';
  document.getElementById('options-oi-kpis').innerHTML=
   kpiValue('Max Pain',usd(strikeContext.max_pain))+
   kpiValue('Local BTC OI PCR',strikeContext.local_pcr===null||strikeContext.local_pcr===undefined?'N/A':Number(strikeContext.local_pcr).toFixed(2))+
   kpiValue('Call GEX Wall',usd(strikeContext.call_gex_wall))+
   kpiValue('Put GEX Wall',usd(strikeContext.put_gex_wall))+
   kpiValue('IV Skew · Call IV Premium',skew);
  document.getElementById('options-oi-strike-chart').innerHTML=data.strike_chart_svg||
   '<div class="oi-chart-empty">Open interest by strike unavailable · N/A</div>';
  const kpiValue=(label,value)=>'<div class="options-kpi"><small>'+label+'</small><strong>'+value+'</strong></div>';
  const usd=value=>value===null||value===undefined?'N/A':'
  const pcr=v=>v===null||v===undefined?'—':Number(v).toFixed(3);
  const oi=v=>v===null||v===undefined?'—':fmt(v);
  document.getElementById('options-oi-expiries').innerHTML=(data.expiries||[]).map(e=>{
   const c=e.top_call_walls&&e.top_call_walls[0],p=e.top_put_walls&&e.top_put_walls[0];
   return '<tr><td>'+e.expiry_date+'</td><td>'+oi(e.pcr.call_oi_btc)+'</td><td>'+oi(e.pcr.put_oi_btc)+'</td><td>'+pcr(e.pcr.put_call_ratio)+'</td>'+
    '<td>'+(c?fmt(c.strike_price)+' · '+oi(c.oi_btc):'—')+'</td><td>'+(p?fmt(p.strike_price)+' · '+oi(p.oi_btc):'—')+'</td></tr>';
  }).join('')||'<tr><td colspan="6">No current expiry rows</td></tr>';
  document.getElementById('options-oi-events').innerHTML=(data.events||[]).map(e=>
   '<tr><td>'+e.baseline+'</td><td>'+e.contract_type.replace('_options','').toUpperCase()+'</td><td>'+fmt(e.strike_price)+'</td><td>'+e.kind+'</td><td>'+fmt(e.change_btc)+'</td><td>'+(e.change_pct===null?'—':fmt(e.change_pct)+'%')+'</td></tr>'
  ).join('')||'<tr><td colspan="6">No strike crossed the descriptive unwind/rebuild thresholds, or comparison snapshots are unavailable.</td></tr>';
 }catch(e){
  status.textContent='Options OI unavailable: '+e.message;
 }
}
async function refresh(){
 const r=await fetch('/api/overview',{cache:'no-store'});if(!r.ok)throw new Error('API '+r.status);
 const d=await r.json();refreshOptionsOi();const p=d.profile||{},v=d.developing||{},l=d.live||{},sh=d.shadow||{};
 renderValueLadder('btc',d.value_ladder);
 document.getElementById('asof').textContent='UTC '+new Date(d.as_of_utc).toISOString().replace('T',' ').slice(0,19);
 const px=l.price||{};document.getElementById('price').textContent=fmt(px.close_value);
 document.getElementById('price-time').textContent=px.candle_time?'Candle '+new Date(px.candle_time).toISOString().slice(0,16)+' UTC':'No live candle';
 const dis=document.getElementById('discovery');dis.textContent=l.discovery||'UNKNOWN';dis.className='metric '+cls(l.discovery);
 const oi=l.oi||{};const oiEl=document.getElementById('oi-class');oiEl.textContent=oi.class||'UNKNOWN';oiEl.className='metric '+cls(oi.class);
 document.getElementById('oi-delta').textContent=oi.delta===null?'OI unavailable':'Δ '+fmt(oi.delta)+' BTC';
 document.getElementById('vah').textContent=fmt((d.prior_profile||{}).vah_upper);document.getElementById('poc').textContent=fmt((d.prior_profile||{}).poc_lower)+'–'+fmt((d.prior_profile||{}).poc_upper);document.getElementById('val').textContent=fmt((d.prior_profile||{}).val_lower);
 document.getElementById('profile-meta').textContent=p.session_date?'Developing session '+p.session_date+' · '+p.profile_status+' · '+p.observed_bars+'/48 candles · prior reference '+((d.prior_profile||{}).session_date||'unavailable'):'No V1.7 session profile';
 document.getElementById('developing-progress').textContent=v.progress||'0/48';
 document.getElementById('dvah').textContent=fmt(v.dvah);document.getElementById('dpoc').textContent=fmt(v.dpoc_lower)+'–'+fmt(v.dpoc_upper);document.getElementById('dval').textContent=fmt(v.dval);
 const developingStatus=v.status==='READY'?'Computed from '+(v.candle_count||0)+' completed 30m candles · V1.7 $50-bin TPO. Visual aid only; separate from frozen Prior Reference VAH/POC/VAL used by Playbook v1.4.':(v.status||'LIVE DEVELOPING PROFILE UNAVAILABLE')+' · No developing levels displayed. Visual aid only; Playbook v1.4 continues to use frozen Prior Reference VAH/POC/VAL.';
 document.getElementById('developing-meta').textContent=developingStatus;
 const state=sh.state||{};document.getElementById('shadow-state').textContent=state.shadow_started_at?'Started '+new Date(state.shadow_started_at).toISOString().slice(0,16)+' · baseline '+fmt(state.starting_realized_r)+'R':'Shadow migration not applied';
 const auction=d.auction_context||{};
 document.getElementById('auction-close').textContent=auction.close_location||'Unavailable';
 document.getElementById('auction-migration').textContent=auction.value_migration||'Unavailable';
 document.getElementById('auction-swing').textContent=auction.swing_structure||'Unavailable';
 document.getElementById('auction-date').textContent=auction.session_date?'Completed auction '+auction.session_date+' UTC · descriptive, non-predictive':'Completed auction context unavailable';
 const liveSwing=auction.live_intraday_swing||{};
 const currentRange=liveSwing.current_range, priorRange=liveSwing.prior_range;
 const priorStatus=liveSwing.prior_structure_status||{}, inflection=priorStatus.inflection||{};
 const liveSwingText=currentRange&&priorRange
  ? 'LIVE INTRADAY SWING VS PRIOR DAY · LIVE RANGE · '+(liveSwing.label||'Unavailable')+' · Current '+fmt(currentRange.low)+' – '+fmt(currentRange.high)+' vs prior '+fmt(priorRange.low)+' – '+fmt(priorRange.high)+' · '+(liveSwing.completed_candles||0)+' completed candles'
  : 'LIVE INTRADAY RANGE · '+(liveSwing.label||'Unavailable')+' · Range comparison unavailable';
 const statusText=(priorStatus.label||'PRIOR STRUCTURE UNAVAILABLE')+(inflection.price_name?' · '+inflection.price_name+' '+fmt(inflection.price)+' · '+inflection.value_name+' '+fmt(inflection.value):'');
 document.getElementById('live-swing-vs-prior').textContent=liveSwingText;
 const btcStatusNode=document.getElementById('btc-prior-structure-status');
 btcStatusNode.textContent=statusText;
 btcStatusNode.className='sub structure-status '+(priorStatus.status==='BROKEN'?'red':priorStatus.status==='INTACT'?'green':'amber');

 document.getElementById('subsessions').innerHTML=(auction.subsessions||[]).map((s,i)=>{
  const range=s.range?fmt(s.range.low)+' – '+fmt(s.range.high):'Not started';
  const label=['Asia · 00:00–08:00','Europe · 08:00–13:30','US · 13:30–00:00'][i];
  return '<div class="level"><small>'+label+' UTC</small><b>'+range+'</b><div class="sub">'+(s.development||'Unavailable')+'</div></div>';
 }).join('');
 const progression=d.subsession_value_progression||[];
 document.getElementById('subsession-value-progression').innerHTML=progression.map(s=>
  '<tr><td>'+s.sub_session+'</td><td>'+s.candles+'</td><td>'+fmt(s.open)+'</td><td>'+fmt(s.high)+'</td><td>'+fmt(s.low)+'</td><td>'+fmt(s.close)+'</td><td>'+fmt(s.val)+'</td><td>'+fmt(s.poc)+'</td><td>'+fmt(s.vah)+'</td><td>'+s.value_step+'</td></tr>'
 ).join('')||'<tr><td colspan="10">No completed candles available for today</td></tr>';
 const trades=sh.trades||[];const open=trades.filter(t=>t.status==='OPEN').length;const total=trades.filter(t=>t.realized_r!==null).reduce((a,t)=>a+Number(t.realized_r),0);
 const totals=sh.totals||{};document.getElementById('shadow-r').textContent=Number(totals.realized_r||0).toFixed(2)+'R';document.getElementById('shadow-state').textContent+=' · '+(totals.open_trades||0)+' open · '+(totals.total_trades||0)+' total trades';
 document.getElementById('trades').innerHTML=trades.length?trades.map(t=>'<tr><td>'+t.session_date+'</td><td>'+t.pattern+'</td><td>'+t.side+'</td><td>'+t.status+'</td><td>'+fmt(t.entry_price)+'</td><td>'+fmt(t.stop_price)+'</td><td>'+fmt(t.target_price)+'</td><td>'+t.discovery_state+'</td><td>'+t.oi_class+'</td><td>'+ (t.exit_reason||'—')+'</td><td>'+ (t.realized_r===null?'—':Number(t.realized_r).toFixed(2)+'R')+'</td></tr>').join(''):'<tr><td colspan="11">No shadow trades logged yet</td></tr>';
}
document.getElementById('tab-btc').addEventListener('click',()=>selectMarket('btc'));document.getElementById('tab-nifty').addEventListener('click',()=>selectMarket('nifty'));
const REFRESH_INTERVAL_MS=60000;
let refreshTimer=null;
function refreshActiveMarket(){
 if(document.hidden)return;
 if(activeMarket==='btc')refresh().catch(()=>{});
 else refreshNifty().catch(()=>{});
}
function stopRefreshTimer(){
 if(refreshTimer!==null){clearInterval(refreshTimer);refreshTimer=null;}
}
function startRefreshTimer(){
 stopRefreshTimer();
 if(document.hidden)return;
 refreshTimer=setInterval(refreshActiveMarket,REFRESH_INTERVAL_MS);
}
if(!document.hidden)refresh().catch(e=>{document.getElementById('asof').textContent='Data unavailable: '+e.message});
startRefreshTimer();
document.addEventListener('visibilitychange',()=>{
 if(document.hidden){stopRefreshTimer();return;}
 refreshActiveMarket();
 startRefreshTimer();
});
const skew=strikeContext.iv_skew===null||strikeContext.iv_skew===undefined?'N/A':(strikeContext.iv_skew>0?'+':'')+Number(strikeContext.iv_skew).toFixed(2)+'%';
  document.getElementById('options-oi-kpis').innerHTML=
   kpiValue('Max Pain',usd(strikeContext.max_pain))+
   kpiValue('Local BTC OI PCR',strikeContext.local_pcr===null||strikeContext.local_pcr===undefined?'N/A':Number(strikeContext.local_pcr).toFixed(2))+
   kpiValue('Call GEX Wall',usd(strikeContext.call_gex_wall))+
   kpiValue('Put GEX Wall',usd(strikeContext.put_gex_wall))+
   kpiValue('IV Skew · Call IV Premium',skew);
  document.getElementById('options-oi-strike-chart').innerHTML=data.strike_chart_svg||
   '<div class="oi-chart-empty">Open interest by strike unavailable · N/A</div>';
  status.textContent='Latest snapshot '+(times.current?new Date(times.current).toISOString().replace('T',' ').slice(0,19)+' UTC':'unavailable')+
   ' · ~30m '+(times['30m']?'available':'unavailable')+' · ~1h '+(times['1h']?'available':'unavailable')+
   ' · Session Open '+(times.session_open?'available':'unavailable')+' · Spot '+fmt(data.spot_price);
  const pcr=v=>v===null||v===undefined?'—':Number(v).toFixed(3);
  const oi=v=>v===null||v===undefined?'—':fmt(v);
  document.getElementById('options-oi-expiries').innerHTML=(data.expiries||[]).map(e=>{
   const c=e.top_call_walls&&e.top_call_walls[0],p=e.top_put_walls&&e.top_put_walls[0];
   return '<tr><td>'+e.expiry_date+'</td><td>'+oi(e.pcr.call_oi_btc)+'</td><td>'+oi(e.pcr.put_oi_btc)+'</td><td>'+pcr(e.pcr.put_call_ratio)+'</td>'+
    '<td>'+(c?fmt(c.strike_price)+' · '+oi(c.oi_btc):'—')+'</td><td>'+(p?fmt(p.strike_price)+' · '+oi(p.oi_btc):'—')+'</td></tr>';
  }).join('')||'<tr><td colspan="6">No current expiry rows</td></tr>';
  document.getElementById('options-oi-events').innerHTML=(data.events||[]).map(e=>
   '<tr><td>'+e.baseline+'</td><td>'+e.contract_type.replace('_options','').toUpperCase()+'</td><td>'+fmt(e.strike_price)+'</td><td>'+e.kind+'</td><td>'+fmt(e.change_btc)+'</td><td>'+(e.change_pct===null?'—':fmt(e.change_pct)+'%')+'</td></tr>'
  ).join('')||'<tr><td colspan="6">No strike crossed the descriptive unwind/rebuild thresholds, or comparison snapshots are unavailable.</td></tr>';
 }catch(e){
  status.textContent='Options OI unavailable: '+e.message;
 }
}
async function refresh(){
 const r=await fetch('/api/overview',{cache:'no-store'});if(!r.ok)throw new Error('API '+r.status);
 const d=await r.json();refreshOptionsOi();const p=d.profile||{},v=d.developing||{},l=d.live||{},sh=d.shadow||{};
 renderValueLadder('btc',d.value_ladder);
 document.getElementById('asof').textContent='UTC '+new Date(d.as_of_utc).toISOString().replace('T',' ').slice(0,19);
 const px=l.price||{};document.getElementById('price').textContent=fmt(px.close_value);
 document.getElementById('price-time').textContent=px.candle_time?'Candle '+new Date(px.candle_time).toISOString().slice(0,16)+' UTC':'No live candle';
 const dis=document.getElementById('discovery');dis.textContent=l.discovery||'UNKNOWN';dis.className='metric '+cls(l.discovery);
 const oi=l.oi||{};const oiEl=document.getElementById('oi-class');oiEl.textContent=oi.class||'UNKNOWN';oiEl.className='metric '+cls(oi.class);
 document.getElementById('oi-delta').textContent=oi.delta===null?'OI unavailable':'Δ '+fmt(oi.delta)+' BTC';
 document.getElementById('vah').textContent=fmt((d.prior_profile||{}).vah_upper);document.getElementById('poc').textContent=fmt((d.prior_profile||{}).poc_lower)+'–'+fmt((d.prior_profile||{}).poc_upper);document.getElementById('val').textContent=fmt((d.prior_profile||{}).val_lower);
 document.getElementById('profile-meta').textContent=p.session_date?'Developing session '+p.session_date+' · '+p.profile_status+' · '+p.observed_bars+'/48 candles · prior reference '+((d.prior_profile||{}).session_date||'unavailable'):'No V1.7 session profile';
 document.getElementById('developing-progress').textContent=v.progress||'0/48';
 document.getElementById('dvah').textContent=fmt(v.dvah);document.getElementById('dpoc').textContent=fmt(v.dpoc_lower)+'–'+fmt(v.dpoc_upper);document.getElementById('dval').textContent=fmt(v.dval);
 const developingStatus=v.status==='READY'?'Computed from '+(v.candle_count||0)+' completed 30m candles · V1.7 $50-bin TPO. Visual aid only; separate from frozen Prior Reference VAH/POC/VAL used by Playbook v1.4.':(v.status||'LIVE DEVELOPING PROFILE UNAVAILABLE')+' · No developing levels displayed. Visual aid only; Playbook v1.4 continues to use frozen Prior Reference VAH/POC/VAL.';
 document.getElementById('developing-meta').textContent=developingStatus;
 const state=sh.state||{};document.getElementById('shadow-state').textContent=state.shadow_started_at?'Started '+new Date(state.shadow_started_at).toISOString().slice(0,16)+' · baseline '+fmt(state.starting_realized_r)+'R':'Shadow migration not applied';
 const auction=d.auction_context||{};
 document.getElementById('auction-close').textContent=auction.close_location||'Unavailable';
 document.getElementById('auction-migration').textContent=auction.value_migration||'Unavailable';
 document.getElementById('auction-swing').textContent=auction.swing_structure||'Unavailable';
 document.getElementById('auction-date').textContent=auction.session_date?'Completed auction '+auction.session_date+' UTC · descriptive, non-predictive':'Completed auction context unavailable';
 const liveSwing=auction.live_intraday_swing||{};
 const currentRange=liveSwing.current_range, priorRange=liveSwing.prior_range;
 const priorStatus=liveSwing.prior_structure_status||{}, inflection=priorStatus.inflection||{};
 const liveSwingText=currentRange&&priorRange
  ? 'LIVE INTRADAY SWING VS PRIOR DAY · LIVE RANGE · '+(liveSwing.label||'Unavailable')+' · Current '+fmt(currentRange.low)+' – '+fmt(currentRange.high)+' vs prior '+fmt(priorRange.low)+' – '+fmt(priorRange.high)+' · '+(liveSwing.completed_candles||0)+' completed candles'
  : 'LIVE INTRADAY RANGE · '+(liveSwing.label||'Unavailable')+' · Range comparison unavailable';
 const statusText=(priorStatus.label||'PRIOR STRUCTURE UNAVAILABLE')+(inflection.price_name?' · '+inflection.price_name+' '+fmt(inflection.price)+' · '+inflection.value_name+' '+fmt(inflection.value):'');
 document.getElementById('live-swing-vs-prior').textContent=liveSwingText;
 const btcStatusNode=document.getElementById('btc-prior-structure-status');
 btcStatusNode.textContent=statusText;
 btcStatusNode.className='sub structure-status '+(priorStatus.status==='BROKEN'?'red':priorStatus.status==='INTACT'?'green':'amber');

 document.getElementById('subsessions').innerHTML=(auction.subsessions||[]).map((s,i)=>{
  const range=s.range?fmt(s.range.low)+' – '+fmt(s.range.high):'Not started';
  const label=['Asia · 00:00–08:00','Europe · 08:00–13:30','US · 13:30–00:00'][i];
  return '<div class="level"><small>'+label+' UTC</small><b>'+range+'</b><div class="sub">'+(s.development||'Unavailable')+'</div></div>';
 }).join('');
 const progression=d.subsession_value_progression||[];
 document.getElementById('subsession-value-progression').innerHTML=progression.map(s=>
  '<tr><td>'+s.sub_session+'</td><td>'+s.candles+'</td><td>'+fmt(s.open)+'</td><td>'+fmt(s.high)+'</td><td>'+fmt(s.low)+'</td><td>'+fmt(s.close)+'</td><td>'+fmt(s.val)+'</td><td>'+fmt(s.poc)+'</td><td>'+fmt(s.vah)+'</td><td>'+s.value_step+'</td></tr>'
 ).join('')||'<tr><td colspan="10">No completed candles available for today</td></tr>';
 const trades=sh.trades||[];const open=trades.filter(t=>t.status==='OPEN').length;const total=trades.filter(t=>t.realized_r!==null).reduce((a,t)=>a+Number(t.realized_r),0);
 const totals=sh.totals||{};document.getElementById('shadow-r').textContent=Number(totals.realized_r||0).toFixed(2)+'R';document.getElementById('shadow-state').textContent+=' · '+(totals.open_trades||0)+' open · '+(totals.total_trades||0)+' total trades';
 document.getElementById('trades').innerHTML=trades.length?trades.map(t=>'<tr><td>'+t.session_date+'</td><td>'+t.pattern+'</td><td>'+t.side+'</td><td>'+t.status+'</td><td>'+fmt(t.entry_price)+'</td><td>'+fmt(t.stop_price)+'</td><td>'+fmt(t.target_price)+'</td><td>'+t.discovery_state+'</td><td>'+t.oi_class+'</td><td>'+ (t.exit_reason||'—')+'</td><td>'+ (t.realized_r===null?'—':Number(t.realized_r).toFixed(2)+'R')+'</td></tr>').join(''):'<tr><td colspan="11">No shadow trades logged yet</td></tr>';
}
document.getElementById('tab-btc').addEventListener('click',()=>selectMarket('btc'));document.getElementById('tab-nifty').addEventListener('click',()=>selectMarket('nifty'));
const REFRESH_INTERVAL_MS=60000;
let refreshTimer=null;
function refreshActiveMarket(){
 if(document.hidden)return;
 if(activeMarket==='btc')refresh().catch(()=>{});
 else refreshNifty().catch(()=>{});
}
function stopRefreshTimer(){
 if(refreshTimer!==null){clearInterval(refreshTimer);refreshTimer=null;}
}
function startRefreshTimer(){
 stopRefreshTimer();
 if(document.hidden)return;
 refreshTimer=setInterval(refreshActiveMarket,REFRESH_INTERVAL_MS);
}
if(!document.hidden)refresh().catch(e=>{document.getElementById('asof').textContent='Data unavailable: '+e.message});
startRefreshTimer();
document.addEventListener('visibilitychange',()=>{
 if(document.hidden){stopRefreshTimer();return;}
 refreshActiveMarket();
 startRefreshTimer();
});
</script></body></html>"""
+fmt(value);
  const pcr=v=>v===null||v===undefined?'—':Number(v).toFixed(3);
  const oi=v=>v===null||v===undefined?'—':fmt(v);
  document.getElementById('options-oi-expiries').innerHTML=(data.expiries||[]).map(e=>{
   const c=e.top_call_walls&&e.top_call_walls[0],p=e.top_put_walls&&e.top_put_walls[0];
   return '<tr><td>'+e.expiry_date+'</td><td>'+oi(e.pcr.call_oi_btc)+'</td><td>'+oi(e.pcr.put_oi_btc)+'</td><td>'+pcr(e.pcr.put_call_ratio)+'</td>'+
    '<td>'+(c?fmt(c.strike_price)+' · '+oi(c.oi_btc):'—')+'</td><td>'+(p?fmt(p.strike_price)+' · '+oi(p.oi_btc):'—')+'</td></tr>';
  }).join('')||'<tr><td colspan="6">No current expiry rows</td></tr>';
  document.getElementById('options-oi-events').innerHTML=(data.events||[]).map(e=>
   '<tr><td>'+e.baseline+'</td><td>'+e.contract_type.replace('_options','').toUpperCase()+'</td><td>'+fmt(e.strike_price)+'</td><td>'+e.kind+'</td><td>'+fmt(e.change_btc)+'</td><td>'+(e.change_pct===null?'—':fmt(e.change_pct)+'%')+'</td></tr>'
  ).join('')||'<tr><td colspan="6">No strike crossed the descriptive unwind/rebuild thresholds, or comparison snapshots are unavailable.</td></tr>';
 }catch(e){
  status.textContent='Options OI unavailable: '+e.message;
 }
}
async function refresh(){
 const r=await fetch('/api/overview',{cache:'no-store'});if(!r.ok)throw new Error('API '+r.status);
 const d=await r.json();refreshOptionsOi();const p=d.profile||{},v=d.developing||{},l=d.live||{},sh=d.shadow||{};
 renderValueLadder('btc',d.value_ladder);
 document.getElementById('asof').textContent='UTC '+new Date(d.as_of_utc).toISOString().replace('T',' ').slice(0,19);
 const px=l.price||{};document.getElementById('price').textContent=fmt(px.close_value);
 document.getElementById('price-time').textContent=px.candle_time?'Candle '+new Date(px.candle_time).toISOString().slice(0,16)+' UTC':'No live candle';
 const dis=document.getElementById('discovery');dis.textContent=l.discovery||'UNKNOWN';dis.className='metric '+cls(l.discovery);
 const oi=l.oi||{};const oiEl=document.getElementById('oi-class');oiEl.textContent=oi.class||'UNKNOWN';oiEl.className='metric '+cls(oi.class);
 document.getElementById('oi-delta').textContent=oi.delta===null?'OI unavailable':'Δ '+fmt(oi.delta)+' BTC';
 document.getElementById('vah').textContent=fmt((d.prior_profile||{}).vah_upper);document.getElementById('poc').textContent=fmt((d.prior_profile||{}).poc_lower)+'–'+fmt((d.prior_profile||{}).poc_upper);document.getElementById('val').textContent=fmt((d.prior_profile||{}).val_lower);
 document.getElementById('profile-meta').textContent=p.session_date?'Developing session '+p.session_date+' · '+p.profile_status+' · '+p.observed_bars+'/48 candles · prior reference '+((d.prior_profile||{}).session_date||'unavailable'):'No V1.7 session profile';
 document.getElementById('developing-progress').textContent=v.progress||'0/48';
 document.getElementById('dvah').textContent=fmt(v.dvah);document.getElementById('dpoc').textContent=fmt(v.dpoc_lower)+'–'+fmt(v.dpoc_upper);document.getElementById('dval').textContent=fmt(v.dval);
 const developingStatus=v.status==='READY'?'Computed from '+(v.candle_count||0)+' completed 30m candles · V1.7 $50-bin TPO. Visual aid only; separate from frozen Prior Reference VAH/POC/VAL used by Playbook v1.4.':(v.status||'LIVE DEVELOPING PROFILE UNAVAILABLE')+' · No developing levels displayed. Visual aid only; Playbook v1.4 continues to use frozen Prior Reference VAH/POC/VAL.';
 document.getElementById('developing-meta').textContent=developingStatus;
 const state=sh.state||{};document.getElementById('shadow-state').textContent=state.shadow_started_at?'Started '+new Date(state.shadow_started_at).toISOString().slice(0,16)+' · baseline '+fmt(state.starting_realized_r)+'R':'Shadow migration not applied';
 const auction=d.auction_context||{};
 document.getElementById('auction-close').textContent=auction.close_location||'Unavailable';
 document.getElementById('auction-migration').textContent=auction.value_migration||'Unavailable';
 document.getElementById('auction-swing').textContent=auction.swing_structure||'Unavailable';
 document.getElementById('auction-date').textContent=auction.session_date?'Completed auction '+auction.session_date+' UTC · descriptive, non-predictive':'Completed auction context unavailable';
 const liveSwing=auction.live_intraday_swing||{};
 const currentRange=liveSwing.current_range, priorRange=liveSwing.prior_range;
 const priorStatus=liveSwing.prior_structure_status||{}, inflection=priorStatus.inflection||{};
 const liveSwingText=currentRange&&priorRange
  ? 'LIVE INTRADAY SWING VS PRIOR DAY · LIVE RANGE · '+(liveSwing.label||'Unavailable')+' · Current '+fmt(currentRange.low)+' – '+fmt(currentRange.high)+' vs prior '+fmt(priorRange.low)+' – '+fmt(priorRange.high)+' · '+(liveSwing.completed_candles||0)+' completed candles'
  : 'LIVE INTRADAY RANGE · '+(liveSwing.label||'Unavailable')+' · Range comparison unavailable';
 const statusText=(priorStatus.label||'PRIOR STRUCTURE UNAVAILABLE')+(inflection.price_name?' · '+inflection.price_name+' '+fmt(inflection.price)+' · '+inflection.value_name+' '+fmt(inflection.value):'');
 document.getElementById('live-swing-vs-prior').textContent=liveSwingText;
 const btcStatusNode=document.getElementById('btc-prior-structure-status');
 btcStatusNode.textContent=statusText;
 btcStatusNode.className='sub structure-status '+(priorStatus.status==='BROKEN'?'red':priorStatus.status==='INTACT'?'green':'amber');

 document.getElementById('subsessions').innerHTML=(auction.subsessions||[]).map((s,i)=>{
  const range=s.range?fmt(s.range.low)+' – '+fmt(s.range.high):'Not started';
  const label=['Asia · 00:00–08:00','Europe · 08:00–13:30','US · 13:30–00:00'][i];
  return '<div class="level"><small>'+label+' UTC</small><b>'+range+'</b><div class="sub">'+(s.development||'Unavailable')+'</div></div>';
 }).join('');
 const progression=d.subsession_value_progression||[];
 document.getElementById('subsession-value-progression').innerHTML=progression.map(s=>
  '<tr><td>'+s.sub_session+'</td><td>'+s.candles+'</td><td>'+fmt(s.open)+'</td><td>'+fmt(s.high)+'</td><td>'+fmt(s.low)+'</td><td>'+fmt(s.close)+'</td><td>'+fmt(s.val)+'</td><td>'+fmt(s.poc)+'</td><td>'+fmt(s.vah)+'</td><td>'+s.value_step+'</td></tr>'
 ).join('')||'<tr><td colspan="10">No completed candles available for today</td></tr>';
 const trades=sh.trades||[];const open=trades.filter(t=>t.status==='OPEN').length;const total=trades.filter(t=>t.realized_r!==null).reduce((a,t)=>a+Number(t.realized_r),0);
 const totals=sh.totals||{};document.getElementById('shadow-r').textContent=Number(totals.realized_r||0).toFixed(2)+'R';document.getElementById('shadow-state').textContent+=' · '+(totals.open_trades||0)+' open · '+(totals.total_trades||0)+' total trades';
 document.getElementById('trades').innerHTML=trades.length?trades.map(t=>'<tr><td>'+t.session_date+'</td><td>'+t.pattern+'</td><td>'+t.side+'</td><td>'+t.status+'</td><td>'+fmt(t.entry_price)+'</td><td>'+fmt(t.stop_price)+'</td><td>'+fmt(t.target_price)+'</td><td>'+t.discovery_state+'</td><td>'+t.oi_class+'</td><td>'+ (t.exit_reason||'—')+'</td><td>'+ (t.realized_r===null?'—':Number(t.realized_r).toFixed(2)+'R')+'</td></tr>').join(''):'<tr><td colspan="11">No shadow trades logged yet</td></tr>';
}
document.getElementById('tab-btc').addEventListener('click',()=>selectMarket('btc'));document.getElementById('tab-nifty').addEventListener('click',()=>selectMarket('nifty'));
const REFRESH_INTERVAL_MS=60000;
let refreshTimer=null;
function refreshActiveMarket(){
 if(document.hidden)return;
 if(activeMarket==='btc')refresh().catch(()=>{});
 else refreshNifty().catch(()=>{});
}
function stopRefreshTimer(){
 if(refreshTimer!==null){clearInterval(refreshTimer);refreshTimer=null;}
}
function startRefreshTimer(){
 stopRefreshTimer();
 if(document.hidden)return;
 refreshTimer=setInterval(refreshActiveMarket,REFRESH_INTERVAL_MS);
}
if(!document.hidden)refresh().catch(e=>{document.getElementById('asof').textContent='Data unavailable: '+e.message});
startRefreshTimer();
document.addEventListener('visibilitychange',()=>{
 if(document.hidden){stopRefreshTimer();return;}
 refreshActiveMarket();
 startRefreshTimer();
});
const skew=strikeContext.iv_skew===null||strikeContext.iv_skew===undefined?'N/A':(strikeContext.iv_skew>0?'+':'')+Number(strikeContext.iv_skew).toFixed(2)+'%';
  document.getElementById('options-oi-kpis').innerHTML=
   kpiValue('Max Pain',usd(strikeContext.max_pain))+
   kpiValue('Local BTC OI PCR',strikeContext.local_pcr===null||strikeContext.local_pcr===undefined?'N/A':Number(strikeContext.local_pcr).toFixed(2))+
   kpiValue('Call GEX Wall',usd(strikeContext.call_gex_wall))+
   kpiValue('Put GEX Wall',usd(strikeContext.put_gex_wall))+
   kpiValue('IV Skew · Call IV Premium',skew);
  document.getElementById('options-oi-strike-chart').innerHTML=data.strike_chart_svg||
   '<div class="oi-chart-empty">Open interest by strike unavailable · N/A</div>';
  status.textContent='Latest snapshot '+(times.current?new Date(times.current).toISOString().replace('T',' ').slice(0,19)+' UTC':'unavailable')+
   ' · ~30m '+(times['30m']?'available':'unavailable')+' · ~1h '+(times['1h']?'available':'unavailable')+
   ' · Session Open '+(times.session_open?'available':'unavailable')+' · Spot '+fmt(data.spot_price);
  const pcr=v=>v===null||v===undefined?'—':Number(v).toFixed(3);
  const oi=v=>v===null||v===undefined?'—':fmt(v);
  document.getElementById('options-oi-expiries').innerHTML=(data.expiries||[]).map(e=>{
   const c=e.top_call_walls&&e.top_call_walls[0],p=e.top_put_walls&&e.top_put_walls[0];
   return '<tr><td>'+e.expiry_date+'</td><td>'+oi(e.pcr.call_oi_btc)+'</td><td>'+oi(e.pcr.put_oi_btc)+'</td><td>'+pcr(e.pcr.put_call_ratio)+'</td>'+
    '<td>'+(c?fmt(c.strike_price)+' · '+oi(c.oi_btc):'—')+'</td><td>'+(p?fmt(p.strike_price)+' · '+oi(p.oi_btc):'—')+'</td></tr>';
  }).join('')||'<tr><td colspan="6">No current expiry rows</td></tr>';
  document.getElementById('options-oi-events').innerHTML=(data.events||[]).map(e=>
   '<tr><td>'+e.baseline+'</td><td>'+e.contract_type.replace('_options','').toUpperCase()+'</td><td>'+fmt(e.strike_price)+'</td><td>'+e.kind+'</td><td>'+fmt(e.change_btc)+'</td><td>'+(e.change_pct===null?'—':fmt(e.change_pct)+'%')+'</td></tr>'
  ).join('')||'<tr><td colspan="6">No strike crossed the descriptive unwind/rebuild thresholds, or comparison snapshots are unavailable.</td></tr>';
 }catch(e){
  status.textContent='Options OI unavailable: '+e.message;
 }
}
async function refresh(){
 const r=await fetch('/api/overview',{cache:'no-store'});if(!r.ok)throw new Error('API '+r.status);
 const d=await r.json();refreshOptionsOi();const p=d.profile||{},v=d.developing||{},l=d.live||{},sh=d.shadow||{};
 renderValueLadder('btc',d.value_ladder);
 document.getElementById('asof').textContent='UTC '+new Date(d.as_of_utc).toISOString().replace('T',' ').slice(0,19);
 const px=l.price||{};document.getElementById('price').textContent=fmt(px.close_value);
 document.getElementById('price-time').textContent=px.candle_time?'Candle '+new Date(px.candle_time).toISOString().slice(0,16)+' UTC':'No live candle';
 const dis=document.getElementById('discovery');dis.textContent=l.discovery||'UNKNOWN';dis.className='metric '+cls(l.discovery);
 const oi=l.oi||{};const oiEl=document.getElementById('oi-class');oiEl.textContent=oi.class||'UNKNOWN';oiEl.className='metric '+cls(oi.class);
 document.getElementById('oi-delta').textContent=oi.delta===null?'OI unavailable':'Δ '+fmt(oi.delta)+' BTC';
 document.getElementById('vah').textContent=fmt((d.prior_profile||{}).vah_upper);document.getElementById('poc').textContent=fmt((d.prior_profile||{}).poc_lower)+'–'+fmt((d.prior_profile||{}).poc_upper);document.getElementById('val').textContent=fmt((d.prior_profile||{}).val_lower);
 document.getElementById('profile-meta').textContent=p.session_date?'Developing session '+p.session_date+' · '+p.profile_status+' · '+p.observed_bars+'/48 candles · prior reference '+((d.prior_profile||{}).session_date||'unavailable'):'No V1.7 session profile';
 document.getElementById('developing-progress').textContent=v.progress||'0/48';
 document.getElementById('dvah').textContent=fmt(v.dvah);document.getElementById('dpoc').textContent=fmt(v.dpoc_lower)+'–'+fmt(v.dpoc_upper);document.getElementById('dval').textContent=fmt(v.dval);
 const developingStatus=v.status==='READY'?'Computed from '+(v.candle_count||0)+' completed 30m candles · V1.7 $50-bin TPO. Visual aid only; separate from frozen Prior Reference VAH/POC/VAL used by Playbook v1.4.':(v.status||'LIVE DEVELOPING PROFILE UNAVAILABLE')+' · No developing levels displayed. Visual aid only; Playbook v1.4 continues to use frozen Prior Reference VAH/POC/VAL.';
 document.getElementById('developing-meta').textContent=developingStatus;
 const state=sh.state||{};document.getElementById('shadow-state').textContent=state.shadow_started_at?'Started '+new Date(state.shadow_started_at).toISOString().slice(0,16)+' · baseline '+fmt(state.starting_realized_r)+'R':'Shadow migration not applied';
 const auction=d.auction_context||{};
 document.getElementById('auction-close').textContent=auction.close_location||'Unavailable';
 document.getElementById('auction-migration').textContent=auction.value_migration||'Unavailable';
 document.getElementById('auction-swing').textContent=auction.swing_structure||'Unavailable';
 document.getElementById('auction-date').textContent=auction.session_date?'Completed auction '+auction.session_date+' UTC · descriptive, non-predictive':'Completed auction context unavailable';
 const liveSwing=auction.live_intraday_swing||{};
 const currentRange=liveSwing.current_range, priorRange=liveSwing.prior_range;
 const priorStatus=liveSwing.prior_structure_status||{}, inflection=priorStatus.inflection||{};
 const liveSwingText=currentRange&&priorRange
  ? 'LIVE INTRADAY SWING VS PRIOR DAY · LIVE RANGE · '+(liveSwing.label||'Unavailable')+' · Current '+fmt(currentRange.low)+' – '+fmt(currentRange.high)+' vs prior '+fmt(priorRange.low)+' – '+fmt(priorRange.high)+' · '+(liveSwing.completed_candles||0)+' completed candles'
  : 'LIVE INTRADAY RANGE · '+(liveSwing.label||'Unavailable')+' · Range comparison unavailable';
 const statusText=(priorStatus.label||'PRIOR STRUCTURE UNAVAILABLE')+(inflection.price_name?' · '+inflection.price_name+' '+fmt(inflection.price)+' · '+inflection.value_name+' '+fmt(inflection.value):'');
 document.getElementById('live-swing-vs-prior').textContent=liveSwingText;
 const btcStatusNode=document.getElementById('btc-prior-structure-status');
 btcStatusNode.textContent=statusText;
 btcStatusNode.className='sub structure-status '+(priorStatus.status==='BROKEN'?'red':priorStatus.status==='INTACT'?'green':'amber');

 document.getElementById('subsessions').innerHTML=(auction.subsessions||[]).map((s,i)=>{
  const range=s.range?fmt(s.range.low)+' – '+fmt(s.range.high):'Not started';
  const label=['Asia · 00:00–08:00','Europe · 08:00–13:30','US · 13:30–00:00'][i];
  return '<div class="level"><small>'+label+' UTC</small><b>'+range+'</b><div class="sub">'+(s.development||'Unavailable')+'</div></div>';
 }).join('');
 const progression=d.subsession_value_progression||[];
 document.getElementById('subsession-value-progression').innerHTML=progression.map(s=>
  '<tr><td>'+s.sub_session+'</td><td>'+s.candles+'</td><td>'+fmt(s.open)+'</td><td>'+fmt(s.high)+'</td><td>'+fmt(s.low)+'</td><td>'+fmt(s.close)+'</td><td>'+fmt(s.val)+'</td><td>'+fmt(s.poc)+'</td><td>'+fmt(s.vah)+'</td><td>'+s.value_step+'</td></tr>'
 ).join('')||'<tr><td colspan="10">No completed candles available for today</td></tr>';
 const trades=sh.trades||[];const open=trades.filter(t=>t.status==='OPEN').length;const total=trades.filter(t=>t.realized_r!==null).reduce((a,t)=>a+Number(t.realized_r),0);
 const totals=sh.totals||{};document.getElementById('shadow-r').textContent=Number(totals.realized_r||0).toFixed(2)+'R';document.getElementById('shadow-state').textContent+=' · '+(totals.open_trades||0)+' open · '+(totals.total_trades||0)+' total trades';
 document.getElementById('trades').innerHTML=trades.length?trades.map(t=>'<tr><td>'+t.session_date+'</td><td>'+t.pattern+'</td><td>'+t.side+'</td><td>'+t.status+'</td><td>'+fmt(t.entry_price)+'</td><td>'+fmt(t.stop_price)+'</td><td>'+fmt(t.target_price)+'</td><td>'+t.discovery_state+'</td><td>'+t.oi_class+'</td><td>'+ (t.exit_reason||'—')+'</td><td>'+ (t.realized_r===null?'—':Number(t.realized_r).toFixed(2)+'R')+'</td></tr>').join(''):'<tr><td colspan="11">No shadow trades logged yet</td></tr>';
}
document.getElementById('tab-btc').addEventListener('click',()=>selectMarket('btc'));document.getElementById('tab-nifty').addEventListener('click',()=>selectMarket('nifty'));
const REFRESH_INTERVAL_MS=60000;
let refreshTimer=null;
function refreshActiveMarket(){
 if(document.hidden)return;
 if(activeMarket==='btc')refresh().catch(()=>{});
 else refreshNifty().catch(()=>{});
}
function stopRefreshTimer(){
 if(refreshTimer!==null){clearInterval(refreshTimer);refreshTimer=null;}
}
function startRefreshTimer(){
 stopRefreshTimer();
 if(document.hidden)return;
 refreshTimer=setInterval(refreshActiveMarket,REFRESH_INTERVAL_MS);
}
if(!document.hidden)refresh().catch(e=>{document.getElementById('asof').textContent='Data unavailable: '+e.message});
startRefreshTimer();
document.addEventListener('visibilitychange',()=>{
 if(document.hidden){stopRefreshTimer();return;}
 refreshActiveMarket();
 startRefreshTimer();
});
</script></body></html>"""
