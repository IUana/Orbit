"""知识点下没想通的疑问（D27）：搁置满 7 天在早报计划和晚间消息里提一次，用户说弄懂了、过几天再提、还是不管了。

疑问由掌握度抽取顺带登记（mastery.py），只来自用户原话。状态只由用户改：/疑问、任务页、飞书按钮，或者用户说了由模型转达。
三种都是软操作，行还在，reopen 能改回来。
"""
import uuid
from datetime import datetime

from ...personal.cards import button, md, row
from ...personal.ext import Action, ToolError, empty, params
from ...personal.review_filter import is_reviewable_concept

SHELVED_DAYS = 7
ACTIONS = {"done": ("resolved", "已解决"), "close": ("closed", "不管了"), "reopen": ("open", "重新打开")}
BUTTONS = {"done": "已解决", "snooze": f"{SHELVED_DAYS} 天后再提", "close": "不管了"}
USAGE = "用法：/疑问 done|close|reopen <编号或原文几个字> · snooze <编号或原文几个字> [天数]"


def add_question(store, clock, *, spot_id: str, text: str, qid: str | None = None) -> str:
    """登记一条疑问。同一个知识点下已经有一样的、还没解决的，就只更新时间：聊到一次记一条，解决了一条还会冒出另一条。"""
    now, text = clock.time(), text.strip()
    with store.db:
        old = store.db.execute("SELECT id FROM questions WHERE spot_id = ? AND lower(text) = lower(?) AND status = 'open'",
                               (spot_id, text)).fetchone()
        if old and qid in (None, old["id"]):
            store.db.execute("UPDATE questions SET touched_at = ? WHERE id = ?", (now, old["id"]))
            return old["id"]
        question_id = qid or f"q-{uuid.uuid4().hex[:8]}"
        store.db.execute(
            "INSERT OR REPLACE INTO questions(id, spot_id, text, status, created_at, touched_at, snooze_until)"
            " VALUES (?, ?, ?, 'open', ?, ?, NULL)", (question_id, spot_id, text, now, now))
    return question_id


def list_questions(store, *, spot_id: str | None = None, status: str | None = "open") -> list[dict]:
    where = [(c, v) for c, v in (("q.spot_id = ?", spot_id), ("q.status = ?", status)) if v is not None]
    sql = ("SELECT q.*, s.title AS spot_title FROM questions q LEFT JOIN spots s ON s.id = q.spot_id"
           + (" WHERE " + " AND ".join(c for c, _ in where) if where else "") + " ORDER BY q.created_at ASC")
    return [dict(r) for r in store.db.execute(sql, [v for _, v in where])]


