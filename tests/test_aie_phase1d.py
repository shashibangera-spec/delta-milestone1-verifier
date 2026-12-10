import os
import unittest
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

from aie_phase1d import (
    OUTCOME_NAME, SOURCE_WINDOW_SQL, SCENARIO_OUTCOME_CANDIDATES_SQL,
    build_outcome_record, build_scenario_outcome_record,
    candle_input_fingerprint, persist_outcomes, persist_scenario_outcomes,
    read_report_horizon_candidates, read_source_window,
)

UTC = timezone.utc
ANCHOR = datetime(2026, 12, 9, 21, 30, tzinfo=UTC)


def make_report():
    return {
        "report_id": 4,
        "symbol": "BTCUSD",
        "observer_version": "AIE_PHASE1B_0.2",
        "input_fingerprint": "immutable-original-fingerprint",
        "candle_close": ANCHOR,
        "evidence": {"auction": {"current": {
            "last_close": 100.0,
            "developing_profile": {
                "available": True, "vah": 105.0, "val": 95.0,
                "method": "range_overlap_tpo_prototype_v1",
            },
        }}},
    }


def make_candles(count=24):
    return [{
        "source_candle_id": i + 1,
        "candle_time": ANCHOR + timedelta(minutes=30 * i),
        "open": 100.0 + i, "high": 102.0 + i,
        "low": 99.0 + i, "close": 101.0 + i,
        "finalized": True,
    } for i in range(count)]


def record(status="PENDING", report_id=4, horizon=2, payload=None, resolved=None):
    return {
        "report_id": report_id, "outcome_name": OUTCOME_NAME,
        "horizon_bars": horizon, "status": status,
        "evaluated_at": ANCHOR + timedelta(hours=1),
        "resolved_through": resolved,
        "outcome_payload": payload or {"test": "stable"},
    }


