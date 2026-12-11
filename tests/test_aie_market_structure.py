import unittest
from datetime import datetime, timedelta, timezone

from aie_market_structure import advance_market_structure, empty_market_structure

UTC = timezone.utc
START = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)


def candle(index, high, low, close):
    return {
        "candle_time": START + timedelta(minutes=30 * index),
        "price_high": float(high),
        "price_low": float(low),
        "price_close": float(close),
    }


class MarketStructureObserverTests(unittest.TestCase):
    def test_candidate_high_waits_for_later_close_below_reaction_low(self):
        bars = [
            candle(0, 100, 95, 98),   # candidate high
            candle(1, 99, 90, 94),    # reaction low
            candle(2, 98, 92, 96),    # lower recovery high
        ]
        state = advance_market_structure(bars)
        self.assertEqual(state["confirmed_highs"], [])
        self.assertEqual(state["developing_high"]["price"], 100)
        self.assertEqual(state["developing_high"]["reaction_reference"], 90)
        self.assertEqual(state["developing_high"]["opposing_swing"], 98)

        confirmed = advance_market_structure([candle(3, 97, 88, 89)], state)
        self.assertEqual(len(confirmed["confirmed_highs"]), 1)
        swing = confirmed["confirmed_highs"][0]
        self.assertEqual(swing["price"], 100)
        self.assertEqual(swing["timestamp"], START.isoformat())
        self.assertEqual(swing["confirmation_candle_open"], (START + timedelta(minutes=90)).isoformat())
        self.assertEqual(swing["confirmation_candle_close"], (START + timedelta(hours=2)).isoformat())

    def test_candidate_low_waits_for_later_close_above_reaction_high(self):
        bars = [
            candle(0, 105, 100, 102),  # candidate low
            candle(1, 110, 101, 108),  # reaction high
            candle(2, 108, 102, 104),  # higher pullback low
        ]
        state = advance_market_structure(bars)
        self.assertEqual(state["confirmed_lows"], [])
        self.assertEqual(state["developing_low"]["price"], 100)
        self.assertEqual(state["developing_low"]["reaction_reference"], 110)
        self.assertEqual(state["developing_low"]["opposing_swing"], 102)

        confirmed = advance_market_structure([candle(3, 112, 103, 111)], state)
        self.assertEqual(len(confirmed["confirmed_lows"]), 1)
        swing = confirmed["confirmed_lows"][0]
        self.assertEqual(swing["price"], 100)
        self.assertEqual(swing["timestamp"], START.isoformat())
        self.assertEqual(swing["confirmation_candle_open"], (START + timedelta(minutes=90)).isoformat())

    def test_new_higher_high_replaces_developing_high_without_false_confirmation(self):
        state = advance_market_structure([
            candle(0, 100, 95, 98),
            candle(1, 99, 90, 94),
            candle(2, 101, 91, 97),
        ])
        self.assertEqual(state["confirmed_highs"], [])
        self.assertEqual(state["developing_high"]["price"], 101)
        self.assertEqual(state["developing_high"]["timestamp"], (START + timedelta(minutes=60)).isoformat())
        self.assertEqual(state["last_event"]["type"], "CANDIDATE_HIGH_REPLACED")

    def test_new_lower_low_replaces_developing_low_without_false_confirmation(self):
        state = advance_market_structure([
            candle(0, 105, 100, 102),
            candle(1, 110, 101, 108),
            candle(2, 109, 99, 103),
        ])
        self.assertEqual(state["confirmed_lows"], [])
        self.assertEqual(state["developing_low"]["price"], 99)
        self.assertEqual(state["last_event"]["type"], "CANDIDATE_LOW_REPLACED")

    def test_break_of_lower_high_is_transition_not_bullish_reversal(self):
        state = empty_market_structure()
        state.update({
            "status": "READY",
            "confirmed_highs": [
                {"price": 110, "timestamp": (START - timedelta(hours=5)).isoformat(),
                 "confirmation_candle_open": (START - timedelta(hours=4)).isoformat()},
                {"price": 105, "timestamp": (START - timedelta(hours=3)).isoformat(),
                 "confirmation_candle_open": (START - timedelta(hours=2)).isoformat()},
            ],
            "confirmed_lows": [
                {"price": 95, "timestamp": (START - timedelta(hours=4)).isoformat(),
                 "confirmation_candle_open": (START - timedelta(hours=3)).isoformat()},
                {"price": 90, "timestamp": (START - timedelta(hours=2)).isoformat(),
                 "confirmation_candle_open": (START - timedelta(hours=1)).isoformat()},
            ],
            "condition": "LOWER_HIGHS_LOWER_LOWS",
            "condition_label": "Lower highs / lower lows",
            "last_candle_open": (START - timedelta(minutes=30)).isoformat(),
        })
        result = advance_market_structure([candle(0, 107, 100, 106)], state)
        self.assertEqual(result["condition"], "TRANSITION")
        self.assertEqual(result["transition_from"], "BEARISH")
        self.assertEqual(result["last_event"]["type"], "BEARISH_STRUCTURE_BROKEN")

    def test_break_of_higher_low_is_transition_not_bearish_reversal(self):
        state = empty_market_structure()
        state.update({
            "status": "READY",
            "confirmed_highs": [
                {"price": 100, "timestamp": (START - timedelta(hours=5)).isoformat(),
                 "confirmation_candle_open": (START - timedelta(hours=4)).isoformat()},
                {"price": 110, "timestamp": (START - timedelta(hours=3)).isoformat(),
                 "confirmation_candle_open": (START - timedelta(hours=2)).isoformat()},
            ],
            "confirmed_lows": [
                {"price": 90, "timestamp": (START - timedelta(hours=4)).isoformat(),
                 "confirmation_candle_open": (START - timedelta(hours=3)).isoformat()},
                {"price": 95, "timestamp": (START - timedelta(hours=2)).isoformat(),
                 "confirmation_candle_open": (START - timedelta(hours=1)).isoformat()},
            ],
            "condition": "HIGHER_HIGHS_HIGHER_LOWS",
            "condition_label": "Higher highs / higher lows",
            "last_candle_open": (START - timedelta(minutes=30)).isoformat(),
        })
        result = advance_market_structure([candle(0, 94, 88, 89)], state)
        self.assertEqual(result["condition"], "TRANSITION")
        self.assertEqual(result["transition_from"], "BULLISH")
        self.assertEqual(result["last_event"]["type"], "BULLISH_STRUCTURE_BROKEN")

    def test_mixed_confirmed_pivots_remain_overlapping_unclear(self):
        state = empty_market_structure()
        state.update({
            "confirmed_highs": [
                {"price": 110, "timestamp": (START - timedelta(hours=5)).isoformat(),
                 "confirmation_candle_open": (START - timedelta(hours=4)).isoformat()},
                {"price": 105, "timestamp": (START - timedelta(hours=3)).isoformat(),
                 "confirmation_candle_open": (START - timedelta(hours=2)).isoformat()},
            ],
            "confirmed_lows": [
                {"price": 90, "timestamp": (START - timedelta(hours=4)).isoformat(),
                 "confirmation_candle_open": (START - timedelta(hours=3)).isoformat()},
                {"price": 95, "timestamp": (START - timedelta(hours=2)).isoformat(),
                 "confirmation_candle_open": (START - timedelta(hours=1)).isoformat()},
            ],
        })
        result = advance_market_structure([candle(0, 104, 96, 100)], state)
        self.assertEqual(result["condition"], "OVERLAPPING_UNCLEAR_STRUCTURE")

    def test_gap_clears_unfinished_candidates_and_preserves_confirmed_references(self):
        initial = advance_market_structure([
            candle(0, 100, 95, 98),
            candle(1, 99, 90, 94),
        ])
        gap_bar = candle(3, 98, 92, 96)
        result = advance_market_structure([gap_bar], initial)
        self.assertTrue(result["data_gap"])
        self.assertTrue(any(event["type"] == "CANDLE_SEQUENCE_GAP" for event in result["events"]))
        self.assertEqual(result["developing_high"]["price"], 98)
        self.assertEqual(result["last_candle_open"], gap_bar["candle_time"].isoformat())
        self.assertEqual(result["last_candle_open"], gap_bar["candle_time"].isoformat())
        recovered = advance_market_structure([candle(4, 99, 93, 95)], result)
        self.assertFalse(recovered["data_gap"])

    def test_gap_clears_candidates_but_preserves_confirmed_swing_references(self):
        state = empty_market_structure()
        state.update({
            "status": "READY",
            "last_candle_open": (START - timedelta(minutes=30)).isoformat(),
            "confirmed_highs": [{
                "price": 110, "timestamp": (START - timedelta(hours=3)).isoformat(),
                "confirmation_candle_open": (START - timedelta(hours=2)).isoformat(),
            }],
            "confirmed_lows": [{
                "price": 90, "timestamp": (START - timedelta(hours=2)).isoformat(),
                "confirmation_candle_open": (START - timedelta(hours=1)).isoformat(),
            }],
            "developing_high": {"price": 108, "timestamp": (START - timedelta(hours=1)).isoformat()},
            "developing_low": {"price": 92, "timestamp": (START - timedelta(hours=1)).isoformat()},
        })
        result = advance_market_structure([candle(2, 107, 93, 100)], state)
        self.assertTrue(result["data_gap"])
        self.assertEqual(result["developing_high"]["timestamp"], candle(2, 107, 93, 100)["candle_time"].isoformat())
        self.assertEqual(result["developing_low"]["timestamp"], candle(2, 107, 93, 100)["candle_time"].isoformat())
        self.assertNotEqual(result["developing_high"]["timestamp"], state["developing_high"]["timestamp"])
        self.assertNotEqual(result["developing_low"]["timestamp"], state["developing_low"]["timestamp"])
        self.assertEqual(result["confirmed_highs"][0]["price"], 110.0)
        self.assertEqual(result["confirmed_highs"][0]["timestamp"], state["confirmed_highs"][0]["timestamp"])
        self.assertEqual(result["confirmed_lows"][0]["price"], 90.0)
        self.assertEqual(result["confirmed_lows"][0]["timestamp"], state["confirmed_lows"][0]["timestamp"])
        self.assertTrue(any(event["type"] == "CANDLE_SEQUENCE_GAP" for event in result["events"]))

    def test_reprocessing_same_or_older_candles_does_not_advance_state(self):
        bars = [candle(0, 100, 95, 98), candle(1, 99, 90, 94)]
        first = advance_market_structure(bars)
        repeated = advance_market_structure(bars, first)
        self.assertEqual(repeated["last_candle_open"], first["last_candle_open"])
        self.assertEqual(repeated["developing_high"], first["developing_high"])
        self.assertEqual(repeated["confirmed_highs"], first["confirmed_highs"])

    def test_unconfirmed_candidate_is_not_backdated_as_confirmed(self):
        state = advance_market_structure([
            candle(0, 100, 95, 98),
            candle(1, 99, 90, 94),
            candle(2, 98, 92, 96),
            candle(3, 97, 88, 89),
        ])
        swing = state["confirmed_highs"][0]
        self.assertGreater(
            datetime.fromisoformat(swing["confirmation_candle_open"]),
            datetime.fromisoformat(swing["timestamp"]),
        )


if __name__ == "__main__":
    unittest.main()
