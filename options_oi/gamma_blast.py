"""Strictly shadow-only 0-DTE gamma-blast research logger.

No exchange order API, credentials, or order placement exists in this module.
All persistence is confined to options_oi.gamma_blast_shadow_trades.
"""
from __future__ import annotations

import json
import math
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

RISK_USD = 1.0
OI_REBUILD_BTC = 15.0
STRIKE_STEP = 200.0
EXPIRY_WINDOW_START = time(12, 0)
PRE_SETTLEMENT_CUTOFF = time(11, 15)
PARTIAL_R = 4.0
FINAL_R = 10.0
FORCE_EXIT = time(11, 32)
GST = 0.18
TAKER_RATE = 0.0003
PREMIUM_FEE_CAP = 0.10


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _json_dump(value: Any) -> str:
    """Serialize Decimal/date evidence without losing the collector snapshot."""
    return json.dumps(value, default=str)


def fee_usd(qty: float, premium: float, spot: float) -> float:
    """Approx Delta India taker fee per leg, including 18% GST."""
    if min(qty, premium, spot) < 0 or not all(map(math.isfinite, (qty, premium, spot))):
        raise ValueError("fee inputs must be finite and non-negative")
    premium_notional = qty * premium
    spot_notional = qty * spot
    return min(TAKER_RATE * spot_notional, PREMIUM_FEE_CAP * premium_notional) * (1 + GST)


def net_mark_r(entry: float, mark: float, qty: float, spot: float,
               entry_fee: float, remaining_qty: float | None = None) -> float:
    """Estimated net R if the open quantity were closed at this mark now."""
    remaining = qty if remaining_qty is None else remaining_qty
    gross = (mark - entry) * remaining
    allocated_entry_fee = entry_fee * (remaining / qty)
    exit_fee = fee_usd(remaining, mark, spot)
    return (gross - allocated_entry_fee - exit_fee) / RISK_USD


def _profile(candles: list[dict[str, Any]]) -> tuple[float, float, float] | None:
    """V1.7-compatible $50 TPO / 70% value area, pure and fail-closed."""
    if not candles:
        return None
    counts: dict[int, int] = {}
    for row in candles:
        try:
            low, high = float(row["low_value"]), float(row["high_value"])
        except (TypeError, ValueError, KeyError):
            return None
        if not math.isfinite(low) or not math.isfinite(high) or low < 0 or high < low:
            return None
        for idx in range(math.floor(low / 50), math.floor(high / 50) + 1):
            counts[idx] = counts.get(idx, 0) + 1
    lo, hi = min(counts), max(counts)
    dense = {idx: counts.get(idx, 0) for idx in range(lo, hi + 1)}
    total = sum(dense.values())
    target = math.ceil(total * 0.70)
    max_count = max(dense.values())
    poc = min(idx for idx, value in dense.items() if value == max_count)
    left = right = poc
    covered = dense[poc]
    while covered < target and (left > lo or right < hi):
        lcount, rcount = dense.get(left - 1, 0), dense.get(right + 1, 0)
        choose_left = left > lo and (right == hi or lcount >= rcount)
        if choose_left:
            left -= 1
            covered += lcount
        else:
            right += 1
            covered += rcount
    return left * 50.0, (poc + 0.5) * 50.0, (right + 1) * 50.0


