"""V6-C BTCUSD AMT VAL maker-reclaim backtest; Neon SELECT-only."""
import json, math, os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
import psycopg
from psycopg.rows import dict_row
SOURCE_BRANCH="br-lingering-grass-ao07mgrx"; PROFILE_BRANCH="br-snowy-water-aog0ilqw"
SOURCE_HOST="ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech"; PROFILE_HOST="ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech"
ROLE="amt_dashboard_ro"; DB="amt_research"; FIXED_NOTIONAL_USD=10000.0
MAKER_FEE_PER_SIDE=.0004; GST_ON_FEE=.18; TICK_SIZE_USD=.50
MAX_RECLAIM_BARS=3; LIMIT_LIFETIME_BARS=3; TARGET_R=1.5
OUT=Path(os.getenv("BACKTEST_OUTPUT_DIR","backtest-output"))
def connect_ro(env,host):
 dsn=os.environ.get(env,"")
 if not dsn: raise RuntimeError("Missing secret mapping: "+env)
 u=urlparse(dsn)
 if u.scheme not in ("postgres","postgresql") or u.hostname!=host or u.path.lstrip("/")!=DB: raise RuntimeError(env+" endpoint mismatch")
 c=psycopg.connect(dsn,autocommit=False,row_factory=dict_row,options="-c default_transaction_read_only=on",connect_timeout=20,application_name="btc_v6c_val_maker_readonly")
 try:
  with c.cursor() as q:
   q.execute("SET TRANSACTION READ ONLY")
   q.execute("SELECT current_database() db,current_user role,session_user session_role,current_setting('transaction_read_only') ro"); x=q.fetchone()
  if x["db"]!=DB or x["role"]!=ROLE or x["session_role"]!=ROLE or str(x["ro"]).lower()!="on": raise RuntimeError(env+" identity/read-only check failed")
  return c
 except Exception: c.close(); raise
def fetch_data():
 s=connect_ro("V17_SOURCE_READONLY_DATABASE_URL",SOURCE_HOST); p=connect_ro("V17_PROD_TARGET_READONLY_DATABASE_URL",PROFILE_HOST)
 try:
  with s.cursor() as q:
   q.execute("""SELECT candle_time,open_value,high_value,low_value,close_value FROM research.delta_candles WHERE symbol='BTCUSD' AND series_type='PRICE' AND resolution='30m' ORDER BY candle_time"""); bars=q.fetchall()
  with p.cursor() as q:
   q.execute("""SELECT session_date,poc_lower,poc_upper,vah_upper,val_lower FROM amt_engine_v17.session_profiles WHERE symbol='BTCUSD' AND method_version='AMT_ENGINE_V1.7' AND source='delta_india' AND profile_status='COMPLETE' AND is_complete IS TRUE AND expected_bars=48 AND observed_bars=48 AND missing_slots=0 AND duplicate_slots=0 AND invalid_slots=0 AND out_of_session_count=0 ORDER BY session_date"""); profiles=q.fetchall()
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
def reclaim_signal(i,bars,profiles):
 for lag in range(1,MAX_RECLAIM_BARS+1):
  ti=i-lag
  if ti<=0: continue
  trap=bars[ti]; lv=profiles.get(trap["time"].date()-timedelta(days=1))
  if lv is None or not inside(bars[i]["close"],lv): continue
  if bars[ti-1]["close"]<lv["VAL"] or trap["close"]>=lv["VAL"]: continue
  if any(inside(bars[k]["close"],lv) for k in range(ti+1,i)): continue
  stop=trap["low"]-TICK_SIZE_USD
  if stop>=lv["VAL"]: continue
  return {"trap_index":ti,"trap_time":trap["time"].isoformat(),"trap_low":trap["low"],"reclaim_bars":lag,
   "reclaim_time":bars[i]["time"].isoformat(),"reclaim_index":i,"VAL":lv["VAL"],"POC":lv["POC"],"VAH":lv["VAH"],
   "entry":lv["VAL"],"stop":stop,"target":lv["VAL"]+TARGET_R*(lv["VAL"]-stop)}
 return None
def quantity(entry):
 if not math.isfinite(entry) or entry<=0: raise ValueError("entry must be positive finite")
 return FIXED_NOTIONAL_USD/entry
