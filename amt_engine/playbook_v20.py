"""Deterministic SHADOW_V2_1 playbook rules. Research-only; never routes orders."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import math
from statistics import NormalDist
from typing import Any, Iterable

EMA_ALPHA = 0.10
ATR_PERIOD = 20
SLOPE_THRESHOLD = 0.12
BTC_ROUND_TRIP_TAKER_RATE = 0.00118
DELTA_ROUND_TRIP_MAKER_RATE = 0.0004
DEFAULT_FEE_MODE = "MAKER"
GST_RATE = 0.18


@dataclass(frozen=True)
class ShadowSignal:
    regime: str
    side: str
    entry_price: float
    stop_price: float
    target_price: float
    risk_points: float
    skew_expiry_rank: int | None
    wall_expiry_rank: int | None
    max_hold_bars: int
    evidence: dict[str, Any]


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def wilder_atr(candles: Iterable[dict], period: int = ATR_PERIOD) -> list[float | None]:
    """True Wilder ATR: seed with SMA(period) of TR, then recursive Wilder smoothing."""
    bars = list(candles)
    if period < 1:
        raise ValueError("ATR period must be positive")
    true_ranges = []
    previous_close = None
    for candle in bars:
        high, low, close = (_num(candle.get(k)) for k in ("high", "low", "close"))
        if high is None or low is None or close is None or high < low:
            true_ranges.append(None)
            previous_close = close
            continue
        tr = high - low if previous_close is None else max(
            high - low, abs(high - previous_close), abs(low - previous_close))
        true_ranges.append(tr)
        previous_close = close

    result: list[float | None] = [None] * len(bars)
    if len(true_ranges) < period or any(x is None for x in true_ranges[:period]):
        return result
    atr = sum(true_ranges[:period]) / period
    result[period - 1] = atr
    for i in range(period, len(true_ranges)):
        tr = true_ranges[i]
        if tr is None:
            atr = None
        elif atr is None:
            # A data gap invalidates the chain; re-seed only after a fresh full window.
            window = true_ranges[i - period + 1:i + 1]
            if len(window) == period and all(x is not None for x in window):
                atr = sum(window) / period
        else:
            atr = (atr * (period - 1) + tr) / period
        result[i] = atr
    return result


def ema19(candles: Iterable[dict]) -> list[float | None]:
    """EMA19 with alpha=2/(19+1), seeded from the first completed close."""
    result = []
    ema = None
    for candle in candles:
        close = _num(candle.get("close"))
        if close is None:
            result.append(None)
            ema = None
            continue
        ema = close if ema is None else EMA_ALPHA * close + (1.0 - EMA_ALPHA) * ema
        result.append(ema)
    return result


def slope_context(candles: Iterable[dict], atr_values: Iterable[float | None] | None = None):
    bars = list(candles)
    emas = ema19(bars)
    atrs = list(atr_values) if atr_values is not None else wilder_atr(bars)
    if len(atrs) != len(bars):
        raise ValueError("ATR series must align one-to-one with candles")
    result = []
    for i, candle in enumerate(bars):
        atr = atrs[i]
        slope = None
        if i >= 3 and atr is not None and atr > 0 and emas[i] is not None and emas[i-3] is not None:
            slope = (emas[i] - emas[i-3]) / (atr * 3.0)
        close = _num(candle.get("close"))
        ema = emas[i]
        if slope is not None and close is not None and ema is not None and slope > SLOPE_THRESHOLD and close > ema:
            regime = "GREEN"
        elif slope is not None and close is not None and ema is not None and slope < -SLOPE_THRESHOLD and close < ema:
            regime = "RED"
        else:
            regime = "FLAT"
        result.append({"ema19": ema, "atr20": atr, "norm_slope": slope, "regime": regime})
    return result


def interpolate_25d(points: Iterable[tuple[float, float]]) -> float | None:
    """Interpolate at |delta|=.25 only when observed points bracket .25; never extrapolate."""
    valid = sorted(
        (abs(float(delta)), float(iv))
        for delta, iv in points
        if _num(delta) is not None and _num(iv) is not None and float(delta) != 0 and float(iv) >= 0
    )
    if not valid:
        return None
    exact = [iv for delta, iv in valid if math.isclose(delta, 0.25, abs_tol=1e-9)]
    if exact:
        return exact[0]
    lower = [(delta, iv) for delta, iv in valid if delta < 0.25]
    upper = [(delta, iv) for delta, iv in valid if delta > 0.25]
    if not lower or not upper:
        return None
    lo_delta, lo_iv = max(lower, key=lambda x: x[0])
    hi_delta, hi_iv = min(upper, key=lambda x: x[0])
    if hi_delta <= lo_delta:
        return None
    weight = (0.25 - lo_delta) / (hi_delta - lo_delta)
    return lo_iv + weight * (hi_iv - lo_iv)


def risk_reversal_25d(call_points, put_points, *, iv_is_fraction=True) -> float | None:
    call_iv = interpolate_25d(call_points)
    put_iv = interpolate_25d(put_points)
    if call_iv is None or put_iv is None:
        return None
    scale = 100.0 if iv_is_fraction else 1.0
    return (call_iv - put_iv) * scale


def build_tpo_profile(candles: Iterable[dict], row_size: float, value_area_pct: float = 0.70):
    """Prior UTC daily TPO profile; each completed candle contributes across its full range."""
    if row_size <= 0 or not 0 < value_area_pct <= 1:
        raise ValueError("Invalid profile parameters")
    counts: dict[int, int] = {}
    observed = 0
    for candle in candles:
        high, low = _num(candle.get("high")), _num(candle.get("low"))
        if high is None or low is None or high < low:
            continue
        lo = math.floor(low / row_size)
        hi = math.floor(high / row_size)
        for idx in range(lo, hi + 1):
            counts[idx] = counts.get(idx, 0) + 1
        observed += 1
    if not counts:
        return None
    poc = min(counts, key=lambda idx: (-counts[idx], idx))
    left = right = poc
    covered = counts[poc]
    target = sum(counts.values()) * value_area_pct
    while covered < target:
        lower_count = counts.get(left - 1, -1)
        upper_count = counts.get(right + 1, -1)
        if lower_count < 0 and upper_count < 0:
            break
        if lower_count >= upper_count:
            left -= 1
            covered += counts[left]
        else:
            right += 1
            covered += counts[right]
    return {
        "poc": (poc + 0.5) * row_size,
        "vah": (right + 1) * row_size,
        "val": left * row_size,
        "observed_bars": observed,
        "total_tpos": sum(counts.values()),
        "row_size": row_size,
        "value_area_pct": value_area_pct,
    }


def classify_subsession(timestamp: datetime) -> str | None:
    utc = timestamp.astimezone(timezone.utc)
    minute = utc.hour * 60 + utc.minute
    if 0 <= minute < 450:
        return "ASIA"
    if 480 <= minute < 780:
        return "EUROPE"
    if 810 <= minute < 1410:
        return "US"
    return None


def classify_value_step(midpoint: float | None, previous_high: float | None,
                        previous_low: float | None) -> str:
    if midpoint is None or previous_high is None or previous_low is None:
        return "OVERLAP"
    if midpoint > previous_high:
        return "STEP_UP"
    if midpoint < previous_low:
        return "STEP_DOWN"
    return "OVERLAP"


def _target_to_poc(side: str, entry: float, risk: float, poc: float | None):
    if poc is None:
        return entry + (2.0 * risk if side == "LONG" else -2.0 * risk)
    if side == "LONG":
        return max(entry + risk, min(poc, entry + 2.0 * risk))
    return min(entry - risk, max(poc, entry - 2.0 * risk))


def _make_signal(regime, side, entry, stop, target, skew_rank, wall_rank, max_hold, evidence):
    risk = abs(entry - stop)
    if not all(math.isfinite(x) for x in (entry, stop, target, risk)) or risk <= 0:
        return None
    return ShadowSignal(regime, side, entry, stop, target, risk, skew_rank,
                        wall_rank, max_hold, evidence)


def build_btc_candidate_b_plus_signal(*, previous, current, previous_two, previous_three=None,
        profile, atr, ema, norm_slope, futures_oi_delta,
        futures_oi_change_2bar_pct, atm_iv_0dte, previous_atm_iv_0dte,
        rr25_1dte, wall_features, value_step="OVERLAP", developing_dval=None,
        developing_dvah=None, minute_utc=None, wall_expiry_rank=1):
    """BTC Candidate B+ plus accepted Regime C; called only on a completed 30m close."""
    required = (previous, current, previous_two, profile, atr, ema, norm_slope)
    if any(x is None for x in required):
        return None
    entry = _num(current.get("close"))
    high, low = _num(current.get("high")), _num(current.get("low"))
    prev_close = _num(previous.get("close"))
    prev2_close = _num(previous_two.get("close"))
    prev3_close = _num(previous_three.get("close")) if previous_three is not None else None
    prev_low, prev_high = _num(previous.get("low")), _num(previous.get("high"))
    if any(x is None for x in (entry, high, low, prev_close, prev2_close, prev_low, prev_high)):
        return None
    atr, ema, slope = float(atr), float(ema), float(norm_slope)
    if atr <= 0:
        return None
    vah, val, poc = (_num(profile.get(k)) for k in ("vah", "val", "poc"))
    if any(x is None for x in (vah, val, poc)) or vah <= val:
        return None

    # Regime C: first reversal close after an OI washout with extreme, contracting 0-DTE ATM IV.
    iv, prev_iv = _num(atm_iv_0dte), _num(previous_atm_iv_0dte)
    oi_flush = _num(futures_oi_change_2bar_pct)
    if oi_flush is not None and oi_flush <= -0.10 and iv is not None and iv > 1.15 and prev_iv is not None and iv < prev_iv:
        current_open = _num(current.get("open"))
        downside_reversal = prev_close < prev2_close and entry > prev_close and current_open is not None and entry > current_open
        upside_reversal = prev_close > prev2_close and entry < prev_close and current_open is not None and entry < current_open
        if downside_reversal:
            flush_low = min(prev_low, _num(previous_two.get("low")) or prev_low)
            stop = flush_low - atr
            risk = entry - stop
            dval = _num(developing_dval)
            target = dval if dval is not None and dval > entry else entry + 2.0 * risk
            signal = _make_signal("C_POST_WASHOUT", "LONG", entry, stop, target,
                None, 1, 6, {"futures_oi_change_2bar_pct": oi_flush,
                "atm_iv_0dte": iv, "previous_atm_iv_0dte": prev_iv,
                "flush_extreme": flush_low, "developing_dval": dval})
            if signal:
                return signal
        if upside_reversal:
            flush_high = max(prev_high, _num(previous_two.get("high")) or prev_high)
            stop = flush_high + atr
            risk = stop - entry
            dvah = _num(developing_dvah)
            target = dvah if dvah is not None and dvah < entry else entry - 2.0 * risk
            signal = _make_signal("C_POST_WASHOUT", "SHORT", entry, stop, target,
                None, 1, 6, {"futures_oi_change_2bar_pct": oi_flush,
                "atm_iv_0dte": iv, "previous_atm_iv_0dte": prev_iv,
                "flush_extreme": flush_high, "developing_dvah": dvah})
            if signal:
                return signal

    # Expiry wall handover is applied only to wall confirmation. 1-DTE skew is continuous.
    wall_rank = int(wall_expiry_rank or 1)
    rr = _num(rr25_1dte)
    call_doi = _num((wall_features or {}).get("call_wall_doi"))
    put_doi = _num((wall_features or {}).get("put_wall_doi"))

    # Regime B: Tom's 3-Bar Acceptance, across all UTC sessions.
    # Prior close inside VA, then three consecutive completed closes outside.
    inside_before_break = prev3_close is not None and val <= prev3_close <= vah
    short_shape = (inside_before_break and prev2_close < val and
                   prev_close < val and entry < val)
    long_shape = (inside_before_break and prev2_close > vah and
                  prev_close > vah and entry > vah)
    oi_delta = _num(futures_oi_delta)
    if slope < -SLOPE_THRESHOLD and entry < ema and short_shape and value_step != "STEP_UP" and oi_delta is not None and oi_delta > 0 and rr is not None and rr <= -5.0:
        return _make_signal("B_TREND_BREAKOUT", "SHORT", entry, entry + atr,
            entry - 2.5 * atr, 2, wall_rank, 12,
            {"norm_slope": slope, "rr25_1dte": rr, "futures_oi_delta": oi_delta,
             "value_step": value_step})
    if slope > SLOPE_THRESHOLD and entry > ema and long_shape and value_step != "STEP_DOWN" and oi_delta is not None and oi_delta > 0 and rr is not None and rr >= 5.0:
        return _make_signal("B_TREND_BREAKOUT", "LONG", entry, entry - atr,
            entry + 2.5 * atr, 2, wall_rank, 12,
            {"norm_slope": slope, "rr25_1dte": rr, "futures_oi_delta": oi_delta,
             "value_step": value_step})

    # Regime A: flat-slope trap reclaim. B+ guards against extreme 1-DTE skew.
    if abs(slope) <= SLOPE_THRESHOLD:
        long_reclaim = prev_close < val and val < entry < vah
        short_reclaim = prev_close > vah and val < entry < vah
        if long_reclaim and put_doi is not None and put_doi >= 0 and rr is not None and rr > -10.0:
            return _make_signal("A_TRAP_RECLAIM", "LONG", entry, entry - atr,
                _target_to_poc("LONG", entry, atr, poc), 2, wall_rank, 8,
                {"norm_slope": slope, "rr25_1dte": rr, "put_wall_doi": put_doi})
        if short_reclaim and call_doi is not None and call_doi >= 0 and rr is not None and rr < 10.0:
            return _make_signal("A_TRAP_RECLAIM", "SHORT", entry, entry + atr,
                _target_to_poc("SHORT", entry, atr, poc), 2, wall_rank, 8,
                {"norm_slope": slope, "rr25_1dte": rr, "call_wall_doi": call_doi})
    return None


def evaluate_exit(trade: dict, candle: dict, ema_value: float | None = None) -> dict | None:
    """Evaluate on the next completed bar: stop first, target second, then trail/time."""
    high, low, close = (_num(candle.get(k)) for k in ("high", "low", "close"))
    if any(x is None for x in (high, low, close)):
        return None
    side = trade["side"]
    stop, target = float(trade["stop_price"]), float(trade["target_price"])
    if side == "LONG":
        stop_hit, target_hit = low <= stop, high >= target
    else:
        stop_hit, target_hit = high >= stop, low <= target
    if stop_hit:
        return {"exit_reason": "STOP_FIRST_AMBIGUOUS" if target_hit else "STOP",
                "exit_price": stop}
    if target_hit:
        return {"exit_reason": "TARGET", "exit_price": target}
    regime = trade.get("regime")
    if regime == "B_TREND_BREAKOUT" and ema_value is not None:
        if (side == "LONG" and close < ema_value) or (side == "SHORT" and close > ema_value):
            return {"exit_reason": "EMA_TRAIL", "exit_price": close}
    bars_held = int(trade.get("bars_held") or 0) + 1
    if bars_held >= int(trade.get("max_hold_bars") or 12):
        return {"exit_reason": "MAX_HOLD", "exit_price": close}
    return None


def fee_r(entry_price: float, exit_price: float, risk_points: float,
          round_trip_rate: float | None = None, gst_rate: float = GST_RATE,
          fee_mode: str = DEFAULT_FEE_MODE) -> float:
    """Actual entry+exit fees plus GST, expressed in initial-risk R."""
    if risk_points <= 0 or min(entry_price, exit_price) <= 0:
        raise ValueError("Entry, exit and risk must be positive")
    rates = {"MAKER": DELTA_ROUND_TRIP_MAKER_RATE,
             "TAKER": BTC_ROUND_TRIP_TAKER_RATE}
    mode = str(fee_mode).strip().upper()
    if round_trip_rate is None:
        if mode not in rates:
            raise ValueError("fee_mode must be MAKER or TAKER")
        round_trip_rate = rates[mode]
    elif round_trip_rate < 0:
        raise ValueError("round_trip_rate must be nonnegative")
    per_side = round_trip_rate / 2.0
    fees = (entry_price * per_side + exit_price * per_side) * (1.0 + gst_rate)
    return fees / risk_points


def deterministic_trade_key(symbol: str, regime: str, side: str, candle_close: str) -> str:
    raw = "|".join(("SHADOW_V2_1", symbol, regime, side, candle_close))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def display_slope_label(regime: str) -> str:
    """Map internal FLAT to the dashboard's beginner-friendly YELLOW label."""
    return {"GREEN": "GREEN", "RED": "RED", "FLAT": "YELLOW"}.get(regime, "UNAVAILABLE")
