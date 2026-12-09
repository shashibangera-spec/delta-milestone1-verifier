"""AIE Phase 1D adapters: read-only retrieval and gated outcome persistence.

No CLI, scheduler, environment lookup, or connection factory is provided.
Readers force transaction read-only mode. Persistence is caller-supplied and is
covered only by disposable local PostgreSQL tests.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterable, Mapping

from outcome_evaluator import BAR_INTERVAL, DEFAULT_GRACE_BARS, DEFAULT_HORIZONS, OUTCOME_NAME, evaluate_horizon

SOURCE_BRANCH_ID = "br-lingering-grass-ao07mgrx"
LEDGER_BRANCH_ID = "br-dark-forest-aol90jwa"
SOURCE_ALLOWED_HOSTS = frozenset({
    "ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech",
    "ep-sparkling-queen-aoqgp0mw-pooler.c-2.ap-southeast-1.aws.neon.tech",
})
SOURCE_READONLY_ROLE = "amt_dashboard_ro"
SOURCE_TABLE = "research.delta_candles"
SOURCE_SYMBOL = "BTCUSD"
SOURCE_RESOLUTION = "30m"
EVALUATOR_VERSION = "AIE_PHASE1D_0.1"

SOURCE_WINDOW_SQL = """
SELECT id AS source_candle_id, candle_time,
       open_value AS open, high_value AS high,
       low_value AS low, close_value AS close,
       TRUE AS finalized
FROM research.delta_candles
WHERE source = 'delta_india'
  AND symbol = 'BTCUSD'
  AND series_type = 'PRICE'
  AND resolution = '30m'
  AND candle_time >= %(anchor_close)s
  AND candle_time < %(anchor_close)s + INTERVAL '12 hours'
  AND candle_time + INTERVAL '30 minutes' <= %(as_of)s
