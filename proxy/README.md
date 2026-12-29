# X-402 Proxy Server

This directory contains proxy source. For your own instance follow the [self-hosting guide](../docs/DEVELOPMENT.md). Hosted service releases use a separate, private deployment configuration.

A FastAPI-based proxy that validates AP2 (Agent Payments Protocol) evidence and forwards payments to upstream x402 facilitators.

**Note:** This is an internal service package, not published to PyPI. For the client SDK, see `packages/x402-secure`.

## Features

- ✅ **AP2 Policy Enforcement** - Validates X-AP2-EVIDENCE header against merchant policy
- ✅ **Risk gating** - evaluates every payment against the risk engine (`/risk/evaluate`) before forwarding
- ✅ **Cryptographic Validation** - Payment hash binding, origin binding, TTL checks
- ✅ **EIP-712 Signatures** - Optional payer signature verification
- ✅ **Clean x402 Forwarding** - Strips custom fields before forwarding to upstream
- ✅ **Flexible Upstream** - Works with any x402 v1 facilitator, or the bundled stub

## Installation

```bash
# Install from source (internal use)
cd proxy
pip install -e .
```

## Quick Start

### Basic Usage

```python
from fastapi import FastAPI
from x402_proxy import risk_router, router

app = FastAPI()

# Mount the proxy and risk routers. /x402/verify calls /risk/evaluate in-app
# when PROXY_LOCAL_RISK=1, so local mode needs risk_router mounted.
app.include_router(router)
app.include_router(risk_router)

# Now your app exposes:
# - POST /x402/verify
# - POST /x402/settle
# - POST /risk/session, /risk/trace, /risk/evaluate
```

`run_facilitator_proxy.py` at the repo root builds the full app, including the internal facilitator router.

### Configuration

Configure via environment variables:

```bash
# Upstream facilitator endpoints
export PROXY_UPSTREAM_VERIFY_URL=https://x402.org/facilitator/verify
export PROXY_UPSTREAM_SETTLE_URL=https://x402.org/facilitator/settle

# Your own risk engine; for Trustline see "Risk Engine Integration"
export RISK_ENGINE_URL=<risk engine base URL>
# Or, for development only: in-memory risk sessions and traces in this process
# export PROXY_LOCAL_RISK=1

# Timeout for upstream requests
export PROXY_TIMEOUT_S=15
# Optional: extend network→chainId mapping used for EIP-712 verification
# Either JSON or comma-separated pairs
export PROXY_NETWORK_CHAIN_MAP='base:8453,base-sepolia:84532,optimism:10'
# Optional: enable risk evaluation during settlement (default: disabled)
export PROXY_SETTLE_RISK_ENABLED=false
export PROXY_PAYMENT_AUTHORIZATION_KEY="$(openssl rand -hex 32)"
```

Or via dependency injection:

```python
from x402_proxy import ProxyRuntimeConfig, get_proxy_cfg

def custom_proxy_cfg() -> ProxyRuntimeConfig:
    return ProxyRuntimeConfig(
        upstream_verify_url="https://your-facilitator.com/verify",
        upstream_settle_url="https://your-facilitator.com/settle",
        timeout_s=30.0
    )

app.dependency_overrides[get_proxy_cfg] = custom_proxy_cfg
```

## Architecture

### Flow Diagram

```
Buyer (X-PAYMENT + X-AP2-EVIDENCE)
  ↓
Seller
  ↓
Facilitator Proxy (/x402/verify)
  ├─ 1. Validate AP2 policy (from PaymentRequirements.extra.ap2)
  ├─ 2. Parse X-AP2-EVIDENCE (paymentHash, resource, originHash, etc.)
  ├─ 3. Verify congruence (resource, network, asset, payTo)
  ├─ 4. Verify TTL (notBefore, notAfter)
  ├─ 5. Verify origin binding (originHash)
  ├─ 6. Verify payment hash binding (paymentHash)
  ├─ 7. Evaluate risk (POST /risk/evaluate; deny/review → 403)
  ├─ 8. Optional VI assessment
  ├─ 9. Forward x402 v1 request (extra reduced to name/version)
  └─ 10. On success return X-PAYMENT-AUTHORIZATION (required on /x402/settle)
       ↓
Upstream x402 Facilitator (CDP, local, etc.)
  └─ Validates standard x402 payment and returns result
```

### X-AP2-EVIDENCE Structure

Header value: base64 of this JSON (or the `evd.v1;mr=...` mandate reference form).

