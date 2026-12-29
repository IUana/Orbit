"""夜间 /dream 画像提议归并（#1 借鉴 Grok Build /dream 与 Meta Muse 夜间整理）。

核心不变量：
- 不变量 3：只读取 origin="owner" 的高重要度事实与可溯源的反思，外部原文绝不进入提示词；
- 不静默覆写：只产出结构化原子 diff 提案（add / replace / remove），经用户确认后才写入 core_blocks；
- 不变量 5：夜间 maintenance 静默生成提案不主动发消息，次日早报末尾搭便车展示（零额外配额）；
- 安全硬校验：每条提议必须带合法 evidence 编号且通过 #3 write_filter 黑名单，应用时按块防行号漂移。
"""
import logging
import re
import uuid

from ...llm import parse_json
from .. import focus
from ..profile import PROFILE_BLOCKS, ensure_dated, split_lines
from .write_filter import describe_reason, log_blocked

log = logging.getLogger("myagent.memory.dream")
_PENDING_KEY = "dream_pending_id"
_CURSOR_KEY = "dream_last_mem_id"
_TRAILING_DATE_RE = re.compile(r"\s*[（(]\s*\d{4}-\d{2}-\d{2}\s*[)）]\s*$")

DREAM_PROMPT = """你是个人助理的夜间画像归并整理器（/dream）。今天是 {today}。

下面是用户当前的核心画像块（带行号）。user_profile 放学习和生活都用得上的；study_profile 只放学习、科研、写代码、求职时用得上的；
life_profile 只放日常办事时用得上的：
<current_profile>
{current_profile}
</current_profile>

下面是近期只来自用户本人的可信记忆（编号 #id）：
<trusted_memories>
{memories}
</trusted_memories>

请判断是否值得对核心画像做精简更新（最多 5 条原子操作）：
- op="add"：新增长期稳定的背景、偏好、近期重心或主动推送偏好（关注主题/屏蔽主题/早报偏好/打扰节奏）。
- op="replace"：原地替换某块里已经过时或变化的指定行（必须给 line 行号与 text）。
- op="remove"：删除已完成、放弃或重复冗余的指定行（必须给 line 行号）。

严格约束：
1. 每条操作必须注明依据的记忆编号列表 evidence（只能用上面出现过的数字 id）。
2. 已有等价条目不要重复 add；一次性的闲聊、临时报错、密钥/Token/密码、公司内部信息严禁写入。
3. proactive_prefs 尽量写成“关注主题：… / 屏蔽主题：… / 早报偏好：… / 打扰节奏：…”格式。
4. user_profile 里只和一边有关的条目，可以挪到 study_profile 或 life_profile：同时给一条 remove 和一条 add，内容不变。
5. 块名后面的括号里是（已用/上限）字数。放不下的 add 不会生效：快满的块，先用 remove、replace 去掉过时的、说重复的，腾出地方再 add。
6. 如果当前画像已经足够准确，输出 {{"ops": []}}。

只输出 JSON：
{{"ops": [{{"block": "user_profile", "op": "add", "text": "...", "reason": "...", "evidence": [12]}}]}}"""


def _norm_content(text: str) -> str:
    return _TRAILING_DATE_RE.sub("", str(text or "").strip()).strip().lower()


def _is_trusted_reflection(store, mem: dict) -> bool:
    ev_ids = mem.get("evidence") or []
    if not ev_ids:
        return False
    for eid in ev_ids:
        ref = store.get(eid)
        if not ref:
            return False
        if ref["kind"] == "fact" and ref.get("source", {}).get("origin") != "owner":
            return False
        if ref.get("source", {}).get("tainted"):        # 经历，或者从这样的经历归纳出来的（D92）
            return False
    return not store.check_write(mem["text"])


def collect_trusted_memories(
    store,
    *,
    min_fact_importance: float = 6.0,
    max_facts: int = 40,
    max_reflections: int = 15,
) -> list[dict]:
    """只收集 origin=owner 的高重要度事实与可信反思，绝不混入外部未隔离来源。"""
    facts = [
        m for m in store.select(("fact",), limit=200)
        if m.get("source", {}).get("origin") == "owner"
        and float(m.get("importance", 0)) >= min_fact_importance
        and not store.check_write(m["text"])
    ][:max_facts]
    reflections = [
        m for m in store.select(("reflection",), limit=50)
        if _is_trusted_reflection(store, m)
    ][:max_reflections]
    combined = facts + reflections
    combined.sort(key=lambda m: m["id"])
    return combined


