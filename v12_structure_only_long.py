#!/usr/bin/env python3
"""V12 BTCUSD 30m structure-only long backtest; read-only Neon and SHADOW_ONLY."""
import os,json,csv,math
from collections import defaultdict
from datetime import timedelta,timezone
from pathlib import Path
from urllib.parse import urlparse
import psycopg
from psycopg.rows import dict_row
HOST="ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech";DB="amt_research";ROLE="amt_dashboard_ro"
N=9726;ROW=50.;VA=.70;ALPHA=.10;FEE5=.000472;FEE9=.0002;NOTIONAL=10000.;OUT=Path(os.getenv("BACKTEST_OUTPUT_DIR","v12-results"))
def fetch():
 dsn=os.getenv("V17_SOURCE_READONLY_DATABASE_URL","");u=urlparse(dsn)
 if not dsn or u.scheme not in ("postgres","postgresql") or u.hostname!=HOST or u.path.lstrip("/")!=DB:raise RuntimeError("Missing/mismatched V17_SOURCE_READONLY_DATABASE_URL")
 c=psycopg.connect(dsn,autocommit=False,row_factory=dict_row,options="-c default_transaction_read_only=on",connect_timeout=20,application_name="v12_structure_only_long_ro")
 try:
  with c.cursor() as q:
   q.execute("SET TRANSACTION READ ONLY");q.execute("SELECT current_database() db,current_user role,session_user session_role,current_setting('transaction_read_only') ro");x=q.fetchone()
  if x["db"]!=DB or x["role"]!=ROLE or x["session_role"]!=ROLE or str(x["ro"]).lower()!="on":raise RuntimeError("RO identity assertion failed: "+str(x))
  with c.cursor() as q:q.execute("SELECT candle_time,open_value,high_value,low_value,close_value FROM research.delta_candles WHERE symbol='BTCUSD' AND series_type='PRICE' AND resolution='30m' ORDER BY candle_time");raw=q.fetchall()
  c.rollback()
 finally:c.close()
 if len(raw)<N:raise RuntimeError(f"Expected >= {N} bars; got {len(raw)}")
 bs=[]
 for r in raw[:N]:
  t=r["candle_time"];t=(t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t).astimezone(timezone.utc)
  b=dict(time=t,open=float(r["open_value"]),high=float(r["high_value"]),low=float(r["low_value"]),close=float(r["close_value"]))
  if not all(math.isfinite(b[k]) for k in ("open","high","low","close")) or b["high"]<max(b["open"],b["close"],b["low"]) or b["low"]>min(b["open"],b["close"]):raise RuntimeError("Invalid OHLC")
  bs.append(b)
 for a,b in zip(bs,bs[1:]):
  if b["time"]<=a["time"] or b["time"]-a["time"]!=timedelta(minutes=30):raise RuntimeError("duplicate/order/gap in 30m series")
 return bs
def profile(bs):
 if len(bs)!=48:raise ValueError("TPO requires 48 completed bars")
 cnt=defaultdict(int)
 for b in bs:
  for row in range(math.floor(b["low"]/ROW),math.floor(b["high"]/ROW)+1):cnt[row]+=1
 poc=min(cnt,key=lambda r:(-cnt[r],r));lo=hi=poc;acc=cnt[poc];target=sum(cnt.values())*VA
 while acc<target:
  lc=cnt.get(lo-1,0);hc=cnt.get(hi+1,0)
  if lc>=hc:lo-=1;acc+=lc
  else:hi+=1;acc+=hc
 return dict(VAL=lo*ROW,POC=poc*ROW,VAH=hi*ROW,total_tpo=sum(cnt.values()))
def profiles(bs):
 d=defaultdict(list)
 for b in bs:d[b["time"].date()].append(b)
 return {day:profile(v) for day,v in d.items() if len(v)==48 and v[0]["time"].hour==0 and v[0]["time"].minute==0 and v[-1]["time"].hour==23 and v[-1]["time"].minute==30}
def ind(bs,n):
 es=[];ats=[];trs=[];e=a=None
 for i,b in enumerate(bs):
  e=b["close"] if e is None else ALPHA*b["close"]+(1-ALPHA)*e;es.append(e)
  pc=bs[i-1]["close"] if i else None;tr=b["high"]-b["low"] if pc is None else max(b["high"]-b["low"],abs(b["high"]-pc),abs(b["low"]-pc));trs.append(tr)
  if i==n-1:a=sum(trs[:n])/n
  elif i>=n:a=(a*(n-1)+tr)/n
  ats.append(a)
 return es,ats
def structure(bs,i):
 if i<31:return False,False
 c=bs[i-15:i+1];p=bs[i-31:i-15];ch=max(x["high"] for x in c);ph=max(x["high"] for x in p);cl=min(x["low"] for x in c);pl=min(x["low"] for x in p)
 return ch>ph and cl>pl,cl<pl and ch<ph
