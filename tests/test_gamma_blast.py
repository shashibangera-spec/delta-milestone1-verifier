from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json

from options_oi.gamma_blast import (
    breakout_side, entry_decision, entry_window, expiry_day_for_snapshot, fee_usd, net_mark_r,
    candidate_strikes, oi_fuel, _mark_open_trade, europe_value_step, _json_dump,
)
from pathlib import Path

UTC = timezone.utc
DAY = date(2026, 11, 29)


def base_decision(**overrides):
    args = dict(
        signal_close=datetime(2026, 11, 29, 9, 0, tzinfo=UTC), expiry=DAY,
        spot=60050, close=60600, prior_vah=60200, prior_val=59000,
        dvah=60400, dval=59200, europe_step="VALUE STEPPED UP",
        futures_oi_open=1000, futures_oi_close=1001,
        chain_rows=[{"product_id": 1, "expiry_date": DAY, "contract_type": "call_options",
                     "strike_price": 60200, "oi_btc": 30, "last_price": 0.10}],
        baselines={1: {"30m": {"product_id": 1, "oi_btc": 15}}},
    )
    args.update(overrides)
    return args


def test_breakout_requires_both_prior_and_developing_value():
    assert breakout_side(60600, 60200, 59000, 60400, 59200) == "CALL"
    assert breakout_side(60300, 60200, 59000, 60400, 59200) is None
    assert breakout_side(60600, None, 59000, 60400, 59200) is None
    assert breakout_side(58000, 59000, 60000, 59200, 58500) == "PUT"


def test_entry_window_covers_expiry_cycle_and_blocks_final_45_minutes():
    # Expiry on 29 Nov settles at 12:00 UTC: entry window starts the prior day at noon.
    assert entry_window(datetime(2026, 11, 28, 12, 0, tzinfo=UTC), DAY)
    assert entry_window(datetime(2026, 11, 29, 0, 0, tzinfo=UTC), DAY)
    assert entry_window(datetime(2026, 11, 29, 11, 15, tzinfo=UTC), DAY)
    assert not entry_window(datetime(2026, 11, 28, 11, 59, tzinfo=UTC), DAY)
    assert not entry_window(datetime(2026, 11, 29, 11, 16, tzinfo=UTC), DAY)
    assert not entry_window(datetime(2026, 11, 29, 12, 0, tzinfo=UTC), DAY)
    # The next expiry window opens immediately at this settlement boundary.
    next_expiry = DAY + timedelta(days=1)
    assert entry_window(datetime(2026, 11, 29, 12, 0, tzinfo=UTC), next_expiry)
    assert entry_window(datetime(2026, 11, 30, 11, 15, tzinfo=UTC), next_expiry)
    assert not entry_window(datetime(2026, 11, 30, 11, 16, tzinfo=UTC), next_expiry)


def test_snapshot_12_utc_boundary_selects_next_daily_expiry():
    assert expiry_day_for_snapshot(datetime(2026, 11, 29, 11, 59, tzinfo=UTC)) == DAY
    assert expiry_day_for_snapshot(datetime(2026, 11, 29, 12, 0, tzinfo=UTC)) == DAY + timedelta(days=1)
    assert expiry_day_for_snapshot(datetime(2026, 11, 30, 11, 59, tzinfo=UTC)) == DAY + timedelta(days=1)


def test_entry_requires_europe_alignment_and_same_bar_futures_oi_expansion():
    assert entry_decision(**base_decision())["side"] == "CALL"
    assert entry_decision(**base_decision(europe_step="VALUE STEPPED DOWN")) is None
    assert entry_decision(**base_decision(futures_oi_close=1000)) is None
    assert entry_decision(**base_decision(expiry=date(2026, 11, 30))) is None
    assert entry_decision(**base_decision(signal_close=datetime(2026, 11, 29, 11, 30, tzinfo=UTC))) is None
    # The next expiry may be entered after 12:00 UTC on the preceding day.
    next_day = DAY + timedelta(days=1)
    assert entry_decision(**base_decision(
        signal_close=datetime(2026, 11, 29, 13, 0, tzinfo=UTC), expiry=next_day,
        chain_rows=[{"product_id": 1, "expiry_date": next_day, "contract_type": "call_options",
                     "strike_price": 60200, "oi_btc": 30, "last_price": 0.10}]))["side"] == "CALL"


def test_put_alignment_and_put_candidate_selection():
    rows = [
        {"product_id": 2, "expiry_date": DAY, "contract_type": "put_options",
         "strike_price": 60000, "oi_btc": 25, "last_price": 0.2},
        {"product_id": 3, "expiry_date": DAY, "contract_type": "put_options",
         "strike_price": 59800, "oi_btc": 30, "last_price": 0.1},
    ]
    chosen = candidate_strikes(rows, "PUT", 60050, DAY)
    assert [r["strike_price"] for r in chosen] == [60000, 59800]
    args = base_decision(close=58000, prior_vah=61000, prior_val=59000,
        dvah=60800, dval=58500, europe_step="VALUE STEPPED DOWN",
        chain_rows=rows, baselines={2: {"30m": {"product_id": 2, "oi_btc": 10}}})
    assert entry_decision(**args)["side"] == "PUT"


