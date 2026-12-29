"""本机渠道上各个页面的请求，底座自己的这几页；扩展的页面由扩展登记，网关的 request() 先查这里、再问扩展（D83）。

每个函数收 (gw, msg)、回一个 dict，type 不写就和请求的一样。参数不对就抛 ValueError / ToolError，request() 转成 error 给用户看。
页面上的按钮是用户亲手点的，等同敲斜杠命令：走同一个 Action 或同一段命令代码，不再弹审批。
"""
import asyncio

from ..session import Session
from . import commands, goal_view, memory_view, onboarding, trace_view
from . import history as hist
from .autonomy import set_permission
from .follow import focus_view
from .memory.scope import SPACES
from .profile_view import overview as profile_overview
from .settings import CONFIG_FILES, SettingsError

SLOW = {"trace_overview", "trace_detail"}      # 要读几 MB 的轨迹文件：另起任务，不挡后面的消息
MEMORY_ACTIONS = ("edit", "disable", "enable", "space", "forget", "deny", "back")
RULE_ACTIONS = {        # 规则一栏的按钮 → 哪个操作、带哪些参数
    "rule_off": lambda i, arg, msg: ("rule_update", {"rule_id": i, "action": "off"}),
    "rule_on": lambda i, arg, msg: ("rule_update", {"rule_id": i, "action": "on"}),
    "rule_move": lambda i, arg, msg: ("rule_update", {"rule_id": i, "action": "move", "occasion": arg}),
    "rule_yes": lambda i, arg, msg: ("rule_hint", {"hint_id": i, "yes": True}),
    "rule_no": lambda i, arg, msg: ("rule_hint", {"hint_id": i, "yes": False}),
    "rule_find": lambda i, arg, msg: ("rule_tidy", {"on_page": True}),
    "rule_bring": lambda i, arg, msg: ("rule_bring", {"only": msg.get("only") or ()}),
    "rule_leave": lambda i, arg, msg: ("rule_leave", {}),
}
GOAL_ACTIONS = ("pause", "resume", "close")


def home(gw, msg):
    """D78：顶栏和空白页的今日摘要，学习和生活各最多两条，学习在前。只读，只给用户自己看，不进会话日志。"""
    items = gw.ext.flat("home")
    return {"items": [x for s in SPACES for x in [i for i in items if i["space"] == s][:2]]}


def tasks(gw, msg):
    return gw.ext.page("tasks")


def profile(gw, msg):
    """D76 我的画像（只读）：核心画像归底座，学习状态、生活信息由扩展交。"""
    return profile_overview(gw.memory.store, gw.clock, gw.ext.collect("page", "profile"), quiet=gw.cfg.quiet_hours)


FOCUS_ACTIONS = {        # 画像页上重点清单的按钮 → 哪个操作、带哪些参数
    "level": lambda i, arg: ("focus_edit", {"item": i, "level": arg}),
    "until": lambda i, arg: ("focus_edit", {"item": i, "until": arg or "不限"}),
    "undo": lambda i, arg: ("focus_undo", {}),
    "tidy": lambda i, arg: ("focus_tidy", {"on_page": True}),
    "use": lambda i, arg: ("focus_use", {}),
    "drop": lambda i, arg: ("focus_drop", {}),
    "apply": lambda i, arg: ("follow_apply", {"change": i, "only": arg}),
    "skip": lambda i, arg: ("follow_skip", {"change": i}),
    "back": lambda i, arg: ("follow_back", {"change": i}),
}


async def focus_action(gw, msg):
    """重点清单（D100）：手动换档、改日期、撤回、把旧的近期重心理成清单。"""
    if (action := str(msg.get("action") or "")) not in FOCUS_ACTIONS:
        raise ValueError(f"不认识的操作：{action}")
    name, kwargs = FOCUS_ACTIONS[action](msg.get("id"), str(msg.get("arg") or "").strip())
    return {"type": "focus_result", "text": await gw.actions.call(name, **kwargs), "focus": focus_view(gw.memory.store, gw.clock)}


def permission(gw, msg):
    return {"type": "permission", "text": set_permission(gw.memory.store, str(msg.get("mode") or "")), "mode": gw.autonomy.permission()}


# ---------------- 设置（D70 ⑥）：只改文件，不调模型 ----------------
def settings_get(gw, msg):
    view = gw.settings.view()
    for x in view["extensions"]:       # 勾上了却没加载成，比如少开了它依赖的扩展
        x["problem"] = gw.ext.problems.get(x["name"], "")
    return {"type": "settings", **view, "files": gw.settings.files()}


