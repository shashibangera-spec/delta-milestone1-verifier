import os
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path

from aie_shadow_trade_manager import execute_persistent_idempotency, stable_hash

@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"),"disposable PostgreSQL TEST_DATABASE_URL not configured")
class AIEShadowTradePostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg.rows import dict_row
        cls.psycopg=psycopg
        cls.dict_row=dict_row
        cls.dsn=os.environ["TEST_DATABASE_URL"]
        conn=psycopg.connect(cls.dsn,autocommit=True)
        conn.execute("DROP SCHEMA IF EXISTS auction_intelligence CASCADE")
        conn.execute("CREATE SCHEMA auction_intelligence")
        conn.execute("""CREATE TABLE auction_intelligence.scenario_cards(
          scenario_card_id UUID PRIMARY KEY, report_id BIGINT NOT NULL, scenario_key TEXT NOT NULL,
          card_payload JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        conn.execute("""CREATE TABLE auction_intelligence.human_reviews(
          review_id UUID PRIMARY KEY, scenario_card_id UUID NOT NULL REFERENCES auction_intelligence.scenario_cards,
          reviewer TEXT NOT NULL, decision TEXT NOT NULL, reviewed_at TIMESTAMPTZ NOT NULL)""")
        conn.execute("""CREATE TABLE auction_intelligence.reports(
          report_id BIGINT PRIMARY KEY, symbol TEXT NOT NULL, candle_open TIMESTAMPTZ NOT NULL,
          evidence JSONB NOT NULL DEFAULT '{}'::jsonb)""")
        migration=Path("migrations/20261211_aie_shadow_trade_manager.sql").read_text()
        conn.execute(migration)
        conn.execute(Path("migrations/20261211_aie_shadow_trade_admission_idempotency.sql").read_text())
        conn.execute("DROP ROLE IF EXISTS aie_shadow_trade_select_only")
        conn.execute("CREATE ROLE aie_shadow_trade_select_only NOLOGIN")
        conn.execute("GRANT USAGE ON SCHEMA auction_intelligence TO aie_shadow_trade_select_only")
        conn.execute("""GRANT SELECT ON auction_intelligence.human_reviews,
          auction_intelligence.scenario_cards,auction_intelligence.reports
          TO aie_shadow_trade_select_only""")
        conn.execute("""GRANT SELECT,INSERT,UPDATE ON auction_intelligence.shadow_trades,
          auction_intelligence.shadow_trade_requests TO aie_shadow_trade_select_only""")
        conn.execute("GRANT SELECT,INSERT ON auction_intelligence.shadow_trade_events TO aie_shadow_trade_select_only")
        conn.execute("""GRANT USAGE,SELECT ON SEQUENCE auction_intelligence.shadow_trade_events_event_id_seq
          TO aie_shadow_trade_select_only""")
        conn.close()

    @classmethod
    def tearDownClass(cls):
        conn=cls.psycopg.connect(cls.dsn,autocommit=True)
        conn.execute("DROP SCHEMA IF EXISTS auction_intelligence CASCADE")
        conn.execute("DROP ROLE IF EXISTS aie_shadow_trade_select_only")
        conn.close()

    def setUp(self):
        from psycopg.rows import dict_row
        self.conn=self.psycopg.connect(self.dsn,row_factory=dict_row,autocommit=True)
        self.conn.execute("TRUNCATE auction_intelligence.shadow_trade_requests,auction_intelligence.shadow_trade_events,auction_intelligence.shadow_trades,auction_intelligence.human_reviews,auction_intelligence.scenario_cards,auction_intelligence.reports CASCADE")

    def tearDown(self):
        self.conn.close()

    def create_trade(self, *, state="APPROVED_NEEDS_ENTRY_PLAN", entry_mode=None,
                     entry_price=None, entry_at=None, expiry_reason=None,
                     active_bars=0, pending_bars=0, episode=None):
        card=uuid.uuid4(); review=uuid.uuid4(); trade=uuid.uuid4()
        episode=episode or stable_hash(str(uuid.uuid4()))
        self.conn.execute("INSERT INTO auction_intelligence.scenario_cards(scenario_card_id,report_id,scenario_key,card_payload) VALUES(%s,1,'EDGE_FADE','{}')",(card,))
        self.conn.execute("INSERT INTO auction_intelligence.human_reviews(review_id,scenario_card_id,reviewer,decision,reviewed_at) VALUES(%s,%s,'tester','APPROVE_TRACK_SHADOW',now())",(review,card))
        plan=None if entry_mode is None else {"direction":"LONG","entry_mode":entry_mode,"invalidation_price":"95","target_price":"110"}
        frozen=None if entry_mode is None else datetime.now(timezone.utc)
        risk_present = entry_mode is not None and expiry_reason != "PENDING_ENTRY_4_ELIGIBLE_BARS"
        self.conn.execute("""INSERT INTO auction_intelligence.shadow_trades
          (trade_id,scenario_card_id,review_id,episode_key,symbol,direction,state,entry_mode,
           entry_plan,invalidation_price,target_price,risk_distance,reward_distance,risk_reward,
           plan_frozen_at,approved_at,next_eligible_bar_open,entry_price,entry_at,
           expiry_reason,pending_bars_elapsed,active_bars_elapsed)
          VALUES(%s,%s,%s,%s,'BTCUSD','LONG',%s,%s,%s::jsonb,95,110,
           CASE WHEN %s THEN 5 ELSE NULL END,
           CASE WHEN %s THEN 10 ELSE NULL END,
           CASE WHEN %s THEN 2 ELSE NULL END,%s,now(),now(),%s,%s,%s,%s,%s)""",
          (trade,card,review,episode,state,entry_mode,
           __import__("json").dumps(plan) if plan else None,
           risk_present,risk_present,risk_present,frozen,entry_price,entry_at,expiry_reason,pending_bars,active_bars))
        return trade

    def test_I001_migration_creates_trade_registry(self):
        self.assertTrue(self.conn.execute("SELECT to_regclass('auction_intelligence.shadow_trades') AS table_name").fetchone()["table_name"])

    def test_I002_migration_creates_append_only_events(self):
        self.assertTrue(self.conn.execute("SELECT to_regclass('auction_intelligence.shadow_trade_events') AS table_name").fetchone()["table_name"])

    def test_I003_migration_creates_request_cache(self):
        self.assertTrue(self.conn.execute("SELECT to_regclass('auction_intelligence.shadow_trade_requests') AS table_name").fetchone()["table_name"])

    def test_I004_episode_columns_added_nullable_for_history(self):
        row=self.conn.execute("SELECT is_nullable FROM information_schema.columns WHERE table_schema='auction_intelligence' AND table_name='scenario_cards' AND column_name='episode_key'").fetchone()
        self.assertEqual(row["is_nullable"],"YES")

    def test_I005_episode_key_accepts_null_historical_cards(self):
        card=uuid.uuid4()
        self.conn.execute("INSERT INTO auction_intelligence.scenario_cards(scenario_card_id,report_id,scenario_key,card_payload) VALUES(%s,1,'EDGE_FADE','{}')",(card,))
        self.assertIsNone(self.conn.execute("SELECT episode_key FROM auction_intelligence.scenario_cards WHERE scenario_card_id=%s",(card,)).fetchone()["episode_key"])

    def test_I006_episode_key_rejects_bad_hash(self):
        card=uuid.uuid4()
        with self.assertRaises(self.psycopg.Error):
            self.conn.execute("INSERT INTO auction_intelligence.scenario_cards(scenario_card_id,report_id,scenario_key,card_payload,episode_key) VALUES(%s,1,'EDGE_FADE','{}','bad')",(card,))

    def test_I007_trade_registry_restricts_symbol_to_btcusd(self):
        trade=self.create_trade()
        with self.assertRaises(self.psycopg.Error):
            self.conn.execute("UPDATE auction_intelligence.shadow_trades SET symbol='XAUTUSD' WHERE trade_id=%s",(trade,))

    def test_I008_trade_direction_constraint(self):
        trade=self.create_trade()
        with self.assertRaises(self.psycopg.Error): self.conn.execute("UPDATE auction_intelligence.shadow_trades SET direction='NONE' WHERE trade_id=%s",(trade,))

    def test_I009_trade_state_constraint(self):
        trade=self.create_trade()
        with self.assertRaises(self.psycopg.Error): self.conn.execute("UPDATE auction_intelligence.shadow_trades SET state='OPEN' WHERE trade_id=%s",(trade,))

    def test_I010_one_trade_per_review(self):
        trade=self.create_trade()
        review=self.conn.execute("SELECT review_id FROM auction_intelligence.shadow_trades WHERE trade_id=%s",(trade,)).fetchone()["review_id"]
        card=uuid.uuid4(); self.conn.execute("INSERT INTO auction_intelligence.scenario_cards(scenario_card_id,report_id,scenario_key,card_payload) VALUES(%s,2,'EDGE_FADE','{}')",(card,))
        with self.assertRaises(self.psycopg.Error):
            self.conn.execute("""INSERT INTO auction_intelligence.shadow_trades(scenario_card_id,review_id,episode_key,symbol,direction,state,approved_at)
              VALUES(%s,%s,%s,'BTCUSD','LONG','APPROVED_NEEDS_ENTRY_PLAN',now())""",(card,review,stable_hash("second")))

    def test_I011_one_trade_per_episode(self):
        episode=stable_hash("same")
        self.create_trade(episode=episode)
        with self.assertRaises(self.psycopg.Error): self.create_trade(episode=episode)

    def test_I012_approved_needs_plan_allows_null_entry_plan(self):
        trade=self.create_trade()
        self.assertEqual(self.conn.execute("SELECT state FROM auction_intelligence.shadow_trades WHERE trade_id=%s",(trade,)).fetchone()["state"],"APPROVED_NEEDS_ENTRY_PLAN")

    def test_I013_pending_entry_requires_frozen_plan(self):
        trade=self.create_trade(state="PENDING_ENTRY",entry_mode="SYSTEM_SHADOW_ENTRY")
        self.assertIsNotNone(self.conn.execute("SELECT plan_frozen_at FROM auction_intelligence.shadow_trades WHERE trade_id=%s",(trade,)).fetchone()["plan_frozen_at"])

    def test_I014_pending_expiry_allows_null_entry_fields(self):
        trade=self.create_trade(state="EXPIRED",entry_mode="SYSTEM_SHADOW_ENTRY",expiry_reason="PENDING_ENTRY_4_ELIGIBLE_BARS",pending_bars=4)
        row=self.conn.execute("SELECT entry_price,entry_at,risk_distance FROM auction_intelligence.shadow_trades WHERE trade_id=%s",(trade,)).fetchone()
        self.assertIsNone(row["entry_price"])
        self.assertIsNone(row["entry_at"])
        self.assertIsNone(row["risk_distance"])

    def test_I015_active_expiry_requires_entry_fields(self):
        trade=self.create_trade(state="EXPIRED",entry_mode="SYSTEM_SHADOW_ENTRY",entry_price=100,entry_at=datetime.now(timezone.utc),expiry_reason="ACTIVE_24_BAR_LIMIT",active_bars=24)
        self.assertIsNotNone(self.conn.execute("SELECT entry_at FROM auction_intelligence.shadow_trades WHERE trade_id=%s",(trade,)).fetchone()["entry_at"])

    def test_I016_expiry_reason_must_match_entry_presence(self):
        with self.assertRaises(self.psycopg.Error):
            self.create_trade(state="EXPIRED",entry_mode="SYSTEM_SHADOW_ENTRY",expiry_reason="ACTIVE_24_BAR_LIMIT",active_bars=24)

    def test_I017_active_state_requires_entry_fields(self):
        with self.assertRaises(self.psycopg.Error):
            self.create_trade(state="ACTIVE",entry_mode="SYSTEM_SHADOW_ENTRY")

    def test_I018_closed_target_requires_exit_fields(self):
        with self.assertRaises(self.psycopg.Error):
            self.create_trade(state="CLOSED_TARGET",entry_mode="SYSTEM_SHADOW_ENTRY",entry_price=100,entry_at=datetime.now(timezone.utc))

    def test_I019_frozen_direction_cannot_change(self):
        trade=self.create_trade(state="PENDING_ENTRY",entry_mode="SYSTEM_SHADOW_ENTRY")
        with self.assertRaisesRegex(self.psycopg.Error,"FROZEN_PLAN_IMMUTABLE"):
            self.conn.execute("UPDATE auction_intelligence.shadow_trades SET direction='SHORT' WHERE trade_id=%s",(trade,))

    def test_I020_frozen_target_cannot_change(self):
        trade=self.create_trade(state="PENDING_ENTRY",entry_mode="SYSTEM_SHADOW_ENTRY")
        with self.assertRaisesRegex(self.psycopg.Error,"FROZEN_PLAN_IMMUTABLE"):
            self.conn.execute("UPDATE auction_intelligence.shadow_trades SET target_price=120 WHERE trade_id=%s",(trade,))

    def test_I021_event_update_and_delete_are_rejected(self):
        trade=self.create_trade()
        self.conn.execute("INSERT INTO auction_intelligence.shadow_trade_events(trade_id,event_key,event_type) VALUES(%s,%s,'CREATED')",(trade,stable_hash("evt")))
        event=self.conn.execute("SELECT event_id FROM auction_intelligence.shadow_trade_events").fetchone()["event_id"]
        with self.assertRaisesRegex(self.psycopg.Error,"APPEND_ONLY"):
            self.conn.execute("UPDATE auction_intelligence.shadow_trade_events SET event_type='MUTATED' WHERE event_id=%s",(event,))
        with self.assertRaisesRegex(self.psycopg.Error,"APPEND_ONLY"):
            self.conn.execute("DELETE FROM auction_intelligence.shadow_trade_events WHERE event_id=%s",(event,))

    def test_I022_terminal_state_is_immutable(self):
        trade=self.create_trade(state="EXPIRED",entry_mode="SYSTEM_SHADOW_ENTRY",expiry_reason="PENDING_ENTRY_4_ELIGIBLE_BARS",pending_bars=4)
        with self.assertRaisesRegex(self.psycopg.Error,"TERMINAL_STATE_IMMUTABLE"):
            self.conn.execute("UPDATE auction_intelligence.shadow_trades SET close_reason='changed' WHERE trade_id=%s",(trade,))

    def test_I023_nonterminal_lifecycle_update_is_allowed(self):
        trade=self.create_trade()
        self.conn.execute("UPDATE auction_intelligence.shadow_trades SET state='APPROVED_NEEDS_ENTRY_PLAN' WHERE trade_id=%s",(trade,))
        self.assertEqual(self.conn.execute("SELECT state FROM auction_intelligence.shadow_trades WHERE trade_id=%s",(trade,)).fetchone()["state"],"APPROVED_NEEDS_ENTRY_PLAN")

    def test_I024_event_insert_is_allowed(self):
        trade=self.create_trade()
        self.conn.execute("INSERT INTO auction_intelligence.shadow_trade_events(trade_id,event_key,event_type) VALUES(%s,%s,'CREATED')",(trade,stable_hash("evt")))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM auction_intelligence.shadow_trade_events").fetchone()["count"],1)

    def test_I025_duplicate_event_key_is_idempotent(self):
        trade=self.create_trade(); key=stable_hash("evt")
        self.conn.execute("INSERT INTO auction_intelligence.shadow_trade_events(trade_id,event_key,event_type) VALUES(%s,%s,'CREATED')",(trade,key))
        self.conn.execute("INSERT INTO auction_intelligence.shadow_trade_events(trade_id,event_key,event_type) VALUES(%s,%s,'CREATED') ON CONFLICT DO NOTHING",(trade,key))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM auction_intelligence.shadow_trade_events").fetchone()["count"],1)

    def test_I026_request_endpoint_is_constrained(self):
        with self.assertRaises(self.psycopg.Error):
            self.conn.execute("INSERT INTO auction_intelligence.shadow_trade_requests(endpoint,idempotency_key,request_hash) VALUES('/delete','k',%s)",(stable_hash("x"),))

    def test_I027_request_hash_is_sha256(self):
        with self.assertRaises(self.psycopg.Error):
            self.conn.execute("INSERT INTO auction_intelligence.shadow_trade_requests(endpoint,idempotency_key,request_hash) VALUES('/entry','k','bad')")

    def test_I028_cached_response_requires_completed_at(self):
        with self.assertRaises(self.psycopg.Error):
            self.conn.execute("INSERT INTO auction_intelligence.shadow_trade_requests(endpoint,idempotency_key,request_hash,response_json) VALUES('/entry','k',%s,'{}')",(stable_hash("x"),))

    def test_I029_incomplete_request_record_is_allowed(self):
        self.conn.execute("INSERT INTO auction_intelligence.shadow_trade_requests(endpoint,idempotency_key,request_hash) VALUES('/entry','k',%s)",(stable_hash("x"),))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM auction_intelligence.shadow_trade_requests").fetchone()["count"],1)

    def test_I030_idempotency_response_survives_connection_restart(self):
        calls=[]
        with self.conn.transaction():
            first=execute_persistent_idempotency(self.conn,endpoint="/entry",idempotency_key="restart-key",
                payload={"trade":"x"},operation=lambda:(calls.append(1) or {"status":"ACTIVE"}))
        self.conn.close()
        from psycopg.rows import dict_row
        self.conn=self.psycopg.connect(self.dsn,row_factory=dict_row,autocommit=True)
        with self.conn.transaction():
            again=execute_persistent_idempotency(self.conn,endpoint="/entry",idempotency_key="restart-key",
                payload={"trade":"x"},operation=lambda:(calls.append(2) or {"status":"WRONG"}))
        self.assertEqual(calls,[1])
        self.assertTrue(again["idempotent_replay"])
        self.assertEqual(again["status"],"ACTIVE")

    def test_I031_frozen_plan_and_terminal_trigger_reject_updates(self):
        frozen=self.create_trade(state="PENDING_ENTRY",entry_mode="SYSTEM_SHADOW_ENTRY")
        with self.assertRaisesRegex(self.psycopg.Error,"FROZEN_PLAN_IMMUTABLE"):
            self.conn.execute("UPDATE auction_intelligence.shadow_trades SET target_price=111 WHERE trade_id=%s",(frozen,))
        terminal=self.create_trade(state="EXPIRED",entry_mode="SYSTEM_SHADOW_ENTRY",expiry_reason="PENDING_ENTRY_4_ELIGIBLE_BARS",pending_bars=4)
        with self.assertRaisesRegex(self.psycopg.Error,"TERMINAL_STATE_IMMUTABLE"):
            self.conn.execute("UPDATE auction_intelligence.shadow_trades SET updated_at=now() WHERE trade_id=%s",(terminal,))

    def test_I032_event_foreign_key_requires_trade(self):
        with self.assertRaises(self.psycopg.Error):
            self.conn.execute("INSERT INTO auction_intelligence.shadow_trade_events(trade_id,event_key,event_type) VALUES(%s,%s,'CREATED')",(uuid.uuid4(),stable_hash("x")))

    def test_I033_event_payload_must_be_object(self):
        trade=self.create_trade()
        with self.assertRaises(self.psycopg.Error):
            self.conn.execute("INSERT INTO auction_intelligence.shadow_trade_events(trade_id,event_key,event_type,payload) VALUES(%s,%s,'CREATED','[]')",(trade,stable_hash("x")))

    def test_I034_idempotency_primary_key_prevents_duplicate_key(self):
        digest=stable_hash("x")
        self.conn.execute("INSERT INTO auction_intelligence.shadow_trade_requests(endpoint,idempotency_key,request_hash) VALUES('/close','same',%s)",(digest,))
        with self.assertRaises(self.psycopg.Error):
            self.conn.execute("INSERT INTO auction_intelligence.shadow_trade_requests(endpoint,idempotency_key,request_hash) VALUES('/close','same',%s)",(digest,))

    def test_I035_same_key_different_request_hash_is_rejected(self):
        with self.conn.transaction():
            execute_persistent_idempotency(self.conn,endpoint="/close",idempotency_key="conflict",
                payload={"a":1},operation=lambda:{"status":"CLOSED_HUMAN"})
        with self.assertRaisesRegex(ValueError,"IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST"):
            with self.conn.transaction():
                execute_persistent_idempotency(self.conn,endpoint="/close",idempotency_key="conflict",
                    payload={"a":2},operation=lambda:{"status":"WRONG"})


    def test_I036_admission_endpoint_is_allowed_by_additive_live_migration(self):
        migration=Path("migrations/20261211_aie_shadow_trade_admission_idempotency.sql").read_text()
        self.conn.execute(migration)
        digest=stable_hash({"review_id":"admission-test"})
        self.conn.execute(
            """INSERT INTO auction_intelligence.shadow_trade_requests
               (endpoint,idempotency_key,request_hash) VALUES('/admit','admit-key',%s)""",
            (digest,),
        )
        row=self.conn.execute(
            "SELECT endpoint FROM auction_intelligence.shadow_trade_requests WHERE endpoint='/admit' AND idempotency_key='admit-key'"
        ).fetchone()
        self.assertEqual(row["endpoint"],"/admit")


    def test_I037_admission_succeeds_with_select_only_historical_review_grants(self):
        import asyncio
        import json
        from fastapi import FastAPI
        from starlette.requests import Request
        from aie_shadow_trade_api import build_shadow_trade_router

        card=uuid.uuid4()
        review=uuid.uuid4()
        report=uuid.uuid4().int % (2**63-1)
        episode=stable_hash("select-only-admission-episode")
        self.conn.execute(
            """INSERT INTO auction_intelligence.reports(report_id,symbol,candle_open,evidence)
               VALUES(%s,'BTCUSD',%s,%s::jsonb)""",
            (report,datetime(2026,12,11,tzinfo=timezone.utc),
             json.dumps({"auction":{"current":{"location_episode":{"bar_count":3}}}})),
        )
        self.conn.execute(
            """INSERT INTO auction_intelligence.scenario_cards
               (scenario_card_id,report_id,scenario_key,card_payload,episode_key)
               VALUES(%s,%s,'EDGE_FADE',%s::jsonb,%s)""",
            (card,report,json.dumps({"direction":"LONG"}),episode),
        )
        self.conn.execute(
            """INSERT INTO auction_intelligence.human_reviews
               (review_id,scenario_card_id,reviewer,decision,reviewed_at)
               VALUES(%s,%s,'tester','APPROVE_TRACK_SHADOW',%s)""",
            (review,card,datetime(2026,12,11,tzinfo=timezone.utc)),
        )

        privilege=self.conn.execute(
            """SELECT has_table_privilege('aie_shadow_trade_select_only',
                   'auction_intelligence.human_reviews','UPDATE') AS review_update,
                      has_table_privilege('aie_shadow_trade_select_only',
                   'auction_intelligence.scenario_cards','UPDATE') AS card_update,
                      has_table_privilege('aie_shadow_trade_select_only',
                   'auction_intelligence.reports','UPDATE') AS report_update"""
        ).fetchone()
        self.assertFalse(privilege["review_update"])
        self.assertFalse(privilege["card_update"])
        self.assertFalse(privilege["report_update"])

        def connect_writer():
            from psycopg.rows import dict_row
            connection=self.psycopg.connect(self.dsn,row_factory=dict_row)
            connection.execute("SET ROLE aie_shadow_trade_select_only")
            return connection

        router=build_shadow_trade_router(
            connect_writer=connect_writer,
            connect_reader=lambda: self.psycopg.connect(self.dsn,row_factory=self.dict_row),
            auth_dependency=lambda: "ci-reviewer",
            csrf_validator=lambda request,username: None,
        )
        route=next(r for r in router.routes
                   if r.path=="/api/auction-intelligence/shadow-trades/admit")
        body=json.dumps({"review_id":str(review)}).encode()
        async def receive():
            return {"type":"http.request","body":body,"more_body":False}
        request=Request(
            {"type":"http","method":"POST",
             "path":"/api/auction-intelligence/shadow-trades/admit",
             "headers":[(b"idempotency-key",b"select-only-admission-test")],
             "query_string":b"","scheme":"http","server":("test",80),
             "client":("test",12345)},
            receive,
        )
        from unittest.mock import patch
        from fastapi import HTTPException
        captured=[]
        try:
            with patch("aie_shadow_trade_api._log_admission_failure",
                       side_effect=lambda stage,exc: captured.append((stage,exc))):
                response=asyncio.run(route.endpoint(request,username="ci-reviewer"))
        except HTTPException as route_error:
            detail=(f"{captured[0][0]}:{type(captured[0][1]).__name__}:"
                    f"{captured[0][1]}" if captured else str(route_error.detail))
            self.fail("SELECT-only admission failed: "+detail)
        self.assertEqual(response.status_code,200,response.body.decode())
        payload=json.loads(response.body)
        self.assertEqual(payload["status"],"APPROVED_NEEDS_ENTRY_PLAN")
        self.assertEqual(payload["review_id"],str(review))
        persisted=self.conn.execute(
            "SELECT review_id,state FROM auction_intelligence.shadow_trades WHERE review_id=%s",
            (review,),
        ).fetchone()
        self.assertEqual(str(persisted["review_id"]),str(review))
        self.assertEqual(persisted["state"],"APPROVED_NEEDS_ENTRY_PLAN")


if __name__=="__main__":
    unittest.main(verbosity=2)
