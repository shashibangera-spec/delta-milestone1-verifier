"""V5 VAL Long-only pre-entry fee-hurdle target comparison (read-only)."""
import json,math,os
from datetime import date,datetime,timedelta,timezone
from pathlib import Path
from urllib.parse import urlparse
import psycopg
from psycopg.rows import dict_row
SOURCE_BRANCH="br-lingering-grass-ao07mgrx";PRODUCTION_BRANCH="br-snowy-water-aog0ilqw"
SOURCE_HOST="ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech";PRODUCTION_HOST="ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech"
ROLE="amt_dashboard_ro";DB="amt_research";ALPHA=.10;ATR_N=20;THRESHOLD=.12;FIXED_NOTIONAL_USD=10000.;SIM_ACCOUNT_USD=100000.;MAKER_FEE=.0004;GST=.18
STOP_MULTIPLE=1.5;TARGETS=(("POC","POC",None),("1.5R","R",1.5));FEE_MULTIPLES=(2.5,3.0,4.0);REFERENCE_ROUND_TRIP_FEE_USD=9.44;PROFILE_START=date(2026,5,21);PROFILE_END=date(2026,12,7);SETUPS=("VAL Long",);OUT=Path(os.getenv("BACKTEST_OUTPUT_DIR","backtest-output"))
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
def simulate(bars,profiles,emas,atrs,target_mode,target_r,fee_multiple=None):
 trades=[];opened=None;counts={s:0 for s in SETUPS};yellow=missing=0
 diag={"candidate_signals":0,"accepted_entries":0,"fee_choked_candidates":0,"fee_choked_by_setup":{s:0 for s in SETUPS}}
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
  setup,side,entry,poc_target=opts[0];diag["candidate_signals"]+=1
  stop_distance=atrs[i-1]*STOP_MULTIPLE
  target=poc_target if target_mode=="POC" else entry+stop_distance*target_r
  qty=position_size(entry);risk=qty*stop_distance;expected_gross=abs(target-entry)*qty
  hurdle=None if fee_multiple is None else fee_multiple*REFERENCE_ROUND_TRIP_FEE_USD
  if hurdle is not None and expected_gross+1e-12<hurdle:
   diag["fee_choked_candidates"]+=1;diag["fee_choked_by_setup"][setup]+=1
   continue
  stop=entry-stop_distance if side=="LONG" else entry+stop_distance
  t={"setup":setup,"regime":reg,"side":side,"entry":entry,"target":target,"stop":stop,"stop_distance":stop_distance,"atr_multiple":STOP_MULTIPLE,"target_variant":target_mode,"target_r_multiple":target_r,"position_size_btc":qty,"notional_usd":qty*entry,"risk_usd":risk,"expected_target_gross_usd_at_entry":expected_gross,"fee_hurdle_multiple":fee_multiple,"fee_hurdle_usd":hurdle,"entry_time":b["time"].isoformat(),"entry_index":i,"norm_slope":slope,"threshold":THRESHOLD}
  counts[setup]+=1;diag["accepted_entries"]+=1
  hit=resolve(t,b)
  if hit:trades.append(finish(t,b,*hit))
  else:opened=t
 return {"trades":trades,"open_trade_at_end":opened,"setup_entries":counts,"yellow_regime_bars":yellow,"missing_profile_bars":missing,"diagnostics":diag}

def drawdown(vals):
 eq=peak=dd=0.
 for v in vals:eq+=v;peak=max(peak,eq);dd=max(dd,peak-eq)
 return dd
def stats(ts):
 gr=[t["gross_r"] for t in ts];gu=[t["gross_usd"] for t in ts];nu=[t["net_usd"] for t in ts];wins=[x for x in gr if x>0];losses=[x for x in gr if x<0];gp=sum(wins);gl=abs(sum(losses));pf=gp/gl if gl else ("INF" if gp else None);netwins=sum(x for x in nu if x>0);netlosses=abs(sum(x for x in nu if x<0))
 return {"total_trades":len(ts),"win_rate_pct":100*len(wins)/len(ts) if ts else 0.,"profit_factor_gross_r":pf,"gross_pl_r":sum(gr),"gross_pl_usd":sum(gu),"fees_usd":sum(t["fees_usd"] for t in ts),"net_pl_usd":sum(nu),"net_pl_r":sum(t["net_r"] for t in ts),"average_gross_r":sum(gr)/len(ts) if ts else 0.,"average_net_r":sum(t["net_r"] for t in ts)/len(ts) if ts else 0.,"max_drawdown_net_usd":drawdown(nu),"max_drawdown_gross_usd":drawdown(gu),"profit_factor_net_usd":netwins/netlosses if netlosses else ("INF" if netwins else None)}
