from analytics import build_analytics

def test_analytics_averages_and_weekly_goal_completion():
    result = build_analytics(7, "2026-01-07",
        [{"day": "2026-01-05", "kcal": 2000, "p": 120, "f": 60, "c": 220, "entries": 2},
         {"day": "2026-01-06", "kcal": 1000, "p": 50, "f": 30, "c": 100, "entries": 1}],
        [{"day": "2026-01-01", "weight": 80}, {"day": "2026-01-05", "weight": 79.8}],
        {"kcal": 2000, "p": 120, "f": 60, "c": 220}, 70, "lose")
    assert result["averages"]["kcal"] == 1500
    assert result["days_with_entries"] == 2
    assert result["goal_days"] == 1
    assert result["goal_completion_pct"] == 50

def test_forecast_requires_sufficient_weight_history():
    result = build_analytics(30, "2026-02-01", [],
        [{"day": "2026-01-03", "weight": 82}, {"day": "2026-01-15", "weight": 81.5},
         {"day": "2026-01-28", "weight": 81}],
        {"kcal": 2000, "p": 120}, 75, "lose")
    assert result["weight"]["forecast"]["available"] is True

def test_invalid_period_is_rejected():
    try:
        build_analytics(14, "2026-01-01", [], [], {}, None, "keep")
    except ValueError:
        return
    raise AssertionError("invalid period should fail")
