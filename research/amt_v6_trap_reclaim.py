"""V6 BTCUSD AMT trap-reclaim research backtest; Neon SELECT-only."""
import json, math, os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
import psycopg
from psycopg.rows import dict_row

SOURCE_BRANCH="br-lingering-grass-ao07mgrx"; PROFILE_BRANCH="br-snowy-water-aog0ilqw"
SOURCE_HOST="ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech"
PROFILE_HOST="ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech"
ROLE="amt_dashboard_ro"; DB="amt_research"
FIXED_NOTIONAL_USD=10000.0; MAKER_FEE_PER_SIDE=.0004; GST_ON_FEE=.18
TICK_SIZE_USD=.50; MAX_RECLAIM_BARS=3
VARIANTS=(("V6-A","LONG"),("V6-B","SHORT"))
OUT=Path(os.getenv("BACKTEST_OUTPUT_DIR","backtest-output"))

def connect_ro(env,host):
    dsn=os.environ.get(env,"")
    if not dsn: raise RuntimeError("Missing secret mapping: "+env)
    u=urlparse(dsn)
    if u.scheme not in ("postgres","postgresql") or u.hostname!=host or u.path.lstrip("/")!=DB:
        raise RuntimeError(env+" endpoint mismatch")
    c=psycopg.connect(dsn,autocommit=False,row_factory=dict_row,options="-c default_transaction_read_only=on",connect_timeout=20,application_name="btc_v6_trap_reclaim_readonly")
    try:
        with c.cursor() as q:
            q.execute("SET TRANSACTION READ ONLY")
            q.execute("SELECT current_database() db,current_user role,session_user session_role,current_setting('transaction_read_only') ro")
            x=q.fetchone()
        if x["db"]!=DB or x["role"]!=ROLE or x["session_role"]!=ROLE or str(x["ro"]).lower()!="on": raise RuntimeError(env+" identity/read-only check failed")
        return c
    except Exception:
        c.close(); raise

def fetch_data():
    s=connect_ro("V17_SOURCE_READONLY_DATABASE_URL",SOURCE_HOST); p=connect_ro("V17_PROD_TARGET_READONLY_DATABASE_URL",PROFILE_HOST)
    try:
        with s.cursor() as q:
            q.execute("""SELECT candle_time,open_value,high_value,low_value,close_value FROM research.delta_candles
              WHERE symbol='BTCUSD' AND series_type='PRICE' AND resolution='30m' ORDER BY candle_time""")
            bars=q.fetchall()
        with p.cursor() as q:
            q.execute("""SELECT session_date,poc_lower,poc_upper,vah_upper,val_lower FROM amt_engine_v17.session_profiles
              WHERE symbol='BTCUSD' AND method_version='AMT_ENGINE_V1.7' AND source='delta_india'
              AND profile_status='COMPLETE' AND is_complete IS TRUE AND expected_bars=48 AND observed_bars=48
              AND missing_slots=0 AND duplicate_slots=0 AND invalid_slots=0 AND out_of_session_count=0
              ORDER BY session_date""")
            profiles=q.fetchall()
        s.rollback(); p.rollback(); return bars,profiles
    finally: s.close(); p.close()

def utc(v):
    if isinstance(v,datetime): return v.astimezone(timezone.utc)
    return datetime.fromisoformat(str(v).replace("Z","+00:00")).astimezone(timezone.utc)

def normalize(raw,raw_profiles):
    bars=[]
    for r in raw:
        b={"time":utc(r["candle_time"]),"open":float(r["open_value"]),"high":float(r["high_value"]),"low":float(r["low_value"]),"close":float(r["close_value"])}
        if not all(math.isfinite(b[k]) for k in ("open","high","low","close")): raise RuntimeError("non-finite OHLC")
        if b["high"]<max(b["open"],b["close"],b["low"]) or b["low"]>min(b["open"],b["close"],b["high"]): raise RuntimeError("invalid OHLC geometry")
        bars.append(b)
    for a,b in zip(bars,bars[1:]):
        if b["time"]-a["time"]!=timedelta(minutes=30): raise RuntimeError("30m data gap or duplicate")
    profiles={}
    for r in raw_profiles:
        d=r["session_date"] if isinstance(r["session_date"],date) else date.fromisoformat(str(r["session_date"]))
        lv={"VAL":float(r["val_lower"]),"POC":(float(r["poc_lower"])+float(r["poc_upper"]))/2,"VAH":float(r["vah_upper"])}
        if not lv["VAL"]<lv["POC"]<lv["VAH"]: raise RuntimeError("invalid profile "+str(d))
        if d in profiles: raise RuntimeError("duplicate profile "+str(d))
        profiles[d]=lv
    return bars,profiles

