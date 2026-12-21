from datetime import date, datetime
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def today_ist() -> date:
    """Business dates (expiry windows) are Indian calendar days, not server days."""
    return datetime.now(IST).date()
