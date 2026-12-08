"""V8 BTCUSD stop-hunt reclaim backtest. Neon queries are SELECT-only."""
import os,json,math
from pathlib import Path
from datetime import datetime,date,timedelta,timezone
from urllib.parse import urlparse
import psycopg
from psycopg.rows import dict_row
SRC="br-lingering-grass-ao07mgrx"; PROD="br-snowy-water-aog0ilqw"
SH="ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech"
PH="ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech"
DB="amt_research"; ROLE="amt_dashboard_ro"; N=10000.; FEE=.0005*1.18
LOOKBACK=24; BUFFER=.50; OUT=Path(os.getenv("BACKTEST_OUTPUT_DIR","backtest-output"))

def connect(env,host):
 d=os.environ.get(env,""); u=urlparse(d)
 if not d or u.hostname!=host or u.path.lstrip("/")!=DB: raise RuntimeError(env+" missing or endpoint mismatch")
 c=psycopg.connect(d,autocommit=False,row_factory=dict_row,connect_timeout=20,
  options="-c default_transaction_read_only=on",application_name="btc_v8_research_ro")
 with c.cursor() as q:
  q.execute("SET TRANSACTION READ ONLY")
  q.execute("SELECT current_database() db,current_user role,session_user sr,current_setting('transaction_read_only') ro")
  x=q.fetchone()
 if (x["db"],x["role"],x["sr"],str(x["ro"]).lower())!=(DB,ROLE,ROLE,"on"):
  c.close(); raise RuntimeError("Read-only identity validation failed for "+env)
 return c

def fetch():
 s=connect("V17_SOURCE_READONLY_DATABASE_URL",SH); p=connect("V17_PROD_TARGET_READONLY_DATABASE_URL",PH)
 try:
  with s.cursor() as q:
   q.execute("""SELECT candle_time,open_value,high_value,low_value,close_value FROM research.delta_candles
    WHERE symbol='BTCUSD' AND series_type='PRICE' AND resolution='30m' AND source='delta_india' AND candle_time <= TIMESTAMPTZ '2026-12-08 19:30:00+00' ORDER BY candle_time"""); b=q.fetchall()
  with p.cursor() as q:
   q.execute("""SELECT session_date,poc_lower,poc_upper,val_lower FROM amt_engine_v17.session_profiles
    WHERE symbol='BTCUSD' AND method_version='AMT_ENGINE_V1.7' AND source='delta_india'
    AND profile_status='COMPLETE' AND is_complete IS TRUE AND expected_bars=48 AND observed_bars=48
    AND missing_slots=0 AND duplicate_slots=0 AND invalid_slots=0 AND out_of_session_count=0 ORDER BY session_date"""); prof=q.fetchall()
  s.rollback(); p.rollback(); return b,prof
 finally: s.close(); p.close()

def norm(raw,rp):
 b=[]
 for r in raw:
  t=r["candle_time"]; t=t.astimezone(timezone.utc) if isinstance(t,datetime) else datetime.fromisoformat(str(t).replace("Z","+00:00")).astimezone(timezone.utc)
  x={"time":t,"open":float(r["open_value"]),"high":float(r["high_value"]),"low":float(r["low_value"]),"close":float(r["close_value"])}
  if not all(math.isfinite(x[k]) for k in ("open","high","low","close")) or x["high"]<max(x["open"],x["close"],x["low"]) or x["low"]>min(x["open"],x["close"],x["high"]): raise RuntimeError("Invalid OHLC")
  b.append(x)
 for a,z in zip(b,b[1:]):
  if z["time"]-a["time"]!=timedelta(minutes=30): raise RuntimeError("30m gap/duplicate")
 p={}
 for r in rp:
  d=r["session_date"] if isinstance(r["session_date"],date) else date.fromisoformat(str(r["session_date"]))
  val=float(r["val_lower"]); poc=(float(r["poc_lower"])+float(r["poc_upper"]))/2
  if not math.isfinite(val) or not math.isfinite(poc) or val>=poc or d in p: raise RuntimeError("Invalid/duplicate profile "+str(d))
  p[d]={"VAL":val,"POC":poc}
 return b,p

