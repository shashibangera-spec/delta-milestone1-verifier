from datetime import datetime, timezone
import io
import urllib.error
from email.message import Message
from pathlib import Path

import pytest

from scripts.collect_aiven_raw import (
    validate_aiven_url, verify_database_identity, nifty_option_slot_due,
    nifty_option_slot_at, nifty_snapshot_exists,
)
from scripts.collect_btc_candles_raw import fetch_candles
from scripts.collect_nifty_spot_raw import normalize_frame
from scripts.collect_xaut_options import normalize as normalize_xaut


def test_accepts_only_aiven_defaultdb_url():
    assert validate_aiven_url("postgresql://user:pass@demo.aivencloud.com:1234/defaultdb?sslmode=require")


def test_rejects_non_aiven_hostname():
    with pytest.raises(RuntimeError, match="aivencloud.com"):
        validate_aiven_url("postgresql://u:p@neon.example.com/defaultdb")


def test_rejects_wrong_database_path():
    with pytest.raises(RuntimeError, match="defaultdb"):
        validate_aiven_url("postgresql://u:p@demo.aivencloud.com/amt_research")


def test_database_identity_must_be_defaultdb():
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def execute(self, sql): assert sql == "SELECT current_database()"
        def fetchone(self): return ("defaultdb",)
    class Conn:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def cursor(self): return Cursor()
    assert verify_database_identity(
        "postgresql://u:p@demo.aivencloud.com/defaultdb", connector=lambda *a, **k: Conn()
    )


def test_database_identity_rejects_non_defaultdb():
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def execute(self, sql): pass
        def fetchone(self): return ("amt_research",)
    class Conn:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def cursor(self): return Cursor()
    with pytest.raises(RuntimeError, match="not defaultdb"):
        verify_database_identity(
            "postgresql://u:p@demo.aivencloud.com/defaultdb", connector=lambda *a, **k: Conn()
        )


def test_nifty_option_schedule_matches_cron_job_org_slots_with_delay_tolerance():
    # :02/:32 IST are canonical; the first valid session slot is 09:32 IST.
    assert nifty_option_slot_at(datetime(2026, 12, 14, 4, 2, tzinfo=timezone.utc)) == datetime(2026, 12, 14, 4, 2, tzinfo=timezone.utc)
    assert nifty_option_slot_at(datetime(2026, 12, 14, 4, 32, tzinfo=timezone.utc)) == datetime(2026, 12, 14, 4, 32, tzinfo=timezone.utc)
    # A delayed Actions start still maps to the original canonical slot.
    assert nifty_option_slot_at(datetime(2026, 12, 14, 4, 40, tzinfo=timezone.utc)) == datetime(2026, 12, 14, 4, 32, tzinfo=timezone.utc)
    assert nifty_option_slot_due(datetime(2026, 12, 14, 10, 2, tzinfo=timezone.utc))  # 15:32 IST
    assert not nifty_option_slot_due(datetime(2026, 12, 14, 3, 32, tzinfo=timezone.utc))  # 09:02 IST, pre-open
    assert not nifty_option_slot_due(datetime(2026, 12, 14, 4, 45, tzinfo=timezone.utc))  # 13m late
    assert not nifty_option_slot_due(datetime(2026, 12, 13, 4, 2, tzinfo=timezone.utc))


def test_nifty_duplicate_snapshot_check_uses_canonical_timestamp():
    class Cursor:
        def __init__(self): self.sql = None; self.params = None
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def execute(self, sql, params):
            self.sql, self.params = sql, params
        def fetchone(self): return (True,)
    class Conn:
        def __init__(self): self.cur = Cursor()
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def cursor(self): return self.cur
    conn = Conn()
    slot = datetime(2026, 12, 14, 4, 32, tzinfo=timezone.utc)
    assert nifty_snapshot_exists(
        "postgresql://u:p@demo.aivencloud.com/defaultdb", slot,
        connector=lambda *a, **k: conn,
    )
    assert "snapshot_ts = %s" in conn.cur.sql
    assert conn.cur.params == (slot,)


