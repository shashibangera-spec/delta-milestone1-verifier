"""Descriptive NIFTY spot options summaries and indicative Black-76 calculations."""
from __future__ import annotations

from collections import defaultdict
from datetime import timezone
import math
from statistics import NormalDist, median


def _number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError, OverflowError):
        return None


def black76_greeks(forward, strike, volatility, time_years, discount_factor=1.0,
                   option_type="CE"):
    """Return discounted Black-76 forward delta and gamma; volatility is decimal."""
    f, k, sigma, t, discount = map(_number, (forward, strike, volatility, time_years, discount_factor))
    if any(x is None for x in (f, k, sigma, t, discount)) or min(f, k, sigma, t, discount) <= 0:
        return None
    root_t = math.sqrt(t)
    sigma_root_t = sigma * root_t
    d1 = (math.log(f / k) + 0.5 * sigma * sigma * t) / sigma_root_t
    cdf = NormalDist().cdf(d1)
    pdf = math.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi)
    if str(option_type).upper() in ("PE", "P", "PUT"):
        delta = discount * (cdf - 1.0)
    else:
        delta = discount * cdf
    gamma = discount * pdf / (f * sigma_root_t)
    return {"delta": delta, "gamma": gamma, "d1": d1}


def derive_synthetic_forward(rows, spot_price):
    """Estimate F from matched CE/PE last-price parity under a zero-carry approximation.

    F_i = K + CE_LTP - PE_LTP. Caller must label this as an indicative estimate,
    not an observed NSE futures price.
    """
    spot = _number(spot_price)
    if spot is None or spot <= 0:
        return None
    pairs = {}
    for row in rows or []:
        strike = _number(row.get("strike_price"))
        premium = _number(row.get("last_price"))
        side = str(row.get("option_type", "")).upper()
        if strike is None or premium is None or premium <= 0 or side not in ("CE", "PE"):
            continue
        pairs.setdefault(strike, {})[side] = premium
    estimates = []
    for strike, pair in pairs.items():
        if "CE" not in pair or "PE" not in pair:
            continue
        estimate = strike + pair["CE"] - pair["PE"]
        if estimate > 0 and abs(estimate - spot) / spot <= 0.05:
            estimates.append(estimate)
    if len(estimates) < 3:
        return None
    forward = median(estimates)
    deviations = [abs(x - forward) for x in estimates]
    return {"forward": forward, "matched_strikes": len(estimates),
            "median_abs_deviation": median(deviations),
            "method": "PUT_CALL_PARITY_ZERO_CARRY_INDICATIVE"}


def enrich_nifty_chain_with_greeks(rows, spot_price, expiry_ts, snapshot_ts):
    """Add indicative Black-76 Greeks using a zero-carry put-call-parity forward.

    No external rates/futures feed is queried. The parity forward uses matched CE/PE
    last prices and is explicitly marked indicative; fewer than three pairs fails closed.
    """
    if expiry_ts.tzinfo is None:
        expiry_ts = expiry_ts.replace(tzinfo=timezone.utc)
    if snapshot_ts.tzinfo is None:
        snapshot_ts = snapshot_ts.replace(tzinfo=timezone.utc)
    expiry_utc = expiry_ts.astimezone(timezone.utc)
    snapshot_utc = snapshot_ts.astimezone(timezone.utc)
    t_years = (expiry_utc - snapshot_utc).total_seconds() / (365.0 * 24 * 60 * 60)
    parity = derive_synthetic_forward(rows, spot_price)
    result = []
    for original in rows or []:
        row = dict(original)
        row["synthetic_forward"] = parity["forward"] if parity else None
        row["synthetic_forward_mad"] = parity["median_abs_deviation"] if parity else None
        row["synthetic_forward_pair_count"] = parity["matched_strikes"] if parity else 0
        row["discount_factor"] = 1.0
        row["time_to_expiry_years"] = t_years if t_years > 0 else None
        row["synthetic_delta"] = None
        row["synthetic_gamma"] = None
        row["greeks_method"] = "UNAVAILABLE_INSUFFICIENT_PARITY_PAIRS" if parity is None else "BLACK76_PUT_CALL_PARITY_ZERO_CARRY_INDICATIVE"
        iv_percent = _number(row.get("implied_volatility"))
        strike = _number(row.get("strike_price"))
        if parity is not None and t_years > 0 and iv_percent is not None and iv_percent > 0 and strike is not None:
            greeks = black76_greeks(parity["forward"], strike, iv_percent / 100.0,
                                    t_years, 1.0, row.get("option_type", "CE"))
            if greeks is not None:
                row["synthetic_delta"] = greeks["delta"]
                row["synthetic_gamma"] = greeks["gamma"]
        result.append(row)
    return result