def signals(b,p):
 n=len(b); ema=[None]*n; tr=[None]*n; atr=[None]*n; sl=[None]*n; ema[0]=b[0]["close"]
 for i in range(1,n): ema[i]=.1*b[i]["close"]+.9*ema[i-1]
 for i,x in enumerate(b): tr[i]=x["high"]-x["low"] if i==0 else max(x["high"]-x["low"],abs(x["high"]-b[i-1]["close"]),abs(x["low"]-b[i-1]["close"]))
 if n>=20:
  atr[19]=sum(tr[:20])/20
  for i in range(20,n): atr[i]=(19*atr[i-1]+tr[i])/20
 for i in range(22,n):
  if atr[i] and atr[i]>0: sl[i]=(ema[i]-ema[i-3])/(atr[i]*3)
 out=[]
 for i in range(LOOKBACK,n):
  lv=p.get(b[i]["time"].date()-timedelta(days=1))
  if lv is None or sl[i] is None: continue
  prior=min(x["low"] for x in b[i-LOOKBACK:i])
  if b[i]["low"]>=prior or b[i]["close"]<=lv["VAL"] or sl[i]<=-.12: continue
  entry=b[i]["close"]; stop=b[i]["low"]-BUFFER; risk=entry-stop
  if risk>0: out.append({"i":i,"signal_time":b[i]["time"].isoformat(),"sweep_low":b[i]["low"],"prior_24_low":prior,"VAL":lv["VAL"],"POC":lv["POC"],"slope":sl[i],"entry":entry,"stop":stop,"risk_distance":risk,"risk_usd":N/entry*risk})
 return out

def drawdown(xs):
 eq=peak=dd=0.
 for x in xs: eq+=x; peak=max(peak,eq); dd=max(dd,peak-eq)
 return dd

def run(b,ss,variant):
 by={s["i"]:s for s in ss}; pos=None; ts=[]
 for i in range(LOOKBACK,len(b)):
  x=b[i]
  if pos:
   sh=x["low"]<=pos["stop"]; th=x["high"]>=pos["target"]
   if sh or th:
    px=pos["stop"] if sh else pos["target"]; gross=(px-pos["entry"])*pos["qty"]; fees=(pos["entry"]+px)*pos["qty"]*FEE
    ts.append({**pos,"exit_time":x["time"].isoformat(),"exit_price":px,"exit_reason":"STOP_FIRST_BOTH_HIT" if sh and th else ("STOP" if sh else "TARGET"),"gross_usd":gross,"fees_usd":fees,"net_usd":gross-fees,"gross_r":gross/pos["risk_usd"],"win":gross-fees>0})
    pos=None
   continue
  s=by.get(i)
  if not s: continue
  if variant=="V8-A":
   target=s["POC"]
   if target<=s["entry"]: continue
  else: target=s["entry"]+2*s["risk_distance"]
  pos={**s,"variant":variant,"qty":N/s["entry"],"target":target,"target_r":(target-s["entry"])/s["risk_distance"]}
 return ts,pos

def summary(ts):
 gp=sum(t["gross_usd"] for t in ts if t["gross_usd"]>0); gl=abs(sum(t["gross_usd"] for t in ts if t["gross_usd"]<0))
 return {"trades":len(ts),"wins":sum(t["win"] for t in ts),"win_rate_pct":100*sum(t["win"] for t in ts)/len(ts) if ts else 0.,"profit_factor":gp/gl if gl else ("INF" if gp else None),"gross_r":sum(t["gross_r"] for t in ts),"gross_usd":sum(t["gross_usd"] for t in ts),"net_usd":sum(t["net_usd"] for t in ts),"max_drawdown_net_usd":drawdown([t["net_usd"] for t in ts]),"fees_usd":sum(t["fees_usd"] for t in ts)}

