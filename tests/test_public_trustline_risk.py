# Copyright 2025 t54 labs
# SPDX-License-Identifier: Apache-2.0
"""Public routes with RISK_ENGINE_COMPAT=trustline: caller keys, field mapping, fail-closed."""

from __future__ import annotations

import asyncio
import base64
import json
from hashlib import sha256
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

WALLET = "0x" + "b" * 40
PAYEE = "0x" + "c" * 40
USDC_BASE_SEPOLIA = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
KEY = "public-test-key"
AUTH = {"X-API-Key": KEY}
RISK_TOKEN = "test-risk-service-token"
SID = "11111111-1111-4111-8111-111111111111"
TID = "22222222-2222-4222-8222-222222222222"
TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
APPROVE = {
    "decision": "APPROVE",
    "decision_id": "val_1",
    "risk_level": "low",
    "reasons": ["ok"],
    "processing_time_ms": 5,
}
REAL_ASYNC_CLIENT = httpx.AsyncClient


class Gateway:
    """The proxy, a scripted Trustline and a scripted upstream facilitator."""

    def __init__(self) -> None:
        self.trustline: List[httpx.Request] = []
        self.upstream: List[httpx.Request] = []
        self.answers: Dict[str, Any] = {
            "session": httpx.Response(
                201, json={"session_id": SID, "expired_at": "2030-01-01T00:00:00Z"}
            ),
            "trace": httpx.Response(201, json={"trace_id": TID}),
            "evaluate": httpx.Response(200, json=APPROVE),
        }
        self.client: TestClient = None  # type: ignore[assignment]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "trustline.test":
            self.trustline.append(request)
            answer = self.answers[request.url.path.rsplit("/", 1)[-1]]
            if isinstance(answer, Exception):
                raise answer
            if callable(answer):
                return await answer()
            return answer
        assert request.url.host == "upstream.test"
        self.upstream.append(request)
        if request.url.path == "/verify":
            return httpx.Response(200, json={"isValid": True, "payer": WALLET})
        return httpx.Response(200, json={"success": True, "payer": WALLET, "transaction": "0x1"})

    def verify(self, *, tid: Optional[str] = TID, headers=AUTH, **changes: Any) -> httpx.Response:
        return self.client.post(
            "/x402/verify", json=payment_body(**changes), headers={**risk_headers(tid), **headers}
        )


def payment_body(asset: str = USDC_BASE_SEPOLIA, value: str = "1500000") -> Dict[str, Any]:
    return {
        "x402Version": 1,
        "paymentPayload": {
            "x402Version": 1,
            "scheme": "exact",
            "network": "base-sepolia",
            "payload": {
                "signature": "0x" + "1" * 130,
                "authorization": {
                    "from": WALLET,
                    "to": PAYEE,
                    "value": value,
                    "validAfter": "0",
                    "validBefore": "9999999999",
                    "nonce": "0x" + "d" * 64,
                },
            },
        },
        "paymentRequirements": {
            "scheme": "exact",
            "network": "base-sepolia",
            "maxAmountRequired": "2000000",
            "resource": "https://merchant.example/data",
            "description": "Paid data API",
            "mimeType": "application/json",
            "payTo": PAYEE,
            "maxTimeoutSeconds": 60,
            "asset": asset,
        },
    }


def risk_headers(tid: Optional[str] = TID) -> Dict[str, str]:
    return {
        "X-PAYMENT-SECURE": f"w3c.v1;tp={TRACEPARENT}",
        "X-RISK-SESSION": SID,
        **({"X-RISK-TRACE": tid} if tid else {}),
    }


def evaluate_body(**changes: Any) -> Dict[str, Any]:
    payment = payment_body()
    return {
        "sid": SID,
        "tid": TID,
        "trace_context": {"tp": TRACEPARENT},
        "payment": {
            "protocol": "exact",
            "network": "base-sepolia",
            "payload": payment["paymentPayload"]["payload"],
            "extra": {
                "paymentContext": {
                    "asset": USDC_BASE_SEPOLIA,
                    "resource": "https://merchant.example/data",
                }
            },
        },
        **changes,
    }


PUBLIC_CALLS = {
    "/risk/session": {"agent_did": "did:x", "wallet_address": WALLET},
    "/risk/trace": {"sid": SID, "agent_trace": {"task": "buy", "events": []}},
    "/risk/evaluate": evaluate_body(),
    "/x402/verify": payment_body(),
    "/x402/settle": payment_body(),
}


