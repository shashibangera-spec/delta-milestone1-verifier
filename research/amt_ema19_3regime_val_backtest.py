#!/usr/bin/env python3
"""Read-only BTCUSD EMA19 / Wilder ATR20 / stored V1.7 value-area backtest."""
import json, math, os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
import psycopg
from psycopg.rows import dict_row

SOURCE_BRANCH="br-lingering-grass-ao07mgrx"
PRODUCTION_BRANCH="br-snowy-water-aog0ilqw"
SOURCE_HOST="ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech"
PRODUCTION_HOST="ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech"
ROLE="amt_dashboard_ro"; DB="amt_research"; ALPHA=.10; ATR_N=20
THRESHOLDS=(.08,.12,.15); OUT=Path(os.getenv("BACKTEST_OUTPUT_DIR","backtest-output"))

def connect_ro(env,host):
 dsn=os.environ.get(env,"")
 if not dsn: raise RuntimeError("Missing secret mapping: "+env)
 p=urlparse(dsn)
 if p.scheme not in ("postgres","postgresql") or p.hostname!=host or p.path.lstrip("/")!=DB: raise RuntimeError(env+" endpoint mismatch")
 c=psycopg.connect(dsn,autocommit=False,row_factory=dict_row,options="-c default_transaction_read_only=on",connect_timeout=20,application_name="amt_ema19_3regime_val_readonly_backtest")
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
 s=connect_ro("V17_SOURCE_READONLY_DATABASE_URL",SOURCE_HOST); p=connect_ro("V17_PROD_TARGET_READONLY_DATABASE_URL",PRODUCTION_HOST)
 try:
  with s.cursor() as q:
   q.execute("SELECT candle_time,open_value,high_value,low_value,close_value FROM research.delta_candles WHERE symbol='BTCUSD' AND series_type='PRICE' AND resolution='30m' ORDER BY candle_time")
   bars=q.fetchall()
  with p.cursor() as q:
   q.execute("SELECT session_date,poc_lower,poc_upper,vah_upper,val_lower FROM amt_engine_v17.session_profiles WHERE symbol='BTCUSD' AND method_version='AMT_ENGINE_V1.7' AND source='delta_india' AND profile_status='COMPLETE' AND is_complete IS TRUE AND reference_status='AVAILABLE' AND expected_bars=48 AND observed_bars=48 AND missing_slots=0 AND duplicate_slots=0 AND invalid_slots=0 AND out_of_session_count=0 ORDER BY session_date")
   profiles=q.fetchall()
  s.rollback(); p.rollback(); return bars,profiles
 finally: s.close(); p.close()

def dt(v): return v.astimezone(timezone.utc) if isinstance(v,datetime) else datetime.fromisoformat(str(v).replace('Z','+00:00')).astimezone(timezone.utc)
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
 emas=[]; atrs=[]; ema=None; trs=[]; atr=None
 for i,b in enumerate(bars):
  ema=b["close"] if ema is None else ALPHA*b["close"]+(1-ALPHA)*ema; emas.append(ema)
  pc=bars[i-1]["close"] if i else None
  tr=b["high"]-b["low"] if pc is None else max(b["high"]-b["low"],abs(b["high"]-pc),abs(b["low"]-pc)); trs.append(tr)
  if i==ATR_N-1: atr=sum(trs[:ATR_N])/ATR_N
  elif i>=ATR_N: atr=(atr*(ATR_N-1)+tr)/ATR_N
  atrs.append(atr)
 return emas,atrs

def regime(i,bars,emas,atrs,th):
 if i<2 or atrs[i-1] is None or atrs[i-1]<=0: return None,None
 j=i-1; slope=(emas[j]-emas[j-1])/atrs[j]; close=bars[j]['close']
 if slope>=th and close>emas[j]: return 'GREEN',slope
 if slope<=-th and close<emas[j]: return 'RED',slope
 return 'YELLOW',slope

def entries(reg,b,prev,lv):
 val,poc,vah=lv['VAL'],lv['POC'],lv['VAH']
 if reg=='YELLOW':
  c=[]
  if prev>val and b['low']<=val: c.append(('VAL Long','LONG',val,poc))
  if prev<vah and b['high']>=vah: c.append(('VAH Short','SHORT',vah,poc))
  return c if len(c)<=1 else []
 if reg=='GREEN':
  c=[]
  if prev>poc and b['low']<=poc: c.append(('POC Long','LONG',poc,vah))
  if prev>val and b['low']<=val: c.append(('VAL Long','LONG',val,poc))
  return sorted(c,key=lambda x:abs(prev-x[2]))[:1]
 if reg=='RED':
  c=[]
  if prev<poc and b['high']>=poc: c.append(('POC Short','SHORT',poc,val))
  if prev<vah and b['high']>=vah: c.append(('VAH Short','SHORT',vah,poc))
  return sorted(c,key=lambda x:abs(prev-x[2]))[:1]
 return []

