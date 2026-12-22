"""Isolated XAUTUSD 30m PRICE/OI collector; no BTC integrity or signal coupling."""
from __future__ import annotations
import json, os, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone

REST_URL="https://api.india.delta.exchange/v2/history/candles"
RESOLUTION="30m"
SLOT_SECONDS=1800
BACKFILL_SECONDS=7*24*3600

def fetch_candles(symbol,start_ts,end_ts,fetcher=None):
    if fetcher is None:
        query=urllib.parse.urlencode({"resolution":RESOLUTION,"symbol":symbol,"start":int(start_ts),"end":int(end_ts)})
        request=urllib.request.Request(REST_URL+"?"+query,headers={"Accept":"application/json","User-Agent":"delta-xaut-observer/1.0"})
        retry_delays = (2, 5, 10)
        for attempt in range(len(retry_delays) + 1):
            try:
                with urllib.request.urlopen(request,timeout=25) as response: payload=json.loads(response.read().decode())
                break
            except urllib.error.HTTPError as exc:
                if exc.code < 500 and exc.code != 429 or attempt == len(retry_delays):
                    raise
                time.sleep(retry_delays[attempt])
            except (urllib.error.URLError, TimeoutError):
                if attempt == len(retry_delays):
                    raise
                time.sleep(retry_delays[attempt])
    else: payload=fetcher(symbol,start_ts,end_ts)
    if not payload.get("success") or not isinstance(payload.get("result"),list):
        raise RuntimeError(f"Delta XAUT candle response invalid for {symbol}")
    out={}
    for row in payload["result"]:
        if not isinstance(row,dict) or row.get("time") is None: continue
        ts=int(row["time"])
        if ts%SLOT_SECONDS: raise ValueError(f"Off-grid XAUT candle {ts} for {symbol}")
        def pick(*keys):
            return next((row[k] for k in keys if row.get(k) is not None),None)
        values={"time":ts,"open":pick("open","o"),"high":pick("high","h"),
          "low":pick("low","l"),"close":pick("close","c"),"volume":pick("volume","v"),"raw":row}
        if any(values[k] is None for k in ("open","high","low","close")):
            raise ValueError(f"Incomplete XAUT OHLC for {symbol} at {ts}")
        out[ts]=values
    return out

def collect(database_url=None,now=None,fetcher=None,connect=None):
    db=database_url or os.environ.get("DATABASE_URL")
    if not db: raise RuntimeError("DATABASE_URL is required")
    now=now or datetime.now(timezone.utc)
    if now.tzinfo is None: raise ValueError("now must be timezone-aware")
    now=now.astimezone(timezone.utc)
    end=int(now.timestamp())
    start=end-BACKFILL_SECONDS
    price=fetch_candles("XAUTUSD",start,end,fetcher)
    oi=fetch_candles("OI:XAUTUSD",start,end,fetcher)
    paired=sorted(set(price)&set(oi))
    if not paired: raise RuntimeError("No paired XAUT PRICE/OI candles returned")
    # Keep only fully closed 30m candles; this collector has no provisional writes.
    paired=[ts for ts in paired if ts+SLOT_SECONDS<=end]
    if not paired: raise RuntimeError("No completed paired XAUT candles")
    expected_latest_slot = int(now.timestamp()) // SLOT_SECONDS * SLOT_SECONDS - SLOT_SECONDS
    actual_latest_slot = paired[-1]
    if actual_latest_slot != expected_latest_slot:
        raise RuntimeError(
            "XAUT latest paired candle mismatch: "
            f"expected={datetime.fromtimestamp(expected_latest_slot, timezone.utc).isoformat()}, "
            f"actual={datetime.fromtimestamp(actual_latest_slot, timezone.utc).isoformat()}"
        )
    if connect is None:
        import psycopg
        connect=psycopg.connect
    write_rows=[]
    for ts in paired:
        candle_time=datetime.fromtimestamp(ts,timezone.utc)
        for symbol,series,candle in (("XAUTUSD","PRICE",price[ts]),("OI:XAUTUSD","OI",oi[ts])):
            write_rows.append((symbol,series,candle_time,candle["open"],candle["high"],
              candle["low"],candle["close"],candle["volume"],
              json.dumps(candle["raw"],separators=(",",":"),sort_keys=True)))
    with connect(db,sslmode="require") as conn:
      with conn.cursor() as cur:
        cur.executemany("""INSERT INTO research.delta_candles
          (source,symbol,series_type,resolution,candle_time,open_value,high_value,low_value,
           close_value,volume,raw_payload,retrieved_at)
          VALUES ('delta_india',%s,%s,'30m',%s,%s,%s,%s,%s,%s,%s::jsonb,now())
          ON CONFLICT (source,symbol,series_type,resolution,candle_time) DO UPDATE SET
            open_value=EXCLUDED.open_value,high_value=EXCLUDED.high_value,low_value=EXCLUDED.low_value,
            close_value=EXCLUDED.close_value,volume=EXCLUDED.volume,raw_payload=EXCLUDED.raw_payload,
            retrieved_at=now()
          WHERE (research.delta_candles.open_value,research.delta_candles.high_value,
                 research.delta_candles.low_value,research.delta_candles.close_value,
                 research.delta_candles.volume,research.delta_candles.raw_payload)
            IS DISTINCT FROM (EXCLUDED.open_value,EXCLUDED.high_value,EXCLUDED.low_value,
                              EXCLUDED.close_value,EXCLUDED.volume,EXCLUDED.raw_payload)""",write_rows)
    return {"paired_candles":len(paired),"rows_attempted":len(write_rows),
      "first_candle_utc":datetime.fromtimestamp(paired[0],timezone.utc).isoformat(),
      "last_candle_utc":datetime.fromtimestamp(paired[-1],timezone.utc).isoformat(),
      "backfill_days":7}
