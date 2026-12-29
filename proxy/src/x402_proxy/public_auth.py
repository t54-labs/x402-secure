# Copyright 2025 t54 labs
# SPDX-License-Identifier: Apache-2.0
"""API keys and per-key rate limits for the public routes (/risk/*, /x402/verify, /x402/settle).

A risk decision costs a model call, so callers are identified and limited before anything is
forwarded. Local mode (PROXY_LOCAL_RISK=1) stays open. A deployment with its own risk engine is
open until PUBLIC_API_KEYS_JSON is set; with RISK_ENGINE_COMPAT=trustline keys are mandatory.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import time
from hashlib import sha256
from typing import Dict, NamedTuple, Optional

from fastapi import HTTPException, Request

from .trustline_risk import local_risk_enabled, trustline_risk_enabled

API_KEY_HEADER = "X-API-Key"
_DEFAULT_RPM = 60


class PublicCaller(NamedTuple):
    name: str
    digest: str
    rpm: int


# caller name -> (minute, requests in that minute); one window per configured key and process
_windows: Dict[str, tuple[int, int]] = {}


def _configured_callers() -> Optional[list[PublicCaller]]:
    """The callers in PUBLIC_API_KEYS_JSON, or None when it is unset. ValueError when invalid."""
    raw = os.getenv("PUBLIC_API_KEYS_JSON", "").strip()
    if not raw:
        return None
    parsed = json.loads(raw)
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError("expected a non-empty object")
    callers = []
    for name, entry in parsed.items():
        if not isinstance(entry, dict) or entry.keys() - {"sha256", "rpm"}:
            raise ValueError("invalid entry")
        digest, rpm = entry.get("sha256"), entry.get("rpm", _DEFAULT_RPM)
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("sha256 must be 64 lowercase hex characters")
        if type(rpm) is not int or rpm < 1:
            raise ValueError("rpm must be a positive integer")
        callers.append(PublicCaller(name, digest, rpm))
    return callers


async def require_public_caller(request: Request) -> None:
    if local_risk_enabled():
        return
    try:
        callers = _configured_callers()
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="Invalid public API key configuration") from exc
    if callers is None:
        if trustline_risk_enabled():
            raise HTTPException(status_code=503, detail="Public API keys are not configured")
        return

    presented = sha256(request.headers.get(API_KEY_HEADER, "").encode()).hexdigest()
    caller = None
    for candidate in callers:
        if hmac.compare_digest(candidate.digest, presented):
            caller = candidate
    if caller is None:
        raise HTTPException(status_code=401, detail=f"A valid {API_KEY_HEADER} header is required")

    now = int(time.time())
    minute, used = _windows.get(caller.name, (0, 0))
    if minute != now // 60:
        minute, used = now // 60, 0
    if used >= caller.rpm:
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded",
            headers={"Retry-After": str(60 - now % 60)},
        )
    _windows[caller.name] = (minute, used + 1)
