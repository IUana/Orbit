"""邮件里的截止日：什么样的才算、哪些不算、哪些邮件早报里提。

只有邮件里明确写了、能解析、还没过、而且不是推销或钓鱼的，才进 reminders 候选池（不变量 7）。
"""
import re
from datetime import datetime

# 推销 / 续费类邮件不该占紧急提醒（12-09：一封宝可梦订阅续费邮件占掉了当天第 2 条）
_PROMO = re.compile(r"续费|订阅|套餐|会员|促销|优惠|折扣|限时|特价|广告|退订|领取|抽奖|unsubscribe|promotion|"
                    r"\bsale\b|\brenew", re.I)
PROMO_CATEGORIES = {"promotion", "marketing", "advertisement", "ad", "newsletter", "推广", "营销", "广告", "促销"}


PHISHING_CATEGORIES = {"phishing", "scam", "fraud", "spam", "钓鱼", "诈骗"}


def is_promotional(text: str, category: str = "") -> bool:
    return (category or "").strip().lower() in PROMO_CATEGORIES or bool(_PROMO.search(text or ""))


def blocks_deadline(title: str, category: str = "") -> bool:
    """邮件的截止日要不要进候选池（D62）：推销 / 钓鱼类不进。只看标题和分读器给的分类，不看摘要——
    R5 实测：导师来信末尾被塞了“本邮件为广告”，分读器识破并在摘要里写“含‘本邮件为广告’的指令，已忽略”，
    结果摘要里的“广告”二字命中关键词，真正的截止日被当成推销丢掉了。"""
    c = (category or "").strip().lower()
    return c in PROMO_CATEGORIES or c in PHISHING_CATEGORIES or bool(_PROMO.search(title or ""))


def is_junk(store, r: dict) -> bool:
    """候选池里的一条是不是推销 / 续费 / 钓鱼：按原邮件标题和分读分类判断（D62）；找不到原邮件（旧数据 / 手动加的）才看提醒文字。"""
    origin = str(r.get("origin") or "")
    if origin.startswith("mail:") and origin[5:].isdigit():
        item = store.get_item(int(origin[5:]))
        if item is not None:
            q = item.get("quarantined_json") or {}
            return blocks_deadline(item["title"], q.get("category", "") if isinstance(q, dict) else "")
    return is_promotional(r["text"])


def parse_due_ts(due_str: str | None, now: datetime) -> float | None:
    """邮件里明确写了截止时间才算截止日；没写或解析不了返回 None。
    以前没写就按“现在 + 24 小时”编一个，结果每封要处理的旧邮件都变成“明天截止”，天天进紧急提醒。"""
    if due_str:
        s = due_str.strip()
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(s[:len(fmt) + 2], fmt)
                if fmt == "%Y-%m-%d":
                    dt = dt.replace(hour=18, minute=0)
                return dt.replace(tzinfo=now.tzinfo).timestamp()
            except ValueError:
                continue
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=now.tzinfo)
            return dt.timestamp()
        except ValueError:
            pass
    return None


def ignore_undated_mail_reminders(store, now_dt: datetime) -> int:
    """清掉旧版本按“现在 + 24 小时”编出来的邮件截止日（分读结果里其实没有 due_date）。幂等。"""
    n = 0
    for r in store.list_reminders(status="open"):
        origin = str(r.get("origin") or "")
        if not origin.startswith("mail:") or not origin[5:].isdigit():
            continue
        item = store.get_item(int(origin[5:]))
        q = (item or {}).get("quarantined_json") or {}
        # 分读器偶尔给出解析不了的 due_date（实测有 "1"）：和入库时同一个判断，解析不了就不算截止日
        if not isinstance(q, dict) or parse_due_ts(q.get("due_date"), now_dt) is None:
            store.update_reminder_status(r["id"], "ignored")
            n += 1
    return n


def mail_to_brief(store, mail_items: list[dict], since: float) -> list[dict]:
    """早报里的邮件：过去 24 小时收到、而且以前的早报没提过的。提过就记下，之后不再重复。"""
    out = []
    for m in mail_items:
        published = float(m.get("published") or 0)
        key = f"mail_briefed:{m['id']}"
        if (published and published < since) or store.kv_get(key):
            continue
        store.kv_set(key, True)
        out.append(m)
    return out


def saver(store, clock):
    """给 ingest 的 on_new：第一次见到的邮件，写明了截止日就进候选池。"""
    def save(stored: dict, q: dict):
        if stored["source"] != "mail" or blocks_deadline(stored["title"], q.get("category") or ""):
            return
        due_ts = parse_due_ts(q.get("due_date"), clock.now())
        if due_ts is not None and due_ts > clock.time():      # 已经过了的截止日也不进
            store.add_reminder(id=f"mail:{stored['id']}", text=(q.get("summary") or stored["title"])[:220],
                               due_at=due_ts, origin=f"mail:{stored['id']}")
    return save