def baseline_entries(b,prev,lv):
 c=[]
 if prev>lv['VAL'] and b['low']<=lv['VAL']: c.append(('VAL Long','LONG',lv['VAL'],lv['POC']))
 if prev<lv['VAH'] and b['high']>=lv['VAH']: c.append(('VAH Short','SHORT',lv['VAH'],lv['POC']))
 return c if len(c)<=1 else []

def resolve(t,b):
 if t['side']=='LONG': sh=b['low']<=t['stop']; th=b['high']>=t['target']
 else: sh=b['high']>=t['stop']; th=b['low']<=t['target']
 if sh: return t['stop'],'STOP_FIRST_BOTH_HIT' if th else 'STOP'
 if th: return t['target'],'TARGET'
 return None
def finish(t,b,px,why):
 pts=px-t['entry'] if t['side']=='LONG' else t['entry']-px
 return {**t,'exit_time':b['time'].isoformat(),'exit_price':px,'exit_reason':why,'gross_points_per_btc':pts,'gross_r':pts/t['risk'],'win':pts>0}

def simulate(bars,profiles,emas,atrs,th=None,baseline=False):
 done=[]; opened=None; missing=ambiguous=0
 for i in range(2,len(bars)):
  b=bars[i]; prev=bars[i-1]; lv=profiles.get(b['time'].date()-timedelta(days=1))
  if lv is None: missing+=1; continue
  if atrs[i-1] is None or atrs[i-1]<=0: continue
  if opened is not None:
   x=resolve(opened,b)
   if x: done.append(finish(opened,b,*x)); opened=None
   continue
  if baseline:
   reg,slope='UNFILTERED',None; cs=baseline_entries(b,prev['close'],lv)
   if not cs and prev['close']>lv['VAL'] and prev['close']<lv['VAH'] and b['low']<=lv['VAL'] and b['high']>=lv['VAH']: ambiguous+=1
  else:
   reg,slope=regime(i,bars,emas,atrs,th)
   if reg is None: continue
   cs=entries(reg,b,prev['close'],lv)
  if not cs: continue
  setup,side,entry,target=cs[0]; risk=atrs[i-1]
  if (side=='LONG' and target<=entry) or (side=='SHORT' and target>=entry): continue
  t={'regime':reg,'setup':setup,'side':side,'entry':entry,'target':target,'stop':entry-risk if side=='LONG' else entry+risk,'risk':risk,'entry_time':b['time'].isoformat(),'entry_index':i,'norm_slope':slope,'threshold':th}
  x=resolve(t,b)
  if x: done.append(finish(t,b,*x))
  else: opened=t
 return {'trades':done,'open_trade':opened,'missing_profile_bars':missing,'ambiguous_entry_bars':ambiguous}

def stats(ts):
 rs=[t['gross_r'] for t in ts]; pts=[t['gross_points_per_btc'] for t in ts]; wins=[x for x in rs if x>0]; losses=[x for x in rs if x<0]
 eq=peak=dd=0.0
 for x in rs: eq+=x; peak=max(peak,eq); dd=max(dd,peak-eq)
 gp=sum(wins); gl=abs(sum(losses))
 return {'total_trades':len(ts),'wins':len(wins),'losses':len(losses),'win_rate_pct':100*len(wins)/len(ts) if ts else 0.0,'total_gross_r':sum(rs),'gross_profit_r':gp,'gross_loss_r':gl,'total_gross_points':sum(pts),'total_gross_usd_per_1_btc':sum(pts),'profit_factor_r':gp/gl if gl else ('INF' if gp else None),'average_r':sum(rs)/len(rs) if rs else 0.0,'max_drawdown_r':dd}
def grouped(ts,field,keys): return {k:stats([t for t in ts if t[field]==k]) for k in keys}

