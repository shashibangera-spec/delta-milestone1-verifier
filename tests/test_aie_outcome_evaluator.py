import unittest
from datetime import datetime, timedelta, timezone

from outcome_evaluator import DEFAULT_GRACE_BARS, evaluate_horizon

UTC = timezone.utc
ANCHOR_OPEN = datetime(2026, 12, 9, 21, 0, tzinfo=UTC)
ANCHOR_CLOSE = ANCHOR_OPEN + timedelta(minutes=30)


def report():
    return {
        "report_id": 4, "symbol": "BTCUSD", "candle_open": ANCHOR_OPEN,
        "candle_close": ANCHOR_CLOSE,
        "evidence": {"auction": {"current": {
            "last_close": 100.0,
            "developing_profile": {"available": True, "vah": 105.0, "val": 95.0},
        }}},
    }


def candles(count=24):
    rows = []
    for i in range(count):
        stamp = ANCHOR_CLOSE + timedelta(minutes=30 * i)
        close = 100.0 + i
        rows.append({
            "candle_time": stamp, "open": close - 0.5,
            "high": close + 1.0, "low": close - 1.0,
            "close": close, "finalized": True,
        })
    return rows


class AIEOutcomeEvaluatorTests(unittest.TestCase):
    def evaluate(self, rows, *, horizon=2, as_of=None, grace=DEFAULT_GRACE_BARS, source=None):
        return evaluate_horizon(
            source or report(), rows, horizon_bars=horizon,
            as_of=as_of or ANCHOR_CLOSE + timedelta(minutes=30 * horizon),
            grace_bars=grace,
        )

    def test_all_supported_horizons_and_anchor_exclusion(self):
        for horizon in (2, 8, 24):
            result = self.evaluate(candles(), horizon=horizon)
            self.assertEqual(result["status"], "RESOLVED")
            self.assertEqual(result["bars_evaluated"], horizon)
            self.assertEqual(result["ending_close"], 99.0 + horizon)

    def test_future_rows_beyond_horizon_are_ignored(self):
        self.assertEqual(self.evaluate(candles(), horizon=2)["maximum_future_high"], 102.0)

    def test_value_area_boundaries_are_within(self):
        rows = candles(2)
        rows[0].update(open=104, high=105, low=104, close=105)
        rows[1].update(open=96, high=96, low=95, close=95)
        self.assertEqual(self.evaluate(rows)["close_location_counts"], {"above": 0, "within": 2, "below": 0})

    def test_closes_strictly_outside_value_area(self):
        rows = candles(2)
        rows[0].update(open=105.5, high=107, low=105.5, close=106)
        rows[1].update(open=94.5, high=94.5, low=93, close=94)
        self.assertEqual(self.evaluate(rows)["close_location_counts"], {"above": 1, "within": 0, "below": 1})

    def test_missing_first_middle_or_final_candle_stays_pending(self):
        for index in (0, 3, 7):
            rows = candles(8)
            rows.pop(index)
            result = self.evaluate(rows, horizon=8)
            self.assertEqual(result["status"], "PENDING")
            self.assertIn("MISSING_EXPECTED_CANDLES", result["reason_codes"])

    def test_missing_candle_is_insufficient_at_exact_grace_deadline(self):
        rows = candles(2)
        rows.pop(1)
        end = ANCHOR_CLOSE + timedelta(hours=1)
        result = self.evaluate(rows, as_of=end + timedelta(minutes=30 * DEFAULT_GRACE_BARS))
        self.assertEqual(result["status"], "INSUFFICIENT_DATA")
        self.assertEqual(result["resolved_through"], (ANCHOR_CLOSE + timedelta(minutes=30)).isoformat())

    def test_missing_candle_pending_one_second_before_deadline(self):
        rows = candles(2)
        rows.pop(1)
        deadline = ANCHOR_CLOSE + timedelta(hours=1 + DEFAULT_GRACE_BARS / 2)
        result = self.evaluate(rows, as_of=deadline - timedelta(seconds=1))
        self.assertEqual(result["status"], "PENDING")

    def test_duplicate_timestamps_not_accepted(self):
        rows = candles(2)
        rows.append(dict(rows[0]))
        result = self.evaluate(rows)
        self.assertEqual(result["status"], "PENDING")
        self.assertIn("DUPLICATE_CANDLE_TIMESTAMPS", result["reason_codes"])

    def test_invalid_and_null_ohlc_not_resolved(self):
        rows = candles(2)
        rows[0].update(open=100, high=99, low=98, close=99)
        result = self.evaluate(rows)
        self.assertEqual(result["status"], "PENDING")
        self.assertIn("INVALID_OHLC_RELATIONSHIP", result["reason_codes"])
        rows = candles(2)
        rows[0]["close"] = None
        self.assertIn("close_MISSING_OR_INVALID", self.evaluate(rows)["reason_codes"])

    def test_unfinalized_and_not_yet_closed_candles_not_resolved(self):
        rows = candles(2)
        rows[1]["finalized"] = False
        self.assertIn("CANDLE_NOT_FINALIZED", self.evaluate(rows)["reason_codes"])
        rows = candles(2)
        result = self.evaluate(rows, as_of=ANCHOR_CLOSE + timedelta(minutes=59))
        self.assertIn("CANDLE_NOT_CLOSED_AS_OF_EVALUATION", result["reason_codes"])

    def test_late_data_retry_resolves(self):
        rows = candles(2)
        rows.pop(1)
        end = ANCHOR_CLOSE + timedelta(hours=1)
        self.assertEqual(self.evaluate(rows, as_of=end)["status"], "PENDING")
        rows.append(candles(2)[1])
        self.assertEqual(self.evaluate(rows, as_of=end + timedelta(minutes=30))["status"], "RESOLVED")

    def test_frozen_report_value_area_is_used(self):
        source = report()
        source["evidence"]["auction"]["current"]["developing_profile"]["vah"] = 101.0
        result = self.evaluate(candles(2), source=source)
        self.assertEqual(result["reference_value_area"]["vah"], 101.0)

    def test_excursion_metrics(self):
        rows = candles(2)
        rows[0].update(open=100, high=110, low=98, close=103)
        rows[1].update(open=103, high=108, low=90, close=102)
        result = self.evaluate(rows)
        self.assertAlmostEqual(result["maximum_upside_pct"], 10.0)
        self.assertAlmostEqual(result["maximum_downside_pct"], -10.0)

    def test_deterministic_and_non_mutating(self):
        source, rows = report(), candles(2)
        before = (repr(source), repr(rows))
        first = self.evaluate(rows, source=source)
        second = self.evaluate(rows, source=source)
        self.assertEqual(first, second)
        self.assertEqual((repr(source), repr(rows)), before)

    def test_symbol_horizon_and_timezone_guards(self):
        source = report()
        source["symbol"] = "XAUTUSD"
        with self.assertRaisesRegex(ValueError, "BTCUSD_ONLY"):
            self.evaluate(candles(2), source=source)
        with self.assertRaisesRegex(ValueError, "UNSUPPORTED_HORIZON"):
            self.evaluate(candles(3), horizon=3)
        rows = candles(2)
        rows[0]["candle_time"] = rows[0]["candle_time"].replace(tzinfo=None)
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            self.evaluate(rows)


if __name__ == "__main__":
    unittest.main()
