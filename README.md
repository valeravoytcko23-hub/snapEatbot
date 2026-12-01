# SnapEat Bot

FastAPI + aiogram backend and Telegram Mini App. Install `requirements.txt` and run:

```bash
uvicorn main:app --host 0.0.0.0 --port 8000
```

See the repository README for environment variables, Relay setup, Neon behavior and deployment.

Payment options include Telegram Stars (`XTR`) and YooKassa bank card / SBP when configured. YooKassa credentials and receipt settings must be set in Render Environment. The backend verifies successful payments against YooKassa API, checks owner, catalog item, RUB currency and exact amount, and credits each payment once. Stars refunds are available from the admin panel; YooKassa refunds are currently handled in the YooKassa dashboard and require a separate access reconciliation.

## Current prices

- SnapEat Pro, 30 days: 150 Stars / 299 RUB
- Package 30 requests: 115 Stars / 229 RUB
- Package 10 requests: 50 Stars / 99 RUB
- One AI meal plan: 35 Stars / 69 RUB

See `CHANGELOG_PAYMENT_FIXES.md` for deployment/test checklist.