def inside(close,lv): return lv["VAL"]<close<lv["VAH"]
def find_reclaim(i,bars,profiles,side):
    for lag in range(1,MAX_RECLAIM_BARS+1):
        ti=i-lag
        if ti<=0: continue
        trap=bars[ti]; lv=profiles.get(trap["time"].date()-timedelta(days=1))
        if lv is None or not inside(bars[i]["close"],lv): continue
        prev=bars[ti-1]["close"]
        valid=(prev>=lv["VAL"] and trap["close"]<lv["VAL"]) if side=="LONG" else (prev<=lv["VAH"] and trap["close"]>lv["VAH"])
        if not valid or any(inside(bars[k]["close"],lv) for k in range(ti+1,i)): continue
        entry=bars[i]["close"]; stop=trap["low"]-TICK_SIZE_USD if side=="LONG" else trap["high"]+TICK_SIZE_USD; target=lv["POC"]
        if side=="LONG" and not stop<entry<target: continue
        if side=="SHORT" and not target<entry<stop: continue
        return {"side":side,"trap_index":ti,"trap_time":trap["time"].isoformat(),"trap_close":trap["close"],
          "trap_low":trap["low"],"trap_high":trap["high"],"reclaim_bars":lag,"entry":entry,"stop":stop,
          "target":target,"VAL":lv["VAL"],"POC":lv["POC"],"VAH":lv["VAH"],
          "entry_time":bars[i]["time"].isoformat(),"entry_index":i}
    return None

def quantity(entry):
    if not math.isfinite(entry) or entry<=0: raise ValueError("entry must be positive finite")
    return FIXED_NOTIONAL_USD/entry
def fee_rate(): return MAKER_FEE_PER_SIDE*(1+GST_ON_FEE)
def resolve(p,b):
    if p["side"]=="LONG": sh=b["low"]<=p["stop"]; th=b["high"]>=p["target"]
    else: sh=b["high"]>=p["stop"]; th=b["low"]<=p["target"]
    if sh: return p["stop"],"STOP_FIRST_BOTH_HIT" if th else "STOP"
    if th: return p["target"],"TARGET"
    return None
def finish(p,b,px,reason):
    points=px-p["entry"] if p["side"]=="LONG" else p["entry"]-px
    gross=points*p["quantity_btc"]; fees=(p["entry"]*p["quantity_btc"]+px*p["quantity_btc"])*fee_rate(); net=gross-fees
    return {**p,"exit_time":b["time"].isoformat(),"exit_price":px,"exit_reason":reason,"gross_usd":gross,"fees_usd":fees,"net_usd":net,"gross_r":gross/p["risk_usd"],"net_r":net/p["risk_usd"],"win":gross>0}
def max_dd(values):
    eq=peak=dd=0.0
    for v in values: eq+=v; peak=max(peak,eq); dd=max(dd,peak-eq)
    return dd
def metrics(ts):
    gr=[t["gross_r"] for t in ts]; wins=sum(x for x in gr if x>0); losses=abs(sum(x for x in gr if x<0)); pf=wins/losses if losses else ("INF" if wins else None)
    return {"total_trades":len(ts),"wins":sum(t["win"] for t in ts),"win_rate_pct":100*sum(t["win"] for t in ts)/len(ts) if ts else 0.0,
      "profit_factor_gross_r":pf,"gross_r":sum(gr),"net_usd":sum(t["net_usd"] for t in ts),"fees_usd":sum(t["fees_usd"] for t in ts),
      "net_r":sum(t["net_r"] for t in ts),"max_drawdown_net_usd":max_dd([t["net_usd"] for t in ts])}
def simulate(bars,profiles,side):
    ts=[]; opened=None
    for i in range(1,len(bars)):
        b=bars[i]
        if opened is not None:
            hit=resolve(opened,b)
            if hit: ts.append(finish(opened,b,*hit)); opened=None
            continue
        c=find_reclaim(i,bars,profiles,side)
        if c is None: continue
        qty=quantity(c["entry"]); dist=abs(c["entry"]-c["stop"])
        if dist<=0: continue
        c.update({"strategy":"V6-A" if side=="LONG" else "V6-B","quantity_btc":qty,"notional_usd":qty*c["entry"],"risk_distance":dist,"risk_usd":qty*dist,"tick_size_usd":TICK_SIZE_USD})
        opened=c
    return {"trades":ts,"open_trade_at_end":opened}
def pf_text(x):
    if x=="INF": return "∞"
    return f"{x:.3f}" if isinstance(x,(int,float)) else "—"

