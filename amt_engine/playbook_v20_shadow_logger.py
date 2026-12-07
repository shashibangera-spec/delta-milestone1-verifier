"""SHADOW_V2_0 persistence contract with Playbook v2.1 logic; shadow-only logger."""
from __future__ import annotations

import json
import os
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlparse

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from amt_engine.playbook_v20 import (
    build_btc_candidate_b_plus_signal,
    build_tpo_profile,
    classify_subsession,
    classify_value_step,
    deterministic_trade_key,
    evaluate_exit,
    fee_r,
    interpolate_25d,
    risk_reversal_25d,
    slope_context,
    wilder_atr,
)
from amt_engine.v17_writer import validate_target_environment, verify_database_identity

PROJECT_ID = "old-surf-34279165"
DATABASE = "amt_research"
SOURCE_BRANCH = "br-lingering-grass-ao07mgrx"
TARGET_BRANCH = "br-snowy-water-aog0ilqw"
STRATEGY_VERSION = "SHADOW_V2_0"
# Railway SOURCE_DATABASE_URL may use either Neon endpoint form. Both resolve
# to the same approved source branch; no other branch hostname is accepted.
SOURCE_HOSTS = frozenset({
    "ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech",
    "ep-sparkling-queen-aoqgp0mw-pooler.c-2.ap-southeast-1.aws.neon.tech",
})
TARGET_HOST = "ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech"
BAR = timedelta(minutes=30)
MAX_OPTION_AGE = timedelta(minutes=45)
MIN_OPTION_BASELINE_AGE = timedelta(minutes=20)


class ShadowLoggerError(RuntimeError):
    pass


