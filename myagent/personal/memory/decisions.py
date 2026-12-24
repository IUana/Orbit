"""决策记忆（D73 ③④⑪）：结论 + 理由 + 前提，每一项都带用户原话。

为什么单独记“决定”：只记住“我不看好方向 A”，三个月后新方法出现时 agent 反而会替用户把最该看的论文过滤掉。
记下当时的理由和成立的前提，新证据动到前提时才能提醒“这个决定可能要重新考虑”（D73 ⑤ 的匹配在第二阶段做）。

边界：
- 只从用户原话来（不变量 3）：理由、前提、结论各自带一段 quote，模型调用时由网关的 tool_guard 核对是用户亲口说过的；
  `/决定` 是用户亲手敲的，原话就是命令本身。
- 先出预览卡片，用户确认才写库；改和删都是软操作（不变量 4）：取代 = valid_to + superseded_by，撤回 = status='retracted'。
- 前提的检索词由模型给出、代码清洗限长，只用来粗筛候选论文，不决定任何事。
"""
import json
import uuid

from ...tools import ToolError
from .scope import SPACES

STATUSES = ("active", "review", "superseded", "retracted")
CURRENT = ("active", "review")
MAX_ITEMS = 5               # 理由 / 前提各最多几条
MAX_TERMS = 6               # 每条前提最多几个检索词
REVIEW_DAYS = 28            # D73 ⑪：取代旧决定时默认 4 周后复盘
_LIMITS = {"conclusion": 200, "text": 200, "quote": 300, "term": 40}


