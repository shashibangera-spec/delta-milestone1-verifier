#!/usr/bin/env python3
"""
AMT Blind Replay & Evidence Lab
Complete offline replay script for V0.2 Gamma Blast.

Read-only source access from Neon.
Pure offline V0.2 evaluation.
No database writes. No production evaluator. No Supabase access.

Database:
    Neon project: amt_research
    Source branch: br-lingering-grass-ao07mgrx
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import uuid

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

import psycopg
from psycopg.rows import dict_row

# ---------------------------------------------------------------------------
# CONSTANTS
# ---------------------------------------------------------------------------
PROJECT_DATABASE = "amt_research"
EXPECTED_DATABASE_ROLE = "amt_dashboard_ro"
SOURCE_BRANCH_ID = "br-lingering-grass-ao07mgrx"

PRICE_TABLE = "research.delta_candles"
OPTIONS_TABLE = "options_oi.btc_chain_snapshots"
REPLAY_SYMBOL = "BTCUSD"

CANDLE_INTERVAL = timedelta(minutes=30)
UTC = timezone.utc

DEFAULT_STATE_FILE = Path("replay_state.json")
DEFAULT_INITIAL_REPORT = Path("Initial_Replay.md")
DEFAULT_WEEKLY_REPORT = Path("Weekly_Receipt.md")

REPLAY_RISK_USD = 1.0
REPLAY_OI_REBUILD_BTC = 15.0
REPLAY_STRIKE_STEP = 200.0
REPLAY_TPO_ROW_SIZE = 50.0
REPLAY_VALUE_AREA_PCT = 0.70
REPLAY_PARTIAL_R = 4.0
REPLAY_FINAL_R = 10.0
REPLAY_SCHEDULED_EXIT = time(11, 32, tzinfo=UTC)

REPLAY_HORIZONS = {
    "1h": timedelta(hours=1),
    "4h": timedelta(hours=4),
    "24h": timedelta(hours=24),
}

# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ReplayConfig:
    database_url: str
    expected_host: str
    database_name: str = PROJECT_DATABASE
    expected_role: str = EXPECTED_DATABASE_ROLE
    source_branch_id: str = SOURCE_BRANCH_ID
    symbol: str = REPLAY_SYMBOL

def load_config() -> ReplayConfig:
    database_url = (
        os.environ.get("AMT_REPLAY_DATABASE_URL")
        or os.environ.get("V17_SOURCE_READONLY_DATABASE_URL")
    )
    expected_host = os.environ.get("AMT_REPLAY_EXPECTED_HOST")

    if not database_url:
        raise RuntimeError("Missing database URL. Set AMT_REPLAY_DATABASE_URL or V17_SOURCE_READONLY_DATABASE_URL.")
    if not expected_host:
        raise RuntimeError("Missing AMT_REPLAY_EXPECTED_HOST. Set it to the exact approved Neon source-branch hostname.")

    parsed = urlparse(database_url)
    if parsed.scheme not in ("postgres", "postgresql"):
        raise RuntimeError("Configured URL is not a PostgreSQL URL.")

    actual_host = (parsed.hostname or "").lower().rstrip(".")
    expected_host = expected_host.lower().rstrip(".")

    if not actual_host:
        raise RuntimeError("Could not determine database hostname.")
    if actual_host != expected_host:
        raise RuntimeError(f"Database hostname mismatch. Refusing to connect.\nConfigured host: {actual_host}\nExpected source host: {expected_host}")

    return ReplayConfig(database_url=database_url, expected_host=expected_host)

# ---------------------------------------------------------------------------
# NORMALIZATION HELPERS
# ---------------------------------------------------------------------------
def utc_now() -> datetime:
    return datetime.now(UTC)

def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)

def parse_datetime(value: Any) -> Optional[datetime]:
    if value is None: return None
    if isinstance(value, datetime): return ensure_utc(value)
    if isinstance(value, date): return datetime.combine(value, time.min, tzinfo=UTC)
    if isinstance(value, str):
        raw = value.strip()
        if not raw: return None
        if raw.endswith("Z"): raw = raw[:-1] + "+00:00"
        try: return ensure_utc(datetime.fromisoformat(raw))
        except ValueError: return None
    return None

def parse_date(value: Any) -> Optional[date]:
    if value is None: return None
    if isinstance(value, datetime): return ensure_utc(value).date()
    if isinstance(value, date): return value
    if isinstance(value, str):
        try: return date.fromisoformat(value[:10])
        except ValueError: return None
    return None

def to_decimal(value: Any) -> Optional[Decimal]:
    if value is None: return None
    if isinstance(value, Decimal): return value
    try: result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError): return None
    if not result.is_finite(): return None
    return result

def json_safe(value: Any) -> Any:
    if isinstance(value, datetime): return ensure_utc(value).isoformat()
    if isinstance(value, date): return value.isoformat()
    if isinstance(value, Decimal): return str(value)
    if isinstance(value, dict): return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)): return [json_safe(v) for v in value]
    return value

def stable_json_hash(value: Any) -> str:
    payload = json.dumps(json_safe(value), sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()

# ---------------------------------------------------------------------------
# READ-ONLY DATABASE CONNECTION
# ---------------------------------------------------------------------------
def connect_read_only(config: ReplayConfig) -> psycopg.Connection:
    conn = psycopg.connect(
        config.database_url,
        row_factory=dict_row,
        connect_timeout=15,
        application_name="amt_blind_replay_readonly",
        autocommit=True,
    )
    try:
        conn.execute("BEGIN READ ONLY")
        identity = conn.execute(
            """
            SELECT
                current_database() AS database_name,
                current_user AS database_role,
                inet_server_addr()::text AS server_address,
                current_setting('transaction_read_only') AS read_only
            """
        ).fetchone()

        if not identity: raise RuntimeError("Could not verify database identity.")
        if identity["database_name"] != config.database_name: raise RuntimeError(f"Unexpected database name: {identity['database_name']!r}")
        if identity["database_role"] != config.expected_role: raise RuntimeError(f"Unexpected database role: {identity['database_role']!r}")
        if str(identity["read_only"]).lower() not in ("on", "true", "1"): raise RuntimeError("Database transaction is not read-only.")

        print("READ-ONLY DATABASE SESSION VERIFIED")
        print(f"Database: {identity['database_name']}")
        print(f"Role: {identity['database_role']}")
        print(f"Server address: {identity['server_address']}")
        return conn
    except Exception:
        try: conn.execute("ROLLBACK")
        except Exception: pass
        conn.close()
        raise

# ---------------------------------------------------------------------------
# SCHEMA INSPECTION
# ---------------------------------------------------------------------------
def get_table_columns(conn: psycopg.Connection, schema_name: str, table_name: str) -> list[str]:
    rows = conn.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = %s AND table_name = %s
        ORDER BY ordinal_position
        """, (schema_name, table_name)
    ).fetchall()
    columns = [row["column_name"] for row in rows]
    if not columns: raise RuntimeError(f"Table not found or not visible: {schema_name}.{table_name}")
    return columns