def interpolate_25d(points):
    """Interpolate at |delta|=.25 only with an observed lower and upper bracket."""
    valid = sorted((abs(float(delta)), float(iv)) for delta, iv in points
                   if _number(delta) is not None and _number(iv) is not None
                   and abs(float(delta)) > 0 and float(iv) >= 0)
    exact = [iv for delta, iv in valid if math.isclose(delta, 0.25, abs_tol=1e-9)]
    if exact:
        return exact[0]
    lower = [(d, iv) for d, iv in valid if d < 0.25]
    upper = [(d, iv) for d, iv in valid if d > 0.25]
    if not lower or not upper:
        return None
    lo_d, lo_iv = max(lower, key=lambda x: x[0])
    hi_d, hi_iv = min(upper, key=lambda x: x[0])
    if hi_d <= lo_d:
        return None
    return lo_iv + ((0.25 - lo_d) / (hi_d - lo_d)) * (hi_iv - lo_iv)


def _wall_rows(strikes, side):
    result = []
    oi_key = "call_oi" if side == "CE" else "put_oi"
    gamma_key = "call_gamma" if side == "CE" else "put_gamma"
    delta_key = "call_change_30m" if side == "CE" else "put_change_30m"
    for strike, values in strikes.items():
        oi, gamma = values[oi_key], values[gamma_key]
        if oi is None or gamma is None or oi <= 0 or gamma <= 0:
            continue
        change = values[delta_key]
        result.append({
            "strike_price": strike,
            "oi": oi,
            "gamma": gamma,
            "gex": gamma * oi,
            "change_in_oi_30m": change,
            "status": "UNAVAILABLE" if change is None else ("HOLDING" if change >= 0 else "REDUCING"),
        })
    return sorted(result, key=lambda x: (-x["gex"], x["strike_price"]))[:2]


