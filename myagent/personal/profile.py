"""用户画像管理与冷启动引导（#4 /profile 命令、4 问冷启动与 USER_SEED.md 导入）。

设计原则：
- 零新表：冷启动状态机复用 store.kv("active_profile_init")，与 /复盘 的 active_interview 同构；
- 零 LLM 编造：4 问冷启动和种子导入均严格保留用户原话，遵守不变量 3；
- 强安全边界：所有写入统一走 store.check_write() 硬拦截（无 --force 绕过），种子文件只允许从受控目录读取。
"""
import re
from collections.abc import Sequence
from pathlib import Path

from . import focus
from .memory.write_filter import describe_reason

PROFILE_BLOCKS = ("user_profile", "study_profile", "life_profile", "current_focus", "proactive_prefs")
BLOCK_ALIASES = {
    "p": "user_profile",
    "profile": "user_profile",
    "user_profile": "user_profile",
    "s": "study_profile",
    "study_profile": "study_profile",
    "学习": "study_profile",
    "l": "life_profile",
    "life_profile": "life_profile",
    "生活": "life_profile",
    "f": "current_focus",
    "focus": "current_focus",
    "current_focus": "current_focus",
    "pref": "proactive_prefs",
    "prefs": "proactive_prefs",
    "proactive": "proactive_prefs",
    "proactive_prefs": "proactive_prefs",
}

ONBOARDING_QUESTIONS = [
    (
        "identity",
        "user_profile",
        "身份与环境",
        "【冷启动 1/4 · 身份与背景】你的研究/工作方向和主力开发环境是什么？\n"
        "（例：计算机专业大三学生，Windows + Python 3.11；回复“跳过”或“-”略过）",
    ),
    (
        "prefs",
        "user_profile",
        "沟通与协作偏好",
        "【冷启动 2/4 · 沟通偏好与禁忌】希望我怎么和你配合？有哪些“总是/从不”的规则？\n"
        "（例：中文交流保留英文术语，结论先行，不要未经确认大改我的代码；回复“跳过”或“-”略过）",
    ),
    (
        "focus",
        "current_focus",
        "近期重心",
        "【冷启动 3/4 · 当前重心】最近 2–4 周最核心的 1–3 个目标是什么？\n"
        "（回复“跳过”或“-”略过）",
    ),
    (
        "interests",
        "proactive_prefs",
        "关注主题",
        "【冷启动 4/4 · 论文与推送偏好】重点关注哪些子方向，或有哪些明确想屏蔽的主题？\n"
        "（可分行写如“关注主题：PII Extraction, Eval”“屏蔽主题：区块链”；回复“跳过”或“-”略过）",
    ),
]

_KV_KEY = "active_profile_init"
_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_TRAILING_DATE_RE = re.compile(r"\s*[（(]\s*\d{4}-\d{2}-\d{2}\s*[)）]\s*$")
_BULLET_RE = re.compile(r"^(?:[-*+]\s+|\d+[.)、]\s+)")
_HEADING_RE = re.compile(r"^##\s+([A-Za-z0-9_]+)\s*$")
_SKIP_WORDS = frozenset({"跳过", "略过", "skip", "-", "无", "暂无"})
_CONFIRM_WORDS = frozenset({"确认", "确定", "是", "好", "y", "yes", "ok"})
_CANCEL_WORDS = frozenset({"取消", "放弃", "否", "n", "no", "cancel"})
_KNOWN_PREF_PREFIXES = (
    "关注主题", "关注方向", "偏好主题", "论文偏好", "focus_topics",
    "屏蔽主题", "屏蔽方向", "不感兴趣", "排除主题", "mute_topics",
    "早报偏好", "早报风格", "亮点风格", "brief_style",
    "打扰节奏", "提醒节奏", "复习节奏", "cadence",
)


