# x402-secure Examples

Examples demonstrating the x402-secure SDK for AI agent payments with AP2 verification.

## Quick Setup

1. **Create virtual environment:**
   ```bash
   cd packages/x402-secure/examples
   python3 -m venv .venv
   source .venv/bin/activate
   ```

2. **Install from PyPI:**
   ```bash
   pip install "x402-secure[examples]"

   # For agent examples (buyer_agent_openai.py), also install:
   pip install "x402-secure[agent]"
   # Or alternatively: pip install openai
   ```

3. **Configure environment:**
   ```bash
   cp ../../../env.example .env   # the repo root env.example
   # Edit .env and add:
   # - BUYER_PRIVATE_KEY (required)
   # - BUYER_EXPECTED_PAY_TO, BUYER_EXPECTED_ASSET, BUYER_MAX_AMOUNT_ATOMIC (required)
   # - OPENAI_API_KEY (required for agent example)
   #
   # ⚠️ IMPORTANT: Never commit .env to version control - it contains secrets!
   ```

## Environment Variables

### Required
- `BUYER_PRIVATE_KEY` - Your wallet private key for signing payments
- `OPENAI_API_KEY` - OpenAI API key (for agent examples)
- `BUYER_EXPECTED_PAY_TO` - seller payTo address the buyer will accept (must equal the seller's `MERCHANT_PAYTO`)
- `BUYER_EXPECTED_ASSET` - token contract the buyer will pay with (must equal the seller's `USDC_ADDRESS`)
- `BUYER_MAX_AMOUNT_ATOMIC` - per-payment limit in atomic units (the demo seller charges 100000)

### Optional (with defaults)
- `AGENT_GATEWAY_URL` - Agent gateway base URL (default: http://localhost:8000)
  - Used by buyers for `/risk/*` endpoints and sellers for `/x402/*` proxy endpoints
- `AGENT_GATEWAY_API_KEY` - The gateway's `X-API-Key` (default: none; the hosted gateway needs one, a local gateway does not)
- `SELLER_BASE_URL` - Seller API URL (default: http://localhost:8010)
- `NETWORK` - Blockchain network (default: base-sepolia)
- `OPENAI_MODEL` - AI model (default: gpt-5-mini)
- `MERCHANT_PAYTO` - Merchant wallet address used by `seller_integration.py` (default: placeholder `0x0987654321098765432109876543210987654321`)
- `USDC_ADDRESS` - Token the seller quotes (default: Base Sepolia USDC `0x036CbD53842c5426634e7929541eC2318f3dCF7e`)
- `OTEL_EXPORTER_OTLP_ENDPOINT` - OpenTelemetry endpoint (optional, for trace export)
- `OTEL_SERVICE_NAME` - Service name for traces (default: x402-buyer)
- `AGENT_ORIGIN` - Agent origin for session context (agent example only)
- `CLIENT_IP` - Client IP for session context hashing (agent example only)

## Complete Flow Demo

To run a complete end-to-end demo:

### 1. Start Facilitator Proxy (Terminal 1)
```bash
cd /path/to/repo/root
export PROXY_LOCAL_RISK=1
export PROXY_PAYMENT_AUTHORIZATION_KEY="$(openssl rand -hex 32)"
export PROXY_UPSTREAM_VERIFY_URL=http://localhost:9000/verify   # upstream_stub, or the x402.org facilitator
export PROXY_UPSTREAM_SETTLE_URL=http://localhost:9000/settle
uv run run_facilitator_proxy.py
# Runs on http://localhost:8000
```

To use the stub, start it first (see [Upstream Stub](#1-upstream-stub-mock-facilitator)). Without `PROXY_PAYMENT_AUTHORIZATION_KEY` (at least 32 bytes), `/x402/verify` and `/x402/settle` return 503.

### 2. Start Seller (Terminal 2)
```bash
cd packages/x402-secure/examples
source .venv/bin/activate
python -m uvicorn seller_integration:app --host 0.0.0.0 --port 8010
```

### 3. Run Buyer (Terminal 3)
```bash
cd packages/x402-secure/examples
source .venv/bin/activate

# Basic buyer
python buyer_basic.py

# Or AI agent buyer
python buyer_agent_openai.py
```

## Examples

### 1. Upstream Stub (Mock Facilitator)
Mock upstream facilitator for testing.

**Run:**
```bash
python -m uvicorn upstream_stub:app --port 9000
```

**To use with the proxy:**
Before starting the facilitator proxy, set these environment variables to point to the stub:
```bash
export PROXY_UPSTREAM_VERIFY_URL=http://localhost:9000/verify
export PROXY_UPSTREAM_SETTLE_URL=http://localhost:9000/settle
```

### 2. Seller Integration
Seller implementation example for x402 protocol.

**Run:**
```bash
python -m uvicorn seller_integration:app --host 0.0.0.0 --port 8010
```

**Test endpoint:**
```bash
curl http://localhost:8010/api/market-data?symbol=BTC/USD
# Returns 402 Payment Required (expected without payment headers)
```

### 3. Basic Buyer
Simple buyer client example.

**Run:**
```bash
python buyer_basic.py
```

### 4. OpenAI Agent Buyer
Advanced buyer with OpenAI agent integration, multi-turn conversation, and full trace collection.

**Run:**
```bash
python buyer_agent_openai.py
```

## Troubleshooting

### Port 8000 already in use
```bash
lsof -i :8000
kill <PID>
```

### Seller gets 404 on /x402/verify
Ensure `AGENT_GATEWAY_URL` points to the facilitator proxy (port **8000**), not the seller port:
```bash
AGENT_GATEWAY_URL=http://localhost:8000
```
The `SellerClient` automatically appends `/x402` to the gateway URL.

### ModuleNotFoundError
Install with examples support:
```bash
pip install "x402-secure[examples]"
```

### Missing environment variables
Make sure you have `.env` file with required variables:
```bash
cp ../../../env.example .env
# Add BUYER_PRIVATE_KEY, BUYER_EXPECTED_PAY_TO, BUYER_EXPECTED_ASSET,
# BUYER_MAX_AMOUNT_ATOMIC and OPENAI_API_KEY
```

## See Also
- [Buyer Integration Guide](../../../docs/BUYER_INTEGRATION.md)
- [Seller Integration Guide](../../../docs/SELLER_INTEGRATION.md)
- [Quickstart](../../../docs/QUICKSTART.md)
