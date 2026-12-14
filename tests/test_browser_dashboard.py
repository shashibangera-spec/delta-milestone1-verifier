import unittest
from datetime import date, datetime, timedelta, timezone
from uuid import UUID

import pytest
import certifi

from fastapi import HTTPException
from fastapi.security import HTTPBasicCredentials

from browser_dashboard.auction_context import build_prior_auction_context
from browser_dashboard.main import EXPECTED_HOST, EXPECTED_AIE_HOST, _calculate_v17_developing_profile, _calculate_subsession_value_progression, _calculate_nifty_intraday_value_progression, _connect, _discovery, _json, _session_rows, _validated_aie_database_url, _validated_aie_human_review_database_url, _validated_database_url, _make_aie_csrf_token, _validate_aie_csrf, require_dashboard_auth


def rows(*closes):
    start = datetime(2026, 11, 26, 0, 0, tzinfo=timezone.utc)
    return [
        {"candle_time": start + timedelta(minutes=30 * i), "close_value": close}
        for i, close in enumerate(closes)
    ]



def test_subsession_value_progression_starts_with_prior_overnight_and_compares_in_order():
    day = date(2026, 11, 28)
    start = datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)
    prior_start = start - timedelta(hours=4)
    candles = [
        {
            "candle_time": prior_start + timedelta(minutes=30 * i),
            "open_value": 10, "high_value": 100, "low_value": 0, "close_value": 90,
        }
        for i in range(8)
    ]
    candles.extend([
        {"candle_time": start, "open_value": 110, "high_value": 200, "low_value": 100, "close_value": 190},
        {"candle_time": start + timedelta(hours=8), "open_value": 210, "high_value": 300, "low_value": 200, "close_value": 290},
        {"candle_time": start + timedelta(hours=13, minutes=30), "open_value": 160, "high_value": 250, "low_value": 150, "close_value": 240},
        # This candle is not closed as of 14:15 UTC and must not enter the profile.
        {"candle_time": start + timedelta(hours=14), "open_value": 240, "high_value": 350, "low_value": 240, "close_value": 340},
    ])

    result = _calculate_subsession_value_progression(
        candles, day, start + timedelta(hours=14, minutes=15)
    )

    assert [row["candles"] for row in result] == [8, 1, 1, 1]
    assert [row["value_step"] for row in result] == [
        "INITIAL", "VALUE STEPPED UP", "VALUE STEPPED UP", "VALUE STEPPED DOWN"
    ]
    assert [row["sub_session"] for row in result] == [
        "Prior US Overnight (20:00–00:00 UTC / 01:30–05:30 IST)",
        "Asia (00:00–08:00 UTC / 05:30–13:30 IST)",
        "Europe (08:00–13:30 UTC / 13:30–19:00 IST)",
        "US Cash (13:30–00:00 UTC / 19:00–05:30 IST)",
    ]
    assert (result[0]["val"], result[0]["poc"], result[0]["vah"]) == (0, 25, 150)
    assert (result[1]["val"], result[1]["poc"], result[1]["vah"]) == (100, 125, 250)
    assert (result[2]["val"], result[2]["poc"], result[2]["vah"]) == (200, 225, 350)
    assert result[3]["open"] == 160
    assert result[3]["close"] == 240
    assert result[3]["candles"] == 1
def test_dashboard_discovery_starts_on_first_close_outside_value():
    assert _discovery(rows(60500), 60000, 59000) == "DISCOVERY_ABOVE"
    assert _discovery(rows(58000), 60000, 59000) == "DISCOVERY_BELOW"


def test_dashboard_discovery_terminates_after_two_strict_inside_closes():
    assert _discovery(rows(60500, 59500), 60000, 59000) == "DISCOVERY_ABOVE"
    assert _discovery(rows(60500, 59500, 59600), 60000, 59000) == "IN_VALUE"


def test_dashboard_discovery_opposite_boundary_breach_switches_state():
    assert _discovery(rows(60500, 58900), 60000, 59000) == "DISCOVERY_BELOW"


def test_dashboard_discovery_requires_contiguous_session_history():
    candles = rows(60500, 59500, 59600)
    candles[2]["candle_time"] += timedelta(minutes=30)
    assert _discovery(candles, 60000, 59000) == "UNKNOWN"


def test_dashboard_refuses_non_production_host_before_connecting(monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://amt_dashboard_ro:secret@ep-old-bar-aoau4qop.c-2.ap-southeast-1.aws.neon.tech/amt_research",
    )
    with pytest.raises(RuntimeError, match="approved amt_dashboard_ro"):
        _connect()


def test_dashboard_accepts_approved_neon_pooler_host(monkeypatch):
    url = (
        "postgresql://amt_dashboard_ro:secret@"
        "ep-morning-mountain-aopl02wv-pooler.c-2.ap-southeast-1.aws.neon.tech/"
        "amt_research"
    )
    monkeypatch.setenv("DATABASE_URL", url)
    assert _validated_database_url("DATABASE_URL", EXPECTED_HOST) == url


def test_dashboard_rejects_wrong_branch_host(monkeypatch):
    monkeypatch.setenv(
        "SOURCE_DATABASE_URL",
        "postgresql://amt_dashboard_ro:secret@ep-wrong-branch.c-2.ap-southeast-1.aws.neon.tech/amt_research",
    )
    with pytest.raises(RuntimeError, match="approved amt_dashboard_ro"):
        _validated_database_url(
            "SOURCE_DATABASE_URL",
            "ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech",
        )


def test_dashboard_requires_configured_basic_auth(monkeypatch):
    monkeypatch.delenv("DASHBOARD_USERNAME", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    with pytest.raises(HTTPException) as exc:
        require_dashboard_auth(HTTPBasicCredentials(username="user", password="pass"))
    assert exc.value.status_code == 503


def test_dashboard_basic_auth_accepts_only_matching_credentials(monkeypatch):
    monkeypatch.setenv("DASHBOARD_USERNAME", "observer")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "correct-horse-battery")
    assert require_dashboard_auth(
        HTTPBasicCredentials(username="observer", password="correct-horse-battery")
    ) == "observer"
    with pytest.raises(HTTPException) as exc:
        require_dashboard_auth(HTTPBasicCredentials(username="observer", password="wrong"))
    assert exc.value.status_code == 401


def test_dashboard_json_serializes_uuid_and_date_values():
    from uuid import UUID
    value = {
        "profile_id": UUID("12345678-1234-5678-1234-567812345678"),
        "session_date": date(2026, 11, 26),
    }
    assert _json(value) == {
        "profile_id": "12345678-1234-5678-1234-567812345678",
        "session_date": "2026-11-26",
    }


def test_prior_auction_classifies_close_migration_and_swing():
    profiles = [
        {"session_date": date(2026, 11, 25), "poc_lower": 100, "vah_upper": 110, "val_lower": 90},
        {"session_date": date(2026, 11, 26), "poc_lower": 102, "vah_upper": 112, "val_lower": 92},
    ]
    candles = [
        {"session_date": date(2026, 11, 25), "range": {"high": 115, "low": 85, "close": 105}},
        {"session_date": date(2026, 11, 26), "range": {"high": 120, "low": 95, "close": 114}},
    ]
    result = build_prior_auction_context(profiles, candles, [])
    assert result["close_location"] == "Above Value"
    assert result["value_migration"] == "Migrating Up"
    assert result["swing_structure"] == "HH/HL"


def test_prior_auction_marks_mixed_value_migration():
    profiles = [
        {"session_date": date(2026, 11, 25), "poc_lower": 100, "vah_upper": 110, "val_lower": 90},
        {"session_date": date(2026, 11, 26), "poc_lower": 102, "vah_upper": 109, "val_lower": 92},
    ]
    candles = [
        {"session_date": date(2026, 11, 25), "range": {"high": 115, "low": 85, "close": 105}},
        {"session_date": date(2026, 11, 26), "range": {"high": 116, "low": 86, "close": 100}},
    ]
    result = build_prior_auction_context(profiles, candles, [])
    assert result["value_migration"] == "Overlapping or Mixed"
    assert result["swing_structure"] == "HH/HL"


def test_subsession_ranges_and_extensions_are_descriptive():
    from datetime import datetime
    profiles = [
        {"session_date": date(2026, 11, 25), "poc_lower": 100, "vah_upper": 110, "val_lower": 90},
        {"session_date": date(2026, 11, 26), "poc_lower": 102, "vah_upper": 112, "val_lower": 92},
    ]
    candles = [
        {"session_date": date(2026, 11, 25), "range": {"high": 115, "low": 85, "close": 105}},
        {"session_date": date(2026, 11, 26), "range": {"high": 120, "low": 95, "close": 114}},
    ]
    current = [
        {"candle_time": datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc), "high_value": 121, "low_value": 100, "close_value": 118},
        {"candle_time": datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc), "high_value": 119, "low_value": 94, "close_value": 96},
    ]
    result = build_prior_auction_context(profiles, candles, current)
    assert result["subsessions"][0]["development"] == "Above prior range"
    assert result["subsessions"][1]["development"] == "Below prior range"
    assert result["informational_only"] is True


def test_dashboard_discovery_rows_are_scoped_to_current_utc_day():
    previous_day = [
        {"candle_time": datetime(2026, 11, 25, 23, 0, tzinfo=timezone.utc), "close_value": 60500},
        {"candle_time": datetime(2026, 11, 25, 23, 30, tzinfo=timezone.utc), "close_value": 60600},
    ]
    current_day = [
        {"candle_time": datetime(2026, 11, 26, 0, 0, tzinfo=timezone.utc), "close_value": 59500},
        {"candle_time": datetime(2026, 11, 26, 0, 30, tzinfo=timezone.utc), "close_value": 59600},
    ]
    selected = _session_rows(previous_day + current_day, date(2026, 11, 26))
    assert selected == current_day
    assert _discovery(selected, 60000, 59000) == "IN_VALUE"


def test_live_v17_developing_profile_uses_zero_anchored_inclusive_50_dollar_bins():
    start = datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc)
    candles = [{
        "candle_time": start,
        "low_value": 100,
        "high_value": 200,
    }]
    result = _calculate_v17_developing_profile(
        candles, start, start + timedelta(minutes=30)
    )
    assert result["status"] == "READY"
    assert result["progress"] == "1/48"
    assert result["method_version"] == "AMT_ENGINE_V1.7"
    assert result["dpoc_lower"] == 100
    assert result["dpoc_upper"] == 150
    assert result["dval"] == 100
    assert result["dvah"] == 250
    assert result["total_tpos"] == 3


def test_live_v17_developing_profile_withholds_values_after_a_candle_gap():
    start = datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc)
    candles = [
        {"candle_time": start, "low_value": 100, "high_value": 150},
        {"candle_time": start + timedelta(hours=1), "low_value": 100, "high_value": 150},
    ]
    result = _calculate_v17_developing_profile(
        candles, start, start + timedelta(hours=1, minutes=30)
    )
    assert result["status"] == "GAP_IN_COMPLETED_CANDLE_SEQUENCE"
    assert result["progress"] == "1/48"
    assert result["dvah"] is None
    assert result["dpoc_lower"] is None
    assert result["dval"] is None


def test_live_v17_developing_profile_excludes_unclosed_and_future_candles():
    start = datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc)
    candles = [
        {"candle_time": start, "low_value": 100, "high_value": 150},
        {"candle_time": start + timedelta(minutes=30), "low_value": 200, "high_value": 250},
    ]
    result = _calculate_v17_developing_profile(
        candles, start, start + timedelta(minutes=45)
    )
    assert result["status"] == "READY"
    assert result["progress"] == "1/48"
    assert result["dpoc_lower"] == 100
    assert result["dvah"] == 200


def test_live_v17_developing_profile_rejects_invalid_ohlc():
    start = datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc)
    candles = [{"candle_time": start, "low_value": 200, "high_value": 100}]
    result = _calculate_v17_developing_profile(
        candles, start, start + timedelta(minutes=30)
    )
    assert result["status"] == "INVALID_OHLC"
    assert result["progress"] == "0/48"
    assert result["dvah"] is None


def test_duplicate_amt_summary_cards_are_removed_and_value_ladder_remains():
    from browser_dashboard.main import HTML

    assert "AMT structure — latest complete V1.7 session" not in HTML
    assert "LIVE DEVELOPING VALUE · CURRENT SESSION" not in HTML
    for element_id in (
        'id="vah"', 'id="poc"', 'id="val"',
        'id="profile-meta"', 'id="developing-progress"',
        'id="dvah"', 'id="dpoc"', 'id="dval"', 'id="developing-meta"',
    ):
        assert element_id not in HTML

    assert 'id="btc-value-ladder-card"' in HTML
    assert "VALUE LADDER · PRIOR VS LIVE DEVELOPING" in HTML
    assert "renderValueLadder('btc',d.value_ladder)" in HTML


@pytest.mark.parametrize(
    "current_high,current_low,expected",
    [
        (121, 96, "HH / HL"),
        (119, 84, "LL / LH"),
        (121, 84, "HH / LL (Outside)"),
        (120, 95, "LH / HL (Inside)"),
    ],
)
def test_live_intraday_swing_compares_current_completed_range_to_prior_auction(
    current_high, current_low, expected
):
    profiles = [
        {"session_date": date(2026, 11, 25), "poc_lower": 100, "vah_upper": 110, "val_lower": 90},
        {"session_date": date(2026, 11, 26), "poc_lower": 102, "vah_upper": 112, "val_lower": 92},
    ]
    candles = [
        {"session_date": date(2026, 11, 25), "range": {"high": 115, "low": 85, "close": 105}},
        {"session_date": date(2026, 11, 26), "range": {"high": 120, "low": 95, "close": 114}},
    ]
    current = [{
        "candle_time": datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc),
        "high_value": current_high, "low_value": current_low, "close_value": 100,
    }]
    result = build_prior_auction_context(profiles, candles, current)
    swing = result["live_intraday_swing"]
    assert swing["label"] == expected
    assert swing["current_range"] == {"low": current_low, "high": current_high}
    assert swing["prior_range"] == {"low": 95, "high": 120}
    assert swing["completed_candles"] == 1


def test_live_intraday_swing_is_unavailable_without_current_completed_candles():
    profiles = [
        {"session_date": date(2026, 11, 25), "poc_lower": 100, "vah_upper": 110, "val_lower": 90},
        {"session_date": date(2026, 11, 26), "poc_lower": 102, "vah_upper": 112, "val_lower": 92},
    ]
    candles = [
        {"session_date": date(2026, 11, 25), "range": {"high": 115, "low": 85, "close": 105}},
        {"session_date": date(2026, 11, 26), "range": {"high": 120, "low": 95, "close": 114}},
    ]
    result = build_prior_auction_context(profiles, candles, [])
    assert result["live_intraday_swing"]["label"] == "Unavailable"
    assert result["live_intraday_swing"]["current_range"] is None


def test_dashboard_renders_live_intraday_swing_as_descriptive_visual_aid():
    from browser_dashboard.main import HTML
    assert "LIVE RANGE COMPARISON VS PRIOR AUCTION" in HTML
    assert "NOT CONFIRMED SWING STRUCTURE" in HTML
    assert "factual comparison of completed 30m candles" in HTML


