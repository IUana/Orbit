"""底座自己的斜杠命令（D83）：一张表，/help 的文字、客户端的补全和处理函数都从这里来，新增命令只改这一处。

每个函数收 (gw, arg)、回一段给用户看的话，可以 async。扩展的命令由扩展登记；能由自然语言触发的写成 Action（actions.py），
网关的 command() 先认它们，都不认识才到这里。有几条只有用户能发、没有对应的模型工具：确认目标和决定、切权限模式、开关扩展。
"""
import re

from ..compaction import estimate_tokens
from ..tools import ToolError, params
from . import goals as goals_mod
from . import focus, focus_actions, rule_actions, rules
from .actions import Action, sub
from .approval import late_card
from .autonomy import PERMISSION_MODES, set_permission
from .cards import button, card
from .memory import decisions as decisions_mod
from .memory import denials
from .memory.dream import apply_dream_proposal, discard_dream_proposal, format_dream_proposal, get_pending_dream
from .memory.export import export_memories
from .memory.retrieve import render_hits
from .memory.scope import GLOBAL
from .memory.scope import LABEL as SPACE_LABEL
from .memory.scope import normalize
from .metrics import compute_metrics, format_metrics
from .profile import (
    cancel_profile_init,
    commit_profile_init,
    format_profile,
    import_profile_seed,
    profile_add,
    profile_clear,
    profile_edit,
    profile_remove,
    start_profile_init,
)
from .telemetry import render_replay
from .trace_view import session_events


def new(gw, arg):
    if gw.busy():
        return "有任务在运行，先 /stop。"
    gw.rotate("manual")
    return "已开始新会话，旧会话正在后台整理进长期记忆。"


def stop(gw, arg):
    return "正在停止…" if gw.stop_run() else "没有正在运行的任务。"


async def reflect(gw, arg):
    ids = await gw.memory.spawn(gw.memory.reflect(force=True), "reflection")
    return f"反思完成，新增 {len(ids or [])} 条归纳。"


def inspect(gw, arg):
    if arg.startswith("metrics"):
        days = arg.removeprefix("metrics").strip()
        days = int(days) if days.isdigit() and int(days) > 0 else 7
        now = gw.clock.time()
        return format_metrics(compute_metrics(gw.memory.store.db, since=now - days * 86400, until=now + 1))
    from .inspector import export_inspect
    path = export_inspect(gw.memory, gw.cfg.home / "inspect.html", metrics_dir=gw.cfg.home / "metrics")
    return f"记忆检查页已导出：{path}（纯文本指标：/inspect metrics [天数]）"


async def brief(gw, arg):
    msg = await gw.jobs.morning(deliver=False)
    return msg["text"] if msg else "生成早报失败。"


async def checkin(gw, arg):
    msg = await gw.jobs.evening(deliver=False)
    return msg["text"] if msg else "生成晚间打卡失败。"


def brief_actions(gw):
    """/brief show 和同一件事的模型工具（D57）。"""
    def brief_show(date: str = "", kind: str = "morning") -> str:
        date = (date or "").strip() or gw.clock.now().strftime("%Y-%m-%d")
        kind = "evening" if kind in ("evening", "晚间", "checkin") else "morning"
        b = gw.memory.store.get_brief(date, kind)
        if b is None:
            return f"{date} 没有发过{'晚间打卡' if kind == 'evening' else '早报'}。"
        return b.get("text") or "（这份没有存正文）"

    return [Action("brief_show", "查看某天已经发出的早报或晚间打卡原文（date 为 YYYY-MM-DD，默认今天；kind=morning|evening）。"
                   "用户问“今天早报说了什么”“昨天推的那篇”时用它。", brief_show, params([], date="string", kind="string"), "/brief",
                   sub("show", "看", build=lambda r: {"date": r[0] if r else ""}), read_only=True)], {}