def inspect_source_schema(conn: psycopg.Connection) -> dict[str, list[str]]:
    price_columns = get_table_columns(conn, "research", "delta_candles")
    options_columns = get_table_columns(conn, "options_oi", "btc_chain_snapshots")
    return {PRICE_TABLE: price_columns, OPTIONS_TABLE: options_columns}

def resolve_column(available_columns: Iterable[str], candidates: Iterable[str], *, required: bool = True, table_label: str) -> Optional[str]:
    available = set(available_columns)
    for candidate in candidates:
        if candidate in available: return candidate
    if required: raise RuntimeError(f"Missing required field in {table_label}.\nCandidates: {list(candidates)}\nAvailable: {sorted(available)}")
    return None

def quote_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'

def build_price_column_map(columns: list[str]) -> dict[str, Optional[str]]:
    return {
        "timestamp": resolve_column(columns, ("candle_time", "timestamp", "open_time", "candle_ts", "time"), table_label=PRICE_TABLE),
        "symbol": resolve_column(columns, ("symbol", "instrument", "product_id"), table_label=PRICE_TABLE),
        "series_type": resolve_column(columns, ("series_type", "data_type", "candle_type"), required=False, table_label=PRICE_TABLE),
        "resolution": resolve_column(columns, ("resolution", "timeframe", "interval"), required=False, table_label=PRICE_TABLE),
        "source": resolve_column(columns, ("source", "provider", "exchange"), required=False, table_label=PRICE_TABLE),
        "open": resolve_column(columns, ("open_value", "open", "o"), table_label=PRICE_TABLE),
        "high": resolve_column(columns, ("high_value", "high", "h"), table_label=PRICE_TABLE),
        "low": resolve_column(columns, ("low_value", "low", "l"), table_label=PRICE_TABLE),
        "close": resolve_column(columns, ("close_value", "close", "c"), table_label=PRICE_TABLE),
        "volume": resolve_column(columns, ("volume", "volume_value", "base_volume"), required=False, table_label=PRICE_TABLE),
    }

def build_options_column_map(columns: list[str]) -> dict[str, Optional[str]]:
    return {
        "snapshot_time": resolve_column(columns, ("snapshot_ts", "snapshot_time", "created_at", "timestamp", "captured_at"), table_label=OPTIONS_TABLE),
        "product_id": resolve_column(columns, ("product_id",), table_label=OPTIONS_TABLE),
        "symbol": resolve_column(columns, ("symbol",), table_label=OPTIONS_TABLE),
        "expiry": resolve_column(columns, ("expiry_date",), table_label=OPTIONS_TABLE),
        "expiry_timestamp": resolve_column(columns, ("expiry_ts",), required=False, table_label=OPTIONS_TABLE),
        "contract_type": resolve_column(columns, ("contract_type",), table_label=OPTIONS_TABLE),
        "strike": resolve_column(columns, ("strike_price",), table_label=OPTIONS_TABLE),
        "oi": resolve_column(columns, ("oi_btc",), table_label=OPTIONS_TABLE),
        "premium": resolve_column(columns, ("last_price",), table_label=OPTIONS_TABLE),
        "spot": resolve_column(columns, ("spot_price",), required=False, table_label=OPTIONS_TABLE),
    }