def test_btc_prior_structure_status_has_dedicated_nifty_style_pill_renderer():
    from browser_dashboard.main import HTML

    assert 'id="btc-prior-structure-status"' in HTML
    assert 'id="nifty-prior-structure-status"' in HTML
    assert "setText('btc-prior-structure-status',statusText)" in HTML
    assert "btcStatusNode.className='sub structure-status '" in HTML
    assert "liveNode.innerHTML=" not in HTML


def test_v14_legacy_ledger_is_hidden_from_ui_but_historical_source_is_preserved():
    from browser_dashboard.main import HTML, load_overview
    assert "Playbook v1.4" not in HTML
    assert "SHADOW_V1_4" not in HTML
    assert 'id="trades"' not in HTML
    assert "playbook_v14_shadow_trades" in __import__("inspect").getsource(load_overview)


def test_playbook_v14_legacy_table_is_not_rendered():
    from browser_dashboard.main import HTML

    assert 'id="trades"' not in HTML
    assert "<th>OI class</th><th>Exit Time</th><th>Exit</th>" not in HTML
    assert "ARCHIVE · Playbook v1.4" not in HTML


def test_nifty_intraday_value_progression_uses_three_completed_bracket_windows():
    from zoneinfo import ZoneInfo
    from amt_engine.nifty_v17 import calculate_profile

    day = date(2026, 11, 27)
    ist = ZoneInfo("Asia/Kolkata")
    bars = []
    for bracket in range(1, 14):
        base = 25000 if bracket <= 4 else (25100 if bracket <= 9 else 24900)
        bars.append({
            "bracket": bracket,
            "start": (datetime.combine(day, datetime.min.time()) +
                      timedelta(minutes=15 + 30 * (bracket - 1))).isoformat(),
            "open": base, "high": base + 20, "low": base - 20, "close": base + 10,
        })

    result = _calculate_nifty_intraday_value_progression(
        bars, day, datetime(2026, 11, 27, 15, 30, tzinfo=ist), calculate_profile
    )

    assert [row["candles"] for row in result] == [4, 5, 4]
    assert [row["session"] for row in result] == [
        "Morning Open / IB (09:15–11:15 IST · Brackets 1–4)",
        "Midday Session (11:15–13:45 IST · Brackets 5–9)",
        "Afternoon Close (13:45–15:30 IST · Brackets 10–13)",
    ]
    assert result[0]["value_step"] == "INITIAL"
    assert result[1]["value_step"] == "VALUE STEPPED UP"
    assert result[2]["value_step"] == "VALUE STEPPED DOWN"
    assert result[0]["open"] == 25000
    assert result[2]["close"] == 24910


def test_nifty_intraday_value_progression_excludes_uncompleted_and_breaks_on_gaps():
    from zoneinfo import ZoneInfo
    from amt_engine.nifty_v17 import calculate_profile

    day = date(2026, 11, 27)
    ist = ZoneInfo("Asia/Kolkata")
    bars = [{
        "bracket": bracket, "open": 25000, "high": 25020,
        "low": 24980, "close": 25010,
    } for bracket in (1, 2, 4, 5, 6, 7, 8, 9)]
    result = _calculate_nifty_intraday_value_progression(
        bars, day, datetime(2026, 11, 27, 12, 0, tzinfo=ist), calculate_profile
    )
    assert result[0]["candles"] == 2
    assert result[1]["candles"] == 5
    assert result[1]["value_step"] == "UNAVAILABLE"
    assert result[2]["candles"] == 0


def test_overview_cache_is_per_endpoint_and_expires_after_60_seconds(monkeypatch):
    import browser_dashboard.main as dashboard

    dashboard._response_cache.clear()
    clock = {"now": 100.0}
    calls = {"btc": 0, "nifty": 0}
    monkeypatch.setattr(dashboard.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dashboard, "load_overview", lambda: calls.__setitem__("btc", calls["btc"] + 1) or {"source": "btc"})
    monkeypatch.setattr(dashboard, "load_nifty_overview", lambda: calls.__setitem__("nifty", calls["nifty"] + 1) or {"source": "nifty"})

    assert dashboard.overview("observer").body == b'{"source":"btc"}'
    assert dashboard.overview("observer").body == b'{"source":"btc"}'
    assert dashboard.nifty_overview("observer").body == b'{"source":"nifty"}'
    assert calls == {"btc": 1, "nifty": 1}

    clock["now"] = 159.9
    dashboard.overview("observer")
    dashboard.nifty_overview("observer")
    assert calls == {"btc": 1, "nifty": 1}

    clock["now"] = 160.0
    dashboard.overview("observer")
    dashboard.nifty_overview("observer")
    assert calls == {"btc": 2, "nifty": 2}
    dashboard._response_cache.clear()


def test_auction_intelligence_endpoint_uses_15_minute_cache_and_recomputes_live_freshness(monkeypatch):
    import json
    import browser_dashboard.main as dashboard

    dashboard._response_cache.clear()
    clock = {"now": 100.0}
    loader_calls = {"count": 0}
    freshness_calls = {"count": 0}
    monkeypatch.setattr(dashboard.time, "monotonic", lambda: clock["now"])

    def load_report():
        loader_calls["count"] += 1
        return {
            "status": "READY",
            "report": {"report_id": loader_calls["count"], "candle_close": "2026-12-14T08:00:00Z"},
            "disagreements": [],
        }

    def live_freshness(_close):
        freshness_calls["count"] += 1
        return {"status": "CURRENT", "age_minutes": freshness_calls["count"], "threshold_minutes": 45}

    monkeypatch.setattr(dashboard, "load_auction_intelligence_latest", load_report)
    monkeypatch.setattr(dashboard, "_aie_live_freshness", live_freshness)

    first = json.loads(dashboard.auction_intelligence_latest("observer").body)
    clock["now"] = 999.9  # 899.9s after insertion: still inside the 15-minute window.
    second = json.loads(dashboard.auction_intelligence_latest("observer").body)
    assert loader_calls["count"] == 1
    assert first["report"]["report_id"] == second["report"]["report_id"] == 1
    assert first["report"]["live_freshness"]["age_minutes"] == 1
    assert second["report"]["live_freshness"]["age_minutes"] == 2
    assert freshness_calls["count"] == 2

    clock["now"] = 1000.0  # Exact 900s boundary: cache expires.
    third = json.loads(dashboard.auction_intelligence_latest("observer").body)
    assert loader_calls["count"] == 2
    assert third["report"]["report_id"] == 2
    assert freshness_calls["count"] == 3
    dashboard._response_cache.clear()


def test_dashboard_refresh_is_manual_by_default_and_initial_load_still_runs():
    from browser_dashboard.main import HTML

    assert 'id="manual-refresh"' in HTML
    assert "manualRefreshButton.addEventListener('click'" in HTML
    assert "if(!document.hidden)refreshActiveMarket()" in HTML
    assert "function refreshActiveMarket()" in HTML
    assert "setInterval(refreshActiveMarket" not in HTML
    assert "const REFRESH_INTERVAL_MS=60000" not in HTML
    assert "let refreshTimer=null" not in HTML
    assert "startRefreshTimer()" not in HTML
    assert "document.addEventListener('visibilitychange'" not in HTML
    # This local interval only updates a displayed clock label; it never fetches.
    assert "setInterval(()=>{if(latestAieTimingReport)renderAieBarTiming(latestAieTimingReport);},30000)" in HTML
    assert "Manual refresh only; no automatic database polling." in HTML


def test_dashboard_manual_refresh_dispatches_selected_market_and_fetches_btc_dependencies_once():
    from browser_dashboard.main import HTML

    refresh_start = HTML.index("async function refresh(){")
    refresh_end = HTML.index("\n }", refresh_start) + 3
    btc_refresh = HTML[refresh_start:refresh_end]
    assert btc_refresh.count("fetch('/api/overview'") == 1
    assert btc_refresh.count("refreshAuctionIntelligence()") == 1
    assert btc_refresh.count("refreshOptionsOi()") == 1

    active_start = HTML.index("function refreshActiveMarket(){")
    active_end = HTML.index("\n}", active_start) + 2
    active = HTML[active_start:active_end]
    assert active.count("await refresh();") == 1
    assert active.count("await refreshXaut();") == 1
    assert active.count("await refreshNifty();") == 1
    assert "refreshAuctionIntelligence()" not in active

    select_start = HTML.index("function selectMarket(market){")
    select_end = HTML.index("\n}", select_start) + 2
    select_market = HTML[select_start:select_end]
    assert select_market.count("refreshActiveMarket()") == 1
    assert "if(market==='btc')refreshAuctionIntelligence()" not in select_market

    assert "await refreshXautOptions();" in HTML
    assert "await refreshNiftyOptionsSafe();" in HTML


def test_atr20_uses_completed_candles_and_standard_true_range_with_cmp_percent():
    from browser_dashboard.main import _calculate_atr20

    start = datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc)
    candles = []
    for index in range(20):
        candles.append({
            "candle_time": start + timedelta(minutes=30 * index),
            "high_value": 110,
            "low_value": 90,
            "close_value": 100,
        })
    # This unfinished candle has an intentionally extreme range and must be ignored.
    candles.append({
        "candle_time": start + timedelta(minutes=30 * 20),
        "high_value": 1000,
        "low_value": 0,
        "close_value": 100,
    })
    result = _calculate_atr20(
        candles, 6000, 30,
        start + timedelta(minutes=30 * 20, seconds=1),
    )
    assert result == {"points": 20.0, "percent": pytest.approx(20 / 6000 * 100)}


def test_atr20_true_range_includes_previous_close_gap_and_requires_twenty_completed_bars():
    from browser_dashboard.main import _calculate_atr20

    start = datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc)
    candles = [{
        "candle_time": start + timedelta(minutes=30 * index),
        "high": 105,
        "low": 95,
        "close": 100 if index == 0 else 80,
    } for index in range(19)]
    assert _calculate_atr20(candles, 1000, 30, start + timedelta(hours=10)) is None
    candles.append({
        "candle_time": start + timedelta(minutes=30 * 19),
        "high": 105,
        "low": 95,
        "close": 80,
    })
    result = _calculate_atr20(candles, 1000, 30, start + timedelta(hours=10))
    # First TR is 10, second is 10, and later bars include the 25-point gap from 80.
    assert result["points"] == pytest.approx((10 + 10 + 18 * 25) / 20)
    assert result["percent"] == pytest.approx(result["points"] / 1000 * 100)


def test_value_ladder_renders_atr20_fourth_card_for_all_three_assets():
    from browser_dashboard.main import HTML

    assert ".ladder-metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr))" in HTML
    assert ".ladder-metrics{grid-template-columns:repeat(2,minmax(0,1fr))" in HTML
    assert "const atr=model.atr20" in HTML
    assert "metric('Nearest Level Below',model.nearest_below,'below')+" in HTML
    assert '<small>ATR (20)</small>' in HTML
    assert "ladderNumber(atr.points)+' pts'" in HTML
    assert "ladderNumber(atr.percent)+'% of CMP'" in HTML
    for prefix in ("btc", "nifty", "xaut"):
        assert f"renderValueLadder('{prefix}',d.value_ladder)" in HTML


def test_value_ladder_nearest_levels_and_distance_percent_math_for_btcusd():
    from browser_dashboard.main import _build_value_ladder_model

    model = _build_value_ladder_model(
        "BTCUSD", 87420,
        {"vah": 87650, "poc": 87300, "val": 87100},
        {"vah": 87550, "poc": 87350, "val": 87200},
        3,
    )
    assert model["nearest_above"] == {
        "level": 87550.0, "points": 130.0, "percent": pytest.approx(130 / 87420 * 100)
    }
    assert model["nearest_below"] == {
        "level": 87350.0, "points": -70.0, "percent": pytest.approx(70 / 87420 * 100)
    }
    assert model["playbook_boundaries"] is True


def test_value_ladder_nifty_is_descriptive_and_has_no_playbook_boundary():
    from browser_dashboard.main import _build_value_ladder_model

    model = _build_value_ladder_model(
        "NIFTY 50 SPOT", 26180.5,
        {"vah": 26250, "poc": 26150, "val": 26050},
        {"vah": 26220, "poc": 26170, "val": 26100},
        4,
    )
    assert model["nearest_above"]["level"] == 26220
    assert model["nearest_above"]["points"] == 39.5
    assert model["nearest_above"]["percent"] == pytest.approx(39.5 / 26180.5 * 100)
    assert model["nearest_below"]["level"] == 26170
    assert model["nearest_below"]["points"] == -10.5
    assert model["playbook_boundaries"] is False


def test_value_ladder_label_stagger_uses_desktop_and_mobile_minimum_gaps():
    from browser_dashboard.main import _build_value_ladder_model

    model = _build_value_ladder_model(
        "BTCUSD", 60000,
        {"vah": 61950, "poc": 61000, "val": 60500},
        {"vah": 60050, "poc": 59875, "val": 59550},
        2, plot_height=320, min_label_gap=24,
    )
    for lane in ("prior", "developing"):
        lane_levels = sorted(
            [item for item in model["levels"] if item["lane"] == lane and item["y"] is not None],
            key=lambda item: item["label_y"],
        )
        assert all(
            right["label_y"] - left["label_y"] >= 38 - 1e-9
            for left, right in zip(lane_levels, lane_levels[1:])
        )
        mobile_levels = sorted(lane_levels, key=lambda item: item["label_y_mobile"])
        assert all(
            right["label_y_mobile"] - left["label_y_mobile"] >= 32 - 1e-9
            for left, right in zip(mobile_levels, mobile_levels[1:])
        )
    # Actual price coordinates remain independent of both presentation staggers.
    assert len({round(item["y"], 6) for item in model["levels"] if item["value"] is not None}) > 1
    developing = [item for item in model["levels"] if item["lane"] == "developing"]
    assert [item["value"] for item in sorted(developing, key=lambda x: -x["value"])] == [60050, 59875, 59550]


def test_value_ladder_expands_svg_height_when_label_stack_exceeds_available_space():
    from browser_dashboard.main import _build_value_ladder_model

    model = _build_value_ladder_model(
        "BTCUSD", 60000,
        {"vah": 61950, "poc": 61000, "val": 60500},
        {"vah": 60050, "poc": 59875, "val": 59550},
        2, plot_height=100,
    )
    assert model["plot_height"] > 100
    assert model["plot_height"] >= 34 + 24 + (3 - 1) * 38
    for lane in ("prior", "developing"):
        lane_levels = sorted(
            [item for item in model["levels"] if item["lane"] == lane and item["y"] is not None],
            key=lambda item: item["label_y"],
        )
        assert all(
            right["label_y"] - left["label_y"] >= 38 - 1e-9
            for left, right in zip(lane_levels, lane_levels[1:])
        )


def test_value_ladder_zero_completed_candles_returns_na_for_all_developing_levels():
    from browser_dashboard.main import _build_value_ladder_model

    model = _build_value_ladder_model(
        "NIFTY 50 SPOT", 25000,
        {"vah": 25100, "poc": 25000, "val": 24900},
        {"vah": 25120, "poc": 25020, "val": 24920},
        0,
    )
    assert model["candle_count"] == 0
    assert [item["value"] for item in model["levels"] if item["lane"] == "developing"] == [None, None, None]