def test_oi_fuel_requires_at_least_15_btc_and_prefers_valid_30m():
    current = {"product_id": 1, "oi_btc": 30}
    assert oi_fuel(current, {"product_id": 1, "oi_btc": 15}, None) == (True, "~30m", 15.0)
    assert oi_fuel(current, {"product_id": 1, "oi_btc": 15.01},
                   {"product_id": 1, "oi_btc": 0})[0] is False
    assert oi_fuel(current, None, {"product_id": 1, "oi_btc": 15}) == (True, "session_open", 15.0)
    assert oi_fuel(current, None, {"product_id": 9, "oi_btc": 0})[0] is False


def test_contract_requires_positive_last_price_and_exact_expiry():
    assert entry_decision(**base_decision(chain_rows=[
        {"product_id": 1, "expiry_date": DAY, "contract_type": "call_options",
         "strike_price": 60200, "oi_btc": 30, "last_price": 0}
    ])) is None
    assert entry_decision(**base_decision(chain_rows=[
        {"product_id": 1, "expiry_date": date(2026, 11, 30), "contract_type": "call_options",
         "strike_price": 60200, "oi_btc": 30, "last_price": 0.1}
    ])) is None


def test_fee_model_includes_gst_and_premium_cap():
    # Premium cap binds: $10 premium notional, 10% cap = $1 fee + GST.
    assert round(fee_usd(10, 1, 100000), 6) == 1.18
    # Spot notional cap binds: 0.03% of $10,000 = $3 + GST.
    assert round(fee_usd(1, 100, 10000), 6) == 3.54


def test_net_r_deducts_entry_and_estimated_exit_fees():
    assert net_mark_r(0.1, 0.2, 10, 60000, 0.1) < 1.0


class FakeConn:
    def __init__(self):
        self.sql = None
        self.params = None
    def execute(self, sql, params):
        self.sql, self.params = sql, params


def test_four_r_partial_closes_half_and_ten_r_closes_remainder():
    conn = FakeConn()
    trade = {
        "id": "trade-1", "expiry_date": DAY,
        "expiry_ts": datetime(2026, 11, 29, 12, tzinfo=UTC),
        "product_id": 1, "entry_price": 0.1, "qty": 10.0, "remaining_qty": 10.0,
        "entry_fee_usd": 0.01, "spot_price": 60000, "peak_r": 0,
        "partial_qty": 0, "partial_net_r": 0, "realized_net_r": 0,
        "last_mark_price": None, "mark_history": [], "exit_history": [],
    }
    _mark_open_trade(conn, trade, datetime(2026, 11, 29, 9, 32, tzinfo=UTC),
        [{"product_id": 1, "last_price": 0.58}], 60000)
    assert "remaining_qty=%s" in conn.sql
    # Update params: status, mark, ts, currentR, peakR, remaining qty, partial qty...
    assert conn.params[0] == "OPEN"
    assert conn.params[5] == 5.0
    assert conn.params[6] == 5.0
    trade.update({"remaining_qty": 5.0, "partial_qty": 5.0,
                  "partial_net_r": 2.0, "realized_net_r": 2.0,
                  "last_mark_price": 0.58,
                  "mark_history": [], "exit_history": []})
    _mark_open_trade(conn, trade, datetime(2026, 11, 29, 10, 2, tzinfo=UTC),
        [{"product_id": 1, "last_price": 2.0}], 60000)
    assert conn.params[0] == "CLOSED"
    assert conn.params[5] == 0.0


def test_force_exit_at_1132_utc():
    conn = FakeConn()
    trade = {
        "id": "trade-2", "expiry_date": DAY,
        "expiry_ts": datetime(2026, 11, 29, 12, tzinfo=UTC),
        "product_id": 1, "entry_price": 0.1, "qty": 10.0, "remaining_qty": 10.0,
        "entry_fee_usd": 0.01, "spot_price": 60000, "peak_r": 0,
        "partial_qty": 0, "partial_net_r": 0, "realized_net_r": 0,
        "last_mark_price": None, "mark_history": [], "exit_history": [],
    }
    _mark_open_trade(conn, trade, datetime(2026, 11, 29, 11, 32, tzinfo=UTC),
        [{"product_id": 1, "last_price": 0.12}], 60000)
    assert conn.params[0] == "CLOSED"


