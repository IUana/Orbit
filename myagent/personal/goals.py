"""目标（D73）：交给 agent 一个目标，而不是一条指令。

一个目标 = tasks 表里 kind='goal' 的一行，模板和设置放在 constraints 里。第一版两种模板：
- research（科研跟踪）：检索词、首要目的（评估创新性 / 找方法 / 两者）、什么情况告警；每周日夜里跑一轮（第二阶段接上）。
- learning（学习目标）：包住一条已确认的学习路径，加截止日；验收 = 路径每步达标 + 一道迁移题无提示答对（第三阶段接上）。

为什么代码里叫 goal：AGENTS.md 规定不叫 workspace（PA_WORKSPACES 已经是 coding sub-agent 的工作区白名单）。

边界：
- 建目标先出草稿卡片，用户确认才开始跑；同时进行的上限由代码管（科研 3、学习 5）。
- 目标自己有一个自主档位（仅建议 / 确认后执行 / 授权内自动），实际生效取目标、工具、全局权限模式三者最严（D73 ⑯），
  所以目标档位只能让事情更保守，不能越过全局权限模式或工具档位。
- 暂停 = status='paused'：不跑、不告警、不算进行中，随时可以恢复。
"""
import json
import re
import uuid
from datetime import datetime, time

from .tasks import create_task, get_task, list_tasks, set_status
from ..tools import ToolError

TEMPLATES = {"research": "科研跟踪", "learning": "学习目标"}
LIMITS = {"research": 3, "learning": 5}            # D73 ⑱：同时进行（含暂停）的上限
MAX_PER_RUN = 15                                    # 每个科研目标每轮最多细判几篇
FOCUS = {"novelty": "评估创新性", "methods": "寻找可用方法", "both": "两者兼顾"}
ALERTS = {"overlap": "和我的课题直接重合", "premise": "动到了我某个决定的前提", "method": "有能直接借鉴的方法"}
DEFAULT_ALERTS = ["overlap", "premise"]
LEVELS = {"suggest": "仅建议", "confirm": "确认后执行", "auto": "授权内自动"}
_RANK = {"suggest": 0, "confirm": 1, "auto": 2}
LIVE = ("active", "paused")
ACCEPTANCE_LEARNING = "路径上每一步达标（掌握度 ≥ 2、保持率 > 0.7、没有未解决的误解），再加一道新情境迁移题无提示答对"
MAX_KEYWORDS = 8


