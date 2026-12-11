import unittest
from datetime import datetime, timedelta, timezone

from continuous_collector import (
    SLOT_SECONDS,
    next_scheduled_wake,
    expected_latest_candle_open,
    retry_deadline_for,
    EXPECTED_PRICE_ROWS,
    EXPECTED_OI_ROWS,
    EXPECTED_FEATURE_ROWS,
    EXPECTED_FEATURE_START_UTC,
    EXPECTED_FEATURE_MAX_UTC,
    EXPECTED_FEATURE_BASELINE_CHECKSUM,
    EXPECTED_BASELINE_START_UTC,
    EXPECTED_BASELINE_MAX_UTC,
    EXPECTED_PRICE_BASELINE_CHECKSUM,
    EXPECTED_OI_BASELINE_CHECKSUM,
    validate_historical_candle_baseline,
    validate_feature_baseline,
    validate_incremental_series_integrity,
)


class CollectorSafetyTests(unittest.TestCase):
    def setUp(self):
        self.baseline = {
            "PRICE": {
                "row_count": EXPECTED_PRICE_ROWS,
                "first_time": EXPECTED_BASELINE_START_UTC,
                "last_time": EXPECTED_BASELINE_MAX_UTC,
                "checksum": EXPECTED_PRICE_BASELINE_CHECKSUM,
            },
            "OI": {
                "row_count": EXPECTED_OI_ROWS,
                "first_time": EXPECTED_BASELINE_START_UTC,
                "last_time": EXPECTED_BASELINE_MAX_UTC,
                "checksum": EXPECTED_OI_BASELINE_CHECKSUM,
            },
        }

    def test_grid_is_thirty_minutes(self):
        self.assertEqual(SLOT_SECONDS, 1800)

    def test_collector_wakes_at_next_utc_02_or_32_boundary(self):
        cases = [
            (datetime(2026, 11, 28, 0, 1, 59, tzinfo=timezone.utc), datetime(2026, 11, 28, 0, 2, tzinfo=timezone.utc)),
            (datetime(2026, 11, 28, 0, 2, tzinfo=timezone.utc), datetime(2026, 11, 28, 0, 32, tzinfo=timezone.utc)),
            (datetime(2026, 11, 28, 0, 31, 59, tzinfo=timezone.utc), datetime(2026, 11, 28, 0, 32, tzinfo=timezone.utc)),
            (datetime(2026, 11, 28, 0, 32, tzinfo=timezone.utc), datetime(2026, 11, 28, 1, 2, tzinfo=timezone.utc)),
            (datetime(2026, 11, 28, 23, 40, tzinfo=timezone.utc), datetime(2026, 11, 29, 0, 2, tzinfo=timezone.utc)),
        ]
        for now, expected in cases:
            with self.subTest(now=now):
                self.assertEqual(next_scheduled_wake(now), expected)

    def test_expected_latest_candle_is_last_fully_closed_slot(self):
        self.assertEqual(
            expected_latest_candle_open(datetime(2026, 11, 28, 0, 2, tzinfo=timezone.utc)),
            int(datetime(2026, 11, 27, 23, 30, tzinfo=timezone.utc).timestamp()),
        )
        self.assertEqual(
            expected_latest_candle_open(datetime(2026, 11, 28, 0, 32, tzinfo=timezone.utc)),
            int(datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc).timestamp()),
        )

    def test_collector_retries_stop_before_playbook_run(self):
        self.assertEqual(
            retry_deadline_for(datetime(2026, 11, 28, 0, 2, tzinfo=timezone.utc)),
            datetime(2026, 11, 28, 0, 6, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(
            retry_deadline_for(datetime(2026, 11, 28, 0, 32, tzinfo=timezone.utc)),
            datetime(2026, 11, 28, 0, 36, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(
            retry_deadline_for(datetime(2026, 11, 28, 0, 7, tzinfo=timezone.utc)),
            datetime(2026, 11, 28, 0, 7, tzinfo=timezone.utc),
        )

    def test_original_baseline_constants_remain_fixed(self):
        self.assertEqual(EXPECTED_PRICE_ROWS, 8641)
        self.assertEqual(EXPECTED_OI_ROWS, 8641)
        self.assertEqual(EXPECTED_FEATURE_ROWS, 1800)
        self.assertEqual(EXPECTED_BASELINE_MAX_UTC, datetime(2026, 11, 17, 0, 0, tzinfo=timezone.utc))

    def test_valid_original_baseline_passes_even_when_live_tables_have_more_rows(self):
        # The validator receives the fixed historical prefix, never the live total.
        validate_historical_candle_baseline(self.baseline)

    def test_missing_historical_series_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "Missing historical OI"):
            validate_historical_candle_baseline({"PRICE": self.baseline["PRICE"]})

    def test_historical_row_count_change_fails_closed(self):
        changed = {**self.baseline, "PRICE": {**self.baseline["PRICE"], "row_count": 8795}}
        with self.assertRaisesRegex(RuntimeError, "row-count mismatch"):
            validate_historical_candle_baseline(changed)

    def test_historical_checksum_change_fails_closed(self):
        changed = {**self.baseline, "OI": {**self.baseline["OI"], "checksum": "tampered"}}
        with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
            validate_historical_candle_baseline(changed)

    def test_historical_time_range_change_fails_closed(self):
        changed = {
            **self.baseline,
            "PRICE": {
                **self.baseline["PRICE"],
                "last_time": datetime(2026, 11, 17, 0, 30, tzinfo=timezone.utc),
            },
        }
        with self.assertRaisesRegex(RuntimeError, "time-range mismatch"):
            validate_historical_candle_baseline(changed)

    def test_original_amt_feature_history_is_pinned(self):
        validate_feature_baseline({
            "row_count": EXPECTED_FEATURE_ROWS,
            "first_time": EXPECTED_FEATURE_START_UTC,
            "last_time": EXPECTED_FEATURE_MAX_UTC,
            "checksum": EXPECTED_FEATURE_BASELINE_CHECKSUM,
        })

    def test_amt_feature_checksum_change_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "AMT feature baseline checksum mismatch"):
            validate_feature_baseline({
                "row_count": EXPECTED_FEATURE_ROWS,
                "first_time": EXPECTED_FEATURE_START_UTC,
                "last_time": EXPECTED_FEATURE_MAX_UTC,
                "checksum": "tampered",
            })

    def test_contiguous_incremental_price_and_oi_pass(self):
        validate_incremental_series_integrity({
            "PRICE": {"off_grid": 0, "grid_gaps": 0},
            "OI": {"off_grid": 0, "grid_gaps": 0},
        })

    def test_missing_incremental_series_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "Missing incremental OI"):
            validate_incremental_series_integrity({
                "PRICE": {"off_grid": 0, "grid_gaps": 0},
            })

    def test_off_grid_incremental_candle_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "Off-grid PRICE"):
            validate_incremental_series_integrity({
                "PRICE": {"off_grid": 1, "grid_gaps": 0},
                "OI": {"off_grid": 0, "grid_gaps": 0},
            })

    def test_missing_thirty_minute_slot_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "timestamp gaps"):
            validate_incremental_series_integrity({
                "PRICE": {"off_grid": 0, "grid_gaps": 1},
                "OI": {"off_grid": 0, "grid_gaps": 0},
            })

    def test_checksum_delimiter_uses_literal_backslash_n_in_sql(self):
        import inspect
        import continuous_collector

        source = inspect.getsource(continuous_collector.baseline_snapshot)
        self.assertIn("E'\\\\\\\\n'", source)