def hitL(t,b):
 st=b["low"]<=t["stop"];tg=b["high"]>=t["target"]
 return (t["stop"],"STOP_FIRST_BOTH_HIT" if tg else "STOP") if st else ((t["target"],"TARGET") if tg else None)
def hitS(t,b):
 st=b["high"]>=t["stop"];tg=b["low"]<=t["target"]
 return (t["stop"],"STOP_FIRST_BOTH_HIT" if tg else "STOP") if st else ((t["target"],"TARGET") if tg else None)
def finish(t,b,px,why,fee):
 g=(px-t["entry"])*t["qty"] if t["side"]=="LONG" else (t["entry"]-px)*t["qty"];fees=(t["entry"]*t["qty"]+px*t["qty"])*fee
 return dict(t,exit_time=b["time"].isoformat(),exit_price=px,exit_reason=why,gross_usd=g,fees_usd=fees,net_usd=g-fees,win=g>0)
def v5(bs,ps,es,ats,which,filtered):
 tr=[];op=None;name=f"V5-{which}-{'FILTERED' if filtered else 'ORIGINAL'}"
 for i in range(2,len(bs)):
  b=bs[i];p=bs[i-1];lv=ps.get(b["time"].date()-timedelta(days=1))
  if op:
   h=hitL(op,b)
   if h:tr.append(finish(op,b,*h,FEE5));op=None
   continue
  if not lv or ats[i-1] is None or ats[i-1]<=0:continue
  j=i-1;slope=(es[j]-es[j-1])/ats[j]
  if not(slope>.12 and p["close"]>es[j] and b["low"]<=lv["VAL"]<=b["high"]):continue
  bull,bear=structure(bs,j)
  if filtered and not bull:continue
  ent=lv["VAL"];dist=1.5*ats[j];tp=lv["POC"] if which=="A" else ent+1.5*dist
  if tp<=ent:continue
  op=dict(strategy=name,side="LONG",entry=ent,target=tp,stop=ent-dist,qty=NOTIONAL/ent,notional_usd=NOTIONAL,risk_usd=NOTIONAL/ent*dist,entry_time=b["time"].isoformat(),entry_index=i,prior_day=(b["time"].date()-timedelta(days=1)).isoformat(),structure_bullish=bull,structure_bearish=bear,slope_norm_atr=slope,atr20_prior=ats[j])
  h=hitL(op,b)
  if h:tr.append(finish(op,b,*h,FEE5));op=None
 return tr,op
def v12(bs,ps,es,ats,which):
 tr=[];op=None;name=f"V12-STRUCTURE-ONLY-{which}"
 for i in range(2,len(bs)):
  b=bs[i];lv=ps.get(b["time"].date()-timedelta(days=1))
  if op:
   h=hitL(op,b)
   if h:tr.append(finish(op,b,*h,FEE5));op=None
   continue
  if not lv or ats[i-1] is None or ats[i-1]<=0:continue
  j=i-1
  # No EMA slope or EMA-close regime check: bullish HH/HL structure is the sole context filter.
  bull,bear=structure(bs,j)
  if not bull or not(b["low"]<=lv["VAL"]<=b["high"]):continue
  ent=lv["VAL"];dist=1.5*ats[j];tp=lv["POC"] if which=="A" else ent+1.5*dist
  if tp<=ent:continue
  op=dict(strategy=name,side="LONG",entry=ent,target=tp,stop=ent-dist,qty=NOTIONAL/ent,notional_usd=NOTIONAL,risk_usd=NOTIONAL/ent*dist,entry_time=b["time"].isoformat(),entry_index=i,prior_day=(b["time"].date()-timedelta(days=1)).isoformat(),structure_bullish=bull,structure_bearish=bear,atr20_prior=ats[j],ema_slope_norm_atr_visual=(es[j]-es[j-1])/ats[j])
  h=hitL(op,b)
  if h:tr.append(finish(op,b,*h,FEE5));op=None
 return tr,op
