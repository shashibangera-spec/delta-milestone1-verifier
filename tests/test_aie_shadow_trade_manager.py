import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from aie_shadow_trade_manager import (
    BAR, TradeValidationError, close_trade_human, derive_episode_identity,
    next_eligible_bar_open, process_finalized_candle, request_fingerprint,
    stable_hash, execute_persistent_idempotency, validate_candle, validate_human_close, validate_human_entry,
    validate_risk_geometry, EntryPlan,
)

UTC=timezone.utc
T0=datetime(2026,12,11,0,0,tzinfo=UTC)

def candle(n=0, *, open_=100, high=101, low=99, close=100):
    start=T0+BAR*n
    return {"candle_time":start,"candle_close_time":start+BAR,
            "open":open_,"high":high,"low":low,"close":close,
            "source_candle_id":n+1,"input_fingerprint":f"{n:064x}"}

def system_trade(**overrides):
    trade={"state":"PENDING_ENTRY","symbol":"BTCUSD","direction":"LONG",
      "entry_mode":"SYSTEM_SHADOW_ENTRY","approved_at":T0,
      "next_eligible_bar_open":T0,"pending_bars_elapsed":0,
      "active_bars_elapsed":0,"entry_plan":{"direction":"LONG",
      "invalidation_price":"95","target_price":"110"},
      "last_processed_candle_open":None}
    trade.update(overrides)
    return trade

