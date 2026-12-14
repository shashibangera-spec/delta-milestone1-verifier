from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts.collect_aiven_raw import (
    validate_aiven_url, verify_database_identity, nifty_option_slot_due,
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


def test_nifty_option_schedule_uses_exact_exchange_slots():
    assert nifty_option_slot_due(datetime(2026, 12, 14, 3, 46, tzinfo=timezone.utc))
    assert nifty_option_slot_due(datetime(2026, 12, 14, 10, 16, tzinfo=timezone.utc))
    assert not nifty_option_slot_due(datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc))
    assert not nifty_option_slot_due(datetime(2026, 12, 13, 3, 46, tzinfo=timezone.utc))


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
    assert "NEON_BRANCH_ID" not in source
    assert "amt_engine" not in source
    assert "shadow" not in source.lower()
    assert "research.delta_candles_provisional" in source
