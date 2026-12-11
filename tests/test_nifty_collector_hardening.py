from __future__ import annotations

import pytest

from scripts import collect_nifty_options as collector


class FakeResponse:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload or {}

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params, timeout))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def test_401_403_retry_is_bounded_to_two_attempts(monkeypatch):
    waits = []
    monkeypatch.setattr(collector.sleep_time, "sleep", waits.append)
    monkeypatch.setattr(collector.random, "uniform", lambda low, high: 1.25)
    session = FakeSession([FakeResponse(403), FakeResponse(403)])
    sink = {"http_status": None, "http_statuses": [], "attempts": 0}

    with pytest.raises(collector.NSEHTTPError) as exc:
        collector._request_json(session, collector.BASE + "/api/test", status_sink=sink)

    assert exc.value.status_code == 403
    assert len(session.calls) == 2
    assert sink == {"http_status": 403, "http_statuses": [403, 403], "attempts": 2}
    assert waits == [1.25]


def test_chain_automatically_falls_back_from_v3_to_indices(monkeypatch):
    monkeypatch.setattr(collector.sleep_time, "sleep", lambda _: None)
    payload = {
        "records": {
            "underlyingValue": 24100,
            "data": [{"strikePrice": 24100, "CE": {}, "PE": {}}],
        }
    }
    session = FakeSession([
        FakeResponse(403), FakeResponse(200, payload),
    ])
    sink = {"http_status": None, "attempts": 0}

    spot, rows = collector.fetch_chain(session, "07-Dec-2026", sink)

    assert spot == 24100
    assert len(rows) == 1
    assert len(session.calls) == 2
    assert session.calls[0][0].endswith("/api/option-chain-v3")
    assert session.calls[1][0].endswith("/api/option-chain-indices")
    assert sink == {"http_status": 200, "http_statuses": [403, 200], "attempts": 2}


def test_chain_fallback_error_reports_both_endpoints(monkeypatch):
    monkeypatch.setattr(collector.sleep_time, "sleep", lambda _: None)
    session = FakeSession([FakeResponse(404), FakeResponse(403)])
    with pytest.raises(RuntimeError, match="Both NSE option-chain endpoints failed"):
        collector.fetch_chain(session, "07-Dec-2026")


def test_nifty_post_close_slots_are_allowed_but_weekends_are_not():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    assert collector._within_market_hours(datetime(2026, 12, 7, 15, 31, tzinfo=ist))
    assert collector._within_market_hours(datetime(2026, 12, 7, 15, 46, tzinfo=ist))
    assert collector._within_market_hours(datetime(2026, 12, 7, 15, 50, tzinfo=ist))
    assert not collector._within_market_hours(datetime(2026, 12, 7, 15, 50, 1, tzinfo=ist))
    assert not collector._within_market_hours(datetime(2026, 12, 5, 15, 46, tzinfo=ist))


def test_nifty_telemetry_migration_persists_complete_http_status_history():
    from pathlib import Path
    migration = Path("migrations/20261205_nifty_collection_telemetry.sql").read_text()
    source = Path("scripts/collect_nifty_options.py").read_text()
    assert "http_status_history JSONB" in migration
    assert 'Jsonb(status_sink["http_statuses"])' in source
    assert "http_status_history=status_sink[\"http_statuses\"]" in source

def test_expiry_day_post_close_excludes_expiring_index_contract_but_keeps_next_expiry():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    values = ["11-Dec-2026", "17-Dec-2026", "24-Dec-2026"]

    before_cutoff = datetime(2026, 12, 11, 15, 20, tzinfo=ist)
    after_cutoff = datetime(2026, 12, 11, 15, 45, tzinfo=ist)

    assert collector.active_expiry_dates(values, before_cutoff) == [
        collector.parse_expiry("11-Dec-2026"),
        collector.parse_expiry("17-Dec-2026"),
        collector.parse_expiry("24-Dec-2026"),
    ]
    assert collector.active_expiry_dates(values, after_cutoff) == [
        collector.parse_expiry("17-Dec-2026"),
        collector.parse_expiry("24-Dec-2026"),
    ]

