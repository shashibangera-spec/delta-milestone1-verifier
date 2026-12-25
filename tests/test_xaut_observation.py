from datetime import datetime, timezone
import pytest

from scripts.collect_xaut_options import normalize, select_rows, collect as collect_xaut_options
from scripts.collect_xaut_candles import collect as collect_xaut_candles, BACKFILL_SECONDS


def option(symbol, product_id, side, expiry, strike, oi=1200):
    return {"symbol":symbol,"product_id":product_id,
      "contract_type":"call_options" if side=="C" else "put_options",
      "oi":oi,"oi_value_usd":1234,"quotes":{"mark_iv":0.42,"last_price":12.5},
      "greeks":{"delta":0.5 if side=="C" else -0.5,"gamma":0.001},
      "volume":10,"spot_price":4020.0}


def test_xaut_option_contract_multiplier_and_1600_utc_expiry():
    row=normalize(option("C-XAUT-4020-011226",1,"C","011226",4020))
    assert row["oi_contracts"]==1200
    assert row["oi_xaut"]==pytest.approx(1.2)
    assert row["expiry_ts"]==datetime(2026,12,1,16,tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("quote_price", "top_level_price", "close_price", "expected"),
    [
        (11.5, 12.5, 13.5, 11.5),
        (None, 12.5, 13.5, 12.5),
        (None, None, 13.5, 13.5),
        (None, None, None, None),
    ],
)
def test_xaut_last_price_uses_btc_fallback_order_without_mark_price(
    quote_price, top_level_price, close_price, expected
):
    row = option("C-XAUT-4020-111226", 1, "C", "111226", 4020)
    row["quotes"].pop("last_price")
    if quote_price is not None:
        row["quotes"]["last_price"] = quote_price
    if top_level_price is not None:
        row["last_price"] = top_level_price
    if close_price is not None:
        row["close"] = close_price
    row["mark_price"] = 999.0

    assert normalize(row)["last_price"] == expected


def test_xaut_missing_premium_does_not_interrupt_metrics_or_two_expiry_collection():
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    current = option("C-XAUT-4020-111226", 101, "C", "111226", 4020)
    current["quotes"].pop("last_price")
    current["mark_price"] = 999.0
    next_day = option("P-XAUT-4020-121226", 102, "P", "121226", 4020)
    next_day["quotes"].pop("last_price")
    next_day["close"] = 24.75
    rows = [current, next_day]
    conn = FakeConnection()
    payload = {
        "success": True,
        "timestamp": int(now.timestamp() * 1_000_000),
        "spot_price": 4020,
        "result": rows,
    }

    out = collect_xaut_options(
        "postgresql://test", fetcher=lambda: payload,
        connect=lambda *a, **k: conn,
    )

    assert out["rows_saved"] == 2
    assert out["expiries"] == ["2026-12-11", "2026-12-12"]
    saved = conn.cur.executed[0][1]
    assert len(saved) == 2
    by_expiry = {row[3].isoformat(): row for row in saved}

    current_saved = by_expiry["2026-12-11"]
    assert current_saved[7] == 1200.0
    assert current_saved[11] == 0.42
    assert current_saved[12] == 0.5
    assert current_saved[13] == 0.001
    assert current_saved[15] is None  # mark_price is deliberately not substituted

    next_saved = by_expiry["2026-12-12"]
    assert next_saved[7] == 1200.0
    assert next_saved[11] == 0.42
    assert next_saved[12] == -0.5
    assert next_saved[13] == 0.001
    assert next_saved[15] == 24.75


def test_xaut_chain_selects_two_expiries_and_atm_plus_minus_18_strikes():
    rows=[];pid=1
    for expiry in ("011226","041226"):
        for strike in range(3900,4150,10):
            for side in ("C","P"):
                rows.append(option(f"{side}-XAUT-{strike}-{expiry}",pid,side,expiry,strike));pid+=1
    selected=select_rows(rows,4020,datetime(2026,11,30,10,tzinfo=timezone.utc))
    assert len(selected)==100
    assert len({r["expiry_ts"] for r in selected})==2
    for expiry in {r["expiry_ts"] for r in selected}:
        strikes={r["strike_price"] for r in selected if r["expiry_ts"]==expiry}
        assert len(strikes)==25
        assert min(strikes)<=4020<=max(strikes)


def test_xaut_chain_selects_three_expiries_and_atm_plus_minus_18_strikes():
    rows=[]; pid=1
    for expiry in ("011226", "021226", "041226"):
        for strike in range(3900, 4150, 10):
            for side in ("C", "P"):
                rows.append(option(f"{side}-XAUT-{strike}-{expiry}", pid, side, expiry, strike)); pid += 1
    selected=select_rows(rows, 4020, datetime(2026,11,30,10,tzinfo=timezone.utc))
    assert len({r["expiry_ts"] for r in selected}) == 3
    assert {r["expiry_date"].isoformat() for r in selected} == {"2026-12-01", "2026-12-02", "2026-12-04"}
    assert len(selected) == 150

