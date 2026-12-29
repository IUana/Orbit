"""想看什么：用户写的一段主旨拆成话题，加上目标各取一个宽泛的词。话题用户看得到、能改；挑选仍由代码打分。

送出本机的只有话题的英文词（给 Hacker News 搜索用），由 clean_term 限死形状：四个以内的英文单词。
主旨原文、目标标题、研究卡片和决定的前提都不送出去。
"""
import re

from ...llm import parse_json
from ...personal import goals
from ...personal.daily.interests import load_prefs
from ...personal.memory.text import flat
from ...personal.places import Place
from .pick import Topic

BRIEF_KV = "feed_brief"           # {text, topics: [{name, terms}], avoid: [...]}
GOALS_KV = "feed_goals"           # {目标 id: {title, name, term, on}}；title 变了就重新取词
MAX_TEXT, MAX_TOPICS, MAX_TERMS = 600, 12, 3
_TERM = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+#/-]*(?: [A-Za-z0-9][A-Za-z0-9.+#/-]*){0,3}")

SPLIT = """把用户写的这段话拆成话题，用来从资讯里挑内容。只拆用户说到的，不补充相近的方向。
- want：想看的；avoid：明说不想看的
- name：用户自己的叫法，2 到 10 个字，只留话题本身，不带“新玩法”“怎么做”“新闻”
- terms：同一个意思的 1 到 3 个英文说法，每个不超过 4 个单词，英文标题里最常见的放第一个。相近但不同的概念不算（提示注入不写 jailbreak）；单看太宽的词不要单独写（写 agent memory，不写 memory）
输出 JSON：{"want": [{"name": "提示注入", "terms": ["prompt injection"]}], "avoid": []}

用户写的：
"""
GOAL = """下面是用户的几个长期目标的标题。每个给一个宽泛的领域词，会拿去公开网站搜索：
- term：1 到 4 个英文单词，只写所属的大方向；学一门具体技术的就写它的名字，比如 Redis；不写具体课题、方法、数据集、学校或单位、人名、时间
- name：对应的中文，2 到 10 个字
输出 JSON：{"goals": [{"i": 0, "term": "LLM privacy", "name": "大模型隐私"}]}

"""


def clean_term(store, text) -> str:
    """能送出本机的英文词：四个以内的单词、没有命中密钥和公司边界词；不合格返回空串。"""
    s = flat(text)
    return s if len(s) <= 40 and _TERM.fullmatch(s) and not store.check_write(s) else ""


def clean_topics(store, items) -> list[dict]:
    """模型拆的和页面交回来的都过一遍。没写英文词、名字本身就是英文的，直接用名字。"""
    out = {}
    for x in items if isinstance(items, list) else []:
        name = flat(x.get("name"), 20) if isinstance(x, dict) else ""
        if not name or store.check_write(name) or name.lower() in out:
            continue
        given = x.get("terms") if isinstance(x.get("terms"), list) else []
        terms = list(dict.fromkeys(filter(None, (clean_term(store, t) for t in [*given, name]))))
        out[name.lower()] = {"name": name, "terms": terms[:MAX_TERMS]}
    return list(out.values())[:MAX_TOPICS]


async def split(llm, store, text: str) -> dict:
    """主旨 → 话题。只拆不存，用户在页面上看过再存。"""
    text = str(text or "").strip()[:MAX_TEXT]
    if not text:
        return {"topics": [], "avoid": []}
    if reason := store.check_write(text):
        raise ValueError(f"这段话里有不能保存的内容（{reason}），改一下再存")
    data = parse_json(await llm.complete([{"role": "user", "content": SPLIT + text}], json_mode=True))
    topics, avoid = clean_topics(store, data.get("want")), clean_topics(store, data.get("avoid"))
    if not topics and not avoid:
        raise ValueError("没拆出话题，写具体一点再试，比如“想看提示注入和模型评测”")
    return {"topics": topics, "avoid": avoid}


