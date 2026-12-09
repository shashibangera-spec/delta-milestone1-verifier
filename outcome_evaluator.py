"""Pure, offline AIE Phase 1C forward-outcome evaluator."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any, Iterable, Mapping

BAR_INTERVAL = timedelta(minutes=30)
DEFAULT_HORIZONS = (2, 8, 24)
DEFAULT_GRACE_BARS = 2
OUTCOME_NAME = "FORWARD_PATH_METRICS_V1"


def _aware_utc(value: datetime, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _number(row: Mapping[str, Any], key: str) -> float:
    value = row.get(key)
    if value is None or isinstance(value, bool):
        raise ValueError(f"{key}_MISSING_OR_INVALID")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{key}_MISSING_OR_INVALID") from exc
    if not isfinite(number):
        raise ValueError(f"{key}_NON_FINITE")
    return number


def _valid_ohlc(row: Mapping[str, Any]) -> tuple[float, float, float]:
    high, low = _number(row, "high"), _number(row, "low")
    close, open_price = _number(row, "close"), _number(row, "open")
    if high < low or high < max(open_price, close) or low > min(open_price, close):
        raise ValueError("INVALID_OHLC_RELATIONSHIP")
    return high, low, close


def _classify(close: float, vah: float, val: float) -> str:
    if close > vah:
        return "ABOVE"
    if close < val:
        return "BELOW"
    return "WITHIN"


def evaluate_horizon(
    report: Mapping[str, Any],
    future_candles: Iterable[Mapping[str, Any]],
    *,
    horizon_bars: int,
    as_of: datetime,
    grace_bars: int = DEFAULT_GRACE_BARS,
) -> dict[str, Any]:
    """Pure evaluator; no database, network, scheduler, or persistence behavior.

    Candle mappings require aware candle_time, OHLC fields, and finalized=True.
    Missing/invalid data remains PENDING until horizon_end + grace interval;
    at that exact deadline it becomes INSUFFICIENT_DATA.
    """
    if report.get("symbol") != "BTCUSD":
        raise ValueError("PHASE1C_SUPPORTS_BTCUSD_ONLY")
    if isinstance(horizon_bars, bool) or horizon_bars not in DEFAULT_HORIZONS:
        raise ValueError("UNSUPPORTED_HORIZON_BARS")
    if isinstance(grace_bars, bool) or not isinstance(grace_bars, int) or grace_bars < 0:
        raise ValueError("GRACE_BARS_MUST_BE_NON_NEGATIVE_INTEGER")

    anchor_time = _aware_utc(report.get("candle_close"), "report.candle_close")
    evaluated_at = _aware_utc(as_of, "as_of")
    current = ((report.get("evidence") or {}).get("auction") or {}).get("current") or {}
    profile = current.get("developing_profile") or {}
    if not profile.get("available"):
        raise ValueError("REPORT_DEVELOPING_PROFILE_UNAVAILABLE")
    vah, val = _number({"v": profile.get("vah")}, "v"), _number({"v": profile.get("val")}, "v")
    if vah < val:
        raise ValueError("REPORT_VALUE_AREA_INVALID")
    anchor_close = _number({"v": current.get("last_close")}, "v")
    if anchor_close <= 0:
        raise ValueError("REPORT_ANCHOR_CLOSE_MUST_BE_POSITIVE")

    expected = [anchor_time + BAR_INTERVAL * i for i in range(horizon_bars)]
    horizon_end = anchor_time + BAR_INTERVAL * horizon_bars
    grace_deadline = horizon_end + BAR_INTERVAL * grace_bars
    expected_set = set(expected)
    by_time: dict[datetime, Mapping[str, Any]] = {}
    duplicates: list[str] = []
    for row in future_candles:
        stamp = _aware_utc(row.get("candle_time"), "candle_time")
        if stamp not in expected_set:
            continue
        if stamp in by_time:
            duplicates.append(stamp.isoformat())
        else:
            by_time[stamp] = row

    reasons: list[str] = []
    if duplicates:
        reasons.append("DUPLICATE_CANDLE_TIMESTAMPS")
    selected: list[tuple[float, float, float]] = []
    missing = []
    for stamp in expected:
        row = by_time.get(stamp)
        if row is None:
            missing.append(stamp.isoformat())
            continue
        try:
            if row.get("finalized") is not True:
                raise ValueError("CANDLE_NOT_FINALIZED")
            if stamp + BAR_INTERVAL > evaluated_at:
                raise ValueError("CANDLE_NOT_CLOSED_AS_OF_EVALUATION")
            selected.append(_valid_ohlc(row))
        except ValueError as exc:
            reasons.append(str(exc))
    if missing:
        reasons.append("MISSING_EXPECTED_CANDLES")
    if len(selected) != horizon_bars:
        reasons.append("INCOMPLETE_HORIZON")

    result = {
        "outcome_name": OUTCOME_NAME,
        "horizon_bars": horizon_bars,
        "horizon_start": anchor_time.isoformat(),
        "horizon_end": horizon_end.isoformat(),
        "grace_deadline": grace_deadline.isoformat(),
        "evaluated_at": evaluated_at.isoformat(),
        "resolved_through": None,
        "status": "PENDING",
        "reason_codes": sorted(set(reasons)),
    }
    if reasons:
        if evaluated_at >= grace_deadline:
            result["status"] = "INSUFFICIENT_DATA"
            observed_closes = [
                stamp + BAR_INTERVAL for stamp in by_time
                if stamp + BAR_INTERVAL <= evaluated_at
            ]
            result["resolved_through"] = max(observed_closes).isoformat() if observed_closes else None
        return result
    if evaluated_at < horizon_end:
        result["reason_codes"] = ["HORIZON_NOT_ELAPSED"]
        return result

    highs, lows, closes = [x[0] for x in selected], [x[1] for x in selected], [x[2] for x in selected]
    locations = [_classify(close, vah, val) for close in closes]
    ending_close = closes[-1]
    result.update({
        "status": "RESOLVED",
        "resolved_through": horizon_end.isoformat(),
        "reason_codes": [],
        "anchor_close": anchor_close,
        "ending_close": ending_close,
        "forward_return_pct": (ending_close / anchor_close - 1.0) * 100.0,
        "maximum_future_high": max(highs),
        "minimum_future_low": min(lows),
        "maximum_upside_pct": (max(highs) / anchor_close - 1.0) * 100.0,
        "maximum_downside_pct": (min(lows) / anchor_close - 1.0) * 100.0,
        "close_location_counts": {
            "above": locations.count("ABOVE"),
            "within": locations.count("WITHIN"),
            "below": locations.count("BELOW"),
        },
        "bars_evaluated": len(selected),
        "reference_value_area": {"vah": vah, "val": val, "source": "FROZEN_REPORT_EVIDENCE"},
        "measurement_only": True,
    })
    return result
