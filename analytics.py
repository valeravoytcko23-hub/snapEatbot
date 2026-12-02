"""Premium analytics derived from diary and weight history."""
from datetime import date, timedelta
from math import isfinite

def _number(value, default=0.0):
    try:
        result = float(value)
        return result if isfinite(result) else default
    except (TypeError, ValueError):
        return default

def build_analytics(days, end_day, entries, weights, targets, target_weight=None, goal="keep"):
    if days not in (7, 30, 90):
        raise ValueError("days must be 7, 30 or 90")
    end = date.fromisoformat(end_day)
    start = end - timedelta(days=days - 1)
    daily = {}
    for i in range(days):
        key = (start + timedelta(days=i)).isoformat()
        daily[key] = {"day": key, "kcal": 0.0, "p": 0.0, "f": 0.0, "c": 0.0, "entries": 0}
    for row in entries:
        key = str(row.get("day") or "")
        if key not in daily:
            continue
        for field in ("kcal", "p", "f", "c"):
            daily[key][field] += _number(row.get(field))
        daily[key]["entries"] += int(_number(row.get("entries"), 1))
    for item in daily.values():
        for field in ("kcal", "p", "f", "c"):
            item[field] = round(item[field], 1)
    active = [item for item in daily.values() if item["entries"] > 0]
    count = len(active)
    averages = {field: round(sum(item[field] for item in active) / count, 1) if count else 0 for field in ("kcal", "p", "f", "c")}
    safe_targets = {field: max(0.0, _number(targets.get(field))) for field in ("kcal", "p", "f", "c")}
    completed = []
    for item in active:
        kcal_ok = safe_targets["kcal"] > 0 and 0.8 * safe_targets["kcal"] <= item["kcal"] <= 1.2 * safe_targets["kcal"]
        protein_ok = safe_targets["p"] <= 0 or item["p"] >= 0.8 * safe_targets["p"]
        completed.append(bool(kcal_ok and protein_ok))
    weeks = {}
    for item, done in zip(active, completed):
        day = date.fromisoformat(item["day"])
        monday = (day - timedelta(days=day.weekday())).isoformat()
        bucket = weeks.setdefault(monday, {"week_start": monday, "logged_days": 0, "goal_days": 0})
        bucket["logged_days"] += 1
        bucket["goal_days"] += int(done)
    weekly = []
    for bucket in sorted(weeks.values(), key=lambda x: x["week_start"]):
        bucket["completion_pct"] = round(bucket["goal_days"] / bucket["logged_days"] * 100) if bucket["logged_days"] else 0
        weekly.append(bucket)
    weight_points = []
    for row in weights:
        try:
            day, value = date.fromisoformat(str(row.get("day"))), _number(row.get("weight"))
        except (TypeError, ValueError):
            continue
        if start <= day <= end and 30 <= value <= 300:
            weight_points.append({"day": day.isoformat(), "weight": round(value, 1)})
    weight_points.sort(key=lambda x: x["day"])
    weight_change = round(weight_points[-1]["weight"] - weight_points[0]["weight"], 1) if len(weight_points) >= 2 else None
    target = _number(target_weight, 0)
    forecast = {"available": False, "estimated_date": None, "kg_per_week": None, "note": "Недостаточно регулярных замеров для оценки"}
    if len(weight_points) >= 3:
        first_day, last_day = date.fromisoformat(weight_points[0]["day"]), date.fromisoformat(weight_points[-1]["day"])
        if (last_day - first_day).days >= 14 and target >= 30:
            xs = [(date.fromisoformat(p["day"]) - first_day).days for p in weight_points]
            ys = [p["weight"] for p in weight_points]
            xm, ym = sum(xs) / len(xs), sum(ys) / len(ys)
            denom = sum((x - xm) ** 2 for x in xs)
            slope = sum((x - xm) * (y - ym) for x, y in zip(xs, ys)) / denom if denom else 0
            current = ys[-1]
            direction_ok = (goal == "lose" and slope < -0.005 and target < current) or (goal == "gain" and slope > 0.005 and target > current) or (goal == "keep" and abs(current - target) <= 0.5)
            if direction_ok:
                days_left = 0 if abs(current - target) <= 0.2 else (target - current) / slope
                if 0 <= days_left <= 730:
                    forecast = {"available": True, "estimated_date": (last_day + timedelta(days=round(days_left))).isoformat(), "kg_per_week": round(slope * 7, 2), "note": "Ориентировочная оценка по линейному тренду последних замеров, не гарантия результата"}
    return {"period_days": days, "from": start.isoformat(), "to": end.isoformat(), "days_with_entries": count, "averages": averages, "targets": {k: round(v, 1) for k, v in safe_targets.items()}, "daily": list(daily.values()), "weekly": weekly, "weight": {"points": weight_points, "change_kg": weight_change, "current_kg": weight_points[-1]["weight"] if weight_points else None, "target_kg": round(target, 1) if target else None, "forecast": forecast}, "goal_days": sum(completed), "goal_completion_pct": round(sum(completed) / count * 100) if count else 0}