def autonomy(gw, arg):
    if arg == "reload":
        gw.autonomy = gw.load_autonomy()
        return "已重新读取 autonomy.toml。\n" + gw.autonomy.describe(gw.tools)
    sub, _, rest = arg.partition(" ")
    if sub == "mode":
        if not rest.strip():
            return f"权限模式：{PERMISSION_MODES[gw.autonomy.permission()]}。用法：/autonomy mode 标准|每步都问|只读"
        try:
            return set_permission(gw.memory.store, rest.strip())
        except ValueError as e:
            return str(e)
    return gw.autonomy.describe(gw.tools)


def trace(gw, arg):
    sub, _, rest = arg.partition(" ")
    if sub == "replay":
        return _replay(gw, rest.strip()) if rest.strip() else "用法：/trace replay <trace_id>"
    return gw.tracer.format_report(arg)


async def memory(gw, arg: str) -> str:
    sub, _, rest = arg.partition(" ")
    rest, store = rest.strip(), gw.memory.store
    mid = int(rest.lstrip("fer")) if re.fullmatch(r"[fer]?\d+", rest) else None
    if sub == "search" and rest:
        hits = await gw.memory.retriever.search(rest, k=10, include_expired=True, log=False)
        return render_hits(hits) or "没有找到。"
    if sub == "forget" and mid is not None:
        store.forget(mid)
        return f"已彻底删除记忆 {rest}。当时的对话还留在本机的历史会话里，但我不会再去翻那几句。"
    if sub in ("off", "on"):
        store.kv_set("recall_enabled", sub == "on")
        return ("已开启记忆召回。" if sub == "on" else
                "已关闭记忆召回：之后的对话只注入当前时间，memory_search 和 chat_history 也不可用；"
                "核心记忆和后台记忆写入照常（要停写入请 /memory disable 或 forget）。发 /memory on 恢复。")
    if sub == "disable" and mid is not None:
        return (f"已停用记忆 {rest}（可以用 /memory enable {rest} 撤回）。" if store.disable(mid) else
                f"记忆 {rest} 不存在或已经失效。")
    if sub == "enable" and mid is not None:
        if not store.enable(mid):
            return f"记忆 {rest} 不存在、仍在生效、已被新版本取代或已彻底删除，无法恢复。"
        denials.retract(store, mid)      # 恢复被否认的推断 = 改主意了，否认一起撤掉
        return f"已恢复记忆 {rest}（可以用 /memory disable {rest} 撤回）。"
    if sub == "deny" and mid is not None:
        try:
            d = await denials.deny(store, gw.memory.embedder, mid)
        except ValueError as e:
            return str(e)
        return (f"已否认这条推断并停用：{d['text']}\n之后换个说法推出类似的结论也会被挡掉"
                f"（改主意了发 /memory enable {rest}）。")
    if sub == "edit":
        return await _memory_edit(gw, rest)
    if sub == "出处" and mid is not None:
        try:
            return gw.talks.of_memory(mid)
        except ToolError as e:
            return str(e)
    if sub in ("改回", "back") and mid is not None:
        return await gw.memory_fix.back(mid)
    if sub == "改正" and rest:
        return await gw.memory_fix.apply(rest) or "这张改正的卡片已经处理过，或者不在了。"
    if sub == "补出处":
        return await fill_origins(gw, start=rest == "开始")
    if sub == "space":
        m = re.fullmatch(r"([fer]?\d+)\s+(\S+)", rest)
        target = normalize(m.group(2), allow_global=True) if m else None
        if not target:
            return "用法：/memory space <id> 学习|生活|通用"
        if not store.set_space(int(m.group(1).lstrip("fer")), target):
            return f"记忆 {m.group(1)} 不存在。"
        return f"已把记忆 {m.group(1)} 移到{SPACE_LABEL[target]}，下一句话起就按新的分类想起它。"
    if sub == "export":
        try:
            paths = export_memories(store, gw.cfg.home / "exports", fmt=rest or "md", clock=gw.clock,
                                    extra=lambda space: (focus.exported(store) + rules.exported(store) if space == GLOBAL else []) + gw.ext.collect("export", space))
        except ValueError as e:
            return str(e)
        return "已按空间导出：\n" + "\n".join(f"- {p}" for p in paths)
    facts = store.select(("fact",), limit=15)
    lines = [f"- f{m['id']} {m['text']}" for m in facts]
    state = "" if gw.memory.recall_enabled else "【记忆召回已关闭，/memory on 恢复】\n"
    usage = ("\n\n用法：/memory search 词 | off | on | disable id | enable id | deny id（否认推断）| edit id 新文本 | "
             "出处 id（当时是怎么说的）| 改回 id（退回上一版）| 补出处（给以前的经历补上）| space id 学习|生活|通用 | export [md|json] | forget id（彻底删除）")
    return state + gw.memory.core_prompt() + "\n\n最近的事实：\n" + ("\n".join(lines) or "（无）") + usage


