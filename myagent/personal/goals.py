"""目标（D73）：交给 agent 一个目标，而不是一条指令。

一个目标 = tasks 表里 kind='goal' 的一行，模板和设置放在 constraints 里。这里只有所有目标共有的部分：草稿和确认、上限、
暂停、自主档位、每轮的记录和告警。有哪几种目标由扩展登记（Template）：学习目标在学习扩展里，科研跟踪在科研扩展里。

为什么代码里叫 goal：AGENTS.md 规定不叫 workspace（PA_WORKSPACES 已经是 coding sub-agent 的工作区白名单）。

边界：
- 建目标先出草稿卡片，用户确认才开始跑；同时进行的上限由代码管（每种模板自己定）。
- 目标自己有一个自主档位（仅建议 / 确认后执行 / 授权内自动），实际生效取目标、工具、全局权限模式三者最严（D73 ⑯），
  所以目标档位只能让事情更保守，不能越过全局权限模式或工具档位。
- 暂停 = status='paused'：不跑、不告警、不算进行中，随时可以恢复。
"""
import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, time
from typing import Callable

from ..tools import ToolError, params
from . import cards
from .actions import Action, empty
from .memory import decisions as dec
from .memory.text import check_verbatim
from .tasks import create_task, get_task, list_tasks, set_status

log = logging.getLogger("myagent.goals")


@dataclass(frozen=True)
class Template:
    """一种目标，由扩展登记（orbit.goal_template）。函数只看收到的参数，不留状态；vault 是知识库目录，可能没有。"""
    label: str                       # 给用户看的名字：科研跟踪
    limit: int                       # 同时进行（含暂停）最多几个（D73 ⑱）
    when: str                        # goal_propose 说明里的一段：什么时候用、要哪些参数
    ask: str                         # 建之前先问清什么
    params: dict                     # goal_propose 里这种目标自己的参数（JSON schema 的 properties）
    draft: Callable                  # (store, clock, **参数) → 草稿里要补的字段；不合格抛 ToolError
    preview: Callable                # (草稿, clock) → 草稿卡片上的几行
    started: Callable                # (store, clock, 目标, vault) → 建好之后告诉用户的一句
    summary: Callable                # (store, clock, 目标) → 目标页列表里要用的字段
    detail: Callable                 # (store, clock, 目标, vault) → 目标页详情里要用的字段
    line: Callable = lambda store, clock, goal: ""      # /目标 列表里跟在标题后面的一小段
    usage: str = ""                  # /目标 用法里多出来的几个子命令


TEMPLATES: dict[str, Template] = {}      # 随扩展加载、关闭而增减
LEVELS = {"suggest": "仅建议", "confirm": "确认后执行", "auto": "授权内自动"}
_RANK = {"suggest": 0, "confirm": 1, "auto": 2}
LIVE = ("active", "paused")


def label_of(template: str | None) -> str:
    t = TEMPLATES.get(template)
    return t.label if t else "对应的扩展没有开启"


def live_goals(store, template: str | None = None) -> list[dict]:
    goals = [t for t in list_tasks(store, statuses=LIVE) if t["kind"] == "goal"]
    return [g for g in goals if template is None or g["constraints"].get("template") == template]


def get_goal(store, goal_id: str) -> dict:
    g = get_task(store, goal_id.strip())
    if g is None or g["kind"] != "goal":
        raise ToolError(f"没有这个目标：{goal_id}。用 goal_list 查 id。")
    return g


def _check_limit(store, template: str) -> None:
    n, t = len(live_goals(store, template)), TEMPLATES[template]
    if n >= t.limit:
        raise ToolError(f"{t.label}最多同时 {t.limit} 个（现在 {n} 个，含暂停的）。"
                        "先关掉一个不再需要的，再建新的。")


def parse_deadline(text: str, clock) -> float:
    """截止日只认 YYYY-MM-DD（模型从用户的话里换算好再传），按用户时区当天 23:59 算。"""
    try:
        day = datetime.strptime(str(text).strip(), "%Y-%m-%d").date()
    except ValueError:
        raise ToolError("deadline 要写成 YYYY-MM-DD（按用户说的日期换算，比如“下周五”换成具体日期）。")
    if day < clock.now().date():
        raise ToolError(f"截止日 {day} 已经过了。")
    return datetime.combine(day, time(23, 59), clock.now().tzinfo).timestamp()