def set_keys(monkeypatch: pytest.MonkeyPatch, **entries: Any) -> None:
    monkeypatch.setenv("PUBLIC_API_KEYS_JSON", json.dumps(entries))


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch) -> Gateway:
    from x402_proxy import internal_router, public_auth, risk_router, router

    for name in ("PROXY_LOCAL_RISK", "TRUSTLINE_BASE_URL", "RISK_ENGINE_URL", "RISK_TIMEOUT_S"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RISK_ENGINE_COMPAT", "trustline")
    monkeypatch.setenv("TRUSTLINE_API_URL", "https://trustline.test")
    monkeypatch.setenv("TRUSTLINE_RISK_SERVICE_TOKEN", RISK_TOKEN)
    monkeypatch.setenv("RISK_INTERNAL_TOKEN", "must-not-be-sent")
    monkeypatch.setenv("PROXY_PAYMENT_AUTHORIZATION_KEY", "test-only-key-" * 3)
    monkeypatch.setenv("PROXY_UPSTREAM_VERIFY_URL", "https://upstream.test/verify")
    monkeypatch.setenv("PROXY_UPSTREAM_SETTLE_URL", "https://upstream.test/settle")
    set_keys(monkeypatch, shop={"sha256": sha256(KEY.encode()).hexdigest(), "rpm": 1000})
    monkeypatch.setattr(public_auth, "_windows", {})
    gw = Gateway()

    def client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(gw.handle)
        return REAL_ASYNC_CLIENT(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    app = FastAPI()
    for item in (risk_router, router, internal_router):
        app.include_router(item)
    gw.client = TestClient(app, raise_server_exceptions=False)
    return gw


# --- who may call -------------------------------------------------------------------------


@pytest.mark.parametrize("path", PUBLIC_CALLS)
@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong"}, {"X-API-Key": ""}])
def test_unauthenticated_calls_reach_nothing(gateway: Gateway, path: str, headers: dict) -> None:
    response = gateway.client.post(
        path, json=PUBLIC_CALLS[path], headers={**risk_headers(), **headers}
    )
    assert response.status_code == 401
    assert gateway.trustline == gateway.upstream == []


@pytest.mark.parametrize(
    "config",
    [
        "",
        "{}",
        "[]",
        "not json",
        '{"a": "plain-key"}',
        '{"a": {"sha256": "short"}}',
        '{"a": {"sha256": "' + "0" * 64 + '", "rpm": 0}}',
        '{"a": {"key": "x"}}',
    ],
)
def test_missing_or_invalid_key_configuration_closes_the_routes(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, config: str
) -> None:
    monkeypatch.setenv("PUBLIC_API_KEYS_JSON", config)
    assert gateway.verify().status_code == 503
    assert gateway.trustline == gateway.upstream == []


def test_each_key_has_its_own_rate_limit(gateway: Gateway, monkeypatch: pytest.MonkeyPatch) -> None:
    from x402_proxy import public_auth

    now = [1_000_000.0]
    monkeypatch.setattr(public_auth.time, "time", lambda: now[0])
    set_keys(
        monkeypatch,
        a={"sha256": sha256(b"key-a").hexdigest(), "rpm": 2},
        b={"sha256": sha256(b"key-b").hexdigest(), "rpm": 2},
    )

    def call(key: str) -> httpx.Response:
        return gateway.client.post(
            "/risk/evaluate", json=evaluate_body(), headers={"X-API-Key": key}
        )

    assert [call("key-a").status_code for _ in range(3)] == [200, 200, 429]
    assert int(call("key-a").headers["Retry-After"]) > 0
    assert len(gateway.trustline) == 2
    assert call("key-b").status_code == 200
    now[0] += 60
    assert call("key-a").status_code == 200


def test_own_risk_engine_stays_open_until_keys_are_configured(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RISK_ENGINE_COMPAT", "")
    monkeypatch.setenv("RISK_ENGINE_URL", "https://trustline.test")
    gateway.answers["session"] = httpx.Response(200, json={"sid": SID, "expires_at": "x"})
    call = PUBLIC_CALLS["/risk/session"]
    assert gateway.client.post("/risk/session", json=call).status_code == 401
    monkeypatch.delenv("PUBLIC_API_KEYS_JSON")
    assert gateway.client.post("/risk/session", json=call).status_code == 200


# --- field mapping ------------------------------------------------------------------------


def test_session_and_trace_mapping(gateway: Gateway) -> None:
    session = gateway.client.post(
        "/risk/session",
        json={**PUBLIC_CALLS["/risk/session"], "device": {"ua": "sdk/1"}},
        headers=AUTH,
    )
    assert session.json() == {"sid": SID, "expires_at": "2030-01-01T00:00:00Z"}
    agent_trace = {"task": "buy", "events": [{"type": "user_input", "content": "x"}]}
    trace = gateway.client.post(
        "/risk/trace",
        json={"sid": SID, "agent_trace": agent_trace, "telemetry": {"a": 1}},
        headers=AUTH,
    )
    assert trace.json() == {"tid": TID}

    sent = [(str(r.url), json.loads(r.content)) for r in gateway.trustline]
    base = "https://trustline.test/api/v1/validation/x402-risk"
    assert sent == [
        (f"{base}/session", {"wallet_address": WALLET, "device_ua": "sdk/1"}),
        (
            f"{base}/trace",
            {"session_id": SID, "agent_trace": agent_trace, "telemetry": {"a": 1}},
        ),
    ]
    assert {r.headers["Authorization"] for r in gateway.trustline} == {f"Bearer {RISK_TOKEN}"}


def test_a_trace_without_agent_trace_is_refused(gateway: Gateway) -> None:
    response = gateway.client.post("/risk/trace", json={"sid": SID}, headers=AUTH)
    assert response.status_code == 422
    assert gateway.trustline == []


def test_verify_sends_the_signed_payment_and_forwards_an_approval(gateway: Gateway) -> None:
    response = gateway.verify()
    assert response.status_code == 200, response.text
    assert response.json()["isValid"] is True
    assert response.headers["X-Risk-Decision-ID"] == "val_1"
    (request,) = gateway.trustline
    assert json.loads(request.content) == {
        "session_id": SID,
        "trace_id": TID,
        "payment": {
            "amount": "1.500000",
            "asset": USDC_BASE_SEPOLIA,
            "network": "base-sepolia",
            "payer": WALLET,
            "recipient": PAYEE,
            "resource": "https://merchant.example/data",
        },
    }
    assert len(gateway.upstream) == 1

    settled = gateway.client.post(
        "/x402/settle",
        json=payment_body(),
        headers={
            **risk_headers(),
            **AUTH,
            "X-PAYMENT-AUTHORIZATION": response.headers["X-PAYMENT-AUTHORIZATION"],
        },
    )
    assert settled.json()["success"] is True


def test_the_trace_id_may_come_from_the_trace_header(gateway: Gateway) -> None:
    ts = base64.b64encode(json.dumps({"tid": TID}).encode()).decode()
    response = gateway.verify(
        tid=None, headers={**AUTH, "X-PAYMENT-SECURE": f"w3c.v1;tp={TRACEPARENT};ts={ts}"}
    )
    assert response.status_code == 200, response.text
    assert json.loads(gateway.trustline[0].content)["trace_id"] == TID


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"tid": None}, "TRACE_CONTEXT_MISSING"),
        ({"asset": "0x" + "a" * 40}, "RISK_ASSET_UNSUPPORTED"),
    ],
)
def test_what_cannot_be_assessed_is_refused_before_trustline(
    gateway: Gateway, changes: dict, code: str
) -> None:
    response = gateway.verify(**changes)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == code
    assert gateway.trustline == gateway.upstream == []