def test_nifty_spot_normalizes_completed_utc_rows_and_nullable_volume():
    class Frame:
        empty = False
        def iterrows(self):
            return iter([
                (datetime(2026, 12, 14, 3, 45, tzinfo=timezone.utc),
                 {"Open": 1, "High": 2, "Low": 0.5, "Close": 1.5, "Volume": None}),
                (datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc),
                 {"Open": 1, "High": 2, "Low": 0.5, "Close": 1.5, "Volume": 4}),
            ])
    rows = normalize_frame(Frame(), now=datetime(2026, 12, 14, 4, 10, tzinfo=timezone.utc))
    assert len(rows) == 1
    assert rows[0][0] == datetime(2026, 12, 14, 3, 45, tzinfo=timezone.utc)
    assert rows[0][-1] is None


def test_btc_candle_fetcher_preserves_raw_price_and_oi_fields():
    def fetch(symbol, start, end):
        return {"success": True, "result": [{
            "time": 1797206400, "open": "100", "high": "110",
            "low": "90", "close": "105", "volume": "12",
        }]}
    rows = fetch_candles("BTCUSD", 0, 1, fetch)
    candle = rows[1797206400]
    assert candle["open"] == "100"
    assert candle["volume"] == "12"
    assert candle["raw"]["close"] == "105"


def test_btc_http_error_logs_safe_bounded_diagnostics(monkeypatch, capsys):
    import scripts.collect_btc_candles_raw as btc_collector

    headers = Message()
    headers["Server"] = "cloudflare"
    headers["CF-Ray"] = "abc123-MUM"
    headers["Retry-After"] = "30"
    headers["Set-Cookie"] = "session=do-not-log"
    body = (
        b'{"error":"blocked","api_key":"body-secret",'
        b'"authorization":"Bearer body-token"}'
    )
    error = urllib.error.HTTPError(
        btc_collector.REST_URL, 403, "Forbidden", headers, io.BytesIO(body)
    )

    def reject_request(request, timeout):
        assert "symbol=BTCUSD" in request.full_url
        raise error

    monkeypatch.setattr(btc_collector.urllib.request, "urlopen", reject_request)
    with pytest.raises(urllib.error.HTTPError):
        fetch_candles("BTCUSD", 100, 200)

    output = capsys.readouterr().out
    assert "DELTA_HTTP_ERROR" in output
    assert '"endpoint":"https://api.india.delta.exchange/v2/history/candles"' in output
    assert '"symbol":"BTCUSD"' in output
    assert '"status":403' in output
    assert '"reason":"Forbidden"' in output
    assert '"Server":"cloudflare"' in output
    assert '"CF-Ray":"abc123-MUM"' in output
    assert '"Retry-After":"30"' in output
    assert "Set-Cookie" not in output
    assert "do-not-log" not in output
    assert "body-secret" not in output
    assert "body-token" not in output
    assert "[REDACTED]" in output


def test_btc_http_error_body_is_truncated_to_500_chars(monkeypatch, capsys):
    import scripts.collect_btc_candles_raw as btc_collector

    headers = Message()
    error = urllib.error.HTTPError(
        btc_collector.REST_URL, 403, "Forbidden", headers,
        io.BytesIO(b"x" * 800),
    )
    monkeypatch.setattr(
        btc_collector.urllib.request, "urlopen",
        lambda request, timeout: (_ for _ in ()).throw(error),
    )
    with pytest.raises(urllib.error.HTTPError):
        fetch_candles("OI:BTCUSD", 100, 200)

    output = capsys.readouterr().out
    assert '"symbol":"OI:BTCUSD"' in output
    assert '"body":"' + ("x" * 500) + r'\u2026"' in output