def _one_expiry_context(selected, spot, baselines):
    by = defaultdict(lambda: {
        "call_oi": 0.0, "put_oi": 0.0,
        "call_gamma": None, "put_gamma": None,
        "call_change_30m": None, "put_change_30m": None,
    })
    calls, puts = [], []
    for row in selected:
        strike = _number(row.get("strike_price"))
        oi = _number(row.get("open_interest"))
        if strike is None or oi is None or oi < 0:
            continue
        item = by[strike]
        side = str(row.get("option_type", "")).upper()
        gamma = _number(row.get("synthetic_gamma"))
        if side == "CE":
            item["call_oi"] += oi
            calls.append((strike, oi))
            item["call_gamma"] = gamma
        elif side == "PE":
            item["put_oi"] += oi
            puts.append((strike, oi))
            item["put_gamma"] = gamma

        prior = baselines.get((row.get("expiry_date"), row.get("strike_price"), side))
        change = oi - (_number(prior.get("open_interest")) if prior else oi)
        if prior is not None:
            if side == "CE":
                item["call_change_30m"] = change
            elif side == "PE":
                item["put_change_30m"] = change

    strikes = sorted(by)
    if not strikes:
        return None
    call_total, put_total = sum(x[1] for x in calls), sum(x[1] for x in puts)
    payouts = {
        k: sum(max(k - s, 0) * oi for s, oi in calls)
           + sum(max(s - k, 0) * oi for s, oi in puts)
        for k in strikes
    }
    call_25 = interpolate_25d(
        (_number(r.get("synthetic_delta")), _number(r.get("implied_volatility")))
        for r in selected if str(r.get("option_type", "")).upper() == "CE"
    )
    put_25 = interpolate_25d(
        (_number(r.get("synthetic_delta")), _number(r.get("implied_volatility")))
        for r in selected if str(r.get("option_type", "")).upper() == "PE"
    )
    atm_ivs = [
        _number(r.get("implied_volatility")) for r in selected
        if _number(r.get("synthetic_delta")) is not None
        and 0.40 <= abs(_number(r.get("synthetic_delta"))) <= 0.60
        and _number(r.get("implied_volatility")) is not None
    ]
    call_wall = max(calls, key=lambda x: (x[1], -x[0]))[0] if calls else None
    put_wall = max(puts, key=lambda x: (x[1], x[0]))[0] if puts else None
    otm_calls = sorted((r for r in selected if str(r.get("option_type", "")).upper() == "CE"
        and (_number(r.get("strike_price")) or 0) > spot and _number(r.get("implied_volatility")) is not None),
        key=lambda r: _number(r["strike_price"]))[:10]
    otm_puts = sorted((r for r in selected if str(r.get("option_type", "")).upper() == "PE"
        and (_number(r.get("strike_price")) or 0) < spot and _number(r.get("implied_volatility")) is not None),
        key=lambda r: _number(r["strike_price"]), reverse=True)[:10]
    otm_call_iv = sum(_number(r["implied_volatility"]) for r in otm_calls) / len(otm_calls) if otm_calls else None
    otm_put_iv = sum(_number(r["implied_volatility"]) for r in otm_puts) / len(otm_puts) if otm_puts else None
    forwards = [_number(r.get("synthetic_forward")) for r in selected if _number(r.get("synthetic_forward")) is not None]
    forward_mads = [_number(r.get("synthetic_forward_mad")) for r in selected if _number(r.get("synthetic_forward_mad")) is not None]
    forward_counts = [_number(r.get("synthetic_forward_pair_count")) for r in selected if _number(r.get("synthetic_forward_pair_count")) is not None]
    methods = [r.get("greeks_method") for r in selected if r.get("greeks_method")]
    return {
        "synthetic_forward": forwards[0] if forwards else None,
        "synthetic_forward_mad": forward_mads[0] if forward_mads else None,
        "synthetic_forward_pair_count": int(forward_counts[0]) if forward_counts else 0,
        "greeks_method": methods[0] if methods else "UNAVAILABLE",
        "max_pain": min(strikes, key=lambda k: (payouts[k], k)),
        "max_pain_label": "Expiry Reference / OI-Derived Estimate",
        "local_pcr": put_total / call_total if call_total else None,
        "total_call_oi": call_total, "total_put_oi": put_total,
        "largest_call_strike": max(calls, key=lambda x: (x[1], -x[0]))[0] if calls else None,
        "largest_call_oi": max((x[1] for x in calls), default=None),
        "largest_put_strike": max(puts, key=lambda x: (x[1], x[0]))[0] if puts else None,
        "largest_put_oi": max((x[1] for x in puts), default=None),
        "call_oi_wall": call_wall,
        "put_oi_wall": put_wall,
        "call25_iv": call_25,
        "put25_iv": put_25,
        "rr25": call_25 - put_25 if call_25 is not None and put_25 is not None else None,
        "rr25_status": "READY" if call_25 is not None and put_25 is not None else "UNAVAILABLE — 25Δ not bracketed",
        "atm_iv": sum(atm_ivs) / len(atm_ivs) if atm_ivs else None,
        "otm_call_iv_avg": otm_call_iv, "otm_put_iv_avg": otm_put_iv,
        "otm_iv_skew": otm_call_iv - otm_put_iv if otm_call_iv is not None and otm_put_iv is not None else None,
        "otm_call_iv_count": len(otm_calls), "otm_put_iv_count": len(otm_puts),
        "call_gex_walls": _wall_rows(by, "CE"),
        "put_gex_walls": _wall_rows(by, "PE"),
        "strikes": [{"strike_price": k, **v} for k, v in sorted(by.items())],
    }


