"""V5 read-only BTCUSD VAL Long target-sensitivity backtest."""
import json,math,os
from datetime import date,datetime,timedelta,timezone
from pathlib import Path
from urllib.parse import urlparse
import psycopg
from psycopg.rows import dict_row
SOURCE_BRANCH="br-lingering-grass-ao07mgrx";PRODUCTION_BRANCH="br-snowy-water-aog0ilqw"
SOURCE_HOST="ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech";PRODUCTION_HOST="ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech"
ROLE="amt_dashboard_ro";DB="amt_research";ALPHA=.10;ATR_N=20;THRESHOLD=.12;FIXED_NOTIONAL_USD=10000.;SIM_ACCOUNT_USD=100000.;MAKER_FEE=.0004;GST=.18
STOP_MULTIPLE=1.5;VARIANTS=(("V5-A","POC",None),("V5-B","R",1.5),("V5-C","R",2.0));SETUPS=("VAL Long",);OUT=Path(os.getenv("BACKTEST_OUTPUT_DIR","backtest-output"))
def connect_ro(env,host):
 dsn=os.environ.get(env,"")
 if not dsn:raise RuntimeError("Missing secret mapping: "+env)
 u=urlparse(dsn)
 if u.scheme not in ("postgres","postgresql") or u.hostname!=host or u.path.lstrip("/")!=DB:raise RuntimeError(env+" endpoint mismatch")
 c=psycopg.connect(dsn,autocommit=False,row_factory=dict_row,options="-c default_transaction_read_only=on",connect_timeout=20,application_name="amt_ema19_v5_readonly_backtest")
 try:
  with c.cursor() as q:
   q.execute("SET TRANSACTION READ ONLY");q.execute("SELECT current_database() db,current_user role,session_user session_role,current_setting('transaction_read_only') ro");x=q.fetchone()
  if x["db"]!=DB or x["role"]!=ROLE or x["session_role"]!=ROLE or str(x["ro"]).lower()!="on":raise RuntimeError(env+" identity/read-only check failed")
  return c
 except Exception:c.close();raise
def fetch_data():
 s=connect_ro("V17_SOURCE_READONLY_DATABASE_URL",SOURCE_HOST);p=connect_ro("V17_PROD_TARGET_READONLY_DATABASE_URL",PRODUCTION_HOST)
 try:
  with s.cursor() as q:q.execute("SELECT candle_time,open_value,high_value,low_value,close_value FROM research.delta_candles WHERE symbol='BTCUSD' AND series_type='PRICE' AND resolution='30m' ORDER BY candle_time");bars=q.fetchall()
  with p.cursor() as q:q.execute("SELECT session_date,poc_lower,poc_upper,vah_upper,val_lower FROM amt_engine_v17.session_profiles WHERE symbol='BTCUSD' AND method_version='AMT_ENGINE_V1.7' AND source='delta_india' AND profile_status='COMPLETE' AND is_complete IS TRUE AND expected_bars=48 AND observed_bars=48 AND missing_slots=0 AND duplicate_slots=0 AND invalid_slots=0 AND out_of_session_count=0 ORDER BY session_date");profiles=q.fetchall()
  s.rollback();p.rollback();return bars,profiles
 finally:s.close();p.close()
def dt(v):return v.astimezone(timezone.utc) if isinstance(v,datetime) else datetime.fromisoformat(str(v).replace("Z","+00:00")).astimezone(timezone.utc)
def normalize(raw,prows):
 bars=[]
 for r in raw:
  b={"time":dt(r["candle_time"]),"open":float(r["open_value"]),"high":float(r["high_value"]),"low":float(r["low_value"]),"close":float(r["close_value"])}
  if not all(math.isfinite(b[k]) for k in ("open","high","low","close")):raise RuntimeError("nonfinite OHLC")
  if b["high"]<max(b["open"],b["close"],b["low"]) or b["low"]>min(b["open"],b["close"],b["high"]):raise RuntimeError("invalid OHLC geometry")
  bars.append(b)
 for a,b in zip(bars,bars[1:]):
  if b["time"]<=a["time"]:raise RuntimeError("duplicate candle timestamp")
 profiles={}
 for r in prows:
  d=r["session_date"] if isinstance(r["session_date"],date) else date.fromisoformat(str(r["session_date"]));val=float(r["val_lower"]);poc=(float(r["poc_lower"])+float(r["poc_upper"]))/2;vah=float(r["vah_upper"])
  if not val<poc<vah:raise RuntimeError("invalid stored VA levels "+str(d))
  if d in profiles:raise RuntimeError("duplicate profile date "+str(d))
  profiles[d]={"VAL":val,"POC":poc,"VAH":vah}
 return bars,profiles
