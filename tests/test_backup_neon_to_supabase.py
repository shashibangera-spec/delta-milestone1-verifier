from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest

from scripts import backup_neon_to_supabase as backup


def test_record_key_is_deterministic_and_uses_all_primary_key_columns():
    row = {"snapshot_ts": datetime(2026, 12, 4, tzinfo=timezone.utc),
           "product_id": 123, "oi": Decimal("1.25")}
    key = backup.record_key(row, ("snapshot_ts", "product_id"))
    assert key == '["2026-12-04T00:00:00+00:00",123]'
    assert backup.record_key(row, ("snapshot_ts", "product_id")) == key


def test_record_key_fails_closed_when_primary_key_component_is_missing():
    with pytest.raises(backup.BackupError, match="primary-key"):
        backup.record_key({"id": None}, ("id",))


def test_json_safe_preserves_temporal_and_decimal_values_as_exact_strings():
    value = {
        "date": date(2026, 12, 5),
        "timestamp": datetime(2026, 12, 5, tzinfo=timezone.utc),
        "decimal": Decimal("123.4500"),
        "nested": [UUID("00000000-0000-0000-0000-000000000001")],
    }
    safe = backup._json_safe(value)
    assert safe["date"] == "2026-12-05"
    assert safe["timestamp"] == "2026-12-05T00:00:00+00:00"
    assert safe["decimal"] == "123.4500"
    assert safe["nested"] == ["00000000-0000-0000-0000-000000000001"]


def test_neon_url_validation_pins_branch_host_and_database():
    backup._validate_neon_url(
        "postgresql://user:pass@ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech/amt_research",
        backup.SOURCE_HOST, "source",
    )
    with pytest.raises(backup.BackupError, match="approved Neon branch"):
        backup._validate_neon_url(
            "postgresql://user:pass@wrong.neon.tech/amt_research",
            backup.SOURCE_HOST, "source",
        )


def test_backup_upsert_is_idempotent_and_uses_48_hour_cutoff():
    assert "ON CONFLICT (source_branch,source_schema,source_table,record_key)" in backup.UPSERT_SQL
    assert backup.WINDOW.total_seconds() == 48 * 60 * 60
    assert ("amt_engine_v17", "session_profiles", ("profile_id",), "calculated_at") in backup.PLAYBOOK_TABLES
    assert ("amt_engine_v17", "playbook_v13_shadow_trades", ("trade_key",), "updated_at") in backup.PLAYBOOK_TABLES
    assert ("amt_engine_v17", "playbook_v13_shadow_events", ("event_id",), "event_at") in backup.PLAYBOOK_TABLES
    assert ("amt_engine_v20", "shadow_trades", ("trade_key",), "updated_at") in backup.PLAYBOOK_TABLES


def test_backup_keeps_exact_numeric_json_and_isolated_supabase_schema():
    from pathlib import Path
    source = Path("scripts/backup_neon_to_supabase.py").read_text()
    migration = Path("migrations/20261205_supabase_neon_backup.sql").read_text()
    workflow = Path(".github/workflows/daily_neon_artifact_backup.yml").read_text()
    assert "row_to_json(t)::text AS __payload_json" in source
    assert "%s::jsonb" in backup.UPSERT_SQL
    assert "CREATE SCHEMA IF NOT EXISTS neon_backup" in migration
    assert "ENABLE ROW LEVEL SECURITY" in migration
    assert "REVOKE ALL ON SCHEMA neon_backup FROM PUBLIC, anon, authenticated" in migration
    assert "public." not in migration
    assert 'cron: "15 0 * * *"' in workflow
    assert "workflow_dispatch" in workflow
    assert "pg_dump" in workflow
    assert "direct, non-pooled connection" in workflow
    assert "pooler" not in workflow
    assert "gzip -9" in workflow
    assert "actions/upload-artifact@v4" in workflow
    assert "retention-days: 30" in workflow
    assert "SUPABASE_DB_URL" not in workflow
    assert "supabase" not in workflow.lower()


def test_nifty_live_smoke_is_manual_and_checks_http_and_persisted_rows():
    from pathlib import Path
    workflow = Path(".github/workflows/nifty-live-smoke.yml").read_text()
    assert "workflow_dispatch" in workflow
    assert "NIFTY_OPTIONS_DATABASE_URL" in workflow
    assert "V17_SOURCE_READONLY_DATABASE_URL" in workflow
    assert 'result["http_status"] == 200' in workflow
    assert '40 <= result["rows_saved"] <= 84' in workflow
    assert 'result["http_status_history"]' in workflow
    assert "status not in (401, 403)" in workflow
    assert "options_oi.nifty_collection_runs" in workflow



def test_btc_front_and_next_expiry_25_delta_skew_is_calculated_independently():
    from browser_dashboard.main import _build_options_strike_context

    snapshot = datetime(2026, 12, 5, 1, 30, tzinfo=timezone.utc)

    def expiry_rows(expiry, iv_offset):
        rows = []
        for product_id, contract_type, delta, iv in (
            (1, "call_options", 0.20, 0.50 + iv_offset),
            (2, "call_options", 0.30, 0.54 + iv_offset),
            (3, "put_options", -0.20, 0.60 + iv_offset),
            (4, "put_options", -0.30, 0.64 + iv_offset),
        ):
            rows.append({
                "expiry_ts": expiry, "expiry_date": expiry.date(),
                "product_id": product_id, "contract_type": contract_type,
                "strike_price": 100.0 + product_id, "oi_btc": 1.0,
                "gamma": 0.01, "mark_iv": iv, "delta": delta,
            })
        return rows

    front = _build_options_strike_context(
        expiry_rows(snapshot + timedelta(hours=10), 0.0), 100.0, snapshot
    )
    next_day = _build_options_strike_context(
        expiry_rows(snapshot + timedelta(days=1, hours=10), 0.10), 100.0, snapshot
    )

    assert front["iv_skew_method"] == "25_DELTA"
    assert next_day["iv_skew_method"] == "25_DELTA"
    assert front["iv_skew"] == pytest.approx(-10.0)
    assert next_day["iv_skew"] == pytest.approx(-10.0)


def test_options_oi_strip_renders_front_and_next_expiry_skew_side_by_side():
    from browser_dashboard.main import HTML

    assert "0-DTE · Front Expiry · 25Δ IV Skew" in HTML
    assert "1-DTE · Next Expiry · 25Δ IV Skew" in HTML
    assert "expiryMetrics.find(row=>row.expiry_rank===1)" in HTML
    assert "expiryMetrics.find(row=>row.expiry_rank===2)" in HTML
    assert "formatExpirySkew(frontExpirySkew)" in HTML
    assert "formatExpirySkew(nextExpirySkew)" in HTML
