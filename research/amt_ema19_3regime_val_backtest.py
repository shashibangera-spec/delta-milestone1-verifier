#!/usr/bin/env python3
"""Read-only BTCUSD EMA19 / Wilder ATR20 Version 2 backtest."""
import json,math,os
from datetime import date,datetime,timedelta,timezone
from pathlib import Path
from urllib.parse import urlparse
import psycopg
from psycopg.rows import dict_row
SOURCE_BRANCH="br-lingering-grass-ao07mgrx"; PRODUCTION_BRANCH="br-snowy-water-aog0ilqw"
SOURCE_HOST="ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech"; PRODUCTION_HOST="ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech"
ROLE="amt_dashboard_ro"; DB="amt_research"; ALPHA=.10; ATR_N=20; THRESHOLD=.12; TARGET_MULTS=(1.5,2.0,2.5); MAX_HOLD=12
OUT=Path(os.getenv("BACKTEST_OUTPUT_DIR","backtest-output"))
def connect_ro(env,host):
 dsn=os.environ.get(env,"")
 if not dsn: raise RuntimeError("Missing secret mapping: "+env)
 p=urlparse(dsn)
 if p.scheme not in ("postgres","postgresql") or p.hostname!=host or p.path.lstrip("/")!=DB: raise RuntimeError(env+" endpoint mismatch")
 c=psycopg.connect(dsn,autocommit=False,row_factory=dict_row,options="-c default_transaction_read_only=on",connect_timeout=20,application_name="amt_ema19_v2_readonly_backtest")
 try:
  with c.cursor() as q:
   q.execute("SET TRANSACTION READ ONLY"); q.execute("SELECT current_database() db,current_user role,session_user session_role,current_setting('transaction_read_only') ro"); x=q.fetchone()
  if x["db"]!=DB or x["role"]!=ROLE or x["session_role"]!=ROLE or str(x["ro"]).lower()!="on": raise RuntimeError(env+" identity/read-only check failed")
  return c
 except Exception: c.close(); raise
def fetch_data():
 s=connect_ro("V17_SOURCE_READONLY_DATABASE_URL",SOURCE_HOST); p=connect_ro("V17_PROD_TARGET_READONLY_DATABASE_URL",PRODUCTION_HOST)
 try:
  with s.cursor() as q: q.execute("SELECT candle_time,open_value,high_value,low_value,close_value FROM research.delta_candles WHERE symbol='BTCUSD' AND series_type='PRICE' AND resolution='30m' ORDER BY candle_time"); bars=q.fetchall()
  with p.cursor() as q: q.execute("SELECT session_date,poc_lower,poc_upper,vah_upper,val_lower FROM amt_engine_v17.session_profiles WHERE symbol='BTCUSD' AND method_version='AMT_ENGINE_V1.7' AND source='delta_india' AND profile_status='COMPLETE' AND is_complete IS TRUE AND expected_bars=48 AND observed_bars=48 AND missing_slots=0 AND duplicate_slots=0 AND invalid_slots=0 AND out_of_session_count=0 ORDER BY session_date"); profiles=q.fetchall()
  s.rollback(); p.rollback(); return bars,profiles
 finally: s.close(); p.close()
def dt(v): return v.astimezone(timezone.utc) if isinstance(v,datetime) else datetime.fromisoformat(str(v).replace("Z","+00:00")).astimezone(timezone.utc)
def normalize(raw,prows):
 bars=[]
 for r in raw:
  b={"time":dt(r["candle_time"]),"open":float(r["open_value"]),"high":float(r["high_value"]),"low":float(r["low_value"]),"close":float(r["close_value"])}
  if not all(math.isfinite(b[k]) for k in ("open","high","low","close")): raise RuntimeError("non-finite OHLC")
  if b["high"]<max(b["open"],b["close"],b["low"]) or b["low"]>min(b["open"],b["close"],b["high"]): raise RuntimeError("invalid OHLC geometry")
  bars.append(b)
 for a,b in zip(bars,bars[1:]):
  if b["time"]<=a["time"]: raise RuntimeError("duplicate candle timestamp")
 profiles={}
 for r in prows:
  d=r["session_date"] if isinstance(r["session_date"],date) else date.fromisoformat(str(r["session_date"]))
  val=float(r["val_lower"]); poc=(float(r["poc_lower"])+float(r["poc_upper"]))/2; vah=float(r["vah_upper"])
  if not val<poc<vah: raise RuntimeError("invalid stored VA levels "+str(d))
  profiles[d]={"VAL":val,"POC":poc,"VAH":vah}
 return bars,profiles
def indicators(bars):
 emas=[];atrs=[];ema=None;trs=[];atr=None
 for i,b in enumerate(bars):
  ema=b["close"] if ema is None else ALPHA*b["close"]+(1-ALPHA)*ema;emas.append(ema)
  pc=bars[i-1]["close"] if i else None
  tr=b["high"]-b["low"] if pc is None else max(b["high"]-b["low"],abs(b["high"]-pc),abs(b["low"]-pc));trs.append(tr)
  if i==ATR_N-1: atr=sum(trs[:ATR_N])/ATR_N
  elif i>=ATR_N: atr=(atr*(ATR_N-1)+tr)/ATR_N
  atrs.append(atr)
 return emas,atrs