def parse_proactive_prefs(text: str) -> dict[str, list[str]]:
    """确定性解析 proactive_prefs 核心块，供 rank.py 和 brief.py 直接消费。"""
    out: dict[str, list[str]] = {
        "focus_topics": [],
        "mute_topics": [],
        "brief_style": [],
        "cadence": [],
    }
    focus_keys = {"关注主题", "关注方向", "偏好主题", "论文偏好", "focus_topics"}
    mute_keys = {"屏蔽主题", "屏蔽方向", "不感兴趣", "排除主题", "mute_topics"}
    style_keys = {"早报偏好", "早报风格", "亮点风格", "brief_style"}
    cadence_keys = {"打扰节奏", "提醒节奏", "复习节奏", "cadence"}

    def _split_topics(val: str) -> list[str]:
        parts = re.split(r"[,，、;；/|]+", val)
        return [p.strip() for p in parts if p.strip()]

    for raw in split_lines(text):
        cleaned = _TRAILING_DATE_RE.sub("", _BULLET_RE.sub("", raw)).strip()
        if not cleaned:
            continue
        m = re.match(r"^([^:：]{1,20})[:：]\s*(.+)$", cleaned)
        if not m:
            continue
        key = m.group(1).strip().lower()
        val = m.group(2).strip()
        if not val:
            continue
        if key in focus_keys:
            for t in _split_topics(val):
                if t not in out["focus_topics"]:
                    out["focus_topics"].append(t)
        elif key in mute_keys:
            for t in _split_topics(val):
                if t not in out["mute_topics"]:
                    out["mute_topics"].append(t)
        elif key in style_keys:
            out["brief_style"].append(val)
        elif key in cadence_keys:
            out["cadence"].append(val)
    return out


def resolve_block(name: str, *, strict: bool = False) -> str:
    key = str(name or "").strip().lower()
    if strict:
        if key in PROFILE_BLOCKS:
            return key
        raise ValueError(f"请填写完整块名：{' 或 '.join(PROFILE_BLOCKS)}")
    if key in BLOCK_ALIASES:
        return BLOCK_ALIASES[key]
    raise ValueError("未知画像块。可用：user_profile（简写 p）、study_profile（s）、life_profile（l）、current_focus（简写 f）或 proactive_prefs（简写 pref）")


def split_lines(value: str) -> list[str]:
    return [ln.strip() for ln in str(value or "").splitlines() if ln.strip()]


def ensure_dated(text: str, today_str: str) -> str:
    s = " ".join(str(text or "").strip().splitlines()).strip()
    if not s:
        return ""
    if _DATE_RE.search(s):
        return s
    return f"{s}（{today_str}）"


def _check_block_value(store, label: str, value: str) -> None:
    block = store.block(label)
    if block is None:
        raise ValueError(f"找不到核心记忆块：{label}")
    if len(value) > block["limit_chars"]:
        raise ValueError(f"{label} 超出字符上限：{len(value)}/{block['limit_chars']}，请先精简或删除过时条目。")
    if value.strip():
        blocked = store.check_write(value)
        if blocked:
            store.log_blocked("CORE_BLOCKED", value, blocked, actor="user", label=label)
            raise ValueError(f"写入被安全策略拦截（{blocked}：{describe_reason(blocked)}），禁止写入核心画像。")


def format_profile(store) -> str:
    """按块带行号渲染当前画像，方便在 CLI 与飞书里按行号修改或删除。"""
    parts: list[str] = []
    for label in PROFILE_BLOCKS:
        b = store.block(label)
        if not b:
            continue
        val = b["value"]
        lines = split_lines(val)
        header = f"[{label}] ({len(val)}/{b['limit_chars']})"
        if not lines:
            parts.append(f"{header}\n（空）")
        else:
            body = "\n".join(f"{i}. {ln}" for i, ln in enumerate(lines, 1))
            parts.append(f"{header}\n{body}")
    parts.append(
        "提示：/profile add <p|s|l|f|pref> <内容> · /profile edit <p|s|l|f|pref> <行号> <新内容> · "
        "/profile rm <p|s|l|f|pref> <行号> · /profile init · /profile import"
    )
    return "\n\n".join(parts)


def profile_add(store, clock, block_alias: str, text: str) -> str:
    label = resolve_block(block_alias)
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("要追加的内容不能为空。")
    blocked = store.check_write(raw)
    if blocked:
        store.log_blocked("CORE_BLOCKED", raw, blocked, actor="user", label=label)
        raise ValueError(f"写入被安全策略拦截（{blocked}：{describe_reason(blocked)}），禁止写入核心画像。")
    today_str = clock.now().strftime("%Y-%m-%d")
    if label == focus.BLOCK:                     # 这一块由重点清单生成（D100）
        focus.take_lines(store, clock, [raw])
        return "已加进重点清单，下一轮对话生效。\n" + focus.listing(store)
    entry = ensure_dated(raw, today_str)
    block = store.block(label)
    lines = split_lines(block["value"]) if block else []
    lines.append(entry)
    new_val = "\n".join(lines)
    _check_block_value(store, label, new_val)
    store.set_block(label, new_val, actor="user", op="PROFILE_ADD")
    return f"已追加到 {label} 第 {len(lines)} 条（{len(new_val)}/{block['limit_chars']} 字符），下一轮对话生效。"