def build_time_filter(timestamp_column: str, start_time: datetime, end_time: datetime) -> tuple[str, tuple[datetime, datetime]]:
    timestamp_sql = quote_identifier(timestamp_column)
    return f"{timestamp_sql} >= %s AND {timestamp_sql} < %s", (ensure_utc(start_time), ensure_utc(end_time))

def fetch_price_candles(conn: psycopg.Connection, columns: list[str], start_time: datetime, end_time: datetime, symbol: str = REPLAY_SYMBOL) -> list[dict[str, Any]]:
    fields = build_price_column_map(columns)
    where_parts = [f"{quote_identifier(fields['symbol'])} = %s"]
    params: list[Any] = [symbol]
    time_clause, time_params = build_time_filter(fields["timestamp"], start_time, end_time)
    where_parts.append(time_clause)
    params.extend(time_params)
    if fields["series_type"]:
        where_parts.append(f"{quote_identifier(fields['series_type'])} = %s")
        params.append("PRICE")
    if fields["resolution"]:
        where_parts.append(f"{quote_identifier(fields['resolution'])} = %s")
        params.append("30m")
    if fields["source"]:
        where_parts.append(f"{quote_identifier(fields['source'])} = %s")
        params.append("delta_india")
    sql = f"SELECT * FROM {PRICE_TABLE} WHERE {' AND '.join(where_parts)} ORDER BY {quote_identifier(fields['timestamp'])} ASC"
    rows = conn.execute(sql, tuple(params)).fetchall()
    return [dict(row) for row in rows]

def fetch_options_snapshots(conn: psycopg.Connection, columns: list[str], start_time: datetime, end_time: datetime) -> list[dict[str, Any]]:
    fields = build_options_column_map(columns)
    time_clause, time_params = build_time_filter(fields["snapshot_time"], start_time, end_time)
    sql = f"SELECT * FROM {OPTIONS_TABLE} WHERE {time_clause} ORDER BY {quote_identifier(fields['snapshot_time'])} ASC, {quote_identifier(fields['product_id'])} ASC"
    rows = conn.execute(sql, time_params).fetchall()
    return [dict(row) for row in rows]

@dataclass
class ReplayInputs:
    price_rows: list[dict[str, Any]]
    options_rows: list[dict[str, Any]]
    price_columns: dict[str, Optional[str]]
    options_columns: dict[str, Optional[str]]
    fetch_start: datetime
    fetch_end: datetime
    fetched_at: datetime
    source_hash: str = ""

def normalize_price_row(row: dict[str, Any], fields: dict[str, Optional[str]]) -> dict[str, Any]:
    return {
        "candle_time": parse_datetime(row.get(fields["timestamp"])),
        "symbol": row.get(fields["symbol"]),
        "open_value": to_decimal(row.get(fields["open"])),
        "high_value": to_decimal(row.get(fields["high"])),
        "low_value": to_decimal(row.get(fields["low"])),
        "close_value": to_decimal(row.get(fields["close"])),
        "volume": to_decimal(row.get(fields["volume"])) if fields["volume"] else None,
        "raw": row,
    }

def normalize_options_row(row: dict[str, Any], fields: dict[str, Optional[str]]) -> dict[str, Any]:
    return {
        "snapshot_ts": parse_datetime(row.get(fields["snapshot_time"])),
        "product_id": row.get(fields["product_id"]),
        "symbol": row.get(fields["symbol"]),
        "expiry_date": parse_date(row.get(fields["expiry"])),
        "expiry_ts": parse_datetime(row.get(fields["expiry_timestamp"])) if fields["expiry_timestamp"] else None,
        "contract_type": row.get(fields["contract_type"]),
        "strike_price": to_decimal(row.get(fields["strike"])),
        "oi_btc": to_decimal(row.get(fields["oi"])),
        "last_price": to_decimal(row.get(fields["premium"])),
        "spot_price": to_decimal(row.get(fields["spot"])) if fields["spot"] else None,
        "raw": row,
    }