def test_xaut_option_parser_rejects_other_underlyings():
    with pytest.raises(ValueError):
        normalize(option("C-BTC-4020-011226",1,"C","011226",4020))


class FakeCursor:
    def __init__(self): self.executed=[]; self.rowcount=1
    def executemany(self,sql,rows): self.executed.append((sql,list(rows)))
    def execute(self,sql,args=None): self.executed.append((sql,args))
    def __enter__(self): return self
    def __exit__(self,*args): pass

class FakeConnection:
    def __init__(self): self.cur=FakeCursor()
    def cursor(self): return self.cur
    def __enter__(self): return self
    def __exit__(self,*args): pass


def test_xaut_options_collect_writes_only_xaut_table_with_api_snapshot_time():
    conn=FakeConnection()
    rows=[option(f"{side}-XAUT-{strike}-011226",i,side,"011226",strike)
          for i,(strike,side) in enumerate([(4010,"C"),(4010,"P"),(4020,"C"),(4020,"P")],1)]
    payload={"success":True,"timestamp":1796032800000000,"spot_price":4020,"result":rows}
    out=collect_xaut_options("postgresql://test",fetcher=lambda:payload,
                             connect=lambda *a,**k:conn)
    assert out["rows_saved"]==4
    insert=conn.cur.executed[0][0]
    assert "options_oi.xaut_chain_snapshots" in insert
    assert "btc_chain_snapshots" not in insert


def candle(ts,close):
    return {"time":ts,"open":close-1,"high":close+1,"low":close-2,"close":close,"volume":5}


def test_xaut_candle_collector_backfills_seven_days_and_writes_paired_series():
    now=datetime(2026,11,30,12,2,tzinfo=timezone.utc)
    ts=int(datetime(2026,11,30,10,0,tzinfo=timezone.utc).timestamp())
    seen=[]; conn=FakeConnection()
    expected_latest = int(now.timestamp()) // 1800 * 1800 - 1800
    def fetcher(symbol,start,end):
        seen.append((symbol,start,end))
        return {"success":True,"result":[candle(ts,4000),candle(ts+1800,4001),
                                         candle(expected_latest,4002)]}
    out=collect_xaut_candles("postgresql://test",now=now,fetcher=fetcher,
                             connect=lambda *a,**k:conn)
    assert out["backfill_days"]==7
    assert seen[0][1]==int(now.timestamp())-BACKFILL_SECONDS
    assert [x[0] for x in seen]==["XAUTUSD","OI:XAUTUSD"]
    inserts=[x for x in conn.cur.executed if "research.delta_candles" in x[0]]
    assert len(inserts)==1
    assert len(inserts[0][1])==6
    assert "BTCUSD" not in inserts[0][0]
    assert out["rows_attempted"]==6


def test_xaut_candle_collector_refuses_unpaired_candles():
    now=datetime(2026,11,30,12,2,tzinfo=timezone.utc)
    ts=int(datetime(2026,11,30,10,0,tzinfo=timezone.utc).timestamp())
    def fetcher(symbol,start,end):
        return {"success":True,"result":[candle(ts,4000)] if symbol=="XAUTUSD" else []}
    with pytest.raises(RuntimeError,match="paired"):
        collect_xaut_candles("postgresql://test",now=now,fetcher=fetcher,
                             connect=lambda *a,**k:FakeConnection())


def test_xaut_collector_integration_does_not_attach_to_btc_playbook_or_gamma():
    import inspect, continuous_collector
    source=inspect.getsource(continuous_collector.collect_xaut_safely)
    assert "collect_xaut_candles" in source and "collect_xaut_options" in source
    assert "collect_options_snapshot" not in source
    assert "playbook" not in source.lower() and "gamma" not in source.lower()


def test_xaut_chain_keeps_live_same_day_expiry_and_selects_next_expiry():
    rows=[]; pid=1
    for expiry in ("301126","011226","041226"):
        for strike in (3620,3630,3640):
            for side in ("C","P"):
                rows.append(option(f"{side}-XAUT-{strike}-{expiry}",pid,side,expiry,strike));pid+=1
    selected=select_rows(rows,3630,datetime(2026,11,30,13,0,tzinfo=timezone.utc))
    assert {r["expiry_date"].isoformat() for r in selected}=={"2026-11-30","2026-12-01","2026-12-04"}


def test_xaut_chain_rolls_same_day_expiry_at_exact_1600_utc():
    rows=[]; pid=1
    for expiry in ("301126","011226","041226"):
        for strike in (3620,3630,3640):
            for side in ("C","P"):
                rows.append(option(f"{side}-XAUT-{strike}-{expiry}",pid,side,expiry,strike));pid+=1
    selected=select_rows(rows,3630,datetime(2026,11,30,16,0,tzinfo=timezone.utc))
    assert {r["expiry_date"].isoformat() for r in selected}=={"2026-12-01","2026-12-04"}
