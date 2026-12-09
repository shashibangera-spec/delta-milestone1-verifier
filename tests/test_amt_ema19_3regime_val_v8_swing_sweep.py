import unittest
from datetime import datetime, timezone, timedelta

from research.amt_ema19_3regime_val_v8_swing_sweep_backtest import (
    build_incidents, is_pivot_low, is_pivot_high, simulate, metrics,
    ROUND_TRIP_MAKER_RATE, MAKER_RATE_PER_SIDE, GST,
)


def make_bars(lows, highs=None, start=None):
    start = start or datetime(2026, 6, 2, tzinfo=timezone.utc)
    highs = highs or [x + 5.0 for x in lows]
    return [
        {"time": start + timedelta(minutes=30*i), "open": 10.0,
         "high": float(highs[i]), "low": float(lows[i]), "close": 10.0}
        for i in range(len(lows))
    ]


class V8SwingSweepTests(unittest.TestCase):
    def test_strict_pivot_low_and_high(self):
        lows = [5, 4, 3, 1, 2, 3, 4, 5]
        highs = [10, 11, 12, 13, 12, 11, 10, 9]
        bars = make_bars(lows, highs)
        self.assertTrue(is_pivot_low(bars, 3))
        self.assertTrue(is_pivot_high(bars, 3))
        lows_equal = [5, 4, 1, 1, 2, 3, 4, 5]
        self.assertFalse(is_pivot_low(make_bars(lows_equal), 3))

    def test_pivot_requires_three_right_bars(self):
        bars = make_bars([5, 4, 3, 1, 2, 3])
        self.assertFalse(is_pivot_low(bars, 3))

    def test_confirmation_and_sweep_reclaim_consumes_pivot_once(self):
        bars = make_bars([5, 4, 3, 1, 2, 3, 4, 0.5, 0.4, 6])
        bars[7]["close"] = 1.2
        bars[8]["close"] = 1.1
        atrs = [2.0] * len(bars)
        profiles = {bars[7]["time"].date() - timedelta(days=1):
                    {"VAL": 1.0, "POC": 5.0, "VAH": 9.0}}
        incidents, counts = build_incidents(bars, atrs, profiles)
        self.assertEqual(counts["LOW"], 1)
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["pivot_index"], 3)
        self.assertEqual(incidents[0]["confirm_index"], 6)
        self.assertEqual(incidents[0]["sweep_index"], 7)
        self.assertEqual(incidents[0]["age_bucket"], "SAME_DAY")
        self.assertEqual(incidents[0]["value_area_bucket"], "NEAR")
        self.assertAlmostEqual(incidents[0]["stop_price"], -0.5)

    def test_expiry_after_next_utc_day(self):
        start = datetime(2026, 6, 2, 20, 0, tzinfo=timezone.utc)
        bars = make_bars([5, 4, 3, 1, 2, 3, 4, 0.5, 0.4, 0.3], start=start)
        # pivot at 21:30 UTC, confirmed after midnight; event on June 4 is expired.
        bars[7]["close"] = 1.2
        bars[8]["close"] = 1.1
        bars[9]["close"] = 1.2
        atrs = [2.0] * len(bars)
        profiles = {datetime(2026, 6, 3, tzinfo=timezone.utc).date():
                    {"VAL": 1.0, "POC": 5.0, "VAH": 9.0}}
        incidents, _ = build_incidents(bars, atrs, profiles)
        # Any event on June 3 is within next-day expiry; June 4 is not.
        self.assertTrue(all(datetime.fromisoformat(e["sweep_time"]).date() <=
                            datetime.fromisoformat(e["pivot_time"]).date() + timedelta(days=1)
                            for e in incidents))

    def test_fee_rate_is_split_round_trip_plus_gst(self):
        self.assertAlmostEqual(MAKER_RATE_PER_SIDE * 2, ROUND_TRIP_MAKER_RATE)
        self.assertAlmostEqual(MAKER_RATE_PER_SIDE * (1 + GST), 0.00055696)

    def test_trade_uses_next_open_stop_first_and_fees(self):
        bars = make_bars([5, 4, 3, 1, 2, 3, 4, 0.5, 4.0])
        bars[7]["close"] = 1.2
        bars[8].update({"open": 2.0, "high": 5.0, "low": 1.5, "close": 4.5})
        atrs = [2.0] * len(bars)
        profiles = {bars[7]["time"].date() - timedelta(days=1):
                    {"VAL": 1.0, "POC": 5.0, "VAH": 9.0}}
        incidents, _ = build_incidents(bars, atrs, profiles)
        result = simulate(bars, incidents, 1.5, near_only=False)
        self.assertEqual(len(result["trades"]), 1)
        trade = result["trades"][0]
        self.assertEqual(trade["entry_time"], bars[8]["time"].isoformat())
        self.assertEqual(trade["exit_reason"], "TARGET")
        self.assertGreater(trade["fees_usd"], 0)
        self.assertAlmostEqual(trade["entry_notional_usd"], 10000.0)
        self.assertGreater(metrics(result["trades"])["total_trades"], 0)

    def test_stop_first_when_stop_and_target_both_touch(self):
        from research.amt_ema19_3regime_val_v8_swing_sweep_backtest import resolve_trade
        trade = {"side": "LONG", "stop": 8.0, "target": 12.0}
        self.assertEqual(resolve_trade(trade, {"low": 7.0, "high": 13.0}),
                         (8.0, "STOP_FIRST_BOTH_HIT"))


if __name__ == "__main__":
    unittest.main()