def test_europe_profile_step_uses_completed_subsession_and_fails_closed():
    rows = []
    start = datetime(2026, 11, 29, 0, tzinfo=UTC)
    for i in range(16):
        rows.append({"candle_time": start + timedelta(minutes=30*i),
                     "low_value": 60000, "high_value": 60100})
    rows.append({"candle_time": start + timedelta(hours=8),
                 "low_value": 61000, "high_value": 61100})
    assert europe_value_step(rows, DAY, start + timedelta(hours=8))[0] == "UNAVAILABLE"
    rows.append({"candle_time": start + timedelta(hours=8, minutes=30),
                 "low_value": 61000, "high_value": 61100})
    step, evidence = europe_value_step(rows, DAY, start + timedelta(hours=8, minutes=30))
    assert step == "VALUE STEPPED UP"
    assert evidence["europe_bars"] == 2
    assert europe_value_step(rows[:10], DAY, start + timedelta(hours=8))[0] == "UNAVAILABLE"


def test_missing_current_contract_records_stale_mark_without_refresh_or_exit():
    conn = FakeConn()
    trade = {
        "id": "trade-stale", "expiry_date": DAY,
        "expiry_ts": datetime(2026, 11, 29, 12, tzinfo=UTC),
        "product_id": 1, "entry_price": 0.1, "qty": 10.0, "remaining_qty": 10.0,
        "entry_fee_usd": 0.01, "spot_price": 60000, "peak_r": 0,
        "partial_qty": 0, "partial_net_r": 0, "realized_net_r": 0,
        "last_mark_price": 0.58, "last_mark_ts": datetime(2026, 11, 29, 9, tzinfo=UTC),
        "mark_history": [], "exit_history": [],
    }
    _mark_open_trade(conn, trade, datetime(2026, 11, 29, 10, 0, tzinfo=UTC), [], 60000)
    assert "SET mark_history" in conn.sql
    assert "last_mark_ts" not in conn.sql and "last_mark_price" not in conn.sql
    assert conn.params[1] == "trade-stale"
    history = json.loads(conn.params[0])
    assert history[-1]["event"] == "STALE_MARK"
    assert history[-1]["mark"] is None
    assert history[-1]["reason"] == "CONTRACT_ABSENT_FROM_CURRENT_ROWS"


def test_missing_current_contract_at_1132_forces_exit_without_target_or_partial():
    conn = FakeConn()
    trade = {
        "id": "trade-stale-force", "expiry_date": DAY,
        "expiry_ts": datetime(2026, 11, 29, 12, tzinfo=UTC),
        "product_id": 1, "entry_price": 0.1, "qty": 10.0, "remaining_qty": 10.0,
        "entry_fee_usd": 0.01, "spot_price": 60000, "peak_r": 0,
        "partial_qty": 0, "partial_net_r": 0, "realized_net_r": 0,
        "last_mark_price": 0.58, "last_mark_ts": datetime(2026, 11, 29, 9, tzinfo=UTC),
        "mark_history": [], "exit_history": [],
    }
    _mark_open_trade(conn, trade, datetime(2026, 11, 29, 11, 32, tzinfo=UTC), [], 60000)
    assert "status='CLOSED'" in conn.sql
    assert "PRE_SETTLEMENT_11_32_UTC" in conn.sql
    assert "last_mark_ts" not in conn.sql and "last_mark_price" not in conn.sql
    assert conn.params[0] > 0
    events = json.loads(conn.params[4])
    assert events[-1]["reason"] == "PRE_SETTLEMENT_11_32_UTC"
    assert events[-1]["mark_quality"] == "STALE_LAST_KNOWN"
    history = json.loads(conn.params[5])
    assert history[-1]["event"] == "STALE_MARK"


def test_gamma_30m_baseline_query_rejects_stale_anchors():
    import inspect
    from options_oi.gamma_blast import evaluate_shadow_cycle
    source = inspect.getsource(evaluate_shadow_cycle)
    assert "snapshot_ts >= %s - interval '45 minutes'" in source
    assert "snapshot_ts <= %s - interval '20 minutes'" in source


def test_database_constraints_enforce_one_trade_per_day_and_idempotency():
    migration = (Path(__file__).parents[1] /
        "migrations/20261129_gamma_blast_shadow.sql").read_text(encoding="utf-8")
    assert "gamma_blast_one_trade_per_expiry_idx" in migration
    assert "entry_candle_time timestamptz NOT NULL UNIQUE" in migration
    module = (Path(__file__).parents[1] / "options_oi/gamma_blast.py").read_text(encoding="utf-8")
    assert "ON CONFLICT DO NOTHING" in module
    assert "create_order" not in module.lower()
    assert "place_order" not in module.lower()


def test_decimal_evidence_is_json_serializable():
    payload = json.loads(_json_dump({"prior_vah": Decimal("60100.00"),
                                     "signal_ts": datetime(2026, 11, 29, 9, tzinfo=UTC)}))
    assert payload["prior_vah"] == "60100.00"
    assert payload["signal_ts"].startswith("2026-11-29 09:00:00")