def propose(store, clock, *, template: str, title: str, space: str = "study", **fields) -> dict:
    """组装草稿（不写库）；用户点“开始”才建目标。fields 是这种目标自己的参数，由模板检查。"""
    t = TEMPLATES.get(template)
    if t is None:
        raise ToolError(f"模板只能是 {' / '.join(TEMPLATES)}（{'、'.join(x.label for x in TEMPLATES.values())}）")
    title = " ".join(str(title or "").split())[:80]
    if not title:
        raise ToolError("目标要有一句话标题，比如“持续关注 LLM 隐私泄露方向的研究进展”。")
    blocked = store.check_write(title)
    if blocked:
        raise ToolError(f"目标标题含有不能保存的内容（{blocked}）。")
    _check_limit(store, template)
    pid = f"gpv-{uuid.uuid4().hex[:8]}"
    payload = {"template": template, "title": title, "space": space, "autonomy": "auto", "deadline": None,
               **t.draft(store, clock, **{k: v for k, v in fields.items() if k in t.params}), "preview_id": pid, "status": "pending"}
    store.kv_set(f"goal_preview:{pid}", payload)
    markdown = "\n".join([f"**目标**：{title}", *t.preview(payload, clock),
                          f"**自主档位**：{LEVELS['auto']}（可撤销的整理自动做；改研究方向、改计划先问你；随时可以暂停）"])
    return {**payload, "markdown": markdown, "card": cards.preview(f"{t.label}草稿：{title}", markdown, "goal_preview", pid, "开始")}


def commit(store, clock, preview_id: str, *, vault=None) -> dict:
    """用户确认草稿（命令和卡片按钮共用）。建好以后模板再做自己的收尾；收尾失败不影响目标本身。"""
    key = f"goal_preview:{preview_id}"
    p = store.kv_get(key)
    if not p:
        raise ValueError(f"找不到目标草稿 {preview_id}")
    if p.get("status") != "pending":
        return {"written": False, "reason": p.get("status")}
    if p["template"] not in TEMPLATES:
        return {"written": False, "reason": label_of(p["template"])}
    try:
        _check_limit(store, p["template"])      # 草稿出来之后可能又建了别的目标
    except ToolError as e:
        return {"written": False, "reason": str(e)}
    constraints = {k: v for k, v in p.items() if k not in ("preview_id", "status", "title", "space", "deadline")}
    constraints["preview_id"] = preview_id
    goal = create_task(store, clock, kind="goal", goal=p["title"], space=p["space"], deadline=p.get("deadline"),
                       constraints=constraints, status="active")
    p["status"], p["goal_id"] = "committed", goal["id"]
    store.kv_set(key, p)
    note = ""
    try:
        note = TEMPLATES[p["template"]].started(store, clock, goal, vault)
    except Exception:
        log.exception("目标 %s 建好之后的收尾失败", goal["id"])
    return {"id": goal["id"], "goal": p["title"], "template": p["template"], "note": note}


def describe_commit(res: dict) -> str:
    if not res.get("id"):
        return f"这份草稿没有建成目标（{res.get('reason')}）。"
    return f"目标已开始：{res['id']} {res['goal']}。{res['note']}/目标 pause {res['id']} 可以随时暂停。"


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


def set_deadline(store, clock, goal_id: str, ts: float) -> dict:
    g = get_goal(store, goal_id)
    with store.db:
        store.db.execute("UPDATE tasks SET deadline = ?, updated_at = ? WHERE id = ?", (ts, clock.time(), g["id"]))
    return get_goal(store, g["id"])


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


def limits_text() -> str:
    return "、".join(f"{t.limit} 个{t.label}" for t in TEMPLATES.values())


def format_goals(store, clock) -> str:
    goals = live_goals(store)
    if not goals:
        return ("还没有目标。说一句“帮我持续关注 X 方向的研究”或“下周五前弄懂 Y”，我先问一两个问题，再出草稿给你确认。"
                f"同时最多 {limits_text()}。")
    tz = clock.now().tzinfo
    out = []
    for g in goals:
        c = g["constraints"]
        flag = " · 已暂停" if g["status"] == "paused" else ""
        line = f"- `{g['id']}` [{label_of(c.get('template'))} · {LEVELS.get(c.get('autonomy'), '?')}{flag}] {g['goal']}"
        if g.get("deadline"):
            line += f"，截止 {datetime.fromtimestamp(g['deadline'], tz):%m-%d}"
        if t := TEMPLATES.get(c.get("template")):
            line += t.line(store, clock, g)
        out.append(line)
    return "\n".join(out)