class AIEShadowTradeOfflineTests(unittest.TestCase):
    def test_U001_exact_boundary_is_eligible(self):
        self.assertEqual(next_eligible_bar_open(T0),T0)

    def test_U002_nonboundary_rounds_up(self):
        self.assertEqual(next_eligible_bar_open(T0+timedelta(seconds=1)),T0+BAR)

    def test_U003_naive_approval_rejected(self):
        with self.assertRaises(TradeValidationError): next_eligible_bar_open(datetime(2026,12,11))

    def test_U004_timezone_is_normalized_to_utc(self):
        from datetime import timedelta as td
        local=T0.astimezone(timezone(td(hours=5,minutes=30)))
        self.assertEqual(next_eligible_bar_open(local),T0)

    def test_U005_hash_mapping_order_independent(self):
        self.assertEqual(stable_hash({"a":1,"b":2}),stable_hash({"b":2,"a":1}))

    def test_U006_hash_changes_when_value_changes(self):
        self.assertNotEqual(stable_hash({"a":1}),stable_hash({"a":2}))

    def test_U007_episode_identity_is_deterministic(self):
        a=derive_episode_identity(symbol="BTCUSD",scenario_key="EDGE_FADE",direction="SHORT",episode_started_at=T0)
        b=derive_episode_identity(symbol="BTCUSD",scenario_key="EDGE_FADE",direction="SHORT",episode_started_at=T0)
        self.assertEqual(a,b)

    def test_U008_episode_direction_is_part_of_identity(self):
        a=derive_episode_identity(symbol="BTCUSD",scenario_key="EDGE_FADE",direction="SHORT",episode_started_at=T0)
        b=derive_episode_identity(symbol="BTCUSD",scenario_key="EDGE_FADE",direction="LONG",episode_started_at=T0)
        self.assertNotEqual(a["episode_key"],b["episode_key"])

    def test_U009_only_btcusd_supported(self):
        with self.assertRaisesRegex(TradeValidationError,"UNSUPPORTED_SYMBOL"):
            derive_episode_identity(symbol="XAUTUSD",scenario_key="EDGE_FADE",direction="LONG",episode_started_at=T0)

    def test_U010_empty_scenario_rejected(self):
        with self.assertRaises(TradeValidationError):
            derive_episode_identity(symbol="BTCUSD",scenario_key="",direction="LONG",episode_started_at=T0)

    def test_U011_invalid_direction_rejected(self):
        with self.assertRaises(TradeValidationError):
            derive_episode_identity(symbol="BTCUSD",scenario_key="EDGE_FADE",direction="NONE",episode_started_at=T0)

    def test_U012_long_risk_geometry(self):
        self.assertEqual(validate_risk_geometry("LONG",Decimal("100"),Decimal("95"),Decimal("110"))["risk_reward"],"2")

    def test_U013_short_risk_geometry(self):
        self.assertEqual(validate_risk_geometry("SHORT",Decimal("100"),Decimal("105"),Decimal("90"))["risk_reward"],"2")

    def test_U014_zero_risk_rejected(self):
        with self.assertRaisesRegex(TradeValidationError,"INVALIDATION_MUST_BE_BEYOND_ENTRY"):
            validate_risk_geometry("LONG",Decimal("100"),Decimal("100"),Decimal("110"))

    def test_U015_wrong_side_stop_rejected(self):
        with self.assertRaises(TradeValidationError):
            validate_risk_geometry("LONG",Decimal("100"),Decimal("105"),Decimal("110"))

    def test_U016_wrong_side_target_rejected(self):
        with self.assertRaises(TradeValidationError):
            validate_risk_geometry("SHORT",Decimal("100"),Decimal("105"),Decimal("101"))

    def test_U017_nan_rejected(self):
        with self.assertRaises(TradeValidationError): validate_risk_geometry("LONG",Decimal("NaN"),Decimal("95"),Decimal("110"))

    def test_U018_infinity_rejected(self):
        with self.assertRaises(TradeValidationError): validate_risk_geometry("LONG",Decimal("100"),Decimal("95"),Decimal("Infinity"))

    def test_U019_nonpositive_price_rejected(self):
        with self.assertRaises(TradeValidationError): validate_risk_geometry("LONG",Decimal("0"),Decimal("0"),Decimal("1"))

    def test_U020_entry_plan_validates(self):
        plan=EntryPlan.parse({"direction":"LONG","entry_mode":"SYSTEM_SHADOW_ENTRY","invalidation_price":95,"target_price":110})
        self.assertEqual(plan.direction,"LONG")

    def test_U021_entry_plan_rejects_unknown_mode(self):
        with self.assertRaisesRegex(TradeValidationError,"INVALID_ENTRY_MODE"):
            EntryPlan.parse({"direction":"LONG","entry_mode":"LIVE","invalidation_price":95,"target_price":110})

    def test_U022_entry_plan_requires_target(self):
        with self.assertRaises(TradeValidationError):
            EntryPlan.parse({"direction":"LONG","entry_mode":"SYSTEM_SHADOW_ENTRY","invalidation_price":95})

    def test_U023_entry_reference_validates_geometry(self):
        with self.assertRaises(TradeValidationError):
            EntryPlan.parse({"direction":"LONG","entry_mode":"SYSTEM_SHADOW_ENTRY","entry_reference":100,"invalidation_price":101,"target_price":110})

    def test_U024_human_entry_is_provenance_labeled(self):
        result=validate_human_entry(entry_price=100,entry_at=T0,approved_at=T0,now=T0+BAR)
        self.assertEqual(result["entry_provenance"],"HUMAN_REPORTED_NOT_BROKER_VERIFIED")

    def test_U025_human_entry_cannot_precede_approval(self):
        with self.assertRaisesRegex(TradeValidationError,"CANNOT_PRECEDE"):
            validate_human_entry(entry_price=100,entry_at=T0-timedelta(seconds=1),approved_at=T0,now=T0+BAR)

    def test_U026_human_entry_cannot_be_future(self):
        with self.assertRaisesRegex(TradeValidationError,"CANNOT_BE_IN_FUTURE"):
            validate_human_entry(entry_price=100,entry_at=T0+BAR,approved_at=T0,now=T0)

    def test_U027_human_entry_requires_aware_time(self):
        with self.assertRaises(TradeValidationError):
            validate_human_entry(entry_price=100,entry_at=datetime(2026,12,11),approved_at=T0,now=T0+BAR)

    def test_U028_human_close_validates(self):
        result=validate_human_close(exit_price=105,exit_at=T0,now=T0+BAR)
        self.assertEqual(result["exit_price"],"105")

    def test_U029_human_close_rejects_future(self):
        with self.assertRaisesRegex(TradeValidationError,"CANNOT_BE_IN_FUTURE"):
            validate_human_close(exit_price=105,exit_at=T0+BAR,now=T0)

    def test_U030_valid_candle_normalized(self):
        self.assertEqual(validate_candle(candle())["candle_close_time"],T0+BAR)

    def test_U031_offgrid_candle_rejected(self):
        bad=candle();bad["candle_time"]=T0+timedelta(minutes=1)
        bad["candle_close_time"]=bad["candle_time"]+BAR
        with self.assertRaisesRegex(TradeValidationError,"OFF_30M_GRID"):validate_candle(bad)

    def test_U032_wrong_candle_duration_rejected(self):
        bad=candle();bad["candle_close_time"]=T0+timedelta(minutes=29)
        with self.assertRaisesRegex(TradeValidationError,"INTERVAL_NOT_30M"):validate_candle(bad)

    def test_U033_invalid_ohlc_rejected(self):
        with self.assertRaisesRegex(TradeValidationError,"INVALID_CANDLE_OHLC"):
            validate_candle(candle(open_=100,high=98,low=99,close=100))

    def test_U034_zero_candle_price_rejected(self):
        with self.assertRaises(TradeValidationError):validate_candle(candle(open_=0,high=1,low=0.1,close=0.5))

    def test_U035_system_entry_occurs_on_eligible_bar_open(self):
        out=process_finalized_candle(system_trade(),candle(open_=100,high=101,low=99,close=100))
        self.assertEqual(out["trade"]["state"],"ACTIVE")
        self.assertEqual(out["trade"]["entry_price"],"100")

    def test_U036_bar_before_eligibility_is_ignored(self):
        out=process_finalized_candle(system_trade(next_eligible_bar_open=T0+BAR),candle())
        self.assertTrue(out["not_eligible"])
        self.assertEqual(out["trade"]["pending_bars_elapsed"],0)

    def test_U037_pending_bar_counter_advances_once(self):
        trade=system_trade(entry_plan={"direction":"LONG","invalidation_price":"101","target_price":"110"})
        out=process_finalized_candle(trade,candle())
        self.assertEqual(out["trade"]["pending_bars_elapsed"],1)

    def test_U038_pending_expires_after_four_eligible_bars(self):
        trade=system_trade(entry_plan={"direction":"LONG","invalidation_price":"101","target_price":"110"})
        for i in range(4): out=process_finalized_candle(trade,candle(i));trade=out["trade"]
        self.assertEqual(trade["state"],"EXPIRED")
        self.assertIsNone(trade.get("entry_price"))

    def test_U039_human_entry_mode_never_auto_fills(self):
        trade=system_trade(entry_mode="HUMAN_ACTUAL_ENTRY")
        out=process_finalized_candle(trade,candle())
        self.assertEqual(out["trade"]["state"],"PENDING_ENTRY")
        self.assertNotIn("entry_price",out["trade"])

    def test_U040_duplicate_candle_is_idempotently_ignored(self):
        trade=system_trade(last_processed_candle_open=T0)
        out=process_finalized_candle(trade,candle())
        self.assertTrue(out["duplicate"])

    def test_U041_idempotency_first_request_persists_cached_response(self):
        conn=FakeIdempotencyConnection()
        result=execute_persistent_idempotency(conn,endpoint="/entry",idempotency_key="u41",
            payload={"price":100},operation=lambda:{"status":"ACTIVE"})
        self.assertEqual(result,{"status":"ACTIVE","idempotent_replay":False})
        self.assertIsNotNone(conn.rows[("/entry","u41")]["response_json"])

    def test_U042_idempotency_retry_returns_cached_response_without_reexecution(self):
        conn=FakeIdempotencyConnection();calls=[]
        operation=lambda:(calls.append(1) or {"status":"ACTIVE"})
        execute_persistent_idempotency(conn,endpoint="/entry-plan",idempotency_key="u42",
            payload={"target":110},operation=operation)
        replay=execute_persistent_idempotency(conn,endpoint="/entry-plan",idempotency_key="u42",
            payload={"target":110},operation=operation)
        self.assertEqual(calls,[1])
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["status"],"ACTIVE")

    def test_U043_idempotency_rejects_same_key_with_changed_request(self):
        conn=FakeIdempotencyConnection()
        execute_persistent_idempotency(conn,endpoint="/close",idempotency_key="u43",
            payload={"exit_price":101},operation=lambda:{"status":"CLOSED_HUMAN"})
        with self.assertRaisesRegex(TradeValidationError,"IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST"):
            execute_persistent_idempotency(conn,endpoint="/close",idempotency_key="u43",
                payload={"exit_price":102},operation=lambda:{"status":"WRONG"})

    def test_U044_request_hash_is_stable(self):
        self.assertEqual(request_fingerprint("/close","k",{"a":1}),request_fingerprint("/close","k",{"a":1}))

    def test_U045_request_hash_changes_with_payload(self):
        self.assertNotEqual(request_fingerprint("/entry","k",{"a":1}),request_fingerprint("/entry","k",{"a":2}))

    def test_U046_terminal_trade_cannot_be_processed(self):
        with self.assertRaisesRegex(TradeValidationError,"TERMINAL_TRADE_IMMUTABLE"):
            process_finalized_candle({"state":"CLOSED_TARGET"},candle())

    def test_U047_same_candle_stop_target_uses_conservative_stop(self):
        trade=system_trade()
        out=process_finalized_candle(trade,candle(open_=100,high=111,low=94,close=105))
        self.assertEqual(out["trade"]["state"],"CLOSED_INVALIDATED")
        self.assertEqual(out["trade"]["close_reason"],"SAME_BAR_STOP_TARGET_AMBIGUITY")

    def test_U048_target_touch_closes_trade(self):
        out=process_finalized_candle(system_trade(),candle(open_=100,high=111,low=99,close=105))
        self.assertEqual(out["trade"]["state"],"CLOSED_TARGET")

    def test_U049_active_bar_24_expires_trade(self):
        trade=system_trade(state="ACTIVE",entry_price="100",entry_at=T0.isoformat(),
          active_bars_elapsed=23,last_processed_candle_open=(T0+BAR*22).isoformat())
        out=process_finalized_candle(trade,candle(23,open_=100,high=101,low=99,close=100))
        self.assertEqual(out["trade"]["state"],"EXPIRED")
        self.assertEqual(out["trade"]["expiry_reason"],"ACTIVE_24_BAR_LIMIT")

    def test_U050_human_close_is_terminal_and_human_reported(self):
        trade={"state":"ACTIVE","entry_price":"100"}
        out=close_trade_human(trade,exit_price=104,exit_at=T0,now=T0+BAR)
        self.assertEqual(out["state"],"CLOSED_HUMAN")
        self.assertEqual(out["exit_provenance"],"HUMAN_REPORTED_NOT_BROKER_VERIFIED")


class FakeCursor:
    def __init__(self,row=None): self.row=row
    def fetchone(self): return self.row

class FakeIdempotencyConnection:
    def __init__(self): self.rows={}
    def execute(self,sql,params):
        if "INSERT INTO auction_intelligence.shadow_trade_requests" in sql:
            endpoint,key,digest=params
            self.rows.setdefault((endpoint,key),{"request_hash":digest,"response_json":None})
            return FakeCursor()
        if "SELECT request_hash, response_json" in sql:
            endpoint,key=params
            return FakeCursor(self.rows[(endpoint,key)])
        if "UPDATE auction_intelligence.shadow_trade_requests" in sql:
            raw,endpoint,key=params
            import json
            self.rows[(endpoint,key)]["response_json"]=json.loads(raw)
            return FakeCursor()
        raise AssertionError("Unexpected SQL in idempotency unit fake")


if __name__=="__main__":
    unittest.main(verbosity=2)