def test_value_ladder_rendering_is_wired_for_btcusd_and_nifty_responsive_layout():
    from browser_dashboard.main import HTML

    assert 'id="btc-value-ladder-card"' in HTML
    assert 'id="nifty-value-ladder-card"' in HTML
    assert "renderValueLadder('btc',d.value_ladder)" in HTML
    assert "renderValueLadder('nifty',d.value_ladder)" in HTML
    assert "@media(max-width:767px)" in HTML
    assert "LIVE CMP" in HTML
    assert "PRICE AXIS" in HTML
    assert 'class="leader"' in HTML
    assert "window.matchMedia" in HTML
    assert "width=mobile?360:1000" in HTML
    assert "baseHeight=Math.max(320,Number(model.plot_height)||320)" in HTML
    assert "height=Math.max(baseHeight,Math.round((plot.clientHeight||baseHeight)*width/(plot.clientWidth||width)))" in HTML
    assert "mobile?item.label_y_mobile:item.label_y" in HTML
    assert "Nearest Level Above" in HTML
    assert "Nearest Level Below" in HTML
    assert "No NIFTY Playbook trigger" in HTML


def test_value_ladder_level_labels_prices_and_live_cmp_use_readable_typography():
    from browser_dashboard.main import HTML

    # Both BTCUSD and NIFTY use the shared renderer and these shared SVG styles.
    assert ".ladder-svg .level-label{fill:var(--text);font-size:14px;font-weight:700}" in HTML
    assert (
        ".ladder-svg .level-price{fill:var(--text);font-family:ui-monospace,monospace;"
        "font-size:16px;font-weight:700}"
    ) in HTML
    assert ".ladder-svg .cmp-text{fill:#d8fff0;font-size:15px;font-weight:800}" in HTML
    assert ".ladder-svg .level-label{font-size:13px}" in HTML
    assert ".ladder-svg .level-price{font-size:15px}" in HTML
    assert ".ladder-svg .cmp-text{font-size:15px}" in HTML
    assert "renderValueLadder('btc',d.value_ladder)" in HTML
    assert "renderValueLadder('nifty',d.value_ladder)" in HTML


def test_value_ladder_renderer_explicitly_prints_missing_prior_and_developing_levels_as_na():
    from browser_dashboard.main import HTML

    assert "const missing=model.levels.filter" in HTML
    assert "text-anchor=\"'+anchor+'\">N/A</text>" in HTML
    assert "(mobile?'PRIOR':'PRIOR VALUE')" in HTML
    assert "(mobile?'PRICE AXIS':'SHARED PRICE AXIS')" in HTML
    assert "(mobile?'LIVE DEV':'LIVE DEVELOPING VALUE')" in HTML

def test_options_session_open_anchor_is_limited_to_first_30m():
    import inspect
    from browser_dashboard import main

    source = inspect.getsource(main.load_options_oi_context)
    assert "date_trunc('day', latest.ts) + interval '30 minutes'" in source


def test_significant_strike_oi_badges_use_30m_and_ignore_minor_changes():
    from browser_dashboard.main import _build_significant_strike_oi_changes

    rows, _ = _sample_front_expiry_option_rows()
    current = [
        dict(row, oi_btc=(76.7 if row["product_id"] == 1 else
                          50.0 if row["product_id"] == 2 else row["oi_btc"]))
        for row in rows
    ]
    baseline_30m = [
        dict(row, oi_btc=(10.0 if row["product_id"] == 1 else
                          91.1 if row["product_id"] == 2 else row["oi_btc"]))
        for row in rows
    ]
    baseline_session = [dict(row, oi_btc=0.0) for row in rows]

    result = _build_significant_strike_oi_changes(
        current, {"30m": baseline_30m, "session_open": baseline_session}
    )

    assert result["baseline"] == "~30m"
    assert {(item["contract_type"], item["strike_price"], round(item["change_btc"], 1))
            for item in result["changes"]} == {
                ("call_options", 90000.0, 66.7),
                ("put_options", 90000.0, -41.1),
            }


def test_significant_strike_oi_retains_valid_30m_baseline_when_changes_are_below_threshold():
    from browser_dashboard.main import _build_significant_strike_oi_changes

    rows, _ = _sample_front_expiry_option_rows()
    baseline_30m = [dict(row, oi_btc=max(0.0, row["oi_btc"] - 0.5)) for row in rows]
    baseline_session = [
        dict(row, oi_btc=(0.0 if row["product_id"] == 3 else row["oi_btc"]))
        for row in rows
    ]

    result = _build_significant_strike_oi_changes(
        rows, {"30m": baseline_30m, "session_open": baseline_session}
    )

    assert result["baseline"] == "~30m"
    assert result["baseline_interval"] == "~30m"
    assert result["paired_contract_count"] == len(rows)
    assert result["changes"] == []
    assert result["no_significant_change"] is True


def test_open_interest_chart_places_only_significant_change_pills_at_bar_tips():
    from browser_dashboard.main import _render_open_interest_by_strike_chart

    context = {
        "status": "READY", "spot_price": 100000,
        "strikes": [
            {"strike_price": 110000, "call_oi_btc": 80, "put_oi_btc": 5},
            {"strike_price": 100000, "call_oi_btc": 20, "put_oi_btc": 20},
            {"strike_price": 90000, "call_oi_btc": 10, "put_oi_btc": 60},
        ],
    }
    svg = _render_open_interest_by_strike_chart(context, [
        {"contract_type": "call_options", "strike_price": 110000, "change_btc": 66.7},
        {"contract_type": "put_options", "strike_price": 90000, "change_btc": -41.1},
    ], "~30m")

    assert '+66.7 BTC' in svg
    assert '-41.1 BTC' in svg
    assert 'oi-change-pill call' in svg
    assert 'oi-change-pill put' in svg
    assert 'SIGNIFICANT Δ OI BADGES · ≥1.0 BTC VS ~30m BASELINE' in svg
    assert svg.count('oi-change-pill') == 2  # one pill for each qualifying side/strike


def test_strike_oi_changes_are_displayed_only_as_chart_bar_tip_badges():
    from browser_dashboard.main import HTML

    assert 'id="options-oi-strike-chart"' in HTML
    assert 'Badges show |Δ OI| ≥1.0 BTC vs ' in HTML
    assert 'STRIKE OI CHANGES VS ~30M BASELINE' not in HTML
    assert 'options-oi-events' not in HTML
    assert 'tableEvents' not in HTML
    assert 'materialEvents' not in HTML


def test_btc_prior_us_overnight_uses_previous_utc_date_candles():
    from browser_dashboard.main import _calculate_subsession_value_progression

    session_date = date(2026, 11, 29)
    rows = [
        {
            "candle_time": datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)
                + timedelta(minutes=30 * index),
            "open_value": 90000 + index,
            "high_value": 90100 + index,
            "low_value": 89900 + index,
            "close_value": 90050 + index,
        }
        for index in range(8)
    ]
    now = datetime(2026, 11, 29, 6, 0, tzinfo=timezone.utc)

    result = _calculate_subsession_value_progression(rows, session_date, now)

    overnight = result[0]
    assert overnight["sub_session"] == "Prior US Overnight (20:00–00:00 UTC / 01:30–05:30 IST)"
    assert overnight["candles"] == 8
    assert overnight["open"] == 90000
    assert overnight["close"] == 90057


def test_subsession_summary_cards_are_removed_and_value_progression_table_remains():
    from browser_dashboard.main import HTML

    assert "Sub-Session Development · UTC" not in HTML
    assert 'id="subsessions"' not in HTML
    assert "Asia · 00:00–08:00" not in HTML
    assert "Europe · 08:00–13:30" not in HTML
    assert "US · 13:30–00:00" not in HTML
    assert "getElementById('subsessions')" not in HTML
    assert "SUB-SESSION VALUE PROGRESSION (UTC / IST)" in HTML
    assert 'id="subsession-value-progression"' in HTML
    for column in ("Open", "High", "Low", "Close", "VAL", "POC", "VAH", "Value Step"):
        assert f"<th>{column}</th>" in HTML


def test_load_overview_passes_unfiltered_price_history_to_subsession_calculator():
    import inspect
    from browser_dashboard import main
    source = inspect.getsource(main.load_overview)
    assert "btc_progression = _calculate_subsession_value_progression(" in source
    assert "latest_price_rows, session_start.date(), now" in source


def _sample_front_expiry_option_rows():
    expiry = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    snapshot = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
    specs = [
        (90000, "call_options", 10, 0.001, 0.50),
        (90000, "put_options", 50, 0.002, 0.60),
        (100000, "call_options", 20, 0.002, 0.55),
        (100000, "put_options", 20, 0.003, 0.58),
        (110000, "call_options", 40, 0.004, 0.52),
        (110000, "put_options", 5, 0.001, 0.65),
    ]
    rows = [{
        "product_id": index, "snapshot_ts": snapshot, "expiry_ts": expiry,
        "expiry_date": date(2026, 11, 29), "strike_price": strike,
        "contract_type": kind, "oi_btc": oi, "gamma": gamma, "mark_iv": mark_iv,
    } for index, (strike, kind, oi, gamma, mark_iv) in enumerate(specs, start=1)]
    return rows, snapshot


def test_options_front_expiry_max_pain_uses_nonnegative_intrinsic_payout():
    from browser_dashboard.main import _build_options_strike_context

    rows, snapshot = _sample_front_expiry_option_rows()
    context = _build_options_strike_context(rows, 100000, snapshot)

    assert context["status"] == "READY"
    assert context["expiry_code"] == "291126"
    assert context["max_pain"] == 100000


def test_options_front_expiry_call_and_put_gex_walls_use_gamma_oi_and_spot_squared():
    from browser_dashboard.main import _build_options_strike_context

    rows, snapshot = _sample_front_expiry_option_rows()
    context = _build_options_strike_context(rows, 100000, snapshot)

    assert context["call_gex_wall"] == 110000
    assert context["put_gex_wall"] == 90000


def test_options_front_expiry_iv_skew_is_unavailable_without_bracketed_25_delta():
    from browser_dashboard.main import _build_options_strike_context

    rows, snapshot = _sample_front_expiry_option_rows()
    rows.extend([
        dict(rows[0], product_id=20, strike_price=80000, mark_iv=4.0),
        dict(rows[1], product_id=21, strike_price=120000, mark_iv=0.01),
    ])
    context = _build_options_strike_context(rows, 100000, snapshot)

    assert context["iv_skew"] is None
    assert context["iv_skew_method"] == "UNAVAILABLE"
    assert context["iv_skew_label"] == "IV Skew Unavailable"


def test_options_iv_skew_fallback_is_unavailable_when_an_otm_side_is_missing():
    from browser_dashboard.main import _build_options_strike_context

    rows, snapshot = _sample_front_expiry_option_rows()
    rows = [row for row in rows if not (
        row["contract_type"] == "put_options" and row["strike_price"] < 100000
    )]
    context = _build_options_strike_context(rows, 100000, snapshot)

    assert context["iv_skew"] is None
    assert context["iv_skew_method"] == "UNAVAILABLE"
    assert context["iv_skew_label"] == "IV Skew Unavailable"


def test_options_iv_skew_interpolates_absolute_25_delta_and_reports_vol_points():
    from browser_dashboard.main import _build_options_strike_context

    rows, snapshot = _sample_front_expiry_option_rows()
    rows = [
        dict(row, delta=delta, mark_iv=iv)
        for row, delta, iv in zip(rows, (0.20, -0.20, 0.30, -0.30, 0.40, -0.40),
                                  (0.20, 0.30, 0.30, 0.40, 0.40, 0.70))
    ]
    context = _build_options_strike_context(rows, 100000, snapshot)

    assert context["iv_skew"] == pytest.approx(-10.0)
    assert context["iv_skew_method"] == "25_DELTA"
    assert context["iv_skew_label"] == "25Δ Put IV Premium"


def test_options_iv_skew_does_not_extrapolate_or_fall_back_when_25_delta_is_not_bracketed():
    from browser_dashboard.main import _build_options_strike_context

    rows, snapshot = _sample_front_expiry_option_rows()
    rows.extend([
        dict(rows[0], product_id=20, strike_price=80000, mark_iv=4.0, delta=0.05),
        dict(rows[1], product_id=21, strike_price=120000, mark_iv=0.01, delta=-0.05),
    ])
    context = _build_options_strike_context(rows, 100000, snapshot)

    assert context["iv_skew"] is None
    assert context["iv_skew_method"] == "UNAVAILABLE"
    assert context["iv_skew_label"] == "IV Skew Unavailable"


def test_options_iv_skew_label_handles_call_premium_and_neutral():
    from browser_dashboard.main import _build_options_strike_context

    rows, snapshot = _sample_front_expiry_option_rows()
    positive = [
        dict(row, delta=(0.20 if row["contract_type"] == "call_options" else -0.20),
             mark_iv=(0.8 if row["contract_type"] == "call_options" else 0.4))
        for row in rows
    ]
    positive = [
        dict(row, delta=(0.20 if row["contract_type"] == "call_options" else -0.30))
        for row in positive
    ]
    # Add a second delta point on each side to bracket 25Δ.
    positive.extend([
        dict(positive[0], product_id=30, delta=0.30),
        dict(positive[1], product_id=31, delta=-0.20),
    ])
    positive_context = _build_options_strike_context(positive, 100000, snapshot)
    assert positive_context["iv_skew"] == pytest.approx(40.0)
    assert positive_context["iv_skew_label"] == "25Δ Call IV Premium"

    neutral = [
        dict(row, delta=(0.20 if row["contract_type"] == "call_options" else -0.30), mark_iv=0.6)
        for row in rows
    ]
    neutral.extend([
        dict(neutral[0], product_id=32, delta=0.30),
        dict(neutral[1], product_id=33, delta=-0.20),
    ])
    neutral_context = _build_options_strike_context(neutral, 100000, snapshot)
    assert neutral_context["iv_skew"] == pytest.approx(0.0)
    assert neutral_context["iv_skew_label"] == "Neutral 25Δ Skew"


def test_options_context_returns_clean_na_when_no_active_expiry_is_available():
    from browser_dashboard.main import _build_options_strike_context

    rows, snapshot = _sample_front_expiry_option_rows()
    expired = [dict(row, expiry_ts=snapshot - timedelta(minutes=1)) for row in rows]
    context = _build_options_strike_context(expired, 100000, snapshot)

    assert context["status"] == "UNAVAILABLE"
    assert context["max_pain"] is None
    assert context["local_pcr"] is None
    assert context["strikes"] == []


def test_open_interest_by_strike_horizontal_chart_renders_sorted_bars_and_exact_cmp():
    from browser_dashboard.main import _build_options_strike_context, _render_open_interest_by_strike_chart

    rows, snapshot = _sample_front_expiry_option_rows()
    context = _build_options_strike_context(rows, 97500, snapshot)
    chart = _render_open_interest_by_strike_chart(context)

    assert 'class="oi-chart-svg"' in chart
    assert 'class="oi-call-bar"' in chart
    assert 'class="oi-put-bar"' in chart
    assert 'class="oi-cmp-line"' in chart
    assert 'CMP $97,500' in chart
    assert chart.index('110,000') < chart.index('100,000') < chart.index('90,000')