def europe_value_step(rows: list[dict[str, Any]], session_day: date,
                      signal_candle_open: datetime) -> tuple[str, dict[str, Any]]:
    """Compare a complete Asia profile with at least two contiguous Europe bars."""
    start = datetime.combine(session_day, time(0), tzinfo=timezone.utc)
    asia = sorted((r for r in rows if start <= _utc(r["candle_time"]) < start + timedelta(hours=8)),
                  key=lambda r: _utc(r["candle_time"]))
    eu_start = start + timedelta(hours=8)
    europe = sorted((r for r in rows if eu_start <= _utc(r["candle_time"]) <= _utc(signal_candle_open)),
                    key=lambda r: _utc(r["candle_time"]))
    def contiguous(items, expected_start):
        if not items:
            return False
        return all(_utc(row["candle_time"]) == expected_start + timedelta(minutes=30 * i)
                   for i, row in enumerate(items))
    if len(asia) != 16 or not contiguous(asia, start):
        return "UNAVAILABLE", {"asia_bars": len(asia), "europe_bars": len(europe)}
    if len(europe) < 2 or not contiguous(europe, eu_start):
        return "UNAVAILABLE", {"asia_bars": len(asia), "europe_bars": len(europe)}
    ap, ep = _profile(asia), _profile(europe)
    if ap is None or ep is None:
        return "UNAVAILABLE", {"asia_bars": len(asia), "europe_bars": len(europe)}
    if all(a > b for a, b in zip(ep, ap)):
        step = "VALUE STEPPED UP"
    elif all(a < b for a, b in zip(ep, ap)):
        step = "VALUE STEPPED DOWN"
    else:
        step = "OVERLAPPING / INSIDE"
    return step, {"asia": ap, "europe": ep, "asia_bars": len(asia), "europe_bars": len(europe)}


def breakout_side(close: float, prior_vah: float | None, prior_val: float | None,
                  dvah: float | None, dval: float | None) -> str | None:
    if any(v is None or not math.isfinite(float(v)) for v in (close, prior_vah, prior_val, dvah, dval)):
        return None
    if close > float(prior_vah) and close > float(dvah):
        return "CALL"
    if close < float(prior_val) and close < float(dval):
        return "PUT"
    return None


def expiry_day_for_snapshot(snapshot_ts: datetime) -> date:
    """The 12:00 UTC snapshot boundary rolls to the next daily expiry date."""
    return (_utc(snapshot_ts) + timedelta(hours=12)).date()


def entry_window(signal_close: datetime, expiry: date) -> bool:
    """Allow entries from prior-day 12:00 UTC through expiry-day 11:15 UTC."""
    close = _utc(signal_close)
    window_start = datetime.combine(
        expiry - timedelta(days=1), EXPIRY_WINDOW_START, tzinfo=timezone.utc)
    window_end = datetime.combine(
        expiry, PRE_SETTLEMENT_CUTOFF, tzinfo=timezone.utc)
    return window_start <= close <= window_end


def candidate_strikes(rows: list[dict[str, Any]], side: str, spot: float,
                      expiry: date) -> list[dict[str, Any]]:
    kind = "call_options" if side == "CALL" else "put_options"
    valid = [r for r in rows if r.get("expiry_date") == expiry and
             r.get("contract_type") == kind and r.get("strike_price") is not None]
    strikes = sorted({float(r["strike_price"]) for r in valid})
    if side == "CALL":
        atm = min((s for s in strikes if s >= spot), default=None)
        wanted = [] if atm is None else [atm, atm + STRIKE_STEP]
    else:
        atm = max((s for s in strikes if s <= spot), default=None)
        wanted = [] if atm is None else [atm, atm - STRIKE_STEP]
    return [next((r for r in valid if float(r["strike_price"]) == strike), None)
            for strike in wanted if strike is not None and
            any(float(r["strike_price"]) == strike for r in valid)]


def oi_fuel(current: dict[str, Any], baseline_30m: dict[str, Any] | None,
            baseline_open: dict[str, Any] | None) -> tuple[bool, str, float | None]:
    for label, baseline in (("~30m", baseline_30m), ("session_open", baseline_open)):
        if baseline and int(baseline.get("product_id", -1)) == int(current.get("product_id", -2)):
            change = float(current["oi_btc"]) - float(baseline["oi_btc"])
            if change >= OI_REBUILD_BTC:
                return True, label, change
            if label == "~30m":
                # Prefer the valid 30m baseline; do not cherry-pick a weaker opening baseline.
                return False, label, change
    return False, "unavailable", None