def indicators(bars):
 emas=[];atrs=[];trs=[];ema=atr=None
 for i,b in enumerate(bars):
  ema=b["close"] if ema is None else ALPHA*b["close"]+(1-ALPHA)*ema;emas.append(ema);pc=bars[i-1]["close"] if i else None
  tr=b["high"]-b["low"] if pc is None else max(b["high"]-b["low"],abs(b["high"]-pc),abs(b["low"]-pc));trs.append(tr)
  if i==ATR_N-1:atr=sum(trs[:ATR_N])/ATR_N
  elif i>=ATR_N:atr=(atr*(ATR_N-1)+tr)/ATR_N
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
 if reg!="GREEN":return []
 c=[]
 if prev>val and b["low"]<=val:c.append(("VAL Long","LONG",val,poc))
 return sorted(c,key=lambda x:abs(prev-x[2]))[:1]
def resolve(t,b):
 sh=b["low"]<=t["stop"] if t["side"]=="LONG" else b["high"]>=t["stop"];th=b["high"]>=t["target"] if t["side"]=="LONG" else b["low"]<=t["target"]
 if sh:return t["stop"],"STOP_FIRST_BOTH_HIT" if th else "STOP"
 if th:return t["target"],"TARGET"
 return None
def position_size(entry,notional_usd=FIXED_NOTIONAL_USD):
 if not math.isfinite(entry) or entry<=0:raise ValueError("entry price must be positive finite")
 return notional_usd/entry
def effective_fee_rate():return MAKER_FEE*(1+GST)
def finish(t,b,px,reason):
 points=px-t["entry"] if t["side"]=="LONG" else t["entry"]-px;gross_usd=points*t["position_size_btc"];risk=t["risk_usd"];gross_r=gross_usd/risk;qty=t["position_size_btc"];fees=(t["entry"]*qty+px*qty)*effective_fee_rate();net=gross_usd-fees
 return {**t,"exit_time":b["time"].isoformat(),"exit_price":px,"exit_reason":reason,"gross_r":gross_r,"gross_usd":gross_usd,"fees_usd":fees,"net_usd":net,"net_r":net/risk,"win":gross_r>0}
def simulate(bars,profiles,emas,atrs,target_mode,target_r):
 trades=[];opened=None;counts={s:0 for s in SETUPS};yellow=missing=0
 for i in range(2,len(bars)):
  b=bars[i];prev=bars[i-1];lv=profiles.get(b["time"].date()-timedelta(days=1))
  if lv is None:missing+=1
  if opened is not None:
   hit=resolve(opened,b)
   if hit:trades.append(finish(opened,b,*hit));opened=None
   continue
  if lv is None or atrs[i-1] is None or atrs[i-1]<=0:continue
  reg,slope=regime(i,bars,emas,atrs,THRESHOLD)
  if reg is None:continue
  if reg=="YELLOW":yellow+=1;continue
  opts=entries(reg,b,prev["close"],lv)
  if not opts:continue
  setup,side,entry,target_poc=opts[0];distance=atrs[i-1]*STOP_MULTIPLE;target=target_poc if target_mode=="POC" else entry+distance*target_r;stop=entry-distance if side=="LONG" else entry+distance;qty=position_size(entry);risk=qty*distance
  t={"setup":setup,"regime":reg,"side":side,"entry":entry,"target":target,"stop":stop,"stop_distance":distance,"atr_multiple":STOP_MULTIPLE,"target_variant":target_mode,"target_r_multiple":target_r,"position_size_btc":qty,"notional_usd":qty*entry,"risk_usd":risk,"entry_time":b["time"].isoformat(),"entry_index":i,"norm_slope":slope,"threshold":THRESHOLD}
  counts[setup]+=1;hit=resolve(t,b)
  if hit:trades.append(finish(t,b,*hit))
  else:opened=t
 return {"trades":trades,"open_trade_at_end":opened,"setup_entries":counts,"yellow_regime_bars":yellow,"missing_profile_bars":missing}
