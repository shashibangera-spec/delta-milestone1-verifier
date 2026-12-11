"""Deterministic BTCUSD 30-minute structural swing observer.

Only completed candles are accepted. A candidate high/low is confirmed only after
an opposing swing attempt and a later completed close through its reaction level.
The module is pure: it has no database, network, indicator, or execution dependency.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any

BAR = timedelta(minutes=30)


def _stamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _iso(value: Any) -> str | None:
    stamp = _stamp(value)
    return stamp.isoformat() if stamp else None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _candidate(price: float, stamp: datetime) -> dict:
    return {"price": price, "timestamp": stamp.isoformat(),
            "reaction_reference": None, "reaction_timestamp": None,
            "opposing_swing": None, "opposing_swing_timestamp": None}


def empty_market_structure() -> dict:
    return {
        "status": "INSUFFICIENT_DATA",
        "last_candle_open": None,
        "confirmed_highs": [],
        "confirmed_lows": [],
        "developing_high": None,
        "developing_low": None,
        "condition": "OVERLAPPING_UNCLEAR_STRUCTURE",
        "condition_label": "Overlapping / unclear structure",
        "transition_from": None,
        "transition_timestamp": None,
        "transition_reference": None,
        "last_event": None,
        "events": [],
        "last_change": "No completed price candles available.",
        "next_observation": "Wait for completed 30-minute price candles.",
        "data_gap": False,
    }


def _normalise_candidate(value: Any) -> dict | None:
    if not isinstance(value, dict):
        return None
    price = _number(value.get("price"))
    stamp = _iso(value.get("timestamp"))
    if price is None or stamp is None:
        return None
    result = dict(value)
    result["price"] = price
    result["timestamp"] = stamp
    for key in ("reaction_timestamp", "opposing_swing_timestamp"):
        result[key] = _iso(result.get(key))
    for key in ("reaction_reference", "opposing_swing"):
        result[key] = _number(result.get(key))
    return result


def _normalise_swings(values: Any) -> list[dict]:
    result = []
    for item in values if isinstance(values, list) else []:
        if not isinstance(item, dict):
            continue
        price = _number(item.get("price"))
        stamp = _iso(item.get("timestamp"))
        confirmed = _iso(item.get("confirmation_candle_open"))
        if price is None or stamp is None or confirmed is None:
            continue
        swing = dict(item)
        swing.update({"price": price, "timestamp": stamp,
                      "confirmation_candle_open": confirmed,
                      "confirmation_candle_close": _iso(item.get("confirmation_candle_close"))})
        result.append(swing)
    return result[-2:]


def _normalise_state(previous: dict | None) -> dict:
    if not isinstance(previous, dict):
        return empty_market_structure()
    state = empty_market_structure()
    state.update(deepcopy(previous))
    state["last_candle_open"] = _iso(state.get("last_candle_open"))
    state["confirmed_highs"] = _normalise_swings(state.get("confirmed_highs"))
    state["confirmed_lows"] = _normalise_swings(state.get("confirmed_lows"))
    state["developing_high"] = _normalise_candidate(state.get("developing_high"))
    state["developing_low"] = _normalise_candidate(state.get("developing_low"))
    return state


def _label(condition: str) -> str:
    return {
        "HIGHER_HIGHS_HIGHER_LOWS": "Higher highs / higher lows",
        "LOWER_HIGHS_LOWER_LOWS": "Lower highs / lower lows",
        "TRANSITION": "Structural transition",
        "OVERLAPPING_UNCLEAR_STRUCTURE": "Overlapping / unclear structure",
    }.get(condition, "Overlapping / unclear structure")


def _sequence_condition(state: dict) -> str:
    highs, lows = state["confirmed_highs"], state["confirmed_lows"]
    if len(highs) < 2 or len(lows) < 2:
        return "OVERLAPPING_UNCLEAR_STRUCTURE"
    high_change = highs[-1]["price"] - highs[-2]["price"]
    low_change = lows[-1]["price"] - lows[-2]["price"]
    if high_change > 0 and low_change > 0:
        return "HIGHER_HIGHS_HIGHER_LOWS"
    if high_change < 0 and low_change < 0:
        return "LOWER_HIGHS_LOWER_LOWS"
    return "OVERLAPPING_UNCLEAR_STRUCTURE"


def _bar(row: dict) -> tuple[datetime, float, float, float] | None:
    stamp = _stamp(row.get("candle_time"))
    high = _number(row.get("price_high"))
    low = _number(row.get("price_low"))
    close = _number(row.get("price_close"))
    if stamp is None or high is None or low is None or close is None or high < low:
        return None
    return stamp, high, low, close


def _advance_high(state: dict, stamp: datetime, high: float, low: float, close: float,
                  events: list[dict]) -> None:
    candidate = state.get("developing_high")
    if candidate is None:
        state["developing_high"] = _candidate(high, stamp)
        events.append({"type": "CANDIDATE_HIGH_STARTED", "price": high, "timestamp": stamp.isoformat()})
        return

    candidate_price = candidate["price"]
    if high > candidate_price:
        state["developing_high"] = _candidate(high, stamp)
        events.append({"type": "CANDIDATE_HIGH_REPLACED", "price": high, "timestamp": stamp.isoformat(),
                       "invalidated_price": candidate_price})
        return

    reaction = candidate.get("reaction_reference")
    reaction_time = _stamp(candidate.get("reaction_timestamp"))
    opposing = candidate.get("opposing_swing")
    opposing_time = _stamp(candidate.get("opposing_swing_timestamp"))

    # Confirmation is checked against the reaction level known before this candle.
    if (reaction is not None and opposing is not None and opposing_time is not None
            and stamp > opposing_time and close < reaction):
        swing = {
            "price": candidate_price,
            "timestamp": candidate["timestamp"],
            "reaction_reference": reaction,
            "reaction_timestamp": candidate.get("reaction_timestamp"),
            "opposing_swing": opposing,
            "opposing_swing_timestamp": candidate.get("opposing_swing_timestamp"),
            "confirmation_candle_open": stamp.isoformat(),
            "confirmation_candle_close": (stamp + BAR).isoformat(),
            "confirmation_reason": "A later completed 30m candle closed below the reaction low after a lower recovery high failed to exceed the candidate high.",
        }
        state["confirmed_highs"] = (state["confirmed_highs"] + [swing])[-2:]
        events.append({"type": "CONFIRMED_STRUCTURAL_HIGH", **swing})
        next_price = max(opposing, high)
        next_time = stamp if high > opposing else opposing_time
        state["developing_high"] = _candidate(next_price, next_time)
        state["developing_high"]["reaction_reference"] = low
        state["developing_high"]["reaction_timestamp"] = stamp.isoformat()
        return

    if reaction is None or low < reaction:
        candidate["reaction_reference"] = low
        candidate["reaction_timestamp"] = stamp.isoformat()
        candidate["opposing_swing"] = None
        candidate["opposing_swing_timestamp"] = None
        return

    if reaction_time is not None and stamp > reaction_time and high < candidate_price:
        if opposing is None or high > opposing:
            candidate["opposing_swing"] = high
            candidate["opposing_swing_timestamp"] = stamp.isoformat()


def _advance_low(state: dict, stamp: datetime, high: float, low: float, close: float,
                 events: list[dict]) -> None:
    candidate = state.get("developing_low")
    if candidate is None:
        state["developing_low"] = _candidate(low, stamp)
        events.append({"type": "CANDIDATE_LOW_STARTED", "price": low, "timestamp": stamp.isoformat()})
        return

    candidate_price = candidate["price"]
    if low < candidate_price:
        state["developing_low"] = _candidate(low, stamp)
        events.append({"type": "CANDIDATE_LOW_REPLACED", "price": low, "timestamp": stamp.isoformat(),
                       "invalidated_price": candidate_price})
        return

    reaction = candidate.get("reaction_reference")
    reaction_time = _stamp(candidate.get("reaction_timestamp"))
    opposing = candidate.get("opposing_swing")
    opposing_time = _stamp(candidate.get("opposing_swing_timestamp"))

    if (reaction is not None and opposing is not None and opposing_time is not None
            and stamp > opposing_time and close > reaction):
        swing = {
            "price": candidate_price,
            "timestamp": candidate["timestamp"],
            "reaction_reference": reaction,
            "reaction_timestamp": candidate.get("reaction_timestamp"),
            "opposing_swing": opposing,
            "opposing_swing_timestamp": candidate.get("opposing_swing_timestamp"),
            "confirmation_candle_open": stamp.isoformat(),
            "confirmation_candle_close": (stamp + BAR).isoformat(),
            "confirmation_reason": "A later completed 30m candle closed above the reaction high after a higher pullback low held above the candidate low.",
        }
        state["confirmed_lows"] = (state["confirmed_lows"] + [swing])[-2:]
        events.append({"type": "CONFIRMED_STRUCTURAL_LOW", **swing})
        next_price = min(opposing, low)
        next_time = stamp if low < opposing else opposing_time
        state["developing_low"] = _candidate(next_price, next_time)
        state["developing_low"]["reaction_reference"] = high
        state["developing_low"]["reaction_timestamp"] = stamp.isoformat()
        return

    if reaction is None or high > reaction:
        candidate["reaction_reference"] = high
        candidate["reaction_timestamp"] = stamp.isoformat()
        candidate["opposing_swing"] = None
        candidate["opposing_swing_timestamp"] = None
        return

    if reaction_time is not None and stamp > reaction_time and low > candidate_price:
        if opposing is None or low < opposing:
            candidate["opposing_swing"] = low
            candidate["opposing_swing_timestamp"] = stamp.isoformat()


def _refresh_condition(state: dict, stamp: datetime, close: float, events: list[dict]) -> None:
    sequence = _sequence_condition(state)
    transition_from = state.get("transition_from")
    transition_time = _stamp(state.get("transition_timestamp"))
    latest_high_confirmation = _stamp(state["confirmed_highs"][-1].get("confirmation_candle_open")) if state["confirmed_highs"] else None
    latest_low_confirmation = _stamp(state["confirmed_lows"][-1].get("confirmation_candle_open")) if state["confirmed_lows"] else None

    if transition_from:
        both_sides_reconfirmed = (
            latest_high_confirmation is not None and latest_low_confirmation is not None
            and transition_time is not None
            and latest_high_confirmation > transition_time
            and latest_low_confirmation > transition_time
        )
        if sequence in {"HIGHER_HIGHS_HIGHER_LOWS", "LOWER_HIGHS_LOWER_LOWS"} and both_sides_reconfirmed:
            state["condition"] = sequence
            state["transition_from"] = None
            state["transition_timestamp"] = None
            state["transition_reference"] = None
            events.append({"type": "STRUCTURE_REESTABLISHED", "condition": sequence, "timestamp": stamp.isoformat()})
        else:
            state["condition"] = "TRANSITION"
            state["condition_label"] = _label(state["condition"])
            return
    else:
        state["condition"] = sequence
        if sequence == "LOWER_HIGHS_LOWER_LOWS" and state["confirmed_highs"]:
            reference = state["confirmed_highs"][-1]
            if close > reference["price"]:
                state["condition"] = "TRANSITION"
                state["transition_from"] = "BEARISH"
                state["transition_timestamp"] = stamp.isoformat()
                state["transition_reference"] = {"type": "LAST_CONFIRMED_LOWER_HIGH", "price": reference["price"],
                                                  "timestamp": reference["timestamp"]}
                events.append({"type": "BEARISH_STRUCTURE_BROKEN", "reference": state["transition_reference"],
                               "timestamp": stamp.isoformat()})
        elif sequence == "HIGHER_HIGHS_HIGHER_LOWS" and state["confirmed_lows"]:
            reference = state["confirmed_lows"][-1]
            if close < reference["price"]:
                state["condition"] = "TRANSITION"
                state["transition_from"] = "BULLISH"
                state["transition_timestamp"] = stamp.isoformat()
                state["transition_reference"] = {"type": "LAST_CONFIRMED_HIGHER_LOW", "price": reference["price"],
                                                  "timestamp": reference["timestamp"]}
                events.append({"type": "BULLISH_STRUCTURE_BROKEN", "reference": state["transition_reference"],
                               "timestamp": stamp.isoformat()})
    state["condition_label"] = _label(state["condition"])


def _next_observation(state: dict) -> str:
    high, low = state.get("developing_high"), state.get("developing_low")
    if high and high.get("reaction_reference") is not None and high.get("opposing_swing") is not None:
        return f"Watch for a completed 30m close below the reaction low {high['reaction_reference']:,.2f}; until then the candidate high remains developing."
    if low and low.get("reaction_reference") is not None and low.get("opposing_swing") is not None:
        return f"Watch for a completed 30m close above the reaction high {low['reaction_reference']:,.2f}; until then the candidate low remains developing."
    return "Wait for a clearer completed-price reaction. No developing swing is confirmed merely by its current extreme."


def advance_market_structure(rows: list[dict], previous_state: dict | None = None) -> dict:
    """Replay candles on bootstrap, then advance from the last persisted snapshot.

    A gap preserves confirmed references but clears unfinished candidates. A repeated
    or older candle does not advance the state.
    """
    state = _normalise_state(previous_state)
    valid = [parsed for row in rows if (parsed := _bar(row)) is not None]
    valid.sort(key=lambda item: item[0])
    if not valid:
        return state

    last_stamp = _stamp(state.get("last_candle_open"))
    if last_stamp is not None:
        valid = [item for item in valid if item[0] > last_stamp]
        if not valid:
            state["last_change"] = "No new completed candle; the previous structural observation is retained."
            return state

    events: list[dict] = []
    data_gap = bool(state.get("data_gap", False))
    for stamp, high, low, close in valid:
        prior_stamp = _stamp(state.get("last_candle_open"))
        if prior_stamp is not None and stamp - prior_stamp != BAR:
            state["developing_high"] = None
            state["developing_low"] = None
            data_gap = True
            events.append({"type": "CANDLE_SEQUENCE_GAP", "after": prior_stamp.isoformat(),
                           "before": stamp.isoformat()})
        _advance_high(state, stamp, high, low, close, events)
        _advance_low(state, stamp, high, low, close, events)
        _refresh_condition(state, stamp, close, events)
        state["last_candle_open"] = stamp.isoformat()

    state["status"] = "READY"
    state["data_gap"] = data_gap
    state["condition_label"] = _label(state["condition"])
    state["events"] = events
    state["last_event"] = events[-1] if events else state.get("last_event")
    if events:
        descriptions = []
        for event in events:
            kind = event["type"]
            if kind == "CONFIRMED_STRUCTURAL_HIGH":
                descriptions.append(f"Confirmed structural high {event['price']:,.2f}; confirmation became available at {event['confirmation_candle_close']}.")
            elif kind == "CONFIRMED_STRUCTURAL_LOW":
                descriptions.append(f"Confirmed structural low {event['price']:,.2f}; confirmation became available at {event['confirmation_candle_close']}.")
            elif kind == "BEARISH_STRUCTURE_BROKEN":
                descriptions.append("A completed close broke the last confirmed lower high; bearish structure is under pressure, not reversed.")
            elif kind == "BULLISH_STRUCTURE_BROKEN":
                descriptions.append("A completed close broke the last confirmed higher low; bullish structure is under pressure, not reversed.")
            elif kind == "CANDLE_SEQUENCE_GAP":
                descriptions.append("A completed-candle gap was detected; unfinished candidates were cleared and prior confirmed references were retained.")
        state["last_change"] = " ".join(descriptions) if descriptions else "Developing price structure updated; no confirmed structural reference changed."
    else:
        state["last_change"] = "No confirmed structural change on the latest completed candle."
    state["next_observation"] = _next_observation(state)
    return state
