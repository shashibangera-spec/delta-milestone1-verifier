import math
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlparse

from aie_observer_safety import (
    LEDGER_ALLOWED_HOSTS, SOURCE_ALLOWED_HOSTS, auction_ready_for_state,
    auction_sequence_accounting, finite_number, stable_candle_fingerprint_rows,
    validate_actual_identity,
    validate_dsn_target, validate_rows, valid_ohlc,
)
from auction_observer_phase1b import (
    _verify_actual_connection, auction_state_for_locations, build_tpo_profile,
    fingerprint_inputs, location_episode_and_wick_metadata, summarize_session,
)

UTC = timezone.utc
START = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)


def row(index=0, **overrides):
    stamp = START + timedelta(minutes=30 * index)
    result = {
        "candle_time": stamp,
        "price_open": 100.0, "price_high": 102.0,
        "price_low": 99.0, "price_close": 101.0,
        "price_volume": 10.0,
        "oi_id": index + 1, "oi_open": 50.0, "oi_high": 52.0,
        "oi_low": 49.0, "oi_close": 51.0,
        "price_retrieved_at": stamp + timedelta(minutes=1),
        "oi_retrieved_at": stamp + timedelta(minutes=1),
    }
    result.update(overrides)
    return result


class AIEObserverSafetyTests(unittest.TestCase):
    def test_read_only_connection_check_supports_dict_row_mapping(self):
        class MappingCursor:
            def __init__(self, value):
                self.value = value

            def fetchone(self):
                return self.value

        class MappingConnection:
            info = SimpleNamespace(
                dbname="amt_research",
                user="amt_dashboard_ro",
                host=next(iter(SOURCE_ALLOWED_HOSTS)),
            )

            def __init__(self, transaction_mode):
                self.transaction_mode = transaction_mode

            def execute(self, query):
                if "current_database()" in query:
                    return MappingCursor({
                        "database": "amt_research",
                        "current_user": "amt_dashboard_ro",
                        "session_user": "amt_dashboard_ro",
                    })
                if query == "SHOW transaction_read_only":
                    return MappingCursor({
                        "transaction_read_only": self.transaction_mode,
                    })
                raise AssertionError(f"Unexpected SQL in test: {query}")

        _verify_actual_connection(
            MappingConnection("on"),
            allowed_hosts=SOURCE_ALLOWED_HOSTS,
            expected_role="amt_dashboard_ro",
            read_only=True,
        )
        with self.assertRaisesRegex(RuntimeError, "AIE_SOURCE_TRANSACTION_NOT_READ_ONLY"):
            _verify_actual_connection(
                MappingConnection("off"),
                allowed_hosts=SOURCE_ALLOWED_HOSTS,
                expected_role="amt_dashboard_ro",
                read_only=True,
            )

    def test_dsn_requires_expected_host_database_and_role(self):
        good = urlparse(
            "postgresql://amt_dashboard_ro:secret@"
            "ep-sparkling-queen-aoqgp0mw-pooler.c-2.ap-southeast-1.aws.neon.tech/amt_research"
        )
        validate_dsn_target(good, allowed_hosts=SOURCE_ALLOWED_HOSTS,
                            expected_role="amt_dashboard_ro")
        bad_cases = [
            (urlparse("postgresql://amt_dashboard_ro:secret@wrong.example/amt_research"),
             "amt_dashboard_ro", SOURCE_ALLOWED_HOSTS, "HOST_NOT_ALLOWLISTED"),
            (urlparse("postgresql://postgres:secret@ep-sparkling-queen-aoqgp0mw-pooler.c-2.ap-southeast-1.aws.neon.tech/amt_research"),
             "amt_dashboard_ro", SOURCE_ALLOWED_HOSTS, "ROLE_MISMATCH"),
            (urlparse("postgresql://amt_dashboard_ro:secret@ep-sparkling-queen-aoqgp0mw-pooler.c-2.ap-southeast-1.aws.neon.tech/other"),
             "amt_dashboard_ro", SOURCE_ALLOWED_HOSTS, "IDENTITY_INVALID"),
        ]
        for dsn, role, hosts, error in bad_cases:
            with self.assertRaisesRegex(RuntimeError, error):
                validate_dsn_target(dsn, allowed_hosts=hosts, expected_role=role)

    def test_actual_connection_identity_checks_effective_and_session_role(self):
        info = SimpleNamespace(dbname="amt_research", user="aie_report_writer",
                               host=next(iter(LEDGER_ALLOWED_HOSTS)))
        valid = {"database": "amt_research", "current_user": "aie_report_writer",
                 "session_user": "aie_report_writer"}
        validate_actual_identity(info, valid, allowed_hosts=LEDGER_ALLOWED_HOSTS,
                                 expected_role="aie_report_writer")
        bad = dict(valid, session_user="postgres")
        with self.assertRaisesRegex(RuntimeError, "SESSION_IDENTITY"):
            validate_actual_identity(info, bad, allowed_hosts=LEDGER_ALLOWED_HOSTS,
                                     expected_role="aie_report_writer")

    def test_finite_numeric_guards_reject_nan_infinity_and_nonpositive_prices(self):
        for value in (float("nan"), float("inf"), float("-inf"), None, "bad"):
            self.assertFalse(finite_number(value))
        self.assertFalse(finite_number(0, positive=True))
        self.assertFalse(finite_number(-1, nonnegative=True))
        self.assertTrue(finite_number(0, nonnegative=True))

    def test_price_ohlc_consistency_and_positive_price(self):
        good = row()
        self.assertTrue(valid_ohlc(good))
        self.assertFalse(valid_ohlc(dict(good, price_high=100.5)))
        self.assertFalse(valid_ohlc(dict(good, price_open=0)))
        self.assertFalse(valid_ohlc(dict(good, price_close=float("nan"))))

    def test_validator_reports_invalid_price_oi_volume_and_duplicate_rows(self):
        rows = [
            row(0, price_close=103.0, price_volume=float("inf")),
            row(1, oi_high=48.0),
            row(1),
        ]
        quality = validate_rows(rows)
        self.assertEqual(quality["invalid_price_ohlc_rows"], 1)
        self.assertEqual(quality["invalid_volume_rows"], 1)
        self.assertEqual(quality["invalid_oi_ohlc_rows"], 1)
        self.assertEqual(quality["duplicate_candle_timestamps"], 1)
        self.assertEqual(quality["sequence_quality"], "CHECK")

    def test_missing_oi_is_counted_without_breaking_price_sequence(self):
        quality = validate_rows([row(0), row(1, oi_id=None)])
        self.assertEqual(quality["oi_missing_rows"], 1)
        self.assertEqual(quality["price_non_30m_steps"], 0)

    def test_expected_bar_accounting_detects_missing_first_middle_and_tail(self):
        expected_close = START + timedelta(hours=2)
        full = [row(i) for i in range(4)]
        self.assertTrue(auction_sequence_accounting(full, START, expected_close)["sequence_complete"])
        for missing_index in (0, 2, 3):
            partial = [item for i, item in enumerate(full) if i != missing_index]
            result = auction_sequence_accounting(partial, START, expected_close)
            self.assertFalse(result["sequence_complete"])
            self.assertEqual(result["missing_expected_bars"], 1)

    def test_state_requires_complete_sequence_and_valid_price_ohlc(self):
        complete = {"sequence_complete": True}
        incomplete = {"sequence_complete": False}
        self.assertTrue(auction_ready_for_state(complete, "PASS"))
        self.assertFalse(auction_ready_for_state(incomplete, "PASS"))
        self.assertFalse(auction_ready_for_state(complete, "CHECK"))

    def test_expected_bar_accounting_detects_duplicate_and_unexpected(self):
        expected_close = START + timedelta(hours=1)
        result = auction_sequence_accounting(
            [row(0), row(0), row(2)], START, expected_close
        )
        self.assertFalse(result["sequence_complete"])
        self.assertEqual(result["duplicate_timestamps"], 1)
        self.assertEqual(result["unexpected_timestamps"], 1)

    def test_profile_rejects_bad_parameters_and_skips_invalid_ohlc(self):
        with self.assertRaisesRegex(ValueError, "row_size"):
            build_tpo_profile([row()], 0, 0.70)
        with self.assertRaisesRegex(ValueError, "value_area_pct"):
            build_tpo_profile([row()], 50, float("nan"))
        result = build_tpo_profile([row(price_high=98.0)], 1, 0.70)
        self.assertFalse(result["available"])

    def test_profile_labels_tpo_count_as_row_hits_not_candles(self):
        result = build_tpo_profile([row()], 1, 0.70)
        self.assertTrue(result["available"])
        self.assertEqual(result["method"], "range_overlap_tpo_prototype_v1")
        self.assertEqual(result["total_tpos_definition"],
                         "sum_of_price_row_hits_not_number_of_candles")

    def test_session_uses_only_valid_price_rows_and_matched_oi_endpoints(self):
        rows = [
            row(0, oi_open=50.0, oi_close=51.0),
            row(1, price_high=90.0, price_close=101.0, oi_open=60.0, oi_close=61.0),
            row(2, oi_open=60.0, oi_high=62.0, oi_low=59.0, oi_close=61.0),
        ]
        summary = summarize_session(rows)
        self.assertEqual(summary["completed_bars"], 2)
        self.assertEqual(summary["session_high"], 102.0)
        self.assertEqual(summary["oi_open"], 50.0)
        self.assertEqual(summary["oi_last_close"], 61.0)
        self.assertEqual(summary["oi_observation_end"], rows[2]["candle_time"])

    def test_episode_age_counts_contiguous_prefix_location_state_only(self):
        from unittest.mock import patch
        rows = [row(i) for i in range(3)]
        profiles = [{"available": True, "vah": 150.0, "val": 100.0}] * 4
        with patch("auction_observer_phase1b.build_tpo_profile", side_effect=profiles):
            result = location_episode_and_wick_metadata(rows)
        self.assertEqual(result["location_episode"]["state"], "WITHIN_DEVELOPING_VALUE")
        self.assertEqual(result["location_episode"]["bar_count"], 3)
        self.assertEqual(result["location_episode"]["label"], "Bar #3")

    def test_episode_age_restarts_after_location_state_transition(self):
        from unittest.mock import patch
        rows = [row(i) for i in range(3)]
        profiles = [
            {"available": True, "vah": 100.0, "val": 50.0},
            {"available": True, "vah": 100.0, "val": 50.0},
            {"available": True, "vah": 200.0, "val": 50.0},
            {"available": True, "vah": 200.0, "val": 50.0},
        ]
        with patch("auction_observer_phase1b.build_tpo_profile", side_effect=profiles):
            result = location_episode_and_wick_metadata(rows)
        self.assertEqual(result["location_episode"]["state"], "WITHIN_DEVELOPING_VALUE")
        self.assertEqual(result["location_episode"]["bar_count"], 1)

    def test_intrabar_vah_retest_held_uses_previous_prefix_boundary(self):
        from unittest.mock import patch
        rows = [
            row(0, price_open=160.0, price_close=160.0, price_high=165.0, price_low=155.0),
            row(1, price_open=155.0, price_close=155.0, price_high=162.0, price_low=149.0),
        ]
        profiles = [
            {"available": True, "vah": 150.0, "val": 100.0},
            {"available": True, "vah": 160.0, "val": 100.0},
            {"available": True, "vah": 150.0, "val": 100.0},
        ]
        with patch("auction_observer_phase1b.build_tpo_profile", side_effect=profiles):
            result = location_episode_and_wick_metadata(rows)
        wick = result["intrabar_boundary_wick_interaction"]
        self.assertEqual(wick["reference"], "PREVIOUS_COMPLETED_PREFIX")
        self.assertEqual(wick["vah"], 150.0)
        self.assertIn("VAH_RETEST_HELD", wick["tags"])

    def test_failed_breakout_wick_is_observational_only(self):
        from unittest.mock import patch
        rows = [
            row(0, price_open=140.0, price_close=140.0, price_high=145.0, price_low=135.0),
            row(1, price_open=148.0, price_close=148.0, price_high=155.0, price_low=140.0),
        ]
        profiles = [
            {"available": True, "vah": 150.0, "val": 100.0},
            {"available": True, "vah": 160.0, "val": 100.0},
            {"available": True, "vah": 150.0, "val": 100.0},
        ]
        with patch("auction_observer_phase1b.build_tpo_profile", side_effect=profiles):
            result = location_episode_and_wick_metadata(rows)
        self.assertIn("FAILED_BREAKOUT_WICK", result["intrabar_boundary_wick_interaction"]["tags"])
        self.assertNotIn("entry", result)
        self.assertNotIn("stop", result)

    def test_options_walls_use_latest_snapshot_at_or_before_completed_close(self):
        from auction_observer_phase1b import fetch_options_oi_walls
        class Result:
            def fetchall(self):
                return [
                    {"snapshot_ts":START+timedelta(minutes=30),"expiry_ts":START+timedelta(days=30),"expiry_date":"2027-01-09","contract_type":"call_options","strike_price":100.0,"oi_btc":12.0,"spot_price":100.0},
                    {"snapshot_ts":START+timedelta(minutes=30),"expiry_ts":START+timedelta(days=30),"expiry_date":"2027-01-09","contract_type":"call_options","strike_price":110.0,"oi_btc":20.0,"spot_price":100.0},
                    {"snapshot_ts":START+timedelta(minutes=30),"expiry_ts":START+timedelta(days=30),"expiry_date":"2027-01-09","contract_type":"put_options","strike_price":90.0,"oi_btc":25.0,"spot_price":100.0}]
        class Connection:
            def execute(self,query,params):
                self.query,self.params=query,params
                return Result()
        conn=Connection(); result=fetch_options_oi_walls(conn,START+timedelta(hours=1))
        self.assertEqual(result["status"],"AVAILABLE")
        self.assertEqual(result["call_wall"],{"strike":110.0,"oi_btc":20.0})
        self.assertEqual(result["put_wall"],{"strike":90.0,"oi_btc":25.0})
        self.assertIn("snapshot_ts <= %(as_of)s",conn.query)

    def test_scenario_cards_are_deterministic_and_require_two_bar_acceptance(self):
        from auction_observer_phase1b import build_conditional_scenarios
        session={"available":True,"last_close":105.0,"last_candle_close_time":START+timedelta(hours=1),
          "price_location":"ABOVE_DEVELOPING_VALUE","developing_profile":{"available":True,"vah":100.0,"val":90.0,"poc":{"low":95.0}},
          "location_episode":{"state":"ABOVE_DEVELOPING_VALUE","bar_count":2,"label":"Bar #2"},
          "intrabar_boundary_wick_interaction":{"tags":[],"latest_high":106.0,"latest_low":101.0},
          "oi_last_close":None}
        quality={"auction_sequence":{"sequence_complete":True},"price_ohlc_quality":"PASS"}
        cards=build_conditional_scenarios(session,{"session_high":110.0},{"status":"UNAVAILABLE"},quality,"CURRENT")
        self.assertEqual([c["id"] for c in cards],["EDGE_FADE","SUSTAINED_ACCEPTANCE","STAND_ASIDE"])
        self.assertEqual(cards[1]["status"],"CONDITIONAL")
        self.assertEqual(cards[1]["direction"],"LONG")
        self.assertIn("100.0",cards[1]["hard_stop_invalidation"])
        self.assertIn("110.0",cards[1]["target"])
        self.assertEqual(cards[2]["status"],"NOT_PRIMARY")
        stale=build_conditional_scenarios(session,{},{"status":"UNAVAILABLE"},quality,"DATA_DELAYED")
        self.assertEqual(stale[1]["status"],"NOT_MET")
        self.assertEqual(stale[2]["status"],"ACTIVE_DEFAULT")
        for card in cards:
            self.assertEqual([x["layer"] for x in card["evidence_provenance"]],["Price / AMT","Futures OI","Options OI Walls"])
            self.assertIn("grading",card)
            self.assertIn("direction",card["grading"])
            self.assertIn("invalidation_mode",card["grading"])
            self.assertIn("not canonical AMT V1.7 parity",card["evidence_provenance"][0]["detail"])
            for key in ("trigger","entry_reference","hard_stop_invalidation","target"):self.assertTrue(card[key])

    def test_edge_fade_uses_failed_wick_boundary_poc_and_extreme(self):
        from auction_observer_phase1b import build_conditional_scenarios
        session={"available":True,"last_close":99.0,"last_candle_close_time":START+timedelta(hours=1),
          "price_location":"WITHIN_DEVELOPING_VALUE","developing_profile":{"available":True,"vah":100.0,"val":90.0,"poc":{"low":95.0}},
          "location_episode":{"state":"WITHIN_DEVELOPING_VALUE","bar_count":1},
          "intrabar_boundary_wick_interaction":{"tags":["FAILED_BREAKOUT_WICK"],"vah":101.0,"val":90.0,"latest_high":102.0,"latest_low":94.0},
          "oi_last_close":51.0}
        cards=build_conditional_scenarios(session,{},{"status":"UNAVAILABLE"},
          {"auction_sequence":{"sequence_complete":True},"price_ohlc_quality":"PASS"},"CURRENT")
        self.assertEqual(cards[0]["status"],"CONDITIONAL")
        self.assertEqual(cards[0]["direction"],"SHORT")
        self.assertIn("101.0",cards[0]["entry_reference"])
        self.assertIn("102.0",cards[0]["hard_stop_invalidation"])
        self.assertIn("95.0",cards[0]["target"])
        self.assertEqual(cards[2]["status"],"NOT_PRIMARY")

    def test_nonfinite_volume_is_excluded_from_session_volume_metrics(self):
        summary = summarize_session([
            row(0, price_volume=float("nan")),
            row(1, price_volume=float("inf")),
        ])
        self.assertIsNone(summary["latest_volume"])
        self.assertIsNone(summary["prior_20_bar_average_volume"])
        self.assertIsNone(summary["latest_volume_multiple"])

    def test_fingerprint_ignores_retrieval_metadata_but_not_market_values(self):
        first = [row(0)]
        second = [dict(first[0], price_retrieved_at=START + timedelta(hours=5),
                       oi_retrieved_at=START + timedelta(hours=6))]
        self.assertEqual(fingerprint_inputs(first), fingerprint_inputs(second))
        changed = [dict(first[0], price_close=101.5)]
        self.assertNotEqual(fingerprint_inputs(first), fingerprint_inputs(changed))

    def test_stable_rows_do_not_mutate_input(self):
        source = [row(0)]
        before = repr(source)
        stable_candle_fingerprint_rows(source)
        self.assertEqual(repr(source), before)


