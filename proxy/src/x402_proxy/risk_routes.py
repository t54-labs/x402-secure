# Copyright 2025 t54 labs
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import asyncio
import logging
import os
import uuid as _uuid
from datetime import datetime, timedelta
from enum import Enum
from typing import Annotated, Any, Dict, Literal, Optional, Union

import httpx
from cachetools import TTLCache
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt, ValidationError, field_validator

from .public_auth import require_public_caller
from .trustline_risk import (
    local_risk_enabled,
    post_trustline_risk,
    risk_timeout_s,
    trustline_payment,
    trustline_risk_enabled,
)

router = APIRouter(prefix="/risk", tags=["risk-public"])
logger = logging.getLogger(__name__)
_PUBLIC = [Depends(require_public_caller)]


class RiskSessionRequest(BaseModel):
    # Both agent_did and wallet_address are required
    # - agent_did: Agent DID (currently often same as wallet address; future: did:eip8004:...)
    # - wallet_address: EVM wallet address (0x...) - current phase; future: multi-chain support
    # - agent_endpoint: Optional agent callback/base URL
    agent_did: str = Field(
        ..., description="Agent DID (currently often same as wallet address; future: did:eip...)"
    )
    wallet_address: str = Field(..., description="EVM wallet address (0x...)")
    agent_endpoint: Optional[str] = Field(None, description="Agent base/endpoint URL")
    app_id: Optional[str] = None
    device: Optional[Dict[str, Any]] = None

    @field_validator("agent_did")
    @classmethod
    def validate_agent_did(cls, v: str) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("agent_did must be a non-empty string")
        return v

    @field_validator("wallet_address")
    @classmethod
    def validate_wallet_address(cls, v: str) -> str:
        if not isinstance(v, str) or not v.startswith("0x") or len(v) != 42:
            raise ValueError("wallet_address must be an EVM address (0x...)")
        return v


class RiskSessionResponse(BaseModel):
    sid: str
    expires_at: str


class RiskTraceRequest(BaseModel):
    sid: str
    fingerprint: Optional[Dict[str, Any]] = None
    telemetry: Optional[Dict[str, Any]] = None
    agent_trace: Optional[Dict[str, Any]] = None


class RiskTraceResponse(BaseModel):
    tid: str


class TraceContext(BaseModel):
    tp: str
    ts: Optional[str] = None


class MandateMeta(BaseModel):
    ref: str
    sha256_b64url: str
    mime: str
    size: int


class RiskLevel(str, Enum):
    high = "high"
    medium = "medium"
    low = "low"


class Decision(str, Enum):
    allow = "allow"
    deny = "deny"
    review = "review"


class PaymentContext(BaseModel):
    """
    Generic payment context supporting multiple protocols.
    protocol: Protocol identifier (e.g., "eip3009", "x402:exact", "solana:transfer", "btc:psbt")
    """

    protocol: str = Field(..., description="Payment protocol identifier")
    version: Optional[Union[str, int]] = Field(None, description="Protocol version")
    network: Optional[str] = Field(
        None, description="Network identifier (e.g., 'base-sepolia', 'solana-mainnet')"
    )
    payload: Dict[str, Any] = Field(default_factory=dict, description="Protocol-specific payload")
    headers: Optional[Dict[str, str]] = Field(None, description="Transport/binding related headers")
    extra: Dict[str, Any] = Field(default_factory=dict, description="Additional metadata")


class EvaluateRequest(BaseModel):
    sid: str
    trace_context: TraceContext
    payment: PaymentContext
    tid: Optional[str] = None
    mandate: Optional[MandateMeta] = None


# The id is sent back in a response header, so it is printable ASCII without spaces.
DecisionId = Annotated[str, Field(pattern=r"^[\x21-\x7e]{1,256}$")]


class EvaluateResponse(BaseModel):
    decision: Decision
    reasons: list[str] = Field(default_factory=list)
    decision_id: DecisionId
    # No default: an allow lasts only as long as whoever decided it says.
    ttl_seconds: StrictInt
    used_mandate: bool = False
    warnings: list[str] = Field(default_factory=list)
    risk_level: RiskLevel = RiskLevel.low
    extra: Dict[str, Any] = Field(default_factory=dict)


class TrustlineDecision(BaseModel):
    """What Trustline's x402 risk API answers. Every field is required; anything else is a 502."""

    decision: Literal["APPROVE", "DECLINE"]
    decision_id: DecisionId
    risk_level: Literal["low", "medium", "high", "critical"]
    reasons: list[str]


# Trustline returns no lifetime; this proxy lets its approval stand for this long.
TRUSTLINE_DECISION_TTL_SECONDS = 300


def _risk_engine_url() -> str:
    url = os.getenv("RISK_ENGINE_URL")
    if not url:
        raise HTTPException(status_code=503, detail="RISK_ENGINE_URL not configured")
    return url.rstrip("/")


