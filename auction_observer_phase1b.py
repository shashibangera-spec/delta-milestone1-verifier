#!/usr/bin/env python3
"""
Auction Intelligence Engine — Phase 1B prototype
Read-only market inputs plus an isolated, idempotent write to the AIE ledger. No source/production writes, no trade execution, no strategy dependency.

Required:
  pip install "psycopg[binary]>=3.2"

Environment:
  V17_SOURCE_READONLY_DATABASE_URL
Optional production comparison:
  V17_PROD_TARGET_READONLY_DATABASE_URL
Required ledger writer:
  AIE_LEDGER_DATABASE_URL  (aie_report_writer on the dedicated branch; TLS encryption required)
Dashboard reader (configure on the FastAPI service only):
  AIE_LEDGER_READONLY_DATABASE_URL  (aie_dashboard_reader)

The prototype uses finalized rows in research.delta_candles only.
It deliberately ignores research.delta_candles_provisional for calculations.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import socket
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from aie_shadow_trade_manager import derive_episode_identity
from aie_market_structure import advance_market_structure

from aie_observer_safety import (
    LEDGER_ALLOWED_HOSTS, PRODUCTION_ALLOWED_HOSTS, SOURCE_ALLOWED_HOSTS,
    auction_ready_for_state, auction_sequence_accounting, finite_number, stable_candle_fingerprint_rows,
    validate_actual_identity, validate_dsn_target, validate_rows as _validate_observer_rows,
    valid_ohlc, valid_oi_ohlc,
)

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

SOURCE_BRANCH = "br-lingering-grass-ao07mgrx"
PRODUCTION_BRANCH = "br-snowy-water-aog0ilqw"
DATABASE_NAME = "amt_research"
SYMBOL = "BTCUSD"
PRICE_SYMBOL = "BTCUSD"
OI_SYMBOL = "OI:BTCUSD"
RESOLUTION = "30m"
LOOKBACK_BARS = 100

# Prototype profile settings are explicit and versioned. They are not a trade rule.
TPO_ROW_SIZE = 50.0
VALUE_AREA_PCT = 0.70
OBSERVER_VERSION = "AIE_AUCTION_STATE_OBSERVER_V1.0"
IST = ZoneInfo("Asia/Kolkata")


def json_default(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    raise TypeError(f"Cannot JSON encode {type(value)!r}")


def as_float(value: Any) -> float | None:
    return None if value is None else float(value)


def auction_window(now_utc: datetime) -> tuple[datetime, datetime]:
    """Auction resets at 05:30 IST; before reset, the prior local date is active."""
    local_now = now_utc.astimezone(IST)
    session_date = local_now.date()
    boundary = datetime.combine(session_date, time(5, 30), tzinfo=IST)
    if local_now < boundary:
        session_date -= timedelta(days=1)
        boundary = datetime.combine(session_date, time(5, 30), tzinfo=IST)
    start_utc = boundary.astimezone(timezone.utc)
    return start_utc, start_utc + timedelta(days=1)


def _ipv4_secure_dsn(dsn: str, application_name: str, allowed_hosts, expected_role: str) -> str:
    parsed = urlparse(dsn)
    validate_dsn_target(parsed, allowed_hosts=allowed_hosts, expected_role=expected_role)
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port or 5432, socket.AF_INET, socket.SOCK_STREAM)
    if not addresses:
        raise OSError(f"No IPv4 address resolved for database host {parsed.hostname!r}")
    return make_conninfo(dsn, sslmode="require", hostaddr=addresses[0][4][0],
                         connect_timeout=10, application_name=application_name)


def _verify_actual_connection(conn, *, allowed_hosts, expected_role: str, read_only: bool):
    identity = conn.execute(
        "SELECT current_database() AS database, current_user AS current_user, "
        "session_user AS session_user"
    ).fetchone()
    validate_actual_identity(conn.info, identity, allowed_hosts=allowed_hosts,
                             expected_role=expected_role)
    if read_only:
        mode = conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"]
        if str(mode).lower() not in ("on", "true", "1"):
            raise RuntimeError("AIE_SOURCE_TRANSACTION_NOT_READ_ONLY")


def read_only_connection(dsn: str, *, allowed_hosts, expected_role: str):
    secure_dsn = _ipv4_secure_dsn(dsn, "auction-intelligence-observer-ro",
                                  allowed_hosts, expected_role)
    conn = psycopg.connect(secure_dsn, row_factory=dict_row)
    try:
        conn.execute("SET TRANSACTION READ ONLY")
        _verify_actual_connection(conn, allowed_hosts=allowed_hosts,
                                  expected_role=expected_role, read_only=True)
    except Exception:
        conn.close()
        raise
    return conn


def ledger_connection(dsn: str):
    secure_dsn = _ipv4_secure_dsn(dsn, "auction-intelligence-ledger-writer",
                                  LEDGER_ALLOWED_HOSTS, "aie_report_writer")
    conn = psycopg.connect(secure_dsn, row_factory=dict_row)
    try:
        _verify_actual_connection(conn, allowed_hosts=LEDGER_ALLOWED_HOSTS,
                                  expected_role="aie_report_writer", read_only=False)
    except Exception:
        conn.close()
        raise
    return conn


def fetch_source_data(conn, now_utc: datetime) -> tuple[list[dict], list[dict]]:
    """Fetch latest completed price candles, left-joined to OI at identical candle_time."""
    sql = """
        WITH p AS (
            SELECT id, candle_time, open_value, high_value, low_value,
                   close_value, volume, retrieved_at
            FROM research.delta_candles
            WHERE source = 'delta_india'
              AND symbol = %(price_symbol)s
              AND series_type = 'PRICE'
              AND resolution = %(resolution)s
              AND candle_time + interval '30 minutes' <= %(now_utc)s
            ORDER BY candle_time DESC
            LIMIT %(limit)s
        )
        SELECT
            p.id AS price_id,
            p.candle_time,
            p.open_value AS price_open,
            p.high_value AS price_high,
            p.low_value AS price_low,
            p.close_value AS price_close,
            p.volume AS price_volume,
            p.retrieved_at AS price_retrieved_at,
            o.id AS oi_id,
            o.open_value AS oi_open,
            o.high_value AS oi_high,
            o.low_value AS oi_low,
            o.close_value AS oi_close,
            o.retrieved_at AS oi_retrieved_at
        FROM p
        LEFT JOIN research.delta_candles o
          ON o.source = 'delta_india'
         AND o.symbol = %(oi_symbol)s
         AND o.series_type = 'OI'
         AND o.resolution = %(resolution)s
         AND o.candle_time = p.candle_time
        ORDER BY p.candle_time ASC
    """
    rows = conn.execute(
        sql,
        {
            "price_symbol": PRICE_SYMBOL,
            "oi_symbol": OI_SYMBOL,
            "resolution": RESOLUTION,
            "limit": LOOKBACK_BARS,
            "now_utc": now_utc,
        },
    ).fetchall()

    provisional = conn.execute(
        """
        SELECT symbol, series_type, candle_time, status, observed_at
        FROM research.delta_candles_provisional
        WHERE source = 'delta_india'
          AND resolution = %(resolution)s
          AND symbol IN (%(price_symbol)s, %(oi_symbol)s)
        ORDER BY candle_time DESC, series_type
        LIMIT 10
        """,
        {
            "resolution": RESOLUTION,
            "price_symbol": PRICE_SYMBOL,
            "oi_symbol": OI_SYMBOL,
        },
    ).fetchall()
    return rows, provisional


def validate_rows(rows: list[dict]) -> dict:
    return _validate_observer_rows(rows)


def build_tpo_profile(rows: list[dict], row_size: float, value_area_pct: float) -> dict:
    if not finite_number(row_size, positive=True):
        raise ValueError("row_size must be finite and positive")
    if not finite_number(value_area_pct) or not 0 < float(value_area_pct) <= 1:
        raise ValueError("value_area_pct must be finite and in (0, 1]")
    counts: Counter[int] = Counter()
    for row in rows:
        if not valid_ohlc(row):
            continue
        low_idx = math.floor(float(row["price_low"]) / row_size)
        high_idx = math.floor(float(row["price_high"]) / row_size)
        for idx in range(low_idx, high_idx + 1):
            counts[idx] += 1
    if not counts:
        return {"available": False, "reason": "NO_VALID_PRICE_RANGES"}
    poc_idx = sorted(counts, key=lambda idx: (-counts[idx], idx))[0]
    total_tpos = sum(counts.values())
    target = math.ceil(total_tpos * value_area_pct)
    low_idx = high_idx = poc_idx
    included = counts[poc_idx]
    while included < target:
        below, above = counts.get(low_idx - 1, 0), counts.get(high_idx + 1, 0)
        if below == 0 and above == 0:
            break
        if below >= above and below > 0:
            low_idx -= 1
            included += below
        elif above > 0:
            high_idx += 1
            included += above
        else:
            break
    return {
        "available": True, "method": "range_overlap_tpo_prototype_v1",
        "row_size": row_size, "value_area_pct": value_area_pct,
        "total_tpos": total_tpos,
        "total_tpos_definition": "sum_of_price_row_hits_not_number_of_candles",
        "poc": {"low": poc_idx * row_size, "high": (poc_idx + 1) * row_size,
                "tpo_count": counts[poc_idx]},
        "vah": (high_idx + 1) * row_size, "val": low_idx * row_size,
        "value_area_tpos": included,
    }


def _location_for_close(close: float | None, profile: dict) -> str:
    if close is None or not profile.get("available"):
        return "UNAVAILABLE"
    if close > profile["vah"]:
        return "ABOVE_DEVELOPING_VALUE"
    if close < profile["val"]:
        return "BELOW_DEVELOPING_VALUE"
    return "WITHIN_DEVELOPING_VALUE"


def auction_state_for_locations(prefix_states: list[str], candle_times: list[datetime] | None = None) -> dict:
    """Classify current auction location and retain the latest outside-value episode."""
    if not prefix_states:
        return {"state": "UNAVAILABLE", "completed_closes_outside_value": 0,
                "latest_location": "UNAVAILABLE", "previous_location": None,
                "latest_outside_episode": None}
    current = prefix_states[-1]
    previous = prefix_states[-2] if len(prefix_states) > 1 else None

    def adjacent(left_index: int) -> bool:
        return (
            candle_times is None
            or (len(candle_times) == len(prefix_states)
                and candle_times[left_index + 1] - candle_times[left_index] == timedelta(minutes=30))
        )

    def stamp(index: int | None):
        if index is None or candle_times is None or len(candle_times) != len(prefix_states):
            return None
        value = candle_times[index]
        return value.isoformat() if value is not None else None

    adjacent_previous = len(prefix_states) > 1 and adjacent(len(prefix_states) - 2)
    valid_locations = {"ABOVE_DEVELOPING_VALUE", "BELOW_DEVELOPING_VALUE", "WITHIN_DEVELOPING_VALUE"}
    if current not in valid_locations:
        return {"state": "UNAVAILABLE", "completed_closes_outside_value": 0,
                "latest_location": current, "previous_location": previous,
                "latest_outside_episode": None}

    outside = current if current in {"ABOVE_DEVELOPING_VALUE", "BELOW_DEVELOPING_VALUE"} else None
    count = 0
    if outside:
        for index in range(len(prefix_states) - 1, -1, -1):
            if prefix_states[index] != outside:
                break
            if count and not adjacent(index):
                break
            count += 1

    episode_end = len(prefix_states) - 1 if outside else next(
        (i for i in range(len(prefix_states) - 1, -1, -1)
         if prefix_states[i] in {"ABOVE_DEVELOPING_VALUE", "BELOW_DEVELOPING_VALUE"}),
        None,
    )
    episode = None
    if episode_end is not None:
        episode_side = prefix_states[episode_end]
        episode_start = episode_end
        while episode_start > 0 and prefix_states[episode_start - 1] == episode_side and adjacent(episode_start - 1):
            episode_start -= 1
        episode_count = episode_end - episode_start + 1
        return_index = episode_end + 1 if episode_end + 1 < len(prefix_states) else None
        returned_inside = (
            current == "WITHIN_DEVELOPING_VALUE"
            and return_index is not None
            and prefix_states[return_index] == "WITHIN_DEVELOPING_VALUE"
            and adjacent(episode_end)
        )
        episode = {
            "side": "ABOVE" if episode_side == "ABOVE_DEVELOPING_VALUE" else "BELOW",
            "location": episode_side,
            "completed_closes": episode_count,
            "first_candle_open": stamp(episode_start),
            "last_candle_open": stamp(episode_end),
            "returned_to_value": returned_inside,
            "return_candle_open": stamp(return_index) if returned_inside else None,
        }

    if current == "WITHIN_DEVELOPING_VALUE" and adjacent_previous and previous in {
        "ABOVE_DEVELOPING_VALUE", "BELOW_DEVELOPING_VALUE"
    }:
        state = "FAILED_AUCTION_RETURN_TO_VALUE"
    elif current == "WITHIN_DEVELOPING_VALUE":
        state = "INSIDE_VALUE_BALANCED"
    elif count >= 2:
        state = "ACCEPTED_OUTSIDE_VALUE"
    else:
        state = "EXPLORING_OUTSIDE_VALUE"
    return {
        "state": state,
        "completed_closes_outside_value": count,
        "latest_location": current,
        "previous_location": previous,
        "acceptance_rule": "Acceptance requires at least two adjacent completed 30m closes outside developing value on the same side; descriptive evidence only.",
        "latest_outside_episode": episode,
    }

def location_episode_and_wick_metadata(rows: list[dict]) -> dict:
    """Add observational metadata using unchanged prefix TPO calculations.

    The latest wick is tested against the prior completed-prefix profile so the
    current candle cannot move the boundary used to classify its own interaction.
    """
    valid = [item for item in rows if valid_ohlc(item)]
    if not valid:
        return {
            "location_episode": {"state": "UNAVAILABLE", "bar_count": None, "label": "Unavailable"},
            "intrabar_boundary_wick_interaction": {"status": "UNAVAILABLE", "tags": []},
        }

    prefix_states = []
    for index, item in enumerate(valid):
        profile = build_tpo_profile(valid[:index + 1], TPO_ROW_SIZE, VALUE_AREA_PCT)
        prefix_states.append(_location_for_close(as_float(item.get("price_close")), profile))

    current_state = prefix_states[-1]
    age = 0
    if current_state != "UNAVAILABLE":
        for state in reversed(prefix_states):
            if state != current_state:
                break
            age += 1
    episode = {
        "state": current_state,
        "bar_count": age or None,
        "label": f"Bar #{age}" if age else "Unavailable",
        "basis": "CONTIGUOUS_PREFIX_LOCATION_STATE",
    }

    wick = {"status": "UNAVAILABLE", "tags": []}
    if len(valid) >= 2:
        prior_profile = build_tpo_profile(valid[:-1], TPO_ROW_SIZE, VALUE_AREA_PCT)
        if prior_profile.get("available"):
            latest = valid[-1]
            previous_close = as_float(valid[-2].get("price_close"))
            close = as_float(latest.get("price_close"))
            high = as_float(latest.get("price_high"))
            low = as_float(latest.get("price_low"))
            vah, val = float(prior_profile["vah"]), float(prior_profile["val"])
            tags = []
            if previous_close is not None and low is not None and close is not None and previous_close > vah and low <= vah and close > vah:
                tags.append("VAH_RETEST_HELD")
            if previous_close is not None and high is not None and close is not None and previous_close < val and high >= val and close < val:
                tags.append("VAL_RETEST_HELD")
            if ((high is not None and close is not None and high > vah and close <= vah)
                    or (low is not None and close is not None and low < val and close >= val)):
                tags.append("FAILED_BREAKOUT_WICK")
            wick = {
                "status": "AVAILABLE",
                "reference": "PREVIOUS_COMPLETED_PREFIX",
                "vah": vah,
                "val": val,
                "high_pierced_vah": high is not None and high > vah,
                "low_pierced_val": low is not None and low < val,
                "latest_high": high,
                "latest_low": low,
                "tags": tags,
            }
    auction_state_detail = auction_state_for_locations(prefix_states, [item["candle_time"] for item in valid])
    return {
        "location_episode": episode,
        "intrabar_boundary_wick_interaction": wick,
        "auction_state": auction_state_detail,
    }



def fetch_options_oi_walls(conn, as_of: datetime) -> dict:
    """Read front-expiry BTC OI walls from the latest fresh snapshot at/before AMT close."""
    try:
        rows=conn.execute("""
            WITH latest AS (SELECT max(snapshot_ts) AS ts FROM options_oi.btc_chain_snapshots
                WHERE snapshot_ts <= %(as_of)s AND snapshot_ts >= %(as_of)s-interval '45 minutes')
            SELECT s.snapshot_ts,s.expiry_ts,s.expiry_date,s.contract_type,s.strike_price,s.oi_btc,s.spot_price
            FROM options_oi.btc_chain_snapshots s JOIN latest l ON s.snapshot_ts=l.ts
            WHERE s.expiry_ts>s.snapshot_ts ORDER BY s.expiry_ts,s.strike_price
        """,{"as_of":as_of}).fetchall()
    except Exception:
        return {"status":"UNAVAILABLE","reason":"OPTIONS_OI_READ_FAILED","snapshot_ts":None,"call_wall":None,"put_wall":None}
    if not rows:
        return {"status":"UNAVAILABLE","reason":"NO_FRESH_OPTIONS_SNAPSHOT_AS_OF_AMT_CLOSE","snapshot_ts":None,"call_wall":None,"put_wall":None}
    snap=rows[0].get("snapshot_ts")
    expiries=sorted({r["expiry_ts"] for r in rows if r.get("expiry_ts") is not None and r["expiry_ts"]>snap})
    if not expiries:return {"status":"UNAVAILABLE","reason":"NO_ACTIVE_EXPIRY","snapshot_ts":snap,"call_wall":None,"put_wall":None}
    expiry=expiries[0]; selected=[r for r in rows if r.get("expiry_ts")==expiry]
    spots=[float(r["spot_price"]) for r in selected if finite_number(r.get("spot_price"),positive=True)]
    spot=spots[0] if spots else None
    strikes=sorted({float(r["strike_price"]) for r in selected if finite_number(r.get("strike_price"),positive=True)})
    if spot is not None and strikes:
        atm=min(range(len(strikes)),key=lambda i:(abs(strikes[i]-spot),strikes[i]))
        strikes=strikes[max(0,atm-18):atm+19]
    allowed=set(strikes); totals={"CALL":{},"PUT":{}}
    for r in selected:
        side={"call_options":"CALL","put_options":"PUT"}.get(r.get("contract_type"))
        if side is None or not finite_number(r.get("strike_price"),positive=True):continue
        strike=float(r["strike_price"]); oi=r.get("oi_btc")
        if strike in allowed and finite_number(oi,nonnegative=True):totals[side][strike]=totals[side].get(strike,0.0)+float(oi)
    def wall(side):
        values=totals[side]
        if not values:return None
        strike=min(values,key=lambda k:(-values[k],k))
        return {"strike":strike,"oi_btc":values[strike]}
    return {"status":"AVAILABLE" if spot is not None and strikes else "PARTIAL",
        "reason":None if spot is not None and strikes else "SPOT_OR_STRIKE_WINDOW_UNAVAILABLE",
        "snapshot_ts":snap,"expiry_ts":expiry,
        "expiry_date":next((r.get("expiry_date") for r in selected if r.get("expiry_date")),None),
        "spot_price":spot,"window_scope":"FRONT_EXPIRY_ATM_PLUS_MINUS_18",
        "strike_count":len(strikes),"call_wall":wall("CALL"),"put_wall":wall("PUT")}


def build_conditional_scenarios(session: dict, previous: dict, options_walls: dict,
                                data_quality: dict, freshness: str) -> list[dict]:
    """Deterministic conditional research cards. No orders, probabilities, or execution."""
    profile=session.get("developing_profile") or {}; wick=session.get("intrabar_boundary_wick_interaction") or {}
    episode=session.get("location_episode") or {}; close=as_float(session.get("last_close"))
    vah=as_float(profile.get("vah")); val=as_float(profile.get("val")); poc=as_float((profile.get("poc") or {}).get("low"))
    wick_vah=as_float(wick.get("vah")); wick_val=as_float(wick.get("val"))
    high=as_float(wick.get("latest_high")); low=as_float(wick.get("latest_low"))
    oi_open=session.get("oi_observation_end"); oi_time=oi_open+timedelta(minutes=30) if isinstance(oi_open,datetime) else None
    seq=data_quality.get("auction_sequence") or {}
    price_quality=data_quality.get("price_ohlc_quality",seq.get("price_ohlc_quality","PASS"))
    blocked=(not session.get("available") or close is None or not profile.get("available") or vah is None or val is None or poc is None
             or seq.get("sequence_complete") is False or price_quality!="PASS" or freshness=="DATA_DELAYED")
    provenance=[
      {"layer":"Price / AMT","timestamp":session.get("last_candle_close_time"),"status":"AVAILABLE" if session.get("last_candle_close_time") and not blocked else "UNAVAILABLE",
       "detail":f"Phase1B profile method {profile.get('method')}; prototype only, not canonical AMT V1.7 parity. Close {close}; location {session.get('price_location')}; VAH {vah}; POC {poc}; VAL {val}; episode {episode.get('label','Unavailable')}"},
      {"layer":"Futures OI","timestamp":oi_time,"status":"AVAILABLE" if session.get("oi_last_close") is not None else "UNAVAILABLE",
       "detail":f"Matched OI change from auction open {session.get('oi_change_pct_from_open')}%; descriptive context only"},
      {"layer":"Options OI Walls","timestamp":options_walls.get("snapshot_ts"),"status":options_walls.get("status","UNAVAILABLE"),
       "detail":f"Front expiry {options_walls.get('expiry_date')}; call wall {options_walls.get('call_wall')}; put wall {options_walls.get('put_wall')}; unsigned concentration reference only"}]
    hi_fail=high is not None and wick_vah is not None and close is not None and high>wick_vah and close<=wick_vah
    lo_fail=low is not None and wick_val is not None and close is not None and low<wick_val and close>=wick_val
    direction="SHORT" if hi_fail and not lo_fail else "LONG" if lo_fail and not hi_fail else None
    boundary=wick_vah if direction=="SHORT" else wick_val if direction=="LONG" else None
    stop=high if direction=="SHORT" else low if direction=="LONG" else None
    edge=bool(not blocked and "FAILED_BREAKOUT_WICK" in set(wick.get("tags") or []) and direction and boundary is not None and stop is not None)
    state=episode.get("state"); age=episode.get("bar_count")
    accepted="LONG" if state=="ABOVE_DEVELOPING_VALUE" else "SHORT" if state=="BELOW_DEVELOPING_VALUE" else None
    accepted_boundary=vah if accepted=="LONG" else val if accepted=="SHORT" else None
    prior_target=as_float(previous.get("session_high")) if accepted=="LONG" else as_float(previous.get("session_low")) if accepted=="SHORT" else None
    target_ok=bool(accepted and prior_target is not None and close is not None and (prior_target>close if accepted=="LONG" else prior_target<close))
    acceptance=bool(not blocked and accepted and isinstance(age,int) and age>=2 and accepted_boundary is not None)
    conflict=edge and acceptance
    if conflict:edge=acceptance=False
    return [
      {"id":"EDGE_FADE","title":"EDGE FADE","status":"CONFLICTED" if conflict else "CONDITIONAL" if edge else "NOT_MET",
       "direction":direction or "UNRESOLVED",
       "trigger":f"Latest completed 30m bar pierced {'VAH' if direction=='SHORT' else 'VAL'} and closed back at/inside it; FAILED_BREAKOUT_WICK is present." if edge else "Requires one unambiguous failed breakout wick at prior-prefix VAH or VAL.",
       "entry_reference":f"{'VAH' if direction=='SHORT' else 'VAL'} {boundary}; reference only, wait for a separately observed retest" if boundary is not None else "Unavailable · no unambiguous boundary reference",
       "hard_stop_invalidation":f"{stop} · invalidate beyond the failed-wick extreme" if stop is not None else "Unavailable · trigger not met",
       "target":f"Developing POC {poc}" if edge else "Unavailable · trigger not met",
       "grading":{"direction":direction or "NONE","entry_reference_price":boundary if edge else None,"invalidation_price":stop if edge else None,"target_price":poc if edge else None,"invalidation_mode":"WICK"},
       "evidence_provenance":provenance,
       "qualification":"Uses provisional Phase1B prototype TPO, not certified canonical AMT V1.7 parity. Conditional research only; no order, execution, probability, or expected-return claim."},
      {"id":"SUSTAINED_ACCEPTANCE","title":"SUSTAINED ACCEPTANCE","status":"CONFLICTED" if conflict else "CONDITIONAL" if acceptance else "NOT_MET",
       "direction":accepted or "UNRESOLVED",
       "trigger":f"{age} consecutive prefix-location bars {state}; completed close {close} remains outside developing value." if acceptance else "Requires at least two consecutive prefix-location bars above or below developing value.",
       "entry_reference":f"{'VAH' if accepted=='LONG' else 'VAL'} {accepted_boundary}; boundary reference only, not a market order" if accepted_boundary is not None else "Unavailable · sustained acceptance not established",
       "hard_stop_invalidation":f"{accepted_boundary} · completed 30m close back through this boundary invalidates acceptance" if acceptance else "Unavailable · sustained acceptance not established",
       "target":f"Prior-session {'high' if accepted=='LONG' else 'low'} {prior_target}" if acceptance and target_ok else "Unavailable · no untested prior-session reference beyond latest close",
       "grading":{"direction":accepted or "NONE","entry_reference_price":accepted_boundary if acceptance else None,"invalidation_price":accepted_boundary if acceptance else None,"target_price":prior_target if acceptance and target_ok else None,"invalidation_mode":"CLOSE_CROSS"},
       "evidence_provenance":provenance,"qualification":"Uses provisional Phase1B prototype TPO, not certified canonical AMT V1.7 parity. Episode age and prior-session extreme are references, not a forecast."},
      {"id":"STAND_ASIDE","title":"STAND ASIDE","status":"ACTIVE_DEFAULT" if blocked or (not edge and not acceptance) or conflict else "NOT_PRIMARY",
       "direction":"NONE",
       "trigger":"Default while price/AMT quality is incomplete or stale, evidence is ambiguous, or neither conditional scenario is established." if blocked or (not edge and not acceptance) or conflict else "Retain as fallback if the qualified scenario conditions fail.",
       "entry_reference":"None · no entry reference","hard_stop_invalidation":"None · no position or stop is defined","target":"None · no target is defined",
       "grading":{"direction":"NONE","entry_reference_price":None,"invalidation_price":None,"target_price":None,"invalidation_mode":"NONE"},
       "evidence_provenance":provenance,"qualification":"No trade is proposed. Phase1B prototype TPO is not certified canonical AMT V1.7 parity; Futures OI and options OI walls are descriptive, never standalone directional triggers."}]

def summarize_session(rows: list[dict]) -> dict:
    if not rows:
        return {"available": False, "reason": "NO_COMPLETED_CANDLES"}

    valid = [r for r in rows if valid_ohlc(r)]
    if not valid:
        return {"available": False, "reason": "NO_VALID_PRICE_CANDLES"}

    first = valid[0]
    last = valid[-1]
    session_high = max(float(r["price_high"]) for r in valid if r["price_high"] is not None)
    session_low = min(float(r["price_low"]) for r in valid if r["price_low"] is not None)
    start_price = as_float(first["price_open"])
    last_price = as_float(last["price_close"])
    price_change_pct = (
        ((last_price / start_price) - 1.0) * 100.0
        if start_price not in (None, 0) and last_price is not None
        else None
    )

    matched_oi = [
        r for r in valid
        if r.get("oi_id") is not None
        and valid_oi_ohlc(r)
    ]
    oi_first = as_float(matched_oi[0]["oi_open"]) if matched_oi else None
    oi_last = as_float(matched_oi[-1]["oi_close"]) if matched_oi else None
    oi_change_pct = (
        ((oi_last / oi_first) - 1.0) * 100.0
        if oi_first not in (None, 0) and oi_last is not None
        else None
    )

    latest_volume = (
        as_float(last["price_volume"])
        if finite_number(last.get("price_volume"), nonnegative=True) else None
    )
    prior_volumes = [
        as_float(r["price_volume"])
        for r in valid[-21:-1]
        if finite_number(r.get("price_volume"), nonnegative=True)
    ]
    avg_prior_volume = (
        sum(prior_volumes) / len(prior_volumes) if prior_volumes else None
    )
    volume_multiple = (
        latest_volume / avg_prior_volume
        if latest_volume is not None and avg_prior_volume not in (None, 0)
        else None
    )

    profile = build_tpo_profile(valid, TPO_ROW_SIZE, VALUE_AREA_PCT)
    location = "UNAVAILABLE"
    if profile["available"] and last_price is not None:
        if last_price > profile["vah"]:
            location = "ABOVE_DEVELOPING_VALUE"
        elif last_price < profile["val"]:
            location = "BELOW_DEVELOPING_VALUE"
        else:
            location = "WITHIN_DEVELOPING_VALUE"

    observational_metadata = location_episode_and_wick_metadata(valid)

    return {
        "available": True,
        "completed_bars": len(valid),
        **observational_metadata,
        "first_candle_open": first["candle_time"],
        "last_candle_open": last["candle_time"],
        "last_candle_close_time": last["candle_time"] + timedelta(minutes=30),
        "session_open": start_price,
        "last_close": last_price,
        "session_high": session_high,
        "session_low": session_low,
        "price_change_pct_from_open": price_change_pct,
        "oi_open": oi_first,
        "oi_last_close": oi_last,
        "oi_change_pct_from_open": oi_change_pct,
        "oi_observation_start": matched_oi[0]["candle_time"] if matched_oi else None,
        "oi_observation_end": matched_oi[-1]["candle_time"] if matched_oi else None,
        "latest_volume": latest_volume,
        "prior_20_bar_average_volume": avg_prior_volume,
        "latest_volume_multiple": volume_multiple,
        "developing_profile": profile,
        "price_location": location,
    }


def build_narrative(session: dict, data_quality: dict, provisional: list[dict]) -> str:
    if not session.get("available"):
        return (
            "The observer does not yet have enough completed candles to interpret "
            "the active auction. It will continue collecting finalized 30-minute bars."
        )

    parts = []
    parts.append(
        f"BTCUSD has {session['completed_bars']} completed 30-minute candles "
        f"in the active auction. The session range is {session['session_low']:,.2f} "
        f"to {session['session_high']:,.2f}, and the latest close is "
        f"{session['last_close']:,.2f}."
    )
    change = session.get("price_change_pct_from_open")
    if change is not None:
        parts.append(f"Price is {change:+.2f}% from the auction open.")

    auction = session.get("auction_state") or {}
    auction_state = auction.get("state", "UNAVAILABLE")
    latest_location = auction.get("latest_location", session.get("price_location", "UNAVAILABLE"))
    if latest_location == "WITHIN_DEVELOPING_VALUE" and auction_state == "FAILED_AUCTION_RETURN_TO_VALUE":
        parts.append(
            "Current auction state: failed auction attempt returned inside developing value. "
            "The latest completed close is back between the developing VAL and VAH after "
            "the immediately preceding close was outside."
        )
    elif latest_location == "WITHIN_DEVELOPING_VALUE":
        parts.append(
            "Current auction state: inside developing value. The latest completed close "
            "is between the developing VAL and VAH, so the current location is balanced; "
            "this does not describe the sequence of earlier candles."
        )
    elif latest_location in {"ABOVE_DEVELOPING_VALUE", "BELOW_DEVELOPING_VALUE"}:
        side = "above" if latest_location == "ABOVE_DEVELOPING_VALUE" else "below"
        closes = int(auction.get("completed_closes_outside_value") or 0)
        if auction_state == "ACCEPTED_OUTSIDE_VALUE":
            parts.append(
                f"Current auction state: accepted {side} developing value. "
                f"{closes} adjacent completed 30-minute closes are outside value on the same side. "
                "Acceptance is descriptive evidence, not a directional prediction."
            )
        else:
            parts.append(
                f"Current auction state: exploring {side} developing value. "
                f"Only {closes} consecutive completed close(s) are outside value; "
                "the two-close acceptance condition has not been met."
            )
    else:
        parts.append(f"Current auction state: {auction_state}.")

    episode = auction.get("latest_outside_episode") or {}
    if episode.get("returned_to_value"):
        side = "below" if episode.get("side") == "BELOW" else "above"
        count = int(episode.get("completed_closes") or 0)
        parts.append(
            f"Earlier in this auction, {count} consecutive completed close(s) were {side} "
            f"developing value, from {episode.get('first_candle_open') or 'an earlier candle'} "
            f"through {episode.get('last_candle_open') or 'a later candle'}. Price then returned "
            f"inside value on {episode.get('return_candle_open') or 'the following completed candle'}. "
            "This is a historical location event; it does not replace the latest inside-value state."
        )
    elif episode and episode.get("completed_closes"):
        parts.append(
            f"The latest outside-value run contains {episode['completed_closes']} "
            f"completed close(s) on the {str(episode.get('side', '')).lower()} side."
        )

    structure = session.get("market_structure") or {}
    structure_label = structure.get("condition_label", "Unavailable")
    parts.append(
        "Market structure is a separate observation: it compares confirmed swing highs "
        "and lows over time, while auction location compares the latest close with "
        "developing value. Price can therefore be inside value while confirmed swings "
        f"remain {structure_label.lower()}."
    )
    parts.append(
        str(structure.get("last_change", "No confirmed structural change description available"))
        + " " + str(structure.get("next_observation", ""))
    )

    oi_change = session.get("oi_change_pct_from_open")
    if oi_change is None:
        parts.append("Matched futures OI context is incomplete.")
    else:
        parts.append(
            f"Matched futures OI is {oi_change:+.2f}% from its first available "
            "auction observation; this describes participation change and does "
            "not identify trader direction."
        )
    vol_multiple = session.get("latest_volume_multiple")
    if vol_multiple is not None:
        parts.append(
            f"Latest candle volume is {vol_multiple:.2f} times the average "
            "of the preceding available 20 candles."
        )
    profile = session.get("developing_profile", {})
    if profile.get("available"):
        parts.append(
            f"The prototype developing TPO reference is POC "
            f"{profile['poc']['low']:,.0f}–{profile['poc']['high']:,.0f}, "
            f"VAH {profile['vah']:,.0f}, VAL {profile['val']:,.0f}. "
            "This profile method is provisional and has not yet been certified "
            "for parity with the existing AMT implementation."
        )

    if (
        data_quality["oi_missing_rows"]
        or data_quality["price_non_30m_steps"]
        or data_quality["oi_non_30m_steps"]
        or data_quality["null_price_ohlc_rows"]
        or data_quality["invalid_price_ohlc_rows"]
        or data_quality.get("invalid_price_numeric_rows", 0)
        or data_quality["null_oi_ohlc_rows"]
        or data_quality["invalid_oi_ohlc_rows"]
        or data_quality.get("invalid_oi_numeric_rows", 0)
        or data_quality.get("invalid_volume_rows", 0)
        or data_quality.get("duplicate_candle_timestamps", 0)
        or not data_quality.get("auction_sequence", {}).get("sequence_complete", True)
        or data_quality.get("auction_sequence", {}).get("price_ohlc_quality", "PASS") != "PASS"
    ):
        parts.append("Data-quality warning: OI alignment, OHLC validity, or candle continuity requires review.")
    if data_quality.get("freshness") == "DATA_DELAYED":
        parts.append(
            "FEED WARNING: the latest finalized candle is behind the expected "
            "30-minute close. This report is stale and must not be treated as a fresh update."
        )
    if provisional:
        parts.append(
            f"{len(provisional)} provisional source row(s) exist. They are excluded "
            "from the narrative until finalized."
        )
    parts.append(
        "Interpretation remains observational: no strategy signal, entry, "
        "stop-loss or trade instruction is generated by this continuous observer."
    )
    return " ".join(parts)

def fetch_production_comparisons(conn) -> dict:
    """Read-only references. Their states are retained without forcing shared semantics."""
    result: dict[str, Any] = {}
    result["v17_latest_btc_profile"] = conn.execute(
        """
        SELECT session_date, method_version, profile_status, is_complete,
               last_candle_open, calculated_at, poc_lower, poc_upper,
               vah_lower, vah_upper, val_lower, val_upper
        FROM amt_engine_v17.session_profiles
        WHERE symbol = 'BTCUSD'
        ORDER BY session_date DESC, calculated_at DESC
        LIMIT 1
        """
    ).fetchone()

    result["v20_btc_state"] = conn.execute(
        """
        SELECT symbol, strategy_version, last_processed_candle_open,
               updated_at, mode, real_capital_usd
        FROM amt_engine_v20.shadow_state
        WHERE symbol = 'BTCUSD'
        LIMIT 1
        """
    ).fetchone()
    return result


def mentor_state_for(session: dict) -> str:
    if not session.get("available"):
        return "NO_COMPLETED_AUCTION_DATA"
    auction = (session.get("auction_state") or {}).get("state")
    if auction:
        return auction
    return "AUCTION_STATE_UNAVAILABLE"


def load_previous_market_structure_state() -> dict | None:
    """Read the latest immutable observer snapshot; never mutates the ledger."""
    with ledger_connection(os.environ["AIE_LEDGER_DATABASE_URL"]) as conn:
        row = conn.execute(
            """
            SELECT evidence->'auction'->'current'->'market_structure' AS market_structure
            FROM auction_intelligence.reports
            WHERE symbol=%s AND observer_version=%s
              AND evidence->'auction'->'current'->'market_structure' IS NOT NULL
            ORDER BY candle_close DESC
            LIMIT 1
            """,
            (SYMBOL, OBSERVER_VERSION),
        ).fetchone()
    return row.get("market_structure") if row else None


def json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def fingerprint_inputs(rows: list[dict]) -> str:
    stable_rows = []
    for row in rows:
        stable_rows.append({
            key: json_safe(value)
            for key, value in row.items()
        })
    stable_rows = stable_candle_fingerprint_rows(stable_rows)
    canonical = json.dumps(stable_rows, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def persist_report(report: dict, rows: list[dict]) -> dict:
    """Insert the report and reference comparisons atomically; never duplicate a candle."""
    current = report["auction"]["current"]
    if not current.get("available"):
        return {"written": False, "reason": "NO_CURRENT_AUCTION_CANDLE"}

    candle_open = current["last_candle_open"]
    candle_close = current["last_candle_close_time"]
    auction_start = report["auction"]["start_utc"]
    source_cutoff = candle_close
    fingerprint = fingerprint_inputs(rows)

    evidence = {
        "source": report["source"],
        "auction": report["auction"],
        "production_comparisons": report["production_comparisons"],
        "provisional_rows_excluded": report["provisional_rows_excluded"],
    }

    with ledger_connection(os.environ["AIE_LEDGER_DATABASE_URL"]) as conn:
        identity = conn.execute("""
            SELECT
                current_user,
                session_user,
                current_database(),
                current_schema(),
                current_setting('application_name') AS application_name,
                has_schema_privilege(
                    current_user,
                    'auction_intelligence',
                    'USAGE'
                ) AS can_use_schema,
                has_table_privilege(
                    current_user,
                    'auction_intelligence.reports',
                    'INSERT'
                ) AS can_insert_reports,
                has_table_privilege(
                    current_user,
                    'auction_intelligence.disagreements',
                    'INSERT'
                ) AS can_insert_disagreements,
                has_table_privilege(
                    current_user,
                    'auction_intelligence.disagreements',
                    'SELECT'
                ) AS can_select_disagreements
        """).fetchone()

        print(f"AIE_LEDGER_CONNECTION_DIAGNOSTIC: {identity}")

        with conn.transaction():
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (report["symbol"], f"{report['observer_version']}:{candle_open.isoformat()}"),
            )
            existing_candle = conn.execute(
                """
                SELECT report_id
                FROM auction_intelligence.reports
                WHERE symbol=%s AND candle_open=%s AND observer_version=%s
                ORDER BY generated_at ASC
                LIMIT 1
                """,
                (report["symbol"], candle_open, report["observer_version"]),
            ).fetchone()
            if existing_candle:
                return {
                    "written": False,
                    "report_id": existing_candle["report_id"],
                    "duplicate": True,
                    "reason": "FIRST_WRITE_PER_CANDLE_IMMUTABLE",
                    "input_fingerprint": fingerprint,
                }
            inserted = conn.execute(
                """
                INSERT INTO auction_intelligence.reports (
                    symbol, auction_start, candle_open, candle_close, generated_at,
                    observer_version, input_fingerprint, source_branch_id,
                    source_cutoff, mentor_state, narrative, evidence,
                    hypotheses, data_quality
                )
                VALUES (
                    %(symbol)s, %(auction_start)s, %(candle_open)s, %(candle_close)s,
                    %(generated_at)s, %(observer_version)s, %(input_fingerprint)s,
                    %(source_branch_id)s, %(source_cutoff)s, %(mentor_state)s,
                    %(narrative)s, %(evidence)s::jsonb, %(hypotheses)s::jsonb,
                    %(data_quality)s::jsonb
                )
                ON CONFLICT (symbol, candle_open, observer_version, input_fingerprint)
                DO NOTHING
                RETURNING report_id
                """,
                {
                    "symbol": report["symbol"],
                    "auction_start": auction_start,
                    "candle_open": candle_open,
                    "candle_close": candle_close,
                    "generated_at": report["generated_at"],
                    "observer_version": report["observer_version"],
                    "input_fingerprint": fingerprint,
                    "source_branch_id": SOURCE_BRANCH,
                    "source_cutoff": source_cutoff,
                    "mentor_state": report["mentor_state"],
                    "narrative": report["narrative"],
                    "evidence": json.dumps(json_safe(evidence), separators=(",", ":")),
                    "hypotheses": json.dumps(report.get("hypotheses", [])),
                    "data_quality": json.dumps(json_safe(report["data_quality"])),
                },
            ).fetchone()

            if inserted:
                report_id = inserted["report_id"]
                is_new = True
            else:
                existing = conn.execute(
                    """
                    SELECT report_id
                    FROM auction_intelligence.reports
                    WHERE symbol=%s AND candle_open=%s
                      AND observer_version=%s AND input_fingerprint=%s
                    """,
                    (report["symbol"], candle_open, report["observer_version"], fingerprint),
                ).fetchone()
                report_id = existing["report_id"] if existing else None
                is_new = False

            # Persist immutable cards independently and idempotently. Also backfills cards for an
            # already-present report on the next observer pass without mutating that report.
            # Phase A-C code may be deployed before Phase D applies the additive columns;
            # retain the legacy insert until both columns exist, without failing the observer.
            episode_columns_ready = conn.execute("""
                SELECT count(*) = 2 AS ready
                FROM information_schema.columns
                WHERE table_schema='auction_intelligence'
                  AND table_name='scenario_cards'
                  AND column_name IN ('episode_key','episode_started_at')
            """).fetchone()["ready"]
            for card in (current.get("conditional_scenarios") or []):
                # Episode identity is derived from the first candle in the current
                # contiguous prefix-location run. Existing/historical rows are never
                # backfilled: INSERT-only semantics leave their new columns NULL.
                episode = current.get("location_episode") or {}
                direction = str(card.get("direction") or "").upper()
                episode_key = None
                episode_started_at = None
                episode_age = episode.get("bar_count")
                last_open = current.get("last_candle_open")
                if (report["symbol"] == "BTCUSD" and direction in {"LONG", "SHORT"}
                        and isinstance(last_open, datetime)
                        and isinstance(episode_age, int) and episode_age > 0):
                    episode_started_at = last_open - timedelta(minutes=30 * (episode_age - 1))
                    episode_identity = derive_episode_identity(
                        symbol=report["symbol"], scenario_key=card.get("id"),
                        direction=direction, episode_started_at=episode_started_at,
                    )
                    episode_key = episode_identity["episode_key"]
                    episode_started_at = episode_started_at.astimezone(timezone.utc)
                if episode_columns_ready:
                    conn.execute(
                        """INSERT INTO auction_intelligence.scenario_cards
                             (report_id,scenario_key,card_payload,episode_key,episode_started_at)
                           VALUES (%s,%s,%s::jsonb,%s,%s)
                           ON CONFLICT (report_id,scenario_key) DO NOTHING""",
                        (report_id,card.get("id"),json.dumps(json_safe(card),separators=(",",":")),
                         episode_key,episode_started_at),
                    )
                else:
                    conn.execute(
                        """INSERT INTO auction_intelligence.scenario_cards (report_id,scenario_key,card_payload)
                           VALUES (%s,%s,%s::jsonb)
                           ON CONFLICT (report_id,scenario_key) DO NOTHING""",
                        (report_id,card.get("id"),json.dumps(json_safe(card),separators=(",",":"))),
                    )

            # V1.7 profile status and V2.0 mode are not yet semantically equivalent
            # to the mentor's independent auction-location state. Preserve them as
            # UNAVAILABLE comparisons until an explicit mapping is validated.
            references = report.get("production_comparisons", {}).get("references", {})
            comparison_specs = [
                ("AMT_ENGINE_V1_7", references.get("v17_latest_btc_profile")),
                ("SHADOW_PLAYBOOK_V2_0", references.get("v20_btc_state")),
            ]
            for engine_name, ref in comparison_specs:
                ref = json_safe(ref) if ref else None
                ref_as_of = None
                ref_state = None
                if engine_name == "AMT_ENGINE_V1_7" and ref:
                    ref_as_of = ref.get("last_candle_open") or ref.get("calculated_at")
                    ref_state = ref.get("profile_status")
                elif engine_name == "SHADOW_PLAYBOOK_V2_0" and ref:
                    ref_as_of = ref.get("last_processed_candle_open") or ref.get("updated_at")
                    ref_state = ref.get("mode")

                conn.execute(
                    """
                    INSERT INTO auction_intelligence.disagreements (
                        report_id, reference_engine, reference_as_of,
                        reference_state, mentor_state, comparison_status,
                        explanation, reference_payload
                    )
                    VALUES (%s,%s,%s,%s,%s,'UNAVAILABLE',%s,%s::jsonb)
                    ON CONFLICT (report_id, reference_engine) DO NOTHING
                    """,
                    (
                        report_id, engine_name, ref_as_of, ref_state,
                        report["mentor_state"],
                        "Reference retained for side-by-side review. No validated shared "
                        "state taxonomy exists yet, so agreement/disagreement is not "
                        "asserted automatically.",
                        json.dumps(ref or {}),
                    ),
                )

    return {
        "written": is_new,
        "report_id": report_id,
        "duplicate": not is_new,
        "input_fingerprint": fingerprint,
    }


def main() -> None:
    now_utc = datetime.now(timezone.utc)
    auction_start, auction_end = auction_window(now_utc)

    source_dsn = os.environ["V17_SOURCE_READONLY_DATABASE_URL"]
    with read_only_connection(source_dsn, allowed_hosts=SOURCE_ALLOWED_HOSTS,
                              expected_role="amt_dashboard_ro") as conn:
        rows, provisional = fetch_source_data(conn, now_utc)
        options_walls = fetch_options_oi_walls(
            conn, rows[-1]["candle_time"] + timedelta(minutes=30) if rows else now_utc
        )

    quality = validate_rows(rows)
    current_rows = [r for r in rows if auction_start <= r["candle_time"] < auction_end]
    previous_start = auction_start - timedelta(days=1)
    previous_rows = [r for r in rows if previous_start <= r["candle_time"] < auction_start]

    current_summary = summarize_session(current_rows)
    previous_summary = summarize_session(previous_rows)
    prior_structure_state = load_previous_market_structure_state()
    structure_rows = [
        {
            "candle_time": row.get("candle_time"),
            "price_high": row.get("price_high"),
            "price_low": row.get("price_low"),
            "price_close": row.get("price_close"),
        }
        for row in rows if valid_ohlc(row)
    ]
    current_summary["market_structure"] = advance_market_structure(
        structure_rows, previous_state=prior_structure_state
    )

    comparisons: dict[str, Any] = {"status": "NOT_CONFIGURED"}
    production_dsn = os.getenv("V17_PROD_TARGET_READONLY_DATABASE_URL")
    if production_dsn:
        try:
            with read_only_connection(production_dsn, allowed_hosts=PRODUCTION_ALLOWED_HOSTS,
                                      expected_role="amt_dashboard_ro") as conn:
                comparisons = {
                    "status": "READ_ONLY",
                    "references": fetch_production_comparisons(conn),
                }
        except Exception as exc:
            comparisons = {"status": "UNAVAILABLE", "reason": str(exc)}

    latest_close_time = (
        current_summary.get("last_candle_close_time")
        if current_summary.get("available") else None
    )
    expected_close = now_utc.replace(
        minute=(now_utc.minute // 30) * 30, second=0, microsecond=0
    )
    freshness = (
        "CURRENT"
        if latest_close_time is not None and latest_close_time >= expected_close
        else "DATA_DELAYED"
    )
    auction_sequence = auction_sequence_accounting(
        current_rows, auction_start, expected_close
    )
    current_price_quality = validate_rows(current_rows)["price_ohlc_quality"]
    auction_sequence["price_ohlc_quality"] = current_price_quality
    quality["auction_sequence"] = auction_sequence
    quality["latest_candle_freshness"] = freshness

    mentor_state = mentor_state_for(current_summary)
    if not auction_ready_for_state(auction_sequence, current_price_quality):
        mentor_state = "AUCTION_DATA_INCOMPLETE"
    elif freshness == "DATA_DELAYED":
        mentor_state = "DATA_DELAYED"

    # Directional LONG/SHORT scenario cards are intentionally disabled in the
    # continuous observer. Auction state and structure are independent descriptions.
    current_summary["conditional_scenarios"] = []

    report = {
        "observer_version": OBSERVER_VERSION,
        "symbol": SYMBOL,
        "resolution": RESOLUTION,
        "generated_at": now_utc,
        "source": {
            "branch_id": SOURCE_BRANCH,
            "table": "research.delta_candles",
            "price_symbol": PRICE_SYMBOL,
            "oi_symbol": OI_SYMBOL,
            "finalized_rows_only": True,
            "lookback_requested": LOOKBACK_BARS,
        },
        "auction": {
            "start_utc": auction_start,
            "end_utc": auction_end,
            "timezone": "Asia/Kolkata",
            "reset_local": "05:30",
            "current": current_summary,
            "previous_reference": previous_summary,
        },
        "data_quality": {**quality, "freshness": freshness},
        "provisional_rows_excluded": provisional,
        "production_comparisons": comparisons,
        "mentor_state": mentor_state,
        "report_status": (
            "DATA_QUALITY_INCOMPLETE" if not auction_ready_for_state(auction_sequence, current_price_quality)
            else ("STALE_SOURCE" if freshness == "DATA_DELAYED" else "CURRENT")
        ),
        "narrative": build_narrative(
            current_summary, {**quality, "freshness": freshness}, provisional
        ),
        "hypotheses": [],
        "trade_instruction": None,
        "ledger_write_performed": False,
    }

    # A stale source feed is recorded transparently if a finalized candle exists.
    # If there is no completed candle in this auction yet, no fabricated report is inserted.
    if not current_summary.get("available"):
        report["ledger_write"] = {
            "written": False,
            "reason": "NO_CURRENT_AUCTION_CANDLE",
        }
    else:
        # Fail closed: a scheduled production invocation must never silently skip persistence.
        ledger_dsn = os.environ["AIE_LEDGER_DATABASE_URL"]
        report["ledger_write"] = persist_report(report, rows)
        report["ledger_write_performed"] = bool(report["ledger_write"].get("written"))

    print(json.dumps(report, indent=2, default=json_default))


if __name__ == "__main__":
    main()