def drawdown(vals):
 eq=peak=dd=0.
 for v in vals:eq+=v;peak=max(peak,eq);dd=max(dd,peak-eq)
 return dd
def stats(ts):
 gr=[t["gross_r"] for t in ts];gu=[t["gross_usd"] for t in ts];nu=[t["net_usd"] for t in ts];wins=[x for x in gr if x>0];losses=[x for x in gr if x<0];gp=sum(wins);gl=abs(sum(losses));pf=gp/gl if gl else ("INF" if gp else None);netwins=sum(x for x in nu if x>0);netlosses=abs(sum(x for x in nu if x<0))
 return {"total_trades":len(ts),"win_rate_pct":100*len(wins)/len(ts) if ts else 0.,"profit_factor_gross_r":pf,"gross_pl_r":sum(gr),"gross_pl_usd":sum(gu),"fees_usd":sum(t["fees_usd"] for t in ts),"net_pl_usd":sum(nu),"net_pl_r":sum(t["net_r"] for t in ts),"average_gross_r":sum(gr)/len(ts) if ts else 0.,"average_net_r":sum(t["net_r"] for t in ts)/len(ts) if ts else 0.,"max_drawdown_net_usd":drawdown(nu),"max_drawdown_gross_usd":drawdown(gu),"profit_factor_net_usd":netwins/netlosses if netlosses else ("INF" if netwins else None)}