def regime(i,bars,emas,atrs,threshold=THRESHOLD):
 if i<2 or atrs[i-1] is None or atrs[i-1]<=0:return None,None
 j=i-1;slope=(emas[j]-emas[j-1])/atrs[j];close=bars[j]["close"]
 if slope>=threshold and close>emas[j]:return "GREEN",slope
 if slope<=-threshold and close<emas[j]:return "RED",slope
 return "YELLOW",slope
def entries(reg,b,prev,lv):
 val,poc,vah=lv["VAL"],lv["POC"],lv["VAH"]
 if reg=="YELLOW":return []
 if reg=="GREEN":
  c=[]
  if prev>poc and b["low"]<=poc:c.append(("POC Long","LONG",poc,vah,"LEVEL"))
  if prev>val and b["low"]<=val:c.append(("VAL Long","LONG",val,poc,"LEVEL"))
  return sorted(c,key=lambda x:abs(prev-x[2]))[:1]
 if reg=="RED" and prev<poc and b["high"]>=poc:return [("POC Short","SHORT",poc,val,"LEVEL")]
 return []
def breakout_signal(i,bars,reg,lv):return reg=="GREEN" and i>=2 and bars[i-1]["close"]>lv["VAH"] and bars[i-2]["close"]<=lv["VAH"]
def resolve(t,b):
 if t["side"]=="LONG":sh=b["low"]<=t["stop"];th=b["high"]>=t["target"]
 else:sh=b["high"]>=t["stop"];th=b["low"]<=t["target"]
 if sh:return t["stop"],"STOP_FIRST_BOTH_HIT" if th else "STOP"
 if th:return t["target"],"TARGET"
 return None
def finish(t,b,px,why):
 pts=px-t["entry"] if t["side"]=="LONG" else t["entry"]-px
 return {**t,"exit_time":b["time"].isoformat(),"exit_price":px,"exit_reason":why,"gross_points_per_btc":pts,"gross_usd_per_1_btc":pts,"gross_r":pts/t["risk"],"win":pts>0}
def simulate(bars,profiles,emas,atrs,mult):
 done=[];opened=None;missing=0;counts={}
 for i in range(2,len(bars)):
  b=bars[i];prev=bars[i-1];lv=profiles.get(b["time"].date()-timedelta(days=1))
  if lv is None:missing+=1
  if opened is not None:
   x=resolve(opened,b)
   if x:done.append(finish(opened,b,*x));opened=None
   elif opened["setup"]=="VAH Breakout Long" and i-opened["entry_index"]+1>=MAX_HOLD:done.append(finish(opened,b,b["close"],"TIMEOUT_12_BARS"));opened=None
   continue
  if lv is None or atrs[i-1] is None or atrs[i-1]<=0:continue
  reg,slope=regime(i,bars,emas,atrs,THRESHOLD)
  if reg is None or reg=="YELLOW":continue
  cs=[]
  if reg=="GREEN" and breakout_signal(i,bars,reg,lv):
   entry=b["open"];stop=lv["VAH"]-atrs[i-1];risk=entry-stop
   if risk>0:cs=[("VAH Breakout Long","LONG",entry,entry+mult*risk,"BREAKOUT",stop)]
  if not cs:cs=entries(reg,b,prev["close"],lv)
  if not cs:continue
  setup,side,entry,target,kind,*over=cs[0]
  stop=over[0] if over else (entry-atrs[i-1] if side=="LONG" else entry+atrs[i-1])
  risk=entry-stop if side=="LONG" else stop-entry
  if risk<=0 or (side=="LONG" and target<=entry) or (side=="SHORT" and target>=entry):continue
  t={"regime":reg,"setup":setup,"side":side,"entry":entry,"target":target,"stop":stop,"risk":risk,"entry_time":b["time"].isoformat(),"entry_index":i,"norm_slope":slope,"threshold":THRESHOLD,"target_multiple":mult if setup=="VAH Breakout Long" else None}
  counts[setup]=counts.get(setup,0)+1;x=resolve(t,b)
  if x:done.append(finish(t,b,*x))
  else:opened=t
 return {"trades":done,"open_trade":opened,"missing_profile_bars":missing,"setup_entries":counts}
def stats(ts):
 rs=[t["gross_r"] for t in ts];pts=[t["gross_points_per_btc"] for t in ts];wins=[x for x in rs if x>0];losses=[x for x in rs if x<0]
 eq=peak=dd=0.
 for x in rs:eq+=x;peak=max(peak,eq);dd=max(dd,peak-eq)
 gp=sum(wins);gl=abs(sum(losses))
 return {"total_trades":len(ts),"wins":len(wins),"losses":len(losses),"win_rate_pct":100*len(wins)/len(ts) if ts else 0.,"total_gross_r":sum(rs),"gross_profit_r":gp,"gross_loss_r":gl,"total_gross_points":sum(pts),"total_gross_usd_per_1_btc":sum(pts),"profit_factor":gp/gl if gl else ("INF" if gp else None),"average_r":sum(rs)/len(rs) if rs else 0.,"max_drawdown_r":dd}
