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


def _validated_database_url(env_name: str, *, expected_host: str, expected_database: str,
                            expected_role: str | None = None) -> str:
    import os
    from urllib.parse import urlparse
    url = os.environ.get(env_name, "").strip()
    parsed = urlparse(url)
    # Neon may expose either the direct endpoint or the PgBouncer hostname.
    # Accept both spellings derived from the pinned endpoint, without broadening
    # validation to arbitrary hosts or branches.
    accepted_hosts = {
        expected_host,
        expected_host.replace("-pooler.c-", ".c-"),
        expected_host.replace(".c-", "-pooler.c-"),
    }
    if parsed.scheme not in {"postgres", "postgresql"} or parsed.hostname not in accepted_hosts:
        raise RuntimeError(f"{env_name}_HOST_OR_SCHEME_MISMATCH")
    if parsed.path.lstrip("/") != expected_database:
        raise RuntimeError(f"{env_name}_DATABASE_MISMATCH")
    if expected_role and parsed.username != expected_role:
        raise RuntimeError(f"{env_name}_ROLE_MISMATCH")
    return url


def run_from_environment(*, as_of: datetime | None = None) -> dict:
    """CLI runtime: read-only source, narrowly scoped AIE writer, BTCUSD only."""
    import os
    import socket
    import psycopg
    from psycopg.rows import dict_row

    source_host = "ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech"
    aie_host = "ep-quiet-fire-aonmrr31.c-2.ap-southeast-1.aws.neon.tech"
    source_url = _validated_database_url(
        "V17_SOURCE_READONLY_DATABASE_URL", expected_host=source_host,
        expected_database="amt_research")
    writer_url = _validated_database_url(
        "AIE_SHADOW_TRADE_DATABASE_URL", expected_host=aie_host,
        expected_database="amt_research", expected_role="aie_shadow_trade_login")

    def connect(url: str, expected_role: str | None, must_be_readonly: bool):
        parsed = __import__("urllib.parse", fromlist=["urlparse"]).urlparse(url)
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or 5432,
                                       socket.AF_INET, socket.SOCK_STREAM)
        if not addresses:
            raise RuntimeError("NEON_ENDPOINT_DID_NOT_RESOLVE_IPV4")
        conn = psycopg.connect(url, hostaddr=addresses[0][4][0],
                               sslmode="require", row_factory=dict_row,
                               connect_timeout=20)
        try:
            identity = conn.execute(
                "SELECT current_database() AS db,current_user AS usr,session_user AS su"
            ).fetchone()
            mode = str(conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"]).lower()
            if identity["db"] != "amt_research" or identity["usr"] != identity["su"]:
                raise RuntimeError("DATABASE_OR_SESSION_ROLE_IDENTITY_MISMATCH")
            if expected_role and identity["usr"] != expected_role:
                raise RuntimeError("DATABASE_ROLE_IDENTITY_MISMATCH")
            if must_be_readonly and mode not in {"on", "true", "1"}:
                raise RuntimeError("SOURCE_CONNECTION_MUST_BE_READ_ONLY")
            if not must_be_readonly and mode not in {"off", "false", "0"}:
                raise RuntimeError("AIE_WRITER_CONNECTION_MUST_BE_READ_WRITE")
            if must_be_readonly:
                conn.commit()
                conn.autocommit = True
            return conn
        except Exception:
            conn.close()
            raise

    writer = connect(writer_url, "aie_shadow_trade_login", False)
    try:
        # Fail closed if the dedicated role has lost any required grants.
        grants = writer.execute("""SELECT
          has_schema_privilege(current_user,'auction_intelligence','USAGE') AS schema_usage,
          has_table_privilege(current_user,'auction_intelligence.shadow_trades','SELECT') AS trades_select,
          has_table_privilege(current_user,'auction_intelligence.shadow_trades','UPDATE') AS trades_update,
          has_table_privilege(current_user,'auction_intelligence.shadow_trade_events','INSERT') AS events_insert,
          has_table_privilege(current_user,'auction_intelligence.shadow_trade_requests','INSERT') AS requests_insert,
          has_table_privilege(current_user,'auction_intelligence.shadow_trade_requests','UPDATE') AS requests_update,
          has_sequence_privilege(current_user,'auction_intelligence.shadow_trade_events_event_id_seq','USAGE') AS events_sequence
        """).fetchone()
        if not all(grants.values()):
            raise RuntimeError("AIE_SHADOW_TRADE_WRITER_GRANTS_INCOMPLETE")

        trade_ids = list_due_trade_ids(writer)
        writer.commit()
        def loader(trade: Mapping[str, Any], cutoff: datetime) -> list[dict]:
            source = connect(source_url, None, True)
            try:
                with source.transaction():
                    rows = load_finalized_source_candles(source, trade, cutoff)
                return rows
            finally:
                source.close()

        result = run_trade_cycle(writer, trade_ids, loader, as_of=as_of)
        result.update({"writer_role": "aie_shadow_trade_login",
                       "source_symbol": "BTCUSD", "source_resolution": "30m",
                       "source_series_type": "PRICE", "shadow_only": True,
                       "real_capital_usd": 0})
        return result
    finally:
        writer.close()


def main() -> int:
    import argparse
    import json
    import os
    parser = argparse.ArgumentParser(description="Run one BTCUSD AIE shadow-trade lifecycle cycle.")
    parser.add_argument("--as-of", help="Optional timezone-aware ISO-8601 cutoff; defaults to current UTC.")
    args = parser.parse_args()
    if not os.environ.get("AIE_SHADOW_TRADE_DATABASE_URL", "").strip():
        print("AIE_SHADOW_TRADE_DATABASE_URL is not configured; skipping shadow-trade worker.")
        return 0
    cutoff = datetime.fromisoformat(args.as_of.replace("Z", "+00:00")) if args.as_of else None
    result = run_from_environment(as_of=cutoff)
    print(json.dumps(result, default=str, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
