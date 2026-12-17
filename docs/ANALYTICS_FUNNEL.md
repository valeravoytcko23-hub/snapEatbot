# SnapEat activation funnel and retention queries

The application already creates `conversion_events` and `user_attribution` in `init_db()` (see `main.py`). This feature reuses those tables; no new production table or destructive migration is required.

Canonical event names added:
- `bot_start` — every /start, with source `direct`, `referral`, or the Telegram start payload (for example `tt_protein`).
- `onboarding_complete`
- `first_meal_attempt` — AI, barcode, manual, or meal-plan attempt.
- `first_meal_success` — first successfully persisted diary entry.
- `ai_error`
- `ai_slow` — successful AI requests taking at least 4 seconds (duration in `item_id`)
- `paywall_view`
- `payment_click`
- `payment_success`
- `payment_failed`

Legacy names remain accepted and are included in the queries for backward compatibility.

## Funnel (last 30 days)

```sql
SELECT
  COUNT(DISTINCT uid) FILTER (WHERE event_name = 'bot_start') AS bot_start,
  COUNT(DISTINCT uid) FILTER (WHERE event_name = 'app_open') AS app_open,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('onboarding_complete','profile_completed')) AS onboarding_complete,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('first_meal_attempt','ai_started')) AS first_meal_attempt,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('first_meal_success','first_food_log')) AS first_meal_success,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('ai_error','ai_failed','ai_slow')) AS ai_error,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('paywall_view','paywall_impression')) AS paywall_view,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('payment_click','tariff_click','checkout_started')) AS payment_click,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('payment_success','payment_succeeded')) AS payment_success,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('payment_failed','payment_canceled')) AS payment_failed
FROM conversion_events
WHERE created_at >= EXTRACT(EPOCH FROM NOW())::bigint - 30 * 86400;
```

## TikTok / acquisition sources

```sql
SELECT first_touch AS source, COUNT(*) AS users
FROM user_attribution
WHERE first_seen_at >= EXTRACT(EPOCH FROM NOW())::bigint - 30 * 86400
GROUP BY first_touch
ORDER BY users DESC;
```

Use deep links such as `https://t.me/<bot_username>?start=tt_protein`. Keep source labels short, lowercase, and stable.

## D1 / D3 / D7 retention

Cohort = first recorded Mini App `app_open`. A return is another `app_open` in the day windows:
- D1: 24–48 hours
- D3: 72–96 hours
- D7: 7–8 days

Only users whose entire return window has elapsed are included in the denominator.

```sql
WITH first_open AS (
  SELECT uid, MIN(created_at)::bigint AS first_open_at
  FROM conversion_events
  WHERE event_name = 'app_open'
  GROUP BY uid
),
activity AS (
  SELECT
    f.uid,
    f.first_open_at,
    BOOL_OR(e.created_at >= f.first_open_at + 86400
        AND e.created_at < f.first_open_at + 172800) AS d1,
    BOOL_OR(e.created_at >= f.first_open_at + 259200
        AND e.created_at < f.first_open_at + 345600) AS d3,
    BOOL_OR(e.created_at >= f.first_open_at + 604800
        AND e.created_at < f.first_open_at + 691200) AS d7
  FROM first_open f
  LEFT JOIN conversion_events e
    ON e.uid = f.uid AND e.event_name = 'app_open'
  GROUP BY f.uid, f.first_open_at
)
SELECT
  COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 172800) AS d1_eligible,
  COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 172800 AND d1) AS d1_users,
  ROUND(100.0 * COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 172800 AND d1)
    / NULLIF(COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 172800), 0), 1) AS d1_pct,
  COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 345600) AS d3_eligible,
  COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 345600 AND d3) AS d3_users,
  ROUND(100.0 * COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 345600 AND d3)
    / NULLIF(COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 345600), 0), 1) AS d3_pct,
  COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 691200) AS d7_eligible,
  COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 691200 AND d7) AS d7_users,
  ROUND(100.0 * COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 691200 AND d7)
    / NULLIF(COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 691200), 0), 1) AS d7_pct
FROM activity;
```

## AI errors by input type

```sql
SELECT source, COUNT(*) AS events, COUNT(DISTINCT uid) AS users
FROM conversion_events
WHERE event_name IN ('ai_error','ai_failed')
  AND created_at >= EXTRACT(EPOCH FROM NOW())::bigint - 30 * 86400
GROUP BY source
ORDER BY events DESC;
```

## Payment conversion by provider / method

```sql
SELECT source AS provider_or_method,
       COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('payment_click','tariff_click','checkout_started')) AS clickers,
       COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('payment_success','payment_succeeded')) AS buyers,
       COUNT(*) FILTER (WHERE event_name IN ('payment_failed','payment_canceled')) AS failed_or_canceled
FROM conversion_events
WHERE created_at >= EXTRACT(EPOCH FROM NOW())::bigint - 90 * 86400
GROUP BY source
ORDER BY clickers DESC;
```

## Admin command

`/stats` is restricted to `ADMIN_IDS` and reports the 30-day funnel, source attribution, D1/D3/D7 and payment totals. It reads the same event tables as the admin API.