async def fill_origins(gw, *, start: bool, origin: str | None = None) -> str:
    """/memory 补出处（D101）：先报条数和用量，用户点了才让后台模型补标，补完说一声。"""
    origins = gw.talks.origins
    if origins.filling:
        return "正在补，补完告诉你。"
    groups = origins.todo()
    n = sum(len(g["episodes"]) for g in groups)
    if not n:
        return "没有要补的：经历都记着出自哪几句，或者那段对话很短、能整段打开。"
    if not start:
        text = (f"有 {n} 条以前的经历只记了是哪段对话，没记是哪几句。可以让后台模型看着当时的对话补标一次：{len(groups)} 次调用，"
                f"最多约 {max(0.1, origins.cost(groups) / 10000):.1f} 万输入 token。\n只补出处，不改内容；动之前先把记忆库备份一份。")
        press = lambda label, action, style="default": button(label, style, kind="origin_fill", action=action)
        shown = await gw._show_card(card("给以前的经历补上出处？", text, press("现在补", "go", "primary"), press("先不补", "no")),
                                    f"{text}\n要补的话发 `/memory 补出处 开始`。")
        return "用量写在下面的卡片里，点了才开始。" if shown else f"{text}\n要补的话发 `/memory 补出处 开始`。"

    async def run():
        got = await origins.fill()
        text = f"以前的经历补好了出处：{got['found']} 条能直接翻到当时那几句，{got['missed']} 条没对上（打开时按词找）。"
        if got["left"]:
            text += f"还有 {got['left']} 条这次没做成，过会儿再发一次 /memory 补出处，会接着补剩下的。"
        gw.recovery.bring(card("出处补好了", text), text, origin)
    origin = origin or gw.asked_from() or "local"
    origins.filling = True
    gw.spawn(run(), name="origins", fresh=True).add_done_callback(lambda _: setattr(origins, "filling", False))
    return f"开始补了，一共 {n} 条，补完告诉你。这段时间照常用。"


async def _memory_edit(gw, rest: str) -> str:
    """/memory edit：用户亲手改写一条记忆，走 supersede（旧版本留着、可追溯），事件记 EDIT。"""
    m = re.fullmatch(r"([fer]?\d+)\s+(.+)", rest, flags=re.S)
    if not m:
        return "用法：/memory edit <id> <新文本>"
    store = gw.memory.store
    old = store.get(int(m.group(1).lstrip("fer")))
    if old is None or old["valid_to"] is not None:
        return f"记忆 {m.group(1)} 不存在或已经失效，只能改当前生效的记忆。"
    text = m.group(2).strip()
    vec = (await gw.memory.embedder.embed([text]))[0]
    try:
        new_id = store.supersede(old["id"], text, importance=old["importance"], vec=vec,
                                 source={"origin": "owner", "via": "memory_edit"}, actor="user",
                                 reason="用户手动编辑", op="EDIT")
    except ValueError as e:
        return str(e)
    return f"已更新：{old['kind'][0]}{old['id']} → {old['kind'][0]}{new_id}（旧版本保留在历史里）。"


