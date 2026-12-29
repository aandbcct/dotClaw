"""在本机从本人原文挑选可分离的公开问题，原句不进入外部判断。"""

from datetime import datetime, timedelta
import re
import sqlite3
from zoneinfo import ZoneInfo

# 只传固定问题，不能将姓名、行程或页面主题插值到模型输入。
_QUESTIONS = {
    r"少走|步行|走路|接驳|无障碍": "有无减少步行的接驳或入口安排？",
    r"开放|开门|闭馆|营业|开放时间": "目前有哪些开放时间或闭馆安排？",
    r"票价|门票|预约|免票": "有哪些票价或预约要求？",
    r"班次|公交|交通|线路|发车|停运": "有哪些班次或线路变化？",
    r"版本|更新|发布|兼容|升级": "目前有哪些版本发布或兼容性变化？",
    r"报名|申请|截止|提交材料": "目前有哪些报名条件、所需材料或截止安排？",
    r"文档|示例|示范|用途|用法": "页面明确说明了什么用途或使用限制？",
}
_CHANGED = re.compile(r"不去|不要|别查|不想|不用|取消|放弃|算了|改期|改到|改成|换成|推迟|提前到|下次再|不打算|不考虑|作废|不需要|先搁|暂缓|不再|弄错|说错|更正|看错|记错|延期|再说吧")
_EXCLUDE = re.compile(r"如果|要是|假设|假如|万一|比如|例如|也许|或许|可能|没打算|没有计划|听说|转述|[「『“”」』\x22]|说[，,:：]?我|你觉得|上次|刚才|之前说|能否|是否|[？?]|吗[。，！]?$")
_AFFIRM = re.compile(r"^(?:我(?:们)?(?:这次)?|这次我?)?(?:今天|明天|后天|本周末|周末|下周|最近|今年|下个月)?(?:想(?!问|知道|了解|起)|计划|准备|打算|决定|要去|希望|需要|确定要)")


def question(text: str) -> str | None:
    """只识别明确本人意向和具体困难，其他表达保留在对话内。"""
    if len(text) > 500 or _CHANGED.search(text) or _EXCLUDE.search(text) or not _AFFIRM.match(text.strip()):
        return None
    return next((value for pattern, value in _QUESTIONS.items() if re.search(pattern, text)), None)


def deadline(text: str, accepted: datetime, zone: ZoneInfo) -> datetime | None:
    """按本地自然日计算明确的日期，含糊或矛盾的时间不扩大窗口。"""
    local = accepted.astimezone(zone)
    end = accepted + timedelta(days=7)
    if re.search(r"下周|下月|下个月|明年|下个|月底|周[一二三四五六日天]|星期|下星期", text):
        return None
    dates = re.findall(r"(?:(\d{4})[-年])?(\d{1,2})[月-](\d{1,2})[日号]?", text)
    relative = re.findall("今天|明天|后天|周末", text)
    if len(dates) + len(relative) > 1:
        return None
    day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if dates:
        year, month, date = dates[0]
        try:
            day = day.replace(year=int(year or day.year), month=int(month), day=int(date))
        except ValueError:
            return None
    elif relative:
        day += timedelta(days={"今天": 0, "明天": 1, "后天": 2, "周末": 6-local.weekday()}[relative[0]])
    elif not re.search(r"点|:\d\d|之前|截止|前往", text):
        return end
    clock = re.search(r"(\d{1,2})(?:点|:)(\d{1,2})?", text)
    if clock:
        hour, minute = int(clock[1]), int(clock[2] or 0)
        if hour > 23 or minute > 59:
            return None
        return min(end, day.replace(hour=hour, minute=minute))
    return min(end, day + timedelta(days=1)) if dates or relative else end


def original(c: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row | None:
    """锚点、消息、版本与原文必须同时匹配。"""
    return c.execute("""SELECT seq,episode_id FROM assistant_turns WHERE assistant_id='personal'
        AND id=? AND user_message_id=? AND raw_revision=? AND accepted_at=? AND phase='ended'
        AND substr(user_text,?+1,length(?))=?""", (row["turn_id"], row["user_message_id"],
        row["raw_revision"], row["accepted_at"], row["start_char"], row["quote"], row["quote"])).fetchone()


def changed(text: str, subject: str) -> bool:
    """明确指向其他事情的否定不撤销本次计划，省略对象的撤回仍立即生效。"""
    # 只整理原分享时，限制追加动作不等于放弃原计划。
    text = re.sub(r"(?:不要|不用|无需|不必|别)(?:再)?(?:外查|上网|预订|下单|写文件)(?=[，。；、,;！!\s]|$)", "", text)
    match = _CHANGED.search(text)
    if not match:
        return False
    if subject in text.casefold():
        return True
    # 例如“今天不想买奶茶”，否定后有明确的另一项动作和宾语。
    if re.search(r"(?:不想|不用|不要|不需要|不打算)(?:再)?(?:买|吃|喝|写|订购|打印|寄送|播放).{2,}", text):
        return False
    return True


def invalid_reason(c: sqlite3.Connection, row: sqlite3.Row, now: datetime, pending: str = "") -> str | None:
    turn = original(c, row)
    if not turn:
        return "原话已变更"
    if now >= datetime.fromisoformat(row["expires_at"]):
        return "适用时间已过"
    if changed(pending, row["intent"]):
        return "当前安排已变化"
    for later in c.execute("""SELECT user_text,phase FROM assistant_turns
            WHERE assistant_id='personal' AND seq>? ORDER BY seq""", (turn["seq"],)):
        if changed(later["user_text"], row["intent"]):
            return "后续已改口或取消"
        if later["phase"] != "ended":
            return "有新消息，尚未核实"
    return None
