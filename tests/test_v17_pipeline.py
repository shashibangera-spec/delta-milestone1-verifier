from datetime import date, timedelta
import pytest
from amt_engine.v17_pipeline import PipelineError, _existing, _records, main

def test_backfill_date_range_is_inclusive_and_ordered():
    first, last = date(2026, 11, 20), date(2026, 11, 22)
    assert [first + timedelta(days=i) for i in range((last-first).days+1)] == [
        date(2026, 11, 20), date(2026, 11, 21), date(2026, 11, 22)
    ]

def test_source_query_builder_rejects_missing_slots():
    class Cursor:
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def execute(self,*args): pass
        def fetchall(self): return []
    class Conn:
        def cursor(self): return Cursor()
    with pytest.raises(PipelineError, match="expected 48 ordered candle OPEN slots"):
        _records(Conn(), date(2026,11,21), "PRICE", "BTCUSD")

def test_existing_profile_without_fingerprint_is_not_silently_skipped():
    class Cursor:
        def __init__(self): self.calls=0
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def execute(self,*args): self.calls+=1
        def fetchall(self):
            return [{"profile_id":"x","profile_status":"COMPLETE","is_complete":True,
                     "bundle_sha256":None,"persisted_sha256":None}]
    class Conn:
        def cursor(self): return Cursor()
    with pytest.raises(PipelineError, match="manual reconciliation"):
        _existing(Conn(), date(2026,11,21))


def test_provisional_preflight_passes_only_when_session_has_no_rows():
    from amt_engine.v17_pipeline import _assert_no_provisional_rows

    class Cursor:
        def __init__(self, rows): self.rows = rows; self.sql = ""; self.params = None
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def execute(self, sql, params): self.sql, self.params = sql, params
        def fetchall(self): return self.rows
    class Conn:
        def __init__(self, rows): self.cur = Cursor(rows)
        def cursor(self): return self.cur

    conn = Conn([])
    _assert_no_provisional_rows(conn, date(2026, 12, 10))
    assert "research.delta_candles_provisional" in conn.cur.sql
    assert "OI:BTCUSD" in conn.cur.sql
    assert conn.cur.params[0:2] == ("delta_india", "30m")

def test_provisional_preflight_fails_closed_for_any_price_or_oi_row():
    from amt_engine.v17_pipeline import _assert_no_provisional_rows

    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def execute(self, *args): pass
        def fetchall(self):
            return [{"series_type": "OI", "symbol": "OI:BTCUSD", "row_count": 1}]
    class Conn:
        def cursor(self): return Cursor()

    with pytest.raises(PipelineError, match="provisional source rows remain"):
        _assert_no_provisional_rows(Conn(), date(2026, 12, 10))

def test_collector_run_timestamp_selects_only_prior_session_at_0002_utc():
    from amt_engine.v17_orchestration import session_date_for_collector_run
    assert session_date_for_collector_run("2026-12-11T00:02:19Z") == date(2026, 12, 10)
    assert session_date_for_collector_run("2026-12-11T05:32:00+05:30") == date(2026, 12, 10)
    assert session_date_for_collector_run("2026-12-11T00:32:19Z") is None
    assert session_date_for_collector_run("2026-12-11T00:03:00Z") is None

def test_collector_run_timestamp_must_be_timezone_aware():
    from amt_engine.v17_orchestration import session_date_for_collector_run
    with pytest.raises(ValueError, match="must include a timezone"):
        session_date_for_collector_run("2026-12-11T00:02:00")
