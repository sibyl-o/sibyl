# Polymarket Setup Guide

Production deployment guide for Polymarket integration with Sibyl.

## Prerequisites

- Sibyl installed with crypto domain (`uv pip install -e '.[crypto]'`)
- Kalshi credentials already configured (for cross-exchange comparison)

## 1. Create Polymarket Account

1. Visit [polymarket.com](https://polymarket.com) and sign up
2. Connect a Polygon wallet (MetaMask, Coinbase Wallet, etc.)
3. Fund with USDC on Polygon network

## 2. Generate API Credentials

1. Go to **Settings** → **API Access** on Polymarket
2. Generate a new API key pair
3. Note down all 4 values:
   - **API Key** — your public key identifier
   - **API Secret** — base64url-encoded HMAC secret
   - **Passphrase** — set during key creation
   - **Wallet Address** — your 0x Polygon address

## 3. Set Environment Variables

Add to your `.env` file or `/etc/sibyl/env`:

```bash
POLYMARKET_API_KEY=your-api-key
POLYMARKET_API_SECRET=your-api-secret
POLYMARKET_PASSPHRASE=your-passphrase
POLYMARKET_ADDRESS=0xYourPolygonAddress
```

**Note:** The address must be a valid Ethereum/Polygon address (0x prefix, 42 characters).

## 4. Test with `sibyl compare` (No Poly Creds Needed)

The compare command uses the public Gamma API — no Polymarket credentials required:

```bash
# Cross-exchange price comparison (requires only Kalshi creds)
uv run sibyl compare
uv run sibyl compare --asset BTC
uv run sibyl compare --min-diff 3 -o results.json
```

## 5. Paper Trading

```bash
# Paper trading on Polymarket exchange
uv run sibyl run --exchange polymarket --domain crypto --paper
```

## 6. Production Deployment

### Config (`/etc/sibyl/config.toml`)

```toml
[exchange.polymarket]
api_key = "${POLYMARKET_API_KEY}"
api_secret = "${POLYMARKET_API_SECRET}"
passphrase = "${POLYMARKET_PASSPHRASE}"
address = "${POLYMARKET_ADDRESS}"

[domains.crypto]
enabled = true
model_dir = "/opt/sibyl/shared/models/crypto_v6"
```

### Secrets (`/etc/sibyl/env`)

```bash
POLYMARKET_API_KEY=...
POLYMARKET_API_SECRET=...
POLYMARKET_PASSPHRASE=...
POLYMARKET_ADDRESS=0x...
```

### Systemd

The existing `sibyl-trader.service` works with Polymarket — just update the config:

```bash
# Edit config to set exchange = polymarket
sudo systemctl restart sibyl-trader
```

## Troubleshooting

### "Polymarket auth failed"
- Verify all 4 environment variables are set
- Check address format: must start with `0x` and be 42 characters
- Ensure API key has trading permissions

### "No matched contracts"
- Polymarket crypto markets may not always be available
- Check with `sibyl compare` to see what's live on both exchanges
- Gamma API results are cached for 15 minutes

### Rate Limits
- Gamma API (public): ~100 requests/minute
- CLOB API (authenticated): ~10 orders/second
- The scanner respects these limits automatically
