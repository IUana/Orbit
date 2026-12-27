"""一次性的事过了就让位（D88）：“周五提醒我交表”过了那天还占着召回名额，真实库里 101 条事实有 21 条是这种。

- 新抽的：抽取那次调用顺带给 until（哪天过去）。代码核对过才收：日期就写在 text 里、不早于说的那天。
  12 月说的“一月某天”会被写成今年一月，核对不过就当长期的留着，不会一存进来就过期。
- 旧的：只认“用户要求助手在 <日期> 提醒自己……”这一种写法，带着生日、每周这类长期信息的不动。
- 过了那天再留 GRACE_DAYS 天：用户会问“我关了两天，错过了什么提醒”。
- 过期是软停用（事件记 EXPIRE），记忆页和 /memory enable 都能恢复；恢复过的不再过期。
"""
import re
from datetime import date, datetime, timedelta

GRACE_DAYS = 7
MARKED = "expiry_marked"       # kv：旧事实认过一遍了
_OLD = re.compile(r"^用户(?:于\s*\d{4}-\d\d-\d\d\s*)?要求助手在\s*(\d{4}-\d\d-\d\d)[^，。；]*提醒(?:自己|用户)")
_LASTING = re.compile(r"生日|纪念日|每[年月周天日晚]|以后")


def until_of(value, text: str, said_on: str) -> str | None:
    """模型给的 until → 核对过的 YYYY-MM-DD；对不上就 None，当成长期有效。said_on：用户说这句话的日期。"""
    v = str(value or "").strip()
    try:
        date.fromisoformat(v)
    except ValueError:
        return None
    return v if len(v) == 10 and v in text and v >= said_on else None


def sweep(store, clock) -> int:
    """把过期的停用，返回停用了几条。只是几条 SQL，不调模型。"""
    now = clock.now()
    if not store.kv_get(MARKED):
        for m in store.select(("fact",)):
            hit = _OLD.match(m["text"])
            said_on = datetime.fromtimestamp(m["created_at"], now.tzinfo).date().isoformat()
            if hit and not _LASTING.search(m["text"]) and until_of(hit[1], m["text"], said_on):
                store.set_until(m["id"], hit[1])
        store.kv_set(MARKED, True)
    last = (now.date() - timedelta(days=GRACE_DAYS)).isoformat()
    due = store.past_until(last)
    for mem_id, until in due:
        store.expire(mem_id, op="EXPIRE", actor="expiry", reason=f"一次性的事，{until} 已经过了")
    return len(due)