def _blocks(store) -> list[str]:
    """归并哪几块。近期重心有了清单之后由清单生成（D100），这里不管。"""
    return [b for b in PROFILE_BLOCKS if b != focus.BLOCK or not focus.started(store)]


def _render_current_blocks(store) -> tuple[str, dict[str, list[str]]]:
    parts: list[str] = []
    lines_map: dict[str, list[str]] = {}
    for label in _blocks(store):
        b = store.block(label)
        val = b["value"] if b else ""
        lines = split_lines(val)
        lines_map[label] = lines
        body = "\n".join(f"{i}. {ln}" for i, ln in enumerate(lines, 1)) if lines else "（空）"
        limit = b["limit_chars"] if b else 0
        parts.append(f"[{label}] ({len(val)}/{limit})\n{body}")
    return "\n\n".join(parts), lines_map


def _apply_ops_to_lines(
    lines_map: dict[str, list[str]],
    ops: list[dict],
    today_str: str,
) -> dict[str, str]:
    """按块安全应用原子操作：先 replace、再按行号降序 remove、最后 add，避免行号漂移。"""
    by_block: dict[str, list[dict]] = {}
    for op in ops:
        by_block.setdefault(op["block"], []).append(op)

    updated: dict[str, str] = {}
    for blk, blk_ops in by_block.items():
        cur = list(lines_map.get(blk, []))
        # 1. replace（原地替换，不改变行号）
        for op in blk_ops:
            if op["op"] == "replace":
                idx = int(op["line"]) - 1
                if 0 <= idx < len(cur):
                    cur[idx] = ensure_dated(op["text"], today_str)
        # 2. remove（行号降序删除，防止前删影响后序索引）
        rem_lines = sorted({int(op["line"]) for op in blk_ops if op["op"] == "remove"}, reverse=True)
        for ln in rem_lines:
            idx = ln - 1
            if 0 <= idx < len(cur):
                cur.pop(idx)
        # 3. add（末尾追加，按规范化文本去重）
        existing_norm = {_norm_content(x) for x in cur}
        for op in blk_ops:
            if op["op"] == "add":
                entry = ensure_dated(op["text"], today_str)
                norm = _norm_content(entry)
                if norm and norm not in existing_norm:
                    cur.append(entry)
                    existing_norm.add(norm)
        updated[blk] = "\n".join(cur)
    return updated


def _validate_ops(
    store,
    raw_ops: list,
    *,
    lines_map: dict[str, list[str]],
    valid_evidence_ids: set[int],
    today_str: str,
) -> tuple[list[dict], list[dict]]:
    """代码层严格校验：证据真实性、黑名单硬拦截、行号合法性、防冲突与字符上限。返回（能用的，放不下的）。"""
    accepted: list[dict] = []
    left_out: list[dict] = []
    touched_lines: set[tuple[str, int]] = set()
    existing_norm = {blk: {_norm_content(x) for x in lns} for blk, lns in lines_map.items()}

    # 先删、再改、最后加：模型把要加的写在前面，也用得上删出来的地方
    first = {"remove": 0, "replace": 1}
    for raw in sorted([x for x in (raw_ops or [])[:8] if isinstance(x, dict)], key=lambda x: first.get(str(x.get("op") or "").strip().lower(), 2)):
        blk = str(raw.get("block") or "").strip()
        op = str(raw.get("op") or "").strip().lower()
        if blk not in lines_map or op not in ("add", "replace", "remove"):
            continue
        ev_raw = raw.get("evidence")
        if not isinstance(ev_raw, list):
            continue
        evidence = [int(x) for x in ev_raw if isinstance(x, int) and int(x) in valid_evidence_ids]
        if not evidence:
            continue
        reason = str(raw.get("reason") or "").strip()[:160] or "基于近期对话记忆归纳"

        item: dict = {"block": blk, "op": op, "reason": reason, "evidence": sorted(set(evidence))}
        if op in ("replace", "remove"):
            try:
                line_no = int(raw.get("line"))
            except (TypeError, ValueError):
                continue
            if line_no < 1 or line_no > len(lines_map.get(blk, [])):
                continue
            if (blk, line_no) in touched_lines:
                continue
            item["line"] = line_no
            item["old_text"] = lines_map[blk][line_no - 1]

        if op in ("add", "replace"):
            text = " ".join(str(raw.get("text") or "").strip().splitlines()).strip()
            if not text:
                continue
            blocked = store.check_write(text)
            if blocked:
                store.log_blocked("CORE_BLOCKED", text, blocked, actor="dream", label=blk)
                log_blocked(text, reason=blocked, where=f"dream:{blk}", logger=log)
                continue
            if op == "add" and _norm_content(text) in existing_norm[blk]:
                continue
            item["text"] = text
            if op == "add":
                existing_norm[blk].add(_norm_content(text))

        # 预演是否超过字符上限：放不下的单独列出来给用户看（以前是悄悄丢掉），不连累同批其余合法提议
        trial_ops = accepted + [item]
        simulated = _apply_ops_to_lines(lines_map, trial_ops, today_str)
        b_info = store.block(blk)
        if b_info and len(simulated.get(blk, "")) > b_info["limit_chars"]:
            left_out.append({"block": blk, "text": item["text"], "used": f"{len(b_info['value'])}/{b_info['limit_chars']}"})
            continue

        if "line" in item:
            touched_lines.add((blk, item["line"]))
        accepted.append(item)
        if len(accepted) >= 5:
            break
    return accepted, left_out