def settings_set(gw, msg):
    if not isinstance(msg.get("changes"), dict):
        raise SettingsError("changes 要是 {设置项: 值}")
    res = gw.settings.update(msg["changes"])
    applied = gw.apply_settings(res["changed"])
    return {"type": "settings_result", **res, "applied": applied, "later": gw.ext.stale is not None}


def file_get(gw, msg):
    return {"type": "config_file", **gw.settings.read_file(str(msg.get("name") or ""))}


def file_set(gw, msg):
    name = str(msg.get("name") or "")
    res = gw.settings.write_file(name, str(msg.get("text") or ""))
    if name == "autonomy.toml":      # 档位在内存里：写完马上重新读，不用重启
        gw.autonomy = gw.load_autonomy()
    if (f := CONFIG_FILES[name]).reload:
        gw.ext.follow({f.owner})
    return {"type": "config_file_result", **res}


# ---------------- 会话历史（D71 ⑤）：只读会话日志 ----------------
def history(gw, msg):
    current = gw.main_agent().session
    path = hist.session_path(gw.cfg.home / "sessions", msg.get("session") or None, current.path)
    events = current.events if path == current.path else Session(path).events
    before, at, store = msg.get("before"), msg.get("at"), gw.memory.store
    notes = {turn: text for got in gw.ext.collect("notes", path.name) for turn, text in got.items()}
    items = hist.items(events, memory_view.refs_by_turn(store, path.name), notes)
    return {"session": None if path == current.path else path.name,
            **hist.page(items, int(before) if before is not None else None, int(msg.get("limit") or hist.PAGE),
                        int(at) if at is not None else None)}


def history_sessions(gw, msg):
    return {"sessions": hist.list_sessions(gw.cfg.home / "sessions", gw.main_agent().session.path)}


# ---------------- 目标（D73 ⑰） ----------------
def goals(gw, msg):
    return goal_view.overview(gw.memory.store, gw.clock, gw.autonomy.permission())


def goal_detail(gw, msg):
    return goal_view.detail(gw.memory.store, gw.clock, str(msg.get("id") or ""), vault=gw.cfg.vault, permission=gw.autonomy.permission())


async def goal_action(gw, msg):
    gid, action = str(msg.get("id") or ""), str(msg.get("action") or "")
    if action in GOAL_ACTIONS:
        text = await gw.actions.call("goal_update", goal_id=gid, action=action)
    elif action == "level":
        text = await gw.actions.call("goal_level", goal_id=gid, level=str(msg.get("level") or ""))
    elif action == "run":
        text = commands.run_goal(gw, gid)
    else:
        raise ValueError(f"不认识的目标操作：{action}")
    return {"type": "goal_result", "text": text, **goals(gw, msg)}


# ---------------- 记忆（D74 ④⑦ / D78） ----------------
def memory(gw, msg):
    view = {k: msg.get(k) for k in ("tab", "space", "q", "show", "offset") if msg.get(k) is not None}
    return {**memory_view.overview(gw.memory.store, **view), "current_session": gw.main.session.path.name if gw.main else None}


async def memory_action(gw, msg):
    """“忘掉”是物理删除，前端先弹确认。"""
    action, mid, arg = str(msg.get("action") or ""), msg.get("id"), str(msg.get("arg") or "").strip()
    if action in MEMORY_ACTIONS:
        if not isinstance(mid, int):
            raise ValueError("缺少记忆 id")
        if action in ("edit", "space") and not arg:
            raise ValueError("缺少新内容" if action == "edit" else "缺少目标空间")
        text = await commands.memory(gw, f"{action} {mid} {arg}".strip())
    elif action in RULE_ACTIONS:
        name, kwargs = RULE_ACTIONS[action](mid, arg, msg)
        text = await gw.actions.call(name, **kwargs)
    elif action == "decision_retract":
        text = await gw.actions.call("decision_retract", decision_id=int(mid))
    elif action in ("dream_accept", "dream_discard"):
        text = await commands.dream(gw, "accept" if action == "dream_accept" else "discard")
    else:
        raise ValueError(f"不认识的记忆操作：{action}")
    return {"type": "memory_overview", **memory(gw, msg), "text": text}


