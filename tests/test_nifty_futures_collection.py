"""Offline regression tests for NIFTY futures OI collection.

Run with: python -m unittest tests.test_nifty_futures_collection -v
"""
from __future__ import annotations

import os
import sys
import types
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

# psycopg is a production dependency; provide a minimal import shim when the
# offline test environment does not install it.
try:
    import psycopg  # noqa: F401
except ImportError:
    psycopg_stub = types.ModuleType("psycopg")
    psycopg_stub.connect = MagicMock()
    json_stub = types.ModuleType("psycopg.types.json")
    json_stub.Jsonb = lambda value: value
    types_stub = types.ModuleType("psycopg.types")
    sys.modules.setdefault("psycopg", psycopg_stub)
    sys.modules.setdefault("psycopg.types", types_stub)
    sys.modules.setdefault("psycopg.types.json", json_stub)

from scripts import collect_nifty_options as collector


LOCAL = datetime(2026, 12, 18, 11, 0, tzinfo=collector.IST)
SNAPSHOT = datetime(2026, 12, 18, 5, 30, tzinfo=timezone.utc)
AIVEN_URL = "postgresql://tester:secret@pg-test.aivencloud.com:1234/defaultdb"


def future(expiry, oi, change, price=26000, instrument="FUTIDX"):
    return {
        "instrumentType": instrument,
        "expiryDate": expiry,
        "lastPrice": price,
        "openInterest": oi,
        "changeinOpenInterest": change,
    }


class Response:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload or {}

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.headers = {}
        self.urls = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        if not self.responses:
            raise AssertionError("Unexpected NSE HTTP request")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        pass


class FakeCursor:
    def __init__(self, fail_futures=False):
        self.calls = []
        self.rowcount = 2
        self.fail_futures = fail_futures

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def executemany(self, sql, rows):
        self.calls.append(("executemany", sql, list(rows)))

    def execute(self, sql, params=None):
        self.calls.append(("execute", sql, params))
        if self.fail_futures and "INSERT INTO options_oi.nifty_futures_snapshots" in sql:
            raise RuntimeError("simulated futures table outage")


class FakeConnection:
    def __init__(self, fail_futures=False):
        self.cursor_obj = FakeCursor(fail_futures)
        self.committed = False
        self.rolled_back = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.committed = exc_type is None
        self.rolled_back = exc_type is not None
        return False

    def cursor(self):
        return self.cursor_obj


