import os
import unittest
from unittest.mock import patch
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


    def test_worker08_cli_skips_cleanly_without_writer_secret(self):
        from aie_shadow_trade_worker import main
        with patch.dict(os.environ,{"AIE_SHADOW_TRADE_DATABASE_URL":""},clear=False), patch("sys.argv",["aie_shadow_trade_worker.py"]):
            self.assertEqual(main(),0)

    def test_worker10_database_url_accepts_exact_neon_pooler_host(self):
        from aie_shadow_trade_worker import _validated_database_url
        url="postgresql://aie_shadow_trade_login:pw@ep-quiet-fire-aonmrr31-pooler.c-2.ap-southeast-1.aws.neon.tech/amt_research?sslmode=require&channel_binding=require"
        with patch.dict(os.environ,{"TEST_AIE_URL":url},clear=False):
            self.assertEqual(
                _validated_database_url(
                    "TEST_AIE_URL",
                    expected_host="ep-quiet-fire-aonmrr31.c-2.ap-southeast-1.aws.neon.tech",
                    expected_database="amt_research",
                    expected_role="aie_shadow_trade_login",
                ),
                url,
            )

    def test_worker11_database_url_still_rejects_wrong_database(self):
        from aie_shadow_trade_worker import _validated_database_url
        url="postgresql://aie_shadow_trade_login:pw@ep-quiet-fire-aonmrr31-pooler.c-2.ap-southeast-1.aws.neon.tech/wrong_db"
        with patch.dict(os.environ,{"TEST_AIE_URL":url},clear=False):
            with self.assertRaisesRegex(RuntimeError,"DATABASE_MISMATCH"):
                _validated_database_url(
                    "TEST_AIE_URL",
                    expected_host="ep-quiet-fire-aonmrr31.c-2.ap-southeast-1.aws.neon.tech",
                    expected_database="amt_research",
                    expected_role="aie_shadow_trade_login",
                )

    def test_worker09_database_url_rejects_wrong_branch_host_and_role(self):
        from aie_shadow_trade_worker import _validated_database_url
        with patch.dict(os.environ,{"TEST_AIE_URL":"postgresql://wrong:pw@wrong-host/amt_research"},clear=False):
            with self.assertRaisesRegex(RuntimeError,"HOST_OR_SCHEME_MISMATCH"):
                _validated_database_url("TEST_AIE_URL",expected_host="ep-quiet-fire-aonmrr31-pooler.c-2.ap-southeast-1.aws.neon.tech",expected_database="amt_research",expected_role="aie_shadow_trade_login")
        with patch.dict(os.environ,{"TEST_AIE_URL":"postgresql://wrong:pw@ep-quiet-fire-aonmrr31-pooler.c-2.ap-southeast-1.aws.neon.tech/amt_research"},clear=False):
            with self.assertRaisesRegex(RuntimeError,"ROLE_MISMATCH"):
                _validated_database_url("TEST_AIE_URL",expected_host="ep-quiet-fire-aonmrr31-pooler.c-2.ap-southeast-1.aws.neon.tech",expected_database="amt_research",expected_role="aie_shadow_trade_login")


if __name__=="__main__":
    unittest.main(verbosity=2)