if __name__ == "__main__":
    unittest.main()



    def test_process_cycle_uses_named_dict_row_for_new_confirmed_count(self):
        import inspect
        import continuous_collector

        source = inspect.getsource(continuous_collector.process_cycle)
        self.assertIn('AS new_confirmed_count', source)
        self.assertIn('["new_confirmed_count"]', source)
        self.assertNotIn('fetchone()[0]', source)


class CollectorPairPersistenceTests(unittest.TestCase):
    class FakeCursor:
        def __init__(self, pair_count):
            self.pair_count = pair_count
            self.sql = None
            self.params = None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params):
            self.sql = sql
            self.params = params

        def fetchone(self):
            return {"paired_series_count": self.pair_count}

    class FakeConnection:
        def __init__(self, pair_count):
            self.fake_cursor = CollectorPairPersistenceTests.FakeCursor(pair_count)

        def cursor(self):
            return self.fake_cursor

    def test_candle_pair_ready_requires_exact_price_and_oi_timestamp(self):
        from continuous_collector import latest_pair_covers

        expected = int(datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc).timestamp())
        conn = self.FakeConnection(2)
        self.assertTrue(latest_pair_covers(conn, expected))
        self.assertIn("COUNT(DISTINCT series_type)", conn.fake_cursor.sql)
        self.assertEqual(conn.fake_cursor.params[0], datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc))

    def test_candle_pair_not_ready_when_either_series_is_missing(self):
        from continuous_collector import latest_pair_covers

        expected = int(datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc).timestamp())
        self.assertFalse(latest_pair_covers(self.FakeConnection(1), expected))
        self.assertFalse(latest_pair_covers(self.FakeConnection(0), expected))


