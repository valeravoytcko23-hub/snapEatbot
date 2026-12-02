"""Small, dependency-free policy helpers for keeping Free AI usage inexpensive."""


def mealplan_uses_ai(source: str | None) -> bool:
    """Only Pro and paid meal-plan tickets may invoke a paid model."""
    return str(source or "").strip().lower() in {"pro", "ticket"}