async def generate_dream_proposal(
    llm,
    store,
    clock,
    *,
    min_new_memories: int = 3,
    force: bool = False,
    embedder=None,
) -> dict | None:
    """分析近期可信记忆并生成待确认画像提案；无有效变更时返回 None。"""
    trusted = collect_trusted_memories(store)
    if not trusted:
        return None
    last_id = int(store.kv_get(_CURSOR_KEY, 0) or 0)
    new_count = sum(1 for m in trusted if m["id"] > last_id)
    if not force and new_count < min_new_memories:
        return None

    today_str = clock.now().strftime("%Y-%m-%d")
    current_text, lines_map = _render_current_blocks(store)
    mem_listing = "\n".join(f"#{m['id']} [{m['kind']}] {m['text']}" for m in trusted)
    prompt = DREAM_PROMPT.format(today=today_str, current_profile=current_text, memories=mem_listing)
    raw = await llm.complete([{"role": "user", "content": prompt}], json_mode=True)
    data = parse_json(raw)
    valid_ids = {m["id"] for m in trusted}
    ops, left_out = _validate_ops(store, data.get("ops", []), lines_map=lines_map, valid_evidence_ids=valid_ids, today_str=today_str)
    if embedder is not None and ops:
        # D74 ⑥：和用户否认过的推断相似的画像条目不进提案（不调模型，只比向量）
        from . import denials
        texts = [op["text"] for op in ops if op.get("text")]
        vecs = dict(zip(texts, await embedder.embed(texts))) if texts else {}
        ops = [op for op in ops if not (op.get("text") and denials.check(store, op["text"], vecs[op["text"]], actor="dream"))]

    max_id = max(m["id"] for m in trusted)
    store.kv_set(_CURSOR_KEY, max_id)
    if not ops and not left_out:
        return None

    pid = f"drm-{uuid.uuid4().hex[:8]}"
    proposal = {
        "id": pid,
        "status": "pending",
        "created_at": clock.time(),
        "date": today_str,
        "ops": ops,
        "left_out": left_out,
        "max_mem_id": max_id,
    }
    store.kv_set(f"dream_proposal:{pid}", proposal)
    store.kv_set(_PENDING_KEY, pid)
    return proposal


def get_pending_dream(store) -> dict | None:
    pid = store.kv_get(_PENDING_KEY)
    if not pid:
        return None
    prop = store.kv_get(f"dream_proposal:{pid}")
    if not prop or prop.get("status") != "pending":
        return None
    return prop