def test_options_collection_failure_is_isolated_from_core_cycle():
    import continuous_collector

    def fail(_database_url):
        raise RuntimeError("simulated options API outage")

    assert continuous_collector.collect_options_safely("postgresql://unused", collector=fail) is False



class NiftyCollectionSchedulerTests(unittest.TestCase):
    def test_weekday_slots_match_requested_ist_schedule(self):
        from zoneinfo import ZoneInfo
        from continuous_collector import nifty_collection_slots_for_date

        slots = nifty_collection_slots_for_date(datetime(2026, 11, 30).date())
        ist = ZoneInfo("Asia/Kolkata")
        self.assertEqual(
            [(slot.astimezone(ist).hour, slot.astimezone(ist).minute) for slot in slots],
            [(9,16),(9,46),(10,16),(10,46),(11,16),(11,46),(12,16),(12,46),
             (13,16),(13,46),(14,16),(14,46),(15,16),(15,31),(15,46)],
        )

    def test_nifty_collector_market_hours_include_1531_and_1546_post_close_slots(self):
        from zoneinfo import ZoneInfo
        from scripts.collect_nifty_options import _within_market_hours

        ist = ZoneInfo("Asia/Kolkata")
        self.assertTrue(_within_market_hours(datetime(2026, 11, 30, 15, 31, tzinfo=ist)))
        self.assertTrue(_within_market_hours(datetime(2026, 11, 30, 15, 46, tzinfo=ist)))
        self.assertTrue(_within_market_hours(datetime(2026, 11, 30, 15, 50, tzinfo=ist)))
        self.assertFalse(_within_market_hours(datetime(2026, 11, 30, 15, 50, 1, tzinfo=ist)))
        self.assertFalse(_within_market_hours(datetime(2026, 11, 29, 15, 46, tzinfo=ist)))

    def test_weekends_have_no_nifty_collection_slots(self):
        from continuous_collector import nifty_collection_slots_for_date
        self.assertEqual(nifty_collection_slots_for_date(datetime(2026, 11, 29).date()), [])

    def test_next_nifty_wake_uses_ist_slots_across_utc_date_boundary(self):
        from continuous_collector import next_nifty_collection_wake
        now = datetime(2026, 11, 30, 3, 46, 1, tzinfo=timezone.utc)
        self.assertEqual(next_nifty_collection_wake(now), datetime(2026, 11, 30, 4, 16, tzinfo=timezone.utc))

    def test_due_slot_has_five_minute_catchup_and_then_expires(self):
        from continuous_collector import latest_due_nifty_collection_slot
        slot = datetime(2026, 11, 30, 3, 46, tzinfo=timezone.utc)
        self.assertEqual(latest_due_nifty_collection_slot(slot + timedelta(minutes=4)), slot)
        self.assertIsNone(latest_due_nifty_collection_slot(slot + timedelta(minutes=6)))

    def test_nifty_collection_failure_is_isolated_and_slot_is_passed_for_idempotency(self):
        from continuous_collector import collect_nifty_safely
        slot = datetime(2026, 11, 30, 3, 46, tzinfo=timezone.utc)
        captured = {}

        def fake_collector(**kwargs):
            captured.update(kwargs)
            return {"rows": 84}

        self.assertTrue(collect_nifty_safely("postgresql://test", slot, collector=fake_collector))
        self.assertEqual(captured, {"database_url": "postgresql://test", "snapshot_at": slot})

        def fail(**kwargs):
            raise RuntimeError("simulated NSE outage")
        self.assertFalse(collect_nifty_safely("postgresql://test", slot, collector=fail))

    def test_nifty_collector_uses_scheduled_slot_as_upsert_timestamp(self):
        import inspect
        from scripts import collect_nifty_options
        source = inspect.getsource(collect_nifty_options.collect)
        self.assertIn("def collect(database_url=None, snapshot_at=None)", source)
        self.assertIn("rows.append((", source)
        self.assertIn("snapshot_ts = snapshot_at or now", source)
        self.assertIn('row["snapshot_ts"], row["expiry_date"], row["strike_price"],', source)
        self.assertIn("ON CONFLICT (snapshot_ts,expiry_date,strike_price,option_type)", source)



