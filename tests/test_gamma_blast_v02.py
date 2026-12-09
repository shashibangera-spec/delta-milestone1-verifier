from datetime import datetime, timedelta, timezone

from options_oi.gamma_blast_v02 import OI_REBUILD_BTC, rolling_profile, rolling_value_step

UTC = timezone.utc


def _bars(start, low, high):
    return [{"candle_time": start + timedelta(minutes=30 * i),
             "low_value": low, "high_value": high} for i in range(16)]


def test_v02_oi_threshold_remains_exactly_15_btc_without_lot_scaling():
    assert OI_REBUILD_BTC == 15.0


def test_rolling_value_area_steps_up_when_both_val_and_vah_rise():
    close = datetime(2026, 12, 9, 12, tzinfo=UTC)
    prior = _bars(close - timedelta(hours=16), 60000, 60100)
    current = _bars(close - timedelta(hours=8), 61000, 61100)
    step, evidence = rolling_value_step(current, prior, close)
    assert step == "VALUE STEPPED UP"
    assert evidence["current_8h"]["val"] > evidence["prior_8h"]["val"]
    assert evidence["current_8h"]["vah"] > evidence["prior_8h"]["vah"]


def test_rolling_value_area_steps_down_when_both_val_and_vah_fall():
    close = datetime(2026, 12, 9, 12, tzinfo=UTC)
    prior = _bars(close - timedelta(hours=16), 61000, 61100)
    current = _bars(close - timedelta(hours=8), 60000, 60100)
    step, evidence = rolling_value_step(current, prior, close)
    assert step == "VALUE STEPPED DOWN"
    assert evidence["current_8h"]["val"] < evidence["prior_8h"]["val"]
    assert evidence["current_8h"]["vah"] < evidence["prior_8h"]["vah"]


def test_rolling_profile_rejects_missing_bars_or_bad_values():
    close = datetime(2026, 12, 9, 12, tzinfo=UTC)
    prior = _bars(close - timedelta(hours=16), 60000, 60100)
    current = _bars(close - timedelta(hours=8), 61000, 61100)
    assert rolling_value_step(current[:-1], prior, close)[0] == "UNAVAILABLE"
    bad = [dict(row) for row in current]
    bad[0]["high_value"] = float("nan")
    assert rolling_profile(bad) is None


def test_v02_source_enforces_snapshot_asof_lock_and_separate_ledger():
    from pathlib import Path
    source = (Path(__file__).parents[1] / "options_oi/gamma_blast_v02.py").read_text()
    assert "snapshot_ts <= %s" in source
    assert "gamma_blast_v2_shadow_trades" in source
    assert "0.001" not in source


def test_v02_partial_exit_closes_half_original_qty_at_4r_once():
    from options_oi.gamma_blast_v02 import partial_exit_qty

    assert partial_exit_qty(2.0, 3.99, 0.0) == 0.0
    assert partial_exit_qty(2.0, 4.0, 0.0) == 1.0
    assert partial_exit_qty(2.0, 10.0, 1.0) == 0.0
    assert partial_exit_qty(2.0, 4.0, 0.5) == 0.0


def test_v02_open_trade_evaluator_persists_partial_exit_and_realized_r():
    from pathlib import Path
    source = (Path(__file__).parents[1] / "options_oi/gamma_blast_v02.py").read_text()
    assert "partial_exit_qty(qty, mark_r_full, partial_qty)" in source
    assert "remaining = max(0.0, qty - partial_qty)" in source
    assert "partial_exit_price=%s,partial_exit_ts=%s,realized_r=%s" in source
    assert "PARTIAL_R = 4.0" in source
