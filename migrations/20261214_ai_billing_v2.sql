-- SnapEat monetization v2. Apply on a branch before production.
ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_started_at BIGINT NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS ai_periods (
 uid BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE, period_key TEXT NOT NULL,
 tier TEXT NOT NULL CHECK (tier IN ('free','pro')), starts_at BIGINT NOT NULL, ends_at BIGINT NOT NULL,
 credits_granted INTEGER NOT NULL CHECK (credits_granted >= 0), credits_used INTEGER NOT NULL DEFAULT 0 CHECK (credits_used >= 0),
 spend_limit_usd NUMERIC(12,6) NOT NULL DEFAULT 0 CHECK (spend_limit_usd >= 0),
 spend_reserved_usd NUMERIC(12,6) NOT NULL DEFAULT 0 CHECK (spend_reserved_usd >= 0),
 spend_actual_usd NUMERIC(12,6) NOT NULL DEFAULT 0 CHECK (spend_actual_usd >= 0),
 photo_operations_used INTEGER NOT NULL DEFAULT 0, daily_credits_used INTEGER NOT NULL DEFAULT 0,
 daily_key TEXT NOT NULL DEFAULT '', daily_operations_used INTEGER NOT NULL DEFAULT 0,
 created_at BIGINT NOT NULL, updated_at BIGINT NOT NULL, PRIMARY KEY(uid,period_key), CHECK (credits_used <= credits_granted)
);
CREATE INDEX IF NOT EXISTS ix_ai_periods_ends_at ON ai_periods(ends_at);
CREATE TABLE IF NOT EXISTS ai_credit_ledger (
 id BIGSERIAL PRIMARY KEY, uid BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 event_id TEXT NOT NULL UNIQUE, period_key TEXT NOT NULL, operation TEXT NOT NULL,
 credits_delta INTEGER NOT NULL, metadata_json TEXT NOT NULL DEFAULT '{}', created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ai_credit_ledger_uid_period ON ai_credit_ledger(uid,period_key,created_at DESC);
CREATE TABLE IF NOT EXISTS ai_global_budget (
 month_key TEXT PRIMARY KEY, spend_limit_usd NUMERIC(12,6) NOT NULL,
 spend_reserved_usd NUMERIC(12,6) NOT NULL DEFAULT 0, spend_actual_usd NUMERIC(12,6) NOT NULL DEFAULT 0, updated_at BIGINT NOT NULL
);
ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS feature TEXT NOT NULL DEFAULT 'food_text';
ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS tier TEXT NOT NULL DEFAULT 'free';
ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS credits_reserved INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS reserved_cost_usd NUMERIC(12,6) NOT NULL DEFAULT 0;
ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS actual_cost_usd NUMERIC(12,6) NOT NULL DEFAULT 0;
ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS cache_hit BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS settled_at BIGINT;
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS request_id TEXT;
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS feature TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS tier TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS cost_source TEXT NOT NULL DEFAULT 'unpriced';
ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS billable BOOLEAN NOT NULL DEFAULT TRUE;
CREATE INDEX IF NOT EXISTS ix_ai_usage_request_id ON ai_usage(request_id);

-- Free local meal-plan entitlement is weekly; existing users receive a fresh week on first use.
ALTER TABLE users ADD COLUMN IF NOT EXISTS free_mealplan_week TEXT NOT NULL DEFAULT '';