def fee_rate(): return MAKER_FEE_PER_SIDE*(1+GST_ON_FEE)
def finish(p,b,px,reason):
 gross=(px-p["entry"])*p["quantity_btc"]; fees=(p["entry"]*p["quantity_btc"]+px*p["quantity_btc"])*fee_rate(); net=gross-fees
 return {**p,"exit_time":b["time"].isoformat(),"exit_price":px,"exit_reason":reason,"gross_usd":gross,"fees_usd":fees,"net_usd":net,"gross_r":gross/p["risk_usd"],"net_r":net/p["risk_usd"],"win":gross>0}
def max_dd(values):
 eq=peak=dd=0.0
 for v in values: eq+=v; peak=max(peak,eq); dd=max(dd,peak-eq)
 return dd
def metrics(ts):
 rs=[t["gross_r"] for t in ts]; wins=sum(x for x in rs if x>0); losses=abs(sum(x for x in rs if x<0)); pf=wins/losses if losses else ("INF" if wins else None)
 return {"total_trades":len(ts),"wins":sum(t["win"] for t in ts),"win_rate_pct":100*sum(t["win"] for t in ts)/len(ts) if ts else 0.0,"profit_factor_gross_r":pf,"gross_r":sum(rs),"net_usd":sum(t["net_usd"] for t in ts),"fees_usd":sum(t["fees_usd"] for t in ts),"max_drawdown_net_usd":max_dd([t["net_usd"] for t in ts])}
def simulate(bars,profiles):
 trades=[]; pending=None; opened=None; i=1
 while i<len(bars):
  b=bars[i]
  if opened is not None:
   sh=b["low"]<=opened["stop"]; th=b["high"]>=opened["target"]
   if sh: trades.append(finish(opened,b,opened["stop"],"STOP_FIRST_BOTH_HIT" if th else "STOP")); opened=None
   elif th: trades.append(finish(opened,b,opened["target"],"TARGET")); opened=None
   i+=1; continue
  if pending is not None:
   age=i-pending["reclaim_index"]
   if age>LIMIT_LIFETIME_BARS: pending=None
   else:
    if b["low"]<=pending["entry"]:
     opened=pending; opened["fill_time"]=b["time"].isoformat()
     sh=b["low"]<=opened["stop"]; th=b["high"]>=opened["target"]
     if sh: trades.append(finish(opened,b,opened["stop"],"STOP_FIRST_BOTH_HIT" if th else "STOP")); opened=None
     elif th: trades.append(finish(opened,b,opened["target"],"TARGET")); opened=None
     pending=None; i+=1; continue
    if age==LIMIT_LIFETIME_BARS: pending=None
   i+=1; continue
  sig=reclaim_signal(i,bars,profiles)
  if sig is not None:
   qty=quantity(sig["entry"]); dist=sig["entry"]-sig["stop"]
   sig.update({"strategy":"V6-C","side":"LONG","quantity_btc":qty,"notional_usd":qty*sig["entry"],"risk_distance":dist,"risk_usd":qty*dist,"tick_size_usd":TICK_SIZE_USD,"limit_expiry_bars":LIMIT_LIFETIME_BARS})
   pending=sig
  i+=1
 return {"trades":trades,"pending_order_at_end":pending,"open_trade_at_end":opened}
def pf_text(x):
 if x=="INF": return "∞"
 return f"{x:.3f}" if isinstance(x,(int,float)) else "—"