def build_nifty_context(rows, spot_price, snapshot_ts, baselines=None):
    spot = _number(spot_price)
    unavailable = {"status": "UNAVAILABLE", "reason": "No valid spot or snapshot",
                   "metrics": {}, "strikes": [], "changes": [], "expiries": []}
    if spot is None or spot <= 0 or snapshot_ts is None:
        return unavailable
    if snapshot_ts.tzinfo is None:
        snapshot_ts = snapshot_ts.replace(tzinfo=timezone.utc)
    snapshot_utc = snapshot_ts.astimezone(timezone.utc)
    active = []
    for row in rows or []:
        expiry_ts = row.get("expiry_ts")
        if expiry_ts is None:
            continue
        if expiry_ts.tzinfo is None:
            expiry_ts = expiry_ts.replace(tzinfo=timezone.utc)
        if expiry_ts.astimezone(timezone.utc) > snapshot_utc:
            active.append((expiry_ts, row))
    if not active:
        return {**unavailable, "reason": "No active expiry rows"}

    baselines = baselines or {}
    old = {
        (row.get("expiry_date"), row.get("strike_price"), row.get("option_type")): row
        for row in baselines.get("30m", [])
    }
    expiries = []
    for rank, expiry in enumerate(sorted({x[0] for x in active})[:2], start=1):
        selected = [row for ts, row in active if ts == expiry]
        context = _one_expiry_context(selected, spot, old)
        if context is None:
            continue
        expiries.append({
            "expiry_rank": rank,
            "expiry_date": selected[0].get("expiry_date"),
            "expiry_ts": expiry,
            **context,
        })
    if not expiries:
        return {**unavailable, "reason": "No valid strike rows"}
    front = expiries[0]
    changes = []
    for label in ("30m", "session_open"):
        old_rows = {
            (row.get("expiry_date"), row.get("strike_price"), row.get("option_type")): row
            for row in baselines.get(label, [])
        }
        for row in active:
            current = row[1]
            prior = old_rows.get((current.get("expiry_date"), current.get("strike_price"), current.get("option_type")))
            if prior is None:
                continue
            delta = (_number(current.get("open_interest")) or 0) - (_number(prior.get("open_interest")) or 0)
            if abs(delta) >= 5000:
                changes.append({"baseline": label, "strike_price": current["strike_price"],
                                "option_type": current["option_type"], "change_in_oi": delta})
    front_rows = front["strikes"]
    metrics = {
        "synthetic_forward": front["synthetic_forward"],
        "synthetic_forward_mad": front["synthetic_forward_mad"],
        "synthetic_forward_pair_count": front["synthetic_forward_pair_count"],
        "greeks_method": front["greeks_method"],
        "max_pain": front["max_pain"],
        "max_pain_label": front["max_pain_label"],
        "local_pcr": front["local_pcr"],
        "total_call_oi": front["total_call_oi"], "total_put_oi": front["total_put_oi"],
        "call_oi_wall": front["call_oi_wall"],
        "put_oi_wall": front["put_oi_wall"],
        "call25_iv": front["call25_iv"],
        "put25_iv": front["put25_iv"],
        "rr25": front["rr25"],
        "rr25_status": front["rr25_status"],
        "atm_iv": front["atm_iv"],
        "otm_call_iv_avg": front["otm_call_iv_avg"], "otm_put_iv_avg": front["otm_put_iv_avg"],
        "otm_iv_skew": front["otm_iv_skew"],
        "otm_call_iv_count": front["otm_call_iv_count"], "otm_put_iv_count": front["otm_put_iv_count"],
        "call_gex_walls": front["call_gex_walls"],
        "put_gex_walls": front["put_gex_walls"],
    }
    return {
        "status": "READY", "reason": None, "snapshot_ts": snapshot_utc,
        "expiry_date": front["expiry_date"], "spot_price": spot,
        "next_expiry": expiries[1] if len(expiries) > 1 else None,
        "metrics": metrics, "strikes": front_rows, "changes": changes,
        "expiries": expiries,
    }
