"""Offline, deterministic AIE shadow-trade lifecycle primitives.

This module has no connection factory, environment lookup, scheduler, broker API,
or live database dependency. Callers supply finalized BTCUSD candles and persistence.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Callable, Mapping

BAR = timedelta(minutes=30)
PENDING_ENTRY_MAX_BARS = 4
ACTIVE_MAX_BARS = 24
SYMBOL = "BTCUSD"
DIRECTIONS = frozenset({"LONG", "SHORT"})
TERMINAL_STATES = frozenset({
    "CLOSED_TARGET", "CLOSED_INVALIDATED", "CLOSED_HUMAN", "EXPIRED",
})
ENTRY_MODES = frozenset({"HUMAN_ACTUAL_ENTRY", "SYSTEM_SHADOW_ENTRY"})


class TradeValidationError(ValueError):
    """A submitted plan, entry, or transition violates the frozen contract."""


def aware_utc(value: datetime, field: str = "timestamp") -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise TradeValidationError(f"{field.upper()}_MUST_BE_ISO8601") from None
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise TradeValidationError(f"{field.upper()}_MUST_BE_TIMEZONE_AWARE")
    return value.astimezone(timezone.utc)


def decimal_value(value: Any, field: str, *, positive: bool = True) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise TradeValidationError(f"{field.upper()}_MUST_BE_NUMERIC") from None
    if not number.is_finite() or (positive and number <= 0):
        raise TradeValidationError(f"{field.upper()}_MUST_BE_FINITE_POSITIVE")
    return number


def _canonical(value: Any) -> Any:
    if isinstance(value, datetime):
        return aware_utc(value).isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _canonical(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_canonical(v) for v in value]
    return value


def stable_hash(value: Any) -> str:
    payload = json.dumps(_canonical(value), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def next_eligible_bar_open(approved_at: datetime) -> datetime:
    """First UTC 30m grid open >= approval; exact-boundary approval is eligible now."""
    stamp = aware_utc(approved_at, "approved_at")
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = stamp - epoch
    epoch_us = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    interval_us = int(BAR.total_seconds() * 1_000_000)
    rounded_us = ((epoch_us + interval_us - 1) // interval_us) * interval_us
    return epoch + timedelta(microseconds=rounded_us)


def derive_episode_identity(
    *, symbol: str, scenario_key: str, direction: str, episode_started_at: datetime
) -> dict[str, str]:
    symbol = str(symbol).upper().strip()
    scenario_key = str(scenario_key).upper().strip()
    direction = str(direction).upper().strip()
    started = aware_utc(episode_started_at, "episode_started_at")
    if symbol != SYMBOL:
        raise TradeValidationError("UNSUPPORTED_SYMBOL")
    if not scenario_key or direction not in DIRECTIONS:
        raise TradeValidationError("INVALID_EPISODE_IDENTITY")
    identity = {
        "version": "aie-episode-v1",
        "symbol": symbol,
        "scenario_key": scenario_key,
        "direction": direction,
        "episode_started_at": started.isoformat(),
    }
    return {
        "episode_key": hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "episode_started_at": started.isoformat(),
    }


@dataclass(frozen=True)
class EntryPlan:
    direction: str
    entry_mode: str
    invalidation_price: Decimal
    target_price: Decimal
    entry_reference: Decimal | None = None

    @classmethod
    def parse(cls, payload: Mapping[str, Any]) -> "EntryPlan":
        if not isinstance(payload, Mapping):
            raise TradeValidationError("ENTRY_PLAN_OBJECT_REQUIRED")
        direction = str(payload.get("direction", "")).upper()
        mode = str(payload.get("entry_mode", "")).upper()
        if direction not in DIRECTIONS:
            raise TradeValidationError("INVALID_DIRECTION")
        if mode not in ENTRY_MODES:
            raise TradeValidationError("INVALID_ENTRY_MODE")
        invalidation = decimal_value(payload.get("invalidation_price"), "invalidation_price")
        target = decimal_value(payload.get("target_price"), "target_price")
        reference = payload.get("entry_reference")
        reference_value = decimal_value(reference, "entry_reference") if reference is not None else None
        if reference_value is not None:
            validate_risk_geometry(direction, reference_value, invalidation, target)
        return cls(direction, mode, invalidation, target, reference_value)


def validate_risk_geometry(
    direction: str, entry: Decimal, invalidation: Decimal, target: Decimal
) -> dict[str, str]:
    entry = decimal_value(entry, "entry")
    invalidation = decimal_value(invalidation, "invalidation")
    target = decimal_value(target, "target")
    if direction == "LONG":
        risk, reward = entry - invalidation, target - entry
    elif direction == "SHORT":
        risk, reward = invalidation - entry, entry - target
    else:
        raise TradeValidationError("INVALID_DIRECTION")
    if risk <= 0:
        raise TradeValidationError("INVALIDATION_MUST_BE_BEYOND_ENTRY")
    if reward <= 0:
        raise TradeValidationError("TARGET_MUST_BE_BEYOND_ENTRY")
    return {
        "risk_distance": str(risk),
        "reward_distance": str(reward),
        "risk_reward": str(reward / risk),
    }


def validate_human_entry(
    *, entry_price: Any, entry_at: datetime, approved_at: datetime, now: datetime
) -> dict[str, Any]:
    price = decimal_value(entry_price, "entry_price")
    entered = aware_utc(entry_at, "entry_at")
    approved = aware_utc(approved_at, "approved_at")
    cutoff = aware_utc(now, "now")
    if entered < approved:
        raise TradeValidationError("HUMAN_ENTRY_CANNOT_PRECEDE_APPROVAL")
    if entered > cutoff:
        raise TradeValidationError("HUMAN_ENTRY_CANNOT_BE_IN_FUTURE")
    return {"entry_price": str(price), "entry_at": entered.isoformat(),
            "entry_provenance": "HUMAN_REPORTED_NOT_BROKER_VERIFIED"}


def validate_human_close(*, exit_price: Any, exit_at: datetime, now: datetime) -> dict[str, Any]:
    price = decimal_value(exit_price, "exit_price")
    exited = aware_utc(exit_at, "exit_at")
    cutoff = aware_utc(now, "now")
    if exited > cutoff:
        raise TradeValidationError("HUMAN_EXIT_CANNOT_BE_IN_FUTURE")
    return {"exit_price": str(price), "exit_at": exited.isoformat(),
            "exit_provenance": "HUMAN_REPORTED_NOT_BROKER_VERIFIED"}


def validate_candle(candle: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(candle, Mapping):
        raise TradeValidationError("CANDLE_OBJECT_REQUIRED")
    opened = aware_utc(candle.get("candle_time"), "candle_time")
    close_time = aware_utc(candle.get("candle_close_time", opened + BAR), "candle_close_time")
    if close_time != opened + BAR:
        raise TradeValidationError("CANDLE_INTERVAL_NOT_30M")
    values = {k: decimal_value(candle.get(k), k) for k in ("open", "high", "low", "close")}
    if values["high"] < max(values["open"], values["close"], values["low"]):
        raise TradeValidationError("INVALID_CANDLE_OHLC")
    if values["low"] > min(values["open"], values["close"], values["high"]):
        raise TradeValidationError("INVALID_CANDLE_OHLC")
    if opened.timestamp() % BAR.total_seconds() != 0:
        raise TradeValidationError("CANDLE_OFF_30M_GRID")
    return {"candle_time": opened, "candle_close_time": close_time, **values,
            "source_candle_id": candle.get("source_candle_id"),
            "input_fingerprint": candle.get("input_fingerprint") or stable_hash(candle)}


def _touches(direction: str, candle: Mapping[str, Any], invalidation: Decimal,
             target: Decimal) -> tuple[bool, bool]:
    if direction == "LONG":
        return candle["low"] <= invalidation, candle["high"] >= target
    return candle["high"] >= invalidation, candle["low"] <= target


def process_finalized_candle(trade: Mapping[str, Any], candle: Mapping[str, Any]) -> dict[str, Any]:
    """Pure one-candle transition. Caller persists result and event atomically."""
    state = trade.get("state")
    if state in TERMINAL_STATES:
        raise TradeValidationError("TERMINAL_TRADE_IMMUTABLE")
    bar = validate_candle(candle)
    result = dict(trade)
    events: list[dict[str, Any]] = []
    last = trade.get("last_processed_candle_open")
    if last is not None and bar["candle_time"] <= aware_utc(last, "last_processed_candle_open"):
        return {"trade": result, "events": [], "duplicate": True}
    if state == "APPROVED_NEEDS_ENTRY_PLAN":
        return {"trade": result, "events": [], "waiting_for_entry_plan": True}
    if state == "PENDING_ENTRY":
        eligible = aware_utc(trade["next_eligible_bar_open"], "next_eligible_bar_open")
        if bar["candle_time"] < eligible:
            return {"trade": result, "events": [], "not_eligible": True}
        if bar["candle_time"] != eligible + BAR * int(trade.get("pending_bars_elapsed", 0)):
            # Keep the pending state and counter unchanged. The caller must replay
            # the missing finalized source bars in order before this trade advances.
            events.append({"event_type": "DATA_GAP_DETECTED", "candle_time": bar["candle_time"].isoformat()})
            return {"trade": result, "events": events, "data_gap": True}
        elapsed = int(trade.get("pending_bars_elapsed", 0)) + 1
        result["pending_bars_elapsed"] = elapsed
        plan = trade.get("entry_plan") or {}
        direction = plan.get("direction")
        # HUMAN_ACTUAL_ENTRY is established only by the authenticated human-entry
        # endpoint. The worker never substitutes a candle open for a human fill.
        if trade.get("entry_mode") == "HUMAN_ACTUAL_ENTRY":
            result["last_processed_candle_open"] = bar["candle_time"].isoformat()
            if elapsed >= PENDING_ENTRY_MAX_BARS:
                result["state"] = "EXPIRED"
                result["expiry_reason"] = "PENDING_ENTRY_4_ELIGIBLE_BARS"
                events.append({"event_type": "TRADE_EXPIRED", "reason": result["expiry_reason"]})
            else:
                events.append({"event_type": "PENDING_BAR_PROCESSED", "bar_number": elapsed,
                               "entry_mode": "HUMAN_ACTUAL_ENTRY"})
            return {"trade": result, "events": events, "duplicate": False}
        entry = bar["open"]
        try:
            geometry = validate_risk_geometry(
                direction, entry, Decimal(str(plan["invalidation_price"])),
                Decimal(str(plan["target_price"])),
            )
        except (KeyError, TradeValidationError):
            result["last_processed_candle_open"] = bar["candle_time"].isoformat()
            if elapsed >= PENDING_ENTRY_MAX_BARS:
                result["state"] = "EXPIRED"
                result["expiry_reason"] = "PENDING_ENTRY_4_ELIGIBLE_BARS"
                events.append({"event_type": "TRADE_EXPIRED", "reason": result["expiry_reason"]})
            else:
                events.append({"event_type": "PENDING_BAR_PROCESSED", "bar_number": elapsed})
            return {"trade": result, "events": events}
        result.update({
            "state": "ACTIVE", "entry_price": str(entry),
            "entry_at": bar["candle_time"].isoformat(),
            "entry_provenance": "SYSTEM_SHADOW_OPEN_PRICE",
            "risk": geometry, "active_bars_elapsed": 1,
            "entry_candle_open": bar["candle_time"].isoformat(),
        })
        events.append({"event_type": "ENTRY_ESTABLISHED", "entry_price": str(entry),
                       "entry_at": bar["candle_time"].isoformat(), "risk": geometry})
        # Entry bar is evaluated for exits only from its OHLC under conservative stop-first.
    elif state == "PAUSED_DATA_GAP":
        expected = aware_utc(trade["last_processed_candle_open"], "last_processed_candle_open") + BAR
        if bar["candle_time"] != expected:
            return {"trade": result, "events": [], "still_paused": True}
        result["state"] = "ACTIVE"
        result["active_bars_elapsed"] = int(trade.get("active_bars_elapsed", 0)) + 1
        events.append({"event_type": "DATA_GAP_RECOVERED", "candle_time": bar["candle_time"].isoformat()})
    elif state == "ACTIVE":
        expected = aware_utc(trade["last_processed_candle_open"], "last_processed_candle_open") + BAR
        if bar["candle_time"] != expected:
            result["state"] = "PAUSED_DATA_GAP"
            events.append({"event_type": "DATA_GAP_DETECTED", "candle_time": bar["candle_time"].isoformat()})
            return {"trade": result, "events": events, "data_gap": True}
        result["active_bars_elapsed"] = int(trade.get("active_bars_elapsed", 0)) + 1
    else:
        raise TradeValidationError("UNKNOWN_TRADE_STATE")

    result["last_processed_candle_open"] = bar["candle_time"].isoformat()
    if result["state"] == "ACTIVE":
        plan = result.get("entry_plan") or {}
        invalidation = Decimal(str(plan["invalidation_price"]))
        target = Decimal(str(plan["target_price"]))
        stop_hit, target_hit = _touches(plan["direction"], bar, invalidation, target)
        if stop_hit:
            result.update(state="CLOSED_INVALIDATED", exit_price=str(invalidation),
                          exit_at=bar["candle_close_time"].isoformat(),
                          close_reason="SAME_BAR_STOP_TARGET_AMBIGUITY" if target_hit else "INVALIDATION_TOUCHED")
            events.append({"event_type": "TRADE_CLOSED_INVALIDATED", "reason": result["close_reason"]})
        elif target_hit:
            result.update(state="CLOSED_TARGET", exit_price=str(target),
                          exit_at=bar["candle_close_time"].isoformat(), close_reason="TARGET_TOUCHED")
            events.append({"event_type": "TRADE_CLOSED_TARGET", "reason": "TARGET_TOUCHED"})
        elif int(result.get("active_bars_elapsed", 0)) >= ACTIVE_MAX_BARS:
            result.update(state="EXPIRED", expiry_reason="ACTIVE_24_BAR_LIMIT")
            events.append({"event_type": "TRADE_EXPIRED", "reason": "ACTIVE_24_BAR_LIMIT"})
    return {"trade": result, "events": events, "duplicate": False}


def close_trade_human(trade: Mapping[str, Any], *, exit_price: Any, exit_at: datetime,
                      now: datetime, reason: str = "HUMAN_CLOSE") -> dict[str, Any]:
    if trade.get("state") in TERMINAL_STATES:
        raise TradeValidationError("TERMINAL_TRADE_IMMUTABLE")
    if trade.get("state") not in {"ACTIVE", "PAUSED_DATA_GAP"}:
        raise TradeValidationError("ONLY_ENTERED_TRADE_CAN_BE_CLOSED")
    closure = validate_human_close(exit_price=exit_price, exit_at=exit_at, now=now)
    if trade.get("entry_at") is not None and aware_utc(exit_at, "exit_at") < aware_utc(
        trade["entry_at"], "entry_at"
    ):
        raise TradeValidationError("HUMAN_EXIT_CANNOT_PRECEDE_ENTRY")
    return {**dict(trade), **closure, "state": "CLOSED_HUMAN",
            "close_reason": str(reason).strip() or "HUMAN_CLOSE"}


def request_fingerprint(endpoint: str, idempotency_key: str, payload: Mapping[str, Any]) -> str:
    if endpoint not in {"/admit", "/entry", "/entry-plan", "/close"}:
        raise TradeValidationError("UNSUPPORTED_IDEMPOTENCY_ENDPOINT")
    if not str(idempotency_key).strip():
        raise TradeValidationError("IDEMPOTENCY_KEY_REQUIRED")
    return stable_hash({"endpoint": endpoint, "idempotency_key": idempotency_key,
                        "payload": payload})


def execute_persistent_idempotency(
    conn: Any, *, endpoint: str, idempotency_key: str, payload: Mapping[str, Any],
    operation: Callable[[], Mapping[str, Any]],
) -> dict[str, Any]:
    """Execute operation once per key; caller owns transaction around this function."""
    digest = request_fingerprint(endpoint, idempotency_key, payload)
    conn.execute("""
        INSERT INTO auction_intelligence.shadow_trade_requests
          (endpoint, idempotency_key, request_hash)
        VALUES (%s, %s, %s)
        ON CONFLICT (endpoint, idempotency_key) DO NOTHING
    """, (endpoint, idempotency_key, digest))
    row = conn.execute("""
        SELECT request_hash, response_json
        FROM auction_intelligence.shadow_trade_requests
        WHERE endpoint=%s AND idempotency_key=%s
        FOR UPDATE
    """, (endpoint, idempotency_key)).fetchone()
    if row["request_hash"] != digest:
        raise TradeValidationError("IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST")
    if row["response_json"] is not None:
        return {**row["response_json"], "idempotent_replay": True}
    response = dict(operation())
    conn.execute("""
        UPDATE auction_intelligence.shadow_trade_requests
        SET response_json=%s::jsonb, completed_at=clock_timestamp()
        WHERE endpoint=%s AND idempotency_key=%s
    """, (json.dumps(_canonical(response), separators=(",", ":")), endpoint, idempotency_key))
    return {**response, "idempotent_replay": False}
