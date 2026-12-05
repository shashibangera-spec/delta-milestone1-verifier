#!/usr/bin/env python3
"""Read-only unified 24/7 BTCUSD/XAUTUSD sequential backtest.

No writes, migrations, collector calls, or order routing.  Reads PRICE/OI/options
from the pinned source branch and canonical BTC V1.7 profiles from the pinned
profile branch.  XAUT profiles are explicitly Python-reconstructed (non-V1.7).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlparse

import psycopg
from psycopg.rows import dict_row

# Running a script by path puts scripts/ (not the repository root) on sys.path.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from amt_engine.playbook_v14 import build_signal, evaluate_exit, classify_sub_session

PROJECT_ID = "old-surf-34279165"
DATABASE = "amt_research"
SOURCE_BRANCH = "br-lingering-grass-ao07mgrx"
PROFILE_BRANCH = "br-snowy-water-aog0ilqw"
SOURCE_HOST = "ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech"
PROFILE_HOST = "ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech"
READ_ROLE = "amt_dashboard_ro"
START = datetime(2026, 11, 28, tzinfo=timezone.utc)
END = datetime(2026, 12, 5, tzinfo=timezone.utc)  # 05:30 IST
XAUT_EVAL_START = datetime(2026, 11, 30, 13, tzinfo=timezone.utc)
ROUND_TRIP_FEE = 0.00118 * 1.18  # 0.118% plus 18% GST
BAR = timedelta(minutes=30)


def utc(v):
    return v.astimezone(timezone.utc) if v.tzinfo else v.replace(tzinfo=timezone.utc)


def connect_ro(url, expected_host, label):
    if not url:
        raise RuntimeError(f"{label}: missing read-only DSN")
    p = urlparse(url)
    hosts = {expected_host, expected_host.replace(".c-", "-pooler.c-")}
    if p.scheme not in ("postgres", "postgresql") or p.hostname not in hosts:
        raise RuntimeError(f"{label}: DSN host is not pinned to the approved Neon branch")
    if p.path.lstrip("/") != DATABASE or p.username != READ_ROLE:
        raise RuntimeError(f"{label}: expected amt_dashboard_ro on amt_research")
    c = psycopg.connect(url, sslmode="require", row_factory=dict_row)
    c.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
    ident = c.execute("SELECT current_database() db,current_user usr,session_user session_usr").fetchone()
    if ident["db"] != DATABASE or ident["usr"] != READ_ROLE or ident["session_usr"] != READ_ROLE:
        c.close()
        raise RuntimeError(f"{label}: database identity mismatch: {ident}")
    c.commit()
    return c


def load_prices(conn):
    rows = conn.execute("""
      SELECT symbol,candle_time,open_value,high_value,low_value,close_value,retrieved_at
      FROM research.delta_candles
      WHERE source='delta_india' AND series_type='PRICE' AND resolution='30m'
        AND symbol IN ('BTCUSD','XAUTUSD')
        AND candle_time >= %s AND candle_time < %s
        AND candle_time + interval '30 minutes' <= %s
      ORDER BY symbol,candle_time
    """, (START - timedelta(days=1), END, END)).fetchall()
    out = defaultdict(list)
    for r in rows:
        out[r["symbol"]].append({
            "time": utc(r["candle_time"]), "open": float(r["open_value"]),
            "high": float(r["high_value"]), "low": float(r["low_value"]),
            "close": float(r["close_value"]), "retrieved_at": r["retrieved_at"]
        })
    return out


def load_profiles(conn):
    rows = conn.execute("""
      SELECT session_date,profile_id,vah_upper,poc_lower,poc_upper,val_lower,
             method_version,profile_status,is_complete,reference_status
      FROM amt_engine_v17.session_profiles
      WHERE source='delta_india' AND symbol='BTCUSD'
        AND method_version='AMT_ENGINE_V1.7'
        AND profile_status='COMPLETE' AND is_complete=true
        AND reference_status='AVAILABLE'
        AND session_date BETWEEN %s AND %s
      ORDER BY session_date
    """, (START.date() - timedelta(days=3), END.date())).fetchall()
    profiles = {}
    for r in rows:
        profiles[r["session_date"]] = {
            "profile_id": str(r["profile_id"]), "vah": float(r["vah_upper"]),
            "poc": (float(r["poc_lower"]) + float(r["poc_upper"])) / 2.0,
            "val": float(r["val_lower"]), "source": "Canonical V1.7"
        }
    return profiles


def reconstruct_xaut_profiles(bars):
    """48 completed 30m candles, $1 TPO rows, 70% VA; non-V1.7."""
    by_day = defaultdict(list)
    for b in bars:
        by_day[b["time"].date()].append(b)
    result = {}
    for day, candles in by_day.items():
        candles = sorted(candles, key=lambda x: x["time"])
        expected = [datetime.combine(day, time.min, tzinfo=timezone.utc) + BAR*i for i in range(48)]
        if [b["time"] for b in candles] != expected:
            continue
        counts = Counter()
        for b in candles:
            lo, hi = math.floor(b["low"]), math.floor(b["high"])
            for row in range(lo, hi + 1):
                counts[row] += 1
        if not counts:
            continue
        poc = min(counts, key=lambda k: (-counts[k], k))
        target = math.ceil(sum(counts.values()) * 0.70)
        included, total = {poc}, counts[poc]
        low = high = poc
        while total < target:
            down, up = low - 1, high + 1
            dc, uc = counts.get(down, 0), counts.get(up, 0)
            if dc == 0 and uc == 0:
                break
            if dc >= uc:  # lower-price tie-break
                low = down
                total += dc
                if dc == 0:
                    high = up
                    total += uc
            else:
                high = up
                total += uc
                if uc == 0:
                    low = down
                    total += dc
        result[day] = {
            "profile_id": f"XAUT-RECON-{day.isoformat()}",
            "vah": float(high + 1), "poc": float(poc + 0.5),
            "val": float(low), "source": "Python-reconstructed (non-V1.7)"
        }
    return result


def option_bucket(ts):
    # Snapshot alignment used by the study: bucket to the next 30m candle OPEN.
    base = utc(ts) - BAR
    minute = (base.minute // 30) * 30
    floored = base.replace(minute=minute, second=0, microsecond=0)
    return floored + BAR


def option_snapshot_features(rows, asset):
    """Build per-snapshot, per-expiry OI/IV features and align to 30m bars."""
    snapshots = defaultdict(list)
    for r in rows:
        snapshots[utc(r["snapshot_ts"])].append(r)
    by_bucket = {}
    previous_walls = {}
    for snap_ts in sorted(snapshots):
        contracts = snapshots[snap_ts]
        expiries = sorted({r["expiry_date"] for r in contracts})
        ranks = {}
        for rank, expiry in enumerate(expiries[:2], 1):
            chain = [r for r in contracts if r["expiry_date"] == expiry]
            if asset == "BTCUSD":
                calls = [r for r in chain if r["contract_type"] == "call_options"]
                puts = [r for r in chain if r["contract_type"] == "put_options"]
                oi_key, iv_key = "oi_btc", "mark_iv"
                iv_scale = 100.0
            else:
                calls = [r for r in chain if r["option_type"] == "C"]
                puts = [r for r in chain if r["option_type"] == "P"]
                oi_key, iv_key = "oi_xaut", "implied_volatility"
                iv_scale = 100.0
            def avg_iv(items, lo, hi):
                vals = [float(x[iv_key]) * iv_scale for x in items
                        if x[iv_key] is not None and x["delta"] is not None
                        and lo <= abs(float(x["delta"])) <= hi]
                return sum(vals)/len(vals) if vals else None
            def wall(items):
                valid = [x for x in items if x[oi_key] is not None]
                return max((float(x[oi_key]) for x in valid), default=None)
            cw, pw = wall(calls), wall(puts)
            key = (rank, expiry)
            prev = previous_walls.get(key, (None, None))
            ranks[rank] = {
                "expiry": expiry, "atm_iv": (avg_iv(calls, .40, .60) + avg_iv(puts, .40, .60))/2
                    if avg_iv(calls, .40, .60) is not None and avg_iv(puts, .40, .60) is not None else None,
                "call25": avg_iv(calls, .12, .42), "put25": avg_iv(puts, .12, .42),
                "rr25": ((avg_iv(calls, .12, .42) - avg_iv(puts, .12, .42))
                         if avg_iv(calls, .12, .42) is not None and avg_iv(puts, .12, .42) is not None else None),
                "total_oi": sum(float(x[oi_key] or 0) for x in chain),
                "call_wall_doi": (cw - prev[0]) if cw is not None and prev[0] is not None else None,
                "put_wall_doi": (pw - prev[1]) if pw is not None and prev[1] is not None else None,
            }
            previous_walls[key] = (cw, pw)
        by_bucket[option_bucket(snap_ts)] = ranks
    # Fill exactly one isolated missing 30m bar, never a longer gap or a trailing gap.
    keys = sorted(by_bucket)
    for left, right in zip(keys, keys[1:]):
        if right - left == 2 * BAR:
            missing = left + BAR
            by_bucket.setdefault(missing, by_bucket[left])
    return by_bucket


def load_oi(conn, asset):
    oi_symbol = "OI:BTCUSD" if asset == "BTCUSD" else "OI:XAUTUSD"
    rows = conn.execute("""
      SELECT candle_time,close_value FROM research.delta_candles
      WHERE source='delta_india' AND series_type='OI' AND resolution='30m'
        AND symbol=%s AND candle_time >= %s AND candle_time < %s
      ORDER BY candle_time
    """, (oi_symbol, START - timedelta(days=3), END)).fetchall()
    return {utc(r["candle_time"]): float(r["close_value"]) for r in rows if r["close_value"] is not None}


def load_options(conn, asset):
    if asset == "BTCUSD":
        sql = """
          SELECT snapshot_ts,expiry_date,contract_type,oi_btc,mark_iv,delta
          FROM options_oi.btc_chain_snapshots
          WHERE snapshot_ts >= %s AND snapshot_ts < %s
          ORDER BY snapshot_ts,expiry_date
        """
    else:
        sql = """
          SELECT snapshot_ts,expiry_date,option_type,oi_xaut,implied_volatility,delta
          FROM options_oi.xaut_chain_snapshots
          WHERE snapshot_ts >= %s AND snapshot_ts < %s
          ORDER BY snapshot_ts,expiry_date
        """
    return option_snapshot_features(conn.execute(sql, (START - timedelta(days=1), END)).fetchall(), asset)


def enrich_indicators(bars):
    ema = None
    tr_values = []
    atr = None
    prev_close = None
    prev_ema = None
    for i, b in enumerate(bars):
        tr = max(b["high"]-b["low"],
                 abs(b["high"]-prev_close) if prev_close is not None else 0,
                 abs(b["low"]-prev_close) if prev_close is not None else 0)
        tr_values.append(tr)
        if len(tr_values) == 20:
            atr = sum(tr_values[:20]) / 20.0
        elif len(tr_values) > 20 and atr is not None:
            atr = (atr * 19.0 + tr) / 20.0
        ema = b["close"] if ema is None else .1*b["close"] + .9*ema
        b["ema19"] = ema
        b["atr20"] = atr
        b["norm_slope"] = ((ema - bars[i-3]["ema19"]) /
                           (atr*3)) if i >= 3 and atr is not None and atr > 0 else None
        slope = b["norm_slope"]
        crossed_ema = (prev_close is not None and prev_ema is not None and
                       ((prev_close <= prev_ema and b["close"] > ema) or
                        (prev_close >= prev_ema and b["close"] < ema)))
        if slope is not None and slope > .12 and b["close"] > ema:
            b["regime"] = "GREEN"
        elif slope is not None and slope < -.12 and b["close"] < ema:
            b["regime"] = "RED"
        elif crossed_ema:
            b["regime"] = "YELLOW"
        else:
            b["regime"] = "FLAT"
        prev_close, prev_ema = b["close"], ema


def subsession(ts):
    m = ts.hour*60 + ts.minute
    if 0 <= m < 450: return "Asia"
    if 480 <= m < 780: return "Europe"
    if 810 <= m < 1410: return "US"
    return None


def add_subsession_steps(bars):
    # Compare the current running midpoint with the immediately preceding
    # completed UTC subsession. The current session's bounds are frozen only
    # when its next subsession begins; no prior-day bounds leak forward.
    current = {}
    completed = {}
    active_day = active_name = None
    for b in bars:
        close_time = b["time"] + BAR
        day, name = close_time.date(), subsession(close_time)
        b["subsession"] = name
        if name is None:
            b["step"] = None
            continue
        if (day, name) != (active_day, active_name):
            if active_day is not None and active_name is not None:
                completed[(active_day, active_name)] = current[(active_day, active_name)].copy()
            active_day, active_name = day, name
            current[(day, name)] = {"lo": b["low"], "hi": b["high"]}
        else:
            st = current[(day, name)]
            st["lo"] = min(st["lo"], b["low"])
            st["hi"] = max(st["hi"], b["high"])
        order = ["Asia", "Europe", "US"]
        idx = order.index(name)
        prior = completed.get((day, order[idx-1])) if idx else None
        st = current[(day, name)]
        midpoint = (st["lo"] + st["hi"]) / 2.0
        b["step"] = "STEP_UP" if prior and midpoint > prior["hi"] else (
                    "STEP_DOWN" if prior and midpoint < prior["lo"] else "OVERLAP")


def get_profile(profiles, day):
    return profiles.get(day - timedelta(days=1))


def net_fee_r(entry, risk):
    return ROUND_TRIP_FEE * entry / risk


def metrics(trades):
    rs = [t["net_r"] for t in trades]
    wins = sum(x > 0 for x in rs)
    gross_win = sum(x for x in rs if x > 0)
    gross_loss = -sum(x for x in rs if x < 0)
    eq = peak = dd = 0.0
    for x in rs:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak-eq)
    return {
        "trades": len(rs), "win_rate_pct": (100*wins/len(rs) if rs else None),
        "profit_factor": (gross_win/gross_loss if gross_loss else None),
        "net_cumulative_r": sum(rs), "max_drawdown_r": dd
    }


def run_v14(symbol, bars, profiles):
    trades, opened = [], None
    used = set()
    for i, b in enumerate(bars):
        if b["time"] < START or b["time"] >= END: continue
        if opened:
            if i <= opened["idx"]: continue
            result = evaluate_exit(opened, b)
            if result:
                finish_trade(trades, opened, i, b, result["exit_price"], result["realized_r"], result["exit_reason"])
                opened = None
                continue
        else:
            prev = bars[i-1] if i else None
            if not prev or b["time"]-prev["time"] != BAR: continue
            day = b["time"].date()
            p = get_profile(profiles, day)
            if not p or not session_contiguous(bars, i): continue
            close_time = b["time"] + BAR
            ss = classify_sub_session(close_time)
            if ss is None or (day, ss) in used: continue
            signal = build_signal({"close": prev["close"]},
                                  {"open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"]},
                                  p["vah"], p["val"])
            if signal:
                opened = {"idx": i, "side": signal.side, "entry": signal.entry_price,
                          "entry_price": signal.entry_price,
                          "stop": signal.stop_price, "stop_price": signal.stop_price,
                          "target": signal.target_price, "target_price": signal.target_price,
                          "risk": signal.risk_points, "pattern": signal.pattern,
                          "entry_time": close_time, "profile": p["source"], "subsession": ss}
                used.add((day, ss))
        # one open trade; no same-bar re-entry after exit
    return trades


def session_contiguous(bars, i):
    day = bars[i]["time"].date()
    start = datetime.combine(day, time.min, tzinfo=timezone.utc)
    expected = [start + BAR*n for n in range(int((bars[i]["time"]-start)/BAR)+1)]
    actual = [x["time"] for x in bars if x["time"].date()==day and x["time"]<=bars[i]["time"]]
    return actual == expected


def candidate_signal(symbol, bars, i, profiles, options, oi_values, candidate):
    b = bars[i]
    prev = bars[i-1] if i else None
    if not prev or b["time"]-prev["time"] != BAR or b["atr20"] is None or b["regime"] is None:
        return None
    p = get_profile(profiles, b["time"].date())
    if not p: return None
    opt = options.get(b["time"])
    if not opt: return None
    minute = b["time"].hour*60+b["time"].minute
    handover = (symbol=="BTCUSD" and 600 <= minute < 720) or (
               symbol=="XAUTUSD" and 840 <= minute < 960)
    wall_rank = 2 if handover else 1
    wall_features = opt.get(wall_rank)
    skew_features = opt.get(2 if candidate in ("B","B+") else 1)
    if not wall_features or not skew_features: return None
    rr = skew_features["rr25"]
    prior_oi = oi_values.get(b["time"]-BAR)
    current_oi = oi_values.get(b["time"])
    oi_delta = current_oi-prior_oi if current_oi is not None and prior_oi is not None else None
    if candidate=="A":
        if b["regime"] != "FLAT": return None
        if prev["close"] < p["vah"] and b["high"] >= p["vah"] and b["close"] < p["vah"] and (wall_features["call_wall_doi"] is not None and wall_features["call_wall_doi"] >= 0):
            side="SHORT"
        elif prev["close"] > p["val"] and b["low"] <= p["val"] and b["close"] > p["val"] and (wall_features["put_wall_doi"] is not None and wall_features["put_wall_doi"] >= 0):
            side="LONG"
        else: return None
        entry=b["close"]; risk=b["atr20"]
        target = max(entry+risk, min(p["poc"], entry+2*risk)) if side=="LONG" else min(entry-risk, max(p["poc"], entry-2*risk))
        return side,entry,(entry-risk if side=="LONG" else entry+risk),target,risk,wall_rank,wall_rank

    # Candidate B: Regime A trap reclaim + Regime B trend breakout/retest.
    # 1-DTE 25-delta skew is continuously active; wall rank hands over only
    # during the final two hours before the 0-DTE expiry.
    step=b.get("step") or "OVERLAP"
    long_reclaim = prev["close"] < p["val"] and p["val"] < b["close"] < p["vah"]
    short_reclaim = prev["close"] > p["vah"] and p["val"] < b["close"] < p["vah"]
    if b["regime"] in ("FLAT","YELLOW"):
        if long_reclaim and wall_features["put_wall_doi"] is not None and wall_features["put_wall_doi"] >= 0:
            side="LONG"
        elif short_reclaim and wall_features["call_wall_doi"] is not None and wall_features["call_wall_doi"] >= 0:
            side="SHORT"
        else:
            return None
        if candidate=="B+" and rr is not None:
            if side=="LONG" and rr <= -10.0: return None
            if side=="SHORT" and rr >= 10.0: return None
        entry=b["close"]; risk=b["atr20"]
        target = max(entry+risk, min(p["poc"], entry+2*risk)) if side=="LONG" else min(entry-risk, max(p["poc"], entry-2*risk))
        return side,entry,(entry-risk if side=="LONG" else entry+risk),target,risk,2,wall_rank

    # Regime B breakout/failed retest; OI is the Delta Futures OI series.
    short_shape=(prev["close"] >= p["val"] and b["close"] < p["val"]) or (prev["close"] < p["val"] and b["high"] >= p["val"] and b["close"] < p["val"])
    long_shape=(prev["close"] <= p["vah"] and b["close"] > p["vah"]) or (prev["close"] > p["vah"] and b["low"] <= p["vah"] and b["close"] > p["vah"])
    short_rr=(-5 if symbol=="BTCUSD" else 0)
    long_rr=(5 if symbol=="BTCUSD" else 0)
    if short_shape and b["regime"]=="RED" and step!="STEP_UP" and oi_delta is not None and oi_delta>0 and rr is not None and rr<=short_rr:
        side="SHORT"
    elif long_shape and b["regime"]=="GREEN" and step!="STEP_DOWN" and oi_delta is not None and ((oi_delta>0) if symbol=="BTCUSD" else (oi_delta<0)) and rr is not None and rr>=long_rr:
        side="LONG"
    else: return None
    entry=b["close"]; risk=b["atr20"]
    return side,entry,(entry-risk if side=="LONG" else entry+risk),(
        entry+2.5*risk if side=="LONG" else entry-2.5*risk),risk,2,wall_rank


def run_candidate(symbol, bars, profiles, options, oi_values, candidate):
    trades, opened = [], None
    for i,b in enumerate(bars):
        if b["time"] < (XAUT_EVAL_START if symbol=="XAUTUSD" else START) or b["time"] >= END: continue
        if opened:
            if i <= opened["idx"]: continue
            high,low,close=b["high"],b["low"],b["close"]
            side=opened["side"]
            stop_hit=(low<=opened["stop"]) if side=="LONG" else (high>=opened["stop"])
            target_hit=(high>=opened["target"]) if side=="LONG" else (low<=opened["target"])
            reason=price=None
            if stop_hit:
                reason="STOP_FIRST_AMBIGUOUS" if target_hit else "STOP"
                price=opened["stop"]
            elif target_hit:
                reason="TARGET"; price=opened["target"]
            elif candidate in ("B","B+") and ((side=="LONG" and close < b["ema19"]) or (side=="SHORT" and close > b["ema19"])):
                reason="EMA_TRAIL"; price=close
            elif i-opened["idx"] >= (8 if candidate=="A" else 12):
                reason="MAX_HOLD"; price=close
            if reason:
                gross=((price-opened["entry"])/opened["risk"])*(1 if side=="LONG" else -1)
                finish_trade(trades,opened,i,b,price,gross,reason)
                opened=None
                continue
        else:
            sig=candidate_signal(symbol,bars,i,profiles,options,oi_values,candidate)
            if sig:
                side,entry,stop,target,risk,rank,wall_rank=sig
                opened={"idx":i,"side":side,"entry":entry,"stop":stop,"target":target,
                        "risk":risk,"entry_time":b["time"]+BAR,"pattern":candidate,
                        "profile":profiles[b["time"].date()-timedelta(days=1)]["source"],
                        "subsession":subsession(b["time"]+BAR),"expiry_rank":rank,"wall_expiry_rank":wall_rank}
    return trades


def finish_trade(out, trade, exit_idx, bar, exit_price, gross_r, reason):
    fee_r=net_fee_r(trade["entry"],trade["risk"])
    out.append({
        "entry_time":trade["entry_time"].isoformat(),"exit_time":(bar["time"]+BAR).isoformat(),
        "side":trade["side"],"entry":trade["entry"],"exit":exit_price,
        "risk":trade["risk"],"gross_r":gross_r,"fee_r":fee_r,"net_r":gross_r-fee_r,
        "reason":reason,"bars_held":exit_idx-trade["idx"],"profile_source":trade["profile"],
        "subsession":trade.get("subsession"),"expiry_rank":trade.get("expiry_rank",0),
        "wall_expiry_rank":trade.get("wall_expiry_rank",trade.get("expiry_rank",0))
    })


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--source-dsn",default=os.getenv("V17_SOURCE_READONLY_DATABASE_URL"))
    ap.add_argument("--profile-dsn",default=os.getenv("V17_PROFILE_READONLY_DATABASE_URL"))
    args=ap.parse_args()
    source=connect_ro(args.source_dsn,SOURCE_HOST,"source branch")
    profile_conn=connect_ro(args.profile_dsn,PROFILE_HOST,"profile branch")
    try:
        price=load_prices(source)
        btc_profiles=load_profiles(profile_conn)
        xaut_profiles=reconstruct_xaut_profiles(price["XAUTUSD"])
        all_trades={}
        for symbol in ("BTCUSD","XAUTUSD"):
            bars=price[symbol]
            enrich_indicators(bars)
            add_subsession_steps(bars)
            profiles=btc_profiles if symbol=="BTCUSD" else xaut_profiles
            options=load_options(source,symbol)
            oi_values=load_oi(source,symbol)
            if symbol=="BTCUSD":
                all_trades["BTCUSD V1.4"]=run_v14(symbol,bars,profiles)
            all_trades[f"{symbol} Candidate A"]=run_candidate(symbol,bars,profiles,options,oi_values,"A")
            all_trades[f"{symbol} Candidate B"]=run_candidate(symbol,bars,profiles,options,oi_values,"B")
            all_trades[f"{symbol} Candidate B+"]=run_candidate(symbol,bars,profiles,options,oi_values,"B+")
        summary={k:metrics(v) for k,v in all_trades.items()}
        audit={}
        for k,ts in all_trades.items():
            if k.startswith("BTCUSD"):
                audit[k]=[t for t in ts if datetime.fromisoformat(t["entry_time"]).date() in (date(2026,12,3),date(2026,12,4))]
        payload={
            "project_id":PROJECT_ID,"source_branch":SOURCE_BRANCH,"profile_branch":PROFILE_BRANCH,
            "database":DATABASE,"window_utc":[START.isoformat(),END.isoformat()],
            "window_ist":["2026-11-28 05:30 IST","2026-12-05 05:30 IST"],
            "xaut_evaluation_start_utc":XAUT_EVAL_START.isoformat(),
            "atr_method":"Wilder ATR(20), seeded with SMA(20) of TR",
            "candidate_b_skew":"1-DTE expiry_rank=2 continuously; wall rank=1 except final 2h pre-0DTE expiry where rank=2",
            "candidate_b_plus_guard":"Regime A LONG blocked when 1-DTE RR25 <= -10.0; SHORT blocked when RR25 >= +10.0",
            "fee_model":"0.118% round-trip taker fee + 18% GST; fee_R = 0.00118*1.18*entry/risk",
            "btc_profile_source":"Canonical amt_engine_v17.session_profiles (AMT_ENGINE_V1.7)",
            "xaut_profile_source":"Python-reconstructed (non-V1.7), 48 completed bars/day, $1 rows, 70% VA",
            "candle_counts":{s:len(price[s]) for s in ("BTCUSD","XAUTUSD")},
            "btc_profile_dates":sorted(str(x) for x in btc_profiles),
            "xaut_profile_dates":sorted(str(x) for x in xaut_profiles),
            "summary":summary,"sequential_trade_ledgers":all_trades,"btc_dec3_dec4_audit":audit
        }
        print(json.dumps(payload,indent=2,default=str,allow_nan=False))
    finally:
        source.close()
        profile_conn.close()


if __name__=="__main__":
    main()
