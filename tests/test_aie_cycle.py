from __future__ import annotations

import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

from auction_intelligence_cycle import run_cycle, _required_dsn, AIE_LEDGER_ALLOWED_HOSTS
from browser_dashboard.main import _aie_live_freshness


class LiveFreshnessTests(unittest.TestCase):
    def test_exactly_45_minutes_is_current(self):
        now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
        close = now - timedelta(minutes=45)
        self.assertEqual(
            _aie_live_freshness(close, now),
            {"status": "CURRENT", "age_minutes": 45.0, "threshold_minutes": 45},
        )

    def test_more_than_45_minutes_is_stale(self):
        now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
        close = now - timedelta(minutes=45, seconds=1)
        result = _aie_live_freshness(close, now)
        self.assertEqual(result["status"], "STALE")
        self.assertEqual(result["age_minutes"], 45.02)

    def test_future_close_and_missing_close_are_not_current(self):
        now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
        self.assertEqual(_aie_live_freshness(now + timedelta(minutes=1), now)["status"], "STALE")
        self.assertEqual(_aie_live_freshness(None, now)["status"], "UNAVAILABLE")


class ChainedCycleTests(unittest.TestCase):
    def test_aie_dsn_is_pinned_to_dedicated_ledger_host_and_role(self):
        import os
        valid = "postgresql://aie_dashboard_reader:secret@ep-quiet-fire-aonmrr31-pooler.c-2.ap-southeast-1.aws.neon.tech/amt_research"
        with patch.dict(os.environ, {"TEST_AIE_DSN": valid}):
            self.assertEqual(
                _required_dsn("TEST_AIE_DSN", "aie_dashboard_reader", AIE_LEDGER_ALLOWED_HOSTS),
                valid,
            )
        wrong_host = "postgresql://aie_dashboard_reader:secret@ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech/amt_research"
        with patch.dict(os.environ, {"TEST_AIE_DSN": wrong_host}):
            with self.assertRaisesRegex(RuntimeError, "HOST_NOT_ALLOWLISTED"):
                _required_dsn("TEST_AIE_DSN", "aie_dashboard_reader", AIE_LEDGER_ALLOWED_HOSTS)
        wrong_role = "postgresql://postgres:secret@ep-quiet-fire-aonmrr31-pooler.c-2.ap-southeast-1.aws.neon.tech/amt_research"
        with patch.dict(os.environ, {"TEST_AIE_DSN": wrong_role}):
            with self.assertRaisesRegex(RuntimeError, "ROLE_MISMATCH"):
                _required_dsn("TEST_AIE_DSN", "aie_dashboard_reader", AIE_LEDGER_ALLOWED_HOSTS)

    def test_observer_runs_before_outcomes(self):
        calls = []
        result = run_cycle(
            observer_runner=lambda: calls.append("observer") or "observer-ok",
            outcome_runner=lambda: calls.append("outcomes") or "outcomes-ok",
        )
        self.assertEqual(calls, ["observer", "outcomes"])
        self.assertEqual(result, {"observer": "observer-ok", "outcomes": "outcomes-ok"})

    def test_scenario_outcome_grading_runs_after_regular_phase1d_outcomes(self):
        calls=[]
        result=run_cycle(
            observer_runner=lambda: calls.append("observer") or "observer-ok",
            outcome_runner=lambda: calls.append("regular-outcomes") or "regular-ok",
            scenario_outcome_runner=lambda: calls.append("scenario-outcomes") or "scenario-ok",
        )
        self.assertEqual(calls,["observer","regular-outcomes","scenario-outcomes"])
        self.assertEqual(result,{"observer":"observer-ok","outcomes":"regular-ok","scenario_outcomes":"scenario-ok"})

    def test_observer_failure_prevents_outcome_evaluation(self):
        calls = []
        def fail_observer():
            calls.append("observer")
            raise RuntimeError("observer failed")
        def evaluate():
            calls.append("outcomes")
            return "unexpected"
        with self.assertRaisesRegex(RuntimeError, "observer failed"):
            run_cycle(observer_runner=fail_observer, outcome_runner=evaluate)
        self.assertEqual(calls, ["observer"])

    def test_collector_workflow_dispatches_chain_only_after_successful_ingest(self):
        workflow = Path(".github/workflows/scheduled-single-cycle-collector.yml").read_text()
        collector = workflow.index("python continuous_collector.py --once")
        chain = workflow.index("python auction_intelligence_cycle.py")
        self.assertLess(collector, chain)
        self.assertNotIn("schedule:", workflow)
        self.assertIn("AIE_LEDGER_READONLY_DATABASE_URL", workflow)
        self.assertIn("AIE_LEDGER_DATABASE_URL", workflow)

    def test_observer_workflow_has_no_native_schedule(self):
        workflow = Path(".github/workflows/auction-intelligence-observer.yml").read_text()
        self.assertNotIn("schedule:", workflow)
        self.assertNotIn("github.event_name == 'schedule'", workflow)

    def test_aie_live_freshness_recomputes_around_cached_endpoint_and_renders_stale_age(self):
        from browser_dashboard.main import HTML, auction_intelligence_latest
        import inspect
        source = inspect.getsource(auction_intelligence_latest)
        self.assertIn('_cached_json(', source)
        self.assertIn('"auction_intelligence_latest"', source)
        self.assertIn("ttl_seconds=900", source)
        self.assertIn("_aie_live_freshness(", source)
        self.assertIn("STALE ('+liveAge+')", HTML)
        self.assertIn("CURRENT only when report age ≤ ", HTML)
        self.assertIn("manualRefreshButton.addEventListener('click'", HTML)
        self.assertIn("if(!document.hidden)refreshActiveMarket()", HTML)
        self.assertNotIn("if(!document.hidden && activeMarket==='btc')refreshAuctionIntelligence();", HTML)
        self.assertNotIn("if(activeMarket==='btc'){refresh().catch(()=>{});refreshAuctionIntelligence();}", HTML)


if __name__ == "__main__":
    unittest.main()