class AIEPhase1DAdapterTests(unittest.TestCase):
    def test_source_query_is_exact_btc_price_30m_and_inclusive_at_anchor(self):
        self.assertIn("symbol = 'BTCUSD'", SOURCE_WINDOW_SQL)
        self.assertIn("series_type = 'PRICE'", SOURCE_WINDOW_SQL)
        self.assertIn("resolution = '30m'", SOURCE_WINDOW_SQL)
        self.assertIn("candle_time >= %(anchor_close)s", SOURCE_WINDOW_SQL)
        self.assertIn("candle_time < %(anchor_close)s + INTERVAL '12 hours'", SOURCE_WINDOW_SQL)
        self.assertIn("candle_time + INTERVAL '30 minutes' <= %(as_of)s", SOURCE_WINDOW_SQL)
        self.assertIn("ORDER BY candle_time ASC, id ASC", SOURCE_WINDOW_SQL)

    def test_fingerprint_is_deterministic_and_order_sensitive(self):
        rows = make_candles(2)
        self.assertEqual(candle_input_fingerprint(rows), candle_input_fingerprint(rows))
        self.assertNotEqual(candle_input_fingerprint(rows), candle_input_fingerprint(list(reversed(rows))))

    def test_record_preserves_report_fingerprint_and_frozen_levels(self):
        report = make_report()
        before = repr(report)
        result = build_outcome_record(
            report, make_candles(2), horizon_bars=2,
            as_of=ANCHOR + timedelta(hours=1),
        )
        self.assertEqual(report["input_fingerprint"], "immutable-original-fingerprint")
        self.assertEqual(result["outcome_payload"]["report"]["input_fingerprint"], "immutable-original-fingerprint")
        self.assertEqual(result["outcome_payload"]["report"]["frozen_vah"], "105.0")
        self.assertEqual(result["outcome_payload"]["report"]["frozen_val"], "95.0")
        self.assertEqual(repr(report), before)
        self.assertEqual(result["status"], "RESOLVED")

    def test_three_supported_horizons(self):
        for horizon in (2, 8, 24):
            result = build_outcome_record(
                make_report(), make_candles(24), horizon_bars=horizon,
                as_of=ANCHOR + timedelta(minutes=30 * horizon),
            )
            self.assertEqual(result["status"], "RESOLVED")
            self.assertEqual(result["horizon_bars"], horizon)

    def test_scenario_outcome_separates_directional_path_measurement(self):
        candidate = {
            "scenario_card_id": "12345678-1234-5678-1234-123456789012",
            "report_id": 4, "scenario_key": "EDGE_FADE", "symbol": "BTCUSD",
            "candle_close": ANCHOR, "observer_version": "AIE_PHASE1B_0.2",
            "input_fingerprint": "fixed-fingerprint", "cohort": "SYSTEM_SCENARIO",
            "review_id": None, "horizon_bars": 2,
            "evidence": make_report()["evidence"],
            "card_payload": {"status":"CONDITIONAL","qualification":"prototype only",
                "grading":{"direction":"LONG","entry_reference_price":100.0,
                    "invalidation_price":98.0,"target_price":102.0,"invalidation_mode":"WICK"}},
        }
        result=build_scenario_outcome_record(candidate,make_candles(2),as_of=ANCHOR+timedelta(hours=1))
        self.assertEqual(result["status"],"RESOLVED")
        details=result["outcome_payload"]["scenario_measurement"]
        self.assertAlmostEqual(details["directional_forward_return_pct"],2.0)
        self.assertTrue(details["target_touched"])
        self.assertFalse(details["invalidation_touched"])
        self.assertTrue(details["no_orders_or_capital"])

    def test_pr5_migration_is_manual_aie_branch_only_with_narrow_grants(self):
        from pathlib import Path
        sql=Path("migrations/20261210_aie_human_review_scenarios.sql").read_text()
        self.assertIn("br-dark-forest-aol90jwa",sql)
        for table in ("scenario_cards","human_reviews","scenario_outcomes"):
            self.assertIn("auction_intelligence."+table,sql)
        self.assertIn("CREATE ROLE aie_human_review_login LOGIN NOINHERIT",sql)
        self.assertIn("GRANT INSERT (scenario_card_id, reviewer, decision, reviewed_at, idempotency_key, request_fingerprint)",sql)
        self.assertIn("GRANT SELECT, INSERT, UPDATE ON auction_intelligence.scenario_outcomes TO aie_report_writer",sql)
        self.assertIn("MANUAL migration",sql)
        self.assertIn("FOREIGN KEY (review_id, scenario_card_id)",sql)
        self.assertIn("Never apply in CI",sql)
        self.assertIn("No password is embedded",sql)
        self.assertNotIn("br-lingering-grass-ao07mgrx",sql)
        self.assertNotIn("br-snowy-water-aog0ilqw",sql)

    def test_late_human_reviews_are_excluded_from_phase1d_candidate_query(self):
        self.assertIn("hr.reviewed_at < c.candle_close + INTERVAL '30 minutes'",SCENARIO_OUTCOME_CANDIDATES_SQL)
        self.assertIn("'HUMAN_APPROVED_SCENARIO'",SCENARIO_OUTCOME_CANDIDATES_SQL)
        self.assertIn("(2),(8),(24)",SCENARIO_OUTCOME_CANDIDATES_SQL)

    def test_human_cohort_requires_review_id(self):
        candidate={"scenario_card_id":"12345678-1234-5678-1234-123456789012",
          "report_id":4,"scenario_key":"EDGE_FADE","symbol":"BTCUSD","candle_close":ANCHOR,
          "horizon_bars":2,"cohort":"HUMAN_APPROVED_SCENARIO","review_id":None,
          "evidence":make_report()["evidence"],"card_payload":{}}
        with self.assertRaisesRegex(ValueError,"SCENARIO_COHORT_REVIEW_ID_MISMATCH"):
            build_scenario_outcome_record(candidate,make_candles(2),as_of=ANCHOR+timedelta(hours=1))

    def test_unsupported_horizon_rejected(self):
        with self.assertRaisesRegex(ValueError, "UNSUPPORTED_HORIZON"):
            build_outcome_record(make_report(), make_candles(), horizon_bars=3, as_of=ANCHOR)

    def test_readers_force_transaction_read_only(self):
        class FakeCursor:
            def fetchall(self):
                return [{"sample": 1}]
        class FakeConnection:
            def __init__(self):
                self.calls = []
                self.info = SimpleNamespace(
                    host="ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech",
                    dbname="amt_research", user="amt_dashboard_ro",
                )
            def execute(self, sql, params=None):
                self.calls.append((sql, params))
                return FakeCursor()
        source = FakeConnection()
        read_source_window(source, ANCHOR, ANCHOR + timedelta(days=1))
        self.assertEqual(source.calls[0][0], "SET TRANSACTION READ ONLY")
        ledger = FakeConnection()
        ledger.info = SimpleNamespace(
            host="aie-ledger.example.invalid", dbname="amt_research",
            user="aie_dashboard_reader",
        )
        read_report_horizon_candidates(
            ledger, expected_host="aie-ledger.example.invalid",
            expected_role="aie_dashboard_reader",
        )
        self.assertEqual(ledger.calls[0][0], "SET TRANSACTION READ ONLY")


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "disposable PostgreSQL TEST_DATABASE_URL not configured")
class AIEPhase1DPostgresPersistenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.psycopg = psycopg
        cls.conn = psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True)
        cls.conn.execute("DROP SCHEMA IF EXISTS auction_intelligence CASCADE")
        cls.conn.execute("CREATE SCHEMA auction_intelligence")
        cls.conn.execute("""
            CREATE TABLE auction_intelligence.scenario_outcomes (
                scenario_outcome_id BIGSERIAL PRIMARY KEY,
                scenario_card_id TEXT NOT NULL,
                cohort TEXT NOT NULL,
                review_id TEXT,
                horizon_bars INTEGER NOT NULL CHECK (horizon_bars IN (2,8,24)),
                status TEXT NOT NULL CHECK (status IN ('PENDING','RESOLVED','INSUFFICIENT_DATA')),
                evaluated_at TIMESTAMPTZ,
                resolved_through TIMESTAMPTZ,
                outcome_payload JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE (scenario_card_id,cohort,horizon_bars),
                CHECK ((cohort='SYSTEM_SCENARIO' AND review_id IS NULL) OR
                       (cohort='HUMAN_APPROVED_SCENARIO' AND review_id IS NOT NULL)),
                CHECK (status<>'RESOLVED' OR (evaluated_at IS NOT NULL AND resolved_through IS NOT NULL))
            );
            CREATE TABLE auction_intelligence.outcomes (
                outcome_id BIGSERIAL PRIMARY KEY,
                report_id BIGINT NOT NULL,
                outcome_name TEXT NOT NULL,
                horizon_bars INTEGER NOT NULL CHECK (horizon_bars > 0),
                status TEXT NOT NULL DEFAULT 'PENDING'
                    CHECK (status IN ('PENDING','RESOLVED','INSUFFICIENT_DATA')),
                evaluated_at TIMESTAMPTZ,
                resolved_through TIMESTAMPTZ,
                outcome_payload JSONB,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE (report_id, outcome_name, horizon_bars),
                CHECK (status <> 'RESOLVED' OR
                       (evaluated_at IS NOT NULL AND resolved_through IS NOT NULL))
            )
        """)

    @classmethod
    def tearDownClass(cls):
        cls.conn.execute("DROP SCHEMA IF EXISTS auction_intelligence CASCADE")
        cls.conn.close()

    def setUp(self):
        self.conn = self.psycopg.connect(os.environ["TEST_DATABASE_URL"])
        self.conn.execute("TRUNCATE auction_intelligence.outcomes RESTART IDENTITY")
        self.conn.execute("TRUNCATE auction_intelligence.scenario_outcomes RESTART IDENTITY")

    def tearDown(self):
        self.conn.close()

    def insert(self, item):
        return persist_outcomes(self.conn, [item])[0]

    def test_scenario_outcome_persistence_is_idempotent(self):
        import uuid
        card_id=str(uuid.uuid4())
        item={"scenario_card_id":card_id,"cohort":"SYSTEM_SCENARIO","review_id":None,
          "horizon_bars":2,"status":"RESOLVED","evaluated_at":ANCHOR+timedelta(hours=1),
          "resolved_through":ANCHOR+timedelta(hours=1),"outcome_payload":{"measurement_only":True}}
        first=persist_scenario_outcomes(self.conn,[item])[0]
        again=persist_scenario_outcomes(self.conn,[item])[0]
        self.assertEqual(first["scenario_outcome_id"],again["scenario_outcome_id"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM auction_intelligence.scenario_outcomes").fetchone()[0],1)

    def test_insert_creates_one_row_per_report_horizon(self):
        rows = persist_outcomes(self.conn, [record(horizon=h) for h in (2, 8, 24)])
        self.assertEqual([r["horizon_bars"] for r in rows], [2, 8, 24])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM auction_intelligence.outcomes").fetchone()[0], 3)

    def test_repeat_insert_is_idempotent_and_preserves_created_at(self):
        first = self.insert(record())
        again = self.insert(record(payload={"test": "second"}))
        self.assertEqual(first["outcome_id"], again["outcome_id"])
        self.assertEqual(first["created_at"], again["created_at"])
        stored = self.conn.execute("SELECT outcome_payload FROM auction_intelligence.outcomes").fetchone()[0]
        self.assertEqual(stored, {"test": "second"})

    def test_pending_to_insufficient_data(self):
        self.insert(record("PENDING"))
        result = self.insert(record("INSUFFICIENT_DATA"))
        self.assertEqual(result["status"], "INSUFFICIENT_DATA")

    def test_pending_to_resolved(self):
        self.insert(record("PENDING"))
        result = self.insert(record("RESOLVED", resolved=ANCHOR + timedelta(hours=1)))
        self.assertEqual(result["status"], "RESOLVED")

    def test_insufficient_data_to_resolved(self):
        self.insert(record("INSUFFICIENT_DATA"))
        result = self.insert(record("RESOLVED", resolved=ANCHOR + timedelta(hours=1)))
        self.assertEqual(result["status"], "RESOLVED")

    def test_insufficient_data_cannot_downgrade_to_pending(self):
        self.insert(record("INSUFFICIENT_DATA", payload={"state": "insufficient"}))
        result = self.insert(record("PENDING", payload={"state": "pending"}))
        self.assertEqual(result["status"], "INSUFFICIENT_DATA")
        stored = self.conn.execute("SELECT outcome_payload FROM auction_intelligence.outcomes").fetchone()[0]
        self.assertEqual(stored, {"state": "insufficient"})

    def test_resolved_outcome_is_immutable(self):
        resolved = self.insert(record("RESOLVED", payload={"state": "resolved"}, resolved=ANCHOR + timedelta(hours=1)))
        attempted = self.insert(record("PENDING", payload={"state": "changed"}))
        self.assertEqual(resolved["status"], "RESOLVED")
        self.assertEqual(attempted["status"], "RESOLVED")
        stored = self.conn.execute("SELECT outcome_payload FROM auction_intelligence.outcomes").fetchone()[0]
        self.assertEqual(stored, {"state": "resolved"})

    def test_created_at_preserved_when_insufficient_resolves(self):
        first = self.insert(record("INSUFFICIENT_DATA"))
        second = self.insert(record("RESOLVED", resolved=ANCHOR + timedelta(hours=1)))
        self.assertEqual(first["created_at"], second["created_at"])

    def test_three_horizon_write_is_atomic(self):
        good = record(horizon=2)
        bad = record(horizon=3)
        with self.assertRaisesRegex(ValueError, "UNSUPPORTED_HORIZON"):
            persist_outcomes(self.conn, [good, bad])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM auction_intelligence.outcomes").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