def format_dream_proposal(proposal: dict, *, compact: bool = False) -> str:
    """渲染提案摘要：compact=True 用于早报末尾搭便车展示，False 用于 /dream 详细预览。"""
    ops = proposal.get("ops") or []
    full = [f"- [{x['block']}，{x['used']} 字] {x['text'][:80]}" for x in proposal.get("left_out") or []]
    if full:
        full = ["放不下、没写进去的（先到记忆页删几句旧的，再发 `/dream run`）：", *full]
    if not ops:
        return "\n".join(["**🌙 画像满了，有新的内容写不进去**", *full])
    if compact:
        lines = [f"**🌙 夜间画像整理提议（{len(ops)} 条，id=`{proposal['id']}`）**"]
        for i, op in enumerate(ops, 1):
            ev = ",".join(f"#{x}" for x in op.get("evidence") or [])
            if op["op"] == "add":
                lines.append(f"{i}. [+{op['block']}] {op['text']}（依据 {ev}）")
            elif op["op"] == "replace":
                lines.append(f"{i}. [改 {op['block']}#{op['line']}] → {op['text']}（依据 {ev}）")
            else:
                lines.append(f"{i}. [删 {op['block']}#{op['line']}] {op.get('old_text', '')[:40]}（依据 {ev}）")
        lines.append("发 `/dream accept`（或 `/dream accept 1,2`）采纳，`/dream discard` 忽略。")
        return "\n".join(lines + full)

    lines = [f"【画像归并提议 · `{proposal['id']}` · {proposal.get('date', '')}】"]
    for i, op in enumerate(ops, 1):
        ev = ", ".join(f"#{x}" for x in op.get("evidence") or [])
        if op["op"] == "add":
            lines.append(f"{i}. [+ {op['block']}] {op['text']}\n   原因：{op['reason']}（依据：{ev}）")
        elif op["op"] == "replace":
            lines.append(
                f"{i}. [替换 {op['block']} 第 {op['line']} 行]\n"
                f"   旧：{op.get('old_text', '')}\n   新：{op['text']}\n   原因：{op['reason']}（依据：{ev}）"
            )
        else:
            lines.append(
                f"{i}. [删除 {op['block']} 第 {op['line']} 行] {op.get('old_text', '')}\n"
                f"   原因：{op['reason']}（依据：{ev}）"
            )
    lines += full
    lines.append(
        "\n操作：`/dream accept` 全部采纳 · `/dream accept 1,3` 按序号部分采纳 · `/dream discard` 忽略"
    )
    return "\n".join(lines)


def apply_dream_proposal(
    store,
    clock,
    proposal_id: str | None = None,
    *,
    indices: list[int] | None = None,
) -> dict:
    """将待确认提案（全部或按 1-based 序号子集）安全写入 core_blocks。"""
    pid = proposal_id or store.kv_get(_PENDING_KEY)
    if not pid:
        raise ValueError("当前没有待确认的 /dream 画像提议。")
    prop = store.kv_get(f"dream_proposal:{pid}")
    if not prop or prop.get("status") != "pending":
        raise ValueError(f"提案 `{pid}` 不存在或已处理。")

    all_ops = prop.get("ops") or []
    if indices is not None:
        picked = []
        for idx in indices:
            if idx < 1 or idx > len(all_ops):
                raise ValueError(f"序号 {idx} 越界，当前提案共有 {len(all_ops)} 条。")
            picked.append(all_ops[idx - 1])
        chosen = picked
    else:
        chosen = list(all_ops)
    chosen = [op for op in chosen if op["block"] in _blocks(store)]       # 出提案之后近期重心改成了清单：那几条不算数了
    if not chosen:
        raise ValueError("未选中任何可应用的提议条目。")

    _, lines_map = _render_current_blocks(store)
    today_str = clock.now().strftime("%Y-%m-%d")
    new_values = _apply_ops_to_lines(lines_map, chosen, today_str)

    # 写入前再次做黑名单与字符上限硬校验（防止提案生成后画像被手动改过）
    for blk, val in new_values.items():
        b_info = store.block(blk)
        if b_info is None:
            raise ValueError(f"找不到核心记忆块：{blk}")
        if len(val) > b_info["limit_chars"]:
            raise ValueError(f"{blk} 应用后超出上限（{len(val)}/{b_info['limit_chars']}），请先精简后再采纳。")
        if val.strip():
            blocked = store.check_write(val)
            if blocked:
                store.log_blocked("CORE_BLOCKED", val, blocked, actor="dream", label=blk)
                raise ValueError(f"提案内容命中写入黑名单（{blocked}：{describe_reason(blocked)}），已阻止写入。")

    for blk, val in new_values.items():
        store.set_block(blk, val, actor="dream", op="DREAM_APPLY")

    prop["status"] = "applied"
    prop["applied_at"] = clock.time()
    prop["applied_count"] = len(chosen)
    store.kv_set(f"dream_proposal:{pid}", prop)
    if store.kv_get(_PENDING_KEY) == pid:
        store.kv_set(_PENDING_KEY, None)
    return {"applied": True, "id": pid, "count": len(chosen), "updated_blocks": list(new_values.keys())}


def discard_dream_proposal(store, proposal_id: str | None = None) -> bool:
    pid = proposal_id or store.kv_get(_PENDING_KEY)
    if not pid:
        return False
    prop = store.kv_get(f"dream_proposal:{pid}")
    if not prop or prop.get("status") != "pending":
        if store.kv_get(_PENDING_KEY) == pid:
            store.kv_set(_PENDING_KEY, None)
        return False
    prop["status"] = "discarded"
    store.kv_set(f"dream_proposal:{pid}", prop)
    if store.kv_get(_PENDING_KEY) == pid:
        store.kv_set(_PENDING_KEY, None)
    return True
