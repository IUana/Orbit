"""底座自己的卡片按钮（D83）：知识库预览、撤销设置改动、顺带建议、目标和决定的草稿、画像归并提议。

每个函数收 (gw, value)，value 是按钮带的数据，action 说点了哪个；返回结果，text 是给用户看的一句话，草稿不在了返回 None。
扩展的卡片由扩展登记，规矩一样。网关的 on_card_action 先查这张表、再问扩展。
"""
from . import focus, focus_actions, follow, goals, memory_fix, rule_tidy, rule_watch, rules, suggest
from .channels import Inbound
from .commands import fill_origins
from .config_actions import shown_value
from .memory import decisions
from .memory.dream import apply_dream_proposal, discard_dream_proposal
from .settings import BY_KEY
from .vault import discard_preview


def vault_preview(gw, value):
    pid, store = str(value.get("preview_id") or ""), gw.memory.store
    draft = store.kv_get(f"vault_preview:{pid}")
    if not draft:
        return None
    if value.get("action") != "accept":
        return {"discarded": discard_preview(store, pid)}
    if not gw.cfg.vault:
        res = {"written": False, "reason": "no_vault"}
    else:
        handler = gw.ext.card(f"vault_preview:{draft.get('preview_type')}")
        res = handler(value) if handler else None
    if res is None or res.get("written"):
        return res and {**res, "text": f"已写入 Vault：{res.get('rel_path') or res.get('path')}"}
    why = {"no_vault": "没有配置 PA_VAULT", "discarded": "草稿已被丢弃", "not_reviewable": "不是可复习的概念"}
    return {**res, "tell": True, "text": f"没有写入（{why.get(res.get('reason'), res.get('reason') or '未知原因')}）。"}


def config_undo(gw, value):
    key = str(value.get("key") or "")
    if key not in BY_KEY or BY_KEY[key].restart:
        return None
    field = BY_KEY[key]
    if (gw.settings.environ.get(key) or field.default or "") != (value.get("new") or ""):      # 之后又改过：不拿旧值覆盖新改动
        return {"undone": False, "tell": True, "text": f"{field.label}之后又改过了，没有撤销。"}
    gw.settings.update({key: str(value.get("old") or "")})
    gw.apply_settings([key])
    return {"undone": True, "text": f"已撤销：{field.label}改回 {shown_value(key, value.get('old') or '')}。"}


def suggestion(gw, value):
    command = str(value.get("command") or "")
    if value.get("action") != "accept":
        suggest.snooze(gw.memory.store, gw.clock, str(value.get("key") or ""))
        return {"text": "好，这几天不再提。"}
    if not gw.ext.may_suggest(command):       # 按钮只能触发提建议的扩展自己的命令
        return None
    target = value.get("channel") if value.get("channel") in gw.channels else next(iter(gw.channels))
    gw.submit(Inbound(target, command))
    return {"text": f"好，开始：{command}"}


def goal_preview(gw, value):
    pid, store = str(value.get("preview_id") or ""), gw.memory.store
    if value.get("action") != "accept":
        return {"discarded": goals.discard(store, pid)}
    try:
        res = goals.commit(store, gw.clock, pid, vault=gw.cfg.vault)
    except ValueError:
        return None
    return {**res, "text": goals.describe_commit(res)}


def decision_preview(gw, value):
    pid, store = str(value.get("preview_id") or ""), gw.memory.store
    if value.get("action") != "accept":
        return {"discarded": decisions.discard(store, pid)}
    try:
        res = decisions.commit(store, gw.clock, pid, value.get("followed"))
    except ValueError:
        return None
    return {**res, "text": decisions.describe_commit(res)}


def dream_proposal(gw, value):
    pid = str(value.get("proposal_id") or "") or None
    if value.get("action") != "accept":
        return {"discarded": discard_dream_proposal(gw.memory.store, pid)}
    res = apply_dream_proposal(gw.memory.store, gw.clock, pid)
    return {**res, "text": f"已采纳 {res['count']} 条画像提议，下一轮对话生效。"}


def _number(text) -> int:
    digits = str(text or "").strip().lstrip("p")
    return int(digits) if digits.isdigit() else 0


def approval(gw, value):
    """等你批准的那一步，过后才点的（D97）。"""
    if not _number(value.get("approval_id")):           # D97 之前发的卡片（编号是 a1 这种），或者编码任务里的
        return {"text": "这张卡片已经过期了，没有执行。还要做的话再跟我说一遍。"}
    return gw.recovery.answer(_number(value.get("approval_id")), value.get("choice") in ("once", "task"), value.get("channel"))


def mail(gw, value):
    """重启前很久发的一句，问过还要不要处理。"""
    row = gw.mail.get(_number(value.get("id")))
    if row is None or row["state"] != "asked":
        return {"text": "这句已经处理过了。"}
    if value.get("action") != "yes":
        gw.mail.done(row["id"])
        return {"text": "好，不处理了。"}
    gw.spawn(gw.recovery.again(row, value.get("channel") if value.get("channel") in gw.channels else gw.push_channel().name), name="recovered")
    return {"text": "好，现在处理。"}


def resume(gw, value):
    """重启前没做完的那件事，接着做还是不做了（D97）。"""
    return {"text": gw.unfinished.choose(value.get("action") == "yes", value.get("channel"), card=value)}


async def origin_fill(gw, value):
    """给以前的经历补上出处（D101）。"""
    if value.get("action") != "go":
        return {"text": "好，先不补。要补的时候发 /memory 补出处。"}
    return {"text": await fill_origins(gw, start=True, origin=value.get("channel"))}


CARDS = {**{f.__name__: f for f in (vault_preview, config_undo, suggestion, goal_preview, decision_preview, dream_proposal, approval, mail, resume, origin_fill)}, "rule_card": rules.on_card,
         "rule_talk": rule_watch.on_talk, "rule_ask": rule_watch.on_ask, "rule_tidy": rule_tidy.on_card,
         "focus_undo": focus.on_undo, "focus_ask": focus.on_ask, "focus_tidy": focus_actions.on_tidy, "follow": follow.on_card, "memory_fix": memory_fix.on_card}
WAIT = {"dream_proposal", "approval", "mail", "resume", "focus_undo", "focus_ask", "focus_tidy", "follow", "origin_fill", "memory_fix"}       # 结果要办完才知道
TOASTS = {"accept": "好的", "dismiss": "这几天不再提", "undo": "已撤销", "off": "好，不记了", "move": "选一种场合", "to": "改好了",
          "swap": "换好了", "drop": "好，没有记",
          "reword": "想改成什么样，直接告诉我", "keep": "好，留着", "stop": "好，不要了", "yes": "记住了", "no": "好，只算当时", "bring": "在搬了", "leave": "好，先不搬"}


def toast(gw, kind: str, action: str) -> str | None:
    """点下去马上能说的一句（飞书三秒内要回应）。空串 = 要等结果，办完再补一句；None = 没人认识这种卡片。"""
    if kind in CARDS and kind not in WAIT:
        return TOASTS.get(action, "已处理")
    return gw.ext.toast(kind, action) or ("" if kind in CARDS or gw.ext.card(kind) else None)


def describe(res) -> str:
    """按钮执行结果 → 给用户看的一句话。"""
    if res is None:
        return "找不到这份草稿（可能已经处理过或过期了）。"
    if isinstance(res, dict) and "discarded" in res:
        return "已丢弃。" if res["discarded"] else "这份草稿已经处理过了。"
    return isinstance(res, dict) and res.get("text") or "已处理。"