def memory_refs(gw, msg):
    """对话里“本轮参考了 N 条记忆”展开。"""
    session, turn = str(msg.get("session") or gw.main_agent().session.path.name), int(msg.get("turn"))
    if not hist.NAME_RE.match(session):
        raise ValueError("没有这个会话")
    return {"session": session, "turn": turn, "items": memory_view.turn_refs(gw.memory.store, session, turn)}


def memory_origin(gw, msg):
    """“看当时的对话”（D101）：给哪段对话、第几句，页面跳过去标亮。只给位置和每一版，不调模型。"""
    return memory_view.origin(gw.talks, int(msg.get("id")), gw.main_agent().session.path.name)


# ---------------- 执行轨迹（D82）：只读轨迹、会话日志和 token 记账 ----------------
async def _spans(gw):
    return await asyncio.to_thread(gw.tracer.all_spans), [dict(s) for s in gw.tracer.open.values()]      # 最多约 10 MB，别卡住对话


async def trace(gw, msg):
    spans, live = await _spans(gw)
    return trace_view.overview(gw.memory.store, gw.clock, spans, live, show=str(msg.get("show") or "all"),
                               routine=bool(msg.get("routine")), limit=msg.get("limit"))


async def trace_detail(gw, msg):
    (spans, live), tid = await _spans(gw), str(msg.get("id") or "")
    logs = await asyncio.to_thread(gw.tracer.trace_logs, tid)
    return trace_view.detail(gw.memory.store, gw.clock, gw.cfg.home, spans, live, tid, logs)


# ---------------- 首启向导（D70）：测通会用用户刚填的 key 请求厂商接口，其余只读写本地文件 ----------------
def _text(msg, *keys) -> list[str]:
    return [str(msg.get(k) or "") for k in keys]


def wizard_state(gw, msg):
    extra = [{k: q[k] for k in ("key", "label", "example")} for q in gw.ext.setup_questions()]
    return {"type": "wizard", **onboarding.state(gw.settings, gw.memory.store), "extra_questions": extra}


def wizard_finish(gw, msg):
    onboarding.finish(gw.memory.store, gw.clock)
    return wizard_state(gw, msg)


async def wizard_test_chat(gw, msg):
    return {"type": "wizard_test", "what": "chat", **await onboarding.test_chat(*_text(msg, "provider", "api_key", "model"), msg.get("base_url"))}


async def wizard_test_embedding(gw, msg):
    return {"type": "wizard_test", "what": "embedding",
            **await onboarding.test_embedding(*_text(msg, "provider", "api_key", "model"), msg.get("base_url"))}


def wizard_save_models(gw, msg):
    return {"type": "wizard_saved", **onboarding.save_models(gw.settings, dict(msg.get("chat") or {}), msg.get("embedding") or None)}


def wizard_modules(gw, msg):
    if not isinstance(msg.get("modules"), list):
        raise SettingsError("modules 要是模块名列表")
    res = onboarding.set_modules(gw.settings, [str(m) for m in msg["modules"]])
    gw.apply_settings(res["changed"])
    return {"type": "wizard_saved", **res}


def wizard_profile(gw, msg):
    sure = bool(msg.get("confirm"))
    res = onboarding.profile_submit(gw.memory.store, gw.clock, dict(msg.get("answers") or {}), confirm=sure)
    extra = dict(msg.get("extra") or {}) if sure else {}
    for q in gw.ext.setup_questions():
        if text := str(extra.get(q["key"]) or "").strip():
            q["save"](text)
    return res


PAGES = {
    "home": home, "tasks_overview": tasks, "profile_overview": profile, "focus_action": focus_action, "permission_set": permission,
    "settings_get": settings_get, "settings_set": settings_set, "config_file_get": file_get, "config_file_set": file_set,
    "history": history, "history_sessions": history_sessions,
    "goals_overview": goals, "goal_detail": goal_detail, "goal_action": goal_action,
    "memory_overview": memory, "memory_action": memory_action, "memory_refs": memory_refs, "memory_origin": memory_origin,
    "memory_graph": lambda gw, msg: memory_view.graph(gw.memory.store),
    "trace_overview": trace, "trace_detail": trace_detail,
    "wizard_state": wizard_state, "wizard_finish": wizard_finish, "wizard_test_chat": wizard_test_chat,
    "wizard_test_embedding": wizard_test_embedding,
    "wizard_save_models": wizard_save_models, "wizard_modules": wizard_modules, "wizard_profile": wizard_profile,
}
