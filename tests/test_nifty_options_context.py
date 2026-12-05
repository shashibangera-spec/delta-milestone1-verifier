import pytest
from datetime import date,datetime,timezone
from options_oi.nifty_context import build_nifty_context
from scripts.collect_nifty_options import parse_expiry,_within_market_hours

def sample():
    exp=date(2026,12,1); ts=datetime(2026,12,1,10,tzinfo=timezone.utc)
    snap=datetime(2026,11,30,5,tzinfo=timezone.utc); rows=[]
    for strike in range(24000,24210,10):
        for side,oi,iv in (("CE",10000+strike,12.0),("PE",9000+strike,14.0)):
            rows.append({"expiry_date":exp,"expiry_ts":ts,"strike_price":strike,
              "option_type":side,"open_interest":oi,"implied_volatility":iv})
    return rows,snap

def test_local_metrics_and_otm_ten_strike_iv():
    rows,snap=sample(); out=build_nifty_context(rows,24100,snap)
    assert out["status"]=="READY" and out["metrics"]["local_pcr"]>0
    assert out["metrics"]["otm_iv_skew"]==-2.0
    assert out["metrics"]["otm_call_iv_count"]==10 and out["metrics"]["otm_put_iv_count"]==10

def test_missing_chain_is_unavailable_not_zero():
    assert build_nifty_context([],24100,datetime.now(timezone.utc))["status"]=="UNAVAILABLE"

def test_nse_expiry_format():
    assert parse_expiry("01-Dec-2026")==date(2026,12,1)

def test_oi_change_requires_matching_baseline_and_threshold():
    rows,snap=sample(); prior=[dict(r,open_interest=r["open_interest"]-6000) for r in rows]
    out=build_nifty_context(rows,24100,snap,{"30m":prior})
    assert len([x for x in out["changes"] if x["baseline"]=="30m"])==len(rows)


def test_nifty_market_hours_include_five_minute_closing_grace():
    from zoneinfo import ZoneInfo
    ist=ZoneInfo("Asia/Kolkata")
    assert _within_market_hours(datetime(2026,12,1,15,30,tzinfo=ist))
    assert _within_market_hours(datetime(2026,12,1,15,35,tzinfo=ist))
    assert _within_market_hours(datetime(2026,12,1,15,46,tzinfo=ist))
    assert _within_market_hours(datetime(2026,12,1,15,50,tzinfo=ist))
    assert not _within_market_hours(datetime(2026,12,1,15,50,1,tzinfo=ist))
    assert not _within_market_hours(datetime(2026,12,5,10,0,tzinfo=ist))
    assert not _within_market_hours(datetime(2026,12,1,9,14,tzinfo=ist))


def test_nifty_30m_baseline_query_has_bounded_freshness_window():
    import inspect
    from browser_dashboard.main import load_nifty_options_context
    source=inspect.getsource(load_nifty_options_context)
    assert "snapshot_ts >= latest.ts - interval '45 minutes'" in source
    assert "snapshot_ts <= latest.ts - interval '20 minutes'" in source


def test_black76_greeks_return_signed_forward_delta_and_positive_gamma():
    from options_oi.nifty_context import black76_greeks
    call = black76_greeks(24100, 24100, 0.25, 7/365, 1.0, "CE")
    put = black76_greeks(24100, 24100, 0.25, 7/365, 1.0, "PE")
    assert call["delta"] == pytest.approx(0.5, abs=0.01)
    assert put["delta"] == pytest.approx(-0.5, abs=0.01)
    assert call["gamma"] > 0
    assert put["gamma"] == pytest.approx(call["gamma"])


def test_synthetic_forward_uses_three_or_more_matched_put_call_pairs():
    from options_oi.nifty_context import derive_synthetic_forward
    rows = []
    for strike, call, put in ((100, 5, 3), (101, 4, 3), (102, 2, 2)):
        rows.extend([
            {"strike_price": strike, "option_type": "CE", "last_price": call},
            {"strike_price": strike, "option_type": "PE", "last_price": put},
        ])
    forward = derive_synthetic_forward(rows, 102)
    assert forward["forward"] == pytest.approx(102)
    assert forward["matched_strikes"] == 3
    assert forward["method"] == "PUT_CALL_PARITY_ZERO_CARRY_INDICATIVE"


def test_25_delta_skew_and_top_two_gamma_oi_walls_use_bracketed_greeks():
    expiry = date(2026, 12, 8)
    expiry_ts = datetime(2026, 12, 8, 10, tzinfo=timezone.utc)
    snap = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
    rows = []
    for strike, call_delta, put_delta, call_iv, put_iv, call_oi, put_oi in (
        (24000, 0.10, -0.10, 18, 20, 1000, 1200),
        (24100, 0.25, -0.25, 19, 22, 2000, 2200),
        (24200, 0.40, -0.40, 20, 24, 1500, 1600),
    ):
        rows.extend([
            {"expiry_date": expiry, "expiry_ts": expiry_ts, "strike_price": strike,
             "option_type": "CE", "open_interest": call_oi, "implied_volatility": call_iv,
             "synthetic_delta": call_delta, "synthetic_gamma": 0.01},
            {"expiry_date": expiry, "expiry_ts": expiry_ts, "strike_price": strike,
             "option_type": "PE", "open_interest": put_oi, "implied_volatility": put_iv,
             "synthetic_delta": put_delta, "synthetic_gamma": 0.02},
        ])
    prior = [dict(row, open_interest=row["open_interest"] - 100) for row in rows]
    out = build_nifty_context(rows, 24100, snap, {"30m": prior})
    assert out["metrics"]["rr25"] == pytest.approx(-3.0)
    assert len(out["metrics"]["call_gex_walls"]) == 2
    assert len(out["metrics"]["put_gex_walls"]) == 2
    assert out["metrics"]["call_gex_walls"][0]["status"] == "HOLDING"
    assert out["metrics"]["put_gex_walls"][0]["status"] == "HOLDING"
    assert out["metrics"]["max_pain_label"] == "Expiry Reference / OI-Derived Estimate"


def test_chain_enrichment_persists_black76_delta_gamma_and_parity_forward_metadata():
    from options_oi.nifty_context import enrich_nifty_chain_with_greeks
    snapshot = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    expiry_ts = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
    rows = []
    for strike, call, put in ((100, 5, 3), (101, 4, 3), (102, 2, 2)):
        rows.extend([
            {"strike_price": strike, "option_type": "CE", "last_price": call,
             "implied_volatility": 25.0},
            {"strike_price": strike, "option_type": "PE", "last_price": put,
             "implied_volatility": 25.0},
        ])
    enriched = enrich_nifty_chain_with_greeks(rows, 102, expiry_ts, snapshot)
    assert len(enriched) == 6
    assert all(row["synthetic_forward"] == pytest.approx(102) for row in enriched)
    assert all(row["synthetic_forward_pair_count"] == 3 for row in enriched)
    assert all(row["synthetic_delta"] is not None for row in enriched)
    assert all(row["synthetic_gamma"] > 0 for row in enriched)
    assert all(row["greeks_method"] == "BLACK76_PUT_CALL_PARITY_ZERO_CARRY_INDICATIVE" for row in enriched)