class AuctionStateClassificationTests(unittest.TestCase):
    def test_two_same_side_completed_closes_establish_acceptance(self):
        result = auction_state_for_locations([
            "WITHIN_DEVELOPING_VALUE",
            "BELOW_DEVELOPING_VALUE",
            "BELOW_DEVELOPING_VALUE",
        ])
        self.assertEqual(result["state"], "ACCEPTED_OUTSIDE_VALUE")
        self.assertEqual(result["completed_closes_outside_value"], 2)

    def test_same_side_closes_separated_by_missing_candle_do_not_establish_acceptance(self):
        result = auction_state_for_locations(
            ["BELOW_DEVELOPING_VALUE", "BELOW_DEVELOPING_VALUE"],
            [START, START + timedelta(hours=1)],
        )
        self.assertEqual(result["state"], "EXPLORING_OUTSIDE_VALUE")
        self.assertEqual(result["completed_closes_outside_value"], 1)

    def test_one_close_outside_value_is_exploration_not_acceptance(self):
        result = auction_state_for_locations([
            "WITHIN_DEVELOPING_VALUE", "ABOVE_DEVELOPING_VALUE"
        ])
        self.assertEqual(result["state"], "EXPLORING_OUTSIDE_VALUE")
        self.assertEqual(result["completed_closes_outside_value"], 1)

    def test_opposite_side_closes_do_not_combine_to_create_acceptance(self):
        result = auction_state_for_locations([
            "WITHIN_DEVELOPING_VALUE",
            "ABOVE_DEVELOPING_VALUE",
            "BELOW_DEVELOPING_VALUE",
        ])
        self.assertEqual(result["state"], "EXPLORING_OUTSIDE_VALUE")
        self.assertEqual(result["completed_closes_outside_value"], 1)

    def test_return_inside_after_outside_is_failed_auction(self):
        result = auction_state_for_locations([
            "BELOW_DEVELOPING_VALUE", "WITHIN_DEVELOPING_VALUE"
        ])
        self.assertEqual(result["state"], "FAILED_AUCTION_RETURN_TO_VALUE")

    def test_inside_value_without_recent_outside_close_is_balanced(self):
        result = auction_state_for_locations([
            "WITHIN_DEVELOPING_VALUE", "WITHIN_DEVELOPING_VALUE"
        ])
        self.assertEqual(result["state"], "INSIDE_VALUE_BALANCED")