def _own_text(store, label: str):
    """有了重点清单之后，近期重心那一块不能按行改：改的是清单。"""
    if label == focus.BLOCK and focus.started(store):
        raise ValueError("近期重心现在是一份清单：/重点 看编号，/重点 放下 <编号>、/重点 完成 <编号>、/重点 延 <编号> <哪天>。")


def profile_edit(store, clock, block_alias: str, line_no: int, new_text: str) -> str:
    label = resolve_block(block_alias)
    raw = str(new_text or "").strip()
    if not raw:
        raise ValueError("替换内容不能为空；如需删除请用 /profile rm。")
    blocked = store.check_write(raw)
    if blocked:
        store.log_blocked("CORE_BLOCKED", raw, blocked, actor="user", label=label)
        raise ValueError(f"写入被安全策略拦截（{blocked}：{describe_reason(blocked)}），禁止写入核心画像。")
    _own_text(store, label)
    block = store.block(label)
    lines = split_lines(block["value"]) if block else []
    if line_no < 1 or line_no > len(lines):
        raise ValueError(f"行号 {line_no} 越界，{label} 当前共有 {len(lines)} 条。")
    today_str = clock.now().strftime("%Y-%m-%d")
    lines[line_no - 1] = ensure_dated(raw, today_str)
    new_val = "\n".join(lines)
    _check_block_value(store, label, new_val)
    store.set_block(label, new_val, actor="user", op="PROFILE_EDIT")
    return f"已更新 {label} 第 {line_no} 条（{len(new_val)}/{block['limit_chars']} 字符），下一轮对话生效。"


def profile_remove(store, block_alias: str, line_no: int) -> str:
    label = resolve_block(block_alias)
    _own_text(store, label)
    block = store.block(label)
    lines = split_lines(block["value"]) if block else []
    if line_no < 1 or line_no > len(lines):
        raise ValueError(f"行号 {line_no} 越界，{label} 当前共有 {len(lines)} 条。")
    removed = lines.pop(line_no - 1)
    new_val = "\n".join(lines)
    store.set_block(label, new_val, actor="user", op="PROFILE_RM")
    return f"已删除 {label} 第 {line_no} 条：{removed[:80]}（下一轮对话生效）。"


def profile_clear(store, block_name: str) -> str:
    label = resolve_block(block_name, strict=True)
    _own_text(store, label)
    store.set_block(label, "", actor="user", op="PROFILE_CLEAR")
    return f"已清空 {label}（下一轮对话生效）。"


# ================= 4 问冷启动引导状态机 =================
def has_active_profile_init(store) -> bool:
    return bool(store.kv_get(_KV_KEY))


def cancel_profile_init(store) -> bool:
    existed = has_active_profile_init(store)
    store.kv_set(_KV_KEY, None)
    return existed


def start_profile_init(store, clock, *, reset: bool = False) -> dict:
    state = {
        "stage": "asking",
        "step": 0,
        "reset": bool(reset),
        "op": "PROFILE_INIT",
        "answers": {},
        "draft": {},
        "started_at": clock.time(),
    }
    store.kv_set(_KV_KEY, state)
    return {
        "done": False,
        "step": 1,
        "total": len(ONBOARDING_QUESTIONS),
        "question": ONBOARDING_QUESTIONS[0][3],
    }


def _merge_block_lines(store, label: str, additions: list[str], *, reset: bool) -> str:
    base = [] if reset or label == focus.BLOCK else split_lines((store.block(label) or {}).get("value", ""))
    seen = set(base)
    for ln in additions:
        if ln and ln not in seen:
            base.append(ln)
            seen.add(ln)
    return "\n".join(base)


def _format_draft_preview(store, draft: dict[str, str], *, reset: bool, source_label: str) -> str:
    mode_text = "覆盖写入" if reset else "追加合并"
    parts = [f"【{source_label}预览 · {mode_text}】"]
    for label in PROFILE_BLOCKS:
        if label not in draft:
            continue
        b = store.block(label)
        val = draft[label]
        lines = split_lines(val)
        body = "\n".join(f"{i}. {ln}" for i, ln in enumerate(lines, 1)) if lines else "（空）"
        parts.append(f"[{label}] ({len(val)}/{b['limit_chars']})\n{body}")
    parts.append("回复 `确认` 或 `/profile confirm` 落库；回复 `取消` 或 `/profile cancel` 放弃。")
    return "\n\n".join(parts)