def _aware(value):
    if value is None:
        return None
    if value.tzinfo is None:
        raise ShadowLoggerError("Database timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _validate_readonly_url(url, expected_hosts, label):
    """Validate endpoint syntax and the exact allowlisted Neon branch hostname."""
    allowed_hosts = {expected_hosts} if isinstance(expected_hosts, str) else set(expected_hosts)
    parsed = urlparse(url or "")
    if parsed.scheme not in ("postgres", "postgresql") or parsed.hostname not in allowed_hosts:
        raise ShadowLoggerError(f"{label} URL is not pinned to the approved Neon branch")
    if parsed.path.lstrip("/") != DATABASE:
        raise ShadowLoggerError(f"{label} database must be {DATABASE}")
    return parsed


def _connect_readonly(url, expected_hosts, expected_role, label):
    _validate_readonly_url(url, expected_hosts, label)
    conn = psycopg.connect(url, sslmode="require", connect_timeout=20, row_factory=dict_row)
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SELECT current_database() AS db,current_user AS usr,session_user AS sess")
            identity = cur.fetchone()
        if identity != {"db": DATABASE, "usr": expected_role, "sess": expected_role}:
            raise ShadowLoggerError(f"{label} role/database identity mismatch")
        return conn
    except Exception:
        conn.close()
        raise


def _connect_writer():
    env = dict(os.environ)
    validate_target_environment(env)
    parsed = urlparse(env["DATABASE_URL"])
    if parsed.hostname != TARGET_HOST:
        raise ShadowLoggerError("V2 writer URL is not the approved Playbook production branch")
    conn = psycopg.connect(env["DATABASE_URL"], sslmode="require", connect_timeout=20,
                           row_factory=dict_row)
    try:
        identity = verify_database_identity(conn)
        if identity.get("branch_id") != TARGET_BRANCH:
            raise ShadowLoggerError("V2 writer connected to an unexpected target branch")
        return conn
    except Exception:
        conn.close()
        raise


def _load_prices(conn, symbol, now):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT candle_time,open_value,high_value,low_value,close_value
               FROM research.delta_candles
               WHERE source='delta_india' AND series_type='PRICE' AND resolution='30m'
                 AND symbol=%s AND candle_time >= %s
                 AND candle_time + interval '30 minutes' <= %s
               ORDER BY candle_time""",
            (symbol, now - timedelta(days=10), now),
        )
        rows = cur.fetchall()
    return [{
        "time": _aware(r["candle_time"]), "open": float(r["open_value"]),
        "high": float(r["high_value"]), "low": float(r["low_value"]),
        "close": float(r["close_value"]),
    } for r in rows]


def _load_oi(conn, symbol, now):
    oi_symbol = "OI:" + symbol
    with conn.cursor() as cur:
        cur.execute(
            """SELECT candle_time,open_value,close_value
               FROM research.delta_candles
               WHERE source='delta_india' AND series_type='OI' AND resolution='30m'
                 AND symbol=%s AND candle_time >= %s AND candle_time < %s
               ORDER BY candle_time""",
            (oi_symbol, now - timedelta(days=10), now),
        )
        rows = cur.fetchall()
    return {_aware(r["candle_time"]): {
        "open": float(r["open_value"]) if r["open_value"] is not None else None,
        "close": float(r["close_value"]) if r["close_value"] is not None else None,
    } for r in rows}


def _load_options(conn, asset, now):
    table = "btc_chain_snapshots" if asset == "BTCUSD" else "xaut_chain_snapshots"
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT * FROM options_oi.{table} WHERE snapshot_ts >= %s AND snapshot_ts <= %s ORDER BY snapshot_ts",
            (now - timedelta(days=4), now),
        )
        return [dict(r) for r in cur.fetchall()]


def _option_side(row, asset):
    value = row.get("contract_type") if asset == "BTCUSD" else row.get("option_type")
    if asset == "BTCUSD":
        return "CALL" if value == "call_options" else "PUT" if value == "put_options" else None
    return "CALL" if value == "C" else "PUT" if value == "P" else None


def _option_oi(row, asset):
    return float(row.get("oi_btc") or 0) if asset == "BTCUSD" else float(row.get("oi_xaut") or 0)


def _option_iv(row, asset):
    key = "mark_iv" if asset == "BTCUSD" else "implied_volatility"
    value = row.get(key)
    return float(value) if value is not None else None


def _option_snapshot(rows, asset, candle_close):
    eligible = [r for r in rows if _aware(r["snapshot_ts"]) <= candle_close]
    if not eligible:
        return None
    snapshot_ts = max(_aware(r["snapshot_ts"]) for r in eligible)
    if candle_close - snapshot_ts > MAX_OPTION_AGE:
        return None
    current = [r for r in eligible if _aware(r["snapshot_ts"]) == snapshot_ts]
    previous_times = sorted({
        _aware(r["snapshot_ts"]) for r in eligible
        if MIN_OPTION_BASELINE_AGE <= snapshot_ts - _aware(r["snapshot_ts"]) <= MAX_OPTION_AGE
    })
    previous_ts = previous_times[-1] if previous_times else None
    previous = [r for r in eligible if previous_ts is not None and _aware(r["snapshot_ts"]) == previous_ts]
    active_expiries = sorted({
        _aware(r["expiry_ts"]) for r in current
        if r.get("expiry_ts") is not None and _aware(r["expiry_ts"]) > snapshot_ts
    })
    rank_rows = {
        rank: [r for r in current if _aware(r["expiry_ts"]) == expiry]
        for rank, expiry in enumerate(active_expiries[:2], start=1)
    }
    prior_by_product = {int(r["product_id"]): r for r in previous}
    def expiry_metrics(rank):
        expiry_rows = rank_rows.get(rank, [])
        calls, puts = [], []
        atm = []
        for row in expiry_rows:
            side = _option_side(row, asset)
            delta, iv = row.get("delta"), _option_iv(row, asset)
            if delta is None or iv is None:
                continue
            (calls if side == "CALL" else puts).append((float(delta), iv))
            if 0.40 <= abs(float(delta)) <= 0.60:
                atm.append(iv)
        rr = risk_reversal_25d(calls, puts, iv_is_fraction=True)
        return {"rr25": rr, "atm_iv": sum(atm) / len(atm) if atm else None,
                "rows": expiry_rows}
    metrics = {rank: expiry_metrics(rank) for rank in (1, 2)}
    prior_metrics = {}
    if previous:
        prior_active = sorted({
            _aware(r["expiry_ts"]) for r in previous
            if r.get("expiry_ts") is not None and _aware(r["expiry_ts"]) > previous_ts
        })
        prior_rank1 = [r for r in previous if prior_active and _aware(r["expiry_ts"]) == prior_active[0]]
        prior_atm = [
            _option_iv(r, asset) for r in prior_rank1
            if r.get("delta") is not None and 0.40 <= abs(float(r["delta"])) <= 0.60
            and _option_iv(r, asset) is not None
        ]
        prior_metrics["atm_iv_0dte"] = sum(prior_atm) / len(prior_atm) if prior_atm else None

    def wall_features(rank):
        expiry_rows = rank_rows.get(rank, [])
        result = {"call_wall_doi": None, "put_wall_doi": None,
                  "call_wall_strike": None, "put_wall_strike": None}
        for side, prefix in (("CALL", "call"), ("PUT", "put")):
            side_rows = [r for r in expiry_rows if _option_side(r, asset) == side]
            if not side_rows:
                continue
            wall = max(side_rows, key=lambda r: (_option_oi(r, asset), -float(r["strike_price"])))
            result[f"{prefix}_wall_strike"] = float(wall["strike_price"])
            prior = prior_by_product.get(int(wall["product_id"]))
            if prior is not None:
                result[f"{prefix}_wall_doi"] = _option_oi(wall, asset) - _option_oi(prior, asset)
        return result

    return {
        "snapshot_ts": snapshot_ts, "rank_rows": rank_rows, "metrics": metrics,
        "previous_atm_iv_0dte": prior_metrics.get("atm_iv_0dte"),
        "wall_features": wall_features,
        "previous_ts": previous_ts,
    }


def _btc_profile(conn, session_date):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT session_date,poc_lower,poc_upper,vah_upper,val_lower
               FROM amt_engine_v17.session_profiles
               WHERE source='delta_india' AND symbol='BTCUSD'
                 AND method_version='AMT_ENGINE_V1.7'
                 AND profile_status='COMPLETE' AND is_complete=true
                 AND reference_status='AVAILABLE' AND session_date < %s
               ORDER BY session_date DESC LIMIT 1""",
            (session_date,),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {
        "profile_date": row["session_date"], "poc": (float(row["poc_lower"])+float(row["poc_upper"]))/2,
        "vah": float(row["vah_upper"]), "val": float(row["val_lower"]),
    }


def _xaut_profile(prices, session_date):
    rows = [r for r in prices if r["time"].date() == session_date]
    if len(rows) != 48:
        return None
    if any(rows[i]["time"] - rows[i-1]["time"] != BAR for i in range(1, len(rows))):
        return None
    profile = build_tpo_profile(rows, row_size=1.0, value_area_pct=0.70)
    if not profile:
        return None
    return {"profile_date": session_date, **profile}


def _developing_profile(prices, session_date, candle_open, row_size):
    rows = [r for r in prices if r["time"].date() == session_date and r["time"] <= candle_open]
    return build_tpo_profile(rows, row_size=row_size, value_area_pct=0.70)


def _value_step(prices, current_index):
    current = prices[current_index]
    session = classify_subsession(current["time"])
    if session is None:
        return "OVERLAP"
    day = current["time"].date()
    if session == "ASIA":
        current_start = datetime.combine(day, time(0, 0), tzinfo=timezone.utc)
        prev_start = datetime.combine(day - timedelta(days=1), time(13, 30), tzinfo=timezone.utc)
        prev_end = datetime.combine(day - timedelta(days=1), time(23, 30), tzinfo=timezone.utc)
    elif session == "EUROPE":
        current_start = datetime.combine(day, time(8, 0), tzinfo=timezone.utc)
        prev_start = datetime.combine(day, time(0, 0), tzinfo=timezone.utc)
        prev_end = datetime.combine(day, time(7, 30), tzinfo=timezone.utc)
    else:
        current_start = datetime.combine(day, time(13, 30), tzinfo=timezone.utc)
        prev_start = datetime.combine(day, time(8, 0), tzinfo=timezone.utc)
        prev_end = datetime.combine(day, time(13, 0), tzinfo=timezone.utc)
    current_rows = [r for r in prices[:current_index+1] if current_start <= r["time"] <= current["time"]]
    previous_rows = [r for r in prices if prev_start <= r["time"] < prev_end]
    if not current_rows or not previous_rows:
        return "OVERLAP"
    midpoint = (max(r["high"] for r in current_rows) + min(r["low"] for r in current_rows)) / 2
    previous_high = max(r["high"] for r in previous_rows)
    previous_low = min(r["low"] for r in previous_rows)
    return classify_value_step(midpoint, previous_high, previous_low)


def _gross_r(side, entry, exit_price, risk):
    return (exit_price-entry)/risk if side == "LONG" else (entry-exit_price)/risk


def _json_safe(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _insert_event(cur, trade_key, event_type, event_at, payload):
    cur.execute(
        """INSERT INTO amt_engine_v20.shadow_events(trade_key,event_type,event_at,payload)
           VALUES (%s,%s,%s,%s)""",
        (trade_key, event_type, event_at, Jsonb(_json_safe(payload))),
    )


def _xaut_candidate_a_signal(previous, current, profile, atr, slope, oi_delta, wall):
    if any(x is None for x in (previous, current, profile, atr, slope)) or atr <= 0:
        return None
    if abs(slope) > 0.12:
        return None
    entry = current["close"]
    side = None
    if previous["close"] < profile["vah"] and current["high"] >= profile["vah"] and entry < profile["vah"]:
        if wall.get("call_wall_doi") is not None and wall["call_wall_doi"] >= 0:
            side = "SHORT"
    elif previous["close"] > profile["val"] and current["low"] <= profile["val"] and entry > profile["val"]:
        if wall.get("put_wall_doi") is not None and wall["put_wall_doi"] >= 0:
            side = "LONG"
    if side is None or oi_delta is None:
        return None
    # Empirical XAUT OI side filter: contracting OI on LONG, expanding OI on SHORT.
    if side == "LONG" and oi_delta >= 0:
        return None
    if side == "SHORT" and oi_delta <= 0:
        return None
    stop = entry + atr if side == "SHORT" else entry - atr
    risk = abs(entry-stop)
    if side == "LONG":
        target = max(entry+risk, min(profile["poc"], entry+2*risk))
    else:
        target = min(entry-risk, max(profile["poc"], entry-2*risk))
    from amt_engine.playbook_v20 import ShadowSignal
    return ShadowSignal("A_TRAP_RECLAIM",side,entry,stop,target,risk,1,1,8,
        {"futures_oi_delta":oi_delta,"wall_oi_delta":wall.get("call_wall_doi" if side=="SHORT" else "put_wall_doi")})


def _save_entry(cur, symbol, candle, profile, developing, indicator, signal,
                option_data, oi_delta, oi_change_2bar, value_step):
    close_time = candle["time"] + BAR
    trade_key = deterministic_trade_key(symbol, signal.regime, signal.side, close_time.isoformat())
    evidence = dict(signal.evidence)
    flush_extreme = evidence.get("flush_extreme")
    rr = evidence.get("rr25_1dte")
    atm_iv = evidence.get("atm_iv_0dte")
    cur.execute(
        """INSERT INTO amt_engine_v20.shadow_trades
        (trade_key,strategy_version,symbol,regime,side,status,signal_candle_open,
         signal_candle_close,entry_time_utc,entry_price,stop_price,target_price,risk_points,
         prior_profile_date,prior_vah,prior_poc,prior_val,developing_dvah,developing_dval,
         ema19,atr20,norm_slope,futures_oi_delta,futures_oi_change_2bar_pct,rr25,atm_iv_0dte,
         skew_expiry_rank,wall_expiry_rank,session_label,value_step,flush_extreme,max_hold_bars,
         bars_held,real_capital_usd,mode)
        VALUES (%s,%s,%s,%s,%s,'OPEN',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,0,'SHADOW_ONLY')""",
        (trade_key,STRATEGY_VERSION,symbol,signal.regime,signal.side,candle["time"],close_time,close_time,
         signal.entry_price,signal.stop_price,signal.target_price,signal.risk_points,
         profile.get("profile_date"),profile["vah"],profile["poc"],profile["val"],
         developing.get("vah") if developing else None,developing.get("val") if developing else None,
         indicator.get("ema19"),indicator.get("atr20"),indicator.get("norm_slope"),
         oi_delta,oi_change_2bar,rr,atm_iv,signal.skew_expiry_rank,signal.wall_expiry_rank,
         classify_subsession(candle["time"]),value_step,flush_extreme,signal.max_hold_bars),
    )
    _insert_event(cur,trade_key,"ENTRY",close_time,{
        "strategy_version":STRATEGY_VERSION,"mode":"SHADOW_ONLY","real_capital_usd":0,
        "regime":signal.regime,"side":signal.side,"entry_price":signal.entry_price,
        "stop_price":signal.stop_price,"target_price":signal.target_price,
        "risk_points":signal.risk_points,"evidence":evidence,
        "option_snapshot_ts":option_data.get("snapshot_ts") if option_data else None,
    })
    return trade_key


def _process_asset(source, profiles, writer, symbol, now):
    prices = _load_prices(source, symbol, now)
    if len(prices) < 22:
        return {"symbol":symbol,"status":"WARMING","bars":len(prices),"processed":0}
    oi = _load_oi(source, symbol, now)
    options = _load_options(source, symbol, now)
    atrs = wilder_atr(prices)
    indicators = slope_context(prices, atrs)
    row_size = 50.0 if symbol == "BTCUSD" else 1.0
    with writer.cursor() as cur:
        cur.execute("SELECT * FROM amt_engine_v20.shadow_state WHERE symbol=%s FOR UPDATE",(symbol,))
        state = cur.fetchone()
        if state is None:
            latest_open = prices[-1]["time"]
            cursor = latest_open - BAR
            cur.execute(
                """INSERT INTO amt_engine_v20.shadow_state(symbol,strategy_version,shadow_started_at,
                   last_processed_candle_open,starting_realized_r,real_capital_usd,mode,updated_at)
                   VALUES (%s,%s,%s,%s,0,0,'SHADOW_ONLY',now())
                   ON CONFLICT(symbol) DO NOTHING""",(symbol,STRATEGY_VERSION,now,cursor))
            state = {"last_processed_candle_open":cursor}
        last_cursor = _aware(state["last_processed_candle_open"]) if state.get("last_processed_candle_open") else None
        pending = [(i,b) for i,b in enumerate(prices)
                   if (last_cursor is None or b["time"]>last_cursor) and b["time"]+BAR<=now]
        processed=0
        for i,candle in pending:
            if i < 3 or atrs[i] is None or indicators[i].get("norm_slope") is None:
                cur.execute("UPDATE amt_engine_v20.shadow_state SET last_processed_candle_open=%s,updated_at=now() WHERE symbol=%s",(candle["time"],symbol))
                processed+=1
                continue
            current_close=candle["time"]+BAR
            oi_now=oi.get(candle["time"],{}).get("close")
            oi_prev=oi.get(candle["time"]-BAR,{}).get("close")
            oi_two=oi.get(candle["time"]-2*BAR,{}).get("close")
            oi_delta=oi_now-oi_prev if oi_now is not None and oi_prev is not None else None
            oi_pct=(oi_now-oi_two)/oi_two if oi_now is not None and oi_two not in (None,0) else None
            option_data=_option_snapshot(options,symbol,current_close)
            session_date=candle["time"].date()
            profile=_btc_profile(profiles,session_date) if symbol=="BTCUSD" else _xaut_profile(prices,session_date-timedelta(days=1))
            developing=_developing_profile(prices,session_date,candle["time"],row_size)
            step=_value_step(prices,i)
            with cur.connection.cursor() as open_cur:
                open_cur.execute("""SELECT * FROM amt_engine_v20.shadow_trades
                                    WHERE symbol=%s AND status='OPEN' FOR UPDATE""",(symbol,))
                opened=open_cur.fetchone()
            if opened:
                exit_info=evaluate_exit(opened,candle,indicators[i].get("ema19"))
                if exit_info:
                    exit_price=float(exit_info["exit_price"])
                    gross=_gross_r(opened["side"],float(opened["entry_price"]),exit_price,float(opened["risk_points"]))
                    fee_mode=os.environ.get("PLAYBOOK_V21_FEE_MODE","MAKER")
                    costs=fee_r(float(opened["entry_price"]),exit_price,float(opened["risk_points"]),fee_mode=fee_mode)
                    net=gross-costs
                    cur.execute(
                        """UPDATE amt_engine_v20.shadow_trades SET status='CLOSED',
                           bars_held=bars_held+1,exit_candle_open=%s,exit_candle_close=%s,
                           exit_price=%s,exit_reason=%s,gross_r=%s,fee_r=%s,net_r=%s,updated_at=now()
                           WHERE trade_key=%s""",
                        (candle["time"],current_close,exit_price,exit_info["exit_reason"],gross,costs,net,opened["trade_key"]),
                    )
                    _insert_event(cur,opened["trade_key"],"EXIT",current_close,{
                        "exit_price":exit_price,"exit_reason":exit_info["exit_reason"],
                        "gross_r":gross,"fee_r":costs,"net_r":net,
                        "fee_model":f"{fee_mode.upper()} round-trip fee + 18% GST, split across actual entry and exit notionals",
                    })
                else:
                    cur.execute("UPDATE amt_engine_v20.shadow_trades SET bars_held=bars_held+1,updated_at=now() WHERE trade_key=%s",(opened["trade_key"],))
                    _insert_event(cur,opened["trade_key"],"BAR_HELD",current_close,{
                        "close":candle["close"],"ema19":indicators[i].get("ema19"),
                        "bars_held":int(opened["bars_held"])+1,
                    })
                cur.execute("UPDATE amt_engine_v20.shadow_state SET last_processed_candle_open=%s,updated_at=now() WHERE symbol=%s",(candle["time"],symbol))
                processed+=1
                continue

            if profile is not None and option_data is not None:
                minute=current_close.hour*60+current_close.minute
                wall_rank=2 if symbol=="BTCUSD" and 600<=minute<720 else 1
                wall=option_data["wall_features"](wall_rank)
                if symbol=="BTCUSD":
                    rank2=option_data["metrics"].get(2,{})
                    rank1=option_data["metrics"].get(1,{})
                    signal=build_btc_candidate_b_plus_signal(
                        previous=prices[i-1],current=candle,previous_two=prices[i-2],previous_three=prices[i-3],
                        profile=profile,atr=atrs[i],ema=indicators[i]["ema19"],
                        norm_slope=indicators[i]["norm_slope"],futures_oi_delta=oi_delta,
                        futures_oi_change_2bar_pct=oi_pct,
                        atm_iv_0dte=rank1.get("atm_iv"),
                        previous_atm_iv_0dte=option_data.get("previous_atm_iv_0dte"),
                        rr25_1dte=rank2.get("rr25"),wall_features=wall,
                        value_step=step,developing_dval=developing.get("val") if developing else None,
                        developing_dvah=developing.get("vah") if developing else None,
                        wall_expiry_rank=wall_rank,
                    )
                else:
                    signal=_xaut_candidate_a_signal(prices[i-1],candle,profile,atrs[i],
                        indicators[i]["norm_slope"],oi_delta,wall)
                if signal is not None:
                    _save_entry(cur,symbol,candle,profile,developing,indicators[i],
                                signal,option_data,oi_delta,oi_pct,step)
            cur.execute("UPDATE amt_engine_v20.shadow_state SET last_processed_candle_open=%s,updated_at=now() WHERE symbol=%s",(candle["time"],symbol))
            processed+=1
        writer.commit()
    return {"symbol":symbol,"status":"PROCESSED","bars":len(prices),"processed":processed}


def run_shadow_v20(now=None):
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if os.environ.get("NEON_PROJECT_ID") != PROJECT_ID:
        raise ShadowLoggerError("NEON_PROJECT_ID does not match the approved project")
    if os.environ.get("V17_SOURCE_BRANCH_ID") != SOURCE_BRANCH:
        raise ShadowLoggerError("V17_SOURCE_BRANCH_ID does not match the approved source branch")
    if os.environ.get("V17_TARGET_READ_BRANCH_ID") != TARGET_BRANCH:
        raise ShadowLoggerError("V17_TARGET_READ_BRANCH_ID does not match the approved Playbook branch")
    source_url=os.environ.get("V17_SOURCE_READONLY_DATABASE_URL")
    target_ro_url=os.environ.get("V17_TARGET_READONLY_DATABASE_URL")
    if not source_url or not target_ro_url:
        raise ShadowLoggerError("V17_SOURCE_READONLY_DATABASE_URL and V17_TARGET_READONLY_DATABASE_URL are required")
    results=[]
    with _connect_readonly(source_url,SOURCE_HOSTS,"amt_dashboard_ro","source branch") as source, \
         _connect_readonly(target_ro_url,TARGET_HOST,"amt_dashboard_ro","profile branch") as profiles, \
         _connect_writer() as writer:
        for symbol in ("BTCUSD","XAUTUSD"):
            results.append(_process_asset(source,profiles,writer,symbol,current))
    return {"status":"SUCCESS","strategy_version":STRATEGY_VERSION,
            "mode":"SHADOW_ONLY","real_capital_usd":0,
            "source_branch":SOURCE_BRANCH,"target_branch":TARGET_BRANCH,
            "as_of_utc":current.isoformat(),"assets":results,"orders_sent":0}


if __name__ == "__main__":
    print(json.dumps(run_shadow_v20(),default=str,sort_keys=True))
