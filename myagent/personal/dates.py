"""从一句话里认出点名的某一天：几月几日、周几。

由代码认而不是交给模型：模型换算“下周五”会差一周，而且每次不一定一样。学习路径的期限和邀约的日子共用。
一周从周一算起，“下周五”是下一个周一开始的那一周的周五。
"""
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
