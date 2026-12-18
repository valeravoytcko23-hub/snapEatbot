# Single-service architecture

The production deployment is one FastAPI service from the repository root.

## AI routing

The SnapEat application already implements direct provider calls in `main.py`:
- Groq is the fast text route when its key is configured.
- Gemini is the primary AI route and fallback.
- ProxyAPI is retained as a bounded fallback.
- Optional free fallback providers remain configurable.

The standalone AI Relay source has been preserved in `legacy/ai_relay_proxy_render/` for traceability, but it is not imported or started by the production app. It must not be deployed as a second Render service for this architecture.

Render configuration explicitly sets:
- `AI_RELAY_PRIMARY=0` — an old Relay URL/secret cannot reactivate the external Relay route.
- `PROXYAPI_PRIORITY=0` — ProxyAPI stays in the fallback chain; this avoids parallel provider calls and unnecessary duplicate billing.

Keep the existing provider keys configured in the SnapEat service. In particular, `PROXYAPI_API_KEY` is the variable name expected by `main.py`; the legacy standalone Relay used a different variable name.

## Rollback

The original Relay implementation and tests are retained in the legacy folder. Do not delete the suspended Render Relay service until the new single-service app has passed health, webhook, AI text, AI image, and billing smoke tests.

## Render Free capacity

Render grants 750 free instance hours per workspace per calendar month. One service running continuously for 31 days uses 744 hours, leaving only 6 hours of headroom; for 30 days it uses 720 hours. A spun-down Free web service does not consume instance hours, but it sleeps after 15 minutes without inbound traffic and typically takes about one minute to wake. This is enough for one service's compute allowance, but not an uptime guarantee. Bandwidth and build-pipeline limits are separate and must also be monitored.