def _auth_headers() -> Dict[str, str]:
    token = os.getenv("RISK_INTERNAL_TOKEN")
    return {"Authorization": f"Bearer {token}"} if token else {}


async def _forward_to_risk_engine(path: str, req: BaseModel) -> Dict[str, Any]:
    """POST to a self-hosted risk engine that serves the same /risk/* contract as this proxy."""
    url = f"{_risk_engine_url()}/risk/{path}"
    try:
        async with asyncio.timeout(risk_timeout_s()):
            async with httpx.AsyncClient(timeout=risk_timeout_s()) as client:
                r = await client.post(url, json=req.model_dump(), headers=_auth_headers())
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise HTTPException(status_code=504, detail="Risk engine timed out") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="Risk engine unavailable") from exc
    if r.status_code != 200:
        status = r.status_code if r.status_code >= 400 else 502
        raise HTTPException(status_code=status, detail=r.text)
    ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype != "application/json":
        raise HTTPException(status_code=502, detail="invalid content-type from risk engine")
    try:
        body = r.json()
        if isinstance(body, dict):
            return body
    except ValueError:
        pass
    raise HTTPException(status_code=502, detail="Invalid response from risk engine")


def _validated(model: type[BaseModel], data: Dict[str, Any]) -> Any:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        logger.error("Risk engine response failed validation: %d errors", exc.error_count())
        raise HTTPException(status_code=502, detail="Invalid response from risk engine") from exc


async def _create_trustline_session(req: RiskSessionRequest) -> RiskSessionResponse:
    ua = (req.device or {}).get("ua")
    payload = {"wallet_address": req.wallet_address}
    if isinstance(ua, str) and ua:
        payload["device_ua"] = ua[:512]
    data = await post_trustline_risk("session", payload)
    return _validated(
        RiskSessionResponse, {"sid": data.get("session_id"), "expires_at": data.get("expired_at")}
    )


async def _create_trustline_trace(req: RiskTraceRequest) -> RiskTraceResponse:
    if not req.agent_trace:
        raise HTTPException(status_code=422, detail="agent_trace is required")
    payload = {"session_id": req.sid, "agent_trace": req.agent_trace}
    for key in ("fingerprint", "telemetry"):
        if getattr(req, key) is not None:
            payload[key] = getattr(req, key)
    data = await post_trustline_risk("trace", payload)
    return _validated(RiskTraceResponse, {"tid": data.get("trace_id")})


async def evaluate_with_trustline(req: EvaluateRequest) -> EvaluateResponse:
    # The assessment reads the agent's trace; without one there is nothing to approve.
    if not req.tid:
        raise HTTPException(status_code=422, detail="Trace context required")
    payment = trustline_payment(
        req.payment.network, req.payment.payload, req.payment.extra.get("paymentContext")
    )
    data = await post_trustline_risk(
        "evaluate", {"session_id": req.sid, "trace_id": req.tid, "payment": payment}
    )
    answer: TrustlineDecision = _validated(TrustlineDecision, data)
    return EvaluateResponse(
        decision=Decision.allow if answer.decision == "APPROVE" else Decision.deny,
        decision_id=answer.decision_id,
        ttl_seconds=TRUSTLINE_DECISION_TTL_SECONDS,
        reasons=answer.reasons,
        risk_level=RiskLevel.high if answer.risk_level == "critical" else answer.risk_level,
    )


class _LocalStore:
    def __init__(self) -> None:
        ttl = int(os.getenv("PROXY_LOCAL_RISK_TTL", "900"))
        self.sessions: TTLCache[str, Dict[str, Any]] = TTLCache(maxsize=10000, ttl=ttl)
        self.traces: TTLCache[str, Dict[str, Any]] = TTLCache(maxsize=10000, ttl=ttl)

    def create_session(self, req: RiskSessionRequest) -> RiskSessionResponse:
        sid = str(_uuid.uuid4())
        exp = datetime.utcnow() + timedelta(seconds=self.sessions.ttl or 900)  # type: ignore[attr-defined]
        self.sessions[sid] = {
            "agent_did": req.agent_did,
            "wallet_address": req.wallet_address,
            "agent_endpoint": req.agent_endpoint,
            "app_id": req.app_id,
            "device": req.device,
            "expires_at": exp,
        }
        return RiskSessionResponse(sid=sid, expires_at=exp.isoformat() + "Z")

    def create_trace(self, req: RiskTraceRequest) -> RiskTraceResponse:
        if req.sid not in self.sessions:
            raise HTTPException(status_code=404, detail="unknown sid")
        tid = str(_uuid.uuid4())
        self.traces[tid] = {
            "sid": req.sid,
            "fingerprint": req.fingerprint,
            "telemetry": req.telemetry,
            "agent_trace": req.agent_trace,
        }
        return RiskTraceResponse(tid=tid)

    def evaluate(self, req: EvaluateRequest) -> EvaluateResponse:
        # Validate sid exists
        if req.sid not in self.sessions:
            raise HTTPException(status_code=404, detail="unknown sid")
        # Validate tid linkage if provided
        if req.tid:
            if req.tid not in self.traces:
                raise HTTPException(status_code=404, detail="unknown tid")
            if self.traces[req.tid]["sid"] != req.sid:
                raise HTTPException(status_code=400, detail="tid not linked to sid")

            # Log agent trace context
            trace_data = self.traces.get(req.tid, {})
            agent_trace = trace_data.get("agent_trace")
            if agent_trace:
                task = agent_trace.get("task", "N/A")
                events = agent_trace.get("events", [])

                # Count event types
                event_summary = {}
                for e in events:
                    etype = e.get("type", "unknown")
                    event_summary[etype] = event_summary.get(etype, 0) + 1

                # Log summary
                model_config = agent_trace.get("model_config", {})
                logger.info(
                    f"[LOCAL] Agent trace context: tid={req.tid}, task={task}, "
                    f"model={model_config.get('provider')}/{model_config.get('model')}, "
                    f"events={len(events)} ({event_summary})"
                )

        # Log payment context (required field)
        logger.info(
            f"[LOCAL] Payment context: protocol={req.payment.protocol}, "
            f"network={req.payment.network}, version={req.payment.version}"
        )

        # Simple allow decision for local testing
        return EvaluateResponse(
            decision=Decision.allow,
            reasons=[],
            decision_id=str(_uuid.uuid4()),
            ttl_seconds=300,
            used_mandate=bool(req.mandate),
            warnings=[],
            risk_level=RiskLevel.low,
            extra={},
        )


