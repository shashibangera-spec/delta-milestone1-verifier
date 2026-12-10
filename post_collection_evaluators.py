#!/usr/bin/env python3
"""Run legacy shadow evaluators after a successful source collection workflow.

Collection modules persist source observations only. This orchestrator owns the
separate Gamma Blast V0.2 source-ledger pass and Playbook V2.0 production pass.
Both remain SHADOW_ONLY; no exchange/order API is imported or called.
"""
from __future__ import annotations

import json
import math
import os
from urllib.parse import urlparse

import psycopg
from psycopg.rows import dict_row

from options_oi.gamma_blast_v02 import evaluate_v02

SOURCE_BRANCH = "br-lingering-grass-ao07mgrx"
SOURCE_HOSTS = frozenset({
    "ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech",
    "ep-sparkling-queen-aoqgp0mw-pooler.c-2.ap-southeast-1.aws.neon.tech",
})
PRODUCTION_BRANCH = "br-snowy-water-aog0ilqw"
PROJECT_ID = "old-surf-34279165"
DATABASE = "amt_research"


def log(event: str, **fields) -> None:
    print(json.dumps({"event": event, **fields}, default=str, sort_keys=True), flush=True)


def _connect_source_writer(url: str, connector=None):
    """Open only the approved source writer identity for the Gamma V0.2 ledger."""
    if os.environ.get("NEON_BRANCH_ID") != SOURCE_BRANCH:
        raise RuntimeError("NEON_BRANCH_ID is not the approved source branch")
    parsed = urlparse(url or "")
    if parsed.scheme not in ("postgres", "postgresql") or parsed.hostname not in SOURCE_HOSTS:
        raise RuntimeError("Gamma V0.2 writer URL is not pinned to the approved source branch")
    if parsed.path.lstrip("/") != DATABASE:
        raise RuntimeError("Gamma V0.2 writer database must be amt_research")

    connect = connector or psycopg.connect
    conn = connect(url, sslmode="require", connect_timeout=20, row_factory=dict_row)
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW transaction_read_only")
            read_only_row = cur.fetchone()
            read_only = read_only_row.get("transaction_read_only") if isinstance(read_only_row, dict) else read_only_row[0]
            cur.execute("SELECT current_database() AS db,current_user AS usr,session_user AS sess")
            identity = cur.fetchone()
        if str(read_only).lower() not in ("off", "false", "0"):
            raise RuntimeError("Gamma V0.2 source connection is unexpectedly read-only")
        if identity["db"] != DATABASE or identity["usr"] != identity["sess"]:
            raise RuntimeError("Gamma V0.2 source writer database/session identity mismatch")
        return conn
    except Exception:
        conn.close()
        raise


def run_gamma_blast_v02(database_url: str | None = None, *, connector=None, evaluator=None) -> dict:
    """Evaluate the latest persisted BTC options snapshot; never run inside collection."""
    url = database_url or os.environ.get("GAMMA_V02_DATABASE_URL")
    if not url:
        raise RuntimeError("GAMMA_V02_DATABASE_URL is required")
    with _connect_source_writer(url, connector=connector) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT max(snapshot_ts) AS snapshot_ts FROM options_oi.btc_chain_snapshots")
            latest = cur.fetchone()["snapshot_ts"]
            if latest is None:
                result = {"status": "SKIPPED", "reason": "NO_BTC_OPTIONS_SNAPSHOT"}
                log("gamma_blast_v02_skipped", **result)
                return result
            cur.execute(
                """SELECT product_id,symbol,expiry_date,expiry_ts,contract_type,strike_price,
                          oi_btc,last_price,spot_price
                   FROM options_oi.btc_chain_snapshots
                   WHERE snapshot_ts=%s ORDER BY product_id""",
                (latest,),
            )
            chain = [dict(row) for row in cur.fetchall()]

        if not chain:
            result = {"status": "SKIPPED", "reason": "LATEST_BTC_OPTIONS_SNAPSHOT_EMPTY",
                      "snapshot_ts": latest.isoformat()}
            log("gamma_blast_v02_skipped", **result)
            return result
        if any(row.get("spot_price") is None for row in chain):
            raise RuntimeError("Latest BTC options snapshot contains missing spot_price")
        spots = {float(row["spot_price"]) for row in chain}
        if len(spots) != 1:
            raise RuntimeError("Latest BTC options snapshot has inconsistent spot_price")
        spot = spots.pop()
        if not math.isfinite(spot) or spot <= 0:
            raise RuntimeError("Latest BTC options snapshot spot_price is invalid")
        run = evaluator or evaluate_v02
        result = run(conn, latest, spot, chain)
        log("gamma_blast_v02_shadow_cycle", snapshot_ts=latest.isoformat(), result=result)
        return {"status": "SUCCESS", "snapshot_ts": latest.isoformat(), "result": result}


def run_playbook_v20(*, environment=None, runner=None) -> dict:
    """Run the canonical Playbook V2.0 writer with its fixed branch identities."""
    source = environment if environment is not None else os.environ
    required = (
        "V17_PROD_DATABASE_URL",
        "V17_SOURCE_READONLY_DATABASE_URL",
        "V17_PROD_TARGET_READONLY_DATABASE_URL",
    )
    missing = [name for name in required if not source.get(name)]
    if missing:
        raise RuntimeError(f"Missing Playbook V2.0 credentials: {', '.join(missing)}")

    updates = {
        "DATABASE_URL": source["V17_PROD_DATABASE_URL"],
        "NEON_PROJECT_ID": PROJECT_ID,
        "NEON_BRANCH_ID": PRODUCTION_BRANCH,
        "NEON_DATABASE_NAME": DATABASE,
        "V17_WRITER_DATABASE_ROLE": "amt_v17_writer_login",
        "V17_SOURCE_BRANCH_ID": SOURCE_BRANCH,
        "V17_TARGET_READ_BRANCH_ID": PRODUCTION_BRANCH,
        "V17_SOURCE_READONLY_DATABASE_URL": source["V17_SOURCE_READONLY_DATABASE_URL"],
        "V17_TARGET_READONLY_DATABASE_URL": source["V17_PROD_TARGET_READONLY_DATABASE_URL"],
    }
    previous = {name: os.environ.get(name) for name in updates}
    try:
        os.environ.update(updates)
        run = runner
        if run is None:
            from amt_engine.playbook_v20_shadow_logger import run_shadow_v20 as run
        result = run()
        log("playbook_v20_shadow_cycle", result=result)
        return result or {"status": "SUCCESS"}
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def main() -> int:
    failures = []
    try:
        run_gamma_blast_v02()
    except Exception as exc:
        failures.append("gamma_blast_v02")
        log("gamma_blast_v02_shadow_error", error=str(exc)[:1000])
    try:
        run_playbook_v20()
    except Exception as exc:
        failures.append("playbook_v20")
        log("playbook_v20_shadow_error", error=str(exc)[:1000])
    log("post_collection_evaluators_completed", failures=failures,
        mode="SHADOW_ONLY", real_capital_usd=0, orders_sent=0)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