def test_btc_and_nifty_options_oi_use_side_summary_cards_without_expiry_table():
    from browser_dashboard.main import HTML

    assert 'id="options-oi-kpis"' in HTML
    assert 'id="options-oi-strike-chart"' in HTML
    assert 'id="btc-oi-expiry-layout"' in HTML
    assert 'id="btc-front-expiry-summary"' in HTML
    assert 'id="btc-next-expiry-summary"' in HTML
    assert 'id="nifty-oi-expiry-layout"' in HTML
    assert 'id="nifty-front-expiry-summary"' in HTML
    assert 'id="nifty-next-expiry-summary"' in HTML
    assert 'id="options-oi-expiries"' not in HTML
    assert 'options-oi-expiries' not in HTML
    assert 'data.strike_chart_svg' in HTML
    assert 'Call OI (green) and Put OI (red)' in HTML
    assert "renderBtcExpiry('btc-front-expiry-summary','Active Expiry',expiryRows[0])" in HTML
    assert "renderBtcExpiry('btc-next-expiry-summary','Next Expiry',expiryRows[1])" in HTML
    assert "renderNiftyExpirySummaries(d,m)" in HTML
    assert "const next=data.next_expiry" in HTML
    assert "next.total_call_oi" in HTML and "next.largest_put_oi" in HTML
    assert "Next-expiry summary unavailable in this snapshot." in HTML
    assert "fetch('/api/nifty-options-oi'" in HTML
    assert "/api/nifty-options-oi" in __import__("browser_dashboard.main", fromlist=["app"]).app.openapi()["paths"]


def test_nifty_next_expiry_summary_uses_second_active_expiry_and_all_required_fields():
    from browser_dashboard.main import _build_nifty_next_expiry_summary

    snapshot = datetime(2026, 11, 30, 4, 0, tzinfo=timezone.utc)
    rows = [
        {"expiry_ts": snapshot + timedelta(days=1), "expiry_date": date(2026, 12, 1),
         "strike_price": 26000, "option_type": "CE", "open_interest": 100},
        {"expiry_ts": snapshot + timedelta(days=1), "expiry_date": date(2026, 12, 1),
         "strike_price": 26000, "option_type": "PE", "open_interest": 200},
        {"expiry_ts": snapshot + timedelta(days=8), "expiry_date": date(2026, 12, 8),
         "strike_price": 25800, "option_type": "CE", "open_interest": 700},
        {"expiry_ts": snapshot + timedelta(days=8), "expiry_date": date(2026, 12, 8),
         "strike_price": 25900, "option_type": "CE", "open_interest": 900},
        {"expiry_ts": snapshot + timedelta(days=8), "expiry_date": date(2026, 12, 8),
         "strike_price": 25700, "option_type": "PE", "open_interest": 1200},
        {"expiry_ts": snapshot + timedelta(days=8), "expiry_date": date(2026, 12, 8),
         "strike_price": 25600, "option_type": "PE", "open_interest": 600},
        {"expiry_ts": snapshot, "expiry_date": date(2026, 11, 30),
         "strike_price": 25000, "option_type": "CE", "open_interest": 9999},
    ]
    result = _build_nifty_next_expiry_summary(rows, snapshot)
    assert result == {
        "expiry_date": date(2026, 12, 8), "total_call_oi": 1600.0,
        "total_put_oi": 1800.0, "pcr": pytest.approx(1.125),
        "largest_call_strike": 25900.0, "largest_call_oi": 900.0,
        "largest_put_strike": 25700.0, "largest_put_oi": 1200.0,
    }
    assert _build_nifty_next_expiry_summary(rows[:2], snapshot) is None


def test_nifty_dashboard_removes_duplicate_change_table_and_value_cards():
    from browser_dashboard.main import HTML

    assert 'id="nifty-options-changes"' not in HTML
    assert "Change in OI (lots)" not in HTML
    assert "Prior Completed Session · VAH / POC / VAL" not in HTML
    assert "Live Developing Value ·" not in HTML
    assert "nifty-vah" not in HTML and "nifty-dvah" not in HTML
    assert "Math.abs(Number(item.value)-Number(model.cmp))<=15" in HTML
    assert "labelY=Math.max(top+18,Math.min(bottom-18,cmpAnchorY+offset))" in HTML


def test_nifty_change_badges_are_rendered_at_chart_bar_tips_from_30m_ce_pe_deltas():
    from browser_dashboard.main import HTML

    assert "changeMap=new Map(changes.filter(x=>x.baseline===baseline" in HTML
    assert "Math.abs(Number(x.change_in_oi)||0)>=5000" in HTML
    assert "for(const side of ['CE','PE'])" in HTML
    assert "oi-change-pill '+pillClass" in HTML
    assert "n(delta)+' lots'" in HTML
    assert "nifty-options-changes" not in HTML


def test_expiry_summary_cards_show_all_six_required_fields():
    from browser_dashboard.main import HTML

    for label in (
        "Active Expiry", "Next Expiry", "Call OI", "Put OI", "Put / Call",
        "Largest Call OI", "Largest Put OI",
    ):
        assert label in HTML
    assert "expirySummaryHtml(title,expiry,callOi,putOi,ratio,callWall,putWall" in HTML


def test_expiry_summary_layout_uses_three_columns_at_1024px_and_stacks_below():
    from browser_dashboard.main import HTML

    assert ".oi-expiry-layout{display:grid;grid-template-columns:minmax(150px,1fr) minmax(0,2.4fr) minmax(150px,1fr)" in HTML
    assert "@media(max-width:1023px){.oi-expiry-layout{grid-template-columns:minmax(0,1fr)}" in HTML


def test_options_gex_walls_are_na_when_gamma_is_missing():
    from browser_dashboard.main import _build_options_strike_context

    rows, snapshot = _sample_front_expiry_option_rows()
    without_gamma = [dict(row, gamma=None) for row in rows]
    context = _build_options_strike_context(without_gamma, 100000, snapshot)

    assert context["call_gex_wall"] is None
    assert context["put_gex_wall"] is None


def test_options_front_expiry_excludes_expiry_at_snapshot_timestamp():
    from browser_dashboard.main import _build_options_strike_context

    rows, snapshot = _sample_front_expiry_option_rows()
    settled = [dict(row, expiry_ts=snapshot) for row in rows]
    next_expiry = [
        dict(row, product_id=row["product_id"] + 100,
             expiry_ts=snapshot + timedelta(days=1),
             expiry_date=date(2026, 11, 30))
        for row in rows
    ]
    context = _build_options_strike_context(settled + next_expiry, 100000, snapshot)

    assert context["status"] == "READY"
    assert context["expiry_code"] == "301126"
    assert [row["strike_price"] for row in context["strikes"]] == [110000, 100000, 90000]


def test_options_context_selects_nearest_active_expiry_only():
    from browser_dashboard.main import _build_options_strike_context

    rows, snapshot = _sample_front_expiry_option_rows()
    farther = [dict(row, product_id=row["product_id"] + 100,
                    expiry_ts=row["expiry_ts"] + timedelta(days=7),
                    expiry_date=date(2026, 12, 6), strike_price=row["strike_price"] + 1000)
               for row in rows]
    context = _build_options_strike_context(rows + farther, 100000, snapshot)

    assert context["expiry_code"] == "291126"
    assert [row["strike_price"] for row in context["strikes"]] == [110000, 100000, 90000]





def test_xaut_value_step_matches_btc_and_nifty_classification():
    from browser_dashboard.main import _xaut_value_step

    previous = {"val": 100, "poc": 125, "vah": 150}
    assert _xaut_value_step({"val": 110, "poc": 135, "vah": 160}, previous) == "VALUE STEPPED UP"
    assert _xaut_value_step({"val": 90, "poc": 115, "vah": 140}, previous) == "VALUE STEPPED DOWN"
    assert _xaut_value_step({"val": 100, "poc": 130, "vah": 160}, previous) == "OVERLAPPING / INSIDE"
    assert _xaut_value_step({"val": 100, "poc": 125, "vah": 150}, None) == "INITIAL"
    assert _xaut_value_step({"val": None, "poc": None, "vah": None}, previous) == "INITIAL"


def test_xaut_subsession_progression_has_value_step_column_and_badges():
    from browser_dashboard.main import HTML

    start = HTML.index('<section class="panel section"><h2>SUB-SESSION VALUE PROGRESSION</h2>')
    end = HTML.index("</section>", start)
    table = HTML[start:end]
    assert "<th>VAH</th><th>Value Step</th>" in table
    assert 'id="xaut-subsession-progression"' in table
    assert 'colspan="10"' in table
    assert "escHtml(s.value_step)" in HTML
    assert 'colspan="10">No completed XAUT candles available' in HTML


def test_xaut_largest_oi_is_calculated_from_each_expirys_aggregated_strikes():
    from browser_dashboard.main import _xaut_largest_oi

    strikes = {
        100000: {"call_oi": 12.5, "put_oi": 3.0},
        99000: {"call_oi": 12.5, "put_oi": 18.25},
        101000: {"call_oi": 8.0, "put_oi": 18.25},
    }

    # Equal OI uses the lower strike as a stable, deterministic tie-break.
    assert _xaut_largest_oi(strikes, "call") == (99000.0, 12.5)
    assert _xaut_largest_oi(strikes, "put") == (99000.0, 18.25)
    assert _xaut_largest_oi({100000: {"call_oi": 0}}, "call") == (None, None)


def test_xaut_expiry_cards_match_btc_and_nifty_five_row_summary():
    from browser_dashboard.main import HTML

    start = HTML.index("function xautExpirySummary(title,row,spot){")
    end = HTML.index("async function refreshXautOptions(){", start)
    renderer = HTML[start:end]

    for label in ("Call OI", "Put OI", "Put / Call", "Largest Call OI", "Largest Put OI"):
        assert "<dt>" + label + "</dt>" in renderer
    assert "largest(row.largest_call_strike,row.largest_call_oi)" in renderer
    assert "largest(row.largest_put_strike,row.largest_put_oi)" in renderer
    assert "Call GEX Wall" not in renderer
    assert "Put GEX Wall" not in renderer



def test_btc_and_xaut_expiry_cards_append_live_usd_notional_but_nifty_is_unchanged():
    from browser_dashboard.main import HTML

    btc_start = HTML.index("function expirySummaryHtml(")
    btc_end = HTML.index("function renderNiftyExpirySummaries", btc_start)
    btc_renderer = HTML[btc_start:btc_end]
    assert "Number(oi)*Number(spot)*notionalMultiplier" in btc_renderer
    assert "oiValue(callOi)" in btc_renderer and "oiValue(putOi)" in btc_renderer
    assert "oiValue(v.oi_btc)" in btc_renderer
    assert "p.put_call_ratio,c,q,!row,data.spot_price" in HTML

    nifty_start = HTML.index("function renderNiftyExpirySummaries")
    nifty_end = HTML.index("function ", nifty_start + 10)
    nifty_renderer = HTML[nifty_start:nifty_end]
    assert "expirySummaryHtml('Active Expiry',data.expiry_date,calls,puts,metrics.local_pcr" in nifty_renderer
    assert "data.spot_price" not in nifty_renderer

    xaut_start = HTML.index("function xautExpirySummary(title,row,spot){")
    xaut_end = HTML.index("async function refreshXautOptions()", xaut_start)
    xaut_renderer = HTML[xaut_start:xaut_end]
    assert "Number(oi)*1000*Number(spot)" in xaut_renderer
    assert "oiValue(row.call_oi)" in xaut_renderer and "oiValue(row.put_oi)" in xaut_renderer
    assert "oiValue(oi)" in xaut_renderer
    assert "xautExpirySummary('Active Expiry',m,d.spot_price)" in HTML
    assert "xautExpirySummary('Next Expiry',next,d.spot_price)" in HTML

