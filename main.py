import asyncio
import base64
from contextvars import ContextVar
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import html
import io
import json
import logging
import math
import os
from pathlib import Path
import random
import re
import threading
import time
from typing import Literal
from urllib.parse import parse_qsl
import uuid
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo
from safe_logging import csv_safe_cell, install_access_log_redaction, redact_request_target
from ai_billing import (
    FREE_DAILY_OPERATIONS, FREE_MONTHLY_CREDITS, FREE_MONTHLY_PHOTO_OPERATIONS,
    FREE_MONTHLY_SPEND_USD, GLOBAL_MONTHLY_SPEND_USD, PRO_DAILY_CREDITS,
    PRO_PERIOD_CREDITS, PRO_PERIOD_SPEND_USD, food_feature, mealplan_uses_ai,
    operation_credits, rolling_period,
)
from gamification import ACHIEVEMENTS, build_daily_tasks, level_for_xp, longest_streak
from analytics import build_analytics

install_access_log_redaction()

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    MenuButtonWebApp,
    Message,
    PreCheckoutQuery,
    Update,
    WebAppInfo,
)
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field, model_validator

BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
if not BOT_TOKEN:
    raise RuntimeError("Missing required environment variable: BOT_TOKEN")
if not DATABASE_URL:
    raise RuntimeError("Missing required environment variable: DATABASE_URL")

BASE_URL = (os.getenv("WEBAPP_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
ADMIN_IDS = {
    int(x.strip())
    for x in (os.getenv("ADMIN_IDS") or "").split(",")
    if x.strip().isdigit()
}
LOG_RETENTION_DAYS = max(1, int(os.getenv("LOG_RETENTION_DAYS", "10")))
LOG_MAX_ROWS = max(500, int(os.getenv("LOG_MAX_ROWS", "5000")))

AI_KEY = (
    os.getenv("GEMINI_API_KEY")
    or os.getenv("GOOGLE_API_KEY")
    or os.getenv("AI_KEY_1")
    or ""
).strip()
AI_MODEL = (os.getenv("AI_MODEL") or "gemini-3.5-flash-lite").strip()
AI_FALLBACK_MODELS = [
    m.strip()
    for m in (os.getenv("AI_FALLBACK_MODELS") or "gemini-3.8-flash").split(",")
    if m.strip()
]

GROQ_API_KEY = (os.getenv("GROQ_API_KEY") or "").strip()
GROQ_BASE_URL = (
    os.getenv("GROQ_BASE_URL") or "https://api.groq.com/openai/v1/chat/completions"
).strip()
GROQ_MODELS = [
    m.strip()
    for m in (
        os.getenv("GROQ_MODELS")
        or os.getenv("GROQ_MODEL")
        or "openai/gpt-oss-20b,openai/gpt-oss-120b"
    ).split(",")
    if m.strip()
]

DEFAULT_FREE_BASE_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_FREE_MODELS = ["openrouter/free"]


def _load_free_slots() -> list[tuple[str, str, str, list[str]]]:
    slots: list[tuple[str, str, str, list[str]]] = []
    for idx in range(1, 9):
        if idx == 1:
            key = (
                os.getenv("FREE_FALLBACK_API_KEY")
                or os.getenv("OPENROUTER_API_KEY")
                or os.getenv("AI_KEY_2")
                or ""
            ).strip()
            url = (os.getenv("FREE_FALLBACK_BASE_URL") or DEFAULT_FREE_BASE_URL).strip()
            raw_models = os.getenv("FREE_FALLBACK_MODELS") or os.getenv("FREE_FALLBACK_MODEL")
        else:
            prefix = f"FREE_FALLBACK_{idx}"
            key = (os.getenv(f"{prefix}_API_KEY") or os.getenv(f"AI_KEY_{idx + 1}") or "").strip()
            url = (os.getenv(f"{prefix}_BASE_URL") or DEFAULT_FREE_BASE_URL).strip()
            raw_models = os.getenv(f"{prefix}_MODELS") or os.getenv(f"{prefix}_MODEL")

        models = (
            [m.strip() for m in raw_models.split(",") if m.strip()]
            if raw_models
            else list(DEFAULT_FREE_MODELS)
        )
        if key and url and models:
            slots.append((f"Бесплатный резерв {idx}", key, url, models))
    return slots


FREE_SLOTS = _load_free_slots()

PROXYAPI_API_KEY = (os.getenv("PROXYAPI_API_KEY") or "").strip()
PROXYAPI_PRIORITY = (
    os.getenv("PROXYAPI_PRIORITY") or ("1" if PROXYAPI_API_KEY else "0")
).strip().lower() in ("1", "true", "yes", "on")
PROXYAPI_BASE_URL = (
    os.getenv("PROXYAPI_BASE_URL") or "https://api.proxyapi.ru/v1/chat/completions"
).strip()
# Keep text and image traffic on separate low-cost ProxyAPI models.
# Deliberately do not inherit the legacy PROXYAPI_MODEL/PROXYAPI_MODELS values:
# those may still point to an expensive model configured in Render.
PROXYAPI_TEXT_MODEL = (os.getenv("PROXYAPI_TEXT_MODEL") or "qwen/qwen3.5-flash-02-23").strip()
PROXYAPI_VISION_MODEL = (os.getenv("PROXYAPI_VISION_MODEL") or "qwen/qwen3.5-flash-02-23").strip()
PROXYAPI_MODELS = [PROXYAPI_TEXT_MODEL]

OPENAI_API_KEY = (os.getenv("OPENAI_API_KEY") or "").strip()
OPENAI_MODEL = (os.getenv("OPENAI_MODEL") or "gpt-4o-mini").strip()

AI_RELAY_URL = (os.getenv("AI_RELAY_URL") or "").strip().strip('"').strip("'")
RELAY_SECRET = (os.getenv("RELAY_SECRET") or "").strip().strip('"').strip("'")
AI_RELAY_MODELS = [
    m.strip()
    for m in (os.getenv("AI_RELAY_MODELS") or os.getenv("AI_RELAY_MODEL") or "").split(",")
    if m.strip()
]
AI_RELAY_TEXT_MODEL = (os.getenv("AI_RELAY_TEXT_MODEL") or PROXYAPI_TEXT_MODEL).strip()
AI_RELAY_VISION_MODEL = (os.getenv("AI_RELAY_VISION_MODEL") or PROXYAPI_VISION_MODEL).strip()
AI_RELAY_HEADER = (os.getenv("AI_RELAY_HEADER") or "X-Relay-Secret").strip()
# A configured Relay is the primary route by default. Legacy PROXYAPI_PRIORITY
# remains relevant only when Relay is not configured/explicitly disabled.
AI_RELAY_PRIMARY = (
    (os.getenv("AI_RELAY_PRIMARY") or ("1" if AI_RELAY_URL and RELAY_SECRET else "0"))
    .strip().lower() in ("1", "true", "yes", "on")
) and bool(AI_RELAY_URL and RELAY_SECRET)

AI_CONCURRENCY = max(1, min(8, int(os.getenv("AI_CONCURRENCY", "3"))))
AI_CACHE_TTL = max(60, int(os.getenv("AI_CACHE_TTL", "172800")))
AI_PROVIDER_COOLDOWN_SEC = max(15, int(os.getenv("AI_PROVIDER_COOLDOWN_SEC", "90")))

log = logging.getLogger("uvicorn.error")
AI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent"
OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"

# YooKassa card / SBP payments. Credentials are configured only in Render Environment.
YOOKASSA_SHOP_ID = (os.getenv("YOOKASSA_SHOP_ID") or "").strip()
YOOKASSA_SECRET_KEY = (os.getenv("YOOKASSA_SECRET_KEY") or "").strip()
YOOKASSA_API_BASE = "https://api.yookassa.ru/v3"
YOOKASSA_RETURN_URL = (os.getenv("YOOKASSA_RETURN_URL") or (f"{BASE_URL}/?yookassa_return=1" if BASE_URL else "")).strip()
YOOKASSA_RECEIPT_EMAIL = (os.getenv("YOOKASSA_RECEIPT_EMAIL") or "").strip()
try:
    YOOKASSA_VAT_CODE = max(1, min(6, int(os.getenv("YOOKASSA_VAT_CODE", "1") or "1")))
except (TypeError, ValueError):
    YOOKASSA_VAT_CODE = 1


SUPPORT_HANDLE = "@snapeat_manager"
SUPPORT_URL = "https://t.me/snapeat_manager"
CHANNEL_HANDLE = "@snapeat_app"
CHANNEL_URL = "https://t.me/snapeat_app"
CHANNEL_ID = (os.getenv("CHANNEL_ID") or "").strip()

BACKUP_DIR = (os.getenv("BACKUP_DIR") or "/tmp/snapeat_backups").strip()
BACKUP_INTERVAL_HOURS = max(1, int(os.getenv("BACKUP_INTERVAL_HOURS", "24")))
FLOOD_WINDOW_SEC = max(1, int(os.getenv("FLOOD_WINDOW_SEC", "3")))
FLOOD_MAX_HITS = max(2, int(os.getenv("FLOOD_MAX_HITS", "6")))

FREE_MONTHLY_LIMIT = int(os.getenv("FREE_MONTHLY_AI_LIMIT", os.getenv("FREE_AI_LIMIT", "5")))
PRO_LIMIT = int(os.getenv("PRO_AI_LIMIT", "40"))
PRO_MONTHLY_REQUEST_CAP = int(os.getenv("PRO_MONTHLY_REQUEST_CAP", "100"))
FREE_MEALPLAN_LIMIT = max(0, int(os.getenv("FREE_MEALPLAN_LIMIT", "1")))
WH_SECRET = os.getenv("WEBHOOK_SECRET") or hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:32]
BOT_USERNAME = os.getenv("BOT_USERNAME", "").lstrip("@")

CATALOG = {
    "pack_10": {
        "kind": "pack",
        "credits": 10,
        "price_stars": 50,
        "price": 50,
        "price_rub": 99,
        "title": "Пакет 10 AI-кредитов",
        "desc": "+10 взвешенных AI-кредитов на баланс. Не сгорают в конце месяца.",
    },
    "pack_30": {
        "kind": "pack",
        "credits": 30,
        "price_stars": 115,
        "price": 115,
        "price_rub": 229,
        "badge": "Популярный",
        "title": "Пакет 30 AI-кредитов",
        "desc": "+30 взвешенных AI-кредитов на баланс. Не сгорают в конце месяца.",
    },
    "sub_30d": {
        "kind": "pro",
        "days": 30,
        "monthly_cap": PRO_MONTHLY_REQUEST_CAP,
        "price_stars": 150,
        "price": 150,
        "price_rub": 300,
        "badge": "Основной",
        "title": "SnapEat Pro · 1 мес",
        "desc": (
            "Подписка на 30 дней: 100 взвешенных AI-кредитов, до 10 кредитов в сутки. "
            "AI-анализ еды, дневные и недельные рационы, замены блюд и ингредиентов, "
            "план заготовок, AI-коуч и расширенная аналитика."
        ),
    },
    "mealplan_1": {
        "kind": "mealplan",
        "credits": 1,
        "price_stars": 35,
        "price": 35,
        "price_rub": 69,
        "title": "ИИ-рацион под остаток КБЖУ",
        "desc": "Разовая генерация персонального меню под ваши цели, тренировки и пожелания. В Pro — в рамках доступных AI-кредитов.",
    },
}
CATALOG_LIST = [{"id": k, **v} for k, v in CATALOG.items()]

def _yookassa_configured() -> bool:
    return bool(YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY and YOOKASSA_RETURN_URL)

def _money_matches(actual: dict, expected_rub: float) -> bool:
    try:
        amount = actual or {}
        if str(amount.get("currency") or "").upper() != "RUB":
            return False
        got = Decimal(str(amount.get("value"))).quantize(Decimal("0.01"))
        expected = Decimal(str(expected_rub)).quantize(Decimal("0.01"))
        return got == expected
    except (InvalidOperation, TypeError, ValueError):
        return False

MEALS = ("breakfast", "lunch", "dinner", "snack")
IMG_MIME = {"image/jpeg", "image/png", "image/webp", "image/gif"}
MAX_IMAGE_BYTES = 3_000_000
ALLOWED_UPDATES = ["message", "callback_query", "pre_checkout_query"]

_ALL_SECRETS = tuple(
    s
    for s in (
        BOT_TOKEN,
        DATABASE_URL,
        AI_KEY,
        GROQ_API_KEY,
        *[slot[1] for slot in FREE_SLOTS],
        PROXYAPI_API_KEY,
        OPENAI_API_KEY,
        RELAY_SECRET,
    )
    if s
)

_ai_sem = asyncio.Semaphore(AI_CONCURRENCY)
_ai_telemetry_tasks: set[asyncio.Task] = set()
# Reuse one keep-alive HTTP pool for Relay calls instead of opening a new TCP/TLS
# connection for every meal analysis.
_relay_http_client: httpx.AsyncClient | None = None
_ai_cache: dict[str, tuple[float, object]] = {}
_ai_cache_lock = threading.Lock()
_ai_cache_counters = {"hits": 0, "misses": 0}
_ADMIN_RUNTIME_SETTINGS = {}
_current_ai_uid = ContextVar("snapeat_ai_uid", default=0)
_skip_auth_block_check = ContextVar("snapeat_skip_auth_block_check", default=False)
_current_ai_request_id = ContextVar("snapeat_ai_request_id", default="")
_current_ai_feature = ContextVar("snapeat_ai_feature", default="unknown")
_current_ai_tier = ContextVar("snapeat_ai_tier", default="unknown")
_ADMIN_RUNTIME_SETTINGS_LOCK = threading.Lock()
_ADMIN_SETTING_DEFAULTS = {
    "free_monthly_limit": FREE_MONTHLY_LIMIT,
    "pro_daily_limit": PRO_LIMIT,
    "pro_monthly_cap": PRO_MONTHLY_REQUEST_CAP,
    "ai_enabled": True,
    "vision_enabled": True,
    "mealplan_ai_enabled": True,
    "free_monthly_credits": FREE_MONTHLY_CREDITS,
    "free_daily_operations": FREE_DAILY_OPERATIONS,
    "free_photo_limit": FREE_MONTHLY_PHOTO_OPERATIONS,
    "pro_period_credits": PRO_PERIOD_CREDITS,
    "pro_daily_credits": PRO_DAILY_CREDITS,
    "pro_photo_limit": 1000,
    "free_period_budget_usd": float(FREE_MONTHLY_SPEND_USD),
    "pro_period_budget_usd": float(PRO_PERIOD_SPEND_USD),
    "global_monthly_budget_usd": float(GLOBAL_MONTHLY_SPEND_USD),
    "global_daily_budget_usd": 0.15,
    "ai_user_requests_per_minute": 6,
    "ai_global_concurrency_limit": 8,
    "ai_text_timeout_seconds": 30,
    "ai_vision_timeout_seconds": 45,
    # Conservative USD/M token rates for the approved Qwen3.5 Flash ProxyAPI model.
    "input_cost_usd_per_1m": 0.20,
    "output_cost_usd_per_1m": 0.45,
    "text_model": AI_RELAY_TEXT_MODEL,
    "vision_model": AI_RELAY_VISION_MODEL,
}


def _get_admin_setting(key: str, default=None):
    with _ADMIN_RUNTIME_SETTINGS_LOCK:
        return _ADMIN_RUNTIME_SETTINGS.get(key, _ADMIN_SETTING_DEFAULTS.get(key, default))


def _get_admin_int_setting(key: str, default: int) -> int:
    try:
        return max(0, int(_get_admin_setting(key, default)))
    except (TypeError, ValueError):
        return max(0, int(default))


def _get_admin_float_setting(key: str, default: float = 0.0) -> float:
    try:
        return max(0.0, float(_get_admin_setting(key, default)))
    except (TypeError, ValueError):
        return max(0.0, float(default))


def _get_admin_bool_setting(key: str, default: bool = True) -> bool:
    value = _get_admin_setting(key, default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _load_admin_runtime_settings():
    rows = run("SELECT key, value FROM admin_settings")
    loaded = dict(_ADMIN_SETTING_DEFAULTS)
    bool_keys = {"ai_enabled", "vision_enabled", "mealplan_ai_enabled"}
    float_keys = {
        "input_cost_usd_per_1m", "output_cost_usd_per_1m",
        "free_period_budget_usd", "pro_period_budget_usd",
        "global_monthly_budget_usd", "global_daily_budget_usd",
    }
    string_keys = {"text_model", "vision_model"}
    for row in rows:
        key = str(row.get("key") or "")
        if key not in _ADMIN_SETTING_DEFAULTS:
            continue
        raw = row.get("value")
        if key in bool_keys:
            loaded[key] = str(raw).strip().lower() in ("1", "true", "yes", "on")
        elif key in string_keys:
            loaded[key] = str(raw or _ADMIN_SETTING_DEFAULTS[key])[:120]
        elif key in float_keys:
            try:
                loaded[key] = max(0.0, float(raw))
            except (TypeError, ValueError):
                continue
        else:
            try:
                loaded[key] = max(0, int(raw))
            except (TypeError, ValueError):
                continue
    # Never let stale admin settings silently expand the 200 RUB monthly provider budget.
    loaded["input_cost_usd_per_1m"] = max(0.20, float(loaded.get("input_cost_usd_per_1m") or 0.0))
    loaded["output_cost_usd_per_1m"] = max(0.45, float(loaded.get("output_cost_usd_per_1m") or 0.0))
    loaded["free_period_budget_usd"] = min(0.0015, float(loaded.get("free_period_budget_usd") or 0.0))
    loaded["pro_period_budget_usd"] = min(0.42, float(loaded.get("pro_period_budget_usd") or 0.0))
    loaded["global_monthly_budget_usd"] = min(2.25, float(loaded.get("global_monthly_budget_usd") or 0.0))
    loaded["global_daily_budget_usd"] = min(0.15, float(loaded.get("global_daily_budget_usd") or 0.0))
    with _ADMIN_RUNTIME_SETTINGS_LOCK:
        _ADMIN_RUNTIME_SETTINGS.clear()
        _ADMIN_RUNTIME_SETTINGS.update(loaded)


def _save_admin_runtime_settings(values: dict, admin_id: int):
    now_ts = int(time.time())
    allowed = set(_ADMIN_SETTING_DEFAULTS)
    for key, value in values.items():
        if key not in allowed:
            continue
        stored = "1" if value is True else "0" if value is False else (str(float(value)) if isinstance(value, float) else str(value)[:120] if key in {"text_model", "vision_model"} else str(int(value)))
        run(
            "INSERT INTO admin_settings(key,value,updated_at,updated_by) VALUES(?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value, updated_at=EXCLUDED.updated_at, updated_by=EXCLUDED.updated_by",
            (key, stored, now_ts, int(admin_id)),
        )
    _load_admin_runtime_settings()


_admin_stats_cache: tuple[float, dict] | None = None
_ai_usage_admin_cache: tuple[float, dict] | None = None

_ai_health_lock = threading.Lock()
_ai_last_success: dict | None = None
_ai_last_error: dict | None = None
_ai_provider_stats: dict[str, dict] = {}
_user_flood_hits: dict[tuple[int, str], list[float]] = {}
_last_health_alert_ts: float = 0.0
_last_backup_ts: float = 0.0
_broadcast_jobs: dict[str, dict] = {}
_pending_chat_food: dict[str, dict] = {}

_inflight_ai: dict[str, asyncio.Future] = {}
_inflight_lock = threading.Lock()

_ai_cooldowns: dict[str, float] = {}
_channel_sub_cache: dict[int, tuple[float, bool]] = {}


def _is_provider_on_cooldown(key: str) -> bool:
    exp = _ai_cooldowns.get(key, 0.0)
    if exp <= 0.0:
        return False
    if time.monotonic() >= exp:
        _ai_cooldowns.pop(key, None)
        return False
    return True


def _set_provider_cooldown(key: str, seconds: float = AI_PROVIDER_COOLDOWN_SEC) -> None:
    _ai_cooldowns[key] = time.monotonic() + max(10.0, float(seconds))


async def _check_user_in_channel_cached(uid: int) -> bool:
    if not CHANNEL_ID:
        return False
    now_m = time.monotonic()
    cached = _channel_sub_cache.get(uid)
    if cached and now_m < cached[0]:
        return cached[1]
    ok = await _check_user_in_channel(uid)
    _channel_sub_cache[uid] = (now_m + 600.0, ok)
    return ok

_pool: ConnectionPool | None = None
_pool_lock = threading.Lock()
# During startup, collect static schema statements and execute them in one PostgreSQL round trip.
_schema_batch = threading.local()
_gamification_cache: dict[tuple[int, str], tuple[float, dict]] = {}
_gamification_cache_lock = threading.Lock()
_GAMIFICATION_CACHE_TTL_SEC = 30


def _invalidate_gamification_cache(uid: int) -> None:
    with _gamification_cache_lock:
        for key in [key for key in _gamification_cache if key[0] == int(uid)]:
            _gamification_cache.pop(key, None)


def _err(msg) -> str:
    cleaned = " ".join(str(msg).split())
    for secret in _ALL_SECRETS:
        cleaned = cleaned.replace(secret, "***")
    return cleaned[:240]


def _pg_sql(sql: str) -> str:
    return sql.replace("?", "%s")


def _get_pool() -> ConnectionPool:
    global _pool
    if _pool is not None and not _pool.closed:
        return _pool
    with _pool_lock:
        if _pool is None or _pool.closed:
            _pool = ConnectionPool(
                conninfo=DATABASE_URL,
                # Do not keep a minimum idle SSL socket alive indefinitely on
                # free Postgres plans; the provider may close it while the app sleeps.
                min_size=0,
                max_size=max(2, min(10, int(os.getenv("DB_POOL_MAX_SIZE", "5")))),
                timeout=8,
                max_waiting=20,
                check=ConnectionPool.check_connection,
                max_lifetime=900,
                max_idle=180,
                reconnect_timeout=15,
                num_workers=2,
                open=True,
                kwargs={"autocommit": False, "row_factory": dict_row, "connect_timeout": max(3, min(10, int(os.getenv("DB_CONNECT_TIMEOUT_SEC", "5"))))},
            )
    return _pool


def _close_pool():
    global _pool
    with _pool_lock:
        if _pool is not None and not _pool.closed:
            try:
                _pool.close()
            except Exception:
                pass
        _pool = None


def _run_in_conn(fn):
    pool = _get_pool()
    for attempt in range(2):
        try:
            with pool.connection() as conn:
                try:
                    res = fn(conn)
                    conn.commit()
                    return res
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise
        except psycopg.OperationalError as e:
            log.warning("PostgreSQL operational error (attempt %d): %s", attempt + 1, _err(e))
            if attempt == 1:
                raise
            try:
                pool.check()
            except Exception:
                pass
            time.sleep(0.3)


def run(sql, args=()):
    q = _pg_sql(sql)
    # init_db() only issues static DDL/migration statements and consumes no results.
    # Buffer them so a cold start does not pay one cross-region DB round trip per DDL.
    batch = getattr(_schema_batch, "statements", None)
    if batch is not None:
        if args:
            raise RuntimeError("Parameterized SQL is not supported inside the schema batch")
        batch.append(q)
        return []

    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(q, args)
            return [dict(r) for r in cur.fetchall()] if cur.description else []

    return _run_in_conn(_op)


def run_rc(sql, args=()):
    q = _pg_sql(sql)

    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(q, args)
            return cur.rowcount

    return _run_in_conn(_op)


async def arun(sql, args=()):
    return await asyncio.to_thread(run, sql, args)


async def arun_rc(sql, args=()):
    return await asyncio.to_thread(run_rc, sql, args)


def _collect_init_db_statements():
    run(
        """CREATE TABLE IF NOT EXISTS users(
        id BIGINT PRIMARY KEY,
        username TEXT DEFAULT '',
        name TEXT,
        sex TEXT,
        age INT,
        height DOUBLE PRECISION,
        weight DOUBLE PRECISION,
        act DOUBLE PRECISION,
        goal TEXT,
        kcal INT,
        p INT,
        f INT,
        c INT,
        pro_until BIGINT DEFAULT 0,
        ai_day TEXT DEFAULT '',
        ai_n INT DEFAULT 0,
        trial_month TEXT DEFAULT '',
        trial_used INT DEFAULT 0,
        pro_month TEXT DEFAULT '',
        pro_month_used INT DEFAULT 0,
        target_weight DOUBLE PRECISION,
        start_weight DOUBLE PRECISION,
        pace DOUBLE PRECISION DEFAULT 0.5,
        manual INT DEFAULT 0,
        extra_ai_credits INT DEFAULT 0,
        mealplan_credits INT DEFAULT 0,
        free_mealplan_used INT DEFAULT 0,
        workouts_per_week INT DEFAULT 2,
        workout_type TEXT DEFAULT 'mixed',
        food_pref TEXT DEFAULT 'balanced',
        ref_by BIGINT,
        ref_count INT DEFAULT 0,
        remind_hour INT DEFAULT 20,
        remind_on INT DEFAULT 0,
        reminders_consent INT NOT NULL DEFAULT 0,
        last_reminded TEXT DEFAULT '',
        tz_offset INT DEFAULT 180,
        created_at BIGINT DEFAULT 0,
        last_seen BIGINT DEFAULT 0,
        pro_exp_warn_3d INT DEFAULT 0,
        pro_exp_warn_0d INT DEFAULT 0,
        last_weekly_digest TEXT DEFAULT '',
        last_nudge_ts BIGINT DEFAULT 0,
        channel_subscribed INT DEFAULT 0,
        channel_prompt_shown INT DEFAULT 0
    )"""
    )
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT DEFAULT ''")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS created_at BIGINT DEFAULT 0")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_seen BIGINT DEFAULT 0")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS trial_month TEXT DEFAULT ''")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS trial_used INT DEFAULT 0")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_month TEXT DEFAULT ''")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_month_used INT DEFAULT 0")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS free_mealplan_used INT DEFAULT 0")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS workouts_per_week INT DEFAULT 2")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS workout_type TEXT DEFAULT 'mixed'")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS food_pref TEXT DEFAULT 'balanced'")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS allergies TEXT DEFAULT ''")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_exp_warn_3d INT DEFAULT 0")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_exp_warn_0d INT DEFAULT 0")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_weekly_digest TEXT DEFAULT ''")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_nudge_ts BIGINT DEFAULT 0")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS channel_subscribed INT DEFAULT 0")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS channel_prompt_shown INT DEFAULT 0")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS reminders_consent INT NOT NULL DEFAULT 0")
    run("ALTER TABLE users ALTER COLUMN remind_on SET DEFAULT 0")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS free_meal_copy_day TEXT DEFAULT ''")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_trial_used INT DEFAULT 0")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_trial_started_at BIGINT DEFAULT 0")
    run("CREATE INDEX IF NOT EXISTS ix_users_username ON users (LOWER(username))")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_blocked INT DEFAULT 0")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS free_ai_limit_override INT DEFAULT -1")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_ai_limit_override INT DEFAULT -1")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS ai_credit_limit_override INT NOT NULL DEFAULT -1")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS ai_daily_credit_limit_override INT NOT NULL DEFAULT -1")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS ai_photo_limit_override INT NOT NULL DEFAULT -1")
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS ai_disabled INT NOT NULL DEFAULT 0")

    run(
        """CREATE TABLE IF NOT EXISTS entries(
        id BIGSERIAL PRIMARY KEY,
        uid BIGINT,
        day TEXT,
        name TEXT,
        grams DOUBLE PRECISION,
        kcal DOUBLE PRECISION,
        p DOUBLE PRECISION,
        f DOUBLE PRECISION,
        c DOUBLE PRECISION,
        src TEXT,
        ts BIGINT,
        meal TEXT DEFAULT 'snack'
    )"""
    )
    run("CREATE INDEX IF NOT EXISTS ix_entries ON entries(uid, day)")
    run(
        """
        CREATE TABLE IF NOT EXISTS entry_batches(
            uid BIGINT NOT NULL,
            request_id TEXT NOT NULL,
            created_at BIGINT NOT NULL,
            PRIMARY KEY(uid, request_id)
        )
        """
    )
    run("CREATE INDEX IF NOT EXISTS ix_entry_batches_created_at ON entry_batches(created_at)")
    run(
        """
        CREATE TABLE IF NOT EXISTS conversion_events(
            event_id TEXT PRIMARY KEY,
            uid BIGINT NOT NULL,
            event_name TEXT NOT NULL,
            item_id TEXT DEFAULT '',
            source TEXT DEFAULT '',
            session_id TEXT DEFAULT '',
            created_at BIGINT NOT NULL
        )
        """
    )
    run("CREATE INDEX IF NOT EXISTS ix_conversion_events_created ON conversion_events(created_at DESC)")
    run("CREATE INDEX IF NOT EXISTS ix_conversion_events_name_created ON conversion_events(event_name,created_at DESC)")
    run(
        """
        CREATE TABLE IF NOT EXISTS user_attribution(
            uid BIGINT PRIMARY KEY,
            first_touch TEXT NOT NULL DEFAULT '',
            last_touch TEXT NOT NULL DEFAULT '',
            first_seen_at BIGINT NOT NULL,
            last_seen_at BIGINT NOT NULL
        )
        """
    )
    run("CREATE INDEX IF NOT EXISTS ix_user_attribution_first_touch ON user_attribution(first_touch)")

    run(
        """CREATE TABLE IF NOT EXISTS water(
        uid BIGINT,
        day TEXT,
        ml INT DEFAULT 0,
        burned_kcal INT DEFAULT 0,
        PRIMARY KEY(uid, day)
    )"""
    )
    run("ALTER TABLE water ADD COLUMN IF NOT EXISTS burned_kcal INT DEFAULT 0")

    run(
        """CREATE TABLE IF NOT EXISTS favs(
        id BIGSERIAL PRIMARY KEY,
        uid BIGINT,
        name TEXT,
        grams DOUBLE PRECISION,
        kcal DOUBLE PRECISION,
        p DOUBLE PRECISION,
        f DOUBLE PRECISION,
        c DOUBLE PRECISION
    )"""
    )

    run(
        """CREATE TABLE IF NOT EXISTS payments(
        charge_id TEXT PRIMARY KEY,
        uid BIGINT,
        item_id TEXT,
        stars INT DEFAULT 0,
        amount_rub DOUBLE PRECISION DEFAULT 0,
        provider TEXT DEFAULT 'stars',
        status TEXT DEFAULT 'succeeded',
        metadata_json TEXT DEFAULT '{}',
        ts BIGINT
    )"""
    )
    run("ALTER TABLE payments ADD COLUMN IF NOT EXISTS amount_rub DOUBLE PRECISION DEFAULT 0")
    run("ALTER TABLE payments ADD COLUMN IF NOT EXISTS provider TEXT DEFAULT 'stars'")
    run("ALTER TABLE payments ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'succeeded'")
    run("ALTER TABLE payments ADD COLUMN IF NOT EXISTS metadata_json TEXT DEFAULT '{}'")
    run("ALTER TABLE payments ADD COLUMN IF NOT EXISTS refunded_at BIGINT DEFAULT 0")
    run("CREATE INDEX IF NOT EXISTS ix_payments_ts ON payments(ts DESC)")
    run(
        """
        CREATE TABLE IF NOT EXISTS payment_orders(
            id BIGSERIAL PRIMARY KEY,
            uid BIGINT NOT NULL,
            request_id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            payment_method TEXT NOT NULL,
            amount_rub DOUBLE PRECISION NOT NULL,
            payment_id TEXT UNIQUE,
            confirmation_url TEXT,
            status TEXT NOT NULL DEFAULT 'creating',
            created_at BIGINT NOT NULL,
            updated_at BIGINT NOT NULL,
            UNIQUE(uid, request_id)
        )
        """
    )
    run("CREATE INDEX IF NOT EXISTS ix_payment_orders_uid_status ON payment_orders(uid,status,created_at DESC)")
    run("CREATE INDEX IF NOT EXISTS ix_payment_orders_payment_id ON payment_orders(payment_id)")
    run(
        """
        CREATE TABLE IF NOT EXISTS payment_refunds(
            refund_id TEXT PRIMARY KEY,
            payment_id TEXT NOT NULL,
            amount_rub NUMERIC(12,2) NOT NULL,
            currency TEXT NOT NULL DEFAULT 'RUB',
            status TEXT NOT NULL DEFAULT 'succeeded',
            created_at BIGINT NOT NULL
        )
        """
    )
    run("CREATE INDEX IF NOT EXISTS ix_payment_refunds_payment_id ON payment_refunds(payment_id)")

    run(
        """
        CREATE TABLE IF NOT EXISTS ai_requests(
            uid BIGINT NOT NULL,
            request_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'processing',
            response_json TEXT,
            quota_source TEXT NOT NULL DEFAULT '',
            quota_period TEXT NOT NULL DEFAULT '',
            lease_until BIGINT NOT NULL DEFAULT 0,
            attempts INT NOT NULL DEFAULT 0,
            payload_hash TEXT NOT NULL DEFAULT '',
            created_at BIGINT NOT NULL,
            updated_at BIGINT NOT NULL,
            PRIMARY KEY(uid, request_id)
        )
        """
    )
    run("ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS quota_source TEXT NOT NULL DEFAULT ''")
    run("ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS quota_period TEXT NOT NULL DEFAULT ''")
    run("ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS lease_until BIGINT NOT NULL DEFAULT 0")
    run("ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS attempts INT NOT NULL DEFAULT 0")
    run("ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS payload_hash TEXT NOT NULL DEFAULT ''")
    run("CREATE INDEX IF NOT EXISTS ix_ai_requests_updated ON ai_requests(updated_at)")
    run("CREATE INDEX IF NOT EXISTS ix_ai_requests_payload_hash ON ai_requests(uid,payload_hash,created_at DESC) WHERE payload_hash <> ''")
    run(
        """
        CREATE TABLE IF NOT EXISTS telegram_updates(
            update_id BIGINT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'processing',
            lease_until BIGINT NOT NULL,
            attempts INT NOT NULL DEFAULT 0,
            payload_json TEXT NOT NULL DEFAULT '{}',
            created_at BIGINT NOT NULL,
            updated_at BIGINT NOT NULL
        )
        """
    )
    run("ALTER TABLE telegram_updates ADD COLUMN IF NOT EXISTS payload_json TEXT NOT NULL DEFAULT '{}'") 
    run("CREATE INDEX IF NOT EXISTS ix_telegram_updates_lease ON telegram_updates(status, lease_until)")
    run_rc("DELETE FROM telegram_updates WHERE updated_at < ?", (int(time.time()) - 14 * 86400,))
    run(
        """
        CREATE TABLE IF NOT EXISTS request_rate_limits(
            uid BIGINT NOT NULL,
            bucket TEXT NOT NULL,
            window_started_at BIGINT NOT NULL,
            hits INT NOT NULL DEFAULT 0,
            updated_at BIGINT NOT NULL,
            PRIMARY KEY(uid,bucket)
        )
        """
    )
    run("CREATE INDEX IF NOT EXISTS ix_request_rate_limits_updated ON request_rate_limits(updated_at)")
    run_rc("DELETE FROM ai_requests WHERE updated_at < ?", (int(time.time()) - 30 * 86400,))
    run_rc("DELETE FROM request_rate_limits WHERE updated_at < ?", (int(time.time()) - 7 * 86400,))




    run(
        """CREATE TABLE IF NOT EXISTS weights(
        uid BIGINT,
        day TEXT,
        weight DOUBLE PRECISION,
        PRIMARY KEY(uid, day)
    )"""
    )

    run(
        """CREATE TABLE IF NOT EXISTS bot_logs(
        id BIGSERIAL PRIMARY KEY,
        ts BIGINT NOT NULL,
        level VARCHAR(10) NOT NULL DEFAULT 'INFO',
        uid BIGINT,
        event VARCHAR(64) NOT NULL,
        details VARCHAR(360) DEFAULT ''
    )"""
    )
    run("CREATE INDEX IF NOT EXISTS ix_bot_logs_ts ON bot_logs(ts DESC)")
    run("CREATE INDEX IF NOT EXISTS ix_bot_logs_level_ts ON bot_logs(level, ts DESC)")

    run(
        """CREATE TABLE IF NOT EXISTS support_requests(
        id BIGSERIAL PRIMARY KEY,
        uid BIGINT NOT NULL,
        username TEXT DEFAULT '',
        user_name TEXT DEFAULT '',
        category VARCHAR(24) DEFAULT 'general',
        message VARCHAR(800) NOT NULL,
        status VARCHAR(20) DEFAULT 'new',
        admin_note VARCHAR(400) DEFAULT '',
        created_at BIGINT NOT NULL,
        updated_at BIGINT NOT NULL
    )"""
    )
    run("CREATE INDEX IF NOT EXISTS ix_support_requests_status ON support_requests(status, created_at DESC)")

    run(
        """CREATE TABLE IF NOT EXISTS admin_actions(
        id BIGSERIAL PRIMARY KEY,
        ts BIGINT NOT NULL,
        admin_id BIGINT NOT NULL,
        target_uid BIGINT NOT NULL,
        action VARCHAR(32) NOT NULL,
        details VARCHAR(300) DEFAULT ''
    )"""
    )
    run("CREATE INDEX IF NOT EXISTS ix_admin_actions_target ON admin_actions(target_uid, ts DESC)")

    run(
        """CREATE TABLE IF NOT EXISTS user_combos(
        id BIGSERIAL PRIMARY KEY,
        uid BIGINT NOT NULL,
        title VARCHAR(80) NOT NULL,
        meal VARCHAR(20) DEFAULT 'snack',
        items_json TEXT NOT NULL,
        uses_count INT DEFAULT 0,
        created_at BIGINT NOT NULL
    )"""
    )
    run("CREATE INDEX IF NOT EXISTS ix_user_combos_uid ON user_combos(uid, id DESC)")

    run(
        """CREATE TABLE IF NOT EXISTS promocodes(
        code VARCHAR(40) PRIMARY KEY,
        reward_type VARCHAR(20) NOT NULL DEFAULT 'pro_days',
        reward_value INT NOT NULL DEFAULT 30,
        max_uses INT NOT NULL DEFAULT 1,
        used_count INT NOT NULL DEFAULT 0,
        expires_at BIGINT DEFAULT 0,
        is_active INT NOT NULL DEFAULT 1,
        created_by BIGINT DEFAULT 0,
        created_at BIGINT NOT NULL,
        new_users_only INT NOT NULL DEFAULT 0,
        personal_uid BIGINT NOT NULL DEFAULT 0
    )"""
    )
    run("ALTER TABLE promocodes ADD COLUMN IF NOT EXISTS new_users_only INT NOT NULL DEFAULT 0")
    run("ALTER TABLE promocodes ADD COLUMN IF NOT EXISTS personal_uid BIGINT NOT NULL DEFAULT 0")
    run("CREATE INDEX IF NOT EXISTS ix_promocodes_created ON promocodes(created_at DESC)")

    run(
        """CREATE TABLE IF NOT EXISTS promo_redemptions(
        id BIGSERIAL PRIMARY KEY,
        code VARCHAR(40) NOT NULL,
        uid BIGINT NOT NULL,
        redeemed_at BIGINT NOT NULL,
        UNIQUE(code, uid)
    )"""
    )
    run("CREATE INDEX IF NOT EXISTS ix_promo_redemptions_uid ON promo_redemptions(uid, redeemed_at DESC)")

    run(
        """CREATE TABLE IF NOT EXISTS pending_chat_food(
        token TEXT PRIMARY KEY,
        uid BIGINT NOT NULL,
        day TEXT NOT NULL,
        meal TEXT NOT NULL DEFAULT 'snack',
        src TEXT NOT NULL DEFAULT 'bot_chat',
        items_json TEXT NOT NULL,
        expires_at BIGINT NOT NULL
    )"""
    )
    run("CREATE INDEX IF NOT EXISTS ix_pending_chat_food_exp ON pending_chat_food(expires_at)")
    # Compact AI telemetry: one row per upstream call, no prompts or personal data.
    run("""CREATE TABLE IF NOT EXISTS ai_usage(
        id BIGSERIAL PRIMARY KEY,
        ts BIGINT NOT NULL,
        task VARCHAR(24) NOT NULL DEFAULT 'other',
        provider VARCHAR(40) NOT NULL DEFAULT 'AI Relay',
        model VARCHAR(120) DEFAULT '',
        prompt_tokens INT DEFAULT 0,
        completion_tokens INT DEFAULT 0,
        total_tokens INT DEFAULT 0,
        duration_ms INT DEFAULT 0,
        success INT NOT NULL DEFAULT 1,
        uid BIGINT DEFAULT 0,
        estimated_cost_usd DOUBLE PRECISION DEFAULT 0
    )""")
    run("ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS uid BIGINT DEFAULT 0")
    run("ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS estimated_cost_usd DOUBLE PRECISION DEFAULT 0")
    run("CREATE INDEX IF NOT EXISTS ix_ai_usage_ts ON ai_usage(ts DESC)")
    run("CREATE INDEX IF NOT EXISTS ix_ai_usage_uid_ts ON ai_usage(uid, ts DESC)")

    # Weighted AI billing schema. Keep startup migration idempotent so a deploy
    # cannot start the new billing code against a database missing its tables.
    run("ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_started_at BIGINT NOT NULL DEFAULT 0")
    run("""CREATE TABLE IF NOT EXISTS ai_periods(
        uid BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        period_key TEXT NOT NULL, tier TEXT NOT NULL CHECK(tier IN ('free','pro')),
        starts_at BIGINT NOT NULL, ends_at BIGINT NOT NULL,
        credits_granted INTEGER NOT NULL CHECK(credits_granted>=0),
        credits_used INTEGER NOT NULL DEFAULT 0 CHECK(credits_used>=0),
        spend_limit_usd NUMERIC(12,6) NOT NULL DEFAULT 0 CHECK(spend_limit_usd>=0),
        spend_reserved_usd NUMERIC(12,6) NOT NULL DEFAULT 0 CHECK(spend_reserved_usd>=0),
        spend_actual_usd NUMERIC(12,6) NOT NULL DEFAULT 0 CHECK(spend_actual_usd>=0),
        photo_operations_used INTEGER NOT NULL DEFAULT 0,
        daily_credits_used INTEGER NOT NULL DEFAULT 0, daily_key TEXT NOT NULL DEFAULT '',
        daily_operations_used INTEGER NOT NULL DEFAULT 0,
        created_at BIGINT NOT NULL, updated_at BIGINT NOT NULL,
        PRIMARY KEY(uid,period_key), CHECK(credits_used<=credits_granted)
    )""")
    run("CREATE INDEX IF NOT EXISTS ix_ai_periods_ends_at ON ai_periods(ends_at)")
    run("""CREATE TABLE IF NOT EXISTS ai_credit_ledger(
        id BIGSERIAL PRIMARY KEY, uid BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        event_id TEXT NOT NULL UNIQUE, period_key TEXT NOT NULL, operation TEXT NOT NULL,
        credits_delta INTEGER NOT NULL, metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at BIGINT NOT NULL
    )""")
    run("CREATE INDEX IF NOT EXISTS ix_ai_credit_ledger_uid_period ON ai_credit_ledger(uid,period_key,created_at DESC)")
    run("""CREATE TABLE IF NOT EXISTS ai_global_budget(
        month_key TEXT PRIMARY KEY, spend_limit_usd NUMERIC(12,6) NOT NULL,
        spend_reserved_usd NUMERIC(12,6) NOT NULL DEFAULT 0,
        spend_actual_usd NUMERIC(12,6) NOT NULL DEFAULT 0, updated_at BIGINT NOT NULL
    )""")
    run("""CREATE TABLE IF NOT EXISTS ai_daily_budget(
        day_key TEXT PRIMARY KEY, spend_limit_usd NUMERIC(12,6) NOT NULL,
        spend_reserved_usd NUMERIC(12,6) NOT NULL DEFAULT 0,
        spend_actual_usd NUMERIC(12,6) NOT NULL DEFAULT 0, updated_at BIGINT NOT NULL
    )""")
    for statement in (
        "ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS feature TEXT NOT NULL DEFAULT 'food_text'",
        "ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS tier TEXT NOT NULL DEFAULT 'free'",
        "ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS credits_reserved INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS reserved_cost_usd NUMERIC(12,6) NOT NULL DEFAULT 0",
        "ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS actual_cost_usd NUMERIC(12,6) NOT NULL DEFAULT 0",
        "ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS cache_hit BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE ai_requests ADD COLUMN IF NOT EXISTS settled_at BIGINT",
        "ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS request_id TEXT",
        "ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS feature TEXT NOT NULL DEFAULT 'unknown'",
        "ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS tier TEXT NOT NULL DEFAULT 'unknown'",
        "ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS cost_source TEXT NOT NULL DEFAULT 'unpriced'",
        "ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS billable BOOLEAN NOT NULL DEFAULT TRUE",
    ):
        run(statement)
    run("CREATE INDEX IF NOT EXISTS ix_ai_usage_request_id ON ai_usage(request_id)")

    # User-owned meal plans: drafts never replace the active plan until confirmed.
    run("""CREATE TABLE IF NOT EXISTS meal_plans(
        id TEXT PRIMARY KEY,
        uid BIGINT NOT NULL,
        plan_type VARCHAR(12) NOT NULL,
        status VARCHAR(12) NOT NULL DEFAULT 'draft',
        plan_json TEXT NOT NULL,
        preferences TEXT DEFAULT '',
        created_at BIGINT NOT NULL,
        confirmed_at BIGINT DEFAULT 0
    )""")
    run("CREATE INDEX IF NOT EXISTS ix_meal_plans_uid_status ON meal_plans(uid, status, created_at DESC)")
    run("CREATE UNIQUE INDEX IF NOT EXISTS ux_meal_plans_one_current ON meal_plans(uid) WHERE status='current'")
    run("CREATE UNIQUE INDEX IF NOT EXISTS ux_meal_plans_one_draft ON meal_plans(uid) WHERE status='draft'")
    run("""CREATE TABLE IF NOT EXISTS user_pantry(
        id BIGSERIAL PRIMARY KEY,
        uid BIGINT NOT NULL,
        name VARCHAR(120) NOT NULL,
        name_key VARCHAR(120) NOT NULL,
        grams DOUBLE PRECISION NOT NULL DEFAULT 0,
        updated_at BIGINT NOT NULL,
        UNIQUE(uid, name_key)
    )""")
    run("CREATE INDEX IF NOT EXISTS ix_user_pantry_uid ON user_pantry(uid, name_key)")
    run("""CREATE TABLE IF NOT EXISTS meal_plan_options(
        id BIGSERIAL PRIMARY KEY,
        uid BIGINT NOT NULL,
        plan_id TEXT NOT NULL,
        kind VARCHAR(20) NOT NULL,
        day_index INTEGER NOT NULL DEFAULT 0,
        meal_index INTEGER NOT NULL DEFAULT 0,
        item_index INTEGER NOT NULL DEFAULT 0,
        options_json TEXT NOT NULL,
        created_at BIGINT NOT NULL,
        UNIQUE(uid, plan_id, kind, day_index, meal_index, item_index)
    )""")
    # Persistent shared product catalogue: barcode hits survive app restarts and
    # are reused across all users instead of relying only on the process cache.
    run("""CREATE TABLE IF NOT EXISTS food_products(
        id BIGSERIAL PRIMARY KEY,
        barcode VARCHAR(14) UNIQUE,
        name VARCHAR(160) NOT NULL,
        brand VARCHAR(120) DEFAULT '',
        quantity VARCHAR(100) DEFAULT '',
        kcal_100 DOUBLE PRECISION NOT NULL DEFAULT 0,
        p_100 DOUBLE PRECISION NOT NULL DEFAULT 0,
        f_100 DOUBLE PRECISION NOT NULL DEFAULT 0,
        c_100 DOUBLE PRECISION NOT NULL DEFAULT 0,
        source VARCHAR(40) NOT NULL DEFAULT 'unknown',
        verified INT NOT NULL DEFAULT 0,
        created_at BIGINT NOT NULL,
        updated_at BIGINT NOT NULL
    )""")
    run("CREATE INDEX IF NOT EXISTS ix_food_products_name ON food_products(LOWER(name))")
    run("CREATE INDEX IF NOT EXISTS ix_food_products_updated ON food_products(updated_at DESC)")
    run("""CREATE TABLE IF NOT EXISTS broadcast_campaigns(
        job_id VARCHAR(24) PRIMARY KEY,
        admin_id BIGINT NOT NULL,
        audience VARCHAR(24) NOT NULL,
        message TEXT NOT NULL,
        photo_url TEXT DEFAULT '',
        button_text VARCHAR(64) DEFAULT '',
        button_url TEXT DEFAULT '',
        scheduled_at BIGINT DEFAULT 0,
        status VARCHAR(20) NOT NULL DEFAULT 'scheduled',
        total INT DEFAULT 0,
        processed INT DEFAULT 0,
        sent INT DEFAULT 0,
        failed INT DEFAULT 0,
        blocked INT DEFAULT 0,
        started_at BIGINT DEFAULT 0,
        finished_at BIGINT DEFAULT 0,
        error TEXT DEFAULT ''
    )""")
    run("ALTER TABLE broadcast_campaigns ADD COLUMN IF NOT EXISTS blocked INT DEFAULT 0")
    run("CREATE INDEX IF NOT EXISTS ix_broadcast_campaigns_due ON broadcast_campaigns(status, scheduled_at)")

    run("""CREATE TABLE IF NOT EXISTS admin_settings(
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at BIGINT NOT NULL,
        updated_by BIGINT NOT NULL DEFAULT 0
    )""")
    run("""CREATE TABLE IF NOT EXISTS gamification_events(
        id BIGSERIAL PRIMARY KEY,
        uid BIGINT NOT NULL,
        event_key VARCHAR(120) NOT NULL,
        xp INT NOT NULL DEFAULT 0,
        created_at BIGINT NOT NULL,
        UNIQUE(uid, event_key)
    )""")
    run("CREATE INDEX IF NOT EXISTS ix_gamification_events_uid ON gamification_events(uid, created_at DESC)")
    run("""CREATE TABLE IF NOT EXISTS achievement_unlocks(
        uid BIGINT NOT NULL,
        achievement_id VARCHAR(40) NOT NULL,
        unlocked_at BIGINT NOT NULL,
        PRIMARY KEY(uid, achievement_id)
    )""")
    run("CREATE INDEX IF NOT EXISTS ix_entries_uid_day_meal ON entries(uid, day, meal)")
    run("CREATE INDEX IF NOT EXISTS ix_entries_uid_ts_desc ON entries(uid, ts DESC)")
    run("CREATE INDEX IF NOT EXISTS ix_weights_uid_day_desc ON weights(uid, day DESC)")



def init_db():
    """Run the existing schema bootstrap as one atomic PostgreSQL script."""
    statements = []
    previous = getattr(_schema_batch, "statements", None)
    _schema_batch.statements = statements
    try:
        _collect_init_db_statements()
    finally:
        if previous is None:
            try:
                del _schema_batch.statements
            except AttributeError:
                pass
        else:
            _schema_batch.statements = previous

    if not statements:
        return

    script = ";\n".join(statement.rstrip().rstrip(";") for statement in statements) + ";"

    def _op(conn):
        with conn.cursor() as cur:
            # No bind parameters: psycopg uses PostgreSQL's simple-query protocol,
            # which accepts multiple statements in one network round trip.
            cur.execute(script, prepare=False)

    _run_in_conn(_op)

def ensure_db_ready(retries: int = 5, delay: float = 1.0):
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            init_db()
            _load_admin_runtime_settings()
            return
        except Exception as err:
            last_err = err
            if attempt < retries:
                log.warning("Database init retry %d/%d: %s", attempt, retries, _err(err))
                time.sleep(delay)
    if last_err is not None:
        raise last_err


# Database schema initialization is performed once in the FastAPI lifespan.
# Avoid opening/retrying the PostgreSQL pool during module import: Render health
# probes and worker startup must not wait through two complete migration passes.


def _cache_get(key: str):
    now = time.time()
    with _ai_cache_lock:
        entry = _ai_cache.get(key)
        if not entry:
            _ai_cache_counters["misses"] += 1
            return None
        exp, val = entry
        if now > exp:
            _ai_cache.pop(key, None)
            _ai_cache_counters["misses"] += 1
            return None
        _ai_cache_counters["hits"] += 1
        return val


def _cache_set(key: str, val):
    with _ai_cache_lock:
        if len(_ai_cache) > 2000:
            oldest_keys = sorted(_ai_cache.keys(), key=lambda k: _ai_cache[k][0])[:300]
            for ok in oldest_keys:
                _ai_cache.pop(ok, None)
        _ai_cache[key] = (time.time() + AI_CACHE_TTL, val)


def _record_ai_success(provider_label: str, model_name: str, mode: str = "text"):
    now_ts = int(time.time())
    key = f"{provider_label} ({model_name})"
    with _ai_health_lock:
        st = _ai_provider_stats.setdefault(
            key, {"ok": 0, "err": 0, "last_ok": 0, "last_err": 0, "last_err_msg": ""}
        )
        st["ok"] += 1
        st["last_ok"] = now_ts
        global _ai_last_success
        _ai_last_success = {"provider": provider_label, "model": model_name, "mode": mode, "ts": now_ts}


def _record_ai_error(provider_label: str, model_name: str, err_msg: str, mode: str = "text"):
    now_ts = int(time.time())
    clean_msg = _err(err_msg)
    key = f"{provider_label} ({model_name})"
    with _ai_health_lock:
        st = _ai_provider_stats.setdefault(
            key, {"ok": 0, "err": 0, "last_ok": 0, "last_err": 0, "last_err_msg": ""}
        )
        st["err"] += 1
        st["last_err"] = now_ts
        st["last_err_msg"] = clean_msg
        global _ai_last_error
        _ai_last_error = {
            "provider": provider_label,
            "model": model_name,
            "mode": mode,
            "error": clean_msg,
            "ts": now_ts,
        }


MAX_FLOOD_TRACKED_USERS = 10000
MAX_BROADCAST_JOBS = 100


def _prune_broadcast_jobs():
    while len(_broadcast_jobs) > MAX_BROADCAST_JOBS:
        oldest_key = next(iter(_broadcast_jobs.keys()), None)
        if oldest_key is None:
            break
        _broadcast_jobs.pop(oldest_key, None)


def check_flood(uid: int, bucket: str = "ai") -> bool:
    if not uid or uid in ADMIN_IDS:
        return True
    now_ts = int(time.time())
    clean_bucket = str(bucket or "ai")[:48]
    # Telemetry emits small bursts (e.g. paywall + payment-click events).
    # Keep abuse protection, but do not drop legitimate funnel events at the AI limit.
    bucket_limit = 30 if clean_bucket == "conversion_event" else FLOOD_MAX_HITS

    # A single PostgreSQL upsert makes the limit atomic across workers/instances.
    try:
        def _op(conn):
            with conn.cursor() as cur:
                cur.execute(
                    _pg_sql(
                        "INSERT INTO request_rate_limits(uid,bucket,window_started_at,hits,updated_at) "
                        "VALUES(?,?,?,1,?) "
                        "ON CONFLICT(uid,bucket) DO UPDATE SET "
                        "hits=CASE WHEN request_rate_limits.window_started_at < ? THEN 1 "
                        "ELSE request_rate_limits.hits+1 END, "
                        "window_started_at=CASE WHEN request_rate_limits.window_started_at < ? "
                        "THEN EXCLUDED.window_started_at ELSE request_rate_limits.window_started_at END, "
                        "updated_at=EXCLUDED.updated_at RETURNING hits"
                    ),
                    (
                        int(uid), clean_bucket, now_ts, now_ts,
                        now_ts - FLOOD_WINDOW_SEC, now_ts - FLOOD_WINDOW_SEC,
                    ),
                )
                row = cur.fetchone()
                return int(row["hits"] or 0) if row else bucket_limit + 1

        hits = int(_run_in_conn(_op))
        return hits <= bucket_limit
    except Exception as exc:
        # If Neon is temporarily unavailable, retain a local emergency limiter.
        log.warning("Persistent rate limiter unavailable; using process-local fallback: %s", _err(exc))
        now = time.monotonic()
        k = (int(uid), clean_bucket)
        with _ai_health_lock:
            arr = [t for t in _user_flood_hits.get(k, []) if now - t <= FLOOD_WINDOW_SEC]
            if len(arr) >= bucket_limit:
                _user_flood_hits[k] = arr
                return False
            arr.append(now)
            _user_flood_hits[k] = arr
            if len(_user_flood_hits) > MAX_FLOOD_TRACKED_USERS:
                stale = [key for key, values in _user_flood_hits.items()
                         if not values or now - values[-1] > FLOOD_WINDOW_SEC]
                for key in stale[:len(_user_flood_hits) - MAX_FLOOD_TRACKED_USERS]:
                    _user_flood_hits.pop(key, None)
            return True


def _normalize_username(raw_username: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "", (raw_username or "").lstrip("@").strip())
    return cleaned[:40]


def _sanitize_name(raw_name: str, fallback: str = "Друг") -> str:
    cleaned = re.sub(r"\s+", " ", (raw_name or "").strip())
    return cleaned[:60] if cleaned else fallback


def db_log(level: str, event: str, details: str = "", uid: int | None = None):
    try:
        lvl = (level or "INFO").upper()[:10]
        ev = (event or "event")[:64]
        det = _err(details)[:350]
        run(
            "INSERT INTO bot_logs(ts, level, uid, event, details) VALUES(?,?,?,?,?)",
            (int(time.time()), lvl, uid, ev, det),
        )
    except Exception:
        pass


async def adb_log(level: str, event: str, details: str = "", uid: int | None = None):
    await asyncio.to_thread(db_log, level, event, details, uid)


def prune_old_logs():
    try:
        cutoff = int(time.time()) - LOG_RETENTION_DAYS * 86400
        deleted_old = run_rc("DELETE FROM bot_logs WHERE ts < ?", (cutoff,))
        deleted_cap = run_rc(
            "DELETE FROM bot_logs WHERE id IN (SELECT id FROM bot_logs ORDER BY ts DESC OFFSET ?)",
            (LOG_MAX_ROWS,),
        )
        if deleted_old or deleted_cap:
            log.info("Pruned bot_logs: old=%d, cap=%d", deleted_old, deleted_cap)
    except Exception as e:
        log.warning("prune_old_logs failed: %s", _err(e))


def get_user(uid, name="", ref_by=None, username="", return_ref_rewarded: bool = False):
    safe_name = _sanitize_name(name, "")
    clean_un = _normalize_username(username)
    now_ts = int(time.time())

    def _op(conn):
        ref_rewarded_to = None
        created = False
        with conn.cursor() as cur:
            cur.execute(_pg_sql("SELECT * FROM users WHERE id=? FOR UPDATE"), (int(uid),))
            existing = cur.fetchone()
            if not existing:
                valid_ref = None
                if ref_by and int(ref_by) != int(uid):
                    cur.execute(_pg_sql("SELECT id FROM users WHERE id=? FOR UPDATE"), (int(ref_by),))
                    if cur.fetchone():
                        valid_ref = int(ref_by)
                cur.execute(
                    _pg_sql(
                        "INSERT INTO users(id,username,name,extra_ai_credits,ref_by,created_at,last_seen) "
                        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING"
                    ),
                    (int(uid), clean_un, safe_name, 5 if valid_ref else 0, valid_ref, now_ts, now_ts),
                )
                created = cur.rowcount > 0
                if created and valid_ref:
                    cur.execute(
                        _pg_sql(
                            "UPDATE users SET extra_ai_credits=COALESCE(extra_ai_credits,0)+5, "
                            "ref_count=COALESCE(ref_count,0)+1 WHERE id=?"
                        ),
                        (valid_ref,),
                    )
                    ref_rewarded_to = valid_ref
            else:
                updates, params = [], []
                if safe_name and not (existing.get("name") or "").strip():
                    updates.append("name=?")
                    params.append(safe_name)
                if clean_un and clean_un != (existing.get("username") or ""):
                    updates.append("username=?")
                    params.append(clean_un)
                if now_ts - int(existing.get("last_seen") or 0) > 900:
                    updates.append("last_seen=?")
                    params.append(now_ts)
                if updates:
                    params.append(int(uid))
                    cur.execute(_pg_sql(f"UPDATE users SET {', '.join(updates)} WHERE id=?"), tuple(params))
            cur.execute(_pg_sql("SELECT * FROM users WHERE id=?"), (int(uid),))
            row = cur.fetchone()
            if not row:
                raise RuntimeError("User row missing after registration transaction")
            return dict(row), ref_rewarded_to, created

    u_res, ref_rewarded_to, created = _run_in_conn(_op)
    if created:
        db_log("INFO", "user_registered", f"@{clean_un or '-'} {safe_name}".strip(), uid=uid)
    if return_ref_rewarded:
        return u_res, ref_rewarded_to
    return u_res


def auth(init: str) -> dict:
    try:
        if not init or not isinstance(init, str):
            raise ValueError
        data = dict(parse_qsl(init, keep_blank_values=True))
        got = data.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(hmac.new(key, check.encode(), hashlib.sha256).hexdigest(), got):
            raise ValueError
        auth_date = int(data["auth_date"])
        now_ts = int(time.time())
        max_auth_age = max(60, int(os.getenv("TELEGRAM_INIT_DATA_MAX_AGE_SEC", "7200")))
        if now_ts - auth_date > max_auth_age or auth_date > now_ts + 60:
            raise ValueError
        user_data = json.loads(data["user"])
        user_data["_start_param"] = str(data.get("start_param") or "")[:64]
        user_id = int(user_data.get("id") or 0)
        if user_id:
            # The AI endpoint skips this duplicate lookup only while its user row
            # is being loaded immediately afterwards; every other route keeps the
            # original early block check.
            if not _skip_auth_block_check.get():
                blocked_rows = run("SELECT is_blocked FROM users WHERE id=? LIMIT 1", (user_id,))
                if blocked_rows and int(blocked_rows[0].get("is_blocked") or 0) == 1:
                    raise HTTPException(403, "Доступ к SnapEat временно ограничен. Обратитесь в поддержку.")
            _current_ai_uid.set(user_id)
        return user_data
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(401, "Откройте приложение из Telegram")


def require_admin(init: str) -> dict:
    tu = auth(init)
    uid = int(tu.get("id") or 0)
    if not ADMIN_IDS or uid not in ADMIN_IDS:
        db_log("WARNING", "admin_access_denied", f"@{tu.get('username') or '-'}", uid=uid)
        raise HTTPException(403, "Доступ запрещён")
    return tu


def calc_norms(
    sex: str,
    age: int,
    height: float,
    weight: float,
    act: float,
    goal: str,
    pace: float = 0.5,
    workouts_per_week: int = 2,
    workout_type: str = "mixed",
    food_pref: str = "balanced",
):
    bmr = 10.0 * weight + 6.25 * height - 5.0 * age + (5.0 if sex == "m" else -161.0)
    workout_bonus = max(0, min(int(workouts_per_week or 0), 14)) * (
        28.0 if workout_type == "cardio" else 22.0 if workout_type == "strength" else 20.0
    )
    goal_mult = {"lose": -1.0, "keep": 0.0, "gain": 1.0}[goal]
    kcal = (bmr * act) + workout_bonus + (goal_mult * float(pace) * 1100.0)
    min_kcal = 1500.0 if sex == "m" else 1200.0
    kcal = max(kcal, min_kcal)

    protein_mult = {"lose": 2.0, "keep": 1.6, "gain": 1.85}[goal]
    if workout_type == "strength" or int(workouts_per_week or 0) >= 4:
        protein_mult += 0.15
    if food_pref == "high_protein":
        protein_mult += 0.2
    p = max(40.0, weight * protein_mult)

    fat_mult = 1.05 if food_pref == "low_carb" else (0.92 if food_pref == "low_sweet" else 0.9)
    f = max(25.0, weight * fat_mult)

    c = max((kcal - p * 4.0 - f * 9.0) / 4.0, 0.0)
    if food_pref == "low_carb":
        c = min(c, max(60.0, (kcal * 0.25) / 4.0))
        f = max(f, (kcal - p * 4.0 - c * 4.0) / 9.0)

    return {"kcal": round(kcal), "p": round(p), "f": round(f), "c": round(c)}


def water_goal(weight, workouts_per_week=0):
    base = (weight or 66) * 30.0
    extra = min(max(int(workouts_per_week or 0), 0), 10) * 100.0
    return int(min(max(round((base + extra) / 50.0) * 50, 1500), 4200))


FOODS = [
    ("Куриная грудка варёная", 165, 31, 3.6, 0, 150),
    ("Творог 5%", 121, 17, 5, 1.8, 150),
    ("Греческий йогурт", 60, 10, 0.4, 4, 200),
    ("Яйца варёные", 155, 13, 11, 1.1, 110),
    ("Тунец в собственном соку", 116, 26, 1, 0, 100),
    ("Лосось запечённый", 208, 20, 13, 0, 120),
    ("Говядина тушёная", 190, 27, 9, 0, 120),
    ("Гречка варёная", 110, 4, 1, 21, 200),
    ("Рис варёный", 130, 2.7, 0.3, 28, 200),
    ("Овсянка на воде", 71, 2.5, 1.5, 12, 250),
    ("Банан", 89, 1.1, 0.3, 23, 120),
    ("Яблоко", 52, 0.3, 0.2, 14, 180),
    ("Миндаль", 579, 21, 50, 22, 30),
    ("Авокадо", 160, 2, 15, 9, 100),
    ("Арахисовая паста", 588, 25, 50, 20, 20),
    ("Цельнозерновой хлеб", 247, 13, 4, 41, 60),
    ("Кефир 1%", 40, 3, 1, 4, 250),
    ("Огурцы и помидоры", 18, 0.9, 0.2, 3.5, 200),
    ("Протеиновый батончик", 340, 32, 11, 28, 60),
    ("Протеин сывороточный", 380, 76, 6, 7, 30),
    ("Сыр сулугуни", 290, 20, 22, 0, 40),
    ("Индейка филе запечённое", 135, 27, 2.5, 0, 150),
]
QUICK = {
    "Греческий йогурт",
    "Творог 5%",
    "Банан",
    "Яблоко",
    "Миндаль",
    "Авокадо",
    "Кефир 1%",
    "Тунец в собственном соку",
    "Арахисовая паста",
    "Огурцы и помидоры",
    "Протеиновый батончик",
    "Сыр сулугуни",
}


def suggest(rem, mode="", seed=0):
    if rem["kcal"] < 70:
        return []
    rnd, out = random.Random(seed), []
    for name, k, p, f, c, port in FOODS:
        if (mode == "quick" and name not in QUICK) or (mode == "light" and k > 100):
            continue
        cap = min(rem["kcal"], 220) if mode == "light" else rem["kcal"]
        g = min(port, int(cap / k * 100 // 10 * 10))
        if g < 20:
            continue
        m = {"kcal": k * g / 100, "p": p * g / 100, "f": f * g / 100, "c": c * g / 100}
        gain = (
            (6 if mode == "protein" else 3) * min(m["p"], max(rem["p"], 0))
            + min(m["f"], max(rem["f"], 0))
            + min(m["c"], max(rem["c"], 0))
        )
        over = (
            3 * max(m["p"] - rem["p"], 0)
            + 3 * max(m["f"] - rem["f"], 0)
            + 2 * max(m["c"] - rem["c"], 0)
        )
        out.append((
            gain - over + (rnd.random() * 5 if seed else 0),
            {"name": name, "grams": g, **{x: round(v, 1) for x, v in m.items()}},
        ))
    out.sort(key=lambda t: -t[0])
    return [o for sc, o in out[:6] if sc > 0]


PROMPT_FOOD = (
    "Ты нутрициолог-аналитик. Распознавай обычные названия продуктов и блюд даже в коротких запросах вида «пельмени 200 г»; не требуй полного предложения и не возвращай пустой список, если продукт однозначно узнаваем. Распознай ВСЕ блюда и продукты из текста или по фото "
    "(включая каждый компонент на тарелке отдельно) либо считай таблицу пищевой ценности с этикетки. "
    "Правила расчёта: "
    "1) Указывай реальный вес порции в граммах (`grams`). Если на этикетке КБЖУ даны на 100 г и известен вес упаковки/порции, пересчитай пропорционально весу; если вес порции не указан, ставь `grams: 100`. "
    "2) КБЖУ (`kcal`, `p`, `f`, `c` в граммах) указывай строго на указанный в `grams` вес, а не на 100 г (если `grams` != 100). "
    "3) Проверь энергетический баланс: `kcal` должно соответствовать `p*4 + f*9 + c*4` (допуск ±15%). "
    'Ответ — строго JSON без markdown: {"items":[{"name":"...","grams":0,"kcal":0,"p":0,"f":0,"c":0}],"confidence":0.0,"needs_clarification":false}. '
    'confidence — общая уверенность от 0 до 1. needs_clarification=true, если блюдо/порция/этикетка неоднозначны. '
    'Если еды или данных нет — {"items":[],"confidence":0,"needs_clarification":true}. Названия на русском.'
)

PROMPT_FOOD_VISION = (
    "Ты анализируешь фото еды для дневника питания. Используй одновременно изображение и текст пользователя, "
    "если он приложен. Распознавай только то, что действительно видно или прямо указано пользователем. "
    "Не выдумывай скрытые ингредиенты, масло, сахар, соусы, жирность или способ приготовления. "
    "Разделяй тарелку на отдельные продукты только если компоненты визуально различимы; не дублируй один и тот же продукт "
    "как часть блюда и отдельную позицию. Если это единое смешанное блюдо, верни одну позицию с понятным названием. "
    "Оценивай вес порции осторожно, учитывая видимый размер посуды и объём еды; не создавай ложную точность. "
    "Если размер порции нельзя надёжно оценить, используй 100 г как нейтральную базу и поставь needs_clarification=true. "
    "Если пользователь указал граммовку, она важнее визуальной оценки. "
    "КБЖУ указывай строго на вес из grams; не подменяй значения на 100 г значениями всей порции. "
    "Проверь энергетический баланс: kcal должно быть близко к p*4 + f*9 + c*4 (допуск ±15%). "
    'Ответ — строго JSON без markdown: {"items":[{"name":"...","grams":0,"kcal":0,"p":0,"f":0,"c":0}],"confidence":0.0,"needs_clarification":false}. '
    "confidence — общая уверенность от 0 до 1. Если блюдо, ингредиенты или размер порции неоднозначны, снижай confidence и ставь needs_clarification=true. "
    'Если на фото нет еды или изображение не позволяет распознать продукт — {"items":[],"confidence":0,"needs_clarification":true}. '
    "Названия на русском."
)

PROMPT_FOOD_LABEL = (
    "Ты эксперт по чтению этикеток и таблиц пищевой ценности. Считай с фото состав/таблицу КБЖУ. "
    "Если на этикетке указаны значения на 100 г, а в запросе или на упаковке указан вес порции/упаковки — пересчитай КБЖУ строго на этот вес (`grams`). "
    "Если вес порции не указан — верни значения на 100 г (`grams: 100`). "
    "Проверь согласованность калорий с БЖУ (`p*4 + f*9 + c*4`). "
    'Ответ — строго JSON без markdown: {"items":[{"name":"...","grams":0,"kcal":0,"p":0,"f":0,"c":0}],"confidence":0.0,"needs_clarification":false}. '
    'confidence — общая уверенность от 0 до 1. Если цифры не читаются или вес неизвестен, needs_clarification=true. '
    'Если этикетка нечитаема — {"items":[],"confidence":0,"needs_clarification":true}. Названия на русском.'
)

PROMPT_MEALPLAN = (
    "Составь сбалансированное меню из простых доступных продуктов с точными граммовками под целевые КБЖУ и пожелания. "
    "Проверь, чтобы сумма КБЖУ всех блюд совпадала с дневной целью, а калории каждого блюда соответствовали БЖУ. "
    'Ответ — строго JSON без markdown: {"meals":[{"meal":"breakfast|lunch|dinner|snack","title":"...","items":[{"name":"...","grams":0,"kcal":0,"p":0,"f":0,"c":0}]}],"tip":"..."}. '
    "Названия на русском."
)


class Item(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    grams: float = Field(0, ge=0, le=5000)
    kcal: float = Field(ge=0, le=5000)
    p: float = Field(0, ge=0, le=500)
    f: float = Field(0, ge=0, le=500)
    c: float = Field(0, ge=0, le=1000)

    @model_validator(mode="after")
    def _normalize_item(self):
        self.name = re.sub(r"\s+", " ", self.name.strip())
        if not self.name:
            raise ValueError("Название продукта не может быть пустым")
        self.grams = round(float(self.grams or 0), 1)
        self.p = round(float(self.p or 0), 1)
        self.f = round(float(self.f or 0), 1)
        self.c = round(float(self.c or 0), 1)
        k = float(self.kcal or 0)
        if k <= 0 and (self.p > 0 or self.f > 0 or self.c > 0):
            k = min(5000.0, self.p * 4.0 + self.f * 9.0 + self.c * 4.0)
        self.kcal = round(k, 1)
        return self


def split_image(image: str):
    if not image or not isinstance(image, str):
        raise HTTPException(400, "Некорректное изображение")
    raw = image.strip()
    mime = "image/jpeg"
    if raw.startswith("data:"):
        head, sep, b64_part = raw.partition(",")
        if not sep:
            raise HTTPException(400, "Неверный формат data URL изображения")
        m = head[5:].split(";")[0].strip().lower()
        m = "image/jpeg" if m == "image/jpg" else m
        if m not in IMG_MIME:
            raise HTTPException(400, "Поддерживаются только изображения JPEG, PNG, WEBP или GIF")
        mime = m
        raw = b64_part.strip()

    cleaned_b64 = re.sub(r"\s+", "", raw)
    if not cleaned_b64 or not re.fullmatch(r"[A-Za-z0-9+/=]+", cleaned_b64):
        raise HTTPException(400, "Некорректные base64-данные изображения")
    try:
        decoded = base64.b64decode(cleaned_b64, validate=True)
    except Exception:
        raise HTTPException(400, "Не удалось декодировать изображение")
    if not decoded or len(decoded) < 16:
        raise HTTPException(400, "Файл изображения слишком мал или повреждён")
    if len(decoded) > MAX_IMAGE_BYTES:
        raise HTTPException(400, "Размер изображения превышает допустимый лимит (3 МБ)")
    return mime, cleaned_b64


def compress_food_image_bytes(
    raw_bytes: bytes,
    max_side: int = 1024,
    jpeg_quality: int = 75,
) -> tuple[str, str]:
    """Сжимает фото перед отправкой в ИИ; возвращает (base64_str, mime)."""
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode != "RGB":
                img = img.convert("RGB")
            w, h = img.size
            longest = max(w, h)
            if longest > max_side:
                scale = max_side / float(longest)
                img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=jpeg_quality, optimize=True, progressive=True)
            return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"
    except Exception as exc:
        # Never label original PNG/WEBP/GIF bytes as JPEG: that corrupts the
        # vision payload and turns a recoverable bad image into a provider error.
        raise ValueError("Не удалось прочитать или подготовить изображение. Выберите другое фото.") from exc


def _num_from_val(val, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        return float(val)
    s = re.sub(r"[^0-9.\-+]", "", str(val).strip().replace(",", "."))
    if not s or s in (".", "-", "+"):
        return default
    try:
        return float(s)
    except Exception:
        return default


def _repair_json_text(text: str) -> str:
    s = (text or "").strip()
    s = re.sub(r"```(?:json)?", "", s, flags=re.I).replace("```", "").strip()
    s = s.replace("\u201c", '"').replace("\u201d", '"').replace("\u2019", "'")
    return re.sub(r",\s*([}\]])", r"\1", s)


def _extract_json_obj(raw: str) -> dict:
    cleaned = _repair_json_text(raw)
    if not cleaned:
        raise ValueError("Empty response")

    candidates = [cleaned]
    start_idx = cleaned.find("{")
    end_idx = cleaned.rfind("}")
    if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
        candidates.append(_repair_json_text(cleaned[start_idx : end_idx + 1]))

    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, list):
                return {"items": parsed}
        except Exception:
            open_braces = cand.count("{") - cand.count("}")
            open_brackets = cand.count("[") - cand.count("]")
            if open_braces >= 0 and open_brackets >= 0:
                repaired = _repair_json_text(cand + ("]" * open_brackets) + ("}" * open_braces))
                try:
                    parsed = json.loads(repaired)
                    if isinstance(parsed, dict):
                        return parsed
                    if isinstance(parsed, list):
                        return {"items": parsed}
                except Exception:
                    pass

    collected = []
    for m_txt in re.findall(r"\{[^{}]*\}", cleaned):
        try:
            d = json.loads(_repair_json_text(m_txt))
            if isinstance(d, dict) and ("name" in d or "title" in d or "kcal" in d):
                collected.append(d)
        except Exception:
            continue
    if collected:
        return {"items": collected}

    raise ValueError("JSON object not found")


def scale_item_by_grams(item: dict, new_grams: float) -> dict:
    """Точный пересчёт КБЖУ пропорционально изменению веса в граммах."""
    old_g = float(item.get("grams") or 0)
    target_g = round(min(5000.0, max(1.0, float(new_grams or 0))), 1)
    if old_g <= 0:
        out = dict(item)
        out["grams"] = target_g
        return out
    ratio = target_g / old_g
    p = round(float(item.get("p") or 0) * ratio, 1)
    f = round(float(item.get("f") or 0) * ratio, 1)
    c = round(float(item.get("c") or 0) * ratio, 1)
    raw_kcal = float(item.get("kcal") or 0) * ratio
    macro_kcal = p * 4.0 + f * 9.0 + c * 4.0
    if raw_kcal <= 0 and macro_kcal > 0:
        raw_kcal = macro_kcal
    return Item(
        name=str(item.get("name") or "Продукт"),
        grams=target_g,
        kcal=round(min(5000.0, max(0.0, raw_kcal)), 1),
        p=min(500.0, max(0.0, p)),
        f=min(500.0, max(0.0, f)),
        c=min(1000.0, max(0.0, c)),
    ).model_dump()


def _normalize_ai_item(raw_item: dict, fallback_name: str = "") -> dict | None:
    if not isinstance(raw_item, dict):
        return None
    name = str(
        raw_item.get("name")
        or raw_item.get("title")
        or raw_item.get("dish")
        or raw_item.get("food")
        or fallback_name
        or ""
    ).strip()
    name = re.sub(r"\s+", " ", name)[:120]
    if not name:
        return None

    grams = _num_from_val(
        raw_item.get("grams") if "grams" in raw_item else raw_item.get("weight_g"), 100.0
    )
    grams = min(5000.0, max(1.0, grams if grams > 0 else 100.0))

    p = min(500.0, max(0.0, _num_from_val(raw_item.get("p") if "p" in raw_item else raw_item.get("protein"), 0.0)))
    f = min(500.0, max(0.0, _num_from_val(raw_item.get("f") if "f" in raw_item else raw_item.get("fat"), 0.0)))
    c = min(1000.0, max(0.0, _num_from_val(raw_item.get("c") if "c" in raw_item else raw_item.get("carbs"), 0.0)))
    kcal = _num_from_val(raw_item.get("kcal") if "kcal" in raw_item else raw_item.get("calories"), 0.0)

    if any(k in raw_item for k in ("kcal_100", "p_100", "f_100", "c_100")) and grams != 100.0:
        ratio = grams / 100.0
        p = min(500.0, max(0.0, _num_from_val(raw_item.get("p_100"), p / ratio) * ratio))
        f = min(500.0, max(0.0, _num_from_val(raw_item.get("f_100"), f / ratio) * ratio))
        c = min(1000.0, max(0.0, _num_from_val(raw_item.get("c_100"), c / ratio) * ratio))
        kcal = _num_from_val(raw_item.get("kcal_100"), kcal / ratio) * ratio

    macro_kcal = p * 4.0 + f * 9.0 + c * 4.0
    if kcal <= 0 and macro_kcal > 0:
        kcal = macro_kcal
    elif macro_kcal > 0 and abs(kcal - macro_kcal) > max(40.0, macro_kcal * 0.30):
        kcal = macro_kcal
    kcal = min(5000.0, max(0.0, kcal))

    return Item(name=name, grams=grams, kcal=kcal, p=p, f=f, c=c).model_dump()


def _model_candidates() -> list[str]:
    seen, out = set(), []
    for m in [AI_MODEL, *AI_FALLBACK_MODELS]:
        if m and m not in seen:
            seen.add(m)
            out.append(m)
    return out


def _normalize_chat_completions_url(url: str) -> str:
    clean_url = (url or "").strip().strip('"').strip("'")
    if clean_url and not clean_url.startswith(("http://", "https://")):
        clean_url = "https://" + clean_url.lstrip("/")
    if not clean_url:
        return ""
    clean_url = clean_url.rstrip("/")
    if not clean_url.endswith("/chat/completions") and (
        clean_url.endswith(("/v1", "/openai/v1")) or "/api/v1" in clean_url
    ):
        clean_url += "/chat/completions"
    return clean_url


def _normalize_relay_ask_url(url: str) -> str:
    clean_url = (url or "").strip().strip('"').strip("'")
    if not clean_url:
        return ""
    if not clean_url.startswith(("http://", "https://")):
        clean_url = "https://" + clean_url.lstrip("/")
    clean_url = clean_url.rstrip("/")
    if clean_url.endswith("/v1/ask"):
        return clean_url
    if clean_url.endswith("/v1"):
        return clean_url + "/ask"
    return clean_url + "/v1/ask"


@asynccontextmanager
async def _ai_billing_context(request_id: str, feature: str, tier: str):
    tokens = (
        _current_ai_request_id.set(str(request_id or "")),
        _current_ai_feature.set(str(feature or "unknown")),
        _current_ai_tier.set(str(tier or "unknown")),
    )
    try:
        yield
    finally:
        _current_ai_tier.reset(tokens[2])
        _current_ai_feature.reset(tokens[1])
        _current_ai_request_id.reset(tokens[0])


async def _await_billed_ai(request_id: str, feature: str, tier: str, awaitable):
    async with _ai_billing_context(request_id, feature, tier):
        return await awaitable


async def _record_ai_usage(task: str, model: str, usage: dict | None, duration_ms: int, success: bool = True, provider: str = "AI"):
    """Best-effort per-user token and estimated-cost telemetry."""
    usage = usage or {}
    prompt_tokens = max(0, int(usage.get("prompt_tokens") or 0))
    completion_tokens = max(0, int(usage.get("completion_tokens") or 0))
    input_rate = _get_admin_float_setting("input_cost_usd_per_1m", 0.0)
    output_rate = _get_admin_float_setting("output_cost_usd_per_1m", 0.0)
    request_id = str(_current_ai_request_id.get() or "")[:64]
    feature = str(_current_ai_feature.get() or "unknown")[:48]
    tier = str(_current_ai_tier.get() or "unknown")[:16]
    # The configured rates are specifically for direct ProxyAPI Qwen Flash.
    # Relay, Gemini, Groq, OpenRouter and other routes must not inherit them:
    # without provider-specific prices, settlement uses the conservative reserve.
    priced_models = {str(PROXYAPI_TEXT_MODEL or "").strip().lower(),
                     str(PROXYAPI_VISION_MODEL or "").strip().lower()}
    model_key = str(model or "").strip().lower()
    provider_key = str(provider or "").strip().lower()
    has_token_usage = prompt_tokens > 0 or completion_tokens > 0
    is_priced_route = provider_key.startswith("proxyapi direct") and model_key in priced_models
    is_priced = bool(has_token_usage and is_priced_route and input_rate > 0 and output_rate > 0)
    estimated_cost = (
        (prompt_tokens * input_rate + completion_tokens * output_rate) / 1_000_000
        if is_priced else 0.0
    )
    cost_source = "proxyapi_qwen_configured_rates" if is_priced else "unpriced"
    values = (
        int(time.time()), str(task or "other")[:24], str(provider or "AI")[:40], str(model or "")[:120],
        prompt_tokens, completion_tokens, max(0, int(usage.get("total_tokens") or 0)),
        max(0, min(600000, int(duration_ms or 0))), 1 if success else 0,
        max(0, int(_current_ai_uid.get() or 0)), float(estimated_cost),
        request_id or None, feature, tier, cost_source, bool(request_id),
    )
    try:
        await arun(
            "INSERT INTO ai_usage(ts,task,provider,model,prompt_tokens,completion_tokens,total_tokens,duration_ms,success,uid,estimated_cost_usd,request_id,feature,tier,cost_source,billable) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            values,
        )
    except Exception as exc:
        log.warning("AI usage telemetry skipped: %s", _err(exc))


def _on_ai_telemetry_done(task: asyncio.Task) -> None:
    _ai_telemetry_tasks.discard(task)
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except Exception:
        return
    if exc is not None:
        log.warning("AI usage telemetry task failed: %s", _err(exc))


def _schedule_ai_usage(*args, **kwargs) -> None:
    """Persist usage outside the user-facing response path."""
    try:
        task = asyncio.create_task(_record_ai_usage(*args, **kwargs))
    except RuntimeError:
        log.warning("AI usage telemetry skipped: no active event loop")
        return
    _ai_telemetry_tasks.add(task)
    task.add_done_callback(_on_ai_telemetry_done)


async def _call_relay_ask(
    system_prompt: str,
    parts: list,
    model: str | None = None,
    temp: float = 0.2,
    json_mode: bool = True,
    timeout_sec: float = 85.0,
    max_tokens: int = 900,
) -> str:
    endpoint = _normalize_relay_ask_url(AI_RELAY_URL)
    if not endpoint:
        raise RuntimeError("AI Relay: не задан AI_RELAY_URL")

    text_chunks: list[str] = []
    img_b64 = ""
    img_mime = "image/jpeg"
    for p in parts:
        if "text" in p and p["text"]:
            text_chunks.append(str(p["text"]))
        elif "inline_data" in p and not img_b64:
            img_mime = str((p["inline_data"] or {}).get("mime_type") or "image/jpeg")
            img_b64 = str((p["inline_data"] or {}).get("data") or "")

    prompt_txt = "\n".join(text_chunks).strip() or ("Что на фото? Оцени порцию и КБЖУ." if img_b64 else "")
    if not prompt_txt:
        raise RuntimeError("AI Relay: пустой prompt")

    payload: dict = {
        "prompt": prompt_txt,
        "system_prompt": system_prompt,
        "temperature": temp,
        "json_mode": json_mode,
        "max_tokens": max(64, min(8192, int(max_tokens))),
    }
    if model:
        payload["model"] = model
    if img_b64:
        payload["image_base64"] = img_b64
        payload["image_mime"] = img_mime

    headers = {"Content-Type": "application/json"}
    if not RELAY_SECRET:
        raise RuntimeError("AI Relay: RELAY_SECRET не задан")
    hdr_name = AI_RELAY_HEADER or "X-Relay-Secret"
    headers[hdr_name] = RELAY_SECRET
    if hdr_name.lower() != "authorization":
        headers["Authorization"] = f"Bearer {RELAY_SECRET}"

    # Sign the exact bytes sent over the wire. Relay verifies timestamp, nonce,
    # and body hash, preventing forged requests and replay within the time window.
    body_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    used_model = model or (AI_RELAY_MODELS[0] if AI_RELAY_MODELS else "default")
    started_at = time.monotonic()
    cl = _relay_http_client
    if cl is None:
        raise RuntimeError("AI Relay HTTP pool is not initialized")
    # The Relay itself handles model fallbacks. Repeating the same request here
    # only adds latency and can duplicate upstream work, so one bounded attempt
    # falls through to the independent Gemini/Groq routes on failure.
    relay_timestamp = str(int(time.time()))
    relay_nonce = uuid.uuid4().hex
    signed_message = f"{relay_timestamp}\\n{relay_nonce}\\n{hashlib.sha256(body_bytes).hexdigest()}".encode("utf-8")
    headers["X-Relay-Timestamp"] = relay_timestamp
    headers["X-Relay-Nonce"] = relay_nonce
    headers["X-Relay-Signature"] = hmac.new(RELAY_SECRET.encode("utf-8"), signed_message, hashlib.sha256).hexdigest()
    try:
        r = await cl.post(
            endpoint,
            headers=headers,
            content=body_bytes,
            timeout=httpx.Timeout(min(float(timeout_sec), 60.0), connect=3.0),
        )
        log.info(
            "AI timing provider=AI Relay mode=%s http_ms=%s status=%s",
            "vision" if img_b64 else "text",
            int((time.monotonic() - started_at) * 1000),
            r.status_code,
        )
    except Exception as e:
        task = "label" if "этикет" in system_prompt.lower() else ("mealplan" if "меню" in system_prompt.lower() or "рацион" in system_prompt.lower() else ("vision" if img_b64 else "text"))
        _schedule_ai_usage(task, model or used_model, {}, int((time.monotonic() - started_at) * 1000), success=False, provider="AI Relay")
        raise RuntimeError(f"AI Relay сеть: {type(e).__name__}")
    if r.status_code >= 400:
        err_snippet = _err(r.text[:240])
        task = "label" if "этикет" in system_prompt.lower() else ("mealplan" if "меню" in system_prompt.lower() or "рацион" in system_prompt.lower() else ("vision" if img_b64 else "text"))
        _schedule_ai_usage(task, model or used_model, {}, int((time.monotonic() - started_at) * 1000), success=False, provider="AI Relay")
        await adb_log(
            "WARNING",
            "ai_relay_http_err",
            f"AI Relay {r.status_code} ({'vision' if img_b64 else 'text'}): {err_snippet}",
        )
        raise RuntimeError(f"AI Relay {r.status_code}: {err_snippet}")

    try:
        data = r.json()
    except Exception:
        raise RuntimeError("AI Relay вернул некорректный JSON")
    answer = (data.get("answer") or "").strip()
    if not answer:
        raise RuntimeError("AI Relay вернул пустой ответ")
    resp_model = str(data.get("model") or used_model)
    usage = data.get("usage") or {}
    log.info(
        "AI Relay usage model=%s prompt_tokens=%s completion_tokens=%s total_tokens=%s",
        resp_model,
        usage.get("prompt_tokens"),
        usage.get("completion_tokens"),
        usage.get("total_tokens"),
    )
    mode = "vision" if img_b64 else "text"
    _record_ai_success("AI Relay", resp_model, mode)
    task = "label" if "этикет" in system_prompt.lower() else ("mealplan" if "меню" in system_prompt.lower() or "рацион" in system_prompt.lower() else mode)
    _schedule_ai_usage(task, resp_model, usage, int((time.monotonic() - started_at) * 1000), provider="AI Relay")
    return answer
async def _call_openai_compatible(
    url: str,
    api_key: str,
    model: str,
    provider_name: str,
    system_prompt: str,
    parts: list,
    temp: float = 0.2,
    use_json_format: bool = True,
    max_tokens: int = 900,
) -> str:
    clean_url = _normalize_chat_completions_url(url)
    if not clean_url:
        raise RuntimeError(f"{provider_name}: некорректный URL")
    if not api_key:
        raise RuntimeError(f"{provider_name}: ключ не задан")

    has_image = any("inline_data" in p for p in parts)
    content = []
    for p in parts:
        if "text" in p:
            content.append({"type": "text", "text": p["text"]})
        elif "inline_data" in p:
            mime = p["inline_data"]["mime_type"]
            b64 = p["inline_data"]["data"]
            content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})

    # OpenAI-compatible text-only chat endpoints expect a string. Vision
    # endpoints receive the multimodal content array.
    user_content = content if has_image else "\n".join(
        str(part.get("text") or "") for part in parts if "text" in part
    ).strip()
    if not user_content:
        raise RuntimeError(f"{provider_name}: пустой пользовательский prompt")

    payload: dict = {
        "model": model,
        "temperature": temp,
        "max_tokens": max(64, min(8192, int(max_tokens))),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
    }
    if "groq" in provider_name.lower() and model.startswith("openai/gpt-oss"):
        # Groq supports explicit low reasoning effort for GPT-OSS; hide internal
        # reasoning tokens so the response budget is spent on the requested JSON.
        payload["reasoning_effort"] = "low"
        payload["reasoning_format"] = "hidden"
    if use_json_format and not has_image:
        payload["response_format"] = {"type": "json_object"}

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    if "openrouter.ai" in clean_url:
        headers["HTTP-Referer"] = BASE_URL or "https://snapeat.app"
        headers["X-Title"] = "SnapEat"

    started_at = time.monotonic()
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0 if max_tokens > 1200 else 10.0, connect=4.0)) as cl:
        try:
            r = await cl.post(clean_url, headers=headers, json=payload)
        except Exception as e:
            task = "label" if "этикет" in system_prompt.lower() else ("mealplan" if "меню" in system_prompt.lower() or "рацион" in system_prompt.lower() else ("vision" if has_image else "text"))
            _schedule_ai_usage(task, model, {}, int((time.monotonic() - started_at) * 1000), success=False, provider=provider_name)
            raise RuntimeError(f"{provider_name} сеть: {type(e).__name__}")
        if r.status_code in (400, 422) and "response_format" in payload:
            err_lower = (r.text or "").lower()
            if any(marker in err_lower for marker in ("response_format", "json_object", "json mode", "structured output")):
                log.info("%s does not support JSON response_format; retrying once with JSON-only prompt", provider_name)
                payload.pop("response_format", None)
                try:
                    r = await cl.post(clean_url, headers=headers, json=payload)
                except Exception as e:
                    raise RuntimeError(f"{provider_name} сеть после JSON fallback: {type(e).__name__}")

        if r.status_code >= 400:
            err_snippet = _err(r.text[:240])
            task = "label" if "этикет" in system_prompt.lower() else ("mealplan" if "меню" in system_prompt.lower() or "рацион" in system_prompt.lower() else ("vision" if has_image else "text"))
            _schedule_ai_usage(task, model, {}, int((time.monotonic() - started_at) * 1000), success=False, provider=provider_name)
            await adb_log(
                "WARNING",
                "ai_oai_http_err",
                f"{provider_name} {r.status_code} ({'vision' if has_image else 'text'}): {err_snippet}",
            )
            raise RuntimeError(f"{provider_name} {r.status_code}: {err_snippet}")

        try:
            data = r.json()
        except Exception:
            raise RuntimeError(f"{provider_name} вернул некорректный JSON")
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"{provider_name} вернул пустой список choices")
        choice = choices[0] or {}
        if choice.get("finish_reason") == "length":
            raise RuntimeError(f"{provider_name} обрезал ответ по лимиту max_tokens")
        msg_obj = choice.get("message") or {}
        raw_content = msg_obj.get("content")
        if isinstance(raw_content, list):
            txt = "".join(seg.get("text", "") for seg in raw_content if isinstance(seg, dict)).strip()
        else:
            txt = (raw_content or "").strip()
        if not txt:
            txt = (msg_obj.get("reasoning_content") or msg_obj.get("reasoning") or "").strip()
        if not txt:
            raise RuntimeError(f"{provider_name} вернул пустой ответ")
        _extract_json_obj(txt)
        mode = "vision" if has_image else "text"
        _record_ai_success(provider_name, model, mode)
        usage = data.get("usage") or {}
        task = "label" if "этикет" in system_prompt.lower() else ("mealplan" if "меню" in system_prompt.lower() or "рацион" in system_prompt.lower() else mode)
        _schedule_ai_usage(task, model, usage, int((time.monotonic() - started_at) * 1000), provider=provider_name)
        return txt
    raise RuntimeError(f"{provider_name}: исчерпаны попытки")


def _relay_targets() -> list[tuple[str, str, str, str]]:
    if not AI_RELAY_URL or not RELAY_SECRET or not AI_RELAY_PRIMARY:
        return []
    # Model fallback belongs to the Relay service; avoid repeating the same chain in the bot.
    primary_model = AI_RELAY_MODELS[0] if AI_RELAY_MODELS else ""
    return [("AI Relay", RELAY_SECRET, AI_RELAY_URL, primary_model)]


def _proxyapi_targets(has_image: bool = False) -> list[tuple[str, str, str, str]]:
    # Keep the emergency direct route on the same approved low-cost model as Relay.
    model = "qwen/qwen3.5-flash-02-23"
    if not (PROXYAPI_API_KEY and PROXYAPI_BASE_URL and model):
        return []
    return [("ProxyAPI", PROXYAPI_API_KEY, PROXYAPI_BASE_URL, model)]


def _free_fallback_targets(has_image: bool = False) -> list[tuple[str, str, str, str]]:
    targets: list[tuple[str, str, str, str]] = []
    # When ProxyAPI is the primary provider it is already attempted before Gemini.
    # Do not retry it again in the free-fallback stage for the same request.
    for label, key, url, models in FREE_SLOTS:
        for m in models:
            targets.append((label, key, url, m))
    # Groq GPT-OSS models are text-only; do not send image_url content to them.
    if not has_image and GROQ_API_KEY and GROQ_BASE_URL and GROQ_MODELS:
        for m in GROQ_MODELS:
            targets.append(("Groq", GROQ_API_KEY, GROQ_BASE_URL, m))
    if AI_RELAY_PRIMARY or not PROXYAPI_PRIORITY:
        targets.extend(_proxyapi_targets(has_image))
    return targets


async def _call_relay_chain(
    system_prompt: str,
    parts: list,
    temp: float = 0.2,
    timeout_sec: float = 70.0,
    max_tokens: int = 900,
) -> str:
    relay_list = _relay_targets()
    if not relay_list:
        raise RuntimeError("AI_RELAY_URL не задан")
    if _is_provider_on_cooldown("AI Relay:primary"):
        raise RuntimeError("AI Relay временно пропущен после ошибки соединения; используется быстрый резерв")
    has_image = any("inline_data" in p for p in parts)
    task_model = str(_get_admin_setting("vision_model" if has_image else "text_model", AI_RELAY_VISION_MODEL if has_image else AI_RELAY_TEXT_MODEL) or (AI_RELAY_VISION_MODEL if has_image else AI_RELAY_TEXT_MODEL))[:120]
    errs = []
    for _lbl, _k, _u, _configured_model in relay_list:
        try:
            return await _call_relay_ask(
                system_prompt,
                parts,
                model=task_model,
                temp=temp,
                json_mode=True,
                timeout_sec=timeout_sec,
                max_tokens=max_tokens,
            )
        except Exception as e:
            errs.append(f"AI Relay/{task_model or 'default'}: {_err(e)}")
            log.warning("Relay target failed (%s): %s", task_model or "default", _err(e))
    raise RuntimeError(" | ".join(errs))


async def _call_free_fallback(
    system_prompt: str, parts: list, temp: float = 0.2, max_tokens: int = 900
) -> str:
    has_image = any("inline_data" in p for p in parts)
    targets = _free_fallback_targets(has_image)
    if not targets:
        raise RuntimeError("Бесплатные резервные провайдеры не настроены")
    errs = []
    active_targets = [t for t in targets if not _is_provider_on_cooldown(f"free:{t[0]}:{t[3]}")]
    if not active_targets:
        raise RuntimeError("Все бесплатные резервные провайдеры временно на паузе")
    for label, key, url, model in active_targets:
        cd_key = f"free:{label}:{model}"
        try:
            log.info("Trying free fallback [%s] model %s", label, model)
            return await _call_openai_compatible(
                url,
                key,
                model,
                f"{label} ({model})",
                system_prompt,
                parts,
                temp=temp,
                use_json_format=("openrouter.ai" not in url),
                max_tokens=max_tokens,
            )
        except Exception as e:
            err_s = _err(e)
            if any(tok in err_s for tok in ("429", "404", "сеть", "502", "503", "504")):
                _set_provider_cooldown(cd_key)
            errs.append(f"{label}/{model}: {err_s}")
            log.warning("Free fallback target failed [%s / %s]: %s", label, model, err_s)
    raise RuntimeError(" | ".join(errs))


async def _call_openai_fallback(
    system_prompt: str, parts: list, temp: float = 0.2, max_tokens: int = 900
) -> str:
    return await _call_openai_compatible(
        OPENAI_CHAT_URL,
        OPENAI_API_KEY,
        OPENAI_MODEL,
        "OpenAI",
        system_prompt,
        parts,
        temp=temp,
        use_json_format=True,
        max_tokens=max_tokens,
    )


async def _call_gemini_model_once(
    model: str,
    system_prompt: str,
    parts: list,
    schema: dict,
    temp: float = 0.2,
    timeout_sec: float = 45.0,
    max_tokens: int = 900,
) -> str:
    """Call one Gemini model with strict JSON validation and bounded latency."""
    body = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "maxOutputTokens": max(64, min(8192, int(max_tokens))),
            "responseMimeType": "application/json",
            "responseSchema": schema,
            "thinkingConfig": {
                "thinkingLevel": "minimal" if "flash-lite" in model else "low"
            },
        },
    }
    modes = ["bearer", "query"] if AI_KEY.startswith("AQ.") else ["query"]
    url = AI_URL.format(model)
    started_at = time.monotonic()
    cooldown_key = f"Gemini:{model}"

    async with _ai_sem:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(min(max(float(timeout_sec), 1.0), 55.0), connect=4.0)
        ) as cl:
            response = None
            for mode in modes:
                headers = {"Content-Type": "application/json"}
                params = {}
                if mode == "bearer":
                    headers["Authorization"] = f"Bearer {AI_KEY}"
                else:
                    params["key"] = AI_KEY
                try:
                    response = await cl.post(url, headers=headers, params=params, json=body)
                except Exception as exc:
                    _set_provider_cooldown(cooldown_key, 45)
                    raise RuntimeError(f"Gemini сеть ({model}): {type(exc).__name__}") from exc
                if response.status_code not in (401, 403):
                    break

            if response is None:
                raise RuntimeError(f"Gemini не вернул ответ ({model})")
            if response.status_code == 404:
                _set_provider_cooldown(cooldown_key, 3600)
                raise RuntimeError(f"Gemini 404: модель {model} недоступна")
            if response.status_code in (429, 500, 502, 503, 504):
                _set_provider_cooldown(cooldown_key, 60)
                raise RuntimeError(f"Gemini {response.status_code} ({model}): {_err(response.text[:160])}")

            if response.status_code in (400, 422):
                error_text = (response.text or "").lower()
                if any(marker in error_text for marker in (
                    "responseschema", "response_schema", "responsemimetype", "response_mime_type"
                )):
                    fallback_body = json.loads(json.dumps(body))
                    fallback_body["generationConfig"].pop("responseMimeType", None)
                    fallback_body["generationConfig"].pop("responseSchema", None)
                    response = await cl.post(url, headers=headers, params=params, json=fallback_body)

            if response.status_code >= 400:
                raise RuntimeError(f"Gemini HTTP {response.status_code} ({model}): {_err(response.text[:180])}")

            data = response.json()
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError(f"Gemini пустой ответ ({model})")
            candidate = candidates[0]
            if candidate.get("finishReason") == "MAX_TOKENS":
                raise RuntimeError(f"Gemini ответ обрезан по maxOutputTokens ({model})")
            raw = "".join(
                part.get("text", "")
                for part in (candidate.get("content") or {}).get("parts", [])
                if not part.get("thought")
            ).strip()
            if not raw:
                raise RuntimeError(f"Gemini вернул пустой текст ({model})")
            try:
                _extract_json_obj(raw)
            except Exception as exc:
                _set_provider_cooldown(cooldown_key, 30)
                raise RuntimeError(f"Gemini вернул некорректный JSON ({model})") from exc

    has_image = any("inline_data" in part for part in parts)
    mode = "vision" if has_image else "text"
    _record_ai_success("Gemini", model, mode)
    usage_meta = data.get("usageMetadata") or {}
    usage = {
        "prompt_tokens": usage_meta.get("promptTokenCount", 0),
        "completion_tokens": usage_meta.get("candidatesTokenCount", 0),
        "total_tokens": usage_meta.get("totalTokenCount", 0),
    }
    task = "label" if "этикет" in system_prompt.lower() else (
        "mealplan" if "меню" in system_prompt.lower() or "рацион" in system_prompt.lower() else mode
    )
    _schedule_ai_usage(
        task, model, usage, int((time.monotonic() - started_at) * 1000), provider="Gemini"
    )
    return raw


async def _race_primary_ai(calls: list[tuple[str, object]]) -> str | None:
    """Return the first complete, JSON-valid answer; cancel slower provider requests."""
    tasks = {
        asyncio.create_task(coro, name=f"ai-race-{label}"): label
        for label, coro in calls
    }
    pending = set(tasks)
    while pending:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            label = tasks[task]
            try:
                answer = task.result()
                log.info("AI race winner provider=%s", label)
                for slower in tasks:
                    if slower is not task and not slower.done():
                        slower.cancel()
                other_tasks = [other for other in tasks if other is not task]
                if other_tasks:
                    await asyncio.gather(*other_tasks, return_exceptions=True)
                return answer
            except Exception as exc:
                log.warning("AI race provider failed [%s]: %s", label, _err(exc))
    return None


async def _call_gemini_raw_impl(
    system_prompt: str,
    parts: list,
    schema: dict,
    temp: float = 0.2,
    timeout_sec: float = 45.0,
    max_tokens: int = 900,
) -> str:
    has_image = any("inline_data" in part for part in parts)
    proxy_targets = _proxyapi_targets(has_image) if PROXYAPI_PRIORITY else []
    relay_targets = _relay_targets()
    free_targets = _free_fallback_targets(has_image)
    has_any_fallback = bool(relay_targets or free_targets or OPENAI_API_KEY or proxy_targets or GROQ_API_KEY)
    if not AI_KEY and not has_any_fallback:
        raise HTTPException(
            503,
            "ИИ не настроен: задайте AI_RELAY_URL, PROXYAPI_API_KEY, GEMINI_API_KEY, бесплатный резерв или OPENAI_API_KEY",
        )

    primary_err = None
    last_err = "ИИ временно перегружен, попробуйте через минуту"
    started_at = time.monotonic()

    # Keep the optional relay only when it is explicitly configured as the primary route.
    # Text requests use the already-measured fast Groq/Gemini race first.
    # The paid Relay remains the primary route for images, where vision support matters.
    if relay_targets and AI_RELAY_PRIMARY and has_image and not _is_provider_on_cooldown("AI Relay:primary"):
        try:
            relay_answer = await _call_relay_chain(
                system_prompt, parts, temp=temp,
                timeout_sec=min(float(timeout_sec), 16.0),
                max_tokens=max_tokens
            )
            _ai_cooldowns.pop("AI Relay:primary", None)
            _ai_cooldowns.pop("AI Relay:model_output", None)
            return relay_answer
        except Exception as exc:
            error_text = str(exc).lower()
            if "model output unavailable" in error_text or "invalid json" in error_text:
                _set_provider_cooldown("AI Relay:model_output", 180)
                _set_provider_cooldown("AI Relay:primary", 180)
                raise HTTPException(
                    502,
                    "Модель вернула пустой, обрезанный или некорректный ответ. Повтор к той же модели пропущен, кредиты за неудачный запрос возвращены.",
                )
            _set_provider_cooldown("AI Relay:primary", 180)
            primary_err = f"AI Relay: {_err(exc)}"
            last_err = primary_err
            log.warning("AI Relay failed; cooling down primary route: %s", _err(exc))
    elif relay_targets and AI_RELAY_PRIMARY and has_image:
        if _is_provider_on_cooldown("AI Relay:model_output"):
            raise HTTPException(
                502,
                "Модель временно возвращает пустой или некорректный ответ. Повтор к той же модели приостановлен, попробуйте позже.",
            )
        log.info("Skipping AI Relay during transport cooldown; trying direct ProxyAPI fallback")

    # Keep a direct ProxyAPI route only for Relay transport/upstream outages.
    # Do not silently spend on unrelated Gemini/Groq/OpenAI credentials.
    if AI_RELAY_PRIMARY and has_image:
        for _label, p_key, p_url, p_model in proxy_targets:
            cooldown_key = f"priority:ProxyAPI:{p_model}"
            if _is_provider_on_cooldown(cooldown_key):
                continue
            try:
                async with _ai_sem:
                    return await asyncio.wait_for(
                        _call_openai_compatible(
                            p_url, p_key, p_model, f"ProxyAPI direct ({p_model})",
                            system_prompt, parts, temp=temp, use_json_format=True, max_tokens=max_tokens,
                        ),
                        timeout=16.0 if has_image else 12.0,
                    )
            except Exception as exc:
                _set_provider_cooldown(cooldown_key, 60)
                last_err = f"ProxyAPI direct/{p_model}: {_err(exc)}"
                log.warning("Direct ProxyAPI fallback failed (%s): %s", p_model, _err(exc))
        raise HTTPException(502, "ИИ через ProxyAPI временно недоступен. Попробуйте ещё раз через минуту.")

    # Use a sequential text route instead of hedging providers in parallel.
    # Cancelling a losing HTTP task does not guarantee the upstream provider
    # stopped processing or billing the request, so a race can double provider cost.
    if not has_image and GROQ_API_KEY and GROQ_MODELS:
        groq_model = GROQ_MODELS[0]
        groq_cd = f"free:Groq:{groq_model}"
        if not _is_provider_on_cooldown(groq_cd):
            try:
                async with _ai_sem:
                    return await asyncio.wait_for(
                        _call_openai_compatible(
                            GROQ_BASE_URL, GROQ_API_KEY, groq_model, f"Groq ({groq_model})",
                            system_prompt, parts, temp=temp, use_json_format=True, max_tokens=max_tokens,
                        ),
                        timeout=35.0 if max_tokens > 1200 else 7.0,
                    )
            except Exception as exc:
                _set_provider_cooldown(groq_cd, 60)
                last_err = f"Groq/{groq_model}: {_err(exc)}"
                log.warning("Groq primary text route failed; trying Gemini fallback: %s", _err(exc))

    first_gemini = models[0] if models else ""
    if first_gemini and not _is_provider_on_cooldown(f"Gemini:{first_gemini}"):
        try:
            return await _call_gemini_model_once(
                first_gemini, system_prompt, parts, schema, temp=temp,
                timeout_sec=min(timeout_sec, 18.0 if has_image else 12.0), max_tokens=max_tokens,
            )
        except Exception as exc:
            primary_err = primary_err or _err(exc)
            last_err = f"Gemini/{first_gemini}: {_err(exc)}"
            log.warning("Gemini primary fallback failed (%s): %s", first_gemini, _err(exc))

    # If both fast text providers fail, use the paid Relay as a final text fallback.
    # This avoids making every ordinary food-text request wait for the slower Qwen route.
    if not has_image and relay_targets and AI_RELAY_PRIMARY and not _is_provider_on_cooldown("AI Relay:primary"):
        try:
            relay_answer = await _call_relay_chain(
                system_prompt, parts, temp=temp,
                timeout_sec=min(float(timeout_sec), 12.0),
                max_tokens=max_tokens,
            )
            _ai_cooldowns.pop("AI Relay:primary", None)
            _ai_cooldowns.pop("AI Relay:model_output", None)
            return relay_answer
        except Exception as exc:
            _set_provider_cooldown("AI Relay:primary", 180)
            primary_err = primary_err or f"AI Relay: {_err(exc)}"
            last_err = _err(exc)
            log.warning("AI Relay text fallback failed: %s", _err(exc))

    # Try remaining Gemini models only after the hedged first choice has failed.
    for model in models[1:]:
        cooldown_key = f"Gemini:{model}"
        if _is_provider_on_cooldown(cooldown_key):
            log.info("Skipping Gemini model %s during provider cooldown", model)
            continue
        try:
            return await _call_gemini_model_once(
                model, system_prompt, parts, schema, temp=temp,
                timeout_sec=min(timeout_sec, 12.0), max_tokens=max_tokens,
            )
        except Exception as exc:
            err_text = f"Gemini/{model}: {_err(exc)}"
            primary_err = primary_err or err_text
            last_err = err_text
            log.warning("Gemini fallback failed (%s): %s", model, _err(exc))

    if free_targets:
        try:
            return await _call_free_fallback(system_prompt, parts, temp=temp, max_tokens=max_tokens)
        except Exception as exc:
            log.warning("All free fallbacks failed: %s", _err(exc))
            last_err = f"{primary_err or last_err} | бесплатные резервы: {_err(exc)}"

    if OPENAI_API_KEY:
        try:
            log.info("Falling back to OpenAI model %s", OPENAI_MODEL)
            return await _call_openai_fallback(system_prompt, parts, temp=temp, max_tokens=max_tokens)
        except Exception as exc:
            log.error("OpenAI fallback failed: %s", _err(exc))
            last_err = f"{last_err} | OpenAI резерв: {_err(exc)}"

    has_img = any("inline_data" in part for part in parts)
    _record_ai_error("AI Chain", AI_MODEL, primary_err or last_err, "vision" if has_img else "text")
    await adb_log("ERROR", "ai_all_failed", primary_err or last_err)
    raise HTTPException(502, "ИИ временно недоступен. Попробуйте через пару минут или добавьте блюдо вручную.")


async def _call_gemini_raw(
    system_prompt: str,
    parts: list,
    schema: dict,
    temp: float = 0.2,
    timeout_sec: float = 45.0,
    max_tokens: int = 900,
) -> str:
    if not _get_admin_bool_setting("ai_enabled", True):
        raise HTTPException(503, "AI-функции временно отключены администратором.")
    if any("inline_data" in part for part in parts) and not _get_admin_bool_setting("vision_enabled", True):
        raise HTTPException(503, "Распознавание изображений временно отключено.")
    # One end-to-end budget for the complete provider chain (including fallbacks).
    has_image = any("inline_data" in part for part in parts)
    configured_timeout = _get_admin_int_setting("ai_vision_timeout_seconds", 45) if has_image else _get_admin_int_setting("ai_text_timeout_seconds", 30)
    budget = min(max(float(timeout_sec), 1.0), max(float(configured_timeout), 1.0), 45.0 if has_image else 30.0)
    try:
        return await asyncio.wait_for(
            _call_gemini_raw_impl(
                system_prompt, parts, schema, temp=temp,
                timeout_sec=min(float(timeout_sec), budget), max_tokens=max_tokens,
            ),
            timeout=budget,
        )
    except asyncio.TimeoutError:
        raise RuntimeError(f"AI provider chain exceeded {budget:.0f}s budget")


async def _run_singleflight(key: str, coro_factory):
    loop = asyncio.get_running_loop()
    with _inflight_lock:
        existing_fut = _inflight_ai.get(key)
        if existing_fut and not existing_fut.done():
            wait_for_shared = True
        else:
            existing_fut = loop.create_future()
            _inflight_ai[key] = existing_fut
            wait_for_shared = False

    if wait_for_shared:
        return await asyncio.shield(existing_fut)

    try:
        res = await coro_factory()
        if not existing_fut.done():
            existing_fut.set_result(res)
        return res
    except BaseException as e:
        if not existing_fut.done():
            existing_fut.set_exception(e)
        raise
    finally:
        with _inflight_lock:
            if _inflight_ai.get(key) is existing_fut:
                _inflight_ai.pop(key, None)


_LOCAL_FOOD_DB = [
    {"keys": ["творог обезжиренный", "творог 0%", "творог 1%", "творог 2%"], "name": "Творог 2%", "kcal_100": 86, "p_100": 17.2, "f_100": 1.8, "c_100": 1.5, "default_g": 150},
    {"keys": ["творог 9%", "творог жирный", "творог 18%"], "name": "Творог 9%", "kcal_100": 159, "p_100": 16.7, "f_100": 9.0, "c_100": 2.0, "default_g": 150},
    {"keys": ["творог"], "name": "Творог 5%", "kcal_100": 121, "p_100": 17.0, "f_100": 5.0, "c_100": 1.8, "default_g": 150},
    {"keys": ["мягкий творог", "творожок мягкий"], "name": "Мягкий творог 5%", "kcal_100": 101, "p_100": 9.1, "f_100": 5.0, "c_100": 3.3, "default_g": 130},
    {"keys": ["зерненый творог", "зернёный творог"], "name": "Зернёный творог", "kcal_100": 105, "p_100": 11.0, "f_100": 5.0, "c_100": 2.5, "default_g": 130},
    {"keys": ["сырники"], "name": "Сырники", "kcal_100": 215, "p_100": 12.5, "f_100": 9.5, "c_100": 19.0, "default_g": 160},
    {"keys": ["греческий йогурт", "йогурт"], "name": "Греческий йогурт", "kcal_100": 66, "p_100": 10.0, "f_100": 2.0, "c_100": 4.0, "default_g": 200},
    {"keys": ["кефир"], "name": "Кефир 1%", "kcal_100": 40, "p_100": 3.0, "f_100": 1.0, "c_100": 4.0, "default_g": 250},
    {"keys": ["ряженка"], "name": "Ряженка 4%", "kcal_100": 67, "p_100": 2.9, "f_100": 4.0, "c_100": 4.2, "default_g": 250},
    {"keys": ["молоко"], "name": "Молоко 2.5%", "kcal_100": 52, "p_100": 2.9, "f_100": 2.5, "c_100": 4.7, "default_g": 200},
    {"keys": ["моцарелла"], "name": "Сыр моцарелла", "kcal_100": 280, "p_100": 22.0, "f_100": 22.0, "c_100": 2.0, "default_g": 50},
    {"keys": ["фета", "брынза"], "name": "Сыр фета / брынза", "kcal_100": 264, "p_100": 14.2, "f_100": 21.3, "c_100": 4.1, "default_g": 50},
    {"keys": ["сыр"], "name": "Сыр полутвёрдый", "kcal_100": 350, "p_100": 25.0, "f_100": 27.0, "c_100": 0.0, "default_g": 40},
    {"keys": ["сливочное масло", "масло сливочное"], "name": "Масло сливочное", "kcal_100": 717, "p_100": 0.5, "f_100": 81.0, "c_100": 0.8, "default_g": 15},
    {"keys": ["сметана"], "name": "Сметана 15%", "kcal_100": 158, "p_100": 2.6, "f_100": 15.0, "c_100": 3.6, "default_g": 40},
    {"keys": ["яичный белок", "белки яиц"], "name": "Яичный белок", "kcal_100": 52, "p_100": 10.9, "f_100": 0.2, "c_100": 0.7, "default_g": 120},
    {"keys": ["омлет"], "name": "Омлет", "kcal_100": 154, "p_100": 11.2, "f_100": 11.5, "c_100": 1.6, "default_g": 180},
    {"keys": ["яичница"], "name": "Яичница", "kcal_100": 196, "p_100": 13.6, "f_100": 15.0, "c_100": 1.2, "default_g": 150},
    {"keys": ["яйцо", "яйца", "яйцо варёное", "яйца варёные"], "name": "Яйца варёные", "kcal_100": 155, "p_100": 13.0, "f_100": 11.0, "c_100": 1.1, "default_g": 110},
    {"keys": ["протеин", "сывороточный протеин", "протеиновый коктейль"], "name": "Протеин (на воде)", "kcal_100": 380, "p_100": 78.0, "f_100": 5.0, "c_100": 6.0, "default_g": 30},
    {"keys": ["тофу"], "name": "Тофу", "kcal_100": 76, "p_100": 8.0, "f_100": 4.8, "c_100": 1.9, "default_g": 150},
    {"keys": ["куриная грудка", "филе курицы", "курица грудка", "грудка куриная"], "name": "Куриная грудка", "kcal_100": 165, "p_100": 31.0, "f_100": 3.6, "c_100": 0.0, "default_g": 150},
    {"keys": ["куриное бедро", "бедро курицы", "куриные бедра", "куриные бёдра"], "name": "Куриное бедро", "kcal_100": 209, "p_100": 26.0, "f_100": 11.0, "c_100": 0.0, "default_g": 150},
    {"keys": ["курица", "куриное филе", "куриное мясо"], "name": "Курица", "kcal_100": 175, "p_100": 24.0, "f_100": 8.5, "c_100": 0.0, "default_g": 150},
    {"keys": ["индейка", "филе индейки", "грудка индейки"], "name": "Филе индейки", "kcal_100": 135, "p_100": 27.0, "f_100": 2.5, "c_100": 0.0, "default_g": 150},
    {"keys": ["говядина", "стейк говяжий", "говяжий стейк"], "name": "Говядина", "kcal_100": 190, "p_100": 27.0, "f_100": 9.0, "c_100": 0.0, "default_g": 150},
    {"keys": ["свинина", "свиная вырезка"], "name": "Свинина", "kcal_100": 242, "p_100": 25.0, "f_100": 15.0, "c_100": 0.0, "default_g": 150},
    {"keys": ["фарш куриный", "куриный фарш"], "name": "Фарш куриный", "kcal_100": 143, "p_100": 19.0, "f_100": 7.4, "c_100": 0.0, "default_g": 150},
    {"keys": ["фарш говяжий", "говяжий фарш", "фарш"], "name": "Фарш мясной", "kcal_100": 220, "p_100": 18.5, "f_100": 16.0, "c_100": 0.0, "default_g": 150},
    {"keys": ["котлеты", "котлета", "тефтели"], "name": "Котлеты мясные", "kcal_100": 235, "p_100": 16.0, "f_100": 15.0, "c_100": 9.0, "default_g": 140},
    {"keys": ["пельмени", "пельмень", "пельмешки", "пельмешек", "пельмени мясные"], "name": "Пельмени мясные (варёные)", "kcal_100": 260, "p_100": 10.0, "f_100": 12.0, "c_100": 28.0, "default_g": 200},
    {"keys": ["лосось", "сёмга", "семга", "форель"], "name": "Лосось / форель", "kcal_100": 208, "p_100": 20.0, "f_100": 13.0, "c_100": 0.0, "default_g": 140},
    {"keys": ["тунец"], "name": "Тунец", "kcal_100": 116, "p_100": 26.0, "f_100": 1.0, "c_100": 0.0, "default_g": 120},
    {"keys": ["минтай", "треска", "хек", "белая рыба"], "name": "Белая рыба (минтай/треска)", "kcal_100": 82, "p_100": 18.0, "f_100": 0.8, "c_100": 0.0, "default_g": 160},
    {"keys": ["креветки"], "name": "Креветки", "kcal_100": 99, "p_100": 21.0, "f_100": 1.1, "c_100": 0.0, "default_g": 130},
    {"keys": ["гречка", "гречневая каша"], "name": "Гречка варёная", "kcal_100": 110, "p_100": 4.0, "f_100": 1.0, "c_100": 21.0, "default_g": 200},
    {"keys": ["бурый рис", "коричневый рис"], "name": "Бурый рис варёный", "kcal_100": 112, "p_100": 2.6, "f_100": 0.9, "c_100": 23.5, "default_g": 200},
    {"keys": ["рис", "рисовая каша", "белый рис"], "name": "Рис варёный", "kcal_100": 130, "p_100": 2.7, "f_100": 0.3, "c_100": 28.0, "default_g": 200},
    {"keys": ["плов"], "name": "Плов", "kcal_100": 165, "p_100": 5.5, "f_100": 6.5, "c_100": 21.0, "default_g": 250},
    {"keys": ["овсянка", "овсяная каша", "геркулес"], "name": "Овсяная каша", "kcal_100": 88, "p_100": 3.0, "f_100": 1.7, "c_100": 15.0, "default_g": 220},
    {"keys": ["булгур", "кускус", "киноа"], "name": "Булгур / киноа варёные", "kcal_100": 115, "p_100": 3.8, "f_100": 0.8, "c_100": 22.0, "default_g": 200},
    {"keys": ["макароны", "спагетти", "паста"], "name": "Макароны варёные", "kcal_100": 135, "p_100": 4.5, "f_100": 1.0, "c_100": 27.0, "default_g": 200},
    {"keys": ["картошка", "картофель", "картофель отварной", "варёный картофель"], "name": "Картофель отварной", "kcal_100": 82, "p_100": 2.0, "f_100": 0.4, "c_100": 17.5, "default_g": 200},
    {"keys": ["картофельное пюре", "пюре"], "name": "Картофельное пюре", "kcal_100": 105, "p_100": 2.2, "f_100": 3.5, "c_100": 16.0, "default_g": 200},
    {"keys": ["картофель фри", "фри"], "name": "Картофель фри", "kcal_100": 290, "p_100": 3.5, "f_100": 14.0, "c_100": 37.0, "default_g": 150},
    {"keys": ["хлеб цельнозерновой", "цельнозерновой хлеб", "ржаной хлеб", "чёрный хлеб", "черный хлеб"], "name": "Хлеб цельнозерновой / ржаной", "kcal_100": 247, "p_100": 13.0, "f_100": 4.0, "c_100": 41.0, "default_g": 60},
    {"keys": ["хлеб", "батон", "тост"], "name": "Хлеб / батон", "kcal_100": 265, "p_100": 8.0, "f_100": 3.2, "c_100": 50.0, "default_g": 60},
    {"keys": ["лаваш"], "name": "Лаваш тонкий", "kcal_100": 275, "p_100": 7.9, "f_100": 1.2, "c_100": 56.0, "default_g": 70},
    {"keys": ["хлебцы"], "name": "Хлебцы", "kcal_100": 310, "p_100": 10.0, "f_100": 2.5, "c_100": 62.0, "default_g": 30},
    {"keys": ["чечевица"], "name": "Чечевица варёная", "kcal_100": 116, "p_100": 9.0, "f_100": 0.4, "c_100": 20.0, "default_g": 200},
    {"keys": ["нут"], "name": "Нут варёный", "kcal_100": 164, "p_100": 8.9, "f_100": 2.6, "c_100": 27.4, "default_g": 150},
    {"keys": ["фасоль"], "name": "Фасоль варёная", "kcal_100": 127, "p_100": 8.7, "f_100": 0.5, "c_100": 22.8, "default_g": 150},
    {"keys": ["борщ"], "name": "Борщ", "kcal_100": 56, "p_100": 2.5, "f_100": 2.4, "c_100": 6.2, "default_g": 300},
    {"keys": ["щи", "куриный суп", "суп с лапшой", "суп"], "name": "Суп", "kcal_100": 55, "p_100": 2.6, "f_100": 2.0, "c_100": 6.8, "default_g": 300},
    {"keys": ["шаурма", "шаверма"], "name": "Шаурма", "kcal_100": 215, "p_100": 11.5, "f_100": 11.0, "c_100": 17.5, "default_g": 300},
    {"keys": ["пицца"], "name": "Пицца", "kcal_100": 265, "p_100": 11.0, "f_100": 11.0, "c_100": 30.0, "default_g": 180},
    {"keys": ["бургер"], "name": "Бургер", "kcal_100": 255, "p_100": 13.0, "f_100": 12.0, "c_100": 24.0, "default_g": 220},
    {"keys": ["роллы", "суши"], "name": "Роллы / суши", "kcal_100": 150, "p_100": 6.5, "f_100": 4.0, "c_100": 22.0, "default_g": 220},
    {"keys": ["салат цезарь", "цезарь"], "name": "Салат Цезарь", "kcal_100": 185, "p_100": 9.5, "f_100": 13.0, "c_100": 7.5, "default_g": 200},
    {"keys": ["овощной салат", "салат из огурцов и помидоров", "салат"], "name": "Салат овощной с маслом", "kcal_100": 75, "p_100": 1.2, "f_100": 5.5, "c_100": 5.0, "default_g": 180},
    {"keys": ["огурец", "огурцы"], "name": "Огурцы", "kcal_100": 15, "p_100": 0.8, "f_100": 0.1, "c_100": 2.5, "default_g": 150},
    {"keys": ["помидор", "помидоры", "томаты"], "name": "Помидоры", "kcal_100": 20, "p_100": 1.1, "f_100": 0.2, "c_100": 3.8, "default_g": 150},
    {"keys": ["брокколи"], "name": "Брокколи", "kcal_100": 34, "p_100": 2.8, "f_100": 0.4, "c_100": 6.6, "default_g": 150},
    {"keys": ["капуста", "белокочанная капуста", "цветная капуста"], "name": "Капуста", "kcal_100": 28, "p_100": 1.8, "f_100": 0.2, "c_100": 5.2, "default_g": 150},
    {"keys": ["перец болгарский", "болгарский перец"], "name": "Болгарский перец", "kcal_100": 27, "p_100": 1.3, "f_100": 0.1, "c_100": 5.3, "default_g": 130},
    {"keys": ["морковь", "морковка"], "name": "Морковь", "kcal_100": 35, "p_100": 1.3, "f_100": 0.1, "c_100": 6.9, "default_g": 120},
    {"keys": ["кабачок", "цукини"], "name": "Кабачок", "kcal_100": 24, "p_100": 1.2, "f_100": 0.3, "c_100": 4.6, "default_g": 180},
    {"keys": ["грибы", "шампиньоны"], "name": "Грибы / шампиньоны", "kcal_100": 27, "p_100": 4.3, "f_100": 1.0, "c_100": 1.0, "default_g": 150},
    {"keys": ["авокадо"], "name": "Авокадо", "kcal_100": 160, "p_100": 2.0, "f_100": 15.0, "c_100": 9.0, "default_g": 100},
    {"keys": ["банан"], "name": "Банан", "kcal_100": 89, "p_100": 1.1, "f_100": 0.3, "c_100": 23.0, "default_g": 120},
    {"keys": ["яблоко", "яблоки"], "name": "Яблоко", "kcal_100": 52, "p_100": 0.3, "f_100": 0.2, "c_100": 14.0, "default_g": 180},
    {"keys": ["груша"], "name": "Груша", "kcal_100": 57, "p_100": 0.4, "f_100": 0.1, "c_100": 15.0, "default_g": 170},
    {"keys": ["апельсин", "мандарин", "мандарины"], "name": "Цитрусовые (апельсин/мандарин)", "kcal_100": 47, "p_100": 0.9, "f_100": 0.2, "c_100": 11.8, "default_g": 150},
    {"keys": ["ягоды", "клубника", "голубика", "малина", "черника"], "name": "Ягоды", "kcal_100": 45, "p_100": 0.8, "f_100": 0.3, "c_100": 9.5, "default_g": 120},
    {"keys": ["финики", "курага", "чернослив", "изюм"], "name": "Сухофрукты", "kcal_100": 275, "p_100": 2.5, "f_100": 0.5, "c_100": 66.0, "default_g": 40},
    {"keys": ["миндаль"], "name": "Миндаль", "kcal_100": 579, "p_100": 21.0, "f_100": 50.0, "c_100": 22.0, "default_g": 30},
    {"keys": ["грецкий орех", "грецкие орехи"], "name": "Грецкий орех", "kcal_100": 654, "p_100": 15.2, "f_100": 65.2, "c_100": 13.7, "default_g": 30},
    {"keys": ["кешью", "фундук", "арахис", "орехи"], "name": "Орехи", "kcal_100": 585, "p_100": 19.5, "f_100": 49.0, "c_100": 20.0, "default_g": 30},
    {"keys": ["арахисовая паста", "урбеч"], "name": "Арахисовая паста", "kcal_100": 590, "p_100": 25.0, "f_100": 50.0, "c_100": 16.0, "default_g": 20},
    {"keys": ["оливковое масло", "подсолнечное масло", "растительное масло"], "name": "Растительное масло", "kcal_100": 884, "p_100": 0.0, "f_100": 100.0, "c_100": 0.0, "default_g": 10},
    {"keys": ["майонез"], "name": "Майонез", "kcal_100": 620, "p_100": 1.0, "f_100": 67.0, "c_100": 2.6, "default_g": 20},
    {"keys": ["кетчуп"], "name": "Кетчуп", "kcal_100": 112, "p_100": 1.5, "f_100": 0.2, "c_100": 25.0, "default_g": 25},
    {"keys": ["шоколад тёмный", "темный шоколад", "горький шоколад"], "name": "Тёмный шоколад", "kcal_100": 540, "p_100": 7.8, "f_100": 32.0, "c_100": 48.0, "default_g": 30},
    {"keys": ["шоколад", "молочный шоколад", "шоколадка"], "name": "Молочный шоколад", "kcal_100": 545, "p_100": 7.0, "f_100": 31.0, "c_100": 56.0, "default_g": 30},
    {"keys": ["протеиновый батончик", "батончик"], "name": "Протеиновый батончик", "kcal_100": 350, "p_100": 28.0, "f_100": 10.0, "c_100": 36.0, "default_g": 60},
    {"keys": ["печенье", "пряник", "вафли"], "name": "Печенье", "kcal_100": 430, "p_100": 6.5, "f_100": 16.0, "c_100": 65.0, "default_g": 40},
    {"keys": ["мороженое"], "name": "Мороженое пломбир", "kcal_100": 210, "p_100": 3.7, "f_100": 12.0, "c_100": 21.0, "default_g": 100},
    {"keys": ["мёд", "мед"], "name": "Мёд", "kcal_100": 304, "p_100": 0.3, "f_100": 0.0, "c_100": 82.0, "default_g": 15},
    {"keys": ["капучино", "латте"], "name": "Кофе с молоком (латте/капучино)", "kcal_100": 45, "p_100": 2.2, "f_100": 2.0, "c_100": 3.5, "default_g": 220},
]


def _local_food_fallback(text: str) -> list[dict]:
    q = (text or "").strip().lower()
    if not q:
        return []
    g_match = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:г|гр|грамм|грамма|граммов|мл)\b", q)
    grams_override = float(g_match.group(1).replace(",", ".")) if g_match else None
    pcs_match = re.search(r"\b(\d+)\s*(?:шт|штук|штуки|яйца|яйцо|банана|банан|яблока|яблоко)\b", q)
    pcs_count = int(pcs_match.group(1)) if pcs_match else None

    matched = []
    used_names = set()
    for entry in _LOCAL_FOOD_DB:
        for kw in sorted(entry["keys"], key=len, reverse=True):
            if re.search(r"(?<![а-яёa-z0-9_])" + re.escape(kw) + r"(?![а-яёa-z0-9_])", q):
                if entry["name"] in used_names:
                    break
                used_names.add(entry["name"])
                matched.append((entry, kw))
                break

    if not matched:
        return []

    if len(matched) == 1:
        entry, kw = matched[0]
        if grams_override and 5 <= grams_override <= 5000:
            g = grams_override
        elif pcs_count and pcs_count > 0:
            unit_g = (
                55.0
                if "яйц" in kw
                else (120.0 if "банан" in kw else (180.0 if "яблок" in kw else entry["default_g"]))
            )
            g = min(5000.0, unit_g * pcs_count)
        else:
            g = float(entry["default_g"])
        ratio = g / 100.0
        return [
            Item(
                name=entry["name"],
                grams=g,
                kcal=entry["kcal_100"] * ratio,
                p=entry["p_100"] * ratio,
                f=entry["f_100"] * ratio,
                c=entry["c_100"] * ratio,
            ).model_dump()
        ]

    top_pairs = matched[:3]
    default_sum = sum(max(1.0, float(e.get("default_g") or 100.0)) for e, _ in top_pairs)
    scale = (
        (grams_override / default_sum)
        if (grams_override and 10 <= grams_override <= 5000 and default_sum > 0)
        else 1.0
    )
    items = []
    for entry, _kw in top_pairs:
        g = round(max(5.0, min(5000.0, float(entry.get("default_g") or 100.0) * scale)), 1)
        ratio = g / 100.0
        items.append(
            Item(
                name=entry["name"],
                grams=g,
                kcal=entry["kcal_100"] * ratio,
                p=entry["p_100"] * ratio,
                f=entry["f_100"] * ratio,
                c=entry["c_100"] * ratio,
            ).model_dump()
        )
    return items


def _food_ai_cache_key(text: str, prepared_img, label_mode: bool = False) -> str:
    img_hash = hashlib.sha256(prepared_img[1].encode()).hexdigest()[:16] if prepared_img else ""
    norm_q = re.sub(r"\b(сегодня|вчера|утром|вечером|на завтрак|на обед|на ужин|на перекус|съел|съела|поел|поела|выпил|выпила)\b", " ", (text or "").lower())
    norm_q = re.sub(r"\s+", " ", norm_q).strip()
    return f"food:{int(label_mode)}:{img_hash}:{norm_q}"


async def ask_ai(text: str, image: str, label_mode: bool = False):
    if not _get_admin_bool_setting("ai_enabled", True):
        raise HTTPException(503, "AI-функции временно отключены администратором.")
    if image and not _get_admin_bool_setting("vision_enabled", True):
        raise HTTPException(503, "Распознавание изображений временно отключено.")
    prepared_img = split_image(image) if image else None
    cache_key = _food_ai_cache_key(text, prepared_img, label_mode)
    cached = _cache_get(cache_key)
    if cached is not None:
        return [dict(x) for x in cached]

    async def _compute():
        parts = []
        if prepared_img:
            mime, b64 = prepared_img
            parts.append({"inline_data": {"mime_type": mime, "data": b64}})
        default_prompt = (
            "Прочитай КБЖУ с этикетки на порцию (если вес не указан — на 100 г)."
            if label_mode
            else "Оцени порцию и КБЖУ по фото."
        )
        parts.append({"text": text.strip() or default_prompt})

        num = {"type": "NUMBER"}
        schema = {
            "type": "OBJECT",
            "required": ["items"],
            "properties": {
                "confidence": {"type": "NUMBER"},
                "needs_clarification": {"type": "BOOLEAN"},
                "items": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "required": ["name", "grams", "kcal", "p", "f", "c"],
                        "properties": {
                            "name": {"type": "STRING"},
                            "grams": num,
                            "kcal": num,
                            "p": num,
                            "f": num,
                            "c": num,
                        },
                    },
                }
            },
        }
        try:
            sys_prompt = PROMPT_FOOD_LABEL if label_mode else (PROMPT_FOOD_VISION if prepared_img else PROMPT_FOOD)
            raw = await _call_gemini_raw(
                sys_prompt, parts, schema, temp=0.2, max_tokens=(350 if label_mode else 500)
            )
        except HTTPException:
            local_items = _local_food_fallback(text) if not prepared_img else []
            if local_items:
                log.info("Using local nutrition fallback for query: %s", _err(text[:100]))
                _cache_set(cache_key, local_items)
                return local_items
            raise

        try:
            obj = _extract_json_obj(raw)
            raw_items = obj.get("items")
            if not isinstance(raw_items, list):
                raw_items = obj.get("food") or obj.get("dishes") or obj.get("products") or []
            parsed = []
            if isinstance(raw_items, list):
                for idx_i, raw_i in enumerate(raw_items[:15]):
                    fallback_n = text.strip()[:80] if len(raw_items) == 1 else f"Блюдо {idx_i + 1}"
                    norm_i = _normalize_ai_item(raw_i, fallback_name=fallback_n)
                    if norm_i:
                        parsed.append(norm_i)
            confidence = max(0.0, min(1.0, _num_from_val(obj.get("confidence"), 0.5)))
            needs_clarification = bool(obj.get("needs_clarification", confidence < 0.65))
            for parsed_item in parsed:
                parsed_item["_confidence"] = confidence
                parsed_item["_needs_clarification"] = needs_clarification
            if not parsed and not prepared_img:
                parsed = _local_food_fallback(text)
            # Cache only usable results; an empty/uncertain parse must be
            # retryable after the user clarifies the food or uploads a better photo.
            if parsed:
                _cache_set(cache_key, parsed)
            return parsed
        except Exception as e:
            local_items = _local_food_fallback(text) if not prepared_img else []
            if local_items:
                _cache_set(cache_key, local_items)
                return local_items
            log.error("AI bad JSON (%s): %s", type(e).__name__, _err(raw[:1000]))
            await adb_log("ERROR", "ai_bad_json", f"{type(e).__name__}: {raw[:180]}")
            raise HTTPException(502, "Не удалось разобрать ответ ИИ. Попробуйте ещё раз.")

    res = await _run_singleflight(cache_key, _compute)
    return [dict(x) for x in res]


def _balance_meal_plan(meals: list[dict], target: dict) -> bool:
    """Make small, bounded portion adjustments toward personal kcal/macros goals.

    Nutrients are scaled from the model/catalog values already attached to each
    item. No foods are added, removed, or silently assigned invented nutrition.
    Returns True only when at least one portion was changed.
    """
    keys = ("kcal", "p", "f", "c")
    goals = {key: max(0.0, float(target.get(key) or 0)) for key in keys}
    if not any(goals.values()):
        return False

    refs = []
    for meal in meals:
        for item in meal.get("items") or []:
            grams = float(item.get("grams") or 0)
            if grams <= 0:
                continue
            refs.append((item, grams, {key: float(item.get(key) or 0) / grams for key in keys}))
    if not refs:
        return False

    def totals_now():
        return {key: sum(float(item.get(key) or 0) for item, _, _ in refs) for key in keys}

    def score(totals):
        # Equal relative importance prevents kcal from drowning out a macro.
        errors = []
        for key in keys:
            if goals[key] > 0:
                errors.append(((totals[key] - goals[key]) / goals[key]) ** 2)
        return sum(errors) / max(len(errors), 1)

    changed = False
    initial = {id(item): grams for item, grams, _ in refs}
    # Coordinate descent with narrow bounds: no item may be scaled beyond
    # 65–150% of its original serving, or outside 15–600 g.
    for _ in range(3):
        for item, original_grams, per_gram in refs:
            current = float(item.get("grams") or original_grams)
            low = max(15.0, original_grams * 0.65)
            high = min(600.0, original_grams * 1.50)
            current_totals = totals_now()
            best_grams = current
            best_score = score(current_totals)
            for candidate in (current * 0.90, current * 0.95, current * 1.05, current * 1.10):
                candidate = round(min(high, max(low, candidate)), 1)
                if abs(candidate - current) < 0.05:
                    continue
                trial = dict(current_totals)
                delta = candidate - current
                for key in keys:
                    trial[key] += per_gram[key] * delta
                candidate_score = score(trial)
                if candidate_score + 1e-10 < best_score:
                    best_score = candidate_score
                    best_grams = candidate
            if abs(best_grams - current) >= 0.5:
                ratio = best_grams / current
                item["grams"] = round(best_grams, 1)
                for key in keys:
                    item[key] = round(float(item.get(key) or 0) * ratio, 1)
                changed = True
    return changed


def _local_mealplan_fallback(target: dict, excluded: str = "") -> dict:
    """Fast offline meal plan using familiar Russian-market foods and user exclusions."""
    wanted = (
        ("Яйца варёные", "Хлеб / батон", "Помидоры"),
        ("Куриная грудка", "Гречка варёная", "Огурцы", "Помидоры", "Растительное масло"),
        ("Котлеты мясные", "Картофель отварной", "Капуста"),
    )
    titles = ("Яйца с хлебом и помидорами", "Курица с гречкой и овощами", "Домашние котлеты с картофелем и капустой")
    meal_keys = ("breakfast", "lunch", "dinner")
    by_name = {str(row.get("name")): row for row in _LOCAL_FOOD_DB}
    blocked = _meal_plan_exclusion_terms(excluded)
    meal_targets = (0.30, 0.40, 0.30)
    meals = []
    for names, title, meal_key, share in zip(wanted, titles, meal_keys, meal_targets):
        rows = [by_name[name] for name in names if name in by_name and not any(term in name.lower() for term in blocked)]
        base_kcal = sum(float(row.get("kcal_100") or 0) * float(row.get("default_g") or 100) / 100 for row in rows)
        desired_kcal = max(100.0, float(target.get("kcal") or 1800) * share)
        scale = min(1.8, max(0.65, desired_kcal / max(base_kcal, 1.0)))
        items = []
        for row in rows:
            grams = round(float(row.get("default_g") or 100) * scale, 1)
            ratio = grams / 100.0
            items.append(Item(
                name=row["name"], grams=grams,
                kcal=float(row.get("kcal_100") or 0) * ratio,
                p=float(row.get("p_100") or 0) * ratio,
                f=float(row.get("f_100") or 0) * ratio,
                c=float(row.get("c_100") or 0) * ratio,
            ).model_dump())
        if items:
            meals.append({"meal": meal_key, "title": title, "items": items})
    auto_adjusted = _balance_meal_plan(meals, target)
    totals = {key: round(sum(float(item.get(key) or 0) for meal in meals for item in meal["items"]), 1) for key in ("kcal", "p", "f", "c")}
    deviations = {key: round((totals[key] - float(target.get(key) or 0)) / max(float(target.get(key) or 1), 1) * 100, 1) for key in totals}
    return {
        "meals": meals,
        "tip": "Резервный вариант: рацион рассчитан по встроенной таблице продуктов; значения ориентировочные, проверьте порции и состав.",
        "totals": totals,
        "target": target,
        "deviation_pct": deviations,
        "needs_review": any(abs(value) > 15 for value in deviations.values()),
        "auto_adjusted": auto_adjusted,
        "fallback": True,
    }


async def ask_mealplan_ai(rem: dict, prefs: str = "", user_ctx: dict | None = None, use_ai: bool = True):
    ctx = user_ctx or {}
    clean_prefs = re.sub(r"\s+", " ", (prefs or "").strip())[:300]
    norm_rem = {
        "kcal": max(round(float(rem.get("kcal") or 0) / 25) * 25, 200),
        "p": max(round(float(rem.get("p") or 0) / 5) * 5, 10),
        "f": max(round(float(rem.get("f") or 0) / 5) * 5, 5),
        "c": max(round(float(rem.get("c") or 0) / 5) * 5, 10),
    }
    cache_key = "mealplan:" + hashlib.sha256(
        json.dumps({"r": norm_rem, "p": clean_prefs.lower(), "c": ctx, "ai": bool(use_ai)}, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()[:20]
    cached = _cache_get(cache_key)
    if cached is not None:
        return json.loads(json.dumps(cached))

    # The one-time free meal plan is generated from the bundled nutrition table.
    # This preserves the feature for Free users without spending paid model tokens.
    if not use_ai:
        fallback = _local_mealplan_fallback(norm_rem, str(ctx.get("allergies") or ""))
        if len(fallback.get("meals") or []) < 2:
            raise HTTPException(400, "Для безопасного рациона с такими исключениями не хватает подходящих продуктов. Уточните список или попробуйте ИИ-генерацию.")
        _cache_set(cache_key, fallback)
        return json.loads(json.dumps(fallback))

    async def _compute():
        num = {"type": "NUMBER"}
        item_schema = {
            "type": "OBJECT",
            "required": ["name", "grams", "kcal", "p", "f", "c"],
            "properties": {"name": {"type": "STRING"}, "grams": num, "kcal": num, "p": num, "f": num, "c": num},
        }
        schema = {
            "type": "OBJECT",
            "required": ["meals", "tip"],
            "properties": {
                "meals": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "required": ["meal", "title", "items"],
                        "properties": {
                            "meal": {"type": "STRING"},
                            "title": {"type": "STRING"},
                            "items": {"type": "ARRAY", "items": item_schema},
                        },
                    },
                },
                "tip": {"type": "STRING"},
            },
        }
        ctx_parts = []
        if ctx.get("goal"):
            ctx_parts.append(f"цель={ctx['goal']}")
        if ctx.get("workouts_per_week") is not None:
            ctx_parts.append(f"тренировок/нед={ctx['workouts_per_week']}({ctx.get('workout_type') or 'mixed'})")
        if ctx.get("food_pref"):
            ctx_parts.append(f"рацион={ctx['food_pref']}")
        if ctx.get("allergies"):
            ctx_parts.append(f"АЛЛЕРГИИ И СТРОГИЕ ИСКЛЮЧЕНИЯ={ctx['allergies']}")
        ctx_line = f"Контекст: {', '.join(ctx_parts)}. " if ctx_parts else ""

        prompt = (
            f"Меню на остаток дня. Цель: {norm_rem['kcal']} ккал, Б {norm_rem['p']} г, "
            f"Ж {norm_rem['f']} г, У {norm_rem['c']} г. "
            f"{ctx_line}"
            f"Пожелания: {clean_prefs or 'разнообразно, привычная домашняя еда'}. "
            "Рынок: Россия. По умолчанию выбирай доступные продукты обычных магазинов: курица, яйца, творог, гречка, рис, макароны, картофель, сезонные овощи и фрукты. "
            "Не делай брокколи, киноа, авокадо, креветки, экзотическую рыбу и дорогие ингредиенты обязательными; используй их только по прямой просьбе. "
            "Режим Choice: разнообразие и свобода выбора, понятные домашние блюда; можно повторно использовать базовые ингредиенты ради удобных покупок. "
            "Учитывай аллергии и строгие исключения из профиля. "
            "Составь полноценный план на остаток дня из 2–4 отдельных приёмов пищи; не ограничивайся одним блюдом. "
            "В каждом приёме должно быть минимум 2 продукта с граммовками и КБЖУ. "
            "Верни полный JSON целиком, не пропускай приёмы пищи и не обрывай массивы. "
            f"meal: breakfast|lunch|dinner|snack."
        )
        try:
            raw = await _call_gemini_raw(
                PROMPT_MEALPLAN, [{"text": prompt}], schema, temp=0.2, timeout_sec=50.0, max_tokens=4096
            )
            data = _extract_json_obj(raw)
            blocked_foods = _meal_plan_exclusion_terms(str(ctx.get("allergies") or ""))
            meals = []
            for ml in (data.get("meals") or [])[:4]:
                if not isinstance(ml, dict):
                    continue
                m_key = ml.get("meal") if ml.get("meal") in MEALS else "snack"
                valid_items = []
                for it in (ml.get("items") or [])[:6]:
                    if isinstance(it, dict):
                        try:
                            normalized_item = _normalize_ai_item(it)
                            if normalized_item and not any(term in normalized_item["name"].lower() for term in blocked_foods):
                                valid_items.append(normalized_item)
                        except Exception:
                            continue
                if len(valid_items) >= 2:
                    meals.append({"meal": m_key, "title": str(ml.get("title") or m_key)[:60], "items": valid_items})
            if len(meals) < 2:
                raise ValueError(f"Incomplete meal plan: only {len(meals)} complete meals generated")

            # Independently audit the model's claimed daily totals. Keep the menu
            # available, but make material deviations visible in server logs.
            totals = {key: 0.0 for key in ("kcal", "p", "f", "c")}
            for meal in meals:
                for item in meal["items"]:
                    for key in totals:
                        totals[key] += float(item.get(key) or 0)
            # Apply a bounded, deterministic portion correction before reporting.
            # Food choices and original nutrition estimates remain intact.
            auto_adjusted = _balance_meal_plan(meals, norm_rem)
            totals = {key: sum(float(item.get(key) or 0) for meal in meals for item in meal["items"]) for key in totals}
            deviations = {
                key: round((totals[key] - float(norm_rem[key])) / max(float(norm_rem[key]), 1.0) * 100, 1)
                for key in totals
            }
            if any(abs(value) > 15 for value in deviations.values()):
                log.warning(
                    "Meal plan differs from target; target=%s actual=%s deviation_pct=%s",
                    norm_rem, {k: round(v, 1) for k, v in totals.items()}, deviations,
                )
            needs_review = any(abs(value) > 15 for value in deviations.values())
            res = {
                "meals": meals,
                "tip": str(data.get("tip") or "")[:240],
                "totals": {k: round(v, 1) for k, v in totals.items()},
                "target": norm_rem,
                "deviation_pct": deviations,
                "needs_review": needs_review,
                "auto_adjusted": auto_adjusted,
            }
            _cache_set(cache_key, res)
            return res
        except Exception as e:
            log.warning("Mealplan AI failed; using local fallback: %s", _err(e))
            await adb_log("WARNING", "mealplan_fallback", _err(e))
            if ctx.get("allergies"):
                raise HTTPException(502, "Не удалось безопасно составить рацион с учётом аллергий. Попробуйте ещё раз или уточните исключения.") from e
            fallback = _local_mealplan_fallback(norm_rem, str(ctx.get("allergies") or ""))
            if len(fallback.get("meals") or []) >= 2:
                _cache_set(cache_key, fallback)
                return fallback
            raise HTTPException(502, "Не удалось сгенерировать рацион, попробуйте ещё раз")

    res = await _run_singleflight(cache_key, _compute)
    return json.loads(json.dumps(res))


def _local_weekly_mealplan_fallback(targets: dict) -> dict:
    """Seven-day offline menu using only foods with known nutrition values."""
    rotations = [
        ("Пн", ("Овсяная каша", "Молоко 2.5%", "Банан"), ("Куриная грудка", "Гречка варёная", "Огурцы", "Помидоры"), ("Котлеты мясные", "Картофель отварной", "Капуста")),
        ("Вт", ("Творог 5%", "Яблоко", "Хлеб / батон"), ("Куриное бедро", "Рис варёный", "Морковь"), ("Омлет", "Макароны варёные", "Помидоры")),
        ("Ср", ("Яйца варёные", "Хлеб / батон", "Огурцы"), ("Фарш мясной", "Макароны варёные", "Капуста"), ("Куриная грудка", "Картофель отварной", "Салат овощной с маслом")),
        ("Чт", ("Сырники", "Сметана 15%", "Яблоко"), ("Куриная грудка", "Рис варёный", "Морковь"), ("Пельмени мясные (варёные)", "Огурцы", "Помидоры")),
        ("Пт", ("Овсяная каша", "Молоко 2.5%", "Яблоко"), ("Котлеты мясные", "Гречка варёная", "Капуста"), ("Куриное бедро", "Макароны варёные", "Огурцы")),
        ("Сб", ("Творог 5%", "Банан", "Орехи"), ("Плов", "Огурцы", "Помидоры"), ("Омлет", "Картофель отварной", "Салат овощной с маслом")),
        ("Вс", ("Яичница", "Хлеб / батон", "Помидоры"), ("Куриная грудка", "Макароны варёные", "Капуста"), ("Суп", "Хлеб / батон", "Творог 5%")),
    ]
    by_name = {str(row.get("name")): row for row in _LOCAL_FOOD_DB}
    shares = (0.30, 0.40, 0.30)
    keys = ("breakfast", "lunch", "dinner")
    titles = ("Завтрак", "Обед", "Ужин")
    days = []
    grocery = {}
    for day_name, *meal_sets in rotations:
        meals = []
        for names, share, meal_key, title in zip(meal_sets, shares, keys, titles):
            rows = [by_name[name] for name in names if name in by_name]
            if not rows:
                continue
            base_kcal = sum(float(row.get("kcal_100") or 0) * float(row.get("default_g") or 100) / 100 for row in rows)
            desired_kcal = max(100.0, float(targets.get("kcal") or 1800) * share)
            scale = min(1.8, max(0.55, desired_kcal / max(base_kcal, 1.0)))
            items = []
            for row in rows:
                grams = round(float(row.get("default_g") or 100) * scale, 1)
                ratio = grams / 100.0
                item = Item(
                    name=row["name"], grams=grams,
                    kcal=float(row.get("kcal_100") or 0) * ratio,
                    p=float(row.get("p_100") or 0) * ratio,
                    f=float(row.get("f_100") or 0) * ratio,
                    c=float(row.get("c_100") or 0) * ratio,
                ).model_dump()
                items.append(item)
                grocery[row["name"]] = round(grocery.get(row["name"], 0) + grams, 1)
            meals.append({"meal": meal_key, "title": title, "items": items})
        _balance_meal_plan(meals, targets)
        totals = {k: round(sum(float(i.get(k) or 0) for m in meals for i in m["items"]), 1) for k in ("kcal", "p", "f", "c")}
        deviations = {k: round((totals[k] - float(targets.get(k) or 0)) / max(float(targets.get(k) or 1), 1) * 100, 1) for k in totals}
        days.append({
            "day": day_name, "meals": meals, "totals": totals,
            "kcal_deviation_pct": deviations["kcal"], "deviation_pct": deviations,
            "needs_review": any(abs(v) > 15 for v in deviations.values()),
        })
    # Rebuild shopping quantities after portion balancing.
    grocery = {}
    for day in days:
        for meal in day.get("meals") or []:
            for item in meal.get("items") or []:
                grocery[item["name"]] = round(grocery.get(item["name"], 0) + float(item.get("grams") or 0), 1)
    week_totals = {key: round(sum(float(day["totals"].get(key) or 0) for day in days), 1) for key in ("kcal", "p", "f", "c")}
    week_target = {key: round(float(targets.get(key) or 0) * 7, 1) for key in ("kcal", "p", "f", "c")}
    week_deviation = {key: round((week_totals[key] - week_target[key]) / max(week_target[key], 1.0) * 100, 1) for key in week_totals}
    return {
        "days": days,
        "target": dict(targets),
        "week_totals": week_totals,
        "week_target": week_target,
        "week_deviation_pct": week_deviation,
        "needs_review": any(day.get("needs_review") for day in days),
        "grocery": [{"name": name, "grams": grams} for name, grams in sorted(grocery.items())],
        "tip": "Резервное меню рассчитано по встроенной таблице продуктов. Порции скорректированы в безопасных пределах; КБЖУ ориентировочные.",
        "fallback": True,
    }


async def ask_ai_weekly_plan(targets: dict, prefs: str, profile: dict, cache_key: str):
    num_schema = {"type": "NUMBER"}
    item_schema = {"type": "OBJECT", "required": ["name", "grams", "kcal", "p", "f", "c"], "properties": {
        "name": {"type": "STRING"}, "grams": num_schema, "kcal": num_schema,
        "p": num_schema, "f": num_schema, "c": num_schema,
    }}
    meal_schema = {"type": "OBJECT", "required": ["meal", "title", "items"], "properties": {
        "meal": {"type": "STRING"}, "title": {"type": "STRING"},
        "items": {"type": "ARRAY", "items": item_schema},
    }}
    schema = {"type": "OBJECT", "required": ["days", "tip"], "properties": {
        "days": {"type": "ARRAY", "items": {"type": "OBJECT", "required": ["day", "meals"], "properties": {
            "day": {"type": "STRING"}, "meals": {"type": "ARRAY", "items": meal_schema},
        }}}, "tip": {"type": "STRING"},
    }}
    prompt = (
        "Составь меню на 7 дней: строго 3 приёма пищи в день. В каждом приёме 2–3 простых продукта, "
        "реалистичные граммовки и КБЖУ для указанной порции. Рынок — Россия: обычные продукты из магазинов у дома. "
        "Основа: курица, яйца, творог, гречка, рис, макароны, картофель, капуста, морковь, огурцы, помидоры и сезонные фрукты. "
        "Не используй брокколи, киноа, авокадо, креветки, дорогую или редкую рыбу без прямой просьбы. "
        "Режим Choice: разнообразное домашнее меню без диетической экзотики; повторяй часть ингредиентов между днями для разумного списка покупок, но не повторяй одинаковые блюда подряд. "
        "КРИТИЧЕСКИ ВАЖНО: эти значения — персональная дневная норма конкретного пользователя, а не пример. "
        "Каждый из 7 дней должен быть рассчитан отдельно и максимально близко к каждой цели КБЖУ; "
        "стремись к отклонению не более 10% по калориям, белкам, жирам и углеводам. "
        "Не считай калории отдельно от макросов: ориентир энергии = белки*4 + жиры*9 + углеводы*4; "
        "не завышай и не занижай значения продуктов ради красивого совпадения. "
        "Распредели дневную норму между тремя приёмами пищи примерно 30/40/30 процентов, "
        "но сохраняй нормальные человеческие порции и не используй один продукт в чрезмерном количестве. "
        "Если все четыре цели нельзя одновременно приблизить обычными продуктами, честно укажи это в tip. "
        "Верни только JSON без markdown. Целевой дневной ориентир: "
        f"{targets['kcal']} ккал, белки {targets['p']} г, жиры {targets['f']} г, углеводы {targets['c']} г. "
        f"Предпочтения: {prefs or 'простые доступные продукты'}. Аллергии и строгие исключения: {profile.get('allergies') or 'не указаны'}. Исключи эти продукты и их очевидные производные. "
        f"Профиль: {json.dumps(profile, ensure_ascii=False)}. "
        "В поле day используй Пн, Вт, Ср, Чт, Пт, Сб, Вс."
    )
    try:
        raw = await _call_gemini_raw(
            "Ты составляешь практичный рацион питания. Не выдавай медицинских обещаний. Возвращай только JSON по схеме.",
            [{"text": prompt}], schema, temp=0.2, timeout_sec=65.0, max_tokens=8192,
        )
    except Exception as exc:
        log.warning("Weekly mealplan AI failed; using local fallback: %s", _err(exc))
        if profile.get("allergies"):
            raise HTTPException(502, "Не удалось безопасно составить меню с учётом аллергий. Попробуйте позже.") from exc
        fallback = _local_weekly_mealplan_fallback(targets)
        _cache_set(cache_key, fallback)
        return fallback
    try:
        data = _extract_json_obj(raw)
        blocked_foods = _meal_plan_exclusion_terms(str(profile.get("allergies") or ""))
        days = []
        grocery = {}
        for day in (data.get("days") or [])[:7]:
            if not isinstance(day, dict):
                continue
            meals = []
            for meal in (day.get("meals") or [])[:3]:
                if not isinstance(meal, dict):
                    continue
                meal_key = meal.get("meal") if meal.get("meal") in ("breakfast", "lunch", "dinner", "snack") else "snack"
                items = []
                for raw_item in (meal.get("items") or [])[:4]:
                    item = _normalize_ai_item(raw_item)
                    if item and not any(term in item["name"].lower() for term in blocked_foods):
                        items.append(item)
                if len(items) >= 2:
                    meals.append({"meal": meal_key, "title": str(meal.get("title") or meal_key)[:60], "items": items})
                    for item in items:
                        grocery[item["name"]] = round(grocery.get(item["name"], 0) + float(item["grams"]), 1)
            if len(meals) == 3:
                _balance_meal_plan(meals, targets)
                totals = {k: round(sum(float(i.get(k) or 0) for m in meals for i in m["items"]), 1) for k in ("kcal", "p", "f", "c")}
                deviations = {k: round((totals[k] - float(targets[k])) / max(float(targets[k]), 1) * 100, 1) for k in ("kcal", "p", "f", "c")}
                days.append({
                    "day": str(day.get("day") or f"День {len(days)+1}")[:12],
                    "meals": meals,
                    "totals": totals,
                    "kcal_deviation_pct": deviations["kcal"],
                    "deviation_pct": deviations,
                    "needs_review": any(abs(v) > 15 for v in deviations.values()),
                })
        if len(days) != 7:
            raise ValueError(f"Incomplete weekly meal plan: {len(days)} complete days")
        # Rebuild shopping quantities from final, balanced portions.
        grocery = {}
        for day in days:
            for meal in day.get("meals") or []:
                for item in meal.get("items") or []:
                    grocery[item["name"]] = round(grocery.get(item["name"], 0) + float(item.get("grams") or 0), 1)
        # Aggregate the whole week as well as each day so the client can
        # compare the plan with the same personal targets used by the diary.
        week_totals = {
            key: round(sum(float(day.get("totals", {}).get(key) or 0) for day in days), 1)
            for key in ("kcal", "p", "f", "c")
        }
        weekly_targets = {key: round(float(targets.get(key) or 0) * 7, 1) for key in ("kcal", "p", "f", "c")}
        week_deviations = {
            key: round((week_totals[key] - weekly_targets[key]) / max(weekly_targets[key], 1.0) * 100, 1)
            for key in week_totals
        }
        result = {
            "days": days,
            "target": dict(targets),
            "week_totals": week_totals,
            "week_target": weekly_targets,
            "week_deviation_pct": week_deviations,
            "needs_review": any(day.get("needs_review") for day in days),
            "grocery": [{"name": k, "grams": v} for k, v in sorted(grocery.items())],
            "tip": str(data.get("tip") or "")[:240],
        }
    except Exception as exc:
        log.warning("Weekly mealplan response invalid; using complete local fallback: %s", _err(exc))
        if profile.get("allergies"):
            raise HTTPException(502, "Ответ ИИ не прошёл проверку ограничений. Попробуйте ещё раз.") from exc
        result = _local_weekly_mealplan_fallback(targets)
    _cache_set(cache_key, result)
    return result


async def ask_ai_norms_adjustment(profile_dict: dict, base_norms: dict) -> dict | None:
    if not (AI_KEY or _relay_targets() or _free_fallback_targets() or OPENAI_API_KEY):
        return None
    cache_key = "norms:" + hashlib.sha256(
        json.dumps({"p": profile_dict, "n": base_norms}, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()[:20]
    cached = _cache_get(cache_key)
    if cached is not None:
        return dict(cached)

    schema = {
        "type": "OBJECT",
        "required": ["kcal", "p", "f", "c", "note"],
        "properties": {
            "kcal": {"type": "NUMBER"},
            "p": {"type": "NUMBER"},
            "f": {"type": "NUMBER"},
            "c": {"type": "NUMBER"},
            "note": {"type": "STRING"},
        },
    }
    sys_p = (
        "Скорректируй норму КБЖУ в пределах ±12% по ккал и ±15% по макросам под профиль. "
        'Только JSON: {"kcal":0,"p":0,"f":0,"c":0,"note":"..."}.'
    )
    usr_p = (
        f"Профиль: {json.dumps(profile_dict, ensure_ascii=False)}. "
        f"База: {json.dumps(base_norms, ensure_ascii=False)}."
    )
    try:
        raw = await asyncio.wait_for(
            _call_gemini_raw(
                sys_p, [{"text": usr_p}], schema, temp=0.2, timeout_sec=12.0, max_tokens=250
            ),
            timeout=15.0,
        )
        data = _extract_json_obj(raw)
        min_kcal = 1500 if profile_dict.get("sex") == "m" else 1200
        low_k = max(min_kcal, round(base_norms["kcal"] * 0.88))
        high_k = min(10000, round(base_norms["kcal"] * 1.12))
        kcal = max(low_k, min(high_k, round(float(data.get("kcal", base_norms["kcal"])))))

        p = max(30, min(600, round(float(data.get("p", base_norms["p"])))))
        f = max(20, min(600, round(float(data.get("f", base_norms["f"])))))
        c = max(0, min(1500, round(float(data.get("c", base_norms["c"])))))

        res = {"kcal": kcal, "p": p, "f": f, "c": c, "note": str(data.get("note") or "")[:180]}
        _cache_set(cache_key, res)
        return dict(res)
    except Exception as e:
        log.info("AI norm refinement skipped/fallback: %s", _err(e))
        return None


MOSCOW_TZ = ZoneInfo("Europe/Moscow")
FREE_DAILY_AI_LIMIT = int(os.getenv("FREE_DAILY_AI_LIMIT", os.getenv("FREE_AI_LIMIT", "5")))


def _now_moscow() -> datetime:
    return datetime.now(MOSCOW_TZ)


def _today_moscow_str() -> str:
    return _now_moscow().date().isoformat()


def _current_month_str() -> str:
    return _now_moscow().strftime("%Y-%m")


def _reserve_weighted_ai_credits(uid: int, request_id: str, feature: str, charge_credits: bool = True) -> dict:
    """Atomically reserve weighted credits and conservative spend budget before a model call."""
    credits = operation_credits(feature)
    # No provider call is allowed until real per-token prices are configured.
    # Zero/default rates must never be treated as free AI.
    input_rate = _get_admin_float_setting("input_cost_usd_per_1m", 0.0)
    output_rate = _get_admin_float_setting("output_cost_usd_per_1m", 0.0)
    if input_rate <= 0 or output_rate <= 0:
        return {"ok": False, "reason": "provider_pricing_not_configured"}
    now_ts = int(time.time())
    day_key = _today_moscow_str()
    month_key = _current_month_str()
    event_id = f"reserve:{int(uid)}:{request_id}"[:180]

    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(_pg_sql(
                "SELECT pro_until,pro_started_at,extra_ai_credits,is_blocked,ai_disabled,"
            "ai_credit_limit_override,ai_daily_credit_limit_override,ai_photo_limit_override "
            "FROM users WHERE id=? FOR UPDATE"
            ), (int(uid),))
            user = cur.fetchone()
            if not user or int(user.get("is_blocked") or 0) == 1:
                return {"ok": False, "reason": "blocked"}
            if int(user.get("ai_disabled") or 0) == 1:
                return {"ok": False, "reason": "user_ai_disabled"}
            if not _get_admin_bool_setting("ai_enabled", True):
                return {"ok": False, "reason": "ai_disabled"}
            if feature in ("food_photo", "food_label") and not _get_admin_bool_setting("vision_enabled", True):
                return {"ok": False, "reason": "vision_disabled"}
            if feature in ("daily_mealplan", "weekly_mealplan", "meal_alternative", "ingredient_alternative", "prep_plan") and not _get_admin_bool_setting("mealplan_ai_enabled", True):
                return {"ok": False, "reason": "mealplan_ai_disabled"}
            existing = cur.execute(_pg_sql(
                "SELECT period_key,metadata_json FROM ai_credit_ledger WHERE event_id=?"
            ), (event_id,)).fetchone()
            if existing:
                # A reservation key is single-use. Returning ok=True here could
                # authorize a second provider call without a second credit debit.
                finalized = cur.execute(_pg_sql(
                    "SELECT event_id FROM ai_credit_ledger WHERE event_id IN (?,?) LIMIT 1"
                ), (f"release:{int(uid)}:{request_id}"[:180],
                    f"settle:{int(uid)}:{request_id}"[:180])).fetchone()
                if finalized:
                    return {"ok": False, "reason": "request_already_finalized"}
                return {"ok": False, "reason": "request_already_reserved"}
            rpm_limit = _get_admin_int_setting("ai_user_requests_per_minute", 6)
            if rpm_limit > 0:
                cur.execute(_pg_sql("SELECT COUNT(*) AS cnt FROM ai_usage WHERE uid=? AND ts>=?"),
                            (int(uid), now_ts - 60))
                if int((cur.fetchone() or {}).get("cnt") or 0) >= rpm_limit:
                    return {"ok": False, "reason": "rate_limit"}
            concurrency_limit = _get_admin_int_setting("ai_global_concurrency_limit", 8)
            if concurrency_limit > 0:
                cur.execute(_pg_sql(
                    "SELECT COUNT(*) AS cnt FROM ai_requests WHERE status='processing' AND updated_at>=?"
                ), (now_ts - 180,))
                if int((cur.fetchone() or {}).get("cnt") or 0) > concurrency_limit:
                    return {"ok": False, "reason": "global_concurrency_limit"}
            is_pro = int(user.get("pro_until") or 0) > now_ts
            tier = "pro" if is_pro else "free"
            anchor = int(user.get("pro_started_at") or 0) if is_pro else 0
            if is_pro and not anchor:
                anchor = now_ts
                cur.execute(_pg_sql("UPDATE users SET pro_started_at=? WHERE id=? AND COALESCE(pro_started_at,0)=0"), (anchor, int(uid)))
            start_ts, end_ts, period_key = rolling_period(now_ts, anchor if is_pro else None)
            configured_grant = _get_admin_int_setting("pro_period_credits", PRO_PERIOD_CREDITS) if is_pro else _get_admin_int_setting("free_monthly_credits", FREE_MONTHLY_CREDITS)
            monthly_override = int(user.get("ai_credit_limit_override") if user.get("ai_credit_limit_override") is not None else -1)
            grant = max(0, monthly_override if monthly_override >= 0 else configured_grant)
            spend_limit = Decimal(str(_get_admin_float_setting("pro_period_budget_usd", float(PRO_PERIOD_SPEND_USD)) if is_pro else _get_admin_float_setting("free_period_budget_usd", float(FREE_MONTHLY_SPEND_USD))))
            daily_credit_limit = _get_admin_int_setting("pro_daily_credits", PRO_DAILY_CREDITS) if is_pro else 0
            daily_operations_limit = _get_admin_int_setting("free_daily_operations", FREE_DAILY_OPERATIONS)
            daily_override = int(user.get("ai_daily_credit_limit_override") if user.get("ai_daily_credit_limit_override") is not None else -1)
            if is_pro and daily_override >= 0:
                daily_credit_limit = daily_override
            elif not is_pro and daily_override >= 0:
                daily_operations_limit = daily_override
            photo_limit = _get_admin_int_setting("pro_photo_limit", 1000) if is_pro else _get_admin_int_setting("free_photo_limit", FREE_MONTHLY_PHOTO_OPERATIONS)
            photo_override = int(user.get("ai_photo_limit_override") if user.get("ai_photo_limit_override") is not None else -1)
            if photo_override >= 0:
                photo_limit = photo_override
            cur.execute(_pg_sql(
                "INSERT INTO ai_periods(uid,period_key,tier,starts_at,ends_at,credits_granted,spend_limit_usd,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(uid,period_key) DO NOTHING"
            ), (int(uid), period_key, tier, start_ts, end_ts, grant, str(spend_limit), now_ts, now_ts))
            cur.execute(_pg_sql(
                "UPDATE ai_periods SET credits_granted=GREATEST(credits_used,?),spend_limit_usd=?,updated_at=? "
                "WHERE uid=? AND period_key=?"
            ), (grant, str(spend_limit), now_ts, int(uid), period_key))
            cur.execute(_pg_sql(
                "SELECT credits_granted,credits_used,spend_limit_usd,spend_reserved_usd,spend_actual_usd,"
                "photo_operations_used,daily_credits_used,daily_key,daily_operations_used "
                "FROM ai_periods WHERE uid=? AND period_key=? FOR UPDATE"
            ), (int(uid), period_key))
            period = cur.fetchone()
            if not period:
                raise RuntimeError("AI billing period could not be created")
            daily_used = int(period.get("daily_credits_used") or 0) if str(period.get("daily_key") or "") == day_key else 0
            daily_ops = int(period.get("daily_operations_used") or 0) if str(period.get("daily_key") or "") == day_key else 0
            photo_ops = int(period.get("photo_operations_used") or 0)
            if not is_pro and daily_ops >= daily_operations_limit:
                return {"ok": False, "reason": "daily_limit", "tier": tier, "period_key": period_key}
            if is_pro and daily_used + credits > daily_credit_limit:
                return {"ok": False, "reason": "daily_limit", "tier": tier, "period_key": period_key}
            if feature in ("food_photo", "food_label") and photo_ops >= photo_limit:
                return {"ok": False, "reason": "photo_limit", "tier": tier, "period_key": period_key}
            remaining = max(0, int(period.get("credits_granted") or grant) - int(period.get("credits_used") or 0))
            source = "ticket" if not charge_credits else "period"
            extra = int(user.get("extra_ai_credits") or 0)
            period_debit = min(remaining, credits) if charge_credits else 0
            extra_debit = credits - period_debit if charge_credits else 0
            if extra_debit > extra:
                return {"ok": False, "reason": "credits_exhausted", "tier": tier, "period_key": period_key}
            if extra_debit and period_debit:
                source = "mixed"
            elif extra_debit:
                source = "extra"
            period_limit_raw = period.get("spend_limit_usd")
            period_limit = spend_limit if period_limit_raw is None else Decimal(str(period_limit_raw))
            if period_limit <= 0:
                return {"ok": False, "reason": "user_spend_limit", "tier": tier, "period_key": period_key}
            unit_budget = period_limit / Decimal(max(1, grant))
            reserve_cost = (unit_budget * Decimal(credits)).quantize(Decimal("0.000001"))
            period_spend = Decimal(str(period.get("spend_actual_usd") or 0)) + Decimal(str(period.get("spend_reserved_usd") or 0))
            if period_spend + reserve_cost > period_limit:
                return {"ok": False, "reason": "user_spend_limit", "tier": tier, "period_key": period_key}
            cur.execute(_pg_sql(
                "INSERT INTO ai_global_budget(month_key,spend_limit_usd,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(month_key) DO UPDATE SET spend_limit_usd=EXCLUDED.spend_limit_usd,updated_at=EXCLUDED.updated_at"
            ), (month_key, str(_get_admin_float_setting("global_monthly_budget_usd", float(GLOBAL_MONTHLY_SPEND_USD))), now_ts))
            cur.execute(_pg_sql(
                "SELECT spend_limit_usd,spend_reserved_usd,spend_actual_usd FROM ai_global_budget WHERE month_key=? FOR UPDATE"
            ), (month_key,))
            global_budget = cur.fetchone()
            global_spend = Decimal(str(global_budget.get("spend_actual_usd") or 0)) + Decimal(str(global_budget.get("spend_reserved_usd") or 0))
            global_limit_raw = global_budget.get("spend_limit_usd")
            global_limit = GLOBAL_MONTHLY_SPEND_USD if global_limit_raw is None else Decimal(str(global_limit_raw))
            if global_limit <= 0 or global_spend + reserve_cost > global_limit:
                return {"ok": False, "reason": "global_spend_limit", "tier": tier, "period_key": period_key}
            daily_budget_limit = _get_admin_float_setting("global_daily_budget_usd", 0.15)
            cur.execute(_pg_sql(
                "INSERT INTO ai_daily_budget(day_key,spend_limit_usd,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(day_key) DO UPDATE SET spend_limit_usd=EXCLUDED.spend_limit_usd,updated_at=EXCLUDED.updated_at"
            ), (day_key, str(daily_budget_limit), now_ts))
            cur.execute(_pg_sql(
                "SELECT spend_limit_usd,spend_reserved_usd,spend_actual_usd FROM ai_daily_budget WHERE day_key=? FOR UPDATE"
            ), (day_key,))
            daily_budget = cur.fetchone()
            daily_spend = Decimal(str(daily_budget.get("spend_actual_usd") or 0)) + Decimal(str(daily_budget.get("spend_reserved_usd") or 0))
            daily_limit_raw = daily_budget.get("spend_limit_usd")
            daily_limit = Decimal(str(daily_budget_limit)) if daily_limit_raw is None else Decimal(str(daily_limit_raw))
            if daily_limit <= 0 or daily_spend + reserve_cost > daily_limit:
                return {"ok": False, "reason": "global_daily_spend_limit", "tier": tier, "period_key": period_key}
            if extra_debit:
                cur.execute(_pg_sql("UPDATE users SET extra_ai_credits=extra_ai_credits-? WHERE id=?"), (extra_debit, int(uid)))
            if charge_credits:
                cur.execute(_pg_sql(
                    "UPDATE ai_periods SET credits_used=credits_used+?,spend_reserved_usd=spend_reserved_usd+?,"
                    "daily_credits_used=?,daily_key=?,daily_operations_used=?,"
                    "photo_operations_used=photo_operations_used+?,updated_at=? WHERE uid=? AND period_key=?"
                ), (period_debit, str(reserve_cost), daily_used + credits, day_key, daily_ops + 1,
                    1 if feature in ("food_photo", "food_label") else 0, now_ts, int(uid), period_key))
            else:  # a separately purchased meal-plan ticket covers credits, not provider spend
                cur.execute(_pg_sql(
                    "UPDATE ai_periods SET spend_reserved_usd=spend_reserved_usd+?,daily_credits_used=?,"
                    "daily_key=?,daily_operations_used=?,updated_at=? WHERE uid=? AND period_key=?"
                ), (str(reserve_cost), daily_used + credits, day_key, daily_ops + 1, now_ts, int(uid), period_key))
            cur.execute(_pg_sql(
                "UPDATE ai_global_budget SET spend_reserved_usd=spend_reserved_usd+?,updated_at=? WHERE month_key=?"
            ), (str(reserve_cost), now_ts, month_key))
            cur.execute(_pg_sql(
                "UPDATE ai_daily_budget SET spend_reserved_usd=spend_reserved_usd+?,updated_at=? WHERE day_key=?"
            ), (str(reserve_cost), now_ts, day_key))
            metadata = {"feature": feature, "tier": tier, "credits": credits,
                        "credits_debited": period_debit + extra_debit, "period_credits_debited": period_debit, "extra_credits_debited": extra_debit, "source": source,
                        "period_key": period_key, "month_key": month_key, "day_key": day_key,
                        "reserved_cost_usd": str(reserve_cost)}
            cur.execute(_pg_sql(
                "INSERT INTO ai_credit_ledger(uid,event_id,period_key,operation,credits_delta,metadata_json,created_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(event_id) DO NOTHING"
            ), (int(uid), event_id, period_key, "reserve:" + feature, -(credits if charge_credits else 0),
                json.dumps(metadata, separators=(",", ":")), now_ts))
            cur.execute(_pg_sql(
                "UPDATE ai_requests SET feature=?,tier=?,credits_reserved=?,reserved_cost_usd=? "
                "WHERE uid=? AND request_id=?"
            ), (feature, tier, credits, str(reserve_cost), int(uid), request_id))
            return {"ok": True, **metadata}
    return _run_in_conn(_op)


def _release_weighted_ai_credits(uid: int, request_id: str) -> None:
    """Release a reservation only when no provider attempt has been recorded."""
    now_ts = int(time.time())
    reserve_event = f"reserve:{int(uid)}:{request_id}"[:180]
    release_event = f"release:{int(uid)}:{request_id}"[:180]

    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(_pg_sql(
                "SELECT period_key,metadata_json FROM ai_credit_ledger WHERE event_id=? FOR UPDATE"
            ), (reserve_event,))
            row = cur.fetchone()
            if not row:
                return
            cur.execute(_pg_sql("SELECT id FROM ai_credit_ledger WHERE event_id=?"), (release_event,))
            if cur.fetchone():
                return
            cur.execute(_pg_sql("SELECT id FROM ai_credit_ledger WHERE event_id=?"),
                        (f"settle:{int(uid)}:{request_id}"[:180],))
            if cur.fetchone():
                return
            meta = json.loads(row.get("metadata_json") or "{}")
            period_key = str(meta.get("period_key") or row.get("period_key") or "")
            month_key = str(meta.get("month_key") or "")
            day_key = str(meta.get("day_key") or _today_moscow_str())
            period_debit = int(meta.get("period_credits_debited") or 0)
            extra_debit = int(meta.get("extra_credits_debited") or 0)
            credits = int(meta.get("credits") or 0)
            reserved_cost = str(meta.get("reserved_cost_usd") or "0")
            feature = str(meta.get("feature") or "")
            if extra_debit:
                cur.execute(_pg_sql(
                    "UPDATE users SET extra_ai_credits=COALESCE(extra_ai_credits,0)+? WHERE id=?"
                ), (extra_debit, int(uid)))
            cur.execute(_pg_sql(
                "UPDATE ai_periods SET credits_used=GREATEST(0,credits_used-?),"
                "spend_reserved_usd=GREATEST(0,spend_reserved_usd-?),"
                "daily_credits_used=CASE WHEN daily_key=? THEN GREATEST(0,daily_credits_used-?) ELSE daily_credits_used END,"
                "daily_operations_used=CASE WHEN daily_key=? THEN GREATEST(0,daily_operations_used-1) ELSE daily_operations_used END,"
                "photo_operations_used=CASE WHEN ? IN ('food_photo','food_label') THEN GREATEST(0,photo_operations_used-1) ELSE photo_operations_used END,"
                "updated_at=? WHERE uid=? AND period_key=?"
            ), (period_debit, reserved_cost, day_key, credits, day_key, feature, now_ts, int(uid), period_key))
            if month_key:
                cur.execute(_pg_sql(
                    "UPDATE ai_global_budget SET spend_reserved_usd=GREATEST(0,spend_reserved_usd-?),updated_at=? WHERE month_key=?"
                ), (reserved_cost, now_ts, month_key))
            if day_key:
                cur.execute(_pg_sql(
                    "UPDATE ai_daily_budget SET spend_reserved_usd=GREATEST(0,spend_reserved_usd-?),updated_at=? WHERE day_key=?"
                ), (reserved_cost, now_ts, day_key))
            cur.execute(_pg_sql(
                "INSERT INTO ai_credit_ledger(uid,event_id,period_key,operation,credits_delta,metadata_json,created_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(event_id) DO NOTHING"
            ), (int(uid), release_event, period_key, "release:" + feature, credits,
                json.dumps({"reason": "pre_provider_failure"}, separators=(",", ":")), now_ts))

    _run_in_conn(_op)


def _settle_weighted_ai_credits(uid: int, request_id: str) -> None:
    """Convert a reservation into a conservative spend charge; never erase provider-attempt cost."""
    now_ts = int(time.time())
    reserve_event = f"reserve:{int(uid)}:{request_id}"[:180]
    settle_event = f"settle:{int(uid)}:{request_id}"[:180]
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(_pg_sql("SELECT period_key,metadata_json FROM ai_credit_ledger WHERE event_id=? FOR UPDATE"), (reserve_event,))
            row = cur.fetchone()
            if not row:
                return
            cur.execute(_pg_sql("SELECT id FROM ai_credit_ledger WHERE event_id=?"), (settle_event,))
            if cur.fetchone():
                return
            meta = json.loads(row.get("metadata_json") or "{}")
            reserved_cost = Decimal(str(meta.get("reserved_cost_usd") or 0))
            cur.execute(_pg_sql(
                "SELECT COUNT(*) AS calls,COALESCE(SUM(estimated_cost_usd),0) AS actual_cost,"
                "COUNT(*) FILTER (WHERE cost_source='unpriced') AS unpriced_calls "
                "FROM ai_usage WHERE uid=? AND request_id=?"
            ), (int(uid), request_id))
            usage_row = cur.fetchone() or {}
            calls = int(usage_row.get("calls") or 0)
            # Use provider token pricing only when every recorded attempt is priced.
            # Otherwise retain the conservative pre-call reservation; zero is never
            # interpreted as evidence that a provider call was free.
            if calls > 0 and int(usage_row.get("unpriced_calls") or 0) == 0:
                cost = Decimal(str(usage_row.get("actual_cost") or 0))
            else:
                cost = reserved_cost
            meta["actual_cost_usd"] = str(cost)
            meta["cost_source"] = "provider_token_rates" if calls > 0 and int(usage_row.get("unpriced_calls") or 0) == 0 else "conservative_reservation"
            period_key = str(meta.get("period_key") or "")
            month_key = str(meta.get("month_key") or _current_month_str())
            cur.execute(_pg_sql(
                "UPDATE ai_periods SET spend_reserved_usd=GREATEST(0,spend_reserved_usd-?),"
                "spend_actual_usd=spend_actual_usd+?,updated_at=? WHERE uid=? AND period_key=?"
            ), (str(reserved_cost), str(cost), now_ts, int(uid), period_key))
            cur.execute(_pg_sql(
                "UPDATE ai_global_budget SET spend_reserved_usd=GREATEST(0,spend_reserved_usd-?),"
                "spend_actual_usd=spend_actual_usd+?,updated_at=? WHERE month_key=?"
            ), (str(reserved_cost), str(cost), now_ts, month_key))
            day_key = str(meta.get("day_key") or _today_moscow_str())
            cur.execute(_pg_sql(
                "UPDATE ai_daily_budget SET spend_reserved_usd=GREATEST(0,spend_reserved_usd-?),"
                "spend_actual_usd=spend_actual_usd+?,updated_at=? WHERE day_key=?"
            ), (str(reserved_cost), str(cost), now_ts, day_key))
            cur.execute(_pg_sql(
                "INSERT INTO ai_credit_ledger(uid,event_id,period_key,operation,credits_delta,metadata_json,created_at) "
                "VALUES(?,?,?,?,0,?,?) ON CONFLICT(event_id) DO NOTHING"
            ), (int(uid), settle_event, period_key, "settle", json.dumps(meta, separators=(",", ":")), now_ts))
            cur.execute(_pg_sql(
                "UPDATE ai_requests SET actual_cost_usd=?,settled_at=? WHERE uid=? AND request_id=?"
            ), (str(cost), now_ts, int(uid), request_id))
    _run_in_conn(_op)


def _weighted_billing_status(billing: dict) -> int:
    reason = str((billing or {}).get("reason") or "")
    return 503 if reason in {"provider_pricing_not_configured", "ai_disabled", "vision_disabled", "mealplan_ai_disabled"} else 402


def _weighted_billing_message(billing: dict, fallback: str) -> str:
    reason = str((billing or {}).get("reason") or "")
    if reason == "provider_pricing_not_configured":
        return "AI временно недоступен: администратор ещё не настроил тарифы AI-провайдера. Попробуйте позже."
    if reason in ("global_spend_limit", "global_daily_spend_limit"):
        return "AI временно приостановлен: достигнут общий лимит расходов. Базовый дневник и ручные записи доступны."
    if reason in ("user_ai_disabled", "ai_disabled", "vision_disabled", "mealplan_ai_disabled"):
        return "Эта AI-функция временно отключена администратором."
    if reason == "rate_limit":
        return "Слишком много запросов за короткое время. Подождите немного и попробуйте снова."
    if reason == "global_concurrency_limit":
        return "Сейчас много запросов к AI. Попробуйте ещё раз через несколько секунд."
    if reason == "user_spend_limit":
        return "Достигнут лимит AI-бюджета на ваш период. Базовый дневник и ручные записи остаются доступны."
    if reason == "daily_limit":
        return "Дневной лимит AI-кредитов исчерпан. Попробуйте завтра или продолжайте вести дневник вручную."
    if reason == "photo_limit":
        return "Лимит AI-фото на этот месяц исчерпан. Можно добавить еду вручную или продолжить с текстом."
    return fallback


def _weighted_ai_status(uid: int) -> dict:
    now_ts = int(time.time())
    user = run(
        "SELECT pro_until,pro_started_at,ai_credit_limit_override,ai_daily_credit_limit_override,"
        "ai_photo_limit_override,ai_disabled FROM users WHERE id=?", (int(uid),)
    )
    if not user:
        return {}
    user_row = user[0]
    is_pro = int(user_row.get("pro_until") or 0) > now_ts
    configured_grant = _get_admin_int_setting("pro_period_credits", PRO_PERIOD_CREDITS) if is_pro else _get_admin_int_setting("free_monthly_credits", FREE_MONTHLY_CREDITS)
    monthly_override = int(user_row.get("ai_credit_limit_override") if user_row.get("ai_credit_limit_override") is not None else -1)
    configured_grant = max(0, monthly_override if monthly_override >= 0 else configured_grant)
    daily_override = int(user_row.get("ai_daily_credit_limit_override") if user_row.get("ai_daily_credit_limit_override") is not None else -1)
    daily_limit = _get_admin_int_setting("pro_daily_credits", PRO_DAILY_CREDITS) if is_pro else _get_admin_int_setting("free_daily_operations", FREE_DAILY_OPERATIONS)
    if daily_override >= 0:
        daily_limit = daily_override
    photo_limit = _get_admin_int_setting("pro_photo_limit", 1000) if is_pro else _get_admin_int_setting("free_photo_limit", FREE_MONTHLY_PHOTO_OPERATIONS)
    photo_override = int(user_row.get("ai_photo_limit_override") if user_row.get("ai_photo_limit_override") is not None else -1)
    if photo_override >= 0:
        photo_limit = photo_override
    start_ts, end_ts, key = rolling_period(now_ts, int(user_row.get("pro_started_at") or now_ts) if is_pro else None)
    rows = run("SELECT credits_granted,credits_used,spend_limit_usd,spend_reserved_usd,spend_actual_usd,daily_credits_used,daily_key,daily_operations_used,photo_operations_used FROM ai_periods WHERE uid=? AND period_key=?", (int(uid), key))
    if not rows:
        return {
            "credit_tier": "pro" if is_pro else "free",
            "credits_granted": configured_grant, "credits_used": 0,
            "credits_remaining": configured_grant, "credits_period_ends_at": end_ts,
            "credits_daily_limit": daily_limit, "credits_photo_limit": photo_limit,
            "ai_disabled": int(user_row.get("ai_disabled") or 0) == 1,
        }
    row = rows[0]
    granted = max(int(row.get("credits_used") or 0), configured_grant)
    return {"credit_tier": "pro" if is_pro else "free", "credits_granted": granted,
            "credits_used": int(row.get("credits_used") or 0),
            "credits_remaining": max(0, granted-int(row.get("credits_used") or 0)),
            "credits_period_ends_at": end_ts, "credits_daily_used": int(row.get("daily_credits_used") or 0),
            "credits_daily_limit": daily_limit, "credits_photo_limit": photo_limit,
            "ai_disabled": int(user_row.get("ai_disabled") or 0) == 1,
            "credits_photo_used": int(row.get("photo_operations_used") or 0),
            "ai_budget_limit_usd": float(row.get("spend_limit_usd") or 0),
            "ai_budget_reserved_usd": float(row.get("spend_reserved_usd") or 0),
            "ai_budget_charged_usd": float(row.get("spend_actual_usd") or 0)}


def ai_status(u):
    now_ts = time.time()
    cur_month = _current_month_str()
    today_str = _today_moscow_str()
    pro = (u.get("pro_until") or 0) > now_ts

    global_free_limit = _get_admin_int_setting("free_monthly_limit", FREE_MONTHLY_LIMIT)
    global_pro_limit = _get_admin_int_setting("pro_daily_limit", PRO_LIMIT)
    global_pro_month_cap = _get_admin_int_setting("pro_monthly_cap", PRO_MONTHLY_REQUEST_CAP)
    free_override = int(u.get("free_ai_limit_override") if u.get("free_ai_limit_override") is not None else -1)
    pro_override = int(u.get("pro_ai_limit_override") if u.get("pro_ai_limit_override") is not None else -1)
    free_limit = max(0, free_override if free_override >= 0 else global_free_limit)
    pro_daily_limit = max(0, pro_override if pro_override >= 0 else global_pro_limit)
    trial_used = (u.get("trial_used") or 0) if (u.get("trial_month") or "") == cur_month else 0
    trial_remaining = max(free_limit - trial_used, 0)

    used_today = (u.get("ai_n") or 0) if (u.get("ai_day") or "") == today_str else 0
    pro_month_used = (u.get("pro_month_used") or 0) if (u.get("pro_month") or "") == cur_month else 0
    pro_month_remaining = max(global_pro_month_cap - pro_month_used, 0) if pro else 0

    free_mp_used = int(u.get("free_mealplan_used") or 0)
    free_mp_remaining = max(FREE_MEALPLAN_LIMIT - free_mp_used, 0)

    daily_limit = pro_daily_limit if pro else free_limit
    remaining_daily_today = min(max(pro_daily_limit - used_today, 0), pro_month_remaining) if pro else trial_remaining
    extra_credits = int(u.get("extra_ai_credits") or 0)

    status = {
        "pro": pro,
        "is_pro": pro,
        "trial_monthly_limit": free_limit,
        "trial_month": cur_month,
        "trial_used": trial_used,
        "trial_remaining": trial_remaining,
        "trial_exhausted": (not pro) and (trial_remaining <= 0) and (extra_credits <= 0),
        "used": trial_used if not pro else used_today,
        "used_today": used_today,
        "free_monthly_limit": free_limit,
        "free_daily_limit": free_limit,
        "daily_limit": daily_limit,
        "remaining_daily_today": remaining_daily_today,
        "pro_monthly_cap": global_pro_month_cap,
        "effective_pro_monthly_cap": global_pro_month_cap,
        "pro_daily_limit": PRO_LIMIT,
        "effective_pro_daily_limit": pro_daily_limit,
        "effective_pro_monthly_cap": global_pro_month_cap,
        "pro_month_used": pro_month_used,
        "pro_month_remaining": pro_month_remaining,
        "extra_ai_credits": extra_credits,
        "mealplan_credits": int(u.get("mealplan_credits") or 0),
        "free_mealplan_limit": FREE_MEALPLAN_LIMIT,
        "free_mealplan_used": free_mp_used,
        "free_mealplan_remaining": free_mp_remaining,
        "pro_until": int(u.get("pro_until") or 0),
        "pro_days_left": max(0, math.ceil((int(u.get("pro_until") or 0) - now_ts) / 86400.0)) if pro else 0,
        "support_handle": SUPPORT_HANDLE,
        "support_url": SUPPORT_URL,
    }
    uid = int(u.get("id") or 0)
    if uid:
        status.update(_weighted_ai_status(uid))
    return status


def consume_free_ai_quota(uid: int, daily_limit: int = FREE_DAILY_AI_LIMIT) -> tuple[str, str]:
    cur_month = _current_month_str()
    today_str = _today_moscow_str()
    now_ts = int(time.time())
    global_pro_limit = _get_admin_int_setting("pro_daily_limit", PRO_LIMIT)
    global_pro_month_cap = _get_admin_int_setting("pro_monthly_cap", PRO_MONTHLY_REQUEST_CAP)

    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                _pg_sql(
                    "SELECT pro_until, trial_month, trial_used, ai_day, ai_n, pro_month, pro_month_used, extra_ai_credits, is_blocked, free_ai_limit_override, pro_ai_limit_override "
                    "FROM users WHERE id=? FOR UPDATE"
                ),
                (uid,),
            )
            row = cur.fetchone()
            if not row or int(row.get("is_blocked") or 0) == 1:
                return "", ""

            free_override = int(row.get("free_ai_limit_override") if row.get("free_ai_limit_override") is not None else -1)
            pro_override = int(row.get("pro_ai_limit_override") if row.get("pro_ai_limit_override") is not None else -1)
            effective_free_limit = max(0, free_override if free_override >= 0 else daily_limit)
            effective_pro_limit = max(0, pro_override if pro_override >= 0 else global_pro_limit)
            is_pro = (row.get("pro_until") or 0) > now_ts
            t_used = (row.get("trial_used") or 0) if (row.get("trial_month") or "") == cur_month else 0
            a_n = (row.get("ai_n") or 0) if (row.get("ai_day") or "") == today_str else 0
            p_used = (row.get("pro_month_used") or 0) if (row.get("pro_month") or "") == cur_month else 0
            extra = int(row.get("extra_ai_credits") or 0)

            if is_pro and a_n < effective_pro_limit and p_used < global_pro_month_cap:
                cur.execute(
                    _pg_sql("UPDATE users SET ai_day=?, ai_n=?, pro_month=?, pro_month_used=? WHERE id=?"),
                    (today_str, a_n + 1, cur_month, p_used + 1, uid),
                )
                return "pro", f"{cur_month}|{today_str}"

            if (not is_pro) and t_used < effective_free_limit:
                cur.execute(
                    _pg_sql("UPDATE users SET trial_month=?, trial_used=?, ai_day=?, ai_n=? WHERE id=?"),
                    (cur_month, t_used + 1, today_str, a_n + 1, uid),
                )
                return "trial", f"{cur_month}|{today_str}"

            if extra > 0:
                cur.execute(
                    _pg_sql("UPDATE users SET extra_ai_credits=? WHERE id=?"),
                    (extra - 1, uid),
                )
                return "extra", cur_month

            return "", cur_month

    return _run_in_conn(_op)


def consume_ai_quota(uid: int) -> tuple[str, str]:
    return consume_free_ai_quota(uid, daily_limit=_get_admin_int_setting("free_monthly_limit", FREE_MONTHLY_LIMIT))


def refund_free_ai_quota(uid: int, source: str, period_month: str):
    if not source:
        return
    period_parts = (period_month or "").split("|", 1)
    month_key = period_parts[0] if period_parts else ""
    consumed_day = period_parts[1] if len(period_parts) > 1 else _today_moscow_str()

    def _op(conn):
        with conn.cursor() as cur:
            if source in ("pro", "trial"):
                cur.execute(
                    _pg_sql("UPDATE users SET ai_n=GREATEST(COALESCE(ai_n,0)-1,0) WHERE id=? AND ai_day=?"),
                    (uid, consumed_day),
                )
                if month_key:
                    col = "pro_month_used" if source == "pro" else "trial_used"
                    month_col = "pro_month" if source == "pro" else "trial_month"
                    cur.execute(
                        _pg_sql(f"UPDATE users SET {col}=GREATEST(COALESCE({col},0)-1,0) WHERE id=? AND {month_col}=?"),
                        (uid, month_key),
                    )
            elif source == "extra":
                cur.execute(
                    _pg_sql("UPDATE users SET extra_ai_credits=COALESCE(extra_ai_credits,0)+1 WHERE id=?"),
                    (uid,),
                )

    _run_in_conn(_op)


def refund_ai_quota(uid: int, source: str, period_month: str):
    refund_free_ai_quota(uid, source, period_month)


def consume_mealplan_quota(uid: int) -> str:
    now_ts = int(time.time())

    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                _pg_sql("SELECT pro_until, mealplan_credits, free_mealplan_used, is_blocked FROM users WHERE id=? FOR UPDATE"),
                (uid,),
            )
            row = cur.fetchone()
            if not row or int(row.get("is_blocked") or 0) == 1:
                return ""
            if (row.get("pro_until") or 0) > now_ts:
                return "pro"
            free_used = int(row.get("free_mealplan_used") or 0)
            if free_used < FREE_MEALPLAN_LIMIT:
                cur.execute(
                    _pg_sql("UPDATE users SET free_mealplan_used=? WHERE id=?"),
                    (free_used + 1, uid),
                )
                return "free_trial"
            tickets = int(row.get("mealplan_credits") or 0)
            if tickets > 0:
                cur.execute(
                    _pg_sql("UPDATE users SET mealplan_credits=? WHERE id=?"),
                    (tickets - 1, uid),
                )
                return "ticket"
            return ""

    return _run_in_conn(_op)


def refund_mealplan_quota(uid: int, source: str):
    if source == "free_trial":
        run(
            "UPDATE users SET free_mealplan_used=GREATEST(COALESCE(free_mealplan_used,0)-1,0) WHERE id=?",
            (uid,),
        )
    elif source == "ticket":
        run(
            "UPDATE users SET mealplan_credits=COALESCE(mealplan_credits,0)+1 WHERE id=?",
            (uid,),
        )


async def transcribe_voice_audio(audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
    if not audio_bytes:
        raise RuntimeError("Пустое голосовое сообщение")
    if len(audio_bytes) > 4_000_000:
        raise RuntimeError("Голосовое сообщение слишком большое")

    # Try the Relay transcription endpoint first; if the upstream does not support
    # audio transcription, continue to the already-configured dedicated providers.
    if AI_RELAY_URL and RELAY_SECRET and (os.getenv("AI_RELAY_TRANSCRIBE_ENABLED", "0").strip().lower() not in ("0", "false", "no", "off")):
        try:
            relay_endpoint = _normalize_relay_ask_url(AI_RELAY_URL).rsplit("/", 1)[0] + "/transcribe"
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=4.0)) as client:
                response = await client.post(
                    relay_endpoint,
                    headers={"X-Relay-Secret": RELAY_SECRET},
                    json={
                        "audio_base64": base64.b64encode(audio_bytes).decode("ascii"),
                        "audio_mime": mime_type or "audio/ogg",
                        "filename": "voice.ogg",
                    },
                )
                response.raise_for_status()
                transcript = str((response.json() or {}).get("text") or "").strip()
                if transcript:
                    return transcript[:3000]
        except Exception as relay_error:
            log.info("Relay transcription unavailable; using configured fallback: %s", _err(relay_error))

    for api_key, url, model, label in (
        (GROQ_API_KEY, "https://api.groq.com/openai/v1/audio/transcriptions", "whisper-large-v3-turbo", "Groq"),
        (OPENAI_API_KEY, "https://api.openai.com/v1/audio/transcriptions", "gpt-4o-mini-transcribe", "OpenAI"),
    ):
        if not api_key:
            continue
        try:
            async with httpx.AsyncClient(timeout=35) as cl:
                r = await cl.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={"file": ("voice.ogg", audio_bytes, mime_type)},
                    data={"model": model, "language": "ru"},
                )
            if r.status_code == 200:
                txt = (r.json().get("text") or "").strip()
                if txt:
                    return txt
        except Exception as e:
            log.warning("%s whisper transcription failed: %s", label, _err(e))

    if AI_KEY:
        b64 = base64.b64encode(audio_bytes).decode()
        schema = {"type": "OBJECT", "required": ["transcript"], "properties": {"transcript": {"type": "STRING"}}}
        raw = await _call_gemini_raw(
            'Распознай русскую речь с описанием еды или порций. Отвечай ТОЛЬКО JSON {"transcript":"..."}.',
            [
                {"inline_data": {"mime_type": mime_type, "data": b64}},
                {"text": "Транскрибируй голосовое сообщение дословно на русском языке."},
            ],
            schema,
            temp=0.1,
            timeout_sec=25.0,
            max_tokens=350,
        )
        tr = (_extract_json_obj(raw).get("transcript") or "").strip()
        if tr:
            return tr

    raise RuntimeError("Распознавание голоса недоступно")


def _prune_pending_chat_food(now_ts: float | None = None):
    now_v = time.time() if now_ts is None else now_ts
    expired = [k for k, v in _pending_chat_food.items() if now_v > float(v.get("exp") or 0)]
    for k in expired:
        _pending_chat_food.pop(k, None)
    if len(_pending_chat_food) > 1000:
        oldest = sorted(_pending_chat_food.items(), key=lambda kv: float(kv[1].get("exp") or 0))[:300]
        for k, _ in oldest:
            _pending_chat_food.pop(k, None)


DB_CLEANUP_INTERVAL_SEC = int(os.getenv("DB_CLEANUP_INTERVAL_SEC", "43200"))
PENDING_FOOD_TTL_SEC = int(os.getenv("PENDING_FOOD_TTL_SEC", "1800"))
BOT_LOGS_RETENTION_DAYS = int(os.getenv("BOT_LOGS_RETENTION_DAYS", "30"))
SUPPORT_CLOSED_RETENTION_DAYS = int(os.getenv("SUPPORT_CLOSED_RETENTION_DAYS", "90"))
PENDING_PAYMENTS_RETENTION_DAYS = int(os.getenv("PENDING_PAYMENTS_RETENTION_DAYS", "14"))


async def save_pending_chat_food_db(token: str, uid: int, day: str, meal: str, src: str, items: list) -> None:
    exp_ts = int(time.time()) + PENDING_FOOD_TTL_SEC
    await arun(
        "INSERT INTO pending_chat_food(token, uid, day, meal, src, items_json, expires_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(token) DO UPDATE SET "
        "uid = EXCLUDED.uid, day = EXCLUDED.day, meal = EXCLUDED.meal, "
        "src = EXCLUDED.src, items_json = EXCLUDED.items_json, expires_at = EXCLUDED.expires_at",
        (token, uid, day, meal, src, json.dumps(items, ensure_ascii=False), exp_ts),
    )


def add_pending_chat_food_to_entries(token: str, uid: int) -> dict | None:
    """Consume a pending chat meal and insert every item in one database transaction."""
    now_ms = int(time.time() * 1000)
    now_ts = int(time.time())

    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                _pg_sql(
                    "DELETE FROM pending_chat_food WHERE token=? AND uid=? AND expires_at>=? "
                    "RETURNING uid,day,meal,src,items_json,expires_at"
                ),
                (token, uid, now_ts),
            )
            row = cur.fetchone()
            if not row:
                return None
            try:
                items = json.loads(row["items_json"] or "[]")
            except Exception as exc:
                raise ValueError("Invalid pending meal payload") from exc
            if not isinstance(items, list) or not items:
                raise ValueError("Pending meal contains no items")
            for index, item in enumerate(items):
                if not isinstance(item, dict):
                    raise ValueError("Invalid pending meal item")
                cur.execute(
                    _pg_sql(
                        "INSERT INTO entries(uid,day,name,grams,kcal,p,f,c,src,ts,meal) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)"
                    ),
                    (
                        int(row["uid"]), row["day"], str(item.get("name") or "Еда")[:160],
                        float(item.get("grams") or 0), float(item.get("kcal") or 0),
                        float(item.get("p") or 0), float(item.get("f") or 0),
                        float(item.get("c") or 0), str(row["src"] or "bot_chat"),
                        now_ms + index, str(row["meal"] or "snack"),
                    ),
                )
            result = dict(row)
            result["items"] = items
            return result

    return _run_in_conn(_op)


async def pop_pending_chat_food_db(token: str, uid: int) -> dict | None:
    now_ts = int(time.time())
    rows = await arun(
        "DELETE FROM pending_chat_food WHERE token = ? AND uid = ? AND expires_at >= ? "
        "RETURNING uid, day, meal, src, items_json, expires_at",
        (token, uid, now_ts),
    )
    if not rows:
        return None
    rec = dict(rows[0])
    try:
        rec["items"] = json.loads(rec.pop("items_json") or "[]")
    except Exception:
        rec["items"] = []
    rec["exp"] = rec.get("expires_at") or 0
    return rec


async def cleanup_stale_db_records() -> dict:
    now_ts = int(time.time())
    stats = {
        "pending_chat_food": await arun_rc(
            "DELETE FROM pending_chat_food WHERE expires_at < ?",
            (now_ts,),
        ),
        "entry_batches": await arun_rc(
            "DELETE FROM entry_batches WHERE created_at < ?",
            (now_ts - 30 * 86400,),
        ),
        "bot_logs": await arun_rc(
            "DELETE FROM bot_logs WHERE id IN ("
            "SELECT id FROM bot_logs WHERE ts < ? ORDER BY ts ASC LIMIT 2000)",
            (now_ts - BOT_LOGS_RETENTION_DAYS * 86400,),
        ),
        "support_requests": await arun_rc(
            "DELETE FROM support_requests WHERE status IN ('closed', 'resolved', 'rejected') AND updated_at < ?",
            (now_ts - SUPPORT_CLOSED_RETENTION_DAYS * 86400,),
        ),
        "pending_payments": await arun_rc(
            "DELETE FROM payments WHERE status IN ('pending', 'canceled') AND ts < ?",
            (now_ts - PENDING_PAYMENTS_RETENTION_DAYS * 86400,),
        ),
        "ai_usage": await arun_rc(
            "DELETE FROM ai_usage WHERE ts < ?",
            (now_ts - 90 * 86400,),
        ),
    }
    return stats


async def db_cleanup_loop():
    while True:
        try:
            await cleanup_stale_db_records()
        except Exception as e:
            log.warning("db_cleanup_loop error: %s", _err(e))
        await asyncio.sleep(DB_CLEANUP_INTERVAL_SEC)


def _guess_meal_by_hour(hour: int) -> str:
    if 5 <= hour < 11:
        return "breakfast"
    if 11 <= hour < 16:
        return "lunch"
    if 16 <= hour < 22:
        return "dinner"
    return "snack"


def _find_user_by_target(target: str) -> dict | None:
    raw = (target or "").strip()
    if not raw:
        return None
    if raw.lstrip("-").isdigit():
        rows = run("SELECT * FROM users WHERE id=?", (int(raw),))
        return rows[0] if rows else None
    clean_un = _normalize_username(raw).lower()
    if clean_un:
        rows = run("SELECT * FROM users WHERE LOWER(username)=? LIMIT 1", (clean_un,))
        if rows:
            return rows[0]
    rows = run("SELECT * FROM users WHERE LOWER(name) LIKE ? ORDER BY last_seen DESC LIMIT 1", (f"%{raw.lower()}%",))
    return rows[0] if rows else None


def _serialize_admin_user(u: dict) -> dict:
    now_ts = int(time.time())
    pro_until = int(u.get("pro_until") or 0)
    is_pro = pro_until > now_ts
    cur_month = _current_month_str()
    today_str = date.today().isoformat()
    return {
        "id": int(u["id"]),
        "username": u.get("username") or "",
        "name": u.get("name") or "",
        "is_pro": is_pro,
        "subscription_status": "active" if is_pro else ("expired" if pro_until > 0 else "free"),
        "pro_until": pro_until,
        "pro_days_left": max(0, round((pro_until - now_ts) / 86400, 1)) if is_pro else 0,
        "extra_ai_credits": int(u.get("extra_ai_credits") or 0),
        "mealplan_credits": int(u.get("mealplan_credits") or 0),
        "trial_used": int(u.get("trial_used") or 0) if (u.get("trial_month") or "") == cur_month else 0,
        "ai_used_today": int(u.get("ai_n") or 0) if (u.get("ai_day") or "") == today_str else 0,
        "pro_month_used": int(u.get("pro_month_used") or 0) if (u.get("pro_month") or "") == cur_month else 0,
        "ref_count": int(u.get("ref_count") or 0),
        "goal": u.get("goal") or "",
        "weight": u.get("weight"),
        "target_weight": u.get("target_weight"),
        "kcal": u.get("kcal"),
        "created_at": int(u.get("created_at") or 0),
        "last_seen": int(u.get("last_seen") or 0),
        "is_blocked": int(u.get("is_blocked") or 0) == 1,
        "free_ai_limit_override": int(u.get("free_ai_limit_override") if u.get("free_ai_limit_override") is not None else -1),
        "pro_ai_limit_override": int(u.get("pro_ai_limit_override") if u.get("pro_ai_limit_override") is not None else -1),
        "default_free_ai_limit": _get_admin_int_setting("free_monthly_limit", FREE_MONTHLY_LIMIT),
        "default_pro_ai_limit": _get_admin_int_setting("pro_daily_limit", PRO_LIMIT),
        "ai_credit_limit_override": int(u.get("ai_credit_limit_override") if u.get("ai_credit_limit_override") is not None else -1),
        "ai_daily_credit_limit_override": int(u.get("ai_daily_credit_limit_override") if u.get("ai_daily_credit_limit_override") is not None else -1),
        "ai_photo_limit_override": int(u.get("ai_photo_limit_override") if u.get("ai_photo_limit_override") is not None else -1),
        "ai_disabled": int(u.get("ai_disabled") or 0) == 1,
        "days_using": max(0, (now_ts - int(u.get("created_at") or now_ts)) // 86400) + 1 if int(u.get("created_at") or 0) > 0 else 0,
    }


def norm_day(day):
    try:
        return date.fromisoformat(day).isoformat()
    except Exception:
        return date.today().isoformat()


def day_totals(uid, day):
    es = run("SELECT * FROM entries WHERE uid=? AND day=? ORDER BY ts", (uid, day))
    return es, {k: round(sum(e[k] for e in es), 1) for k in ("kcal", "p", "f", "c")}


def calc_streak(uid, today):
    days = {r["day"] for r in run("SELECT DISTINCT day FROM entries WHERE uid=? ORDER BY day DESC LIMIT 400", (uid,))}
    d = date.fromisoformat(norm_day(today))
    if d.isoformat() not in days:
        d -= timedelta(days=1)
    n = 0
    while d.isoformat() in days:
        n += 1
        d -= timedelta(days=1)
    return n


def _build_gamification(uid: int, today: str, user: dict) -> dict:
    """Award one-time XP and build the user's daily/weekly progress snapshot."""
    today = norm_day(today)
    cache_key = (int(uid), today)
    now_mono = time.monotonic()
    with _gamification_cache_lock:
        cached = _gamification_cache.get(cache_key)
        if cached and cached[0] > now_mono:
            return cached[1]
    today_d = date.fromisoformat(today)
    today_s = today_d.isoformat()
    now_ts = int(time.time())
    water_goal_ml = water_goal(user.get("weight"), user.get("workouts_per_week") or 0)
    day_rows = run(
        "SELECT COUNT(*) AS entries_count, COUNT(DISTINCT meal) AS meals_count, "
        "COALESCE(SUM(p),0) AS protein_g FROM entries WHERE uid=? AND day=?",
        (uid, today_s),
    )
    day = day_rows[0] if day_rows else {}
    water_rows = run("SELECT ml FROM water WHERE uid=? AND day=?", (uid, today_s))
    water_ml = int((water_rows[0].get("ml") if water_rows else 0) or 0)
    tasks = build_daily_tasks(
        int(day.get("entries_count") or 0),
        int(day.get("meals_count") or 0),
        water_ml,
        water_goal_ml,
        float(day.get("protein_g") or 0),
        float(user.get("p") or 0),
    )
    for task in tasks:
        if task["done"]:
            run_rc(
                "INSERT INTO gamification_events(uid,event_key,xp,created_at) VALUES(?,?,?,?) "
                "ON CONFLICT(uid,event_key) DO NOTHING",
                (uid, f"task:{today_s}:{task['id']}", task["xp"], now_ts),
            )

    week_start = today_d - timedelta(days=today_d.weekday())
    week_end = week_start + timedelta(days=6)
    week_rows = run(
        "SELECT day, COUNT(*) AS entries_count, COUNT(DISTINCT meal) AS meals_count, "
        "COALESCE(SUM(kcal),0) AS kcal, COALESCE(SUM(p),0) AS protein_g "
        "FROM entries WHERE uid=? AND day BETWEEN ? AND ? GROUP BY day ORDER BY day",
        (uid, week_start.isoformat(), today_s),
    )
    active_days = len(week_rows)
    challenge_done = active_days >= 5
    if challenge_done:
        run_rc(
            "INSERT INTO gamification_events(uid,event_key,xp,created_at) VALUES(?,?,?,?) "
            "ON CONFLICT(uid,event_key) DO NOTHING",
            (uid, f"weekly:{week_start.isoformat()}:diary_5", 60, now_ts),
        )

    all_days = run(
        "SELECT day, COUNT(*) AS entries_count, COUNT(DISTINCT meal) AS meals_count, "
        "COALESCE(SUM(p),0) AS protein_g, COALESCE(SUM(kcal),0) AS kcal "
        "FROM entries WHERE uid=? GROUP BY day ORDER BY day",
        (uid,),
    )
    day_keys = [row["day"] for row in all_days]
    total_days = len(day_keys)
    best_streak = longest_streak(day_keys)
    current_streak = calc_streak(uid, today_s)
    best_meals = max((int(row.get("meals_count") or 0) for row in all_days), default=0)
    best_protein = round(max((float(row.get("protein_g") or 0) for row in all_days), default=0), 1)
    best_water_rows = run("SELECT COALESCE(MAX(ml),0) AS best_ml FROM water WHERE uid=?", (uid,))
    best_water = int((best_water_rows[0].get("best_ml") if best_water_rows else 0) or 0)
    water_days_rows = run(
        "SELECT COUNT(*) AS c FROM water WHERE uid=? AND ml>=?",
        (uid, water_goal_ml),
    )
    water_days = int((water_days_rows[0].get("c") if water_days_rows else 0) or 0)

    unlocked_conditions = {
        "first_day": total_days >= 1,
        "diary_7": total_days >= 7,
        "diary_30": total_days >= 30,
        "diary_100": total_days >= 100,
        "streak_3": best_streak >= 3,
        "streak_7": best_streak >= 7,
        "streak_14": best_streak >= 14,
        "streak_30": best_streak >= 30,
        "three_meals": best_meals >= 3,
        "water_7": water_days >= 7,
    }
    for achievement in ACHIEVEMENTS:
        if unlocked_conditions.get(achievement["id"], False):
            inserted = run_rc(
                "INSERT INTO achievement_unlocks(uid,achievement_id,unlocked_at) VALUES(?,?,?) "
                "ON CONFLICT(uid,achievement_id) DO NOTHING",
                (uid, achievement["id"], now_ts),
            )
            if inserted:
                run_rc(
                    "INSERT INTO gamification_events(uid,event_key,xp,created_at) VALUES(?,?,?,?) "
                    "ON CONFLICT(uid,event_key) DO NOTHING",
                    (uid, f"achievement:{achievement['id']}", achievement["xp"], now_ts),
                )

    previous_start = week_start - timedelta(days=7)
    previous_end = week_start - timedelta(days=1)
    previous_rows = run(
        "SELECT day, COUNT(*) AS entries_count, COUNT(DISTINCT meal) AS meals_count, "
        "COALESCE(SUM(kcal),0) AS kcal, COALESCE(SUM(p),0) AS protein_g "
        "FROM entries WHERE uid=? AND day BETWEEN ? AND ? GROUP BY day ORDER BY day",
        (uid, previous_start.isoformat(), previous_end.isoformat()),
    )
    def summarize_week(rows):
        logged = len(rows)
        return {
            "days_logged": logged,
            "meals": sum(int(row.get("meals_count") or 0) for row in rows),
            "avg_kcal": round(sum(float(row.get("kcal") or 0) for row in rows) / logged) if logged else 0,
            "avg_protein": round(sum(float(row.get("protein_g") or 0) for row in rows) / logged) if logged else 0,
        }
    this_week = summarize_week(week_rows)
    last_week = summarize_week(previous_rows)
    xp_rows = run("SELECT COALESCE(SUM(xp),0) AS total_xp FROM gamification_events WHERE uid=?", (uid,))
    total_xp = int((xp_rows[0].get("total_xp") if xp_rows else 0) or 0)
    unlocked_rows = run("SELECT achievement_id, unlocked_at FROM achievement_unlocks WHERE uid=? ORDER BY unlocked_at DESC", (uid,))
    unlocked = {row["achievement_id"]: row for row in unlocked_rows}
    achievements = [
        {**item, "unlocked": item["id"] in unlocked,
         "unlocked_at": unlocked[item["id"]]["unlocked_at"] if item["id"] in unlocked else None}
        for item in ACHIEVEMENTS
    ]
    result = {
        "today": today_s,
        "tasks": tasks,
        "tasks_done": sum(1 for task in tasks if task["done"]),
        "tasks_total": len(tasks),
        "streak": current_streak,
        "best_streak": best_streak,
        "level": level_for_xp(total_xp),
        "weekly_challenge": {
            "title": "Пять дней в ритме",
            "description": "Записывай питание минимум в 5 разных дней этой недели",
            "progress": min(5, active_days),
            "target": 5,
            "done": challenge_done,
            "xp": 60,
            "week_start": week_start.isoformat(),
            "week_end": week_end.isoformat(),
        },
        "achievements": achievements,
        "unlocked_count": len(unlocked),
        "achievement_count": len(ACHIEVEMENTS),
        "records": {
            "best_streak": best_streak,
            "diary_days": total_days,
            "best_meals": best_meals,
            "best_protein": best_protein,
            "best_water": best_water,
        },
        "weekly_report": {
            "current": this_week,
            "previous": last_week,
            "week_start": week_start.isoformat(),
            "week_end": today_s,
            "days": week_rows,
        },
    }
    with _gamification_cache_lock:
        _gamification_cache[cache_key] = (time.monotonic() + _GAMIFICATION_CACHE_TTL_SEC, result)
    return result


def parse_payload(payload):
    try:
        uid, item, _nonce = payload.split(":")
        return (int(uid), item) if item in CATALOG else (None, None)
    except Exception:
        return None, None


def credit_payment(
    uid, item_id, charge_id, stars=0, amount_rub=0.0, provider="stars", status="succeeded", metadata=None
) -> bool:
    if item_id not in CATALOG or not isinstance(charge_id, str) or not charge_id.strip() or len(charge_id) > 128:
        return False
    if int(uid or 0) <= 0:
        return False
    it = CATALOG[item_id]
    meta_str = json.dumps(metadata or {}, ensure_ascii=False)
    now_ts = int(time.time())

    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                _pg_sql(
                    "INSERT INTO payments(charge_id,uid,item_id,stars,amount_rub,provider,status,metadata_json,ts) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT (charge_id) DO NOTHING"
                ),
                (charge_id, uid, item_id, int(stars or 0), float(amount_rub or 0.0), provider, status, meta_str, now_ts),
            )
            if cur.rowcount == 0:
                return False
            cur.execute(_pg_sql("SELECT id FROM users WHERE id=? FOR UPDATE"), (uid,))
            if cur.fetchone() is None:
                raise RuntimeError(f"payment user {uid} does not exist; rolling back payment record")
            if it["kind"] == "pack":
                cur.execute(
                    _pg_sql("UPDATE users SET extra_ai_credits=COALESCE(extra_ai_credits,0)+? WHERE id=?"),
                    (it["credits"], uid),
                )
            elif it["kind"] == "mealplan":
                cur.execute(
                    _pg_sql("UPDATE users SET mealplan_credits=COALESCE(mealplan_credits,0)+? WHERE id=?"),
                    (it["credits"], uid),
                )
            else:
                cur.execute(_pg_sql("SELECT pro_until,pro_started_at FROM users WHERE id=? FOR UPDATE"), (uid,))
                row = cur.fetchone()
                cur_until = int((row["pro_until"] if row else 0) or 0)
                current_start = int((row.get("pro_started_at") if row else 0) or 0)
                now_s = int(time.time())
                new_start = current_start if cur_until > now_s and current_start > 0 else now_s
                until = int(max(now_s, cur_until) + it["days"] * 86400)
                cur.execute(
                    _pg_sql("UPDATE users SET pro_until=?,pro_started_at=?,pro_exp_warn_3d=0,pro_exp_warn_0d=0 WHERE id=?"),
                    (until, new_start, uid),
                )
            return True

    ok = bool(_run_in_conn(_op))
    if ok:
        global _admin_stats_cache
        _admin_stats_cache = None
        db_log("INFO", "payment_credited", f"{item_id} via {provider} ({stars}⭐ / {amount_rub}₽)", uid=uid)
    return ok


def _record_yookassa_refund(refund_id: str, payment_id: str, amount_rub: float) -> float:
    """Idempotently record a provider-verified refund and return cumulative successful refunds."""
    now_ts = int(time.time())
    def _op(conn):
        with conn.cursor() as cur:
            # Serialize refund events for one payment. Without this lock, two
            # concurrent partial-refund webhooks can each observe an incomplete
            # SUM, both return HTTP 200, and neither later event may retry.
            cur.execute(
                _pg_sql("SELECT payment_id FROM payment_orders WHERE payment_id=? FOR UPDATE"),
                (payment_id,),
            )
            order_row = cur.fetchone()
            if order_row is None:
                # Legacy YooKassa payments predate payment_orders. Lock the
                # original ledger row so refund webhooks remain idempotent.
                cur.execute(
                    _pg_sql("SELECT charge_id FROM payments WHERE charge_id=? FOR UPDATE"),
                    (f"yk:{payment_id}",),
                )
                if cur.fetchone() is None:
                    raise RuntimeError("cannot record YooKassa refund without a local payment order or payment record")
            cur.execute(
                _pg_sql(
                    "INSERT INTO payment_refunds(refund_id,payment_id,amount_rub,currency,status,created_at) "
                    "VALUES(?,?,?,'RUB','succeeded',?) ON CONFLICT(refund_id) DO NOTHING"
                ),
                (refund_id, payment_id, Decimal(str(amount_rub)).quantize(Decimal("0.01")), now_ts),
            )
            cur.execute(
                _pg_sql(
                    "SELECT COALESCE(SUM(amount_rub),0) AS total FROM payment_refunds "
                    "WHERE payment_id=? AND status='succeeded' AND currency='RUB'"
                ),
                (payment_id,),
            )
            row = cur.fetchone() or {}
            return float(row.get("total") or 0)
    return _run_in_conn(_op)


def finalize_yookassa_refund(payment_id: str) -> bool:
    """Reverse remaining entitlement once a full YooKassa refund is verified."""
    charge_id = f"yk:{payment_id}"
    now_ts = int(time.time())

    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                _pg_sql("SELECT uid,item_id,provider,status,ts FROM payments WHERE charge_id=? FOR UPDATE"),
                (charge_id,),
            )
            payment = cur.fetchone()
            if not payment:
                return False
            if payment["status"] == "refunded":
                return True
            if payment["provider"] != "yookassa" or payment["status"] != "succeeded":
                return False
            uid = int(payment["uid"])
            item = CATALOG.get(payment["item_id"])
            if not item:
                return False
            # Aggregated credits and pro_until cannot identify which later purchase
            # a refund should reverse. Never subtract from a newer entitlement grant.
            cur.execute(
                _pg_sql("SELECT item_id FROM payments WHERE uid=? AND status='succeeded' AND ts>=? AND charge_id<>?"),
                (uid, int(payment["ts"] or 0), charge_id),
            )
            later_rows = cur.fetchall()
            if any(
                (CATALOG.get(row["item_id"]) or {}).get("kind") == item["kind"]
                for row in later_rows
            ):
                cur.execute(
                    _pg_sql("UPDATE payments SET status='refund_review' WHERE charge_id=? AND status='succeeded'"),
                    (charge_id,),
                )
                cur.execute(
                    _pg_sql("UPDATE payment_orders SET status='refund_review',updated_at=? WHERE payment_id=?"),
                    (now_ts, payment_id),
                )
                return False
            cur.execute(_pg_sql("SELECT id FROM users WHERE id=? FOR UPDATE"), (uid,))
            if cur.fetchone() is None:
                raise RuntimeError(f"refund user {uid} does not exist")
            if item["kind"] == "pack":
                cur.execute(
                    _pg_sql("UPDATE users SET extra_ai_credits=GREATEST(0,COALESCE(extra_ai_credits,0)-?) WHERE id=?"),
                    (int(item["credits"]), uid),
                )
            elif item["kind"] == "mealplan":
                cur.execute(
                    _pg_sql("UPDATE users SET mealplan_credits=GREATEST(0,COALESCE(mealplan_credits,0)-?) WHERE id=?"),
                    (int(item["credits"]), uid),
                )
            else:
                cur.execute(
                    _pg_sql("UPDATE users SET pro_until=GREATEST(0,COALESCE(pro_until,0)-?),pro_exp_warn_3d=0,pro_exp_warn_0d=0 WHERE id=?"),
                    (int(item["days"]) * 86400, uid),
                )
            cur.execute(
                _pg_sql("UPDATE payments SET status='refunded',refunded_at=? WHERE charge_id=? AND status='succeeded'"),
                (now_ts, charge_id),
            )
            payment_updated = cur.rowcount == 1
            cur.execute(
                _pg_sql("UPDATE payment_orders SET status='refunded',updated_at=? WHERE payment_id=?"),
                (now_ts, payment_id),
            )
            return payment_updated

    ok = bool(_run_in_conn(_op))
    if ok:
        global _admin_stats_cache
        _admin_stats_cache = None
        db_log("INFO", "payment_refunded", f"YooKassa refund {payment_id}")
    return ok


def finalize_star_refund(charge_id: str) -> bool:
    """Atomically reverse the still-available entitlement after Telegram confirms a Stars refund."""
    now_ts = int(time.time())

    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                _pg_sql("SELECT uid,item_id,provider,status FROM payments WHERE charge_id=? FOR UPDATE"),
                (charge_id,),
            )
            payment = cur.fetchone()
            if not payment:
                return False
            if payment["status"] == "refunded":
                return True
            if payment["provider"] != "stars" or payment["status"] != "succeeded":
                return False
            uid = int(payment["uid"])
            item_id = payment["item_id"]
            item = CATALOG.get(item_id)
            if not item:
                return False
            cur.execute(_pg_sql("SELECT id FROM users WHERE id=? FOR UPDATE"), (uid,))
            if cur.fetchone() is None:
                raise RuntimeError(f"refund user {uid} does not exist")
            if item["kind"] == "pack":
                cur.execute(
                    _pg_sql("UPDATE users SET extra_ai_credits=GREATEST(0,COALESCE(extra_ai_credits,0)-?) WHERE id=?"),
                    (int(item["credits"]), uid),
                )
            elif item["kind"] == "mealplan":
                cur.execute(
                    _pg_sql("UPDATE users SET mealplan_credits=GREATEST(0,COALESCE(mealplan_credits,0)-?) WHERE id=?"),
                    (int(item["credits"]), uid),
                )
            else:
                cur.execute(
                    _pg_sql("UPDATE users SET pro_until=GREATEST(0,COALESCE(pro_until,0)-?), pro_exp_warn_3d=0, pro_exp_warn_0d=0 WHERE id=?"),
                    (int(item["days"]) * 86400, uid),
                )
            cur.execute(
                _pg_sql("UPDATE payments SET status='refunded', refunded_at=? WHERE charge_id=? AND status='succeeded'"),
                (now_ts, charge_id),
            )
            return cur.rowcount == 1

    ok = bool(_run_in_conn(_op))
    if ok:
        global _admin_stats_cache
        _admin_stats_cache = None
        db_log("INFO", "payment_refunded", f"Telegram Stars refund {charge_id}")
    return ok


bot = Bot(BOT_TOKEN)
dp = Dispatcher()


class BlockedUserMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        event_user = getattr(event, "from_user", None) or data.get("event_from_user")
        if event_user:
            try:
                rows = await asyncio.to_thread(run, "SELECT is_blocked FROM users WHERE id=? LIMIT 1", (int(event_user.id),))
                if rows and int(rows[0].get("is_blocked") or 0) == 1:
                    if isinstance(event, Message):
                        await event.answer("⛔ Доступ к SnapEat временно ограничен. Обратитесь в поддержку.")
                    elif isinstance(event, CallbackQuery):
                        await event.answer("Доступ временно ограничен", show_alert=True)
                    return None
            except Exception as exc:
                log.warning("Blocked-user check skipped: %s", _err(exc))
        token = _current_ai_uid.set(int(event_user.id)) if event_user else None
        try:
            return await handler(event, data)
        finally:
            if token is not None:
                _current_ai_uid.reset(token)


dp.message.middleware(BlockedUserMiddleware())
dp.callback_query.middleware(BlockedUserMiddleware())


async def _check_user_in_channel(uid: int) -> bool:
    if not CHANNEL_ID:
        return False
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=uid)
        return getattr(member, "status", "") in ("creator", "administrator", "member", "restricted")
    except Exception:
        return False


@dp.message(CommandStart())
async def on_start(m: Message):
    ref_id = None
    campaign_payload = ""
    parts = (m.text or "").split(maxsplit=1)
    start_payload = parts[1].strip()[:64] if len(parts) > 1 else ""
    if start_payload.startswith("ref_"):
        try:
            ref_id = int(start_payload[4:])
        except ValueError:
            pass
    elif re.fullmatch(r"[A-Za-z0-9_-]{2,64}", start_payload):
        campaign_payload = start_payload.lower()
    _, rewarded_ref_id = await asyncio.to_thread(
        get_user, m.from_user.id, m.from_user.full_name, ref_id, m.from_user.username or "", True
    )
    attribution_source = campaign_payload or ("referral" if ref_id else "direct")
    now_ts = int(time.time())
    try:
        await asyncio.to_thread(
            _record_server_conversion, int(m.from_user.id), "bot_start", "", attribution_source,
            f"bot_start:{int(m.from_user.id)}:{int(m.message_id)}"
        )
        await arun(
            "INSERT INTO user_attribution(uid,first_touch,last_touch,first_seen_at,last_seen_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET "
            "last_touch=EXCLUDED.last_touch,last_seen_at=EXCLUDED.last_seen_at",
            (int(m.from_user.id), attribution_source, attribution_source, now_ts, now_ts),
        )
    except Exception as analytics_exc:
        log.warning("Start attribution write failed: %s", _err(analytics_exc))
    if rewarded_ref_id:
        ref_u_rows = await arun("SELECT extra_ai_credits FROM users WHERE id=?", (rewarded_ref_id,))
        ref_bal = int((ref_u_rows[0] or {}).get("extra_ai_credits") or 5) if ref_u_rows else 5
        who_lbl = f"@{html.escape(m.from_user.username)}" if m.from_user.username else html.escape(m.from_user.full_name or "Новый пользователь")
        try:
            await bot.send_message(
                rewarded_ref_id,
                f"🎉 По вашей реферальной ссылке перешёл пользователь ({who_lbl})!\n"
                f"🎁 Вам начислено <b>+5 AI-кредитов</b>. Текущий баланс: <b>{ref_bal}</b>.",
                parse_mode="HTML",
            )
        except Exception as e:
            log.warning("Failed to send referral reward notification to %s: %s", rewarded_ref_id, _err(e))
    rows_kb = []
    if BASE_URL:
        rows_kb.append([InlineKeyboardButton(text="🥗 Открыть дневник", web_app=WebAppInfo(url=BASE_URL))])
        if m.from_user.id in ADMIN_IDS:
            rows_kb.append([InlineKeyboardButton(text="🛡️ Админ-панель", web_app=WebAppInfo(url=f"{BASE_URL}/admin"))])
    rows_kb.append([InlineKeyboardButton(text="📢 Канал SnapEat", url=CHANNEL_URL)])
    rows_kb.append([InlineKeyboardButton(text=f"💬 Поддержка ({SUPPORT_HANDLE})", url=SUPPORT_URL)])
    kb = InlineKeyboardMarkup(inline_keyboard=rows_kb)

    is_sub = await _check_user_in_channel(m.from_user.id)
    if is_sub:
        await arun("UPDATE users SET channel_subscribed=1 WHERE id=?", (m.from_user.id,))
    bonus_txt = "\n🎁 Переход по приглашению друга засчитан — пригласившему начислено +5 бонусных AI-кредитов!" if rewarded_ref_id else ""
    chan_line = "" if is_sub else f'\n📢 Новости и обновления (по желанию): <a href="{CHANNEL_URL}">{CHANNEL_HANDLE}</a>'
    await m.answer(
        f"""Привет! Я <b>SnapEat</b> — умный дневник питания и КБЖУ.

📸 Фотографируй еду или этикетки, пиши текстом, отправляй голос или фото прямо сюда — я посчитаю КБЖУ и предложу добавить в дневник.
🔒 Для анализа фото, текста и голосовых сообщений данные могут передаваться внешним AI-провайдерам через серверный сервис. Записи дневника сохраняются в базе SnapEat для работы приложения. Не отправляйте чувствительную информацию.
Бесплатный пробный лимит — <b>{FREE_MONTHLY_LIMIT} AI-кредитов в месяц</b> и <b>{FREE_MEALPLAN_LIMIT} бесплатный рацион</b>.{chan_line}
💬 Вопросы и оплата: {SUPPORT_HANDLE}{bonus_txt}""",
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=kb,
    )


@dp.message(Command("admin"))
async def on_admin_cmd(m: Message):
    if m.from_user.id not in ADMIN_IDS:
        return
    if not BASE_URL:
        await m.answer("⚠️ WEBAPP_URL не задан в переменных окружения.")
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🛡️ Открыть админ-панель", web_app=WebAppInfo(url=f"{BASE_URL}/admin"))]]
    )
    await m.answer("Панель управления SnapEat:", reply_markup=kb)


@dp.message(Command("stats"))
async def on_stats_cmd(m: Message):
    if m.from_user.id not in ADMIN_IDS:
        return
    now_ts = int(time.time())
    since = now_ts - 30 * 86400
    try:
        funnel_rows = await arun(
            """
            SELECT
                COUNT(DISTINCT uid) FILTER (WHERE event_name='bot_start') AS bot_start,
                COUNT(DISTINCT uid) FILTER (WHERE event_name='app_open') AS app_open,
                COUNT(DISTINCT uid) FILTER (WHERE event_name='app_load_success') AS app_load_success,
                COUNT(DISTINCT uid) FILTER (WHERE event_name='app_load_error') AS app_load_error,
                COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('onboarding_complete','profile_completed')) AS onboarding,
                COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('first_meal_attempt','ai_started')) AS first_attempt,
                COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('first_meal_success','first_food_log')) AS first_success,
                COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('ai_error','ai_failed')) AS ai_errors,
                COUNT(DISTINCT uid) FILTER (WHERE event_name='ai_slow') AS ai_slow,
                COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('paywall_view','paywall_impression')) AS paywall,
                COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('payment_click','tariff_click','checkout_started')) AS payment_click,
                COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('payment_success','payment_succeeded')) AS payment_success,
                COUNT(DISTINCT uid) FILTER (WHERE event_name IN ('payment_failed','payment_canceled')) AS payment_failed
            FROM conversion_events WHERE created_at >= ?
            """,
            (since,),
        )
        ret_rows = await arun(
            """
            WITH first_opens AS (
                SELECT uid, MIN(created_at)::bigint AS first_open_at
                FROM conversion_events WHERE event_name='app_open' GROUP BY uid
            ),
            activity AS (
                SELECT f.uid, f.first_open_at,
                    MAX(CASE WHEN e.created_at >= f.first_open_at + 86400
                              AND e.created_at < f.first_open_at + 172800 THEN 1 ELSE 0 END) AS d1,
                    MAX(CASE WHEN e.created_at >= f.first_open_at + 259200
                              AND e.created_at < f.first_open_at + 345600 THEN 1 ELSE 0 END) AS d3,
                    MAX(CASE WHEN e.created_at >= f.first_open_at + 604800
                              AND e.created_at < f.first_open_at + 691200 THEN 1 ELSE 0 END) AS d7
                FROM first_opens f
                LEFT JOIN conversion_events e ON e.uid=f.uid AND e.event_name='app_open'
                GROUP BY f.uid, f.first_open_at
            )
            SELECT
                COUNT(*) FILTER (WHERE first_open_at <= ? - 172800) AS d1_eligible,
                COUNT(*) FILTER (WHERE first_open_at <= ? - 172800 AND d1=1) AS d1_users,
                COUNT(*) FILTER (WHERE first_open_at <= ? - 345600) AS d3_eligible,
                COUNT(*) FILTER (WHERE first_open_at <= ? - 345600 AND d3=1) AS d3_users,
                COUNT(*) FILTER (WHERE first_open_at <= ? - 691200) AS d7_eligible,
                COUNT(*) FILTER (WHERE first_open_at <= ? - 691200 AND d7=1) AS d7_users
            FROM activity
            """,
            (now_ts, now_ts, now_ts, now_ts, now_ts, now_ts),
        )
        user_rows = await arun("SELECT COUNT(*) AS n FROM users")
        pay_rows = await arun(
            "SELECT COUNT(DISTINCT uid) AS buyers, COUNT(*) AS payments, "
            "COALESCE(SUM(amount_rub),0) AS revenue_rub FROM payments "
            "WHERE status='succeeded' AND provider <> 'manual'"
        )
        source_rows = await arun(
            "SELECT first_touch, COUNT(*) AS users FROM user_attribution "
            "WHERE first_seen_at >= ? GROUP BY first_touch ORDER BY users DESC LIMIT 6",
            (since,),
        )
        f = funnel_rows[0] if funnel_rows else {}
        r = ret_rows[0] if ret_rows else {}
        p = pay_rows[0] if pay_rows else {}
        def n(key, row=f):
            return int((row or {}).get(key) or 0)
        def pct(users_key, eligible_key):
            eligible = n(eligible_key, r)
            return f"{(n(users_key, r) * 100.0 / eligible):.1f}%" if eligible else "—"
        funnel_text = (
            f"🚀 /start: <b>{n('bot_start')}</b>\n"
            f"📲 Открыли Mini App: <b>{n('app_open')}</b>\n"
            f"🟢 Загрузка успешна: <b>{n('app_load_success')}</b>\n"
            f"⚠️ Ошибка загрузки: <b>{n('app_load_error')}</b>\n"
            f"🧩 Завершили профиль: <b>{n('onboarding')}</b>\n"
            f"🍽 Первая попытка еды: <b>{n('first_attempt')}</b>\n"
            f"✅ Первая запись: <b>{n('first_success')}</b>\n"
            f"🤖 Ошибки ИИ: <b>{n('ai_errors')}</b>\n"
            f"🐢 Медленные AI-ответы (>4 с): <b>{n('ai_slow')}</b>\n"
            f"👑 Открыли paywall: <b>{n('paywall')}</b>\n"
            f"💳 Нажали оплату: <b>{n('payment_click')}</b>\n"
            f"💚 Успешная оплата: <b>{n('payment_success')}</b>\n"
            f"⚠️ Неуспешная/отменённая: <b>{n('payment_failed')}</b>"
        )
        retention_text = (
            f"D1: <b>{pct('d1_users','d1_eligible')}</b> ({n('d1_users',r)}/{n('d1_eligible',r)}) · "
            f"D3: <b>{pct('d3_users','d3_eligible')}</b> ({n('d3_users',r)}/{n('d3_eligible',r)}) · "
            f"D7: <b>{pct('d7_users','d7_eligible')}</b> ({n('d7_users',r)}/{n('d7_eligible',r)})"
        )
        sources_text = "\n".join(
            f"• <code>{html.escape(str(x.get('first_touch') or 'direct'))}</code>: {int(x.get('users') or 0)}"
            for x in source_rows
        ) or "Пока нет данных"
        await m.answer(
            f"<b>SnapEat · сводка за 30 дней</b>\n"
            f"Пользователей в БД: <b>{n('n', user_rows[0] if user_rows else {})}</b>\n\n"
            f"<b>Воронка</b>\n{funnel_text}\n\n"
            f"<b>Retention</b>\n{retention_text}\n\n"
            f"<b>Оплаты за всё время</b>\n"
            f"Покупателей: <b>{int(p.get('buyers') or 0)}</b> · платежей: <b>{int(p.get('payments') or 0)}</b>\n"
            f"Выручка рублёвых платежей: <b>{float(p.get('revenue_rub') or 0):.2f} ₽</b>\n\n"
            f"<b>Источники новых пользователей</b>\n{sources_text}",
            parse_mode="HTML",
        )
    except Exception as exc:
        log.exception("Admin /stats failed: %s", _err(exc))
        await m.answer("Не удалось собрать статистику. Проверьте логи SnapEat.")


@dp.message(Command("request"))
async def on_request_cmd(m: Message):
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await m.answer("Напишите обращение после команды, например:\n<code>/request Не пришла оплата</code>", parse_mode="HTML")
        return
    u = await asyncio.to_thread(get_user, m.from_user.id, m.from_user.full_name, None, m.from_user.username or "")
    msg_txt = re.sub(r"\s+", " ", parts[1].strip())[:800]
    now_ts = int(time.time())
    await arun(
        "INSERT INTO support_requests(uid, username, user_name, category, message, status, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (u["id"], u.get("username") or "", u.get("name") or "", "bot", msg_txt, "new", now_ts, now_ts),
    )
    await adb_log("INFO", "support_request", f"@{u.get('username') or '-'}: {msg_txt[:120]}", u["id"])
    await m.answer("✅ Ваше обращение отправлено администратору. Мы ответим вам в этом чате!")


@dp.pre_checkout_query()
async def on_pre_checkout(q: PreCheckoutQuery):
    uid, item = parse_payload(q.invoice_payload)
    expected_stars = CATALOG[item]["price_stars"] if item else None
    ok = bool(item) and uid == q.from_user.id and q.currency == "XTR" and q.total_amount == expected_stars
    if ok:
        await q.answer(ok=True)
    else:
        log.warning("pre_checkout rejected: payload=%s currency=%s amount=%s", q.invoice_payload, q.currency, q.total_amount)
        await adb_log("WARNING", "pre_checkout_rejected", f"payload={q.invoice_payload} amount={q.total_amount}", q.from_user.id)
        await q.answer(ok=False, error_message="Не удалось проверить заказ. Откройте оплату в приложении заново.")


async def _notify_payment_admins_and_user(
    uid: int, item_id: str, provider: str, stars: int = 0, amount_rub: float = 0.0, notify_user: bool = False
):
    it = CATALOG.get(item_id)
    if not it:
        return
    u = await asyncio.to_thread(get_user, uid)
    uname = f"@{u.get('username')}" if u.get("username") else html.escape(u.get("name") or f"ID {uid}")
    if amount_rub > 0 and stars > 0:
        price_str = f"{int(round(amount_rub))} ₽ / {stars} ⭐"
    elif amount_rub > 0:
        price_str = f"{int(round(amount_rub))} ₽"
    elif stars > 0:
        price_str = f"{stars} ⭐"
    elif provider == "manual":
        price_str = "ручная корректировка"
    else:
        price_str = "не указана"

    if ADMIN_IDS:
        admin_text = (
            f"🧾 <b>{'Операция корректировки' if provider == 'manual' else 'Новая оплата'}</b>\n"
            f"👤 Покупатель: {uname} (ID <code>{uid}</code>)\n"
            f"🛍 Куплено: <b>{html.escape(it['title'])}</b>\n"
            f"💰 Сумма: <b>{price_str}</b> ({html.escape(provider)})"
        )
        for aid in ADMIN_IDS:
            try:
                await bot.send_message(aid, admin_text, parse_mode="HTML")
            except Exception as e:
                log.warning("Failed to notify admin %s about payment: %s", aid, _err(e))

    if notify_user:
        prefix = "Доступ вручную скорректирован администратором." if provider == "manual" else f"Оплата ({price_str}) прошла!"
        if it["kind"] == "pack":
            u_msg = f"✅ {prefix} Услуга: <b>{html.escape(it['title'])}</b> (+{it['credits']} AI-кредитов). Баланс: {u['extra_ai_credits']}."
        elif it["kind"] == "mealplan":
            u_msg = f"✅ {prefix} Услуга: <b>{html.escape(it['title'])}</b>. Откройте вкладку «Рацион» в приложении."
        else:
            dt_str = datetime.fromtimestamp(int(u.get("pro_until") or 0), tz=timezone.utc).strftime("%d.%m.%Y")
            u_msg = f"👑 {prefix} Услуга: <b>{html.escape(it['title'])}</b>. Подписка активна до {dt_str}."
        try:
            await bot.send_message(uid, u_msg, parse_mode="HTML")
        except Exception as e:
            log.warning("Failed to notify user %s about payment: %s", uid, _err(e))


@dp.message(F.successful_payment)
async def on_paid(m: Message):
    sp = m.successful_payment
    uid, item = parse_payload(sp.invoice_payload)
    expected_stars = CATALOG[item]["price_stars"] if item else None
    if (not item or uid != m.from_user.id or sp.currency != "XTR" or sp.total_amount != expected_stars
            or not sp.telegram_payment_charge_id):
        log.error("bad successful_payment: payload=%s currency=%s amount=%s", sp.invoice_payload, sp.currency, sp.total_amount)
        await adb_log("ERROR", "bad_stars_payment", f"payload={sp.invoice_payload}", m.from_user.id)
        return
    # The user row is created when the invoice is issued. Avoid an extra DB read before
    # the retrying atomic credit transaction so transient Neon failures can be retried.
    credited = False
    last_credit_error = None
    for attempt in range(3):
        try:
            credited = await asyncio.to_thread(
                credit_payment, uid, item, sp.telegram_payment_charge_id, sp.total_amount, 0.0, "stars"
            )
            last_credit_error = None
            break
        except Exception as e:
            last_credit_error = e
            log.exception("Stars payment credit attempt %s/3 failed for %s", attempt + 1, sp.telegram_payment_charge_id)
            if attempt < 2:
                await asyncio.sleep(0.6 * (attempt + 1))
    if not credited:
        # A duplicate Telegram update is already delivered; never credit it twice.
        try:
            existing = await arun("SELECT status FROM payments WHERE charge_id=? LIMIT 1", (sp.telegram_payment_charge_id,))
        except Exception as e:
            existing = []
            last_credit_error = last_credit_error or e
        if existing and existing[0].get("status") in ("succeeded", "refunded"):
            return
        await adb_log("ERROR", "stars_credit_pending", f"{sp.telegram_payment_charge_id}: {_err(last_credit_error) if last_credit_error else 'credit returned false'}", uid)
        try:
            await m.answer("⭐ Платёж получен Telegram, но баланс пока не обновился. Мы уже получили уведомление и проверим зачисление. Не оплачивайте повторно; если баланс не обновится, напишите в поддержку.")
        except Exception:
            pass
        return
    await asyncio.to_thread(
        _record_server_conversion, uid, "payment_succeeded", item, "stars",
        f"stars:{sp.telegram_payment_charge_id}"
    )
    await asyncio.to_thread(
        _record_server_conversion, uid, "payment_success", item, "stars",
        f"payment_success:stars:{sp.telegram_payment_charge_id}"
    )
    u = await asyncio.to_thread(get_user, uid)
    it = CATALOG[item]
    if it["kind"] == "pack":
        text = f"⭐ Оплата ({sp.total_amount} ⭐) прошла! Вы приобрели: <b>{html.escape(it['title'])}</b> (+{it['credits']} AI-кредитов). На балансе: {u['extra_ai_credits']}."
    elif it["kind"] == "mealplan":
        text = f"🥗 Оплата ({sp.total_amount} ⭐) прошла! Вы приобрели: <b>{html.escape(it['title'])}</b>. Открой вкладку «Рацион» в приложении, чтобы сгенерировать меню."
    else:
        text = f"👑 Оплата ({sp.total_amount} ⭐) прошла! Вы приобрели: <b>{html.escape(it['title'])}</b>. SnapEat Pro активен до {datetime.fromtimestamp(u['pro_until'], tz=timezone.utc):%d.%m.%Y}. Спасибо!"
    try:
        await m.answer(text, parse_mode="HTML")
    except Exception as e:
        log.warning("payment credited, but notify failed: %s", _err(e))
    await _notify_payment_admins_and_user(uid, item, "Telegram Stars", stars=sp.total_amount, amount_rub=0.0, notify_user=False)


@dp.message(Command("grantpro"))
async def on_grantpro_cmd(m: Message):
    if m.from_user.id not in ADMIN_IDS:
        return
    parts = (m.text or "").split()
    if len(parts) < 2:
        await m.answer("Использование: <code>/grantpro @username_или_id [дней=30]</code>", parse_mode="HTML")
        return
    target = parts[1].strip()
    days = max(1, min(int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 30, 3650))
    u = await asyncio.to_thread(_find_user_by_target, target)
    if not u:
        await m.answer("Пользователь не найден")
        return
    uid = int(u["id"])
    now_ts = int(time.time())
    current_until = int(u.get("pro_until") or 0)
    current_start = int(u.get("pro_started_at") or 0)
    new_start = current_start if current_until > now_ts and current_start > 0 else now_ts
    new_until = int(max(now_ts, current_until) + days * 86400)
    await arun("UPDATE users SET pro_until=?,pro_started_at=?,pro_exp_warn_3d=0,pro_exp_warn_0d=0 WHERE id=?", (new_until, new_start, uid))
    await arun(
        "INSERT INTO admin_actions(ts, admin_id, target_uid, action, details) VALUES(?,?,?,?,?)",
        (now_ts, m.from_user.id, uid, "grant_pro", f"bot /grantpro +{days}d"),
    )
    dt_str = datetime.fromtimestamp(new_until, tz=timezone.utc).strftime("%d.%m.%Y")
    await m.answer(f"✅ Выдан PRO на {days} дн. (до {dt_str}) для @{u.get('username') or uid}")
    try:
        await bot.send_message(uid, f"👑 Вам активирована подписка <b>SnapEat Pro</b> на {days} дн. (до {dt_str})!", parse_mode="HTML")
    except Exception:
        pass


@dp.message(Command("addai"))
async def on_addai_cmd(m: Message):
    if m.from_user.id not in ADMIN_IDS:
        return
    parts = (m.text or "").split()
    if len(parts) < 2:
        await m.answer("Использование: <code>/addai @username_или_id [кредитов=10]</code>", parse_mode="HTML")
        return
    target = parts[1].strip()
    amt = int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else 10
    u = await asyncio.to_thread(_find_user_by_target, target)
    if not u:
        await m.answer("Пользователь не найден")
        return
    uid = int(u["id"])
    now_ts = int(time.time())
    new_c = max(0, int(u.get("extra_ai_credits") or 0) + amt)
    await arun("UPDATE users SET extra_ai_credits=? WHERE id=?", (new_c, uid))
    await arun(
        "INSERT INTO admin_actions(ts, admin_id, target_uid, action, details) VALUES(?,?,?,?,?)",
        (now_ts, m.from_user.id, uid, "add_credits", f"bot /addai {amt:+d} -> {new_c}"),
    )
    await m.answer(f"✅ Баланс ИИ обновлён для @{u.get('username') or uid}: {new_c}")
    if amt > 0:
        try:
            await bot.send_message(uid, f"🎁 Вам начислено +{amt} бонусных AI-кредитов! Баланс: {new_c}.")
        except Exception:
            pass


async def _handle_chat_food_query(
    m: Message, text_query: str = "", image_data_url: str = "", transcript_prefix: str = "",
    prepaid: dict | None = None,
):
    uid = m.from_user.id
    if not prepaid and not check_flood(uid, "ai"):
        await m.answer("⏳ Слишком много запросов подряд. Подождите пару секунд.")
        return
    u = await asyncio.to_thread(get_user, uid, m.from_user.full_name, None, m.from_user.username or "")
    cached_items = _cache_get(_food_ai_cache_key(
        text_query, split_image(image_data_url) if image_data_url else None, False
    ))
    cache_hit = cached_items is not None
    if prepaid:
        source, period_month = str(prepaid.get("legacy_source") or ""), str(prepaid.get("legacy_period") or "")
        billing = prepaid.get("billing") or {}
        billing_request_id = str(prepaid.get("request_id") or "")
    elif cache_hit:
        source, period_month, billing_request_id, billing = "cache", "", "", {"ok": True}
    else:
        # The weighted ledger is the sole entitlement authority; do not also
        # consume the legacy request counter.
        source, period_month = "weighted", ""
        billing_request_id = uuid.uuid4().hex
        billing = {}
    if not source:
        kb = (
            InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🥗 Открыть тарифы", web_app=WebAppInfo(url=BASE_URL))]]
            )
            if BASE_URL
            else None
        )
        await m.answer(
            f"Лимит бесплатных AI-кредитов ({FREE_MONTHLY_LIMIT}/мес) исчерпан. Откройте приложение или напишите {SUPPORT_HANDLE}.",
            reply_markup=kb,
        )
        return
    if not prepaid and not cache_hit:
        billing = await asyncio.to_thread(
            _reserve_weighted_ai_credits, uid, billing_request_id,
            food_feature(text_query, image_data_url, False)
        )
    if not billing.get("ok"):
        await asyncio.to_thread(refund_ai_quota, uid, source, period_month)
        await m.answer(_weighted_billing_message(billing, "Лимит AI-кредитов исчерпан. Откройте SnapEat, чтобы посмотреть PRO."))
        return
    try:
        # Reuse the cached result directly. Never invoke the paid provider on a
        # cache hit without a fresh weighted reservation.
        if cache_hit:
            items = [dict(x) for x in (cached_items or [])]
        else:
            items = await _await_billed_ai(
                billing_request_id,
                billing.get("feature") or food_feature(text_query, image_data_url, False),
                billing.get("tier", "free"),
                ask_ai(text_query, image_data_url, label_mode=False),
            )
    except HTTPException as he:
        if billing_request_id:
            await asyncio.to_thread(_settle_weighted_ai_credits, uid, billing_request_id)
        await asyncio.to_thread(refund_ai_quota, uid, source, period_month)
        await m.answer(f"⚠️ {he.detail}")
        return
    except Exception:
        if billing_request_id:
            await asyncio.to_thread(_settle_weighted_ai_credits, uid, billing_request_id)
        await asyncio.to_thread(refund_ai_quota, uid, source, period_month)
        await m.answer("⚠️ ИИ временно недоступен. Попробуйте ещё раз.")
        return
    if billing_request_id:
        if cache_hit and prepaid and str(billing.get("feature") or "") == "food_photo":
            # A cached photo result made no provider call; return the reservation.
            await asyncio.to_thread(_release_weighted_ai_credits, uid, billing_request_id)
        else:
            # Voice transcription may already have incurred provider cost, even if
            # the subsequent food interpretation was served from cache.
            await asyncio.to_thread(_settle_weighted_ai_credits, uid, billing_request_id)

    if not items:
        await asyncio.to_thread(refund_ai_quota, uid, source, period_month)
        await m.answer("Не удалось распознать блюда. Уточните состав или вес.")
        return

    token = uuid.uuid4().hex[:10]
    local_dt = datetime.now(timezone.utc) + timedelta(minutes=int(u.get("tz_offset") or 180))
    await save_pending_chat_food_db(
        token=token,
        uid=uid,
        day=local_dt.date().isoformat(),
        meal=_guess_meal_by_hour(local_dt.hour),
        src="photo" if image_data_url else "bot_chat",
        items=items,
    )

    tot_k = round(sum(x["kcal"] for x in items), 1)
    tot_p = round(sum(x["p"] for x in items), 1)
    tot_f = round(sum(x["f"] for x in items), 1)
    tot_c = round(sum(x["c"] for x in items), 1)
    lines = [
        f"• {html.escape(x['name'])} ({int(round(x['grams']))} г) — {int(round(x['kcal']))} ккал"
        for x in items
    ]
    tr_line = f"🎙 <i>Распознано:</i> «{html.escape(transcript_prefix)}»\n\n" if transcript_prefix else ""
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="✅ Добавить в дневник на сегодня", callback_data=f"addfood:{token}")]]
    )
    await m.answer(
        f"{tr_line}<b>Расчёт КБЖУ:</b>\n"
        + "\n".join(lines)
        + f"\n\n<b>Итого:</b> {int(round(tot_k))} ккал · Б {tot_p} · Ж {tot_f} · У {tot_c}",
        parse_mode="HTML",
        reply_markup=kb,
    )


@dp.callback_query(F.data.startswith("addfood:"))
async def on_addfood_cb(cb: CallbackQuery):
    token = cb.data.split(":", 1)[1]
    try:
        rec = await asyncio.to_thread(add_pending_chat_food_to_entries, token, cb.from_user.id)
    except Exception as exc:
        log.error("Atomic chat meal save failed: %s", _err(exc))
        await cb.answer("Не удалось сохранить приём пищи. Попробуйте ещё раз.", show_alert=True)
        return
    if not rec or not rec.get("items"):
        await cb.answer("Предложение устарело", show_alert=True)
        return
    _invalidate_gamification_cache(int(cb.from_user.id))
    await cb.answer("Добавлено в дневник!")
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
        await cb.message.reply_text("✅ Записано в дневник на сегодня!")
    except Exception:
        pass


@dp.message(F.voice)
async def on_voice_msg(m: Message):
    uid = int(m.from_user.id)
    if not check_flood(uid, "ai"):
        await m.answer("⏳ Слишком много запросов подряд. Подождите пару секунд.")
        return
    await asyncio.to_thread(get_user, uid, m.from_user.full_name, None, m.from_user.username or "")
    legacy_source, legacy_period = "weighted", ""
    request_id = uuid.uuid4().hex
    billing = await asyncio.to_thread(_reserve_weighted_ai_credits, uid, request_id, "food_voice")
    if not billing.get("ok"):
        await asyncio.to_thread(refund_ai_quota, uid, legacy_source, legacy_period)
        await m.answer(_weighted_billing_message(billing, "Лимит AI-кредитов исчерпан. Откройте SnapEat, чтобы посмотреть PRO."))
        return
    try:
        file_info = await bot.get_file(m.voice.file_id)
        buf = await bot.download_file(file_info.file_path)
        audio_bytes = buf.read() if hasattr(buf, "read") else bytes(buf)
        transcript = await _await_billed_ai(request_id, "food_voice", billing["tier"], transcribe_voice_audio(audio_bytes, m.voice.mime_type or "audio/ogg"))
    except Exception as e:
        # The transcription provider may already have incurred a charge; keep the
        # conservative reservation rather than refunding spend that cannot be verified.
        await asyncio.to_thread(_settle_weighted_ai_credits, uid, request_id)
        await asyncio.to_thread(refund_ai_quota, uid, legacy_source, legacy_period)
        log.warning("Voice handling error: %s", _err(e))
        await m.answer("⚠️ Не удалось распознать голосовое сообщение. Попробуйте продиктовать чётче или написать текстом.")
        return
    await _handle_chat_food_query(
        m, text_query=transcript, transcript_prefix=transcript,
        prepaid={"legacy_source": legacy_source, "legacy_period": legacy_period,
                 "billing": billing, "request_id": request_id},
    )


@dp.message(F.photo)
async def on_photo_msg(m: Message):
    uid = int(m.from_user.id)
    if not check_flood(uid, "ai"):
        await m.answer("⏳ Слишком много запросов подряд. Подождите пару секунд.")
        return
    await asyncio.to_thread(get_user, uid, m.from_user.full_name, None, m.from_user.username or "")
    legacy_source, legacy_period = "weighted", ""
    request_id = uuid.uuid4().hex
    billing = await asyncio.to_thread(_reserve_weighted_ai_credits, uid, request_id, "food_photo")
    if not billing.get("ok"):
        await m.answer(_weighted_billing_message(billing, "Лимит AI-кредитов исчерпан. Откройте SnapEat, чтобы посмотреть PRO."))
        return
    try:
        ph = m.photo[-1]
        file_info = await bot.get_file(ph.file_id)
        buf = await bot.download_file(file_info.file_path)
        img_bytes = buf.read() if hasattr(buf, "read") else bytes(buf)
        if not img_bytes:
            raise ValueError("Фото повреждено или пустое.")
        b64_str, mime_str = await asyncio.to_thread(compress_food_image_bytes, img_bytes)
        if len(base64.b64decode(b64_str)) > MAX_IMAGE_BYTES:
            raise ValueError("Фото слишком большое после сжатия (максимум 3 МБ).")
        b64_url = f"data:{mime_str};base64,{b64_str}"
    except ValueError as e:
        await asyncio.to_thread(_release_weighted_ai_credits, uid, request_id)
        await m.answer(str(e))
        return
    except Exception as e:
        await asyncio.to_thread(_release_weighted_ai_credits, uid, request_id)
        log.warning("Failed to download/process photo from Telegram: %s", _err(e))
        await m.answer("⚠️ Не удалось обработать фото. Попробуйте отправить его ещё раз.")
        return
    await _handle_chat_food_query(
        m, text_query=(m.caption or "").strip(), image_data_url=b64_url,
        prepaid={"legacy_source": legacy_source, "legacy_period": legacy_period,
                 "billing": billing, "request_id": request_id},
    )


@dp.message(F.text & ~F.text.startswith("/"))
async def on_text_food_msg(m: Message):
    txt = (m.text or "").strip()
    if len(txt) >= 2:
        await _handle_chat_food_query(m, text_query=txt)


async def _ping_self():
    keepalive_url = (os.getenv("KEEPALIVE_URL") or "").strip() or (f"{BASE_URL}/health" if BASE_URL else "")
    targets = [("SnapEat", keepalive_url)]
    relay_ask_url = _normalize_relay_ask_url(AI_RELAY_URL)
    if relay_ask_url:
        relay_health_url = relay_ask_url.rsplit("/v1/ask", 1)[0] + "/health"
        targets.append(("AI Relay", relay_health_url))
    async with httpx.AsyncClient(timeout=15) as cl:
        for service_name, target_url in targets:
            if not target_url:
                continue
            try:
                r = await cl.get(target_url)
                if r.status_code >= 400:
                    log.warning("Keepalive ping returned %s for %s", r.status_code, service_name)
            except Exception as e:
                log.warning("Keepalive ping failed for %s: %s", service_name, _err(e))


async def _run_periodic_backup(now_s: int):
    global _last_backup_ts, _last_health_alert_ts
    if now_s - _last_backup_ts < BACKUP_INTERVAL_HOURS * 3600:
        return
    _last_backup_ts = now_s
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        b_users = await arun("SELECT COUNT(*) AS c FROM users")
        b_pays = await arun(
            "SELECT COUNT(*) AS c, COALESCE(SUM(amount_rub),0) AS rub, COALESCE(SUM(stars),0) AS stars "
            "FROM payments WHERE status='succeeded' AND provider <> 'manual'"
        )
        snap = {
            "ts": now_s,
            "iso": datetime.now(timezone.utc).isoformat(),
            "users_count": int((b_users[0] or {}).get("c") or 0),
            "payments": b_pays[0] if b_pays else {},
        }
        b_path = os.path.join(
            BACKUP_DIR, f"snapeat_snapshot_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}.json"
        )
        with open(b_path, "w", encoding="utf-8") as bf:
            json.dump(snap, bf, ensure_ascii=False, indent=2)
        snaps = sorted(os.listdir(BACKUP_DIR))
        for old_f in snaps[:-7]:
            try:
                os.remove(os.path.join(BACKUP_DIR, old_f))
            except Exception:
                pass
    except Exception as be:
        log.warning("Backup snapshot failed: %s", _err(be))
        if ADMIN_IDS and (now_s - _last_health_alert_ts > 3600):
            _last_health_alert_ts = now_s
            for aid in ADMIN_IDS:
                try:
                    await bot.send_message(aid, f"⚠️ <b>Сбой бэкапа/проверки</b>: {html.escape(_err(be))}", parse_mode="HTML")
                except Exception:
                    pass


async def _process_user_reminders(u: dict, now_s: int, now_utc: datetime, kb: InlineKeyboardMarkup):
    uid = int(u["id"])
    local_dt = now_utc + timedelta(minutes=int(u.get("tz_offset") or 180))
    local_day = local_dt.date().isoformat()
    local_hour = local_dt.hour
    reminders_enabled = int(u.get("reminders_consent") or 0) == 1 and int(u.get("remind_on") or 0) == 1

    pro_until = int(u.get("pro_until") or 0)
    if pro_until > 0:
        days_left = (pro_until - now_s) / 86400.0
        if 1.0 < days_left <= 3.0 and not int(u.get("pro_exp_warn_3d") or 0):
            await arun("UPDATE users SET pro_exp_warn_3d=1 WHERE id=?", (uid,))
            try:
                await bot.send_message(
                    uid,
                    "⏳ Подписка <b>SnapEat Pro</b> закончится через 3 дня. Продлите в один тап!",
                    parse_mode="HTML",
                    reply_markup=kb,
                )
            except Exception:
                pass
        elif 0 < days_left <= 1.0 and not int(u.get("pro_exp_warn_0d") or 0):
            await arun("UPDATE users SET pro_exp_warn_0d=1, pro_exp_warn_3d=1 WHERE id=?", (uid,))
            try:
                await bot.send_message(
                    uid,
                    "🔔 Сегодня последний день действия подписки <b>SnapEat Pro</b>! Откройте приложение, чтобы продлить её без перерыва.",
                    parse_mode="HTML",
                    reply_markup=kb,
                )
            except Exception:
                pass

    last_dig = u.get("last_weekly_digest") or ""
    if reminders_enabled and local_hour == 19 and (not last_dig or (date.fromisoformat(local_day) - date.fromisoformat(last_dig)).days >= 7):
        end_d = local_dt.date()
        start_d = end_d - timedelta(days=6)
        w_rows = await arun(
            "SELECT day, SUM(kcal) AS k, SUM(p) AS protein, COUNT(DISTINCT meal) AS meals "
            "FROM entries WHERE uid=? AND day BETWEEN ? AND ? GROUP BY day",
            (uid, start_d.isoformat(), end_d.isoformat()),
        )
        if not w_rows:
            await arun("UPDATE users SET last_weekly_digest=? WHERE id=?", (local_day, uid))
        if w_rows:
            active_days = len(w_rows)
            avg_kcal = round(sum(float(r.get("k") or 0) for r in w_rows) / max(1, active_days))
            avg_protein = round(sum(float(r.get("protein") or 0) for r in w_rows) / max(1, active_days))
            meal_count = sum(int(r.get("meals") or 0) for r in w_rows)
            current_streak = await asyncio.to_thread(calc_streak, uid, local_day)
            w_pts = await arun("SELECT weight FROM weights WHERE uid=? ORDER BY day DESC LIMIT 2", (uid,))
            w_delta_txt = ""
            if len(w_pts) >= 2:
                diff_w = round(float(w_pts[0]["weight"]) - float(w_pts[1]["weight"]), 1)
                w_delta_txt = f" · Вес: {diff_w:+.1f} кг"
            await arun("UPDATE users SET last_weekly_digest=? WHERE id=?", (local_day, uid))
            try:
                await bot.send_message(
                    uid,
                    f"📊 <b>Твой отчёт за 7 дней</b>\n"
                    f"🥗 Дневник: {active_days}/7 дней · приёмов пищи: {meal_count}\n"
                    f"🔥 Средняя калорийность: ~{avg_kcal} ккал · белок: ~{avg_protein} г/день\n"
                    f"🏅 Текущая серия: {current_streak} дн.{w_delta_txt}\n"
                    "Продолжай в комфортном темпе — важна регулярность, а не идеальные цифры.",
                    parse_mode="HTML",
                    reply_markup=kb,
                )
            except Exception:
                pass

    last_seen = int(u.get("last_seen") or 0)
    last_nudge = int(u.get("last_nudge_ts") or 0)
    inactive_for = now_s - last_seen
    # Two one-time reactivation milestones per inactivity episode: 24h and 72h.
    if reminders_enabled and local_hour == 12 and last_seen > 0:
        reminder_stage = 72 * 3600 if inactive_for >= 72 * 3600 else 24 * 3600
        if inactive_for >= reminder_stage and last_nudge < last_seen + reminder_stage:
            await arun("UPDATE users SET last_nudge_ts=? WHERE id=?", (now_s, uid))
            try:
                if reminder_stage == 72 * 3600:
                    message = (
                        "💚 Давно не виделись! Вернись в SnapEat — добавь любой приём пищи, "
                        "и я помогу снова собрать картину твоего питания. Начинать заново не нужно."
                    )
                else:
                    message = (
                        "👋 Как прошёл день? Запиши хотя бы один приём пищи в SnapEat — "
                        "это займёт меньше минуты и поможет не терять ритм."
                    )
                await bot.send_message(uid, message, reply_markup=kb)
            except Exception:
                pass

    if reminders_enabled and u.get("kcal") is not None:
        target_hour = u.get("remind_hour") if u.get("remind_hour") is not None else 20
        if u.get("last_reminded") != local_day and local_hour == target_hour:
            _, tot = await asyncio.to_thread(day_totals, uid, local_day)
            rem_kcal = round((u["kcal"] or 0) - tot["kcal"])
            await arun("UPDATE users SET last_reminded=? WHERE id=?", (local_day, uid))
            if tot["kcal"] == 0:
                msg = "👋 Привет! Ты ещё не записал(а) еду за сегодня. Загляни в дневник, чтобы не прервать серию!"
            elif rem_kcal > 150:
                msg = f"🍽 До дневной цели осталось <b>{rem_kcal} ккал</b>. Не забудь записать ужин или перекус!"
            else:
                return
            try:
                await bot.send_message(uid, msg, parse_mode="HTML", reply_markup=kb)
            except Exception:
                pass


async def reminder_loop():
    global _last_health_alert_ts
    keepalive_enabled = (os.getenv("KEEPALIVE_ENABLED", "1") or "1").strip().lower() not in ("0", "false", "no", "off")
    last_prune_ts = 0
    if keepalive_enabled:
        await _ping_self()
    while True:
        await asyncio.sleep(600)
        now_s = int(time.time())
        if now_s - last_prune_ts >= 21600:
            await asyncio.to_thread(prune_old_logs)
            last_prune_ts = now_s
        if keepalive_enabled:
            await _ping_self()
        await _run_periodic_backup(now_s)

        try:
            await arun("SELECT 1")
        except Exception as dbe:
            if ADMIN_IDS and (now_s - _last_health_alert_ts > 3600):
                _last_health_alert_ts = now_s
                for aid in ADMIN_IDS:
                    try:
                        await bot.send_message(aid, f"🚨 <b>БД недоступна</b>: {html.escape(_err(dbe))}", parse_mode="HTML")
                    except Exception:
                        pass

        if not BASE_URL:
            continue
        try:
            now_utc = datetime.now(timezone.utc)
            users = await arun(
                "SELECT id, name, kcal, pro_until, pro_exp_warn_3d, pro_exp_warn_0d, "
                "last_weekly_digest, last_nudge_ts, last_seen, created_at, "
                "remind_hour, remind_on, reminders_consent, last_reminded, tz_offset "
                "FROM users WHERE last_seen > 0 AND COALESCE(is_blocked,0)=0",
            )
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🥗 Открыть дневник", web_app=WebAppInfo(url=BASE_URL))]]
            )
            for u in users:
                await _process_user_reminders(u, now_s, now_utc, kb)
        except Exception as e:
            log.warning("reminder_loop error: %s", _err(e))



async def broadcast_scheduler():
    while True:
        try:
            now_ts = int(time.time())
            rows = await arun(
                "SELECT * FROM broadcast_campaigns WHERE status='scheduled' AND scheduled_at <= ? ORDER BY scheduled_at LIMIT 3",
                (now_ts,),
            )
            for row in rows:
                job_id = str(row["job_id"])
                claimed = await arun_rc(
                    "UPDATE broadcast_campaigns SET status='running' WHERE job_id=? AND status='scheduled'",
                    (job_id,),
                )
                if not claimed:
                    continue
                job = {
                    "job_id": job_id, "audience": row["audience"], "status": "running",
                    "total": 0, "processed": 0, "sent": 0, "failed": 0,
        "blocked": 0,
                    "started_at": now_ts, "finished_at": 0, "error": "",
                }
                _broadcast_jobs[job_id] = job
                _prune_broadcast_jobs()
                asyncio.create_task(_run_broadcast_job(
                    job_id, int(row["admin_id"]), str(row["audience"]), str(row["message"]),
                    str(row.get("photo_url") or ""), str(row.get("button_text") or ""), str(row.get("button_url") or "")
                ))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("broadcast_scheduler error: %s", _err(exc))
        await asyncio.sleep(10)


@asynccontextmanager
async def lifespan(app):
    global BOT_USERNAME, _relay_http_client
    _relay_http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(60.0, connect=3.0),
        limits=httpx.Limits(max_connections=24, max_keepalive_connections=12, keepalive_expiry=30.0),
    )
    log.info("Initializing PostgreSQL schema")
    await asyncio.to_thread(ensure_db_ready, 3, 1.0)
    log.info("PostgreSQL schema ready")
    await asyncio.to_thread(prune_old_logs)
    if not BOT_USERNAME:
        try:
            me = await bot.get_me(request_timeout=8)
            BOT_USERNAME = me.username or ""
        except Exception as e:
            log.warning("Telegram getMe skipped during startup: %s", _err(e))
    if BASE_URL:
        try:
            await bot.set_webhook(
                f"{BASE_URL}/webhook/{WH_SECRET}",
                secret_token=WH_SECRET,
                allowed_updates=ALLOWED_UPDATES,
                request_timeout=8,
            )
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="Дневник", web_app=WebAppInfo(url=BASE_URL)),
                request_timeout=8,
            )
        except Exception as e:
            log.error("webhook setup failed: %s", _err(e))
    await arun("UPDATE broadcast_campaigns SET status='interrupted', error='Service restarted during delivery' WHERE status='running'")
    task = asyncio.create_task(reminder_loop())
    cleanup_task = asyncio.create_task(db_cleanup_loop())
    broadcast_task = asyncio.create_task(broadcast_scheduler())
    telegram_worker_task = asyncio.create_task(telegram_update_worker_loop())
    try:
        yield
    finally:
        cleanup_task.cancel()
        task.cancel()
        broadcast_task.cancel()
        telegram_worker_task.cancel()
        await asyncio.gather(
            cleanup_task, task, broadcast_task, telegram_worker_task, return_exceptions=True
        )
        pending_ai_telemetry = tuple(_ai_telemetry_tasks)
        if pending_ai_telemetry:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending_ai_telemetry, return_exceptions=True),
                    timeout=2.0,
                )
            except asyncio.TimeoutError:
                log.warning("AI telemetry shutdown flush timed out; pending=%s", len(_ai_telemetry_tasks))
        _close_pool()
        if _relay_http_client is not None:
            await _relay_http_client.aclose()
            _relay_http_client = None
        await bot.session.close()


app = FastAPI(lifespan=lifespan)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    if isinstance(exc, HTTPException):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    log.error("Unhandled error on %s %s: %s", request.method, redact_request_target(request.url.path), _err(exc))
    await adb_log("ERROR", "unhandled_http_error", f"{request.method} {redact_request_target(request.url.path)}: {_err(exc)}")
    return JSONResponse(status_code=500, content={"detail": "Внутренняя ошибка сервера. Попробуйте ещё раз."})


def _enqueue_telegram_update(update_id: int, payload_json: str) -> str:
    now_ts = int(time.time())
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                _pg_sql(
                    "INSERT INTO telegram_updates(update_id,status,lease_until,attempts,payload_json,created_at,updated_at) "
                    "VALUES(?,'queued',0,0,?,?,?) ON CONFLICT(update_id) DO NOTHING"
                ),
                (int(update_id), payload_json, now_ts, now_ts),
            )
            if cur.rowcount:
                return "queued"
            cur.execute(
                _pg_sql("SELECT status FROM telegram_updates WHERE update_id=? FOR UPDATE"),
                (int(update_id),),
            )
            row = cur.fetchone()
            if not row:
                return "queued"
            if row["status"] == "failed":
                cur.execute(
                    _pg_sql(
                        "UPDATE telegram_updates SET status='queued',lease_until=0,payload_json=?,updated_at=? "
                        "WHERE update_id=?"
                    ),
                    (payload_json, now_ts, int(update_id)),
                )
                return "queued"
            return "duplicate"
    return _run_in_conn(_op)


def _claim_next_telegram_update(lease_seconds: int = 600) -> dict | None:
    now_ts = int(time.time())
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                _pg_sql(
                    "SELECT update_id,payload_json,attempts FROM telegram_updates "
                    "WHERE status IN ('queued','processing') AND lease_until<=? "
                    "ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED"
                ),
                (now_ts,),
            )
            row = cur.fetchone()
            if not row:
                return None
            cur.execute(
                _pg_sql(
                    "UPDATE telegram_updates SET status='processing',lease_until=?,"
                    "attempts=attempts+1,updated_at=? WHERE update_id=?"
                ),
                (now_ts + lease_seconds, now_ts, int(row["update_id"])),
            )
            return {
                "update_id": int(row["update_id"]),
                "payload_json": row["payload_json"],
                "attempts": int(row.get("attempts") or 0) + 1,
            }
    return _run_in_conn(_op)


def _finish_telegram_update(update_id: int, success: bool) -> None:
    now_ts = int(time.time())
    if success:
        run_rc(
            "UPDATE telegram_updates SET status='done',lease_until=0,updated_at=? WHERE update_id=?",
            (now_ts, int(update_id)),
        )
    else:
        run_rc(
            "UPDATE telegram_updates SET status=CASE WHEN attempts>=8 THEN 'failed' ELSE 'queued' END,"
            "lease_until=CASE WHEN attempts>=8 THEN 0 ELSE ? END,updated_at=? WHERE update_id=?",
            (now_ts + 30, now_ts, int(update_id)),
        )


async def telegram_update_worker_loop():
    while True:
        try:
            job = await asyncio.to_thread(_claim_next_telegram_update)
            if not job:
                await asyncio.sleep(0.5)
                continue
            update_id = int(job["update_id"])
            try:
                payload = json.loads(job["payload_json"] or "{}")
                upd = Update.model_validate(payload, context={"bot": bot})
                await dp.feed_update(bot, upd)
                await asyncio.to_thread(_finish_telegram_update, update_id, True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("Telegram update %s failed (attempt %s): %s", update_id, job["attempts"], _err(exc))
                await asyncio.to_thread(_finish_telegram_update, update_id, False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("Telegram update worker failed: %s", _err(exc))
            await asyncio.sleep(1.0)


@app.post("/webhook/{secret}")
async def webhook(secret: str, req: Request):
    if not WH_SECRET or not hmac.compare_digest(secret or "", WH_SECRET):
        raise HTTPException(403)
    if not hmac.compare_digest(req.headers.get("X-Telegram-Bot-Api-Secret-Token") or "", WH_SECRET):
        raise HTTPException(403)
    try:
        payload = await req.json()
        upd = Update.model_validate(payload, context={"bot": bot})
        update_id = int(upd.update_id)
        payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except Exception as e:
        log.warning("Invalid Telegram webhook payload: %s", _err(e))
        return {"ok": False, "ignored": True}
    queue_state = await asyncio.to_thread(_enqueue_telegram_update, update_id, payload_json)
    return {"ok": True, "queued": queue_state == "queued", "duplicate": queue_state in ("done", "duplicate")}


@app.get("/api/analytics")
async def pro_analytics(days: int = 30, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if days not in (7, 30, 90):
        raise HTTPException(422, "Период должен быть 7, 30 или 90 дней")
    u = await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    if not ai_status(u)["is_pro"]:
        raise HTTPException(403, "Подробная аналитика доступна в SnapEat Pro")
    end_day = _today_moscow_str()
    start_day = (date.fromisoformat(end_day) - timedelta(days=days - 1)).isoformat()
    entries = await arun("SELECT day, SUM(kcal) AS kcal, SUM(p) AS p, SUM(f) AS f, SUM(c) AS c, COUNT(*) AS entries FROM entries WHERE uid=? AND day BETWEEN ? AND ? GROUP BY day ORDER BY day", (tu["id"], start_day, end_day))
    weights = await arun("SELECT day, weight FROM weights WHERE uid=? AND day BETWEEN ? AND ? ORDER BY day", (tu["id"], start_day, end_day))
    targets = {key: u.get(key) or 0 for key in ("kcal", "p", "f", "c")}
    return build_analytics(days, end_day, entries, weights, targets, u.get("target_weight"), u.get("goal") or "keep")


@app.post("/api/ai/analytics-insights")
async def ai_analytics_insights(init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not check_flood(tu["id"], "analytics_insights"):
        raise HTTPException(429, "Подождите немного перед следующим запросом")
    u = await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    if not ai_status(u)["is_pro"]:
        raise HTTPException(403, "Персональные AI-выводы доступны в SnapEat Pro")
    end_day = _today_moscow_str()
    start_day = (date.fromisoformat(end_day) - timedelta(days=89)).isoformat()
    entries = await arun("SELECT day, SUM(kcal) AS kcal, SUM(p) AS p, SUM(f) AS f, SUM(c) AS c, COUNT(*) AS entries FROM entries WHERE uid=? AND day BETWEEN ? AND ? GROUP BY day ORDER BY day", (tu["id"], start_day, end_day))
    weights = await arun("SELECT day, weight FROM weights WHERE uid=? AND day BETWEEN ? AND ? ORDER BY day", (tu["id"], start_day, end_day))
    analytics = build_analytics(90, end_day, entries, weights, {key: u.get(key) or 0 for key in ("kcal", "p", "f", "c")}, u.get("target_weight"), u.get("goal") or "keep")
    context = {"goal": u.get("goal") or "keep", "target_weight_kg": u.get("target_weight"), "days_with_food_diary": analytics["days_with_entries"], "averages_on_logged_days": analytics["averages"], "daily_targets": analytics["targets"], "weekly_goal_completion": analytics["weekly"], "weight_change_kg": analytics["weight"]["change_kg"], "weight_trend_kg_per_week": analytics["weight"]["forecast"]["kg_per_week"]}
    cache_key = "analytics_ai:" + hashlib.sha256(json.dumps({"uid": tu["id"], **context}, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:28]
    cached = _cache_get(cache_key)
    if cached is not None:
        return {**cached, "source": "cache"}
    source, period_month = "weighted", ""
    billing_request_id = uuid.uuid4().hex
    billing = await asyncio.to_thread(_reserve_weighted_ai_credits, int(tu["id"]), billing_request_id, "analytics_insight")
    if not billing.get("ok"):
        await asyncio.to_thread(refund_ai_quota, tu["id"], source, period_month)
        raise HTTPException(_weighted_billing_status(billing), _weighted_billing_message(billing, "Для AI-выводов нужен 1 кредит. Продолжайте пользоваться базовой статистикой или оформите PRO."))
    schema = {"type": "OBJECT", "required": ["summary", "observations", "next_steps"], "properties": {"summary": {"type": "STRING"}, "observations": {"type": "ARRAY", "items": {"type": "STRING"}}, "next_steps": {"type": "ARRAY", "items": {"type": "STRING"}}}}
    prompt = ("Проанализируй только эти агрегированные данные дневника питания и веса за 90 дней. На русском, доброжелательно, без стыда, диагнозов и медицинских обещаний. Не делай выводов о днях без записей. Если данных мало — честно скажи. Дай 2-4 наблюдения и 1-3 реалистичных следующих шага. Не рекомендуй голодание или резкое ограничение калорий. Верни JSON. Данные: " + json.dumps(context, ensure_ascii=False))
    try:
        raw = await _await_billed_ai(billing_request_id, "analytics_insight", billing["tier"], _call_gemini_raw("Ты — аналитический AI-коуч SnapEat. Опирайся на факты, отделяй корреляции от причинности.", [{"text": prompt}], schema, temp=0.3, timeout_sec=20.0, max_tokens=500))
        data = _extract_json_obj(raw)
        result = {"summary": str(data.get("summary") or "Пока недостаточно данных для надёжных выводов.")[:500], "observations": [str(x)[:220] for x in (data.get("observations") or [])[:4]], "next_steps": [str(x)[:220] for x in (data.get("next_steps") or [])[:3]]}
        _cache_set(cache_key, result)
        await asyncio.to_thread(_settle_weighted_ai_credits, tu["id"], billing_request_id)
    except BaseException:
        await asyncio.to_thread(_settle_weighted_ai_credits, tu["id"], billing_request_id)
        await asyncio.to_thread(refund_ai_quota, tu["id"], source, period_month)
        raise
    return {**result, "source": source}

@app.get("/api/state")
async def state(day: str = "", today: str = "", tz: int = 180, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    start_param = str(tu.get("_start_param") or "").strip()
    if start_param:
        try:
            await asyncio.to_thread(_record_startapp_attribution, int(tu["id"]), start_param)
        except Exception as exc:
            log.warning("Startapp attribution write failed: %s", _err(exc))
    u = await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    if -720 <= tz <= 840 and u.get("tz_offset") != tz:
        await arun("UPDATE users SET tz_offset=? WHERE id=?", (tz, u["id"]))
    if CHANNEL_ID and not int(u.get("channel_subscribed") or 0):
        if await _check_user_in_channel_cached(int(u["id"])):
            await arun("UPDATE users SET channel_subscribed=1 WHERE id=?", (u["id"],))
            u["channel_subscribed"] = 1
    day = norm_day(day)
    ai, day_result = await asyncio.gather(
        asyncio.to_thread(ai_status, u),
        asyncio.to_thread(day_totals, u["id"], day),
    )
    entries, total = day_result
    trial_eligible = False
    if not ai["is_pro"] and int(u.get("pro_trial_used") or 0) == 0:
        trial_state = await arun(
            "SELECT GREATEST("
            "(SELECT COUNT(*) FROM entry_batches WHERE uid=?),"
            "(SELECT COUNT(*) FROM (SELECT day,COALESCE(meal,'snack') AS meal "
            "FROM entries WHERE uid=? GROUP BY day,COALESCE(meal,'snack')) AS legacy_meals)"
            ") AS saved_meals, "
            "(SELECT COUNT(*) FROM payments WHERE uid=? AND item_id='sub_30d' AND status='succeeded') AS paid_pro",
            (u["id"], u["id"], u["id"]),
        )
        trial_row = trial_state[0] if trial_state else {}
        trial_eligible = (
            int(trial_row.get("saved_meals") or 0) >= 1
            and int(trial_row.get("paid_pro") or 0) == 0
        )
    ai["pro_trial_eligible"] = trial_eligible
    ai["pro_trial_used"] = bool(int(u.get("pro_trial_used") or 0))
    has = u["kcal"] is not None
    norm = {k: u[k] for k in ("kcal", "p", "f", "c")} if has else None
    rem = {k: norm[k] - total[k] for k in total} if has else None
    prof = (
        {
            "name": u.get("name") or tu.get("first_name") or "",
            **{
                k: u[k]
                for k in (
                    "sex",
                    "age",
                    "height",
                    "weight",
                    "start_weight",
                    "act",
                    "goal",
                    "target_weight",
                    "pace",
                    "manual",
                    "workouts_per_week",
                    "workout_type",
                    "food_pref",
                    "allergies",
                    "remind_hour",
                    "remind_on",
                    "reminders_consent",
                )
            },
        }
        if has
        else {
            "name": u.get("name") or tu.get("first_name") or "",
            "weight": u.get("weight"),
            "target_weight": u.get("target_weight"),
            "start_weight": u.get("start_weight"),
            "remind_hour": u.get("remind_hour"),
            "remind_on": u.get("remind_on"),
            "reminders_consent": u.get("reminders_consent"),
        }
    )
    today_iso = norm_day(today) if today else date.today().isoformat()
    w, recent, weight_log, favs, streak, gamification = await asyncio.gather(
        arun("SELECT ml, burned_kcal FROM water WHERE uid=? AND day=?", (u["id"], day)),
        arun(
            "SELECT name, grams, kcal, p, f, c, last_ts FROM ("
            "SELECT DISTINCT ON (name, ROUND(COALESCE(grams, 0)::numeric)) name, grams, kcal, p, f, c, ts AS last_ts "
            "FROM entries WHERE uid=? "
            "ORDER BY name, ROUND(COALESCE(grams, 0)::numeric), ts DESC"
            ") sub ORDER BY last_ts DESC LIMIT 25",
            (u["id"],),
        ),
        arun("SELECT day, weight FROM weights WHERE uid=? ORDER BY day DESC LIMIT 30", (u["id"],)),
        arun("SELECT * FROM favs WHERE uid=? ORDER BY id DESC LIMIT 40", (u["id"],)),
        asyncio.to_thread(calc_streak, u["id"], today_iso),
        asyncio.to_thread(_build_gamification, int(u["id"]), today_iso, u),
    )
    weight_log.reverse()
    ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{u['id']}" if BOT_USERNAME else ""
    return {
        "user_name": u.get("name") or tu.get("first_name") or "",
        "is_admin": int(u["id"]) in ADMIN_IDS,
        "has_profile": has,
        "profile": prof,
        "norm": norm,
        "total": total,
        "entries": entries,
        "ai": ai,
        **{k: ai[k] for k in ("free_daily_limit", "daily_limit", "used_today", "remaining_daily_today", "extra_ai_credits", "mealplan_credits", "is_pro", "pro_until")},
        "suggest": suggest(rem) if has else [],
        "water": w[0]["ml"] if w else 0,
        "burned_kcal": int((w[0].get("burned_kcal") if w else 0) or 0),
        "water_goal": water_goal(u["weight"], u.get("workouts_per_week") or 0),
        "streak": streak,
        "gamification": gamification,
        "favs": favs,
        "recent": recent,
        "weight_log": weight_log,
        "ref_link": ref_link,
        "ref_count": u.get("ref_count") or 0,
        "catalog": CATALOG_LIST,
        "yookassa_configured": _yookassa_configured(),
        "support": {"handle": SUPPORT_HANDLE, "url": SUPPORT_URL},
        "channel": {"handle": CHANNEL_HANDLE, "url": CHANNEL_URL},
        "channel_subscribed": bool(u.get("channel_subscribed")),
        "channel_prompt_shown": bool(u.get("channel_prompt_shown")),
    }


class ReminderSettingsReq(BaseModel):
    enabled: bool = False
    hour: int = Field(20, ge=8, le=23)


@app.post("/api/reminders/settings")
async def update_reminder_settings(r: ReminderSettingsReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    await arun("UPDATE users SET remind_on=?, remind_hour=?, reminders_consent=1 WHERE id=?", (1 if r.enabled else 0, r.hour, tu["id"]))
    await adb_log("INFO", "reminder_settings", f"enabled={int(r.enabled)} hour={r.hour}", tu["id"])
    return {"ok": True, "enabled": r.enabled, "hour": r.hour}


class SupportRequestCreate(BaseModel):
    category: Literal["general", "payment", "subscription", "bug"] = "general"
    message: str = Field(min_length=3, max_length=800)


@app.post("/api/channel-prompt-shown")
async def mark_channel_prompt_shown(init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    await arun("UPDATE users SET channel_prompt_shown=1 WHERE id=?", (tu["id"],))
    return {"ok": True}


@app.post("/api/support/request")
async def create_support_request(r: SupportRequestCreate, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not check_flood(tu["id"], "support"):
        raise HTTPException(429, "Слишком много обращений. Подождите немного.")
    u = await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    msg_txt = re.sub(r"\s+", " ", r.message.strip())
    if len(msg_txt) < 3:
        raise HTTPException(400, "Опишите ваш вопрос чуть подробнее")
    now_ts = int(time.time())
    open_cnt = await arun(
        "SELECT COUNT(*) AS c FROM support_requests WHERE uid=? AND status IN ('new','in_progress')", (u["id"],)
    )
    if (open_cnt[0]["c"] if open_cnt else 0) >= 5:
        raise HTTPException(429, "У вас уже есть 5 активных обращений. Дождитесь ответа администратора.")
    await arun(
        "INSERT INTO support_requests(uid, username, user_name, category, message, status, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (u["id"], u.get("username") or "", u.get("name") or "", r.category, msg_txt, "new", now_ts, now_ts),
    )
    await adb_log("INFO", "support_request", f"[{r.category}] @{u.get('username') or '-'}: {msg_txt[:100]}", u["id"])
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(
                aid,
                f"📩 <b>Новое обращение</b> от @{html.escape(u.get('username') or str(u['id']))} "
                f"(ID {u['id']}, {html.escape(r.category)}):\n{html.escape(msg_txt[:350])}",
                parse_mode="HTML",
            )
        except Exception:
            pass
    return {"ok": True}


@app.get("/api/products/search")
async def product_search(q: str = "", init_data: str = "", x_init_data: str = Header(default="")):
    """Search foods the current user has already logged; no AI request is made."""
    tu = auth(x_init_data or init_data)
    query = re.sub(r"\s+", " ", (q or "").strip())[:80]
    if len(query) < 2:
        return {"items": []}
    rows = await arun(
        """SELECT name,
                  AVG(kcal * 100.0 / NULLIF(grams, 0)) AS kcal_100,
                  AVG(p * 100.0 / NULLIF(grams, 0)) AS p_100,
                  AVG(f * 100.0 / NULLIF(grams, 0)) AS f_100,
                  AVG(c * 100.0 / NULLIF(grams, 0)) AS c_100,
                  COUNT(*) AS uses
           FROM entries
           WHERE uid=? AND grams > 0 AND name ILIKE ?
           GROUP BY name
           ORDER BY uses DESC, name ASC
           LIMIT 12""",
        (tu["id"], f"%{query}%"),
    )
    return {"items": [
        {"name": row["name"], "kcal_100": round(float(row["kcal_100"] or 0), 1),
         "p_100": round(float(row["p_100"] or 0), 1),
         "f_100": round(float(row["f_100"] or 0), 1),
         "c_100": round(float(row["c_100"] or 0), 1),
         "uses": int(row["uses"] or 0), "source": "diary_history"}
        for row in rows
    ]}


def _barcode_lookup_candidates(raw_code: str, barcode_format: str = "") -> list[str]:
    """Return canonical GTIN representations for UPC/EAN catalogue lookup."""
    code = re.sub(r"\D", "", str(raw_code or ""))
    candidates = [code]
    fmt = str(barcode_format or "").strip().lower().replace("-", "_")
    if fmt == "upc_e" and len(code) == 8 and code[0] in "01":
        ns, x1, x2, x3, x4, x5, x6, check = code
        if x6 in "012":
            upc_body = ns + x1 + x2 + x6 + "0000" + x3 + x4 + x5
        elif x6 == "3":
            upc_body = ns + x1 + x2 + x3 + "00000" + x4 + x5
        elif x6 == "4":
            upc_body = ns + x1 + x2 + x3 + x4 + "00000" + x5
        else:
            upc_body = ns + x1 + x2 + x3 + x4 + x5 + "0000" + x6
        total = sum(int(ch) * (3 if (len(upc_body) - idx) % 2 else 1)
                    for idx, ch in enumerate(upc_body))
        expected = str((10 - total % 10) % 10)
        if expected == check:
            candidates.insert(0, upc_body + check)
    if len(code) == 12:
        candidates.append("0" + code)
    elif len(code) == 14 and code.startswith("0"):
        candidates.append(code[1:])
    return list(dict.fromkeys(x for x in candidates if 8 <= len(x) <= 14))


@app.get("/api/barcode/{code}")
async def barcode_lookup(code: str, barcode_format: str = "", init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not check_flood(tu["id"], "barcode"):
        raise HTTPException(429, "Слишком частые проверки штрихкода. Подождите немного.")
    code = re.sub(r"\D", "", code or "")
    if not (8 <= len(code) <= 14):
        raise HTTPException(400, "Введите корректный штрихкод (8–14 цифр)")
    lookup_codes = _barcode_lookup_candidates(code, barcode_format)
    cache_key = f"barcode:{code}:{str(barcode_format or '').lower()}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return json.loads(json.dumps(cached))
    # Durable DB cache first; UPC-A/GTIN packaging variants may be stored
    # under their canonical EAN representation.
    try:
        for lookup_code in lookup_codes:
            stored = await arun(
                "SELECT name,brand,quantity,kcal_100,p_100,f_100,c_100,source FROM food_products WHERE barcode=?",
                (lookup_code,),
            )
            if stored:
                row = stored[0]
                cached_item = _normalize_ai_item({
                    "name": row["name"], "grams": 100, "kcal": row["kcal_100"],
                    "p": row["p_100"], "f": row["f_100"], "c": row["c_100"],
                })
                if cached_item:
                    cached_item["brand"] = row.get("brand") or ""
                    cached_item["quantity"] = row.get("quantity") or ""
                    cached_item["source"] = row.get("source") or "SnapEat"
                    result = {"item": cached_item, "source": cached_item["source"],
                              "warning": "Значения сохранены в базе SnapEat. Сверьте с упаковкой."}
                    _cache_set(cache_key, result)
                    return result
    except Exception as exc:
        log.warning("Product catalogue lookup unavailable: %s", _err(exc))

    fields = "product_name,product_name_en,brands,quantity,nutriments,nutrition_data_per"
    async def _off_get(client, endpoint: str):
        try:
            response = await client.get(endpoint, params={"fields": fields})
        except httpx.RequestError as exc:
            log.info("Barcode provider network error: %s", _err(exc))
            raise HTTPException(503, "Не удалось подключиться к базе штрихкодов. Попробуйте позже.")
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            log.info("Barcode provider returned HTTP %s", response.status_code)
            raise HTTPException(503, "База штрихкодов временно недоступна. Попробуйте позже.")
        try:
            return response.json()
        except ValueError:
            raise HTTPException(503, "База штрихкодов вернула некорректный ответ.")

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(5.0, connect=2.0),
            headers={"User-Agent": "SnapEat/1.1 (nutrition diary)"},
        ) as client:
            # Try canonical UPC/EAN forms: many UPC-A products are indexed
            # with a leading zero as EAN-13; UPC-E camera values are expanded above.
            payload = None
            matched_code = code
            for lookup_code in lookup_codes:
                candidate = await _off_get(client, f"https://world.openfoodfacts.org/api/v2/product/{lookup_code}.json")
                candidate_product = (candidate or {}).get("product") or {}
                candidate_name = str(candidate_product.get("product_name") or candidate_product.get("product_name_en") or "").strip()
                if not candidate or candidate.get("status") != 1 or not candidate_name:
                    candidate = await _off_get(client, f"https://world.openfoodfacts.org/api/v0/product/{lookup_code}.json")
                    candidate_product = (candidate or {}).get("product") or {}
                    candidate_name = str(candidate_product.get("product_name") or candidate_product.get("product_name_en") or "").strip()
                if candidate and candidate.get("status") == 1 and candidate_name:
                    payload = candidate
                    matched_code = lookup_code
                    break
    except HTTPException:
        raise
    except Exception as exc:
        log.info("Barcode lookup unavailable: %s", _err(exc))
        raise HTTPException(503, "База штрихкодов временно недоступна. Попробуйте позже.")
    product = (payload or {}).get("product") or {}
    nutr = product.get("nutriments") or {}
    name = str(product.get("product_name") or product.get("product_name_en") or "").strip()
    if not payload or payload.get("status") != 1 or not name:
        raise HTTPException(404, "Продукт не найден в базе штрихкодов. Попробуйте отсканировать упаковку ещё раз или внесите продукт вручную.")
    def nutrient(*keys):
        for key in keys:
            val = nutr.get(key)
            try:
                if val is not None and float(val) >= 0:
                    return float(val)
            except (TypeError, ValueError):
                continue
        return 0.0
    kcal = nutrient("energy-kcal_100g", "energy-kcal_value")
    if not kcal:
        kj = nutrient("energy_100g", "energy_value")
        kcal = kj / 4.184 if kj else 0.0
    item = _normalize_ai_item({
        "name": name[:100], "grams": 100, "kcal": kcal,
        "p": nutrient("proteins_100g"), "f": nutrient("fat_100g"),
        "c": nutrient("carbohydrates_100g"),
    })
    if not item or (not item["kcal"] and not any(item[k] for k in ("p", "f", "c"))):
        raise HTTPException(422, "В базе нет данных о пищевой ценности этого продукта")
    item["brand"] = str(product.get("brands") or "")[:100]
    item["quantity"] = str(product.get("quantity") or "")[:80]
    item["source"] = "Open Food Facts"
    result = {"item": item, "source": "Open Food Facts", "warning": "Значения взяты из открытой базы и могут быть неполными. Сверьте с упаковкой."}
    # Store only products with usable nutrition data. Barcode is unique so
    # concurrent lookups safely converge on one catalogue row.
    try:
        await arun(
            """INSERT INTO food_products(
                barcode,name,brand,quantity,kcal_100,p_100,f_100,c_100,source,verified,created_at,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,0,?,?)
            ON CONFLICT(barcode) DO UPDATE SET
                name=EXCLUDED.name, brand=EXCLUDED.brand, quantity=EXCLUDED.quantity,
                kcal_100=EXCLUDED.kcal_100, p_100=EXCLUDED.p_100,
                f_100=EXCLUDED.f_100, c_100=EXCLUDED.c_100,
                source=EXCLUDED.source, updated_at=EXCLUDED.updated_at""",
            (matched_code, item["name"], item.get("brand", ""), item.get("quantity", ""),
             float(item.get("kcal") or 0), float(item.get("p") or 0),
             float(item.get("f") or 0), float(item.get("c") or 0),
             "Open Food Facts", int(time.time()), int(time.time())),
        )
    except Exception as exc:
        log.warning("Product catalogue write skipped: %s", _err(exc))
    _cache_set(cache_key, result)
    return result


@app.get("/api/suggest")
async def api_suggest(
    day: str = "", mode: str = "", seed: int = 0, init_data: str = "", x_init_data: str = Header(default="")
):
    tu = auth(x_init_data or init_data)
    u = await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    if u["kcal"] is None:
        return {"items": []}
    _, t = await asyncio.to_thread(day_totals, u["id"], norm_day(day))
    return {
        "items": suggest({k: u[k] - t[k] for k in t}, mode if mode in ("protein", "quick", "light") else "", seed)
    }


@app.get("/api/week")
async def week(day: str = "", init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    end = date.fromisoformat(norm_day(day))
    start = end - timedelta(days=6)
    rows = await arun(
        "SELECT day, SUM(kcal) kcal, SUM(p) p, SUM(f) f, SUM(c) c FROM entries "
        "WHERE uid=? AND day BETWEEN ? AND ? GROUP BY day",
        (tu["id"], start.isoformat(), end.isoformat()),
    )
    by = {r["day"]: r for r in rows}
    return {
        "days": [
            {"day": (start + timedelta(days=i)).isoformat(), **{k: round((by.get((start + timedelta(days=i)).isoformat()) or {}).get(k) or 0) for k in ("kcal", "p", "f", "c")}}
            for i in range(7)
        ]
    }


class Profile(BaseModel):
    name: str | None = Field(None, max_length=60)
    sex: Literal["m", "f"]
    age: int = Field(ge=10, le=100)
    height: float = Field(ge=100, le=250)
    weight: float = Field(ge=30, le=300)
    act: float = Field(ge=1.2, le=1.9)
    goal: Literal["lose", "keep", "gain"]
    workouts_per_week: int = Field(2, ge=0, le=14)
    workout_type: Literal["mixed", "strength", "cardio"] = "mixed"
    food_pref: Literal["balanced", "high_protein", "low_sweet", "low_carb"] = "balanced"
    allergies: str = Field("", max_length=500)
    use_ai_tuning: bool = True
    target_weight: float | None = Field(None, ge=30, le=300)
    pace: float = Field(0.5, ge=0.1, le=1.0)
    manual: bool = False
    kcal: int | None = Field(None, ge=800, le=10000)
    p: int | None = Field(None, ge=0, le=600)
    f: int | None = Field(None, ge=0, le=600)
    c: int | None = Field(None, ge=0, le=1500)


@app.post("/api/profile")
async def save_profile(p: Profile, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    cur_u = await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    ai_note = ""
    if p.manual:
        if None in (p.kcal, p.p, p.f, p.c):
            raise HTTPException(400, "Укажите калории, белки, жиры и углеводы")
        n = {"kcal": p.kcal, "p": p.p, "f": p.f, "c": p.c}
    else:
        n = calc_norms(
            p.sex,
            p.age,
            p.height,
            p.weight,
            p.act,
            p.goal,
            p.pace,
            workouts_per_week=p.workouts_per_week,
            workout_type=p.workout_type,
            food_pref=p.food_pref,
        )
        if p.use_ai_tuning:
            billing_request_id = uuid.uuid4().hex
            billing = await asyncio.to_thread(_reserve_weighted_ai_credits, int(tu["id"]), billing_request_id, "profile_tuning")
            tuned = None
            if billing.get("ok"):
                try:
                    tuned = await _await_billed_ai(
                        billing_request_id, "profile_tuning", billing["tier"],
                        ask_ai_norms_adjustment(
                            {
                                "sex": p.sex,
                                "age": p.age,
                                "height": p.height,
                                "weight": p.weight,
                                "target_weight": p.target_weight,
                                "act": p.act,
                                "goal": p.goal,
                                "pace": p.pace,
                                "workouts_per_week": p.workouts_per_week,
                                "workout_type": p.workout_type,
                                "food_pref": p.food_pref,
                            },
                            n,
                        ),
                    )
                except BaseException:
                    await asyncio.to_thread(_settle_weighted_ai_credits, int(tu["id"]), billing_request_id)
                    ai_note = "Не удалось выполнить AI-корректировку; сохранены базовые расчётные нормы."
                else:
                    await asyncio.to_thread(_settle_weighted_ai_credits, int(tu["id"]), billing_request_id)
            else:
                ai_note = "AI-корректировка требует 1 кредит; сохранены базовые расчётные нормы."
            if tuned:
                ai_note = tuned.get("note") or ""
                n = {"kcal": tuned["kcal"], "p": tuned["p"], "f": tuned["f"], "c": tuned["c"]}

    start_w = (cur_u.get("start_weight") or p.weight) if p.target_weight else cur_u.get("start_weight")
    clean_name = _sanitize_name(p.name or "", cur_u.get("name") or tu.get("first_name") or "")
    await arun(
        "UPDATE users SET name=?,sex=?,age=?,height=?,weight=?,start_weight=?,act=?,goal=?,"
        "workouts_per_week=?,workout_type=?,food_pref=?,allergies=?,target_weight=?,pace=?,manual=?,"
        "kcal=?,p=?,f=?,c=? WHERE id=?",
        (
            clean_name,
            p.sex,
            p.age,
            p.height,
            p.weight,
            start_w,
            p.act,
            p.goal,
            p.workouts_per_week,
            p.workout_type,
            p.food_pref,
            p.allergies.strip(),
            p.target_weight,
            p.pace,
            int(p.manual),
            n["kcal"],
            n["p"],
            n["f"],
            n["c"],
            tu["id"],
        ),
    )
    await arun(
        "INSERT INTO weights(uid,day,weight) VALUES(?,?,?) ON CONFLICT(uid,day) DO UPDATE SET weight=EXCLUDED.weight",
        (tu["id"], date.today().isoformat(), p.weight),
    )
    _invalidate_gamification_cache(int(tu["id"]))
    return {"norm": n, "ai_note": ai_note, "name": clean_name}


class WeightLogReq(BaseModel):
    day: str = ""
    weight: float = Field(ge=30, le=300)


@app.post("/api/weight")
async def log_weight(r: WeightLogReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    u = await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    d = norm_day(r.day)
    await arun(
        "INSERT INTO weights(uid,day,weight) VALUES(?,?,?) ON CONFLICT(uid,day) DO UPDATE SET weight=EXCLUDED.weight",
        (tu["id"], d, r.weight),
    )
    if u.get("target_weight") and not u.get("start_weight"):
        await arun("UPDATE users SET weight=?, start_weight=?, last_seen=? WHERE id=?", (r.weight, r.weight, int(time.time()), tu["id"]))
    else:
        await arun("UPDATE users SET weight=?, last_seen=? WHERE id=?", (r.weight, int(time.time()), tu["id"]))
    _invalidate_gamification_cache(int(tu["id"]))
    return {"ok": True, "weight": r.weight}


class AddReq(BaseModel):
    day: str
    items: list[Item] = Field(min_length=1, max_length=25)
    src: Literal["manual", "text", "photo", "suggest", "fav", "copy", "mealplan", "barcode"] = "manual"
    meal: Literal["breakfast", "lunch", "dinner", "snack"] = "snack"
    request_id: str = Field("", max_length=64)


async def _record_food_batch_events(uid: int, request_id: str, source: str, is_first: bool, is_second: bool) -> None:
    """Record one successful diary batch and its one-time activation milestones."""
    try:
        await asyncio.to_thread(_record_server_conversion, uid, "food_log_saved", "", source,
                                f"food_log_saved:{uid}:{request_id}")
        if is_first:
            await asyncio.to_thread(_record_server_conversion, uid, "first_food_log", "", source,
                                    f"first_food_log:{uid}")
            await asyncio.to_thread(_record_server_conversion, uid, "first_meal_success", "", source,
                                    f"first_meal_success:{uid}")
        if is_second:
            await asyncio.to_thread(_record_server_conversion, uid, "second_food_log", "", source,
                                    f"second_food_log:{uid}")
    except Exception as analytics_exc:
        log.warning("Food-log analytics write failed: %s", _err(analytics_exc))


@app.post("/api/entry")
async def add_entry(r: AddReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    day = norm_day(r.day)
    uid = int(tu["id"])
    request_id = (r.request_id or "").strip()
    if request_id and len(request_id) < 16:
        raise HTTPException(400, "Некорректный идентификатор сохранения еды")
    if not request_id:
        request_id = uuid.uuid4().hex
    now_ms = int(time.time() * 1000)
    def _insert_batch(conn):
        with conn.cursor() as cur:
            # Serialize writes per user so the first-food-log event is emitted once.
            cur.execute(_pg_sql("SELECT id FROM users WHERE id=? FOR UPDATE"), (uid,))
            cur.execute(_pg_sql("SELECT 1 FROM entries WHERE uid=? LIMIT 1"), (uid,))
            is_first_food_log = cur.fetchone() is None
            cur.execute(_pg_sql("SELECT COUNT(*) AS c FROM entry_batches WHERE uid=?"), (uid,))
            previous_food_logs = int((cur.fetchone() or {}).get("c") or 0)
            is_second_food_log = previous_food_logs == 1
            cur.execute(
                _pg_sql(
                    "INSERT INTO entry_batches(uid,request_id,created_at) VALUES(?,?,?) "
                    "ON CONFLICT(uid,request_id) DO NOTHING"
                ),
                (uid, request_id, int(time.time())),
            )
            if cur.rowcount == 0:
                return False, False, False
            cur.executemany(
                _pg_sql(
                    "INSERT INTO entries(uid,day,name,grams,kcal,p,f,c,src,ts,meal) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)"
                ),
                [
                    (uid, day, it.name, it.grams, it.kcal, it.p, it.f, it.c, r.src, now_ms + i, r.meal)
                    for i, it in enumerate(r.items)
                ],
            )
            cur.execute(_pg_sql("UPDATE users SET last_seen=? WHERE id=?"), (int(time.time()), uid))
            return True, is_first_food_log, is_second_food_log
    inserted, is_first_food_log, is_second_food_log = await asyncio.to_thread(_run_in_conn, _insert_batch)
    if inserted:
        await _record_food_batch_events(uid, request_id, r.src, is_first_food_log, is_second_food_log)
    _invalidate_gamification_cache(uid)
    return {"ok": True, "duplicate": not inserted}


class CopyMealReq(BaseModel):
    from_day: str
    to_day: str
    meal: Literal["breakfast", "lunch", "dinner", "snack"]
    request_id: str = Field("", max_length=64)


@app.post("/api/copy-meal")
async def copy_meal(r: CopyMealReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    u = await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    is_pro = bool(ai_status(u)["is_pro"])
    fd, td = norm_day(r.from_day), norm_day(r.to_day)
    uid = int(tu["id"])
    request_id = (r.request_id or "").strip() or uuid.uuid4().hex
    if len(request_id) < 16:
        raise HTTPException(400, "Некорректный идентификатор копирования еды")
    today_key = _today_moscow_str()
    now_ms = int(time.time() * 1000)

    def _copy_meal_transaction(conn):
        with conn.cursor() as cur:
            cur.execute(_pg_sql("SELECT free_meal_copy_day FROM users WHERE id=? FOR UPDATE"), (uid,))
            user_row = cur.fetchone()
            if not user_row:
                return "missing_user", 0, False, False
            cur.execute(_pg_sql("SELECT 1 FROM entry_batches WHERE uid=? AND request_id=?"), (uid, request_id))
            if cur.fetchone():
                return "duplicate", 0, False, False
            if not is_pro and str(user_row.get("free_meal_copy_day") or "") == today_key:
                return "daily_limit", 0, False, False
            cur.execute(
                _pg_sql("SELECT name,grams,kcal,p,f,c FROM entries WHERE uid=? AND day=? AND meal=? ORDER BY ts"),
                (uid, fd, r.meal),
            )
            rows = cur.fetchall()
            if not rows:
                return "no_items", 0, False, False
            cur.execute(_pg_sql("SELECT 1 FROM entries WHERE uid=? LIMIT 1"), (uid,))
            is_first_food_log = cur.fetchone() is None
            cur.execute(_pg_sql("SELECT COUNT(*) AS c FROM entry_batches WHERE uid=?"), (uid,))
            is_second_food_log = int((cur.fetchone() or {}).get("c") or 0) == 1
            cur.execute(
                _pg_sql("INSERT INTO entry_batches(uid,request_id,created_at) VALUES(?,?,?) ON CONFLICT(uid,request_id) DO NOTHING"),
                (uid, request_id, int(time.time())),
            )
            if cur.rowcount == 0:
                return "duplicate", 0, False, False
            cur.executemany(
                _pg_sql("INSERT INTO entries(uid,day,name,grams,kcal,p,f,c,src,ts,meal) VALUES(?,?,?,?,?,?,?,?,?,?,?)"),
                [(uid, td, e["name"], e["grams"], e["kcal"], e["p"], e["f"], e["c"], "copy", now_ms + i, r.meal)
                 for i, e in enumerate(rows)],
            )
            if not is_pro:
                cur.execute(_pg_sql("UPDATE users SET free_meal_copy_day=? WHERE id=?"), (today_key, uid))
            return "ok", len(rows), is_first_food_log, is_second_food_log

    status, count, is_first_food_log, is_second_food_log = await asyncio.to_thread(_run_in_conn, _copy_meal_transaction)
    if status == "daily_limit":
        raise HTTPException(403, "Бесплатный повтор уже использован сегодня. В SnapEat Pro повторяйте приёмы пищи без ограничений.")
    if status == "no_items":
        raise HTTPException(404, "В выбранном приёме пищи ничего нет")
    if status == "missing_user":
        raise HTTPException(404, "Не удалось найти пользователя")
    if status == "ok":
        await _record_food_batch_events(uid, request_id, "copy", is_first_food_log, is_second_food_log)
        _invalidate_gamification_cache(uid)
    return {"ok": True, "count": count, "duplicate": status == "duplicate", "free_daily": not is_pro}


class EditReq(BaseModel):
    grams: float = Field(gt=0, le=5000)


@app.patch("/api/entry/{eid}")
async def edit_entry(eid: int, r: EditReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    rows = await arun("SELECT * FROM entries WHERE id=? AND uid=?", (eid, tu["id"]))
    if not rows:
        raise HTTPException(404, "Запись не найдена")
    e = rows[0]
    scaled = scale_item_by_grams(e, r.grams)
    new_kcal, new_p, new_f, new_c = scaled["kcal"], scaled["p"], scaled["f"], scaled["c"]
    await arun(
        "UPDATE entries SET grams=?,kcal=?,p=?,f=?,c=? WHERE id=? AND uid=?",
        (round(r.grams, 1), new_kcal, new_p, new_f, new_c, eid, tu["id"]),
    )
    _invalidate_gamification_cache(int(tu["id"]))
    return {"ok": True}


@app.delete("/api/entry/{eid}")
async def del_entry(eid: int, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    await arun("DELETE FROM entries WHERE id=? AND uid=?", (eid, tu["id"]))
    _invalidate_gamification_cache(int(tu["id"]))
    return {"ok": True}


class WaterReq(BaseModel):
    day: str
    ml: int = Field(ge=-2000, le=2000)


@app.post("/api/water")
async def add_water(r: WaterReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    day = norm_day(r.day)
    cur = await arun("SELECT ml FROM water WHERE uid=? AND day=?", (tu["id"], day))
    new_ml = max(0, min(10000, (cur[0]["ml"] if cur else 0) + r.ml))
    await arun(
        "INSERT INTO water(uid,day,ml) VALUES(?,?,?) ON CONFLICT(uid,day) DO UPDATE SET ml=EXCLUDED.ml",
        (tu["id"], day, new_ml),
    )
    _invalidate_gamification_cache(int(tu["id"]))
    return {"water": new_ml}


class BurnedReq(BaseModel):
    day: str
    kcal: int = Field(ge=0, le=20000)


@app.post("/api/burned")
async def set_burned_kcal(r: BurnedReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    day = norm_day(r.day)
    val = max(0, min(20000, int(r.kcal)))
    await arun(
        "INSERT INTO water(uid,day,ml,burned_kcal) VALUES(?,?,0,?) ON CONFLICT(uid,day) DO UPDATE SET burned_kcal=EXCLUDED.burned_kcal",
        (tu["id"], day, val),
    )
    return {"burned_kcal": val}


@app.post("/api/fav")
async def add_fav(it: Item, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    existing = await arun(
        "SELECT id FROM favs WHERE uid=? AND name=? AND ROUND(COALESCE(grams,0)::numeric)=ROUND(?::numeric)",
        (tu["id"], it.name, it.grams),
    )
    if not existing:
        await arun(
            "INSERT INTO favs(uid,name,grams,kcal,p,f,c) VALUES(?,?,?,?,?,?,?)",
            (tu["id"], it.name, it.grams, it.kcal, it.p, it.f, it.c),
        )
    return {"ok": True}


@app.delete("/api/fav/{fid}")
async def del_fav(fid: int, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    await arun("DELETE FROM favs WHERE id=? AND uid=?", (fid, tu["id"]))
    return {"ok": True}


class AIReq(BaseModel):
    text: str = Field("", max_length=1000)
    image: str = Field("", max_length=4_500_000)
    label_mode: bool = False
    request_id: str = Field("", max_length=64)


def _claim_ai_request_with_quota(
    uid: int, request_id: str, daily_limit: int, pro_limit: int, monthly_cap: int,
    lease_seconds: int = 600, payload_hash: str = "",
) -> tuple[str, dict | None, str, str]:
    """Atomically claim an AI idempotency key and deduplicate identical concurrent payloads."""
    now_ts = int(time.time())
    cur_month = _current_month_str()
    today_str = _today_moscow_str()

    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                _pg_sql(
                    "INSERT INTO ai_requests(uid,request_id,status,created_at,updated_at,lease_until,attempts,payload_hash) "
                    "VALUES(?,?,'processing',?,?,?,1,?) ON CONFLICT(uid,request_id) DO NOTHING"
                ),
                (int(uid), request_id, now_ts, now_ts, now_ts + lease_seconds, str(payload_hash or "")[:128]),
            )
            created = cur.rowcount == 1
            if created and payload_hash:
                # Serialize identical payload claims across workers before reserving credits.
                dedupe_lock_key = f"snapeat-ai:{int(uid)}:{str(payload_hash)[:128]}"
                cur.execute(_pg_sql("SELECT pg_advisory_xact_lock(hashtextextended(?,0))"), (dedupe_lock_key,))
                cur.execute(
                    _pg_sql(
                        "SELECT request_id,status,response_json,lease_until FROM ai_requests "
                        "WHERE uid=? AND payload_hash=? AND created_at>=? AND request_id<>? "
                        "ORDER BY created_at DESC LIMIT 1 FOR UPDATE"
                    ),
                    (int(uid), str(payload_hash)[:128], now_ts - 12, request_id),
                )
                duplicate = cur.fetchone()
                if duplicate and duplicate.get("status") == "completed" and duplicate.get("response_json"):
                    cur.execute(_pg_sql("DELETE FROM ai_requests WHERE uid=? AND request_id=?"), (int(uid), request_id))
                    try:
                        return "completed", json.loads(duplicate["response_json"]), "", ""
                    except Exception:
                        return "failed", None, "", ""
                if duplicate and duplicate.get("status") == "processing":
                    cur.execute(_pg_sql("DELETE FROM ai_requests WHERE uid=? AND request_id=?"), (int(uid), request_id))
                    if int(duplicate.get("lease_until") or 0) > now_ts:
                        return "processing", None, "", ""
                    return "failed", None, "", ""

            if not created:
                cur.execute(
                    _pg_sql(
                        "SELECT status,response_json,quota_source,quota_period,lease_until "
                        "FROM ai_requests WHERE uid=? AND request_id=? FOR UPDATE"
                    ),
                    (int(uid), request_id),
                )
                request_row = cur.fetchone()
                if not request_row:
                    return "retry", None, "", ""
                if request_row["status"] == "completed" and request_row.get("response_json"):
                    try:
                        return "completed", json.loads(request_row["response_json"]), "", ""
                    except Exception:
                        pass
                # An idempotency key may never start a second provider call.
                # A stale lease is ambiguous (the first worker may have reached
                # the provider before dying), so require a fresh client request ID.
                if request_row["status"] == "failed":
                    return "failed", None, "", ""
                if int(request_row.get("lease_until") or 0) > now_ts:
                    return "processing", None, "", ""
                cur.execute(
                    _pg_sql(
                        "UPDATE ai_requests SET status='failed',lease_until=0,updated_at=? "
                        "WHERE uid=? AND request_id=?"
                    ),
                    (now_ts, int(uid), request_id),
                )
                return "failed", None, "", ""
                existing_source = str(request_row.get("quota_source") or "")
                existing_period = str(request_row.get("quota_period") or "")
                if existing_source:
                    return "claimed", None, existing_source, existing_period

            cur.execute(
                _pg_sql(
                    "SELECT pro_until,trial_month,trial_used,ai_day,ai_n,pro_month,pro_month_used,"
                    "extra_ai_credits,is_blocked,free_ai_limit_override,pro_ai_limit_override "
                    "FROM users WHERE id=? FOR UPDATE"
                ),
                (int(uid),),
            )
            user_row = cur.fetchone()
            if not user_row or int(user_row.get("is_blocked") or 0) == 1:
                cur.execute(_pg_sql("DELETE FROM ai_requests WHERE uid=? AND request_id=?"), (int(uid), request_id))
                return "no_quota", None, "", ""

            # Request idempotency/lease is retained, but the weighted credit
            # ledger is now the only source of entitlement and spend limits.
            source = "weighted"
            period = ""
            cur.execute(
                _pg_sql(
                    "UPDATE ai_requests SET quota_source=?,quota_period=?,updated_at=?,lease_until=? "
                    "WHERE uid=? AND request_id=?"
                ),
                (source, period, now_ts, now_ts + lease_seconds, uid, request_id),
            )
            return "claimed", None, source, period

    return _run_in_conn(_op)


def _finish_ai_request(uid: int, request_id: str, response: dict) -> None:
    now_ts = int(time.time())
    payload = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
    updated = run_rc(
        "UPDATE ai_requests SET status='completed',response_json=?,lease_until=0,updated_at=? "
        "WHERE uid=? AND request_id=? AND status='processing'",
        (payload, now_ts, int(uid), request_id),
    )
    if updated != 1:
        raise RuntimeError("AI request completion could not be committed")


def _fail_ai_request_and_refund(uid: int, request_id: str, terminal: bool = False) -> None:
    now_ts = int(time.time())
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                _pg_sql(
                    "SELECT quota_source,quota_period FROM ai_requests "
                    "WHERE uid=? AND request_id=? AND status='processing' FOR UPDATE"
                ),
                (int(uid), request_id),
            )
            row = cur.fetchone()
            if not row:
                return
            source = str(row.get("quota_source") or "")
            parts = str(row.get("quota_period") or "").split("|", 1)
            month_key = parts[0] if parts else ""
            consumed_day = parts[1] if len(parts) > 1 else ""
            if source in ("pro", "trial"):
                if consumed_day:
                    cur.execute(
                        _pg_sql("UPDATE users SET ai_n=GREATEST(COALESCE(ai_n,0)-1,0) WHERE id=? AND ai_day=?"),
                        (uid, consumed_day),
                    )
                if month_key:
                    col = "pro_month_used" if source == "pro" else "trial_used"
                    month_col = "pro_month" if source == "pro" else "trial_month"
                    cur.execute(
                        _pg_sql(f"UPDATE users SET {col}=GREATEST(COALESCE({col},0)-1,0) WHERE id=? AND {month_col}=?"),
                        (uid, month_key),
                    )
            elif source == "extra":
                cur.execute(
                    _pg_sql("UPDATE users SET extra_ai_credits=COALESCE(extra_ai_credits,0)+1 WHERE id=?"),
                    (uid,),
                )
            if terminal:
                cur.execute(
                    _pg_sql("UPDATE ai_requests SET status='failed',response_json=NULL,lease_until=0,updated_at=? "
                            "WHERE uid=? AND request_id=?"),
                    (now_ts, uid, request_id),
                )
            else:
                cur.execute(_pg_sql("DELETE FROM ai_requests WHERE uid=? AND request_id=?"), (uid, request_id))
    _run_in_conn(_op)


@app.post("/api/ai")
async def ai_analyze(r: AIReq, init_data: str = "", x_init_data: str = Header(default="")):
    pipeline_started = time.monotonic()
    auth_started = time.monotonic()
    # get_user() below loads the same user row and checks the blocked flag,
    # avoiding the duplicate SELECT currently performed by auth() for this route.
    skip_block_token = _skip_auth_block_check.set(True)
    try:
        tu = auth(x_init_data or init_data)
    finally:
        _skip_auth_block_check.reset(skip_block_token)
    log.info("AI timing stage=auth_verify elapsed_ms=%s", int((time.monotonic() - auth_started) * 1000))
    user_started = time.monotonic()
    u = await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    if int(u.get("is_blocked") or 0) == 1:
        raise HTTPException(403, "Доступ к SnapEat временно ограничен. Обратитесь в поддержку.")
    log.info("AI timing stage=user_load elapsed_ms=%s", int((time.monotonic() - user_started) * 1000))
    log.info("AI timing stage=auth_user elapsed_ms=%s", int((time.monotonic() - pipeline_started) * 1000))
    if not check_flood(tu["id"], "ai"):
        raise HTTPException(429, "Слишком частые запросы. Подождите пару секунд.")
    if not r.text.strip() and not r.image:
        raise HTTPException(400, "Опишите еду или приложите фото")
    prepared_img = split_image(r.image) if r.image else None
    cached_items = _cache_get(_food_ai_cache_key(r.text, prepared_img, r.label_mode))
    if cached_items is not None:
        return {"items": [dict(x) for x in cached_items], "source": "cache", "ai": ai_status(u)}

    request_id = (r.request_id or "").strip()
    if request_id and len(request_id) < 16:
        raise HTTPException(400, "Некорректный идентификатор AI-запроса")
    # Compatibility with already-open Mini App sessions running an older frontend.
    if not request_id:
        request_id = uuid.uuid4().hex
    claim_started = time.monotonic()
    claim, cached_response, source, period_month = await asyncio.to_thread(
        _claim_ai_request_with_quota,
        u["id"],
        request_id,
        _get_admin_int_setting("free_monthly_limit", FREE_MONTHLY_LIMIT),
        _get_admin_int_setting("pro_daily_limit", PRO_LIMIT),
        _get_admin_int_setting("pro_monthly_cap", PRO_MONTHLY_REQUEST_CAP),
        payload_hash=cache_key,
    )
    log.info("AI timing stage=request_claim elapsed_ms=%s", int((time.monotonic() - claim_started) * 1000))
    if claim == "completed" and cached_response is not None:
        return cached_response
    if claim == "processing":
        raise HTTPException(409, "Этот запрос уже обрабатывается. Подождите несколько секунд.")
    if claim == "failed":
        raise HTTPException(409, "Предыдущая попытка завершилась с ошибкой. Запустите новый запрос.")
    if claim == "no_quota":
        raise HTTPException(
            402,
            f"Пробный лимит ({FREE_MONTHLY_LIMIT} запросов в месяц) закончился. Оформите пакет или подписку либо напишите {SUPPORT_HANDLE}.",
        )
    if claim != "claimed" or not source:
        raise HTTPException(503, "Не удалось безопасно зарезервировать AI-запрос. Повторите попытку.")
    feature = food_feature(r.text, r.image, r.label_mode)
    reserve_started = time.monotonic()
    billing = await asyncio.to_thread(_reserve_weighted_ai_credits, int(u["id"]), request_id, feature)
    log.info("AI timing stage=credit_reservation elapsed_ms=%s", int((time.monotonic() - reserve_started) * 1000))
    if not billing.get("ok"):
        await asyncio.to_thread(_fail_ai_request_and_refund, u["id"], request_id, True)
        raise HTTPException(_weighted_billing_status(billing), _weighted_billing_message(billing, "Лимит AI-кредитов исчерпан или достигнут дневной бюджет. Продолжайте вести дневник вручную или оформите PRO."))
    log.info("AI timing stage=quota_reserved elapsed_ms=%s", int((time.monotonic() - pipeline_started) * 1000))
    provider_started = time.monotonic()
    try:
        items = await _await_billed_ai(request_id, feature, billing["tier"], ask_ai(r.text, r.image, label_mode=r.label_mode))
        log.info("AI timing stage=provider_total elapsed_ms=%s", int((time.monotonic() - provider_started) * 1000))
    except BaseException:
        await asyncio.to_thread(_settle_weighted_ai_credits, u["id"], request_id)
        await asyncio.to_thread(_fail_ai_request_and_refund, u["id"], request_id)
        raise
    await asyncio.to_thread(_settle_weighted_ai_credits, u["id"], request_id)
    try:
        if not items:
            await asyncio.to_thread(_fail_ai_request_and_refund, u["id"], request_id, True)
            updated_u = await asyncio.to_thread(get_user, u["id"])
            return {"items": items, "source": source, "ai": ai_status(updated_u)}
        updated_u = await asyncio.to_thread(get_user, u["id"])
        response = {"items": items, "source": source, "ai": ai_status(updated_u)}
        await asyncio.to_thread(_finish_ai_request, u["id"], request_id, response)
        log.info("AI timing stage=total elapsed_ms=%s", int((time.monotonic() - pipeline_started) * 1000))
        return response
    except BaseException:
        # Keep the reservation and processing lease if completion cannot be persisted.
        # A retry after lease expiry reuses the same quota reservation instead of charging twice.
        raise


class CoachReq(BaseModel):
    day: str = Field("", max_length=10)


@app.post("/api/ai/coach")
async def ai_coach(r: CoachReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not check_flood(tu["id"], "coach"):
        raise HTTPException(429, "Слишком частые запросы. Подождите пару секунд.")
    u = await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    if u.get("kcal") is None:
        raise HTTPException(400, "Сначала заполните профиль и рассчитайте КБЖУ")
    day = norm_day(r.day)
    _, totals = await asyncio.to_thread(day_totals, u["id"], day)
    targets = {k: round(float(u.get(k) or 0), 1) for k in ("kcal", "p", "f", "c")}
    remaining = {k: round(targets[k] - float(totals.get(k) or 0), 1) for k in targets}
    context = {"date": day, "targets": targets, "consumed": totals, "remaining": remaining,
               "goal": u.get("goal") or "keep", "food_pref": u.get("food_pref") or "balanced"}
    cache_key = "coach:" + hashlib.sha256(
        json.dumps({"uid": tu["id"], **context}, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()[:28]
    cached = _cache_get(cache_key)
    if cached is not None:
        updated_u = await asyncio.to_thread(get_user, u["id"])
        return {**cached, "source": "cache", "ai": ai_status(updated_u)}
    source, period_month = "weighted", ""
    billing_request_id = uuid.uuid4().hex
    billing = await asyncio.to_thread(_reserve_weighted_ai_credits, int(u["id"]), billing_request_id, "coach")
    if not billing.get("ok"):
        await asyncio.to_thread(refund_ai_quota, u["id"], source, period_month)
        raise HTTPException(_weighted_billing_status(billing), _weighted_billing_message(billing, "Лимит AI-кредитов исчерпан. Оформите PRO или продолжайте вести дневник вручную."))
    schema = {"type": "OBJECT", "required": ["title", "message", "action", "cta"], "properties": {
        "title": {"type": "STRING"}, "message": {"type": "STRING"},
        "action": {"type": "STRING"}, "cta": {"type": "STRING"}}}
    prompt = (
        "Дай одну короткую, доброжелательную и практичную рекомендацию для дневника питания. "
        "Учитывай только предоставленные данные КБЖУ и цель пользователя. Не ставь диагнозы, "
        "не обещай медицинских результатов, не стыди пользователя, не советуй голодать, пропускать еду "
        "или резко ограничивать калории. Если дневник пустой — предложи записать первый приём пищи. "
        "Верни JSON: title (до 55 символов), message (до 220 символов), action и cta (до 30 символов). "
        "action строго одно из: meal, water. На русском языке. Данные: "
        + json.dumps(context, ensure_ascii=False)
    )
    try:
        raw = await _await_billed_ai(billing_request_id, "coach", billing["tier"], _call_gemini_raw(
            "Ты — бережный AI-коуч по пищевым привычкам SnapEat. Давай только безопасные, реалистичные рекомендации.",
            [{"text": prompt}], schema, temp=0.35, timeout_sec=18.0, max_tokens=260,
        ))
        data = _extract_json_obj(raw)
        action = str(data.get("action") or "meal").strip().lower()
        if action not in ("meal", "water"):
            action = "meal"
        result = {
            "title": str(data.get("title") or "Твой следующий шаг").strip()[:55],
            "message": str(data.get("message") or "Продолжай вести дневник в комфортном темпе.").strip()[:220],
            "action": action,
            "cta": str(data.get("cta") or ("Добавить еду" if action == "meal" else "+250 мл воды")).strip()[:30],
        }
        _cache_set(cache_key, result)
        await asyncio.to_thread(_settle_weighted_ai_credits, u["id"], billing_request_id)
    except BaseException:
        await asyncio.to_thread(_settle_weighted_ai_credits, u["id"], billing_request_id)
        await asyncio.to_thread(refund_ai_quota, u["id"], source, period_month)
        raise
    updated_u = await asyncio.to_thread(get_user, u["id"])
    return {**result, "source": source, "ai": ai_status(updated_u)}



def _create_meal_plan_draft(uid: int, plan_type: str, data: dict, preferences: str = "") -> str:
    plan_id = uuid.uuid4().hex
    values = (plan_id, int(uid), plan_type, json.dumps(data, ensure_ascii=False, separators=(",", ":")),
              str(preferences or "")[:700], int(time.time()))
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(_pg_sql("SELECT id FROM users WHERE id=? FOR UPDATE"), (uid,))
            if not cur.fetchone():
                raise HTTPException(404, "Пользователь не найден")
            # Keep one editable draft per user; the active plan is never touched here.
            cur.execute(_pg_sql("DELETE FROM meal_plan_options WHERE uid=? AND plan_id IN (SELECT id FROM meal_plans WHERE uid=? AND status='draft')"), (uid, uid))
            cur.execute(_pg_sql("DELETE FROM meal_plans WHERE uid=? AND status='draft'"), (uid,))
            cur.execute(_pg_sql("INSERT INTO meal_plans(id,uid,plan_type,status,plan_json,preferences,created_at,confirmed_at) VALUES(?,?,?,'draft',?,?,?,0)"), values)
    _run_in_conn(_op)
    return plan_id


def _meal_plan_exclusion_terms(raw: str) -> list[str]:
    terms = []
    for part in re.split(r"[,;\n]+", str(raw or "").lower()):
        clean = re.sub(r"^(?:у меня\s+)?(?:аллергия(?:\s+на)?|непереносимость(?:\s+на)?|не ем|не употребляю|исключить|без)\s*", "", part.strip())
        for item in re.split(r"\s+и\s+", clean):
            item = re.sub(r"\s+", " ", item).strip(" .:")
            if len(item) >= 3:
                terms.append(item)
                # Add a conservative stem so common Russian inflections still match
                # catalog names (e.g. "молока" -> "молок", "орехи" -> "орех").
                for suffix in ("ами", "ями", "ого", "его", "ыми", "ими", "ов", "ев", "ы", "и", "а", "я", "у", "ю", "е", "о"):
                    if item.endswith(suffix) and len(item) - len(suffix) >= 4:
                        terms.append(item[:-len(suffix)])
                        break
    return list(dict.fromkeys(terms))


def _activate_meal_plan(uid: int, plan_id: str, restore: bool = False) -> dict:
    now_ts = int(time.time())
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(_pg_sql("SELECT id FROM users WHERE id=? FOR UPDATE"), (uid,))
            if not cur.fetchone():
                raise HTTPException(404, "Пользователь не найден")
            cur.execute(_pg_sql("SELECT id,plan_type,status,plan_json FROM meal_plans WHERE id=? AND uid=? FOR UPDATE"), (plan_id, uid))
            row = cur.fetchone()
            if not row:
                raise HTTPException(404, "Рацион не найден")
            allowed = ("archived", "current") if restore else ("draft", "current")
            if row["status"] not in allowed:
                raise HTTPException(409, "Этот рацион нельзя подтвердить в текущем состоянии")
            if row["status"] == "current":
                return dict(row)
            if restore:
                cur.execute(_pg_sql("DELETE FROM meal_plan_options WHERE uid=? AND plan_id IN (SELECT id FROM meal_plans WHERE uid=? AND status='draft')"), (uid, uid))
                cur.execute(_pg_sql("DELETE FROM meal_plans WHERE uid=? AND status='draft'"), (uid,))
            cur.execute(_pg_sql("DELETE FROM meal_plan_options WHERE uid=? AND plan_id=?"), (uid, plan_id))
            cur.execute(_pg_sql("UPDATE meal_plans SET status='archived' WHERE uid=? AND status='current'"), (uid,))
            cur.execute(_pg_sql("UPDATE meal_plans SET status='current',confirmed_at=? WHERE id=? AND uid=?"), (now_ts, plan_id, uid))
            cur.execute(_pg_sql("SELECT id,plan_type,status,plan_json FROM meal_plans WHERE id=? AND uid=?"), (plan_id, uid))
            return dict(cur.fetchone())
    return _run_in_conn(_op)


def _recalculate_meal_plan(data: dict, plan_type: str) -> dict:
    out = json.loads(json.dumps(data, ensure_ascii=False))
    if plan_type == "daily":
        meals = out.get("meals") or []
        out["totals"] = {k: round(sum(float(i.get(k) or 0) for m in meals for i in (m.get("items") or [])), 1) for k in ("kcal", "p", "f", "c")}
        target = out.get("target") or {}
        out["deviation_pct"] = {k: round((out["totals"][k] - float(target.get(k) or 0)) / max(float(target.get(k) or 1), 1) * 100, 1) for k in ("kcal", "p", "f", "c")}
        out["needs_review"] = any(abs(v) > 15 for v in out["deviation_pct"].values())
        grocery = {}
        for meal in meals:
            for item in meal.get("items") or []:
                name = str(item.get("name") or "Продукт")
                grocery[name] = round(grocery.get(name, 0) + float(item.get("grams") or 0), 1)
        out["grocery"] = [{"name": k, "grams": v} for k, v in sorted(grocery.items())]
    else:
        grocery = {}
        for day in out.get("days") or []:
            meals = day.get("meals") or []
            day["totals"] = {k: round(sum(float(i.get(k) or 0) for m in meals for i in (m.get("items") or [])), 1) for k in ("kcal", "p", "f", "c")}
            target = out.get("target") or {}
            if target:
                day["deviation_pct"] = {k: round((day["totals"][k] - float(target.get(k) or 0)) / max(float(target.get(k) or 1), 1) * 100, 1) for k in ("kcal", "p", "f", "c")}
                day["kcal_deviation_pct"] = day["deviation_pct"]["kcal"]
                day["needs_review"] = any(abs(v) > 15 for v in day["deviation_pct"].values())
            for meal in meals:
                for item in meal.get("items") or []:
                    name = str(item.get("name") or "Продукт")
                    grocery[name] = round(grocery.get(name, 0) + float(item.get("grams") or 0), 1)
        out["grocery"] = [{"name": k, "grams": v} for k, v in sorted(grocery.items())]
    return out


def _replace_meal_plan_draft(uid: int, plan_id: str, day_index: int, meal_index: int, option_index: int) -> dict:
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(_pg_sql("SELECT plan_type,status,plan_json FROM meal_plans WHERE id=? AND uid=? FOR UPDATE"), (plan_id, uid))
            row = cur.fetchone()
            if not row or row["status"] != "draft":
                raise HTTPException(409, "Черновик уже подтверждён или больше недоступен")
            cur.execute(_pg_sql("""SELECT options_json,created_at FROM meal_plan_options
                WHERE uid=? AND plan_id=? AND kind='meal' AND day_index=? AND meal_index=? AND item_index=0 FOR UPDATE"""),
                (uid, plan_id, day_index, meal_index))
            saved = cur.fetchone()
            if not saved or int(time.time()) - int(saved["created_at"] or 0) > 1200:
                raise HTTPException(410, "Варианты устарели. Запросите замену ещё раз.")
            options = json.loads(saved["options_json"] or "[]")
            if option_index >= len(options):
                raise HTTPException(400, "Такого варианта больше нет")
            replacement = options[option_index]
            data = json.loads(row["plan_json"])
            data.pop("prep", None)
            days = [{"day": "Сегодня", "meals": data.get("meals") or []}] if row["plan_type"] == "daily" else (data.get("days") or [])
            if day_index >= len(days) or meal_index >= len(days[day_index].get("meals") or []):
                raise HTTPException(404, "Приём пищи не найден")
            old_meal = days[day_index]["meals"][meal_index]
            days[day_index]["meals"][meal_index] = {
                "meal": old_meal.get("meal", "snack"),
                "title": str(replacement.get("title") or "Новое блюдо")[:60],
                "items": replacement["items"],
            }
            if row["plan_type"] == "daily":
                data["meals"] = days[0]["meals"]
            data = _recalculate_meal_plan(data, row["plan_type"])
            cur.execute(_pg_sql("UPDATE meal_plans SET plan_json=? WHERE id=? AND uid=? AND status='draft'"),
                (json.dumps(data, ensure_ascii=False, separators=(",", ":")), plan_id, uid))
            cur.execute(_pg_sql("DELETE FROM meal_plan_options WHERE uid=? AND plan_id=? AND kind='meal' AND day_index=? AND meal_index=?"),
                (uid, plan_id, day_index, meal_index))
            cur.execute(_pg_sql("DELETE FROM meal_plan_options WHERE uid=? AND plan_id=? AND kind='ingredient' AND day_index=? AND meal_index=?"),
                (uid, plan_id, day_index, meal_index))
            return data
    return _run_in_conn(_op)


@app.get("/api/meal-plans")
async def list_meal_plans(init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    rows = await arun(
        "SELECT id,plan_type,status,plan_json,created_at,confirmed_at FROM meal_plans WHERE uid=? AND status IN ('draft','current','archived') ORDER BY CASE WHEN status='draft' THEN 0 WHEN status='current' THEN 1 ELSE 2 END, created_at DESC LIMIT 13",
        (tu["id"],),
    )
    plans = []
    for row in rows:
        try:
            payload = json.loads(row.get("plan_json") or "{}")
        except Exception:
            payload = {}
        plans.append({"id": row["id"], "type": row["plan_type"], "status": row["status"], "data": payload,
                      "created_at": row["created_at"], "confirmed_at": row["confirmed_at"]})
    return {"plans": plans, "draft": next((p for p in plans if p["status"] == "draft"), None), "current": next((p for p in plans if p["status"] == "current"), None)}


@app.post("/api/meal-plans/{plan_id}/confirm")
async def confirm_meal_plan(plan_id: str, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not re.fullmatch(r"[a-f0-9]{32}", plan_id or ""):
        raise HTTPException(400, "Некорректный идентификатор рациона")
    row = await asyncio.to_thread(_activate_meal_plan, int(tu["id"]), plan_id, False)
    return {"ok": True, "id": row["id"], "status": row["status"], "data": json.loads(row["plan_json"])}


@app.post("/api/meal-plans/{plan_id}/restore")
async def restore_meal_plan(plan_id: str, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not re.fullmatch(r"[a-f0-9]{32}", plan_id or ""):
        raise HTTPException(400, "Некорректный идентификатор рациона")
    row = await asyncio.to_thread(_activate_meal_plan, int(tu["id"]), plan_id, True)
    return {"ok": True, "id": row["id"], "status": row["status"], "data": json.loads(row["plan_json"])}


@app.delete("/api/meal-plans/{plan_id}")
async def discard_meal_plan(plan_id: str, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not re.fullmatch(r"[a-f0-9]{32}", plan_id or ""):
        raise HTTPException(400, "Некорректный идентификатор рациона")
    await arun_rc("DELETE FROM meal_plan_options WHERE uid=? AND plan_id=?", (tu["id"], plan_id))
    changed = await arun_rc("DELETE FROM meal_plans WHERE id=? AND uid=? AND status='draft'", (plan_id, tu["id"]))
    if not changed:
        raise HTTPException(404, "Черновик не найден")
    return {"ok": True}


class MealPlanAlternativesReq(BaseModel):
    day_index: int = Field(0, ge=0, le=6)
    meal_index: int = Field(0, ge=0, le=3)


class MealPlanReplacementReq(BaseModel):
    day_index: int = Field(0, ge=0, le=6)
    meal_index: int = Field(0, ge=0, le=3)
    option_index: int = Field(ge=0, le=2)


@app.post("/api/meal-plans/{plan_id}/alternatives")
async def meal_plan_alternatives(plan_id: str, r: MealPlanAlternativesReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not check_flood(tu["id"], "mealplan_replace"):
        raise HTTPException(429, "Слишком частые запросы замен. Подождите немного.")
    rows = await arun("SELECT plan_type,status,plan_json,preferences FROM meal_plans WHERE id=? AND uid=?", (plan_id, tu["id"]))
    if not rows or rows[0]["status"] != "draft":
        raise HTTPException(404, "Черновик рациона не найден")
    row = rows[0]
    data = json.loads(row["plan_json"])
    user = await asyncio.to_thread(get_user, int(tu["id"]))
    allergy_text = str(user.get("allergies") or "")
    allergy_terms = _meal_plan_exclusion_terms(allergy_text)
    days = [{"day": "Сегодня", "meals": data.get("meals") or []}] if row["plan_type"] == "daily" else (data.get("days") or [])
    if r.day_index >= len(days) or r.meal_index >= len(days[r.day_index].get("meals") or []):
        raise HTTPException(404, "Приём пищи не найден")
    current = days[r.day_index]["meals"][r.meal_index]
    schema = {"type":"OBJECT","required":["options"],"properties":{"options":{"type":"ARRAY","items":{"type":"OBJECT","required":["title","items"],"properties":{"title":{"type":"STRING"},"items":{"type":"ARRAY","items":{"type":"OBJECT","required":["name","grams","kcal","p","f","c"],"properties":{"name":{"type":"STRING"},"grams":{"type":"NUMBER"},"kcal":{"type":"NUMBER"},"p":{"type":"NUMBER"},"f":{"type":"NUMBER"},"c":{"type":"NUMBER"}}}}}}}}}
    prompt = (
        "Предложи ровно 3 реалистичные альтернативы для одного приёма пищи в рационе SnapEat. "
        "Россия: обычные доступные продукты из Пятёрочки, Магнита и супермаркетов у дома. "
        "Не предлагай брокколи, киноа, авокадо, креветки и редкие продукты без прямой просьбы. "
        "Учитывай аллергии и пожелания. Строгие исключения пользователя: " + (allergy_text or "не указаны") + ". Сохрани примерно исходную калорийность и баланс БЖУ. "
        "Каждый вариант: понятное название, 2–4 ингредиента с граммовками и КБЖУ на указанную порцию. "
        "Текущий приём: " + json.dumps(current, ensure_ascii=False) + ". Пожелания: " + str(row.get("preferences") or "")
    )
    billing_request_id = uuid.uuid4().hex
    billing = await asyncio.to_thread(_reserve_weighted_ai_credits, int(tu["id"]), billing_request_id, "meal_alternative")
    if not billing.get("ok"):
        raise HTTPException(_weighted_billing_status(billing), _weighted_billing_message(billing, "Для AI-замены блюда нужны дополнительные кредиты или PRO."))
    try:
        raw = await _await_billed_ai(billing_request_id, "meal_alternative", billing["tier"], _call_gemini_raw("Ты практичный помощник по домашнему питанию SnapEat. Верни только JSON.", [{"text": prompt}], schema, temp=0.25, timeout_sec=40, max_tokens=1800))
    except BaseException:
        await asyncio.to_thread(_settle_weighted_ai_credits, int(tu["id"]), billing_request_id)
        raise
    await asyncio.to_thread(_settle_weighted_ai_credits, int(tu["id"]), billing_request_id)
    parsed = _extract_json_obj(raw)
    options = []
    for option in (parsed.get("options") or [])[:3]:
        items = []
        for raw_item in (option.get("items") or [])[:6]:
            item = _normalize_ai_item(raw_item)
            if item:
                items.append(item)
        if items and not any(term in item["name"].lower() for item in items for term in allergy_terms):
            options.append({"meal": current.get("meal", "snack"), "title": str(option.get("title") or "Новый вариант")[:60], "items": items})
    if not options:
        raise HTTPException(502, "ИИ не смог подобрать замену. Попробуйте ещё раз.")
    await asyncio.to_thread(_store_meal_plan_options, int(tu["id"]), plan_id, "meal", r.day_index, r.meal_index, 0, options)
    return {"options": options}


@app.post("/api/meal-plans/{plan_id}/replace")
async def replace_meal_in_plan(plan_id: str, r: MealPlanReplacementReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not re.fullmatch(r"[a-f0-9]{32}", plan_id or ""):
        raise HTTPException(400, "Некорректный идентификатор рациона")
    rows = await arun("""SELECT options_json FROM meal_plan_options WHERE uid=? AND plan_id=? AND kind='meal'
        AND day_index=? AND meal_index=? AND item_index=0""", (tu["id"], plan_id, r.day_index, r.meal_index))
    if not rows:
        raise HTTPException(410, "Варианты устарели. Запросите замену ещё раз.")
    options = json.loads(rows[0]["options_json"] or "[]")
    if r.option_index >= len(options):
        raise HTTPException(400, "Такого варианта больше нет")
    user = await asyncio.to_thread(get_user, int(tu["id"]))
    blocked = _meal_plan_exclusion_terms(str(user.get("allergies") or ""))
    if any(term in item["name"].lower() for item in options[r.option_index].get("items") or [] for term in blocked):
        raise HTTPException(400, "В выбранной замене есть продукт из списка исключений")
    data = await asyncio.to_thread(
        _replace_meal_plan_draft, int(tu["id"]), plan_id, r.day_index, r.meal_index, r.option_index,
    )
    return {"ok": True, "data": data}




class MealPlanRepeatReq(BaseModel):
    source_day_index: int = Field(ge=0, le=6)
    meal_index: int = Field(ge=0, le=3)
    target_day_index: int = Field(ge=0, le=6)


def _repeat_meal_plan_draft(uid: int, plan_id: str, source_day_index: int, meal_index: int, target_day_index: int) -> dict:
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(_pg_sql("SELECT plan_type,status,plan_json FROM meal_plans WHERE id=? AND uid=? FOR UPDATE"), (plan_id, uid))
            row = cur.fetchone()
            if not row or row["status"] != "draft" or row["plan_type"] != "weekly":
                raise HTTPException(409, "Повторять можно только блюдо в черновике недельного меню")
            data = json.loads(row["plan_json"])
            data.pop("prep", None)
            days = data.get("days") or []
            if source_day_index >= len(days) or target_day_index >= len(days):
                raise HTTPException(404, "День меню не найден")
            source_meals = days[source_day_index].get("meals") or []
            if meal_index >= len(source_meals):
                raise HTTPException(404, "Блюдо не найдено")
            source = json.loads(json.dumps(source_meals[meal_index], ensure_ascii=False))
            target_meals = days[target_day_index].setdefault("meals", [])
            slot = next((i for i, m in enumerate(target_meals) if m.get("meal") == source.get("meal")), None)
            if slot is None:
                target_meals.append(source)
            else:
                target_meals[slot] = source
            data = _recalculate_meal_plan(data, "weekly")
            cur.execute(_pg_sql("UPDATE meal_plans SET plan_json=? WHERE id=? AND uid=? AND status='draft'"),
                (json.dumps(data, ensure_ascii=False, separators=(",", ":")), plan_id, uid))
            return data
    return _run_in_conn(_op)


@app.post("/api/meal-plans/{plan_id}/repeat")
async def repeat_meal_in_week(plan_id: str, r: MealPlanRepeatReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not re.fullmatch(r"[a-f0-9]{32}", plan_id or ""):
        raise HTTPException(400, "Некорректный идентификатор рациона")
    rows = await arun("SELECT plan_json,status,plan_type FROM meal_plans WHERE id=? AND uid=?", (plan_id, tu["id"]))
    if not rows or rows[0]["status"] != "draft" or rows[0]["plan_type"] != "weekly":
        raise HTTPException(409, "Сначала создайте черновик недельного меню")
    data = json.loads(rows[0]["plan_json"])
    days = data.get("days") or []
    if r.source_day_index >= len(days) or r.target_day_index >= len(days) or r.meal_index >= len(days[r.source_day_index].get("meals") or []):
        raise HTTPException(404, "Блюдо или день не найден")
    user = await asyncio.to_thread(get_user, int(tu["id"]))
    blocked = _meal_plan_exclusion_terms(str(user.get("allergies") or ""))
    source = days[r.source_day_index]["meals"][r.meal_index]
    if any(term in str(item.get("name") or "").lower() for item in source.get("items") or [] for term in blocked):
        raise HTTPException(400, "В исходном блюде есть продукт из списка исключений. Сначала замените его.")
    updated = await asyncio.to_thread(_repeat_meal_plan_draft, int(tu["id"]), plan_id, r.source_day_index, r.meal_index, r.target_day_index)
    return {"ok": True, "data": updated}


class PantryItemReq(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    grams: float = Field(gt=0, le=100000)


class IngredientAlternativesReq(BaseModel):
    day_index: int = Field(0, ge=0, le=6)
    meal_index: int = Field(0, ge=0, le=3)
    item_index: int = Field(0, ge=0, le=5)


class IngredientReplaceReq(BaseModel):
    day_index: int = Field(0, ge=0, le=6)
    meal_index: int = Field(0, ge=0, le=3)
    item_index: int = Field(0, ge=0, le=5)
    option_index: int = Field(ge=0, le=2)


def _store_meal_plan_options(uid: int, plan_id: str, kind: str, day_index: int, meal_index: int, item_index: int, options: list[dict]) -> None:
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(_pg_sql("SELECT status FROM meal_plans WHERE id=? AND uid=? FOR UPDATE"), (plan_id, uid))
            row = cur.fetchone()
            if not row or row["status"] != "draft":
                raise HTTPException(409, "Черновик уже подтверждён или недоступен")
            cur.execute(_pg_sql("""INSERT INTO meal_plan_options(uid,plan_id,kind,day_index,meal_index,item_index,options_json,created_at)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(uid,plan_id,kind,day_index,meal_index,item_index)
                DO UPDATE SET options_json=EXCLUDED.options_json, created_at=EXCLUDED.created_at"""),
                (uid, plan_id, kind, day_index, meal_index, item_index,
                 json.dumps(options, ensure_ascii=False, separators=(",", ":")), int(time.time())))
    _run_in_conn(_op)


def _apply_meal_plan_ingredient_option(uid: int, plan_id: str, day_index: int, meal_index: int, item_index: int, option_index: int) -> dict:
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(_pg_sql("SELECT plan_type,status,plan_json FROM meal_plans WHERE id=? AND uid=? FOR UPDATE"), (plan_id, uid))
            row = cur.fetchone()
            if not row or row["status"] != "draft":
                raise HTTPException(409, "Черновик уже подтверждён или недоступен")
            cur.execute(_pg_sql("""SELECT options_json,created_at FROM meal_plan_options
                WHERE uid=? AND plan_id=? AND kind='ingredient' AND day_index=? AND meal_index=? AND item_index=? FOR UPDATE"""),
                (uid, plan_id, day_index, meal_index, item_index))
            saved = cur.fetchone()
            if not saved or int(time.time()) - int(saved["created_at"] or 0) > 1200:
                raise HTTPException(410, "Варианты устарели. Запросите замену ещё раз.")
            options = json.loads(saved["options_json"] or "[]")
            if option_index >= len(options):
                raise HTTPException(400, "Такого варианта больше нет")
            replacement = options[option_index]
            data = json.loads(row["plan_json"])
            data.pop("prep", None)
            days = [{"day": "Сегодня", "meals": data.get("meals") or []}] if row["plan_type"] == "daily" else (data.get("days") or [])
            if day_index >= len(days) or meal_index >= len(days[day_index].get("meals") or []):
                raise HTTPException(404, "Приём пищи не найден")
            items = days[day_index]["meals"][meal_index].get("items") or []
            if item_index >= len(items):
                raise HTTPException(404, "Ингредиент не найден")
            items[item_index] = replacement
            if row["plan_type"] == "daily":
                data["meals"] = days[0]["meals"]
            data = _recalculate_meal_plan(data, row["plan_type"])
            cur.execute(_pg_sql("UPDATE meal_plans SET plan_json=? WHERE id=? AND uid=? AND status='draft'"),
                (json.dumps(data, ensure_ascii=False, separators=(",", ":")), plan_id, uid))
            cur.execute(_pg_sql("DELETE FROM meal_plan_options WHERE uid=? AND plan_id=? AND kind='ingredient' AND day_index=? AND meal_index=? AND item_index=?"),
                (uid, plan_id, day_index, meal_index, item_index))
            return data
    return _run_in_conn(_op)


def _save_meal_plan_prep(uid: int, plan_id: str, prep: dict) -> dict:
    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(_pg_sql("SELECT plan_type,status,plan_json FROM meal_plans WHERE id=? AND uid=? FOR UPDATE"), (plan_id, uid))
            row = cur.fetchone()
            if not row or row["status"] not in ("draft", "current") or row["plan_type"] != "weekly":
                raise HTTPException(404, "Недельный рацион не найден")
            data = json.loads(row["plan_json"])
            data["prep"] = prep
            cur.execute(_pg_sql("UPDATE meal_plans SET plan_json=? WHERE id=? AND uid=?"),
                (json.dumps(data, ensure_ascii=False, separators=(",", ":")), plan_id, uid))
            return data
    return _run_in_conn(_op)


def _pantry_shortfall(grocery: list[dict], pantry: list[dict]) -> list[dict]:
    stock = {re.sub(r"\s+", " ", str(x.get("name") or "").strip().lower()): float(x.get("grams") or 0) for x in pantry}
    out = []
    for item in grocery or []:
        name = str(item.get("name") or "Продукт")
        need = max(0.0, float(item.get("grams") or 0) - stock.get(re.sub(r"\s+", " ", name.strip().lower()), 0))
        if need > 0:
            out.append({"name": name, "grams": round(need, 1)})
    return out


@app.get("/api/pantry")
async def get_pantry(init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    rows = await arun("SELECT id,name,grams,updated_at FROM user_pantry WHERE uid=? ORDER BY name_key LIMIT 200", (tu["id"],))
    return {"items": rows}


@app.post("/api/pantry")
async def upsert_pantry_item(r: PantryItemReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    name = re.sub(r"\s+", " ", r.name.strip())
    key = name.casefold()
    if not name or not key:
        raise HTTPException(400, "Укажите название продукта")
    rows = await arun("""INSERT INTO user_pantry(uid,name,name_key,grams,updated_at) VALUES(?,?,?,?,?)
        ON CONFLICT(uid,name_key) DO UPDATE SET name=EXCLUDED.name,grams=EXCLUDED.grams,updated_at=EXCLUDED.updated_at
        RETURNING id,name,grams,updated_at""", (tu["id"], name, key, round(r.grams, 1), int(time.time())))
    return {"item": rows[0]}


@app.delete("/api/pantry/{item_id}")
async def delete_pantry_item(item_id: int, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    changed = await arun_rc("DELETE FROM user_pantry WHERE id=? AND uid=?", (item_id, tu["id"]))
    if not changed:
        raise HTTPException(404, "Продукт не найден")
    return {"ok": True}


@app.post("/api/meal-plans/{plan_id}/ingredient-alternatives")
async def meal_plan_ingredient_alternatives(plan_id: str, r: IngredientAlternativesReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not re.fullmatch(r"[a-f0-9]{32}", plan_id or ""):
        raise HTTPException(400, "Некорректный идентификатор рациона")
    if not check_flood(tu["id"], "mealplan_replace"):
        raise HTTPException(429, "Слишком частые запросы замен. Подождите немного.")
    rows = await arun("SELECT plan_type,status,plan_json,preferences FROM meal_plans WHERE id=? AND uid=?", (plan_id, tu["id"]))
    if not rows or rows[0]["status"] != "draft":
        raise HTTPException(404, "Черновик рациона не найден")
    row = rows[0]
    data = json.loads(row["plan_json"])
    days = [{"day": "Сегодня", "meals": data.get("meals") or []}] if row["plan_type"] == "daily" else (data.get("days") or [])
    if r.day_index >= len(days) or r.meal_index >= len(days[r.day_index].get("meals") or []):
        raise HTTPException(404, "Приём пищи не найден")
    meal = days[r.day_index]["meals"][r.meal_index]
    items = meal.get("items") or []
    if r.item_index >= len(items):
        raise HTTPException(404, "Ингредиент не найден")
    current = items[r.item_index]
    user = await asyncio.to_thread(get_user, int(tu["id"]))
    allergy_text = str(user.get("allergies") or "")
    blocked = _meal_plan_exclusion_terms(allergy_text)
    schema = {"type":"OBJECT","required":["options"],"properties":{"options":{"type":"ARRAY","items":{"type":"OBJECT","required":["name","grams","kcal","p","f","c"],"properties":{"name":{"type":"STRING"},"grams":{"type":"NUMBER"},"kcal":{"type":"NUMBER"},"p":{"type":"NUMBER"},"f":{"type":"NUMBER"},"c":{"type":"NUMBER"}}}}}}
    prompt = ("Подбери ровно 3 доступные в России замены ОДНОМУ ингредиенту для блюда SnapEat. "
        "Не меняй остальные ингредиенты блюда. Используй обычные продукты магазинов у дома, без брокколи, киноа, авокадо и экзотики. "
        "Сохрани примерно ту же роль ингредиента, массу и калорийность. Верни только JSON. "
        "Строгие исключения/аллергии: " + (allergy_text or "не указаны") + ". "
        "Текущий ингредиент: " + json.dumps(current, ensure_ascii=False) + ". Блюдо: " +
        json.dumps(meal, ensure_ascii=False) + ". Пожелания: " + str(row.get("preferences") or ""))
    billing_request_id = uuid.uuid4().hex
    billing = await asyncio.to_thread(_reserve_weighted_ai_credits, int(tu["id"]), billing_request_id, "ingredient_alternative")
    if not billing.get("ok"):
        raise HTTPException(_weighted_billing_status(billing), _weighted_billing_message(billing, "Для AI-замены ингредиента нужны дополнительные кредиты или PRO."))
    try:
        raw = await _await_billed_ai(billing_request_id, "ingredient_alternative", billing["tier"], _call_gemini_raw("Ты практичный помощник по питанию SnapEat. Верни только JSON.", [{"text": prompt}], schema, temp=0.2, timeout_sec=35, max_tokens=900))
    except BaseException:
        await asyncio.to_thread(_settle_weighted_ai_credits, int(tu["id"]), billing_request_id)
        raise
    await asyncio.to_thread(_settle_weighted_ai_credits, int(tu["id"]), billing_request_id)
    parsed = _extract_json_obj(raw)
    options = []
    for raw_item in (parsed.get("options") or [])[:3]:
        item = _normalize_ai_item(raw_item)
        if item and not any(term in item["name"].lower() for term in blocked):
            options.append(item)
    if not options:
        raise HTTPException(502, "ИИ не смог подобрать безопасную замену ингредиента. Попробуйте ещё раз.")
    await asyncio.to_thread(_store_meal_plan_options, int(tu["id"]), plan_id, "ingredient", r.day_index, r.meal_index, r.item_index, options)
    return {"options": options}


@app.post("/api/meal-plans/{plan_id}/ingredient-replace")
async def replace_meal_plan_ingredient(plan_id: str, r: IngredientReplaceReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not re.fullmatch(r"[a-f0-9]{32}", plan_id or ""):
        raise HTTPException(400, "Некорректный идентификатор рациона")
    user = await asyncio.to_thread(get_user, int(tu["id"]))
    blocked = _meal_plan_exclusion_terms(str(user.get("allergies") or ""))
    # The selected item is loaded from the server-side option set, never trusted from the browser.
    rows = await arun("""SELECT options_json FROM meal_plan_options WHERE uid=? AND plan_id=? AND kind='ingredient'
        AND day_index=? AND meal_index=? AND item_index=?""", (tu["id"], plan_id, r.day_index, r.meal_index, r.item_index))
    if not rows:
        raise HTTPException(410, "Варианты устарели. Запросите замену ещё раз.")
    opts = json.loads(rows[0]["options_json"] or "[]")
    if r.option_index >= len(opts):
        raise HTTPException(400, "Такого варианта больше нет")
    if any(term in str(opts[r.option_index].get("name") or "").lower() for term in blocked):
        raise HTTPException(400, "В выбранной замене есть продукт из списка исключений")
    data = await asyncio.to_thread(_apply_meal_plan_ingredient_option, int(tu["id"]), plan_id, r.day_index, r.meal_index, r.item_index, r.option_index)
    return {"ok": True, "data": data}


@app.post("/api/meal-plans/{plan_id}/prep")
async def generate_meal_plan_prep(plan_id: str, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not re.fullmatch(r"[a-f0-9]{32}", plan_id or ""):
        raise HTTPException(400, "Некорректный идентификатор рациона")
    rows = await arun("SELECT plan_type,status,plan_json,preferences FROM meal_plans WHERE id=? AND uid=?", (plan_id, tu["id"]))
    if not rows or rows[0]["plan_type"] != "weekly" or rows[0]["status"] not in ("draft", "current"):
        raise HTTPException(404, "Недельный рацион не найден")
    data = json.loads(rows[0]["plan_json"])
    schema = {"type":"OBJECT","required":["batches","storage_note"],"properties":{"batches":{"type":"ARRAY","items":{"type":"OBJECT","required":["title","covers_days","ingredients","steps"],"properties":{"title":{"type":"STRING"},"covers_days":{"type":"ARRAY","items":{"type":"INTEGER"}},"ingredients":{"type":"ARRAY","items":{"type":"STRING"}},"steps":{"type":"ARRAY","items":{"type":"STRING"}}}}},"storage_note":{"type":"STRING"}}}
    prompt = ("Составь удобный план заготовок на 2-3 дня для недельного меню SnapEat. "
        "Используй только блюда и продукты из переданного меню; объединяй повторяющиеся основы (крупы, запечённое мясо, нарезанные овощи), "
        "но не предлагай заранее смешивать блюда, которые потеряют текстуру. Дай короткие пошаговые действия и укажи, какие дни покрывает каждая заготовка. "
        "Не выдумывай холодильные сроки и температуры; добавь напоминание быстро охлаждать, хранить в холодильнике в закрытых контейнерах и разогревать до горячего состояния. "
        "Меню: " + json.dumps(data.get("days") or [], ensure_ascii=False) + ". Пожелания: " + str(rows[0].get("preferences") or ""))
    billing_request_id = uuid.uuid4().hex
    billing = await asyncio.to_thread(_reserve_weighted_ai_credits, int(tu["id"]), billing_request_id, "prep_plan")
    if not billing.get("ok"):
        raise HTTPException(_weighted_billing_status(billing), _weighted_billing_message(billing, "Для AI-плана заготовок нужны дополнительные кредиты или PRO."))
    try:
        raw = await _await_billed_ai(billing_request_id, "prep_plan", billing["tier"], _call_gemini_raw("Ты практичный помощник по домашней готовке. Верни только JSON.", [{"text": prompt}], schema, temp=0.2, timeout_sec=40, max_tokens=1600))
    except BaseException:
        await asyncio.to_thread(_settle_weighted_ai_credits, int(tu["id"]), billing_request_id)
        raise
    await asyncio.to_thread(_settle_weighted_ai_credits, int(tu["id"]), billing_request_id)
    prep = _extract_json_obj(raw)
    batches = prep.get("batches") or []
    if not batches:
        raise HTTPException(502, "ИИ не смог составить план заготовок. Попробуйте ещё раз.")
    prep["batches"] = batches[:8]
    prep["storage_note"] = str(prep.get("storage_note") or "")[:500]
    updated = await asyncio.to_thread(_save_meal_plan_prep, int(tu["id"]), plan_id, prep)
    return {"prep": prep, "data": updated}


def _mealplan_preferences_with_pantry(prefs: str, pantry_rows: list[dict]) -> str:
    base = re.sub(r"\s+", " ", str(prefs or "").strip())[:300]
    stock = [f"{str(x.get('name') or '')[:50]} ({round(float(x.get('grams') or 0))} г)" for x in (pantry_rows or [])[:20] if float(x.get("grams") or 0) > 0]
    suffix = "Продукты уже дома: " + ", ".join(stock) if stock else ""
    return " ".join(x for x in (base, suffix) if x)[:700]


class MealPlanReq(BaseModel):
    day: str = ""
    prefs: str = Field("", max_length=300)


@app.post("/api/ai/mealplan")
async def ai_mealplan(r: MealPlanReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not check_flood(tu["id"], "mealplan"):
        raise HTTPException(429, "Слишком частые запросы меню. Подождите немного.")
    u = await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    if u["kcal"] is None:
        raise HTTPException(400, "Сначала заполните профиль и расчёт КБЖУ")

    mp_source = await asyncio.to_thread(consume_mealplan_quota, u["id"])
    if not mp_source:
        mp_stars = CATALOG["mealplan_1"]["price_stars"]
        raise HTTPException(
            402,
            f"Бесплатный рацион уже использован. Дальше генерация доступна в PRO или по разовому билету ({mp_stars} ⭐).",
        )

    use_paid_ai = mealplan_uses_ai(mp_source) and _get_admin_bool_setting("mealplan_ai_enabled", True)
    billing_request_id = ""
    billing = {}
    try:
        _, tot = await asyncio.to_thread(day_totals, u["id"], norm_day(r.day))
        rem = {k: (u[k] or 0) - tot[k] for k in tot}
        if rem["kcal"] < 250:
            rem = {k: u[k] or 0 for k in ("kcal", "p", "f", "c")}
        pantry_rows = await arun("SELECT name,grams FROM user_pantry WHERE uid=? ORDER BY updated_at DESC LIMIT 20", (tu["id"],))
        effective_prefs = _mealplan_preferences_with_pantry(r.prefs, pantry_rows)
        mealplan_ctx = {
            "goal": u.get("goal"),
            "workouts_per_week": u.get("workouts_per_week"),
            "workout_type": u.get("workout_type"),
            "food_pref": u.get("food_pref"),
            "allergies": u.get("allergies") or "",
        }
        norm_rem = {
            "kcal": max(round(float(rem.get("kcal") or 0) / 25) * 25, 200),
            "p": max(round(float(rem.get("p") or 0) / 5) * 5, 10),
            "f": max(round(float(rem.get("f") or 0) / 5) * 5, 5),
            "c": max(round(float(rem.get("c") or 0) / 5) * 5, 10),
        }
        cache_prefs = re.sub(r"\s+", " ", effective_prefs.strip())[:300]
        mealplan_cache_key = "mealplan:" + hashlib.sha256(
            json.dumps({"r": norm_rem, "p": cache_prefs.lower(), "c": mealplan_ctx, "ai": bool(use_paid_ai)}, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()[:20]
        mealplan_cache_hit = _cache_get(mealplan_cache_key) is not None
        if use_paid_ai and mp_source in ("pro", "ticket") and not mealplan_cache_hit:
            billing_request_id = uuid.uuid4().hex
            billing = await asyncio.to_thread(
                _reserve_weighted_ai_credits, int(u["id"]), billing_request_id, "daily_mealplan",
                mp_source == "pro",
            )
            if not billing.get("ok"):
                await asyncio.to_thread(refund_mealplan_quota, u["id"], mp_source)
                raise HTTPException(_weighted_billing_status(billing), _weighted_billing_message(billing, "Для AI-рациона недостаточно кредитов. Продолжайте пользоваться дневником или оформите PRO."))
        if billing_request_id:
            plan_data = await _await_billed_ai(billing_request_id, "daily_mealplan", billing["tier"], ask_mealplan_ai(
                rem, effective_prefs, user_ctx=mealplan_ctx, use_ai=use_paid_ai,
            ))
        else:
            plan_data = await ask_mealplan_ai(rem, effective_prefs, user_ctx=mealplan_ctx, use_ai=use_paid_ai)
    except BaseException:
        if billing_request_id:
            await asyncio.to_thread(_settle_weighted_ai_credits, u["id"], billing_request_id)
        await asyncio.to_thread(refund_mealplan_quota, u["id"], mp_source)
        raise
    if billing_request_id:
        await asyncio.to_thread(_settle_weighted_ai_credits, u["id"], billing_request_id)
    try:
        plan_data = _recalculate_meal_plan(plan_data, "daily")
        plan_id = await asyncio.to_thread(_create_meal_plan_draft, int(u["id"]), "daily", plan_data, effective_prefs)
    except BaseException:
        await asyncio.to_thread(refund_mealplan_quota, u["id"], mp_source)
        raise
    updated_u = await asyncio.to_thread(get_user, u["id"])
    return {**plan_data, "plan_id": plan_id, "plan_status": "draft", "plan_source": mp_source, "ai": ai_status(updated_u)}


class WeeklyMealPlanReq(BaseModel):
    prefs: str = Field("", max_length=300)


@app.post("/api/ai/weekly-plan")
async def ai_weekly_plan(r: WeeklyMealPlanReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    if not check_flood(tu["id"], "mealplan"):
        raise HTTPException(429, "Слишком частые запросы меню. Подождите немного.")
    u = await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    if u.get("kcal") is None:
        raise HTTPException(400, "Сначала заполните профиль и расчёт КБЖУ")
    clean_prefs = re.sub(r"\s+", " ", r.prefs.strip())[:300]
    pantry_rows = await arun("SELECT name,grams FROM user_pantry WHERE uid=? ORDER BY updated_at DESC LIMIT 20", (tu["id"],))
    clean_prefs = _mealplan_preferences_with_pantry(clean_prefs, pantry_rows)
    targets = {k: int(u.get(k) or 0) for k in ("kcal", "p", "f", "c")}
    cache_key = "weekly:" + hashlib.sha256(json.dumps({"uid": tu["id"], "targets": targets, "prefs": clean_prefs.lower(), "allergies": (u.get("allergies") or "").strip().lower()}, sort_keys=True).encode()).hexdigest()[:24]
    cached = _cache_get(cache_key)
    if cached is not None:
        mp_source = await asyncio.to_thread(consume_mealplan_quota, u["id"])
        if not mp_source:
            raise HTTPException(402, "Для генерации недельного меню нужен доступ PRO или доступный билет на рацион.")
        # A cached AI plan must not become a free-tier bypass after Pro expires.
        cached_result = (_local_weekly_mealplan_fallback(targets)
                         if not mealplan_uses_ai(mp_source)
                         else json.loads(json.dumps(cached)))
        cached_result.setdefault("target", targets)
        try:
            plan_id = await asyncio.to_thread(_create_meal_plan_draft, int(tu["id"]), "weekly", cached_result, clean_prefs)
        except BaseException:
            await asyncio.to_thread(refund_mealplan_quota, u["id"], mp_source)
            raise
        cached_result.update({"plan_id": plan_id, "plan_status": "draft", "plan_source": "cache"})
        return cached_result
    mp_source = await asyncio.to_thread(consume_mealplan_quota, u["id"])
    if not mp_source:
        raise HTTPException(402, "Для генерации недельного меню нужен доступ PRO или доступный билет на рацион.")
    # A free meal-plan entitlement is deliberately local-only. Never let this
    # route call a paid model just because the weekly-plan endpoint was used.
    if not mealplan_uses_ai(mp_source):
        result = _local_weekly_mealplan_fallback(targets)
        result.setdefault("target", targets)
        plan_id = await asyncio.to_thread(
            _create_meal_plan_draft, int(tu["id"]), "weekly", result, clean_prefs
        )
        result.update({"plan_id": plan_id, "plan_status": "draft", "plan_source": mp_source})
        return result
    billing_request_id = ""
    if mp_source in ("pro", "ticket"):
        billing_request_id = uuid.uuid4().hex
        billing = await asyncio.to_thread(
            _reserve_weighted_ai_credits, int(u["id"]), billing_request_id, "weekly_mealplan",
            mp_source == "pro",
        )
        if not billing.get("ok"):
            await asyncio.to_thread(refund_mealplan_quota, u["id"], mp_source)
            raise HTTPException(_weighted_billing_status(billing), _weighted_billing_message(billing, "Для AI-недельного меню нужно 10 кредитов. Оформите PRO или продолжайте вести дневник вручную."))
    try:
        try:
            result = await _await_billed_ai(billing_request_id, "weekly_mealplan", "pro", ask_ai_weekly_plan(targets, clean_prefs, {
                "goal": u.get("goal"), "food_pref": u.get("food_pref"),
                "workouts_per_week": u.get("workouts_per_week"),
                "allergies": u.get("allergies") or "",
            }, cache_key))
        except Exception as exc:
            log.warning("Weekly meal plan AI failed; using local fallback: %s", _err(exc))
            await adb_log("WARNING", "weekly_mealplan_fallback", _err(exc))
            if (u.get("allergies")):
                raise HTTPException(502, "Не удалось безопасно учесть указанные аллергии. Попробуйте позже или уточните список исключений.") from exc
            result = _local_weekly_mealplan_fallback(targets)
            _cache_set(cache_key, result)
        if billing_request_id:
            await asyncio.to_thread(_settle_weighted_ai_credits, u["id"], billing_request_id)
        result.setdefault("target", targets)
        plan_id = await asyncio.to_thread(_create_meal_plan_draft, int(tu["id"]), "weekly", result, clean_prefs)
        result.update({"plan_id": plan_id, "plan_status": "draft", "plan_source": mp_source})
        return result
    except BaseException:
        if billing_request_id:
            await asyncio.to_thread(_settle_weighted_ai_credits, u["id"], billing_request_id)
        await asyncio.to_thread(refund_mealplan_quota, u["id"], mp_source)
        raise


class ComboCreateReq(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    meal: Literal["breakfast", "lunch", "dinner", "snack"] = "snack"
    items: list[Item] = Field(min_length=1, max_length=15)


@app.get("/api/combos")
async def get_combos(init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    rows = await arun("SELECT * FROM user_combos WHERE uid=? ORDER BY uses_count DESC, id DESC LIMIT 30", (tu["id"],))
    out = []
    for r in rows:
        try:
            it_list = json.loads(r.get("items_json") or "[]")
        except Exception:
            it_list = []
        out.append({
            "id": r["id"],
            "title": r["title"],
            "meal": r["meal"],
            "items": it_list,
            "kcal": round(sum(float(x.get("kcal") or 0) for x in it_list), 1),
            "uses_count": int(r.get("uses_count") or 0),
        })
    return {"combos": out}


@app.post("/api/combos")
async def create_combo(r: ComboCreateReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    clean_title = re.sub(r"\s+", " ", r.title.strip())[:80]
    items_dump = [it.model_dump() for it in r.items]
    await arun(
        "INSERT INTO user_combos(uid, title, meal, items_json, uses_count, created_at) VALUES(?,?,?,?,0,?)",
        (tu["id"], clean_title, r.meal, json.dumps(items_dump, ensure_ascii=False), int(time.time())),
    )
    return {"ok": True}


class ComboApplyReq(BaseModel):
    day: str = ""
    meal: Literal["breakfast", "lunch", "dinner", "snack"] | None = None
    request_id: str = Field("", max_length=64)


@app.post("/api/combos/{cid}/apply")
async def apply_combo(cid: int, r: ComboApplyReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    uid = int(tu["id"])
    day_str = norm_day(r.day)
    request_id = (r.request_id or "").strip() or uuid.uuid4().hex
    if len(request_id) < 16:
        raise HTTPException(400, "Некорректный идентификатор набора еды")
    now_ms = int(time.time() * 1000)

    def _apply_combo_transaction(conn):
        with conn.cursor() as cur:
            cur.execute(_pg_sql("SELECT id FROM users WHERE id=? FOR UPDATE"), (uid,))
            if not cur.fetchone():
                return "missing_user", 0, False, False
            cur.execute(_pg_sql("SELECT items_json,meal FROM user_combos WHERE id=? AND uid=? FOR UPDATE"), (cid, uid))
            combo = cur.fetchone()
            if not combo:
                return "missing_combo", 0, False, False
            try:
                parsed_items = [Item(**it).model_dump() for it in json.loads(combo.get("items_json") or "[]")]
            except Exception:
                parsed_items = []
            if not parsed_items:
                return "empty", 0, False, False
            cur.execute(_pg_sql("SELECT 1 FROM entry_batches WHERE uid=? AND request_id=?"), (uid, request_id))
            if cur.fetchone():
                return "duplicate", 0, False, False
            cur.execute(_pg_sql("SELECT 1 FROM entries WHERE uid=? LIMIT 1"), (uid,))
            is_first_food_log = cur.fetchone() is None
            cur.execute(_pg_sql("SELECT COUNT(*) AS c FROM entry_batches WHERE uid=?"), (uid,))
            is_second_food_log = int((cur.fetchone() or {}).get("c") or 0) == 1
            cur.execute(
                _pg_sql("INSERT INTO entry_batches(uid,request_id,created_at) VALUES(?,?,?) ON CONFLICT(uid,request_id) DO NOTHING"),
                (uid, request_id, int(time.time())),
            )
            if cur.rowcount == 0:
                return "duplicate", 0, False, False
            target_meal = r.meal if r.meal in MEALS else (combo.get("meal") if combo.get("meal") in MEALS else "snack")
            cur.executemany(
                _pg_sql("INSERT INTO entries(uid,day,name,grams,kcal,p,f,c,src,ts,meal) VALUES(?,?,?,?,?,?,?,?,?,?,?)"),
                [(uid, day_str, it["name"], it["grams"], it["kcal"], it["p"], it["f"], it["c"], "combo", now_ms + i, target_meal)
                 for i, it in enumerate(parsed_items)],
            )
            cur.execute(
                _pg_sql("UPDATE user_combos SET uses_count=COALESCE(uses_count,0)+1 WHERE id=? AND uid=?"),
                (cid, uid),
            )
            return "ok", len(parsed_items), is_first_food_log, is_second_food_log

    status, count, is_first_food_log, is_second_food_log = await asyncio.to_thread(_run_in_conn, _apply_combo_transaction)
    if status == "missing_user":
        raise HTTPException(404, "Пользователь не найден")
    if status == "missing_combo":
        raise HTTPException(404, "Набор не найден")
    if status == "empty":
        raise HTTPException(400, "Набор пуст или содержит некорректные данные")
    if status == "ok":
        await _record_food_batch_events(uid, request_id, "combo", is_first_food_log, is_second_food_log)
        _invalidate_gamification_cache(uid)
    return {"ok": True, "added": count, "duplicate": status == "duplicate"}


@app.delete("/api/combos/{cid}")
async def delete_combo(cid: int, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    await arun("DELETE FROM user_combos WHERE id=? AND uid=?", (cid, tu["id"]))
    return {"ok": True}


TariffId = Literal["pack_10", "pack_30", "sub_30d", "mealplan_1"]


class InvoiceReq(BaseModel):
    item_id: TariffId


@app.post("/api/billing/create-invoice")
async def create_invoice(r: InvoiceReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    it = CATALOG[r.item_id]
    stars_amount = int(it["price_stars"])
    payload = f"{tu['id']}:{r.item_id}:{uuid.uuid4().hex[:12]}"
    try:
        link = await bot.create_invoice_link(
            title=it["title"],
            description=it["desc"],
            payload=payload,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=it["title"], amount=stars_amount)],
        )
    except Exception as e:
        log.error("create_invoice_link failed: %s", _err(e))
        await adb_log("ERROR", "stars_invoice_error", _err(e), tu["id"])
        raise HTTPException(502, "Не удалось создать счёт в Telegram. Попробуйте позже.")
    return {"invoice_url": link, "item_id": r.item_id, "stars": stars_amount}


@app.post("/api/pro/trial/start")
async def start_pro_trial(init_data: str = "", x_init_data: str = Header(default="")):
    user = auth(x_init_data or init_data)
    uid = int(user["id"])
    await asyncio.to_thread(get_user, uid, user.get("first_name", ""), None, user.get("username", ""))
    now_ts = int(time.time())
    trial_until = now_ts + 3 * 86400

    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                _pg_sql("SELECT pro_until,pro_trial_used FROM users WHERE id=? FOR UPDATE"),
                (uid,),
            )
            row = cur.fetchone()
            if not row:
                return "missing"
            if int(row.get("pro_until") or 0) > now_ts:
                return "already_pro"
            if int(row.get("pro_trial_used") or 0) == 1:
                return "already_used"
            cur.execute(
                _pg_sql(
                    "SELECT GREATEST("
                    "(SELECT COUNT(*) FROM entry_batches WHERE uid=?),"
                    "(SELECT COUNT(*) FROM (SELECT day,COALESCE(meal,'snack') AS meal "
                    "FROM entries WHERE uid=? GROUP BY day,COALESCE(meal,'snack')) AS legacy_meals)"
                    ") AS n"
                ),
                (uid, uid),
            )
            saved_meals = int((cur.fetchone() or {}).get("n") or 0)
            if saved_meals < 1:
                return "meals_required"
            cur.execute(
                _pg_sql("SELECT COUNT(*) AS n FROM payments WHERE uid=? AND item_id='sub_30d' AND status='succeeded'"),
                (uid,),
            )
            if int((cur.fetchone() or {}).get("n") or 0) > 0:
                return "paid_before"
            cur.execute(
                _pg_sql(
                    "UPDATE users SET pro_until=?,pro_started_at=?,pro_trial_used=1,pro_trial_started_at=?,"
                    "pro_exp_warn_3d=0,pro_exp_warn_0d=0 WHERE id=?"
                ),
                (trial_until, now_ts, now_ts, uid),
            )
            return "ok"

    status = await asyncio.to_thread(_run_in_conn, _op)
    errors = {
        "missing": (404, "Пользователь не найден"),
        "already_pro": (409, "SnapEat Pro уже активен"),
        "already_used": (409, "Пробный период уже использован"),
        "meals_required": (400, "Сначала сохраните первый приём пищи, чтобы открыть пробный период"),
        "paid_before": (409, "Пробный период доступен только до первой покупки Pro"),
    }
    if status in errors:
        code, message = errors[status]
        raise HTTPException(code, message)
    await adb_log("INFO", "pro_trial_started", "duration_days=3", uid)
    try:
        await asyncio.to_thread(_record_server_conversion, uid, "trial_started", "sub_30d", "trial", f"trial_started:{uid}")
    except Exception as exc:
        log.warning("Trial conversion event write failed: %s", _err(exc))
    return {"ok": True, "pro_until": trial_until, "trial_days": 3}


class YooKassaCreateReq(BaseModel):
    item_id: TariffId
    payment_method: Literal["bank_card", "sbp"] = "bank_card"
    request_id: str = Field(min_length=16, max_length=64)
    customer_email: str = Field(min_length=5, max_length=254)


def _build_yookassa_receipt(item: dict, amount_rub: float, customer_email: str) -> dict:
    email = (customer_email or "").strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or len(email) > 254:
        raise HTTPException(400, "Укажите корректный email покупателя для фискального чека")
    return {
        "customer": {"email": email},
        "items": [{
            "description": str(item["title"])[:128],
            "quantity": "1.00",
            "amount": {"value": f"{amount_rub:.2f}", "currency": "RUB"},
            "vat_code": YOOKASSA_VAT_CODE,
            "payment_mode": "full_payment",
            "payment_subject": "service",
        }],
    }


def _get_or_create_yookassa_order(
    uid: int, request_id: str, item_id: str, payment_method: str, amount_rub: float
) -> tuple[str, dict | None]:
    """Persist checkout intent before contacting YooKassa; retries reuse the same order."""
    now_ts = int(time.time())

    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(
                _pg_sql(
                    "INSERT INTO payment_orders(uid,request_id,item_id,payment_method,amount_rub,status,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,'creating',?,?) ON CONFLICT(uid,request_id) DO NOTHING"
                ),
                (int(uid), request_id, item_id, payment_method, float(amount_rub), now_ts, now_ts),
            )
            created = cur.rowcount > 0
            cur.execute(
                _pg_sql(
                    "SELECT id,uid,request_id,item_id,payment_method,amount_rub,payment_id,confirmation_url,status "
                    "FROM payment_orders WHERE uid=? AND request_id=? FOR UPDATE"
                ),
                (int(uid), request_id),
            )
            row = cur.fetchone()
            if not row:
                return "missing", None
            order = dict(row)
            if order["item_id"] != item_id or order["payment_method"] != payment_method:
                return "conflict", order
            if created:
                cur.execute(
                    _pg_sql("SELECT COUNT(*) AS n FROM payment_orders WHERE uid=? AND created_at>=?"),
                    (int(uid), now_ts - 60),
                )
                recent = int(cur.fetchone()["n"] or 0)
                if recent > 4:
                    cur.execute(_pg_sql("DELETE FROM payment_orders WHERE id=?"), (order["id"],))
                    return "rate_limited", None
            return ("created" if created else "existing"), order

    return _run_in_conn(_op)


def _save_yookassa_order_result(
    uid: int, request_id: str, payment_id: str, confirmation_url: str, status: str
) -> None:
    now_ts = int(time.time())
    run_rc(
        "UPDATE payment_orders SET payment_id=?,confirmation_url=?,status=?,updated_at=? "
        "WHERE uid=? AND request_id=?",
        (payment_id, confirmation_url, (status or "pending")[:32], now_ts, int(uid), request_id),
    )


def _update_yookassa_order_status(payment_id: str, status: str) -> None:
    run_rc(
        "UPDATE payment_orders SET status=?,updated_at=? WHERE payment_id=?",
        ((status or "unknown")[:32], int(time.time()), payment_id),
    )


async def _fetch_yookassa_payment(payment_id: str) -> dict:
    if not _yookassa_configured():
        raise HTTPException(503, "ЮKassa не настроена: проверьте SHOP_ID, SECRET_KEY и RETURN_URL")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0)) as client:
            response = await client.get(
                f"{YOOKASSA_API_BASE}/payments/{payment_id}",
                auth=(YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY),
            )
    except Exception as exc:
        log.error("YooKassa payment lookup failed: %s", _err(exc))
        raise HTTPException(502, "Не удалось проверить платёж в ЮKassa")
    if response.status_code != 200:
        log.warning("YooKassa lookup returned HTTP %s", response.status_code)
        raise HTTPException(502, "ЮKassa не подтвердила статус платежа")
    try:
        return response.json()
    except Exception:
        raise HTTPException(502, "ЮKassa вернула некорректный ответ")


async def _fetch_yookassa_refund(refund_id: str) -> dict:
    if not _yookassa_configured():
        raise HTTPException(503, "ЮKassa не настроена")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0)) as client:
            response = await client.get(
                f"{YOOKASSA_API_BASE}/refunds/{refund_id}",
                auth=(YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY),
            )
    except Exception as exc:
        log.error("YooKassa refund lookup failed: %s", _err(exc))
        raise HTTPException(502, "Не удалось проверить возврат в ЮKassa")
    if response.status_code != 200:
        raise HTTPException(502, "ЮKassa не подтвердила статус возврата")
    try:
        return response.json()
    except Exception:
        raise HTTPException(502, "ЮKassa вернула некорректный ответ по возврату")


async def _credit_verified_yookassa(payment_id: str, verified: dict, expected_uid: int | None = None) -> tuple[bool, bool]:
    """Returns (valid, newly_credited); all money/ownership checks happen against YooKassa API data."""
    if verified.get("id") != payment_id or verified.get("status") != "succeeded" or verified.get("paid") is not True:
        return False, False
    metadata = verified.get("metadata") or {}
    try:
        uid = int(metadata.get("user_id"))
    except (TypeError, ValueError):
        return False, False
    item_id = str(metadata.get("item_id") or "")
    item = CATALOG.get(item_id)
    if uid <= 0 or (expected_uid is not None and uid != int(expected_uid)) or not item:
        return False, False
    local_order = await arun(
        "SELECT uid,item_id,amount_rub FROM payment_orders WHERE payment_id=? LIMIT 1", (payment_id,)
    )
    if not local_order or int(local_order[0].get("uid") or 0) != uid or local_order[0].get("item_id") != item_id:
        return False, False
    # Validate against the immutable amount saved when checkout began. This keeps
    # older pending orders valid when the public catalogue price changes.
    expected_amount = float(local_order[0].get("amount_rub") or 0)
    if expected_amount <= 0 or not _money_matches(verified.get("amount"), expected_amount):
        log.error("YooKassa amount/currency mismatch for payment %s", payment_id)
        await adb_log("ERROR", "yookassa_amount_mismatch", f"payment={payment_id}; item={item_id}", uid)
        return False, False
    # Persist exactly once. credit_payment uses charge_id as a unique key and updates
    # the user's entitlement in the same Neon transaction.
    await asyncio.to_thread(get_user, uid)
    charge_id = f"yk:{payment_id}"
    newly_credited = await asyncio.to_thread(
        credit_payment, uid, item_id, charge_id, 0, expected_amount, "yookassa", "succeeded", metadata
    )
    if newly_credited:
        await asyncio.to_thread(
            _record_server_conversion, uid, "payment_succeeded", item_id, "yookassa", f"yookassa:{payment_id}"
        )
        await asyncio.to_thread(
            _record_server_conversion, uid, "payment_success", item_id, "yookassa",
            f"payment_success:yookassa:{payment_id}"
        )
        await asyncio.to_thread(_update_yookassa_order_status, payment_id, "succeeded")
        try:
            await _notify_payment_admins_and_user(uid, item_id, "ЮKassa", amount_rub=expected_amount, notify_user=True)
        except Exception as exc:
            log.warning("YooKassa credit notification failed: %s", _err(exc))
    else:
        # A concurrent webhook/status poll may have credited this exact payment first.
        existing = await arun(
            "SELECT uid,item_id,provider,status,amount_rub FROM payments WHERE charge_id=? LIMIT 1",
            (charge_id,),
        )
        if not existing:
            return False, False
        row = existing[0]
        if (int(row.get("uid") or 0) != uid or row.get("item_id") != item_id
                or row.get("provider") != "yookassa" or row.get("status") != "succeeded"
                or not _money_matches({"currency": "RUB", "value": row.get("amount_rub")}, expected_amount)):
            return False, False
    return True, newly_credited


@app.post("/api/billing/yookassa/create")
async def create_yookassa_payment(r: YooKassaCreateReq, init_data: str = "", x_init_data: str = Header(default="")):
    user = auth(x_init_data or init_data)
    await asyncio.to_thread(get_user, user["id"], user.get("first_name", ""), None, user.get("username", ""))
    if not _yookassa_configured():
        raise HTTPException(503, "Оплата картой временно недоступна: проверьте настройки ЮKassa в Render")
    customer_email = (r.customer_email or "").strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", customer_email) or len(customer_email) > 254:
        raise HTTPException(400, "Укажите корректный email для фискального чека")
    item = CATALOG.get(r.item_id)
    if not item or not item.get("price_rub") or float(item["price_rub"]) <= 0:
        raise HTTPException(400, "Товар или цена для ЮKassa не настроены")
    amount_rub = float(item["price_rub"])
    order_state, order = await asyncio.to_thread(
        _get_or_create_yookassa_order, int(user["id"]), r.request_id, r.item_id, r.payment_method, amount_rub
    )
    if order_state == "rate_limited":
        raise HTTPException(429, "Слишком много попыток оплаты. Подождите минуту и попробуйте снова.")
    if order_state == "conflict":
        raise HTTPException(409, "Этот идентификатор оплаты уже использован для другого товара.")
    if order_state == "missing" or not order:
        raise HTTPException(500, "Не удалось сохранить заказ на оплату")
    terminal_states = {"canceled", "failed", "succeeded", "refunded", "refund_review", "partial_refund_review"}
    if str(order.get("status") or "").lower() in terminal_states:
        raise HTTPException(409, "Предыдущая попытка оплаты завершена. Создайте новый платёж и повторите попытку.")
    # Use the amount persisted in the order, not today's catalogue price. A
    # retry of a pre-price-change order must continue at its original amount.
    amount_rub = float(order.get("amount_rub") or amount_rub)
    if order.get("payment_id") and order.get("confirmation_url"):
        return {
            "payment_id": order["payment_id"], "status": order["status"],
            "confirmation_url": order["confirmation_url"], "item_id": r.item_id,
            "amount_rub": amount_rub, "payment_method": r.payment_method,
        }

    # Stable YooKassa idempotence key + persistent local order make retries recoverable.
    request_digest = hashlib.sha256(
        f"snapeat:{user['id']}:{r.item_id}:{r.payment_method}:{r.request_id}".encode()
    ).hexdigest()[:32]
    body = {
        "amount": {"value": f"{amount_rub:.2f}", "currency": "RUB"},
        "capture": True,
        "confirmation": {"type": "redirect", "return_url": YOOKASSA_RETURN_URL},
        "payment_method_data": {"type": r.payment_method},
        "receipt": _build_yookassa_receipt(item, amount_rub, customer_email),
        "description": f"SnapEat: {item['title']} ({amount_rub:.2f} RUB)",
        "metadata": {
            "user_id": str(user["id"]), "item_id": r.item_id,
            "payment_method": r.payment_method, "request_id": r.request_id,
        },
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=5.0)) as client:
            response = await client.post(
                f"{YOOKASSA_API_BASE}/payments", json=body,
                auth=(YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY),
                headers={"Idempotence-Key": request_digest},
            )
    except Exception as exc:
        log.error("YooKassa create request failed: %s", _err(exc))
        await adb_log("ERROR", "yookassa_create_network_error", _err(exc), int(user["id"]))
        raise HTTPException(502, "Не удалось связаться с ЮKassa. Повторите попытку — заказ сохранён")
    if response.status_code not in (200, 201):
        log.error("YooKassa create returned HTTP %s: %s", response.status_code, _err(response.text[:300]))
        await adb_log("ERROR", "yookassa_create_error", f"HTTP {response.status_code}: {response.text[:180]}", int(user["id"]))
        raise HTTPException(502, "ЮKassa не смогла создать платёж. Повторите попытку через несколько секунд")
    try:
        data = response.json()
    except Exception:
        raise HTTPException(502, "ЮKassa вернула некорректный ответ при создании платежа")
    payment_id = data.get("id")
    confirmation_url = (data.get("confirmation") or {}).get("confirmation_url")
    if not payment_id or not confirmation_url:
        raise HTTPException(502, "ЮKassa не вернула ссылку для оплаты")
    await asyncio.to_thread(
        _save_yookassa_order_result, int(user["id"]), r.request_id,
        str(payment_id), str(confirmation_url), str(data.get("status") or "pending")
    )
    return {"payment_id": payment_id, "status": data.get("status", "pending"),
            "confirmation_url": confirmation_url, "item_id": r.item_id,
            "amount_rub": amount_rub, "payment_method": r.payment_method}


@app.get("/api/billing/yookassa/status/{payment_id}")
async def check_yookassa_payment_status(payment_id: str, init_data: str = "", x_init_data: str = Header(default="")):
    user = auth(x_init_data or init_data)
    clean_id = (payment_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", clean_id):
        raise HTTPException(400, "Некорректный ID платежа")
    uid = int(user["id"])
    if not check_flood(uid, "yookassa_status"):
        raise HTTPException(429, "Слишком много проверок платежа. Подождите немного.")
    local_order = await arun(
        "SELECT uid,status,item_id,payment_method FROM payment_orders WHERE payment_id=? AND uid=? LIMIT 1",
        (clean_id, uid),
    )
    if not local_order:
        raise HTTPException(404, "Платёж не найден")
    verified = await _fetch_yookassa_payment(clean_id)
    metadata = verified.get("metadata") or {}
    if str(metadata.get("user_id") or "") != str(uid):
        raise HTTPException(403, "Этот платёж принадлежит другому пользователю")
    verified_status = str(verified.get("status") or "unknown").lower()
    if verified_status in ("canceled", "failed"):
        event_name = "payment_failed" if verified_status == "failed" else "payment_canceled"
        await asyncio.to_thread(
            _record_server_conversion, uid, event_name, str(local_order[0].get("item_id") or ""),
            str(local_order[0].get("payment_method") or "yookassa"),
            f"yookassa:{verified_status}:{clean_id}"
        )
    await asyncio.to_thread(_update_yookassa_order_status, clean_id, verified_status)
    valid, newly_credited = await _credit_verified_yookassa(clean_id, verified, int(user["id"]))
    already_credited = False
    if valid and not newly_credited:
        already_credited = True
    return {"payment_id": clean_id, "status": verified.get("status", "pending"),
            "credited": bool(valid and (newly_credited or already_credited)), "newly_credited": newly_credited}


@app.post("/api/billing/yookassa/webhook")
async def yookassa_webhook(request: Request):
    try:
        event = await request.json()
    except Exception:
        raise HTTPException(400, "Некорректный JSON вебхука")
    event_type = event.get("event") if isinstance(event, dict) else None
    obj = event.get("object") if isinstance(event, dict) else None
    if event_type == "refund.succeeded" and isinstance(obj, dict):
        refund_id = str(obj.get("id") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", refund_id):
            return {"ok": True, "ignored": True}
        refund = await _fetch_yookassa_refund(refund_id)
        if refund.get("id") != refund_id or refund.get("status") != "succeeded":
            return {"ok": True, "ignored": True}
        payment_id = str(refund.get("payment_id") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", payment_id):
            return {"ok": True, "ignored": True}
        original = await _fetch_yookassa_payment(payment_id)
        metadata = original.get("metadata") or {}
        item_id = str(metadata.get("item_id") or "")
        item = CATALOG.get(item_id)
        try:
            refund_uid = int(metadata.get("user_id"))
        except (TypeError, ValueError):
            return {"ok": True, "ignored": True}
        local_order = await arun(
            "SELECT uid,item_id,amount_rub FROM payment_orders WHERE payment_id=? LIMIT 1", (payment_id,)
        )
        if not local_order:
            # Backward compatibility for YooKassa payments recorded before the
            # durable payment_orders checkout ledger was introduced.
            local_order = await arun(
                "SELECT uid,item_id,amount_rub FROM payments WHERE charge_id=? AND provider='yookassa' LIMIT 1",
                (f"yk:{payment_id}",),
            )
        if not local_order or int(local_order[0].get("uid") or 0) != refund_uid or local_order[0].get("item_id") != item_id:
            return {"ok": True, "ignored": True}
        original_amount = float(local_order[0].get("amount_rub") or 0)
        if (original.get("id") != payment_id or original.get("status") != "succeeded" or original.get("paid") is not True
                or not item or refund_uid <= 0 or original_amount <= 0
                or not _money_matches(original.get("amount"), original_amount)):
            return {"ok": True, "ignored": True}
        if not _money_matches(refund.get("amount"), original_amount):
            refund_amount = refund.get("amount") or {}
            try:
                if str(refund_amount.get("currency") or "").upper() != "RUB":
                    return {"ok": True, "ignored": True}
                refund_value = float(Decimal(str(refund_amount.get("value"))).quantize(Decimal("0.01")))
                if refund_value <= 0 or refund_value > original_amount:
                    return {"ok": True, "ignored": True}
            except (InvalidOperation, TypeError, ValueError):
                return {"ok": True, "ignored": True}
        else:
            refund_value = original_amount
        refunded_total = await asyncio.to_thread(
            _record_yookassa_refund, refund_id, payment_id, refund_value
        )
        if refunded_total > original_amount + 0.001:
            # Never automatically reverse an entitlement when the provider's
            # cumulative refund ledger exceeds the captured payment amount.
            await adb_log(
                "ERROR", "yookassa_refund_total_exceeds_payment",
                f"payment={payment_id}; total={refunded_total:.2f}; original={original_amount:.2f}",
                refund_uid,
            )
            await asyncio.to_thread(_update_yookassa_order_status, payment_id, "refund_review")
            return {"ok": True, "refund_review": True, "refunded_total": refunded_total}
        if refunded_total + 0.001 < original_amount:
            await adb_log(
                "WARNING", "yookassa_partial_refund_review",
                f"refund={refund_id}; payment={payment_id}; total={refunded_total:.2f}",
                refund_uid,
            )
            await asyncio.to_thread(_update_yookassa_order_status, payment_id, "partial_refund_review")
            return {"ok": True, "partial_refund_review": True, "refunded_total": refunded_total}
        # A refund event can race ahead of the payment.succeeded webhook. In that
        # case, persist the verified payment first, then reverse it in the same
        # idempotent ledger flow without sending a misleading purchase notification.
        existing_payment = await arun(
            "SELECT charge_id FROM payments WHERE charge_id=? LIMIT 1", (f"yk:{payment_id}",)
        )
        if not existing_payment:
            await asyncio.to_thread(get_user, refund_uid)
            await asyncio.to_thread(
                credit_payment, refund_uid, str(metadata.get("item_id")), f"yk:{payment_id}",
                0, original_amount, "yookassa", "succeeded", metadata
            )
        finalized = await asyncio.to_thread(finalize_yookassa_refund, payment_id)
        return {"ok": True, "refunded": finalized, "payment_id": payment_id}

    payment_id = (obj or {}).get("id") if isinstance(obj, dict) else None
    if event_type != "payment.succeeded" or not isinstance(payment_id, str):
        return {"ok": True, "ignored": True}
    payment_id = payment_id.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", payment_id):
        return {"ok": True, "ignored": True}
    verified = await _fetch_yookassa_payment(payment_id)
    valid, newly_credited = await _credit_verified_yookassa(payment_id, verified)
    if not valid:
        log.warning("YooKassa webhook ignored: verified payment failed metadata/amount checks (%s)", payment_id)
        await adb_log("WARNING", "yookassa_webhook_validation_failed", payment_id)
        return {"ok": True, "ignored": True}
    return {"ok": True, "credited": newly_credited, "payment_id": payment_id}


@app.get("/api/admin/stats")
async def admin_stats(force: int = 0, init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    global _admin_stats_cache
    now_ts = int(time.time())
    if not force and _admin_stats_cache and (now_ts - _admin_stats_cache[0] < 30):
        return _admin_stats_cache[1]

    today_str = date.today().isoformat()
    cur_month = _current_month_str()
    u_agg = (
        await arun(
            "SELECT "
            "COUNT(*) AS total_users, "
            "COUNT(*) FILTER (WHERE pro_until > ?) AS active_pro, "
            "COUNT(*) FILTER (WHERE created_at >= ?) AS new_24h, "
            "COUNT(*) FILTER (WHERE created_at >= ?) AS new_7d, "
            "COUNT(*) FILTER (WHERE last_seen >= ?) AS active_24h, "
            "COUNT(*) FILTER (WHERE last_seen >= ?) AS active_7d, "
            "COUNT(*) FILTER (WHERE COALESCE(last_seen, 0) < ?) AS inactive_7d, "
            "COUNT(*) FILTER (WHERE COALESCE(last_seen, 0) < ?) AS inactive_30d, "
            "COALESCE(SUM(ai_n) FILTER (WHERE ai_day = ?), 0) AS ai_today, "
            "COALESCE(SUM(pro_month_used) FILTER (WHERE pro_month = ?), 0) + "
            "COALESCE(SUM(trial_used) FILTER (WHERE trial_month = ?), 0) AS ai_month "
            "FROM users",
            (
                now_ts,
                now_ts - 86400,
                now_ts - 7 * 86400,
                now_ts - 86400,
                now_ts - 7 * 86400,
                now_ts - 7 * 86400,
                now_ts - 30 * 86400,
                today_str,
                cur_month,
                cur_month,
            ),
        )
    )[0]

    p_agg = (
        await arun(
            "SELECT "
            "COUNT(*) AS total_payments, "
            "COALESCE(SUM(amount_rub), 0) AS total_rub, "
            "COALESCE(SUM(stars), 0) AS total_stars, "
            "COALESCE(SUM(amount_rub) FILTER (WHERE ts >= ?), 0) AS rub_30d, "
            "COALESCE(SUM(stars) FILTER (WHERE ts >= ?), 0) AS stars_30d, "
            "(SELECT COALESCE(SUM(amount_rub),0) FROM payment_refunds "
            " WHERE status='succeeded' AND currency='RUB') AS total_refunds_rub, "
            "(SELECT COALESCE(SUM(amount_rub),0) FROM payment_refunds "
            " WHERE status='succeeded' AND currency='RUB' AND created_at >= ?) AS refunds_30d "
            "FROM payments WHERE status IN ('succeeded','refunded','refund_review') AND provider <> 'manual'",
            (now_ts - 30 * 86400, now_ts - 30 * 86400, now_ts - 30 * 86400),
        )
    )[0]

    req_agg = (
        await arun("SELECT COUNT(*) FILTER (WHERE status IN ('new','in_progress')) AS open_requests FROM support_requests")
    )[0]
    log_agg = (
        await arun(
            "SELECT COUNT(*) AS total_logs, COUNT(*) FILTER (WHERE level='ERROR' AND ts >= ?) AS errors_24h FROM bot_logs",
            (now_ts - 86400,),
        )
    )[0]

    start_7d = now_ts - 6 * 86400
    pay_rows = await arun(
        "SELECT TO_CHAR(TO_TIMESTAMP(ts) AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS d, "
        "COUNT(*) AS cnt, COALESCE(SUM(amount_rub), 0) AS rub, COALESCE(SUM(stars), 0) AS stars "
        "FROM payments WHERE status IN ('succeeded','refunded','refund_review') AND provider <> 'manual' AND ts >= ? GROUP BY d ORDER BY d",
        (start_7d,),
    )
    by_day = {r["d"]: r for r in pay_rows}
    daily_chart = []
    for i in range(7):
        ds = (date.today() - timedelta(days=6 - i)).isoformat()
        row = by_day.get(ds) or {}
        daily_chart.append({
            "day": ds,
            "count": int(row.get("cnt") or 0),
            "rub": float(row.get("rub") or 0),
            "stars": int(row.get("stars") or 0),
        })

    res = {
        **{k: int(u_agg[k] or 0) for k in ("total_users", "active_pro", "new_24h", "new_7d", "active_24h", "active_7d", "inactive_7d", "inactive_30d", "ai_today", "ai_month")},
        "total_payments": int(p_agg["total_payments"] or 0),
        "total_rub": float(p_agg["total_rub"] or 0),
        "total_stars": int(p_agg["total_stars"] or 0),
        "total_refunds_rub": float(p_agg["total_refunds_rub"] or 0),
        "net_total_rub": float(p_agg["total_rub"] or 0) - float(p_agg["total_refunds_rub"] or 0),
        "rub_30d": float(p_agg["rub_30d"] or 0),
        "refunds_30d": float(p_agg["refunds_30d"] or 0),
        "net_rub_30d": float(p_agg["rub_30d"] or 0) - float(p_agg["refunds_30d"] or 0),
        "stars_30d": int(p_agg["stars_30d"] or 0),
        "open_requests": int(req_agg["open_requests"] or 0),
        "total_logs": int(log_agg["total_logs"] or 0),
        "errors_24h": int(log_agg["errors_24h"] or 0),
        "log_retention_days": LOG_RETENTION_DAYS,
        **(lambda e24: {
            "entries_24h": int(e24["c"] or 0),
            "avg_entry_kcal": float(e24["a"] or 0),
        })((await arun("SELECT COUNT(*) AS c, COALESCE(AVG(kcal), 0) AS a FROM entries WHERE ts >= ?", ((now_ts - 86400) * 1000,)))[0]),
        "daily_chart": daily_chart,
    }
    _admin_stats_cache = (now_ts, res)
    return res


@app.get("/api/admin/ai-usage")
async def admin_ai_usage(init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    global _ai_usage_admin_cache
    now = int(time.time())
    if _ai_usage_admin_cache and now - _ai_usage_admin_cache[0] < 30:
        return _ai_usage_admin_cache[1]
    rows = await arun(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(prompt_tokens),0) AS prompt_tokens, "
        "COALESCE(SUM(completion_tokens),0) AS completion_tokens, COALESCE(SUM(total_tokens),0) AS total_tokens, "
        "COALESCE(AVG(duration_ms),0) AS avg_ms, COUNT(*) FILTER (WHERE success=0) AS errors, "
        "COALESCE(SUM(estimated_cost_usd) FILTER (WHERE cost_source='proxyapi_qwen_configured_rates'),0) AS estimated_cost_usd, "
        "COUNT(*) FILTER (WHERE cost_source <> 'proxyapi_qwen_configured_rates') AS unpriced_calls, "
        "COUNT(*) FILTER (WHERE cost_source='proxyapi_qwen_configured_rates') AS priced_calls, "
        "COUNT(DISTINCT uid) FILTER (WHERE uid > 0) AS ai_users "
        "FROM ai_usage WHERE ts>=?", (now - 30 * 86400,)
    )
    today = await arun(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS tokens, "
        "COALESCE(SUM(estimated_cost_usd) FILTER (WHERE cost_source='proxyapi_qwen_configured_rates'),0) AS estimated_cost_usd, "
        "COUNT(*) FILTER (WHERE cost_source <> 'proxyapi_qwen_configured_rates') AS unpriced_calls "
        "FROM ai_usage WHERE ts>=?", (now - (now % 86400),)
    )
    by_task = await arun(
        "SELECT task, provider, COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS tokens, "
        "COALESCE(AVG(duration_ms),0) AS avg_ms, "
        "COALESCE(SUM(estimated_cost_usd) FILTER (WHERE cost_source='proxyapi_qwen_configured_rates'),0) AS estimated_cost_usd, "
        "COUNT(*) FILTER (WHERE cost_source <> 'proxyapi_qwen_configured_rates') AS unpriced_calls "
        "FROM ai_usage WHERE ts>=? GROUP BY task, provider ORDER BY tokens DESC LIMIT 12",
        (now - 30 * 86400,)
    )
    relay_window_rows = await arun(
        "SELECT COUNT(*) AS calls, COUNT(*) FILTER (WHERE success=0) AS errors, "
        "COALESCE(AVG(duration_ms),0) AS avg_ms, MAX(ts) FILTER (WHERE success=0) AS last_error_ts "
        "FROM ai_usage WHERE provider='AI Relay' AND ts>=?",
        (now - 86400,)
    )
    relay_recent_errors = await arun(
        "SELECT ts,task,model,duration_ms FROM ai_usage "
        "WHERE provider='AI Relay' AND success=0 AND ts>=? ORDER BY ts DESC LIMIT 10",
        (now - 7 * 86400,)
    )
    month_budget_rows = await arun(
        "SELECT spend_limit_usd,spend_reserved_usd,spend_actual_usd FROM ai_global_budget WHERE month_key=?",
        (_current_month_str(),),
    )
    daily_budget_rows = await arun(
        "SELECT spend_limit_usd,spend_reserved_usd,spend_actual_usd FROM ai_daily_budget WHERE day_key=?",
        (_today_moscow_str(),),
    )
    credit_rows = await arun(
        "SELECT COUNT(*) AS periods,COALESCE(SUM(credits_granted),0) AS credits_granted,"
        "COALESCE(SUM(credits_used),0) AS credits_used,COALESCE(SUM(spend_reserved_usd),0) AS spend_reserved_usd,"
        "COALESCE(SUM(spend_actual_usd),0) AS spend_actual_usd "
        "FROM ai_periods WHERE ends_at>? AND starts_at<?",
        (now, now),
    )
    with _ai_cache_lock:
        cache_stats = dict(_ai_cache_counters)
    calls_30d = int(rows[0]["calls"] or 0)
    total_tokens_30d = int(rows[0]["total_tokens"] or 0)
    errors_30d = int(rows[0]["errors"] or 0)
    cache_total = int(cache_stats["hits"]) + int(cache_stats["misses"])
    relay_window = relay_window_rows[0] if relay_window_rows else {}
    relay_calls_24h = int(relay_window.get("calls") or 0)
    relay_errors_24h = int(relay_window.get("errors") or 0)
    relay_error_rate_24h = round(relay_errors_24h / relay_calls_24h * 100, 1) if relay_calls_24h else 0.0
    relay_status = (
        "degraded" if relay_errors_24h >= 3 and relay_error_rate_24h >= 20
        else "watch" if relay_errors_24h > 0
        else "ok"
    )
    result = {
        "relay_monitoring": {
            "window_hours": 24,
            "status": relay_status,
            "calls": relay_calls_24h,
            "errors": relay_errors_24h,
            "error_rate_pct": relay_error_rate_24h,
            "avg_ms": round(float(relay_window.get("avg_ms") or 0)),
            "last_error_ts": int(relay_window.get("last_error_ts") or 0),
            "recent_errors": [
                {"ts": int(x.get("ts") or 0), "task": str(x.get("task") or ""), "model": str(x.get("model") or ""), "duration_ms": int(x.get("duration_ms") or 0)}
                for x in relay_recent_errors
            ],
            "threshold": {"degraded_errors_min": 3, "degraded_error_rate_pct": 20},
        },
        "cache_hits_since_restart": int(cache_stats["hits"]),
        "cache_misses_since_restart": int(cache_stats["misses"]),
        "cache_hit_rate_pct": round(int(cache_stats["hits"]) / cache_total * 100, 1) if cache_total else 0.0,
        "avg_tokens_per_call": round(total_tokens_30d / calls_30d) if calls_30d else 0,
        "error_rate_pct": round(errors_30d / calls_30d * 100, 1) if calls_30d else 0.0,
        "free_monthly_limit": _get_admin_int_setting("free_monthly_limit", FREE_MONTHLY_LIMIT),
        "free_mealplan_uses_ai": False,
        "period_days": 30,
        "calls_30d": calls_30d,
        "prompt_tokens_30d": int(rows[0]["prompt_tokens"] or 0),
        "completion_tokens_30d": int(rows[0]["completion_tokens"] or 0),
        "total_tokens_30d": total_tokens_30d,
        "avg_ms_30d": round(float(rows[0]["avg_ms"] or 0)),
        "errors_30d": errors_30d,
        "priced_calls_30d": int(rows[0]["priced_calls"] or 0),
        "unpriced_calls_30d": int(rows[0]["unpriced_calls"] or 0),
        "unpriced_calls_today": int(today[0]["unpriced_calls"] or 0),
        "calls_today": int(today[0]["calls"] or 0),
        "tokens_today": int(today[0]["tokens"] or 0),
        "estimated_cost_today_usd": round(float(today[0]["estimated_cost_usd"] or 0), 6),
        "estimated_cost_30d_usd": round(float(rows[0]["estimated_cost_usd"] or 0), 6),
        "ai_users_30d": int(rows[0]["ai_users"] or 0),
        "weighted_credit_periods": int(credit_rows[0]["periods"] or 0),
        "weighted_credits_granted": int(credit_rows[0]["credits_granted"] or 0),
        "weighted_credits_used": int(credit_rows[0]["credits_used"] or 0),
        "weighted_spend_reserved_usd": round(float(credit_rows[0]["spend_reserved_usd"] or 0), 6),
        "weighted_spend_charged_usd": round(float(credit_rows[0]["spend_actual_usd"] or 0), 6),
        "global_budget_limit_usd": round(float(month_budget_rows[0]["spend_limit_usd"] or 0), 6) if month_budget_rows else float(GLOBAL_MONTHLY_SPEND_USD),
        "global_budget_reserved_usd": round(float(month_budget_rows[0]["spend_reserved_usd"] or 0), 6) if month_budget_rows else 0.0,
        "global_budget_charged_usd": round(float(month_budget_rows[0]["spend_actual_usd"] or 0), 6) if month_budget_rows else 0.0,
        "global_daily_budget_limit_usd": round(float(daily_budget_rows[0]["spend_limit_usd"] or 0), 6) if daily_budget_rows else _get_admin_float_setting("global_daily_budget_usd", 2.78),
        "global_daily_budget_reserved_usd": round(float(daily_budget_rows[0]["spend_reserved_usd"] or 0), 6) if daily_budget_rows else 0.0,
        "global_daily_budget_charged_usd": round(float(daily_budget_rows[0]["spend_actual_usd"] or 0), 6) if daily_budget_rows else 0.0,
        "average_cost_per_user_usd": round(
            float(rows[0]["estimated_cost_usd"] or 0) /
            max(1, int(rows[0]["ai_users"] or 0)), 6
        ),
        "by_task": [{"task": x["task"], "provider": x["provider"], "calls": int(x["calls"] or 0), "tokens": int(x["tokens"] or 0), "avg_ms": round(float(x["avg_ms"] or 0)), "estimated_cost_usd": round(float(x["estimated_cost_usd"] or 0), 6), "unpriced_calls": int(x["unpriced_calls"] or 0)} for x in by_task],
    }
    top_users = await arun(
        "SELECT a.uid,COALESCE(u.username,'') AS username,COUNT(*) AS calls,"
        "COALESCE(SUM(a.total_tokens),0) AS tokens,COALESCE(AVG(a.duration_ms),0) AS avg_ms,"
        "COALESCE(SUM(a.estimated_cost_usd) FILTER (WHERE a.cost_source='proxyapi_qwen_configured_rates'),0) AS estimated_cost_usd,"
        "COUNT(*) FILTER (WHERE a.cost_source <> 'proxyapi_qwen_configured_rates') AS unpriced_calls,"
        "COUNT(*) FILTER (WHERE a.success=0) AS errors "
        "FROM ai_usage a LEFT JOIN users u ON u.id=a.uid "
        "WHERE a.ts>=? AND a.uid>0 GROUP BY a.uid,u.username ORDER BY estimated_cost_usd DESC,calls DESC LIMIT 10",
        (now - 30 * 86400,),
    )
    recent_activity = await arun(
        "SELECT a.ts,COALESCE(u.username,'') AS username,a.task,a.provider,a.model,a.duration_ms,"
        "a.success,a.total_tokens,"
        "CASE WHEN a.cost_source='proxyapi_qwen_configured_rates' THEN a.estimated_cost_usd ELSE 0 END AS estimated_cost_usd,"
        "a.cost_source "
        "FROM ai_usage a LEFT JOIN users u ON u.id=a.uid "
        "WHERE a.ts>=? ORDER BY a.ts DESC LIMIT 20",
        (now - 7 * 86400,),
    )
    result["top_users"] = [{
        "username": x.get("username") or "",
        "calls": int(x["calls"] or 0), "tokens": int(x["tokens"] or 0),
        "avg_ms": round(float(x["avg_ms"] or 0)),
        "estimated_cost_usd": round(float(x["estimated_cost_usd"] or 0), 6),
        "unpriced_calls": int(x["unpriced_calls"] or 0),
        "errors": int(x["errors"] or 0),
    } for x in top_users]
    result["recent_activity"] = [{
        "ts": int(x["ts"] or 0), "username": x.get("username") or "",
        "task": x["task"], "provider": x["provider"], "model": x.get("model") or "",
        "duration_ms": int(x["duration_ms"] or 0), "success": bool(x["success"]),
        "total_tokens": int(x["total_tokens"] or 0),
        "estimated_cost_usd": round(float(x["estimated_cost_usd"] or 0), 6),
        "cost_source": str(x.get("cost_source") or "unpriced"),
    } for x in recent_activity]
    _ai_usage_admin_cache = (now, result)
    return result


@app.get("/api/admin/users")
async def admin_users(
    q: str = "", filter: str = "all", limit: int = 30, offset: int = 0, init_data: str = "", x_init_data: str = Header(default="")
):
    require_admin(x_init_data or init_data)
    lim = max(1, min(int(limit or 30), 100))
    off = max(0, int(offset or 0))
    now_ts = int(time.time())
    where = ["1=1"]
    params: list = []

    if filter == "pro":
        where.append("pro_until > ?")
        params.append(now_ts)
    elif filter == "free":
        where.append("COALESCE(pro_until, 0) <= ?")
        params.append(now_ts)
    elif filter == "expiring_7d":
        where.append("pro_until > ? AND pro_until <= ?")
        params.extend([now_ts, now_ts + 7 * 86400])
    elif filter == "new_7d":
        where.append("created_at >= ?")
        params.append(now_ts - 7 * 86400)
    elif filter == "blocked":
        where.append("COALESCE(is_blocked,0) = 1")
    elif filter == "credits":
        where.append("(COALESCE(extra_ai_credits,0) > 0 OR COALESCE(mealplan_credits,0) > 0)")
    elif filter == "active_24h":
        where.append("COALESCE(last_seen, 0) >= ?")
        params.append(now_ts - 86400)
    elif filter == "active_7d":
        where.append("COALESCE(last_seen, 0) >= ?")
        params.append(now_ts - 7 * 86400)
    elif filter == "inactive_7d":
        where.append("COALESCE(last_seen, 0) < ?")
        params.append(now_ts - 7 * 86400)
    elif filter == "inactive_30d":
        where.append("COALESCE(last_seen, 0) < ?")
        params.append(now_ts - 30 * 86400)

    raw_q = (q or "").strip()
    if raw_q:
        if raw_q.lstrip("-").isdigit():
            where.append("(id = ? OR LOWER(username) LIKE ? OR LOWER(name) LIKE ?)")
            params.extend([int(raw_q), f"%{raw_q.lower()}%", f"%{raw_q.lower()}%"])
        else:
            clean_q = raw_q.lstrip("@").lower()
            where.append("(LOWER(username) LIKE ? OR LOWER(name) LIKE ?)")
            params.extend([f"%{clean_q}%", f"%{clean_q}%"])

    where_sql = " AND ".join(where)
    total = (await arun(f"SELECT COUNT(*) AS c FROM users WHERE {where_sql}", tuple(params)))[0]["c"]
    rows = await arun(
        f"SELECT * FROM users WHERE {where_sql} ORDER BY last_seen DESC, id DESC LIMIT ? OFFSET ?",
        tuple([*params, lim, off]),
    )
    return {"total": int(total or 0), "users": [_serialize_admin_user(r) for r in rows]}


class AdminSubActionReq(BaseModel):
    target: str = Field(min_length=1, max_length=80)
    action: Literal["grant_pro", "revoke_pro", "add_credits", "set_credits", "add_mealplan", "reset_limits", "block_user", "unblock_user", "set_ai_limits"]
    days: int = Field(30, ge=1, le=3650)
    amount: int = Field(0, ge=-10000, le=10000)
    free_limit: int | None = Field(default=None, ge=0, le=10000)
    pro_limit: int | None = Field(default=None, ge=0, le=10000)
    notify: bool = True


@app.post("/api/admin/users/action")
async def admin_user_action(r: AdminSubActionReq, init_data: str = "", x_init_data: str = Header(default="")):
    admin = require_admin(x_init_data or init_data)
    u = await asyncio.to_thread(_find_user_by_target, r.target)
    if not u:
        raise HTTPException(404, f"Пользователь «{r.target}» не найден. Он должен хотя бы раз запустить бота.")

    uid = int(u["id"])
    now_ts = int(time.time())
    notify_msg = ""
    log_detail = ""

    if r.action == "grant_pro":
        current_until = int(u.get("pro_until") or 0)
        current_start = int(u.get("pro_started_at") or 0)
        new_start = current_start if current_until > now_ts and current_start > 0 else now_ts
        new_until = int(max(now_ts, current_until) + r.days * 86400)
        await arun("UPDATE users SET pro_until=?,pro_started_at=?,pro_exp_warn_3d=0,pro_exp_warn_0d=0 WHERE id=?", (new_until, new_start, uid))
        dt_str = datetime.fromtimestamp(new_until, tz=timezone.utc).strftime("%d.%m.%Y")
        notify_msg = f"👑 Администратор активировал вам подписку <b>SnapEat Pro</b> на {r.days} дн. (до {dt_str})!"
        log_detail = f"grant_pro +{r.days}d -> {dt_str}"
    elif r.action == "revoke_pro":
        await arun("UPDATE users SET pro_until=0,pro_started_at=0 WHERE id=?", (uid,))
        notify_msg = "ℹ️ Ваша подписка SnapEat Pro была отключена администратором."
        log_detail = "revoke_pro"
    elif r.action == "add_credits":
        new_c = max(0, int(u.get("extra_ai_credits") or 0) + r.amount)
        await arun("UPDATE users SET extra_ai_credits=? WHERE id=?", (new_c, uid))
        if r.amount > 0:
            notify_msg = f"🎁 Вам начислено +{r.amount} бонусных AI-кредитов! Текущий баланс: {new_c}."
        log_detail = f"add_credits {r.amount:+d} (now {new_c})"
    elif r.action == "set_credits":
        new_c = max(0, r.amount)
        await arun("UPDATE users SET extra_ai_credits=? WHERE id=?", (new_c, uid))
        log_detail = f"set_credits -> {new_c}"
    elif r.action == "add_mealplan":
        new_m = max(0, int(u.get("mealplan_credits") or 0) + r.amount)
        await arun("UPDATE users SET mealplan_credits=? WHERE id=?", (new_m, uid))
        if r.amount > 0:
            notify_msg = f"🥗 Вам начислено +{r.amount} билетов на ИИ-рацион! Текущий баланс: {new_m}."
        log_detail = f"add_mealplan {r.amount:+d} (now {new_m})"
    elif r.action == "reset_limits":
        await arun("UPDATE users SET trial_used=0, ai_n=0, ai_day='', pro_month_used=0, free_mealplan_used=0 WHERE id=?", (uid,))
        log_detail = "reset_limits"
    elif r.action == "block_user":
        await arun("UPDATE users SET is_blocked=1 WHERE id=?", (uid,))
        notify_msg = "⛔ Доступ к SnapEat временно ограничен администрацией."
        log_detail = "block_user"
    elif r.action == "unblock_user":
        await arun("UPDATE users SET is_blocked=0 WHERE id=?", (uid,))
        notify_msg = "✅ Доступ к SnapEat восстановлен."
        log_detail = "unblock_user"
    elif r.action == "set_ai_limits":
        if r.free_limit is None or r.pro_limit is None:
            raise HTTPException(400, "Укажите оба лимита: Free и Premium.")
        await arun("UPDATE users SET free_ai_limit_override=?, pro_ai_limit_override=? WHERE id=?", (r.free_limit, r.pro_limit, uid))
        log_detail = f"set_ai_limits free={r.free_limit} premium={r.pro_limit}"

    global _admin_stats_cache
    _admin_stats_cache = None
    await arun(
        "INSERT INTO admin_actions(ts, admin_id, target_uid, action, details) VALUES(?,?,?,?,?)",
        (now_ts, int(admin["id"]), uid, r.action, log_detail[:300]),
    )
    await adb_log("INFO", "admin_user_action", f"admin={admin['id']} -> @{u.get('username') or uid}: {log_detail}", uid)

    if r.notify and notify_msg:
        try:
            await bot.send_message(uid, notify_msg, parse_mode="HTML")
        except Exception as e:
            log.warning("Failed to notify user %s after admin action: %s", uid, _err(e))

    updated = (await arun("SELECT * FROM users WHERE id=?", (uid,)))[0]
    return {"ok": True, "user": _serialize_admin_user(updated)}


class AdminBroadcastReq(BaseModel):
    audience: Literal["all", "pro", "free", "inactive_7d", "inactive_30d", "new_7d", "expiring_7d"] = "all"
    message: str = Field(min_length=3, max_length=2000)
    photo_url: str = Field("", max_length=1000)
    button_text: str = Field("", max_length=64)
    button_url: str = Field("", max_length=1000)
    scheduled_at: int = Field(0, ge=0)


def _broadcast_markup(button_text: str = "", button_url: str = ""):
    buttons = []
    if button_text and button_url:
        buttons.append(InlineKeyboardButton(text=button_text[:64], url=button_url))
    if BASE_URL:
        buttons.append(InlineKeyboardButton(text="🥗 Открыть SnapEat", web_app=WebAppInfo(url=BASE_URL)))
    return InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else None


async def _run_broadcast_job(job_id: str, admin_id: int, audience: str, raw_message: str, photo_url: str = "", button_text: str = "", button_url: str = ""):
    job = _broadcast_jobs.get(job_id)
    if not job:
        return
    now_ts = int(time.time())
    try:
        if audience == "pro":
            rows = await arun("SELECT id FROM users WHERE pro_until > ? ORDER BY id", (now_ts,))
        elif audience == "free":
            rows = await arun("SELECT id FROM users WHERE COALESCE(pro_until, 0) <= ? ORDER BY id", (now_ts,))
        elif audience == "inactive_7d":
            rows = await arun("SELECT id FROM users WHERE COALESCE(last_seen,0) < ? ORDER BY id", (now_ts - 7 * 86400,))
        elif audience == "inactive_30d":
            rows = await arun("SELECT id FROM users WHERE COALESCE(last_seen,0) < ? ORDER BY id", (now_ts - 30 * 86400,))
        elif audience == "new_7d":
            rows = await arun("SELECT id FROM users WHERE created_at >= ? ORDER BY id", (now_ts - 7 * 86400,))
        elif audience == "expiring_7d":
            rows = await arun("SELECT id FROM users WHERE pro_until > ? AND pro_until <= ? ORDER BY id", (now_ts, now_ts + 7 * 86400,))
        else:
            rows = await arun("SELECT id FROM users ORDER BY id")
        job["total"] = len(rows)
        await arun("UPDATE broadcast_campaigns SET total=?, status='running', started_at=? WHERE job_id=?", (len(rows), int(time.time()), job_id))
        safe_msg = html.escape(raw_message.strip())
        kb = _broadcast_markup(button_text, button_url)
        for row in rows:
            uid = int(row["id"])
            for _attempt in range(2):
                try:
                    if photo_url:
                        await bot.send_photo(uid, photo=photo_url, caption=safe_msg, parse_mode="HTML", reply_markup=kb)
                    else:
                        await bot.send_message(uid, safe_msg, parse_mode="HTML", reply_markup=kb)
                    job["sent"] += 1
                    break
                except TelegramRetryAfter as ra:
                    wait_s = min(float(getattr(ra, "retry_after", 2) or 2) + 0.2, 15.0)
                    await asyncio.sleep(wait_s)
                except Exception as send_exc:
                    err_text = str(send_exc).lower()
                    if "blocked by the user" in err_text or "bot was blocked" in err_text or "user is deactivated" in err_text:
                        job["blocked"] += 1
                    else:
                        job["failed"] += 1
                    break
            job["processed"] += 1
            await asyncio.sleep(0.035)
        job["status"] = "completed"
        job["finished_at"] = int(time.time())
        await arun("UPDATE broadcast_campaigns SET status='completed', total=?, processed=?, sent=?, failed=?, blocked=?, finished_at=? WHERE job_id=?",
                   (job["total"], job["processed"], job["sent"], job["failed"], job["blocked"], job["finished_at"], job_id))
        await adb_log(
            "INFO",
            "admin_broadcast",
            f"admin={admin_id} aud={audience} sent={job['sent']} failed={job['failed']}/{job['total']}",
            admin_id,
        )
    except Exception as e:
        job["status"] = "error"
        job["error"] = _err(e)
        job["finished_at"] = int(time.time())
        await arun("UPDATE broadcast_campaigns SET status='error', processed=?, sent=?, failed=?, blocked=?, error=?, finished_at=? WHERE job_id=?",
                   (job["processed"], job["sent"], job["failed"], job["blocked"], job["error"][:500], job["finished_at"], job_id))
        await adb_log("ERROR", "admin_broadcast_err", _err(e), admin_id)


@app.get("/api/admin/broadcast/preview")
async def admin_broadcast_preview(audience: str = "all", init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    now_ts = int(time.time())
    if audience == "pro":
        cnt = (await arun("SELECT COUNT(*) AS c FROM users WHERE pro_until > ?", (now_ts,)))[0]["c"]
    elif audience == "free":
        cnt = (await arun("SELECT COUNT(*) AS c FROM users WHERE COALESCE(pro_until, 0) <= ?", (now_ts,)))[0]["c"]
    elif audience == "inactive_7d":
        cnt = (await arun("SELECT COUNT(*) AS c FROM users WHERE COALESCE(last_seen,0) < ?", (now_ts - 7 * 86400,)))[0]["c"]
    elif audience == "inactive_30d":
        cnt = (await arun("SELECT COUNT(*) AS c FROM users WHERE COALESCE(last_seen,0) < ?", (now_ts - 30 * 86400,)))[0]["c"]
    elif audience == "new_7d":
        cnt = (await arun("SELECT COUNT(*) AS c FROM users WHERE created_at >= ?", (now_ts - 7 * 86400,)))[0]["c"]
    elif audience == "expiring_7d":
        cnt = (await arun("SELECT COUNT(*) AS c FROM users WHERE pro_until > ? AND pro_until <= ?", (now_ts, now_ts + 7 * 86400)))[0]["c"]
    else:
        cnt = (await arun("SELECT COUNT(*) AS c FROM users"))[0]["c"]
    return {"audience": audience, "count": int(cnt or 0)}



@app.post("/api/admin/broadcast/test")
async def admin_broadcast_test(r: AdminBroadcastReq, init_data: str = "", x_init_data: str = Header(default="")):
    admin = require_admin(x_init_data or init_data)
    if r.photo_url and not r.photo_url.strip().lower().startswith(("https://", "http://")):
        raise HTTPException(400, "Ссылка на фото должна начинаться с http:// или https://")
    if r.button_url and not r.button_url.strip().lower().startswith(("https://", "http://")):
        raise HTTPException(400, "Ссылка кнопки должна начинаться с http:// или https://")
    if bool(r.button_text.strip()) != bool(r.button_url.strip()):
        raise HTTPException(400, "Для кнопки укажите и текст, и ссылку")
    safe_msg = html.escape(r.message.strip())
    markup = _broadcast_markup(r.button_text, r.button_url)
    try:
        if r.photo_url:
            await bot.send_photo(int(admin["id"]), photo=r.photo_url, caption=safe_msg, parse_mode="HTML", reply_markup=markup)
        else:
            await bot.send_message(int(admin["id"]), safe_msg, parse_mode="HTML", reply_markup=markup)
    except Exception as exc:
        raise HTTPException(502, f"Тестовая отправка не удалась: {_err(exc)}")
    await adb_log("INFO", "admin_broadcast_test", f"admin={admin['id']} photo={bool(r.photo_url)}", int(admin["id"]))
    return {"ok": True}


@app.get("/api/admin/broadcast/status")
async def admin_broadcast_status(job_id: str = "", init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    if job_id and job_id in _broadcast_jobs:
        return {"job": _broadcast_jobs[job_id]}
    if job_id:
        rows = await arun("SELECT * FROM broadcast_campaigns WHERE job_id=? LIMIT 1", (job_id,))
        return {"job": rows[0] if rows else None}
    latest = next(reversed(list(_broadcast_jobs.values())), None)
    if latest:
        return {"job": latest}
    rows = await arun("SELECT * FROM broadcast_campaigns ORDER BY scheduled_at DESC LIMIT 1")
    return {"job": rows[0] if rows else None}


@app.post("/api/admin/broadcast")
async def admin_broadcast(r: AdminBroadcastReq, init_data: str = "", x_init_data: str = Header(default="")):
    admin = require_admin(x_init_data or init_data)
    if r.photo_url and not r.photo_url.strip().lower().startswith(("https://", "http://")):
        raise HTTPException(400, "Ссылка на фото должна начинаться с http:// или https://")
    if r.button_url and not r.button_url.strip().lower().startswith(("https://", "http://")):
        raise HTTPException(400, "Ссылка кнопки должна начинаться с http:// или https://")
    if bool(r.button_text.strip()) != bool(r.button_url.strip()):
        raise HTTPException(400, "Для кнопки укажите и текст, и ссылку")
    now_ts = int(time.time())
    if r.scheduled_at and r.scheduled_at > now_ts + 30 * 86400:
        raise HTTPException(400, "Нельзя планировать рассылку дальше чем на 30 дней")
    scheduled = r.scheduled_at > now_ts + 30
    job_id = uuid.uuid4().hex[:12]
    status = "scheduled" if scheduled else "running"
    job = {
        "job_id": job_id,
        "audience": r.audience,
        "status": status,
        "total": 0,
        "processed": 0,
        "sent": 0,
        "failed": 0,
        "blocked": 0,
        "started_at": 0 if scheduled else now_ts,
        "finished_at": 0,
        "scheduled_at": int(r.scheduled_at or now_ts),
        "error": "",
    }
    await arun(
        "INSERT INTO broadcast_campaigns(job_id,admin_id,audience,message,photo_url,button_text,button_url,scheduled_at,status,started_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (job_id, int(admin["id"]), r.audience, r.message, r.photo_url, r.button_text, r.button_url,
         int(r.scheduled_at or now_ts), status, job["started_at"]),
    )
    _broadcast_jobs[job_id] = job
    _prune_broadcast_jobs()
    if not scheduled:
        asyncio.create_task(_run_broadcast_job(job_id, int(admin["id"]), r.audience, r.message, r.photo_url, r.button_text, r.button_url))
    await adb_log("INFO", "admin_broadcast_created", f"admin={admin['id']} audience={r.audience} status={status} job={job_id}", int(admin["id"]))
    return {"ok": True, "job_id": job_id, "job": job, "sent": 0, "failed": 0}


@app.get("/api/admin/payments")
async def admin_payments(q: str = "", limit: int = 40, offset: int = 0, init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    lim = max(1, min(int(limit or 40), 100))
    off = max(0, int(offset or 0))
    where = ["1=1"]
    params: list = []
    raw_q = (q or "").strip()
    if raw_q:
        if raw_q.lstrip("-").isdigit():
            where.append("(p.uid = ? OR p.charge_id LIKE ?)")
            params.extend([int(raw_q), f"%{raw_q}%"])
        else:
            cq = raw_q.lstrip("@").lower()
            where.append(
                "(LOWER(COALESCE(u.username,'')) LIKE ? OR LOWER(COALESCE(u.name,'')) LIKE ? "
                "OR LOWER(p.item_id) LIKE ? OR LOWER(p.charge_id) LIKE ?)"
            )
            params.extend([f"%{cq}%", f"%{cq}%", f"%{cq}%", f"%{cq}%"])
    w_sql = " AND ".join(where)
    rows = await arun(
        f"SELECT p.*, COALESCE(u.username,'') AS username, COALESCE(u.name,'') AS user_name "
        f"FROM payments p LEFT JOIN users u ON u.id = p.uid "
        f"WHERE {w_sql} ORDER BY p.ts DESC LIMIT ? OFFSET ?",
        tuple([*params, lim, off]),
    )
    summary_rows = await arun(
        "SELECT provider, COUNT(*) AS cnt, COALESCE(SUM(amount_rub),0) AS rub, COALESCE(SUM(stars),0) AS stars "
        "FROM payments WHERE status='succeeded' AND provider <> 'manual' GROUP BY provider"
    )
    by_prov = {
        s["provider"]: {"count": int(s["cnt"] or 0), "rub": float(s["rub"] or 0), "stars": int(s["stars"] or 0)}
        for s in summary_rows
    }
    for r in rows:
        it = CATALOG.get(r.get("item_id") or "")
        r["item_title"] = it["title"] if it else (r.get("item_id") or "")
    return {"payments": rows, "summary_by_provider": by_prov}


@app.get("/api/admin/requests")
async def admin_requests(
    status: str = "open", limit: int = 40, offset: int = 0, init_data: str = "", x_init_data: str = Header(default="")
):
    require_admin(x_init_data or init_data)
    lim = max(1, min(int(limit or 40), 100))
    off = max(0, int(offset or 0))
    if status == "open":
        rows = await arun(
            "SELECT * FROM support_requests WHERE status IN ('new','in_progress') ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (lim, off),
        )
    elif status in ("new", "in_progress", "done", "rejected"):
        rows = await arun(
            "SELECT * FROM support_requests WHERE status=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (status, lim, off),
        )
    else:
        rows = await arun("SELECT * FROM support_requests ORDER BY created_at DESC LIMIT ? OFFSET ?", (lim, off))
    return {"requests": rows}


class AdminRequestUpdate(BaseModel):
    status: Literal["new", "in_progress", "done", "rejected"]
    admin_note: str = Field("", max_length=400)
    reply_to_user: str = Field("", max_length=1000)


@app.post("/api/admin/requests/{req_id}")
async def admin_update_request(
    req_id: int, r: AdminRequestUpdate, init_data: str = "", x_init_data: str = Header(default="")
):
    admin = require_admin(x_init_data or init_data)
    rows = await arun("SELECT * FROM support_requests WHERE id=?", (req_id,))
    if not rows:
        raise HTTPException(404, "Запрос не найден")
    sr = rows[0]
    now_ts = int(time.time())
    note = (r.admin_note or "").strip()[:400]
    await arun(
        "UPDATE support_requests SET status=?, admin_note=?, updated_at=? WHERE id=?",
        (r.status, note, now_ts, req_id),
    )
    global _admin_stats_cache
    _admin_stats_cache = None
    await adb_log("INFO", "admin_request_upd", f"admin={admin['id']} req=#{req_id} -> {r.status}", sr["uid"])

    reply_txt = (r.reply_to_user or "").strip()
    sent_ok = False
    if reply_txt:
        try:
            await bot.send_message(
                int(sr["uid"]),
                f"💬 <b>Ответ поддержки SnapEat</b> (по обращению #{req_id}):\n\n{html.escape(reply_txt)}",
                parse_mode="HTML",
            )
            sent_ok = True
        except Exception as e:
            log.warning("Failed to send support reply to %s: %s", sr["uid"], _err(e))

    return {"ok": True, "reply_sent": sent_ok}


@app.get("/api/admin/logs")
async def admin_logs(
    level: str = "", q: str = "", limit: int = 60, offset: int = 0, init_data: str = "", x_init_data: str = Header(default="")
):
    require_admin(x_init_data or init_data)
    lim = max(1, min(int(limit or 60), 150))
    off = max(0, int(offset or 0))
    where = ["1=1"]
    params: list = []
    if level in ("INFO", "WARNING", "ERROR"):
        where.append("level = ?")
        params.append(level)
    raw_q = (q or "").strip()
    if raw_q:
        if raw_q.lstrip("-").isdigit():
            where.append("(uid = ? OR event LIKE ? OR details LIKE ?)")
            params.extend([int(raw_q), f"%{raw_q}%", f"%{raw_q}%"])
        else:
            where.append("(LOWER(event) LIKE ? OR LOWER(details) LIKE ?)")
            params.extend([f"%{raw_q.lower()}%", f"%{raw_q.lower()}%"])
    w_sql = " AND ".join(where)
    rows = await arun(
        f"SELECT * FROM bot_logs WHERE {w_sql} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?", tuple([*params, lim, off])
    )
    return {"logs": rows, "retention_days": LOG_RETENTION_DAYS}


@app.post("/api/admin/logs/prune")
async def admin_prune_logs_now(init_data: str = "", x_init_data: str = Header(default="")):
    admin = require_admin(x_init_data or init_data)
    await asyncio.to_thread(prune_old_logs)
    await adb_log("INFO", "admin_manual_prune", f"admin={admin['id']}", admin["id"])
    return {"ok": True}


@app.get("/api/admin/users/{uid}/detail")
async def admin_user_detail(uid: int, init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    rows = await arun("SELECT * FROM users WHERE id=?", (uid,))
    if not rows:
        raise HTTPException(404, "Пользователь не найден")
    pays = await arun("SELECT * FROM payments WHERE uid=? ORDER BY ts DESC LIMIT 15", (uid,))
    reqs = await arun("SELECT * FROM support_requests WHERE uid=? ORDER BY created_at DESC LIMIT 15", (uid,))
    actions = await arun("SELECT * FROM admin_actions WHERE target_uid=? ORDER BY ts DESC LIMIT 30", (uid,))
    promo_history = await arun(
        "SELECT r.code, r.redeemed_at, p.reward_type, p.reward_value FROM promo_redemptions r "
        "LEFT JOIN promocodes p ON p.code=r.code WHERE r.uid=? ORDER BY r.redeemed_at DESC LIMIT 30",
        (uid,),
    )
    ai_activity = await arun(
        "SELECT src, COUNT(*) AS calls, MAX(ts)/1000 AS last_ts FROM entries "
        "WHERE uid=? AND src IN ('text','photo','bot_chat','voice') GROUP BY src ORDER BY calls DESC",
        (uid,),
    )
    ai_usage_rows = await arun(
        "SELECT task, COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS tokens, "
        "COALESCE(SUM(estimated_cost_usd) FILTER (WHERE cost_source='proxyapi_qwen_configured_rates'),0) AS estimated_cost_usd, "
        "COUNT(*) FILTER (WHERE cost_source <> 'proxyapi_qwen_configured_rates') AS unpriced_calls, "
        "COALESCE(AVG(duration_ms),0) AS avg_ms "
        "FROM ai_usage WHERE uid=? GROUP BY task ORDER BY tokens DESC",
        (uid,),
    )
    ai_usage_total = await arun(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(total_tokens),0) AS tokens, "
        "COALESCE(SUM(estimated_cost_usd) FILTER (WHERE cost_source='proxyapi_qwen_configured_rates'),0) AS estimated_cost_usd, "
        "COUNT(*) FILTER (WHERE cost_source <> 'proxyapi_qwen_configured_rates') AS unpriced_calls FROM ai_usage WHERE uid=?",
        (uid,),
    )
    last_ai = await arun(
        "SELECT MAX(ts)/1000 AS last_ai_ts FROM entries WHERE uid=? AND src IN ('text','photo','bot_chat','voice')",
        (uid,),
    )
    u_row = rows[0]
    ser_u = _serialize_admin_user(u_row)
    ser_u["p"] = u_row.get("p")
    ser_u["f"] = u_row.get("f")
    ser_u["c"] = u_row.get("c")
    e_cnt = (await arun("SELECT COUNT(*) AS c FROM entries WHERE uid=?", (uid,)))[0]["c"]
    return {
        "user": ser_u,
        "entries_count": int(e_cnt or 0),
        "last_ai_ts": int((last_ai[0] or {}).get("last_ai_ts") or 0),
        "payments": pays,
        "requests": reqs,
        "promo_history": promo_history,
        "ai_activity": ai_activity,
        "ai_usage": ai_usage_rows,
        "ai_usage_total": ai_usage_total[0] if ai_usage_total else {"calls": 0, "tokens": 0, "estimated_cost_usd": 0},
        "admin_actions": actions,
    }



class AdminAISettingsReq(BaseModel):
    free_monthly_limit: int = Field(5, ge=0, le=10000)
    pro_daily_limit: int = Field(40, ge=0, le=10000)
    pro_monthly_cap: int = Field(100, ge=0, le=100000)
    free_monthly_credits: int = Field(FREE_MONTHLY_CREDITS, ge=0, le=10000)
    free_daily_operations: int = Field(FREE_DAILY_OPERATIONS, ge=0, le=1000)
    free_photo_limit: int = Field(FREE_MONTHLY_PHOTO_OPERATIONS, ge=0, le=10000)
    pro_period_credits: int = Field(PRO_PERIOD_CREDITS, ge=0, le=100000)
    pro_daily_credits: int = Field(PRO_DAILY_CREDITS, ge=0, le=10000)
    pro_photo_limit: int = Field(1000, ge=0, le=10000)
    free_period_budget_usd: float = Field(float(FREE_MONTHLY_SPEND_USD), ge=0, le=10000)
    pro_period_budget_usd: float = Field(float(PRO_PERIOD_SPEND_USD), ge=0, le=10000)
    global_monthly_budget_usd: float = Field(float(GLOBAL_MONTHLY_SPEND_USD), ge=0, le=1000000)
    global_daily_budget_usd: float = Field(0.15, ge=0, le=100000)
    ai_user_requests_per_minute: int = Field(6, ge=1, le=600)
    ai_global_concurrency_limit: int = Field(8, ge=1, le=100)
    ai_text_timeout_seconds: int = Field(30, ge=1, le=30)
    ai_vision_timeout_seconds: int = Field(45, ge=1, le=45)
    ai_enabled: bool = True
    vision_enabled: bool = True
    mealplan_ai_enabled: bool = True
    input_cost_usd_per_1m: float = Field(0.20, ge=0, le=1000)
    output_cost_usd_per_1m: float = Field(0.45, ge=0, le=1000)
    text_model: str = Field(AI_RELAY_TEXT_MODEL, min_length=1, max_length=120)
    vision_model: str = Field(AI_RELAY_VISION_MODEL, min_length=1, max_length=120)


@app.get("/api/admin/ai-settings")
async def admin_get_ai_settings(init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    return {
        "free_monthly_limit": _get_admin_int_setting("free_monthly_limit", FREE_MONTHLY_LIMIT),
        "pro_daily_limit": _get_admin_int_setting("pro_daily_limit", PRO_LIMIT),
        "pro_monthly_cap": _get_admin_int_setting("pro_monthly_cap", PRO_MONTHLY_REQUEST_CAP),
        "free_monthly_credits": _get_admin_int_setting("free_monthly_credits", FREE_MONTHLY_CREDITS),
        "free_daily_operations": _get_admin_int_setting("free_daily_operations", FREE_DAILY_OPERATIONS),
        "free_photo_limit": _get_admin_int_setting("free_photo_limit", FREE_MONTHLY_PHOTO_OPERATIONS),
        "pro_period_credits": _get_admin_int_setting("pro_period_credits", PRO_PERIOD_CREDITS),
        "pro_daily_credits": _get_admin_int_setting("pro_daily_credits", PRO_DAILY_CREDITS),
        "pro_photo_limit": _get_admin_int_setting("pro_photo_limit", 1000),
        "free_period_budget_usd": _get_admin_float_setting("free_period_budget_usd", float(FREE_MONTHLY_SPEND_USD)),
        "pro_period_budget_usd": _get_admin_float_setting("pro_period_budget_usd", float(PRO_PERIOD_SPEND_USD)),
        "global_monthly_budget_usd": _get_admin_float_setting("global_monthly_budget_usd", float(GLOBAL_MONTHLY_SPEND_USD)),
        "global_daily_budget_usd": _get_admin_float_setting("global_daily_budget_usd", 2.78),
        "ai_user_requests_per_minute": _get_admin_int_setting("ai_user_requests_per_minute", 6),
        "ai_global_concurrency_limit": _get_admin_int_setting("ai_global_concurrency_limit", 8),
        "ai_text_timeout_seconds": _get_admin_int_setting("ai_text_timeout_seconds", 30),
        "ai_vision_timeout_seconds": _get_admin_int_setting("ai_vision_timeout_seconds", 45),
        "ai_enabled": _get_admin_bool_setting("ai_enabled", True),
        "vision_enabled": _get_admin_bool_setting("vision_enabled", True),
        "mealplan_ai_enabled": _get_admin_bool_setting("mealplan_ai_enabled", True),
        "input_cost_usd_per_1m": _get_admin_float_setting("input_cost_usd_per_1m", 0.0),
        "output_cost_usd_per_1m": _get_admin_float_setting("output_cost_usd_per_1m", 0.0),
        "pricing_configured": (
            _get_admin_float_setting("input_cost_usd_per_1m", 0.0) > 0
            and _get_admin_float_setting("output_cost_usd_per_1m", 0.0) > 0
        ),
        "text_model": _get_admin_setting("text_model", AI_RELAY_TEXT_MODEL),
        "vision_model": _get_admin_setting("vision_model", AI_RELAY_VISION_MODEL),
    }


class AdminAIUserLimitsReq(BaseModel):
    target: str = Field(min_length=1, max_length=80)
    monthly_credits: int = Field(-1, ge=-1, le=100000)
    daily_credits: int = Field(-1, ge=-1, le=10000)
    photo_limit: int = Field(-1, ge=-1, le=10000)
    extra_credits_to_add: int = Field(0, ge=0, le=10000)
    disabled: bool = False


@app.get("/api/admin/ai-user")
async def admin_get_ai_user(target: str, init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    user = await asyncio.to_thread(_find_user_by_target, target)
    if not user:
        raise HTTPException(404, "Пользователь не найден")
    return {
        "uid": int(user["id"]), "username": user.get("username") or "",
        "monthly_credits": int(user.get("ai_credit_limit_override") if user.get("ai_credit_limit_override") is not None else -1),
        "daily_credits": int(user.get("ai_daily_credit_limit_override") if user.get("ai_daily_credit_limit_override") is not None else -1),
        "photo_limit": int(user.get("ai_photo_limit_override") if user.get("ai_photo_limit_override") is not None else -1),
        "disabled": int(user.get("ai_disabled") or 0) == 1,
        "extra_ai_credits": int(user.get("extra_ai_credits") or 0),
    }


@app.post("/api/admin/ai-user")
async def admin_update_ai_user(r: AdminAIUserLimitsReq, init_data: str = "", x_init_data: str = Header(default="")):
    admin = require_admin(x_init_data or init_data)
    user = await asyncio.to_thread(_find_user_by_target, r.target)
    if not user:
        raise HTTPException(404, "Пользователь не найден")
    uid = int(user["id"])
    await arun(
        "UPDATE users SET ai_credit_limit_override=?,ai_daily_credit_limit_override=?,"
        "ai_photo_limit_override=?,ai_disabled=?,extra_ai_credits=COALESCE(extra_ai_credits,0)+? WHERE id=?",
        (r.monthly_credits, r.daily_credits, r.photo_limit, 1 if r.disabled else 0, r.extra_credits_to_add, uid),
    )
    now_ts = int(time.time())
    details = f"monthly={r.monthly_credits};daily={r.daily_credits};photo={r.photo_limit};disabled={int(r.disabled)};extra_credits=+{r.extra_credits_to_add}"
    await arun(
        "INSERT INTO admin_actions(ts,admin_id,target_uid,action,details) VALUES(?,?,?,?,?)",
        (now_ts, int(admin["id"]), uid, "ai_user_limits", details[:300]),
    )
    await adb_log("WARNING", "admin_ai_user_limits", details, uid)
    updated = (await arun("SELECT * FROM users WHERE id=?", (uid,)))[0]
    return {"ok": True, "user": _serialize_admin_user(updated)}


class AdminAIUserResetReq(BaseModel):
    target: str = Field(min_length=1, max_length=80)


@app.post("/api/admin/ai-user/reset-daily")
async def admin_reset_ai_user_daily(r: AdminAIUserResetReq, init_data: str = "", x_init_data: str = Header(default="")):
    admin = require_admin(x_init_data or init_data)
    user = await asyncio.to_thread(_find_user_by_target, r.target)
    if not user:
        raise HTTPException(404, "Пользователь не найден")
    now_ts = int(time.time())
    is_pro = int(user.get("pro_until") or 0) > now_ts
    _, _, period_key = rolling_period(
        now_ts, int(user.get("pro_started_at") or now_ts) if is_pro else None
    )
    await arun(
        "UPDATE ai_periods SET daily_credits_used=0,daily_operations_used=0,daily_key='',updated_at=? "
        "WHERE uid=? AND period_key=?",
        (now_ts, int(user["id"]), period_key),
    )
    await arun(
        "INSERT INTO admin_actions(ts,admin_id,target_uid,action,details) VALUES(?,?,?,?,?)",
        (now_ts, int(admin["id"]), int(user["id"]), "ai_reset_daily", "weighted daily usage reset"),
    )
    await adb_log("WARNING", "admin_ai_reset_daily", "weighted daily usage reset", int(user["id"]))
    return {"ok": True, "uid": int(user["id"])}


@app.post("/api/admin/ai-settings")
async def admin_update_ai_settings(r: AdminAISettingsReq, init_data: str = "", x_init_data: str = Header(default="")):
    admin = require_admin(x_init_data or init_data)
    values = r.model_dump()
    await asyncio.to_thread(_save_admin_runtime_settings, values, int(admin["id"]))
    # Persist and return the clamped effective budgets, never the untrusted raw form values.
    for budget_key in ("free_period_budget_usd", "pro_period_budget_usd",
                       "global_monthly_budget_usd", "global_daily_budget_usd"):
        values[budget_key] = _get_admin_float_setting(budget_key, values[budget_key])
    await arun(
        "INSERT INTO ai_global_budget(month_key,spend_limit_usd,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(month_key) DO UPDATE SET spend_limit_usd=EXCLUDED.spend_limit_usd,updated_at=EXCLUDED.updated_at",
        (_current_month_str(), str(values["global_monthly_budget_usd"]), int(time.time())),
    )
    await arun(
        "INSERT INTO ai_daily_budget(day_key,spend_limit_usd,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(day_key) DO UPDATE SET spend_limit_usd=EXCLUDED.spend_limit_usd,updated_at=EXCLUDED.updated_at",
        (_today_moscow_str(), str(values["global_daily_budget_usd"]), int(time.time())),
    )
    await arun(
        "INSERT INTO admin_actions(ts, admin_id, target_uid, action, details) VALUES(?,?,?,?,?)",
        (int(time.time()), int(admin["id"]), int(admin["id"]), "ai_settings_update",
         json.dumps(values, ensure_ascii=False)[:300]),
    )
    await adb_log("WARNING", "admin_ai_settings_update", json.dumps(values, ensure_ascii=False)[:300], int(admin["id"]))
    global _ai_usage_admin_cache
    _ai_usage_admin_cache = None
    return {"ok": True, **values}


@app.get("/api/admin/ai-health")
async def admin_ai_health(init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    providers = []
    if AI_KEY:
        for mod in _model_candidates():
            providers.append({"name": "Gemini", "model": mod, "configured": True})
    if _relay_targets():
        providers.append({"name": "AI Relay (text)", "model": AI_RELAY_TEXT_MODEL, "configured": True})
        providers.append({"name": "AI Relay (vision)", "model": AI_RELAY_VISION_MODEL, "configured": True})
    for label, _k, _u, mod in _free_fallback_targets():
        providers.append({"name": label, "model": mod, "configured": True})
    if OPENAI_API_KEY:
        providers.append({"name": "OpenAI", "model": OPENAI_MODEL, "configured": True})

    with _ai_health_lock:
        last_ok = dict(_ai_last_success) if _ai_last_success else None
        last_err = dict(_ai_last_error) if _ai_last_error else None
        stats_map = {k: dict(v) for k, v in _ai_provider_stats.items()}

    return {
        "providers": providers,
        "last_success": last_ok,
        "last_error": last_err,
        "provider_stats": stats_map,
    }


@app.post("/api/admin/ai-test")
async def admin_ai_test(init_data: str = "", x_init_data: str = Header(default="")):
    admin = require_admin(x_init_data or init_data)
    admin_uid = int(admin["id"])
    text_request_id = uuid.uuid4().hex
    text_billing = await asyncio.to_thread(_reserve_weighted_ai_credits, admin_uid, text_request_id, "food_text")
    if not text_billing.get("ok"):
        raise HTTPException(402, "Для тестирования AI нужны доступные кредиты администратора.")
    t0 = time.monotonic()
    try:
        text_items = await _await_billed_ai(
            text_request_id, "food_text", text_billing["tier"],
            ask_ai("1 варёное яйцо 55 г и огурец 100 г", "", label_mode=False),
        )
    finally:
        await asyncio.to_thread(_settle_weighted_ai_credits, admin_uid, text_request_id)
    elapsed_ms = round((time.monotonic() - t0) * 1000)

    tiny_png = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    v0 = time.monotonic()
    vision_ok = True
    vision_err = ""
    vision_request_id = uuid.uuid4().hex
    vision_billing = await asyncio.to_thread(_reserve_weighted_ai_credits, admin_uid, vision_request_id, "food_photo")
    if not vision_billing.get("ok"):
        vision_ok = False
        vision_err = "Недостаточно кредитов администратора для Vision-теста"
    else:
        try:
            v_items = await _await_billed_ai(
                vision_request_id, "food_photo", vision_billing["tier"],
                ask_ai("Распознай еду или продукты на фото", tiny_png, label_mode=False),
            )
            if not isinstance(v_items, list):
                vision_ok = False
                vision_err = "Некорректный ответ Vision"
        except Exception as ve:
            vision_ok = False
            vision_err = _err(ve)
        finally:
            await asyncio.to_thread(_settle_weighted_ai_credits, admin_uid, vision_request_id)
    vision_ms = round((time.monotonic() - v0) * 1000)

    with _ai_health_lock:
        last_ok = dict(_ai_last_success) if _ai_last_success else None

    return {
        "ok": True,
        "text_items_count": len(text_items),
        "text_ms": elapsed_ms,
        "vision_ok": vision_ok,
        "vision_ms": vision_ms,
        "vision_error": vision_err,
        "last_success": last_ok,
    }


@app.post("/api/admin/payments/{charge_id}/refund")
async def admin_refund_stars_payment(charge_id: str, init_data: str = "", x_init_data: str = Header(default="")):
    admin = require_admin(x_init_data or init_data)
    clean_charge = (charge_id or "").strip()
    if not clean_charge or len(clean_charge) > 128:
        raise HTTPException(400, "Некорректный ID платежа")
    rows = await arun(
        "SELECT charge_id,uid,item_id,provider,status FROM payments WHERE charge_id=? LIMIT 1",
        (clean_charge,),
    )
    if not rows:
        raise HTTPException(404, "Платёж не найден")
    payment = rows[0]
    if payment.get("provider") != "stars":
        raise HTTPException(400, "Возврат через Telegram доступен только для реальных платежей Stars")
    if payment.get("status") == "refunded":
        return {"ok": True, "already_refunded": True}
    if payment.get("status") != "succeeded":
        raise HTTPException(409, "Платёж не находится в статусе успешной оплаты")
    try:
        refund_ok = await bot.refund_star_payment(
            user_id=int(payment["uid"]),
            telegram_payment_charge_id=clean_charge,
        )
        if not refund_ok:
            raise RuntimeError("Telegram refundStarPayment returned false")
    except Exception as e:
        # A previous attempt may have reached Telegram but lost its response.
        # Telegram reports CHARGE_ALREADY_REFUNDED; in that case we finish our local ledger.
        err_text = str(e).upper()
        if "CHARGE_ALREADY_REFUNDED" not in err_text and "ALREADY REFUNDED" not in err_text:
            log.error("Telegram Stars refund failed for %s: %s", clean_charge, _err(e))
            await adb_log("ERROR", "stars_refund_failed", f"{clean_charge}: {_err(e)}", int(admin["id"]))
            raise HTTPException(502, "Telegram не подтвердил возврат. Баланс не изменён; можно безопасно повторить попытку.")
    finalized = await asyncio.to_thread(finalize_star_refund, clean_charge)
    if not finalized:
        raise HTTPException(409, "Возврат прошёл в Telegram, но локальное начисление не удалось обновить. Повторите операцию или проверьте журнал платежей.")
    try:
        await bot.send_message(int(payment["uid"]), "↩️ Оплата в Telegram Stars возвращена. Доступ/остаток услуги скорректирован.")
    except Exception as e:
        log.warning("Refund notification failed: %s", _err(e))
    await adb_log("INFO", "stars_refund_completed", f"{clean_charge} by admin {admin['id']}", int(payment["uid"]))
    return {"ok": True, "refunded": True, "charge_id": clean_charge}


class AdminManualPaymentReq(BaseModel):
    target: str = Field(min_length=1, max_length=80)
    item_id: TariffId = "sub_30d"
    amount_rub: float = Field(0, ge=0, le=500000)
    stars: int = Field(0, ge=0, le=100000)
    provider: Literal["manual"] = "manual"
    note: str = Field(min_length=3, max_length=200)


@app.post("/api/admin/payments/manual")
async def admin_manual_payment(r: AdminManualPaymentReq, init_data: str = "", x_init_data: str = Header(default="")):
    admin = require_admin(x_init_data or init_data)
    u = await asyncio.to_thread(_find_user_by_target, r.target)
    if not u:
        raise HTTPException(404, f"Пользователь «{r.target}» не найден")
    it = CATALOG[r.item_id]
    if len((r.note or "").strip()) < 3:
        raise HTTPException(400, "Укажите причину ручной корректировки (минимум 3 символа)")
    if r.amount_rub > 0 or r.stars > 0:
        raise HTTPException(400, "Ручное зачисление — только корректировка баланса, без фиктивной оплаты. Для покупки используйте Telegram Stars.")
    rub_val = 0.0
    stars_val = 0
    charge_id = f"manual:{int(time.time())}:{uuid.uuid4().hex[:8]}"
    ok = await asyncio.to_thread(
        credit_payment,
        int(u["id"]),
        r.item_id,
        charge_id,
        stars_val,
        rub_val,
        r.provider,
        "succeeded",
        {"admin_id": int(admin["id"]), "note": r.note},
    )
    if not ok:
        raise HTTPException(400, "Не удалось зачислить платёж")
    await _notify_payment_admins_and_user(int(u["id"]), r.item_id, r.provider, stars=stars_val, amount_rub=rub_val, notify_user=True)
    return {"ok": True, "charge_id": charge_id}


@app.get("/api/admin/export/users.csv")
async def admin_export_users_csv(init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    rows = await arun(
        "SELECT id, username, name, goal, weight, target_weight, kcal, extra_ai_credits, mealplan_credits, pro_until, ref_count, created_at, last_seen "
        "FROM users ORDER BY id DESC LIMIT 5000"
    )
    lines = ["id,username,name,goal,weight,target_weight,kcal,extra_ai_credits,mealplan_credits,pro_until,ref_count,created_at,last_seen"]
    for r in rows:
        vals = [
            str(r.get("id") or ""),
            csv_safe_cell(r.get("username")),
            csv_safe_cell(r.get("name")),
            csv_safe_cell(r.get("goal")),
            str(r.get("weight") or ""),
            str(r.get("target_weight") or ""),
            str(r.get("kcal") or ""),
            str(r.get("extra_ai_credits") or 0),
            str(r.get("mealplan_credits") or 0),
            str(r.get("pro_until") or 0),
            str(r.get("ref_count") or 0),
            str(r.get("created_at") or 0),
            str(r.get("last_seen") or 0),
        ]
        lines.append(",".join(vals))
    return PlainTextResponse(
        "\n".join(lines),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=snapeat_users.csv"},
    )


@app.get("/api/admin/export/payments.csv")
async def admin_export_payments_csv(init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    rows = await arun(
        "SELECT p.charge_id, p.uid, COALESCE(u.username,'') AS username, p.item_id, p.stars, p.amount_rub, p.provider, p.status, p.ts "
        "FROM payments p LEFT JOIN users u ON u.id = p.uid ORDER BY p.ts DESC LIMIT 5000"
    )
    lines = ["charge_id,uid,username,item_id,stars,amount_rub,provider,status,ts"]
    for r in rows:
        vals = [
            csv_safe_cell(r.get("charge_id")),
            str(r.get("uid") or ""),
            csv_safe_cell(r.get("username")),
            csv_safe_cell(r.get("item_id")),
            str(r.get("stars") or 0),
            str(r.get("amount_rub") or 0),
            csv_safe_cell(r.get("provider")),
            csv_safe_cell(r.get("status")),
            str(r.get("ts") or 0),
        ]
        lines.append(",".join(vals))
    return PlainTextResponse(
        "\n".join(lines),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=snapeat_payments.csv"},
    )



class ConversionEventReq(BaseModel):
    event_id: str = Field(min_length=16, max_length=64)
    event_name: Literal[
        "app_open", "onboarding_view", "profile_completed",
        "ai_started", "ai_succeeded", "ai_failed", "ai_limit_reached",
        "food_log_saved", "first_food_log", "second_food_log",
        "paywall_impression", "tariff_click", "checkout_started",
        "payment_succeeded", "payment_canceled", "trial_started",
        "bot_start", "onboarding_complete", "first_meal_attempt", "first_meal_success",
        "ai_error", "ai_slow", "paywall_view", "payment_click", "payment_success", "payment_failed",
        "app_load_success", "app_load_error"
    ]
    item_id: str = Field("", max_length=40)
    source: str = Field("", max_length=40)
    session_id: str = Field("", max_length=64)


def _record_server_conversion(uid: int, event_name: str, item_id: str, source: str, stable_key: str) -> None:
    event_id = "srv_" + hashlib.sha256(str(stable_key).encode("utf-8")).hexdigest()[:40]
    run_rc(
        "INSERT INTO conversion_events(event_id,uid,event_name,item_id,source,session_id,created_at) "
        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(event_id) DO NOTHING",
        (event_id, int(uid), event_name, item_id, source, "", int(time.time())),
    )


def _record_startapp_attribution(uid: int, start_param: str) -> None:
    value = str(start_param or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,64}", value):
        return
    source = "referral" if value.startswith("ref_") else value.lower()
    now_ts = int(time.time())
    run_rc(
        "INSERT INTO user_attribution(uid,first_touch,last_touch,first_seen_at,last_seen_at) "
        "VALUES(?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET "
        "last_touch=EXCLUDED.last_touch,last_seen_at=EXCLUDED.last_seen_at "
        "WHERE user_attribution.last_touch IS DISTINCT FROM EXCLUDED.last_touch",
        (int(uid), source, source, now_ts, now_ts),
    )
    _record_server_conversion(int(uid), "bot_start", "", source, f"startapp:{int(uid)}")


@app.post("/api/analytics/events")
async def track_conversion_event(r: ConversionEventReq, init_data: str = "", x_init_data: str = Header(default="")):
    user = auth(x_init_data or init_data)
    uid = int(user["id"])
    if not check_flood(uid, "conversion_event"):
        raise HTTPException(429, "Слишком много событий. Попробуйте позже.")
    await arun(
        "INSERT INTO conversion_events(event_id,uid,event_name,item_id,source,session_id,created_at) "
        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(event_id) DO NOTHING",
        (
            r.event_id, uid, r.event_name, r.item_id.strip(),
            r.source.strip(), r.session_id.strip(), int(time.time()),
        ),
    )
    return {"ok": True}


@app.get("/api/admin/acquisition")
async def admin_acquisition(init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    rows = await arun(
        "SELECT first_touch, COUNT(*) AS users FROM user_attribution "
        "GROUP BY first_touch ORDER BY users DESC LIMIT 100"
    )
    return {
        "campaigns": rows,
        "examples": (
            {key: f"https://t.me/{BOT_USERNAME}?start={key}" for key in ("tt_protein", "tt_breakfast", "tt_weight_loss", "tt_easy_dinner")}
            if BOT_USERNAME else {}
        ),
    }


@app.get("/api/admin/retention")
async def admin_retention(days: int = 30, init_data: str = "", x_init_data: str = Header(default="")):
    """Cohort retention based on the first Mini App open and subsequent activity."""
    require_admin(x_init_data or init_data)
    if days not in (7, 30, 90):
        raise HTTPException(422, "Период должен быть 7, 30 или 90 дней")

    now_ts = int(time.time())
    cohort_since = now_ts - days * 86400
    rows = await arun(
        """
        WITH first_opens AS (
            SELECT uid, MIN(created_at) AS first_open_at
            FROM conversion_events
            WHERE event_name='app_open'
            GROUP BY uid
        ),
        cohorts AS (
            SELECT u.id AS uid, f.first_open_at AS joined_at,
                   to_char(to_timestamp(f.first_open_at) AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS cohort_date
            FROM users u
            JOIN first_opens f ON f.uid=u.id
            WHERE f.first_open_at >= ? AND f.first_open_at <= ?
        ),
        opens AS (
            SELECT uid, created_at
            FROM conversion_events
            WHERE event_name='app_open' AND created_at >= ? AND created_at <= ?
        ),
        diary_days AS (
            SELECT uid, (ts / 86400000) AS diary_day
            FROM entries
            WHERE ts >= ?::bigint * 1000 AND ts < ?::bigint * 1000
            GROUP BY uid, (ts / 86400000)
        ),
        activity AS (
            SELECT c.uid,
                MAX(CASE WHEN o.created_at >= c.joined_at + 86400
                          AND o.created_at < c.joined_at + 172800 THEN 1 ELSE 0 END) AS d1,
                MAX(CASE WHEN o.created_at >= c.joined_at + 259200
                          AND o.created_at < c.joined_at + 345600 THEN 1 ELSE 0 END) AS d3,
                MAX(CASE WHEN o.created_at >= c.joined_at + 604800
                          AND o.created_at < c.joined_at + 691200 THEN 1 ELSE 0 END) AS d7,
                COUNT(DISTINCT CASE WHEN d.diary_day >= (c.joined_at / 86400)
                                     AND d.diary_day < ((c.joined_at + 604800) / 86400)
                                    THEN d.diary_day END) AS diary_days_7d
            FROM cohorts c
            LEFT JOIN opens o ON o.uid=c.uid
            LEFT JOIN diary_days d ON d.uid=c.uid
            GROUP BY c.uid, c.joined_at
        )
        SELECT c.cohort_date,
               COUNT(*) AS app_open_users,
               SUM(CASE WHEN c.joined_at + 172800 <= ? THEN a.d1 ELSE 0 END) AS d1_users,
               SUM(CASE WHEN c.joined_at + 345600 <= ? THEN a.d3 ELSE 0 END) AS d3_users,
               SUM(CASE WHEN c.joined_at + 691200 <= ? THEN a.d7 ELSE 0 END) AS d7_users,
               SUM(CASE WHEN c.joined_at + 604800 <= ? AND a.diary_days_7d >= 2 THEN 1 ELSE 0 END) AS repeat_loggers,
               SUM(CASE WHEN c.joined_at + 172800 <= ? THEN 1 ELSE 0 END) AS d1_eligible,
               SUM(CASE WHEN c.joined_at + 345600 <= ? THEN 1 ELSE 0 END) AS d3_eligible,
               SUM(CASE WHEN c.joined_at + 691200 <= ? THEN 1 ELSE 0 END) AS d7_eligible,
               SUM(CASE WHEN c.joined_at + 604800 <= ? THEN 1 ELSE 0 END) AS repeat_eligible
        FROM cohorts c
        JOIN activity a ON a.uid=c.uid
        GROUP BY c.cohort_date
        ORDER BY c.cohort_date DESC
        """,
        (
            cohort_since, now_ts,
            cohort_since, now_ts,
            cohort_since, now_ts,
            now_ts, now_ts, now_ts, now_ts, now_ts, now_ts, now_ts, now_ts,
        ),
    )
    totals = {key: sum(int(row.get(key) or 0) for row in rows) for key in (
        "app_open_users", "d1_users", "d3_users", "d7_users", "repeat_loggers",
        "d1_eligible", "d3_eligible", "d7_eligible", "repeat_eligible",
    )}
    def rate(numerator: str, denominator: str):
        base = totals[denominator]
        return round(totals[numerator] * 100.0 / base, 1) if base else None
    return {
        "days": days,
        "timezone": "UTC",
        "definition": {
            "cohort": "First recorded Mini App app_open event",
            "d1": "At least one app_open event 24–48 hours after first app_open",
            "d3": "At least one app_open event 72–96 hours after first app_open",
            "d7": "At least one app_open event 7–8 days after first app_open",
            "repeat_logging": "Diary entries on at least 2 distinct UTC dates during the first 7 days after first app_open",
        },
        "totals": totals,
        "rates_percent": {
            "d1": rate("d1_users", "d1_eligible"),
            "d3": rate("d3_users", "d3_eligible"),
            "d7": rate("d7_users", "d7_eligible"),
            "repeat_logging": rate("repeat_loggers", "repeat_eligible"),
        },
        "cohorts": rows,
    }


@app.get("/api/admin/conversion-funnel")
async def admin_conversion_funnel(days: int = 30, init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    if days not in (7, 30, 90):
        raise HTTPException(422, "Период должен быть 7, 30 или 90 дней")
    since = int(time.time()) - days * 86400
    rows = await arun(
        "SELECT event_name, item_id, COUNT(*) AS events, COUNT(DISTINCT uid) AS users "
        "FROM conversion_events WHERE created_at>=? GROUP BY event_name,item_id ORDER BY event_name,item_id",
        (since,),
    )
    return {"days": days, "events": rows}


class PromoRedeemReq(BaseModel):
    code: str = Field(min_length=2, max_length=40)


@app.post("/api/promo/redeem")
async def redeem_promo(r: PromoRedeemReq, init_data: str = "", x_init_data: str = Header(default="")):
    tu = auth(x_init_data or init_data)
    u = await asyncio.to_thread(get_user, tu["id"], tu.get("first_name", ""), None, tu.get("username", ""))
    uid = int(u["id"])
    clean_code = re.sub(r"[^A-Za-z0-9_-]", "", (r.code or "").strip().upper())
    if len(clean_code) < 2:
        raise HTTPException(400, "Введите корректный промокод")

    now_ts = int(time.time())

    def _op(conn):
        with conn.cursor() as cur:
            cur.execute(_pg_sql("SELECT * FROM promocodes WHERE code=? FOR UPDATE"), (clean_code,))
            promo = cur.fetchone()
            if not promo:
                return ("not_found", None)
            if int(promo.get("is_active") or 0) != 1:
                return ("inactive", None)
            exp_at = int(promo.get("expires_at") or 0)
            if exp_at > 0 and now_ts > exp_at:
                return ("expired", None)
            personal_uid = int(promo.get("personal_uid") or 0)
            if personal_uid > 0 and personal_uid != uid:
                return ("not_personal", None)
            if int(promo.get("new_users_only") or 0) == 1:
                cur.execute(_pg_sql("SELECT created_at FROM users WHERE id=?"), (uid,))
                user_row = cur.fetchone()
                created_at = int((user_row or {}).get("created_at") or 0)
                if created_at <= 0 or created_at < now_ts - 7 * 86400:
                    return ("new_users_only", None)
            max_u = int(promo.get("max_uses") or 0)
            used_c = int(promo.get("used_count") or 0)
            if max_u > 0 and used_c >= max_u:
                return ("exhausted", None)

            cur.execute(_pg_sql("SELECT id FROM promo_redemptions WHERE code=? AND uid=?"), (clean_code, uid))
            if cur.fetchone():
                return ("already_used", None)

            cur.execute(
                _pg_sql("INSERT INTO promo_redemptions(code, uid, redeemed_at) VALUES(?,?,?)"),
                (clean_code, uid, now_ts),
            )
            cur.execute(
                _pg_sql("UPDATE promocodes SET used_count = COALESCE(used_count, 0) + 1 WHERE code=?"),
                (clean_code,),
            )

            rtype = promo.get("reward_type") or "pro_days"
            rval = max(1, int(promo.get("reward_value") or 1))
            if rtype == "pro_days":
                cur.execute(_pg_sql("SELECT pro_until,pro_started_at FROM users WHERE id=? FOR UPDATE"), (uid,))
                urow = cur.fetchone()
                cur_until = int((urow["pro_until"] if urow else 0) or 0)
                current_start = int((urow.get("pro_started_at") if urow else 0) or 0)
                new_start = current_start if cur_until > now_ts and current_start > 0 else now_ts
                new_until = int(max(now_ts, cur_until) + rval * 86400)
                cur.execute(
                    _pg_sql("UPDATE users SET pro_until=?,pro_started_at=?,pro_exp_warn_3d=0,pro_exp_warn_0d=0 WHERE id=?"),
                    (new_until, new_start, uid),
                )
                return ("ok", {"reward_type": rtype, "reward_value": rval, "pro_until": new_until})
            elif rtype == "ai_credits":
                cur.execute(
                    _pg_sql("UPDATE users SET extra_ai_credits = COALESCE(extra_ai_credits, 0) + ? WHERE id=?"),
                    (rval, uid),
                )
                return ("ok", {"reward_type": rtype, "reward_value": rval})
            elif rtype == "mealplan":
                cur.execute(
                    _pg_sql("UPDATE users SET mealplan_credits = COALESCE(mealplan_credits, 0) + ? WHERE id=?"),
                    (rval, uid),
                )
                return ("ok", {"reward_type": rtype, "reward_value": rval})
            return ("invalid_type", None)

    status, info = await asyncio.to_thread(_run_in_conn, _op)
    if status == "not_found":
        raise HTTPException(404, "Промокод не найден")
    if status == "inactive":
        raise HTTPException(400, "Этот промокод отключён")
    if status == "expired":
        raise HTTPException(400, "Срок действия промокода истёк")
    if status == "exhausted":
        raise HTTPException(400, "Лимит активаций этого промокода исчерпан")
    if status == "already_used":
        raise HTTPException(400, "Вы уже активировали этот промокод")
    if status == "not_personal":
        raise HTTPException(403, "Этот промокод предназначен для другого пользователя")
    if status == "new_users_only":
        raise HTTPException(400, "Этот промокод доступен только новым пользователям в первые 7 дней")
    if status != "ok":
        raise HTTPException(400, "Не удалось активировать промокод")

    global _admin_stats_cache
    _admin_stats_cache = None
    rtype = info["reward_type"]
    rval = info["reward_value"]
    if rtype == "pro_days":
        dt_str = datetime.fromtimestamp(info["pro_until"], tz=timezone.utc).strftime("%d.%m.%Y")
        msg = f"Промокод {clean_code} активирован! Подписка SnapEat Pro активна до {dt_str} (+{rval} дн.)."
    elif rtype == "ai_credits":
        msg = f"Промокод {clean_code} активирован! Начислено +{rval} AI-кредитов."
    else:
        msg = f"Промокод {clean_code} активирован! Начислено +{rval} билетов на ИИ-рацион."

    await adb_log("INFO", "promo_redeemed", f"code={clean_code} {rtype}={rval}", uid)
    return {"ok": True, "code": clean_code, "message": msg, **info}


class AdminPromoCreateReq(BaseModel):
    code: str = Field(min_length=2, max_length=40)
    reward_type: Literal["pro_days", "ai_credits", "mealplan"] = "pro_days"
    reward_value: int = Field(30, ge=1, le=3650)
    max_uses: int = Field(10, ge=1, le=100000)
    valid_hours: int = Field(0, ge=0, le=87600)
    new_users_only: bool = False
    personal_uid: int = Field(0, ge=0)


@app.get("/api/admin/promos")
async def admin_list_promos(init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    now_ts = int(time.time())
    rows = await arun("SELECT * FROM promocodes ORDER BY created_at DESC LIMIT 100")
    revenue_rows = await arun(
        "SELECT r.code, COUNT(DISTINCT r.uid) AS redeemers, "
        "COALESCE(SUM(p.amount_rub),0) AS revenue_rub, COALESCE(SUM(p.stars),0) AS revenue_stars "
        "FROM promo_redemptions r LEFT JOIN payments p ON p.uid=r.uid AND p.status='succeeded' AND p.ts>=r.redeemed_at "
        "AND NOT EXISTS (SELECT 1 FROM promo_redemptions r2 WHERE r2.uid=r.uid AND r2.redeemed_at>r.redeemed_at AND r2.redeemed_at<=p.ts) "
        "GROUP BY r.code"
    )
    revenue_by_code = {str(x["code"]): x for x in revenue_rows}
    out = []
    for r in rows:
        exp_at = int(r.get("expires_at") or 0)
        max_u = int(r.get("max_uses") or 0)
        used_c = int(r.get("used_count") or 0)
        is_act = int(r.get("is_active") or 0) == 1
        expired = exp_at > 0 and now_ts > exp_at
        exhausted = max_u > 0 and used_c >= max_u
        out.append({
            **r,
            "is_active": is_act,
            "is_expired": expired,
            "is_exhausted": exhausted,
            "is_valid_now": is_act and (not expired) and (not exhausted),
            "redeemers": int(revenue_by_code.get(str(r["code"]), {}).get("redeemers") or 0),
            "revenue_rub": float(revenue_by_code.get(str(r["code"]), {}).get("revenue_rub") or 0),
            "revenue_stars": int(revenue_by_code.get(str(r["code"]), {}).get("revenue_stars") or 0),
        })
    return {"promos": out}


@app.post("/api/admin/promos")
async def admin_create_promo(r: AdminPromoCreateReq, init_data: str = "", x_init_data: str = Header(default="")):
    admin = require_admin(x_init_data or init_data)
    clean_code = re.sub(r"[^A-Za-z0-9_-]", "", (r.code or "").strip().upper())
    if len(clean_code) < 2:
        raise HTTPException(400, "Промокод должен содержать минимум 2 символа (латиница, цифры, - или _)")
    existing = await arun("SELECT code FROM promocodes WHERE code=?", (clean_code,))
    if existing:
        raise HTTPException(409, f"Промокод {clean_code} уже существует")
    if int(r.personal_uid or 0) > 0:
        target_user = await arun("SELECT id FROM users WHERE id=? LIMIT 1", (int(r.personal_uid),))
        if not target_user:
            raise HTTPException(404, "Пользователь для персонального промокода не найден")

    now_ts = int(time.time())
    expires_at = (now_ts + int(r.valid_hours) * 3600) if int(r.valid_hours or 0) > 0 else 0
    await arun(
        "INSERT INTO promocodes(code, reward_type, reward_value, max_uses, used_count, expires_at, is_active, created_by, created_at, new_users_only, personal_uid) "
        "VALUES(?,?,?,?,0,?,1,?,?,?,?)",
        (clean_code, r.reward_type, int(r.reward_value), int(r.max_uses), expires_at, int(admin["id"]), now_ts, 1 if r.new_users_only else 0, int(r.personal_uid or 0)),
    )
    global _admin_stats_cache
    _admin_stats_cache = None
    await adb_log(
        "INFO",
        "admin_promo_created",
        f"admin={admin['id']} code={clean_code} type={r.reward_type} val={r.reward_value} uses={r.max_uses} hours={r.valid_hours} new_only={r.new_users_only} personal_uid={r.personal_uid}",
        int(admin["id"]),
    )
    return {"ok": True, "code": clean_code}


@app.post("/api/admin/promos/{code}/toggle")
async def admin_toggle_promo(code: str, init_data: str = "", x_init_data: str = Header(default="")):
    admin = require_admin(x_init_data or init_data)
    clean_code = re.sub(r"[^A-Za-z0-9_-]", "", (code or "").strip().upper())
    rows = await arun("SELECT * FROM promocodes WHERE code=?", (clean_code,))
    if not rows:
        raise HTTPException(404, "Промокод не найден")
    new_state = 0 if int(rows[0].get("is_active") or 0) == 1 else 1
    await arun("UPDATE promocodes SET is_active=? WHERE code=?", (new_state, clean_code))
    global _admin_stats_cache
    _admin_stats_cache = None
    await adb_log("INFO", "admin_promo_toggle", f"admin={admin['id']} code={clean_code} active={new_state}", int(admin["id"]))
    return {"ok": True, "is_active": bool(new_state)}


@app.delete("/api/admin/promos/{code}")
async def admin_delete_promo(code: str, init_data: str = "", x_init_data: str = Header(default="")):
    admin = require_admin(x_init_data or init_data)
    clean_code = re.sub(r"[^A-Za-z0-9_-]", "", (code or "").strip().upper())
    await arun("DELETE FROM promo_redemptions WHERE code=?", (clean_code,))
    await arun("DELETE FROM promocodes WHERE code=?", (clean_code,))
    global _admin_stats_cache
    _admin_stats_cache = None
    await adb_log("INFO", "admin_promo_delete", f"admin={admin['id']} code={clean_code}", int(admin["id"]))
    return {"ok": True}


STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)


@app.get("/health")
@app.head("/health")
async def health():
    # Public readiness probe: do not disclose internal providers, models or URLs.
    try:
        await arun("SELECT 1")
    except Exception:
        return JSONResponse(status_code=503, content={"ok": False, "database": "error"})
    return {"ok": True, "database": "postgresql"}


def _resolve_static_file(*candidates: str) -> Path:
    base_dir = Path(__file__).resolve().parent
    for name in candidates:
        p1 = STATIC_DIR / name
        if p1.is_file():
            return p1
        p2 = base_dir / name
        if p2.is_file():
            return p2
    return STATIC_DIR / candidates[0]


@app.head("/")
async def index_head():
    return PlainTextResponse("", status_code=200)


@app.get("/")
async def index():
    return FileResponse(_resolve_static_file("index.html", "index_3.html", "index_2.html", "index2.html"), headers={"Cache-Control": "no-cache"})



@app.get("/api/admin/finance")
async def admin_finance(period: str = "month", init_data: str = "", x_init_data: str = Header(default="")):
    require_admin(x_init_data or init_data)
    now_ts = int(time.time())
    period_days = {"day": 1, "week": 7, "month": 30, "year": 365}.get(period, 30)
    start_ts = now_ts - period_days * 86400
    pay = (await arun(
        "SELECT COUNT(*) AS total, "
        "COUNT(*) FILTER (WHERE status='succeeded') AS succeeded, "
        "COUNT(*) FILTER (WHERE status='failed') AS failed, "
        "COUNT(*) FILTER (WHERE status='canceled') AS canceled, "
        "COUNT(*) FILTER (WHERE status='refunded') AS refunded, "
        "COALESCE(SUM(amount_rub) FILTER (WHERE status IN ('succeeded','refunded','refund_review') AND provider <> 'manual'),0) AS revenue_rub, "
        "COALESCE(SUM(stars) FILTER (WHERE status IN ('succeeded','refunded','refund_review') AND provider <> 'manual'),0) AS revenue_stars, "
        "(SELECT COALESCE(SUM(amount_rub),0) FROM payment_refunds "
        " WHERE status='succeeded' AND currency='RUB' AND created_at >= ?) AS refunds_rub "
        "FROM payments WHERE ts >= ?", (start_ts, start_ts)
    ))[0]
    users = (await arun(
        "SELECT COUNT(*) AS total, "
        "COUNT(*) FILTER (WHERE pro_until > ?) AS active, "
        "COUNT(*) FILTER (WHERE pro_until > ? AND pro_until <= ?) AS expiring, "
        "COUNT(*) FILTER (WHERE pro_until > 0 AND pro_until <= ?) AS expired "
        "FROM users",
        (now_ts, now_ts, now_ts + 7 * 86400, now_ts)
    ))[0]
    trend_rows = await arun(
        "SELECT TO_CHAR(TO_TIMESTAMP(ts) AT TIME ZONE 'UTC','YYYY-MM') AS month, "
        "COUNT(*) FILTER (WHERE status IN ('succeeded','refunded','refund_review') AND provider <> 'manual') AS paid_orders, "
        "COALESCE(SUM(amount_rub) FILTER (WHERE status IN ('succeeded','refunded','refund_review') AND provider <> 'manual'),0) AS revenue_rub "
        "FROM payments WHERE ts >= ? GROUP BY month ORDER BY month",
        (now_ts - 365 * 86400,)
    )
    total_users = int(users.get("total") or 0)
    active_subs = int(users.get("active") or 0)
    succeeded = int(pay.get("succeeded") or 0)
    revenue = float(pay.get("revenue_rub") or 0)
    return {
        "period": period,
        "period_days": period_days,
        "payments": {k: int(pay.get(k) or 0) for k in ("total","succeeded","failed","canceled","refunded")},
        "revenue_rub": revenue,
        "revenue_stars": int(pay.get("revenue_stars") or 0),
        "refunds_rub": float(pay.get("refunds_rub") or 0),
        "net_revenue_rub": revenue - float(pay.get("refunds_rub") or 0),
        "active_subscriptions": active_subs,
        "expiring_subscriptions": int(users.get("expiring") or 0),
        "expired_subscriptions": int(users.get("expired") or 0),
        "premium_conversion_pct": round(active_subs / total_users * 100, 2) if total_users else 0,
        "average_revenue_per_user": round(revenue / total_users, 2) if total_users else 0,
        "total_users": total_users,
        "trend": [{"month": r["month"], "paid_orders": int(r["paid_orders"] or 0), "revenue_rub": float(r["revenue_rub"] or 0)} for r in trend_rows],
        "note": "Историческая динамика активных подписок не хранится отдельно; график показывает успешные платные заказы по месяцам."
    }


@app.get("/admin")
async def admin_page():
    return FileResponse(_resolve_static_file("admin.html", "admin_3.html", "admin_2.html", "admin2.html"), headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")