def profile(gw, arg: str) -> str:
    """用户画像查看、编辑与冷启动命令（CLI / 飞书通用）。"""
    store = gw.memory.store
    sub, _, rest = arg.partition(" ")
    sub_low, rest = sub.lower(), rest.strip()
    try:
        if not sub_low or sub_low == "show":
            return format_profile(store)
        if sub_low == "add":
            blk, _, text = rest.partition(" ")
            if not blk or not text.strip():
                return "用法：/profile add <p|f|pref|user_profile|current_focus|proactive_prefs> <内容>"
            return profile_add(store, gw.clock, blk, text)
        if sub_low == "edit":
            parts = rest.split(None, 2)
            if len(parts) < 3 or not parts[1].isdigit():
                return "用法：/profile edit <p|f|pref> <行号> <新内容>"
            return profile_edit(store, gw.clock, parts[0], int(parts[1]), parts[2])
        if sub_low in ("rm", "del", "delete"):
            parts = rest.split()
            if len(parts) != 2 or not parts[1].isdigit():
                return "用法：/profile rm <p|f|pref> <行号>"
            return profile_remove(store, parts[0], int(parts[1]))
        if sub_low == "clear":
            if not rest:
                return "用法：/profile clear <user_profile|current_focus|proactive_prefs>（防误触需写完整块名）"
            return profile_clear(store, rest)
        if sub_low == "cancel":
            return "已取消当前 /profile 冷启动引导。" if cancel_profile_init(store) else "当前没有进行中的画像引导。"
        if sub_low == "confirm":
            res = commit_profile_init(store, gw.clock)
            return f"画像已写入（{', '.join(res['updated'])}），下一轮对话生效。"
        if sub_low == "init":
            gw.check_free("启动冷启动", skip="profile")
            res = start_profile_init(store, gw.clock, reset="--reset" in rest.split())
            return f"开始用户画像冷启动引导（共 {res['total']} 题，随时可用 `/profile cancel` 退出）。\n{res['question']}"
        if sub_low == "import":
            gw.check_free("导入画像", skip="profile")
            tokens = rest.split()
            return import_profile_seed(
                store, gw.clock, default_path=gw.cfg.home / "USER_SEED.md",
                allowed_roots=[p for p in (gw.cfg.home, *gw.cfg.notes_roots, gw.cfg.vault) if p],
                raw_path=" ".join(t for t in tokens if t not in ("--reset", "--apply")) or None,
                reset="--reset" in tokens, apply="--apply" in tokens)["message"]
    except (ValueError, ToolError) as e:
        return str(e)
    return (
        "用法：/profile [show] | /profile add <p|f|pref> <内容> | /profile edit <p|f|pref> <行号> <新内容> | "
        "/profile rm <p|f|pref> <行号> | /profile clear <user_profile|current_focus|proactive_prefs> | "
        "/profile init [--reset] | /profile import [path] [--reset] [--apply] | /profile confirm | /profile cancel"
    )


async def dream(gw, arg: str) -> str:
    """手动触发、查看、采纳或丢弃 /dream 画像归并提议。"""
    store = gw.memory.store
    sub, _, rest = arg.partition(" ")
    sub_low, rest = sub.lower(), rest.strip()
    try:
        if sub_low == "show":
            prop = get_pending_dream(store)
            return format_dream_proposal(prop) if prop else "当前没有待确认的 /dream 画像提议。"
        if sub_low == "discard":
            ok = discard_dream_proposal(store, rest or None)
            return "已忽略该画像归并提议。" if ok else "当前没有待处理的 /dream 提议。"
        if sub_low == "accept":
            pid, nums = (rest, []) if rest.startswith("drm-") else (None, re.findall(r"[^,，\s]+", rest))
            if not all(x.isdigit() for x in nums):
                return "用法：/dream accept [1,2 | proposal_id]"
            res = apply_dream_proposal(store, gw.clock, pid, indices=[int(x) for x in nums] or None)
            return f"已采纳 {res['count']} 条画像提议（更新：{', '.join(res['updated_blocks'])}），下一轮对话生效。"
        if sub_low in ("", "run"):
            existing = get_pending_dream(store)
            if existing and sub_low != "run":
                return "已有待确认的画像提议（如需强制重新生成请用 `/dream run`）：\n\n" + format_dream_proposal(existing)
            prop = await gw.memory.spawn(gw.memory.dream(force=True, min_new_memories=1), "dream")
            if not prop:
                return "已完成画像整理：当前没有需要写入核心画像的新变更。"
            return format_dream_proposal(prop)
    except ValueError as e:
        return str(e)
    return "用法：/dream [run|show|accept [1,2]|discard]"