def v9(bs,ps,ats,filtered):
 tr=[];i=1;open_end=None;name=f"V9-{'FILTERED' if filtered else 'ORIGINAL'}"
 while i<len(bs):
  b=bs[i]
  if b["time"].hour!=0 or b["time"].minute!=0:i+=1;continue
  lv=ps.get(b["time"].date()-timedelta(days=1))
  if not lv or ats[i-1] is None or ats[i-1]<=0 or not(b["open"]<lv["VAL"] and b["close"]<lv["VAL"]):i+=1;continue
  bull,bear=structure(bs,i)
  if filtered and not bear:i+=1;continue
  ent=lv["VAL"];a=ats[i-1];t=dict(strategy=name,side="SHORT",entry=ent,target=ent-1.5*a,stop=ent+a,qty=1.,notional_usd=ent,risk_usd=a,signal_time=b["time"].isoformat(),signal_index=i,prior_day=(b["time"].date()-timedelta(days=1)).isoformat(),structure_bullish=bull,structure_bearish=bear,atr14_prior=a)
  fill=None
  for k in range(i+1,len(bs)):
   c=bs[k]
   if c["time"].date()!=b["time"].date() or c["time"].hour>8 or(c["time"].hour==8 and c["time"].minute>0):break
   if c["high"]>=ent:fill=k;t["entry_time"]=c["time"].isoformat();t["entry_index"]=k;break
  if fill is None:i+=1;continue
  exit_i=None
  for k in range(fill,len(bs)):
   h=hitS(t,bs[k])
   if h:tr.append(finish(t,bs[k],*h,FEE9));exit_i=k;break
  if exit_i is None:open_end=t;break
  i=exit_i+1
 return tr,open_end
def stats(ts):
 net=[t["net_usd"] for t in ts];gross=[t["gross_usd"] for t in ts];w=[x for x in net if x>0];l=[x for x in net if x<0];pf=sum(w)/abs(sum(l)) if l else("INF" if w else None)
 gw=sum(x for x in gross if x>0);gl=abs(sum(x for x in gross if x<0));gpf=gw/gl if gl else("INF" if gw else None);eq=peak=dd=0.
 for x in net:eq+=x;peak=max(peak,eq);dd=max(dd,peak-eq)
 return dict(total_trades=len(ts),win_rate_pct=100*sum(t["win"] for t in ts)/len(ts) if ts else 0,profit_factor_net=pf,profit_factor_gross=gpf,net_pnl_usd=sum(net),gross_pnl_usd=sum(gross),fees_usd=sum(t["fees_usd"] for t in ts),max_drawdown_net_usd=dd)
def fmt(x):return "INF" if x=="INF" else("—" if x is None else f"{x:.4f}")
def main():
 bs=fetch();ps=profiles(bs);es,a20=ind(bs,20);cases={}
 # Baselines: original V5-A and V5-B, using the V11 implementation unchanged.
 for target in("A","B"):
  k=f"V5-{target}-ORIGINAL";t,o=v5(bs,ps,es,a20,target,False);cases[k]=dict(metrics=stats(t),trades=t,open_trade_at_end=o)
 # V12: VAL touch + bullish HH/HL structure only. EMA slope is retained solely as an audit/display field.
 for target in("A","B"):
  k=f"V12-STRUCTURE-ONLY-{target}";t,o=v12(bs,ps,es,a20,target);cases[k]=dict(metrics=stats(t),trades=t,open_trade_at_end=o)
 OUT.mkdir(exist_ok=True);alltr=[t for c in cases.values() for t in c["trades"]];fields=sorted({k for t in alltr for k in t})
 with (OUT/"trade_ledger.csv").open("w",newline="",encoding="utf-8") as f:w=csv.DictWriter(f,fieldnames=fields);w.writeheader();w.writerows(alltr)
 data=dict(version="V12",symbol="BTCUSD",resolution="30m",read_only=True,capital_mode="SHADOW_ONLY",real_capital_usd=0,source_branch="br-lingering-grass-ao07mgrx",dataset=dict(bars=len(bs),start_utc=bs[0]["time"].isoformat(),end_utc=bs[-1]["time"].isoformat(),gap_free=True,complete_tpo_days=len(ps)),rules=dict(tpo_row_usd=ROW,value_area_pct=VA,EMA_slope_used_as_entry_filter=False,V12_context="Bullish HH/HL structure only",V5_ATR=20,V5_stop_ATR=1.5,V5A_target="prior POC",V5B_target="1.5R",fixed_notional_usd=NOTIONAL,V5_fee_per_side=FEE5,structure_windows=16),comparison={k:v["metrics"] for k,v in cases.items()},cases=cases)
 (OUT/"results.json").write_text(json.dumps(data,indent=2,default=str,allow_nan=False))
 lines=["# V12 Structure-Only Long — BTCUSD 30m",f"Input bars: {len(bs)}; UTC {bs[0]['time'].isoformat()} through {bs[-1]['time'].isoformat()}; complete TPO days {len(ps)}","Read-only source branch; SHADOW_ONLY; real capital $0. EMA slope is recorded for visual/audit context but does not gate V12 entries.","","| Case | Trades | Win rate | Net PF | Net PnL USD |","|---|---:|---:|---:|---:|"]
 for k,v in cases.items():
  m=v["metrics"];lines.append(f"| {k} | {m['total_trades']} | {m['win_rate_pct']:.2f}% | {fmt(m['profit_factor_net'])} | {m['net_pnl_usd']:+,.2f} |")
 (OUT/"report.md").write_text("\\n".join(lines)+"\\n");print("\\n".join(lines))
if __name__=="__main__":main()
