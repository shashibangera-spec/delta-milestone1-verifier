#!/usr/bin/env python3
"""Market-hours NSE NIFTY option-chain collector for the isolated options_oi table."""
from __future__ import annotations
import os
from datetime import datetime,time,timezone
from zoneinfo import ZoneInfo
import psycopg
import requests
BASE="https://www.nseindia.com"
IST=ZoneInfo("Asia/Kolkata")
HEADERS={"User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
"Accept":"application/json, text/plain, */*","Accept-Language":"en-US,en;q=0.9",
"Referer":BASE+"/option-chain","Origin":BASE}

def parse_expiry(value):
    for fmt in ("%d-%b-%Y","%d-%B-%Y","%Y-%m-%d"):
        try:return datetime.strptime(value,fmt).date()
        except ValueError:pass
    raise ValueError(f"Unsupported NSE expiry date: {value!r}")

def fetch_chain(session,expiry):
    r=session.get(BASE+"/api/option-chain-v3",params={"type":"Indices","symbol":"NIFTY","expiry":expiry},timeout=20)
    r.raise_for_status(); p=r.json(); rec=p.get("records") or {}
    data=rec.get("data") or p.get("data")
    if not isinstance(data,list):raise RuntimeError("NSE response missing records.data")
    spot=rec.get("underlyingValue",p.get("underlyingValue"))
    if spot is None:raise RuntimeError("NSE response missing underlyingValue")
    return float(spot),data

def _within_market_hours(local):
    """NSE weekday collection window with a five-minute scheduler grace period."""
    local_time = local.time().replace(tzinfo=None)
    return local.weekday() < 5 and time(9,15) <= local_time <= time(15,45)


def collect(database_url=None, snapshot_at=None):
    url=database_url or os.environ.get("NIFTY_OPTIONS_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:raise RuntimeError("NIFTY_OPTIONS_DATABASE_URL or DATABASE_URL is required")
    now=datetime.now(timezone.utc); local=now.astimezone(IST)
    snapshot_ts=snapshot_at or now
    if snapshot_ts.tzinfo is None: raise ValueError("snapshot_at must be timezone-aware")
    snapshot_ts=snapshot_ts.astimezone(timezone.utc)
    if not _within_market_hours(local):
        raise RuntimeError("Only NSE weekdays 09:15–15:45 IST are permitted")
    session=requests.Session(); session.headers.update(HEADERS)
    try:
        warm=session.get(BASE+"/option-chain",timeout=20); warm.raise_for_status()
        info=session.get(BASE+"/api/option-chain-contract-info",params={"symbol":"NIFTY"},timeout=20)
        info.raise_for_status(); p=info.json()
        values=p.get("expiryDates") or (p.get("records") or {}).get("expiryDates") or []
        expiries=sorted({parse_expiry(x) for x in values if x and parse_expiry(x)>=local.date()})
        if len(expiries)<2:raise RuntimeError("Fewer than two active expiries returned")
        rows=[]; spot=None
        for expiry in expiries[:2]:
            expiry_text=expiry.strftime("%d-%b-%Y"); expiry_spot,data=fetch_chain(session,expiry_text)
            spot=expiry_spot if spot is None else spot
            indexed={int(x["strikePrice"]):x for x in data if isinstance(x,dict) and x.get("strikePrice") is not None}
            strikes=sorted(indexed)
            if not strikes:continue
            atm=min(range(len(strikes)),key=lambda i:abs(strikes[i]-spot))
            selected=strikes[max(0,atm-10):atm+11]
            settlement=datetime.combine(expiry,time(10,0),tzinfo=timezone.utc)
            for strike in selected:
                item=indexed[strike]
                for side in ("CE","PE"):
                    q=item.get(side)
                    if not isinstance(q,dict):continue
                    rows.append((snapshot_ts,expiry,strike,side,int(q.get("openInterest") or 0),
                      int(q.get("changeinOpenInterest") or 0),
                      float(q["impliedVolatility"]) if q.get("impliedVolatility") is not None else None,
                      float(q["lastPrice"]) if q.get("lastPrice") is not None else None,
                      int(q.get("totalTradedVolume") or 0),spot,settlement))
        if not rows:raise RuntimeError("No CE/PE contracts returned in ATM window")
        with psycopg.connect(url,sslmode="require") as conn:
            with conn.cursor() as cur:
                cur.executemany("""INSERT INTO options_oi.nifty_chain_snapshots
                (snapshot_ts,expiry_date,strike_price,option_type,open_interest,change_in_oi,
                 implied_volatility,last_price,total_traded_volume,spot_price,expiry_ts)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (snapshot_ts,expiry_date,strike_price,option_type) DO UPDATE SET
                open_interest=EXCLUDED.open_interest,change_in_oi=EXCLUDED.change_in_oi,
                implied_volatility=EXCLUDED.implied_volatility,last_price=EXCLUDED.last_price,
                total_traded_volume=EXCLUDED.total_traded_volume,spot_price=EXCLUDED.spot_price,
                expiry_ts=EXCLUDED.expiry_ts""",rows)
                cur.execute("DELETE FROM options_oi.nifty_chain_snapshots WHERE expiry_ts < %s - INTERVAL '24 hours'",(now,))
        print(f"Saved {len(rows)} NIFTY option rows; spot={spot}; snapshot={snapshot_ts.isoformat()}")
    finally:session.close()

if __name__=="__main__":collect()