ORDER BY candle_time ASC, id ASC
"""

REPORT_CANDIDATES_SQL = """
SELECT r.report_id, r.symbol, r.candle_open, r.candle_close,
       r.observer_version, r.input_fingerprint, r.source_branch_id,
       r.source_cutoff, r.evidence,
       r.evidence #>> '{auction,current,last_close}' AS anchor_close_price,
       (r.evidence #>> '{auction,current,developing_profile,vah}')::numeric AS frozen_vah,
       (r.evidence #>> '{auction,current,developing_profile,val}')::numeric AS frozen_val,
       h.horizon_bars, o.outcome_id,
       o.status AS existing_outcome_status, o.evaluated_at,
       o.resolved_through, o.outcome_payload
FROM auction_intelligence.reports AS r
CROSS JOIN (VALUES (2), (8), (24)) AS h(horizon_bars)
LEFT JOIN auction_intelligence.outcomes AS o
  ON o.report_id = r.report_id
 AND o.outcome_name = 'FORWARD_PATH_METRICS_V1'
 AND o.horizon_bars = h.horizon_bars
WHERE r.symbol = 'BTCUSD'
  AND r.candle_close IS NOT NULL
  AND r.evidence #>> '{auction,current,developing_profile,available}' = 'true'
  AND r.evidence #>> '{auction,current,last_close}' IS NOT NULL
  AND r.evidence #>> '{auction,current,developing_profile,vah}' IS NOT NULL
  AND r.evidence #>> '{auction,current,developing_profile,val}' IS NOT NULL
  AND (o.outcome_id IS NULL OR o.status IN ('PENDING', 'INSUFFICIENT_DATA'))
ORDER BY r.candle_close ASC, r.report_id ASC, h.horizon_bars ASC
"""

UPSERT_OUTCOME_SQL = """
INSERT INTO auction_intelligence.outcomes (
    report_id, outcome_name, horizon_bars, status,
    evaluated_at, resolved_through, outcome_payload
)
VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
ON CONFLICT (report_id, outcome_name, horizon_bars)
DO UPDATE SET
    status = CASE
        WHEN outcomes.status = 'RESOLVED' THEN 'RESOLVED'
        WHEN EXCLUDED.status = 'RESOLVED' THEN 'RESOLVED'
        WHEN outcomes.status = 'INSUFFICIENT_DATA' THEN 'INSUFFICIENT_DATA'
        WHEN EXCLUDED.status = 'INSUFFICIENT_DATA' THEN 'INSUFFICIENT_DATA'
        ELSE 'PENDING'
    END,
    evaluated_at = CASE
        WHEN outcomes.status = 'RESOLVED' THEN outcomes.evaluated_at
        WHEN outcomes.status = 'INSUFFICIENT_DATA'
             AND EXCLUDED.status = 'PENDING' THEN outcomes.evaluated_at
        ELSE EXCLUDED.evaluated_at
    END,
    resolved_through = CASE
        WHEN outcomes.status = 'RESOLVED' THEN outcomes.resolved_through
        WHEN outcomes.status = 'INSUFFICIENT_DATA'
             AND EXCLUDED.status = 'PENDING' THEN outcomes.resolved_through
        ELSE EXCLUDED.resolved_through
    END,
    outcome_payload = CASE
        WHEN outcomes.status = 'RESOLVED' THEN outcomes.outcome_payload
        WHEN outcomes.status = 'INSUFFICIENT_DATA'
             AND EXCLUDED.status = 'PENDING' THEN outcomes.outcome_payload
        ELSE EXCLUDED.outcome_payload
    END
WHERE outcomes.status <> 'RESOLVED'
  AND NOT (outcomes.status = 'INSUFFICIENT_DATA' AND EXCLUDED.status = 'PENDING')
RETURNING outcome_id, report_id, outcome_name, horizon_bars, status,
          evaluated_at, resolved_through, created_at
"""

SELECT_EXISTING_OUTCOME_SQL = """
SELECT outcome_id, report_id, outcome_name, horizon_bars, status,
       evaluated_at, resolved_through, created_at
FROM auction_intelligence.outcomes
WHERE report_id = %s AND outcome_name = %s AND horizon_bars = %s
"""


def _aware_utc(value: datetime, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return _aware_utc(value, "datetime").isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def candle_input_fingerprint(rows: Iterable[Mapping[str, Any]]) -> str:
    stable = [{
        "source_candle_id": row.get("source_candle_id"),
        "candle_time": _json_safe(row.get("candle_time")),
        "open": _json_safe(row.get("open")),
        "high": _json_safe(row.get("high")),
        "low": _json_safe(row.get("low")),
        "close": _json_safe(row.get("close")),
        "finalized": row.get("finalized"),
    } for row in rows]
    encoded = json.dumps(stable, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _assert_connection_identity(conn: Any, *, allowed_hosts: Iterable[str], expected_role: str) -> None:
    """Fail closed on endpoint, database, or role mismatch before any SQL read."""
    info = getattr(conn, "info", None)
    if info is None:
        raise ValueError("DATABASE_CONNECTION_IDENTITY_UNAVAILABLE")
    if info.host not in set(allowed_hosts):
        raise ValueError("DATABASE_HOST_NOT_ALLOWLISTED")
    if info.dbname != "amt_research":
        raise ValueError("DATABASE_NAME_MISMATCH")
    if info.user != expected_role:
        raise ValueError("DATABASE_ROLE_MISMATCH")


def _row_as_dict(cursor: Any, row: Any) -> dict[str, Any]:
    if isinstance(row, Mapping):
        return dict(row)
    names = [column.name for column in cursor.description]
    return dict(zip(names, row))


def _fetchall_as_dicts(cursor: Any) -> list[dict[str, Any]]:
    return [_row_as_dict(cursor, row) for row in cursor.fetchall()]


def read_source_window(conn: Any, anchor_close: datetime, as_of: datetime) -> list[dict[str, Any]]:
    """Read at most 24 subsequent finalized bars from the pinned source endpoint."""
    anchor = _aware_utc(anchor_close, "anchor_close")
    cutoff = _aware_utc(as_of, "as_of")
    _assert_connection_identity(conn, allowed_hosts=SOURCE_ALLOWED_HOSTS, expected_role=SOURCE_READONLY_ROLE)
    conn.execute("SET TRANSACTION READ ONLY")
    cursor = conn.execute(
        SOURCE_WINDOW_SQL, {"anchor_close": anchor, "as_of": cutoff}
    )
    return _fetchall_as_dicts(cursor)


def read_report_horizon_candidates(
    conn: Any, *, expected_host: str, expected_role: str
) -> list[dict[str, Any]]:
    """Read candidates only from the caller-pinned dedicated AIE ledger endpoint."""
    if not expected_host or not expected_role:
        raise ValueError("LEDGER_ENDPOINT_AND_READONLY_ROLE_REQUIRED")
    _assert_connection_identity(conn, allowed_hosts={expected_host}, expected_role=expected_role)
    conn.execute("SET TRANSACTION READ ONLY")
    return _fetchall_as_dicts(conn.execute(REPORT_CANDIDATES_SQL))


def build_outcome_record(
    report: Mapping[str, Any],
    future_candles: Iterable[Mapping[str, Any]],
    *,
    horizon_bars: int,
    as_of: datetime,
) -> dict[str, Any]:
    """Build a provenance-complete outcome record without mutating report or candles."""
    if horizon_bars not in DEFAULT_HORIZONS:
        raise ValueError("UNSUPPORTED_HORIZON_BARS")
    candle_close = _aware_utc(report["candle_close"], "report.candle_close")
    rows = list(future_candles)
    horizon_end = candle_close + BAR_INTERVAL * horizon_bars
    horizon_rows = [
        row for row in rows
        if candle_close <= _aware_utc(row["candle_time"], "candle_time") < horizon_end
    ]
    evaluated_at = _aware_utc(as_of, "as_of")
    evaluation = evaluate_horizon(
        report, horizon_rows, horizon_bars=horizon_bars,
        as_of=evaluated_at, grace_bars=DEFAULT_GRACE_BARS,
    )
    current = ((report.get("evidence") or {}).get("auction") or {}).get("current") or {}
    profile = current.get("developing_profile") or {}
    payload = {
        "evaluator": EVALUATOR_VERSION,
        "outcome_name": OUTCOME_NAME,
        "report": {
            "report_id": report["report_id"],
            "symbol": report["symbol"],
            "observer_version": report.get("observer_version"),
            "input_fingerprint": report.get("input_fingerprint"),
            "candle_close": candle_close.isoformat(),
            "anchor_close": str(current.get("last_close")),
            "frozen_vah": str(profile.get("vah")),
            "frozen_val": str(profile.get("val")),
            "profile_method": profile.get("method"),
        },
        "source": {
            "branch_id": SOURCE_BRANCH_ID,
            "table": SOURCE_TABLE,
            "symbol": SOURCE_SYMBOL,
            "series_type": "PRICE",
            "resolution": SOURCE_RESOLUTION,
            "candle_input_fingerprint": candle_input_fingerprint(horizon_rows),
        },
        "measurement": evaluation,
    }
    resolved_through = (
        datetime.fromisoformat(evaluation["resolved_through"])
        if evaluation.get("resolved_through") else None
    )
    return {
        "report_id": report["report_id"],
        "outcome_name": OUTCOME_NAME,
        "horizon_bars": horizon_bars,
        "status": evaluation["status"],
        "evaluated_at": evaluated_at,
        "resolved_through": resolved_through,
        "outcome_payload": payload,
    }


def persist_outcomes(conn: Any, records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Atomically persist on an explicitly supplied connection; no DSN is read here.

    The application has no Neon connection factory or workflow wiring. Production
    use requires separate authorization and a separately supplied ledger writer.
    """
    results: list[dict[str, Any]] = []
    with conn.transaction():
        for record in records:
            if record.get("outcome_name") != OUTCOME_NAME:
                raise ValueError("UNSUPPORTED_OUTCOME_NAME")
            if record.get("status") not in {"PENDING", "RESOLVED", "INSUFFICIENT_DATA"}:
                raise ValueError("INVALID_OUTCOME_STATUS")
            if record.get("horizon_bars") not in DEFAULT_HORIZONS:
                raise ValueError("UNSUPPORTED_HORIZON_BARS")
            payload = json.dumps(
                _json_safe(record["outcome_payload"]), sort_keys=True,
                separators=(",", ":"), allow_nan=False,
            )
            params = (
                record["report_id"], OUTCOME_NAME, record["horizon_bars"],
                record["status"], record.get("evaluated_at"),
                record.get("resolved_through"), payload,
            )
            cursor = conn.execute(UPSERT_OUTCOME_SQL, params)
            row = cursor.fetchone()
            if row is None:
                cursor = conn.execute(
                    SELECT_EXISTING_OUTCOME_SQL,
                    (record["report_id"], OUTCOME_NAME, record["horizon_bars"]),
                )
                row = cursor.fetchone()
            if row is None:
                raise RuntimeError("OUTCOME_UPSERT_DID_NOT_RETURN_OR_FIND_ROW")
            results.append(_row_as_dict(cursor, row))
    return results