class NiftyFuturesTests(unittest.TestCase):
    def test_multiple_active_expiries_sum_only_index_futures(self):
        session = FakeSession([Response(200, {"data": [
            future("31-Dec-2026", 100, 10, 26010),
            future("07-Jan-2027", 200, -5, 26100),
            future("28-Jan-2027", 300, 20, 26200),
            future("31-Dec-2026", 9999, 999, 26000, "FUTSTK"),
            future("31-Dec-2026", 8888, 888, 26000, "OPTIDX"),
        ]})])
        result = collector.fetch_futures(session, LOCAL)
        self.assertEqual(result, (
            collector.parse_expiry("31-Dec-2026"), 26010.0, 100.0, 10.0,
            600.0, 25.0,
        ))

    def test_rejects_missing_or_null_open_interest_fields(self):
        for bad in (
            {"instrumentType": "FUTIDX", "expiryDate": "31-Dec-2026",
             "lastPrice": 26000, "changeinOpenInterest": 1},
            future("31-Dec-2026", None, 1),
            future("31-Dec-2026", 100, None),
        ):
            with self.subTest(bad=bad):
                session = FakeSession([Response(200, {"data": [bad]})])
                with self.assertRaises(RuntimeError):
                    collector.fetch_futures(session, LOCAL)

    def _run_collect(self, *, futures_error=None, fail_futures_db=False):
        connection = FakeConnection(fail_futures_db)
        responses = [Response(200, {})]  # NSE homepage warm-up
        if futures_error == "429":
            responses.append(Response(429, {"message": "rate limited"}))
        elif futures_error == "403":
            responses.extend([Response(403, {"message": "forbidden"}),
                              Response(403, {"message": "forbidden"})])
        else:
            responses.append(Response(200, {"data": [
                future("31-Dec-2026", 100, 5, 26000)
            ]}))
        session = FakeSession(responses)
        requests_module = types.SimpleNamespace(
            Session=MagicMock(return_value=session)
        )
        curl_module = types.ModuleType("curl_cffi")
        curl_module.requests = requests_module

        connect_mock = MagicMock(return_value=connection)
        with patch.dict(sys.modules, {"curl_cffi": curl_module}), \
             patch.object(collector, "_within_market_hours", return_value=True), \
             patch.object(collector, "_expiry_dates", return_value=["31-Dec-2026", "07-Jan-2027"]), \
             patch.object(collector, "active_expiry_dates",
                          return_value=[collector.parse_expiry("31-Dec-2026"),
                                        collector.parse_expiry("07-Jan-2027")]), \
             patch.object(collector, "fetch_chain",
                          return_value=(26000.0, [{"strikePrice": 26000, "CE": {"openInterest": 1}}])), \
             patch.object(collector, "enrich_nifty_chain_with_greeks",
                          side_effect=lambda rows, *args: [
                              {**row, "synthetic_forward": None, "synthetic_forward_mad": None,
                               "synthetic_forward_pair_count": 0, "synthetic_delta": None,
                               "synthetic_gamma": None, "discount_factor": 1.0,
                               "time_to_expiry_years": 0.1, "greeks_method": "test"}
                              for row in rows]), \
             patch.object(collector.sleep_time, "sleep"), \
             patch.object(collector.psycopg, "connect", connect_mock), \
             patch.object(collector, "_record_telemetry") as telemetry, \
             patch.dict(os.environ, {"NIFTY_OPTIONS_DATABASE_URL": AIVEN_URL,
                                     "DATABASE_URL": "postgresql://neon.invalid/neondb"}):
            result = collector.collect(snapshot_at=SNAPSHOT)
        return result, connection, telemetry, connect_mock

    def test_normal_collection_uses_identical_snapshot_timestamp(self):
        result, connection, _, connect_mock = self._run_collect()
        self.assertEqual(result["snapshot_ts"], SNAPSHOT.isoformat())
        chain_call = next(c for c in connection.cursor_obj.calls if c[0] == "executemany")
        self.assertEqual(chain_call[2][0][0], SNAPSHOT)
        futures_call = next(c for c in connection.cursor_obj.calls
                            if c[0] == "execute" and "INSERT INTO options_oi.nifty_futures_snapshots" in c[1])
        self.assertEqual(futures_call[2][0], SNAPSHOT)
        self.assertTrue(connection.committed)
        self.assertEqual(connect_mock.call_args.args[0], AIVEN_URL)

    def test_http_429_and_403_are_nonfatal_to_options_collection(self):
        for status in ("429", "403"):
            with self.subTest(status=status):
                result, connection, telemetry, _ = self._run_collect(futures_error=status)
                self.assertEqual(result["snapshot_ts"], SNAPSHOT.isoformat())
                self.assertIsNone(result["futures_snapshot"])
                self.assertTrue(connection.committed)
                telemetry.assert_not_called()

    def test_futures_db_failure_does_not_rollback_chain_or_fail_collect(self):
        result, connection, _, _ = self._run_collect(fail_futures_db=True)
        self.assertEqual(result["snapshot_ts"], SNAPSHOT.isoformat())
        self.assertIsNone(result["futures_snapshot"])
        sql = [call[1] for call in connection.cursor_obj.calls if call[0] == "execute"]
        self.assertIn("SAVEPOINT futures_snapshot_write", sql)
        self.assertIn("ROLLBACK TO SAVEPOINT futures_snapshot_write", sql)
        self.assertTrue(connection.committed)
        self.assertTrue(any(call[0] == "executemany" for call in connection.cursor_obj.calls))

    def test_destination_uses_aiven_secret_and_never_generic_neon_url(self):
        result, _, _, _ = self._run_collect()
        self.assertEqual(result["snapshot_ts"], SNAPSHOT.isoformat())
        # The collector's only implicit destination is NIFTY_OPTIONS_DATABASE_URL.
        self.assertNotIn("DATABASE_URL or", collector.collect.__code__.co_consts)
        self.assertIn("NIFTY_OPTIONS_DATABASE_URL", collector.collect.__code__.co_consts)
        with patch.dict(os.environ, {"NIFTY_OPTIONS_DATABASE_URL": "",
                                     "DATABASE_URL": "postgresql://neon.invalid/neondb"}):
            with self.assertRaisesRegex(RuntimeError, "DATABASE_URL is intentionally ignored"):
                collector.collect()

    def test_rejects_non_aiven_database_override(self):
        with patch.dict(os.environ, {"NIFTY_OPTIONS_DATABASE_URL": AIVEN_URL}):
            with self.assertRaisesRegex(RuntimeError, "must be an Aiven"):
                collector.collect(database_url="postgresql://neon.invalid/neondb")


if __name__ == "__main__":
    unittest.main()