class AuctionOutsideEpisodeTests(unittest.TestCase):
    def test_return_inside_preserves_latest_same_side_outside_episode(self):
        times = [START + timedelta(minutes=30 * i) for i in range(4)]
        result = auction_state_for_locations([
            "WITHIN_DEVELOPING_VALUE",
            "BELOW_DEVELOPING_VALUE",
            "BELOW_DEVELOPING_VALUE",
            "WITHIN_DEVELOPING_VALUE",
        ], times)
        self.assertEqual(result["state"], "FAILED_AUCTION_RETURN_TO_VALUE")
        self.assertEqual(result["completed_closes_outside_value"], 0)
        self.assertEqual(result["latest_outside_episode"]["side"], "BELOW")
        self.assertEqual(result["latest_outside_episode"]["completed_closes"], 2)
        self.assertTrue(result["latest_outside_episode"]["returned_to_value"])
        self.assertEqual(result["latest_outside_episode"]["first_candle_open"], times[1].isoformat())
        self.assertEqual(result["latest_outside_episode"]["last_candle_open"], times[2].isoformat())
        self.assertEqual(result["latest_outside_episode"]["return_candle_open"], times[3].isoformat())

    def test_latest_outside_episode_does_not_bridge_a_missing_candle(self):
        times = [START, START + timedelta(minutes=30), START + timedelta(hours=1, minutes=30)]
        result = auction_state_for_locations([
            "BELOW_DEVELOPING_VALUE", "BELOW_DEVELOPING_VALUE", "WITHIN_DEVELOPING_VALUE"
        ], times)
        episode = result["latest_outside_episode"]
        self.assertEqual(episode["completed_closes"], 2)
        self.assertFalse(episode["returned_to_value"])

    def test_current_acceptance_count_remains_separate_from_historical_episode(self):
        times = [START + timedelta(minutes=30 * i) for i in range(5)]
        result = auction_state_for_locations([
            "BELOW_DEVELOPING_VALUE", "BELOW_DEVELOPING_VALUE",
            "WITHIN_DEVELOPING_VALUE", "WITHIN_DEVELOPING_VALUE",
            "WITHIN_DEVELOPING_VALUE",
        ], times)
        self.assertEqual(result["state"], "INSIDE_VALUE_BALANCED")
        self.assertEqual(result["completed_closes_outside_value"], 0)
        self.assertEqual(result["latest_outside_episode"]["completed_closes"], 2)
        self.assertTrue(result["latest_outside_episode"]["returned_to_value"])


if __name__ == "__main__":
    unittest.main()
