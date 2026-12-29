# Copyright 2025 t54 labs
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from typing import Any, Dict, Optional

import httpx


def _is_evm_address(value: str) -> bool:
    return (
        value.startswith("0x")
        and len(value) == 42
        and all(char in "0123456789abcdefABCDEF" for char in value[2:])
    )


class RiskClient:
    def __init__(self, base_url: str, api_key: Optional[str] = None):
        """api_key: the gateway's X-API-Key, sent only to base_url."""
        if not base_url:
            raise ValueError("base_url required for RiskClient")
        self.base_url = base_url.rstrip("/")
        self.http = httpx.AsyncClient(
            timeout=15.0, headers={"X-API-Key": api_key} if api_key else None
        )

    async def create_session(
        self,
        *,
        agent_did: str,
        wallet_address: Optional[str] = None,
        app_id: Optional[str] = None,
        device: Optional[Dict[str, Any]] = None,
        agent_endpoint: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a risk session with agent identification.

        Args:
            agent_did: Agent decentralized identifier. Currently accepts wallet address (0x...).
                      TODO: Support EIP-8004 DID format
                      (did:eip8004:{chain_id}:{contract}:{token_id})
                      when integrating with on-chain agent identity (ERC-721 based).
            wallet_address: EVM wallet address (0x...). Defaults to agent_did
                for backward compatibility when the agent DID is the wallet.
            agent_endpoint: Optional agent callback/base URL
            app_id: Optional application identifier
            device: Device information dict

        Returns:
            Dict containing 'sid' (session ID) and other session metadata
        """
        if wallet_address is None and _is_evm_address(agent_did):
            wallet_address = agent_did
        if wallet_address is None:
            raise ValueError("wallet_address required when agent_did is not an EVM address")
        payload = {
            "agent_did": agent_did,
            "wallet_address": wallet_address,
            "agent_endpoint": agent_endpoint,
            "app_id": app_id,
            "device": device,
        }
        r = await self.http.post(
            f"{self.base_url}/risk/session",
            json=payload,
        )
        r.raise_for_status()
        if (r.headers.get("content-type") or "").split(";", 1)[
            0
        ].strip().lower() != "application/json":
            raise httpx.HTTPError("invalid content-type from /risk/session")
        return r.json()

    async def create_trace(
        self,
        *,
        sid: str,
        fingerprint: Optional[Dict[str, Any]] = None,
        telemetry: Optional[Dict[str, Any]] = None,
        agent_trace: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        r = await self.http.post(
            f"{self.base_url}/risk/trace",
            json={
                "sid": sid,
                "fingerprint": fingerprint,
                "telemetry": telemetry,
                "agent_trace": agent_trace,
            },
        )
        r.raise_for_status()
        if (r.headers.get("content-type") or "").split(";", 1)[
            0
        ].strip().lower() != "application/json":
            raise httpx.HTTPError("invalid content-type from /risk/trace")
        return r.json()