def fetch_inputs(conn: psycopg.Connection, schema: dict[str, list[str]], start_time: datetime, end_time: datetime, symbol: str = REPLAY_SYMBOL) -> ReplayInputs:
    start_time = ensure_utc(start_time)
    end_time = ensure_utc(end_time)
    if end_time <= start_time: raise ValueError("Fetch end must be after fetch start.")
    
    price_map = build_price_column_map(schema[PRICE_TABLE])
    options_map = build_options_column_map(schema[OPTIONS_TABLE])
    
    price_rows = [normalize_price_row(r, price_map) for r in fetch_price_candles(conn, schema[PRICE_TABLE], start_time, end_time, symbol)]
    options_rows = [normalize_options_row(r, options_map) for r in fetch_options_snapshots(conn, schema[OPTIONS_TABLE], start_time, end_time)]

    if any(r["candle_time"] is None or r["close_value"] is None for r in price_rows):
        raise RuntimeError("Missing timestamp/OHLC in price rows.")
    if any(r["snapshot_ts"] is None or r["product_id"] is None for r in options_rows):
        raise RuntimeError("Missing mandatory fields in options rows.")

    source_hash = stable_json_hash({"price": price_rows, "options": options_rows, "start": start_time, "end": end_time})

    return ReplayInputs(price_rows, options_rows, price_map, options_map, start_time, end_time, utc_now(), source_hash)

def load_replay_inputs(start_time: datetime, end_time: datetime, symbol: str = REPLAY_SYMBOL) -> ReplayInputs:
    config = load_config()
    conn = connect_read_only(config)
    try:
        schema = inspect_source_schema(conn)
        inputs = fetch_inputs(conn, schema, start_time, end_time, symbol)
        conn.execute("ROLLBACK")
        return inputs
    finally:
        conn.close()

# ---------------------------------------------------------------------------
# PART 2 — OFFLINE V0.2 REPLAY, TRADE LIFECYCLE, OUTCOMES, REPORTING, CLI
# ---------------------------------------------------------------------------
def _r2_dt(value):
    if value is None: return None
    if isinstance(value, datetime): result = value
    elif isinstance(value, str): result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else: raise TypeError(f"Unsupported timestamp: {type(value).__name__}")
    if result.tzinfo is None: result = result.replace(tzinfo=UTC)
    return result.astimezone(UTC)

def _r2_num(value):
    if value is None: return None
    try: result = float(value)
    except (TypeError, ValueError, OverflowError): return None
    return result if math.isfinite(result) else None

def _r2_first(row, *names):
    for name in names:
        if name in row and row[name] is not None: return row[name]
    raw = row.get("raw")
    if isinstance(raw, dict):
        for name in names:
            if name in raw and raw[name] is not None: return raw[name]
    return None

def _r2_candle(row):
    c = {"candle_time": _r2_dt(_r2_first(row, "candle_time", "timestamp", "time")),
         "low_value": _r2_num(_r2_first(row, "low_value", "low")),
         "high_value": _r2_num(_r2_first(row, "high_value", "high")),
         "close_value": _r2_num(_r2_first(row, "close_value", "close")),
         "raw": row}
    if not all([c["candle_time"], c["low_value"], c["high_value"], c["close_value"]]): raise ValueError(f"Invalid candle: {row}")
    return c

def _r2_option(row):
    expiry = _r2_first(row, "expiry_date")
    if isinstance(expiry, datetime): expiry = expiry.date()
    elif isinstance(expiry, str): expiry = date.fromisoformat(expiry[:10])
    opt = {
        "snapshot_ts": _r2_dt(_r2_first(row, "snapshot_ts")),
        "product_id": str(_r2_first(row, "product_id")),
        "expiry_date": expiry,
        "contract_type": str(_r2_first(row, "contract_type")).lower().strip() if _r2_first(row, "contract_type") else None,
        "strike_price": _r2_num(_r2_first(row, "strike_price", "strike")),
        "oi_btc": _r2_num(_r2_first(row, "oi_btc")),
        "last_price": _r2_num(_r2_first(row, "last_price", "ltp")),
        "spot_price": _r2_num(_r2_first(row, "spot_price")),
        "symbol": str(_r2_first(row, "symbol")),
        "raw": row
    }
    return opt

def _r2_json_default(value):
    if isinstance(value, (datetime, date)): return value.isoformat()
    return str(value)

def _r2_write_json(path, payload):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(payload, indent=2, sort_keys=True, default=_r2_json_default), encoding="utf-8")
    temp_path.replace(path)

def replay_rolling_profile(rows):
    if len(rows) != 16: return None
    bins = defaultdict(int)
    for row in rows:
        low_bin = math.floor(row["low_value"] / REPLAY_TPO_ROW_SIZE)
        high_bin = math.floor(row["high_value"] / REPLAY_TPO_ROW_SIZE)
        for level in range(low_bin, high_bin + 1): bins[level] += 1
    if not bins: return None
    max_count = max(bins.values())
    poc = min(level for level, count in bins.items() if count == max_count)
    target_tpos = math.ceil(sum(bins.values()) * REPLAY_VALUE_AREA_PCT)
    low_level, high_level, included = poc, poc, bins[poc]
    while included < target_tpos:
        left, right = bins.get(low_level - 1, 0), bins.get(high_level + 1, 0)
        if left == 0 and right == 0: break
        if left >= right: low_level -= 1; included += left
        else: high_level += 1; included += right
    return {"val": low_level * REPLAY_TPO_ROW_SIZE, "poc": (poc + 0.5) * REPLAY_TPO_ROW_SIZE, "vah": (high_level + 1) * REPLAY_TPO_ROW_SIZE}