@pytest.mark.parametrize(
    "payment",
    [
        {"protocol": "exact"},
        {**evaluate_body()["payment"], "extra": {}},
        {**evaluate_body()["payment"], "extra": {"paymentContext": "x"}},
        {**evaluate_body()["payment"], "payload": {"authorization": {"from": WALLET}}},
        {
            **evaluate_body()["payment"],
            "payload": {"authorization": {"from": WALLET, "to": PAYEE, "value": "-1"}},
        },
    ],
)
def test_evaluate_needs_the_whole_payment(gateway: Gateway, payment: dict) -> None:
    response = gateway.client.post(
        "/risk/evaluate", json=evaluate_body(payment=payment), headers=AUTH
    )
    assert response.status_code == 422
    assert gateway.trustline == []


# --- nothing but an approval lets a payment through ---------------------------------------


def _answer(**changes: Any) -> httpx.Response:
    return httpx.Response(200, json={**APPROVE, **changes})


@pytest.mark.parametrize(
    "answer,status,code",
    [
        (_answer(decision="DECLINE", risk_level="critical"), 403, "RISK_DENIED"),
        (_answer(decision="REVIEW"), 502, "RISK_ENGINE_INVALID_RESPONSE"),
        (_answer(decision="approve"), 502, "RISK_ENGINE_INVALID_RESPONSE"),
        (_answer(decision=None), 502, "RISK_ENGINE_INVALID_RESPONSE"),
        (_answer(decision=["APPROVE"]), 502, "RISK_ENGINE_INVALID_RESPONSE"),
        (_answer(decision_id=""), 502, "RISK_ENGINE_INVALID_RESPONSE"),
        (_answer(decision_id=7), 502, "RISK_ENGINE_INVALID_RESPONSE"),
        *[
            (_answer(**changes), 502, "RISK_ENGINE_INVALID_RESPONSE")
            for changes in (
                {"decision_id": "  "},
                {"decision_id": "val_1\n"},
                {"decision_id": "val_1\r\nX-Injected: 1"},
                {"decision_id": "val_é"},
                {"decision_id": "v" * 257},
                {"decision_id": None},
                {"reasons": {}},
                {"reasons": None},
                {"reasons": "ok"},
                {"reasons": [1]},
                {"risk_level": ["low"]},
                {"risk_level": None},
                {"risk_level": "unknown"},
            )
        ],
        (httpx.Response(200, text="APPROVE"), 502, "RISK_ENGINE_INVALID_RESPONSE"),
        (httpx.Response(200, json=["APPROVE"]), 502, "RISK_ENGINE_INVALID_RESPONSE"),
        (httpx.Response(302, json=APPROVE), 503, "RISK_ENGINE_UNAVAILABLE"),
        (httpx.Response(401, json={}), 503, "RISK_ENGINE_UNAVAILABLE"),
        (httpx.Response(429, json=APPROVE), 503, "RISK_ENGINE_UNAVAILABLE"),
        (httpx.Response(500, json=APPROVE), 503, "RISK_ENGINE_UNAVAILABLE"),
        (httpx.ConnectError("refused"), 503, "RISK_ENGINE_UNAVAILABLE"),
        (httpx.ReadTimeout("slow"), 504, "RISK_ENGINE_TIMEOUT"),
        (
            httpx.Response(422, json={"detail": {"code": "session_not_found"}}),
            404,
            "RISK_SESSION_NOT_FOUND",
        ),
        (
            httpx.Response(422, json={"detail": {"code": "trace_not_found"}}),
            404,
            "RISK_TRACE_NOT_FOUND",
        ),
        (
            httpx.Response(410, json={"detail": {"code": "session_expired"}}),
            410,
            "RISK_SESSION_EXPIRED",
        ),
        (
            httpx.Response(422, json={"detail": {"code": "payer_not_session_wallet"}}),
            422,
            "RISK_PAYER_MISMATCH",
        ),
        (httpx.Response(422, json={"detail": [{"msg": "x"}]}), 422, "UNSPECIFIED"),
        (httpx.Response(422, json={"detail": {"code": ["x"]}}), 422, "UNSPECIFIED"),
        (httpx.Response(404, text="no route"), 503, "RISK_ENGINE_UNAVAILABLE"),
    ],
)
def test_verify_refuses_everything_but_an_approval(
    gateway: Gateway, answer: Any, status: int, code: str
) -> None:
    gateway.answers["evaluate"] = answer
    response = gateway.verify()
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert "X-PAYMENT-AUTHORIZATION" not in response.headers
    assert gateway.upstream == []


