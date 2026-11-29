from datetime import date,datetime,timezone
from options_oi.nifty_context import build_nifty_context
from scripts.collect_nifty_options import parse_expiry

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