def replay_rolling_value_step(current_rows, prior_rows, candle_close):
    if len(current_rows) != 16 or len(prior_rows) != 16: return "UNAVAILABLE", {}
    prior_profile, current_profile = replay_rolling_profile(prior_rows), replay_rolling_profile(current_rows)
    if not prior_profile or not current_profile: return "UNAVAILABLE", {}
    if current_profile["val"] > prior_profile["val"] and current_profile["vah"] > prior_profile["vah"]: step = "VALUE STEPPED UP"
    elif current_profile["val"] < prior_profile["val"] and current_profile["vah"] < prior_profile["vah"]: step = "VALUE STEPPED DOWN"
    else: step = "OVERLAPPING / INSIDE"
    return step, {"prior_8h": prior_profile, "current_8h": current_profile}

def group_options_by_snapshot(options_rows):
    grouped = defaultdict(list)
    for raw_row in options_rows: grouped[_r2_option(raw_row)["snapshot_ts"]].append(_r2_option(raw_row))
    return {ts: sorted(rows, key=lambda r: (r["expiry_date"], r["contract_type"] or "", r["strike_price"] or float("inf"), r["product_id"])) for ts, rows in grouped.items()}

def lock_snapshot_asof(snapshot_groups, candle_close):
    eligible = [ts for ts in snapshot_groups if ts <= candle_close and snapshot_groups[ts]]
    return (max(eligible), snapshot_groups[max(eligible)]) if eligible else (None, [])

def snapshot_spot_price(rows):
    values = sorted({round(row["spot_price"], 10) for row in rows if row["spot_price"] and row["spot_price"] > 0})
    return values[0] if len(values) == 1 else None

def baseline_snapshot(snapshot_groups, locked_ts):
    candidates = [ts for ts in snapshot_groups if locked_ts - timedelta(minutes=45) <= ts <= locked_ts - timedelta(minutes=20)]
    return max(candidates) if candidates else None

def _candidate_contracts(rows, side, spot, expiry):
    if side == "CALL":
        eligible = [r for r in rows if r["contract_type"] == "call_options" and r["expiry_date"] == expiry and r["strike_price"] >= spot]
        if not eligible: return []
        atm = min(r["strike_price"] for r in eligible); strikes = [atm, atm + REPLAY_STRIKE_STEP]
    else:
        eligible = [r for r in rows if r["contract_type"] == "put_options" and r["expiry_date"] == expiry and r["strike_price"] <= spot]
        if not eligible: return []
        atm = max(r["strike_price"] for r in eligible); strikes = [atm, atm - REPLAY_STRIKE_STEP]
    return sorted([r for r in eligible if r["strike_price"] in strikes], key=lambda r: r["product_id"])

def _select_contract(current_rows, baseline_rows, side, spot, expiry):
    baseline_by_product = {r["product_id"]: r["oi_btc"] for r in baseline_rows if r["oi_btc"] is not None}
    for cand in _candidate_contracts(current_rows, side, spot, expiry):
        if cand["oi_btc"] and cand["last_price"] and cand["last_price"] > 0 and cand["product_id"] in baseline_by_product:
            if cand["oi_btc"] - baseline_by_product[cand["product_id"]] >= REPLAY_OI_REBUILD_BTC:
                return {"product_id": cand["product_id"], "symbol": cand["symbol"], "contract_type": cand["contract_type"], "strike_price": cand["strike_price"], "expiry_date": cand["expiry_date"], "entry_premium": cand["last_price"], "oi_change_btc": cand["oi_btc"] - baseline_by_product[cand["product_id"]]}
    return None

