"""Restart-safe AIE shadow-trade lifecycle worker adapter.

All connections are injected by the caller. Source candles are selected from the
approved read-only source connection; mutations are written only through the
caller-supplied AIE writer. No environment variables or live connections at import.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping
from uuid import UUID

from aie_shadow_trade_manager import BAR, process_finalized_candle, stable_hash

FINALIZED_BTC_CANDLES_SQL = """
SELECT id AS source_candle_id, candle_time,
       open_value AS open, high_value AS high,
       low_value AS low, close_value AS close,
       TRUE AS finalized
FROM research.delta_candles
WHERE source = 'delta_india'
  AND symbol = 'BTCUSD'
  AND series_type = 'PRICE'
  AND resolution = '30m'
  AND candle_time >= %(start_at)s
  AND candle_time + INTERVAL '30 minutes' <= %(as_of)s
ORDER BY candle_time ASC, id ASC
"""


def _utc(value: Any) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("WORKER_TIMESTAMP_MUST_BE_TIMEZONE_AWARE")
    return value.astimezone(timezone.utc)


def _start_at(trade: Mapping[str, Any]) -> datetime | None:
    cursor = trade.get("last_processed_candle_open")
    if cursor is not None:
        return _utc(cursor) + BAR
    eligible = trade.get("next_eligible_bar_open")
    return _utc(eligible) if eligible is not None else None


def load_finalized_source_candles(source_reader: Any, trade: Mapping[str, Any],
                                  as_of: datetime) -> list[dict]:
    """Load only completed BTCUSD 30m PRICE candles; caller supplies RO source conn."""
    start = _start_at(trade)
    if start is None:
        return []
    source_reader.execute("SET TRANSACTION READ ONLY")
    rows = source_reader.execute(FINALIZED_BTC_CANDLES_SQL, {
        "start_at": start, "as_of": _utc(as_of),
    }).fetchall()
    return [dict(row) for row in rows]


def _as_datetime(value: Any) -> datetime | None:
    return _utc(value) if value is not None else None


def _persist_trade_transition(writer: Any, trade_id: UUID, old_trade: Mapping[str, Any],
                              new_trade: Mapping[str, Any], candle: Mapping[str, Any],
                              events: Iterable[Mapping[str, Any]]) -> None:
    risk = new_trade.get("risk") or {}
    writer.execute(
        """UPDATE auction_intelligence.shadow_trades
           SET state=%s, entry_price=%s, entry_at=%s, entry_provenance=%s,
               exit_price=%s, exit_at=%s, exit_provenance=%s, close_reason=%s,
               expiry_reason=%s, pending_bars_elapsed=%s, active_bars_elapsed=%s,
               last_processed_candle_open=%s, last_processed_fingerprint=%s,
               risk_distance=%s, reward_distance=%s, risk_reward=%s
           WHERE trade_id=%s""",
        (new_trade["state"],new_trade.get("entry_price"),_as_datetime(new_trade.get("entry_at")),
         new_trade.get("entry_provenance"),new_trade.get("exit_price"),
         _as_datetime(new_trade.get("exit_at")),new_trade.get("exit_provenance"),
         new_trade.get("close_reason"),new_trade.get("expiry_reason"),
         new_trade.get("pending_bars_elapsed",old_trade.get("pending_bars_elapsed",0)),
         new_trade.get("active_bars_elapsed",old_trade.get("active_bars_elapsed",0)),
         _as_datetime(new_trade.get("last_processed_candle_open")),
         candle.get("input_fingerprint") or stable_hash(candle),
         risk.get("risk_distance",old_trade.get("risk_distance")),
         risk.get("reward_distance",old_trade.get("reward_distance")),
         risk.get("risk_reward",old_trade.get("risk_reward")),trade_id),
    )
    event_rows = list(events)
    event_rows.append({"event_type":"CANDLE_PROCESSED","payload":{
        "candle_open":_utc(candle["candle_time"]).isoformat(),
        "source_candle_id":candle.get("source_candle_id"),
        "input_fingerprint":candle.get("input_fingerprint") or stable_hash(candle),
    }})
    for event in event_rows:
        event_type=str(event["event_type"])
        payload=dict(event)
        payload.pop("event_type",None)
        key=stable_hash({"trade_id":str(trade_id),"event_type":event_type,
            "candle_open":_utc(candle["candle_time"]).isoformat(),
            "input_fingerprint":candle.get("input_fingerprint") or stable_hash(candle),
            "payload":payload})
        import json
        writer.execute(
            """INSERT INTO auction_intelligence.shadow_trade_events
                 (trade_id,event_key,event_type,candle_open,candle_fingerprint,payload)
               VALUES (%s,%s,%s,%s,%s,%s::jsonb)
               ON CONFLICT (trade_id,event_key) DO NOTHING""",
            (trade_id,key,event_type,_utc(candle["candle_time"]),
             candle.get("input_fingerprint") or stable_hash(candle),
             json.dumps(payload,default=str,separators=(",",":"))),
        )


def list_due_trade_ids(writer: Any) -> list[UUID]:
    """List lifecycle rows eligible for the next worker pass."""
    rows=writer.execute(
        """SELECT trade_id FROM auction_intelligence.shadow_trades
           WHERE state IN ('PENDING_ENTRY','ACTIVE','PAUSED_DATA_GAP')
           ORDER BY approved_at ASC,trade_id ASC"""
    ).fetchall()
    return [row["trade_id"] for row in rows]


def run_trade_cycle(writer: Any, trade_ids: Iterable[UUID],
                    candle_loader: Callable[[Mapping[str, Any], datetime], list[dict]],
                    *, as_of: datetime | None = None) -> dict:
    """Process due trades atomically per trade/candle; safe to restart and retry."""
    now=_utc(as_of or datetime.now(timezone.utc))
    processed=0
    events_written=0
    gaps=0
    for trade_id in trade_ids:
        with writer.transaction():
            trade=writer.execute(
                """SELECT * FROM auction_intelligence.shadow_trades
                   WHERE trade_id=%s FOR UPDATE""",(trade_id,)
            ).fetchone()
            if not trade or trade["state"] not in {"PENDING_ENTRY","ACTIVE","PAUSED_DATA_GAP"}:
                continue
            candles=candle_loader(trade,now)
            for candle in candles:
                transition=process_finalized_candle(trade,candle)
                if transition.get("duplicate") or transition.get("not_eligible") or transition.get("waiting_for_entry_plan") or transition.get("still_paused"):
                    continue
                if transition.get("data_gap"):
                    gaps+=1
                    # Persist PAUSED_DATA_GAP for active trades, but do not advance
                    # the candle cursor or count this missing-sequence bar as processed.
                    if transition["trade"]["state"] != trade["state"]:
                        writer.execute(
                            "UPDATE auction_intelligence.shadow_trades SET state=%s WHERE trade_id=%s",
                            (transition["trade"]["state"],trade_id),
                        )
                        trade=transition["trade"]
                    # Persist the deterministic gap event without advancing the cursor.
                    for event in transition.get("events",[]):
                        import json
                        key=stable_hash({"trade_id":str(trade_id),"event":event,
                            "candle_open":_utc(candle["candle_time"]).isoformat()})
                        writer.execute(
                            """INSERT INTO auction_intelligence.shadow_trade_events
                                 (trade_id,event_key,event_type,candle_open,candle_fingerprint,payload)
                               VALUES (%s,%s,%s,%s,%s,%s::jsonb)
                               ON CONFLICT (trade_id,event_key) DO NOTHING""",
                            (trade_id,key,event["event_type"],_utc(candle["candle_time"]),
                             candle.get("input_fingerprint") or stable_hash(candle),
                             json.dumps(event,default=str,separators=(",",":"))),
                        )
                    break
                _persist_trade_transition(writer,trade_id,trade,transition["trade"],candle,
                    transition.get("events",[]))
                trade=transition["trade"]
                processed+=1
                events_written+=len(transition.get("events",[]))+1
                if trade["state"] in {"CLOSED_TARGET","CLOSED_INVALIDATED","CLOSED_HUMAN","EXPIRED"}:
                    break
    return {"trades_processed":processed,"events_written":events_written,
            "data_gaps":gaps,"as_of":now.isoformat(),"shadow_only":True,"real_capital_usd":0}