def test_railway_collector_image_includes_nifty_collector_module():
    from pathlib import Path

    dockerfile = Path("Dockerfile").read_text()
    assert "COPY scripts/collect_nifty_options.py ./scripts/collect_nifty_options.py" in dockerfile


def test_xaut_collector_modules_are_packaged_for_railway():
    from pathlib import Path
    dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
    content = dockerfile.read_text(encoding="utf-8")
    assert "COPY scripts/collect_xaut_candles.py ./scripts/collect_xaut_candles.py" in content
    assert "COPY scripts/collect_xaut_options.py ./scripts/collect_xaut_options.py" in content


class LegacyEvaluatorSeparationTests(unittest.TestCase):
    def test_continuous_collector_does_not_import_or_invoke_playbook(self):
        import inspect
        import continuous_collector

        source = inspect.getsource(continuous_collector)
        self.assertNotIn("run_shadow_v20", source)
        self.assertNotIn("playbook_v20_shadow_logger", source)

    def test_options_snapshot_writer_only_persists_collection(self):
        import inspect
        import options_oi_tracker

        source = inspect.getsource(options_oi_tracker.collect_options_snapshot)
        self.assertIn("save_snapshot(conn", source)
        self.assertNotIn("evaluate_v02", source)
        self.assertNotIn("gamma_blast_v02", source)


class SingleCycleExitCodeTests(unittest.TestCase):
    def _fake_conn(self):
        from unittest.mock import MagicMock
        conn = MagicMock()
        conn.__enter__.return_value = conn
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.fetchone.return_value = {"db": "amt_research"}
        conn.cursor.return_value = cursor
        return conn

    def test_one_cycle_returns_zero_when_steps_succeed_and_nifty_not_due(self):
        from unittest.mock import patch
        import continuous_collector as cc

        now = datetime(2026, 11, 28, 0, 16, tzinfo=timezone.utc)  # Saturday; NIFTY N/A
        with patch.object(cc.psycopg, "connect", return_value=self._fake_conn()), \
             patch.object(cc, "process_cycle", return_value=True), \
             patch.object(cc, "latest_pair_covers", return_value=True), \
             patch.object(cc, "collect_options_safely", return_value=True), \
             patch.object(cc, "collect_xaut_safely", return_value=True):
            self.assertEqual(cc.run_single_cycle({"baseline_max": cc.EXPECTED_BASELINE_MAX_UTC}, False, now), 0)

    def test_one_cycle_returns_one_when_btc_pair_validation_fails(self):
        from unittest.mock import patch
        import continuous_collector as cc

        now = datetime(2026, 11, 28, 0, 16, tzinfo=timezone.utc)
        with patch.object(cc.psycopg, "connect", return_value=self._fake_conn()), \
             patch.object(cc, "process_cycle", return_value=False), \
             patch.object(cc, "latest_pair_covers", return_value=False), \
             patch.object(cc, "collect_xaut_safely", return_value=True), \
             patch.object(cc.time, "monotonic", side_effect=[0, cc.MAX_RETRY_SECONDS]), \
             patch.object(cc.time, "sleep"):
            self.assertEqual(cc.run_single_cycle({"baseline_max": cc.EXPECTED_BASELINE_MAX_UTC}, False, now), 1)

    def test_one_shot_btc_pair_retries_until_exact_pair_is_ready(self):
        from unittest.mock import patch
        import continuous_collector as cc

        now = datetime(2026, 11, 28, 0, 16, tzinfo=timezone.utc)
        with patch.object(cc.psycopg, "connect", return_value=self._fake_conn()), \
             patch.object(cc, "process_cycle", return_value=True) as process, \
             patch.object(cc, "latest_pair_covers", side_effect=[False, True]), \
             patch.object(cc, "collect_options_safely", return_value=True), \
             patch.object(cc, "collect_xaut_safely", return_value=True), \
             patch.object(cc.time, "monotonic", side_effect=[0, 1, 2]), \
             patch.object(cc.time, "sleep") as sleep:
            self.assertEqual(cc.run_single_cycle({"baseline_max": cc.EXPECTED_BASELINE_MAX_UTC}, False, now), 0)

        self.assertEqual(process.call_count, 2)
        sleep.assert_called_once()

    def test_one_shot_btc_pair_retry_deadline_fails_closed(self):
        from unittest.mock import patch
        import continuous_collector as cc

        now = datetime(2026, 11, 28, 0, 16, tzinfo=timezone.utc)
        with patch.object(cc.psycopg, "connect", return_value=self._fake_conn()), \
             patch.object(cc, "process_cycle", return_value=True), \
             patch.object(cc, "latest_pair_covers", return_value=False), \
             patch.object(cc, "collect_xaut_safely", return_value=True), \
             patch.object(cc.time, "monotonic", side_effect=[0, 10]), \
             patch.object(cc.time, "sleep"):
            self.assertEqual(cc.run_single_cycle({"baseline_max": cc.EXPECTED_BASELINE_MAX_UTC}, False, now), 1)

    def test_one_cycle_returns_one_when_due_nifty_collection_fails(self):
        from unittest.mock import patch
        import continuous_collector as cc

        now = datetime(2026, 11, 30, 3, 46, tzinfo=timezone.utc)  # Monday 09:16 IST
        with patch.object(cc.psycopg, "connect", return_value=self._fake_conn()), \
             patch.object(cc, "process_cycle", return_value=True), \
             patch.object(cc, "latest_pair_covers", return_value=True), \
             patch.object(cc, "collect_options_safely", return_value=True), \
             patch.object(cc, "collect_xaut_safely", return_value=True), \
             patch.object(cc, "collect_nifty_safely", return_value=False):
            self.assertEqual(cc.run_single_cycle({"baseline_max": cc.EXPECTED_BASELINE_MAX_UTC}, False, now), 1)

    def test_due_nifty_collection_runs_before_btc_and_xaut_work(self):
        from unittest.mock import patch
        import continuous_collector as cc

        now = datetime(2026, 11, 30, 3, 46, tzinfo=timezone.utc)  # Monday 09:16 IST
        calls = []

        def record(name, result=True):
            def run(*args, **kwargs):
                calls.append(name)
                return result
            return run

        with patch.object(cc.psycopg, "connect", return_value=self._fake_conn()), \
             patch.object(cc, "collect_nifty_safely", side_effect=record("nifty")), \
             patch.object(cc, "process_cycle", side_effect=record("btc_candles")), \
             patch.object(cc, "latest_pair_covers", return_value=True), \
             patch.object(cc, "collect_options_safely", side_effect=record("btc_options")), \
             patch.object(cc, "collect_xaut_safely", side_effect=record("xaut")):
            self.assertEqual(cc.run_single_cycle({"baseline_max": cc.EXPECTED_BASELINE_MAX_UTC}, False, now), 0)

        self.assertEqual(calls, ["nifty", "btc_candles", "btc_options", "xaut"])


