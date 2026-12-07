from datetime import datetime, timezone

import pytest

from amt_engine.playbook_v20 import (
    build_btc_candidate_b_plus_signal,
    build_tpo_profile,
    display_slope_label,
    evaluate_exit,
    fee_r,
    interpolate_25d,
    risk_reversal_25d,
    slope_context,
    wilder_atr,
)


def candle(open_, high, low, close):
    return {"open": open_, "high": high, "low": low, "close": close}


def test_wilder_atr_uses_sma_seed_then_recursive_smoothing():
    bars = [candle(100, 101, 100, 100.5) for _ in range(20)]
    bars.append(candle(100.5, 121.5, 100.5, 121))
    values = wilder_atr(bars)
    assert values[:19] == [None] * 19
    assert values[19] == pytest.approx(1.0)
    assert values[20] == pytest.approx(2.0)


def test_slope_context_uses_green_red_and_flat_thresholds():
    bars = []
    close = 100.0
    for i in range(24):
        close += 1.0
        bars.append(candle(close - 0.5, close + 0.5, close - 1.0, close))
    values = slope_context(bars)
    assert values[-1]["regime"] == "GREEN"
    assert values[-1]["norm_slope"] > 0.12
    assert display_slope_label("FLAT") == "YELLOW"


def test_25_delta_interpolation_is_bracketed_and_never_extrapolates():
    assert interpolate_25d([(0.10, 0.20), (0.40, 0.50)]) == pytest.approx(0.35)
    assert interpolate_25d([(0.30, 0.20), (0.40, 0.50)]) is None
    assert risk_reversal_25d([(0.10, 0.20), (0.40, 0.50)],
                             [(0.10, 0.30), (0.40, 0.60)]) == pytest.approx(-10.0)


def test_tpo_profile_uses_full_candle_range_and_70_percent_value_area():
    bars = [candle(100, 102, 99, 101), candle(101, 103, 100, 102)]
    profile = build_tpo_profile(bars, row_size=1.0, value_area_pct=0.70)
    assert profile["observed_bars"] == 2
    assert profile["total_tpos"] == 8
    assert profile["val"] <= profile["poc"] <= profile["vah"]


def test_regime_c_post_washout_has_priority_over_extreme_skew_guard():
    signal = build_btc_candidate_b_plus_signal(
        previous=candle(110, 108, 95, 105),
        current=candle(104, 108, 102, 107),
        previous_two=candle(111, 112, 100, 110),
        profile={"vah": 120, "val": 90, "poc": 105},
        atr=2, ema=106, norm_slope=0.01, futures_oi_delta=-100,
        futures_oi_change_2bar_pct=-0.12, atm_iv_0dte=1.20,
        previous_atm_iv_0dte=1.25, rr25_1dte=-25,
        wall_features={"put_wall_doi": -50, "call_wall_doi": -50},
        developing_dval=110, developing_dvah=115,
    )
    assert signal is not None
    assert signal.regime == "C_POST_WASHOUT"
    assert signal.side == "LONG"
    assert signal.skew_expiry_rank is None
    assert signal.max_hold_bars == 6
    assert signal.stop_price == pytest.approx(93)
    assert signal.target_price == pytest.approx(110)


def test_regime_a_b_plus_guard_blocks_extreme_put_panic_at_minus_ten():
    args = dict(
        previous=candle(90, 92, 88, 89),
        current=candle(91, 96, 89, 95),
        previous_two=candle(92, 93, 89, 90),
        profile={"vah": 110, "val": 90, "poc": 100},
        atr=2, ema=94, norm_slope=0.0, futures_oi_delta=1,
        futures_oi_change_2bar_pct=0.0, atm_iv_0dte=0.8,
        previous_atm_iv_0dte=0.82, rr25_1dte=-10.0,
        wall_features={"put_wall_doi": 0, "call_wall_doi": 0},
    )
    assert build_btc_candidate_b_plus_signal(**args) is None
    args["rr25_1dte"] = -9.9
    signal = build_btc_candidate_b_plus_signal(**args)
    assert signal is not None and signal.regime == "A_TRAP_RECLAIM"
    assert signal.side == "LONG"
    assert signal.skew_expiry_rank == 2


def test_regime_b_trend_breakout_is_session_agnostic_and_uses_rank_two_skew():
    signal = build_btc_candidate_b_plus_signal(
        previous=candle(111, 113, 110, 112),
        current=candle(112, 114, 111, 113),
        previous_two=candle(110, 112, 109, 111),
        previous_three=candle(107, 110, 106, 108),
        profile={"vah": 110, "val": 100, "poc": 105},
        atr=2, ema=111, norm_slope=0.2, futures_oi_delta=5,
        futures_oi_change_2bar_pct=0.01, atm_iv_0dte=0.7,
        previous_atm_iv_0dte=0.72, rr25_1dte=6,
        wall_features={"put_wall_doi": 2, "call_wall_doi": 2},
        value_step="OVERLAP", wall_expiry_rank=2,
    )
    assert signal is not None
    assert signal.regime == "B_TREND_BREAKOUT"
    assert signal.side == "LONG"
    assert signal.skew_expiry_rank == 2
    assert signal.wall_expiry_rank == 2
    assert signal.max_hold_bars == 12


def test_exit_stop_precedes_target_and_fee_uses_both_actual_leg_notionals():
    trade = {"side": "LONG", "stop_price": 95, "target_price": 105,
             "regime": "A_TRAP_RECLAIM", "max_hold_bars": 8}
    exit_info = evaluate_exit(trade, candle(100, 106, 94, 101))
    assert exit_info["exit_reason"] == "STOP_FIRST_AMBIGUOUS"
    maker_expected = ((100 * 0.0002 + 110 * 0.0002) * 1.18) / 5
    taker_expected = ((100 * 0.00059 + 110 * 0.00059) * 1.18) / 5
    assert fee_r(100, 110, 5) == pytest.approx(maker_expected)
    assert fee_r(100, 110, 5, fee_mode="TAKER") == pytest.approx(taker_expected)
    assert fee_r(100, 110, 5, round_trip_rate=0.0004) == pytest.approx(maker_expected)



def test_regime_b_requires_three_consecutive_closes_outside_value_area():
    args = dict(
        previous=candle(111, 113, 110, 112),
        current=candle(112, 114, 111, 113),
        previous_two=candle(110, 112, 109, 111),
        previous_three=candle(107, 110, 106, 108),
        profile={"vah": 110, "val": 100, "poc": 105},
        atr=2, ema=111, norm_slope=0.2, futures_oi_delta=5,
        futures_oi_change_2bar_pct=0.01, atm_iv_0dte=0.7,
        previous_atm_iv_0dte=0.72, rr25_1dte=6,
        wall_features={"put_wall_doi": 2, "call_wall_doi": 2},
        value_step="OVERLAP", wall_expiry_rank=2,
    )
    accepted = build_btc_candidate_b_plus_signal(**args)
    assert accepted is not None and accepted.regime == "B_TREND_BREAKOUT"
    args["previous_two"] = candle(108, 110, 106, 109)
    rejected = build_btc_candidate_b_plus_signal(**args)
    assert rejected is None
