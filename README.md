# SnapEat Bot

FastAPI + aiogram backend and Telegram Mini App. Install `requirements.txt` and run:

```bash
uvicorn main:app --host 0.0.0.0 --port 8000
```

See the repository-level README for environment variables, Relay setup, Neon behavior and deployment.


Digital services in the Telegram Mini App are sold only through Telegram Stars (`XTR`). The admin panel can refund a real Stars payment; the backend calls Telegram `refundStarPayment` and then adjusts remaining entitlements. See the repository README for payment flow, refund behavior, and post-deploy test steps.