def main():
 raw,rp=fetch_data(); bars,profiles=normalize(raw,rp)
 if len(bars)<9686: raise RuntimeError(f"Expected >=9686 BTCUSD bars; got {len(bars)}")
 if len(profiles)!=200: raise RuntimeError(f"Expected exactly 200 eligible V1.7 profiles; got {len(profiles)}")
 result=simulate(bars,profiles); m=metrics(result["trades"]); start=bars[0]["time"].isoformat(); end=bars[-1]["time"].isoformat()
 lines=["# BTCUSD AMT V6-C — VAL Maker Reclaim","",f"- {len(bars):,} gap-free BTCUSD 30m PRICE candles; {len(profiles)} eligible complete V1.7 profiles.",f"- UTC span: {start} to {end}.",f"- Candles from source branch {SOURCE_BRANCH}; profiles from production branch {PROFILE_BRANCH}.",
 "- Prior UTC session V1.7 profile; first strict reclaim close inside VAL/VAH within 1-3 bars after trap close below VAL.",
 "- Long only; no entry on reclaim candle. Buy limit exactly at VAL, active only on the next 3 completed 30m candles; fill iff low <= VAL; otherwise canceled and excluded.",
 f"- Stop: trap low - {TICK_SIZE_USD:.2f} USD; target: VAL + {TARGET_R:.1f}R, with R = VAL - stop.",
 f"- Fixed notional {FIXED_NOTIONAL_USD:,.0f} USD; maker fee {MAKER_FEE_PER_SIDE*100:.4f}% per side + {GST_ON_FEE*100:.0f}% GST on fee (effective {fee_rate()*100:.5f}% per side).",
 "- One pending order/position at a time; stop-first on same-bar fill/exit ambiguity; no re-entry on exit bar.",
 "- OHLC touch model: low <= VAL counts as a fill; OHLC cannot establish queue position or prove passive execution.",
 "- Same maker fee applied to stop exits as requested (optimistic; actual stop execution may be taker).",
 "- $0 real capital; SHADOW_ONLY; both Neon connections and transactions READ ONLY.","",
 "## Results","","| Trades | Win Rate | PF (gross R) | Gross R | Net USD | Max DD net USD | Fees USD |","|---:|---:|---:|---:|---:|---:|---:|",
 f'| {m["total_trades"]} | {m["win_rate_pct"]:.2f}% | {pf_text(m["profit_factor_gross_r"])} | {m["gross_r"]:+.3f} R | {m["net_usd"]:+,.2f} | {m["max_drawdown_net_usd"]:,.2f} | {m["fees_usd"]:,.2f} |',
 "","## Trade ledger","","| Reclaim UTC | Trap UTC | Delay | Limit | Stop | Target | Fill UTC | Exit UTC | Exit | Reason | Gross R | Net USD |","|---|---|---:|---:|---:|---:|---|---|---:|---|---:|---:|"]
 for t in result["trades"]: lines.append(f'| {t["reclaim_time"]} | {t["trap_time"]} | {t["reclaim_bars"]} | {t["entry"]:.2f} | {t["stop"]:.2f} | {t["target"]:.2f} | {t["fill_time"]} | {t["exit_time"]} | {t["exit_price"]:.2f} | {t["exit_reason"]} | {t["gross_r"]:+.3f} | {t["net_usd"]:+,.2f} |')
 if not result["trades"]: lines.append("| — | — | — | — | — | — | — | — | — | No closed trades | — | — |")
 lines += ["","Unfilled pending order at dataset end (excluded): "+("yes" if result["pending_order_at_end"] else "no"),"Open position at dataset end (excluded from closed-trade metrics): "+("yes" if result["open_trade_at_end"] else "no")]
 OUT.mkdir(parents=True,exist_ok=True); (OUT/"v6c_report.md").write_text("\\n".join(lines)+"\\n",encoding="utf-8")
 payload={"version":"V6-C","symbol":"BTCUSD","resolution":"30m","read_only":True,"capital_mode":"SHADOW_ONLY","real_capital_usd":0,"fixed_notional_usd":FIXED_NOTIONAL_USD,"maker_fee_per_side":MAKER_FEE_PER_SIDE,"gst_on_fee":GST_ON_FEE,"effective_fee_per_side":fee_rate(),"tick_size_usd":TICK_SIZE_USD,"max_reclaim_bars":MAX_RECLAIM_BARS,"limit_lifetime_bars":LIMIT_LIFETIME_BARS,"target_r":TARGET_R,"source_branch":SOURCE_BRANCH,"profile_branch":PROFILE_BRANCH,"data":{"start_utc":start,"end_utc":end,"bars":len(bars),"gaps":0,"eligible_profiles":len(profiles)},"metrics":m,"trades":result["trades"],"pending_order_at_end":result["pending_order_at_end"],"open_trade_at_end":result["open_trade_at_end"]}
 (OUT/"v6c_results.json").write_text(json.dumps(payload,indent=2,default=str,allow_nan=False),encoding="utf-8"); print("\\n".join(lines)); print("Artifacts:",OUT.resolve())
if __name__=="__main__": main()
