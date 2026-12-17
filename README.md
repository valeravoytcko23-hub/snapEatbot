# SnapEat Bot

FastAPI + aiogram backend and Telegram Mini App. Install `requirements.txt` and run:

```bash
uvicorn main:app --host 0.0.0.0 --port 8000
```

See the repository README for environment variables, Relay setup, Neon behavior and deployment.

Payment options include Telegram Stars (`XTR`) and YooKassa bank card / SBP when configured. YooKassa credentials and receipt settings must be set in Render Environment. The backend verifies successful payments against YooKassa API, checks owner, catalog item, RUB currency and exact amount, and credits each payment once. Stars refunds are available from the admin panel; Full YooKassa refunds are reconciled from the `refund.succeeded` webhook event and revoke the remaining purchased entitlement. Configure both `payment.succeeded` and `refund.succeeded` events in the YooKassa webhook settings. Partial refunds are flagged for manual reconciliation; they do not automatically revoke the full entitlement.

## Current prices

- SnapEat Pro, 30 days: 150 Stars / 300 RUB
- Package 30 requests: 115 Stars / 229 RUB
- Package 10 requests: 50 Stars / 99 RUB
- One AI meal plan: 35 Stars / 69 RUB

See `CHANGELOG_PAYMENT_FIXES.md` for deployment/test checklist.


## Low-cost AI reliability and food catalogue

- When `AI_RELAY_URL` and `RELAY_SECRET` are configured, SnapEat routes AI requests through AI Relay first by default. Legacy `PROXYAPI_PRIORITY` no longer overrides a configured Relay; ProxyAPI and free providers remain fallbacks.
- Relay calls are signed with HMAC-SHA256 over the exact request body, timestamp and one-time nonce. The Relay now requires signatures by default (`RELAY_REQUIRE_SIGNATURE=1`); set this explicitly in Render if you want the policy to be visible in the service configuration. Do not set it to `0` in production. The legacy fallback client also signs requests.
- Barcode lookups use the persistent `food_products` PostgreSQL table before calling Open Food Facts. The product table is created idempotently by `init_db()`.
- `GET /api/products/search?q=...` returns the current user's previously logged foods and their average per-100g nutrition values without calling AI.
- Product nutrition from external sources is marked with its source and warning; the catalogue does not silently treat uncertain AI estimates as verified facts.

The Relay and bot can still sleep on Render Free. This configuration reduces unnecessary model calls and provides fallback routes, but it does not guarantee always-on availability or 200 simultaneous AI generations on free compute.


## AI cost envelope

- All food-analysis requests use the SnapEat AI Relay backed by ProxyAPI.
- The approved default model is `qwen/qwen3.5-flash-02-23` for both text and images.
- The Relay allowlist prevents admin settings from silently selecting a more expensive model.
- Pro allowance remains 100 weighted credits per 30-day period and 10 credits per day.
- Per-Pro spend is capped at USD 0.42 and the free-tier spend is capped at USD 0.0015 per user and Pro spend at USD 0.42 per user; the global monthly AI spend is capped at USD 2.25 (approximately RUB 188 at the 17 Dec 2026 CBR rate). This leaves about USD 0.15 for up to 100 free users at their per-user cap, plus a small reserve. The remaining balance is a safety reserve, not a usage guarantee.
- Cost estimates use conservative rates of USD 0.20/M input tokens and USD 0.45/M output tokens. If ProxyAPI pricing changes, update these rates and the budget together.