def main():
 raw,prows=fetch_data(); bars,profiles=normalize(raw,prows)
 if len(bars)<ATR_N+3: raise RuntimeError('insufficient history')
 gaps=sum(b['time']-a['time']!=timedelta(minutes=30) for a,b in zip(bars,bars[1:]))
 emas,atrs=indicators(bars); results={f'{th:.2f}':simulate(bars,profiles,emas,atrs,th) for th in THRESHOLDS}; base=simulate(bars,profiles,emas,atrs,baseline=True)
 def record(res): return {'summary':stats(res['trades']),'by_regime':grouped(res['trades'],'regime',['YELLOW','GREEN','RED']),'by_setup':grouped(res['trades'],'setup',['VAL Long','VAH Short','POC Long','POC Short']),'missing_profile_bars':res['missing_profile_bars'],'ambiguous_entry_bars':res['ambiguous_entry_bars'],'open_trade_at_end':res['open_trade'],'trades':res['trades']}
 mainres=results['0.12']; ms=stats(mainres['trades']); bs=stats(base['trades'])
 lines=['# BTCUSD EMA19 / Wilder ATR20 / stored V1.7 value-area backtest','',f"- UTC candles: {bars[0]['time'].isoformat()} to {bars[-1]['time'].isoformat()}",f'- Completed OHLC bars: {len(bars):,}; 30m timestamp gaps: {gaps}',f'- Eligible stored profiles: {len(profiles):,}; missing-profile bars skipped: {mainres["missing_profile_bars"]:,}','- Stored levels: VAL=val_lower; POC=midpoint(poc_lower,poc_upper); VAH=vah_upper.','- EMA19 alpha=0.10, first-close seed; ATR20 Wilder SMA seed then recursive smoothing.','- Prior closed bar only; zero fees/slippage; points/USD are per 1 BTC equivalent.','- Stop first on both barriers; no re-entry on a trade exit bar.','','## Overall at ±0.12','','| Metric | Filtered | Unfiltered VAL/VAH baseline |','|---|---:|---:|']
 for label,key,fmt in [('Trades','total_trades','{}'),('Win rate','win_rate_pct','{:.2f}%'),('Gross P/L','total_gross_r','{:+.2f} R'),('Gross points','total_gross_points','{:+,.2f}'),('Gross USD / 1 BTC','total_gross_usd_per_1_btc','${:+,.2f}'),('Profit factor (R)','profit_factor_r','{}'),('Average R','average_r','{:+.3f} R'),('Max drawdown','max_drawdown_r','{:.2f} R')]:
  def f(v): return '∞' if v=='INF' else (fmt.format(v) if v is not None else '—')
  lines.append(f'| {label} | {f(ms[key])} | {f(bs[key])} |')
 lines += ['','## Regime breakdown','','| Regime | Trades | Win % | Gross R | Points | PF | Avg R | Max DD R |','|---|---:|---:|---:|---:|---:|---:|---:|']
 for k,v in grouped(mainres['trades'],'regime',['YELLOW','GREEN','RED']).items(): lines.append(f"| {k} | {v['total_trades']} | {v['win_rate_pct']:.2f}% | {v['total_gross_r']:+.2f} | {v['total_gross_points']:+.2f} | {v['profit_factor_r']} | {v['average_r']:+.3f} | {v['max_drawdown_r']:.2f} |")
 lines += ['','## Setup breakdown','','| Setup | Trades | Win % | Gross R | Points | PF | Avg R | Max DD R |','|---|---:|---:|---:|---:|---:|---:|---:|']
 for k,v in grouped(mainres['trades'],'setup',['VAL Long','VAH Short','POC Long','POC Short']).items(): lines.append(f"| {k} | {v['total_trades']} | {v['win_rate_pct']:.2f}% | {v['total_gross_r']:+.2f} | {v['total_gross_points']:+.2f} | {v['profit_factor_r']} | {v['average_r']:+.3f} | {v['max_drawdown_r']:.2f} |")
 lines += ['','## Threshold sensitivity','','| Threshold | Trades | Win % | Gross R | Points | PF | Avg R | Max DD R |','|---:|---:|---:|---:|---:|---:|---:|---:|']
 for th in THRESHOLDS:
  v=stats(results[f'{th:.2f}']['trades']); lines.append(f"| ±{th:.2f} | {v['total_trades']} | {v['win_rate_pct']:.2f}% | {v['total_gross_r']:+.2f} | {v['total_gross_points']:+.2f} | {v['profit_factor_r']} | {v['average_r']:+.3f} | {v['max_drawdown_r']:.2f} |")
 lines += ['','## Assumptions','- Opposite YELLOW edges touched in one OHLC bar are skipped as path-ambiguous.','- When both same-direction trend levels are touched, nearest to prior close is treated as first reached.','- Any trade still open at the final bar is excluded from closed-trade stats and included in JSON.','- Gross historical research only; not an executable fill model.','']
 OUT.mkdir(parents=True,exist_ok=True); (OUT/'report.md').write_text('\n'.join(lines),encoding='utf-8')
 payload={'read_only':True,'symbol':'BTCUSD','resolution':'30m','source_branch':SOURCE_BRANCH,'profile_branch':PRODUCTION_BRANCH,'data':{'start_utc':bars[0]['time'].isoformat(),'end_utc':bars[-1]['time'].isoformat(),'completed_bars':len(bars),'timestamp_gaps':gaps,'eligible_stored_profiles':len(profiles)},'thresholds':{k:record(v) for k,v in results.items()},'unfiltered_baseline':{'summary':bs,'by_setup':grouped(base['trades'],'setup',['VAL Long','VAH Short']),'missing_profile_bars':base['missing_profile_bars'],'ambiguous_entry_bars':base['ambiguous_entry_bars'],'open_trade_at_end':base['open_trade'],'trades':base['trades']}}
 (OUT/'results.json').write_text(json.dumps(payload,indent=2,default=str,allow_nan=False),encoding='utf-8'); print('\n'.join(lines)); print('Artifacts:',OUT.resolve())
if __name__=='__main__': main()