def goal(gw, arg: str) -> str:
    """/目标 confirm|discard <草稿 id>：只有用户能发（D73 ⑭），不做成工具；查看、暂停、改档位走 Action。"""
    sub, _, rest = arg.partition(" ")
    pid = rest.strip()
    if sub in ("confirm", "确认", "开始") and pid:
        try:
            return goals_mod.describe_commit(goals_mod.commit(gw.memory.store, gw.clock, pid, vault=gw.cfg.vault))
        except ValueError as e:
            return str(e)
    if sub in ("discard", "丢弃") and pid:
        return "已丢弃这份目标草稿。" if goals_mod.discard(gw.memory.store, pid) else f"找不到待确认的目标草稿 {pid}。"
    if sub in ("run", "跑") and pid:
        return run_goal(gw, pid)
    return goals_mod.goal_usage()


def run_goal(gw, goal_id: str) -> str:
    """/目标 run：用户要求的立即跑一轮，怎么跑由登记这种目标的扩展管。"""
    try:
        g = goals_mod.get_goal(gw.memory.store, goal_id)
    except ToolError as e:
        return str(e)
    run = gw.ext.goal_run(g["constraints"].get("template"))
    if run is None:
        return "这种目标不能手动跑一轮。"
    if g["status"] != "active":
        return f"目标 {g['id']} 现在是 {g['status']}，先 /目标 resume {g['id']}。"
    return run(g)


def decision(gw, arg: str) -> str:
    """/决定 confirm|discard <预览 id>：只有用户能发（D73 ④），模型只能提议。confirm 后面可以带 照做 / 没照做（D81 ⑧）。"""
    sub, _, rest = arg.partition(" ")
    pid, _, how = rest.strip().partition(" ")
    followed = {"照做": True, "没照做": False}.get(how.strip())
    if sub in ("confirm", "确认") and pid:
        try:
            return decisions_mod.describe_commit(decisions_mod.commit(gw.memory.store, gw.clock, pid, followed))
        except ValueError as e:
            return str(e)
    if sub in ("discard", "丢弃") and pid:
        return "好，不记。" if decisions_mod.discard(gw.memory.store, pid) else f"找不到待确认的决定预览 {pid}。"
    return goals_mod.DECISION_USAGE


def context(gw, arg) -> str:
    """Letta 的 context window viewer：按段统计这次请求的 token 估算。"""
    agent = gw.main_agent()
    prompt = agent.system_prompt
    core = gw.memory.core_prompt()
    schemas = [t.schema() for t in agent.tools.values()]
    msgs = agent.session.messages()
    parts = {"system（不含核心记忆）": estimate_tokens([{"c": prompt.replace(core, "")}]),
             "核心记忆": estimate_tokens([{"c": core}]), "工具定义": estimate_tokens(schemas),
             f"历史消息（{len(msgs)} 条）": estimate_tokens(msgs)}
    total = sum(parts.values())
    lines = [f"- {k}: ~{v}" for k, v in parts.items()]
    return "\n".join(lines + [f"合计 ~{total} / {agent.llm.context_window} tokens（粗估）"])


