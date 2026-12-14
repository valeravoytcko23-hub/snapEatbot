"""SnapEat weighted AI credit policy. Monetary reservations are conservative budget units."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation

FREE_MONTHLY_CREDITS = 5
FREE_DAILY_OPERATIONS = 1
FREE_MONTHLY_PHOTO_OPERATIONS = 2
PRO_PERIOD_CREDITS = 100
PRO_DAILY_CREDITS = 10
FREE_MONTHLY_SPEND_USD = Decimal("0.05")
PRO_PERIOD_SPEND_USD = Decimal("0.75")
GLOBAL_MONTHLY_SPEND_USD = Decimal("83.33")
OPERATION_CREDITS = {"food_text":1,"food_voice":2,"food_photo":2,"food_label":2,"coach":1,"daily_mealplan":5,"weekly_mealplan": 10,"meal_alternative":1,"ingredient_alternative":1,"prep_plan":2,"profile_tuning":1,"analytics_insight":1}

def operation_credits(feature: str) -> int:
    key=str(feature or "").strip().lower()
    if key not in OPERATION_CREDITS: raise ValueError(f"Unknown AI feature: {key or '<empty>'}")
    return OPERATION_CREDITS[key]

def rolling_period(now_ts: int, pro_started_at: int | None = None) -> tuple[int,int,str]:
    now=datetime.fromtimestamp(int(now_ts),tz=timezone.utc)
    if not pro_started_at:
        start=datetime(now.year,now.month,1,tzinfo=timezone.utc)
        end=datetime(now.year+(now.month==12),1 if now.month==12 else now.month+1,1,tzinfo=timezone.utc)
        return int(start.timestamp()),int(end.timestamp()),start.strftime("%Y-%m")
    anchor=datetime.fromtimestamp(int(pro_started_at),tz=timezone.utc)
    elapsed=max(0,int((now-anchor).total_seconds()//(30*86400)))
    start=anchor+timedelta(days=30*elapsed); end=start+timedelta(days=30)
    return int(start.timestamp()),int(end.timestamp()),f"pro:{int(start.timestamp())}"

def estimate_cost_usd(prompt_tokens:int,completion_tokens:int,input_rate,output_rate)->Decimal:
    try:
        ir,orr=Decimal(str(input_rate)),Decimal(str(output_rate))
        if ir<=0 or orr<=0: raise ValueError("AI model pricing must be configured with positive rates")
        return ((Decimal(max(0,int(prompt_tokens)))*ir+Decimal(max(0,int(completion_tokens)))*orr)/Decimal(1_000_000)).quantize(Decimal("0.000001"))
    except (InvalidOperation,TypeError) as exc: raise ValueError("AI model pricing is missing or invalid") from exc

def weekly_period_key(now_ts: int) -> str:
    """Return the ISO week key in the app's Moscow business timezone."""
    local = datetime.fromtimestamp(int(now_ts), tz=ZoneInfo("Europe/Moscow"))
    iso = local.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"

def mealplan_uses_ai(source:str|None)->bool:
    return str(source or "").strip().lower() in {"pro","ticket"}

def food_feature(text:str="",image:str="",label_mode:bool=False,voice:bool=False)->str:
    if voice: return "food_voice"
    if image: return "food_label" if label_mode else "food_photo"
    return "food_text"