def draft_from_answers(store, clock, answers: dict, *, reset: bool) -> dict[str, str] | None:
    """4 问的答案（用户原话）→ 各核心块的草稿。全部跳过返回 None。只拼原话、不调模型（不变量 3）。
    对话里的 /profile init 和首启向导的表单（D70 ⑦）共用这一段。"""
    today_str = clock.now().strftime("%Y-%m-%d")
    grouped: dict[str, list[str]] = {lbl: [] for lbl in PROFILE_BLOCKS}
    for f_key, blk, lbl_prefix, _ in ONBOARDING_QUESTIONS:
        ans = str(answers.get(f_key) or "").strip()
        if not ans or ans.lower() in _SKIP_WORDS:
            continue
        for sub_line in [x.strip() for x in ans.splitlines() if x.strip()]:
            cleaned = _BULLET_RE.sub("", sub_line).strip()
            if not cleaned:
                continue
            has_known_prefix = any(
                cleaned.lower().startswith(f"{p.lower()}：") or cleaned.lower().startswith(f"{p.lower()}:")
                for p in (*_KNOWN_PREF_PREFIXES, lbl_prefix)
            )
            item = cleaned if has_known_prefix else f"{lbl_prefix}：{cleaned}"
            grouped[blk].append(ensure_dated(item, today_str))
    if not any(grouped.values()):
        return None
    draft: dict[str, str] = {}
    for blk in PROFILE_BLOCKS:
        if grouped[blk] or reset:
            merged = _merge_block_lines(store, blk, grouped[blk], reset=reset)
            _check_block_value(store, blk, merged)
            draft[blk] = merged
    return draft


def save_draft(store, clock, draft: dict[str, str], *, reset: bool, op: str):
    """草稿落库。近期重心的那几行变成重点清单里的几件（D100），其余整块写回。"""
    for label, val in draft.items():
        if label != focus.BLOCK:
            store.set_block(label, val, actor="user", op=op)
        elif val or focus.items(store):
            focus.take_lines(store, clock, split_lines(val), clear=reset)
        elif reset:
            store.set_block(label, "", actor="user", op=op)


def commit_profile_init(store, clock) -> dict:
    state = store.kv_get(_KV_KEY)
    if not state or state.get("stage") != "confirm":
        raise ValueError("当前没有待确认的画像草稿。")
    draft: dict[str, str] = state.get("draft") or {}
    op = str(state.get("op") or "PROFILE_INIT")
    for label, val in draft.items():
        _check_block_value(store, label, val)
    save_draft(store, clock, draft, reset=bool(state.get("reset")), op=op)
    store.kv_set(_KV_KEY, None)
    return {"committed": True, "updated": list(draft), "op": op}


def advance_profile_init(store, clock, user_input: str) -> dict:
    """推进冷启动引导：回答阶段收集原话，确认阶段落库或取消。"""
    state = store.kv_get(_KV_KEY)
    if not state:
        raise ValueError("当前没有进行中的 /profile 冷启动引导。")
    raw = str(user_input or "").strip()

    if state.get("stage") == "confirm":
        low = raw.lower()
        if low in _CONFIRM_WORDS:
            res = commit_profile_init(store, clock)
            return {
                "done": True,
                "committed": True,
                "message": f"画像已写入（{', '.join(res['updated'])}），下一轮对话生效。",
            }
        if low in _CANCEL_WORDS:
            cancel_profile_init(store)
            return {"done": True, "committed": False, "message": "已取消本次画像更新，未改动现有内容。"}
        return {
            "done": False,
            "stage": "confirm",
            "message": "请回复 `确认` 落库，或回复 `取消`（/profile cancel）放弃本次画像草稿。",
        }

    step = int(state["step"])
    field_key, target_block, prefix_label, prompt_text = ONBOARDING_QUESTIONS[step]
    if raw.lower() not in _SKIP_WORDS and raw:
        blocked = store.check_write(raw)
        if blocked:
            store.log_blocked("CORE_BLOCKED", raw, blocked, actor="user", label=target_block)
            return {
                "done": False,
                "stage": "asking",
                "rejected": True,
                "message": (
                    f"该回答命中安全写入黑名单（{blocked}：{describe_reason(blocked)}），已拒绝暂存。\n"
                    f"请去掉敏感信息后重新回答，或回复“跳过”：\n{prompt_text}"
                ),
            }
        state["answers"][field_key] = raw
    else:
        state["answers"][field_key] = ""

    step += 1
    state["step"] = step
    if step < len(ONBOARDING_QUESTIONS):
        store.kv_set(_KV_KEY, state)
        return {
            "done": False,
            "stage": "asking",
            "step": step + 1,
            "total": len(ONBOARDING_QUESTIONS),
            "message": ONBOARDING_QUESTIONS[step][3],
        }

    # 四题收集完毕：仅使用用户原话拼装草稿并进入确认阶段
    reset = bool(state.get("reset"))
    draft = draft_from_answers(store, clock, state["answers"], reset=reset)
    if draft is None:
        store.kv_set(_KV_KEY, None)
        return {"done": True, "committed": False, "message": "4 个问题均已跳过，未修改画像。"}

    state["stage"] = "confirm"
    state["draft"] = draft
    store.kv_set(_KV_KEY, state)
    preview = _format_draft_preview(store, draft, reset=reset, source_label="冷启动画像")
    return {"done": False, "stage": "confirm", "draft": draft, "message": preview}