def save(store, text: str, topics, avoid):
    text = str(text or "").strip()[:MAX_TEXT]
    if reason := store.check_write(text) if text else "":
        raise ValueError(f"这段话里有不能保存的内容（{reason}），改一下再存")
    store.kv_set(BRIEF_KV, {"text": text, "topics": clean_topics(store, topics), "avoid": clean_topics(store, avoid)})


def brief(store) -> dict:
    return {"text": "", "topics": [], "avoid": [], **store.kv_get(BRIEF_KV, {})}


# ---------------- 目标 ----------------
def _live(store) -> dict[str, str]:
    return {g["id"]: g["goal"] for g in goals.live_goals(store) if g["status"] == "active"}


def goal_topics(store) -> list[dict]:
    """正在进行的目标：[{id, title, name, term, on}]。还没取词的 term 为空，下一批动态写之前取。"""
    kept = store.kv_get(GOALS_KV, {})
    blank = {"name": "", "term": "", "on": True}
    return [{**blank, **(kept.get(i, {}) if kept.get(i, {}).get("title") == title else {"on": kept.get(i, {}).get("on", True)}), "id": i, "title": title}
            for i, title in _live(store).items()]


def _save_goals(store, items: list[dict]):
    store.kv_set(GOALS_KV, {g["id"]: {k: g[k] for k in ("title", "name", "term", "on")} for g in items})


def switch_goal(store, goal_id: str, on: bool):
    items = goal_topics(store)
    if goal_id not in {g["id"] for g in items}:
        raise ValueError("这个目标已经不在进行了")
    _save_goals(store, [{**g, "on": on} if g["id"] == goal_id else g for g in items])


async def name_goals(llm, store):
    """给还没有词的目标取词，每个目标只问一次。标题只给用户自己配的后台模型看。"""
    items = goal_topics(store)
    todo = [g for g in items if g["on"] and not g["term"]]
    if not todo:
        return
    data = parse_json(await llm.complete([{"role": "user", "content": GOAL + "\n".join(f"{i}. {g['title']}" for i, g in enumerate(todo))}], json_mode=True))
    for x in data.get("goals") or []:
        if isinstance(x, dict) and x.get("i") in range(len(todo)):
            g = todo[x["i"]]
            g["term"] = clean_term(store, x.get("term"))
            g["name"] = flat(x.get("name"), 20) or g["term"]
    _save_goals(store, items)


# ---------------- 给挑选用 ----------------
def topics(store) -> list[Topic]:
    """主旨里的话题 + 开着的目标。没写主旨就先用画像里的关注主题（只在本机比对，不拿去搜）。"""
    b = brief(store)
    mine = [Topic(t["name"], tuple(t["terms"])) for t in b["topics"]] if b["text"] or b["topics"] else [Topic(t) for t in load_prefs(store)["focus_topics"]]
    return mine + [Topic(g["name"], (g["term"],), goal=g["title"]) for g in goal_topics(store) if g["on"] and g["term"]]


def avoided(store) -> list[Topic]:
    return [*(Topic(t) for t in load_prefs(store)["mute_topics"]), *(Topic(t["name"], tuple(t["terms"])) for t in brief(store)["avoid"])]


def view(store) -> dict:
    return {**brief(store), "goals": goal_topics(store), "profile": load_prefs(store)["focus_topics"]}


# ---------------- 改了主意，跟着停（D100） ----------------
def running(store) -> list[Place]:
    """主旨里拆出来的话题，一个算一处。目标的那几个不算：目标停了，它们自己就没了。"""
    def drop(topic):
        b = brief(store)
        store.kv_set(BRIEF_KV, {**b, "topics": [t for t in b["topics"] if t["name"] != topic["name"]]})
        return {"topic": topic}
    return [Place(f"feed:{t['name']}", "动态话题", t["name"], f"{t['name']}（{'、'.join(t['terms'])}）", lambda _why, t=t: drop(t), stop_word="不再关注")
            for t in brief(store)["topics"]]


def restore(store, data: dict) -> bool:
    if "topic" not in data:
        return False
    b = brief(store)
    store.kv_set(BRIEF_KV, {**b, "topics": clean_topics(store, [*b["topics"], data["topic"]])})
    return True