def main():
    raw,rp=fetch_data(); bars,profiles=normalize(raw,rp)
    if len(bars)<9686: raise RuntimeError(f"Expected >=9686 BTCUSD bars; got {len(bars)}")
    if len(profiles)!=200: raise RuntimeError(f"Expected exactly 200 eligible V1.7 profiles; got {len(profiles)}")
    results={}
    for tag,side in VARIANTS:
        r=simulate(bars,profiles,side); results[tag]={"metrics":metrics(r["trades"]),"trade_ledger":r["trades"],"open_trade_at_end":r["open_trade_at_end"]}
    start=bars[0]["time"].isoformat(); end=bars[-1]["time"].isoformat()
    lines=["# BTCUSD AMT V6 — Inflection Point / Trap Reclaim","",f"- {len(bars):,} gap-free BTCUSD 30m PRICE candles; {len(profiles)} eligible complete V1.7 profiles.",f"- UTC span: {start} to {end}.",
      f"- Candles from source branch {SOURCE_BRANCH}; profiles from production branch {PROFILE_BRANCH}.",
      "- Prior UTC session V1.7 profile, matching V5; POC midpoint of stored POC bounds.",
      "- Long: previous close >= VAL, trap closes below VAL, first strict close inside VAL/VAH within next 1-3 candles.",
      "- Short: previous close <= VAH, trap closes above VAH, first strict close inside VAL/VAH within next 1-3 candles.",
      f"- Entry at reclaim close; structural stop at trap low/high +/- {TICK_SIZE_USD:.2f} USD; target POC.",
      "- No EMA/slope/regime filter, no ATR stop, no time stop. Exit checks start on the bar after entry.",
      f"- Fixed notional {FIXED_NOTIONAL_USD:,.0f} USD; maker {MAKER_FEE_PER_SIDE*100:.4f}% per side + {GST_ON_FEE*100:.0f}% GST on fee (effective {fee_rate()*100:.5f}% per side).",
      "- One position per variant; stop-first if stop and target both hit; no re-entry on exit bar.",
      "- $0 real capital; SHADOW_ONLY; both Neon connections and transactions READ ONLY.","",
      "## Results","","| Variant | Trades | Win Rate | PF (gross R) | Gross R | Net USD | Max DD net USD | Fees USD |","|---|---:|---:|---:|---:|---:|---:|---:|"]
    for tag,_ in VARIANTS:
        m=results[tag]["metrics"]
        lines.append(f'| {tag} | {m["total_trades"]} | {m["win_rate_pct"]:.2f}% | {pf_text(m["profit_factor_gross_r"])} | {m["gross_r"]:+.3f} R | {m["net_usd"]:+,.2f} | {m["max_drawdown_net_usd"]:,.2f} | {m["fees_usd"]:,.2f} |')
    lines += ["","## Trade ledger",""]
    for tag,_ in VARIANTS:
        lines += [f"### {tag}","","| Entry UTC | Trap UTC | Delay | Entry | Stop | POC | Exit UTC | Exit | Reason | Gross R | Net USD |","|---|---|---:|---:|---:|---:|---|---:|---|---:|---:|"]
        ts=results[tag]["trade_ledger"]
        if not ts: lines.append("| — | — | — | — | — | — | — | — | No closed trades | — | — |")
        for t in ts: lines.append(f'| {t["entry_time"]} | {t["trap_time"]} | {t["reclaim_bars"]} | {t["entry"]:.2f} | {t["stop"]:.2f} | {t["target"]:.2f} | {t["exit_time"]} | {t["exit_price"]:.2f} | {t["exit_reason"]} | {t["gross_r"]:+.3f} | {t["net_usd"]:+,.2f} |')
        if results[tag]["open_trade_at_end"]: lines += ["","Open trade at dataset end (excluded from closed metrics):",json.dumps(results[tag]["open_trade_at_end"],indent=2)]
        lines.append("")
    OUT.mkdir(parents=True,exist_ok=True); (OUT/"report.md").write_text("\n".join(lines)+"\n",encoding="utf-8")
    payload={"version":6,"symbol":"BTCUSD","resolution":"30m","read_only":True,"capital_mode":"SHADOW_ONLY","real_capital_usd":0,
      "fixed_notional_usd":FIXED_NOTIONAL_USD,"maker_fee_per_side":MAKER_FEE_PER_SIDE,"gst_on_fee":GST_ON_FEE,"effective_fee_per_side":fee_rate(),
      "tick_size_usd":TICK_SIZE_USD,"max_reclaim_bars":MAX_RECLAIM_BARS,"source_branch":SOURCE_BRANCH,"profile_branch":PROFILE_BRANCH,
      "data":{"start_utc":start,"end_utc":end,"bars":len(bars),"gaps":0,"eligible_profiles":len(profiles)},"variants":results}
    (OUT/"results.json").write_text(json.dumps(payload,indent=2,default=str,allow_nan=False),encoding="utf-8")
    print("\n".join(lines)); print("Artifacts:",OUT.resolve())
if __name__=="__main__": main()
