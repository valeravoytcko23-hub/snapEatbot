from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class P0HardeningContractTests(unittest.TestCase):
    def test_food_photos_use_a_vision_specific_grounded_prompt(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("PROMPT_FOOD_VISION = (", source)
        self.assertIn("не выдумывай скрытые ингредиенты", source.lower())
        self.assertIn("if prepared_img else PROMPT_FOOD", source)
        self.assertIn("Если пользователь указал граммовку, она важнее визуальной оценки", source)

    def test_barcode_lookup_normalizes_upc_ean_variants(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("def _barcode_lookup_candidates(")
        end = source.index('@app.get("/api/barcode/{code}")', start)
        helper = source[start:end]
        self.assertIn('if fmt == "upc_e"', helper)
        self.assertIn('candidates.append("0" + code)', helper)
        self.assertIn('candidates.append(code[1:])', helper)
        endpoint = source[end:source.index('@app.get("/api/suggest")', end)]
        self.assertIn("for lookup_code in lookup_codes", endpoint)
        self.assertIn("matched_code = lookup_code", endpoint)

    def test_barcode_camera_passes_detected_format_for_upc_e(self):
        source = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('const format = String(codes[0].format || "");', source)
        self.assertIn("lookupBarcode(format)", source)
        self.assertIn('"?barcode_format=" + encodeURIComponent(barcodeFormat)', source)

    def test_invalid_telegram_photo_is_not_mislabeled_as_jpeg(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("def compress_food_image_bytes(")
        end = source.index("def _num_from_val(", start)
        compressor = source[start:end]
        self.assertIn("raise ValueError(", compressor)
        self.assertNotIn('return base64.b64encode(raw_bytes).decode("ascii"), "image/jpeg"', compressor)

    def test_schema_bootstrap_batches_static_migrations_atomically(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        collect_start = source.index("def _collect_init_db_statements():")
        wrapper_start = source.index("def init_db():", collect_start)
        ensure_start = source.index("def ensure_db_ready(", wrapper_start)
        collect = source[collect_start:wrapper_start]
        wrapper = source[wrapper_start:ensure_start]
        self.assertGreater(collect.count("run("), 100)
        self.assertIn("_collect_init_db_statements()", wrapper)
        self.assertIn('";\\n".join(statement.rstrip().rstrip(";") for statement in statements)', wrapper)
        self.assertIn("cur.execute(script, prepare=False)", wrapper)
        self.assertIn("_run_in_conn(_op)", wrapper)

    def test_retention_endpoint_uses_first_app_open_and_matured_cohorts(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index('@app.get("/api/admin/retention")')
        end = source.index('@app.get("/api/admin/conversion-funnel")', start)
        endpoint = source[start:end]
        self.assertIn("require_admin(x_init_data or init_data)", endpoint)
        self.assertIn("MIN(created_at) AS first_open_at", endpoint)
        self.assertIn("f.first_open_at >= ? AND f.first_open_at <= ?", endpoint)
        self.assertIn("c.joined_at + 86400", endpoint)
        self.assertIn("c.joined_at + 604800", endpoint)
        self.assertIn("a.diary_days_7d >= 2", endpoint)
        self.assertIn('"app_open_users"', endpoint)
        self.assertIn('"d7": rate("d7_users", "d7_eligible")', endpoint)
        self.assertIn('"repeat_logging": rate("repeat_loggers", "repeat_eligible")', endpoint)

    def test_privacy_notice_discloses_external_ai_processing(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("внешним AI-провайдерам", source)
        self.assertNotIn("фотографии и записи еды никуда не передаются", source)

    def test_chat_meal_is_consumed_and_saved_in_one_transaction(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("def add_pending_chat_food_to_entries(")
        end = source.index("async def pop_pending_chat_food_db(", start)
        helper = source[start:end]
        self.assertIn("DELETE FROM pending_chat_food", helper)
        self.assertIn("RETURNING uid,day,meal,src,items_json,expires_at", helper)
        self.assertIn("INSERT INTO entries", helper)
        self.assertIn("return _run_in_conn(_op)", helper)

    def test_ai_analysis_uses_persistent_idempotency_records(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS ai_requests", source)
        self.assertIn("PRIMARY KEY(uid, request_id)", source)
        self.assertIn("def _claim_ai_request_with_quota(", source)
        self.assertIn("quota_source TEXT NOT NULL DEFAULT", source)
        self.assertIn("lease_until BIGINT NOT NULL DEFAULT 0", source)
        self.assertIn("def _fail_ai_request_and_refund(", source)
        self.assertIn("reuses the same quota reservation", source)
        self.assertIn("def _finish_ai_request(", source)
        self.assertIn('request_id: str = Field("", max_length=64)', source)

    def test_weighted_ai_billing_fails_closed_without_provider_rates(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("def _reserve_weighted_ai_credits(")
        end = source.index("def _settle_weighted_ai_credits(", start)
        helper = source[start:end]
        self.assertIn('input_cost_usd_per_1m", 0.0', helper)
        self.assertIn('output_cost_usd_per_1m", 0.0', helper)
        self.assertIn('return {"ok": False, "reason": "provider_pricing_not_configured"}', helper)

    def test_ai_settlement_releases_reserved_cost_not_actual_cost(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("def _settle_weighted_ai_credits(")
        end = source.index("def _weighted_ai_status(", start)
        helper = source[start:end]
        self.assertIn('(str(reserved_cost), str(cost), now_ts, int(uid), period_key)', helper)
        self.assertIn('(str(reserved_cost), str(cost), now_ts, month_key)', helper)

    def test_ai_quota_claim_and_idempotency_are_one_transaction(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("def _claim_ai_request_with_quota(")
        end = source.index("def _finish_ai_request(", start)
        helper = source[start:end]
        self.assertIn("INSERT INTO ai_requests", helper)
        self.assertIn("FOR UPDATE", helper)
        self.assertNotIn("UPDATE users SET ai_day", helper)
        self.assertIn('source = "weighted"', helper)
        self.assertIn("quota_source=?,quota_period=?", helper)
        self.assertIn("lease_until=?", helper)
        reserve_start = source.index("def _reserve_weighted_ai_credits(")
        reserve_end = source.index("def _settle_weighted_ai_credits(", reserve_start)
        reserve = source[reserve_start:reserve_end]
        self.assertIn("SELECT pro_until,pro_started_at,extra_ai_credits,is_blocked,ai_disabled,", reserve)
        self.assertIn("ai_credit_limit_override", reserve)
        self.assertIn("ai_daily_credit_limit_override", reserve)
        self.assertIn("INSERT INTO ai_credit_ledger", reserve)
        self.assertIn("ON CONFLICT(event_id) DO NOTHING", reserve)

    def test_failed_ai_idempotency_key_cannot_repeat_provider_call(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("def _claim_ai_request_with_quota(")
        end = source.index("def _finish_ai_request(", start)
        claim = source[start:end]
        self.assertIn('if request_row["status"] == "failed":', claim)
        self.assertIn('return "failed", None, "", ""', claim)
        self.assertIn("status='failed',lease_until=0", claim)
        start = source.index("def _fail_ai_request_and_refund(")
        end = source.index('@app.post("/api/ai")', start)
        fail = source[start:end]
        self.assertIn("terminal: bool = False", fail)
        self.assertIn("if terminal:", fail)
        self.assertIn("status='failed',response_json=NULL,lease_until=0", fail)

    def test_ai_failure_refunds_quota_once_in_same_transaction(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("def _fail_ai_request_and_refund(")
        end = source.index('@app.post("/api/ai")', start)
        helper = source[start:end]
        self.assertIn("FOR UPDATE", helper)
        self.assertIn("DELETE FROM ai_requests", helper)
        self.assertIn("extra_ai_credits=COALESCE(extra_ai_credits,0)+1", helper)

    def test_yookassa_checkout_is_persisted_before_provider_call(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS payment_orders", source)
        self.assertIn("UNIQUE(uid, request_id)", source)
        self.assertIn("def _get_or_create_yookassa_order(", source)
        self.assertIn("def _save_yookassa_order_result(", source)
        self.assertIn("Слишком много попыток оплаты", source)


    def test_pending_yookassa_checkout_survives_miniapp_restart(self):
        source = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('const YK_PENDING_STORAGE_KEY = "snapeat_yk_pending_checkouts"', source)
        self.assertIn("function persistPendingYkCheckouts()", source)
        self.assertIn("function restorePendingYkCheckouts()", source)
        self.assertIn("function reconcilePendingYkCheckouts()", source)
        self.assertIn("function resumePendingYkCheckout(itemId, paymentMethod)", source)
        self.assertIn('textContent = "Продолжить оплату"', source)
        self.assertIn("restorePendingYkCheckouts();", source)
        self.assertIn("persistPendingYkCheckouts();", source)

    def test_full_yookassa_refunds_are_reconciled_once(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('event_type == "refund.succeeded"', source)
        self.assertIn("def finalize_yookassa_refund(", source)
        self.assertIn("status='refunded'", source)
        self.assertIn("status='refund_review'", source)
        self.assertIn("Never subtract from a newer entitlement grant", source)

    def test_frontend_reuses_ai_and_checkout_idempotency_keys(self):
        source = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("request_id: aiRequestId", source)
        self.assertIn("snapeat_yk_request:", source)
        self.assertIn("localStorage.setItem(requestStorageKey, requestId)", source)

    def test_rate_limits_are_shared_through_postgres(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS request_rate_limits", source)
        self.assertIn("ON CONFLICT(uid,bucket) DO UPDATE SET", source)
        self.assertIn("RETURNING hits", source)

    def test_telegram_init_data_has_a_shorter_configurable_lifetime(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('TELEGRAM_INIT_DATA_MAX_AGE_SEC", "7200"', source)

    def test_webhook_updates_have_persistent_deduplication_and_leases(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS telegram_updates", source)
        self.assertIn("def _enqueue_telegram_update(", source)
        self.assertIn("def _claim_next_telegram_update(", source)
        self.assertIn("async def telegram_update_worker_loop(", source)
        self.assertIn("payload_json TEXT NOT NULL DEFAULT '{}'", source)
        self.assertIn("await dp.feed_update(bot, upd)", source)
        self.assertIn('"queued"', source)

    def test_diary_batch_insert_is_one_transaction(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("@app.post(\"/api/entry\")")
        end = source.index("class CopyMealReq", start)
        handler = source[start:end]
        self.assertIn("cur.executemany(", handler)
        self.assertIn("await asyncio.to_thread(_run_in_conn, _insert_batch)", handler)

    def test_refunds_are_aggregated_by_provider_refund_id(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS payment_refunds", source)
        self.assertIn("def _record_yookassa_refund(", source)
        self.assertIn("SUM(amount_rub)", source)

    def test_yookassa_refund_events_are_serialized_per_payment(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("def _record_yookassa_refund(")
        end = source.index("def finalize_yookassa_refund(", start)
        helper = source[start:end]
        self.assertIn("SELECT payment_id FROM payment_orders WHERE payment_id=? FOR UPDATE", helper)
        self.assertIn("SELECT charge_id FROM payments WHERE charge_id=? FOR UPDATE", helper)
        self.assertIn("Legacy YooKassa payments predate payment_orders", helper)
        self.assertIn("cannot record YooKassa refund without a local payment order", helper)

        webhook_start = source.index('@app.post("/api/billing/yookassa/webhook")')
        webhook_end = source.index('@app.get("/api/admin/stats")', webhook_start)
        webhook = source[webhook_start:webhook_end]
        self.assertIn("SELECT uid,item_id,amount_rub FROM payments WHERE charge_id=? AND provider='yookassa'", webhook)

    def test_admin_finance_reports_refunds_separately_from_gross_revenue(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index('@app.get("/api/admin/finance")')
        end = source.index('@app.get("/admin")', start)
        endpoint = source[start:end]
        self.assertIn("FROM payment_refunds", endpoint)
        self.assertIn('"net_revenue_rub"', endpoint)
        self.assertIn("status IN ('succeeded','refunded','refund_review')", endpoint)

    def test_yookassa_over_refund_requires_manual_review(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index('@app.post("/api/billing/yookassa/webhook")')
        end = source.index('@app.get("/api/admin/stats")', start)
        handler = source[start:end]
        self.assertIn("refunded_total > original_amount + 0.001", handler)
        self.assertIn('"yookassa_refund_total_exceeds_payment"', handler)
        self.assertIn('"refund_review"', handler)

    def test_diary_saves_use_persistent_idempotency_keys(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        frontend = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS entry_batches", source)
        self.assertIn("ON CONFLICT(uid,request_id) DO NOTHING", source)
        self.assertIn("request_id: str = Field(\"\", max_length=64)", source)
        self.assertIn("snapeat_entry_request:", frontend)

    def test_pro_trial_is_activation_gated_and_one_time(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        frontend = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS", source)
        self.assertIn("pro_trial_used INT DEFAULT 0", source)
        self.assertIn('@app.post("/api/pro/trial/start")', source)
        self.assertIn("saved_meals < 1", source)
        self.assertIn("paid_before", source)
        self.assertIn("pro_trial_eligible", source)
        self.assertIn("startProTrial()", frontend)

    def test_payment_success_conversion_is_written_by_verified_backend(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        frontend = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("def _record_server_conversion(", source)
        self.assertIn('"payment_succeeded", item_id, "yookassa"', source)
        self.assertIn('"payment_succeeded", item, "stars"', source)
        self.assertNotIn('trackConversion("payment_succeeded"', frontend)

    def test_conversion_funnel_events_are_recorded(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        frontend = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS conversion_events", source)
        self.assertIn('@app.post("/api/analytics/events")', source)
        self.assertIn('@app.get("/api/admin/conversion-funnel")', source)
        self.assertIn('trackConversion("paywall_impression"', frontend)
        self.assertIn('trackConversion("checkout_started"', frontend)

    def test_yookassa_receipt_uses_purchaser_email(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        frontend = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("def _build_yookassa_receipt(item: dict, amount_rub: float, customer_email: str)", source)
        self.assertIn('"customer": {"email": email}', source)
        self.assertIn("customer_email: str = Field(min_length=5, max_length=254)", source)
        self.assertIn("submitYooKassaEmail", frontend)
        self.assertNotIn('window.prompt("Укажите email для фискального чека ЮKassa:")', frontend)

    def test_campaign_attribution_and_referral_message_are_truthful(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS user_attribution", source)
        self.assertIn("campaign_payload = start_payload.lower()", source)
        self.assertIn("if rewarded_ref_id else", source)
        self.assertIn('@app.get("/api/admin/acquisition")', source)

    def test_free_meal_repeat_is_limited_and_transactional(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("free_meal_copy_day TEXT DEFAULT ''", source)
        self.assertIn("if not is_pro and str(user_row.get(\"free_meal_copy_day\") or \"\") == today_key:", source)
        self.assertIn("cur.executemany(", source)
        self.assertIn("Бесплатный повтор уже использован сегодня", source)

    def test_fallback_relay_client_signs_requests(self):
        source = (ROOT / "snapeat_relay_bridge.py").read_text(encoding="utf-8")
        for header in ("X-Relay-Timestamp", "X-Relay-Nonce", "X-Relay-Signature"):
            self.assertIn(header, source)
        self.assertIn("hmac.new(secret.encode", source)

    def test_relay_signed_requests_are_the_default(self):
        relay_source = (ROOT.parent / "ai_relay_proxy_render" / "app.py")
        if not relay_source.exists():
            self.skipTest("Relay repository is checked out separately")
        self.assertIn('_clean_env("RELAY_REQUIRE_SIGNATURE", "1")', relay_source.read_text(encoding="utf-8"))

    def test_free_yesterday_copy_is_available_and_backend_enforces_daily_limit(self):
        frontend = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        backend = (ROOT / "main.py").read_text(encoding="utf-8")
        start = frontend.index("async function copyFromYesterday(")
        end = frontend.index("const QUICK_REGISTRY", start)
        handler = frontend[start:end]
        self.assertIn("if (!S) return;", handler)
        self.assertNotIn("openTariffsSheet", handler)
        self.assertIn("from_day: fromDay", handler)
        self.assertIn("free_meal_copy_day", backend)
        self.assertIn("daily_limit", backend)

    def test_activation_analytics_events_are_supported_and_idempotent(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        frontend = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        for event in ("app_open", "onboarding_view", "profile_completed", "ai_started",
                      "ai_succeeded", "ai_failed", "ai_limit_reached",
                      "food_log_saved", "first_food_log", "second_food_log"):
            self.assertIn(f'"{event}"', source)
        self.assertIn('trackConversion("app_open"', frontend)
        self.assertIn('trackConversion("onboarding_view"', frontend)
        self.assertIn('f"food_log_saved:{uid}:{request_id}"', source)
        self.assertIn('f"first_food_log:{uid}"', source)
        self.assertIn('f"second_food_log:{uid}"', source)
        entry_start = source.index('@app.post("/api/entry")')
        entry_end = source.index("class CopyMealReq", entry_start)
        entry_handler = source[entry_start:entry_end]
        self.assertIn("return False, False, False", entry_handler)
        self.assertIn("return True, is_first_food_log, is_second_food_log", entry_handler)
        self.assertIn("inserted, is_first_food_log, is_second_food_log =", entry_handler)

    def test_reminders_include_unprofiled_users_but_exclude_blocked_users(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("FROM users WHERE last_seen > 0 AND COALESCE(is_blocked,0)=0", source)
        self.assertIn('reminders_enabled = int(u.get("reminders_consent") or 0) == 1', source)
        self.assertIn("if reminders_enabled:", source)
        self.assertIn("reminders_consent", source)
        self.assertNotIn("не прервать серию", source)

    def test_onboarding_is_below_food_logging_and_402_paywall_is_not_duplicated(self):
        source = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn('app.innerHTML = headerCard + onboardingBanner', source)
        meal_pos = source.index("$" + "{mealCardsHtml}")
        onboarding_pos = source.index("$" + "{onboardingBanner}", meal_pos)
        self.assertGreater(onboarding_pos, meal_pos)
        ai_start = source.index("async function runAiAnalyze()")
        ai_end = source.index("async function saveAiPreview()", ai_start)
        self.assertNotIn('openTariffsSheet()', source[ai_start:ai_end])


    def test_admin_ai_usage_exposes_privacy_safe_relay_error_monitoring(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("async def admin_ai_usage(")
        end = source.index('@app.get("/api/admin/users")', start)
        endpoint = source[start:end]
        self.assertIn("relay_monitoring", endpoint)
        self.assertIn("provider='AI Relay'", endpoint)
        self.assertIn("success=0", endpoint)
        self.assertIn('"degraded_errors_min": 3', endpoint)
        self.assertIn('"degraded_error_rate_pct": 20', endpoint)
        self.assertIn('"recent_errors"', endpoint)
        self.assertNotIn('"uid":', endpoint)
        self.assertIn('"pricing_configured"', source)


    def test_copy_and_combo_diary_batches_are_transactional_idempotent_and_tracked(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        copy_start = source.index('@app.post("/api/copy-meal")')
        copy_end = source.index("class EditReq", copy_start)
        copy_handler = source[copy_start:copy_end]
        self.assertIn("entry_batches", copy_handler)
        self.assertIn("FOR UPDATE", copy_handler)
        self.assertIn("cur.executemany(", copy_handler)
        self.assertIn('_record_food_batch_events(uid, request_id, "copy"', copy_handler)

        combo_start = source.index('@app.post("/api/combos/{cid}/apply")')
        combo_end = source.index('@app.delete("/api/combos/{cid}")', combo_start)
        combo_handler = source[combo_start:combo_end]
        self.assertIn("entry_batches", combo_handler)
        self.assertIn("FOR UPDATE", combo_handler)
        self.assertIn("cur.executemany(", combo_handler)
        self.assertIn('_record_food_batch_events(uid, request_id, "combo"', combo_handler)

    def test_frontend_generates_persistent_idempotency_keys_for_diary_batches(self):
        source = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        api_start = source.index("async function api(path, opts = {})")
        api_end = source.index("function trackConversion(", api_start)
        api = source[api_start:api_end]
        self.assertIn('requestPath === "/api/copy-meal"', api)
        self.assertIn(r"^\/api\/combos\/\d+\/apply$", api)
        self.assertIn("snapeat_batch_request:", api)
        self.assertIn("localStorage.setItem(entryIdempotencyStorageKey, requestId)", api)

    def test_unprofiled_user_sees_example_norms_and_no_prefilled_personal_data(self):
        source = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('hasProfile ? "Цель ккал" : "Ориентир*"', source)
        self.assertIn("Это примерные нормы, не персональная рекомендация", source)
        self.assertIn("Анкета необязательна — сначала можно записать еду", source)
        self.assertIn('placeholder="лет"', source)
        self.assertIn('placeholder="см"', source)
        self.assertIn('placeholder="кг"', source)
        self.assertIn('if (!sex || !goal || !ageRaw || !heightRaw || !weightRaw || !actRaw)', source)
        self.assertIn("workouts_per_week: 0", source)
        self.assertNotIn('value="28"', source[source.index('id="qAge"')-80:source.index('id="qWeight"')+180])
        self.assertIn('value="${S.has_profile ? num(p.age, 28) : ""}"', source)
        self.assertIn('value="${S.has_profile ? num(p.height, 175) : ""}"', source)
        self.assertIn('value="${S.has_profile ? num(p.weight, 72) : ""}"', source)
        self.assertIn('if (!sex || !goal || !ageRaw || !heightRaw || !weightRaw || !actRaw)', source)


    def test_food_drafts_are_persisted_and_restored_without_storing_photo_data(self):
        source = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn('snapeat_food_draft_v1', source)
        self.assertIn("function persistFoodDraft()", source)
        self.assertIn("function restoreFoodDraft()", source)
        self.assertIn(r"/^\d{4}-\d{2}-\d{2}$/", source)
        self.assertIn("function clearFoodDraft()", source)
        self.assertIn("Date.now() - Number(draft.saved_at || 0) > 86400000", source)
        self.assertIn("ai_preview: preview, manual_rows: manualRows", source)
        self.assertIn('const leavingAdd = TAB === "add" && tab !== "add";', source)
        self.assertIn("if (leavingAdd) persistFoodDraft()", source)
        self.assertIn("if (tab === \"add\") restoreFoodDraft()", source)
        self.assertIn('if (tab === "today" && leavingAdd) load();', source)
        self.assertNotIn("image_base64", source[source.index("function persistFoodDraft()"):source.index("function restoreFoodDraft()")])


    def test_public_health_probe_does_not_disclose_ai_configuration(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index('@app.get("/health")')
        end = source.index("def _resolve_static_file", start)
        endpoint = source[start:end]
        self.assertIn('JSONResponse(status_code=503, content={"ok": False, "database": "error"})', endpoint)
        self.assertIn('return {"ok": True, "database": "postgresql"}', endpoint)
        for secret_detail in ("ai_relay_url", "ai_relay_models", "proxyapi_models", "free_fallback_models", '"models"'):
            self.assertNotIn(secret_detail, endpoint)

    def test_csv_exports_use_formula_safe_cells_for_text_fields(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        users = source[source.index('@app.get("/api/admin/export/users.csv")'):source.index('@app.get("/api/admin/export/payments.csv")')]
        payments = source[source.index('@app.get("/api/admin/export/payments.csv")'):source.index("class ConversionEventReq")]
        self.assertIn("csv_safe_cell(r.get(\"username\"))", users)
        self.assertIn("csv_safe_cell(r.get(\"goal\"))", users)
        for field in ("charge_id", "username", "item_id", "provider", "status"):
            self.assertIn(f'csv_safe_cell(r.get("{field}"))', payments)

    def test_cached_telegram_photo_releases_weighted_ai_reservation(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("async def _handle_chat_food_query(")
        end = source.index('@dp.callback_query(F.data.startswith("addfood:"))', start)
        handler = source[start:end]
        self.assertIn('cache_hit and prepaid and str(billing.get("feature") or "") == "food_photo"', handler)
        self.assertIn("_release_weighted_ai_credits, uid, billing_request_id", handler)
        self.assertIn("_settle_weighted_ai_credits, uid, billing_request_id", handler)

    def test_chat_media_creates_user_before_weighted_ai_reservation(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        for handler_name, marker in (("voice", "@dp.message(F.voice)"), ("photo", "@dp.message(F.photo)")):
            start = source.index(marker)
            end = source.index("@dp.message(", start + len(marker))
            handler = source[start:end]
            self.assertLess(handler.index('check_flood(uid, "ai")'), handler.index("get_user"))
            self.assertLess(handler.index("get_user"), handler.index("_reserve_weighted_ai_credits"))
            self.assertIn("m.from_user.full_name", handler)

    def test_telegram_photo_quota_is_reserved_before_download(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("@dp.message(F.photo)")
        end = source.index("@dp.message(F.text & ~F.text.startswith", start)
        handler = source[start:end]
        self.assertLess(handler.index('_reserve_weighted_ai_credits'), handler.index('bot.get_file'))
        self.assertIn('"food_photo"', handler)
        self.assertIn('"billing": billing', handler)
        self.assertIn('"request_id": request_id', handler)
        self.assertIn("_release_weighted_ai_credits", handler)
        self.assertIn("def _release_weighted_ai_credits(", source)
        self.assertIn('"day_key": day_key', source)


    def test_admin_dashboard_exposes_retention_and_relay_monitoring(self):
        source = (ROOT / "static" / "admin.html").read_text(encoding="utf-8")
        self.assertIn("/api/admin/retention?days=", source)
        self.assertIn("RETENTION_ERROR = String(e.message", source)
        self.assertIn("Удержание и повторные записи", source)
        self.assertIn("D1 retention", source)
        self.assertIn("D7 retention", source)
        self.assertIn("AI Relay · последние 24 часа", source)
        self.assertIn('num(relay.calls) === 0 ? "нет вызовов"', source)
        self.assertIn("relay.recent_errors", source)
        self.assertIn("cfg.pricing_configured", source)
        self.assertIn("Promise.all([loadStats(0), loadRetention()])", source)


    def test_app_open_analytics_tracks_each_miniapp_page_launch(self):
        source = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("let LAST_APP_OPEN_TRACKED_AT = 0;", source)
        self.assertIn("let CONVERSION_SESSION_ID = \"\";", source)
        self.assertIn("const ANALYTICS_SESSION_TIMEOUT_MS = 30 * 60 * 1000;", source)
        self.assertIn("function trackAppOpenIfNeeded()", source)
        self.assertIn('trackConversion("app_open", "", "miniapp")', source)
        self.assertIn('document.addEventListener("visibilitychange"', source)
        self.assertNotIn("snapeat_app_open_tracked", source)
        self.assertNotIn("snapeat_conversion_session", source)

    def test_pro_copy_and_readme_match_backend_catalog(self):
        source = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("Расширенные AI-лимиты PRO", source)
        self.assertNotIn("Безлимит PRO", source)
        self.assertIn('"price_rub": 300', (ROOT / "main.py").read_text(encoding="utf-8"))
        self.assertIn("150 Stars / 300 RUB", readme)


    def test_ai_usage_telemetry_is_not_awaited_on_provider_response_path(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("def _schedule_ai_usage(", source)
        self.assertIn("_ai_telemetry_tasks: set[asyncio.Task]", source)
        self.assertNotIn("await _record_ai_usage(", source)
        self.assertIn('AI timing stage=provider_total', source)
        self.assertIn('AI timing stage=total', source)


    def test_duplicate_weighted_reservation_never_authorizes_second_provider_call(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("def _reserve_weighted_ai_credits(")
        end = source.index("def _release_weighted_ai_credits(", start)
        reserve = source[start:end]
        self.assertIn("request_already_finalized", reserve)
        self.assertIn("request_already_reserved", reserve)
        self.assertIn('WHERE event_id IN (?,?) LIMIT 1', reserve)
        self.assertNotIn('"ok": True, "duplicate": True', reserve)

    def test_ai_usage_pricing_is_provider_and_model_specific(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("async def _record_ai_usage(")
        end = source.index("def _on_ai_telemetry_done(", start)
        recorder = source[start:end]
        self.assertIn('provider_key.startswith("proxyapi direct")', recorder)
        self.assertIn("model_key in priced_models", recorder)
        self.assertIn("has_token_usage", recorder)
        self.assertIn('"unpriced"', recorder)
        self.assertIn('"proxyapi_qwen_configured_rates"', recorder)

    def test_missing_token_usage_is_never_counted_as_zero_cost(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("async def _record_ai_usage(")
        end = source.index("def _on_ai_telemetry_done(", start)
        recorder = source[start:end]
        self.assertIn("prompt_tokens > 0 or completion_tokens > 0", recorder)
        self.assertIn("if is_priced else 0.0", recorder)

    def test_admin_ai_costs_exclude_legacy_unverified_provider_rates(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        endpoint = source[source.index('@app.get("/api/admin/ai-usage")'):source.index('@app.get("/api/admin/users")')]
        self.assertIn("cost_source='proxyapi_qwen_configured_rates'", endpoint)
        self.assertIn('"unpriced_calls_30d"', endpoint)
        self.assertIn('"priced_calls_30d"', endpoint)
        self.assertIn("CASE WHEN a.cost_source=", endpoint)

    def test_admin_ui_labels_unpriced_ai_calls_instead_of_showing_zero_usd(self):
        source = (ROOT / "static" / "admin.html").read_text(encoding="utf-8")
        self.assertIn("AI_USAGE.unpriced_calls_30d", source)
        self.assertIn('x.cost_source === "proxyapi_qwen_configured_rates"', source)
        self.assertIn("стоимость не подтверждена", source)

    def test_zero_ai_spend_budgets_fail_closed(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index("def _reserve_weighted_ai_credits(")
        end = source.index("def _release_weighted_ai_credits(", start)
        reserve = source[start:end]
        self.assertIn("period_limit_raw is None", reserve)
        self.assertIn("if period_limit <= 0:", reserve)
        self.assertIn("global_limit_raw is None", reserve)
        self.assertIn("if global_limit <= 0 or", reserve)
        self.assertIn("daily_limit_raw is None", reserve)
        self.assertIn("if daily_limit <= 0 or", reserve)
        self.assertNotIn('global_budget.get("spend_limit_usd") or GLOBAL_MONTHLY_SPEND_USD', reserve)
        self.assertNotIn('daily_budget.get("spend_limit_usd") or daily_budget_limit', reserve)

    def test_admin_ai_budget_save_persists_effective_clamped_values(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        start = source.index('@app.post("/api/admin/ai-settings")')
        end = source.index('@app.get("/api/admin/ai-health")', start)
        endpoint = source[start:end]
        self.assertIn("_save_admin_runtime_settings, values", endpoint)
        self.assertIn('values[budget_key] = _get_admin_float_setting(budget_key, values[budget_key])', endpoint)
        self.assertIn('str(values["global_monthly_budget_usd"])', endpoint)
        self.assertIn('str(values["global_daily_budget_usd"])', endpoint)

    def test_admin_ai_budget_form_fallbacks_match_server_caps(self):
        source = (ROOT / "static" / "admin.html").read_text(encoding="utf-8")
        self.assertIn('global_monthly_budget_usd, 2.25', source)
        self.assertIn('global_daily_budget_usd, 0.15', source)
        self.assertIn('free_period_budget_usd, 0.0015', source)
        self.assertIn('pro_period_budget_usd, 0.42', source)


if __name__ == "__main__":
    unittest.main()

