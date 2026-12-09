"""Gamma Blast v0.2: 24/7 rolling-AMT, strictly as-of, shadow-only engine.

This module is deliberately independent of options_oi.gamma_blast (V0.1).
OI is consumed in BTC as stored by the canonical ticker parser; no lot multiplier.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any

RISK_USD = 1.0
OI_REBUILD_BTC = 15.0
STRIKE_STEP = 200.0
VA_PERCENT = 0.70
TPO_ROW_SIZE = 50.0
PARTIAL_R = 4.0
FINAL_R = 10.0


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def partial_exit_qty(qty: float, current_r: float, already_partial_qty: float) -> float:
    """Return half the original position once at 4R, otherwise zero."""
    if not all(math.isfinite(float(v)) for v in (qty, current_r, already_partial_qty)):
        return 0.0
    if qty <= 0 or already_partial_qty > 0 or current_r < PARTIAL_R:
        return 0.0
    return qty * 0.5


def rolling_profile(candles: list[dict[str, Any]]) -> tuple[float, float, float] | None:
    """V1.7-compatible TPO profile: $50 rows and 70% VA."""
    if len(candles) != 16:
        return None
    counts: dict[int, int] = {}
    for row in candles:
        try:
            low, high = float(row["low_value"]), float(row["high_value"])
        except (TypeError, ValueError, KeyError):
            return None
        if not math.isfinite(low) or not math.isfinite(high) or low < 0 or high < low:
            return None
        for idx in range(math.floor(low / TPO_ROW_SIZE), math.floor(high / TPO_ROW_SIZE) + 1):
            counts[idx] = counts.get(idx, 0) + 1
    if not counts:
        return None
    lo, hi = min(counts), max(counts)
    dense = {i: counts.get(i, 0) for i in range(lo, hi + 1)}
    target = math.ceil(sum(dense.values()) * VA_PERCENT)
    peak = max(dense.values())
    poc = min(i for i, v in dense.items() if v == peak)
    left = right = poc
    covered = dense[poc]
    while covered < target and (left > lo or right < hi):
        lc, rc = dense.get(left - 1, 0), dense.get(right + 1, 0)
        if left > lo and (right == hi or lc >= rc):
            left -= 1
            covered += lc
        else:
            right += 1
            covered += rc
    return left * TPO_ROW_SIZE, (poc + 0.5) * TPO_ROW_SIZE, (right + 1) * TPO_ROW_SIZE


def rolling_value_step(current: list[dict[str, Any]], prior: list[dict[str, Any]],
                       candle_close: datetime) -> tuple[str, dict[str, Any]]:
    """Compare 16 completed 30m bars (current 8h) against preceding 16 bars."""
    close = _utc(candle_close)
    current_start, prior_start = close - timedelta(hours=8), close - timedelta(hours=16)

    def validate(rows: list[dict[str, Any]], start: datetime) -> bool:
        ordered = sorted(rows, key=lambda r: _utc(r["candle_time"]))
        return len(ordered) == 16 and all(
            _utc(r["candle_time"]) == start + timedelta(minutes=30 * i)
            for i, r in enumerate(ordered)
        )

    if not validate(current, current_start) or not validate(prior, prior_start):
        return "UNAVAILABLE", {"current_bars": len(current), "prior_bars": len(prior)}
    cp, pp = rolling_profile(current), rolling_profile(prior)
    if cp is None or pp is None:
        return "UNAVAILABLE", {"current_bars": len(current), "prior_bars": len(prior)}
    if cp[0] > pp[0] and cp[2] > pp[2]:
        state = "VALUE STEPPED UP"
    elif cp[0] < pp[0] and cp[2] < pp[2]:
        state = "VALUE STEPPED DOWN"
    else:
        state = "OVERLAPPING / INSIDE"
    return state, {"current_8h": {"val": cp[0], "poc": cp[1], "vah": cp[2]},
                   "prior_8h": {"val": pp[0], "poc": pp[1], "vah": pp[2]}}


def _candidate(rows: list[dict[str, Any]], side: str, spot: float, expiry) -> list[dict[str, Any]]:
    typ = "call_options" if side == "CALL" else "put_options"
    eligible = [r for r in rows if r.get("expiry_date") == expiry and r.get("contract_type") == typ
                and r.get("strike_price") is not None]
    strikes = sorted({float(r["strike_price"]) for r in eligible})
    if side == "CALL":
        atm = min((s for s in strikes if s >= spot), default=None)
        wanted = [] if atm is None else [atm, atm + STRIKE_STEP]
    else:
        atm = max((s for s in strikes if s <= spot), default=None)
        wanted = [] if atm is None else [atm, atm - STRIKE_STEP]
    return [next(r for r in eligible if float(r["strike_price"]) == s)
            for s in wanted if any(float(r["strike_price"]) == s for r in eligible)]


def evaluate_v02(conn, snapshot_ts: datetime, spot: float, current_chain: list[dict[str, Any]]) -> dict[str, Any]:
    """Run a fail-closed V0.2 pass. Every signal uses an options snapshot <= candle close."""
    snapshot_ts = _utc(snapshot_ts)
    active = conn.execute("""SELECT * FROM options_oi.gamma_blast_v2_shadow_trades
        WHERE status='OPEN' ORDER BY entry_ts LIMIT 1 FOR UPDATE""").fetchone()
    if active:
        trade = dict(active)
        q = next((r for r in current_chain if int(r["product_id"]) == int(trade["product_id"])), None)
        mark = None
        try:
            mark = float(q["last_price"]) if q and q.get("last_price") is not None else None
            if mark is not None and (not math.isfinite(mark) or mark <= 0):
                mark = None
        except (TypeError, ValueError):
            mark = None
        if mark is not None:
            entry, qty = float(trade["entry_price"]), float(trade["qty"])
            remaining = float(trade["remaining_qty"] if trade.get("remaining_qty") is not None else qty)
            partial_qty = float(trade.get("partial_qty") or 0)
            realized_r = float(trade.get("realized_r") or 0)
            mark_r_full = (mark - entry) * qty / RISK_USD
            status, exit_reason = "OPEN", None
            partial_exit_price = trade.get("partial_exit_price")
            partial_exit_ts = trade.get("partial_exit_ts")

            # Canonical management: realize half the original quantity at +4R;
            # retain the other half for the +10R target or scheduled time exit.
            piece_qty = partial_exit_qty(qty, mark_r_full, partial_qty)
            if piece_qty > 0:
                partial_qty = piece_qty
                partial_exit_price = mark
                partial_exit_ts = snapshot_ts
                realized_r += (mark - entry) * partial_qty / RISK_USD
                remaining = max(0.0, qty - partial_qty)

            total_mark_r = realized_r + (mark - entry) * remaining / RISK_USD
            peak = max(float(trade["peak_r"] or 0), total_mark_r)
            forced_ts = datetime.combine(trade["expiry_date"], datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=11, minutes=32)
            if mark_r_full >= FINAL_R or snapshot_ts >= forced_ts:
                status, exit_reason = "CLOSED", "TARGET_10R" if mark_r_full >= FINAL_R else "PRE_SETTLEMENT_11_32_UTC"
                realized_r += (mark - entry) * remaining / RISK_USD
                remaining = 0.0
                total_mark_r = realized_r
            conn.execute("""UPDATE options_oi.gamma_blast_v2_shadow_trades
                SET last_mark_price=%s,last_mark_ts=%s,current_r=%s,peak_r=%s,status=%s,
                    remaining_qty=%s,partial_qty=%s,partial_exit_price=%s,partial_exit_ts=%s,realized_r=%s,
                    exit_ts=CASE WHEN %s='CLOSED' THEN %s ELSE exit_ts END,
                    exit_price=CASE WHEN %s='CLOSED' THEN %s ELSE exit_price END,
                    exit_reason=CASE WHEN %s='CLOSED' THEN %s ELSE exit_reason END,updated_at=now()
                WHERE id=%s AND status='OPEN'""",
                (mark, snapshot_ts, total_mark_r, peak, status, remaining, partial_qty,
                 partial_exit_price, partial_exit_ts, realized_r, status, snapshot_ts,
                 status, mark, status, exit_reason, trade["id"]))
        conn.commit()
        return {"action": "MARKED", "trade_id": str(trade["id"])}

    candle = conn.execute("""SELECT candle_time,close_value FROM research.delta_candles
        WHERE source='delta_india' AND symbol='BTCUSD' AND series_type='PRICE' AND resolution='30m'
          AND candle_time + interval '30 minutes' <= %s
        ORDER BY candle_time DESC LIMIT 1""", (snapshot_ts,)).fetchone()
    if not candle:
        return {"action": "NO_PRICE_CANDLE"}
    candle_open = _utc(candle["candle_time"])
    close_ts = candle_open + timedelta(minutes=30)
    # Candle dedup key is the exact candle open; no subsequent options data can replace the eval.
    seen = conn.execute("""SELECT 1 FROM options_oi.gamma_blast_v2_shadow_trades
        WHERE entry_candle_time=%s LIMIT 1""", (candle_open,)).fetchone()
    if seen:
        return {"action": "ALREADY_EVALUATED"}

    def record(reason: str, evidence: dict[str, Any]) -> dict[str, Any]:
        conn.execute("""INSERT INTO options_oi.gamma_blast_v2_shadow_trades
            (expiry_date,entry_candle_time,entry_ts,status,decision_reason,evidence,risk_usd)
            VALUES (%s,%s,%s,'NO_TRADE',%s,%s::jsonb,1.00) ON CONFLICT (entry_candle_time) DO NOTHING""",
            (close_ts.date(), candle_open, close_ts, reason, json.dumps(evidence, default=str)))
        conn.commit()
        return {"action": "NO_ENTRY", "reason": reason}

    # Snapshot lock is strictly as-of candle close, exact timestamp evidence is stored.
    locked = conn.execute("""SELECT max(snapshot_ts) AS ts FROM options_oi.btc_chain_snapshots
        WHERE snapshot_ts <= %s""", (close_ts,)).fetchone()["ts"]
    if locked is None:
        return record("OPTIONS_SNAPSHOT_UNAVAILABLE_AS_OF_CLOSE", {"candle_close": close_ts.isoformat()})
    locked = _utc(locked)
    chain = conn.execute("""SELECT product_id,symbol,expiry_date,expiry_ts,contract_type,strike_price,
        oi_btc,last_price,spot_price FROM options_oi.btc_chain_snapshots WHERE snapshot_ts=%s""",
        (locked,)).fetchall()
    if not chain:
        return record("OPTIONS_SNAPSHOT_EMPTY_AS_OF_CLOSE", {"locked_snapshot_ts": locked.isoformat()})

    # Rolling value areas use only the 32 completed bars ending at the candle close.
    bars = conn.execute("""SELECT candle_time,low_value,high_value FROM research.delta_candles
        WHERE source='delta_india' AND symbol='BTCUSD' AND series_type='PRICE' AND resolution='30m'
          AND candle_time >= %s AND candle_time < %s ORDER BY candle_time""",
        (close_ts - timedelta(hours=16), close_ts)).fetchall()
    prior, current = [dict(r) for r in bars[:16]], [dict(r) for r in bars[16:]]
    step, profiles = rolling_value_step(current, prior, close_ts)
    if step == "UNAVAILABLE":
        return record("ROLLING_8H_AMT_UNAVAILABLE", {"locked_snapshot_ts": locked.isoformat(), **profiles})
    p = profiles["prior_8h"]
    c = profiles["current_8h"]
    close_price = float(candle["close_value"])
    if close_price > p["vah"] and close_price > c["vah"] and step == "VALUE STEPPED UP":
        side = "CALL"
    elif close_price < p["val"] and close_price < c["val"] and step == "VALUE STEPPED DOWN":
        side = "PUT"
    else:
        return record("ROLLING_8H_BREAKOUT_NOT_CONFIRMED", {"locked_snapshot_ts": locked.isoformat(),
            "value_step": step, **profiles})

    expiry = min((r["expiry_date"] for r in chain if r["expiry_date"] >= close_ts.date()), default=None)
    if expiry is None:
        return record("ELIGIBLE_EXPIRY_UNAVAILABLE", {"locked_snapshot_ts": locked.isoformat(), "side": side})
    # OI baseline: nearest saved chain snapshot 20-45 minutes before the locked snapshot.
    base_ts = conn.execute("""SELECT max(snapshot_ts) AS ts FROM options_oi.btc_chain_snapshots
        WHERE snapshot_ts >= %s - interval '45 minutes' AND snapshot_ts <= %s - interval '20 minutes'""",
        (locked, locked)).fetchone()["ts"]
    if base_ts is None:
        return record("OI_BASELINE_UNAVAILABLE", {"locked_snapshot_ts": locked.isoformat(), "side": side})
    baseline = conn.execute("""SELECT product_id,oi_btc FROM options_oi.btc_chain_snapshots
        WHERE snapshot_ts=%s AND expiry_date=%s""", (base_ts, expiry)).fetchall()
    by_id = {int(r["product_id"]): float(r["oi_btc"]) for r in baseline}
    candidates = _candidate([dict(r) for r in chain], side, float(spot), expiry)
    selected = None
    for row in candidates:
        try:
            oi_now = float(row["oi_btc"])
            price = float(row["last_price"])
            delta_oi = oi_now - by_id[int(row["product_id"])]
            if delta_oi >= OI_REBUILD_BTC and math.isfinite(price) and price > 0:
                selected = row, price, delta_oi
                break
        except (KeyError, TypeError, ValueError):
            continue
    if selected is None:
        return record("OI_REBUILD_15_BTC_NOT_CONFIRMED", {"locked_snapshot_ts": locked.isoformat(),
            "baseline_ts": _utc(base_ts).isoformat(), "side": side, "oi_threshold_btc": OI_REBUILD_BTC})
    row, price, delta_oi = selected
    qty = RISK_USD / price
    evidence = {"mode": "SHADOW_ONLY", "risk_usd": RISK_USD, "oi_unit": "BTC",
        "oi_rebuild_threshold_btc": OI_REBUILD_BTC, "oi_rebuild_btc": delta_oi,
        "candle_close_ts": close_ts.isoformat(), "locked_options_snapshot_ts": locked.isoformat(),
        "snapshot_lock_rule": "snapshot_ts <= exact candle close", "baseline_snapshot_ts": _utc(base_ts).isoformat(),
        "rolling_value_step": step, "rolling_profiles": profiles, "side": side}
    conn.execute("""INSERT INTO options_oi.gamma_blast_v2_shadow_trades
        (expiry_date,entry_candle_time,entry_ts,side,product_id,symbol,contract_type,strike_price,
         entry_price,qty,remaining_qty,risk_usd,spot_price,status,decision_reason,evidence,
         last_mark_price,last_mark_ts,current_r,peak_r)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1.00,%s,'OPEN','ENTRY_CONFIRMED',%s::jsonb,%s,%s,0,0)
        ON CONFLICT (entry_candle_time) DO NOTHING""",
        (expiry, candle_open, locked, side, row["product_id"], row["symbol"], row["contract_type"],
         row["strike_price"], price, qty, qty, float(spot), json.dumps(evidence, default=str), price, locked))
    conn.commit()
    return {"action": "ENTRY", "side": side, "symbol": row["symbol"], "oi_rebuild_btc": delta_oi,
            "locked_snapshot_ts": locked.isoformat()}