def list_shelved_questions(store, clock, *, min_days: float = SHELVED_DAYS) -> list[dict]:
    """搁置满 min_days 天、又不在“过几天再提”期间的，放得最久的在前。挂在脏概念下的不提。"""
    now = clock.time()
    last = lambda q: q["touched_at"] or q["created_at"]
    rows = [{**q, "days": int((now - last(q)) // 86400)} for q in list_questions(store)
            if last(q) <= now - min_days * 86400 and (q["snooze_until"] or 0) <= now]
    return sorted((q for q in rows if not q["spot_title"] or is_reviewable_concept(q["spot_title"])), key=last)


def find(store, ref: str) -> dict:
    """按编号，或者疑问原文里的几个字找。还没解决的优先，都没有再看解决过的（reopen 用）。"""
    ref = ref.strip()
    rows = list_questions(store, status=None)
    if hit := next((q for q in rows if q["id"] == ref), None):
        return hit
    hits = [q for q in rows if ref and ref.lower() in q["text"].lower()]
    hits = [q for q in hits if q["status"] == "open"] or hits
    if len(hits) != 1:
        raise ToolError(f"没找到疑问「{ref}」，发 /疑问 看全部。" if not hits else
                        "对上了好几条，用编号说是哪一条：\n" + "\n".join(f"- `{q['id']}` {q['text']}" for q in hits[:5]))
    return hits[0]


def update(store, clock, question_id: str, action: str, days: float = SHELVED_DAYS) -> str:
    q, now = find(store, question_id), clock.time()
    if action == "snooze":
        if not 0 < float(days) <= 365:
            raise ToolError("天数要在 1 到 365 之间")
        if q["status"] != "open":
            raise ToolError(f"这条疑问已经不提了：{q['text']}。想再提，先 reopen。")
        until = now + float(days) * 86400
        with store.db:        # 不动 touched_at：到了说好的那天就该提，而不是从今天起再放满 7 天
            store.db.execute("UPDATE questions SET snooze_until = ? WHERE id = ?", (until, q["id"]))
        return f"好，{datetime.fromtimestamp(until, clock.now().tzinfo):%m-%d} 之前不提这条疑问：{q['text']}"
    if action not in ACTIONS:
        raise ToolError("action 只能是 done / close / snooze / reopen")
    status, label = ACTIONS[action]
    with store.db:
        store.db.execute("UPDATE questions SET status = ?, touched_at = ?, snooze_until = NULL WHERE id = ?", (status, now, q["id"]))
    return f"疑问标成了{label}：{q['text']}" + ("" if action == "reopen" else f"（改回来：/疑问 reopen {q['id']}）")


# ---------------- 给人看 ----------------
def page_items(store, clock) -> list[dict]:
    """任务页的一栏：全部没解决的，最早的在前。"""
    now = clock.time()
    return [{"id": q["id"], "text": q["text"], "spot": q["spot_title"], "created_at": q["created_at"],
             "snooze_until": q["snooze_until"] if (q["snooze_until"] or 0) > now else None} for q in list_questions(store)]


def format_questions(store, clock) -> str:
    tz, rows = clock.now().tzinfo, page_items(store, clock)
    if not rows:
        return "没有还没解决的疑问。聊到某个知识点时说出哪里没想通，会自动记下来。"
    day = lambda ts: datetime.fromtimestamp(ts, tz).strftime("%m-%d")
    return "\n".join(["还没解决的疑问："] + [
        f"- `{q['id']}` {q['text']}（{q['spot'] + '，' if q['spot'] else ''}{day(q['created_at'])} 记下"
        + (f"，{day(q['snooze_until'])} 再提" if q["snooze_until"] else "") + "）" for q in rows])


def evening_text(rows: list[dict]) -> str:
    return "\n".join([f"**❓ 搁置超过 {SHELVED_DAYS} 天的疑问**", *(f"- {q['text']}（`{q['id']}`）" for q in rows),
                      "弄懂了、过几天再提，还是不管了？直接回复我，或者发 `/疑问 done|snooze|close 编号`。"])


def evening_buttons(rows: list[dict]) -> list[dict]:
    """飞书上每条疑问带三个按钮；本机渠道在任务页上点。"""
    return [e for q in rows for e in ({"tag": "hr"}, md(q["text"]),
                                      row(*(button(label, kind="question_mark", question_id=q["id"], action=a) for a, label in BUTTONS.items())))]


# ---------------- 操作 ----------------
def _parse(arg: str) -> dict | None:
    verb, _, rest = arg.partition(" ")
    if verb not in ("snooze", *ACTIONS):
        return None
    ref, _, days = rest.strip().rpartition(" ")
    if verb == "snooze" and ref and days.isdigit():
        return {"question_id": ref, "action": verb, "days": int(days)}
    if not rest.strip():
        raise ToolError(USAGE)
    return {"question_id": rest, "action": verb}


def make_actions(store, clock) -> list[Action]:
    return [
        Action("question_list", "列出用户学习时记下的、还没解决的疑问（带编号）。", lambda: format_questions(store, clock), params([]),
               "/疑问", empty, read_only=True),
        Action("question_update", "改一条疑问的状态：用户说某个疑问弄懂了 done、过几天再提 snooze（days 天，默认 7）、不想管了 close、"
               "又想起来了 reopen。question_id 填编号，或者疑问原文里连续的几个字。只在用户自己说了的时候调，不要因为你刚讲解过就替他标成弄懂。",
               lambda question_id, action, days=SHELVED_DAYS: update(store, clock, question_id, action, days or SHELVED_DAYS),
               params(["question_id", "action"], question_id="string", action="string", days="number"), "/疑问", _parse, auto=True),
    ]