def evaluate_replay_decision(candles, snapshot_groups, candle):
    candle_open = candle["candle_time"]; candle_close = candle_open + timedelta(minutes=30)
    res = {"candle_time": candle_open, "candle_close": candle_close, "decision": "NO_TRADE", "reason": None, "side": None, "locked_snapshot_ts": None, "baseline_snapshot_ts": None, "spot_price": None, "close_price": candle["close_value"], "amt": {}, "contract": None, "stop": "STOP_NOT_DEFINED"}
    
    locked_ts, locked_rows = lock_snapshot_asof(snapshot_groups, candle_close)
    if locked_ts is None: res["reason"] = "OPTIONS_SNAPSHOT_UNAVAILABLE_AS_OF_CLOSE"; return res
    res["locked_snapshot_ts"] = locked_ts
    
    profile_rows = sorted([r for r in candles if candle_close - timedelta(hours=16) <= r["candle_time"] < candle_close], key=lambda r: r["candle_time"])
    if len(profile_rows) != 32: res["reason"] = "ROLLING_8H_PROFILE_UNAVAILABLE"; return res
    
    step, ev = replay_rolling_value_step(profile_rows[16:], profile_rows[:16], candle_close)
    res["amt"] = {"value_step": step, **ev}
    if step == "UNAVAILABLE": res["reason"] = "ROLLING_8H_PROFILE_UNAVAILABLE"; return res

    prior_p, curr_p = ev["prior_8h"], ev["current_8h"]
    if candle["close_value"] > prior_p["vah"] and candle["close_value"] > curr_p["vah"] and step == "VALUE STEPPED UP": side = "CALL"
    elif candle["close_value"] < prior_p["val"] and candle["close_value"] < curr_p["val"] and step == "VALUE STEPPED DOWN": side = "PUT"
    else: res["reason"] = "ROLLING_8H_BREAKOUT_NOT_CONFIRMED"; return res

    spot = snapshot_spot_price(locked_rows); res["spot_price"] = spot
    if spot is None: res["reason"] = "LOCKED_SNAPSHOT_SPOT_MISSING"; return res
    
    eligible = sorted({r["expiry_date"] for r in locked_rows if r["expiry_date"] >= candle_close.date()})
    if not eligible: res["reason"] = "NO_ELIGIBLE_EXPIRY"; return res
    expiry = eligible[0]; res["expiry_date"] = expiry
    
    base_ts = baseline_snapshot(snapshot_groups, locked_ts)
    if base_ts is None: res["reason"] = "OI_BASELINE_SNAPSHOT_UNAVAILABLE"; return res
    res["baseline_snapshot_ts"] = base_ts
    
    base_rows = [r for r in snapshot_groups[base_ts] if r["expiry_date"] == expiry]
    curr_rows = [r for r in locked_rows if r["expiry_date"] == expiry]
    
    contract = _select_contract(curr_rows, base_rows, side, spot, expiry)
    if contract is None: res["reason"] = "NO_CONTRACT_WITH_REQUIRED_15_BTC_OI_REBUILD"; return res
    
    res.update({"decision": side, "reason": "V02_SIGNAL_CONFIRMED", "contract": contract, "side": side})
    return res

def _scheduled_exit_ts(expiry_date):
    return datetime.combine(expiry_date, REPLAY_SCHEDULED_EXIT).astimezone(UTC)

def _mark_for_product(snapshot_rows, product_id):
    matches = [r for r in snapshot_rows if r["product_id"] == product_id and r["last_price"] and r["last_price"] > 0]
    return matches[0]["last_price"] if len({round(m["last_price"], 12) for m in matches}) == 1 else None

def _new_replay_trade(dec):
    qty = REPLAY_RISK_USD / dec["contract"]["entry_premium"]
    return {"trade_id": str(uuid.uuid4()), "side": dec["side"], "entry_ts": dec["locked_snapshot_ts"], "entry_candle_close": dec["candle_close"], "product_id": dec["contract"]["product_id"], "contract_symbol": dec["contract"]["symbol"], "strike_price": dec["contract"]["strike_price"], "expiry_date": dec["contract"]["expiry_date"], "entry_premium": dec["contract"]["entry_premium"], "risk_usd": REPLAY_RISK_USD, "original_qty": qty, "partial_qty": 0.0, "remaining_qty": qty, "realized_r": 0.0, "peak_r": 0.0, "status": "OPEN", "stop": "STOP_NOT_DEFINED", "scheduled_exit_ts": _scheduled_exit_ts(dec["contract"]["expiry_date"]), "events": [], "oi_change_btc": dec["contract"]["oi_change_btc"]}

def _apply_trade_mark(trade, snapshot_ts, mark):
    if trade["status"] != "OPEN" or mark <= 0: return
    mark_r = ((mark - trade["entry_premium"]) * trade["original_qty"]) / trade["risk_usd"]
    
    if mark_r >= REPLAY_PARTIAL_R and trade["partial_qty"] == 0.0:
        pq = trade["original_qty"] / 2.0; pr = ((mark - trade["entry_premium"]) * pq) / trade["risk_usd"]
        trade.update({"partial_qty": pq, "remaining_qty": trade["original_qty"] - pq, "partial_exit_price": mark, "partial_exit_ts": snapshot_ts, "realized_r": trade["realized_r"] + pr})
        trade["events"].append({"event": "PARTIAL_4R", "timestamp": snapshot_ts, "mark": mark, "realized_r": pr})
    
    total_r = trade["realized_r"] + ((mark - trade["entry_premium"]) * trade["remaining_qty"] / trade["risk_usd"])
    trade["peak_r"] = max(trade["peak_r"], total_r)
    
    if mark_r >= REPLAY_FINAL_R or snapshot_ts >= trade["scheduled_exit_ts"]:
        reason = "TARGET_10R" if mark_r >= REPLAY_FINAL_R else "PRE_SETTLEMENT_11_32_UTC"
        final_r = trade["realized_r"] + ((mark - trade["entry_premium"]) * trade["remaining_qty"] / trade["risk_usd"])
        trade.update({"final_realized_r": final_r, "exit_ts": snapshot_ts, "exit_price": mark, "exit_reason": reason, "status": "CLOSED"})
        trade["events"].append({"event": reason, "timestamp": snapshot_ts, "mark": mark, "final_realized_r": final_r})

