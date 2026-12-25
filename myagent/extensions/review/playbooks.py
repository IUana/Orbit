"""经验 Playbook 沉淀：/复盘 访谈、后台提议与复用计数（W5 · D28 / D29；D64 改成 agent 主导的访谈）。

核心约束：
- 不让模型凭空编造经验：Playbook 正文的每一条都必须是用户在当前会话里亲口说过的话（可以截取片段），
  由代码逐条核对（check_verbatim），对不上就拒绝生成预览；
- 先写到 Obsidian PA_VAULT/Playbooks/ 给人看；复用 >= 2 次且正反馈稳定后才允许提议升级为 Skill。

为什么从“4 个固定问题的状态机”改成 agent 主导（D64，12-11 实机反馈）：
旧做法由网关截住访谈期间的每条消息，原样当成下一题的答案，用户回一句“不明白”也被记成“触发场景”，
既不解释问题，也听不懂“跳过”“换个说法”。现在访谈交给主 agent 用自然语言进行（能解释、举例、追问），
代码只守住两件事：正文只能是用户原话（核对），写入 Vault 必须由用户点确认（预览卡 / /复盘 confirm）。
"""
import uuid
from pathlib import Path

from ...personal import cards
from ...personal.vault import render_frontmatter, safe_name, safe_write_vault_file

SECTIONS = [
    ("trigger", "触发场景"),
    ("criteria", "判断依据"),
    ("steps", "操作步骤"),
    ("pitfalls", "踩过的坑"),
]
PROMOTE_AT = 2          # 复用和有用都到这么多次才能升级成 Skill
MAX_ITEMS = 12          # 每节最多几条
MAX_QUOTE = 400         # 每条最长多少字
_SOLVED_HINTS = ("搞定了", "解决了", "跑通了", "修好了", "定位到", "原来是因为", "排查出来", "复现成功")


def review_guide(topic: str = "") -> str:
    """访谈开始时给主 agent 的说明。它会落进会话日志（不变量 2），后面几轮模型都看得到。"""
    head = f"主题：{topic}。" if topic else "用户还没说主题：先问这次想复盘哪件事。"
    return (
        f"【/复盘 访谈开始】{head}\n"
        "目标：通过几轮对话，帮用户把一次排错或实验的经验整理成 Playbook。正文只能用用户亲口说过的话。\n"
        "做法：\n"
        "1. 一次只问一个问题，大致按 触发场景 → 判断依据 → 操作步骤 → 踩过的坑 推进，可以根据回答追问细节；"
        "用户前面已经说过的内容不要重复问。\n"
        "2. 用户说没听懂、反问或答非所问时，不要把这句话当成答案：先用一两句话解释这个问题想问什么，"
        "举一个具体的例子，再换个说法重新问。\n"
        "3. 用户说跳过 / 不知道，就跳过这一项；用户说不想继续了，调用 playbook_cancel。\n"
        "4. 信息够了（至少有触发场景和操作步骤）就调用 playbook_preview。每一条都必须原样摘抄用户说过的话"
        "（可以截取其中一段，不能改写、合并、翻译或补充），代码会逐条核对，对不上会被退回。\n"
        "5. 预览卡发出后，告诉用户点卡片上的按钮确认写入或丢弃（也可以发 /复盘 confirm <预览 id>）。"
    )


def has_active_interview(store) -> bool:
    state = store.kv_get("active_interview")
    return isinstance(state, dict) and state.get("mode") == "agent"   # D64 之前的旧状态不算


def cancel_review_interview(store) -> bool:
    active = has_active_interview(store)
    store.kv_set("active_interview", None)
    return active


def begin_review_interview(store, clock, topic: str = "", *, session_name: str = "") -> dict:
    """登记一次进行中的访谈（只用于和 /profile init 互斥、/复盘 cancel），返回给 agent 的说明。"""
    clean = safe_name(topic, "经验复盘") if topic.strip() else ""
    store.kv_set("active_interview", {"mode": "agent", "topic": clean, "session": session_name,
                                      "started_at": clock.time()})
    return {"topic": clean, "guide": review_guide(clean)}


