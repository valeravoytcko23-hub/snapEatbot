"""
Модуль стыковки бота/бэкенда SnapEat с AI Relay (`bot_client.py`).
Подключается к `main.py` для текстового анализа еды, распознавания фото/этикеток
и генерации рационов с нормализацией КБЖУ и безопасным фолбэком.
"""

from __future__ import annotations

import json
import re
from typing import Any

try:
    from bot_client import ask_ai_json_via_relay, ask_ai_via_relay  # type: ignore
except ImportError:
    import os
    import httpx
    import hashlib
    import hmac
    import secrets
    import time

    async def ask_ai_via_relay(
        prompt: str,
        system_prompt: str = "",
        temperature: float = 0.3,
        model: str | None = None,
        image_base64: str | None = None,
        image_mime: str = "image/jpeg",
    ) -> str:
        relay_url = (os.getenv("AI_RELAY_URL") or "").strip().rstrip("/")
        secret = (os.getenv("RELAY_SECRET") or "").strip()
        if not relay_url:
            raise RuntimeError("AI_RELAY_URL не задан и модуль bot_client недоступен")
        if not secret:
            raise RuntimeError("RELAY_SECRET обязателен для подписанных запросов к AI Relay")
        payload: dict[str, Any] = {
            "prompt": prompt,
            "system_prompt": system_prompt,
            "temperature": temperature,
        }
        if model:
            payload["model"] = model
        if image_base64:
            payload["image_base64"] = image_base64
            payload["image_mime"] = image_mime
        body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        timestamp = str(int(time.time()))
        nonce = secrets.token_hex(16)
        body_hash = hashlib.sha256(body_bytes).hexdigest()
        signed = f"{timestamp}\\n{nonce}\\n{body_hash}".encode("utf-8")
        signature = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {secret}",
            "X-Relay-Secret": secret,
            "X-Relay-Timestamp": timestamp,
            "X-Relay-Nonce": nonce,
            "X-Relay-Signature": signature,
        }
        async with httpx.AsyncClient(timeout=35.0) as client:
            resp = await client.post(relay_url, headers=headers, content=body_bytes)
            resp.raise_for_status()
            data = resp.json()
        for key in ("text", "content", "reply", "answer", "result"):
            if isinstance(data, dict) and isinstance(data.get(key), str):
                return data[key]
        return json.dumps(data, ensure_ascii=False)

    async def ask_ai_json_via_relay(
        prompt: str,
        system_prompt: str = "",
        temperature: float = 0.2,
        model: str | None = None,
        image_base64: str | None = None,
        image_mime: str = "image/jpeg",
    ) -> dict[str, Any]:
        raw = await ask_ai_via_relay(
            prompt=prompt,
            system_prompt=system_prompt,
            temperature=temperature,
            model=model,
            image_base64=image_base64,
            image_mime=image_mime,
        )
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.I | re.S)
        try:
            parsed = json.loads(cleaned)
            return parsed if isinstance(parsed, dict) else {"items": parsed}
        except Exception:
            m = re.search(r"\{.*\}", cleaned, flags=re.S)
            if m:
                parsed = json.loads(m.group(0))
                if isinstance(parsed, dict):
                    return parsed
            return {"items": [], "note": raw.strip()}


def _to_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).replace(",", ".").strip()
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else default


def scale_nutrition_item(item: dict[str, Any], target_grams: float) -> dict[str, Any]:
    """
    Пересчитывает КБЖУ позиции под целевой вес в граммах.
    Поддерживает оба набора ключей (calories/kcal, protein/p, fat/f, carbs/c).
    """
    out = dict(item)
    new_g = max(0.0, _to_float(target_grams, 0.0))
    old_g = max(0.0, _to_float(out.get("grams") or out.get("weight_g"), 0.0))
    out["grams"] = round(new_g, 1) if new_g % 1 else int(new_g)

    if old_g > 0:
        ratio = new_g / old_g
        for primary, alias in (
            ("calories", "kcal"),
            ("protein", "p"),
            ("fat", "f"),
            ("carbs", "c"),
        ):
            src_val = out.get(primary) if out.get(primary) is not None else out.get(alias)
            scaled = round(_to_float(src_val, 0.0) * ratio, 1)
            out[primary] = scaled
            out[alias] = scaled
    return out