```json
{
  "v": 1,
  "paymentHash": "0x...",
  "resource": "https://...",
  "originHash": "0x...",
  "network": "base-sepolia",
  "asset": "0x...",
  "payTo": "0x...",
  "intent_uid": "0x...",
  "cart_uid": "0x...",
  "payment_uid": "0x...",
  "trace_uid": "0x...",
  "notBefore": 1234567890,
  "notAfter": 1234567999,
  "sig": "0x...",
  "kid": "eoa:0x..."
}
```

## Risk Engine Integration

`/x402/verify` forwards a payment upstream only after an explicit `allow` (and `/x402/settle` asks again when `PROXY_SETTLE_RISK_ENABLED` is set). An error, a timeout or an answer the proxy does not know never counts as one.

| Mode | Setting |
|---|---|
| Local, in memory, development only | `PROXY_LOCAL_RISK=1` |
| Trustline | `RISK_ENGINE_COMPAT=trustline`, `TRUSTLINE_API_URL`, `TRUSTLINE_RISK_SERVICE_TOKEN`, `PUBLIC_API_KEYS_JSON` |
| Your own engine | `RISK_ENGINE_URL`, optional `RISK_INTERNAL_TOKEN` (Bearer) |

**Your own engine** serves the same contract as this proxy: `POST /risk/session`, `/risk/trace` and `/risk/evaluate`; the last must return `decision`, `decision_id` (1 to 256 printable ASCII characters, no spaces) and `ttl_seconds` (an integer). An answer without a valid value for each is a 502 and the payment is not forwarded.

**Trustline** is called at `/api/v1/validation/x402-risk/*` with `TRUSTLINE_RISK_SERVICE_TOKEN`; no other token is used for it.

- `/risk/session`: `wallet_address` identifies the agent. `agent_did`, `app_id` and `agent_endpoint` are accepted and not forwarded.
- `/risk/trace`: `agent_trace` is required (422 without it).
- Evaluation: payer, recipient and amount come from the signed EIP-3009 authorization, the asset and resource from the payment requirements. `APPROVE` becomes `allow`, `DECLINE` becomes `deny`. The payer must be the session's wallet.
- The payment must carry a `tid` (`X-RISK-TRACE`, or `ts` in `X-PAYMENT-SECURE`); otherwise 422 `TRACE_CONTEXT_MISSING`.
- Only USDC on the networks the `x402` package lists can be valued; another asset is 422 `RISK_ASSET_UNSUPPORTED`.

| Risk engine outcome | Status | `error.code` on `/x402/*` |
|---|---|---|
| deny / review | 403 | `RISK_DENIED` / `RISK_REVIEW` |
| session or trace unknown | 404 | `RISK_SESSION_NOT_FOUND` / `RISK_TRACE_NOT_FOUND` |
| session expired | 410 | `RISK_SESSION_EXPIRED` |
| payer is not the session's wallet | 422 | `RISK_PAYER_MISMATCH` |
| malformed or unknown answer | 502 | `RISK_ENGINE_INVALID_RESPONSE` |
| unreachable, 5xx, or it refused this deployment's token or rate | 503 | `RISK_ENGINE_UNAVAILABLE` |
| no answer within `RISK_TIMEOUT_S` | 504 | `RISK_ENGINE_TIMEOUT` |

## Public API Keys

`PUBLIC_API_KEYS_JSON` lists who may call `POST /risk/*`, `/x402/verify` and `/x402/settle`:

```bash
KEY="$(openssl rand -hex 32)"           # give this to the caller, once
printf %s "$KEY" | shasum -a 256         # configure only the hash
export PUBLIC_API_KEYS_JSON='{"my-app":{"sha256":"<64 lowercase hex>","rpm":60}}'
```

Callers send the key as `X-API-Key`. A missing or unknown key is 401; more than `rpm` requests in a minute is 429 with `Retry-After`. Both happen before anything is forwarded. These answers have FastAPI's `{"detail": ...}` body. The limit is counted per key in each worker process, so the effective limit is `rpm` times the number of processes.

Keys are mandatory with `RISK_ENGINE_COMPAT=trustline` (503 without them), optional with your own engine, and ignored in local mode. The internal facilitator API has its own tokens and is not affected.

## Environment Variables

