"""在个人日历的时区内核对本轮实际说出的终点，不从模型生成日期反推同意。"""

from datetime import datetime, timedelta
import re
from zoneinfo import ZoneInfo


def require_deadline(c, text: str, end: datetime, now: datetime) -> None:
    zone = ZoneInfo(c.execute("SELECT timezone FROM calendar_preferences WHERE id=1").fetchone()[0])
    local = now.astimezone(zone)
    until = end.astimezone(zone)
    match = re.search(r"(?:到|截至|截止至?)\s*((?:(?:\d{4})[-年])?\d{1,2}[-月]\d{1,2}[日号]?|(?:本|这|下)?周[一二三四五六日天]|今天|明天|后天)"
                      r"\s*(晚上?|下午|上午|中午|早上)?\s*(?:(\d{1,2})(?:点|:|：)(\d{1,2})?分?)?", text)
    if not match or end <= now:
        raise ValueError("请明确未来的截止日期及时间")
    day, period, hour, minute = match.groups()
    date = local.date()
    if "周" in day:
        index = "一二三四五六日".index(day[-1].replace("天", "日"))
        delta = index - local.weekday()
        if day.startswith("下") or delta < 0 and day.startswith("周"):
            delta += 7
        date += timedelta(days=delta)
    elif day.endswith("天"):
        date += timedelta(days={"今天": 0, "明天": 1, "后天": 2}[day])
    else:
        parts = [int(n) for n in re.findall(r"\d+", day)]
        date = date.replace(year=parts[0] if len(parts) == 3 else date.year, month=parts[-2], day=parts[-1])
    if not hour:
        raise ValueError("请确认截止的具体钟点")
    h = int(hour)
    if period in ("下午", "晚", "晚上") and h < 12:
        h += 12
    if (until.date(), until.hour, until.minute, until.second, until.microsecond) != (date, h, int(minute or 0), 0, 0):
        raise ValueError("约定截止与本人原话不一致")
