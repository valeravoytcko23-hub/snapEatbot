-- SnapEat funnel and retention diagnostics.
-- All timestamps in conversion_events and user_attribution are Unix seconds.

-- 1) Funnel: unique users by step, last 30 days.
SELECT
  COUNT(DISTINCT uid) FILTER (WHERE event_name='bot_start') AS bot_start,
  COUNT(DISTINCT uid) FILTER (WHERE event_name='app_open') AS app_open,
  COUNT(DISTINCT uid) FILTER (WHERE event_name='app_load_success') AS app_load_success,
  COUNT(DISTINCT uid) FILTER (WHERE event_name='app_load_error') AS app_load_error,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('onboarding_complete','profile_completed')) AS onboarding_complete,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('first_meal_attempt','ai_started')) AS first_meal_attempt,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('first_meal_success','first_food_log')) AS first_meal_success,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('paywall_view','paywall_impression')) AS paywall_view,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('payment_click','tariff_click','checkout_started')) AS payment_click,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('payment_success','payment_succeeded')) AS payment_success,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('payment_failed','payment_canceled')) AS payment_failed
FROM conversion_events
WHERE created_at >= EXTRACT(EPOCH FROM NOW())::bigint - 30*86400;

-- 2) Acquisition: first-touch campaign tags (e.g. tt_video_01).
SELECT first_touch, COUNT(*) AS users
FROM user_attribution
WHERE first_seen_at >= EXTRACT(EPOCH FROM NOW())::bigint - 30*86400
GROUP BY first_touch
ORDER BY users DESC;

-- 3) D1 / D3 / D7 cohort retention.
WITH first_opens AS (
  SELECT uid, MIN(created_at)::bigint AS first_open_at
  FROM conversion_events
  WHERE event_name='app_open'
  GROUP BY uid
),
activity AS (
  SELECT
    f.uid,
    f.first_open_at,
    MAX((e.created_at >= f.first_open_at + 86400 AND e.created_at < f.first_open_at + 172800)::int) AS d1,
    MAX((e.created_at >= f.first_open_at + 259200 AND e.created_at < f.first_open_at + 345600)::int) AS d3,
    MAX((e.created_at >= f.first_open_at + 604800 AND e.created_at < f.first_open_at + 691200)::int) AS d7
  FROM first_opens f
  LEFT JOIN conversion_events e ON e.uid=f.uid AND e.event_name='app_open'
  GROUP BY f.uid, f.first_open_at
)
SELECT
  COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 172800) AS d1_eligible,
  COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 172800 AND d1=1) AS d1_returned,
  COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 345600) AS d3_eligible,
  COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 345600 AND d3=1) AS d3_returned,
  COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 691200) AS d7_eligible,
  COUNT(*) FILTER (WHERE first_open_at <= EXTRACT(EPOCH FROM NOW())::bigint - 691200 AND d7=1) AS d7_returned
FROM activity;

-- 4) Payment health by provider, tariff and status.
SELECT provider, item_id, status, COUNT(*) AS payments,
       COUNT(DISTINCT uid) AS users,
       COALESCE(SUM(amount_rub),0) AS rub,
       COALESCE(SUM(stars),0) AS stars
FROM payments
GROUP BY provider, item_id, status
ORDER BY provider, item_id, status;

-- 5) AI / app errors and slow responses.
SELECT event_name, source, COUNT(*) AS events,
       COUNT(DISTINCT uid) AS affected_users,
       MAX(to_timestamp(created_at)) AS last_seen
FROM conversion_events
WHERE created_at >= EXTRACT(EPOCH FROM NOW())::bigint - 30*86400
  AND event_name IN ('app_load_error','ai_error','ai_failed','ai_slow')
GROUP BY event_name, source
ORDER BY events DESC;

-- 6) Trial activation and paid conversion.
SELECT
  COUNT(DISTINCT uid) FILTER (WHERE event_name='trial_started') AS trial_users,
  COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('payment_success','payment_succeeded')) AS paid_users
FROM conversion_events
WHERE created_at >= EXTRACT(EPOCH FROM NOW())::bigint - 90*86400;
