# Copyright 2025 t54 labs
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

import httpx

from .risk import RiskClient


def _normalize_pr_keys(pr: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(pr)
    for canonical, alias in (("payTo", "pay_to"), ("maxAmountRequired", "max_amount_required")):
        if canonical in pr and alias in pr and pr[canonical] != pr[alias]:
            raise ValueError(f"Conflicting quote fields: {canonical} and {alias}")
        out[canonical] = pr.get(canonical, pr.get(alias))
    out["resource"] = pr.get("resource")
    out["network"] = pr.get("network")
    out["asset"] = pr.get("asset")
    return out


@dataclass
class BuyerConfig:
    seller_base_url: str
    agent_gateway_url: str
    network: str = "base-sepolia"
    buyer_private_key: Optional[str] = field(default=None, repr=False)
    expected_pay_to: Optional[str] = None
    expected_asset: Optional[str] = None
    max_amount_atomic: Optional[int] = None
    # Sent as X-API-Key to agent_gateway_url only, never to the seller.
    agent_gateway_api_key: Optional[str] = field(default=None, repr=False)


class BuyerClient:
    def __init__(self, cfg: BuyerConfig):
        if not cfg.agent_gateway_url:
            raise ValueError("agent_gateway_url is required")
        if not cfg.seller_base_url:
            raise ValueError("seller_base_url is required")
        self.cfg = cfg
        self.http = httpx.AsyncClient(timeout=15.0)
        if cfg.buyer_private_key:
            from eth_account import Account

            self.address = Account.from_key(cfg.buyer_private_key).address
        else:
            self.address = os.getenv("BUYER_ADDRESS") or ("0x" + os.urandom(20).hex())

        self.risk = RiskClient(cfg.agent_gateway_url, cfg.agent_gateway_api_key)

    def _seller_url(self, endpoint: str) -> httpx.URL:
        base = httpx.URL(self.cfg.seller_base_url)
        if (
            base.scheme not in {"http", "https"}
            or not base.host
            or base.userinfo
            or base.query
            or base.fragment
            or not isinstance(endpoint, str)
            or not endpoint.startswith("/")
            or endpoint.startswith("//")
            or "#" in endpoint
            or "\\" in endpoint
            or any(ord(char) <= 32 or ord(char) == 127 for char in endpoint)
        ):
            raise ValueError("Paid requests require a path on the configured seller origin")
        url = httpx.URL(f"{str(base).rstrip('/')}{endpoint}")
        if (url.scheme, url.host, url.port) != (base.scheme, base.host, base.port):
            raise ValueError("Paid request changed the seller origin")
        return url

    async def _first_request_402(self, url: str, params: Dict[str, Any]) -> Dict[str, Any]:
        r = await self.http.get(url, params=params, follow_redirects=False)
        if r.status_code != 402:
            raise RuntimeError(f"Expected 402 Payment Required, got {r.status_code}")
        ctype = (r.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            raise RuntimeError("seller preflight content-type must be application/json")
        body = r.json()
        accepts = body.get("accepts") if isinstance(body, dict) else None
        if not accepts or not isinstance(accepts, list):
            raise RuntimeError("seller preflight missing 'accepts'")
        matches = []
        for offer in accepts:
            if not isinstance(offer, dict) or offer.get("network") != self.cfg.network:
                continue
            pr = _normalize_pr_keys(offer)
            if pr.get("scheme") != "exact":
                continue
            if any(
                not isinstance(pr.get(key), str) or pr[key].lower() != expected.lower()
                for key, expected in (
                    ("payTo", self.cfg.expected_pay_to),
                    ("asset", self.cfg.expected_asset),
                )
                if expected is not None
            ):
                continue
            amount = pr["maxAmountRequired"]
            if isinstance(amount, str) and re.fullmatch(r"[0-9]{1,78}", amount):
                if self.cfg.max_amount_atomic is not None and 0 < int(amount) <= min(
                    self.cfg.max_amount_atomic, 2**256 - 1
                ):
                    matches.append(pr)
        if len(matches) != 1:
            raise ValueError(
                "Seller must offer exactly one payment within the configured buyer policy"
            )
        return matches[0]

    async def execute_paid_request_with_headers(
        self,
        endpoint: str,
        *,
        task: str,
        params: Optional[Dict[str, Any]] = None,
        risk_sid: str,
        extra_headers: Optional[Dict[str, str]] = None,
        verifiable_intent_header: Optional[str] = None,
        ap2_evidence_header: Optional[str] = None,
    ) -> Any:
        params = params or {}
        url = self._seller_url(endpoint)

        if not self.cfg.buyer_private_key:
            raise RuntimeError("BUYER_PRIVATE_KEY required for signing X-PAYMENT")
        if (
            not re.fullmatch(r"0x[0-9a-fA-F]{40}", self.cfg.expected_pay_to or "")
            or not re.fullmatch(r"0x[0-9a-fA-F]{40}", self.cfg.expected_asset or "")
            or type(self.cfg.max_amount_atomic) is not int
            or self.cfg.max_amount_atomic <= 0
        ):
            raise ValueError("Configure an expected payee, asset and positive atomic payment limit")
        headers = httpx.Headers(extra_headers)
        if any(key in headers for key in ("Host", "Origin", "X-PAYMENT", "X-RISK-SESSION")):
            raise ValueError("Extra headers cannot override the payment or seller origin")
        if "X-PAYMENT-SECURE" not in headers:
            raise RuntimeError("X-PAYMENT-SECURE missing in extra_headers")
        pr = await self._first_request_402(str(url), params)

        # Build signed X-PAYMENT (EIP-3009) using x402
        from eth_account import Account
        from x402 import exact
        from x402.types import PaymentRequirements as X402PR

        pr_model = X402PR(**pr)
        header = exact.prepare_payment_header(self.address, 1, pr_model)
        auth = header["payload"]["authorization"]
        if isinstance(auth.get("nonce"), (bytes, bytearray)):
            auth["nonce"] = auth["nonce"].hex()
        acct = Account.from_key(self.cfg.buyer_private_key)
        encoded = exact.sign_payment_header(acct, pr_model, header)
        _ = exact.decode_payment(encoded)  # Validate but not used

        origin = f"{url.scheme}://{url.netloc.decode('ascii')}"
        headers["X-PAYMENT"] = encoded
        headers["Origin"] = origin
        headers["X-RISK-SESSION"] = risk_sid
        if verifiable_intent_header:
            headers["X-VERIFIABLE-INTENT"] = verifiable_intent_header
        if ap2_evidence_header:
            headers["X-AP2-EVIDENCE"] = ap2_evidence_header

        final = await self.http.get(url, params=params, headers=headers, follow_redirects=False)
        final.raise_for_status()
        return final.json()

    async def create_risk_session(
        self,
        *,
        agent_did: Optional[str] = None,
        wallet_address: Optional[str] = None,
        agent_endpoint: Optional[str] = None,
        app_id: Optional[str] = None,
        device: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Create a risk session.

        Both agent_did and wallet_address are required by the server.
        If not provided, buyer's address will be used as default for both fields.

        Args:
            agent_did: Agent DID (defaults to buyer's address)
            wallet_address: EVM wallet address (defaults to buyer's address)
            agent_endpoint: Optional agent callback/base URL
            app_id: Optional application identifier
            device: Device information dict

        Returns:
            Dict containing 'sid' (session ID) and other session metadata
        """
        addr = wallet_address or self.address
        return await self.risk.create_session(
            agent_did=agent_did or addr,
            wallet_address=addr,
            agent_endpoint=agent_endpoint,
            app_id=app_id,
            device=device,
        )

    async def store_agent_trace(
        self,
        *,
        sid: str,
        task: str,
        params: Dict[str, Any],
        environment: Optional[Dict[str, Any]] = None,
        events: Optional[list[Dict[str, Any]]] = None,
        model_config: Optional[Dict[str, Any]] = None,
        session_context: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Store agent trace and return trace ID (tid)."""
        from datetime import datetime, timezone

        agent_trace: Dict[str, Any] = {
            "task": task,
            "parameters": params,
        }
        if environment is not None:
            agent_trace["environment"] = environment
        if events is not None:
            agent_trace["events"] = events
        if model_config is not None:
            agent_trace["model_config"] = model_config
        if session_context is not None:
            agent_trace["session_context"] = session_context

        agent_trace["completed_at"] = datetime.now(timezone.utc).isoformat()
        res = await self.risk.create_trace(sid=sid, agent_trace=agent_trace)
        return res["tid"]

    async def execute_paid_request(
        self,
        *,
        endpoint: str,
        task: str,
        params: Dict[str, Any],
        sid: str,
        tid: str,
        verifiable_intent_header: Optional[str] = None,
        ap2_evidence_header: Optional[str] = None,
    ) -> Any:
        """Execute paid request using risk sid + trace tid."""
        from .headers import build_payment_secure_header, start_client_span

        with start_client_span("buyer.payment"):
            xps = build_payment_secure_header(agent_trace_context={"tid": tid})
            return await self.execute_paid_request_with_headers(
                endpoint,
                task=task,
                params=params,
                risk_sid=sid,
                extra_headers=xps,
                verifiable_intent_header=verifiable_intent_header,
                ap2_evidence_header=ap2_evidence_header,
            )
