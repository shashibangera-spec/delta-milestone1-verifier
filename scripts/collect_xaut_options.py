"""Isolated XAUTUSD option-chain observation collector.

This module writes only options_oi.xaut_chain_snapshots. It contains no
Playbook, Gamma, signal, or execution integration.
"""
from __future__ import annotations
import math
import os
import re
from datetime import datetime, time, timezone
import urllib.request
import json
import psycopg

URL = ("https://api.india.delta.exchange/v2/tickers"
       "?contract_types=call_options,put_options&underlying_asset_symbols=XAUT")
SYMBOL = re.compile(r"^(?P<side>[CP])-XAUT-(?P<strike>\d+(?:\.\d+)?)-(?P<expiry>\d{6})$")
CONTRACT_VALUE_XAUT = 0.001

def _num(value):
    if value is None or value == "": return None
    n=float(value)
    if not math.isfinite(n): return None
    return n

def normalize(row, include_derived=True):
    match=SYMBOL.fullmatch(str(row.get("symbol") or ""))
    if not match: raise ValueError(f"Unexpected XAUT option symbol: {row.get('symbol')!r}")
    expiry_date=datetime.strptime(match.group("expiry"),"%d%m%y").date()
    expiry_ts=datetime.combine(expiry_date,time(16,0),tzinfo=timezone.utc)
    side="call_options" if match.group("side")=="C" else "put_options"
    if row.get("contract_type") != side: raise ValueError("XAUT option side mismatch")
    product_id=int(row["product_id"])
    oi_contracts=_num(row.get("oi"))
    if product_id<=0 or oi_contracts is None or oi_contracts<0: raise ValueError("Invalid XAUT product/OI")
    quotes=row.get("quotes") or {}; greeks=row.get("greeks") or {}
    return {"product_id":product_id,"symbol":row["symbol"],"expiry_date":expiry_date,
      "expiry_ts":expiry_ts,"option_type":"C" if side=="call_options" else "P",
      "strike_price":float(match.group("strike")),"oi_contracts":oi_contracts,
      **({"oi_xaut":oi_contracts*CONTRACT_VALUE_XAUT} if include_derived else {}),
      "oi_usd":_num(row.get("oi_value_usd")),
      "change_oi_contracts":_num(row.get("oi_change")),
      "implied_volatility":_num(quotes.get("mark_iv")),
      "delta":_num(greeks.get("delta")),"gamma":_num(greeks.get("gamma")),
      "volume_contracts":_num(row.get("volume")),
      "last_price":_num(
          quotes.get("last_price")
          if quotes.get("last_price") is not None
          else (row.get("last_price")
                if row.get("last_price") is not None
                else row.get("close")))}

def select_rows(rows,spot,snapshot_ts,include_derived=True):
    spot=float(spot)
    if not math.isfinite(spot) or spot<=0: raise ValueError("XAUT spot must be positive")
    normalized=[normalize(r,include_derived=include_derived) for r in rows]
    expiries=sorted({r["expiry_ts"] for r in normalized if r["expiry_ts"]>snapshot_ts})[:3]
    selected=[]
    for expiry in expiries:
        chain=[r for r in normalized if r["expiry_ts"]==expiry]
        strikes=sorted({r["strike_price"] for r in chain})
        if not strikes: continue
        atm=min(range(len(strikes)),key=lambda i:(abs(strikes[i]-spot),strikes[i]))
        allowed=set(strikes[max(0,atm-18):atm+19])
        selected.extend(r for r in chain if r["strike_price"] in allowed)
    selected.sort(key=lambda r:(r["expiry_ts"],r["strike_price"],r["option_type"]))
    return selected