def _clean(text, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def live_goals(store, template: str | None = None) -> list[dict]:
    goals = [t for t in list_tasks(store, statuses=LIVE) if t["kind"] == "goal"]
    return [g for g in goals if template is None or g["constraints"].get("template") == template]


def get_goal(store, goal_id: str) -> dict:
    g = get_task(store, goal_id.strip())
    if g is None or g["kind"] != "goal":
        raise ToolError(f"没有这个目标：{goal_id}。用 goal_list 查 id。")
    return g


def _check_limit(store, template: str) -> None:
    n = len(live_goals(store, template))
    if n >= LIMITS[template]:
        raise ToolError(f"{TEMPLATES[template]}最多同时 {LIMITS[template]} 个（现在 {n} 个，含暂停的）。"
                        "先关掉一个不再需要的，再建新的。")


def _parse_deadline(text: str, clock) -> float:
    """截止日只认 YYYY-MM-DD（模型从用户的话里换算好再传），按用户时区当天 23:59 算。"""
    try:
        day = datetime.strptime(str(text).strip(), "%Y-%m-%d").date()
    except ValueError:
        raise ToolError("deadline 要写成 YYYY-MM-DD（按用户说的日期换算，比如“下周五”换成具体日期）。")
    if day < clock.now().date():
        raise ToolError(f"截止日 {day} 已经过了。")
    return datetime.combine(day, time(23, 59), clock.now().tzinfo).timestamp()


def propose(store, clock, *, template: str, title: str, space: str = "study", keywords=None, focus: str = "both",
            alert_on=None, path_id: str = "", deadline: str = "") -> dict:
    """组装草稿（不写库）；用户点“开始”才建目标。"""
    if template not in TEMPLATES:
        raise ToolError(f"模板只能是 {' / '.join(TEMPLATES)}（{'、'.join(TEMPLATES.values())}）")
    title = _clean(title, 80)
    if not title:
        raise ToolError("目标要有一句话标题，比如“持续关注 LLM 隐私泄露方向的研究进展”。")
    blocked = store.check_write(title)
    if blocked:
        raise ToolError(f"目标标题含有不能保存的内容（{blocked}）。")
    _check_limit(store, template)
    draft = {"template": template, "title": title, "space": space, "autonomy": "auto"}
    if template == "research":
        kws = keywords if isinstance(keywords, list) else str(keywords or "").replace("，", ",").split(",")
        kws = list(dict.fromkeys(k for k in (_clean(x, 40) for x in kws) if k))[:MAX_KEYWORDS]
        if not kws:
            raise ToolError("科研跟踪至少要有一个检索词（英文论文就给英文词，比如 PII extraction）。")
        if focus not in FOCUS:
            raise ToolError(f"focus 只能是 {' / '.join(FOCUS)}。用户没说首要目的的话，先问他。")
        alerts = [a for a in (alert_on or DEFAULT_ALERTS) if a in ALERTS] or list(DEFAULT_ALERTS)
        draft.update(keywords=kws, focus=focus, alert_on=alerts, max_per_run=MAX_PER_RUN,
                     acceptance="每周一轮：重合 / 前提变化及时告警并附原文依据与两个可选方案，普通进展进周一早报",
                     deadline=None)
    else:
        path = get_task(store, path_id.strip()) if path_id else None
        if path is None or path["kind"] != "path" or path["status"] != "active":
            raise ToolError("学习目标要包住一条已确认的学习路径：先用 learn_path 规划并让用户确认，再把路径 id 传进来。")
        if any(g["constraints"].get("path_id") == path["id"] for g in live_goals(store, "learning")):
            raise ToolError(f"路径 {path['id']} 已经有一个学习目标了。")
        draft.update(path_id=path["id"], path_goal=path["goal"], acceptance=ACCEPTANCE_LEARNING,
                     deadline=_parse_deadline(deadline, clock))
    pid = f"gpv-{uuid.uuid4().hex[:8]}"
    payload = {**draft, "preview_id": pid, "status": "pending"}
    store.kv_set(f"goal_preview:{pid}", payload)
    markdown = render_preview(payload, clock)
    card = {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": f"{TEMPLATES[template]}草稿：{title}"}},
        "elements": [
            {"tag": "markdown", "content": markdown},
            {"tag": "action", "actions": [
                {"tag": "button", "text": {"tag": "plain_text", "content": "开始"}, "type": "primary",
                 "value": {"kind": "goal_preview", "preview_id": pid, "action": "accept"}},
                {"tag": "button", "text": {"tag": "plain_text", "content": "丢弃"}, "type": "default",
                 "value": {"kind": "goal_preview", "preview_id": pid, "action": "discard"}},
            ]},
        ],
    }
    return {**payload, "markdown": markdown, "card": card}


def render_preview(p: dict, clock) -> str:
    lines = [f"**目标**：{p['title']}"]
    if p["template"] == "research":
        lines += [f"**首要目的**：{FOCUS[p['focus']]}",
                  f"**检索词**：{'、'.join(p['keywords'])}",
                  "**什么情况打扰你**：" + "；".join(ALERTS[a] for a in p["alert_on"]),
                  f"**节奏**：每周日夜里查一轮（顶会池 + arXiv），每轮最多细看 {p['max_per_run']} 篇；普通进展放进周一早报",
                  f"**完成标准**：{p['acceptance']}"]
    else:
        lines += [f"**学习路径**：{p['path_goal']}（{p['path_id']}）",
                  f"**截止**：{datetime.fromtimestamp(p['deadline'], clock.now().tzinfo):%Y-%m-%d}",
                  f"**验收**：{p['acceptance']}"]
    lines.append(f"**自主档位**：{LEVELS[p['autonomy']]}（可撤销的整理自动做；改研究方向、改计划先问你；随时可以暂停）")
    return "\n".join(lines)


def commit(store, clock, preview_id: str) -> dict:
    key = f"goal_preview:{preview_id}"
    p = store.kv_get(key)
    if not p:
        raise ValueError(f"找不到目标草稿 {preview_id}")
    if p.get("status") != "pending":
        return {"written": False, "reason": p.get("status")}
    try:
        _check_limit(store, p["template"])      # 草稿出来之后可能又建了别的目标
    except ToolError as e:
        return {"written": False, "reason": str(e)}
    constraints = {k: v for k, v in p.items() if k not in ("preview_id", "status", "title", "space", "deadline")}
    constraints["preview_id"] = preview_id
    goal = create_task(store, clock, kind="goal", goal=p["title"], space=p["space"], deadline=p.get("deadline"),
                       constraints=constraints, status="active")
    if p["template"] == "learning":      # 路径的 30 天 TTL 询问交给目标的截止日管，免得晚间问两遍
        with store.db:
            store.db.execute("UPDATE tasks SET expires_at = NULL, updated_at = ? WHERE id = ?", (clock.time(), p["path_id"]))
    p["status"], p["goal_id"] = "committed", goal["id"]
    store.kv_set(key, p)
    return {"id": goal["id"], "goal": p["title"], "template": p["template"]}


def discard(store, preview_id: str) -> bool:
    key = f"goal_preview:{preview_id}"
    p = store.kv_get(key)
    if not p or p.get("status") != "pending":
        return False
    p["status"] = "discarded"
    store.kv_set(key, p)
    return True


def pause(store, clock, goal_id: str) -> dict:
    g = get_goal(store, goal_id)
    if g["status"] != "active":
        raise ToolError(f"目标 {g['id']} 现在是 {g['status']}，不能暂停。")
    return set_status(store, clock, g["id"], "paused")


def resume(store, clock, goal_id: str) -> dict:
    g = get_goal(store, goal_id)
    if g["status"] != "paused":
        raise ToolError(f"目标 {g['id']} 没有暂停。")
    return set_status(store, clock, g["id"], "active")


def set_level(store, clock, goal_id: str, level: str) -> dict:
    if level not in LEVELS:
        raise ToolError(f"档位只能是 {' / '.join(LEVELS)}（{'、'.join(LEVELS.values())}）")
    return update_constraints(store, clock, goal_id, autonomy=level)


def update_constraints(store, clock, goal_id: str, **changes) -> dict:
    g = get_goal(store, goal_id)
    c = {**g["constraints"], **changes}
    with store.db:
        store.db.execute("UPDATE tasks SET constraints_json = ?, updated_at = ? WHERE id = ?",
                         (json.dumps(c, ensure_ascii=False), clock.time(), g["id"]))
    return get_goal(store, g["id"])


def effective_level(goal_level: str, tool_level: str, permission: str = "standard") -> str:
    """D73 ⑯：目标档位、工具档位（auto / confirm / 其他都算只建议）、全局权限模式三者取最严。"""
    tool = {"auto": "auto", "confirm": "confirm"}.get(tool_level, "suggest")
    perm = {"standard": "auto", "ask": "confirm"}.get(permission, "suggest")
    return min((goal_level if goal_level in LEVELS else "suggest", tool, perm), key=_RANK.__getitem__)


def format_goals(store, clock) -> str:
    goals = live_goals(store)
    if not goals:
        return ("还没有目标。说一句“帮我持续关注 X 方向的研究”或“下周五前弄懂 Y”，我先问一两个问题，再出草稿给你确认。"
                f"同时最多 {LIMITS['research']} 个科研跟踪、{LIMITS['learning']} 个学习目标。")
    tz = clock.now().tzinfo
    out = []
    for g in goals:
        c = g["constraints"]
        flag = " · 已暂停" if g["status"] == "paused" else ""
        line = f"- `{g['id']}` [{TEMPLATES.get(c.get('template'), '?')} · {LEVELS.get(c.get('autonomy'), '?')}{flag}] {g['goal']}"
        if g.get("deadline"):
            line += f"，截止 {datetime.fromtimestamp(g['deadline'], tz):%m-%d}"
        if c.get("keywords"):
            line += f"，检索词：{'、'.join(c['keywords'])}"
        if c.get("template") == "learning":
            from .learning import describe
            line += describe(store, clock, g)
        out.append(line)
    return "\n".join(out)


# ---------------- 命令即工具（D57）：目标与决定 ----------------
LEVEL_ALIASES = {**{v: k for k, v in LEVELS.items()}, "建议": "suggest", "确认": "confirm", "自动": "auto"}
GOAL_USAGE = ("用法：/目标 看全部 · pause|resume|close <id> · level <id> 仅建议|确认后执行|授权内自动 · run <id> 现在跑一轮 · "
              "deadline <id> YYYY-MM-DD 延期 · skip <id> <步骤> 缩范围 · cap <id> <每天步数> 加量 · "
              "confirm|discard <草稿 id>（新目标直接用一句话说给我）")
DECISION_USAGE = ("用法：/决定 看全部 · /决定 <结论> 因为 <理由>[；前提：<前提>] · review <id> 标成待重新评估 · retract <id> · "
                  "confirm|discard <预览 id>")
_DECISION_RE = re.compile(r"^(?P<c>.+?)\s*[，,]?\s*(?:因为|理由[:：])\s*(?P<r>.+?)\s*(?:[，,；;]?\s*前提[:：]\s*(?P<p>.+))?$")


def parse_decision_text(arg: str) -> dict:
    """/决定 后面用户亲手敲的整句：结论 因为 理由[；理由…][；前提：前提[；前提…]]。原话就是命令本身，不用再核对。"""
    m = _DECISION_RE.match(arg.strip())
    if not m:
        raise ToolError("理由必填。" + DECISION_USAGE)
    split = lambda s: [x.strip() for x in re.split(r"[；;]", s or "") if x.strip()]
    return {"conclusion": m["c"], "conclusion_quote": m["c"], "reasons": split(m["r"]), "premises": split(m["p"])}


def make_goal_actions(store, clock, *, user_turns, show_card, permission=lambda: "standard", vault=None, judged=None):
    """目标与决定的 Action。show_card(card, text_fallback) -> bool：发给发起这一轮的渠道，发不出去返回 False；
    user_turns() -> 当前会话里用户的原话（raw），决定的 quote 只在这里面核对（不变量 3）；
    judged(结论) -> Orbit 判断过同一件事时返回那条判断（D81 ⑧），没有就 None。"""
    from ..tools import params
    from .actions import Action, empty
    from .memory import decisions as dec
    from .vault.playbooks import check_verbatim

    # ---- 决定 ----
    def guard_decision(conclusion: str = "", conclusion_quote: str = "", reasons=None, premises=None, **_):
        rs = dec._items(reasons, kind="reasons")
        ps = dec._items(premises, kind="premises", with_terms=True)
        bad = check_verbatim(dec.quotes_of(conclusion_quote or conclusion, rs, ps), user_turns())
        if bad:
            raise ToolError("下面这些不是用户原话（核对时已忽略空白和标点）：" + "；".join(f"「{b[:60]}」" for b in bad)
                            + "。quote 要原样摘抄用户说过的话（可以截取一段）；用户没说过的理由或前提不要替他补，先问他。")

    async def decision_propose(conclusion: str, conclusion_quote: str = "", reasons=None, premises=None,
                               goal_id: str = "", replaces: int = 0) -> str:
        res = dec.propose(store, clock, conclusion=conclusion, conclusion_quote=conclusion_quote, reasons=reasons,
                          premises=premises, space="study", goal_id=(goal_id or "").strip(), replaces=int(replaces or 0),
                          judgment=await judged(conclusion) if judged else None)
        pid = res["preview_id"]
        hint = f"\n\n发 `/决定 confirm {pid}` 记下，或 `/决定 discard {pid}` 不记。"
        if res["judgment"]:
            hint += f"想顺便记下有没有照判断做，发 `/决定 confirm {pid} 照做` 或 `/决定 confirm {pid} 没照做`。"
        if await show_card(res["card"], res["markdown"] + hint):
            return f"决定预览会跟在你这条回复后面发给用户（id={pid}）。用一句话请用户点卡片确认，不要复述整张卡片。"
        return res["markdown"] + hint

    def decision_list(goal_id: str = "") -> str:
        rows = dec.list_decisions(store, goal_id=(goal_id or "").strip() or None)
        return dec.format_decisions(rows, clock, clock.now().tzinfo)

    def decision_retract(decision_id: int) -> str:
        d = dec.retract(store, clock, int(decision_id))
        return f"已撤回决定 #{d['id']}：{d['conclusion']}（历史还在，不再参与提醒）。"

    def parse_decision(arg: str) -> dict | None:
        w = arg.split()
        if not w or w[0] in ("confirm", "确认", "discard", "丢弃", "retract", "撤回", "review", "复盘"):
            return None
        return parse_decision_text(arg)

    def decision_review(decision_id: int) -> str:
        d = dec.mark_review(store, clock, int(decision_id))
        return f"决定 #{d['id']}「{d['conclusion']}」已标成待重新评估。想好了告诉我新的决定，我记下来取代它。"

    def parse_review(arg: str) -> dict | None:
        w = arg.split()
        if not w or w[0] not in ("review", "复盘"):
            return None
        if len(w) != 2 or not w[1].lstrip("#").isdigit():
            raise ToolError(DECISION_USAGE)
        return {"decision_id": int(w[1].lstrip("#"))}

    def parse_retract(arg: str) -> dict | None:
        w = arg.split()
        if not w or w[0] not in ("retract", "撤回"):
            return None
        if len(w) != 2 or not w[1].lstrip("#").isdigit():
            raise ToolError(DECISION_USAGE)
        return {"decision_id": int(w[1].lstrip("#"))}

    item = {"type": "object", "properties": {"text": {"type": "string"}, "quote": {"type": "string"}}}
    premise = {"type": "object", "properties": {"text": {"type": "string"}, "quote": {"type": "string"},
                                                "terms": {"type": "array", "items": {"type": "string"}}}}

    # ---- 目标 ----
    async def goal_propose(template: str, title: str, keywords=None, focus: str = "both", alert_on=None,
                           path_id: str = "", deadline: str = "") -> str:
        res = propose(store, clock, template=template, title=title, keywords=keywords, focus=focus,
                      alert_on=alert_on, path_id=path_id or "", deadline=deadline or "")
        pid = res["preview_id"]
        hint = f"\n\n发 `/目标 confirm {pid}` 开始，或 `/目标 discard {pid}` 丢弃。"
        if await show_card(res["card"], res["markdown"] + hint):
            return f"目标草稿会跟在你这条回复后面发给用户（id={pid}）。用一句话请用户看一下、点卡片开始，不要复述整张卡片。"
        return res["markdown"] + hint

    def goal_list() -> str:
        return format_goals(store, clock)

    def goal_update(goal_id: str, action: str) -> str:
        if action == "pause":
            g = pause(store, clock, goal_id)
            return f"目标 {g['id']} 已暂停：不再跑、不再提醒，/目标 resume {g['id']} 恢复。"
        if action == "resume":
            g = resume(store, clock, goal_id)
            return f"目标 {g['id']} 已恢复。"
        if action == "close":
            g = get_goal(store, goal_id)
            set_status(store, clock, g["id"], "closed")
            return f"目标 {g['id']} 已关闭（记录还在）。"
        raise ToolError("action 只能是 pause / resume / close")

    def goal_level(goal_id: str, level: str) -> str:
        g = set_level(store, clock, goal_id, LEVEL_ALIASES.get(level.strip(), level.strip()))
        lv = g["constraints"]["autonomy"]
        eff = effective_level(lv, "auto", permission())
        tail = "" if eff == lv else f"（全局权限模式更严，实际按「{LEVELS[eff]}」执行）"
        return f"目标 {g['id']} 的自主档位改为「{LEVELS[lv]}」{tail}。"

    def research_card_edit(goal_id: str, section: str, text: str) -> str:
        from . import research
        g = get_goal(store, goal_id)
        if g["constraints"].get("template") != "research":
            raise ToolError("只有科研跟踪目标有研究卡片。")
        try:
            res = research.edit_card(vault, store, clock, g, section, text)
        except ValueError as e:
            raise ToolError(str(e))
        if res.get("written"):
            return f"研究卡片「{res['section']}」已更新（{res['rel_path']}），下一轮跟踪按新内容对照。"
        return (f"研究卡片被用户改过，我不能直接写（不变量 8）。请把下面这段给用户，请用户自己贴进「{res['section']}」：\n"
                f"{res['text']}")

    def _learning_goal(goal_id: str) -> dict:
        g = get_goal(store, goal_id)
        if g["constraints"].get("template") != "learning":
            raise ToolError("只有学习目标能延期 / 缩范围 / 加量。")
        return g

    def goal_deadline(goal_id: str, deadline: str) -> str:
        from .learning import extend
        g = _learning_goal(goal_id)
        g = extend(store, clock, g["id"], _parse_deadline(deadline, clock))
        return f"学习目标 {g['id']} 的截止日改到 {datetime.fromtimestamp(g['deadline'], clock.now().tzinfo):%Y-%m-%d}，明天起按新日期分摊。"

    def goal_cap(goal_id: str, per_day: int) -> str:
        from .learning import set_cap
        g = _learning_goal(goal_id)
        try:
            set_cap(store, clock, g["id"], int(per_day))
        except (ValueError, TypeError) as e:
            raise ToolError(str(e))
        return f"学习目标 {g['id']} 每天最多排 {int(per_day)} 步。"

    def goal_skip(goal_id: str, step: str) -> str:
        from .learning import skip_step
        g = _learning_goal(goal_id)
        try:
            _, title = skip_step(store, clock, g["id"], step)
        except ValueError as e:
            raise ToolError(str(e))
        return f"「{title}」不再算进学习目标 {g['id']}（路径本身没改，验收也不考它）。"

    def parse_goal_adjust(key: str, build):
        def parse(arg: str) -> dict | None:
            w = arg.split()
            if not w or w[0] != key:
                return None
            if len(w) < 3:
                raise ToolError(GOAL_USAGE)
            return build(w)
        return parse

    def parse_goal_update(arg: str) -> dict | None:
        w = arg.split()
        if not w or w[0] not in ("pause", "resume", "close", "暂停", "恢复", "关闭"):
            return None
        if len(w) != 2:
            raise ToolError(GOAL_USAGE)
        return {"goal_id": w[1], "action": {"暂停": "pause", "恢复": "resume", "关闭": "close"}.get(w[0], w[0])}

    def parse_goal_level(arg: str) -> dict | None:
        w = arg.split()
        if not w or w[0] not in ("level", "档位"):
            return None
        if len(w) != 3:
            raise ToolError(GOAL_USAGE)
        return {"goal_id": w[1], "level": w[2]}

    return [
        Action("decision_propose",
               "用户说出一个研究或学习上的取舍（“先不做 A，因为……”“决定用 B 方法”）时，提议记成一条决定："
               "conclusion 是一句话结论；reasons 是理由、premises 是这个决定成立的前提（前提变了就该重新考虑），"
               "每条都写 text（你的概括）和 quote（原样摘抄用户的话，代码会核对）；前提再给 2–6 个英文或中文检索词 terms。"
               "用户没说理由就先问一句，不要替他编。replaces 填要取代的旧决定 id。只出预览卡，记不记由用户点。",
               decision_propose,
               params(["conclusion", "reasons"], conclusion="string", conclusion_quote="string",
                      reasons={"type": "array", "items": item}, premises={"type": "array", "items": premise},
                      goal_id="string", replaces="integer"),
               "/决定", parse_decision, auto=True, tool_guard=guard_decision),
        Action("decision_review", "把一条决定标成待重新评估（只改状态）：用户看了告警、说“这个决定得重新想想”时用。",
               decision_review, params(["decision_id"], decision_id="integer"), "/决定", parse_review,
               describe=lambda a: f"把决定 #{a.get('decision_id')} 标成待重新评估"),
        Action("decision_list", "列出记下的决定（结论、理由、前提、复盘日）。用户问“我之前为什么不做 A”时先查这里。",
               decision_list, params([], goal_id="string"), "/决定", empty, read_only=True),
        Action("decision_retract", "撤回一条决定（软删除，历史还在，不再参与提醒）。只在用户明确说这条不算了时用。",
               decision_retract, params(["decision_id"], decision_id="integer"), "/决定", parse_retract),
        Action("goal_propose",
               "把一件需要长期跟进的事建成目标，只出草稿卡，开始由用户点。template：research（科研跟踪：持续关注某方向的论文，"
               "要 keywords 检索词、focus 首要目的 novelty 评估创新性 / methods 找方法 / both、alert_on 什么情况打扰用户 "
               "overlap / premise / method）或 learning（学习目标：path_id 是一条已确认的学习路径，deadline 写 YYYY-MM-DD）。"
               "调用前先问清一两个关键问题（科研：首要目的和检索词；学习：截止日），别一次问一串。",
               goal_propose,
               params(["template", "title"], template="string", title="string",
                      keywords={"type": "array", "items": {"type": "string"}}, focus="string",
                      alert_on={"type": "array", "items": {"type": "string"}}, path_id="string", deadline="string"),
               auto=True),
        Action("research_card_edit",
               "改科研目标的研究卡片某一节（problem 当前问题 / hypothesis 假设 / design 实验设计 / abandoned 已放弃的路线），"
               "用户明确要改时才用；text 尽量用用户的原话。每周对照论文时读的就是这张卡片。", research_card_edit,
               params(["goal_id", "section", "text"], goal_id="string", section="string", text="string"),
               describe=lambda a: f"改研究卡片的「{a.get('section')}」：{str(a.get('text'))[:60]}"),
        Action("goal_list", "列出进行中和暂停的目标（模板、自主档位、截止日、检索词）。", goal_list, params([]), "/目标", empty,
               read_only=True),
        Action("goal_update", "暂停 / 恢复 / 关闭一个目标（pause / resume / close；关闭只改状态，记录还在）。",
               goal_update, params(["goal_id", "action"], goal_id="string", action="string"), "/目标",
               parse_goal_update, auto=True),
        Action("goal_deadline", "学习目标延期：deadline 写 YYYY-MM-DD。用户明确说要延期时用。", goal_deadline,
               params(["goal_id", "deadline"], goal_id="string", deadline="string"), "/目标",
               parse_goal_adjust("deadline", lambda w: {"goal_id": w[1], "deadline": w[2]}),
               describe=lambda a: f"把学习目标 {a.get('goal_id')} 的截止日改到 {a.get('deadline')}"),
        Action("goal_cap", "学习目标加量：每天最多排几步（1–6）。用户说每天能多学一点时用。", goal_cap,
               params(["goal_id", "per_day"], goal_id="string", per_day="integer"), "/目标",
               parse_goal_adjust("cap", lambda w: {"goal_id": w[1], "per_day": int(w[2]) if w[2].isdigit() else 0}),
               describe=lambda a: f"学习目标 {a.get('goal_id')} 每天最多排 {a.get('per_day')} 步"),
        Action("goal_skip", "学习目标缩范围：把路径里的某一步从这个目标里去掉（路径本身不改，验收也不考它）。", goal_skip,
               params(["goal_id", "step"], goal_id="string", step="string"), "/目标",
               parse_goal_adjust("skip", lambda w: {"goal_id": w[1], "step": " ".join(w[2:])}),
               describe=lambda a: f"学习目标 {a.get('goal_id')} 去掉「{a.get('step')}」这一步"),
        Action("goal_level", "改一个目标的自主档位：suggest 仅建议 / confirm 确认后执行 / auto 授权内自动。"
               "实际执行取目标、工具档位和全局权限模式三者最严。", goal_level,
               params(["goal_id", "level"], goal_id="string", level="string"), "/目标", parse_goal_level),
    ], {}