SETUPS=("POC Long","VAL Long","VAH Breakout Long","POC Short")
def grouped(ts):return {k:stats([t for t in ts if t["setup"]==k]) for k in SETUPS}
def table(title,m):
 lines=["## "+title,"","| Metric | Value |","|---|---:|"]
 for name,key,fmt in [("Total Trades","total_trades","{:d}"),("Win Rate","win_rate_pct","{:.2f}%"),("Profit Factor","profit_factor","{}"),("Gross P/L","total_gross_r","{:+.2f} R"),("Gross P/L USD / 1 BTC","total_gross_usd_per_1_btc","{:+,.2f} USD"),("Max DD","max_drawdown_r","{:.2f} R"),("Average R","average_r","{:+.3f} R")]:
  v=m[key];lines.append("| "+name+" | "+("∞" if v=="INF" else fmt.format(v) if v is not None else "—")+" |")
 return lines
def main():
 raw,prows=fetch_data();bars,profiles=normalize(raw,prows)
 if len(bars)<ATR_N+3:raise RuntimeError("insufficient history")
 gaps=sum(b["time"]-a["time"]!=timedelta(minutes=30) for a,b in zip(bars,bars[1:]));emas,atrs=indicators(bars);runs={}
 lines=["# BTCUSD EMA19 / Wilder ATR20 / stored V1.7 value-area — Version 2 Backtest","",f"- UTC candles: {bars[0]['time'].isoformat()} to {bars[-1]['time'].isoformat()}",f"- Completed OHLC bars: {len(bars):,}; timestamp gaps: {gaps}",f"- Eligible complete V1.7 profiles: {len(profiles):,}",f"- Fixed regime threshold ±{THRESHOLD:.2f}; EMA alpha .10; ATR20 Wilder seeded SMA","- Prior closed bar t−1; YELLOW disabled; fees/slippage zero; SHADOW_ONLY, $0 capital.","- Stop-first if same-bar stop/target collision; no re-entry on exit candle.","- Breakout entry at current open; maximum hold 12 bars, timeout at close after resolving barriers.",""]
 for mult in TARGET_MULTS:
  key=f"{mult:.1f}R";res=simulate(bars,profiles,emas,atrs,mult);summary=stats(res["trades"]);by=grouped(res["trades"])
  runs[key]={"summary":summary,"by_setup":by,"trades":res["trades"],"open_trade_at_end":res["open_trade"],"missing_profile_bars":res["missing_profile_bars"],"setup_entries":res["setup_entries"]}
  lines+=table("Breakout target sensitivity "+key,summary)+["","### Setup breakdown — "+key,"","| Setup | Trades | Win % | PF | Gross R | Gross USD (1 BTC) | Max DD R |","|---|---:|---:|---:|---:|---:|---:|"]
  for setup,v in by.items():
   pf="∞" if v["profit_factor"]=="INF" else (str(v["profit_factor"]) if v["profit_factor"] is not None else "—")
   lines.append(f"| {setup} | {v['total_trades']} | {v['win_rate_pct']:.2f}% | {pf} | {v['total_gross_r']:+.2f} | {v['total_gross_usd_per_1_btc']:+,.2f} | {v['max_drawdown_r']:.2f} |")
  lines.append("")
 lines+=["## Rules summary","- GREEN slope ≥ +.12 and prior close above EMA19: POC long from above, target VAH; VAL long from above, target POC; VAH breakout crossing qualifier Close[t−1]>VAH and Close[t−2]≤VAH, enter Open[t], stop VAH−ATR20[t−1], target specified multiple.","- RED slope ≤ −.12 and prior close below EMA19: POC short from below only, target VAL, stop POC+ATR20[t−1]. VAH short removed.","- YELLOW no trades/fades. Level entries use ATR20[t−1] stop distance. Breakout time exit at 12th bar close if no barrier triggered.","- Separate single-position simulations per target multiple; any open position at dataset end excluded from closed stats and retained in JSON.","- USD/points are gross per 1 BTC; descriptive research, not execution-ready."]
 OUT.mkdir(parents=True,exist_ok=True);(OUT/"report.md").write_text("\n".join(lines)+"\n",encoding="utf-8")
 payload={"read_only":True,"capital_mode":"SHADOW_ONLY","real_capital_usd":0,"symbol":"BTCUSD","resolution":"30m","source_branch":SOURCE_BRANCH,"profile_branch":PRODUCTION_BRANCH,"version":2,"data":{"start_utc":bars[0]["time"].isoformat(),"end_utc":bars[-1]["time"].isoformat(),"completed_bars":len(bars),"timestamp_gaps":gaps,"eligible_stored_profiles":len(profiles)},"fixed_threshold":THRESHOLD,"breakout_target_sensitivity":runs}
 (OUT/"results.json").write_text(json.dumps(payload,indent=2,default=str,allow_nan=False),encoding="utf-8");print("\n".join(lines));print("Artifacts:",OUT.resolve())
if __name__=="__main__":main()