def test_xaut_raw_normalization_does_not_calculate_oi_xaut():
    row = {
        "symbol": "C-XAUT-3000-311226", "product_id": 7,
        "contract_type": "call_options", "oi": "12",
        "quotes": {"mark_iv": "0.4"}, "greeks": {"delta": "0.5", "gamma": "0.01"},
    }
    normalized = normalize_xaut(row, include_derived=False)
    assert normalized["oi_contracts"] == 12
    assert "oi_xaut" not in normalized


def test_raw_only_nifty_sql_has_eleven_columns_and_skips_greeks_telemetry():
    source = Path("scripts/collect_nifty_options.py").read_text()
    collect_start = source.index("def collect(")
    connection_start = source.index("with psycopg.connect", collect_start)
    raw_start = source.index("if raw_only:", connection_start)
    raw_end = source.index("else:", raw_start)
    raw_sql = source[raw_start:raw_end]
    assert "enrich_nifty_chain_with_greeks" not in raw_sql
    assert "nifty_collection_runs" not in raw_sql
    assert "synthetic_delta" not in raw_sql
    assert "(snapshot_ts,expiry_date,strike_price,option_type,open_interest,change_in_oi," in raw_sql
    assert "expiry_ts)" in raw_sql



def test_btc_raw_candle_writer_has_no_neon_baseline_or_shadow_calls():
    source = Path("scripts/collect_btc_candles_raw.py").read_text()
    executable = source[source.index("from __future__ import annotations"):]
    assert "NEON_BRANCH_ID" not in executable
    assert "amt_engine" not in executable
    assert "shadow" not in executable.lower()
    assert "research.delta_candles_provisional" in executable

def test_btc_raw_options_keeps_exchange_greeks_and_last_price_without_purge():
    from options_oi_tracker import save_snapshot
    class Conn:
        def __init__(self): self.calls = []; self.committed = False
        def execute(self, sql, params=None): self.calls.append((sql, params))
        def commit(self): self.committed = True
        def rollback(self): raise AssertionError("unexpected rollback")
    conn = Conn()
    row = {
        "product_id": 9, "symbol": "C-BTC-90000-311226",
        "expiry_date": datetime(2026, 12, 31).date(),
        "expiry_ts": datetime(2026, 12, 31, 12, tzinfo=timezone.utc),
        "contract_type": "call_options", "strike_price": 90000,
        "oi_btc": 3.0, "oi_usd": 100.0, "oi_change_6h_usd": 5.0,
        "mark_iv": 0.5, "delta": 0.4, "gamma": 0.01,
        "volume_btc": 1.0, "last_price": 0.123,
    }
    ts = datetime(2026, 12, 14, tzinfo=timezone.utc)
    assert save_snapshot(conn, ts, 88000, [row], raw_only=True) == 1
    sql = "\n".join(call[0] for call in conn.calls)
    params = [call[1] for call in conn.calls if call[1] is not None]
    assert "last_price" in sql and "delta" in sql and "gamma" in sql
    assert not any("DELETE" in statement for statement, _ in conn.calls)
    assert any(0.123 in values for values in params)


def test_xaut_raw_options_insert_omits_oi_xaut_from_sql_and_parameters():
    from scripts.collect_xaut_options import collect
    class Cursor:
        def __init__(self): self.sql = None; self.params = None
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def executemany(self, sql, params): self.sql, self.params = sql, list(params)
    class Conn:
        def __init__(self): self.cur = Cursor()
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def cursor(self): return self.cur
    conn = Conn()
    snap = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
    payload = {"success": True, "timestamp": int(snap.timestamp() * 1_000_000),
        "spot_price": 3000, "result": [{
            "symbol": "C-XAUT-3000-311226", "product_id": 7,
            "contract_type": "call_options", "oi": "12",
            "oi_value_usd": "36000", "oi_change": "2", "volume": "3",
            "quotes": {"mark_iv": "0.4", "last_price": "10"},
            "greeks": {"delta": "0.5", "gamma": "0.01"},
        }]}
    collect(database_url="postgresql://u:p@aiven.example/defaultdb",
            snapshot_at=snap, fetcher=lambda: payload,
            connect=lambda *a, **k: conn, raw_only=True)
    assert "oi_xaut" not in conn.cur.sql
    assert len(conn.cur.params[0]) == 16
    assert not any("DELETE" in statement for statement in [conn.cur.sql])