def main():
 raw,rp=fetch(); b,p=norm(raw,rp)
 if len(b)!=9688 or len(p)!=200: raise RuntimeError(f"Expected 9688 candles and 200 profiles; got {len(b)} and {len(p)}")
 ss=signals(b,p); results={}
 for v in ("V8-A","V8-B"):
  ts,op=run(b,ss,v); results[v]={"metrics":summary(ts),"open_position_at_end":op,"trades_ledger":ts}
 report={"strategy":"V8 Stop Hunt Reclaim","symbol":"BTCUSD","resolution":"30m","capital_mode":"SHADOW_ONLY","real_capital_usd":0,"fixed_notional_usd":N,"fee":{"taker_per_side_pct":.05,"gst_on_fee_pct":18,"effective_per_side_pct":FEE*100},"dataset":{"candles":len(b),"first_utc":b[0]["time"].isoformat(),"last_utc":b[-1]["time"].isoformat(),"profiles":len(p),"gaps":0,"source_branch":SRC,"profile_branch":PROD},"rules":{"sweep":"low < minimum low of preceding 24 candles","reclaim":"close > prior UTC session V1.7 val_lower","regime":"normalized EMA19 slope > -0.12","slope":"(EMA19[t]-EMA19[t-3])/(ATR20[t]*3)","EMA19":"alpha 0.10, seeded at first close","ATR20":"Wilder, seeded by first 20 true ranges","entry":"market buy at signal candle close","stop":"signal candle low - $0.50","V8-A":"prior UTC session POC midpoint; skip if POC <= entry","V8-B":"2R","execution":"one position at a time per variant; exits start next candle; stop-first; no same-bar re-entry"},"signal_count":len(ss),"results":results}
 OUT.mkdir(parents=True,exist_ok=True); (OUT/"v8_results.json").write_text(json.dumps(report,indent=2,default=lambda x:x.isoformat() if isinstance(x,datetime) else str(x),allow_nan=False))
 lines=["# BTCUSD V8 — Stop Hunt Reclaim","",f"- {len(b):,} gap-free 30m candles; {b[0]['time'].isoformat()} to {b[-1]['time'].isoformat()}; {len(p)} complete V1.7 profiles.",f"- Candles from {SRC}; profiles from {PROD}.","- VAL = prior UTC session val_lower; POC = midpoint of prior session POC row.","- Sweep strictly below the preceding 24 candle lows; close strictly above VAL; normalized EMA19 slope > -0.12.","- EMA19 alpha 0.10; ATR20 Wilder; slope = (EMA19[t]-EMA19[t-3])/(ATR20[t]*3).","- Market entry at signal close; stop = sweep candle low - USD 0.50; fixed USD 10,000 notional.",f"- Taker fee 0.05% per side + 18% GST on fee = {FEE*100:.3f}% effective per side.","- One position at a time per variant; exit checks start next candle; stop-first; no same-bar re-entry.","- V8-A skips signals when POC <= entry. Open end-of-window positions excluded.","- USD 0 real capital; SHADOW_ONLY; Neon access SELECT-only.","","| Variant | Trades | Win Rate | PF gross USD | Gross R | Net USD | Max DD | Fees |","|---|---:|---:|---:|---:|---:|---:|---:|"]
 for v in ("V8-A","V8-B"):
  m=results[v]["metrics"]; pf="INF" if m["profit_factor"]=="INF" else ("—" if m["profit_factor"] is None else f"{m['profit_factor']:.3f}")
  lines.append(f"| {v} | {m['trades']} | {m['win_rate_pct']:.2f}% | {pf} | {m['gross_r']:+.3f}R | USD {m['net_usd']:+,.2f} | USD {m['max_drawdown_net_usd']:,.2f} | USD {m['fees_usd']:,.2f} |")
 lines += ["",f"Qualifying signal candles: {len(ss)}."]
 (OUT/"v8_report.md").write_text("\n".join(lines)+"\n"); print("\n".join(lines))

if __name__=="__main__": main()