def collect(database_url=None, snapshot_at=None, fetcher=None, connect=None, raw_only=False, retention_cleanup=False):
    db=database_url if database_url is not None else (None if raw_only else os.environ.get("DATABASE_URL"))
    if not db: raise RuntimeError("Explicit database_url is required" if raw_only else "DATABASE_URL is required")
    requested_at=snapshot_at or datetime.now(timezone.utc)
    if requested_at.tzinfo is None: raise ValueError("snapshot_at must be timezone-aware")
    requested_at=requested_at.astimezone(timezone.utc)
    if fetcher is None:
        request=urllib.request.Request(URL,headers={"Accept":"application/json","User-Agent":"delta-xaut-observer/1.0"})
        with urllib.request.urlopen(request,timeout=25) as response: payload=json.loads(response.read().decode())
    else: payload=fetcher()
    if not payload.get("success") or not isinstance(payload.get("result"),list):
        raise RuntimeError("Delta XAUT option ticker response invalid")
    rows=payload["result"]
    spot_value=payload.get("spot_price")
    if spot_value is None:
        spot_value=next((r.get("spot_price") for r in rows if r.get("spot_price") is not None),None)
    spot=_num(spot_value)
    if spot is None or spot<=0: raise RuntimeError("Delta XAUT option response has no valid spot_price")
    timestamps=[int(r.get("timestamp") or 0) for r in rows if int(r.get("timestamp") or 0)>0]
    timestamp_us=int(payload.get("timestamp") or (max(timestamps) if timestamps else 0))
    now=datetime.fromtimestamp(timestamp_us/1_000_000,timezone.utc) if timestamp_us>0 else requested_at
    selected=select_rows(rows,spot,now,include_derived=not raw_only)
    if not selected: raise RuntimeError("No active XAUT options within ATM ±18 strikes")
    if raw_only:
      values=[(now,r["product_id"],r["symbol"],r["expiry_date"],r["expiry_ts"],r["option_type"],
        r["strike_price"],r["oi_contracts"],r["oi_usd"],r["change_oi_contracts"],
        r["implied_volatility"],r["delta"],r["gamma"],r["volume_contracts"],r["last_price"],spot)
        for r in selected]
    else:
      values=[(now,r["product_id"],r["symbol"],r["expiry_date"],r["expiry_ts"],r["option_type"],
        r["strike_price"],r["oi_contracts"],r["oi_xaut"],r["oi_usd"],r["change_oi_contracts"],
        r["implied_volatility"],r["delta"],r["gamma"],r["volume_contracts"],r["last_price"],spot)
        for r in selected]
    connect=connect or psycopg.connect
    with connect(db,sslmode="require") as conn:
      with conn.cursor() as cur:
        if raw_only:
          cur.executemany("""INSERT INTO options_oi.xaut_chain_snapshots
            (snapshot_ts,product_id,symbol,expiry_date,expiry_ts,option_type,strike_price,
             oi_contracts,oi_usd,change_oi_contracts,implied_volatility,delta,gamma,
             volume_contracts,last_price,spot_price)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (snapshot_ts,product_id) DO UPDATE SET
            oi_contracts=EXCLUDED.oi_contracts,oi_usd=EXCLUDED.oi_usd,
            change_oi_contracts=EXCLUDED.change_oi_contracts,implied_volatility=EXCLUDED.implied_volatility,
            delta=EXCLUDED.delta,gamma=EXCLUDED.gamma,volume_contracts=EXCLUDED.volume_contracts,
            last_price=EXCLUDED.last_price,spot_price=EXCLUDED.spot_price""",values)
          if retention_cleanup:
            cur.execute("DELETE FROM options_oi.btc_chain_snapshots WHERE expiry_ts < NOW() - INTERVAL '90 days'")
            cur.execute("DELETE FROM options_oi.xaut_chain_snapshots WHERE expiry_ts < NOW() - INTERVAL '90 days'")
        else:
          cur.executemany("""INSERT INTO options_oi.xaut_chain_snapshots
            (snapshot_ts,product_id,symbol,expiry_date,expiry_ts,option_type,strike_price,
             oi_contracts,oi_xaut,oi_usd,change_oi_contracts,implied_volatility,delta,gamma,
             volume_contracts,last_price,spot_price)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (snapshot_ts,product_id) DO UPDATE SET
            oi_contracts=EXCLUDED.oi_contracts,oi_xaut=EXCLUDED.oi_xaut,oi_usd=EXCLUDED.oi_usd,
            change_oi_contracts=EXCLUDED.change_oi_contracts,implied_volatility=EXCLUDED.implied_volatility,
            delta=EXCLUDED.delta,gamma=EXCLUDED.gamma,volume_contracts=EXCLUDED.volume_contracts,
            last_price=EXCLUDED.last_price,spot_price=EXCLUDED.spot_price""",values)
          cur.execute("""DELETE FROM options_oi.xaut_chain_snapshots
            WHERE expiry_ts < %s - interval '14 days'""",(now,))
    return {"snapshot_ts":now.isoformat(),"spot_price":spot,"rows_saved":len(values),
      "expiries":sorted({r["expiry_date"].isoformat() for r in selected}),
      "contract_value_xaut":CONTRACT_VALUE_XAUT}