def pf_text(v):return "∞" if v=="INF" else (f"{v:.3f}" if isinstance(v,(int,float)) else "—")
def main():
 raw,prows=fetch_data();bars,profiles=normalize(raw,prows)
 if len(bars)<9686:raise RuntimeError(f"Expected at least 9,686 bars; observed {len(bars)}")
 if len(profiles)!=200:raise RuntimeError(f"Expected 200 eligible V1.7 profiles; observed {len(profiles)}")
 gaps=sum(b["time"]-a["time"]!=timedelta(minutes=30) for a,b in zip(bars,bars[1:]))
 if gaps:raise RuntimeError(f"Expected gap-free 30m data, observed {gaps} gaps")
 emas,atrs=indicators(bars);variants={};overall={};groups={}
 for tag,target_mode,target_r in VARIANTS:
  result=simulate(bars,profiles,emas,atrs,target_mode,target_r);overall[tag]=stats(result["trades"]);groups[tag]={s:stats([t for t in result["trades"] if t["setup"]==s]) for s in SETUPS}
  variants[tag]={"metrics":overall[tag],"setup_breakdown":groups[tag],"trade_ledger":result["trades"],"open_trade_at_end":result["open_trade_at_end"],"diagnostics":{"setup_entries":result["setup_entries"],"yellow_regime_bars":result["yellow_regime_bars"],"missing_profile_bars":result["missing_profile_bars"]}}
 lines=["# BTCUSD EMA19 / ATR20 / V1.7 Profiles — Version 5 VAL Long Backtest","",f"- Bars: {len(bars):,}; UTC span {bars[0]['time'].isoformat()} to {bars[-1]['time'].isoformat()}; gaps {gaps}",f"- Complete eligible profiles: {len(profiles)}; slope threshold ±{THRESHOLD:.2f}; EMA alpha {ALPHA}; ATR20 Wilder seed SMA.",f"- Fixed notional USD {FIXED_NOTIONAL_USD:,.0f} per trade; simulated account USD {SIM_ACCOUNT_USD:,.0f}; qty BTC = notional / entry price.",f"- Maker fee {MAKER_FEE*100:.4f}% per side; GST {GST*100:.0f}% on fee; effective rate per side {effective_fee_rate()*100:.5f}%.","- GREEN-only longs; RED shorts and YELLOW entries off; one position at a time; no reentry exit bar; stop-first same bar.","- Gross USD = price points × quantity; Gross R = gross USD / per-trade risk (quantity × stop distance); net USD subtracts entry+exit fee including GST. $0 real capital, SHADOW_ONLY, read-only transactions.","","## Overall comparison","","| Variant | Total Trades | Win Rate | PF (gross R) | Gross R | Gross USD | Total Fees Paid | Net USD | Max DD net USD |","|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
 for tag,m in overall.items():
  target_label="POC" if dict((v[0],v[1]) for v in VARIANTS)[tag]=="POC" else f'{dict((v[0],v[2]) for v in VARIANTS)[tag]:.1f}R'
  lines.append(f'| {tag} (target {target_label}; stop {STOP_MULTIPLE:.1f}x ATR) | {m["total_trades"]} | {m["win_rate_pct"]:.2f}% | {pf_text(m["profit_factor_gross_r"])} | {m["gross_pl_r"]:+.2f} R | {m["gross_pl_usd"]:+,.2f} | {m["fees_usd"]:,.2f} | {m["net_pl_usd"]:+,.2f} | {m["max_drawdown_net_usd"]:,.2f} |')
 lines+=["","## Setup breakdown","","| Variant | Setup | Trades | Win Rate | PF gross R | Gross R | Gross USD | Fees Paid | Net USD | Max DD net USD |","|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
 for tag,smap in groups.items():
  for setup,m in smap.items():lines.append(f'| {tag} | {setup} | {m["total_trades"]} | {m["win_rate_pct"]:.2f}% | {pf_text(m["profit_factor_gross_r"])} | {m["gross_pl_r"]:+.2f} R | {m["gross_pl_usd"]:+,.2f} | {m["fees_usd"]:,.2f} | {m["net_pl_usd"]:+,.2f} | {m["max_drawdown_net_usd"]:,.2f} |')
 lines+=["","## Rule definitions","- GREEN requires prior closed candle normalized EMA slope ≥ +0.12 and close above EMA19. VAL Long only: prior close above stored VAL and current candle low touches VAL; entry at VAL. POC Long/short setups removed.","- Stop = 1.5× ATR20[t−1] for all variants. V5-A target POC; V5-B target entry + 1.5R; V5-C target entry + 2.0R, where R price distance equals stop distance. Short, POC-entry, breakout, and YELLOW setups excluded.","- Quantity fixed at $10,000 / entry. Win rate/PF use gross R; PF = gross winning R / absolute gross losing R. Max DD closed trade sequence peak-to-trough net USD.","- Stop-first on same candle. Open position at end saved in JSON and excluded from closed-trade metrics."]
 OUT.mkdir(parents=True,exist_ok=True);(OUT/"report.md").write_text("\n".join(lines)+"\n",encoding="utf-8")
 payload={"version":5,"symbol":"BTCUSD","resolution":"30m","read_only":True,"capital_mode":"SHADOW_ONLY","real_capital_usd":0,"simulated_account_usd":SIM_ACCOUNT_USD,"fixed_notional_usd":FIXED_NOTIONAL_USD,"stop_atr_multiple":STOP_MULTIPLE,"target_variants":VARIANTS,"maker_fee_per_side":MAKER_FEE,"gst_on_fee":GST,"effective_fee_per_side":effective_fee_rate(),"source_branch":SOURCE_BRANCH,"profile_branch":PRODUCTION_BRANCH,"data":{"start_utc":bars[0]["time"].isoformat(),"end_utc":bars[-1]["time"].isoformat(),"bars":len(bars),"gaps":gaps,"eligible_profiles":len(profiles)},"overall":overall,"setup_breakdown":groups,"variants":variants}
 (OUT/"results.json").write_text(json.dumps(payload,indent=2,default=str,allow_nan=False),encoding="utf-8");print("\n".join(lines));print("Artifacts:",OUT.resolve())
if __name__=="__main__":main()
