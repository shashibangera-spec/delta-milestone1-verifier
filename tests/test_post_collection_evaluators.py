import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from pathlib import Path

import post_collection_evaluators as evaluators


class FakeCursor:
    def __init__(self, one=None, many=None):
        self.one = one
        self.many = many or []
        self.sql = ""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.sql = sql
        self.params = params

    def fetchone(self):
        return self.one

    def fetchall(self):
        return self.many


class FakeConnection:
    def __init__(self, cursors):
        self.cursors = list(cursors)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return self.cursors.pop(0)

    def close(self):
        pass


class SourceWriterIdentityTests(unittest.TestCase):
    def test_source_writer_requires_approved_branch_host_database_and_rw_identity(self):
        read_only_cursor = FakeCursor()
        read_only_cursor.fetchone = lambda: {"transaction_read_only": "off"}
        identity_cursor = FakeCursor()
        identity_cursor.fetchone = lambda: {"db": "amt_research", "usr": "collector", "sess": "collector"}
        connection = FakeConnection([read_only_cursor, identity_cursor])
        captured = {}

        def connector(url, **kwargs):
            captured.update(url=url, kwargs=kwargs)
            return connection

        with patch.dict(os.environ, {"NEON_BRANCH_ID": evaluators.SOURCE_BRANCH}, clear=False):
            result = evaluators._connect_source_writer(
                "postgresql://collector:pw@ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech/amt_research",
                connector=connector,
            )
        self.assertIs(result, connection)
        self.assertEqual(captured["kwargs"]["sslmode"], "require")
        self.assertEqual(captured["kwargs"]["row_factory"], evaluators.dict_row)

    def test_source_writer_rejects_wrong_branch_host_before_connecting(self):
        called = []
        with patch.dict(os.environ, {"NEON_BRANCH_ID": evaluators.SOURCE_BRANCH}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "approved source branch"):
                evaluators._connect_source_writer(
                    "postgresql://collector:pw@wrong-host.example/amt_research",
                    connector=lambda *a, **k: called.append(True),
                )
        self.assertEqual(called, [])


class GammaEvaluatorSeparationTests(unittest.TestCase):
    def test_gamma_evaluator_uses_latest_persisted_snapshot_and_spot(self):
        snapshot_ts = datetime(2026, 12, 10, 12, 30, tzinfo=timezone.utc)
        chain = [
            {"product_id": 1, "symbol": "BTC-100-C", "spot_price": 90000.0, "oi_btc": 10.0},
            {"product_id": 2, "symbol": "BTC-100-P", "spot_price": 90000.0, "oi_btc": 12.0},
        ]
        cursor = FakeCursor(one={"snapshot_ts": snapshot_ts}, many=chain)
        connection = FakeConnection([cursor])
        captured = {}

        def fake_evaluator(conn, ts, spot, rows):
            captured.update(conn=conn, ts=ts, spot=spot, rows=rows)
            return {"action": "NO_ENTRY", "reason": "TEST"}

        with patch.object(evaluators, "_connect_source_writer", return_value=connection):
            result = evaluators.run_gamma_blast_v02(
                "postgresql://unused",
                evaluator=fake_evaluator,
            )
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(captured["ts"], snapshot_ts)
        self.assertEqual(captured["spot"], 90000.0)
        self.assertEqual(captured["rows"], chain)

    def test_gamma_evaluator_skips_when_no_snapshot_exists(self):
        cursor = FakeCursor(one={"snapshot_ts": None})
        connection = FakeConnection([cursor])
        with patch.object(evaluators, "_connect_source_writer", return_value=connection):
            result = evaluators.run_gamma_blast_v02("postgresql://unused")
        self.assertEqual(result["status"], "SKIPPED")
        self.assertEqual(result["reason"], "NO_BTC_OPTIONS_SNAPSHOT")


class PlaybookEnvironmentTests(unittest.TestCase):
    def test_playbook_runner_uses_production_identity_and_restores_environment(self):
        env = {
            "V17_PROD_DATABASE_URL": "postgresql://writer:pw@approved-production/amt_research",
            "V17_SOURCE_READONLY_DATABASE_URL": "postgresql://ro:pw@approved-source/amt_research",
            "V17_PROD_TARGET_READONLY_DATABASE_URL": "postgresql://ro:pw@approved-target/amt_research",
        }
        captured = {}

        def runner():
            for key in ("DATABASE_URL", "NEON_PROJECT_ID", "NEON_BRANCH_ID",
                        "V17_SOURCE_BRANCH_ID", "V17_TARGET_READ_BRANCH_ID",
                        "V17_TARGET_READONLY_DATABASE_URL"):
                captured[key] = os.environ[key]
            return {"status": "SUCCESS", "mode": "SHADOW_ONLY", "real_capital_usd": 0}

        with patch.dict(os.environ, {"DATABASE_URL": "postgresql://source/amt_research"}, clear=False):
            original = os.environ["DATABASE_URL"]
            result = evaluators.run_playbook_v20(environment=env, runner=runner)
            self.assertEqual(os.environ["DATABASE_URL"], original)

        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(captured["DATABASE_URL"], env["V17_PROD_DATABASE_URL"])
        self.assertEqual(captured["NEON_BRANCH_ID"], evaluators.PRODUCTION_BRANCH)
        self.assertEqual(captured["V17_SOURCE_BRANCH_ID"], evaluators.SOURCE_BRANCH)
        self.assertEqual(captured["V17_TARGET_READ_BRANCH_ID"], evaluators.PRODUCTION_BRANCH)
        self.assertEqual(captured["V17_TARGET_READONLY_DATABASE_URL"], env["V17_PROD_TARGET_READONLY_DATABASE_URL"])


class WorkflowOwnershipTests(unittest.TestCase):
    def test_legacy_playbook_workflow_has_no_schedule_and_remains_manual_fallback(self):
        path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "playbook-v20-shadow.yml"
        content = path.read_text(encoding="utf-8")
        self.assertNotIn("schedule:", content)
        self.assertIn("workflow_dispatch:", content)
        self.assertIn("Manual fallback", content)

    def test_post_collection_workflow_is_triggered_by_successful_collector_completion(self):
        path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "post-collection-evaluators.yml"
        content = path.read_text(encoding="utf-8")
        self.assertIn('workflows: ["Scheduled single-cycle source collector"]', content)
        self.assertIn("types: [completed]", content)
        self.assertIn("workflow_run.conclusion == 'success'", content)
        self.assertIn("workflow_run.head_branch == 'main'", content)
        self.assertIn("post_collection_evaluators.py", content)


if __name__ == "__main__":
    unittest.main()
