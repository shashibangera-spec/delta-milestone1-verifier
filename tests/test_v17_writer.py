from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from amt_engine.v17_writer import (
    BRANCH_ID,
    DATABASE_NAME,
    DATABASE_ROLE,
    PROJECT_ID,
    IdentityError,
    session_bounds_utc,
    validate_envelope,
    validate_target_environment,
    verify_database_identity,
)


def _records(session_date: date, series: str) -> list[dict]:
    start, _ = session_bounds_utc(session_date)
    out = []
    for i in range(48):
        ts = start + timedelta(minutes=30 * i)
        base = 60000 + i * 5 if series == "PRICE" else 654 + i * 0.01
        out.append({
            "candle_id": f"{series}|{ts:%Y%m%d%H%M}",
            "timestamp": ts.isoformat(),
            "open": base,
            "high": base + (20 if series == "PRICE" else 1),
            "low": base - (20 if series == "PRICE" else 1),
            "close": base + (10 if series == "PRICE" else 0.5),
            "source_available_at": (ts + timedelta(minutes=30)).isoformat(),
            "ingested_at": (ts + timedelta(minutes=30)).isoformat(),
        })
    return out


def _payload(symbol: str = "BTCUSD") -> dict:
    d = date(2026, 11, 22)
    _, end = session_bounds_utc(d)
    return {
        "session_date": d.isoformat(),
        "source": "delta_india",
        "symbol": symbol,
        "resolution": "30m",
        "timestamp_convention": "OPEN",
        "price_units": "USD",
        "oi_units": "BTC",
        "oi_units_verified": True,
        "cutoff_at": end.isoformat(),
        "price_records": _records(d, "PRICE"),
        "oi_records": _records(d, "OI"),
        "prior_profiles": [],
    }


def test_session_boundary_is_0530_ist_and_0000_utc():
    start, end = session_bounds_utc(date(2026, 11, 22))
    assert start == datetime(2026, 11, 22, 0, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 11, 23, 0, 0, tzinfo=timezone.utc)


def test_target_environment_requires_exact_isolated_branch():
    env = {
        "NEON_PROJECT_ID": PROJECT_ID,
        "NEON_BRANCH_ID": BRANCH_ID,
        "NEON_DATABASE_NAME": DATABASE_NAME,
        "DATABASE_URL": "postgresql://amt_v17_writer_login:secret@ep-old-bar-aoau4qop-pooler.c-2.ap-southeast-1.aws.neon.tech/amt_research",
    }
    validate_target_environment(env)
    env["NEON_BRANCH_ID"] = "br-snowy-water-aog0ilqw"
    with pytest.raises(IdentityError):
        validate_target_environment(env)


def test_production_branch_requires_exact_production_endpoint(monkeypatch):
    import amt_engine.v17_writer as writer

    monkeypatch.setattr(writer, "BRANCH_ID", writer.PRODUCTION_BRANCH_ID)
    monkeypatch.setattr(writer, "ALLOWED_HOSTS", writer.BRANCH_HOSTS[writer.PRODUCTION_BRANCH_ID])
    env = {
        "NEON_PROJECT_ID": writer.PROJECT_ID,
        "NEON_BRANCH_ID": writer.PRODUCTION_BRANCH_ID,
        "NEON_DATABASE_NAME": writer.DATABASE_NAME,
        "DATABASE_URL": "postgresql://amt_v17_writer_login:secret@ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech/amt_research",
    }
    writer.validate_target_environment(env)
    env["DATABASE_URL"] = "postgresql://amt_v17_writer_login:secret@ep-old-bar-aoau4qop.c-2.ap-southeast-1.aws.neon.tech/amt_research"
    with pytest.raises(writer.IdentityError, match="host does not match"):
        writer.validate_target_environment(env)


def test_wrong_database_role_is_rejected():
    conn = MagicMock()
    cursor = MagicMock()
    cursor.fetchone.return_value = {
        "database_name": DATABASE_NAME,
        "current_user": "neon_service",
        "session_user": "neon_service",
    }
    conn.cursor.return_value.__enter__.return_value = cursor
    with pytest.raises(IdentityError):
        verify_database_identity(conn)


def test_production_envelope_requires_verified_btc_oi():
    payload = _payload()
    payload["oi_units_verified"] = False
    with pytest.raises(ValueError, match="verified Delta India BTC base units"):
        validate_envelope(payload, datetime(2026, 11, 24, tzinfo=timezone.utc))


def test_production_envelope_rejects_non_open_timestamps():
    payload = _payload()
    payload["timestamp_convention"] = "CLOSE"
    with pytest.raises(ValueError, match="candle OPEN"):
        validate_envelope(payload, datetime(2026, 11, 24, tzinfo=timezone.utc))


def test_cutoff_must_equal_exact_session_end():
    payload = _payload()
    payload["cutoff_at"] = "2026-11-23T00:00:01+00:00"
    with pytest.raises(ValueError, match="must equal"):
        validate_envelope(payload, datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc))

def test_closed_48_candle_envelope_accepts_16_minute_post_close_ingestion():
    payload = _payload()
    cutoff = datetime(2026, 11, 23, 0, 0, tzinfo=timezone.utc)
    # The final 23:30–00:00 UTC candle is retrieved at 00:16:36.924 UTC.
    # Keep the original retrieval timestamp; it is within the 25-minute grace.
    retrieved_at = cutoff + timedelta(minutes=16, seconds=36, milliseconds=924)
    for records in (payload["price_records"], payload["oi_records"]):
        records[-1]["ingested_at"] = retrieved_at.isoformat()
    session_date, validated_cutoff, price, oi, _, _ = validate_envelope(
        payload, datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc)
    )
    assert session_date == date(2026, 11, 22)
    assert validated_cutoff == cutoff
    assert len(price) == 48
    assert len(oi) == 48
    assert max(
        datetime.fromisoformat(r["timestamp"]) + timedelta(minutes=30)
        for r in price
    ) == cutoff


@pytest.mark.parametrize("series_key", ["price_records", "oi_records"])
def test_post_close_ingestion_after_25_minute_grace_is_rejected(series_key):
    payload = _payload()
    cutoff = datetime(2026, 11, 23, 0, 0, tzinfo=timezone.utc)
    payload[series_key][-1]["ingested_at"] = (
        cutoff + timedelta(minutes=25, milliseconds=1)
    ).isoformat()
    with pytest.raises(ValueError, match="post-close grace window"):
        validate_envelope(payload, datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc))


def test_source_availability_after_cutoff_is_still_rejected():
    payload = _payload()
    cutoff = datetime(2026, 11, 23, 0, 0, tzinfo=timezone.utc)
    payload["price_records"][-1]["source_available_at"] = (
        cutoff + timedelta(seconds=1)
    ).isoformat()
    with pytest.raises(ValueError, match="source data became available"):
        validate_envelope(payload, datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc))


def test_candle_extending_past_cutoff_is_rejected():
    payload = _payload()
    # Replace final 23:30 OPEN with 23:30:00.001: it is not a valid slot,
    # and explicitly demonstrates that a candle cannot close after cutoff.
    payload["price_records"][-1]["timestamp"] = "2026-11-22T23:30:00.001+00:00"
    with pytest.raises(ValueError, match="not one of the 48 exact OPEN slots"):
        validate_envelope(payload, datetime(2026, 11, 24, 0, 0, tzinfo=timezone.utc))