- `PROXY_UPSTREAM_VERIFY_URL` / `PROXY_UPSTREAM_SETTLE_URL`: Upstream x402 facilitator URLs.
- `RISK_ENGINE_COMPAT`: `trustline` to use Trustline; unset for your own engine.
- `TRUSTLINE_API_URL`: Trustline base URL, shared with the internal facilitator API.
- `TRUSTLINE_RISK_SERVICE_TOKEN`: Bearer token for Trustline's x402 risk API.
- `PUBLIC_API_KEYS_JSON`: see "Public API Keys".
- `RISK_ENGINE_URL`: Base URL of your own risk engine. Required when neither local mode nor Trustline is used.
- `RISK_TIMEOUT_S`: Limit in seconds for one Trustline call and for forwarded `/risk/*` calls (default 10).
- `PROXY_LOCAL_RISK`: `1` keeps risk sessions and traces in memory in this process instead of calling a risk engine. For development only; it is per process, so do not combine it with multiple workers.
- `PROXY_LOCAL_RISK_TTL`: Lifetime in seconds of local-mode sessions and traces (default 900).
- `RISK_INTERNAL_TOKEN`: Bearer token sent to your own risk engine.
- `X402_SECURE_VI_RECEIPT_STORE`, `X402_SECURE_VI_RECEIPT_REDIS_URL`, `X402_SECURE_VI_RECEIPT_REDIS_TIMEOUT_SECONDS`, `X402_SECURE_VI_RECEIPT_TTL_SECONDS`: VI receipt store (see `env.example`).
- `PROXY_TIMEOUT_S`: Timeout for upstream calls.
- `PROXY_NETWORK_CHAIN_MAP`: JSON or `k:v` pairs extending network→chainId mapping for EIP-712 verification.
- Set `PROXY_PAYMENT_AUTHORIZATION_KEY` to a random secret of at least 32 bytes shared by all replicas serving the same upstream pair. Pass the verify response's `X-PAYMENT-AUTHORIZATION` on settle. The authorization expires with the risk and VI decisions and binds the payment, requirements, policy, evidence, and upstream pair.
- `PROXY_SETTLE_RISK_ENABLED=true` adds a second risk evaluation before forwarding to settle.
- `PROXY_PUBLIC_MERCHANT_POLICY_JSON` defines the deployment's AP2 and VI requirements, for example `{"ap2":{"requirePaymentMandate":true},"vi":{"requireVerifiedIntent":true}}`. Request policies can tighten the deployment policy. Use separate gateway deployments when merchants need different baseline policies. The default blocks review. A deployment may explicitly allow Trustline VI review through its server-side `vi.reviewMode`.
- Mandatory AP2 expects signed, payment-bound AP2 evidence in `ap2EvidenceHeader` or `X-AP2-EVIDENCE`, with a signed expiry. The `evd.v1` header carries an optional mandate reference and can accompany the signed body envelope. Set `allowAp2MandateReference: true` in the deployment policy only where a VI mandate reference is sufficient. AP2 mandate requirements still require the signed envelope.
- The public upstream adapter uses the x402 v1 `/verify` and `/settle` contract. It sends equivalent `paymentPayload` and `paymentHeader` representations and forwards the EIP-3009 `name` and `version` metadata from the quote. Verify the configured pair against this contract per deployment.

## Testing

From the repo root:

```bash
uv run pytest
```

## License

Apache-2.0


## Internal facilitator service scopes

For one facilitator on a dedicated deployment, configure `X402_SECURE_INTERNAL_TOKEN` and
`X402_SECURE_INTERNAL_TRUSTLINE_TOKEN`. Set
`X402_SECURE_INTERNAL_ORGANIZATION`, `X402_SECURE_INTERNAL_ENVIRONMENT`,
`X402_SECURE_INTERNAL_POLICY` and `X402_SECURE_INTERNAL_POLICY_VERSION` to the values the
facilitator supplies. An unset scope field accepts requests that omit that selector.
The default actions are `evaluate,evidence_session,evidence_upload,receipt_write`.
Explicitly grant `receipt_lookup` with `X402_SECURE_INTERNAL_ACTIONS` if this service reads receipts.

For multiple services or tenants, set `X402_SECURE_INTERNAL_SERVICES_JSON` to an object
keyed by service name. Give each service a distinct inbound `token`, its own fixed
`organization`, `environment`, `policy`, optional `policy_version`, and an explicit `actions` array.
Set `trustline_token` to the downstream credential for those selectors for every service
that calls Trustline. A service with only `receipt_lookup` uses the shared receipt store.
A reader and writer can share receipts by using the same organization, environment,
policy and policy version. Existing unscoped receipt keys expire under the prior TTL.
Remove legacy organization/policy credential maps when switching over. A deployment
uses a fixed downstream credential for each authenticated scope.

For XRPL evaluate calls, send validated `payment.amount`, `payment.asset` and
`payment.amountUnit`. Native amounts use `xrp` or integer `drops`. Issued amounts use
`issued` and include `payment.issuer`. Roll out the facilitator amount-unit contract with the proxy.
