"""Aiven-only raw BTCUSD 30m PRICE/OI candle collector.

No Neon baseline, AMT profile, evaluator, or shadow-playbook dependencies.
"""
from __future__ import annotations

import json
import urllib.parse
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

REST_URL = "https://api.india.delta.exchange/v2/history/candles"
RESOLUTION = "30m"
SLOT_SECONDS = 1800
BACKFILL_SECONDS = 7 * 24 * 3600


def fetch_candles(symbol, start_ts, end_ts, fetcher=None):
    if fetcher is None:
        query = urllib.parse.urlencode({
            "resolution": RESOLUTION, "symbol": symbol,
            "start": int(start_ts), "end": int(end_ts),
        })
        request = urllib.request.Request(
            REST_URL + "?" + query,
            headers={"Accept": "application/json", "User-Agent": "delta-aiven-raw/1.0"},
        )
        retry_delays = (2, 5, 10)
        for attempt in range(len(retry_delays) + 1):
            try:
                with urllib.request.urlopen(request, timeout=25) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as exc:
                if (exc.code < 500 and exc.code != 429) or attempt == len(retry_delays):
                    raise
                time.sleep(retry_delays[attempt])
            except (urllib.error.URLError, TimeoutError):
                if attempt == len(retry_delays):
                    raise
                time.sleep(retry_delays[attempt])
    else:
        payload = fetcher(symbol, start_ts, end_ts)
    if not payload.get("success") or not isinstance(payload.get("result"), list):
        raise RuntimeError(f"Delta candle response invalid for {symbol}")
    result = {}
    for row in payload["result"]:
        if not isinstance(row, dict) or row.get("time") is None:
            continue
        ts = int(row["time"])
        if ts % SLOT_SECONDS:
            raise ValueError(f"Off-grid BTC candle {ts} for {symbol}")
        def pick(*keys):
            return next((row[k] for k in keys if row.get(k) is not None), None)
        candle = {
            "time": ts, "open": pick("open", "o"), "high": pick("high", "h"),
            "low": pick("low", "l"), "close": pick("close", "c"),
            "volume": pick("volume", "v"), "raw": row,
        }
        if any(candle[k] is None for k in ("open", "high", "low", "close")):
            raise ValueError(f"Incomplete BTC OHLC for {symbol} at {ts}")
        result[ts] = candle
    return result


def collect(database_url, now=None, fetcher=None, connect=None):
    if not database_url:
        raise RuntimeError("An explicit Aiven database_url is required")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    now = now.astimezone(timezone.utc)
    end = int(now.timestamp())
    start = end - BACKFILL_SECONDS
    price = fetch_candles("BTCUSD", start, end, fetcher)
    oi = fetch_candles("OI:BTCUSD", start, end, fetcher)
    paired = sorted(set(price) & set(oi))
    completed = [ts for ts in paired if ts + SLOT_SECONDS <= end]
    if not completed:
        raise RuntimeError("No completed paired BTCUSD PRICE/OI candles")
    if connect is None:
        import psycopg
        connect = psycopg.connect
    confirmed = []
    provisional = []
    for ts in paired:
        candle_time = datetime.fromtimestamp(ts, timezone.utc)
        target = confirmed if ts + SLOT_SECONDS <= end else provisional
        for symbol, series, candle in (
            ("BTCUSD", "PRICE", price[ts]), ("OI:BTCUSD", "OI", oi[ts])
        ):
            row = (
                symbol, series, candle_time, candle["open"], candle["high"],
                candle["low"], candle["close"], candle["volume"],
                json.dumps(candle["raw"], separators=(",", ":"), sort_keys=True),
            )
            target.append(row)
    with connect(database_url, sslmode="require", connect_timeout=20) as conn:
        with conn.cursor() as cur:
            if confirmed:
                cur.executemany(
                    """INSERT INTO research.delta_candles
                    (source,symbol,series_type,resolution,candle_time,open_value,high_value,
                     low_value,close_value,volume,raw_payload,retrieved_at)
                    VALUES ('delta_india',%s,%s,'30m',%s,%s,%s,%s,%s,%s,%s::jsonb,now())
                    ON CONFLICT (source,symbol,series_type,resolution,candle_time)
                    DO UPDATE SET open_value=EXCLUDED.open_value,high_value=EXCLUDED.high_value,
                      low_value=EXCLUDED.low_value,close_value=EXCLUDED.close_value,
                      volume=EXCLUDED.volume,raw_payload=EXCLUDED.raw_payload,retrieved_at=now()""",
                    confirmed,
                )
                cur.execute(
                    """DELETE FROM research.delta_candles_provisional
                    WHERE source='delta_india' AND symbol IN ('BTCUSD','OI:BTCUSD')
                      AND resolution='30m' AND candle_time = ANY(%s)""",
                    ([r[2] for r in confirmed],),
                )
            if provisional:
                cur.executemany(
                    """INSERT INTO research.delta_candles_provisional
                    (source,symbol,series_type,resolution,candle_time,open_value,high_value,
                     low_value,close_value,volume,raw_payload,status,observed_at)
                    VALUES ('delta_india',%s,%s,'30m',%s,%s,%s,%s,%s,%s,%s::jsonb,
                            'PROVISIONAL_INCOMPLETE',now())
                    ON CONFLICT (source,symbol,series_type,resolution,candle_time)
                    DO UPDATE SET open_value=EXCLUDED.open_value,high_value=EXCLUDED.high_value,
                      low_value=EXCLUDED.low_value,close_value=EXCLUDED.close_value,
                      volume=EXCLUDED.volume,raw_payload=EXCLUDED.raw_payload,
                      status='PROVISIONAL_INCOMPLETE',observed_at=now()""",
                    provisional,
                )
    return {
        "paired_slots": len(paired), "confirmed_rows": len(confirmed),
        "provisional_rows": len(provisional),
        "latest_completed_utc": datetime.fromtimestamp(completed[-1], timezone.utc).isoformat(),
    }
