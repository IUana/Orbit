"""从一句话里认出点名的某一天：几月几日、周几。

由代码认而不是交给模型：模型换算“下周五”会差一周，而且每次不一定一样。学习路径的期限和邀约的日子共用。
一周从周一算起，“下周五”是下一个周一开始的那一周的周五。
"""
import calendar
import re
from datetime import date, timedelta

# 没写年份时只认“3 月 5 日”和“3/5 前”：“3-5 天”“1/2”不是日期
_ABS = re.compile(r"(?<!\d)(?:(\d{4})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})(?!\d)|()(\d{1,2})\s*月\s*(\d{1,2})(?!\d)"
                  r"|()(\d{1,2})[-/](\d{1,2})(?=\s*[日号]?\s*(?:之前|以前|前|截止)))")
WEEKDAY = re.compile(r"(?<![每个上\d一二两三四五六七八九十])(下下|下|这|本)?个?(?:周|星期|礼拜)([一二三四五六日天末])")


def day_named(s: str, today: date) -> date | None:
    """句子里点名的某一天；已经过去的算下一次。没点名就是 None。“周末”按周日算（期限用；邀约自己先处理周末）。"""
    for m in _ABS.finditer(s):
        y, mo, d = (g for g in m.groups() if g is not None)
        try:
            day = date(int(y or today.year), int(mo), int(d))
            if day < today and not y:
                day = date(today.year + 1, int(mo), int(d))
        except ValueError:
            continue
        if day >= today:
            return day
    monday = today - timedelta(days=today.weekday())
    m = WEEKDAY.search(s)
    if m:
        idx = "一二三四五六日".find(m.group(2).replace("天", "日").replace("末", "日"))
        weeks = {"下下": 2, "下": 1}.get(m.group(1), 0)
        day = monday + timedelta(days=idx + 7 * weeks)
        return day if day >= today else day + timedelta(days=7)
    return None


_DIGIT = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"两": 2}
NUMBER = r"(\d{1,3}|[一二两三四五六七八九]?十[一二三四五六七八九]?|[一二两三四五六七八九])"
_SPANS = [(re.compile(rf"(?<!第){NUMBER}\s*{unit}(?!前)"), days)
          for unit, days in (("(?:天|日)", 1), ("(?:个)?\\s*(?:周|星期|礼拜)", 7), ("个月", 30))]
_MONTH_END = re.compile(rf"{NUMBER}\s*月(?:份)?(?:底|末|前|结束|$|(?=[，。,.\s]))")
_NEAR = {"今天": 0, "今晚": 0, "明天": 1, "明晚": 1, "后天": 2}


def number(s: str) -> int:
    if s.isdigit():
        return int(s)
    if "十" in s:
        a, b = s.split("十")
        return (_DIGIT[a] if a else 1) * 10 + (_DIGIT[b] if b else 0)
    return _DIGIT[s]


def _month_end(year: int, month: int) -> date:
    year, month = year + (month - 1) // 12, (month - 1) % 12 + 1
    return date(year, month, calendar.monthrange(year, month)[1])


def end_named(s: str, today: date) -> date | None:
    """一件事做到哪天为止（重点清单用，D100）：点名的日子、“下周”“月底”“一月底”“年底”，和“再延三天”。认不出是 None。"""
    s = " ".join(str(s or "").split())
    if day := day_named(s, today):
        return day
    if near := next((n for word, n in _NEAR.items() if word in s), None):
        return today + timedelta(days=near)
    if m := re.search(r"(下下|下|这|本)个?(?:周|星期|礼拜)", s):
        return today - timedelta(days=today.weekday()) + timedelta(days={"下下": 20, "下": 13}.get(m[1], 6))
    if re.search(r"下个?月", s):
        return _month_end(today.year, today.month + 1)
    if (m := _MONTH_END.search(s)) and 1 <= (month := number(m[1])) <= 12:
        return _month_end(today.year + (month < today.month), month)
    if "月底" in s or "这个月" in s or "本月" in s:
        return _month_end(today.year, today.month)
    if "年底" in s or "今年" in s or "元旦前" in s:
        return date(today.year, 12, 31)
    return next((today + timedelta(days=number(m[1]) * days) for rx, days in _SPANS if (m := rx.search(s))), None)


def said_numbers(s: str, today: date) -> set[int]:
    """一句话里说到的数字，中文数字、“下周五”也换算出来：核对模型写的数字是不是原话里有的。"""
    out = {int(n) for n in re.findall(r"\d+", s)} | {number(n) for n in re.findall(NUMBER, s)}
    if day := end_named(s, today):
        out |= {day.year, day.month, day.day}
    return out