def test_xaut_raw_only_retention_uses_existing_connection_and_only_btc_xaut_tables():
    from scripts.collect_xaut_options import collect
    class Cursor:
        def __init__(self): self.executed = []
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def executemany(self, sql, rows): self.executed.append((sql, list(rows)))
        def execute(self, sql, args=None): self.executed.append((sql, args))
    class Conn:
        def __init__(self): self.cur = Cursor()
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def cursor(self): return self.cur
    conn = Conn()
    snap = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
    payload = {"success": True, "timestamp": int(snap.timestamp() * 1_000_000),
        "spot_price": 3000, "result": [{
            "symbol": "C-XAUT-3000-311226", "product_id": 7,
            "contract_type": "call_options", "oi": "12",
            "quotes": {"mark_iv": "0.4"}, "greeks": {"delta": "0.5", "gamma": "0.01"},
        }]}
    collect(database_url="postgresql://u:p@aiven.example/defaultdb",
            snapshot_at=snap, fetcher=lambda: payload,
            connect=lambda *a, **k: conn, raw_only=True, retention_cleanup=True)
    statements = [sql for sql, _ in conn.cur.executed]
    deletes = [sql for sql in statements if sql.lstrip().upper().startswith("DELETE")]
    assert len(deletes) == 2
    joined = "\n".join(deletes)
    assert "DELETE FROM options_oi.btc_chain_snapshots WHERE expiry_ts < NOW() - INTERVAL '90 days'" in joined
    assert "DELETE FROM options_oi.xaut_chain_snapshots WHERE expiry_ts < NOW() - INTERVAL '90 days'" in joined
    assert all("nifty" not in sql.lower() and "research." not in sql.lower() for sql in deletes)
    assert conn.cur.executed[0][0].startswith("INSERT INTO options_oi.xaut_chain_snapshots")


def test_retention_is_gated_to_daily_0032_utc_window_in_delta_orchestrator():
    source = Path("scripts/collect_aiven_raw.py").read_text()
    assert 'os.environ.get("GITHUB_EVENT_NAME") == "schedule"' in source
    assert "now.hour == 0 and 32 <= now.minute <= 44" in source
    assert "retention_cleanup=retention_cleanup_due" in source
def test_xaut_candle_fetcher_parses_raw_ohlcv():
    from scripts.collect_xaut_candles import fetch_candles as fetch_xaut
    payload = {"success": True, "result": [{
        "time": 1797206400, "open": "3000", "high": "3010",
        "low": "2990", "close": "3005", "volume": "22",
    }]}
    result = fetch_xaut("XAUTUSD", 0, 1, lambda *args: payload)
    assert result[1797206400]["close"] == "3005"
    assert result[1797206400]["raw"]["volume"] == "22"


def test_aiven_runner_has_no_neon_or_generic_database_fallback():
    source = Path("scripts/collect_aiven_raw.py").read_text()
    assert "AIVEN_RAW_DATABASE_URL" in source
    assert 'os.environ.get("DATABASE_URL")' not in source
    assert 'os.getenv("DATABASE_URL")' not in source
    assert "NEON_BRANCH_ID" not in source
    assert "V17_" not in source
    assert "SOURCE_COLLECTOR_DATABASE_URL" not in source