def _clean(text, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def _items(raw, *, kind: str, with_terms: bool = False) -> list[dict]:
    """模型给的 [{text, quote, terms?}] → 清洗限长后的列表；字符串也接受（当成 text = quote）。"""
    out = []
    for it in (raw or [])[:MAX_ITEMS]:
        if isinstance(it, str):
            it = {"text": it, "quote": it}
        if not isinstance(it, dict):
            continue
        text, quote = _clean(it.get("text"), _LIMITS["text"]), _clean(it.get("quote") or it.get("text"), _LIMITS["quote"])
        if not text:
            continue
        item = {"text": text, "quote": quote}
        if with_terms:
            terms = it.get("terms") or []
            terms = terms if isinstance(terms, list) else str(terms).replace("，", ",").split(",")
            item["terms"] = list(dict.fromkeys(t for t in (_clean(x, _LIMITS["term"]) for x in terms) if t))[:MAX_TERMS]
            item["status"] = "holds"
        out.append(item)
    if kind == "reasons" and not out:
        raise ToolError("至少要有一条理由（用户为什么这样决定）。用户没说理由的话先问一句，不要替他编。")
    return out


def quotes_of(conclusion_quote: str, reasons: list[dict], premises: list[dict]) -> dict[str, list[str]]:
    """给原话核对用的分组：结论、理由、前提各自的 quote。"""
    return {"conclusion": [conclusion_quote] if conclusion_quote else [],
            "reasons": [r["quote"] for r in reasons], "premises": [p["quote"] for p in premises]}


def get_decision(store, decision_id: int) -> dict | None:
    r = store.db.execute("SELECT * FROM decisions WHERE id = ?", (int(decision_id),)).fetchone()
    return _row(r) if r else None


def _row(r) -> dict:
    d = dict(r)
    d["reasons"] = json.loads(d.pop("reasons_json") or "[]")
    d["premises"] = json.loads(d.pop("premises_json") or "[]")
    d["source"] = json.loads(d.get("source") or "{}")
    return d


def list_decisions(store, *, spaces=None, statuses=CURRENT, goal_id: str | None = None) -> list[dict]:
    sql = f"SELECT * FROM decisions WHERE status IN ({','.join('?' * len(statuses))})"
    args: list = list(statuses)
    if spaces:
        sql += f" AND space IN ({','.join('?' * len(spaces))})"
        args += list(spaces)
    if goal_id:
        sql += " AND goal_id = ?"
        args.append(goal_id)
    return [_row(r) for r in store.db.execute(sql + " ORDER BY created_at DESC", args)]


def propose(store, clock, *, conclusion: str, conclusion_quote: str = "", reasons=None, premises=None,
            space: str = "study", goal_id: str = "", replaces: int = 0, review_days: float | None = None,
            judgment: dict | None = None) -> dict:
    """组装预览（还没写库）。原话核对不在这里做：模型调用时由网关的 tool_guard 先核对。
    judgment：Orbit 判断过同一件事时带上（judgments.for_decision），卡片上多两个按钮，由用户说这次有没有照它做（D81 ⑧）。"""
    conclusion = _clean(conclusion, _LIMITS["conclusion"])
    if not conclusion:
        raise ToolError("结论不能为空：用一句话写出用户决定了什么。")
    if space not in SPACES:
        raise ToolError(f"空间只能是 {', '.join(SPACES)}")
    reasons = _items(reasons, kind="reasons")
    premises = _items(premises, kind="premises", with_terms=True)
    for text in [conclusion, *(r["text"] for r in reasons), *(p["text"] for p in premises)]:
        blocked = store.check_write(text)
        if blocked:
            raise ToolError(f"这条决定含有不能写进记忆的内容（{blocked}），没有记。")
    old = None
    if replaces:
        old = get_decision(store, replaces)
        if old is None or old["status"] not in CURRENT:
            raise ToolError(f"要取代的决定 {replaces} 不存在或已经失效。先用 decision_list 查 id。")
    if goal_id:
        row = store.db.execute("SELECT kind FROM tasks WHERE id = ?", (goal_id,)).fetchone()
        if row is None or row["kind"] != "goal":
            raise ToolError(f"没有这个目标：{goal_id}")
    if review_days is None:
        review_days = REVIEW_DAYS if old else 0
    pid = f"dpv-{uuid.uuid4().hex[:8]}"
    payload = {
        "preview_id": pid, "status": "pending", "conclusion": conclusion,
        "conclusion_quote": _clean(conclusion_quote or conclusion, _LIMITS["quote"]),
        "reasons": reasons, "premises": premises, "space": space, "goal_id": goal_id or None,
        "replaces": int(replaces) if old else None, "review_days": float(review_days or 0), "judgment": judgment,
    }
    store.kv_set(f"decision_preview:{pid}", payload)
    markdown = render_preview(payload, old)

    def button(label, kind="default", action="accept", **extra):
        return {"tag": "button", "text": {"tag": "plain_text", "content": label}, "type": kind,
                "value": {"kind": "decision_preview", "preview_id": pid, "action": action, **extra}}
    accept = ([button("记下，照判断做", "primary", followed=True), button("记下，没照判断", followed=False), button("记下，和它无关")]
              if judgment else [button("记下", "primary")])
    card = {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": "记下这个决定？"}},
        "elements": [
            {"tag": "markdown", "content": markdown},
            {"tag": "action", "actions": [*accept, button("不记", action="discard")]},
        ],
    }
    return {**payload, "markdown": markdown, "card": card}


def render_preview(p: dict, old: dict | None = None) -> str:
    lines = [f"**结论**：{p['conclusion']}", "", "**理由**"]
    lines += [f"- {r['text']}（你说：“{r['quote']}”）" for r in p["reasons"]]
    lines += ["", "**前提**（这些变了，我会提醒你重新考虑）"]
    if p["premises"]:
        lines += [f"- {x['text']}（你说：“{x['quote']}”）" + (f" · 检索词：{'、'.join(x['terms'])}" if x.get("terms") else "")
                  for x in p["premises"]]
    else:
        lines.append("- （没写前提：以后不会因为新证据提醒你重新考虑这条）")
    if old:
        lines += ["", f"取代之前的决定 #{old['id']}：{old['conclusion']}（旧的保留在历史里）"]
    if p.get("review_days"):
        lines.append(f"{int(p['review_days'])} 天后复盘这次决定。")
    if p.get("judgment"):
        lines += ["", f"我判断过这件事：{p['judgment']['text']}。你这次照它做了吗？选哪个都会记下你的决定，只是方便以后对照。"]
    return "\n".join(lines)


def commit(store, clock, preview_id: str, followed: bool | None = None) -> dict:
    """followed：有相关判断时，用户说这次有没有照它做；没说就不记这一项。"""
    key = f"decision_preview:{preview_id}"
    p = store.kv_get(key)
    if not p:
        raise ValueError(f"找不到决定预览 {preview_id}")
    if p.get("status") != "pending":
        return {"written": False, "reason": p.get("status")}
    now = clock.time()
    review_at = now + p["review_days"] * 86400 if p.get("review_days") else None
    source = {"via": "decision_propose", "preview_id": preview_id, "conclusion_quote": p["conclusion_quote"]}
    if p.get("judgment") and followed is not None:
        source["judgment"] = {**{k: p["judgment"][k] for k in ("topic", "judgment_id", "category")}, "followed": bool(followed)}
    with store.db:
        cur = store.db.execute(
            "INSERT INTO decisions(space, conclusion, reasons_json, premises_json, goal_id, status, review_at,"
            " created_at, updated_at, source) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)",
            (p["space"], p["conclusion"], json.dumps(p["reasons"], ensure_ascii=False),
             json.dumps(p["premises"], ensure_ascii=False), p.get("goal_id"), review_at, now, now,
             json.dumps(source, ensure_ascii=False)))
        new_id = cur.lastrowid
        if p.get("replaces"):
            store.db.execute("UPDATE decisions SET status = 'superseded', valid_to = ?, superseded_by = ?, updated_at = ?"
                             " WHERE id = ? AND status IN ('active', 'review')", (now, new_id, now, p["replaces"]))
        store.log("decision_add", None, None, p["conclusion"], "owner", f"decision:{new_id}")
    p["status"], p["decision_id"] = "committed", new_id
    store.kv_set(key, p)
    return {"id": new_id, "conclusion": p["conclusion"], "replaced": p.get("replaces")}


def discard(store, preview_id: str) -> bool:
    key = f"decision_preview:{preview_id}"
    p = store.kv_get(key)
    if not p or p.get("status") != "pending":
        return False
    p["status"] = "discarded"
    store.kv_set(key, p)
    return True


def retract(store, clock, decision_id: int) -> dict:
    """撤回：软删除（不变量 4），历史还在，只是不再参与提醒。"""
    d = get_decision(store, decision_id)
    if d is None:
        raise ToolError(f"没有决定 {decision_id}")
    if d["status"] not in CURRENT:
        raise ToolError(f"决定 {decision_id} 已经是 {d['status']}，不用再撤回")
    now = clock.time()
    with store.db:
        store.db.execute("UPDATE decisions SET status = 'retracted', valid_to = ?, updated_at = ? WHERE id = ?",
                         (now, now, d["id"]))
        store.log("decision_retract", None, d["conclusion"], None, "owner", f"decision:{d['id']}")
    return {"id": d["id"], "conclusion": d["conclusion"]}


def mark_review(store, clock, decision_id: int) -> dict:
    """标成待重新评估（D73 ⑩：要用户确认，网关把它放在审批档）。只改状态，不改结论和前提。"""
    d = get_decision(store, decision_id)
    if d is None:
        raise ToolError(f"没有决定 {decision_id}")
    if d["status"] != "active":
        raise ToolError(f"决定 {decision_id} 现在是 {d['status']}，不能标成待重新评估")
    with store.db:
        store.db.execute("UPDATE decisions SET status = 'review', updated_at = ? WHERE id = ?", (clock.time(), d["id"]))
        store.log("decision_review", None, d["conclusion"], None, "owner", f"decision:{d['id']}")
    return {"id": d["id"], "conclusion": d["conclusion"]}


def format_decisions(rows: list[dict], clock, tz) -> str:
    if not rows:
        return "还没有记下的决定。你说出“先不做 A，因为……”这类话时，我会提议记下来，你确认才生效。"
    from datetime import datetime
    out = []
    for d in rows:
        flag = {"review": " · 待重新评估", "superseded": " · 已被取代", "retracted": " · 已撤回"}.get(d["status"], "")
        out.append(f"- **#{d['id']}** {d['conclusion']}（{datetime.fromtimestamp(d['created_at'], tz):%m-%d} · {d['space']}{flag}）")
        out += [f"  - 理由：{r['text']}" for r in d["reasons"]]
        out += [f"  - 前提：{x['text']}" + ("（可能已变）" if x.get("status") == "challenged" else "") for x in d["premises"]]
        if d.get("review_at") and d["status"] in CURRENT:
            out.append(f"  - 复盘：{datetime.fromtimestamp(d['review_at'], tz):%m-%d}")
    return "\n".join(out)
