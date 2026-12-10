import unittest
from datetime import datetime, timedelta, timezone

from aie_shadow_trade_worker import FINALIZED_BTC_CANDLES_SQL, _start_at, load_finalized_source_candles

UTC=timezone.utc
BASE=datetime(2026,12,11,0,0,tzinfo=UTC)

class FakeReader:
    def __init__(self, rows):
        self.rows=rows
        self.calls=[]
    def execute(self,sql,params=None):
        self.calls.append((sql,params))
        class Cursor:
            def __init__(self,rows): self.rows=rows
            def fetchall(self): return self.rows
        return Cursor(self.rows)

class AIEShadowTradeWorkerTests(unittest.TestCase):
    def test_worker01_source_query_is_btcusd_price_30m_only(self):
        self.assertIn("symbol = 'BTCUSD'",FINALIZED_BTC_CANDLES_SQL)
        self.assertIn("series_type = 'PRICE'",FINALIZED_BTC_CANDLES_SQL)
        self.assertIn("resolution = '30m'",FINALIZED_BTC_CANDLES_SQL)

    def test_worker02_source_query_excludes_unclosed_bars(self):
        self.assertIn("candle_time + INTERVAL '30 minutes' <= %(as_of)s",FINALIZED_BTC_CANDLES_SQL)

    def test_worker03_pending_trade_starts_at_first_eligible_bar(self):
        self.assertEqual(_start_at({"next_eligible_bar_open":BASE}),BASE)

    def test_worker04_active_trade_starts_after_last_processed_bar(self):
        self.assertEqual(_start_at({"last_processed_candle_open":BASE}),BASE+timedelta(minutes=30))

    def test_worker05_source_reader_is_forced_read_only(self):
        reader=FakeReader([{"source_candle_id":1,"candle_time":BASE}])
        rows=load_finalized_source_candles(reader,{"next_eligible_bar_open":BASE},BASE+timedelta(hours=1))
        self.assertEqual(reader.calls[0][0],"SET TRANSACTION READ ONLY")
        self.assertEqual(len(rows),1)
        self.assertEqual(reader.calls[1][1],{"start_at":BASE,"as_of":BASE+timedelta(hours=1)})

    def test_worker06_naive_asof_is_rejected(self):
        reader=FakeReader([])
        with self.assertRaisesRegex(ValueError,"TIMEZONE_AWARE"):
            load_finalized_source_candles(reader,{"next_eligible_bar_open":BASE},datetime(2026,12,11))

    def test_worker07_trade_without_cursor_or_eligibility_is_not_loaded(self):
        reader=FakeReader([])
        self.assertEqual(load_finalized_source_candles(reader,{},BASE),[])
        self.assertEqual(reader.calls,[])


if __name__=="__main__":
    unittest.main(verbosity=2)