def build_playbook_preview(store, clock, title: str, sections: dict[str, list[str]]) -> dict:
    """用（已核对过的）用户原话组装 Playbook 预览，存进 kv 等用户确认；返回预览信息和飞书卡片。"""
    pb_id = f"pb-{uuid.uuid4().hex[:8]}"
    preview_id = f"ppv-{uuid.uuid4().hex[:8]}"
    today_str = clock.now().strftime("%Y-%m-%d")
    title = safe_name(title, "经验复盘")
    rel_path = f"Playbooks/{title}.md"
    meta = {"id": pb_id, "title": title, "created": today_str, "source": f"interview:{today_str}", "tags": ["playbook"]}
    parts = [f"# {title}\n\n> 来源：`/复盘` 访谈（{today_str}，正文全部摘自用户原话）\n"]
    for key, label in SECTIONS:
        items = [str(x).strip() for x in sections.get(key) or [] if str(x).strip()]
        lines = "\n".join(f"- {x}" for x in items) if items else "（未提及）"
        parts.append(f"## {label}\n{lines}\n")
    body = "\n".join(parts)
    markdown = render_frontmatter(meta, body)
    payload = {"preview_id": preview_id, "preview_type": "playbook", "playbook_id": pb_id, "title": title,
               "rel_path": rel_path, "markdown": markdown, "status": "pending"}
    store.kv_set(f"vault_preview:{preview_id}", payload)
    return {**payload, "body": body, "card": cards.preview(
        f"Playbook 复盘预览：{title}", f"**目标路径**：`{rel_path}`\n\n{body[:1200]}", "vault_preview", preview_id, "确认写入 Playbook")}


def commit_playbook_preview(vault_root: Path, store, preview_id: str) -> dict:
    """用户确认后把 Playbook 写入 Playbooks/ 并注册到 playbooks 表。"""
    key = f"vault_preview:{preview_id}"
    draft = store.kv_get(key)
    if not draft or draft.get("preview_type") != "playbook":
        raise ValueError(f"找不到待确认的 Playbook 预览: {preview_id}")
    if draft.get("status") == "discarded":
        return {"written": False, "reason": "discarded"}

    res = safe_write_vault_file(
        vault_root, store, draft["rel_path"], draft["markdown"],
        note_id=draft["playbook_id"], kind="playbook", title=draft["title"],
    )
    if res["written"]:
        with store.db:
            store.db.execute(
                "INSERT INTO playbooks(id, path, title, uses, helpful, status)"
                " VALUES (?, ?, ?, 0, 0, 'active')"
                " ON CONFLICT(id) DO UPDATE SET path = excluded.path, title = excluded.title",
                (draft["playbook_id"], res["rel_path"], draft["title"]),
            )
        draft["status"] = "committed"
        store.kv_set(key, draft)
    return {**res, "playbook_id": draft["playbook_id"]}


def why_not_promotable(pb) -> str | None:
    """还不能升级成 Skill 的原因；能升级就是 None。门槛：复用够次数、而且都有用。"""
    if pb["status"] != "active":
        return f"Playbook「{pb['title']}」当前状态是 {pb['status']}，只有 active 的 Playbook 能升级。"
    uses, helpful = int(pb["uses"] or 0), int(pb["helpful"] or 0)
    if uses < PROMOTE_AT or helpful < PROMOTE_AT:
        return (f"Playbook「{pb['title']}」还没达到升级门槛：需要复用 >= {PROMOTE_AT} 次且有用 >= {PROMOTE_AT} 次"
                f"（当前 uses={uses}, helpful={helpful}）。")
    return None


def record_playbook_use(store, playbook_id: str, *, helpful: bool = True) -> dict:
    """记录一次 Playbook 复用与是否有用，判断是否达到升级 Skill 的门槛（见 why_not_promotable）。"""
    row = store.db.execute("SELECT * FROM playbooks WHERE id = ?", (playbook_id,)).fetchone()
    if not row:
        raise ValueError(f"找不到 playbook: {playbook_id}")
    now = {**row, "uses": int(row["uses"] or 0) + 1, "helpful": int(row["helpful"] or 0) + bool(helpful)}
    with store.db:
        store.db.execute("UPDATE playbooks SET uses = ?, helpful = ? WHERE id = ?", (now["uses"], now["helpful"], playbook_id))
    return {"playbook_id": playbook_id, "title": row["title"], "uses": now["uses"], "helpful": now["helpful"],
            "can_promote": why_not_promotable(now) is None}


def list_promotable_playbooks(store) -> list[dict]:
    """达到升级门槛且还没有 proposed / active skill 的 Playbook。

    晚间打卡和 /skill 列表用它提示“可以升级了”；真正生成 SKILL.md 必须由用户发 /skill propose。"""
    rows = store.db.execute(
        "SELECT p.id, p.title, p.uses, p.helpful FROM playbooks p"
        " WHERE p.status = 'active' AND p.uses >= ? AND p.helpful >= ?"
        " AND NOT EXISTS (SELECT 1 FROM skills s WHERE s.playbook_id = p.id AND s.status IN ('proposed', 'active'))"
        " ORDER BY p.helpful DESC, p.uses DESC", (PROMOTE_AT, PROMOTE_AT)).fetchall()
    return [dict(r) for r in rows]


def detect_review_candidate(session) -> str | None:
    """后台检测会话中是否出现排错/实验收敛信号，作为晚间打卡复盘提议（不占额外主动消息）。"""
    turns = session.user_turns()
    if len(turns) < 2:
        return None
    for t in reversed(turns):
        text = str(t.get("text") or "").strip()
        if any(hint in text for hint in _SOLVED_HINTS):
            return text[:80]
    return None
