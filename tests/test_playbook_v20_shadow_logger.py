from datetime import datetime, timedelta, timezone

from amt_engine.playbook_v20_shadow_logger import (
    _json_safe,
    _option_snapshot,
    _xaut_candidate_a_signal,
)


def candle(open_, high, low, close):
    return {"open": open_, "high": high, "low": low, "close": close}


def test_xaut_candidate_a_applies_directional_futures_oi_filter():
    profile = {"vah": 110, "val": 100, "poc": 105}
    wall = {"put_wall_doi": 0, "call_wall_doi": 0}
    long_signal = _xaut_candidate_a_signal(
        candle(104, 106, 101, 105), candle(104, 106, 99, 102),
        profile, 2, 0.01, -5, wall,
    )
    assert long_signal is not None and long_signal.side == "LONG"
    short_signal = _xaut_candidate_a_signal(
        candle(105, 109, 103, 105), candle(109, 111, 106, 108),
        profile, 2, -0.01, 5, wall,
    )
    assert short_signal is not None and short_signal.side == "SHORT"
    assert _xaut_candidate_a_signal(
        candle(104, 106, 101, 105), candle(104, 106, 99, 102),
        profile, 2, 0.01, 5, wall,
    ) is None


def test_btc_options_snapshot_uses_rank_two_skew_and_separate_wall_rank():
    ts = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    previous_ts = ts - timedelta(minutes=30)
    expiry0 = ts + timedelta(hours=1)
    expiry1 = ts + timedelta(days=1)
    rows = []

    def add(snapshot, expiry, product, side, delta, iv, oi, strike):
        rows.append({
            "snapshot_ts": snapshot, "expiry_ts": expiry, "product_id": product,
            "contract_type": "call_options" if side == "CALL" else "put_options",
            "delta": delta, "mark_iv": iv, "oi_btc": oi, "strike_price": strike,
        })

    # Previous snapshot has lower OI and a higher front-expiry ATM IV.
    add(previous_ts, expiry0, 1, "CALL", 0.5, 1.3, 10, 100)
    add(previous_ts, expiry0, 2, "PUT", -0.5, 1.3, 10, 100)
    add(previous_ts, expiry1, 3, "CALL", 0.1, 0.3, 10, 100)
    add(previous_ts, expiry1, 4, "CALL", 0.4, 0.4, 10, 101)
    add(previous_ts, expiry1, 5, "PUT", -0.1, 0.4, 10, 100)
    add(previous_ts, expiry1, 6, "PUT", -0.4, 0.5, 10, 99)

    add(ts, expiry0, 1, "CALL", 0.5, 1.2, 20, 100)
    add(ts, expiry0, 2, "PUT", -0.5, 1.2, 20, 100)
    add(ts, expiry1, 3, "CALL", 0.1, 0.3, 20, 100)
    add(ts, expiry1, 4, "CALL", 0.4, 0.4, 20, 101)
    add(ts, expiry1, 5, "PUT", -0.1, 0.4, 20, 100)
    add(ts, expiry1, 6, "PUT", -0.4, 0.5, 20, 99)

    result = _option_snapshot(rows, "BTCUSD", ts + timedelta(minutes=1))
    assert result["metrics"][2]["rr25"] is not None
    assert result["metrics"][2]["rr25"] < 0
    assert result["metrics"][1]["atm_iv"] == 1.2
    assert result["previous_atm_iv_0dte"] == 1.3
    assert result["wall_features"](2)["call_wall_doi"] == 10


def test_shadow_event_json_serialization_handles_datetimes_and_decimal_values():
    from decimal import Decimal
    value = _json_safe({"time": datetime(2026, 12, 5, tzinfo=timezone.utc),
                        "value": Decimal("1.2500")})
    assert value == {"time": "2026-12-05T00:00:00+00:00", "value": "1.2500"}
