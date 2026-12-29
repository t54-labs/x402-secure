# x402-secure

Open-source x402 client SDKs for buyers and sellers that integrate with a unified gateway for risk session/trace and a seller proxy for verify/settle.

- Buyer SDK: create risk session/trace via `AGENT_GATEWAY_URL`, build `X-PAYMENT-SECURE` from OpenTelemetry context.
- Seller SDK: call proxy `/x402/verify` and `/x402/settle` with a simple `verify_then_settle(...)` wrapper.

Fail-fast principles:
- Buyer and risk calls raise `httpx.HTTPStatusError` on non-2xx. `SellerClient` raises `PaymentVerificationError`, `SettlementDeclined` or `SettlementUnknown`.
- Invalid or missing `traceparent` context raises.
- Header size limit enforced (`X-PAYMENT-SECURE` ≤ 4096 bytes).

## Install

```
pip install x402-secure                    # seller (SellerClient)
pip install "x402-secure[signing,otel]"    # buyer (signing + trace headers)
```

## Quickstart

```python
import os, asyncio
from x402_secure_client import BuyerConfig, BuyerClient, setup_otel_from_env

async def main():
    # Required: X-PAYMENT-SECURE is built from an active OpenTelemetry span
    setup_otel_from_env()
    buyer = BuyerClient(BuyerConfig(
        seller_base_url=os.getenv("SELLER_BASE_URL", "http://localhost:8010"),
        agent_gateway_url=os.getenv("AGENT_GATEWAY_URL", "http://localhost:8000"),
        agent_gateway_api_key=os.getenv("AGENT_GATEWAY_API_KEY"),  # required by the hosted gateway
        network=os.getenv("NETWORK", "base-sepolia"),
        buyer_private_key=os.getenv("BUYER_PRIVATE_KEY"),
        expected_pay_to=os.environ["BUYER_EXPECTED_PAY_TO"],
        expected_asset=os.environ["BUYER_EXPECTED_ASSET"],
        max_amount_atomic=int(os.environ["BUYER_MAX_AMOUNT_ATOMIC"]),
    ))

    # Create risk session + trace (single client!)
    # agent_did: currently wallet address, future: EIP-8004 DID (did:eip8004:chain:contract:tokenId)
    sid = (await buyer.create_risk_session(app_id=None, device={"ua": "oss-example"}))['sid']
    tid = await buyer.store_agent_trace(
        sid=sid,
        task="Buy BTC price",
        params={"symbol": "BTC/USD"},
        environment={"network": os.getenv("NETWORK", "base-sepolia")},
    )

    # Execute payment with trace ID
    res = await buyer.execute_paid_request(
        endpoint="/api/market-data",
        task="Buy BTC price",
        params={"symbol": "BTC/USD"},
        sid=sid,
        tid=tid,
    )
    print(res)

asyncio.run(main())
```

See `examples/` for runnable scripts.

## License

Apache-2.0