def pf_text(v):return "∞" if v=="INF" else (f"{v:.3f}" if isinstance(v,(int,float)) else "—")
def main():
 raw,prows=fetch_data();bars,all_profiles=normalize(raw,prows)
 profiles={d:p for d,p in all_profiles.items() if PROFILE_START<=d<=PROFILE_END}
 if len(bars)<9686:raise RuntimeError(f"Expected at least 9,686 bars; observed {len(bars)}")
 if len(profiles)!=200:raise RuntimeError(f"Expected exactly 200 eligible V1.7 profiles; observed {len(profiles)}")
 gaps=sum(b["time"]-a["time"]!=timedelta(minutes=30) for a,b in zip(bars,bars[1:]))
 if gaps:raise RuntimeError(f"Expected gap-free 30m data, observed {gaps} gaps")
 emas,atrs=indicators(bars);runs={}
 for target_label,target_mode,target_r in TARGETS:
  runs[(target_label,"UNGATED")]=simulate(bars,profiles,emas,atrs,target_mode,target_r,None)
  for multiple in FEE_MULTIPLES:runs[(target_label,f"{multiple:.1f}x")]=simulate(bars,profiles,emas,atrs,target_mode,target_r,multiple)
 results={}
 for (target_label,gate_label),r in runs.items():
  ts=r["trades"];results[f"{target_label} / {gate_label}"]={"target":target_label,"gate":gate_label,"metrics":stats(ts),"diagnostics":{"setup_entries":r["setup_entries"],"yellow_regime_bars":r["yellow_regime_bars"],"missing_profile_bars":r["missing_profile_bars"],**r["diagnostics"]},"trade_ledger":ts,"open_trade_at_end":r["open_trade_at_end"]}
 lines=["# BTCUSD V5 VAL Long — Pre-entry Fee-Hurdle Gate Comparison","",f"- Source bars: {len(bars):,}; UTC span {bars[0]['time'].isoformat()} to {bars[-1]['time'].isoformat()}; gaps {gaps}.",f"- Complete eligible BTCUSD V1.7 profiles: {len(profiles)} ({PROFILE_START} through {PROFILE_END}, inclusive).",f"- V5: GREEN regime, VAL Long only; no POC Long, no Shorts; EMA19 alpha {ALPHA}; ATR20 Wilder; normalized slope threshold ±{THRESHOLD:.2f}.",f"- Stop: {STOP_MULTIPLE:.1f} × ATR20[t−1]. Fixed notional USD {FIXED_NOTIONAL_USD:,.0f}; one position at a time; stop-first same-bar resolution.",f"- Fee gate: expected gross at entry = abs(target − entry) × (USD 10,000 / entry); fixed reference round-trip fee USD {REFERENCE_ROUND_TRIP_FEE_USD:.2f}. No future bar or realized outcome enters gate calculation.",f"- Hurdles: 2.5× = USD {2.5*REFERENCE_ROUND_TRIP_FEE_USD:.2f}; 3.0× = USD {3.0*REFERENCE_ROUND_TRIP_FEE_USD:.2f}; 4.0× = USD {4.0*REFERENCE_ROUND_TRIP_FEE_USD:.2f}. Actual realized trade fees continue using V5 maker fee plus GST on entry and exit notional.", "- Target A: prior session POC. Target B: entry + 1.5R, where 1R is the stop distance (1.5 × ATR20[t−1]).", "- Read-only Neon transactions; $0 real capital; SHADOW_ONLY.", "", "## Side-by-side results", "", "| Target | Gate | Hurdle USD | Candidate signals | Fee-choked | Trades | Win Rate % | Gross R | Total Fees Paid USD | Net USD Profit | Max DD USD | Trades vs ungated |", "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
 for target_label,target_mode,target_r in TARGETS:
  base_trades=results[f"{target_label} / UNGATED"]["metrics"]["total_trades"]
  for gate_label in ("UNGATED","2.5x","3.0x","4.0x"):
   r=results[f"{target_label} / {gate_label}"];m=r["metrics"];d=r["diagnostics"];hurdle="—" if gate_label=="UNGATED" else f'{float(gate_label[:-1])*REFERENCE_ROUND_TRIP_FEE_USD:.2f}'
   lines.append(f'| {target_label} | {gate_label} | {hurdle} | {d["candidate_signals"]} | {d["fee_choked_candidates"]} | {m["total_trades"]} | {m["win_rate_pct"]:.2f}% | {m["gross_pl_r"]:+.2f} | {m["fees_usd"]:,.2f} | {m["net_pl_usd"]:+,.2f} | {m["max_drawdown_net_usd"]:,.2f} | {m["total_trades"]-base_trades:+d} |')
 lines+=["","## Fee-gate filtering detail","","Fee-choked counts are otherwise-eligible VAL Long signals rejected before entry by the expected-reward hurdle. The final column separately shows the change in closed trades versus the matching ungated target run; this can differ because rejected signals leave the strategy flat and available for later signals.","","| Target | Gate | Candidate signals | Accepted entries | Fee-choked signals |","|---|---|---:|---:|---:|"]
 for target_label,_,_ in TARGETS:
  for gate_label in ("UNGATED","2.5x","3.0x","4.0x"):
   d=results[f"{target_label} / {gate_label}"]["diagnostics"]
   lines.append(f'| {target_label} | {gate_label} | {d["candidate_signals"]} | {d["accepted_entries"]} | {d["fee_choked_candidates"]} |')
 lines+=["","## Methodology and guardrails","- Exact V5 signal: prior closed candle GREEN using EMA19 and normalized EMA slope; previous close above prior session VAL and current bar low touches VAL; entry at VAL.","- POC target is the stored prior-session POC (midpoint of poc_lower/poc_upper). 1.5R target is entry + 1.5 × stop distance.","- Position size is fixed USD 10,000 notional divided by entry price. Stop is 1.5 × ATR20[t−1].","- Realized round-trip fees use V5 maker rate and GST on entry plus exit notional; the gate uses the fixed USD 9.44 reference fee requested for comparable hurdle thresholds.","- One open position at a time; no same-bar re-entry after exit; if stop and target both touch, stop wins. An open position at end is preserved in JSON and excluded from closed-trade metrics.","- All data queries are SELECT-only, using source branch for BTCUSD 30m candles and production branch for complete V1.7 BTCUSD profiles. No code outside isolated research branch is changed."]
 OUT.mkdir(parents=True,exist_ok=True);(OUT/"report.md").write_text("\n".join(lines)+"\n",encoding="utf-8")
 payload={"experiment":"V5_VAL_LONG_PREENTRY_FEE_HURDLE","symbol":"BTCUSD","resolution":"30m","source_v5_blob":"dcfe6e059377a2da3ba26ef4451ee1c8f3c4a88b","read_only":True,"capital_mode":"SHADOW_ONLY","real_capital_usd":0,"fixed_notional_usd":FIXED_NOTIONAL_USD,"stop_atr_multiple":STOP_MULTIPLE,"reference_round_trip_fee_usd":REFERENCE_ROUND_TRIP_FEE_USD,"fee_gate_multiples":list(FEE_MULTIPLES),"target_variants":[{"label":x[0],"mode":x[1],"r_multiple":x[2]} for x in TARGETS],"source_branch":SOURCE_BRANCH,"profile_branch":PRODUCTION_BRANCH,"data":{"bars":len(bars),"gaps":gaps,"eligible_profiles":len(profiles),"profile_start":str(PROFILE_START),"profile_end":str(PROFILE_END)},"results":results}
 (OUT/"results.json").write_text(json.dumps(payload,indent=2,default=str,allow_nan=False),encoding="utf-8")
 print("\n".join(lines));print("Artifacts:",OUT.resolve())

if __name__=="__main__":main()
