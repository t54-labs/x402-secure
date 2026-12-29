# Copyright 2025 t54 labs
# SPDX-License-Identifier: Apache-2.0
"""Client for Trustline's x402 risk API, used when RISK_ENGINE_COMPAT=trustline.

Every outcome that is not a well-formed answer raises an HTTPException with a definite status:
nothing here turns an error, a timeout or an unknown value into an allow.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from decimal import Decimal
from typing import Any, Dict

import httpx
from fastapi import HTTPException
from x402.chains import KNOWN_TOKENS, NETWORK_TO_ID

from .internal_facilitator import _trustline_base_url, _trustline_validation_path

logger = logging.getLogger(__name__)

# Trustline error codes the caller can act on, with the status and message this proxy answers.
_CALLER_ERRORS = {
    "session_not_found": (404, "Risk session not found"),
    "session_expired": (410, "Risk session expired"),
    "trace_not_found": (404, "Risk trace not found for this session"),
    "trace_too_large": (413, "Risk trace too large"),
    "payer_not_session_wallet": (422, "Payer differs from the risk session wallet"),
}


def local_risk_enabled() -> bool:
    return os.getenv("PROXY_LOCAL_RISK", "0").lower() in {"1", "true", "yes"}


def trustline_risk_enabled() -> bool:
    return os.getenv("RISK_ENGINE_COMPAT", "").lower() in {"trustline", "tl", "on", "true", "1"}


def risk_timeout_s() -> float:
    return float(os.getenv("RISK_TIMEOUT_S", "10"))


def _error(path: str, response: httpx.Response) -> HTTPException:
    try:
        detail = response.json().get("detail")
        code = detail.get("code") if isinstance(detail, dict) else None
    except (ValueError, AttributeError):
        code = None
    if response.status_code < 500 and isinstance(code, str) and code in _CALLER_ERRORS:
        status, message = _CALLER_ERRORS[code]
        return HTTPException(status_code=status, detail=message)
    if response.status_code == 422:
        return HTTPException(status_code=422, detail="Risk engine rejected the request")
    # The rest is between this deployment and Trustline: credential, limit, missing route, outage.
    logger.warning("Trustline risk %s answered HTTP %s", path, response.status_code)
    return HTTPException(status_code=503, detail="Risk engine unavailable")


async def post_trustline_risk(path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    # A dedicated credential: the tokens of the internal facilitator API are never sent here.
    token = os.getenv("TRUSTLINE_RISK_SERVICE_TOKEN", "").strip()
    if not token:
        raise HTTPException(status_code=503, detail="Risk engine is not configured")
    url = f"{_trustline_base_url()}{_trustline_validation_path(f'x402-risk/{path}')}"
    try:
        # httpx limits each network step; the outer timeout limits the whole call.
        async with asyncio.timeout(risk_timeout_s()):
            async with httpx.AsyncClient(timeout=risk_timeout_s()) as client:
                response = await client.post(
                    url, json=payload, headers={"Authorization": f"Bearer {token}"}
                )
    except (TimeoutError, httpx.TimeoutException) as exc:
        logger.warning("Trustline risk %s timed out", path)
        raise HTTPException(status_code=504, detail="Risk engine timed out") from exc
    except httpx.HTTPError as exc:
        logger.warning("Trustline risk %s failed: %s", path, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Risk engine unavailable") from exc

    if response.status_code not in {200, 201}:
        raise _error(path, response)
    try:
        body = response.json()
        if isinstance(body, dict):
            return body
    except ValueError:
        pass
    raise HTTPException(status_code=502, detail="Invalid response from risk engine")


def _usd_amount(network: str, asset: str, atomic: str) -> str:
    """Atomic units as a USD amount. Only the USD stablecoins the x402 package lists convert."""
    for token in KNOWN_TOKENS.get(NETWORK_TO_ID.get(network, ""), []):
        if token["human_name"] == "usdc" and token["address"].lower() == asset.lower():
            return format(Decimal(atomic).scaleb(-token["decimals"]), "f")
    raise HTTPException(status_code=422, detail="Unsupported payment asset for risk evaluation")


def trustline_payment(network: Any, payload: Any, context: Any) -> Dict[str, str]:
    """The payment to assess: parties and amount come from the authorization the payer signed."""
    authorization = payload.get("authorization") if isinstance(payload, dict) else None
    context = context if isinstance(context, dict) else {}
    try:
        fields = {
            "atomic": str(authorization["value"]),
            "payer": authorization["from"],
            "recipient": authorization["to"],
            "asset": context["asset"],
            "resource": context["resource"],
            "network": network,
        }
        if any(not isinstance(value, str) or not value for value in fields.values()):
            raise ValueError("missing payment field")
        if not re.fullmatch(r"[0-9]{1,78}", fields["atomic"]):
            raise ValueError("invalid atomic amount")
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail="Risk evaluation needs payment.network, payment.payload.authorization "
            "(from, to, value) and payment.extra.paymentContext (asset, resource)",
        ) from exc
    return {
        "amount": _usd_amount(fields["network"], fields["asset"], fields.pop("atomic")),
        **fields,
    }