def entry_decision(*, signal_close: datetime, expiry: date, spot: float,
                   close: float, prior_vah: float | None, prior_val: float | None,
                   dvah: float | None, dval: float | None, europe_step: str,
                   futures_oi_open: float | None, futures_oi_close: float | None,
                   chain_rows: list[dict[str, Any]],
                   baselines: dict[int, dict[str, dict[str, Any]]]) -> dict[str, Any] | None:
    signal_close = _utc(signal_close)
    if not entry_window(signal_close, expiry):
        return None
    side = breakout_side(close, prior_vah, prior_val, dvah, dval)
    if side is None or europe_step != ("VALUE STEPPED UP" if side == "CALL" else "VALUE STEPPED DOWN"):
        return None
    if futures_oi_open is None or futures_oi_close is None or float(futures_oi_close) <= float(futures_oi_open):
        return None
    for row in candidate_strikes(chain_rows, side, spot, expiry):
        price = row.get("last_price")
        try:
            price = float(price)
            oi = float(row["oi_btc"])
        except (TypeError, ValueError, KeyError):
            continue
        if not math.isfinite(price) or price <= 0 or not math.isfinite(oi):
            continue
        base = baselines.get(int(row["product_id"]), {})
        ok, baseline_name, change = oi_fuel(row, base.get("30m"), base.get("session_open"))
        if not ok:
            continue
        qty = RISK_USD / price
        return {"side": side, "contract": row, "entry_price": price, "qty": qty,
                "entry_fee_usd": fee_usd(qty, price, spot),
                "oi_baseline": baseline_name, "oi_rebuild_btc": change}
    return None


def _exit_cashflow(entry: float, exit_price: float, qty: float, spot: float,
                   allocated_entry_fee: float) -> tuple[float, float, float]:
    gross = (exit_price - entry) * qty
    exit_fee = fee_usd(qty, exit_price, spot)
    return gross - allocated_entry_fee - exit_fee, gross, exit_fee


