"""Authenticated AIE shadow-trade HTTP handlers.

The router is dependency-injected: production registration supplies dashboard auth,
CSRF validation, and an AIE-branch-only writer connection factory. No secrets are
read or connections opened at import time.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)


class AIEShadowTradeConnectionError(RuntimeError):
    """Connection failure carrying a safe stage and exception type, never a DSN."""
    def __init__(self, stage: str, cause: Exception):
        self.stage = stage
        self.exception_class = type(cause).__name__
        super().__init__(stage)


def _log_admission_failure(stage: str, exc: Exception) -> None:
    exception_class = getattr(exc, "exception_class", type(exc).__name__)
    logger.error(
        "AIE_SHADOW_TRADE_ADMISSION_FAILED stage=%s exception_class=%s",
        stage, exception_class,
    )


from aie_shadow_trade_manager import (
    EntryPlan, TradeValidationError, close_trade_human, derive_episode_identity, execute_persistent_idempotency,
    stable_hash, validate_human_entry, validate_risk_geometry,
)


def _body(payload: Any) -> dict:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON_OBJECT_REQUIRED")
    return payload


def _event(conn, trade_id: UUID, event_type: str, payload: dict, event_key: str) -> None:
    conn.execute(
        """INSERT INTO auction_intelligence.shadow_trade_events
             (trade_id,event_key,event_type,payload)
           VALUES (%s,%s,%s,%s::jsonb)
           ON CONFLICT (trade_id,event_key) DO NOTHING""",
        (trade_id, event_key, event_type, json.dumps(payload, default=str, separators=(",", ":"))),
    )


def _json_row(row: Any) -> dict:
    return json.loads(json.dumps(dict(row), default=lambda v: v.isoformat() if hasattr(v, "isoformat") else str(v)))


def build_shadow_trade_router(
    *, connect_writer: Callable[[], Any], connect_reader: Callable[[], Any],
    auth_dependency: Callable[..., Any],
    csrf_validator: Callable[[Request, str], None],
) -> APIRouter:
    router = APIRouter()

    def execute_mutation(endpoint: str, trade_id: UUID, request: Request, username: str,
                         payload: dict, operation: Callable[[Any], dict]):
        key = request.headers.get("Idempotency-Key", "")
        if not key:
            raise HTTPException(status_code=400, detail="IDEMPOTENCY_KEY_REQUIRED")
        try:
            with connect_writer() as conn:
                with conn.transaction():
                    def apply():
                        return operation(conn)
                    response = execute_persistent_idempotency(
                        conn, endpoint=endpoint, idempotency_key=key,
                        payload={"trade_id": str(trade_id), "reviewer": username, **payload},
                        operation=apply,
                    )
            return JSONResponse(response)
        except HTTPException:
            raise
        except TradeValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except AIEShadowTradeConnectionError as exc:
            _log_admission_failure(exc.stage, exc)
            raise HTTPException(status_code=503, detail="AIE_SHADOW_TRADE_WRITE_UNAVAILABLE") from None
        except Exception as exc:
            # Log only the stage and exception class; never the exception message.
            _log_admission_failure("SQL_EXECUTION", exc)
            raise HTTPException(status_code=503, detail="AIE_SHADOW_TRADE_WRITE_UNAVAILABLE") from None

    @router.post("/api/auction-intelligence/shadow-trades/admit")
    async def admit_approved_review(request: Request,
                                    username: str = Depends(auth_dependency)):
        """Idempotently materialize one approved review as a shadow trade."""
        csrf_validator(request, username)
        payload = _body(await request.json())
        key = request.headers.get("Idempotency-Key", "").strip()
        if not key:
            raise HTTPException(status_code=400, detail="IDEMPOTENCY_KEY_REQUIRED")
        try:
            review_id = UUID(str(payload.get("review_id")))
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(status_code=422, detail="REVIEW_ID_REQUIRED_AS_UUID")

        def operation(conn):
            source = conn.execute(
                """SELECT hr.review_id,hr.scenario_card_id,hr.decision,hr.reviewed_at,
                          sc.episode_key,sc.card_payload,sc.scenario_key,r.symbol,r.candle_open,
                          r.evidence #>> '{auction,current,location_episode,bar_count}' AS episode_bar_count
                   FROM auction_intelligence.human_reviews hr
                   JOIN auction_intelligence.scenario_cards sc USING (scenario_card_id)
                   JOIN auction_intelligence.reports r USING (report_id)
                   WHERE hr.review_id=%s FOR SHARE OF hr,sc""",
                (review_id,),
            ).fetchone()
            if not source:
                raise HTTPException(status_code=404, detail="HUMAN_REVIEW_NOT_FOUND")
            if source["decision"] != "APPROVE_TRACK_SHADOW":
                raise HTTPException(status_code=409, detail="REVIEW_NOT_APPROVED_FOR_SHADOW")
            if source["symbol"] != "BTCUSD":
                raise HTTPException(status_code=422, detail="UNSUPPORTED_SYMBOL")
            direction = str((source["card_payload"] or {}).get("direction", "")).upper()
            if direction not in {"LONG", "SHORT"}:
                raise HTTPException(status_code=422, detail="SCENARIO_DIRECTION_NOT_TRADEABLE")
            episode_key = source["episode_key"]
            if not episode_key:
                # Legacy approved cards remain untouched; derive identity only for
                # the admitted trade from the frozen report's contiguous-prefix age.
                try:
                    age = int(source["episode_bar_count"])
                    if age < 1 or source["candle_open"] is None:
                        raise ValueError()
                    started = source["candle_open"] - timedelta(minutes=30 * (age - 1))
                    episode_key = derive_episode_identity(
                        symbol=source["symbol"], scenario_key=source["scenario_key"],
                        direction=direction, episode_started_at=started,
                    )["episode_key"]
                except (TypeError, ValueError, TradeValidationError):
                    raise HTTPException(status_code=409, detail="EPISODE_IDENTITY_NOT_AVAILABLE") from None
            inserted = conn.execute(
                """INSERT INTO auction_intelligence.shadow_trades
                     (scenario_card_id,review_id,episode_key,symbol,direction,state,approved_at)
                   VALUES (%s,%s,%s,%s,%s,'APPROVED_NEEDS_ENTRY_PLAN',%s)
                   ON CONFLICT DO NOTHING RETURNING trade_id""",
                (source["scenario_card_id"], review_id, episode_key,
                 source["symbol"], direction, source["reviewed_at"]),
            ).fetchone()
            duplicate = inserted is None
            if inserted is None:
                inserted = conn.execute(
                    "SELECT trade_id FROM auction_intelligence.shadow_trades WHERE review_id=%s",
                    (review_id,),
                ).fetchone()
                if inserted is None:
                    raise HTTPException(status_code=409, detail="EPISODE_ALREADY_ADMITTED")
            trade_id = inserted["trade_id"]
            event_key = stable_hash({"event": "TRADE_ADMITTED", "review_id": str(review_id)})
            _event(conn, trade_id, "TRADE_ADMITTED", {
                "review_id": str(review_id), "scenario_card_id": str(source["scenario_card_id"]),
                "episode_key": episode_key, "symbol": source["symbol"],
                "direction": direction, "admitted_by": username,
            }, event_key)
            return {"status": "APPROVED_NEEDS_ENTRY_PLAN", "trade_id": str(trade_id),
                    "review_id": str(review_id), "duplicate": duplicate,
                    "notice": "SHADOW ONLY · $0 REAL CAPITAL · NO ORDERS"}

        try:
            with connect_writer() as conn:
                with conn.transaction():
                    response = execute_persistent_idempotency(
                        conn, endpoint="/admit", idempotency_key=key,
                        payload={"review_id": str(review_id), "reviewer": username},
                        operation=lambda: operation(conn),
                    )
            return JSONResponse(response)
        except HTTPException:
            raise
        except TradeValidationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except AIEShadowTradeConnectionError as exc:
            _log_admission_failure(exc.stage, exc)
            raise HTTPException(status_code=503, detail="AIE_SHADOW_TRADE_ADMISSION_UNAVAILABLE") from None
        except Exception as exc:
            _log_admission_failure("SQL_EXECUTION", exc)
            raise HTTPException(status_code=503, detail="AIE_SHADOW_TRADE_ADMISSION_UNAVAILABLE") from None

    @router.post("/api/auction-intelligence/shadow-trades/{trade_id}/entry-plan")
    async def submit_entry_plan(trade_id: UUID, request: Request,
                                username: str = Depends(auth_dependency)):
        csrf_validator(request, username)
        payload = _body(await request.json())
        def operation(conn):
            trade = conn.execute(
                "SELECT * FROM auction_intelligence.shadow_trades WHERE trade_id=%s FOR UPDATE",
                (trade_id,),
            ).fetchone()
            if not trade:
                raise HTTPException(status_code=404, detail="SHADOW_TRADE_NOT_FOUND")
            if trade["state"] != "APPROVED_NEEDS_ENTRY_PLAN":
                raise HTTPException(status_code=409, detail="TRADE_NOT_AWAITING_ENTRY_PLAN")
            plan = EntryPlan.parse(payload)
            if plan.direction != trade["direction"]:
                raise TradeValidationError("ENTRY_PLAN_DIRECTION_MISMATCH")
            if plan.entry_mode == "HUMAN_ACTUAL_ENTRY" and plan.entry_reference is None:
                raise TradeValidationError("HUMAN_ENTRY_REFERENCE_REQUIRED")
            risk = (validate_risk_geometry(plan.direction, plan.entry_reference,
                    plan.invalidation_price, plan.target_price)
                    if plan.entry_reference is not None else None)
            from aie_shadow_trade_manager import next_eligible_bar_open
            # The first eligible bar must be no earlier than both approval and
            # completion of the valid plan; a late plan can never backdate entry.
            plan_submitted_at = datetime.now(timezone.utc)
            eligible_from = max(trade["approved_at"], plan_submitted_at)
            next_open = next_eligible_bar_open(eligible_from)
            conn.execute(
                """UPDATE auction_intelligence.shadow_trades
                   SET state='PENDING_ENTRY',entry_mode=%s,entry_plan=%s::jsonb,
                       entry_reference=%s,invalidation_price=%s,target_price=%s,
                       risk_distance=%s,reward_distance=%s,risk_reward=%s,
                       plan_frozen_at=%s,next_eligible_bar_open=%s
                   WHERE trade_id=%s""",
                (plan.entry_mode,
                 json.dumps({"direction":plan.direction,"entry_mode":plan.entry_mode,
                   "invalidation_price":str(plan.invalidation_price),
                   "target_price":str(plan.target_price),
                   "entry_reference":str(plan.entry_reference) if plan.entry_reference is not None else None}),
                 plan.entry_reference,plan.invalidation_price,plan.target_price,
                 risk["risk_distance"] if risk else None,
                 risk["reward_distance"] if risk else None,
                 risk["risk_reward"] if risk else None,plan_submitted_at,next_open,trade_id),
            )
            _event(conn,trade_id,"ENTRY_PLAN_SUBMITTED",{"entry_mode":plan.entry_mode,
                "direction":plan.direction,"risk":risk},stable_hash({"type":"ENTRY_PLAN_SUBMITTED","payload":payload}))
            return {"status":"PENDING_ENTRY","trade_id":str(trade_id),"entry_mode":plan.entry_mode,
                    "next_eligible_bar_open":next_open.isoformat() if next_open else None}
        return execute_mutation("/entry-plan",trade_id,request,username,payload,operation)

    @router.post("/api/auction-intelligence/shadow-trades/{trade_id}/entry")
    async def record_human_entry(trade_id: UUID, request: Request,
                                 username: str = Depends(auth_dependency)):
        csrf_validator(request, username)
        payload = _body(await request.json())
        def operation(conn):
            trade = conn.execute(
                "SELECT * FROM auction_intelligence.shadow_trades WHERE trade_id=%s FOR UPDATE",
                (trade_id,),
            ).fetchone()
            if not trade:
                raise HTTPException(status_code=404, detail="SHADOW_TRADE_NOT_FOUND")
            if trade["state"] != "PENDING_ENTRY" or trade["entry_mode"] != "HUMAN_ACTUAL_ENTRY":
                raise HTTPException(status_code=409, detail="TRADE_NOT_AWAITING_HUMAN_ENTRY")
            try:
                entry_at = datetime.fromisoformat(str(payload["entry_at"]).replace("Z","+00:00"))
            except Exception:
                raise TradeValidationError("ENTRY_AT_MUST_BE_ISO8601") from None
            entry = validate_human_entry(entry_price=payload.get("entry_price"),entry_at=entry_at,
                approved_at=trade["approved_at"],now=datetime.now(timezone.utc))
            entry_at = datetime.fromisoformat(entry["entry_at"])
            if entry_at < trade["plan_frozen_at"]:
                raise TradeValidationError("HUMAN_ENTRY_CANNOT_PRECEDE_ENTRY_PLAN")
            plan=trade["entry_plan"]
            risk=validate_risk_geometry(trade["direction"],__import__("decimal").Decimal(entry["entry_price"]),
                __import__("decimal").Decimal(str(plan["invalidation_price"])),
                __import__("decimal").Decimal(str(plan["target_price"])))
            conn.execute(
                """UPDATE auction_intelligence.shadow_trades
                   SET state='ACTIVE',entry_price=%s,entry_at=%s,entry_provenance=%s,
                       risk_distance=%s,reward_distance=%s,risk_reward=%s,
                       active_bars_elapsed=0,last_processed_candle_open=%s
                   WHERE trade_id=%s""",
                (entry["entry_price"],entry_at,entry["entry_provenance"],risk["risk_distance"],
                 risk["reward_distance"],risk["risk_reward"],
                 (entry_at.replace(minute=(entry_at.minute//30)*30,second=0,microsecond=0)
                  - (__import__("datetime").timedelta(minutes=30)
                     if entry_at.minute % 30 == 0 and entry_at.second == 0 and entry_at.microsecond == 0
                     else __import__("datetime").timedelta(0))),trade_id),
            )
            _event(conn,trade_id,"ENTRY_ESTABLISHED",{"entry":entry,"risk":risk},
                stable_hash({"type":"ENTRY_ESTABLISHED","payload":payload}))
            return {"status":"ACTIVE","trade_id":str(trade_id),"entry":entry,"risk":risk}
        return execute_mutation("/entry",trade_id,request,username,payload,operation)

    @router.post("/api/auction-intelligence/shadow-trades/{trade_id}/close")
    async def close_human_trade(trade_id: UUID, request: Request,
                                username: str = Depends(auth_dependency)):
        csrf_validator(request, username)
        payload = _body(await request.json())
        def operation(conn):
            trade = conn.execute(
                "SELECT * FROM auction_intelligence.shadow_trades WHERE trade_id=%s FOR UPDATE",
                (trade_id,),
            ).fetchone()
            if not trade:
                raise HTTPException(status_code=404, detail="SHADOW_TRADE_NOT_FOUND")
            try:
                exit_at = datetime.fromisoformat(str(payload["exit_at"]).replace("Z","+00:00"))
            except Exception:
                raise TradeValidationError("EXIT_AT_MUST_BE_ISO8601") from None
            updated=close_trade_human(trade,exit_price=payload.get("exit_price"),
                exit_at=exit_at,now=datetime.now(timezone.utc),reason=payload.get("reason","HUMAN_CLOSE"))
            conn.execute(
                """UPDATE auction_intelligence.shadow_trades
                   SET state='CLOSED_HUMAN',exit_price=%s,exit_at=%s,
                       exit_provenance=%s,close_reason=%s
                   WHERE trade_id=%s""",
                (updated["exit_price"],exit_at,updated["exit_provenance"],updated["close_reason"],trade_id),
            )
            _event(conn,trade_id,"TRADE_CLOSED_HUMAN",{"exit":updated},
                stable_hash({"type":"TRADE_CLOSED_HUMAN","payload":payload}))
            return {"status":"CLOSED_HUMAN","trade_id":str(trade_id),"exit":updated}
        return execute_mutation("/close",trade_id,request,username,payload,operation)

    @router.get("/api/auction-intelligence/shadow-trades")
    def list_shadow_trades(state: str | None = None, username: str = Depends(auth_dependency)):
        try:
            with connect_reader() as conn:
                if state:
                    rows=conn.execute("SELECT * FROM auction_intelligence.shadow_trades WHERE state=%s ORDER BY created_at DESC LIMIT 200",(state,)).fetchall()
                else:
                    rows=conn.execute("SELECT * FROM auction_intelligence.shadow_trades ORDER BY created_at DESC LIMIT 200").fetchall()
            return {"trades":[_json_row(row) for row in rows],"notice":"SHADOW ONLY · $0 REAL CAPITAL · NO ORDERS"}
        except Exception as exc:
            raise HTTPException(status_code=503,detail="AIE_SHADOW_TRADE_READ_UNAVAILABLE") from exc

    @router.get("/api/auction-intelligence/shadow-trades/pending-reviews")
    def list_unadmitted_approved_reviews(username: str = Depends(auth_dependency)):
        """Show approved BTCUSD reviews not yet materialized as shadow trades."""
        try:
            with connect_reader() as conn:
                rows = conn.execute(
                    """SELECT hr.review_id,hr.scenario_card_id,hr.reviewer,hr.reviewed_at,
                              sc.scenario_key,sc.card_payload->>'direction' AS direction,
                              r.report_id,r.candle_open,r.symbol,
                              r.evidence #>> '{auction,current,location_episode,bar_count}' AS episode_bar_count
                       FROM auction_intelligence.human_reviews hr
                       JOIN auction_intelligence.scenario_cards sc USING (scenario_card_id)
                       JOIN auction_intelligence.reports r USING (report_id)
                       LEFT JOIN auction_intelligence.shadow_trades st USING (review_id)
                       WHERE hr.decision='APPROVE_TRACK_SHADOW'
                         AND st.trade_id IS NULL AND r.symbol='BTCUSD'
                       ORDER BY hr.reviewed_at DESC LIMIT 50"""
                ).fetchall()
            return {"reviews":[_json_row(row) for row in rows],
                    "notice":"APPROVED REVIEW · ADMISSION STILL REQUIRES EXPLICIT USER ACTION"}
        except Exception as exc:
            raise HTTPException(status_code=503,detail="AIE_SHADOW_TRADE_REVIEW_READ_UNAVAILABLE") from exc

    @router.get("/api/auction-intelligence/shadow-trades/{trade_id}")
    def get_shadow_trade(trade_id: UUID, username: str = Depends(auth_dependency)):
        try:
            with connect_reader() as conn:
                row=conn.execute("SELECT * FROM auction_intelligence.shadow_trades WHERE trade_id=%s",(trade_id,)).fetchone()
            if not row: raise HTTPException(status_code=404,detail="SHADOW_TRADE_NOT_FOUND")
            return _json_row(row)
        except HTTPException: raise
        except Exception as exc:
            raise HTTPException(status_code=503,detail="AIE_SHADOW_TRADE_READ_UNAVAILABLE") from exc

    @router.get("/api/auction-intelligence/shadow-trades/{trade_id}/events")
    def get_shadow_trade_events(trade_id: UUID, username: str = Depends(auth_dependency)):
        try:
            with connect_reader() as conn:
                rows=conn.execute("SELECT * FROM auction_intelligence.shadow_trade_events WHERE trade_id=%s ORDER BY event_id",(trade_id,)).fetchall()
            return {"events":[_json_row(row) for row in rows]}
        except Exception as exc:
            raise HTTPException(status_code=503,detail="AIE_SHADOW_TRADE_READ_UNAVAILABLE") from exc

    return router