# ================= 种子文件（USER_SEED.md）导入 =================
def _resolve_seed_path(raw_path: str | None, default_path: Path, allowed_roots: Sequence[Path]) -> Path:
    roots = [Path(r).expanduser().resolve() for r in allowed_roots if r]
    if not raw_path:
        target = default_path.expanduser().resolve()
    else:
        p = Path(raw_path).expanduser()
        target = p.resolve() if p.is_absolute() else (default_path.parent / p).resolve()
    if not any(target.is_relative_to(r) for r in roots):
        raise ValueError("种子文件路径不在允许目录内（仅限 PA_HOME、PA_NOTES_ROOTS 或 PA_VAULT 下读取）。")
    if not target.is_file():
        raise ValueError(f"找不到种子文件：{target}")
    return target


def parse_seed_markdown(content: str) -> dict[str, list[str]]:
    """解析 USER_SEED.md 中的 ## user_profile 与 ## current_focus 段落。"""
    sections: dict[str, list[str]] = {lbl: [] for lbl in PROFILE_BLOCKS}
    current: str | None = None
    in_html_comment = False
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if in_html_comment:
            if "-->" in line:
                in_html_comment = False
            continue
        if line.startswith("<!--"):
            if "-->" not in line:
                in_html_comment = True
            continue
        m = _HEADING_RE.match(line)
        if m:
            head = m.group(1).lower()
            current = BLOCK_ALIASES.get(head)
            continue
        if line.startswith("#") or not line or current is None:
            continue
        cleaned = _BULLET_RE.sub("", line).strip()
        if cleaned:
            sections[current].append(cleaned)
    return sections


def import_profile_seed(
    store,
    clock,
    *,
    default_path: Path,
    allowed_roots: Sequence[Path],
    raw_path: str | None = None,
    reset: bool = False,
    apply: bool = False,
) -> dict:
    """从 USER_SEED.md（或受控目录文件）导入用户画像；默认生成预览等待确认，--apply 可直接落库。"""
    target = _resolve_seed_path(raw_path, default_path, allowed_roots)
    content = target.read_text(encoding="utf-8")
    sections = parse_seed_markdown(content)
    if not any(sections.values()):
        raise ValueError(f"{target.name} 中未解析到有效的 `## user_profile` 或 `## current_focus` 条目。")

    today_str = clock.now().strftime("%Y-%m-%d")
    dated: dict[str, list[str]] = {lbl: [] for lbl in PROFILE_BLOCKS}
    for blk in PROFILE_BLOCKS:
        for idx, line in enumerate(sections[blk], 1):
            blocked = store.check_write(line)
            if blocked:
                store.log_blocked("CORE_BLOCKED", line, blocked, actor="user", label=blk)
                raise ValueError(
                    f"种子文件 `{target.name}` 的 {blk} 第 {idx} 条命中写入黑名单"
                    f"（{blocked}：{describe_reason(blocked)}），已阻止导入。"
                )
            dated[blk].append(ensure_dated(line, today_str))

    draft: dict[str, str] = {}
    for blk in PROFILE_BLOCKS:
        if dated[blk] or reset:
            merged = _merge_block_lines(store, blk, dated[blk], reset=reset)
            _check_block_value(store, blk, merged)
            draft[blk] = merged

    if apply:
        save_draft(store, clock, draft, reset=reset, op="PROFILE_IMPORT")
        return {
            "applied": True,
            "path": str(target),
            "updated": list(draft.keys()),
            "message": f"已从 `{target}` 导入并更新画像（{', '.join(draft.keys())}），下一轮对话生效。",
        }

    state = {
        "stage": "confirm",
        "step": len(ONBOARDING_QUESTIONS),
        "reset": bool(reset),
        "op": "PROFILE_IMPORT",
        "answers": {},
        "draft": draft,
        "started_at": clock.time(),
    }
    store.kv_set(_KV_KEY, state)
    preview = _format_draft_preview(store, draft, reset=reset, source_label=f"种子导入 ({target.name})")
    return {"applied": False, "path": str(target), "draft": draft, "message": preview}
