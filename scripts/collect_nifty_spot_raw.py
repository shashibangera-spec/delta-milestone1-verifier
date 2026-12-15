"""Raw Yahoo Finance NIFTY 50 SPOT 15m OHLCV collector for Aiven."""
from __future__ import annotations

from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

SYMBOL = "^NSEI"
SOURCE = "yahoo_finance"
RESOLUTION = "15m"


def normalize_frame(frame, now=None):
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if getattr(getattr(frame, "columns", None), "nlevels", 1) > 1:
        frame = frame.copy()
        frame.columns = [column[0] for column in frame.columns]
    rows = []
    for index, row in frame.iterrows():
        stamp = index.to_pydatetime() if hasattr(index, "to_pydatetime") else index
        if stamp.tzinfo is None:
            # yfinance intraday indexes are exchange-local when naive.
            from zoneinfo import ZoneInfo
            stamp = stamp.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
        stamp = stamp.astimezone(timezone.utc)
        if (now - stamp).total_seconds() < 15 * 60:
            continue
        def value(key):
            item = row.get(key)
            return None if item is None else float(item) if str(item) != "nan" else None
        values = {key: value(key) for key in ("Open", "High", "Low", "Close")}
        if any(values[key] is None for key in values):
            continue
        volume = value("Volume")
        rows.append((stamp, values["Open"], values["High"], values["Low"],
                     values["Close"], volume))
    return rows


def collect(database_url, now=None, downloader=None, connect=None):
    if not database_url:
        raise RuntimeError("An explicit Aiven database_url is required")
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    local_now = now.astimezone(ZoneInfo("Asia/Kolkata"))
    if local_now.weekday() >= 5 or not (time(9, 0) <= local_now.time().replace(tzinfo=None) <= time(16, 0)):
        return {"skipped": "outside NSE market hours"}
    if downloader is None:
        import yfinance as yf
        frame = yf.download(SYMBOL, period="5d", interval=RESOLUTION,
                            auto_adjust=False, progress=False, threads=False)
    else:
        frame = downloader(SYMBOL, period="5d", interval=RESOLUTION,
                           auto_adjust=False, progress=False, threads=False)
    if frame is None or frame.empty:
        raise RuntimeError("Yahoo Finance returned no NIFTY 15m candles")
    rows = normalize_frame(frame, now=now)
    if not rows:
        raise RuntimeError("Yahoo Finance returned no completed NIFTY 15m candles")
    if connect is None:
        import psycopg
        connect = psycopg.connect
    with connect(database_url, sslmode="require", connect_timeout=20) as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO research.nifty_ohlc_15m
                (source,symbol,resolution,candle_time,open_value,high_value,low_value,
                 close_value,volume,retrieved_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,now())
                ON CONFLICT (source,symbol,resolution,candle_time) DO UPDATE SET
                  open_value=EXCLUDED.open_value,high_value=EXCLUDED.high_value,
                  low_value=EXCLUDED.low_value,close_value=EXCLUDED.close_value,
                  volume=EXCLUDED.volume,retrieved_at=now()""",
                [(SOURCE, SYMBOL, RESOLUTION, *row) for row in rows],
            )
    return {"symbol": SYMBOL, "rows_saved": len(rows),
            "latest_candle_utc": rows[-1][0].isoformat()}