def normalize_food_analysis(
    payload: dict[str, Any],
    *,
    label_mode: bool = False,
) -> dict[str, Any]:
    """
    Приводит ответ модели к единому формату списка блюд/позиций с итогами
    и совместимыми полями (calories/kcal, protein/p, fat/f, carbs/c).
    """
    raw_items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(raw_items, list):
        raw_items = []

    items: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or raw.get("title") or "Блюдо").strip() or "Блюдо"
        grams = max(0.0, _to_float(raw.get("grams") or raw.get("weight_g"), 100.0))
        calories = max(0.0, _to_float(raw.get("calories") if raw.get("calories") is not None else raw.get("kcal"), 0.0))
        protein = max(0.0, _to_float(raw.get("protein") if raw.get("protein") is not None else raw.get("proteins") or raw.get("p"), 0.0))
        fat = max(0.0, _to_float(raw.get("fat") if raw.get("fat") is not None else raw.get("fats") or raw.get("f"), 0.0))
        carbs = max(0.0, _to_float(raw.get("carbs") if raw.get("carbs") is not None else raw.get("carbohydrates") or raw.get("c"), 0.0))

        g_norm = round(grams, 1) if grams % 1 else int(grams)
        cal_norm = round(calories, 1)
        p_norm = round(protein, 1)
        f_norm = round(fat, 1)
        c_norm = round(carbs, 1)

        items.append(
            {
                "name": name,
                "grams": g_norm,
                "calories": cal_norm,
                "kcal": cal_norm,
                "protein": p_norm,
                "p": p_norm,
                "fat": f_norm,
                "f": f_norm,
                "carbs": c_norm,
                "c": c_norm,
                "is_label": bool(label_mode or raw.get("is_label")),
            }
        )

    tot_cal = round(sum(i["calories"] for i in items), 1)
    tot_p = round(sum(i["protein"] for i in items), 1)
    tot_f = round(sum(i["fat"] for i in items), 1)
    tot_c = round(sum(i["carbs"] for i in items), 1)
    tot_g = round(sum(_to_float(i["grams"], 0.0) for i in items), 1)

    totals = {
        "calories": tot_cal,
        "kcal": tot_cal,
        "protein": tot_p,
        "p": tot_p,
        "fat": tot_f,
        "f": tot_f,
        "carbs": tot_c,
        "c": tot_c,
        "grams": tot_g,
    }

    return {
        "items": items,
        "totals": totals,
        "note": str((payload.get("note") or payload.get("comment") or "") if isinstance(payload, dict) else "").strip(),
    }


async def analyze_food_via_relay(
    *,
    query_text: str = "",
    image_base64: str | None = None,
    image_mime: str = "image/jpeg",
    label_mode: bool = False,
    model: str | None = None,
) -> dict[str, Any]:
    """
    Анализирует текст блюда или фото/этикетку через AI Relay и возвращает нормализованный результат.
    """
    mode_hint = (
        "Это фото этикетки или состава продукта: считывай значения с упаковки и укажи вес порции/упаковки в граммах."
        if label_mode
        else "Оцени блюда, примерный вес в граммах и КБЖУ."
    )
    system_prompt = (
        "Ты нутрициолог и парсер питания SnapEat. "
        "Отвечай ТОЛЬКО валидным JSON-объектом без markdown и пояснений вне JSON. "
        'Схема: {"items": [{"name": str, "grams": number, "calories": number, "protein": number, "fat": number, "carbs": number}], "note": str}. '
        + mode_hint
    )
    user_prompt = query_text.strip() or (
        "Распознай этикетку и КБЖУ на фото."
        if label_mode
        else "Определи блюда на фото, их вес в граммах и КБЖУ."
    )

    data = await ask_ai_json_via_relay(
        prompt=user_prompt,
        system_prompt=system_prompt,
        temperature=0.2,
        model=model,
        image_base64=image_base64,
        image_mime=image_mime,
    )
    return normalize_food_analysis(data, label_mode=label_mode)


async def generate_meal_plan_via_relay(
    *,
    target_calories: int,
    preferences: str = "",
    model: str | None = None,
) -> dict[str, Any]:
    """
    Генерирует суточный рацион под целевую калорийность через AI Relay.
    """
    system_prompt = (
        "Ты составитель рационов питания SnapEat. "
        "Отвечай ТОЛЬКО валидным JSON-объектом без markdown. "
        'Схема: {"target_calories": number, "days": [{"meal": str, "items": [{"name": str, "grams": number, "calories": number, "protein": number, "fat": number, "carbs": number}]}], "tips": str}.'
    )
    prompt = (
        f"Составь рацион на день с целью около {target_calories} ккал. "
        f"Пожелания и ограничения: {preferences.strip() or 'без особых ограничений'}."
    )
    parsed = await ask_ai_json_via_relay(
        prompt=prompt,
        system_prompt=system_prompt,
        temperature=0.4,
        model=model,
    )
    if "target_calories" not in parsed:
        parsed["target_calories"] = target_calories
    return parsed


async def ask_freeform_via_relay(
    prompt: str,
    system_prompt: str = "Ты ассистент сервиса питания SnapEat.",
    model: str | None = None,
) -> str:
    return await ask_ai_via_relay(
        prompt=prompt,
        system_prompt=system_prompt,
        temperature=0.3,
        model=model,
    )
