"""Pure safety checks for the AIE Phase 1B observer; no I/O or persistence."""
from __future__ import annotations

import math
from datetime import timedelta
from typing import Any

DATABASE_NAME = "amt_research"
SOURCE_ALLOWED_HOSTS = frozenset({
    "ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech",
    "ep-sparkling-queen-aoqgp0mw-pooler.c-2.ap-southeast-1.aws.neon.tech",
})
PRODUCTION_ALLOWED_HOSTS = frozenset({
    "ep-morning-mountain-aopl02wv.c-2.ap-southeast-1.aws.neon.tech",
    "ep-morning-mountain-aopl02wv-pooler.c-2.ap-southeast-1.aws.neon.tech",
})
LEDGER_ALLOWED_HOSTS = frozenset({
    "ep-quiet-fire-aonmrr31.c-2.ap-southeast-1.aws.neon.tech",
    "ep-quiet-fire-aonmrr31-pooler.c-2.ap-southeast-1.aws.neon.tech",
})


def normalise_host(host: str) -> str:
    return host.replace("-pooler.", ".")


def validate_dsn_target(dsn_info, *, allowed_hosts, expected_role: str) -> None:
    if not dsn_info.hostname or dsn_info.path.lstrip("/") != DATABASE_NAME:
        raise RuntimeError("AIE_DATABASE_IDENTITY_INVALID")
    if dsn_info.hostname not in allowed_hosts:
        raise RuntimeError("AIE_DATABASE_HOST_NOT_ALLOWLISTED")
    if dsn_info.username != expected_role:
        raise RuntimeError("AIE_DATABASE_ROLE_MISMATCH")


def validate_actual_identity(info, identity, *, allowed_hosts, expected_role: str) -> None:
    if info.dbname != DATABASE_NAME or info.user != expected_role:
        raise RuntimeError("AIE_ACTUAL_DATABASE_OR_ROLE_MISMATCH")
    if info.host not in allowed_hosts:
        raise RuntimeError("AIE_ACTUAL_HOST_NOT_ALLOWLISTED")
    if (
        identity["database"] != DATABASE_NAME
        or identity["current_user"] != expected_role
        or identity["session_user"] != expected_role
    ):
        raise RuntimeError("AIE_ACTUAL_SESSION_IDENTITY_MISMATCH")


def finite_number(value: Any, *, positive=False, nonnegative=False) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return (
        math.isfinite(number)
        and (not positive or number > 0)
        and (not nonnegative or number >= 0)
    )


def valid_ohlc(row: dict, prefix="price_") -> bool:
    keys = [prefix + name for name in ("open", "high", "low", "close")]
    if not all(finite_number(row.get(key), positive=True) for key in keys):
        return False
    op, hi, lo, cl = (float(row[key]) for key in keys)
    return hi >= max(op, cl) and lo <= min(op, cl) and hi >= lo


def valid_oi_ohlc(row: dict) -> bool:
    keys = ["oi_" + name for name in ("open", "high", "low", "close")]
    if not all(finite_number(row.get(key), nonnegative=True) for key in keys):
        return False
    op, hi, lo, cl = (float(row[key]) for key in keys)
    return hi >= max(op, cl) and lo <= min(op, cl) and hi >= lo


def validate_rows(rows: list[dict]) -> dict:
    missing_oi = null_price = invalid_price = null_oi = invalid_oi = 0
    invalid_price_numeric = invalid_oi_numeric = invalid_volume = 0
    price_gaps = oi_gaps = duplicates = 0
    previous_price = previous_oi = None
    seen = set()
    for row in rows:
        stamp = row.get("candle_time")
        if stamp in seen:
            duplicates += 1
        seen.add(stamp)
        price = [row.get("price_" + k) for k in ("open", "high", "low", "close")]
        if any(v is None for v in price):
            null_price += 1
        elif not all(finite_number(v, positive=True) for v in price):
            invalid_price_numeric += 1
        elif not valid_ohlc(row):
            invalid_price += 1
        volume = row.get("price_volume")
        if volume is not None and not finite_number(volume, nonnegative=True):
            invalid_volume += 1
        if previous_price is not None and stamp - previous_price != timedelta(minutes=30):
            price_gaps += 1
        previous_price = stamp

        if row.get("oi_id") is None:
            missing_oi += 1
            continue
        oi = [row.get("oi_" + k) for k in ("open", "high", "low", "close")]
        if any(v is None for v in oi):
            null_oi += 1
        elif not all(finite_number(v, nonnegative=True) for v in oi):
            invalid_oi_numeric += 1
        else:
            op, hi, lo, cl = map(float, oi)
            if hi < max(op, cl) or lo > min(op, cl) or hi < lo:
                invalid_oi += 1
        if previous_oi is not None and stamp - previous_oi != timedelta(minutes=30):
            oi_gaps += 1
        previous_oi = stamp

    price_bad = null_price + invalid_price + invalid_price_numeric
    oi_bad = missing_oi + null_oi + invalid_oi + invalid_oi_numeric
    return {
        "price_rows": len(rows), "oi_missing_rows": missing_oi,
        "null_price_ohlc_rows": null_price, "invalid_price_ohlc_rows": invalid_price,
        "invalid_price_numeric_rows": invalid_price_numeric,
        "null_oi_ohlc_rows": null_oi, "invalid_oi_ohlc_rows": invalid_oi,
        "invalid_oi_numeric_rows": invalid_oi_numeric,
        "invalid_volume_rows": invalid_volume, "duplicate_candle_timestamps": duplicates,
        "price_non_30m_steps": price_gaps, "oi_non_30m_steps": oi_gaps,
        "oi_alignment": "PASS" if rows and missing_oi == 0 else "CHECK",
        "price_ohlc_quality": "PASS" if rows and price_bad == 0 else "CHECK",
        "oi_ohlc_quality": "PASS" if rows and oi_bad == 0 else "CHECK",
        "sequence_quality": "PASS" if rows and not price_gaps and not oi_gaps and not duplicates else "CHECK",
    }


def auction_sequence_accounting(rows, auction_start, expected_close) -> dict:
    interval = timedelta(minutes=30)
    expected_count = max(0, int((expected_close - auction_start).total_seconds() // 1800))
    expected = {auction_start + interval * i for i in range(expected_count)}
    observed = [r["candle_time"] for r in rows]
    observed_set = set(observed)
    missing = sorted(expected - observed_set)
    unexpected = observed_set - expected
    duplicates = len(observed) - len(observed_set)
    return {
        "expected_bars_through_latest_completed_boundary": expected_count,
        "observed_bars": len(observed),
        "missing_expected_bars": len(missing),
        "duplicate_timestamps": duplicates,
        "unexpected_timestamps": len(unexpected),
        "first_missing_candle_open": missing[0] if missing else None,
        "latest_expected_close": expected_close,
        "sequence_complete": not missing and not duplicates and not unexpected,
    }


def stable_candle_fingerprint_rows(rows):
    stable = []
    for row in rows:
        stable.append({
            key: value for key, value in row.items()
            if key not in {"retrieved_at", "price_retrieved_at", "oi_retrieved_at"}
        })
    return stable


def auction_ready_for_state(sequence: dict, price_ohlc_quality: str) -> bool:
    return bool(sequence.get("sequence_complete")) and price_ohlc_quality == "PASS"
