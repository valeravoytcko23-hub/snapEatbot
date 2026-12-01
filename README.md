# SnapEat Bot

FastAPI + aiogram backend and Telegram Mini App. Install `requirements.txt` and run:

```bash
uvicorn main:app --host 0.0.0.0 --port 8000
```

See the repository-level README for environment variables, Relay setup, Neon behavior and deployment.


Payment options include Telegram Stars (`XTR`) and YooKassa bank card / SBP when configured. YooKassa credentials and receipt settings must be set in Render Environment. The backend verifies successful payments against YooKassa API, checks owner, catalog item, RUB currency and exact amount, and credits each payment once. Stars refunds are available from the admin panel; YooKassa refunds are currently handled in the YooKassa dashboard and require a separate access reconciliation. See the repository README for setup and testing steps.