def test_raw_writers_use_idempotent_conflict_keys_and_nifty_provenance():
    btc = Path("scripts/collect_btc_candles_raw.py").read_text()
    xaut = Path("scripts/collect_xaut_candles.py").read_text()
    spot = Path("scripts/collect_nifty_spot_raw.py").read_text()
    assert "ON CONFLICT (source,symbol,series_type,resolution,candle_time)" in btc
    assert "ON CONFLICT (source,symbol,series_type,resolution,candle_time)" in xaut
    assert "ON CONFLICT (source,symbol,resolution,candle_time)" in spot
    assert 'SOURCE = "yahoo_finance"' in spot
    assert "volume" in spot



def test_aiven_nifty_workflow_does_not_schedule_conflicting_option_slots():
    workflow = Path(".github/workflows/aiven-raw-nifty.yml").read_text()
    assert 'cron: "*/15 4-9 * * 1-5"' in workflow
    assert "cron: \"46 3 * * 1-5\"" not in workflow
    assert "cron: \"16,46 4-9 * * 1-5\"" not in workflow
    assert "workflow_dispatch:" in workflow


def test_delta_steps_continue_after_individual_failure(monkeypatch):
    import scripts.collect_aiven_raw as runner
    import scripts.collect_btc_candles_raw as btc
    import scripts.collect_xaut_candles as xaut
    import options_oi_tracker as btc_options
    import scripts.collect_xaut_options as xaut_options

    monkeypatch.setattr(runner, "verify_database_identity", lambda *a, **k: True)
    monkeypatch.setattr(btc, "collect", lambda *a, **k: {"rows": 1})
    monkeypatch.setattr(btc_options, "collect_options_snapshot", lambda *a, **k: {"rows": 2})
    monkeypatch.setattr(xaut, "collect", lambda *a, **k: {"rows": 3})
    monkeypatch.setattr(xaut_options, "collect", lambda *a, **k: {"rows": 4})

    calls = []
    def run_step(label, collector, *args, **kwargs):
        calls.append(label)
        if label == "btc_candles":
            raise urllib.error.HTTPError(
                "https://api.india.delta.exchange/v2/history/candles",
                403, "Forbidden", Message(), io.BytesIO(b"blocked")
            )
        return collector(*args, **kwargs)

    monkeypatch.setattr(runner, "_run_with_retry", run_step)
    result = runner.run(
        "delta",
        database_url="postgresql://u:p@demo.aivencloud.com/defaultdb",
        now=datetime(2026, 12, 14, 0, 32, tzinfo=timezone.utc),
    )

    assert calls == ["btc_candles", "btc_options", "xaut_candles", "xaut_options"]
    assert result["step_statuses"] == {
        "btc_candles": "failed",
        "btc_options": "success",
        "xaut_candles": "success",
        "xaut_options": "success",
    }
    assert "HTTPError: HTTP Error 403" in result["step_errors"]["btc_candles"]
    assert result["btc_options"] == {"rows": 2}
    assert result["xaut_candles"] == {"rows": 3}
    assert result["xaut_options"] == {"rows": 4}


def test_delta_main_returns_nonzero_when_any_step_failed(monkeypatch):
    import scripts.collect_aiven_raw as runner

    monkeypatch.setattr(runner, "run", lambda feed: {
        "step_statuses": {
            "btc_candles": "failed",
            "btc_options": "success",
            "xaut_candles": "success",
            "xaut_options": "success",
        },
        "step_errors": {"btc_candles": "HTTPError: HTTP Error 403"},
    })
    assert runner.main(["--feed", "delta"]) == 1


def test_delta_main_returns_zero_when_all_steps_succeed(monkeypatch):
    import scripts.collect_aiven_raw as runner

    monkeypatch.setattr(runner, "run", lambda feed: {
        "step_statuses": {
            "btc_candles": "success",
            "btc_options": "success",
            "xaut_candles": "success",
            "xaut_options": "success",
        },
        "step_errors": {},
    })
    assert runner.main(["--feed", "delta"]) == 0