def simulate_trade_lifecycle(decisions, snapshot_groups):
    snapshot_times = sorted(snapshot_groups); active = None; processed = set(); final_decisions = []; trades = []
    def process_marks(upto):
        nonlocal active
        for ts in snapshot_times:
            if ts > upto or ts in processed: continue
            processed.add(ts)
            if active and active["status"] == "OPEN":
                mark = _mark_for_product(snapshot_groups[ts], active["product_id"])
                if mark: _apply_trade_mark(active, ts, mark)
                if active["status"] == "CLOSED": active = None
    
    for dec in sorted(decisions, key=lambda d: d["candle_close"]):
        process_marks(dec["candle_close"])
        if active and active["status"] == "OPEN": dec["trade_action"] = "SUPPRESSED_OPEN_TRADE"
        elif dec["decision"] not in ("CALL", "PUT"): dec["trade_action"] = "NO_ENTRY"
        else:
            active = _new_replay_trade(dec); trades.append(active)
            dec.update({"trade_action": "ENTRY_CREATED", "trade_id": active["trade_id"]})
        final_decisions.append(dec)
    
    if snapshot_times: process_marks(max(snapshot_times))
    for t in trades:
        if t["status"] == "OPEN": t["status"] = "OPEN_RIGHT_CENSORED"
    return final_decisions, trades

def generate_forward_outcomes(trades, candles, snapshot_groups, cutoff):
    candles = sorted(candles, key=lambda r: r["candle_time"])
    eff_cutoff = min(cutoff, max(r["candle_time"] + timedelta(minutes=30) for r in candles)) if candles else cutoff
    
    for t in trades:
        entry_close = t["entry_candle_close"]
        entry_u = next((r["close_value"] for r in candles if r["candle_time"] + timedelta(minutes=30) == entry_close), None)
        t["forward_outcomes"] = {}
        
        for label, hz in REPLAY_HORIZONS.items():
            target = entry_close + hz
            if target > eff_cutoff:
                t["forward_outcomes"][label] = {"status": "PENDING", "reason": "HORIZON_NOT_MATURED"}
                continue
            
            tgt_candle = next((r for r in candles if r["candle_time"] + timedelta(minutes=30) >= target), None)
            if not tgt_candle:
                t["forward_outcomes"][label] = {"status": "UNAVAILABLE", "reason": "NO_FUTURE_CANDLE"}
                continue
            
            obs_ts = tgt_candle["candle_time"] + timedelta(minutes=30)
            opt_ts_candidates = [ts for ts in snapshot_groups if ts <= obs_ts]
            opt_mark = _mark_for_product(snapshot_groups[max(opt_ts_candidates)], t["product_id"]) if opt_ts_candidates else None
            
            if not opt_mark:
                t["forward_outcomes"][label] = {"status": "UNAVAILABLE", "reason": "NO_OPTION_MARK"}
                continue
                
            t["forward_outcomes"][label] = {"status": "COMPLETE", "underlying_return_pct": ((tgt_candle["close_value"] / entry_u) - 1) * 100 if entry_u else None, "option_return_pct": ((opt_mark / t["entry_premium"]) - 1) * 100, "option_full_position_r": ((opt_mark - t["entry_premium"]) * t["original_qty"]) / t["risk_usd"]}
    return trades

def build_replay_ledgers(candles, options_rows):
    norm_candles = sorted([_r2_candle(r) for r in candles], key=lambda r: r["candle_time"])
    snaps = group_options_by_snapshot(options_rows)
    
    decs = []
    for c in norm_candles:
        decs.append(evaluate_replay_decision(norm_candles, snaps, c))
    
    decs, trades = simulate_trade_lifecycle(decs, snaps)
    cutoff = min(max(r["candle_time"] + timedelta(minutes=30) for r in norm_candles) if norm_candles else datetime.min.replace(tzinfo=UTC), max(snaps) if snaps else datetime.min.replace(tzinfo=UTC))
    trades = generate_forward_outcomes(trades, norm_candles, snaps, cutoff)
    
    meta = {"candle_count": len(norm_candles), "options_row_count": len(options_rows), "options_snapshot_count": len(snaps), "data_cutoff": cutoff, "stop_rule": "STOP_NOT_DEFINED"}
    return decs, trades, meta

