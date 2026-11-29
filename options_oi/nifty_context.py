"""Descriptive NIFTY spot options chain summaries."""
from __future__ import annotations
from collections import defaultdict
from datetime import timezone
import math

def _number(value):
    try:
        n=float(value)
        return n if math.isfinite(n) else None
    except (TypeError,ValueError):
        return None

def build_nifty_context(rows, spot_price, snapshot_ts, baselines=None):
    spot=_number(spot_price)
    unavailable={"status":"UNAVAILABLE","reason":"No valid spot or snapshot","metrics":{},"strikes":[],"changes":[]}
    if spot is None or spot<=0 or snapshot_ts is None: return unavailable
    if snapshot_ts.tzinfo is None: snapshot_ts=snapshot_ts.replace(tzinfo=timezone.utc)
    active=[]
    for r in rows or []:
        ts=r.get("expiry_ts")
        if ts is None: continue
        if ts.tzinfo is None: ts=ts.replace(tzinfo=timezone.utc)
        if ts.astimezone(timezone.utc)>snapshot_ts.astimezone(timezone.utc): active.append((ts,r))
    if not active: return {**unavailable,"reason":"No active expiry rows"}
    front=min(x[0] for x in active)
    selected=[r for ts,r in active if ts==front]
    by=defaultdict(lambda:{"call_oi":0.0,"put_oi":0.0})
    calls=[]; puts=[]
    for r in selected:
        strike=_number(r.get("strike_price")); oi=_number(r.get("open_interest"))
        if strike is None or oi is None or oi<0: continue
        if r.get("option_type")=="CE": by[strike]["call_oi"]+=oi; calls.append((strike,oi))
        elif r.get("option_type")=="PE": by[strike]["put_oi"]+=oi; puts.append((strike,oi))
    if not by: return {**unavailable,"reason":"No valid strike rows"}
    strikes=sorted(by); call_total=sum(x[1] for x in calls); put_total=sum(x[1] for x in puts)
    payouts={k:sum(max(k-s,0)*oi for s,oi in calls)+sum(max(s-k,0)*oi for s,oi in puts) for k in strikes}
    call_wall=max(calls,key=lambda x:(x[1],-x[0]))[0] if calls else None
    put_wall=max(puts,key=lambda x:(x[1],x[0]))[0] if puts else None
    otm_c=sorted((r for r in selected if r.get("option_type")=="CE" and
        (_number(r.get("strike_price")) or 0)>spot and _number(r.get("implied_volatility")) is not None),
        key=lambda r:_number(r["strike_price"]))[:10]
    otm_p=sorted((r for r in selected if r.get("option_type")=="PE" and
        (_number(r.get("strike_price")) or 0)<spot and _number(r.get("implied_volatility")) is not None),
        key=lambda r:_number(r["strike_price"]),reverse=True)[:10]
    civ=sum(_number(r["implied_volatility"]) for r in otm_c)/len(otm_c) if otm_c else None
    piv=sum(_number(r["implied_volatility"]) for r in otm_p)/len(otm_p) if otm_p else None
    changes=[]; baselines=baselines or {}
    for label in ("30m","session_open"):
        old={(r.get("expiry_date"),r.get("strike_price"),r.get("option_type")):r for r in baselines.get(label,[])}
        for r in selected:
            prior=old.get((r.get("expiry_date"),r.get("strike_price"),r.get("option_type")))
            if prior is None: continue
            delta=(_number(r.get("open_interest")) or 0)-(_number(prior.get("open_interest")) or 0)
            if abs(delta)>=5000:
                changes.append({"baseline":label,"strike_price":r["strike_price"],"option_type":r["option_type"],"change_in_oi":delta})
    metrics={"max_pain":min(strikes,key=lambda k:(payouts[k],k)),
      "local_pcr":put_total/call_total if call_total else None,
      "call_oi_wall":call_wall,"put_oi_wall":put_wall,
      "otm_call_iv_avg":civ,"otm_put_iv_avg":piv,
      "otm_iv_skew":civ-piv if civ is not None and piv is not None else None,
      "otm_call_iv_count":len(otm_c),"otm_put_iv_count":len(otm_p)}
    return {"status":"READY","reason":None,"snapshot_ts":snapshot_ts,"expiry_date":selected[0]["expiry_date"],
      "spot_price":spot,"metrics":metrics,"strikes":[{"strike_price":k,**v} for k,v in sorted(by.items())],"changes":changes}