def _mark_open_trade(conn, trade: dict[str, Any], snapshot_ts: datetime,
                     current_rows: list[dict[str, Any]], spot: float) -> None:
    snapshot_ts = _utc(snapshot_ts)
    forced_ts = datetime.combine(trade["expiry_date"], FORCE_EXIT, tzinfo=timezone.utc)
    row = next((r for r in current_rows if int(r["product_id"]) == int(trade["product_id"])), None)
    mark = None
    if row is not None and row.get("last_price") is not None:
        try:
            candidate = float(row["last_price"])
            if math.isfinite(candidate) and candidate > 0:
                mark = candidate
        except (TypeError, ValueError):
            mark = None

    if mark is None:
        # A missing contract or unusable quote is not a fresh observation.
        # Keep the last real mark timestamp/price untouched and record the gap.
        history = list(trade.get("mark_history") or [])
        history.append({
            "ts": snapshot_ts.isoformat(),
            "event": "STALE_MARK",
            "reason": "CONTRACT_ABSENT_FROM_CURRENT_ROWS" if row is None else "CURRENT_QUOTE_UNAVAILABLE",
            "product_id": int(trade["product_id"]),
            "mark": None,
        })
        history_json = json.dumps(history[-48:])
        if snapshot_ts < forced_ts:
            conn.execute("""UPDATE options_oi.gamma_blast_shadow_trades
                SET mark_history=%s::jsonb,updated_at=now()
                WHERE id=%s AND status='OPEN'""", (history_json, trade["id"]))
            return

        # At/after 11:32 UTC only the scheduled time exit is permitted.
        # A prior mark may be used as the forced-exit accounting price, but is
        # never promoted to a new mark and can never trigger a target/partial.
        stale_price = trade.get("last_mark_price")
        if stale_price is not None:
            stale_price = float(stale_price)
            if math.isfinite(stale_price) and stale_price > 0:
                entry, qty = float(trade["entry_price"]), float(trade["qty"])
                remaining = float(trade["remaining_qty"])
                entry_fee = float(trade["entry_fee_usd"])
                allocated = entry_fee * remaining / qty
                net, gross, exit_fee = _exit_cashflow(entry, stale_price, remaining, spot, allocated)
                realized = float(trade.get("realized_net_r") or 0) + net / RISK_USD
                events = list(trade.get("exit_history") or [])
                events.append({
                    "qty": remaining, "price": stale_price, "net_r": net / RISK_USD,
                    "gross_usd": gross, "entry_fee_usd": allocated, "exit_fee_usd": exit_fee,
                    "reason": "PRE_SETTLEMENT_11_32_UTC", "ts": forced_ts.isoformat(),
                    "mark_quality": "STALE_LAST_KNOWN",
                })
                conn.execute("""UPDATE options_oi.gamma_blast_shadow_trades
                    SET status='CLOSED',remaining_qty=0,realized_net_r=%s,current_r=%s,
                        exit_ts=%s,exit_price=%s,exit_reason='PRE_SETTLEMENT_11_32_UTC',
                        exit_history=%s::jsonb,mark_history=%s::jsonb,updated_at=now()
                    WHERE id=%s AND status='OPEN'""",
                    (realized, realized, forced_ts, stale_price, json.dumps(events),
                     history_json, trade["id"]))
                return

        # No usable mark exists: retain the original settlement fallback at 12:00 UTC.
        settlement_ts = datetime.combine(trade["expiry_date"], time(12), tzinfo=timezone.utc)
        if snapshot_ts >= settlement_ts:
            conn.execute("""UPDATE options_oi.gamma_blast_shadow_trades
                SET status='CLOSED',exit_ts=%s,exit_price=last_mark_price,
                    exit_reason='SETTLEMENT_FALLBACK_NO_FRESH_MARK',
                    current_r=realized_net_r,mark_history=%s::jsonb,updated_at=now()
                WHERE id=%s AND status='OPEN'""",
                (trade["expiry_ts"], history_json, trade["id"]))
        else:
            conn.execute("""UPDATE options_oi.gamma_blast_shadow_trades
                SET mark_history=%s::jsonb,updated_at=now()
                WHERE id=%s AND status='OPEN'""", (history_json, trade["id"]))
        return

    mark_ts = forced_ts if snapshot_ts >= forced_ts else snapshot_ts
    entry, qty = float(trade["entry_price"]), float(trade["qty"])
    entry_fee = float(trade["entry_fee_usd"])
    remaining = float(trade["remaining_qty"])
    remaining_net_r = net_mark_r(entry, mark, remaining, spot, entry_fee * remaining / qty)
    mark_r = float(trade.get("realized_net_r") or 0) + remaining_net_r
    peak = max(float(trade["peak_r"] or 0), mark_r)
    history = list(trade.get("mark_history") or [])
    history.append({"ts": mark_ts.isoformat(), "mark": mark, "current_r": mark_r})
    partial_qty = float(trade["partial_qty"] or 0)
    partial_net = float(trade["partial_net_r"] or 0)
    realized = float(trade.get("realized_net_r") or 0)
    last_reason = None

    def close_piece(piece_qty, price, reason):
        nonlocal realized, remaining, partial_qty, partial_net
        allocated = entry_fee * piece_qty / qty
        net, gross, exit_fee = _exit_cashflow(entry, price, piece_qty, spot, allocated)
        realized += net / RISK_USD
        remaining -= piece_qty
        if reason == "PARTIAL_4R":
            partial_qty += piece_qty
            partial_net += net / RISK_USD
        return {"qty": piece_qty, "price": price, "net_r": net / RISK_USD,
                "gross_usd": gross, "entry_fee_usd": allocated, "exit_fee_usd": exit_fee,
                "reason": reason, "ts": mark_ts.isoformat()}

    events = list(trade.get("exit_history") or [])
    if partial_qty == 0 and mark_r >= PARTIAL_R:
        piece = close_piece(qty * 0.5, mark, "PARTIAL_4R")
        events.append(piece)
        last_reason = "PARTIAL_4R"
    if remaining > 0 and (mark_r >= FINAL_R or snapshot_ts >= forced_ts):
        reason = "TARGET_10R" if mark_r >= FINAL_R else "PRE_SETTLEMENT_11_32_UTC"
        piece = close_piece(remaining, mark, reason)
        events.append(piece)
        last_reason = reason
    status = "CLOSED" if remaining <= 1e-12 else "OPEN"
    conn.execute("""UPDATE options_oi.gamma_blast_shadow_trades
        SET status=%s,last_mark_price=%s,last_mark_ts=%s,current_r=%s,peak_r=%s,
            remaining_qty=%s,partial_qty=%s,partial_exit_price=CASE WHEN %s>0 THEN COALESCE(partial_exit_price,%s) ELSE partial_exit_price END,
            partial_exit_ts=CASE WHEN %s>0 THEN COALESCE(partial_exit_ts,%s) ELSE partial_exit_ts END,
            partial_net_r=%s,realized_net_r=%s,exit_ts=CASE WHEN %s='CLOSED' THEN %s ELSE exit_ts END,
            exit_price=CASE WHEN %s='CLOSED' THEN %s ELSE exit_price END,
            exit_reason=CASE WHEN %s='CLOSED' THEN %s ELSE exit_reason END,
            exit_history=%s::jsonb,mark_history=%s::jsonb,updated_at=now()
        WHERE id=%s AND status='OPEN'""",
        (status, mark, mark_ts, (realized if status == "CLOSED" else mark_r), peak, max(0.0, remaining), partial_qty,
         partial_qty, mark, partial_qty, mark_ts, partial_net, realized,
         status, mark_ts, status, mark, status, last_reason, json.dumps(events),
         json.dumps(history[-48:]), trade["id"]))