def save_replay_state(path, decisions, trades, meta, input_hash):
    _r2_write_json(path, {"format": "V02_REPLAY", "version": 1, "input_hash": input_hash, "metadata": meta, "decisions": decisions, "trades": trades})

def generate_markdown_report(phase, decisions, trades, meta, input_hash):
    counts = defaultdict(int)
    for d in decisions: counts[d["decision"]] += 1
    reasons = defaultdict(int)
    for d in decisions:
        if d["decision"] == "NO_TRADE": reasons[d.get("reason") or "UNSPECIFIED"] += 1
    trade_status = defaultdict(int)
    for t in trades: trade_status[t["status"]] += 1
    
    r_vals = [t["final_realized_r"] for t in trades if t.get("final_realized_r") is not None]
    
    lines = [
        f"# Gamma Blast V0.2 — {phase.title()} Replay Report",
        f"- Generated: `{datetime.now(UTC).isoformat()}`",
        f"- Input SHA-256: `{input_hash}`",
        f"- Data Cutoff: `{meta.get('data_cutoff')}`",
        "",
        "## 1. Signal Decisions",
        "| Decision | Count |",
        "|---|---:|",
        f"| CALL | {counts.get('CALL', 0)} |",
        f"| PUT | {counts.get('PUT', 0)} |",
        f"| NO_TRADE | {counts.get('NO_TRADE', 0)} |",
        "",
        "### NO_TRADE Reasons",
        "| Reason | Count |",
        "|---|---:|",
    ]
    for r, c in sorted(reasons.items()): lines.append(f"| `{r}` | {c} |")
    
    lines.extend([
        "",
        "## 2. Trade Lifecycle",
        f"- Total Trades: {len(trades)}",
        f"- Closed: {trade_status.get('CLOSED', 0)}",
        f"- Right-Censored: {trade_status.get('OPEN_RIGHT_CENSORED', 0)}",
        f"- Total Realized R: {sum(r_vals):.4f}R",
        "",
        "| Entry Close | Side | Contract | Premium | OI Delta | Status | Exit | Realized R |",
        "|---|---|---|---:|---:|---|---|---:|"
    ])
    for t in trades:
        lines.append(f"| {t['entry_candle_close']} | {t['side']} | {t['contract_symbol']} ({t['strike_price']}) | {t['entry_premium']:.4f} | {t['oi_change_btc']:.2f} | {t['status']} | {t.get('exit_reason', '—')} | {t.get('final_realized_r', '—')} |")
    
    lines.extend([
        "",
        "## 3. Forward Outcomes",
        "| Entry Close | Horizon | Status | Underlying % | Option % | Full Pos R |",
        "|---|---|---|---:|---:|---:|"
    ])
    for t in trades:
        for hz in ("1h", "4h", "24h"):
            out = t.get("forward_outcomes", {}).get(hz, {})
            u_ret = f"{out.get('underlying_return_pct'):.2f}%" if out.get('underlying_return_pct') is not None else "—"
            o_ret = f"{out.get('option_return_pct'):.2f}%" if out.get('option_return_pct') is not None else "—"
            r_val = f"{out.get('option_full_position_r'):.2f}R" if out.get('option_full_position_r') is not None else "—"
            lines.append(f"| {t['entry_candle_close']} | {hz} | {out.get('status', '—')} | {u_ret} | {o_ret} | {r_val} |")
            
    return "\n".join(lines)

def run_offline_replay(args):
    start_time = _r2_dt(args.start or "2026-11-29T00:00:00Z")
    end_time = _r2_dt(args.end or "2026-12-09T23:59:59Z")
    if start_time >= end_time: raise ValueError("Start must be before end.")
    
    inputs = load_replay_inputs(start_time, end_time)
    if not inputs.source_hash: raise ValueError("Empty source hash.")
    
    decisions, trades, meta = build_replay_ledgers(inputs.price_rows, inputs.options_rows)
    meta.update({"phase": args.phase, "start_time": start_time, "end_time": end_time})
    
    save_replay_state(Path(args.state), decisions, trades, meta, inputs.source_hash)
    
    report = generate_markdown_report(args.phase, decisions, trades, meta, inputs.source_hash)
    report_path = Path(args.report); report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report, encoding="utf-8")
    
    print(report)
    print(f"\nState: {Path(args.state).resolve()}\nReport: {report_path.resolve()}\nHash: {inputs.source_hash}")
    return 0

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=("initial", "weekly", "monthly"), default="initial")
    parser.add_argument("--start", default=None)
    parser.add_argument("--end", default=None)
    parser.add_argument("--state", default="replay_output/v02_state.json")
    parser.add_argument("--report", default=None)
    args = parser.parse_args()
    
    if args.report is None: args.report = f"replay_output/v02_{args.phase}_report.md"
    
    try:
        return run_offline_replay(args)
    except Exception as exc:
        print(f"REPLAY ABORTED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

if __name__ == "__main__":
    raise SystemExit(main())