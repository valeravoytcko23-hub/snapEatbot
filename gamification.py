"""Lightweight, deterministic SnapEat habit gamification helpers.

All rewards are based on existing diary and hydration records; this module does
not introduce new user-facing data-entry requirements.
"""
from __future__ import annotations

from datetime import date
from typing import Iterable


DAILY_TASKS = (
    {"id": "diary", "title": "Заполни дневник питания", "description": "Добавь хотя бы одну запись за день", "icon": "🥗", "xp": 10, "target": 1, "unit": "запись"},
    {"id": "meals", "title": "Три приёма пищи", "description": "Отметь три разных приёма пищи", "icon": "🍽️", "xp": 20, "target": 3, "unit": "приёма"},
    {"id": "water", "title": "Водный баланс", "description": "Достигни своего дневного ориентира по воде", "icon": "💧", "xp": 20, "target": 100, "unit": "%"},
    {"id": "protein", "title": "Цель по белку", "description": "Набери свою дневную норму белка", "icon": "💪", "xp": 20, "target": 100, "unit": "%"},
)

ACHIEVEMENTS = (
    {"id": "first_day", "title": "Первый шаг", "description": "Первый день с записью в дневнике", "icon": "🌱", "xp": 20},
    {"id": "diary_7", "title": "Неделя осознанности", "description": "7 разных дней с записями", "icon": "📘", "xp": 40},
    {"id": "diary_30", "title": "В ритме SnapEat", "description": "30 дней с записями", "icon": "🗓️", "xp": 100},
    {"id": "diary_100", "title": "Большой путь", "description": "100 дней с записями", "icon": "🏅", "xp": 250},
    {"id": "streak_3", "title": "Три дня подряд", "description": "Серия из 3 дней", "icon": "🔥", "xp": 30},
    {"id": "streak_7", "title": "Целая неделя", "description": "Серия из 7 дней", "icon": "🏆", "xp": 70},
    {"id": "streak_14", "title": "Две недели в деле", "description": "Серия из 14 дней", "icon": "⚡", "xp": 120},
    {"id": "streak_30", "title": "Железная привычка", "description": "Серия из 30 дней", "icon": "💎", "xp": 300},
    {"id": "three_meals", "title": "Полный рацион", "description": "Три разных приёма пищи за день", "icon": "🍽️", "xp": 25},
    {"id": "water_7", "title": "Водный ритм", "description": "Достигни цели по воде 7 раз", "icon": "💧", "xp": 50},
)


def build_daily_tasks(entry_count: int, meal_count: int, water_ml: int, water_goal: int,
                      protein_g: float, protein_goal: float) -> list[dict]:
    water_pct = min(100, round(max(0, water_ml) / max(1, water_goal) * 100))
    protein_pct = min(100, round(max(0, protein_g) / max(1, protein_goal) * 100)) if protein_goal > 0 else 0
    values = {
        "diary": (min(max(0, entry_count), 1), 1, bool(entry_count)),
        "meals": (min(max(0, meal_count), 3), 3, meal_count >= 3),
        "water": (water_pct, 100, water_goal > 0 and water_ml >= water_goal),
        "protein": (protein_pct, 100, protein_goal > 0 and protein_g >= protein_goal),
    }
    result = []
    for definition in DAILY_TASKS:
        if definition["id"] == "protein" and protein_goal <= 0:
            continue
        progress, target, done = values[definition["id"]]
        result.append({
            **definition,
            "progress": progress,
            "target": target,
            "done": bool(done),
        })
    return result


def level_for_xp(total_xp: int) -> dict:
    xp = max(0, int(total_xp or 0))
    level = xp // 100 + 1
    current = xp % 100
    return {
        "level": level,
        "title": ("Новичок", "Исследователь", "Знаток", "Профи", "Мастер")[min((level - 1) // 5, 4)],
        "xp": xp,
        "current_xp": current,
        "next_level_xp": 100,
        "progress_pct": current,
        "remaining_xp": 100 - current,
    }


def longest_streak(days: Iterable[str]) -> int:
    parsed = sorted({date.fromisoformat(str(value)) for value in days})
    best = current = 0
    previous = None
    for current_day in parsed:
        current = current + 1 if previous and (current_day - previous).days == 1 else 1
        best = max(best, current)
        previous = current_day
    return best