# ---------------- 命令即工具（D57）：目标与决定 ----------------
LEVEL_ALIASES = {**{v: k for k, v in LEVELS.items()}, "建议": "suggest", "确认": "confirm", "自动": "auto"}


def goal_usage() -> str:
    extra = "".join(f"{t.usage} · " for t in TEMPLATES.values() if t.usage)
    return ("用法：/目标 看全部 · pause|resume|close <id> · level <id> 仅建议|确认后执行|授权内自动 · run <id> 现在跑一轮 · "
            f"{extra}confirm|discard <草稿 id>（新目标直接用一句话说给我）")


def propose_spec() -> tuple[str, dict]:
    """goal_propose 给模型看的说明和参数，由登记了的几种目标拼成。"""
    kinds = " 或 ".join(f"{name}（{t.label}：{t.when}）" for name, t in TEMPLATES.items())
    asks = "；".join(t.ask for t in TEMPLATES.values())
    return (f"把一件需要长期跟进的事建成目标，只出草稿卡，开始由用户点。template：{kinds}。"
            f"调用前先问清一两个关键问题（{asks}），别一次问一串。",
            params(["template", "title"], template="string", title="string",
                   **{k: v for t in TEMPLATES.values() for k, v in t.params.items()}))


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


def pending_digests(store) -> list[dict]:
    """写好了、还没进过早报的周报（哪种目标的都算）。"""
    return [dict(r) for r in store.db.execute("SELECT id, digest FROM goal_runs WHERE status = 'ok' AND briefed_at IS NULL"
                                              " AND digest IS NOT NULL ORDER BY started_at")]


def mark_digests(store, clock, run_ids: list[int]):
    with store.db:
        store.db.executemany("UPDATE goal_runs SET briefed_at = ? WHERE id = ?", [(clock.time(), i) for i in run_ids])


def make_goal_actions(store, clock, *, user_turns, show_card, permission=lambda: "standard", judged=None):
    """目标与决定的 Action。show_card(card, text_fallback) -> bool：发给发起这一轮的渠道，发不出去返回 False；
    user_turns() -> 当前会话里用户的原话（raw），决定的 quote 只在这里面核对（不变量 3）；
    judged(结论) -> Orbit 判断过同一件事时返回那条判断（D81 ⑧），没有就 None。"""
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
    async def goal_propose(template: str, title: str, **fields) -> str:
        res = propose(store, clock, template=template, title=title, **fields)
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

    def parse_goal_update(arg: str) -> dict | None:
        w = arg.split()
        if not w or w[0] not in ("pause", "resume", "close", "暂停", "恢复", "关闭"):
            return None
        if len(w) != 2:
            raise ToolError(goal_usage())
        return {"goal_id": w[1], "action": {"暂停": "pause", "恢复": "resume", "关闭": "close"}.get(w[0], w[0])}

    def parse_goal_level(arg: str) -> dict | None:
        w = arg.split()
        if not w or w[0] not in ("level", "档位"):
            return None
        if len(w) != 3:
            raise ToolError(goal_usage())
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
        Action("goal_propose", "", goal_propose, auto=True),        # 说明和参数由 propose_spec 填，跟着登记了的目标种类变
        Action("goal_list", "列出进行中和暂停的目标（模板、自主档位、截止日、检索词）。", goal_list, params([]), "/目标", empty,
               read_only=True),
        Action("goal_update", "暂停 / 恢复 / 关闭一个目标（pause / resume / close；关闭只改状态，记录还在）。",
               goal_update, params(["goal_id", "action"], goal_id="string", action="string"), "/目标",
               parse_goal_update, auto=True),
        Action("goal_level", "改一个目标的自主档位：suggest 仅建议 / confirm 确认后执行 / auto 授权内自动。"
               "实际执行取目标、工具档位和全局权限模式三者最严。", goal_level,
               params(["goal_id", "level"], goal_id="string", level="string"), "/目标", parse_goal_level),
    ], {}