def test_a_trickling_answer_is_cut_at_the_risk_timeout(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow() -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json=APPROVE)

    monkeypatch.setenv("RISK_TIMEOUT_S", "0.05")
    gateway.answers["evaluate"] = slow
    assert gateway.verify().status_code == 504
    assert gateway.upstream == []


def test_without_the_service_token_nothing_is_sent(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRUSTLINE_RISK_SERVICE_TOKEN")
    response = gateway.verify()
    assert response.status_code == 503
    assert gateway.trustline == gateway.upstream == []


def test_a_decline_from_evaluate_is_a_deny(gateway: Gateway) -> None:
    gateway.answers["evaluate"] = _answer(decision="DECLINE", risk_level="critical")
    body = gateway.client.post("/risk/evaluate", json=evaluate_body(), headers=AUTH).json()
    assert (body["decision"], body["risk_level"], body["decision_id"]) == ("deny", "high", "val_1")


# --- the other modes ----------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/risk/session", "/risk/trace", "/risk/evaluate"])
@pytest.mark.parametrize(
    "answer,status",
    [
        (httpx.ConnectError("refused"), 503),
        (httpx.ReadTimeout("slow"), 504),
        (httpx.Response(200, text="x", headers={"content-type": "application/json"}), 502),
        (httpx.Response(200, json={}), 502),
        (httpx.Response(302, text="moved"), 502),
    ],
)
def test_own_risk_engine_failures_are_never_a_bare_500(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, path: str, answer: Any, status: int
) -> None:
    monkeypatch.setenv("RISK_ENGINE_COMPAT", "")
    monkeypatch.setenv("RISK_ENGINE_URL", "https://trustline.test")
    gateway.answers[path.rsplit("/", 1)[-1]] = answer
    assert gateway.client.post(path, json=PUBLIC_CALLS[path], headers=AUTH).status_code == status


ENGINE_ALLOW = {"decision": "allow", "decision_id": "eng_1", "ttl_seconds": 30}


def _use_own_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISK_ENGINE_COMPAT", "")
    monkeypatch.setenv("RISK_ENGINE_URL", "https://trustline.test")


def test_own_risk_engine_sets_the_lifetime_of_its_allow(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_own_engine(monkeypatch)
    gateway.answers["evaluate"] = httpx.Response(200, json=ENGINE_ALLOW)
    response = gateway.verify()
    assert response.status_code == 200, response.text
    assert 0 < int(response.headers["X-Risk-TTL-Seconds"]) <= 30
    assert "X-PAYMENT-AUTHORIZATION" in response.headers
    assert len(gateway.upstream) == 1


@pytest.mark.parametrize(
    "answer",
    [
        {key: value for key, value in ENGINE_ALLOW.items() if key != "ttl_seconds"},
        *[{**ENGINE_ALLOW, "ttl_seconds": ttl} for ttl in (None, "30", 30.0, True)],
        *[{**ENGINE_ALLOW, "decision_id": value} for value in (" ", "a\nb", "", None, 7)],
        {**ENGINE_ALLOW, "reasons": {}},
        {**ENGINE_ALLOW, "risk_level": ["low"]},
        [ENGINE_ALLOW],
    ],
)
def test_a_malformed_allow_from_own_risk_engine_is_refused(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, answer: Any
) -> None:
    _use_own_engine(monkeypatch)
    gateway.answers["evaluate"] = httpx.Response(200, json=answer)
    response = gateway.verify()
    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "RISK_ENGINE_INVALID_RESPONSE"
    assert "X-PAYMENT-AUTHORIZATION" not in response.headers
    assert gateway.upstream == []
    direct = gateway.client.post("/risk/evaluate", json=evaluate_body(), headers=AUTH)
    assert direct.status_code == 502


def test_a_missing_risk_engine_url_is_a_503(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RISK_ENGINE_COMPAT", "")
    response = gateway.client.post(
        "/risk/session", json=PUBLIC_CALLS["/risk/session"], headers=AUTH
    )
    assert response.status_code == 503


def test_internal_facilitator_api_is_untouched(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its own bearer token, Trustline credential, URL and timeout; no public key or limit."""
    from x402_proxy import internal_facilitator

    from tests.test_internal_facilitator import _auth_headers, _client, _evaluate_payload

    _client(monkeypatch)  # sets the internal API's environment
    monkeypatch.setenv("PUBLIC_API_KEYS_JSON", "not json")
    monkeypatch.setenv("RISK_TIMEOUT_S", "0.001")
    monkeypatch.setenv("TRUSTLINE_TIMEOUT_S", "150")
    timeouts: List[Any] = []
    build: Callable[..., httpx.AsyncClient] = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        timeouts.append(kwargs.get("timeout"))
        return build(**kwargs)

    monkeypatch.setattr(internal_facilitator.httpx, "AsyncClient", client)
    payload = _evaluate_payload()
    url = "/internal/x402-secure/facilitator/evidence-session"
    assert gateway.client.post(url, json=payload, headers=AUTH).status_code == 401
    gateway.answers["evidence-session"] = httpx.Response(200, json={"sessionId": "s"})
    session = {
        "facilitator": payload["facilitator"],
        "policy": payload["extensions"]["x402Secure"]["policy"],
    }
    response = gateway.client.post(url, json=session, headers=_auth_headers())
    assert response.status_code == 200, response.text
    (request,) = gateway.trustline
    assert request.url.path == "/api/v1/validation/verifiable-intent/evidence-session"
    assert request.headers["Authorization"] == "Bearer test-scoped-trustline-token"
    assert timeouts == [150.0]