def _replay(gw, trace_id: str) -> str:
    """/trace replay：按 run span 上记的会话文件和事件区间，从会话日志重放这一次 run。"""
    spans = gw.tracer.get_trace(trace_id)
    root, events, why = session_events(gw.cfg.home, spans)
    if events is None:
        return f"trace {trace_id} {why}，无法回放。"
    store = gw.memory.store
    usage = store.usage_rows(trace_id=trace_id)
    return render_replay(trace_id, root, events, usage)


def approvals(gw, arg):
    """/审批：过后还能点的那几步。只有用户能用，没有对应的模型工具。"""
    verb, _, rest = arg.partition(" ")
    rows = gw.approvals.waiting()
    if verb in ("同意", "允许", "拒绝"):
        n = rest.strip().lstrip("p") or (str(rows[0]["id"]) if len(rows) == 1 else "")       # 只有一条时不用写编号
        if not n.isdigit():
            return "要写上编号，比如 /审批 同意 3。" if rows else "现在没有等你批准的。"
        return gw.recovery.answer(int(n), verb != "拒绝", gw.asked_from())["text"]
    return "\n\n".join(late_card(r)[1] for r in rows) or "现在没有等你批准的。"


COMMANDS = {
    "/new": ("开始新会话，旧会话后台整理进长期记忆", new),
    "/stop": ("停止正在运行的任务", stop),
    "/审批": ("等你批准的操作：/审批 看全部 · 同意 <编号> · 拒绝 <编号>", approvals),
    "/接着做": ("网关重启前没做完的那件事：/接着做 · 不做了发 /接着做 不用", lambda gw, arg: "用法：/接着做，或者 /接着做 不用"),
    "/memory": ("记忆：search 词 | off | on | disable id | enable id | deny id | edit id 文本 | 出处 id | 改回 id | 补出处 | space id 学习|生活|通用 | export | forget id", memory),
    "/profile": ("用户画像：查看、编号编辑、init 冷启动、import", profile),
    "/dream": ("画像归并提案：生成、查看、确认", dream),
    "/brief": ("立即生成一份早报（不发送）；/brief show [YYYY-MM-DD] 看已发的", brief),
    "/checkin": ("立即生成晚间打卡（不发送）", checkin),
    "/规则": ("你定的规矩：/规则 看全部 · <场合> <怎么做> · 停用 <编号> · 恢复 <编号> · 场合 <编号> <场合> · 又犯 <编号> · 整理", lambda gw, arg: rule_actions.USAGE),
    "/重点": ("最近在忙什么：/重点 看全部 · 主线 <事> 到 <哪天> · 同时 <事> · 放下 | 完成 <编号> · 延 <编号> <哪天> · 撤回 · 整理", lambda gw, arg: focus_actions.USAGE),
    "/目标": ("目标（科研跟踪 / 学习目标）：/目标 看全部 · pause | resume | close <id> · level <id> <档位> · run <id> · deadline | skip | cap · confirm | discard <草稿 id>", goal),
    "/决定": ("决策记忆：/决定 看全部 · <结论> 因为 <理由>[；前提：…] · review <id> · retract <id> · confirm | discard <预览 id>", decision),
    "/reflect": ("立即反思一次", reflect),
    "/context": ("看这次请求的上下文占用", context),
    "/inspect": ("导出记忆检查页；/inspect metrics [天数] 看指标", inspect),
    "/trace": ("执行轨迹：/trace · <id> · replay <id> · errors（桌面端有可视化的“执行轨迹”页）", trace),
    "/autonomy": ("自主权档位；/autonomy reload", autonomy),
    "/ext": ("扩展：/ext 看全部 · enable <名字> · disable <名字>", lambda gw, arg: gw.ext.run_command(arg)),
    # 不列出来的：D79 去掉了手动切换空间，老习惯敲了就说明白
    "/space": ("", lambda gw, arg: "不用切换空间了：学习和生活的记忆由我自动分类，每句话按内容决定以哪边为主。"
                                   "分错了可以在记忆页改，或发 /memory space <id> 学习|生活|通用。"),
}