def evaluate_shadow_cycle(conn, snapshot_ts: datetime, spot: float,
                          chain_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Evaluate/mark once per saved options snapshot using the existing DB connection."""
    snapshot_ts = _utc(snapshot_ts)
    expiry_day = expiry_day_for_snapshot(snapshot_ts)
    active = conn.execute("""SELECT * FROM options_oi.gamma_blast_shadow_trades
                             WHERE status='OPEN' ORDER BY entry_ts LIMIT 1 FOR UPDATE""").fetchone()
    if active:
        _mark_open_trade(conn, dict(active), snapshot_ts, chain_rows, spot)
        conn.commit()
        return {"action": "MARKED", "trade_id": str(active["id"])}

    # Every confirmed candle is handled once. The unique expiry constraint is the hard cap.
    candle_row = conn.execute("""SELECT candle_time,close_value
        FROM research.delta_candles WHERE source='delta_india' AND symbol='BTCUSD'
          AND series_type='PRICE' AND resolution='30m'
          AND candle_time + interval '30 minutes' <= %s
        ORDER BY candle_time DESC LIMIT 1""", (snapshot_ts,)).fetchone()
    if not candle_row:
        return {"action": "NO_PRICE_CANDLE"}
    candle_open = _utc(candle_row["candle_time"])
    signal_close = candle_open + timedelta(minutes=30)
    if not entry_window(signal_close, expiry_day):
        return {"action": "OUTSIDE_ENTRY_WINDOW"}
    existing_eval = conn.execute("""SELECT 1 FROM options_oi.gamma_blast_shadow_trades
                                    WHERE entry_candle_time=%s LIMIT 1""",
                                   (candle_open,)).fetchone()
    if existing_eval:
        return {"action": "ALREADY_EVALUATED"}

    def no_trade(reason, evidence=None):
        conn.execute("""INSERT INTO options_oi.gamma_blast_shadow_trades
            (expiry_date,entry_candle_time,entry_ts,risk_usd,status,decision_reason,evidence)
            VALUES (%s,%s,%s,1.00,'NO_TRADE',%s,%s::jsonb)
            ON CONFLICT (entry_candle_time) DO NOTHING""",
            (expiry_day, candle_open, snapshot_ts, reason, _json_dump(evidence or {})))
        conn.commit()
        return {"action": "NO_ENTRY", "reason": reason}

    day_trade = conn.execute("""SELECT 1 FROM options_oi.gamma_blast_shadow_trades
        WHERE expiry_date=%s AND status IN ('OPEN','CLOSED') LIMIT 1""",
        (expiry_day,)).fetchone()
    if day_trade:
        return no_trade("ONE_TRADE_PER_EXPIRY_DAY_CAP")

    session_day = signal_close.date()
    session_start = datetime.combine(session_day, time(0), tzinfo=timezone.utc)
    prior_start = session_start - timedelta(days=1)
    prior_rows = conn.execute("""SELECT candle_time,low_value,high_value
        FROM research.delta_candles WHERE source='delta_india' AND symbol='BTCUSD'
          AND series_type='PRICE' AND resolution='30m'
          AND candle_time >= %s AND candle_time < %s ORDER BY candle_time""",
        (prior_start, session_start)).fetchall()
    today_rows = conn.execute("""SELECT candle_time,low_value,high_value
        FROM research.delta_candles WHERE source='delta_india' AND symbol='BTCUSD'
          AND series_type='PRICE' AND resolution='30m'
          AND candle_time >= %s AND candle_time <= %s ORDER BY candle_time""",
        (session_start, candle_open)).fetchall()
    def contiguous(items, expected_start, expected_count=None):
        if expected_count is not None and len(items) != expected_count:
            return False
        return bool(items) and all(_utc(item["candle_time"]) == expected_start + timedelta(minutes=30*i)
                                   for i,item in enumerate(items))
    prior_profile = _profile([dict(r) for r in prior_rows]) if contiguous(
        prior_rows, prior_start, 48) else None
    developing_profile = _profile([dict(r) for r in today_rows]) if contiguous(
        today_rows, session_start) else None
    if prior_profile is None or developing_profile is None:
        return no_trade("AMT_PROFILE_UNAVAILABLE")
    prior_val, _, prior_vah = prior_profile
    dval, _, dvah = developing_profile
    oi_bar = conn.execute("""SELECT open_value,close_value FROM research.delta_candles
        WHERE source='delta_india' AND symbol='OI:BTCUSD' AND series_type='OI'
          AND resolution='30m' AND candle_time=%s LIMIT 1""", (candle_open,)).fetchone()
    if not oi_bar:
        return no_trade("NO_FUTURES_OI_BAR")

    session_start = datetime.combine(session_day, time(0), tzinfo=timezone.utc)
    price_rows = conn.execute("""SELECT candle_time,low_value,high_value
        FROM research.delta_candles WHERE source='delta_india' AND symbol='BTCUSD'
          AND series_type='PRICE' AND resolution='30m'
          AND candle_time >= %s AND candle_time <= %s ORDER BY candle_time""",
        (session_start, candle_open)).fetchall()
    step, progression = europe_value_step([dict(r) for r in price_rows], session_day, candle_open)
    baselines = {}
    for label, condition in (
        ("30m", "snapshot_ts <= %s - interval '25 minutes'"),
        ("session_open", "snapshot_ts = (SELECT min(snapshot_ts) FROM options_oi.btc_chain_snapshots WHERE snapshot_ts::date=%s)"),
    ):
        if label == "30m":
            anchor = conn.execute("""SELECT max(snapshot_ts) AS ts FROM options_oi.btc_chain_snapshots
                WHERE snapshot_ts >= %s - interval '45 minutes'
                  AND snapshot_ts <= %s - interval '20 minutes'""",
                (snapshot_ts, snapshot_ts)).fetchone()["ts"]
        else:
            anchor = conn.execute("SELECT min(snapshot_ts) AS ts FROM options_oi.btc_chain_snapshots WHERE snapshot_ts >= %s AND snapshot_ts < %s",
                                  (session_start, session_start + timedelta(days=1))).fetchone()["ts"]
        if anchor:
            rows = conn.execute("""SELECT product_id,oi_btc FROM options_oi.btc_chain_snapshots
                                   WHERE snapshot_ts=%s AND expiry_date=%s""",
                                (anchor, expiry_day)).fetchall()
            for row in rows:
                baselines.setdefault(int(row["product_id"]), {})[label] = dict(row)
    decision = entry_decision(
        signal_close=signal_close, expiry=expiry_day, spot=float(spot),
        close=float(candle_row["close_value"]), prior_vah=prior_vah,
        prior_val=prior_val, dvah=dvah, dval=dval, europe_step=step,
        futures_oi_open=oi_bar["open_value"], futures_oi_close=oi_bar["close_value"],
        chain_rows=[r for r in chain_rows if r["expiry_date"] == expiry_day],
        baselines=baselines)
    if not decision:
        return no_trade("ENTRY_RULES_NOT_ALL_SATISFIED", {
            "signal_close": signal_close.isoformat(), "prior_vah": prior_vah,
            "prior_val": prior_val, "developing_vah": dvah, "developing_val": dval,
            "europe_step": step, "futures_oi_open": oi_bar["open_value"],
            "futures_oi_close": oi_bar["close_value"]})
    row = decision["contract"]
    evidence = {"signal_close": signal_close.isoformat(), "prior_vah": prior_vah,
        "prior_val": prior_val, "developing_vah": dvah,
        "developing_val": dval, "europe_step": step,
        "europe_profile": progression, "futures_oi_open": oi_bar["open_value"],
        "futures_oi_close": oi_bar["close_value"], "oi_baseline": decision["oi_baseline"],
        "oi_rebuild_btc": decision["oi_rebuild_btc"], "risk_usd": RISK_USD}
    initial_mark_r = net_mark_r(decision["entry_price"], decision["entry_price"],
                                 decision["qty"], spot, decision["entry_fee_usd"])
    initial_history = [{"ts": snapshot_ts.isoformat(), "mark": decision["entry_price"],
                        "current_r": initial_mark_r, "event": "ENTRY"}]
    inserted = conn.execute("""INSERT INTO options_oi.gamma_blast_shadow_trades
        (expiry_date,entry_candle_time,entry_ts,side,product_id,symbol,contract_type,strike_price,
         entry_price,qty,remaining_qty,risk_usd,entry_fee_usd,spot_price,status,evidence,
         last_mark_price,last_mark_ts,current_r,mark_history)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'OPEN',%s::jsonb,%s,%s,%s,%s::jsonb)
        ON CONFLICT DO NOTHING RETURNING id""",
        (expiry_day, candle_open, snapshot_ts, decision["side"], row["product_id"], row["symbol"],
         row["contract_type"], row["strike_price"], decision["entry_price"], decision["qty"],
         decision["qty"], RISK_USD, decision["entry_fee_usd"], spot, _json_dump(evidence),
         decision["entry_price"], snapshot_ts, initial_mark_r, json.dumps(initial_history))).fetchone()
    if not inserted:
        return {"action": "DAY_CAP_OR_ALREADY_EVALUATED"}
    conn.commit()
    return {"action": "OPENED", "trade_id": str(inserted["id"]), "side": decision["side"]}


def load_dashboard_context(conn) -> dict[str, Any]:
    """Read-only dashboard model; caller must set transaction read-only."""
    rows = conn.execute("""SELECT expiry_date,entry_ts,side,symbol,strike_price,entry_price,
        last_mark_price,current_r,peak_r,realized_net_r,status,exit_reason,exit_ts
        FROM options_oi.gamma_blast_shadow_trades
        WHERE status IN ('OPEN','CLOSED') ORDER BY entry_ts DESC LIMIT 30""").fetchall()
    trades = [dict(row) for row in rows]
    totals = conn.execute("""SELECT count(*) FILTER (WHERE status IN ('OPEN','CLOSED')) AS trade_count,
        count(*) FILTER (WHERE status='CLOSED') AS closed_count,
        count(*) FILTER (WHERE status='CLOSED' AND realized_net_r>0) AS wins,
        COALESCE(sum(realized_net_r) FILTER (WHERE status IN ('OPEN','CLOSED')),0) AS cumulative_net_r,
        count(*) FILTER (WHERE status='OPEN') AS open_count
        FROM options_oi.gamma_blast_shadow_trades""").fetchone()
    closed = int(totals["closed_count"] or 0)
    return {"status": "READY", "trade_count": int(totals["trade_count"] or 0),
        "win_rate": (float(totals["wins"] or 0) / closed * 100) if closed else None,
        "cumulative_net_r": float(totals["cumulative_net_r"] or 0),
        "active": next((t for t in trades if t["status"] == "OPEN"), None),
        "recent": trades[:10], "notice": "SHADOW ONLY · $0 REAL CAPITAL · NO ORDERS"}