_STORE: Optional[_LocalStore] = None


@router.post("/session", response_model=RiskSessionResponse, dependencies=_PUBLIC)
async def create_session(req: RiskSessionRequest):
    """Create a risk session. Supports local storage or forwarding to external risk engine."""
    global _STORE

    # ============================================================================
    # Local Mode: Store session in memory
    # ============================================================================
    if local_risk_enabled():
        if _STORE is None:
            _STORE = _LocalStore()

        result = _STORE.create_session(req)
        logger.info(f"[LOCAL] Session created: sid={result.sid}, expires_at={result.expires_at}")

        return result

    if trustline_risk_enabled():
        return await _create_trustline_session(req)
    data = await _forward_to_risk_engine("session", req)
    return _validated(RiskSessionResponse, data)


@router.post("/trace", response_model=RiskTraceResponse, dependencies=_PUBLIC)
async def create_trace(req: RiskTraceRequest):
    """Create a trace record linked to a session."""
    global _STORE

    # ============================================================================
    # Local Mode: Store trace in memory
    # ============================================================================
    if local_risk_enabled():
        if _STORE is None:
            _STORE = _LocalStore()

        result = _STORE.create_trace(req)

        # Log trace creation with summary
        agent_trace = req.agent_trace
        if agent_trace:
            events = agent_trace.get("events", [])
            event_summary = {}
            for e in events:
                etype = e.get("type", "unknown")
                event_summary[etype] = event_summary.get(etype, 0) + 1
            logger.info(
                "[LOCAL] Trace created: tid=%s, sid=%s, events=%d (%s)",
                result.tid,
                req.sid,
                len(events),
                event_summary,
            )
        else:
            logger.info(f"[LOCAL] Trace created: tid={result.tid}, sid={req.sid}")

        return result

    if trustline_risk_enabled():
        return await _create_trustline_trace(req)
    data = await _forward_to_risk_engine("trace", req)
    # Some engines answer trace_id instead of tid.
    data.setdefault("tid", data.get("trace_id"))
    return _validated(RiskTraceResponse, data)


@router.post("/evaluate", response_model=EvaluateResponse, dependencies=_PUBLIC)
async def evaluate_risk(req: EvaluateRequest):
    """Evaluate risk for a payment request."""
    global _STORE

    # ============================================================================
    # Local Mode: Evaluate risk locally
    # ============================================================================
    if local_risk_enabled():
        if _STORE is None:
            _STORE = _LocalStore()

        result = _STORE.evaluate(req)

        # Log evaluation result
        logger.info(
            f"[LOCAL] Evaluation: decision={result.decision}, sid={req.sid}, tid={req.tid}, "
            f"decision_id={result.decision_id}, mandate={bool(req.mandate)}"
        )

        return result

    if trustline_risk_enabled():
        return await evaluate_with_trustline(req)
    data = await _forward_to_risk_engine("evaluate", req)
    return _validated(EvaluateResponse, data)


@router.get("/trace/{tid}")
async def get_trace(tid: str):
    """View stored agent trace context (local mode only)"""
    global _STORE
    if local_risk_enabled():
        if _STORE is None or tid not in _STORE.traces:
            raise HTTPException(status_code=404, detail="tid not found")
        return JSONResponse(content=_STORE.traces[tid])
    raise HTTPException(status_code=501, detail="Not available in forward mode")
