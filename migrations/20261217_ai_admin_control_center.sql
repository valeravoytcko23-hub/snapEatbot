-- SnapEat AI admin control center.
-- init_db() applies these idempotent changes at startup; this file is the
-- deployment/review reference for environments that manage SQL separately.
ALTER TABLE users ADD COLUMN IF NOT EXISTS ai_credit_limit_override INT NOT NULL DEFAULT -1;
ALTER TABLE users ADD COLUMN IF NOT EXISTS ai_daily_credit_limit_override INT NOT NULL DEFAULT -1;
ALTER TABLE users ADD COLUMN IF NOT EXISTS ai_photo_limit_override INT NOT NULL DEFAULT -1;
ALTER TABLE users ADD COLUMN IF NOT EXISTS ai_disabled INT NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS ai_daily_budget (
    day_key TEXT PRIMARY KEY,
    spend_limit_usd NUMERIC(12,6) NOT NULL,
    spend_reserved_usd NUMERIC(12,6) NOT NULL DEFAULT 0,
    spend_actual_usd NUMERIC(12,6) NOT NULL DEFAULT 0,
    updated_at BIGINT NOT NULL
);

-- Global controls are persisted in admin_settings and are initialized from
-- safe defaults by the application; do not hard-code environment secrets here.