def test_rendered_dashboard_inline_script_passes_node_syntax_check():
    """Compile the exact inline script returned by the dashboard HTML route."""
    import re
    import shutil
    import subprocess

    from browser_dashboard.main import HTML

    match = re.search(r"<script>(.*?)</script>", HTML, re.DOTALL)
    assert match is not None, "Dashboard HTML must contain its inline application script"
    script = match.group(1)
    node = shutil.which("node")
    assert node is not None, "Node.js is required to validate the rendered dashboard JavaScript"
    result = subprocess.run(
        [node, "--check", "-"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "fetch('/api/overview'" in script
    assert "formatExpirySkew(frontExpirySkew)" in script
    assert "formatExpirySkew(nextExpirySkew)" in script
    assert script.rstrip().endswith("});")


def test_btc_options_baselines_use_bounded_30m_and_1h_windows():
    import inspect
    from browser_dashboard.main import load_options_oi_context
    source=inspect.getsource(load_options_oi_context)
    assert "snapshot_ts >= latest.ts - interval '45 minutes'" in source
    assert "snapshot_ts <= latest.ts - interval '20 minutes'" in source
    assert "snapshot_ts >= latest.ts - interval '80 minutes'" in source
    assert "snapshot_ts <= latest.ts - interval '50 minutes'" in source


def test_dashboard_escapes_dynamic_html_strings_before_inner_html_insertion():
    import re
    import shutil
    import subprocess
    from browser_dashboard.main import HTML

    assert "function escHtml(value)" in HTML
    for fragment in (
        "escHtml(badge)", "escHtml(s.session)", "escHtml(s.value_step)",
        "escHtml(model.market)", "escHtml(label)",
        "escHtml(expiry||'N/A')", "escHtml(t.symbol)",
        "escHtml(t.expiry_date)", "escHtml(t.side)", "escHtml(t.status)",
        "escHtml(t.exit_reason||'—')",
        "escHtml(s.sub_session)",
    ):
        assert fragment in HTML, fragment

    node=shutil.which("node")
    assert node is not None, "Node.js is required for the dashboard escaping regression"
    script_match=re.search(r"<script>(.*?)</script>",HTML,re.S)
    assert script_match, "Dashboard inline script must exist"
    script=script_match.group(1)
    start=script.index("function escHtml(value){")
    end=script.index("\nfunction ladderNumber",start)
    helper=script[start:end]
    result=subprocess.run(
        [node,"-e",helper+";process.stdout.write(escHtml('<img src=x onerror=alert(1)>'))"],
        text=True,capture_output=True,check=False,
    )
    assert result.returncode==0,result.stderr
    assert result.stdout=="&lt;img src=x onerror=alert(1)&gt;"


def test_all_asset_tabs_order_value_ladder_subsession_progression_before_options_context():
    from browser_dashboard.main import HTML

    for ladder_id, progression_id, evidence_id, options_id in (
        ("nifty-value-ladder-card", "nifty-intraday-value-progression", "nifty-evidence-context", "nifty-options-context-card"),
        ("xaut-value-ladder-card", "xaut-subsession-progression", "xaut-evidence-context", "xaut-options-card"),
        ("btc-value-ladder-card", "subsession-value-progression", "btc-evidence-context", "options-oi-card"),
    ):
        ladder = HTML.index('id="' + ladder_id + '"')
        progression = HTML.index('id="' + progression_id + '"')
        evidence = HTML.index('id="' + evidence_id + '"')
        options = HTML.index('id="' + options_id + '"')

        ladder_close = HTML.index("</section>", ladder)
        progression_section = HTML.index("<section", ladder_close + len("</section>"))
        progression_close = HTML.index("</section>", progression)
        options_section = HTML.rindex("<section", progression, options)
        assert ladder < ladder_close < progression_section < progression < progression_close
        assert progression_close < evidence < options_section < options

    assert ".context-chart-grid{display:grid;" in HTML
    assert "grid-template-columns:minmax(0,45fr) minmax(0,55fr)" not in HTML
    assert ".ladder-card{overflow:hidden;display:flex;flex-direction:column}" in HTML
    assert ".ladder-svg{display:block;width:100%;height:100%;min-height:320px;flex:1;overflow:visible}" in HTML
    assert "new ResizeObserver(entries=>" in HTML


def test_open_interest_svg_resizes_viewbox_to_center_column_without_scaling_text():
    from browser_dashboard.main import HTML

    assert "new ResizeObserver(entries=>entries.forEach(entry=>resizeOiChart(entry.target)))" in HTML
    assert "svg.setAttribute('viewBox','0 0 '+width+' '+height)" in HTML
    assert "svg.dataset.oiBaseWidth=String(baseWidth)" in HTML
    assert "observeOiChart(document.getElementById('options-oi-strike-chart'))" in HTML
    assert "observeOiChart(document.getElementById('nifty-options-chart'))" in HTML
    assert "setAttribute('data-'+key.toLowerCase()" in HTML
    assert "svg.setAttribute('preserveAspectRatio','none')" in HTML


def test_open_interest_svg_labels_keep_readable_bold_font_sizes():
    from browser_dashboard.main import HTML

    assert ".oi-chart-svg .oi-strike-label{font-size:15px!important;font-weight:800!important}" in HTML
    assert ".oi-chart-svg .oi-change-text{font-size:13px!important;font-weight:800!important}" in HTML
    assert ".oi-chart-svg .oi-cmp-text{font-size:14px!important;font-weight:850!important}" in HTML
    assert "rect.setAttribute('width','84')" in HTML
    assert "cmp.setAttribute('width','110')" in HTML



def test_nifty_canonical_cmp_prefers_current_session_nse_underlying_value():
    from zoneinfo import ZoneInfo
    from browser_dashboard.main import _choose_nifty_canonical_cmp

    ist = ZoneInfo("Asia/Kolkata")
    now = datetime(2026, 11, 30, 10, 5, tzinfo=ist).astimezone(timezone.utc)
    yahoo_ts = datetime(2026, 11, 30, 9, 30, tzinfo=ist)
    nse_ts = datetime(2026, 11, 30, 9, 46, tzinfo=ist)
    result = _choose_nifty_canonical_cmp(25850.0, yahoo_ts, 25912.5, nse_ts, now)

    assert result["close"] == 25912.5
    assert result["source"] == "NSE"
    assert result["source_label"] == "NSE live spot"
    assert result["timestamp"] == nse_ts.astimezone(timezone.utc)


def test_nifty_canonical_cmp_falls_back_to_yahoo_when_latest_nse_snapshot_is_from_prior_session():
    from zoneinfo import ZoneInfo
    from browser_dashboard.main import _choose_nifty_canonical_cmp

    ist = ZoneInfo("Asia/Kolkata")
    now = datetime(2026, 11, 30, 14, 30, tzinfo=ist).astimezone(timezone.utc)
    yahoo_ts = datetime(2026, 11, 30, 14, 0, tzinfo=ist)
    nse_ts = datetime(2026, 11, 27, 15, 30, tzinfo=ist)
    result = _choose_nifty_canonical_cmp(25920.0, yahoo_ts, 25880.0, nse_ts, now)

    assert result["close"] == 25920.0
    assert result["source"] == "YAHOO"
    assert result["source_label"] == "Yahoo Finance completed 15m candle"


def test_nifty_canonical_cmp_uses_newer_nse_timestamp_even_outside_today_session():
    from zoneinfo import ZoneInfo
    from browser_dashboard.main import _choose_nifty_canonical_cmp

    ist = ZoneInfo("Asia/Kolkata")
    now = datetime(2026, 12, 1, 8, 0, tzinfo=ist).astimezone(timezone.utc)
    yahoo_ts = datetime(2026, 11, 30, 15, 0, tzinfo=ist)
    nse_ts = datetime(2026, 11, 30, 15, 30, tzinfo=ist)
    result = _choose_nifty_canonical_cmp(25920.0, yahoo_ts, 25950.0, nse_ts, now)

    assert result["close"] == 25950.0
    assert result["source"] == "NSE"


def test_nifty_overview_uses_one_nse_or_yahoo_cmp_for_ladder_and_latest_price_card():
    import inspect
    from browser_dashboard.main import load_nifty_overview, HTML

    source = inspect.getsource(load_nifty_overview)
    assert "FROM options_oi.nifty_chain_snapshots" in source
    assert 'canonical_cmp["close"]' in source
    assert "**canonical_cmp" in source
    assert "px.source_label" in HTML


def test_xaut_iv_skew_interpolates_25_delta_without_extrapolation_and_scales_vol_points():
    from browser_dashboard.main import _calculate_xaut_iv_skew

    calls = [(105, 0.20, 0.20), (110, 0.30, 0.30), (115, 0.40, 0.40)]
    puts = [(95, 0.30, -0.20), (90, 0.50, -0.30), (85, 0.60, -0.40)]
    result = _calculate_xaut_iv_skew(calls, puts, 100)
    assert result["iv_skew"] == pytest.approx((0.25 - 0.40) * 100)
    assert result["iv_skew_method"] == "25_DELTA"
    assert result["iv_skew_label"] == "25Δ Put IV Premium"

    no_bracket = _calculate_xaut_iv_skew(
        [(105, 0.2, 0.35), (110, 0.3, 0.40)],
        [(95, 0.3, -0.35), (90, 0.4, -0.40)], 100,
    )
    assert no_bracket["iv_skew_method"] == "UNAVAILABLE"


def test_xaut_iv_skew_does_not_extrapolate_or_fall_back_to_otm_averages():
    from browser_dashboard.main import _calculate_xaut_iv_skew

    calls = [(101 + i, 0.20 + i * 0.01, None) for i in range(8)]
    puts = [(99 - i, 0.30 + i * 0.01, None) for i in range(8)]
    result = _calculate_xaut_iv_skew(calls, puts, 100)
    assert result["iv_skew"] is None
    assert result["iv_skew_method"] == "UNAVAILABLE"
    assert result["iv_skew_label"] == "IV Skew Unavailable"


def test_xaut_iv_skew_fallback_is_unavailable_if_one_otm_side_is_missing():
    from browser_dashboard.main import _calculate_xaut_iv_skew

    result = _calculate_xaut_iv_skew([(101, 0.3, 0.1)], [], 100)
    assert result["iv_skew"] is None
    assert result["iv_skew_label"] == "IV Skew Unavailable"
    assert result["iv_skew_method"] == "UNAVAILABLE"


def test_xaut_iv_skew_ui_uses_dynamic_method_label_and_subtitle():
    from browser_dashboard.main import HTML

    assert "const skewLabel='IV Skew · '+(m.iv_skew_label||'Unavailable')" in HTML
    assert "m.iv_skew_subtitle" in HTML


def test_btc_top_two_gex_walls_include_30m_oi_change_status():
    from browser_dashboard.main import _build_options_strike_context

    rows, snapshot = _sample_front_expiry_option_rows()
    baseline = [dict(row, oi_btc=max(0, row["oi_btc"] - 100)) for row in rows]
    context = _build_options_strike_context(rows, 100000, snapshot, baseline)
    assert len(context["call_gex_walls"]) == 2
    assert len(context["put_gex_walls"]) == 2
    assert all(row["status"] == "HOLDING" for row in context["call_gex_walls"])
    assert all(row["status"] == "HOLDING" for row in context["put_gex_walls"])
    assert context["max_pain_label"] == "Local-window Max Pain (ATM ±18)"
    assert context["window_scope"] == "ATM ±18 (37-strike)"
    assert context["snapshot_quality"]["completeness"] == "READY"


def test_all_market_tabs_have_four_bar_close_confluence_cards_and_v2_panel_is_removed():
    from browser_dashboard.main import HTML

    for market in ("btc", "xaut", "nifty"):
        for suffix in ("auction", "slope", "oi", "options"):
            assert f'id="{market}-confluence-{suffix}"' in HTML
    assert "LIVE BAR-CLOSE CONFLUENCE SYNTHESIS · 30M" in HTML
    assert 'id="shadow-v2-panel"' not in HTML
    assert "SHADOW PLAYBOOK V2.0 (24/7 · ASSET-CALIBRATED)" not in HTML
    assert "refreshShadowV2" not in HTML
    assert "ARCHIVE · Playbook v1.4 · SHADOW_V1_4" not in HTML


def test_v2_shadow_api_is_read_only_display_of_new_schema_and_zero_capital():
    import inspect
    from browser_dashboard.main import load_v2_shadow_context

    source = inspect.getsource(load_v2_shadow_context)
    assert "to_regclass('amt_engine_v20.shadow_state')" in source
    assert "FROM amt_engine_v20.shadow_trades" in source
    assert "real_capital_usd" in source


def test_dashboard_container_copies_shadow_v20_engine_module():
    from pathlib import Path
    dockerfile = Path("browser_dashboard/Dockerfile").read_text()
    assert "COPY amt_engine/playbook_v20.py ./amt_engine/playbook_v20.py" in dockerfile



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

    assert "expiryMs-snapshotMs" in HTML
    assert "expires '+expiryText" in HTML
    assert "dte.toFixed(2)+' DTE" in HTML
    assert "const btcExpiryLabel=(row,rank)=>" in HTML
    assert "kpiValue(btcExpiryLabel(frontExpirySkew,1)" in HTML
    assert "ATM ±18 (37-strike)" in HTML
    assert "Gamma-weighted OI concentration" in HTML
    assert "expiryMetrics.find(row=>row.expiry_rank===1)" in HTML
    assert "expiryMetrics.find(row=>row.expiry_rank===2)" in HTML
    assert "formatExpirySkew(frontExpirySkew)" in HTML
    assert "formatExpirySkew(nextExpirySkew)" in HTML


def test_confluence_panels_receive_loaded_overview_data_for_all_tabs():
    from browser_dashboard.main import HTML

    assert "latestBtcOverview=d;renderConfluence('btc',latestBtcOverview,latestBtcOptions)" in HTML
    assert "latestXautOverview=d;renderConfluence('xaut',latestXautOverview,latestXautOptions)" in HTML
    assert "latestNiftyOverview=d;renderConfluence('nifty',latestNiftyOverview,latestNiftyOptions)" in HTML
    for market in ("btc", "xaut", "nifty"):
        for suffix in ("auction", "slope", "oi", "options"):
            assert f'id="{market}-confluence-{suffix}"' in HTML


def test_dom_text_updates_are_null_safe_and_btc_progression_table_is_guarded():
    from browser_dashboard.main import HTML

    assert "function setText(id,val){const el=document.getElementById(id);if(el)el.textContent=val;}" in HTML
    assert "setText('live-swing-vs-prior',liveSwingText)" in HTML
    assert "if(progressionNode)progressionNode.innerHTML=progression.map(s=>" in HTML


def test_next_expiry_skew_is_explicitly_exposed_for_btc_and_xaut_options_payloads():
    import inspect
    from browser_dashboard import main

    btc_source = inspect.getsource(main.load_options_oi_context)
    xaut_source = inspect.getsource(main.load_xaut_options_context)
    HTML = main.HTML
    assert "next_expiry_rows = [row for row in current if row.get(\"expiry_ts\") == next_expiry_ts]" in btc_source
    assert "next_expiry_context = _build_options_strike_context(" in btc_source
    assert "next_expiry_skew = {" in btc_source
    assert "next_expiry_group = ordered_expiry_groups[1]" in xaut_source
    assert "_calculate_xaut_iv_skew(" in xaut_source
    assert '"next_expiry_skew":next_expiry_skew' in xaut_source
    assert "const nextExpirySkew=data.next_expiry_skew||expiryMetrics.find(row=>row.expiry_rank===2)" in HTML
    assert "d.next_expiry_skew||next" in HTML
    assert "1-DTE · Next Expiry · 25Δ IV Skew" in HTML


def test_next_expiry_25_delta_skew_is_computed_from_next_expiry_rows_even_when_front_is_selected():
    import inspect
    from browser_dashboard import main

    btc_source = inspect.getsource(main.load_options_oi_context)
    xaut_source = inspect.getsource(main.load_xaut_options_context)

    assert "next_expiry_rows = [row for row in current if row.get(\"expiry_ts\") == next_expiry_ts]" in btc_source
    assert "next_expiry_context = _build_options_strike_context(" in btc_source
    assert "next_expiry_group = ordered_expiry_groups[1]" in xaut_source
    assert "_calculate_xaut_iv_skew(" in xaut_source

    btc_snapshot = datetime(2026, 12, 5, 1, 30, tzinfo=timezone.utc)
    btc_rows = []
    for expiry, iv_offset in ((btc_snapshot + timedelta(hours=10), 0.0),
                              (btc_snapshot + timedelta(days=1, hours=10), 0.10)):
        for product_id, contract_type, delta, iv in (
            (1, "call_options", 0.20, 0.50 + iv_offset),
            (2, "call_options", 0.30, 0.54 + iv_offset),
            (3, "put_options", -0.20, 0.60 + iv_offset),
            (4, "put_options", -0.30, 0.64 + iv_offset),
        ):
            btc_rows.append({
                "expiry_ts": expiry, "expiry_date": expiry.date(),
                "product_id": product_id, "contract_type": contract_type,
                "strike_price": 100.0 + product_id, "oi_btc": 1.0,
                "gamma": 0.01, "mark_iv": iv, "delta": delta,
            })
    next_rows = [row for row in btc_rows if row["expiry_ts"] > btc_snapshot + timedelta(hours=12)]
    btc_next = main._build_options_strike_context(next_rows, 100.0, btc_snapshot, [])
    assert btc_next["iv_skew_method"] == "25_DELTA"
    assert btc_next["iv_skew"] == pytest.approx(-10.0)

    xaut_next = main._calculate_xaut_iv_skew(
        [(105, 0.30, 0.20), (110, 0.34, 0.30)],
        [(95, 0.40, -0.20), (90, 0.44, -0.30)],
        100.0,
    )
    assert xaut_next["iv_skew_method"] == "25_DELTA"
    assert xaut_next["iv_skew"] == pytest.approx(-10.0)

def test_retired_shadow_and_legacy_panels_are_removed_from_ui():
    from browser_dashboard.main import HTML

    assert 'id="frozen-archive-drawer"' not in HTML
    for panel_id in ("gamma-blast-shadow-card", "gamma-blast-v02-shadow-card",
                     "gamma-blast-kpis", "gamma-blast-v02-kpis", "trades"):
        assert f'id="{panel_id}"' not in HTML
    assert "OPTIONS GAMMA BLAST" not in HTML
    assert "Playbook v1.4" not in HTML
    assert 'id="shadow-v2-panel"' not in HTML
    assert "SHADOW PLAYBOOK V2.0 (24/7 · ASSET-CALIBRATED)" not in HTML
    assert "refreshShadowV2" not in HTML
    assert 'id="btc-confluence-panel"' in HTML
    assert "refreshGammaBlast();refreshGammaBlastV02();" not in HTML
    assert "document.getElementById('trades').innerHTML" not in HTML


def test_phase1_mentor_first_hierarchy_and_btc_scope_are_explicit():
    from browser_dashboard.main import HTML

    btc_view = HTML.index('<div id="btc-view">')
    mentor = HTML.index('id="auction-intelligence-panel"')
    auction_map = HTML.index('id="btc-auction-map"')
    evidence = HTML.index('id="btc-evidence-context"')
    assert btc_view < mentor < auction_map < evidence
    assert "BTC AUCTION STATE OBSERVER" in HTML
    assert "BTCUSD · completed 30m auction observations" in HTML
    assert 'id="aie-hypotheses"' in HTML
    assert "ALTERNATIVE HYPOTHESES / COUNTER-EVIDENCE" in HTML
    assert "None recorded" in HTML
    assert "None recorded" in HTML
    assert "Array.isArray(hypotheses)" in HTML
    assert "location_episode" in HTML
    assert "intrabar_boundary_wick_interaction" in HTML


def test_mentor_candle_processing_timing_matches_30m_close_and_external_cron_slots():
    import json
    import subprocess
    from browser_dashboard.main import HTML

    assert 'id="aie-processing-status"' in HTML
    assert "LATEST COMPLETED BAR · EXPECTED" in HTML
    assert "SCHEDULED WORKFLOW · TARGET" in HTML
    assert "AWAITING SCHEDULED EVALUATION" in HTML
    start = HTML.index("function buildAieBarTiming(report,nowValue){")
    opening = HTML.index("{", start)
    depth = 0
    closing = None
    for index in range(opening, len(HTML)):
        if HTML[index] == "{":
            depth += 1
        elif HTML[index] == "}":
            depth -= 1
            if depth == 0:
                closing = index + 1
                break
    assert closing is not None
    helper = HTML[start:closing]
    harness = r"""
const vm = require('node:vm');
const build = vm.runInNewContext('('+__HELPER__+')', {});
const report = {candle_close:'2026-12-10T19:30:00Z'};
const before = build(report, new Date('2026-12-10T19:50:00Z'));
const due = build(report, new Date('2026-12-10T20:10:00Z'));
const late = build(report, new Date('2026-12-10T20:20:00Z'));
process.stdout.write(JSON.stringify({before,due,late}));
""".replace("__HELPER__", json.dumps(helper))
    result = subprocess.run(["node", "-e", harness], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr or result.stdout
    payload = json.loads(result.stdout)
    assert payload["before"]["status"] == "NEXT BAR FORMING"
    assert payload["due"]["expectedCloseMs"] == 1796932800000
    assert payload["due"]["workflowAtMs"] == 1796933760000
    assert payload["due"]["status"] == "AWAITING SCHEDULED EVALUATION"
    assert payload["late"]["status"] == "AWAITING REPORT"


def test_phase1_market_sections_follow_auction_map_then_evidence_context_order():
    from browser_dashboard.main import HTML

    for market in ("nifty", "xaut", "btc"):
        auction = HTML.index(f'id="{market}-auction-map"')
        evidence = HTML.index(f'id="{market}-evidence-context"')
        assert auction < evidence
    assert HTML.index('id="nifty-price"') < HTML.index('id="nifty-options-context-card"')
    assert HTML.index('id="xaut-price"') < HTML.index('id="xaut-options-card"')
    assert HTML.index('id="price"') < HTML.index('id="options-oi-card"')
    assert "NIFTY 50 SPOT has no Futures OI assumption" in HTML
    assert "Price / AMT → Futures OI → Options" in HTML


def test_confluence_synthesis_uses_responsive_two_by_two_cards_and_status_pills_for_all_markets():
    from browser_dashboard.main import HTML

    for market in ("btc", "xaut", "nifty"):
        assert f'id="{market}-confluence-panel"' in HTML
        for suffix in ("auction", "slope", "oi", "options"):
            assert f'id="{market}-confluence-{suffix}"' in HTML
    assert ".confluence-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))" in HTML
    assert "@media(max-width:650px){.confluence-grid{grid-template-columns:1fr}" in HTML
    assert ".status-pill.green" in HTML and ".status-pill.red" in HTML
    assert "class=\"status-pill '" in HTML


def _research_preview_rows(market, snapshot, expiry, oi_values=None, iv_values=None):
    oi_values = oi_values or [10, 20, 30, 40, 100, 60, 70]
    iv_values = iv_values or [0.50, 0.51, 0.52, 0.53, 0.54, 0.55, 0.56]
    rows = []
    strikes = [70, 80, 90, 100, 110, 120, 130]
    for side in ("CALL", "PUT"):
        for index, strike in enumerate(strikes):
            row = {"expiry_ts": expiry, "strike_price": strike, "snapshot_ts": snapshot}
            if market == "BTCUSD":
                row.update({"contract_type": "call_options" if side == "CALL" else "put_options",
                            "oi_btc": oi_values[index], "mark_iv": iv_values[index],
                            "spot_price": 100, "product_id": f"{side}-{strike}"})
            elif market == "XAUTUSD":
                row.update({"option_type": "C" if side == "CALL" else "P",
                            "oi_xaut": oi_values[index], "implied_volatility": iv_values[index],
                            "spot_price": 100, "product_id": f"{side}-{strike}"})
            else:
                row.update({"option_type": "CE" if side == "CALL" else "PE",
                            "open_interest": oi_values[index] * 100, "implied_volatility": iv_values[index] * 100,
                            "synthetic_forward": 100, "spot_price": 100})
            rows.append(row)
    return rows


@pytest.mark.parametrize("market,floor", [
    ("BTCUSD", 5.0), ("XAUTUSD", 10.0), ("NIFTY 50 SPOT", 500.0),
])
def test_research_preview_rsod_partitions_apply_asset_liquidity_floor_and_freshness(market, floor):
    from browser_dashboard.main import _build_research_preview

    now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    snapshot = now - timedelta(minutes=5)
    expiry = snapshot + timedelta(days=30)
    rows = _research_preview_rows(market, snapshot, expiry)
    baseline = _research_preview_rows(market, snapshot - timedelta(minutes=30), expiry,
                                      oi_values=[5, 10, 15, 20, 50, 30, 35])
    result = _build_research_preview(rows, baseline, market, snapshot, now)
    assert result["status"] == "READY"
    item = result["expiries"][0]
    assert item["rsod_status"] == "READY"
    assert item["rsod_top"]["rsod_raw"] > 0
    assert item["rsod_top"]["rsod_robust_z"] is not None
    assert item["rsod_top"]["absolute_oi"] >= floor
    assert item["baseline_delta_status"] == "AVAILABLE"
    assert item["rsod_coverage"]["eligible_strikes"] > 0
    assert set(item["rsod_partitions"]) == {
        "ITM Put (K > F)", "OTM Put (K < F)", "ITM Call (K < F)", "OTM Call (K > F)"
    }
    assert item["hygiene"] == "MARK IV · NO BID/ASK STORED"
    assert item["lower_bound"] < item["forward"] < item["upper_bound"]
    assert item["time_to_expiry_years"] == pytest.approx(30 / 365)


def test_research_preview_rsod_returns_na_when_mad_is_zero_or_neighbors_are_insufficient():
    from browser_dashboard.main import _build_research_preview

    now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    snapshot, expiry = now - timedelta(minutes=5), now + timedelta(days=7)
    constant = _research_preview_rows("BTCUSD", snapshot, expiry, oi_values=[10] * 7)
    result = _build_research_preview(constant, [], "BTCUSD", snapshot, now)
    assert result["expiries"][0]["rsod_status"] == "N/A"
    assert result["expiries"][0]["rsod_top"] is None
    assert all(value is None for value in result["expiries"][0]["rsod_partitions"].values())

    few = [row for row in _research_preview_rows("BTCUSD", snapshot, expiry)
           if row["contract_type"] == "call_options" and row["strike_price"] in (90, 100, 110)]
    result = _build_research_preview(few, [], "BTCUSD", snapshot, now)
    assert result["expiries"][0]["rsod_status"] == "N/A"


def test_research_preview_stale_snapshot_withholds_rsod_and_expected_move():
    from browser_dashboard.main import _build_research_preview

    now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    snapshot, expiry = now - timedelta(hours=2), now + timedelta(days=7)
    rows = _research_preview_rows("BTCUSD", snapshot, expiry)
    result = _build_research_preview(rows, [], "BTCUSD", snapshot, now)
    assert result["status"] == "STALE SNAPSHOT"
    assert result["expiries"][0]["rsod_status"] == "STALE SNAPSHOT"
    assert result["expiries"][0]["hygiene"] == "STALE QUOTE"
    assert result["expiries"][0]["lower_bound"] is None


def test_research_preview_expected_move_uses_exact_expiry_time_and_atm_iv_interpolation():
    from browser_dashboard.main import _build_research_preview
    import math

    now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    snapshot = now - timedelta(minutes=5)
    expiry = snapshot + timedelta(days=3, hours=12)
    rows = _research_preview_rows("NIFTY 50 SPOT", snapshot, expiry,
                                  oi_values=[1000, 1100, 1200, 1300, 1400, 1500, 1600],
                                  iv_values=[0.20, 0.21, 0.22, 0.23, 0.24, 0.25, 0.26])
    result = _build_research_preview(rows, [], "NIFTY 50 SPOT", snapshot, now)
    item = result["expiries"][0]
    t = (expiry - snapshot).total_seconds() / (365 * 24 * 60 * 60)
    assert item["time_to_expiry_years"] == pytest.approx(t)
    assert item["atm_iv"] == pytest.approx(0.23)
    assert item["lower_bound"] == pytest.approx(100 * math.exp(-0.23 * math.sqrt(t)))
    assert item["upper_bound"] == pytest.approx(100 * math.exp(0.23 * math.sqrt(t)))
    assert item["hygiene"] == "MARK IV · NO BID/ASK STORED"


def test_research_preview_ui_is_wired_to_all_three_existing_options_payloads():
    from browser_dashboard.main import HTML

    for market in ("btc", "xaut", "nifty"):
        assert f'id="{market}-research-preview"' in HTML
        assert f"renderResearchPreview('{market}-research-preview'" in HTML
    assert "MARK IV · NO BID/ASK STORED" in HTML
    assert "RSOD_ROBUST_Z" in HTML
    assert "1σ EXPECTED MOVE" in HTML
    assert "research-kpi-grid" in HTML
    assert "Trap-Reclaim Zone" in HTML
    assert "Resistance Wall" in HTML
    assert '<details class="research-audit">' in HTML
    assert "Technical Audit Details" in HTML
    assert "Exact T (years)" in HTML
    assert "RSOD_COVERAGE" in HTML
    assert "ITM Put (K > F)" in HTML
    assert "ITM Call (K < F)" in HTML


def test_btc_expiry_dte_rolls_at_exact_12_utc_settlement_boundary():
    from browser_dashboard.main import _expiry_dte_days, _build_options_strike_context

    expiry = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    before = datetime(2026, 11, 29, 11, 59, 59, tzinfo=timezone.utc)
    after = datetime(2026, 11, 29, 12, 0, 1, tzinfo=timezone.utc)
    assert _expiry_dte_days(expiry, before) == pytest.approx(1 / 86400)
    assert _expiry_dte_days(expiry, after) is None

    rows, _ = _sample_front_expiry_option_rows()
    assert _build_options_strike_context(rows, 100000, before)["status"] == "READY"
    assert _build_options_strike_context(rows, 100000, after)["status"] == "UNAVAILABLE"


def test_btc_oi_eligibility_is_independent_of_missing_iv_and_greeks():
    from browser_dashboard.main import _build_options_strike_context

    rows, snapshot = _sample_front_expiry_option_rows()
    for row in rows:
        row["mark_iv"] = None
        row["gamma"] = None
        row["delta"] = None
    context = _build_options_strike_context(
        rows, 100000, snapshot, now=snapshot + timedelta(minutes=5)
    )
    assert context["status"] == "READY"
    assert context["local_pcr"] == pytest.approx(75 / 70)
    quality = context["snapshot_quality"]
    assert quality["oi_valid_contracts"] == 6
    assert quality["iv_valid_contracts"] == 0
    assert quality["gamma_valid_contracts"] == 0
    assert quality["greek_valid_contracts"] == 0
    assert quality["freshness_seconds"] == pytest.approx(300)
    assert quality["completeness"] == "READY"


def test_btc_snapshot_quality_reports_partial_call_put_strike_coverage():
    from browser_dashboard.main import _build_options_strike_context

    rows, snapshot = _sample_front_expiry_option_rows()
    calls_only = [row for row in rows if row["contract_type"] == "call_options"]
    context = _build_options_strike_context(calls_only, 100000, snapshot)
    quality = context["snapshot_quality"]
    assert quality["call_strikes_received"] == 3
    assert quality["call_strikes_expected"] == 3
    assert quality["put_strikes_received"] == 0
    assert quality["put_strikes_expected"] == 3
    assert quality["completeness"] == "PARTIAL"


def test_btc_30m_baseline_falls_back_only_when_no_contracts_can_be_paired():
    from browser_dashboard.main import _build_significant_strike_oi_changes

    rows, _ = _sample_front_expiry_option_rows()
    session = [dict(row, oi_btc=row["oi_btc"] - 2) for row in rows]
    result = _build_significant_strike_oi_changes(
        rows, {"30m": [], "session_open": session}
    )
    assert result["baseline"] == "session_open"
    assert result["paired_contract_count"] == len(rows)
    assert result["no_significant_change"] is False
    assert len(result["changes"]) == 6


def test_btc_options_ui_exposes_local_window_scope_and_snapshot_quality():
    from browser_dashboard.main import HTML

    assert "Local-window Max Pain (ATM ±18)" in HTML
    assert "Call OI Wall · ATM ±18" in HTML
    assert "Put OI Wall · ATM ±18" in HTML
    assert 'id="options-oi-quality"' in HTML
    assert "Call strikes '+n(quality.call_strikes_received)+'/'+n(quality.call_strikes_expected)" in HTML

def test_btc_options_refresh_declares_its_number_formatter_before_strike_coverage_rendering():
    from browser_dashboard.main import HTML

    start = HTML.index("async function refreshOptionsOi(){")
    end = HTML.index("\nfunction fmtGammaEntryTime", start)
    refresh = HTML[start:end]
    assert "const n=v=>v===null||v===undefined||!Number.isFinite(Number(v))?'N/A'" in refresh
    assert refresh.index("const n=") < refresh.index("n(data.strike_chart_paired_contracts)")
    assert "setText('options-oi-quality'" in refresh


def test_research_preview_expiry_labels_use_fractional_dte_from_snapshot_timestamp():
    from browser_dashboard.main import _build_research_preview

    now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
    snapshot = now - timedelta(minutes=5)
    front_expiry = snapshot + timedelta(days=0.45)
    next_expiry = snapshot + timedelta(days=1.45)
    rows = (
        _research_preview_rows("BTCUSD", snapshot, front_expiry)
        + _research_preview_rows("BTCUSD", snapshot, next_expiry)
    )

    result = _build_research_preview(rows, [], "BTCUSD", snapshot, now)

    assert result["expiries"][0]["dte_days"] == pytest.approx(0.45)
    assert result["expiries"][0]["expiry_label"] == "Front · 0.45 DTE"
    assert result["expiries"][1]["dte_days"] == pytest.approx(1.45)
    assert result["expiries"][1]["expiry_label"] == "Next · 1.45 DTE"



def test_refresh_options_oi_executes_full_render_path_without_reference_errors():
    """Execute the actual embedded refreshOptionsOi function with a representative API payload."""
    import json
    import re
    import subprocess
    from browser_dashboard.main import HTML

    match = re.search(r"async function refreshOptionsOi\(\)\s*\{", HTML)
    assert match, "refreshOptionsOi must remain present in the embedded dashboard script"
    opening = HTML.find("{", match.start())
    depth = 0
    closing = None
    for index in range(opening, len(HTML)):
        if HTML[index] == "{":
            depth += 1
        elif HTML[index] == "}":
            depth -= 1
            if depth == 0:
                closing = index + 1
                break
    assert closing is not None
    helper_start = HTML.index("function compactBtcOiStrikeChart(")
    helper_end = HTML.index("\nasync function refreshOptionsOi()", helper_start)
    helper_source = HTML[helper_start:helper_end]
    function_source = HTML[match.start():closing]

    payload = {
        "status": "READY",
        "snapshot_times": {"current": "2026-12-09T00:30:00Z", "30m": None, "1h": None, "session_open": None},
        "expiries": [{"expiry_date": "2026-12-09", "pcr": {"call_oi_btc": 2, "put_oi_btc": 3, "put_call_ratio": 1.5}}],
        "spot_price": 90000,
        "strike_context": {
            "max_pain": 89500, "local_pcr": 1.1, "call_gex_wall": 91000, "put_gex_wall": 88000,
            "snapshot_quality": {
                "freshness_seconds": 45, "completeness": "READY",
                "call_strikes_received": 18, "call_strikes_expected": 18,
                "put_strikes_received": 17, "put_strikes_expected": 18,
            },
        },
        "expiry_metrics": [
            {"expiry_rank": 1, "expiry_ts": "2026-12-09T12:00:00Z", "snapshot_ts": "2026-12-09T00:30:00Z", "iv_skew": -2.5},
            {"expiry_rank": 2, "expiry_ts": "2026-12-10T12:00:00Z", "snapshot_ts": "2026-12-09T00:30:00Z", "iv_skew": 1.25},
        ],
        "next_expiry_skew": {"iv_skew": 1.25},
        "strike_chart_svg": "<svg><text>· PAIRED 73 · NO SIGNIFICANT CHANGE</text></svg>",
        "strike_chart_paired_contracts": 35,
        "strike_chart_baseline": "~30m",
        "strike_chart_no_significant_change": False,
    }
    harness = r"""
const vm = require('node:vm');
const payload = __PAYLOAD__;
const elements = new Map();
for (const id of [
  'options-oi-status','btc-front-expiry-summary','btc-next-expiry-summary',
  'options-oi-kpis','options-oi-strike-chart','options-oi-chart-subtitle','options-oi-quality'
]) elements.set(id, {innerHTML:'',textContent:'',hidden:false});
const context = {
  fetch: async () => ({ok:true,json:async()=>payload}),
  document: {getElementById: id => elements.get(id) || null},
  latestBtcOptions: null,
  latestBtcOverview: null,
  renderResearchPreview: () => {},
  renderConfluence: () => {},
  expirySummaryHtml: (...args) => '<summary>'+String(args[0])+'</summary>',
  observeOiChart: () => {},
  fmt: value => value == null ? '—' : String(value),
  escHtml: value => String(value ?? ''),
  setText: (id,value) => { const el=elements.get(id); if(el) el.textContent=value; },
  Date, Number, Math, String, Object, Array, Promise, Error,
};
(async()=>{
  await vm.runInNewContext(__HELPER__, context);
  await vm.runInNewContext('('+__FUNCTION__+')()', context);
  const status=elements.get('options-oi-status').textContent;
  if(status.includes('unavailable:')) throw new Error(status);
  if(!elements.get('options-oi-quality').textContent.includes('Call strikes 18/18')) throw new Error('snapshot quality did not render');
  if(!elements.get('options-oi-chart-subtitle').textContent.includes('paired contracts 35')) throw new Error('chart subtitle did not render');
  const renderedChart=elements.get('options-oi-strike-chart').innerHTML;
  if(!renderedChart.includes('· PAIRED 35')) throw new Error('SVG paired count was not normalized to API count');
  if(renderedChart.includes('· PAIRED 73')) throw new Error('stale SVG paired count remained visible');
  if(!elements.get('options-oi-kpis').innerHTML.includes('25Δ IV Skew')) throw new Error('expiry KPI cards did not render');
})().catch(error=>{process.stderr.write(error.stack||String(error));process.exit(1);});
""".replace("__PAYLOAD__", json.dumps(payload)).replace("__FUNCTION__", json.dumps(function_source)).replace("__HELPER__", json.dumps(helper_source))
    result = subprocess.run(["node", "-e", harness], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr or result.stdout


def test_gamma_blast_v02_dashboard_reads_new_shadow_table_read_only(monkeypatch):
    from browser_dashboard.main import load_gamma_blast_v02_shadow_context

    queries = []

    class Result:
        def fetchall(self):
            return [{
                "timestamp": datetime(2026, 12, 9, 12, 30, tzinfo=timezone.utc),
                "status": "NO_TRADE",
                "decision_reason": "ROLLING_8H_BREAKOUT_NOT_CONFIRMED",
                "strike": None,
                "entry_premium": None,
                "realized_r": 0,
            }]

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, query):
            queries.append(query)
            return Result()

    monkeypatch.setattr(
        "browser_dashboard.main._connect",
        lambda env_name, expected_host: Connection(),
    )

    result = load_gamma_blast_v02_shadow_context()

    assert len(queries) == 1
    assert "FROM options_oi.gamma_blast_v2_shadow_trades" in queries[0]
    assert "entry_ts AS timestamp" in queries[0]
    assert "decision_reason" in queries[0]
    assert "strike_price AS strike" in queries[0]
    assert "entry_price AS entry_premium" in queries[0]
    assert "realized_r" in queries[0]
    assert "ORDER BY entry_ts DESC LIMIT 50" in queries[0]
    assert result["status"] == "READY"
    assert result["trade_count"] == 1
    assert result["recent"][0]["status"] == "NO_TRADE"
    assert result["recent"][0]["decision_reason"] == "ROLLING_8H_BREAKOUT_NOT_CONFIRMED"


def test_aie_dashboard_reader_accepts_only_dedicated_ledger_host(monkeypatch):
    url = (
        "postgresql://aie_dashboard_reader:secret@"
        + EXPECTED_AIE_HOST
        + "/amt_research"
    )
    monkeypatch.setenv("AIE_LEDGER_READONLY_DATABASE_URL", url)
    assert _validated_aie_database_url() == url


def test_aie_dashboard_reader_rejects_production_branch_host(monkeypatch):
    monkeypatch.setenv(
        "AIE_LEDGER_READONLY_DATABASE_URL",
        "postgresql://aie_dashboard_reader:secret@"
        "ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech/amt_research",
    )
    with pytest.raises(RuntimeError, match="dedicated AIE ledger branch"):
        _validated_aie_database_url()


def test_aie_reader_resolves_ipv4_and_uses_existing_neon_tls_policy(monkeypatch):
    import socket
    from browser_dashboard import main as dashboard

    url = (
        "postgresql://aie_dashboard_reader:secret@"
        + EXPECTED_AIE_HOST
        + "/amt_research"
    )
    monkeypatch.setenv("AIE_LEDGER_READONLY_DATABASE_URL", url)

    resolution_calls = []
    def fake_getaddrinfo(host, port, family, socktype):
        resolution_calls.append((host, port, family, socktype))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.42", port))]

    connect_calls = {}
    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def execute(self, query):
            connect_calls.setdefault("queries", []).append(query)
        def fetchone(self):
            return {
                "db": "amt_research",
                "usr": "aie_dashboard_reader",
                "su": "aie_dashboard_reader",
            }

    class Connection:
        def cursor(self):
            return Cursor()
        def close(self):
            connect_calls["closed"] = True

    def fake_connect(connection_url, **kwargs):
        connect_calls["url"] = connection_url
        connect_calls["kwargs"] = kwargs
        return Connection()

    monkeypatch.setattr(dashboard.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(dashboard.psycopg, "connect", fake_connect)

    connection = dashboard._connect_aie_reader()

    assert connection is not None
    assert resolution_calls == [
        (EXPECTED_AIE_HOST, 5432, socket.AF_INET, socket.SOCK_STREAM)
    ]
    assert connect_calls["url"] == url
    assert connect_calls["kwargs"]["hostaddr"] == "192.0.2.42"
    assert connect_calls["kwargs"]["sslmode"] == "verify-full"
    assert connect_calls["kwargs"]["sslrootcert"] == certifi.where()
    assert connect_calls["kwargs"]["row_factory"] is dashboard.dict_row
    assert "SET TRANSACTION READ ONLY" in connect_calls["queries"]


def test_auction_intelligence_panel_renders_observational_structure_not_trade_scenarios():
    from browser_dashboard.main import HTML
    assert 'id="aie-scenarios"' in HTML
    assert "STRUCTURAL EVENTS · OBSERVATION ONLY" in HTML
    assert "No trade instructions or shadow admissions are generated here." in HTML
    assert "CONFIRMED_STRUCTURAL_HIGH" in HTML
    assert "CONFIRMED_STRUCTURAL_LOW" in HTML
    assert "No LONG/SHORT call or trade instruction is generated." in HTML
    assert "Shared evidence used across scenarios" in HTML
    assert "Price / AMT" in HTML and "Futures OI" in HTML and "Options OI Walls" in HTML
    assert "not certified for canonical AMT V1.7 parity" in HTML



def test_human_review_csrf_token_is_bound_to_authenticated_username_and_cookie(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setenv("DASHBOARD_PASSWORD","long-random-secret")
    token=_make_aie_csrf_token("mentor-user")
    request=SimpleNamespace(cookies={"aie_csrf":token},headers={"X-AIE-CSRF-Token":token})
    _validate_aie_csrf(request,"mentor-user")
    with pytest.raises(HTTPException) as exc:
        _validate_aie_csrf(request,"different-user")
    assert exc.value.status_code==403
    request.headers={"X-AIE-CSRF-Token":"wrong"}
    with pytest.raises(HTTPException) as exc:
        _validate_aie_csrf(request,"mentor-user")
    assert exc.value.status_code==403


def test_human_review_writer_url_is_pinned_to_aie_branch_and_dedicated_role(monkeypatch):
    valid=("postgresql://aie_human_review_login:secret@"
      "ep-quiet-fire-aonmrr31-pooler.c-2.ap-southeast-1.aws.neon.tech/amt_research")
    monkeypatch.setenv("AIE_HUMAN_REVIEW_DATABASE_URL",valid)
    assert _validated_aie_human_review_database_url()==valid
    wrong_role=valid.replace("aie_human_review_login","aie_dashboard_reader")
    monkeypatch.setenv("AIE_HUMAN_REVIEW_DATABASE_URL",wrong_role)
    with pytest.raises(RuntimeError,match="role mismatch"):
        _validated_aie_human_review_database_url()
    wrong_host=valid.replace("ep-quiet-fire-aonmrr31-pooler","ep-morning-mountain-aopl02wv-pooler")
    monkeypatch.setenv("AIE_HUMAN_REVIEW_DATABASE_URL",wrong_host)
    with pytest.raises(RuntimeError,match="dedicated AIE ledger branch host"):
        _validated_aie_human_review_database_url()


def test_human_review_dashboard_controls_are_authenticated_csrf_and_idempotency_protected():
    import inspect
    from browser_dashboard.main import HTML, review_auction_scenario, index
    assert "Approve for shadow tracking" in HTML
    assert 'data-review-decision="REJECT"' in HTML
    assert "__AIE_CSRF_TOKEN__" in HTML
    source=inspect.getsource(review_auction_scenario)
    assert "_validate_aie_csrf(request,_username)" in source
    assert "Idempotency-Key" in source
    assert "ON CONFLICT (idempotency_key) DO NOTHING" in source
    assert "SCENARIO_CARD_ALREADY_REVIEWED" in source
    assert "APPROVE_TRACK_SHADOW" in source and "REJECT" in source
    assert "AIE_HUMAN_REVIEW_DATABASE_URL" in inspect.getsource(_validated_aie_human_review_database_url)


def test_aie_human_review_buttons_use_document_delegation_and_resilient_post_feedback():
    from browser_dashboard.main import HTML

    # The scenario cards are replaced via innerHTML during polling, so the handler
    # must be delegated from a persistent root rather than bound to transient buttons.
    assert "document.addEventListener('click',async event=>" in HTML
    assert "event.target.closest('.scenario-review-button')" in HTML
    assert "document.querySelectorAll('.scenario-review-button').forEach(button=>" not in HTML
    # UUID generation must work where crypto.randomUUID is unavailable.
    assert "typeof window.crypto.randomUUID==='function'" in HTML
    assert "'aie-'+Date.now().toString(36)+'-'+Math.random().toString(36).slice(2)" in HTML
    # Ensure cookie-compatible same-origin POST carries both anti-CSRF and idempotency headers.
    assert "method:'POST'" in HTML
    assert "'X-AIE-CSRF-Token':csrfToken" in HTML
    assert "'Idempotency-Key':idempotencyKey" in HTML
    assert "credentials:'same-origin'" in HTML
    assert "body:JSON.stringify({decision:decision,idempotency_key:idempotencyKey})" in HTML
    # User-visible in-flight and failure feedback is asserted to guard regressions.
    assert "button.textContent='Saving...'" in HTML
    assert "Review not recorded:" in HTML
    assert "window.alert(message.textContent)" in HTML
    assert "Recorded '+result.decision" in HTML


def test_aie_human_review_writer_resolves_ipv4_and_uses_existing_neon_tls_policy(monkeypatch):
    import socket
    from browser_dashboard import main as dashboard

    url = (
        "postgresql://aie_human_review_login:secret@"
        + "ep-quiet-fire-aonmrr31-pooler.c-2.ap-southeast-1.aws.neon.tech"
        + "/amt_research"
    )
    monkeypatch.setenv("AIE_HUMAN_REVIEW_DATABASE_URL", url)

    resolution_calls = []
    def fake_getaddrinfo(host, port, family, socktype):
        resolution_calls.append((host, port, family, socktype))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.43", port))]

    connect_calls = {}
    class Result:
        def __init__(self, value):
            self.value = value
        def fetchone(self):
            return self.value

    class Connection:
        def execute(self, query):
            connect_calls.setdefault("queries", []).append(query)
            if "current_database()" in query:
                return Result({
                    "db": "amt_research",
                    "usr": "aie_human_review_login",
                    "su": "aie_human_review_login",
                })
            if query == "SHOW transaction_read_only":
                return Result({"transaction_read_only": "off"})
            raise AssertionError("Unexpected query: "+query)
        def close(self):
            connect_calls["closed"] = True

    def fake_connect(connection_url, **kwargs):
        connect_calls["url"] = connection_url
        connect_calls["kwargs"] = kwargs
        return Connection()

    monkeypatch.setattr(dashboard.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(dashboard.psycopg, "connect", fake_connect)

    connection = dashboard._connect_aie_human_review_writer()

    assert connection is not None
    assert resolution_calls == [
        (
            "ep-quiet-fire-aonmrr31-pooler.c-2.ap-southeast-1.aws.neon.tech",
            5432,
            socket.AF_INET,
            socket.SOCK_STREAM,
        )
    ]
    assert connect_calls["url"] == url
    assert connect_calls["kwargs"]["hostaddr"] == "192.0.2.43"
    assert connect_calls["kwargs"]["sslmode"] == "verify-full"
    assert connect_calls["kwargs"]["sslrootcert"] == certifi.where()
    assert connect_calls["kwargs"]["row_factory"] is dashboard.dict_row
    assert "current_database()" in connect_calls["queries"][0]
    assert "SHOW transaction_read_only" in connect_calls["queries"][1]


def test_shadow_trade_manager_panel_and_approval_admission_retry_are_wired():
    from browser_dashboard.main import HTML
    assert 'id="btc-shadow-trade-manager"' in HTML
    assert 'id="shadow-trade-pending-reviews"' in HTML
    assert "shadow-admit-review" in HTML
    assert "/api/auction-intelligence/shadow-trades/pending-reviews" in HTML
    for state in ("APPROVED_NEEDS_ENTRY_PLAN","PENDING_ENTRY","ACTIVE","PAUSED_DATA_GAP",
                  "CLOSED_TARGET","CLOSED_INVALIDATED","CLOSED_HUMAN","EXPIRED"):
        assert state in HTML
    assert "shadow-entry-plan" in HTML
    assert "SYSTEM_SHADOW_ENTRY" in HTML and "NEXT_ELIGIBLE_30M_BAR_OPEN" in HTML
    assert "HUMAN_ACTUAL_ENTRY" in HTML and "HUMAN_REPORTED_NOT_BROKER_VERIFIED" in HTML
    assert "shadow-manual-close" in HTML and "shadow-events-toggle" in HTML
    assert "Review recorded — trade admission pending" in HTML
    assert "scenario-admit-retry" in HTML
    assert "/api/auction-intelligence/shadow-trades/admit" in HTML


def test_aie_scenario_cards_emphasize_active_states_and_mute_not_met_cards():
    from browser_dashboard.main import HTML
    assert ".mentor-scenario-card.scenario-not-met{opacity:.58" in HTML
    assert ".mentor-scenario-card.scenario-active-conditional{border:1px solid #36c7d5" in HTML
    assert "item.status==='NOT_MET'?' scenario-not-met'" in HTML
    assert "item.status==='CONDITIONAL'?' scenario-active-conditional'" in HTML
    assert "data-scenario-status=" in HTML


def test_shadow_pending_reviews_are_limited_to_active_session_or_recent_four_hours():
    from browser_dashboard.main import HTML
    assert "function filterCurrentAuctionPendingReviews(pending, report, nowMs)" in HTML
    assert "const cutoff=now-4*60*60*1000" in HTML
    assert "report.auction_start?Date.parse(report.auction_start):NaN" in HTML
    assert "review.reviewed_at" in HTML and "review.candle_open" in HTML
    assert "return withinRecentWindow||belongsToActiveSession" in HTML
    assert "filterCurrentAuctionPendingReviews(pending,latestAieTimingReport,Date.now())" in HTML
    assert "No recent approved reviews awaiting admission." in HTML



def test_btc_open_interest_chart_shows_ten_nearest_strikes_each_side_of_cmp_with_spaced_rows():
    import json
    import subprocess
    from browser_dashboard.main import HTML

    start = HTML.index("function compactBtcOiStrikeChart(")
    end = HTML.index("\nasync function refreshOptionsOi()", start)
    helper = HTML[start:end]
    harness = r"""
const vm = require('node:vm');
const svg = ['<svg viewBox="0 0 1000 1100">',
  '<text class="oi-axis-label" x="500" y="18">HEADER</text>',
  '<line class="oi-cmp-line" x1="18" y1="500" x2="982" y2="500"/>',
  '<rect class="oi-cmp-tag" x="850" y="488" width="132" height="22"/>',
  '<text class="oi-cmp-text" x="916" y="504">CMP $100,000</text>'];
for(let strike=115000;strike>=85000;strike-=1000){
  const center=56+(115000-strike)/1000*32;
  svg.push('<rect class="oi-call-bar" x="500" y="'+(center-9).toFixed(2)+'" width="100" height="18"/>');
  svg.push('<rect class="oi-put-bar" x="400" y="'+(center-9).toFixed(2)+'" width="100" height="18"/>');
  svg.push('<rect class="oi-change-pill call" x="610" y="'+(center-9).toFixed(2)+'" width="82" height="18"/>');
  svg.push('<text class="oi-change-text call" x="651" y="'+(center+4).toFixed(2)+'">+14.6 BTC</text>');
  svg.push('<text class="oi-strike-label" x="500" y="'+(center-7).toFixed(2)+'" text-anchor="middle">'+strike.toLocaleString('en-US')+'</text>');
}
svg.push('</svg>');
const context={svg:svg.join('')};
vm.runInNewContext(__HELPER__+';result=compactBtcOiStrikeChart(svg,100000)',context);
const result=context.result;
const labels=[...result.matchAll(/<text class="oi-strike-label"[^>]*>([\d,]+)<\/text>/g)].map(m=>Number(m[1].replace(/,/g,'')));
if(labels.length!==21)throw new Error('expected 21 strikes, got '+labels.length);
if(labels[0]!==110000||labels[10]!==100000||labels[20]!==90000)throw new Error('wrong CMP window/order '+labels.join(','));
if(labels.some((value,index)=>index&&labels[index-1]<=value))throw new Error('strikes are not descending');
const centers=[...result.matchAll(/<text class="oi-strike-label" x="500" y="([\d.]+)"/g)].map(m=>Number(m[1])+7);
if(centers.some((value,index)=>index&&Math.abs((value-centers[index-1])-32)>0.01))throw new Error('strike rows are not evenly spaced by 32px');
const cmp=result.match(/<line class="oi-cmp-line"[^>]*y1="([\d.]+)"/);
if(!cmp||Number(cmp[1])!==376)throw new Error('CMP line is not centered on equal strike');
if(!result.includes('viewBox="0 0 1000 750"'))throw new Error('SVG height was not compacted');
if((result.match(/oi-change-text call/g)||[]).length!==21)throw new Error('change badges were not retained for visible rows');
"""
    harness = harness.replace("__HELPER__", json.dumps(helper))
    result = subprocess.run(["node", "-e", harness], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr or result.stdout


class DashboardDockerPortTests(unittest.TestCase):
    def test_dashboard_container_respects_runtime_port_with_default(self):
        from pathlib import Path
        content = (Path(__file__).resolve().parents[1] / "browser_dashboard" / "Dockerfile").read_text()
        self.assertIn("${PORT:-8080}", content)
        self.assertIn('CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080}"]', content)



def test_aie_learner_first_mentor_summary_and_shared_scenario_evidence_are_rendered():
    from browser_dashboard.main import HTML
    for element_id in (
        'id="aie-learning-brief"', 'id="aie-learning-title"',
        'id="aie-learning-summary"', 'id="aie-learning-location"',
        'id="aie-learning-meaning"', 'id="aie-learning-watch"',
        'id="aie-learning-caution"', 'id="aie-shared-evidence"',
    ):
        assert element_id in HTML
    assert "function renderAieLearningBrief(report,current)" in HTML
    assert "INSIDE_VALUE_BALANCED" in HTML
    assert "ACCEPTED_OUTSIDE_VALUE" in HTML
    assert "Market structure is assessed independently from auction location." in HTML
    assert "Profile caveat:" in HTML
    assert "developing TPO profile is provisional" in HTML
    assert "Developing Phase 1B TPO" not in HTML
    assert "Earlier outside-value excursions are shown separately" in HTML
    assert "The latest close is compared with developing value" in HTML




def test_aie_refresh_renders_learner_and_scenarios_without_temporal_dead_zone():
    import json
    import subprocess
    from browser_dashboard.main import HTML

    refresh_start = HTML.index("async function refreshAuctionIntelligence(){")
    refresh_end = HTML.index("\n}\n", refresh_start) + 3
    refresh_source = HTML[refresh_start:refresh_end]
    learner_start = HTML.index("function normalizeAieLearnerText(value){")
    learner_end = HTML.index("\n}\n", learner_start) + 3
    learner_source = HTML[learner_start:learner_end]

    report = {
        "report_id": 62, "symbol": "BTCUSD", "mentor_state": "PRICE_WITHIN_DEVELOPING_VALUE",
        "observer_version": "AIE_PHASE1B_0.2", "candle_close": "2026-12-11T13:00:00Z",
        "candle_open": "2026-12-11T12:30:00Z", "generated_at": "2026-12-11T13:03:20Z",
        "source_cutoff": "2026-12-11T13:00:00Z", "narrative": "Auction narrative fixture",
        "live_freshness": {"status": "CURRENT", "age_minutes": 14.84, "threshold_minutes": 45},
        "data_quality": {"freshness": "CURRENT", "oi_alignment": "PASS",
                         "price_ohlc_quality": "PASS", "sequence_quality": "PASS"},
        "evidence": {"auction": {"current": {
            "last_close": 46739.5, "session_low": 46180, "session_high": 47458,
            "price_location": "WITHIN_DEVELOPING_VALUE", "price_change_pct_from_open": -0.36,
            "completed_bars": 26,
            "developing_profile": {"method": "range_overlap_tpo_prototype_v1",
                                   "poc": {"low": 46800, "high": 46850},
                                   "vah": 47050, "val": 46500},
            "location_episode": {"label": "Inside developing value", "state": "WITHIN_DEVELOPING_VALUE"},
            "auction_state": {"state": "ACCEPTED_OUTSIDE_VALUE",
                              "latest_location": "BELOW_DEVELOPING_VALUE",
                              "acceptance_rule": "Two same-side completed closes outside value."},
            "market_structure": {
                "condition": "LOWER_HIGHS_LOWER_LOWS",
                "condition_label": "Lower highs / lower lows",
                "last_change": "Confirmed structural high 47,000.00.",
                "next_observation": "Watch for a completed 30m close below the reaction low.",
                "developing_high": {"price": 47_100, "reaction_reference": 46_500, "opposing_swing": 46_800},
                "developing_low": None,
                "confirmed_highs": [{"price": 47_000}],
                "confirmed_lows": [{"price": 46_000}],
                "events": [{"type": "CONFIRMED_STRUCTURAL_HIGH", "price": 47_000,
                            "confirmation_reason": "Confirmed after a later completed close.",
                            "confirmation_candle_close": "2026-12-11T13:30:00Z"},
                           {"type": "CANDIDATE_HIGH_STARTED", "price": 47_100}]
            },
            "conditional_scenarios": []
        }}},
        "hypotheses": [], "scenario_card_records": []
    }
    harness = r"""
const vm = require('node:vm');
const payload = {report: __REPORT__, disagreements: [], notice: 'Independent observer'};
const elements = new Map();
const document = {
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, {textContent: '', innerHTML: ''});
    return elements.get(id);
  },
  addEventListener() {}
};
const context = {
  document,
  fetch: async () => ({ok: true, json: async () => payload}),
  refreshShadowTradeManager: async () => {},
  buildAieBarTiming: () => ({expectedCloseMs: Date.now(), workflowAtMs: Date.now()}),
  aieIstAndUtcStamp: () => 'time',
  renderAieBarTiming: () => {},
  escHtml: value => String(value ?? ''),
  shadowTradeRequestKey: () => 'test-key',
  shadowTradePost: async () => ({}),
  window: {AIE_CSRF_TOKEN: 'test-token', crypto: {randomUUID: () => 'test-uuid'}},
  setInterval: () => {},
  Date, Math, JSON, Array, String, Number, Object, Promise
};
vm.createContext(context);
const execution = vm.runInContext(__LEARNER__ + '\n' + __REFRESH__ + '\nrefreshAuctionIntelligence()', context);
Promise.resolve(execution).then(() => {
  const get = id => context.document.getElementById(id);
  if (!get('aie-learning-summary').textContent.includes('46,739.5'))
    throw new Error('learner summary was not populated');
  if (!get('aie-learning-location').textContent.includes('Below developing value'))
    throw new Error('learner location was not populated');
  if (!get('aie-learning-title').textContent.includes('Accepted outside value'))
    throw new Error('auction state was not populated');
  if (!get('aie-learning-meaning').textContent.includes('Lower highs / lower lows'))
    throw new Error('independent market structure was not populated');
  if (!get('aie-learning-watch').textContent.includes('completed 30m close'))
    throw new Error('next structural observation was not populated');
  if (!get('aie-learning-watch-detail').textContent.includes('47,000'))
    throw new Error('last confirmed high reference was not shown');
  if (!get('aie-learning-watch-detail').textContent.includes('46,000'))
    throw new Error('last confirmed low reference was not shown');
  if (!get('aie-learning-meaning-detail').textContent.includes('inside today’s developing value'))
    throw new Error('location and structure distinction was not explained');
  if (!get('aie-learning-watch-detail').textContent.includes('required to confirm that high'))
    throw new Error('candidate swing confirmation was not explained');
  if (get('aie-learning-watch-detail').textContent.includes('&#x54;he'))
    throw new Error('learner-facing structural text contains an encoded initial character');
  if (context.normalizeAieLearnerText('&#x54;he high at 47,117.5') !== 'The high at 47,117.5')
    throw new Error('known encoded initial character was not normalized at the learner text boundary');
  if (!get('aie-learning-caution').textContent.includes('range_overlap_tpo_prototype_v1'))
    throw new Error('prototype caveat was not populated');
  if (!get('aie-structural-events-list').innerHTML.includes('Confirmed structural high'))
    throw new Error('structural event was not rendered');
  if (get('aie-structural-events-list').innerHTML.includes('Developing candidate high'))
    throw new Error('non-meaningful candidate event was shown in the event feed');
  if (get('aie-scenarios').innerHTML.includes('EDGE FADE'))
    throw new Error('legacy directional scenario was still rendered');
  if (!get('aie-shared-evidence').innerHTML.includes('No shared evidence provenance supplied.'))
    throw new Error('legacy scenario evidence was not correctly isolated from observer events');
  if (get('aie-status').textContent.includes('unavailable:'))
    throw new Error('refresh entered its error handler: ' + get('aie-status').textContent);
}).catch(error => { process.stderr.write(error.stack || String(error)); process.exit(1); });
"""
    harness = (harness.replace("__REPORT__", json.dumps(report))
               .replace("__LEARNER__", json.dumps(learner_source))
               .replace("__REFRESH__", json.dumps(refresh_source)))
    result = subprocess.run(["node", "-e", harness], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr or result.stdout

def test_aie_observer_does_not_render_legacy_directional_scenario_copy():
    from browser_dashboard.main import HTML
    assert "STRUCTURAL EVENTS · OBSERVATION ONLY" in HTML
    assert "No trade instructions or shadow admissions are generated here." in HTML
    assert "Separate shadow scenario review · legacy human-review workflow" in HTML
    assert "Approve for shadow tracking" in HTML
    assert "Approval does not place an order or use real capital." in HTML
    assert "<summary>Technical references · evidence and qualification</summary>" in HTML