class DashboardDockerPortTests(unittest.TestCase):
    def test_dashboard_container_respects_runtime_port_with_default(self):
        from pathlib import Path
        content = (Path(__file__).resolve().parents[1] / "browser_dashboard" / "Dockerfile").read_text()
        self.assertIn("${PORT:-8080}", content)
        self.assertIn('CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080}"]', content)



class XautLatestSlotValidationTests(unittest.TestCase):
    def _fetcher(self, timestamp):
        def fetch(symbol, start_ts, end_ts):
            return {"success": True, "result": [{
                "time": timestamp, "open": "1", "high": "2",
                "low": "0.5", "close": "1.5", "volume": "10"
            }]}
        return fetch

    def test_xaut_rejects_older_paired_candle_before_database_write(self):
        from unittest.mock import Mock
        from scripts.collect_xaut_candles import collect

        now = datetime(2026, 11, 28, 0, 16, tzinfo=timezone.utc)
        expected = int(now.timestamp()) // 1800 * 1800 - 1800
        connect = Mock()
        with self.assertRaisesRegex(RuntimeError, "XAUT latest paired candle mismatch"):
            collect(database_url="postgresql://unused", now=now,
                    fetcher=self._fetcher(expected - 1800), connect=connect)
        connect.assert_not_called()

    def test_xaut_accepts_exact_latest_closed_paired_candle(self):
        from unittest.mock import MagicMock
        from scripts.collect_xaut_candles import collect

        now = datetime(2026, 11, 28, 0, 16, tzinfo=timezone.utc)
        expected = int(now.timestamp()) // 1800 * 1800 - 1800
        conn = MagicMock()
        conn.__enter__.return_value = conn
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        conn.cursor.return_value = cursor
        result = collect(database_url="postgresql://unused", now=now,
                         fetcher=self._fetcher(expected), connect=lambda *a, **k: conn)
        self.assertEqual(result["last_candle_utc"], datetime.fromtimestamp(expected, timezone.utc).isoformat())
        self.assertEqual(result["paired_candles"], 1)

