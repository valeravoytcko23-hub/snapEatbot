"""
Модуль стыковки бота/бэкенда SnapEat с AI Relay (`bot_client.py`).
Подключается к `main.py` для текстового анализа еды, распознавания фото/этикеток
и генерации рационов с нормализацией КБЖУ и фолбэком.
"""

from typing import Any

from bot_client import ask_ai_json_via_relay, ask_ai_via_relay


def scale_nutrition_item(item: dict[str, Any], target_grams: float) -> dict[str, Any]:
    """
    Пересчитывает КБЖУ позиции под целевой вес в граммах.
    Если исходный вес > 0, масштабирует пропорционально; при grams == 0 просто обновляет вес.
    """
    out = dict(item)
    new_g = max(0.0, float(target_grams))
    old_g = max(0.0, float(out.get("grams") or 0.0))
    out["grams"] = round(new_g, 1) if new_g % 1 else int(new_g)

    if old_g > 0:
        ratio = new_g / old_g
        for field in ("calories", "protein", "fat", "carbs"):
            val = float(out.get(field) or 0.0)
            out[field] = round(val * ratio, 1)
    return out


def normalize_food_analysis(
    payload: dict[str, Any],
    *,
    label_mode: bool = False,
) -> dict[str, Any]:
    """
    Приводит ответ модели к единому формату списка блюд/позиций с итогами.
    """
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raw_items = []

    items: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or raw.get("title") or "Блюдо").strip()
        grams = max(0.0, float(raw.get("grams") or raw.get("weight_g") or 100.0))
        calories = max(0.0, float(raw.get("calories") or raw.get("kcal") or 0.0))
        protein = max(0.0, float(raw.get("protein") or raw.get("proteins") or 0.0))
        fat = max(0.0, float(raw.get("fat") or raw.get("fats") or 0.0))
        carbs = max(0.0, float(raw.get("carbs") or raw.get("carbohydrates") or 0.0))

        items.append(
            {
                "name": name,
                "grams": round(grams, 1) if grams % 1 else int(grams),
                "calories": round(calories, 1),
                "protein": round(protein, 1),
                "fat": round(fat, 1),
                "carbs": round(carbs, 1),
                "is_label": bool(label_mode or raw.get("is_label")),
            }
        )

    totals = {
        "calories": round(sum(i["calories"] for i in items), 1),
        "protein": round(sum(i["protein"] for i in items), 1),
        "fat": round(sum(i["fat"] for i in items), 1),
        "carbs": round(sum(i["carbs"] for i in items), 1),
        "grams": round(sum(float(i["grams"]) for i in items), 1),
    }

    return {
        "items": items,
        "totals": totals,
        "note": str(payload.get("note") or payload.get("comment") or "").strip(),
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
        "Схема: {"items": [{"name": str, "grams": number, "calories": number, "protein": number, "fat": number, "carbs": number}], "note": str}. "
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
        "Схема: {"target_calories": number, "days": [{"meal": str, "items": [{"name": str, "grams": number, "calories": number, "protein": number, "fat": number, "carbs": number}]}], "tips": str}."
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
